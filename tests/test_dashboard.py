"""Tests for dashboard.py - API endpoint and data retrieval."""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from scanner import get_db, init_db, upsert_sessions, insert_turns
from dashboard import get_dashboard_data, DashboardHandler, HTML_TEMPLATE

try:
    from http.server import HTTPServer
except ImportError:
    HTTPServer = None


class TestGetDashboardData(unittest.TestCase):
    def setUp(self):
        self.tmpfile = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmpfile.close()
        self.db_path = Path(self.tmpfile.name)
        conn = get_db(self.db_path)
        init_db(conn)
        # Insert sample data
        sessions = [{
            "session_id": "sess-abc123", "project_name": "user/myproject",
            "first_timestamp": "2026-04-08T09:00:00Z",
            "last_timestamp": "2026-04-08T10:00:00Z",
            "git_branch": "main", "model": "claude-sonnet-4-6",
            "total_input_tokens": 5000, "total_output_tokens": 2000,
            "total_cache_read": 500, "total_cache_creation": 200,
            "turn_count": 10,
        }]
        upsert_sessions(conn, sessions)
        turns = [
            {
                "session_id": "sess-abc123", "timestamp": "2026-04-08T09:30:00Z",
                "model": "claude-sonnet-4-6", "input_tokens": 500,
                "output_tokens": 200, "cache_read_tokens": 50,
                "cache_creation_tokens": 20, "tool_name": None, "cwd": "/tmp",
            },
            {
                "session_id": "sess-abc123", "timestamp": "2026-04-08T14:15:00Z",
                "model": "claude-sonnet-4-6", "input_tokens": 300,
                "output_tokens": 150, "cache_read_tokens": 0,
                "cache_creation_tokens": 0, "tool_name": None, "cwd": "/tmp",
            },
        ]
        insert_turns(conn, turns)
        conn.commit()
        conn.close()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_returns_valid_structure(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertIn("all_models", data)
        self.assertIn("daily_by_model", data)
        self.assertIn("sessions_all", data)
        self.assertIn("generated_at", data)

    def test_snapshot_time_and_offset_use_one_server_clock_read(self):
        server_time = datetime(2026, 6, 1, 0, 15, tzinfo=timezone(timedelta(minutes=345)))
        with mock.patch("dashboard.datetime") as clock:
            clock.now.return_value.astimezone.return_value = server_time
            data = get_dashboard_data(db_path=self.db_path)
        clock.now.assert_called_once()
        self.assertEqual(data.get("server_utc_offset_minutes"), 345)
        self.assertEqual(data["generated_at"], "2026-06-01 00:15:00")

    def test_models_populated(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertIn("claude-sonnet-4-6", data["all_models"])

    def test_sessions_populated(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertEqual(len(data["sessions_all"]), 1)
        session = data["sessions_all"][0]
        self.assertEqual(session["project"], "user/myproject")
        self.assertEqual(session["model"], "claude-sonnet-4-6")
        self.assertEqual(session["input"], 5000)

    def test_daily_by_model_populated(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertGreater(len(data["daily_by_model"]), 0)
        day = data["daily_by_model"][0]
        self.assertIn("day", day)
        self.assertIn("model", day)
        self.assertIn("input", day)

    def test_missing_db_returns_error(self):
        data = get_dashboard_data(db_path=Path("/nonexistent/path/usage.db"))
        self.assertIn("error", data)

    def test_session_id_sent_in_full(self):
        # The API returns the full session id; the table truncates it for
        # display client-side, but the CSV export needs the whole value.
        data = get_dashboard_data(db_path=self.db_path)
        session = data["sessions_all"][0]
        self.assertEqual(session["session_id"], "sess-abc123")

    def test_session_duration_calculated(self):
        data = get_dashboard_data(db_path=self.db_path)
        session = data["sessions_all"][0]
        # 1 hour = 60 minutes
        self.assertEqual(session["duration_min"], 60.0)

    def test_hourly_by_model_present(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertIn("hourly_by_model", data)
        self.assertIsInstance(data["hourly_by_model"], list)

    def test_hourly_by_model_buckets_by_utc_hour(self):
        data = get_dashboard_data(db_path=self.db_path)
        rows = data["hourly_by_model"]
        # Two turns at UTC 09:30 and 14:15 → two hour buckets
        by_hour = {r["hour"]: r for r in rows}
        self.assertIn(9, by_hour)
        self.assertIn(14, by_hour)
        self.assertEqual(by_hour[9]["turns"], 1)
        self.assertEqual(by_hour[9]["output"], 200)
        self.assertEqual(by_hour[14]["turns"], 1)
        self.assertEqual(by_hour[14]["output"], 150)

    def test_hourly_by_model_carries_day_and_model(self):
        data = get_dashboard_data(db_path=self.db_path)
        rows = data["hourly_by_model"]
        self.assertTrue(all("day" in r and "model" in r for r in rows))
        self.assertTrue(all(r["model"] == "claude-sonnet-4-6" for r in rows))
        expected = {
            hour: datetime.fromisoformat(stamp).astimezone().date().isoformat()
            for hour, stamp in [(9, "2026-04-08T09:30:00+00:00"), (14, "2026-04-08T14:15:00+00:00")]
        }
        self.assertEqual({r["hour"]: r["day"] for r in rows}, expected)


class TestSessionCache1h(unittest.TestCase):
    """Sessions carry their 1-hour cache-write total, so the session, project
    and branch costs price it like the daily rows do (#162)."""

    def test_sessions_include_cache_creation_1h(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        db_path = Path(tmp.name)
        try:
            conn = get_db(db_path)
            init_db(conn)
            upsert_sessions(conn, [{
                "session_id": "s1", "project_name": "user/p",
                "first_timestamp": "2026-11-20T09:00:00Z",
                "last_timestamp": "2026-11-20T10:00:00Z",
                "git_branch": "main", "model": "claude-opus-5-5",
                "total_input_tokens": 1, "total_output_tokens": 1,
                "total_cache_read": 0, "total_cache_creation": 1000,
                "total_cache_creation_1h": 800, "turn_count": 1,
            }])
            conn.commit()
            conn.close()
            data = get_dashboard_data(db_path=db_path)
            self.assertEqual(data["sessions_all"][0]["cache_creation_1h"], 800)
        finally:
            os.unlink(db_path)

    def test_session_cost_prices_each_models_1h_share(self):
        """#165's per-model session breakdown carries the 1-hour share, and
        sessionCost prices each model's row like cli.calc_cost does."""
        import json, shutil, subprocess
        from cli import calc_cost
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        db_path = Path(tmp.name)
        turns = [
            ("claude-fable-5-2", "m1", 100, 2000, 5_000_000, 1_000_000, 900_000),
            ("claude-sonnet-5-5", "m2", 50, 800, 2_000_000, 400_000, 0),
        ]
        try:
            conn = get_db(db_path)
            init_db(conn)
            upsert_sessions(conn, [{
                "session_id": "s1", "project_name": "user/p",
                "first_timestamp": "2026-11-20T09:00:00Z",
                "last_timestamp": "2026-11-20T10:00:00Z",
                "git_branch": "main", "model": "claude-fable-5-2",
                "total_input_tokens": 0, "total_output_tokens": 0,
                "total_cache_read": 0, "total_cache_creation": 0, "turn_count": 0,
            }])
            insert_turns(conn, [{
                "session_id": "s1", "timestamp": "2026-11-20T09:30:00Z", "model": model,
                "message_id": mid, "input_tokens": i, "output_tokens": o,
                "cache_read_tokens": cr, "cache_creation_tokens": cc,
                "cache_creation_1h_tokens": c1, "tool_name": None, "cwd": "/tmp",
            } for model, mid, i, o, cr, cc, c1 in turns])
            conn.commit()
            conn.close()
            session = get_dashboard_data(db_path=db_path)["sessions_all"][0]
        finally:
            os.unlink(db_path)

        by_model = {m["model"]: m for m in session["by_model"]}
        self.assertEqual(by_model["claude-fable-5-2"]["cache_creation_1h"], 900_000)
        expected = sum(calc_cost(model, i, o, cr, cc, c1) for model, _, i, o, cr, cc, c1 in turns)

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        start = HTML_TEMPLATE.index("const PRICING = {")
        end = HTML_TEMPLATE.index("// ── Formatting")
        script = (HTML_TEMPLATE[start:end]
                  + ";console.log(JSON.stringify(sessionCost(" + json.dumps(session) + ")));")
        out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertAlmostEqual(json.loads(out), expected, places=9)


class TestEmptyStringModelNormalization(unittest.TestCase):
    """Regression: turns with model='' (empty string) must group as 'unknown'.
    COALESCE(model, 'unknown') alone returns '' because empty string isn't NULL;
    NULLIF(model, '') is needed first."""

    def setUp(self):
        self.tmpfile = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmpfile.close()
        self.db_path = Path(self.tmpfile.name)
        conn = get_db(self.db_path)
        init_db(conn)
        upsert_sessions(conn, [{
            "session_id": "sess-empty", "project_name": "u/p",
            "first_timestamp": "2026-04-08T09:00:00Z",
            "last_timestamp": "2026-04-08T09:05:00Z",
            "git_branch": "", "model": "",
            "total_input_tokens": 100, "total_output_tokens": 50,
            "total_cache_read": 0, "total_cache_creation": 0,
            "turn_count": 1,
        }])
        insert_turns(conn, [{
            "session_id": "sess-empty", "timestamp": "2026-04-08T09:05:00Z",
            "model": "", "input_tokens": 100, "output_tokens": 50,
            "cache_read_tokens": 0, "cache_creation_tokens": 0,
            "tool_name": None, "cwd": "/tmp",
        }])
        conn.commit()
        conn.close()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_all_models_contains_unknown_not_empty(self):
        data = get_dashboard_data(db_path=self.db_path)
        self.assertIn("unknown", data["all_models"])
        self.assertNotIn("", data["all_models"])

    def test_daily_by_model_contains_unknown_not_empty(self):
        data = get_dashboard_data(db_path=self.db_path)
        models = {r["model"] for r in data["daily_by_model"]}
        self.assertIn("unknown", models)
        self.assertNotIn("", models)

    def test_hourly_by_model_contains_unknown_not_empty(self):
        data = get_dashboard_data(db_path=self.db_path)
        models = {r["model"] for r in data["hourly_by_model"]}
        self.assertIn("unknown", models)
        self.assertNotIn("", models)


class TestMixedNullAndEmptyModel(unittest.TestCase):
    """Regression: a mix of model=NULL and model='' rows must collapse into a
    SINGLE 'unknown' group across all aggregations. Without `GROUP BY
    COALESCE(NULLIF(model, ''), 'unknown')` (matching the SELECT expression),
    SQLite groups by raw value and emits two distinct 'unknown' rows."""

    def setUp(self):
        self.tmpfile = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmpfile.close()
        self.db_path = Path(self.tmpfile.name)
        conn = get_db(self.db_path)
        init_db(conn)
        upsert_sessions(conn, [{
            "session_id": "sess-mix", "project_name": "u/p",
            "first_timestamp": "2026-04-08T09:00:00Z",
            "last_timestamp": "2026-04-08T10:00:00Z",
            "git_branch": "", "model": "",
            "total_input_tokens": 200, "total_output_tokens": 100,
            "total_cache_read": 0, "total_cache_creation": 0,
            "turn_count": 2,
        }])
        # Insert one turn with model='' and one with model=NULL on the same day.
        # Use raw INSERT for the NULL row because insert_turns() requires the
        # model key to exist (would error on missing key, not on None).
        insert_turns(conn, [{
            "session_id": "sess-mix", "timestamp": "2026-04-08T09:00:00Z",
            "model": "", "input_tokens": 100, "output_tokens": 50,
            "cache_read_tokens": 0, "cache_creation_tokens": 0,
            "tool_name": None, "cwd": "/tmp",
        }])
        conn.execute("""
            INSERT INTO turns (session_id, timestamp, model, input_tokens,
                output_tokens, cache_read_tokens, cache_creation_tokens,
                tool_name, cwd)
            VALUES ('sess-mix', '2026-04-08T09:00:00Z', NULL, 100, 50, 0, 0, NULL, '/tmp')
        """)
        conn.commit()
        conn.close()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_all_models_collapses_to_single_unknown(self):
        data = get_dashboard_data(db_path=self.db_path)
        unknowns = [m for m in data["all_models"] if m == "unknown"]
        self.assertEqual(len(unknowns), 1, f"got duplicate 'unknown' rows: {data['all_models']}")

    def test_daily_collapses_to_single_unknown(self):
        data = get_dashboard_data(db_path=self.db_path)
        unknown_rows = [r for r in data["daily_by_model"] if r["model"] == "unknown"]
        # One day, one model bucket
        self.assertEqual(len(unknown_rows), 1, f"got {unknown_rows}")
        self.assertEqual(unknown_rows[0]["turns"], 2)
        self.assertEqual(unknown_rows[0]["input"], 200)

    def test_hourly_collapses_to_single_unknown(self):
        data = get_dashboard_data(db_path=self.db_path)
        # Both turns are in UTC hour 9 — must be one row, not two
        hour9 = [r for r in data["hourly_by_model"]
                 if r["hour"] == 9 and r["model"] == "unknown"]
        self.assertEqual(len(hour9), 1, f"got {hour9}")
        self.assertEqual(hour9[0]["turns"], 2)


class TestNonBillableModelFallback(unittest.TestCase):
    """Regression: when the user has only non-billable models (e.g. gemma, glm,
    local LLMs) — or all turns lack a model field — the default model selection
    must fall back to ALL models so the dashboard isn't blank."""

    def test_readurlmodels_fallback_in_html_template(self):
        # The fallback logic is JS; we assert the source contains the guard so
        # a future refactor doesn't silently remove it.
        self.assertIn("defaults.length ? defaults : allModels", HTML_TEMPLATE)


class TestDashboardHTTP(unittest.TestCase):
    """Integration test: start server and make HTTP requests."""

    @classmethod
    def setUpClass(cls):
        # Redirect DB_PATH + projects dirs to a tempdir so /api/rescan
        # writes to a throwaway DB and scans a throwaway transcript dir
        # instead of the user's real ~/.claude/usage.db and transcripts.
        import dashboard as _d
        import scanner as _s
        cls._tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmpdir.name)
        cls._codex_home = mock.patch.dict(os.environ, {"CODEX_HOME": str(tmp / "codex")})
        cls._codex_home.start()
        cls.addClassCleanup(cls._codex_home.stop)
        tmp_projects = tmp / "projects"
        tmp_projects.mkdir()
        cls._patches = {
            (_d, "DB_PATH"):                (_d.DB_PATH,                tmp / "usage.db"),
            (_s, "DB_PATH"):                (_s.DB_PATH,                tmp / "usage.db"),
            (_s, "PROJECTS_DIR"):           (_s.PROJECTS_DIR,           tmp_projects),
            (_s, "DEFAULT_PROJECTS_DIRS"):  (_s.DEFAULT_PROJECTS_DIRS,  [tmp_projects]),
        }
        for (mod, name), (_orig, new) in cls._patches.items():
            setattr(mod, name, new)

        cls.server = HTTPServer(("127.0.0.1", 0), DashboardHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        for (mod, name), (orig, _new) in cls._patches.items():
            setattr(mod, name, orig)
        cls._tmpdir.cleanup()

    def test_index_returns_html(self):
        url = f"http://127.0.0.1:{self.port}/"
        with urllib.request.urlopen(url) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/html", resp.headers["Content-Type"])

    def test_index_with_query_string_returns_html(self):
        # Regression: ?range=... and ?models=... must not 404. The dashboard
        # itself rewrites the URL with these params via history.replaceState,
        # so anything that reloads or bookmarks the page hits this path.
        for qs in ("?range=all", "?range=30d&models=claude-opus-4-7"):
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/{qs}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"Claude Code Usage", resp.read())

    def test_api_data_with_query_string(self):
        # /api/data is fetched without query parameters today, but the route
        # should be tolerant if any are tacked on (e.g. cache-busting).
        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/api/data?_=cachebust"
        ) as resp:
            self.assertEqual(resp.status, 200)

    def test_api_data_returns_json(self):
        url = f"http://127.0.0.1:{self.port}/api/data"
        with urllib.request.urlopen(url) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/json", resp.headers["Content-Type"])
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
            data = json.loads(resp.read())
            # Should have expected keys (or error if no DB)
            self.assertTrue("all_models" in data or "error" in data)

    def test_api_rescan_returns_json(self):
        url = f"http://127.0.0.1:{self.port}/api/rescan"
        req = urllib.request.Request(url, method="POST")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/json", resp.headers["Content-Type"])
            data = json.loads(resp.read())
            self.assertIn("new", data)
            self.assertIn("updated", data)
            self.assertIn("skipped", data)

    def test_api_rescan_is_non_destructive(self):
        # Regression (#138): /api/rescan must NOT wipe the DB. usage.db is the
        # only durable store of history once Claude Code prunes old transcripts
        # (cleanupPeriodDays), so a rescan with nothing left on disk must keep
        # the existing rows. Seed history that has no corresponding JSONL file
        # (the projects dir is empty), rescan, and assert it survives.
        import dashboard as _d
        db_path = _d.DB_PATH
        conn = get_db(db_path)
        init_db(conn)
        upsert_sessions(conn, [{
            "session_id": "pruned-sess", "project_name": "user/oldproject",
            "first_timestamp": "2026-01-01T09:00:00Z",
            "last_timestamp": "2026-01-01T10:00:00Z",
            "git_branch": "main", "model": "claude-opus-4-8",
            "total_input_tokens": 1000, "total_output_tokens": 400,
            "total_cache_read": 0, "total_cache_creation": 0,
            "turn_count": 1,
        }])
        insert_turns(conn, [{
            "session_id": "pruned-sess", "timestamp": "2026-01-01T09:30:00Z",
            "model": "claude-opus-4-8", "input_tokens": 1000,
            "output_tokens": 400, "cache_read_tokens": 0,
            "cache_creation_tokens": 0, "tool_name": None, "cwd": "/tmp",
            "message_id": "msg-pruned-1",
        }])
        conn.commit()
        conn.close()

        url = f"http://127.0.0.1:{self.port}/api/rescan"
        req = urllib.request.Request(url, method="POST")
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)

        conn = sqlite3.connect(db_path)
        try:
            turn_count = conn.execute(
                "SELECT COUNT(*) FROM turns WHERE session_id = 'pruned-sess'"
            ).fetchone()[0]
            sess_count = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE session_id = 'pruned-sess'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(turn_count, 1, "rescan must not delete existing turns")
        self.assertEqual(sess_count, 1, "rescan must not delete existing sessions")

    def test_404_for_unknown_path(self):
        url = f"http://127.0.0.1:{self.port}/nonexistent"
        try:
            urllib.request.urlopen(url)
            self.fail("Expected 404")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 404)

    def test_index_injects_app_config(self):
        # do_GET must substitute the __APP_CONFIG_JSON__ placeholder with a real
        # JSON object (version + surface). The raw placeholder must never reach
        # the browser, or window.APP_CONFIG would be a syntax error.
        from scanner import VERSION
        url = f"http://127.0.0.1:{self.port}/"
        with urllib.request.urlopen(url) as resp:
            body = resp.read().decode("utf-8")
        self.assertNotIn("__APP_CONFIG_JSON__", body)
        self.assertIn("window.APP_CONFIG =", body)
        self.assertIn(VERSION, body)
        # The HTTP test server keeps the default surface ("web").
        self.assertIn('"surface": "web"', body)


class TestHTMLTemplate(unittest.TestCase):
    def test_template_is_valid_html(self):
        self.assertIn("<!DOCTYPE html>", HTML_TEMPLATE)
        self.assertIn("</html>", HTML_TEMPLATE)

    def test_template_has_esc_function(self):
        """Verify XSS protection is present (PR #10)."""
        self.assertIn("function esc(", HTML_TEMPLATE)

    def test_template_has_chart_js(self):
        self.assertIn("chart.js", HTML_TEMPLATE.lower())

    def test_template_has_substring_matching(self):
        """Verify getPricing falls back to substring match for unknown models."""
        self.assertIn("m.includes('opus')", HTML_TEMPLATE)
        self.assertIn("m.includes('sonnet')", HTML_TEMPLATE)
        self.assertIn("m.includes('haiku')", HTML_TEMPLATE)

    def test_unknown_models_return_null(self):
        """Verify getPricing returns null for non-Anthropic models."""
        self.assertIn("return null;", HTML_TEMPLATE)

    def test_inline_scripts_parse(self):
        """A syntax error anywhere in the embedded JS blanks the whole
        dashboard, and no other test would notice. Parse every inline script
        with node (skipped where node isn't installed)."""
        import re, shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        scripts = re.findall(r"<script>(.*?)</script>", HTML_TEMPLATE, re.S)
        self.assertTrue(scripts)
        for i, code in enumerate(scripts):
            with self.subTest(script=i):
                result = subprocess.run(
                    [node, "-e", "new (require('vm').Script)(require('fs').readFileSync(0, 'utf8'))"],
                    input=code, capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(result.returncode, 0, result.stderr[-1500:])

    def test_short_model_name_ignores_date_suffix(self):
        """The model filter's compact label: a date suffix is not a minor
        version ("claude-sonnet-4-20250514" is Sonnet 4, not Sonnet 4.20250514)."""
        import json, shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        start = HTML_TEMPLATE.index("function shortModelName(")
        end = HTML_TEMPLATE.index("\n}\n", start) + 3
        cases = {
            "claude-opus-5-5": "Opus 5.5",
            "claude-fable-5-2": "Fable 5.2",
            "claude-sonnet-5-5-20261001": "Sonnet 5.5",
            "claude-fable-5-20260601": "Fable 5",
            "claude-sonnet-4-20250514": "Sonnet 4",
            "claude-haiku-4-5-20251001": "Haiku 4.5",
            "glm-5.4": "glm-5.4",
        }
        script = (HTML_TEMPLATE[start:end] + ";console.log(JSON.stringify("
                  + json.dumps(list(cases)) + ".map(shortModelName)));")
        out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(dict(zip(cases, json.loads(out))), cases)

    def test_hourly_chart_canvas_present(self):
        """Hourly distribution chart has a canvas + TZ toggle."""
        self.assertIn('id="chart-hourly"', HTML_TEMPLATE)
        self.assertIn('data-tz="local"', HTML_TEMPLATE)
        self.assertIn('data-tz="utc"', HTML_TEMPLATE)

    def test_hourly_peak_hour_constants(self):
        """Peak-hour set covers UTC 12–17 (Mon–Fri 05:00–11:00 PT)."""
        self.assertIn('PEAK_HOURS_UTC', HTML_TEMPLATE)
        self.assertIn('[12, 13, 14, 15, 16, 17]', HTML_TEMPLATE)

    def test_today_range_option_present(self):
        """The 'Today' range is wired into RANGE_LABELS, RANGE_TICKS,
        getRangeBounds, and the filter-bar range dropdown."""
        self.assertIn("<option value=\"today\">", HTML_TEMPLATE)
        self.assertIn("'today': 'Today'", HTML_TEMPLATE)
        self.assertIn("'today': 1", HTML_TEMPLATE)
        # Bounds case: today returns start === end === today's ISO date
        self.assertIn("range === 'today'", HTML_TEMPLATE)

    def test_app_config_placeholder_present(self):
        """The head carries the server-substituted config placeholder and the
        footer carries the element + JS the version/update feature drives."""
        self.assertIn("__APP_CONFIG_JSON__", HTML_TEMPLATE)
        self.assertIn("window.APP_CONFIG", HTML_TEMPLATE)
        self.assertIn('id="footer-meta"', HTML_TEMPLATE)
        self.assertIn("function initFooterMeta(", HTML_TEMPLATE)
        self.assertIn("function checkForUpdate(", HTML_TEMPLATE)

    def test_update_check_is_surface_gated(self):
        """The GitHub update check and the extension promo are web-only: both
        guard on surface !== 'vscode' so the embedded panel stays quiet."""
        self.assertIn("APP_CONFIG.surface !== 'vscode'", HTML_TEMPLATE)
        # The update check hits GitHub's public releases API, not any usage data.
        self.assertIn("api.github.com/repos/phuryn/claude-usage/releases/latest", HTML_TEMPLATE)


class TestPricingParity(unittest.TestCase):
    """Verify CLI and dashboard pricing tables stay in sync."""

    def _extract_js_pricing(self):
        """Extract pricing values from the dashboard JS PRICING object."""
        import re
        prices = {}
        for match in re.finditer(
            r"'(claude-[^']+)':\s*\{\s*input:\s*([\d.]+),\s*output:\s*([\d.]+),"
            r"\s*cache_write:\s*([\d.]+),\s*cache_read:\s*([\d.]+)",
            HTML_TEMPLATE
        ):
            model = match.group(1)
            prices[model] = {
                "input": float(match.group(2)), "output": float(match.group(3)),
                "cache_write": float(match.group(4)), "cache_read": float(match.group(5)),
            }
        return prices

    def test_all_cli_models_in_dashboard(self):
        from cli import PRICING as CLI_PRICING
        js_prices = self._extract_js_pricing()
        for model in CLI_PRICING:
            self.assertIn(model, js_prices, f"{model} missing from dashboard JS")

    def test_prices_match(self):
        from cli import PRICING as CLI_PRICING
        js_prices = self._extract_js_pricing()
        for model in CLI_PRICING:
            self.assertAlmostEqual(
                CLI_PRICING[model]["input"], js_prices[model]["input"],
                msg=f"{model} input price mismatch"
            )
            self.assertAlmostEqual(
                CLI_PRICING[model]["output"], js_prices[model]["output"],
                msg=f"{model} output price mismatch"
            )
            # Cache prices too: they are most of a Claude Code bill, and the
            # 5.x models set cache reads that don't follow from the input price.
            for field in ("cache_read", "cache_write"):
                self.assertAlmostEqual(
                    CLI_PRICING[model][field], js_prices[model][field],
                    msg=f"{model} {field} price mismatch")

    def test_js_row_cost_prices_1h_writes_like_python(self):
        """rowCost (every dashboard cost goes through it) bills the 1-hour
        share at 2x input, matching cli.calc_cost; a row without the field
        bills everything at the 5-minute rate."""
        import json, shutil, subprocess
        from cli import calc_cost
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        start = HTML_TEMPLATE.index("const PRICING = {")
        end = HTML_TEMPLATE.index("\n}\n", HTML_TEMPLATE.index("function rowCost(")) + 3
        rows = [
            {"model": "claude-opus-5-5", "input": 1000, "output": 2000, "cache_read": 3_000_000,
             "cache_creation": 1_000_000, "cache_creation_1h": 600_000},
            {"model": "claude-sonnet-4-6", "input": 10, "output": 20, "cache_read": 0,
             "cache_creation": 1_000_000},
        ]
        script = (HTML_TEMPLATE[start:end]
                  + ";console.log(JSON.stringify(" + json.dumps(rows) + ".map(rowCost)));")
        out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout
        for row, js_cost in zip(rows, json.loads(out)):
            py_cost = calc_cost(row["model"], row["input"], row["output"], row["cache_read"],
                                row["cache_creation"], row.get("cache_creation_1h", 0))
            self.assertAlmostEqual(js_cost, py_cost, places=9)
        # Opus 5.5: 600K at $8 + 400K at $5 + 3M reads at $0.20 + I/O.
        self.assertAlmostEqual(json.loads(out)[0], 4.8 + 2.0 + 0.6 + 0.004 + 0.04, places=9)

    def test_no_dashboard_only_models(self):
        from cli import PRICING as CLI_PRICING
        self.assertEqual(set(self._extract_js_pricing()), set(CLI_PRICING))

    def test_js_resolution_matches_python(self):
        """getPricing (JS) and get_pricing (Python) resolve ids the same way:
        exact, longest boundary prefix, then the family fallback. Runs the
        dashboard's own functions in node; skipped where node isn't installed."""
        import json, re, shutil, subprocess
        from cli import get_pricing
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        start = HTML_TEMPLATE.index("const PRICING = {")
        end = HTML_TEMPLATE.index("function calcCost(")
        js = HTML_TEMPLATE[start:end]
        ids = ["claude-fable-5-20260601", "claude-fable-5-2", "claude-fable-5-2-20261101",
               "claude-mythos-5-1", "claude-opus-5-5-20261001", "claude-opus-5-thinking",
               "claude-sonnet-5-5", "claude-sonnet-5-20260801", "claude-haiku-5-5-20261001",
               "claude-haiku-4-5-20251001", "some-fable-variant", "claude-opus-9",
               "claude-sonnet-x", "gemma-3", ""]
        script = js + ";console.log(JSON.stringify(" + json.dumps(ids) + ".map(model => getPricing(model))));"
        out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout
        for model, js_p in zip(ids, json.loads(out)):
            with self.subTest(model=model):
                self.assertEqual(js_p, get_pricing(model))

    def test_openai_models_prices_and_lookup_match_in_both_tiers(self):
        import shutil, subprocess
        from cli import OPENAI_PRICING, get_pricing

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        start = HTML_TEMPLATE.index("const PRICING = {")
        end = HTML_TEMPLATE.index("function calcCost(")
        unknown = ["gpt-6.2-luna", "gpt-6.2-terra", "gpt-6.1-astra", "gpt-6.1-luna",
                   "gpt-synthetic-unpriced", "gpt-5-codex-mini", "gpt-5.3-codex-spark", "gpt-5.4-pro",
                   "gpt-6.2-sol-preview", "gpt-opus-sonnet", "claude-opus-5"]
        snapshots = ["gpt-6.2-sol-2026-11-01", "gpt-5.4-mini-20261101", "gpt-5.3-codex-2026-01-01",
                     "gpt-5.1-codex-2025-11-13", "o4-mini-2025-04-16", "o3-2025-04-16"]
        ids = [*OPENAI_PRICING, *snapshots, *unknown]
        script = (HTML_TEMPLATE[start:end] + "\nconst ids = " + json.dumps(ids) +
                  ";console.log(JSON.stringify({ table: OPENAI_PRICING, prices: ids.map("
                  "model => [getPricing(model, false, 'codex'), getPricing(model, true, 'codex')]), "
                  "withoutSource: ids.map(model => getPricing(model)), "
                  "nonClaude: ['gpt-opus-sonnet', 'openai/gpt-opus-sonnet'].map(model => getPricing(model)) }));")
        actual = json.loads(subprocess.run([node, "-e", script], capture_output=True,
                                          text=True, check=True).stdout)
        self.assertEqual(actual["table"], {model: list(tiers) for model, tiers in OPENAI_PRICING.items()})
        self.assertEqual(actual["prices"], [[get_pricing(model, long, "codex") for long in (False, True)]
                                           for model in ids])
        self.assertEqual(actual["prices"][-len(unknown):], [[None, None]] * len(unknown))
        self.assertEqual(actual["withoutSource"], [get_pricing(model) for model in ids])
        self.assertEqual(actual["nonClaude"], [None, None])
        self.assertIsNone(get_pricing("openai/gpt-opus-sonnet"))

    def test_published_legacy_codex_rates(self):
        from cli import get_pricing

        # Standard USD per million, in input / cache read / output order.
        single_tier = {
            "gpt-5.2-codex": (1.75, 0.175, 14),
            "gpt-5.1-codex": (1.25, 0.125, 10),
            "gpt-5.1-codex-max": (1.25, 0.125, 10),
            "gpt-5.1-codex-mini": (0.25, 0.025, 2),
            "gpt-5-codex": (1.25, 0.125, 10),
            "gpt-4.1": (2, 0.5, 8),
            "codex-mini-latest": (1.5, 0.375, 6),
            "o3": (2, 0.5, 8),
            "o4-mini": (1.1, 0.275, 4.4),
        }
        for model, (inp, read, out) in single_tier.items():
            with self.subTest(model=model):
                price = {"input": inp, "cache_read": read, "output": out, "cache_write": 0}
                self.assertEqual(get_pricing(model, source="codex"), price)
                self.assertEqual(get_pricing(model, long_context=True, source="codex"), price)
                self.assertEqual(get_pricing(model), price)
                self.assertIsNone(get_pricing(model, source="claude"))

        blue, red = "gpt-daybreak-blue-latest", "gpt-daybreak-red-latest"
        self.assertEqual(get_pricing(blue), get_pricing("gpt-5.6-sol"))
        self.assertEqual(get_pricing(blue, long_context=True), get_pricing("gpt-5.6-sol", long_context=True))
        red_price = {"input": 12.5, "cache_read": 1.25, "output": 75,
                     "cache_write": 15.625, "cache_write_12h": 31.25}
        self.assertEqual(get_pricing(red), red_price)
        self.assertEqual(get_pricing(red, long_context=True), red_price)


class TestSessionByModelBreakdown(unittest.TestCase):
    """Regression (#160): a session's turns can span multiple models (e.g. a
    sub-agent dispatch on a cheaper model). sessions_all must carry a
    per-model token breakdown so the dashboard prices each model's share
    separately instead of billing the whole session at its primary model."""

    def setUp(self):
        self.tmpfile = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmpfile.close()
        self.db_path = Path(self.tmpfile.name)
        conn = get_db(self.db_path)
        init_db(conn)
        upsert_sessions(conn, [{
            "session_id": "sess-multi", "project_name": "user/myproject",
            "first_timestamp": "2026-04-08T09:00:00Z",
            "last_timestamp": "2026-04-08T10:00:00Z",
            "git_branch": "main", "model": "claude-fable-5",
            "total_input_tokens": 6000, "total_output_tokens": 2500,
            "total_cache_read": 300, "total_cache_creation": 100,
            "turn_count": 3,
        }])
        insert_turns(conn, [
            {
                "session_id": "sess-multi", "timestamp": "2026-04-08T09:00:00Z",
                "model": "claude-fable-5", "input_tokens": 3000,
                "output_tokens": 1500, "cache_read_tokens": 200,
                "cache_creation_tokens": 50, "tool_name": None, "cwd": "/tmp",
                "message_id": "msg-multi-1",
            },
            {
                "session_id": "sess-multi", "timestamp": "2026-04-08T09:15:00Z",
                "model": "claude-fable-5", "input_tokens": 2000,
                "output_tokens": 500, "cache_read_tokens": 50,
                "cache_creation_tokens": 20, "tool_name": None, "cwd": "/tmp",
                "message_id": "msg-multi-2",
            },
            {
                "session_id": "sess-multi", "timestamp": "2026-04-08T09:30:00Z",
                "model": "claude-sonnet-4-6", "input_tokens": 1000,
                "output_tokens": 500, "cache_read_tokens": 50,
                "cache_creation_tokens": 30, "tool_name": None, "cwd": "/tmp",
                "message_id": "msg-multi-3", "is_subagent": 1,
            },
        ])
        conn.commit()
        conn.close()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_by_model_has_both_models(self):
        data = get_dashboard_data(db_path=self.db_path)
        session = data["sessions_all"][0]
        self.assertIn("by_model", session)
        models = {m["model"] for m in session["by_model"]}
        self.assertEqual(models, {"claude-fable-5", "claude-sonnet-4-6"})

    def test_by_model_per_model_sums(self):
        data = get_dashboard_data(db_path=self.db_path)
        session = data["sessions_all"][0]
        by_model = {m["model"]: m for m in session["by_model"]}
        fable = by_model["claude-fable-5"]
        self.assertEqual(fable["input"], 5000)
        self.assertEqual(fable["output"], 2000)
        self.assertEqual(fable["cache_read"], 250)
        self.assertEqual(fable["cache_creation"], 70)
        sonnet = by_model["claude-sonnet-4-6"]
        self.assertEqual(sonnet["input"], 1000)
        self.assertEqual(sonnet["output"], 500)
        self.assertEqual(sonnet["cache_read"], 50)
        self.assertEqual(sonnet["cache_creation"], 30)

    def test_by_model_totals_match_session_totals(self):
        data = get_dashboard_data(db_path=self.db_path)
        session = data["sessions_all"][0]
        self.assertEqual(sum(m["input"] for m in session["by_model"]), session["input"])
        self.assertEqual(sum(m["output"] for m in session["by_model"]), session["output"])
        self.assertEqual(sum(m["cache_read"] for m in session["by_model"]), session["cache_read"])
        self.assertEqual(sum(m["cache_creation"] for m in session["by_model"]), session["cache_creation"])


if __name__ == "__main__":
    unittest.main()
