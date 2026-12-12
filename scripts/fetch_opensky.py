#!/usr/bin/env python3
"""OpenSky Network ADS-B 空域監測與前沿機場起降蒐集器。

功能：
1. 以 OAuth2 client_credentials 取得 OpenSky API 存取權杖。
2. 擷取台海、M503、巴士海峽及沖繩周邊空域即時快照（/api/states/all），
   追蹤美軍／盟軍軍機與 ISR 偵察機活動，以及海峽民航密度。
3. 選擇性擷取前沿機場（ZSFZ 福州、ZSAM 廈門、RCBS 金門、RCQC 澎湖）
   前一日 UTC 起降架次（/api/flights/departure）。
4. 冪等寫入：
   - data/opensky_snapshots.csv
   - data/opensky_mil_sightings.csv
   - data/opensky_daily.csv
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pandas as pd

TOKEN_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network"
    "/protocol/openid-connect/token"
)
API_BASE = "https://opensky-network.org/api"

WIDE_BBOX = {
    "lamin": 18.5,
    "lamax": 27.5,
    "lomin": 115.5,
    "lomax": 128.5,
}

FRONTLINE_AIRPORTS = ("ZSFZ", "ZSAM", "RCBS", "RCQC")

TPE_TZ = dt.timezone(dt.timedelta(hours=8))

US_MIL_CS_RE = re.compile(
    r"^(?:FORTE|HOMER|JAKE|COBRA|OLIVE|TOPCT|TRIDENT|LAGR|NCHO|"
    r"RCH|REACH|CNV|QID|SENTRY|PEARL|PAT|SAM|EXEC|USAF|NAVY|VV)[0-9]"
)
ALLIED_MIL_CS_RE = re.compile(r"^(?:CFC|RRR|ASY|JMSDF|JASDF)[0-9]")

SNAPSHOT_COLUMNS = [
    "date",
    "snapshot_utc",
    "total_ac",
    "airborne_ac",
    "strait_ac",
    "m503_ac",
    "bashi_ac",
    "okinawa_ac",
    "cn_origin",
    "tw_origin",
    "us_origin",
    "jp_origin",
    "us_mil_count",
    "allied_mil_count",
    "bashi_mil_count",
    "strait_mil_count",
    "mil_icao24s",
    "mil_callsigns",
]

SIGHTING_COLUMNS = [
    "date",
    "snapshot_utc",
    "icao24",
    "callsign",
    "origin_country",
    "mil_group",
    "zone",
    "lat",
    "lon",
    "baro_alt_m",
    "velocity_ms",
    "true_track",
    "on_ground",
]

DAILY_COLUMNS = [
    "date",
    "snapshots",
    "total_ac_mean",
    "total_ac_max",
    "strait_ac_mean",
    "strait_ac_min",
    "strait_ac_max",
    "m503_ac_mean",
    "m503_ac_min",
    "bashi_ac_mean",
    "okinawa_ac_mean",
    "cn_origin_mean",
    "tw_origin_mean",
    "us_origin_mean",
    "jp_origin_mean",
    "us_mil_unique",
    "allied_mil_unique",
    "bashi_mil_unique",
    "strait_mil_unique",
    "mil_callsigns",
    "zsfz_dep",
    "zsam_dep",
    "rcbs_dep",
    "rcqc_dep",
]


def load_credentials(credentials_path: str | Path | None = None) -> tuple[str, str] | None:
    """依優先序載入 OpenSky 憑證：環境變數 -> 指定檔案 -> 上層目錄 credentials.json。"""
    cid = os.environ.get("OPENSKY_CLIENT_ID", "").strip()
    csec = os.environ.get("OPENSKY_CLIENT_SECRET", "").strip()
    if cid and csec:
        return cid, csec

    candidates: list[Path] = []
    if credentials_path:
        candidates.append(Path(credentials_path))
    env_file = os.environ.get("OPENSKY_CREDENTIALS_FILE", "").strip()
    if env_file:
        candidates.append(Path(env_file))
    candidates.append(Path(__file__).resolve().parents[2] / "credentials.json")

    for path in candidates:
        if path.is_file():
            try:
                with path.open("r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                cid = str(raw.get("clientId", "")).strip()
                csec = str(raw.get("clientSecret", "")).strip()
                if cid and csec:
                    return cid, csec
            except (OSError, ValueError, TypeError):
                continue
    return None


def fetch_oauth_token(client_id: str, client_secret: str, timeout: int = 20) -> str:
    """透過 OAuth2 client_credentials 取得 OpenSky Bearer Token。"""
    payload = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode("utf-8")
    req = urllib.request.Request(TOKEN_URL, data=payload, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    token = body.get("access_token")
    if not token:
        raise RuntimeError("OpenSky OAuth2 response missing access_token")
    return str(token)


def fetch_states(
    token: str,
    bbox: dict[str, float] | None = None,
    timeout: int = 30,
) -> tuple[int, list[list[Any]], str | None]:
    """呼叫 /api/states/all 取得指定經緯度框內即時航空器狀態。"""
    box = bbox or WIDE_BBOX
    query = urllib.parse.urlencode(box)
    url = f"{API_BASE}/states/all?{query}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        rem = resp.headers.get("X-Rate-Limit-Remaining")
        body = json.loads(resp.read().decode("utf-8"))
    ts = int(body.get("time") or dt.datetime.now(dt.timezone.utc).timestamp())
    states = body.get("states") or []
    return ts, states, rem


def fetch_airport_departures(
    token: str,
    airport: str,
    utc_date_str: str,
    timeout: int = 30,
) -> tuple[int, str | None]:
    """查詢指定機場在單一 UTC 日期（00:00:00Z .. 23:59:59Z）的起飛架次。"""
    day_start = dt.datetime.strptime(utc_date_str, "%Y-%m-%d").replace(
        tzinfo=dt.timezone.utc
    )
    begin = int(day_start.timestamp())
    end = begin + 86399
    query = urllib.parse.urlencode({"airport": airport, "begin": begin, "end": end})
    url = f"{API_BASE}/flights/departure?{query}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            rem = resp.headers.get("X-Rate-Limit-Remaining")
            arr = json.loads(resp.read().decode("utf-8"))
        return (len(arr) if isinstance(arr, list) else 0), rem
    except urllib.error.HTTPError as err:
        rem = err.headers.get("X-Rate-Limit-Remaining") if err.headers else None
        if err.code == 404:
            return 0, rem
        raise


def classify_zones(lat: float | None, lon: float | None) -> set[str]:
    """回傳座標所屬的戰術監測空域集合。"""
    if lat is None or lon is None:
        return set()
    zones: set[str] = set()
    if 22.5 <= lat <= 26.0 and 118.0 <= lon <= 120.8:
        zones.add("strait")
    if 23.0 <= lat <= 26.0 and 118.5 <= lon <= 120.2:
        zones.add("m503")
    if 19.5 <= lat <= 22.5 and 117.0 <= lon <= 122.0:
        zones.add("bashi")
    if 24.0 <= lat <= 27.5 and 123.5 <= lon <= 128.5:
        zones.add("okinawa")
    return zones


def classify_military(
    icao24: str | None,
    callsign: str | None,
    origin_country: str | None = None,
) -> tuple[bool, str]:
    """依 ICAO24 軍用十六進位段與已知軍機／ISR 呼號辨識軍機。"""
    hex_str = (icao24 or "").strip().lower()
    if len(hex_str) == 6:
        try:
            val = int(hex_str, 16)
            if 0xAE0000 <= val <= 0xAFFFFF:
                return True, "US_MIL"
            if 0x87C000 <= val <= 0x87FFFF:
                return True, "JP_MIL"
            if 0x43C000 <= val <= 0x43CFFF:
                return True, "UK_MIL"
            if 0x7CF800 <= val <= 0x7CFFFF:
                return True, "AU_MIL"
        except ValueError:
            pass

    cs = (callsign or "").strip().upper()
    if cs:
        if US_MIL_CS_RE.match(cs):
            return True, "US_MIL_CS"
        if ALLIED_MIL_CS_RE.match(cs):
            return True, "ALLIED_MIL_CS"

    return False, ""


def parse_states_snapshot(
    snapshot_ts: int,
    states: list[list[Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """將單次 /states/all 回傳解析為快照摘要列與軍機目擊紀錄。"""
    dt_utc = dt.datetime.fromtimestamp(int(snapshot_ts), tz=dt.timezone.utc)
    dt_tpe = dt_utc.astimezone(TPE_TZ)
    date_tpe = dt_tpe.strftime("%Y-%m-%d")
    snapshot_utc = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    total_ac = len(states)
    airborne_ac = 0
    strait_ac = 0
    m503_ac = 0
    bashi_ac = 0
    okinawa_ac = 0
    cn_origin = 0
    tw_origin = 0
    us_origin = 0
    jp_origin = 0

    us_mil_hexes: set[str] = set()
    allied_mil_hexes: set[str] = set()
    bashi_mil_hexes: set[str] = set()
    strait_mil_hexes: set[str] = set()
    mil_callsigns: list[str] = []
    sightings: list[dict[str, Any]] = []

    for s in states:
        icao24 = str(s[0] or "").strip().lower()
        callsign = str(s[1] or "").strip()
        origin = str(s[2] or "").strip()
        lon = s[5]
        lat = s[6]
        baro_alt = s[7]
        on_ground = bool(s[8])
        velocity = s[9]
        true_track = s[10]

        if not on_ground:
            airborne_ac += 1

        zones = classify_zones(lat, lon)
        if "strait" in zones:
            strait_ac += 1
        if "m503" in zones:
            m503_ac += 1
        if "bashi" in zones:
            bashi_ac += 1
        if "okinawa" in zones:
            okinawa_ac += 1

        if origin == "China":
            cn_origin += 1
        elif origin == "Taiwan":
            tw_origin += 1
        elif origin == "United States":
            us_origin += 1
        elif origin == "Japan":
            jp_origin += 1

        is_mil, mil_group = classify_military(icao24, callsign, origin)
        if is_mil and icao24:
            allied_mil_hexes.add(icao24)
            if mil_group in ("US_MIL", "US_MIL_CS"):
                us_mil_hexes.add(icao24)
            if "bashi" in zones:
                bashi_mil_hexes.add(icao24)
            if "strait" in zones:
                strait_mil_hexes.add(icao24)
            if callsign and callsign not in mil_callsigns:
                mil_callsigns.append(callsign)

            zone_str = ";".join(sorted(zones)) if zones else "wide"
            sightings.append(
                {
                    "date": date_tpe,
                    "snapshot_utc": snapshot_utc,
                    "icao24": icao24,
                    "callsign": callsign,
                    "origin_country": origin,
                    "mil_group": mil_group,
                    "zone": zone_str,
                    "lat": lat,
                    "lon": lon,
                    "baro_alt_m": baro_alt,
                    "velocity_ms": velocity,
                    "true_track": true_track,
                    "on_ground": on_ground,
                }
            )

    summary = {
        "date": date_tpe,
        "snapshot_utc": snapshot_utc,
        "total_ac": total_ac,
        "airborne_ac": airborne_ac,
        "strait_ac": strait_ac,
        "m503_ac": m503_ac,
        "bashi_ac": bashi_ac,
        "okinawa_ac": okinawa_ac,
        "cn_origin": cn_origin,
        "tw_origin": tw_origin,
        "us_origin": us_origin,
        "jp_origin": jp_origin,
        "us_mil_count": len(us_mil_hexes),
        "allied_mil_count": len(allied_mil_hexes),
        "bashi_mil_count": len(bashi_mil_hexes),
        "strait_mil_count": len(strait_mil_hexes),
        "mil_icao24s": ";".join(sorted(allied_mil_hexes)),
        "mil_callsigns": ";".join(mil_callsigns),
    }
    return summary, sightings


def _upsert_csv(
    path: Path,
    new_rows: list[dict[str, Any]],
    columns: list[str],
    key_cols: list[str],
    sort_cols: list[str],
) -> pd.DataFrame:
    """將新資料列冪等合併進既有 CSV，依鍵值去重並排序。"""
    if path.is_file() and path.stat().st_size > 0:
        existing = pd.read_csv(path, dtype=str)
    else:
        existing = pd.DataFrame(columns=columns)

    if new_rows:
        incoming = pd.DataFrame(new_rows)
        combined = pd.concat([existing, incoming], ignore_index=True)
    else:
        combined = existing.copy()

    for col in columns:
        if col not in combined.columns:
            combined[col] = pd.NA
    combined = combined[columns]

    if not combined.empty:
        combined = combined.drop_duplicates(subset=key_cols, keep="last")
        combined = combined.sort_values(sort_cols).reset_index(drop=True)

    path.parent.mkdir(parents=True, exist_ok=True)
    combined.to_csv(path, index=False, encoding="utf-8")
    return combined


def rebuild_daily_summary(
    snapshots_path: Path,
    sightings_path: Path,
    daily_path: Path,
    airport_updates: dict[str, dict[str, int]] | None = None,
) -> pd.DataFrame:
    """從快照與軍機目擊紀錄重建每日彙總，並保留／更新機場起降欄。"""
    airport_cols = ["zsfz_dep", "zsam_dep", "rcbs_dep", "rcqc_dep"]
    existing_airports: dict[str, dict[str, Any]] = {}
    if daily_path.is_file() and daily_path.stat().st_size > 0:
        prev_daily = pd.read_csv(daily_path, dtype={"date": str})
        for _, row in prev_daily.iterrows():
            d_str = str(row.get("date", "")).strip()
            if not d_str or d_str == "nan":
                continue
            vals = {c: row[c] for c in airport_cols if c in prev_daily.columns and pd.notna(row[c])}
            if vals:
                existing_airports[d_str] = vals

    if airport_updates:
        for d_str, counts in airport_updates.items():
            existing_airports.setdefault(d_str, {}).update(counts)

    snaps = (
        pd.read_csv(snapshots_path, dtype={"date": str, "snapshot_utc": str})
        if snapshots_path.is_file() and snapshots_path.stat().st_size > 0
        else pd.DataFrame(columns=SNAPSHOT_COLUMNS)
    )
    sightings = (
        pd.read_csv(sightings_path, dtype={"date": str, "snapshot_utc": str, "icao24": str})
        if sightings_path.is_file() and sightings_path.stat().st_size > 0
        else pd.DataFrame(columns=SIGHTING_COLUMNS)
    )

    all_dates = sorted(
        set(snaps["date"].dropna().astype(str).tolist())
        | set(existing_airports.keys())
    )

    rows: list[dict[str, Any]] = []
    for d_str in all_dates:
        sub = snaps[snaps["date"] == d_str] if not snaps.empty else pd.DataFrame()
        s_sub = sightings[sightings["date"] == d_str] if not sightings.empty else pd.DataFrame()

        if not sub.empty:
            for num_col in (
                "total_ac", "strait_ac", "m503_ac", "bashi_ac", "okinawa_ac",
                "cn_origin", "tw_origin", "us_origin", "jp_origin",
            ):
                sub[num_col] = pd.to_numeric(sub[num_col], errors="coerce")

        if not s_sub.empty:
            us_unique = int(
                s_sub[s_sub["mil_group"].isin(["US_MIL", "US_MIL_CS"])]["icao24"]
                .dropna().nunique()
            )
            allied_unique = int(s_sub["icao24"].dropna().nunique())
            bashi_unique = int(
                s_sub[s_sub["zone"].fillna("").str.contains("bashi")]["icao24"]
                .dropna().nunique()
            )
            strait_unique = int(
                s_sub[s_sub["zone"].fillna("").str.contains("strait")]["icao24"]
                .dropna().nunique()
            )
            cs_list = sorted(
                {str(c).strip() for c in s_sub["callsign"].dropna() if str(c).strip()}
            )
            mil_cs_str = ";".join(cs_list)
        else:
            us_unique = 0 if not sub.empty else pd.NA
            allied_unique = 0 if not sub.empty else pd.NA
            bashi_unique = 0 if not sub.empty else pd.NA
            strait_unique = 0 if not sub.empty else pd.NA
            mil_cs_str = ""

        ap = existing_airports.get(d_str, {})
        row = {
            "date": d_str,
            "snapshots": int(len(sub)) if not sub.empty else 0,
            "total_ac_mean": round(float(sub["total_ac"].mean()), 2) if not sub.empty else pd.NA,
            "total_ac_max": int(sub["total_ac"].max()) if not sub.empty else pd.NA,
            "strait_ac_mean": round(float(sub["strait_ac"].mean()), 2) if not sub.empty else pd.NA,
            "strait_ac_min": int(sub["strait_ac"].min()) if not sub.empty else pd.NA,
            "strait_ac_max": int(sub["strait_ac"].max()) if not sub.empty else pd.NA,
            "m503_ac_mean": round(float(sub["m503_ac"].mean()), 2) if not sub.empty else pd.NA,
            "m503_ac_min": int(sub["m503_ac"].min()) if not sub.empty else pd.NA,
            "bashi_ac_mean": round(float(sub["bashi_ac"].mean()), 2) if not sub.empty else pd.NA,
            "okinawa_ac_mean": round(float(sub["okinawa_ac"].mean()), 2) if not sub.empty else pd.NA,
            "cn_origin_mean": round(float(sub["cn_origin"].mean()), 2) if not sub.empty else pd.NA,
            "tw_origin_mean": round(float(sub["tw_origin"].mean()), 2) if not sub.empty else pd.NA,
            "us_origin_mean": round(float(sub["us_origin"].mean()), 2) if not sub.empty else pd.NA,
            "jp_origin_mean": round(float(sub["jp_origin"].mean()), 2) if not sub.empty else pd.NA,
            "us_mil_unique": us_unique,
            "allied_mil_unique": allied_unique,
            "bashi_mil_unique": bashi_unique,
            "strait_mil_unique": strait_unique,
            "mil_callsigns": mil_cs_str,
            "zsfz_dep": ap.get("zsfz_dep", pd.NA),
            "zsam_dep": ap.get("zsam_dep", pd.NA),
            "rcbs_dep": ap.get("rcbs_dep", pd.NA),
            "rcqc_dep": ap.get("rcqc_dep", pd.NA),
        }
        rows.append(row)

    daily_df = pd.DataFrame(rows, columns=DAILY_COLUMNS)
    daily_path.parent.mkdir(parents=True, exist_ok=True)
    daily_df.to_csv(daily_path, index=False, encoding="utf-8")
    return daily_df


def has_airport_data_for_date(daily_path: Path, utc_date_str: str) -> bool:
    """檢查 opensky_daily.csv 是否已有機場起降資料。"""
    if not daily_path.is_file() or daily_path.stat().st_size == 0:
        return False
    df = pd.read_csv(daily_path, dtype={"date": str})
    sub = df[df["date"] == utc_date_str]
    if sub.empty:
        return False
    for col in ("zsfz_dep", "zsam_dep", "rcbs_dep", "rcqc_dep"):
        if col in sub.columns and sub[col].notna().any():
            return True
    return False


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch OpenSky ADS-B Taiwan Strait data")
    parser.add_argument("--credentials", default=None, help="Path to OpenSky credentials.json")
    parser.add_argument(
        "--include-airports",
        action="store_true",
        help="Also fetch yesterday UTC departures for ZSFZ, ZSAM, RCBS, RCQC",
    )
    parser.add_argument(
        "--auto-airports",
        action="store_true",
        help="Fetch yesterday UTC departures only if missing from opensky_daily.csv",
    )
    parser.add_argument(
        "--airport-date",
        default=None,
        help="Override UTC date (YYYY-MM-DD) for --include-airports",
    )
    parser.add_argument(
        "--airports-only",
        action="store_true",
        help="Skip /states/all snapshot and only fetch airport departures",
    )
    parser.add_argument("--data-dir", default="data", help="Output directory (default: data)")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 if credentials are missing",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    creds = load_credentials(args.credentials)
    if creds is None:
        print(
            "[OpenSky] Credentials not found (set OPENSKY_CLIENT_ID / OPENSKY_CLIENT_SECRET). Skipping.",
            file=sys.stderr,
        )
        return 1 if args.strict else 0

    client_id, client_secret = creds
    token = fetch_oauth_token(client_id, client_secret)

    data_dir = Path(args.data_dir)
    snapshots_path = data_dir / "opensky_snapshots.csv"
    sightings_path = data_dir / "opensky_mil_sightings.csv"
    daily_path = data_dir / "opensky_daily.csv"

    rem_credits: str | None = None
    if not args.airports_only:
        ts, states, rem_credits = fetch_states(token, WIDE_BBOX)
        summary, sightings = parse_states_snapshot(ts, states)
        _upsert_csv(
            snapshots_path,
            [summary],
            SNAPSHOT_COLUMNS,
            key_cols=["snapshot_utc"],
            sort_cols=["snapshot_utc"],
        )
        _upsert_csv(
            sightings_path,
            sightings,
            SIGHTING_COLUMNS,
            key_cols=["snapshot_utc", "icao24"],
            sort_cols=["snapshot_utc", "icao24"],
        )
        print(
            f"[OpenSky] Snapshot {summary['snapshot_utc']}: "
            f"total={summary['total_ac']}, strait={summary['strait_ac']}, "
            f"us_mil={summary['us_mil_count']}, allied_mil={summary['allied_mil_count']} "
            f"(remaining_credits={rem_credits})"
        )

    airport_updates: dict[str, dict[str, int]] | None = None
    now_utc = dt.datetime.now(dt.timezone.utc)
    target_utc = args.airport_date or (now_utc - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    should_fetch_airports = bool(args.include_airports or args.airports_only)
    if not should_fetch_airports and args.auto_airports:
        if now_utc.hour >= 1 or args.airport_date:
            if has_airport_data_for_date(daily_path, target_utc):
                print(f"[OpenSky] Airports {target_utc} already collected; skipping.")
            else:
                should_fetch_airports = True

    if should_fetch_airports:
        counts: dict[str, int] = {}
        for ap in FRONTLINE_AIRPORTS:
            cnt, rem_credits = fetch_airport_departures(token, ap, target_utc)
            counts[f"{ap.lower()}_dep"] = cnt
        airport_updates = {target_utc: counts}
        print(
            f"[OpenSky] Airports {target_utc}: "
            + ", ".join(f"{k}={v}" for k, v in counts.items())
            + f" (remaining_credits={rem_credits})"
        )

    daily_df = rebuild_daily_summary(
        snapshots_path=snapshots_path,
        sightings_path=sightings_path,
        daily_path=daily_path,
        airport_updates=airport_updates,
    )
    print(f"[OpenSky] Daily summary updated: {len(daily_df)} days -> {daily_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
