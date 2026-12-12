#!/usr/bin/env python3
"""Offline unit tests for scripts/fetch_opensky.py and audit_feature_sources OpenSky hook."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "analysis"))

import fetch_opensky as fo  # noqa: E402
import audit_feature_sources as afs  # noqa: E402


class TestFetchOpenSky(unittest.TestCase):
    def test_military_classification(self):
        self.assertEqual(fo.classify_military("ae1234", "CAL999", "United States"), (True, "US_MIL"))
        self.assertEqual(fo.classify_military("af0001", "", "United States"), (True, "US_MIL"))
        self.assertEqual(fo.classify_military("87c123", "", "Japan"), (True, "JP_MIL"))
        self.assertEqual(fo.classify_military("43c456", "", "United Kingdom"), (True, "UK_MIL"))
        self.assertEqual(fo.classify_military("7cf900", "", "Australia"), (True, "AU_MIL"))

        self.assertEqual(fo.classify_military("a00001", "FORTE11", "United States"), (True, "US_MIL_CS"))
        self.assertEqual(fo.classify_military("a00002", "HOMER51", "United States"), (True, "US_MIL_CS"))
        self.assertEqual(fo.classify_military("a00003", "RCH401", "United States"), (True, "US_MIL_CS"))
        self.assertEqual(fo.classify_military("c00001", "CFC01", "Canada"), (True, "ALLIED_MIL_CS"))

        # Civil aircraft must NOT be flagged
        self.assertEqual(fo.classify_military("8990a1", "CAL123", "Taiwan"), (False, ""))
        self.assertEqual(fo.classify_military("8991b2", "EVA789", "Taiwan"), (False, ""))
        self.assertEqual(fo.classify_military("780123", "VVB101", "China"), (False, ""))
        self.assertEqual(fo.classify_military("a12345", "PATRICK", "United States"), (False, ""))

    def test_zone_classification_and_snapshot_parsing(self):
        # 2026-12-12T04:00:00Z = 2026-12-12 12:00:00 TPE
        ts = 1797048000
        states = [
            # Strait + M503 civil China
            ["780001", "CES101  ", "China", ts, ts, 119.5, 24.5, 9000, False, 220, 180],
            # Bashi US military
            ["ae1111", "FORTE11 ", "United States", ts, ts, 119.0, 21.0, 15000, False, 170, 90],
            # Okinawa JP military
            ["87c005", "JASDF1  ", "Japan", ts, ts, 127.0, 26.0, 8000, False, 200, 45],
            # Taiwan civil
            ["8990a1", "CAL123  ", "Taiwan", ts, ts, 121.2, 25.0, 1000, False, 150, 270],
        ]
        summary, sightings = fo.parse_states_snapshot(ts, states)
        self.assertEqual(summary["date"], "2026-12-12")
        self.assertEqual(summary["total_ac"], 4)
        self.assertEqual(summary["airborne_ac"], 4)
        self.assertEqual(summary["strait_ac"], 1)
        self.assertEqual(summary["m503_ac"], 1)
        self.assertEqual(summary["bashi_ac"], 1)
        self.assertEqual(summary["okinawa_ac"], 1)
        self.assertEqual(summary["cn_origin"], 1)
        self.assertEqual(summary["tw_origin"], 1)
        self.assertEqual(summary["us_origin"], 1)
        self.assertEqual(summary["jp_origin"], 1)
        self.assertEqual(summary["us_mil_count"], 1)
        self.assertEqual(summary["allied_mil_count"], 2)
        self.assertEqual(summary["bashi_mil_count"], 1)
        self.assertEqual(summary["strait_mil_count"], 0)
        self.assertEqual(len(sightings), 2)

    def test_daily_rollup_deduplicates_mil_and_preserves_airports(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            snaps_path = data_dir / "opensky_snapshots.csv"
            sight_path = data_dir / "opensky_mil_sightings.csv"
            daily_path = data_dir / "opensky_daily.csv"

            ts1 = 1797048000  # 2026-12-12T04:00:00Z
            ts2 = ts1 + 7200  # 2026-12-12T06:00:00Z
            s1 = [
                ["780001", "CES101", "China", ts1, ts1, 119.5, 24.5, 9000, False, 220, 180],
                ["ae1111", "FORTE11", "United States", ts1, ts1, 119.0, 21.0, 15000, False, 170, 90],
            ]
            s2 = [
                ["780001", "CES101", "China", ts2, ts2, 119.5, 24.5, 9000, False, 220, 180],
                ["780002", "CSN202", "China", ts2, ts2, 119.6, 24.6, 9100, False, 220, 180],
                ["780003", "CHH303", "China", ts2, ts2, 119.7, 24.7, 9200, False, 220, 180],
                # Same US mil aircraft seen again + 1 new US mil aircraft
                ["ae1111", "FORTE11", "United States", ts2, ts2, 119.1, 21.1, 15000, False, 170, 90],
                ["ae2222", "HOMER51", "United States", ts2, ts2, 119.2, 21.2, 10000, False, 180, 90],
            ]
            sum1, sig1 = fo.parse_states_snapshot(ts1, s1)
            sum2, sig2 = fo.parse_states_snapshot(ts2, s2)
            fo._upsert_csv(snaps_path, [sum1, sum2], fo.SNAPSHOT_COLUMNS, ["snapshot_utc"], ["snapshot_utc"])
            fo._upsert_csv(sight_path, sig1 + sig2, fo.SIGHTING_COLUMNS, ["snapshot_utc", "icao24"], ["snapshot_utc", "icao24"])

            # First rollup with airport counts
            daily = fo.rebuild_daily_summary(
                snaps_path, sight_path, daily_path,
                airport_updates={"2026-12-12": {"zsfz_dep": 34, "zsam_dep": 23, "rcbs_dep": 33, "rcqc_dep": 54}},
            )
            self.assertEqual(len(daily), 1)
            row = daily.iloc[0]
            self.assertEqual(int(row["snapshots"]), 2)
            self.assertEqual(int(row["us_mil_unique"]), 2)
            self.assertAlmostEqual(float(row["strait_ac_mean"]), 2.0)
            self.assertEqual(int(row["zsfz_dep"]), 34)

            # Second rollup without airport_updates must preserve existing airport counts
            daily2 = fo.rebuild_daily_summary(snaps_path, sight_path, daily_path, airport_updates=None)
            self.assertEqual(int(daily2.iloc[0]["zsfz_dep"]), 34)
            self.assertEqual(int(daily2.iloc[0]["rcqc_dep"]), 54)

    def test_credential_resolution_and_missing_graceful_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            cred_file = Path(tmp) / "creds.json"
            cred_file.write_text(json.dumps({"clientId": "file_id", "clientSecret": "file_sec"}), encoding="utf-8")

            old_id = os.environ.pop("OPENSKY_CLIENT_ID", None)
            old_sec = os.environ.pop("OPENSKY_CLIENT_SECRET", None)
            try:
                # File fallback
                self.assertEqual(fo.load_credentials(cred_file), ("file_id", "file_sec"))
                # Env override
                os.environ["OPENSKY_CLIENT_ID"] = "env_id"
                os.environ["OPENSKY_CLIENT_SECRET"] = "env_sec"
                self.assertEqual(fo.load_credentials(cred_file), ("env_id", "env_sec"))
            finally:
                os.environ.pop("OPENSKY_CLIENT_ID", None)
                os.environ.pop("OPENSKY_CLIENT_SECRET", None)
                if old_id is not None:
                    os.environ["OPENSKY_CLIENT_ID"] = old_id
                if old_sec is not None:
                    os.environ["OPENSKY_CLIENT_SECRET"] = old_sec

    def test_audit_feature_sources_loads_opensky(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "opensky_daily.csv"
            pd.DataFrame(
                [
                    {"date": "2026-12-11", "us_mil_unique": 1, "strait_ac_mean": 12.5, "zsfz_dep": 34},
                    {"date": "2026-12-12", "us_mil_unique": 2, "strait_ac_mean": 15.0, "zsfz_dep": 30},
                ]
            ).to_csv(p, index=False)
            idx = pd.date_range("2026-12-10", "2026-12-12", freq="D")
            frame, span = afs.load_opensky_daily(idx, path=str(p))
            self.assertIsNotNone(span)
            self.assertIn("os_us_mil_unique", frame.columns)
            self.assertIn("os_strait_ac_mean", frame.columns)
            self.assertEqual(float(frame.loc["2026-12-12", "os_us_mil_unique"]), 2.0)

    def test_auto_airports_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "opensky_daily.csv"
            self.assertFalse(fo.has_airport_data_for_date(p, "2026-12-11"))
            pd.DataFrame(
                [
                    {"date": "2026-12-11", "snapshots": 1, "zsfz_dep": pd.NA},
                    {"date": "2026-12-10", "snapshots": 1, "zsfz_dep": 24},
                ]
            ).to_csv(p, index=False)
            self.assertFalse(fo.has_airport_data_for_date(p, "2026-12-11"))
            self.assertTrue(fo.has_airport_data_for_date(p, "2026-12-10"))


if __name__ == "__main__":
    unittest.main()
