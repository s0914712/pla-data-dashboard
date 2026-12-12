#!/usr/bin/env python3
"""PLA 架次預測 — surge 導向模型 (3.2.0-surge)

設計取捨（依 2026-07 回測與 2026-12 消融實驗）：

1. 主回歸用正則化 Poisson loss 直接對原始 count 訓練，不做 log1p + MAE。
   log1p+MAE 的最佳解是條件中位數，對零膨脹右尾分布會系統性低估。

2. Surge 機率用正則化不平衡分類器集成（0.60 HistGradientBoosting + 0.40 L2
   LogisticRegression），取代原本無正則化的 class_weight='balanced'，
   消除 1.7 倍原始機率膨脹，並於獨立時間校準集做單調 Platt 校準
   （斜率非正或正樣本不足時退回 Beta(1,1) 平滑近期基準率）。

3. 每個 horizon 各訓一個模型（direct multi-horizon），不做遞迴餵回。
   遞迴會讓預測變異數逐日塌陷。

4. 區間用異方差縮放 split-conformal（s_i = (y_i - yhat_i) / sqrt(yhat_i + 4)）
   搭配有限樣本秩分位數，維持 ~90% 覆蓋率並收窄低架次日區間、改善 Interval Score。

5. 特徵一律按日曆對齊。缺失日保留 NaN，由模型原生處理，不補零；
   zr{w} / sr{w} 先遮罩 NaN 再計算，避免 NaN 稀釋比例。
   可選外部特徵（exog=None 保持向後相容）：
   - 國防部共艦架次（僅用預測原點 t 當日及過去值，嚴格因果）
   - 中國法定節假日（目標日及前一日）
   - 台灣海峽 Open-Meteo 天氣與海象預報（目標日 D 與主要日間飛行窗 D-1）

Surge 只在 h=1 有訊號；h>=2 的機率不具鑑別力。SIGNAL_HORIZON 用來標記這件事。
"""

import numpy as np
import pandas as pd
from sklearn.dummy import DummyRegressor
from sklearn.ensemble import (
    HistGradientBoostingClassifier,
    HistGradientBoostingRegressor,
)
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

SURGE_THRESHOLD = 20
SIGNAL_HORIZON = 1        # 超過這個 horizon 的 surge 機率不具鑑別力
CONFORMAL_WINDOW = 180    # 殘差校準窗口（天）
MIN_TRAIN_ROWS = 400
MIN_CALIBRATION_POSITIVES = 8
RANDOM_STATE = 42
SCALE_OFFSET = 4.0
SURGE_HGB_WEIGHT = 0.60
DRIFT_WINDOW = 90
BASE_RATE_WINDOW_DAYS = 365

POINT_PARAMS = dict(
    loss="poisson", max_iter=300, max_depth=4, min_samples_leaf=25,
    learning_rate=0.03, l2_regularization=5.0, random_state=RANDOM_STATE,
)
SURGE_PARAMS = dict(
    max_iter=200, max_depth=3, min_samples_leaf=30,
    learning_rate=0.03, l2_regularization=8.0, random_state=RANDOM_STATE,
)


def _logit(p, eps=1e-6):
    """機率 → log-odds，並整形成 sklearn 要的 (n, 1)。"""
    a = np.clip(np.asarray(p, dtype=float), eps, 1 - eps)
    return np.log(a / (1 - a)).reshape(-1, 1)


def _finite_sample_quantiles(values, alpha=0.10):
    """有限樣本校正分位數，避免尾部覆蓋率偏窄。"""
    arr = np.asarray(values, dtype=float)
    arr = arr[np.isfinite(arr)]
    if len(arr) == 0:
        return 0.0, 0.0
    n = len(arr)
    lo_q = max(0.0, np.floor((alpha / 2.0) * (n + 1)) / n)
    hi_q = min(1.0, np.ceil((1.0 - alpha / 2.0) * (n + 1)) / n)
    return float(np.quantile(arr, lo_q)), float(np.quantile(arr, hi_q))


def conformal_surge_prob(point, residuals, threshold):
    """用 conformal 殘差分布把點預測轉成 P(Y >= threshold)（純監看用）。"""
    residuals = np.asarray(residuals, dtype=float)
    return float(np.mean(residuals >= (threshold - point)))


def to_daily_series(df, date_col="date", value_col="pla_aircraft_sorties"):
    """整理成連續日曆序列。沒有紀錄的日子留 NaN（未觀測），不是 0。"""
    d = df[[date_col, value_col]].copy()
    d[date_col] = pd.to_datetime(d[date_col], errors="coerce", format="mixed")
    d = d[d[date_col].notna() & d[value_col].notna()]
    # 同日多筆取最大值（同一天可能有多來源回報）
    d = d.groupby(date_col, as_index=False)[value_col].max().sort_values(date_col)
    idx = pd.date_range(d[date_col].min(), d[date_col].max(), freq="D")
    s = d.set_index(date_col)[value_col].reindex(idx)
    s.index.name = "date"
    return s.rename("y")


def build_exog_frame(sorties_df=None, holidays=None, weather_df=None):
    """組裝統一的日曆索引外部特徵表（共艦、中國假日、台海天氣）。"""
    parts = []

    if sorties_df is not None and "plan_vessel_sorties" in sorties_df.columns:
        dv = sorties_df[["date", "plan_vessel_sorties"]].copy()
        dv["date"] = pd.to_datetime(dv["date"], errors="coerce", format="mixed").dt.normalize()
        dv["plan_vessel_sorties"] = pd.to_numeric(dv["plan_vessel_sorties"], errors="coerce")
        dv = dv.dropna(subset=["date", "plan_vessel_sorties"])
        if not dv.empty:
            parts.append(dv.groupby("date")["plan_vessel_sorties"].max().to_frame())

    if weather_df is not None and not weather_df.empty:
        w = weather_df.copy()
        if not isinstance(w.index, pd.DatetimeIndex):
            if "date" in w.columns:
                w["date"] = pd.to_datetime(w["date"], errors="coerce").dt.normalize()
                w = w.dropna(subset=["date"]).set_index("date")
            else:
                w.index = pd.to_datetime(w.index, errors="coerce").normalize()
        else:
            w.index = w.index.normalize()
        w = w[~w.index.duplicated(keep="last")].sort_index()
        wx_cols = [
            c for c in (
                "wind_speed_10m_max", "wind_gusts_10m_max", "precipitation_sum",
                "precipitation_hours", "cloud_cover_mean", "temperature_2m_mean",
                "sunshine_duration", "daylight_duration", "shortwave_radiation_sum",
                "pressure_msl_mean", "visibility_min",
                "fujian_sunshine_duration", "fujian_shortwave_radiation_sum",
                "fujian_visibility_min", "wave_height_max",
            ) if c in w.columns
        ]
        if wx_cols:
            parts.append(w[wx_cols].apply(pd.to_numeric, errors="coerce"))

    if not parts and not holidays:
        return None

    if parts:
        out = pd.concat(parts, axis=1).sort_index()
        full_idx = pd.date_range(out.index.min(), out.index.max(), freq="D")
        out = out.reindex(full_idx)
    else:
        h_dates = pd.to_datetime(list(holidays)).normalize()
        full_idx = pd.date_range(h_dates.min(), h_dates.max(), freq="D")
        out = pd.DataFrame(index=full_idx)

    out.index.name = "date"
    if holidays:
        h_set = {pd.Timestamp(h).normalize() for h in holidays}
        out["is_cn_holiday"] = out.index.isin(h_set).astype(float)
    return out


def build_features(series, horizon, threshold=SURGE_THRESHOLD, exog=None):
    """列 = 預測原點 t（含當日觀測），目標 = y[t + horizon]。

    所有序列與共艦特徵只用 t 當下已知的資訊，不含任何未來值。
    """
    p = series
    o = pd.DataFrame(index=series.index)

    for lag in [0, 1, 2, 3, 4, 6, 13, 20, 27]:
        o[f"lag{lag}"] = p.shift(lag)

    # 對應 target_date 同一星期幾的精確 lag（對 h>=2 特別重要）
    for k in (1, 2, 3, 4):
        ld = 7 * k - horizon
        if ld >= 0 and f"lag{ld}" not in o.columns:
            o[f"lag_dow_{k}w"] = p.shift(ld)

    for w in [3, 7, 14, 28, 56, 112]:
        o[f"ma{w}"] = p.rolling(w, min_periods=2).mean()
        o[f"mx{w}"] = p.rolling(w, min_periods=2).max()

    # 先遮罩 NaN 再算零值與高架次比例，避免缺測日稀釋分母
    is_zero = (p == 0).astype(float).where(p.notna())
    is_surge_f = (p >= threshold).astype(float).where(p.notna())
    for w in [7, 28, 56]:
        o[f"sd{w}"] = p.rolling(w, min_periods=3).std()
        o[f"zr{w}"] = is_zero.rolling(w, min_periods=3).mean()
        o[f"sr{w}"] = is_surge_f.rolling(w, min_periods=3).mean()
        o[f"q75_{w}"] = p.rolling(w, min_periods=3).quantile(0.75)
        o[f"q90_{w}"] = p.rolling(w, min_periods=3).quantile(0.90)

    o["ema7"] = p.ewm(span=7, min_periods=3).mean()
    o["ema28"] = p.ewm(span=28, min_periods=3).mean()
    o["ema56"] = p.ewm(span=56, min_periods=3).mean()
    o["trend"] = o["ema7"] - o["ema28"]
    o["trend2"] = o["ema28"] - o["ema56"]
    o["accel"] = p.diff().rolling(3, min_periods=1).mean()

    is_surge = (p >= threshold).fillna(False)
    o["days_since_surge"] = (~is_surge).groupby(is_surge.cumsum()).cumcount()
    gap_t = o["days_since_surge"] + horizon
    o["surge_gap_log"] = np.log1p(np.clip(gap_t, 0, 60))
    o["surge_spillover"] = (gap_t == 1).astype(float)
    o["surge_cooldown_2_4"] = ((gap_t >= 2) & (gap_t <= 4)).astype(float)
    o["surge_rebound_5p"] = (gap_t >= 5).astype(float)
    o["surge_run"] = is_surge_f.rolling(3, min_periods=1).sum()
    o["ratio_7_56"] = o["ma7"] / (o["ma56"] + 1)
    o["mx7_vs_ma28"] = o["mx7"] / (o["ma28"] + 1)
    o["obs28"] = p.notna().rolling(28, min_periods=1).mean()

    not_zero = (~(p == 0)).fillna(True)
    o["zero_streak"] = (~not_zero).groupby(not_zero.cumsum()).cumcount()

    target_dates = series.index + pd.Timedelta(days=horizon)
    o["dow"] = target_dates.dayofweek
    o["dow_sin"] = np.sin(2 * np.pi * target_dates.dayofweek / 7)
    o["dow_cos"] = np.cos(2 * np.pi * target_dates.dayofweek / 7)
    o["dow_quiet_sunmon"] = target_dates.dayofweek.isin([0, 6]).astype(float)
    o["dow_peak_midweek"] = target_dates.dayofweek.isin([2, 3, 4]).astype(float)
    o["patrol_window_elig"] = (1.0 - o["dow_quiet_sunmon"]) * (1.0 - o["surge_cooldown_2_4"])
    o["moy_sin"] = np.sin(2 * np.pi * target_dates.month / 12)
    o["moy_cos"] = np.cos(2 * np.pi * target_dates.month / 12)

    if exog is not None and not exog.empty:
        # 1) 共艦架次（嚴格因果：僅用預測原點 t 及過去值）
        if "plan_vessel_sorties" in exog.columns:
            vs = exog["plan_vessel_sorties"].reindex(series.index)
            o["vs_lag0"] = vs
            o["vs_ma7"] = vs.rolling(7, min_periods=2).mean()
            o["vs_ma28"] = vs.rolling(28, min_periods=3).mean()
            o["vs_ratio_7_28"] = o["vs_ma7"] / (o["vs_ma28"] + 0.5)

        # 2) 中國法定節假日（確定性日曆，對齊目標日）
        if "is_cn_holiday" in exog.columns:
            hol_t = exog["is_cn_holiday"].reindex(target_dates).fillna(0.0).to_numpy()
            hol_prev = exog["is_cn_holiday"].reindex(target_dates - pd.Timedelta(days=1)).fillna(0.0).to_numpy()
            hol_next = exog["is_cn_holiday"].reindex(target_dates + pd.Timedelta(days=1)).fillna(0.0).to_numpy()
            o["is_cn_holiday"] = hol_t
            o["is_cn_holiday_adj"] = ((hol_prev > 0) | (hol_next > 0)).astype(float)

        # 3) 台海與福建機場帶天氣與海象預報（對齊目標日 D 與主要日間飛行窗 D-1）
        wx_cols = [c for c in (
            "wind_speed_10m_max", "wind_gusts_10m_max", "precipitation_sum",
            "precipitation_hours", "cloud_cover_mean", "sunshine_duration",
            "daylight_duration", "shortwave_radiation_sum", "pressure_msl_mean",
            "visibility_min", "fujian_sunshine_duration",
            "fujian_shortwave_radiation_sum", "fujian_visibility_min",
            "wave_height_max",
        ) if c in exog.columns]
        if wx_cols:
            wxt = exog[wx_cols].reindex(target_dates)
            wxp = exog[wx_cols].reindex(target_dates - pd.Timedelta(days=1))
            wxo = exog[wx_cols].reindex(series.index)
            for c in ("wind_speed_10m_max", "wind_gusts_10m_max", "precipitation_sum",
                      "cloud_cover_mean", "wave_height_max"):
                if c not in wx_cols:
                    continue
                vals = wxt[c].to_numpy(dtype=float)
                if c == "precipitation_sum":
                    o["wx_precip_log"] = np.log1p(np.clip(vals, 0.0, None))
                else:
                    o[f"wx_{c}"] = vals
            if "cloud_cover_mean" in wx_cols:
                o["wx_cloud_2d"] = pd.concat(
                    [wxt["cloud_cover_mean"], wxp["cloud_cover_mean"].set_axis(wxt.index)],
                    axis=1,
                ).mean(axis=1).to_numpy(dtype=float)
            if "precipitation_sum" in wx_cols:
                p2d = pd.concat(
                    [wxt["precipitation_sum"], wxp["precipitation_sum"].set_axis(wxt.index)],
                    axis=1,
                ).mean(axis=1).to_numpy(dtype=float)
                o["wx_precip_2d"] = np.log1p(np.clip(p2d, 0.0, None))
            if "wind_speed_10m_max" in wx_cols:
                o["wx_wind_delta"] = (
                    wxt["wind_speed_10m_max"].to_numpy(dtype=float)
                    - wxo["wind_speed_10m_max"].to_numpy(dtype=float)
                )
            if "sunshine_duration" in wx_cols and "daylight_duration" in wx_cols:
                o["wx_sunshine_ratio"] = (
                    wxt["sunshine_duration"].to_numpy(dtype=float)
                    / (wxt["daylight_duration"].to_numpy(dtype=float) + 1.0)
                )
            if "sunshine_duration" in wx_cols:
                o["wx_sunshine_2d"] = pd.concat(
                    [wxt["sunshine_duration"], wxp["sunshine_duration"].set_axis(wxt.index)],
                    axis=1,
                ).mean(axis=1).to_numpy(dtype=float) / 3600.0
                o["wx_sunshine_delta"] = (
                    wxt["sunshine_duration"].to_numpy(dtype=float)
                    - wxo["sunshine_duration"].to_numpy(dtype=float)
                ) / 3600.0
            if "fujian_sunshine_duration" in wx_cols:
                o["wx_fujian_sunshine"] = wxt["fujian_sunshine_duration"].to_numpy(dtype=float) / 3600.0
            if "shortwave_radiation_sum" in wx_cols:
                o["wx_radiation_2d"] = pd.concat(
                    [wxt["shortwave_radiation_sum"], wxp["shortwave_radiation_sum"].set_axis(wxt.index)],
                    axis=1,
                ).mean(axis=1).to_numpy(dtype=float)
            if "visibility_min" in wx_cols:
                vt = wxt["visibility_min"].to_numpy(dtype=float)
                vp = wxp["visibility_min"].to_numpy(dtype=float)
                if "fujian_visibility_min" in wx_cols:
                    vt = np.fmin(vt, wxt["fujian_visibility_min"].to_numpy(dtype=float))
                    vp = np.fmin(vp, wxp["fujian_visibility_min"].to_numpy(dtype=float))
                o["wx_vis_min_log"] = np.log1p(np.clip(vt, 0.0, None))
                o["wx_vis_prev_log"] = np.log1p(np.clip(vp, 0.0, None))
            if "precipitation_hours" in wx_cols:
                o["wx_precip_hrs"] = wxt["precipitation_hours"].to_numpy(dtype=float)
            if "pressure_msl_mean" in wx_cols:
                o["wx_pressure_diff"] = (
                    wxt["pressure_msl_mean"].to_numpy(dtype=float)
                    - wxp["pressure_msl_mean"].to_numpy(dtype=float)
                )
            # 飛行當日 (target_date - 1，對應國防部 06:00 D-1 ~ 06:00 D 統計窗) 與警巡窗口互動特徵
            if "precipitation_sum" in wx_cols:
                prev_p = np.log1p(np.clip(wxp["precipitation_sum"].to_numpy(dtype=float), 0.0, None))
                o["wx_prev_precip_log"] = prev_p
                elig_arr = o["patrol_window_elig"].to_numpy(dtype=float)
                o["patrol_x_dry"] = np.where(
                    np.isnan(prev_p), np.nan, elig_arr / (1.0 + np.where(np.isnan(prev_p), 0.0, prev_p))
                )
            if "precipitation_hours" in wx_cols:
                o["wx_prev_precip_hrs"] = wxp["precipitation_hours"].to_numpy(dtype=float)
            if "cloud_cover_mean" in wx_cols:
                o["wx_prev_cloud"] = wxp["cloud_cover_mean"].to_numpy(dtype=float)
            if "fujian_sunshine_duration" in wx_cols:
                o["wx_prev_fj_sun"] = wxp["fujian_sunshine_duration"].to_numpy(dtype=float) / 3600.0
            if "wind_speed_10m_max" in wx_cols:
                o["wx_prev_wind"] = wxp["wind_speed_10m_max"].to_numpy(dtype=float)
            if "wx_vis_prev_log" in o.columns:
                o["patrol_x_vis"] = (
                    o["patrol_window_elig"].to_numpy(dtype=float)
                    * o["wx_vis_prev_log"].to_numpy(dtype=float)
                )

    o["_target"] = series.reindex(target_dates).values
    o["_target_date"] = target_dates
    return o


FEATURE_EXCLUDE = ("_target", "_target_date")


def feature_columns(frame):
    return [c for c in frame.columns if c not in FEATURE_EXCLUDE]


def _fit_surge_ensemble(X, y):
    """訓練 HGB + L2 LogisticRegression 集成；全 NaN 欄位自動略過線性頭。"""
    hgb = HistGradientBoostingClassifier(**SURGE_PARAMS).fit(X, y)
    valid_cols = np.any(np.isfinite(X), axis=0)
    lr = None
    if valid_cols.any():
        try:
            pipe = make_pipeline(
                SimpleImputer(strategy="median"),
                StandardScaler(),
                LogisticRegression(C=0.08, max_iter=1000, random_state=RANDOM_STATE),
            )
            pipe.fit(X[:, valid_cols], y)
            lr = (pipe, valid_cols)
        except Exception:
            lr = None
    return (hgb, lr)


def _predict_surge_ensemble(model, X):
    hgb, lr = model
    p_hgb = hgb.predict_proba(X)[:, 1]
    if lr is None:
        return p_hgb
    pipe, valid_cols = lr
    p_lr = pipe.predict_proba(X[:, valid_cols])[:, 1]
    return SURGE_HGB_WEIGHT * p_hgb + (1.0 - SURGE_HGB_WEIGHT) * p_lr


class HorizonModel:
    """單一 horizon 的模型：點預測 + surge 機率 + 異方差縮放 conformal 區間。"""

    def __init__(self, horizon, threshold=SURGE_THRESHOLD):
        self.horizon = horizon
        self.threshold = threshold
        self.point = None
        self.surge = None
        self.features = None
        self.residuals = None      # 原始加減殘差，供 conformal_surge_prob 與 cal_mae 使用
        self.scaled_q_lo = 0.0
        self.scaled_q_hi = 0.0
        self.drift_mult = 1.0
        self.surge_base_rate = None
        self.surge_recent_rate = None
        self.calibrator = None     # Platt，把分類器輸出映回真實機率

    def fit(self, series, exog=None):
        frame = build_features(series, self.horizon, self.threshold, exog=exog)
        frame = frame[frame["ma28"].notna()]
        train = frame[frame["_target"].notna()]
        if len(train) < MIN_TRAIN_ROWS:
            raise ValueError(
                f"h={self.horizon} 訓練資料不足: {len(train)} < {MIN_TRAIN_ROWS}")

        self.features = feature_columns(train)
        X = train[self.features].values
        y = train["_target"].values
        y_surge = (y >= self.threshold).astype(int)
        tdates = pd.DatetimeIndex(train["_target_date"])
        recent_mask = tdates >= (tdates.max() - pd.Timedelta(days=BASE_RATE_WINDOW_DAYS))
        if int(recent_mask.sum()) >= 60:
            self.surge_base_rate = float(y_surge[recent_mask].mean())
        else:
            self.surge_base_rate = float(y_surge.mean())

        n_cal = min(CONFORMAL_WINDOW, len(train) // 4)
        self.drift_mult = 1.0
        if y[:-n_cal].sum() > 0:
            cal_model = HistGradientBoostingRegressor(**POINT_PARAMS).fit(
                X[:-n_cal], y[:-n_cal])
            cal_pred = np.clip(cal_model.predict(X[-n_cal:]), 0.0, None)
            rec = min(DRIFT_WINDOW, len(cal_pred))
            if rec > 0 and float(cal_pred[-rec:].mean()) > 0:
                raw_ratio = (float(y[-rec:].mean()) + 1.0) / (float(cal_pred[-rec:].mean()) + 1.0)
                self.drift_mult = float(np.clip(0.5 * raw_ratio + 0.5 * 1.0, 0.70, 1.30))
                cal_pred = cal_pred * self.drift_mult
        else:
            cal_model = DummyRegressor(strategy="constant", constant=0.0).fit(
                X[:-n_cal], y[:-n_cal])
            cal_pred = np.clip(cal_model.predict(X[-n_cal:]), 0.0, None)
        self.residuals = y[-n_cal:] - cal_pred
        scaled_res = self.residuals / np.sqrt(cal_pred + SCALE_OFFSET)
        self.scaled_q_lo, self.scaled_q_hi = _finite_sample_quantiles(scaled_res, alpha=0.10)

        self.calibrator = None
        head, held = y_surge[:-n_cal], y_surge[-n_cal:]
        self.surge_recent_rate = float((held.sum() + 1.0) / (len(held) + 2.0))
        if 0 < head.sum() < len(head) and \
                MIN_CALIBRATION_POSITIVES <= held.sum() < len(held):
            cal_clf = _fit_surge_ensemble(X[:-n_cal], head)
            raw = _predict_surge_ensemble(cal_clf, X[-n_cal:])
            lr = LogisticRegression(C=1.0, max_iter=500, random_state=RANDOM_STATE).fit(
                _logit(raw), held)
            if lr.coef_[0, 0] > 0:
                self.calibrator = lr

        if y.sum() > 0:
            self.point = HistGradientBoostingRegressor(**POINT_PARAMS).fit(X, y)
        else:
            self.point = DummyRegressor(strategy="constant", constant=0.0).fit(X, y)
        if 0 < y_surge.sum() < len(y_surge):
            self.surge = _fit_surge_ensemble(X, y_surge)
        else:
            self.surge = None
        return self

    def predict(self, series, exog=None):
        """對序列最後一天當原點，預測 origin + horizon。"""
        frame = build_features(series, self.horizon, self.threshold, exog=exog)
        row = frame.iloc[[-1]]
        X = row[self.features].values

        point = float(max(0.0, self.point.predict(X)[0])) * self.drift_mult
        if self.surge is not None:
            surge_raw = float(_predict_surge_ensemble(self.surge, X)[0])
        else:
            surge_raw = self.surge_base_rate

        if self.calibrator is not None:
            surge_p = float(self.calibrator.predict_proba(_logit([surge_raw]))[0, 1])
        elif self.surge_recent_rate is not None:
            surge_p = self.surge_recent_rate
        else:
            surge_p = surge_raw

        p_point = conformal_surge_prob(point, self.residuals, self.threshold)

        scale = float(np.sqrt(point + SCALE_OFFSET))
        lower = float(max(0.0, min(point, point + self.scaled_q_lo * scale)))
        upper = float(max(point, point + self.scaled_q_hi * scale))
        return {
            "horizon": self.horizon,
            "target_date": row["_target_date"].iloc[0],
            "point": point,
            "lower": lower,
            "upper": upper,
            "surge_probability": surge_p,
            "surge_probability_raw": surge_raw,
            "surge_probability_point": p_point,
            "surge_calibrated": self.calibrator is not None,
            "surge_base_rate": self.surge_base_rate,
            "surge_signal_valid": self.horizon <= SIGNAL_HORIZON,
        }


class SurgeForecaster:
    """多 horizon 容器。每個 horizon 一個獨立模型，不做遞迴。"""

    def __init__(self, horizons=range(1, 8), threshold=SURGE_THRESHOLD):
        self.horizons = list(horizons)
        self.threshold = threshold
        self.models = {}

    def fit(self, series, exog=None):
        for h in self.horizons:
            self.models[h] = HorizonModel(h, self.threshold).fit(series, exog=exog)
        return self

    def predict(self, series, exog=None):
        return [self.models[h].predict(series, exog=exog) for h in self.horizons]


RISK_LADDER = (
    ("HIGH", 0.40, 3.0),
    ("MEDIUM-HIGH", 0.30, 2.0),
    ("MEDIUM", 0.20, 1.3),
)


def risk_thresholds(base_rate):
    """各等級的實際切點：max(絕對下限, 倍數 x 基準發生率)。"""
    return {name: max(floor, lift * base_rate)
            for name, floor, lift in RISK_LADDER}


def risk_level(surge_p, signal_valid, base_rate):
    """把 surge 機率轉成等級。"""
    if not signal_valid:
        return "UNKNOWN"
    thresholds = risk_thresholds(base_rate)
    for name, _, _ in RISK_LADDER:
        if surge_p >= thresholds[name]:
            return name
    return "LOW"
