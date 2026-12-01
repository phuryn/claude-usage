"""Calendar boundaries for the CLI and dashboard, independent of the host zone."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from scanner import get_db, init_db


CENTRAL_EUROPE = "CET-1"
PACIFIC = "PST8PDT" if sys.platform == "win32" else "PST8PDT,M3.2.0,M11.1.0"
ROOT = Path(__file__).resolve().parents[1]


class TestLocalDays(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "usage.db"
        with closing(get_db(self.db_path)) as conn:
            init_db(conn)

    def add_turn(self, timestamp, tokens, session, subagent=False):
        with closing(get_db(self.db_path)) as conn:
            conn.execute("""
                INSERT INTO sessions (session_id, first_timestamp, last_timestamp)
                VALUES (?, ?, ?)
                ON CONFLICT(session_id, source) DO UPDATE SET last_timestamp = excluded.last_timestamp
            """, (session, timestamp, timestamp))
            conn.execute("""
                INSERT INTO turns (session_id, timestamp, model, input_tokens, is_subagent, agent_id)
                VALUES (?, ?, 'claude-sonnet-5', ?, ?, ?)
            """, (session, timestamp, tokens, subagent, session if subagent else None))
            conn.commit()

    def run_in_zone(self, zone, script, *args):
        # A fresh process reads TZ on both POSIX and the Windows C runtime.
        return subprocess.run(
            [sys.executable, "-c", script, *args], cwd=ROOT, timeout=30,
            env={**os.environ, "TZ": zone, "CLAUDE_USAGE_DB": str(self.db_path)},
            capture_output=True, text=True, check=True,
        ).stdout

    def dashboard(self, zone):
        return json.loads(self.run_in_zone(zone, """
import json
from dashboard import get_dashboard_data
print(json.dumps(get_dashboard_data()))
"""))

    def cli(self, zone, command, today):
        return self.run_in_zone(zone, """
from datetime import date
import sys
from unittest.mock import patch
import cli

today = date.fromisoformat(sys.argv.pop(2))
with patch.object(cli, 'date', wraps=date) as clock:
    clock.today.return_value = today
    cli.main()
""", command, today)

    def test_dashboard_uses_local_days_for_all_breakdowns(self):
        self.add_turn("2026-11-30T22:59:59.999Z", 100, "earlier")
        self.add_turn("2026-11-30T23:30:00.123Z", 200, "after-midnight", subagent=True)
        data = self.dashboard(CENTRAL_EUROPE)

        self.assertEqual([(r["day"], r["input"]) for r in data["daily_by_model"]],
                         [("2026-11-30", 100), ("2026-12-01", 200)])
        self.assertEqual([(r["day"], r["hour"], r["local_hour"]) for r in data["hourly_by_model"]],
                         [("2026-11-30", 22, 23), ("2026-12-01", 23, 0)])
        session = data["sessions_all"][0]
        self.assertEqual(session["session_id"], "after-midnight")
        self.assertEqual(session["last_date"], "2026-12-01")
        self.assertEqual(session["last"], "2026-12-01 00:30")
        self.assertEqual(session["by_day_model"][0]["day"], "2026-12-01")
        self.assertEqual(data["subagent_by_type"][0]["day"], "2026-12-01")
        self.assertEqual(data["top_dispatches"][0]["start_date"], "2026-12-01")
        self.assertEqual(data["top_dispatches"][0]["start"], "2026-12-01 00:30")

    def test_today_uses_local_midnight_on_both_sides_of_utc(self):
        self.add_turn("2026-11-30T22:59:59.999Z", 100, "earlier")
        self.add_turn("2026-11-30T23:30:00.123Z", 200, "midnight", subagent=True)
        self.add_turn("2026-12-01T04:30:00.123Z", 300, "pacific-evening")
        self.add_turn("2026-12-01T08:00:00.000Z", 400, "pacific-midnight")

        for zone, today, expected_tokens, expected_subagent in (
            (CENTRAL_EUROPE, "2026-12-01", "900", "200  (1 turns)"),
            (PACIFIC, "2026-11-30", "600", "200  (1 turns)"),
        ):
            with self.subTest(zone=zone):
                output = self.cli(zone, "today", today)
                self.assertIn(f"Today's Usage  ({today})", output)
                self.assertRegex(output, rf"TOTAL\s+turns=3\s+in={expected_tokens}\s")
                self.assertIn("Sessions today:   3", output)
                self.assertIn(f"Subagent tokens:  {expected_subagent}", output)

    def test_dst_spring_and_fall_use_each_timestamps_offset(self):
        cases = [
            ("2026-03-08T07:59:59.999Z", "2026-03-07", "23:59"),
            ("2026-03-08T09:59:59.999Z", "2026-03-08", "01:59"),
            ("2026-03-08T10:00:00.000Z", "2026-03-08", "03:00"),
            ("2026-03-09T06:59:59.999Z", "2026-03-08", "23:59"),
            ("2026-03-09T07:00:00.000Z", "2026-03-09", "00:00"),
            ("2026-11-01T08:59:59.999Z", "2026-11-01", "01:59"),
            ("2026-11-01T09:00:00.000Z", "2026-11-01", "01:00"),
            ("2026-11-02T07:59:59.999Z", "2026-11-01", "23:59"),
            ("2026-11-02T08:00:00.000Z", "2026-11-02", "00:00"),
        ]
        for stamp, _, _ in cases:
            self.add_turn(stamp, 100, stamp)
        self.add_turn("2026-12-01T01:30:00.123Z", 400, "pacific-evening")
        data = self.dashboard(PACIFIC)
        sessions = {r["session_id"]: r for r in data["sessions_all"]}
        for stamp, day, hour in cases:
            with self.subTest(stamp=stamp):
                session = sessions[stamp]
                self.assertEqual(session["by_day_model"][0]["day"], day)
                self.assertEqual(session["last"], f"{day} {hour}")
        self.assertIn(("2026-11-30", 400),
                      [(r["day"], r["input"]) for r in data["daily_by_model"]])
        hours = {(r["day"], r["hour"], r["local_hour"]) for r in data["hourly_by_model"]}
        self.assertIn(("2026-03-08", 9, 1), hours)
        self.assertIn(("2026-03-08", 10, 3), hours)
        self.assertIn(("2026-11-01", 8, 1), hours)
        self.assertIn(("2026-11-01", 9, 1), hours)

    def test_week_prints_exactly_seven_local_date_rows(self):
        self.add_turn("2026-11-23T22:59:59.999Z", 10, "before")
        self.add_turn("2026-11-23T23:00:00.000Z", 100, "first")
        self.add_turn("2026-11-30T22:59:59.999Z", 200, "last")
        self.add_turn("2026-11-30T23:00:00.000Z", 20, "after")
        output = self.cli(CENTRAL_EUROPE, "week", "2026-11-30")

        self.assertIn("Weekly Usage  (2026-11-24 to 2026-11-30)", output)
        rows = re.findall(r"^    (\d{4}-\d{2}-\d{2})\s+turns=(\d+)\s+in=(\d+)", output, re.M)
        self.assertEqual(rows, [
            ("2026-11-24", "1", "100"), ("2026-11-25", "0", "0"),
            ("2026-11-26", "0", "0"), ("2026-11-27", "0", "0"),
            ("2026-11-28", "0", "0"), ("2026-11-29", "0", "0"),
            ("2026-11-30", "1", "200"),
        ])
        self.assertRegex(output, r"TOTAL\s+turns=2\s+in=300\s")
        self.assertIn("Sessions this week:  2", output)

    def test_hourly_splits_a_utc_hour_at_fractional_local_midnight(self):
        self.add_turn("2026-11-30T18:29:59.999Z", 100, "before")
        self.add_turn("2026-11-30T18:30:00.000Z", 200, "after")
        data = self.dashboard("IST-5:30")
        self.assertEqual(
            [(r["day"], r["hour"], r["local_hour"], r["turns"]) for r in data["hourly_by_model"]],
            [("2026-11-30", 18, 23, 1), ("2026-12-01", 18, 0, 1)],
        )

    def test_stats_uses_local_period_and_average_cutoff(self):
        self.add_turn("2026-11-01T22:59:59.999Z", 400, "before-window")
        self.add_turn("2026-11-01T23:00:00.000Z", 100, "first-day")
        self.add_turn("2026-11-02T12:00:00.123Z", 200, "first-day")
        self.add_turn("2026-12-01T22:59:59.999Z", 500, "last-day")
        self.add_turn("2026-12-01T23:00:00.000Z", 900, "after-window")
        output = self.cli(CENTRAL_EUROPE, "stats", "2026-12-01")

        self.assertIn("Period:           2026-11-01 to 2026-12-02", output)
        self.assertIn("Total turns:      5", output)
        self.assertIn("Input:   400", output)

    def test_malformed_hour_preserves_totals_without_an_hourly_bar(self):
        self.add_turn("2026-11-30T99:30:00.123Z", 100, "undated")
        self.add_turn("2026-11-30T23:30:00.123Z", 200, "valid")
        data = self.dashboard(CENTRAL_EUROPE)
        self.assertEqual([(r["day"], r["input"]) for r in data["daily_by_model"]],
                         [("", 100), ("2026-12-01", 200)])
        self.assertEqual([(r["day"], r["local_hour"]) for r in data["hourly_by_model"]],
                         [("2026-12-01", 0)])

    def test_submillisecond_timestamp_does_not_round_into_the_next_day(self):
        self.add_turn("2026-11-30T22:59:59.999999Z", 100, "before")
        self.add_turn("2026-11-30T23:00:00.000000Z", 200, "after")
        data = self.dashboard(CENTRAL_EUROPE)
        self.assertEqual([(r["day"], r["input"]) for r in data["daily_by_model"]],
                         [("2026-11-30", 100), ("2026-12-01", 200)])
        output = self.cli(CENTRAL_EUROPE, "today", "2026-12-01")
        self.assertRegex(output, r"TOTAL\s+turns=1\s+in=200\s")
