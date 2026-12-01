"""Synthetic Codex rollouts and end-to-end scanner/CLI coverage."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import cli
import scanner
from test_scanner import _make_assistant_record


STAMP = "2026-04-08T10:00:00Z"


def record(kind, timestamp=STAMP, **payload):
    return {"type": kind, "timestamp": timestamp, "payload": payload}


def meta(thread_id="shared", timestamp=STAMP, cwd="/demo/workbench"):
    return record("session_meta", timestamp, id=thread_id, session_id="shared",
                  cwd=cwd, git={"branch": "main"}, cli_version="0.169.0")


def context(model="gpt-6.2-sol", turn_id="first"):
    return record("turn_context", model=model, turn_id=turn_id)


def usage(inp, cached, writes, out, reasoning=0):
    return {"input_tokens": inp, "cached_input_tokens": cached,
            "cache_write_input_tokens": writes, "output_tokens": out,
            "reasoning_output_tokens": reasoning, "total_tokens": inp + out}


def response(response_id, counts, timestamp=STAMP, turn_id="first", thread_id="shared"):
    return record("token_usage_record", timestamp, response_id=response_id, thread_id=thread_id,
                  turn_id=turn_id, usage=counts)


def token_count(last, total=None):
    return record("event_msg", type="token_count",
                  info={"last_token_usage": last, "total_token_usage": total or last,
                        "last_usage_includes_reasoning": True, "model_context_window": 1_050_000})


def write_records(path, records, mode="w"):
    with path.open(mode, encoding="utf-8") as stream:
        for item in records:
            stream.write(json.dumps(item) + "\n")


class TestCodexScan(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        self.db = root / "usage.db"
        self.projects = root / "projects"
        self.projects.mkdir()
        codex = root / "custom-codex-home"
        sessions = codex / "sessions" / "2026" / "04" / "08"
        sessions.mkdir(parents=True)
        self.rollout = sessions / "rollout-synthetic.jsonl"
        for patch in (mock.patch.dict(os.environ, {"CODEX_HOME": str(codex)}),
                      mock.patch.object(scanner, "DEFAULT_PROJECTS_DIRS", [self.projects])):
            patch.start()
            self.addCleanup(patch.stop)

    def scan(self, **kwargs):
        return scanner.scan(db_path=self.db, verbose=False, **kwargs)

    def rows(self, sql, args=()):
        with closing(scanner.get_db(self.db)) as conn:
            return [tuple(r) for r in conn.execute(sql, args)]

    def test_exact_records_win_and_each_token_has_one_bucket(self):
        cases = [
            ("short", usage(272_000, 220_000, 2000, 1000, 300)),
            ("long", usage(272_001, 240_001, 2000, 712, 712)),
            ("all-cache", usage(1200, 900, 300, 30, 11)),
            ("uncached", usage(1500, 0, 0, 52, 16)),
        ]
        write_records(self.rollout, [meta(), context(), token_count(cases[0][1]),
                                    response("short", usage(10, 0, 0, 1001))])
        for response_id, counts in cases:
            write_records(self.rollout, [response(response_id, counts), token_count(counts)], "a")
        self.scan()
        rows = self.rows(f"""
            SELECT message_id, input_tokens, cache_read_tokens, cache_creation_tokens,
                   output_tokens, cache_creation_1h_tokens, {scanner.LONG_CONTEXT_SQL},
                   source, model FROM turns
        """)
        self.assertEqual(len(rows), len(cases))
        expected = dict(cases)
        for message_id, inp, read, write, out, writes_1h, long, source, model in rows:
            counts = expected[message_id[len("response:"):]]
            self.assertEqual((read, write, out),
                             tuple(counts[k] for k in ("cached_input_tokens", "cache_write_input_tokens",
                                                        "output_tokens")))
            self.assertEqual(inp + read + write, counts["input_tokens"])
            self.assertEqual(inp + read + write + out, counts["total_tokens"])
            self.assertEqual((writes_1h, long, source, model),
                             (0, counts["input_tokens"] > 272_000, "codex", "gpt-6.2-sol"))

    def test_legacy_repeated_snapshot_and_identical_successive_requests(self):
        last = usage(500, 300, 40, 100, 25)
        second_total = {field: value * 2 for field, value in last.items()}
        write_records(self.rollout, [meta(), context(), token_count(last), token_count(last),
                                    record("event_msg", type="token_count", info=None),
                                    token_count(last, second_total), token_count(last, second_total)])
        self.scan()
        write_records(self.rollout, [token_count(last, second_total)], "a")
        self.scan()
        self.assertEqual(self.rows("SELECT input_tokens, cache_read_tokens, cache_creation_tokens, "
                                   "output_tokens FROM turns"), [(160, 300, 40, 100)] * 2)

    def test_appended_exact_record_supersedes_legacy_rows(self):
        counts = usage(400, 200, 30, 10)
        write_records(self.rollout, [meta(), context(), token_count(counts)])
        self.scan()
        self.assertEqual(self.rows("SELECT turn_count FROM sessions"), [(1,)])
        write_records(self.rollout, [response("exact", counts)], "a")
        self.scan()
        self.assertEqual(self.rows("SELECT message_id, rollout_path FROM turns"), [("response:exact", None)])
        self.assertEqual(self.rows("SELECT turn_count, total_input_tokens FROM sessions"), [(1, 170)])

    def test_append_completes_truncated_record_and_uses_saved_context(self):
        first = response("first", usage(100, 70, 0, 8))
        partial = json.dumps(response("first", usage(100, 70, 0, 6), "2026-04-08T10:01:00Z"))
        write_records(self.rollout, [meta(), context(), first])
        with self.rollout.open("a", encoding="utf-8") as stream:
            stream.write(partial[:-10])
        self.scan()
        self.assertEqual(self.rows("SELECT lines FROM processed_files"), [(3,)])
        self.assertEqual(self.rows("SELECT output_tokens FROM turns"), [(8,)])
        with self.rollout.open("a", encoding="utf-8") as stream:
            stream.write(partial[-10:] + "\n")
        self.scan()
        self.assertEqual(self.rows("SELECT output_tokens, model FROM turns"), [(6, "gpt-6.2-sol")])
        self.assertEqual(self.rows("SELECT total_output_tokens, turn_count FROM sessions"), [(6, 1)])
        self.assertEqual(self.rows("SELECT lines FROM processed_files"), [(4,)])
        with mock.patch.object(scanner, "parse_codex_rollout", side_effect=AssertionError("unchanged rollout")):
            self.assertEqual(self.scan()["skipped"], 1)

    def test_source_scopes_both_ids_and_custom_projects_dir_scans_only_claude(self):
        self.projects.joinpath("claude.jsonl").write_text(
            _make_assistant_record(session_id="shared", message_id="response:shared") + "\n",
            encoding="utf-8")
        write_records(self.rollout, [meta(), context(), response("shared", usage(400, 200, 0, 10))])
        self.scan(projects_dir=self.projects)
        self.assertEqual(self.rows("SELECT source, turn_count FROM sessions"), [("claude", 1)])
        self.scan()
        self.assertEqual(self.rows("SELECT source, session_id, total_input_tokens FROM sessions ORDER BY source"),
                         [("claude", "shared", 100), ("codex", "shared", 200)])
        self.assertEqual(self.rows("SELECT source, message_id FROM turns ORDER BY source"),
                         [("claude", "response:shared"), ("codex", "response:shared")])

    def test_thread_identity_and_latest_codex_model(self):
        write_records(self.rollout, [meta("child"), context(), response("one", usage(10, 0, 0, 1),
                                                                       thread_id="child")])
        self.scan()
        write_records(self.rollout, [context("gpt-6.2-astra", turn_id="second"),
                                    response("two", usage(10, 0, 0, 1), "2026-04-08T10:01:00Z",
                                             turn_id="second", thread_id="child")], "a")
        self.scan()
        self.assertEqual(self.rows("SELECT session_id, model, turn_count FROM sessions"),
                         [("child", "gpt-6.2-astra", 2)])
        self.assertEqual(self.rows("SELECT DISTINCT model FROM turns ORDER BY model"),
                         [("gpt-6.2-astra",), ("gpt-6.2-sol",)])

    def test_cli_mixed_sources_and_request_tiers(self):
        now = datetime.now(timezone.utc).isoformat()
        self.projects.joinpath("claude.jsonl").write_text(
            _make_assistant_record(model="claude-sonnet-5", timestamp=now, input_tokens=1_000_000,
                                   output_tokens=0, cache_read=0, cache_creation=0) + "\n",
            encoding="utf-8")
        write_records(self.rollout, [
            meta(timestamp=now), context(),
            response("short", usage(272_000, 170_000, 2000, 10_000), now),
            response("long", usage(272_001, 170_001, 2000, 10_000), now),
            context("gpt-5.2-codex", "legacy"),
            response("legacy", usage(300_000, 100_000, 0, 50_000), now, turn_id="legacy"),
            context("gpt-synthetic-unpriced", "unpriced"),
            response("unpriced", usage(200, 0, 0, 1), now, turn_id="unpriced"),
        ])
        self.scan()
        with closing(scanner.get_db(self.db)) as conn:
            by_model, by_day = cli.usage_breakdown(conn)
            self.assertAlmostEqual(dict(by_model)[("gpt-6.2-sol", "codex")]["cost"], 0.9160002)
            self.assertAlmostEqual(dict(by_model)[("gpt-5.2-codex", "codex")]["cost"], 1.0675)
            self.assertAlmostEqual(sum(r["cost"] for r in by_day.values()), 3.9835002)
        for command in ("today", "week", "stats"):
            with self.subTest(command=command):
                result = subprocess.run(
                    [sys.executable, "cli.py", command],
                    cwd=Path(__file__).resolve().parents[1],
                    env={**os.environ, "CLAUDE_USAGE_DB": str(self.db), "PYTHONIOENCODING": "utf-8"},
                    capture_output=True, encoding="utf-8", check=True, timeout=15)
                self.assertRegex(result.stdout, r"gpt-6\.2-sol[^\n]*turns=2[^\n]*\$0\.9160")
                self.assertRegex(result.stdout, r"claude-sonnet-5[^\n]*\$2\.0000")
                self.assertRegex(result.stdout, r"gpt-5\.2-codex[^\n]*cost=\$1\.0675")
                self.assertRegex(result.stdout, r"gpt-synthetic-unpriced[^\n]*cost=n/a")
                self.assertIn("$3.9835", result.stdout)

    def test_migrate_v160_schema_and_keep_existing_usage_and_cursor(self):
        # Tables and indexes from the v1.6.0 scanner, before source scoping.
        with closing(scanner.get_db(self.db)) as conn:
            conn.executescript("""
                CREATE TABLE sessions (
                    session_id TEXT PRIMARY KEY, project_name TEXT, first_timestamp TEXT,
                    last_timestamp TEXT, git_branch TEXT, total_input_tokens INTEGER DEFAULT 0,
                    total_output_tokens INTEGER DEFAULT 0, total_cache_read INTEGER DEFAULT 0,
                    total_cache_creation INTEGER DEFAULT 0, total_cache_creation_1h INTEGER DEFAULT 0,
                    model TEXT, turn_count INTEGER DEFAULT 0, topic TEXT
                );
                CREATE TABLE turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, timestamp TEXT, model TEXT,
                    input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
                    cache_read_tokens INTEGER DEFAULT 0, cache_creation_tokens INTEGER DEFAULT 0,
                    cache_creation_1h_tokens INTEGER DEFAULT 0, tool_name TEXT, cwd TEXT,
                    message_id TEXT, is_subagent INTEGER DEFAULT 0, agent_id TEXT
                );
                CREATE INDEX idx_sessions_first ON sessions(first_timestamp);
                CREATE UNIQUE INDEX idx_turns_message_id
                    ON turns(message_id) WHERE message_id IS NOT NULL AND message_id != '';
                CREATE TABLE processed_files (path TEXT PRIMARY KEY, mtime REAL, lines INTEGER, size INTEGER);
                INSERT INTO processed_files VALUES ('older-file.jsonl', 123, 50, 10000);
                INSERT INTO sessions VALUES ('shared','demo/workbench','2026-04-08T10:00:00Z',
                    '2026-04-08T10:00:00Z','main',10,12,15,20,17,'claude-opus-5',1,'Example topic');
                INSERT INTO turns (session_id, timestamp, model, input_tokens, output_tokens,
                    cache_read_tokens, cache_creation_tokens, cache_creation_1h_tokens, message_id)
                    VALUES ('shared','2026-04-08T10:00:00Z','claude-opus-5',10,12,15,20,17,'response:shared');
            """)
            scanner.init_db(conn)
            scanner.init_db(conn)
        write_records(self.rollout, [meta(), context(), response("shared", usage(400, 200, 0, 10))])
        self.scan()
        self.assertEqual(self.rows("SELECT source, total_cache_creation_1h, turn_count, topic "
                                   "FROM sessions ORDER BY source"), [
            ("claude", 17, 1, "Example topic"), ("codex", 0, 1, None),
        ])
        self.assertEqual(self.rows("SELECT mtime, lines, size FROM processed_files "
                                   "WHERE path = 'older-file.jsonl'"), [(123, 50, 10000)])
