#!/usr/bin/env python3
"""Unit tests for SurgeForecaster 3.2.0 (pla_surge_model.py & fetch_strait_weather.py)."""

import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import pla_surge_model as psm  # noqa: E402
from scripts.fetch_strait_weather import ALL_COLUMNS, _multi_daily_to_df, merge_weather_frames  # noqa: E402


def _sample_series(n=180, seed=42):
    rng = np.random.default_rng(seed)
    vals = rng.poisson(10, n).astype(float)
    vals[::6] = 24.0
    vals[::11] = 0.0
    vals[::17] = np.nan
    s = pd.Series(vals, index=pd.date_range("2025-01-01", periods=n, freq="D"), name="y")
    s.index.name = "date"
    return s


def _sample_exog(index):
    n = len(index)
    rng = np.random.default_rng(99)
    return pd.DataFrame(
        {
            "plan_vessel_sorties": rng.integers(3, 12, size=n).astype(float),
            "is_cn_holiday": ((index.day % 15) == 0).astype(float),
            "wind_speed_10m_max": rng.uniform(5.0, 30.0, size=n),
            "wind_gusts_10m_max": rng.uniform(10.0, 45.0, size=n),
            "precipitation_sum": rng.exponential(2.0, size=n),
            "cloud_cover_mean": rng.uniform(10.0, 100.0, size=n),
            "wave_height_max": rng.uniform(0.3, 3.0, size=n),
        },
        index=index,
    )


class FeatureTests(unittest.TestCase):
    def test_zero_and_surge_rates_exclude_nan_days(self):
        idx = pd.date_range("2025-01-01", periods=35, freq="D")
        vals = [1.0] * 28 + [0.0, np.nan, 20.0, np.nan, 0.0, 30.0, np.nan]
        s = pd.Series(vals, index=idx, name="y")
        last = psm.build_features(s, horizon=1, threshold=20).iloc[-1]
        self.assertAlmostEqual(last["zr7"], 2.0 / 4.0)
        self.assertAlmostEqual(last["sr7"], 2.0 / 4.0)
        self.assertTrue(pd.isna(last["lag0"]))

    def test_causality_future_series_and_vessels_do_not_leak(self):
        s = _sample_series(100)
        exog = _sample_exog(s.index)
        cutoff = s.index[60]

        s_mod = s.copy()
        s_mod.loc[s_mod.index > cutoff] = 999.0
        exog_mod = exog.copy()
        exog_mod.loc[exog_mod.index > cutoff, "plan_vessel_sorties"] = 999.0

        for h in (1, 3, 7):
            with self.subTest(horizon=h):
                f1 = psm.build_features(s, h, exog=exog)
                f2 = psm.build_features(s_mod, h, exog=exog_mod)
                cols = psm.feature_columns(f1)
                pd.testing.assert_frame_equal(f1.loc[:cutoff, cols], f2.loc[:cutoff, cols])

    def test_same_dow_lags_present_for_horizons(self):
        s = _sample_series(60)
        for h in (1, 3, 7):
            f = psm.build_features(s, h)
            # 7*1 - h: for h=1 -> lag6 (already in base), h=3 -> lag_dow_1w (lag4, already in base),
            # for h=2 -> lag5 = lag_dow_1w; for all h, 7*2 - h = 14 - h (e.g., h=3 -> lag11)
            if h == 3:
                self.assertIn("lag_dow_2w", f.columns)
                self.assertEqual(f["lag_dow_2w"].iloc[-1], s.iloc[-1 - 11])
            if h == 7:
                self.assertIn("lag_dow_2w", f.columns)
                self.assertEqual(f["lag_dow_2w"].iloc[-1], s.iloc[-1 - 7])


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(psm, "MIN_TRAIN_ROWS", 40))
        self.stack.enter_context(patch.object(psm, "CONFORMAL_WINDOW", 30))
        self.stack.enter_context(patch.object(psm, "POINT_PARAMS", dict(
            loss="poisson", max_iter=10, max_depth=3, min_samples_leaf=5,
            learning_rate=0.05, l2_regularization=1.0, random_state=42)))
        self.stack.enter_context(patch.object(psm, "SURGE_PARAMS", dict(
            max_iter=10, max_depth=3, min_samples_leaf=5,
            learning_rate=0.05, l2_regularization=1.0, random_state=42)))

    def test_fit_predict_with_and_without_exog(self):
        s = _sample_series(160)
        exog = _sample_exog(pd.date_range("2025-01-01", periods=170, freq="D"))

        fc_no_exog = psm.SurgeForecaster(horizons=(1, 3)).fit(s)
        res_no = fc_no_exog.predict(s)
        self.assertEqual(len(res_no), 2)
        for r in res_no:
            self.assertGreaterEqual(r["lower"], 0.0)
            self.assertLessEqual(r["lower"], r["point"])
            self.assertLessEqual(r["point"], r["upper"])
            self.assertTrue(0.0 <= r["surge_probability"] <= 1.0)

        fc_exog = psm.SurgeForecaster(horizons=(1, 3)).fit(s, exog=exog)
        res_ex = fc_exog.predict(s, exog=exog)
        self.assertEqual(len(res_ex), 2)
        for r in res_ex:
            self.assertGreaterEqual(r["lower"], 0.0)
            self.assertLessEqual(r["lower"], r["point"])
            self.assertLessEqual(r["point"], r["upper"])

    def test_all_zero_series_does_not_crash(self):
        idx = pd.date_range("2025-01-01", periods=120, freq="D")
        s = pd.Series(0.0, index=idx, name="y")
        m = psm.HorizonModel(1).fit(s)
        r = m.predict(s)
        self.assertEqual(r["point"], 0.0)
        self.assertIsNone(m.surge)
        self.assertGreaterEqual(r["surge_probability"], 0.0)

    def test_nonpositive_platt_slope_triggers_fallback(self):
        s = _sample_series(160)
        real_lr = psm.LogisticRegression

        def _lr_factory(*args, **kwargs):
            if kwargs.get("C") == 1.0:
                m = unittest.mock.MagicMock()
                m.fit.return_value.coef_ = np.array([[-0.5]])
                return m
            return real_lr(*args, **kwargs)

        with patch("pla_surge_model.LogisticRegression", side_effect=_lr_factory):
            m = psm.HorizonModel(1).fit(s)
        self.assertIsNone(m.calibrator)
        r = m.predict(s)
        self.assertFalse(r["surge_calibrated"])
        self.assertAlmostEqual(r["surge_probability"], m.surge_recent_rate)

    def test_aviation_features_and_drift_calibration_bounds(self):
        idx = pd.date_range("2025-01-01", periods=160, freq="D")
        vals = np.full(160, 18.0)
        vals[100:] = 2.0  # sharp downward regime shift
        vals[::15] = 25.0
        s = pd.Series(vals, index=idx, name="y")
        exog = _sample_exog(pd.date_range("2025-01-01", periods=170, freq="D"))
        exog["sunshine_duration"] = 20000.0
        exog["daylight_duration"] = 40000.0
        exog["shortwave_radiation_sum"] = 15.0
        exog["precipitation_hours"] = 2.0
        exog["pressure_msl_mean"] = 1012.0
        exog["visibility_min"] = np.nan
        exog.iloc[50:, exog.columns.get_loc("visibility_min")] = 12000.0
        exog["fujian_sunshine_duration"] = 18000.0
        exog["fujian_visibility_min"] = 10000.0

        fr = psm.build_features(s, 1, exog=exog)
        for col in ("wx_sunshine_ratio", "wx_vis_min_log", "wx_pressure_diff", "wx_fujian_sunshine"):
            self.assertIn(col, fr.columns)

        m = psm.HorizonModel(1).fit(s, exog=exog)
        self.assertGreaterEqual(m.drift_mult, 0.70)
        self.assertLessEqual(m.drift_mult, 1.30)

    def test_trailing_365d_surge_base_rate(self):
        idx = pd.date_range("2024-01-01", periods=500, freq="D")
        vals = np.zeros(500, dtype=float)
        vals[:135] = 25.0  # older regime: 100% surge; trailing 365d: 0% surge
        s = pd.Series(vals, index=idx, name="y")
        m = psm.HorizonModel(1).fit(s)
        self.assertLess(m.surge_base_rate, 0.05)

    def test_patrol_rhythm_and_flightday_weather_features(self):
        idx = pd.date_range("2026-01-01", periods=30, freq="D")
        vals = np.full(30, 5.0)
        vals[10] = 25.0  # surge on 2026-01-11 (Sun)
        s = pd.Series(vals, index=idx, name="y")
        wx = pd.DataFrame({
            "date": idx,
            "precipitation_sum": np.arange(30, dtype=float),
            "precipitation_hours": np.arange(30, dtype=float) * 0.5,
            "cloud_cover_mean": np.full(30, 40.0),
            "fujian_sunshine_duration": np.full(30, 18000.0),
            "wind_speed_10m_max": np.full(30, 15.0),
            "visibility_min": np.full(30, 10000.0),
        })
        exog = psm.build_exog_frame(weather_df=wx)
        feat = psm.build_features(s, horizon=1, exog=exog)
        # Origin = 2026-01-11 (surge day) -> target = 2026-01-12 (Mon, gap=1)
        row_11 = feat.loc["2026-01-11"]
        self.assertEqual(row_11["surge_spillover"], 1.0)
        self.assertEqual(row_11["surge_cooldown_2_4"], 0.0)
        self.assertEqual(row_11["dow_quiet_sunmon"], 1.0)
        self.assertEqual(row_11["patrol_window_elig"], 0.0)
        # Flight-day weather uses target_date - 1 (2026-01-11, index 10)
        self.assertAlmostEqual(row_11["wx_prev_precip_log"], np.log1p(10.0), places=6)
        self.assertAlmostEqual(row_11["wx_prev_fj_sun"], 5.0, places=6)
        # Origin = 2026-01-13 (Tue, gap=3) -> target = 2026-01-14 (Wed)
        row_13 = feat.loc["2026-01-13"]
        self.assertEqual(row_13["surge_cooldown_2_4"], 1.0)
        self.assertEqual(row_13["dow_peak_midweek"], 1.0)
        self.assertEqual(row_13["patrol_window_elig"], 0.0)
        # Origin = 2026-01-16 (Fri, gap=6) -> target = 2026-01-17 (Sat)
        row_16 = feat.loc["2026-01-16"]
        self.assertEqual(row_16["surge_rebound_5p"], 1.0)
        self.assertEqual(row_16["patrol_window_elig"], 1.0)
        self.assertGreater(row_16["patrol_x_vis"], 0.0)
        self.assertGreater(row_16["patrol_x_dry"], 0.0)
        # Missing precipitation_sum on flight-day (2026-01-16 = idx[15]) must keep patrol_x_dry as NaN
        wx_nan = wx.copy()
        wx_nan.loc[wx_nan["date"] == idx[15], "precipitation_sum"] = np.nan
        feat_nan = psm.build_features(s, horizon=1, exog=psm.build_exog_frame(weather_df=wx_nan))
        self.assertTrue(np.isnan(feat_nan.loc["2026-01-16", "patrol_x_dry"]))


class WeatherMergeTests(unittest.TestCase):
    def test_merge_weather_frames_deduplicates_and_updates(self):
        old = pd.DataFrame({
            "date": ["2026-12-01", "2026-12-02"],
            "wind_speed_10m_max": [10.0, 12.0],
            "wind_gusts_10m_max": [15.0, 18.0],
            "precipitation_sum": [0.0, 1.0],
            "cloud_cover_mean": [50.0, 60.0],
            "temperature_2m_mean": [18.0, 19.0],
            "wave_height_max": [1.0, 1.2],
        })
        new = pd.DataFrame({
            "date": ["2026-12-02", "2026-12-03"],
            "wind_speed_10m_max": [14.0, 16.0],
            "wind_gusts_10m_max": [20.0, 22.0],
            "precipitation_sum": [2.0, 0.0],
            "cloud_cover_mean": [70.0, 40.0],
            "temperature_2m_mean": [19.5, 20.0],
            "wave_height_max": [1.5, 1.1],
        })
        merged = merge_weather_frames(old, new)
        self.assertEqual(list(merged["date"]), ["2026-12-01", "2026-12-02", "2026-12-03"])
        self.assertEqual(merged.loc[merged["date"] == "2026-12-02", "wind_speed_10m_max"].iloc[0], 14.0)
        self.assertEqual(list(merged.columns), ALL_COLUMNS)

    def test_multi_daily_to_df_parses_two_zones(self):
        payload = [
            {"daily": {"time": ["2026-12-01"], "sunshine_duration": [25000.0], "visibility_min": [15000.0]}},
            {"daily": {"time": ["2026-12-01"], "sunshine_duration": [21000.0], "visibility_min": [9000.0]}},
        ]
        df = _multi_daily_to_df(payload)
        self.assertEqual(df["sunshine_duration"].iloc[0], 25000.0)
        self.assertEqual(df["fujian_sunshine_duration"].iloc[0], 21000.0)
        self.assertEqual(df["fujian_visibility_min"].iloc[0], 9000.0)


if __name__ == "__main__":
    unittest.main()
