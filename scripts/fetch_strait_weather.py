#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fetch Taiwan Strait & Fujian airbase belt daily aviation weather from Open-Meteo.

Free, zero-API-key external data source covering 2020-01-01 to present + 7-day
forecast at two tactical points in a single batched HTTP request:
  Zone 0: Taiwan Strait midpoint (24.5N, 119.5E)
  Zone 1: Fujian coastal airbase departure belt (25.5N, 119.5E)

Modes:
  default       Incremental daily update (past 7 days + next 7 days).
                Automatically triggers full backfill if the output file is
                missing or lacks the new aviation columns.
  --backfill    Full historical backfill from 2020-01-01 to today + 7 days.
"""

import argparse
import json
import os
import tempfile
import urllib.request
from datetime import date, timedelta

import pandas as pd

LATS = "24.5,25.5"
LONS = "119.5,119.5"
STRAIT_LAT = 24.5
STRAIT_LON = 119.5
TIMEZONE = "Asia%2FTaipei"
BACKFILL_START = "2020-01-01"
FORECAST_MODEL_START = "2022-01-01"
DEFAULT_OUTPUT = "data/strait_weather_daily.csv"

WEATHER_VARS_ARCHIVE = (
    "wind_speed_10m_max",
    "wind_gusts_10m_max",
    "precipitation_sum",
    "precipitation_hours",
    "cloud_cover_mean",
    "temperature_2m_mean",
    "sunshine_duration",
    "daylight_duration",
    "shortwave_radiation_sum",
    "pressure_msl_mean",
)
WEATHER_VARS_FORECAST = (*WEATHER_VARS_ARCHIVE, "visibility_min")
FUJIAN_COLS = (
    "fujian_sunshine_duration",
    "fujian_shortwave_radiation_sum",
    "fujian_visibility_min",
)
MARINE_VARS = ("wave_height_max",)
ALL_COLUMNS = ["date", *WEATHER_VARS_FORECAST, *FUJIAN_COLS, *MARINE_VARS]


def _fetch_json(url: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": "pla-data-dashboard/3.3"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _daily_to_df(payload: dict) -> pd.DataFrame:
    daily = payload.get("daily", {})
    if not daily or "time" not in daily:
        return pd.DataFrame(columns=["date"])
    df = pd.DataFrame(daily).rename(columns={"time": "date"})
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    return df.dropna(subset=["date"])


def _multi_daily_to_df(payload) -> pd.DataFrame:
    """Parse Open-Meteo 2-zone batched response (Zone 0=Strait, Zone 1=Fujian)."""
    if isinstance(payload, dict):
        return _daily_to_df(payload)
    if not isinstance(payload, list) or not payload:
        return pd.DataFrame(columns=["date"])

    z0 = _daily_to_df(payload[0])
    if len(payload) < 2:
        return z0

    z1 = _daily_to_df(payload[1])
    rename_map = {
        "sunshine_duration": "fujian_sunshine_duration",
        "shortwave_radiation_sum": "fujian_shortwave_radiation_sum",
        "visibility_min": "fujian_visibility_min",
    }
    keep = ["date", *[c for c in rename_map if c in z1.columns]]
    z1_sub = z1[keep].rename(columns=rename_map)
    return z0.merge(z1_sub, on="date", how="outer")


def merge_weather_frames(existing: pd.DataFrame | None, incoming: pd.DataFrame) -> pd.DataFrame:
    """Merge incoming weather rows into existing frame, preferring latest non-null values."""
    frames = []
    if existing is not None and not existing.empty:
        frames.append(existing.copy())
    if incoming is not None and not incoming.empty:
        frames.append(incoming.copy())
    if not frames:
        return pd.DataFrame(columns=ALL_COLUMNS)

    combined = pd.concat(frames, ignore_index=True)
    combined["date"] = pd.to_datetime(combined["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    combined = combined.dropna(subset=["date"])

    for col in ALL_COLUMNS:
        if col not in combined.columns:
            combined[col] = pd.NA

    combined = combined.groupby("date", as_index=False).last()
    combined = combined.sort_values("date").reset_index(drop=True)
    return combined[ALL_COLUMNS]


def fetch_incremental(past_days: int = 7, forecast_days: int = 8) -> pd.DataFrame:
    wx_url = (
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={LATS}&longitude={LONS}"
        f"&past_days={past_days}&forecast_days={forecast_days}"
        f"&daily={','.join(WEATHER_VARS_FORECAST)}&timezone={TIMEZONE}"
    )
    marine_url = (
        f"https://marine-api.open-meteo.com/v1/marine"
        f"?latitude={STRAIT_LAT}&longitude={STRAIT_LON}"
        f"&past_days={past_days}&forecast_days={forecast_days}"
        f"&daily={','.join(MARINE_VARS)}&timezone={TIMEZONE}"
    )
    wx_df = _multi_daily_to_df(_fetch_json(wx_url))
    try:
        marine_df = _daily_to_df(_fetch_json(marine_url))
        return wx_df.merge(marine_df, on="date", how="outer")
    except Exception as exc:
        print(f"⚠️  Marine API fetch failed (continuing with weather only): {exc}")
        return wx_df


def fetch_backfill() -> pd.DataFrame:
    today_str = date.today().strftime("%Y-%m-%d")
    yesterday_str = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")

    archive_url = (
        f"https://archive-api.open-meteo.com/v1/archive"
        f"?latitude={LATS}&longitude={LONS}"
        f"&start_date={BACKFILL_START}&end_date=2021-12-31"
        f"&daily={','.join(WEATHER_VARS_ARCHIVE)}&timezone={TIMEZONE}"
    )
    hist_fc_url = (
        f"https://historical-forecast-api.open-meteo.com/v1/forecast"
        f"?latitude={LATS}&longitude={LONS}"
        f"&start_date={FORECAST_MODEL_START}&end_date={today_str}"
        f"&daily={','.join(WEATHER_VARS_FORECAST)}&timezone={TIMEZONE}"
    )
    marine_hist_url = (
        f"https://marine-api.open-meteo.com/v1/marine"
        f"?latitude={STRAIT_LAT}&longitude={STRAIT_LON}"
        f"&start_date={FORECAST_MODEL_START}&end_date={yesterday_str}"
        f"&daily={','.join(MARINE_VARS)}&timezone={TIMEZONE}"
    )

    df_archive = _multi_daily_to_df(_fetch_json(archive_url))
    df_hist_fc = _multi_daily_to_df(_fetch_json(hist_fc_url))
    wx_hist = pd.concat([df_archive, df_hist_fc], ignore_index=True)

    try:
        marine_hist = _daily_to_df(_fetch_json(marine_hist_url))
        wx_hist = wx_hist.merge(marine_hist, on="date", how="left")
    except Exception as exc:
        print(f"⚠️  Historical marine API fetch failed (continuing without): {exc}")

    recent = fetch_incremental(past_days=3, forecast_days=8)
    return merge_weather_frames(wx_hist, recent)


def atomic_write_csv(df: pd.DataFrame, path: str) -> None:
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_wx_", suffix=".csv", dir=parent)
    os.close(fd)
    try:
        df.to_csv(tmp_path, index=False, encoding="utf-8-sig")
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def main() -> int:
    ap = argparse.ArgumentParser(description="Fetch Taiwan Strait & Fujian aviation weather from Open-Meteo")
    ap.add_argument("--backfill", action="store_true", help="Run full 2020+ historical backfill")
    ap.add_argument("--output", default=DEFAULT_OUTPUT, help="Output CSV path")
    args = ap.parse_args()

    existing = None
    if os.path.exists(args.output) and not args.backfill:
        existing = pd.read_csv(args.output, encoding="utf-8-sig")

    needs_upgrade = (
        existing is None
        or existing.empty
        or not {"visibility_min", "fujian_sunshine_duration"}.issubset(existing.columns)
    )
    if args.backfill or needs_upgrade:
        print(f"[fetch_strait_weather] Running full 2-zone backfill -> {args.output}")
        merged = fetch_backfill()
    else:
        print(f"[fetch_strait_weather] Running incremental update -> {args.output}")
        incoming = fetch_incremental(past_days=7, forecast_days=8)
        merged = merge_weather_frames(existing, incoming)

    atomic_write_csv(merged, args.output)
    print(
        f"✅ Saved {len(merged)} rows to {args.output} "
        f"({merged['date'].min()} .. {merged['date'].max()})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
