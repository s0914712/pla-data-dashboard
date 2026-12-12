#!/usr/bin/env python3
"""Walk-forward 回測，用來比較預測模型。

重點是 surge 偵測能力，不是 MAE。MAE 在零膨脹右尾分布上會獎勵
「永遠不預測 surge」的模型 — 現行線上模型 MAE 5.86 看似不錯，
但 18 次 surge 一次都沒抓到。

用法:
    python3 scripts/analysis/backtest_predictor.py --days 60
    python3 scripts/analysis/backtest_predictor.py --days 365 --horizons 1,3,7
"""

import argparse
import os
import sys
import warnings

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
warnings.filterwarnings("ignore")

from sklearn.ensemble import (  # noqa: E402
    HistGradientBoostingClassifier,
    HistGradientBoostingRegressor,
)
from sklearn.linear_model import LogisticRegression  # noqa: E402
from sklearn.metrics import (  # noqa: E402
    average_precision_score,
    brier_score_loss,
    roc_auc_score,
)

from pla_surge_model import (  # noqa: E402
    HorizonModel,
    SURGE_THRESHOLD,
    build_exog_frame,
    to_daily_series,
)

SORTIES_CSV = "data/JapanandBattleship.csv"
HOLIDAYS_CSV = "data/cn_holidays.csv"
WEATHER_CSV = "data/strait_weather_daily.csv"
PREDICTION_CSV = "data/predictions/latest_prediction.csv"
# 天。線上是每天重訓，但回測裡每天重訓太慢，預設 28 天。
# 實測 refit 越密 MAE 越好（60 天窗口 h=1: 28天=6.64 / 14天=6.48 / 7天=6.03），
# 所以預設值對本模型是偏保守的估計。用 --refit 調整。
REFIT_EVERY = 28


def _causal_exog(exog, origin):
    """Ensure plan_vessel_sorties is strictly <= origin while keeping deterministic calendar/weather."""
    if exog is None or exog.empty:
        return None
    if "plan_vessel_sorties" not in exog.columns:
        return exog
    out = exog.copy()
    out.loc[out.index > origin, "plan_vessel_sorties"] = np.nan
    return out


def walk_forward(series, horizon, start, end, threshold=SURGE_THRESHOLD, exog=None):
    """嚴格時序回測：直接呼叫正式 HorizonModel，並依每個原點裁切因果資料。"""
    eval_dates = series.loc[start:end].dropna().index
    points, surge_probs, actuals, dates = [], [], [], []
    lowers, uppers = [], []
    model, last_fit_origin = None, None

    for target in eval_dates:
        origin = target - pd.Timedelta(days=horizon)
        prefix = series.loc[:origin]
        if prefix.empty or prefix.dropna().empty:
            continue
        # Require at least MIN_TRAIN_ROWS valid observations
        if prefix.notna().sum() < 400:
            continue

        exog_origin = _causal_exog(exog, origin)
        if model is None or (origin - last_fit_origin).days >= REFIT_EVERY:
            try:
                model = HorizonModel(horizon, threshold).fit(prefix, exog=exog_origin)
                last_fit_origin = origin
            except ValueError:
                continue

        pred = model.predict(prefix, exog=exog_origin)
        points.append(pred["point"])
        lowers.append(pred["lower"])
        uppers.append(pred["upper"])
        surge_probs.append(pred["surge_probability"])
        actuals.append(float(series.loc[target]))
        dates.append(target)

    return {
        "point": np.array(points),
        "lower": np.array(lowers),
        "upper": np.array(uppers),
        "surge_p": np.array(surge_probs),
        "actual": np.array(actuals),
        "dates": pd.DatetimeIndex(dates),
    }


def pinball(actual, pred, q):
    """分位數損失。MAE 在零膨脹右尾分布上獎勵低估（見檔頭），
    pinball 在 q>0.5 時反過來懲罰低估，才對得上「想抓到 surge」的目的。"""
    e = actual - pred
    return float(np.mean(np.where(e >= 0, q * e, (q - 1) * e)))


def score(name, point, surge_p, actual, threshold=SURGE_THRESHOLD, budget=0.20,
          lower=None, upper=None):
    err = point - actual
    labels = (actual >= threshold).astype(int)
    row = {
        "model": name,
        "n": len(actual),
        "MAE": np.abs(err).mean(),
        "RMSE": np.sqrt((err ** 2).mean()),
        "bias": err.mean(),
        "pin90": pinball(actual, point, 0.9),
    }
    # 區間校準。這是最容易被忽略卻最容易錯的一項：線上模型實測覆蓋率只有
    # 61.9%（名目 90%），而在這之前 repo 裡沒有任何程式碼會算它。
    if lower is not None and upper is not None:
        row["cov90"] = float(((actual >= lower) & (actual <= upper)).mean())
        row["width"] = float(np.mean(upper - lower))
        row["IS"] = float(np.mean(
            (upper - lower) + 20.0 * (np.maximum(lower - actual, 0.0) + np.maximum(actual - upper, 0.0))
        ))
    if 0 < labels.sum() < len(labels) and surge_p is not None:
        k = max(1, int(budget * len(labels)))
        cutoff = np.sort(surge_p)[::-1][k - 1]
        alert = surge_p >= cutoff
        base = labels.mean()
        row.update({
            "PR_AUC": average_precision_score(labels, surge_p),
            "ROC_AUC": roc_auc_score(labels, surge_p),
            # Brier 要跟「全押 base rate」比才有意義：一個永遠輸出 base rate
            # 的常數模型鑑別力為零，但 Brier 可能比一個未校準的模型還好。
            "Brier": brier_score_loss(labels, np.clip(surge_p, 0, 1)),
            "Brier_base": brier_score_loss(labels, np.full(len(labels), base)),
            "recall": (labels & alert).sum() / labels.sum(),
            "precision": (labels & alert).sum() / max(1, alert.sum()),
        })
    return row


def baseline_scores(series, horizon, dates, actual, threshold, min_n=30):
    """樸素基準線。沒有基準線就無法判斷模型的複雜度是否買到了東西。

    全部只用 target_date - horizon 當天（含）以前的觀測，與模型同樣是因果的。

    min_n 是「幾筆才值得報這條基準線」。回測窗預設 30；
    probability_review 的週報窗只有 7 天，會自己傳較小的值 —— 那裡的用途是
    「這週模型有沒有贏過複製昨天」，是單週敘述而非統計推論，門檻不同是刻意的。
    """
    out = []
    origin = dates - pd.Timedelta(days=horizon)
    cands = {
        "baseline persistence": series.reindex(origin),
        "baseline EMA-14": series.ewm(span=14, min_periods=2).mean().reindex(origin),
        "baseline median-28": series.rolling(28, min_periods=5).median().reindex(origin),
    }
    for name, pred in cands.items():
        p = pred.values.astype(float)
        m = ~np.isnan(p)
        if m.sum() < min_n:
            continue
        out.append(score(name, p[m], None, actual[m], threshold))
    return out


def load_deployed(dates):
    """線上模型同期的實際表現，當作比較基準。"""
    if not os.path.exists(PREDICTION_CSV):
        return None
    lp = pd.read_csv(PREDICTION_CSV, encoding="utf-8-sig")
    lp["date"] = pd.to_datetime(lp["date"])
    lp = lp[lp["actual_sorties"].notna() & lp["high_event_probability"].notna()].set_index("date")
    common = dates.intersection(lp.index)
    if len(common) < 10:
        return None
    lp = lp.reindex(common)
    return score(
        "deployed (線上現行)",
        lp["predicted_sorties"].values,
        lp["high_event_probability"].values / 100.0,
        lp["actual_sorties"].values,
        lower=lp["lower_bound"].values,
        upper=lp["upper_bound"].values,
    )


def fmt(rows):
    cols = ["model", "n", "MAE", "pin90", "bias", "cov90", "IS", "PR_AUC", "ROC_AUC",
            "Brier", "Brier_base", "recall"]
    print(f"{'model':<22}{'n':>5}{'MAE':>7}{'pin90':>7}{'bias':>8}{'cov90':>7}{'IS':>7}"
          f"{'PR-AUC':>8}{'ROC-AUC':>9}{'Brier':>8}{'Brier0':>8}{'recall':>8}")
    print("-" * 104)
    for r in rows:
        vals = []
        for c in cols[1:]:
            v = r.get(c)
            if v is None:
                vals.append("     -")
            elif c == "n":
                vals.append(f"{v:>5d}")
            elif c in ("recall", "precision", "cov90"):
                vals.append(f"{100 * v:>6.0f}%")
            elif c in ("Brier", "Brier_base"):
                vals.append(f"{v:>8.4f}")
            elif c == "bias":
                vals.append(f"{v:>+8.2f}")
            else:
                vals.append(f"{v:>7.3f}" if c.endswith("AUC") else f"{v:>7.2f}")
        print(f"{r['model']:<22}" + "".join(vals))


def main():
    # `global` 必須出現在函式內任何一次使用該名稱之前，否則是 SyntaxError。
    # 舊版寫在 add_argument(default=REFIT_EVERY) 之後，整支腳本根本無法載入。
    global REFIT_EVERY

    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60, help="回測最近幾天")
    ap.add_argument("--horizons", default="1,3,7")
    ap.add_argument("--threshold", type=int, default=SURGE_THRESHOLD)
    ap.add_argument("--refit", type=int, default=REFIT_EVERY,
                    help="每幾天重訓一次（越小越接近線上每日重訓，也越慢）")
    ap.add_argument("--no-exog", action="store_true", help="停用外部特徵（共艦、假日、天氣）")
    args = ap.parse_args()

    REFIT_EVERY = args.refit

    raw = pd.read_csv(SORTIES_CSV, encoding="utf-8-sig")
    series = to_daily_series(raw)
    exog = None
    if not args.no_exog:
        holidays = set()
        if os.path.exists(HOLIDAYS_CSV):
            h = pd.read_csv(HOLIDAYS_CSV, encoding="utf-8-sig")
            holidays = set(pd.to_datetime(h.iloc[:, 0], errors="coerce").dropna().dt.date)
        weather_df = pd.read_csv(WEATHER_CSV, encoding="utf-8-sig") if os.path.exists(WEATHER_CSV) else None
        exog = build_exog_frame(sorties_df=raw, holidays=holidays, weather_df=weather_df)

    end = series.index.max()
    start = end - pd.Timedelta(days=args.days)
    horizons = [int(h) for h in args.horizons.split(",")]

    print(f"資料: {series.index.min().date()} -> {end.date()} "
          f"({series.notna().sum()} 個觀測日, exog={'on' if exog is not None else 'off'})")
    print(f"回測: {start.date()} -> {end.date()}  surge 門檻 >={args.threshold}\n")

    rows, first_dates, first_actual = [], None, None
    for h in horizons:
        r = walk_forward(series, h, start, end, args.threshold, exog=exog)
        if len(r["actual"]) == 0:
            print(f"h={h}: 無足夠資料，略過")
            continue
        if first_dates is None:
            first_dates, first_actual = r["dates"], r["actual"]
            # 基準線只跑一次（用第一個 horizon），避免輸出被灌爆
            rows.extend(baseline_scores(
                series, h, r["dates"], r["actual"], args.threshold))
        rows.append(score(f"surge model h={h}", r["point"], r["surge_p"],
                          r["actual"], args.threshold,
                          lower=r["lower"], upper=r["upper"]))

    if first_dates is not None:
        deployed = load_deployed(first_dates)
        if deployed:
            rows.append(deployed)

    fmt(rows)

    if first_actual is not None:
        n_surge = int((first_actual >= args.threshold).sum())
        n = len(first_actual)
        print(f"\n窗口內 surge 天數: {n_surge}/{n} ({100 * n_surge / n:.0f}%)")
        print(f"cov90 目標 90%；Brier 要低於 Brier_base（全押 base rate）才算有校準。")
        print("注意: h>=2 的 surge 機率實測 ROC-AUC 約 0.45-0.57，不具鑑別力。")
        print("MAE 在此分布上獎勵低估，判定成敗請看 pin90 / cov90 / PR_AUC。")


if __name__ == "__main__":
    main()
