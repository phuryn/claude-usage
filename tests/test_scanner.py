"""Tests for scanner.py - JSONL parsing, DB operations, and scanning."""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scanner import (
    get_db, init_db, project_name_from_cwd, parse_jsonl_file,
    aggregate_sessions, upsert_sessions, insert_turns, scan,
    _backfill_topics, _backfill_cache_1h, _ensure_column, _meta_get, _meta_set,
)


class TestProjectNameFromCwd(unittest.TestCase):
    def test_two_components(self):
        self.assertEqual(project_name_from_cwd("/home/user/myproject"), "user/myproject")

    def test_deep_path(self):
        self.assertEqual(project_name_from_cwd("/a/b/c/d"), "c/d")

    def test_single_component(self):
        self.assertEqual(project_name_from_cwd("/root"), "/root")

    def test_windows_path(self):
        self.assertEqual(project_name_from_cwd("C:\\Users\\me\\project"), "me/project")

    def test_trailing_slash(self):
        self.assertEqual(project_name_from_cwd("/home/user/project/"), "user/project")

    def test_empty_string(self):
        self.assertEqual(project_name_from_cwd(""), "unknown")

    def test_none(self):
        self.assertEqual(project_name_from_cwd(None), "unknown")


def _make_assistant_record(session_id="sess-1", model="claude-sonnet-4-6",
                           input_tokens=100, output_tokens=50,
                           cache_read=10, cache_creation=5,
                           timestamp="2026-04-08T10:00:00Z",
                           cwd="/home/user/project",
                           message_id=""):
    msg = {
        "model": model,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_creation,
        },
        "content": [],
    }
    if message_id:
        msg["id"] = message_id
    return json.dumps({
        "type": "assistant",
        "sessionId": session_id,
        "timestamp": timestamp,
        "cwd": cwd,
        "message": msg,
    })


def _make_user_record(session_id="sess-1", timestamp="2026-04-08T09:59:00Z",
                      cwd="/home/user/project"):
    return json.dumps({
        "type": "user",
        "sessionId": session_id,
        "timestamp": timestamp,
        "cwd": cwd,
    })


def _make_user_record_with_text(session_id="sess-1", text="Please fix the bug",
                                timestamp="2026-04-08T09:59:00Z",
                                cwd="/home/user/project"):
    return json.dumps({
        "type": "user",
        "sessionId": session_id,
        "timestamp": timestamp,
        "cwd": cwd,
        "message": {"content": [{"type": "text", "text": text}]},
    })


def _make_custom_title_record(session_id="sess-1", title="Custom Topic"):
    return json.dumps({
        "type": "custom-title",
        "sessionId": session_id,
        "customTitle": title,
    })


def _make_ai_title_record(session_id="sess-1", title="AI Topic"):
    return json.dumps({
        "type": "ai-title",
        "sessionId": session_id,
        "aiTitle": title,
    })


class TestParseJsonlFile(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def _write_jsonl(self, filename, lines):
        path = os.path.join(self.tmpdir, filename)
        with open(path, "w") as f:
            for line in lines:
                f.write(line + "\n")
        return path

    def test_basic_parsing(self):
        path = self._write_jsonl("test.jsonl", [
            _make_user_record(),
            _make_assistant_record(),
        ])
        metas, turns, _, line_count = parse_jsonl_file(path)
        self.assertEqual(len(metas), 1)
        self.assertEqual(len(turns), 1)
        self.assertEqual(metas[0]["session_id"], "sess-1")
        self.assertEqual(turns[0]["input_tokens"], 100)
        self.assertEqual(turns[0]["output_tokens"], 50)
        self.assertEqual(line_count, 2)

    def test_skips_zero_token_records(self):
        path = self._write_jsonl("test.jsonl", [
            _make_assistant_record(input_tokens=0, output_tokens=0,
                                   cache_read=0, cache_creation=0),
        ])
        _, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(len(turns), 0)

    def test_skips_non_assistant_user_types(self):
        path = self._write_jsonl("test.jsonl", [
            json.dumps({"type": "system", "sessionId": "s1"}),
            _make_assistant_record(session_id="s1"),
        ])
        metas, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(len(turns), 1)

    def test_handles_malformed_json(self):
        path = self._write_jsonl("test.jsonl", [
            "not valid json",
            _make_assistant_record(),
        ])
        _, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(len(turns), 1)

    def test_handles_empty_file(self):
        path = self._write_jsonl("test.jsonl", [])
        metas, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(len(metas), 0)
        self.assertEqual(len(turns), 0)

    def test_multiple_sessions(self):
        path = self._write_jsonl("test.jsonl", [
            _make_assistant_record(session_id="s1"),
            _make_assistant_record(session_id="s2"),
        ])
        metas, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(len(metas), 2)
        self.assertEqual(len(turns), 2)

    def test_session_timestamps_tracked(self):
        path = self._write_jsonl("test.jsonl", [
            _make_user_record(timestamp="2026-04-08T09:00:00Z"),
            _make_assistant_record(timestamp="2026-04-08T09:05:00Z"),
            _make_assistant_record(timestamp="2026-04-08T09:10:00Z"),
        ])
        metas, _, _, _ = parse_jsonl_file(path)
        self.assertEqual(metas[0]["first_timestamp"], "2026-04-08T09:00:00Z")
        self.assertEqual(metas[0]["last_timestamp"], "2026-04-08T09:10:00Z")

    def test_tool_name_extracted(self):
        record = json.dumps({
            "type": "assistant",
            "sessionId": "s1",
            "timestamp": "2026-04-08T10:00:00Z",
            "cwd": "/tmp",
            "message": {
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 100, "output_tokens": 50,
                          "cache_read_input_tokens": 0,
                          "cache_creation_input_tokens": 0},
                "content": [{"type": "tool_use", "name": "Read"}],
            },
        })
        path = self._write_jsonl("test.jsonl", [record])
        _, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(turns[0]["tool_name"], "Read")


class TestMessageIdDedup(unittest.TestCase):
    """Test deduplication of streaming events by message.id."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def _write_jsonl(self, filename, lines):
        path = os.path.join(self.tmpdir, filename)
        with open(path, "w") as f:
            for line in lines:
                f.write(line + "\n")
        return path

    def test_streaming_events_deduped(self):
        """Multiple records with same message.id should produce one turn."""
        path = self._write_jsonl("test.jsonl", [
            # Streaming event 1: partial usage
            _make_assistant_record(message_id="msg-abc", input_tokens=50, output_tokens=10),
            # Streaming event 2: more usage (same message)
            _make_assistant_record(message_id="msg-abc", input_tokens=100, output_tokens=50),
            # Streaming event 3: final usage (same message)
            _make_assistant_record(message_id="msg-abc", input_tokens=150, output_tokens=80),
        ])
        _, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(len(turns), 1)
        # Last record wins (has final tallies)
        self.assertEqual(turns[0]["input_tokens"], 150)
        self.assertEqual(turns[0]["output_tokens"], 80)
        self.assertEqual(turns[0]["message_id"], "msg-abc")

    def test_different_message_ids_kept(self):
        """Records with different message.id are separate turns."""
        path = self._write_jsonl("test.jsonl", [
            _make_assistant_record(message_id="msg-1", input_tokens=100),
            _make_assistant_record(message_id="msg-2", input_tokens=200),
        ])
        _, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(len(turns), 2)

    def test_records_without_message_id_kept(self):
        """Records without message.id are kept as-is (no dedup)."""
        path = self._write_jsonl("test.jsonl", [
            _make_assistant_record(input_tokens=100),
            _make_assistant_record(input_tokens=200),
        ])
        _, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(len(turns), 2)

    def test_mixed_with_and_without_ids(self):
        """Mix of records with and without message.id."""
        path = self._write_jsonl("test.jsonl", [
            _make_assistant_record(message_id="msg-1", input_tokens=50),
            _make_assistant_record(message_id="msg-1", input_tokens=100),  # deduped
            _make_assistant_record(input_tokens=200),  # no id, kept
        ])
        _, turns, _, _ = parse_jsonl_file(path)
        self.assertEqual(len(turns), 2)  # 1 deduped + 1 without id
        token_sums = sorted([t["input_tokens"] for t in turns])
        self.assertEqual(token_sums, [100, 200])


class TestMessageIdDedupIntegration(unittest.TestCase):
    """Integration test: dedup across scan cycles."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.projects_dir = Path(self.tmpdir) / "projects" / "user" / "proj"
        self.projects_dir.mkdir(parents=True)
        self.db_path = Path(self.tmpdir) / "usage.db"
        self.filepath = self.projects_dir / "sess-1.jsonl"

    def test_streaming_dedup_reduces_turn_count(self):
        """3 streaming events for 2 messages should produce 2 turns."""
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           message_id="msg-1",
                                           input_tokens=50, output_tokens=20) + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           message_id="msg-1",
                                           input_tokens=100, output_tokens=50) + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           message_id="msg-2",
                                           input_tokens=200, output_tokens=100) + "\n")

        result = scan(projects_dir=self.projects_dir.parent.parent,
                      db_path=self.db_path, verbose=False)
        self.assertEqual(result["turns"], 2)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        turns = conn.execute("SELECT * FROM turns ORDER BY input_tokens").fetchall()
        self.assertEqual(len(turns), 2)
        # msg-1: last record wins (100/50), msg-2: 200/100
        self.assertEqual(turns[0]["input_tokens"], 100)
        self.assertEqual(turns[1]["input_tokens"], 200)
        # Session totals should reflect deduped values
        session = conn.execute("SELECT * FROM sessions").fetchone()
        self.assertEqual(session["total_input_tokens"], 300)  # 100 + 200
        conn.close()

    def test_cross_file_dedup_via_unique_index(self):
        """Re-scanning a file shouldn't create duplicate turns for same message_id."""
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           message_id="msg-1",
                                           input_tokens=100, output_tokens=50) + "\n")

        scan(projects_dir=self.projects_dir.parent.parent,
             db_path=self.db_path, verbose=False)

        conn = sqlite3.connect(self.db_path)
        count1 = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        self.assertEqual(count1, 1)

        # Delete processed_files to force re-scan
        conn.execute("DELETE FROM processed_files")
        conn.commit()
        conn.close()

        scan(projects_dir=self.projects_dir.parent.parent,
             db_path=self.db_path, verbose=False)

        conn = sqlite3.connect(self.db_path)
        count2 = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        conn.close()
        # Should still be 1 turn (UNIQUE index prevents duplicate)
        self.assertEqual(count2, 1)

    def test_scan_landing_mid_stream_is_corrected_by_the_next_scan(self):
        """A turn stored from partial snapshots must not stay frozen.

        Claude Code writes several records per response while it streams, and
        only the last carries the final tallies. A scan that runs before the
        response finishes stores the partial ones; the next scan reads the final
        record and has to correct the turn rather than drop it on the unique
        message_id index.
        """
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1") + "\n")
            f.write(_make_assistant_record(session_id="sess-1", message_id="msg-1",
                                           input_tokens=1200, output_tokens=10) + "\n")
            f.write(_make_assistant_record(session_id="sess-1", message_id="msg-1",
                                           input_tokens=1200, output_tokens=40) + "\n")
        # Pin mtime so the second scan sees a changed file regardless of clock
        # resolution on the runner.
        os.utime(self.filepath, (1_000_000, 1_000_000))

        scan(projects_dir=self.projects_dir.parent.parent,
             db_path=self.db_path, verbose=False)

        # The response finishes and its final record lands in the transcript.
        with open(self.filepath, "a") as f:
            f.write(_make_assistant_record(session_id="sess-1", message_id="msg-1",
                                           input_tokens=1200, output_tokens=900) + "\n")
        os.utime(self.filepath, (1_000_100, 1_000_100))

        scan(projects_dir=self.projects_dir.parent.parent,
             db_path=self.db_path, verbose=False)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        turns = conn.execute("SELECT * FROM turns").fetchall()
        self.assertEqual(len(turns), 1, "the streaming records must stay one turn")
        self.assertEqual(turns[0]["output_tokens"], 900)
        session = conn.execute("SELECT * FROM sessions").fetchone()
        self.assertEqual(session["total_output_tokens"], 900)
        conn.close()

    def test_schema_migration_adds_message_id(self):
        """Existing DBs without message_id column should be upgraded."""
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                timestamp TEXT,
                model TEXT,
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                cache_read_tokens INTEGER DEFAULT 0,
                cache_creation_tokens INTEGER DEFAULT 0,
                tool_name TEXT,
                cwd TEXT
            );
        """)
        conn.commit()
        conn.close()

        # init_db should add message_id column
        from scanner import get_db, init_db
        conn = get_db(self.db_path)
        init_db(conn)
        # Verify column exists
        row = conn.execute("PRAGMA table_info(turns)").fetchall()
        col_names = [r["name"] for r in row]
        self.assertIn("message_id", col_names)
        conn.close()


class TestAggregateSessions(unittest.TestCase):
    def test_aggregation(self):
        metas = [{"session_id": "s1", "project_name": "test",
                  "first_timestamp": "t1", "last_timestamp": "t2",
                  "git_branch": "main", "model": None}]
        turns = [
            {"session_id": "s1", "input_tokens": 100, "output_tokens": 50,
             "cache_read_tokens": 10, "cache_creation_tokens": 5, "model": "claude-sonnet-4-6"},
            {"session_id": "s1", "input_tokens": 200, "output_tokens": 100,
             "cache_read_tokens": 20, "cache_creation_tokens": 10, "model": "claude-sonnet-4-6"},
        ]
        sessions = aggregate_sessions(metas, turns)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["total_input_tokens"], 300)
        self.assertEqual(sessions[0]["total_output_tokens"], 150)
        self.assertEqual(sessions[0]["turn_count"], 2)
        self.assertEqual(sessions[0]["model"], "claude-sonnet-4-6")

    def test_empty_turns(self):
        metas = [{"session_id": "s1", "project_name": "test",
                  "first_timestamp": "t1", "last_timestamp": "t2",
                  "git_branch": "main", "model": None}]
        sessions = aggregate_sessions(metas, [])
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["total_input_tokens"], 0)
        self.assertEqual(sessions[0]["turn_count"], 0)


class TestDatabaseOperations(unittest.TestCase):
    def setUp(self):
        self.tmpfile = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmpfile.close()
        self.db_path = Path(self.tmpfile.name)
        self.conn = get_db(self.db_path)
        init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        os.unlink(self.db_path)

    def test_init_db_creates_tables(self):
        tables = self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        table_names = {r["name"] for r in tables}
        self.assertIn("sessions", table_names)
        self.assertIn("turns", table_names)
        self.assertIn("processed_files", table_names)

    def test_init_db_is_idempotent(self):
        # Running init_db twice should not error
        init_db(self.conn)
        init_db(self.conn)

    def test_upsert_new_session(self):
        sessions = [{
            "session_id": "s1", "project_name": "test",
            "first_timestamp": "2026-04-08T09:00:00Z",
            "last_timestamp": "2026-04-08T10:00:00Z",
            "git_branch": "main", "model": "claude-sonnet-4-6",
            "total_input_tokens": 1000, "total_output_tokens": 500,
            "total_cache_read": 100, "total_cache_creation": 50,
            "turn_count": 5,
        }]
        upsert_sessions(self.conn, sessions)
        row = self.conn.execute("SELECT * FROM sessions WHERE session_id = 's1'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["total_input_tokens"], 1000)
        self.assertEqual(row["turn_count"], 5)

    def test_upsert_updates_existing_session(self):
        session = {
            "session_id": "s1", "project_name": "test",
            "first_timestamp": "2026-04-08T09:00:00Z",
            "last_timestamp": "2026-04-08T10:00:00Z",
            "git_branch": "main", "model": "claude-sonnet-4-6",
            "total_input_tokens": 1000, "total_output_tokens": 500,
            "total_cache_read": 100, "total_cache_creation": 50,
            "turn_count": 5,
        }
        upsert_sessions(self.conn, [session])
        # Add more tokens
        session2 = {**session, "total_input_tokens": 200, "total_output_tokens": 100,
                    "total_cache_read": 20, "total_cache_creation": 10, "turn_count": 2}
        upsert_sessions(self.conn, [session2])
        row = self.conn.execute("SELECT * FROM sessions WHERE session_id = 's1'").fetchone()
        self.assertEqual(row["total_input_tokens"], 1200)  # 1000 + 200
        self.assertEqual(row["turn_count"], 7)  # 5 + 2

    def test_insert_turns(self):
        turns = [{
            "session_id": "s1", "timestamp": "2026-04-08T10:00:00Z",
            "model": "claude-sonnet-4-6", "input_tokens": 100,
            "output_tokens": 50, "cache_read_tokens": 10,
            "cache_creation_tokens": 5, "tool_name": "Read", "cwd": "/tmp",
        }]
        insert_turns(self.conn, turns)
        rows = self.conn.execute("SELECT * FROM turns").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model"], "claude-sonnet-4-6")


class TestScanIntegration(unittest.TestCase):
    """Integration test: create fake JSONL files and run scan()."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.projects_dir = Path(self.tmpdir) / "projects"
        self.projects_dir.mkdir()
        self.db_path = Path(self.tmpdir) / "usage.db"

    def _write_project_jsonl(self, project_name, session_id, num_turns=3):
        project_dir = self.projects_dir / project_name
        project_dir.mkdir(parents=True, exist_ok=True)
        path = project_dir / f"{session_id}.jsonl"
        with open(path, "w") as f:
            f.write(_make_user_record(session_id=session_id) + "\n")
            for i in range(num_turns):
                ts = f"2026-04-08T10:{i:02d}:00Z"
                f.write(_make_assistant_record(
                    session_id=session_id,
                    timestamp=ts,
                    input_tokens=100 * (i + 1),
                    output_tokens=50 * (i + 1),
                ) + "\n")

    def test_scan_new_files(self):
        self._write_project_jsonl("user/myproject", "sess-1", num_turns=3)
        result = scan(projects_dir=self.projects_dir, db_path=self.db_path, verbose=False)
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["turns"], 3)
        self.assertEqual(result["sessions"], 1)

    def test_scan_is_incremental(self):
        self._write_project_jsonl("user/myproject", "sess-1")
        scan(projects_dir=self.projects_dir, db_path=self.db_path, verbose=False)
        # Second scan should skip
        result = scan(projects_dir=self.projects_dir, db_path=self.db_path, verbose=False)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["new"], 0)

    def test_scan_empty_directory(self):
        result = scan(projects_dir=self.projects_dir, db_path=self.db_path, verbose=False)
        self.assertEqual(result["new"], 0)
        self.assertEqual(result["turns"], 0)

    def test_scan_multiple_files(self):
        self._write_project_jsonl("user/project-a", "sess-1", num_turns=2)
        self._write_project_jsonl("user/project-b", "sess-2", num_turns=4)
        result = scan(projects_dir=self.projects_dir, db_path=self.db_path, verbose=False)
        self.assertEqual(result["new"], 2)
        self.assertEqual(result["turns"], 6)
        self.assertEqual(result["sessions"], 2)


class TestScanIncrementalUpdate(unittest.TestCase):
    """Test that updating a file only processes new lines (no double reads)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.projects_dir = Path(self.tmpdir) / "projects" / "user" / "proj"
        self.projects_dir.mkdir(parents=True)
        self.db_path = Path(self.tmpdir) / "usage.db"
        self.filepath = self.projects_dir / "sess-1.jsonl"

    def _write_initial(self):
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1",
                                      timestamp="2026-04-08T09:00:00Z") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:01:00Z",
                                           input_tokens=100, output_tokens=50) + "\n")

    def _append_turns(self):
        # Ensure mtime visibly changes (filesystem resolution can be ~10ms)
        import time
        time.sleep(0.05)
        with open(self.filepath, "a") as f:
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:05:00Z",
                                           input_tokens=200, output_tokens=100) + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:10:00Z",
                                           input_tokens=300, output_tokens=150) + "\n")

    def test_no_duplicate_turns_on_update(self):
        """Growing a file must add only new turns, not re-insert old ones."""
        self._write_initial()
        scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        self._append_turns()
        result = scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        self.assertEqual(result["updated"], 1)
        self.assertEqual(result["turns"], 2)  # only the 2 new turns

        conn = sqlite3.connect(self.db_path)
        total_turns = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        conn.close()
        self.assertEqual(total_turns, 3)  # 1 original + 2 new

    def test_token_counts_accumulate_correctly(self):
        """Session totals should reflect all turns, not double-count."""
        self._write_initial()
        scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        self._append_turns()
        scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        session = conn.execute("SELECT * FROM sessions WHERE session_id = 'sess-1'").fetchone()
        conn.close()
        # 100 + 200 + 300 = 600
        self.assertEqual(session["total_input_tokens"], 600)
        # 50 + 100 + 150 = 300
        self.assertEqual(session["total_output_tokens"], 300)
        self.assertEqual(session["turn_count"], 3)

    def test_session_timestamp_updated(self):
        """Last timestamp should advance after file grows."""
        self._write_initial()
        scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        self._append_turns()
        scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        session = conn.execute("SELECT * FROM sessions WHERE session_id = 'sess-1'").fetchone()
        conn.close()
        self.assertEqual(session["last_timestamp"], "2026-04-08T09:10:00Z")

    def test_new_session_first_timestamp_uses_earliest(self):
        """A brand-new session discovered during an incremental scan with
        non-monotonic timestamps must record the EARLIEST timestamp as
        first_timestamp. Regression for the incremental branch only tracking
        last_timestamp (parse_jsonl_file already tracked both)."""
        self._write_initial()
        scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        # Append two records for a NEW session 'sess-2' with timestamps in
        # reverse order — later one observed first, earlier one second.
        import time
        time.sleep(0.05)
        with open(self.filepath, "a") as f:
            f.write(_make_assistant_record(session_id="sess-2",
                                           timestamp="2026-04-08T10:05:00Z",
                                           input_tokens=50, output_tokens=25,
                                           message_id="msg-new-2-late") + "\n")
            f.write(_make_assistant_record(session_id="sess-2",
                                           timestamp="2026-04-08T09:55:00Z",
                                           input_tokens=70, output_tokens=35,
                                           message_id="msg-new-2-early") + "\n")
        scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        sess2 = conn.execute("SELECT * FROM sessions WHERE session_id = 'sess-2'").fetchone()
        conn.close()
        self.assertEqual(sess2["first_timestamp"], "2026-04-08T09:55:00Z")
        self.assertEqual(sess2["last_timestamp"],  "2026-04-08T10:05:00Z")

    def test_mtime_change_without_growth_skipped(self):
        """If mtime changes but line count doesn't grow, skip the file."""
        self._write_initial()
        scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        # Touch the file (change mtime) without adding content
        import time
        time.sleep(0.05)
        os.utime(self.filepath, None)

        result = scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["updated"], 0)
        self.assertEqual(result["turns"], 0)


class TestCrossFileSessionTotals(unittest.TestCase):
    """Test that session totals are correct when the same session spans multiple files."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.projects_dir = Path(self.tmpdir) / "projects" / "user" / "proj"
        self.projects_dir.mkdir(parents=True)
        self.db_path = Path(self.tmpdir) / "usage.db"

    def test_session_across_files_not_inflated(self):
        """Same session in 2 files with duplicate message_ids should not inflate totals."""
        # File 1: message msg-1 with 100 input
        f1 = self.projects_dir / "file1.jsonl"
        with open(f1, "w") as f:
            f.write(_make_user_record(session_id="sess-1") + "\n")
            f.write(_make_assistant_record(session_id="sess-1", message_id="msg-1",
                                           input_tokens=100, output_tokens=50,
                                           cache_read=0, cache_creation=0) + "\n")

        # File 2: same message msg-1 (duplicate) + new message msg-2
        f2 = self.projects_dir / "file2.jsonl"
        with open(f2, "w") as f:
            f.write(_make_user_record(session_id="sess-1") + "\n")
            f.write(_make_assistant_record(session_id="sess-1", message_id="msg-1",
                                           input_tokens=100, output_tokens=50,
                                           cache_read=0, cache_creation=0) + "\n")
            f.write(_make_assistant_record(session_id="sess-1", message_id="msg-2",
                                           input_tokens=200, output_tokens=100,
                                           cache_read=0, cache_creation=0) + "\n")

        scan(projects_dir=self.projects_dir.parent.parent, db_path=self.db_path, verbose=False)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Turns table should have 2 turns (msg-1 deduped across files)
        turns = conn.execute("SELECT COUNT(*) as c FROM turns").fetchone()["c"]
        self.assertEqual(turns, 2)

        # Session totals should match turns table, not be inflated
        session = conn.execute("SELECT * FROM sessions WHERE session_id = 'sess-1'").fetchone()
        self.assertEqual(session["total_input_tokens"], 300)  # 100 + 200
        self.assertEqual(session["total_output_tokens"], 150)  # 50 + 100
        self.assertEqual(session["turn_count"], 2)
        conn.close()


class TestParseJsonlFileLineCount(unittest.TestCase):
    """Test that parse_jsonl_file returns correct line count."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def test_line_count_matches_file(self):
        path = os.path.join(self.tmpdir, "test.jsonl")
        with open(path, "w") as f:
            f.write(_make_user_record() + "\n")
            f.write(_make_assistant_record() + "\n")
            f.write(_make_assistant_record(timestamp="2026-04-08T10:01:00Z") + "\n")
        _, _, _, line_count = parse_jsonl_file(path)
        self.assertEqual(line_count, 3)

    def test_empty_file_returns_zero(self):
        path = os.path.join(self.tmpdir, "empty.jsonl")
        with open(path, "w") as f:
            pass
        _, _, _, line_count = parse_jsonl_file(path)
        self.assertEqual(line_count, 0)


class TestSessionTopic(unittest.TestCase):
    """Topic extraction from custom-title / ai-title records (#147)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def _write_jsonl(self, lines):
        path = os.path.join(self.tmpdir, "t.jsonl")
        with open(path, "w") as f:
            for line in lines:
                f.write(line + "\n")
        return path

    def test_custom_title_sets_topic(self):
        path = self._write_jsonl([
            _make_user_record(),
            _make_assistant_record(),
            _make_custom_title_record(title="Ship the release"),
        ])
        metas, _, _, _ = parse_jsonl_file(path)
        self.assertEqual(metas[0]["topic"], "Ship the release")

    def test_ai_title_used_when_no_custom(self):
        path = self._write_jsonl([
            _make_assistant_record(),
            _make_ai_title_record(title="Debug the crash"),
        ])
        metas, _, _, _ = parse_jsonl_file(path)
        self.assertEqual(metas[0]["topic"], "Debug the crash")

    def test_custom_title_wins_when_it_comes_after_ai_title(self):
        path = self._write_jsonl([
            _make_assistant_record(),
            _make_ai_title_record(title="AI guess"),
            _make_custom_title_record(title="User label"),
        ])
        metas, _, _, _ = parse_jsonl_file(path)
        self.assertEqual(metas[0]["topic"], "User label")

    def test_custom_title_not_overridden_by_later_ai_title(self):
        path = self._write_jsonl([
            _make_assistant_record(),
            _make_custom_title_record(title="User label"),
            _make_ai_title_record(title="AI guess"),
        ])
        metas, _, _, _ = parse_jsonl_file(path)
        self.assertEqual(metas[0]["topic"], "User label")

    def test_no_title_record_leaves_topic_empty(self):
        # No fallback to the first user message, even when its text is present
        # (#147) — an untitled session gets an empty Topic column, not the prompt.
        path = self._write_jsonl([
            _make_user_record_with_text(text="Please fix the login bug"),
            _make_assistant_record(),
        ])
        metas, _, _, _ = parse_jsonl_file(path)
        self.assertIsNone(metas[0]["topic"])


class TestProjectNameFromTitleFirstSession(unittest.TestCase):
    """A session renamed with /rename starts its JSONL with a custom-title
    record that carries no cwd. The project must still come from the first
    record that has one, not stay "unknown" forever."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def _write_jsonl(self, lines):
        path = os.path.join(self.tmpdir, "t.jsonl")
        with open(path, "w") as f:
            for line in lines:
                f.write(line + "\n")
        return path

    def test_title_record_first_then_cwd_from_user_record(self):
        path = self._write_jsonl([
            _make_custom_title_record(title="Netomat-internal-net"),
            _make_user_record(cwd="/home/user/netomat/homenet"),
            _make_assistant_record(cwd="/home/user/netomat/homenet"),
        ])
        metas, _, _, _ = parse_jsonl_file(path)
        self.assertEqual(metas[0]["project_name"], "netomat/homenet")
        self.assertEqual(metas[0]["topic"], "Netomat-internal-net")

    def test_ai_title_first_then_cwd_from_assistant_record(self):
        path = self._write_jsonl([
            _make_ai_title_record(title="guess"),
            _make_assistant_record(cwd="/home/user/clients/bbip"),
        ])
        metas, _, _, _ = parse_jsonl_file(path)
        self.assertEqual(metas[0]["project_name"], "clients/bbip")

    def test_first_cwd_wins_over_later_different_cwd(self):
        path = self._write_jsonl([
            _make_custom_title_record(title="t"),
            _make_user_record(cwd="/home/user/first/proj"),
            _make_assistant_record(cwd="/home/user/other/dir"),
        ])
        metas, _, _, _ = parse_jsonl_file(path)
        self.assertEqual(metas[0]["project_name"], "first/proj")

    def test_scan_backfills_unknown_row_on_incremental_rescan(self):
        # First scan sees only the title record + a cwd-less user record, so the
        # row is stored as "unknown". The next chunk carries a cwd; the UPDATE
        # path must fill the project in instead of keeping "unknown".
        import time
        projects_dir = Path(self.tmpdir) / "projects" / "user" / "proj"
        projects_dir.mkdir(parents=True)
        db_path = Path(self.tmpdir) / "usage.db"
        filepath = projects_dir / "sess-1.jsonl"
        with open(filepath, "w") as f:
            f.write(_make_custom_title_record(title="t") + "\n")
            f.write(_make_assistant_record(cwd="", timestamp="2026-04-08T09:00:00Z") + "\n")
        scan(projects_dir=projects_dir.parent.parent, db_path=db_path, verbose=False)
        conn = sqlite3.connect(db_path)
        self.assertEqual(conn.execute("SELECT project_name FROM sessions").fetchone()[0], "unknown")
        conn.close()

        time.sleep(0.05)
        with open(filepath, "a") as f:
            f.write(_make_assistant_record(cwd="/home/user/real/proj",
                                           timestamp="2026-04-08T09:01:00Z",
                                           message_id="msg-2") + "\n")
        scan(projects_dir=projects_dir.parent.parent, db_path=db_path, verbose=False)
        conn = sqlite3.connect(db_path)
        self.assertEqual(conn.execute("SELECT project_name FROM sessions").fetchone()[0], "real/proj")
        conn.close()


class TestSessionTopicScan(unittest.TestCase):
    """Topic persistence through scan(): DB write, incremental capture, and the
    no-phantom-row guard (#147)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.projects_dir = Path(self.tmpdir) / "projects" / "user" / "proj"
        self.projects_dir.mkdir(parents=True)
        self.db_path = Path(self.tmpdir) / "usage.db"
        self.filepath = self.projects_dir / "sess-1.jsonl"

    def _scan(self):
        return scan(projects_dir=self.projects_dir.parent.parent,
                    db_path=self.db_path, verbose=False)

    def _topic(self, session_id="sess-1"):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT topic FROM sessions WHERE session_id = ?",
                           (session_id,)).fetchone()
        conn.close()
        return row["topic"] if row else "<<no row>>"

    def test_topic_persisted_to_db(self):
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1",
                                      timestamp="2026-04-08T09:00:00Z") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:01:00Z") + "\n")
            f.write(_make_custom_title_record(session_id="sess-1",
                                              title="Release day") + "\n")
        self._scan()
        self.assertEqual(self._topic(), "Release day")

    def test_topic_captured_when_title_arrives_in_later_scan(self):
        # First scan: turns only, no title -> empty. Claude Code appends the
        # ai-title later; the incremental rescan must pick it up via the UPDATE
        # path. Regression guard for the phantom-INSERT change.
        import time
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1",
                                      timestamp="2026-04-08T09:00:00Z") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:01:00Z") + "\n")
        self._scan()
        self.assertIsNone(self._topic())

        time.sleep(0.05)
        with open(self.filepath, "a") as f:
            f.write(_make_ai_title_record(session_id="sess-1",
                                          title="Generated title") + "\n")
        self._scan()
        self.assertEqual(self._topic(), "Generated title")

    def test_topic_preserved_when_later_scan_has_no_title(self):
        import time
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1",
                                      timestamp="2026-04-08T09:00:00Z") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:01:00Z") + "\n")
            f.write(_make_custom_title_record(session_id="sess-1",
                                              title="Keep me") + "\n")
        self._scan()
        self.assertEqual(self._topic(), "Keep me")

        time.sleep(0.05)
        with open(self.filepath, "a") as f:
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:05:00Z",
                                           input_tokens=200, output_tokens=100) + "\n")
        self._scan()
        # A later, title-less rescan must not wipe the stored topic.
        self.assertEqual(self._topic(), "Keep me")

    def test_title_only_session_creates_no_phantom_row(self):
        # A record stream with a title but no turns for that session must not
        # INSERT a token-less phantom row.
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1",
                                      timestamp="2026-04-08T09:00:00Z") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:01:00Z") + "\n")
            f.write(_make_custom_title_record(session_id="ghost",
                                              title="Orphan") + "\n")
        self._scan()
        self.assertEqual(self._topic("ghost"), "<<no row>>")  # no phantom row
        self.assertIsNone(self._topic("sess-1"))  # real session, just no title


class TestTopicBackfill(unittest.TestCase):
    """One-time backfill of topics for DBs that predate topic support (#147)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.projects_dir = Path(self.tmpdir) / "projects" / "user" / "proj"
        self.projects_dir.mkdir(parents=True)
        self.db_path = Path(self.tmpdir) / "usage.db"
        self.filepath = self.projects_dir / "sess-1.jsonl"

    def _scan(self):
        return scan(projects_dir=self.projects_dir.parent.parent,
                    db_path=self.db_path, verbose=False)

    def _row(self, session_id="sess-1"):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM sessions WHERE session_id = ?",
                           (session_id,)).fetchone()
        conn.close()
        return row

    def _reset_for_backfill(self):
        """Simulate a not-yet-backfilled DB: clear the captured topic and the
        one-time 'done' marker so the next scan re-runs the backfill."""
        conn = get_db(self.db_path)
        conn.execute("UPDATE sessions SET topic = NULL WHERE session_id = 'sess-1'")
        conn.execute("DELETE FROM schema_meta WHERE key = 'topic_backfill_done'")
        conn.commit()
        conn.close()

    def test_backfill_fills_topic_from_already_processed_file(self):
        # A file with a title record is fully scanned, then we simulate the
        # pre-topic state (topic NULL, flag armed). The file is unchanged, so the
        # incremental scan skips it — only the backfill can refill the topic.
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1",
                                      timestamp="2026-04-08T09:00:00Z") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:01:00Z") + "\n")
            f.write(_make_custom_title_record(session_id="sess-1",
                                              title="Backfilled topic") + "\n")
        self._scan()
        self._reset_for_backfill()

        result = self._scan()  # file unchanged -> skipped, but backfill runs
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(self._row()["topic"], "Backfilled topic")

    def test_backfill_runs_only_once(self):
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1",
                                      timestamp="2026-04-08T09:00:00Z") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:01:00Z") + "\n")
            f.write(_make_ai_title_record(session_id="sess-1",
                                          title="Only once") + "\n")
        self._scan()
        self._reset_for_backfill()
        self._scan()  # backfill fires, records 'done'
        self.assertEqual(self._row()["topic"], "Only once")

        # The one-time backfill is now recorded as done.
        conn = get_db(self.db_path)
        self.assertEqual(_meta_get(conn, "topic_backfill_done"), "1")
        # Null the topic WITHOUT clearing the marker: a later scan must not
        # refill it (the one-time backfill already ran).
        conn.execute("UPDATE sessions SET topic = NULL WHERE session_id = 'sess-1'")
        conn.commit()
        conn.close()
        self._scan()
        self.assertIsNone(self._row()["topic"])

    def test_backfill_does_not_touch_token_totals(self):
        with open(self.filepath, "w") as f:
            f.write(_make_user_record(session_id="sess-1",
                                      timestamp="2026-04-08T09:00:00Z") + "\n")
            f.write(_make_assistant_record(session_id="sess-1",
                                           timestamp="2026-04-08T09:01:00Z",
                                           input_tokens=100, output_tokens=50) + "\n")
            f.write(_make_custom_title_record(session_id="sess-1",
                                              title="No drift") + "\n")
        self._scan()
        before = self._row()
        self._reset_for_backfill()
        self._scan()
        after = self._row()
        self.assertEqual(after["topic"], "No drift")
        # Tokens / turn count unchanged: backfill only reads title records.
        self.assertEqual(after["total_input_tokens"], before["total_input_tokens"])
        self.assertEqual(after["total_output_tokens"], before["total_output_tokens"])
        self.assertEqual(after["turn_count"], before["turn_count"])

    def test_backfill_unit_updates_only_sessions_missing_a_topic(self):
        # Direct unit test: a session that already has a topic is not clobbered.
        conn = get_db(self.db_path)
        init_db(conn)
        conn.execute("INSERT INTO sessions (session_id, topic) VALUES ('keep', 'existing')")
        conn.execute("INSERT INTO sessions (session_id, topic) VALUES ('fill', NULL)")
        conn.commit()
        path = str(self.filepath)
        with open(path, "w") as f:
            f.write(_make_custom_title_record(session_id="keep", title="SHOULD NOT WIN") + "\n")
            f.write(_make_ai_title_record(session_id="fill", title="filled") + "\n")
        filled = _backfill_topics(conn, [path])
        self.assertEqual(filled, 1)  # only 'fill' needed a topic
        self.assertEqual(conn.execute("SELECT topic FROM sessions WHERE session_id='keep'").fetchone()[0], "existing")
        self.assertEqual(conn.execute("SELECT topic FROM sessions WHERE session_id='fill'").fetchone()[0], "filled")
        conn.close()


def _make_split_record(message_id, cache_5m, cache_1h, output_tokens=50,
                       session_id="sess-1", timestamp="2026-11-20T10:00:00Z",
                       model="claude-opus-5-5"):
    """An assistant record whose usage splits cache writes by TTL, as Claude
    Code logs them (usage.cache_creation.ephemeral_5m/1h_input_tokens)."""
    return json.dumps({
        "type": "assistant",
        "sessionId": session_id,
        "timestamp": timestamp,
        "cwd": "/home/user/project",
        "message": {
            "id": message_id,
            "model": model,
            "usage": {
                "input_tokens": 10,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": 1000,
                "cache_creation_input_tokens": cache_5m + cache_1h,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": cache_5m,
                    "ephemeral_1h_input_tokens": cache_1h,
                },
            },
            "content": [],
        },
    })


class TestCache1hSplit(unittest.TestCase):
    """#162: the 1-hour share of cache writes is stored per turn and per
    session, kept current when a streamed message is re-read (#169), and
    backfilled once for turns stored before the column existed."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.projects_dir = Path(self.tmpdir) / "projects" / "user" / "proj"
        self.projects_dir.mkdir(parents=True)
        self.db_path = Path(self.tmpdir) / "usage.db"
        self.filepath = self.projects_dir / "sess-1.jsonl"

    def _write(self, lines, mode="w"):
        with open(self.filepath, mode) as f:
            for line in lines:
                f.write(line + "\n")
        # Make sure an append is seen as a change even on coarse mtime clocks.
        st = os.stat(self.filepath)
        os.utime(self.filepath, (st.st_atime, st.st_mtime + 5))

    def _scan(self):
        return scan(projects_dir=self.projects_dir.parent.parent,
                    db_path=self.db_path, verbose=False)

    def _query(self, sql, *args):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql, args).fetchall()
        conn.close()
        return rows

    def _session(self):
        return self._query("SELECT * FROM sessions WHERE session_id = 'sess-1'")[0]

    def test_scan_stores_split_on_turn_and_session(self):
        self._write([_make_split_record("msg-1", cache_5m=200, cache_1h=800)])
        self._scan()
        turn = self._query("SELECT * FROM turns WHERE message_id = 'msg-1'")[0]
        self.assertEqual(turn["cache_creation_tokens"], 1000)
        self.assertEqual(turn["cache_creation_1h_tokens"], 800)
        self.assertEqual(self._session()["total_cache_creation_1h"], 800)

    def test_incremental_append_adds_to_session_split(self):
        self._write([_make_split_record("msg-1", cache_5m=200, cache_1h=800)])
        self._scan()
        self._write([_make_split_record("msg-2", cache_5m=0, cache_1h=300,
                                        timestamp="2026-11-20T10:05:00Z")], mode="a")
        result = self._scan()
        self.assertEqual(result["updated"], 1)
        self.assertEqual(self._session()["total_cache_creation_1h"], 1100)

    def test_reread_of_streamed_message_updates_split(self):
        # The first scan sees only a partial streaming record; the final record
        # for the same message arrives later with more output and the split.
        self._write([_make_split_record("msg-1", cache_5m=1000, cache_1h=0, output_tokens=1)])
        self._scan()
        self._write([_make_split_record("msg-1", cache_5m=200, cache_1h=800, output_tokens=50)],
                    mode="a")
        self._scan()
        turns = self._query("SELECT * FROM turns")
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["output_tokens"], 50)
        self.assertEqual(turns[0]["cache_creation_1h_tokens"], 800)
        session = self._session()
        self.assertEqual(session["total_output_tokens"], 50)
        self.assertEqual(session["total_cache_creation_1h"], 800)

    def _reset_for_backfill(self):
        """Simulate a DB scanned before the split existed: the column reads 0
        and the one-time marker is armed again."""
        conn = get_db(self.db_path)
        conn.execute("UPDATE turns SET cache_creation_1h_tokens = 0")
        conn.execute("UPDATE sessions SET total_cache_creation_1h = 0")
        conn.execute("DELETE FROM schema_meta WHERE key = 'cache_1h_backfill_done'")
        conn.commit()
        conn.close()

    def test_backfill_fills_split_from_already_processed_file(self):
        self._write([
            _make_split_record("msg-1", cache_5m=1000, cache_1h=0, output_tokens=1),
            _make_split_record("msg-1", cache_5m=200, cache_1h=800, output_tokens=50),
            _make_split_record("msg-2", cache_5m=100, cache_1h=0,
                               timestamp="2026-11-20T10:05:00Z"),
        ])
        self._scan()
        before = self._session()
        self._reset_for_backfill()

        result = self._scan()  # file unchanged -> skipped, but the backfill runs
        self.assertEqual(result["skipped"], 1)
        # The last record of msg-1 wins, as in the main parse.
        turn = self._query("SELECT * FROM turns WHERE message_id = 'msg-1'")[0]
        self.assertEqual(turn["cache_creation_1h_tokens"], 800)
        after = self._session()
        self.assertEqual(after["total_cache_creation_1h"], 800)
        # Nothing else moved.
        for col in ("total_input_tokens", "total_output_tokens", "total_cache_read",
                    "total_cache_creation", "turn_count"):
            self.assertEqual(after[col], before[col], col)

        conn = get_db(self.db_path)
        self.assertEqual(_meta_get(conn, "cache_1h_backfill_done"), "1")
        conn.close()

    def test_backfill_runs_only_once(self):
        self._write([_make_split_record("msg-1", cache_5m=200, cache_1h=800)])
        self._scan()
        self._reset_for_backfill()
        self._scan()
        conn = get_db(self.db_path)
        conn.execute("UPDATE turns SET cache_creation_1h_tokens = 0")
        conn.commit()
        conn.close()
        self._scan()  # marker set: no second backfill
        turn = self._query("SELECT * FROM turns WHERE message_id = 'msg-1'")[0]
        self.assertEqual(turn["cache_creation_1h_tokens"], 0)

    def test_backfill_clamps_to_cache_writes_and_skips_fresh_db(self):
        conn = get_db(self.db_path)
        init_db(conn)
        # Fresh DB: nothing to backfill, and the files aren't even read.
        self.assertEqual(_backfill_cache_1h(conn, [str(self.filepath)]), 0)
        insert_turns(conn, [{
            "session_id": "sess-1", "timestamp": "2026-11-20T10:00:00Z",
            "model": "claude-opus-5-5", "input_tokens": 10, "output_tokens": 50,
            "cache_read_tokens": 0, "cache_creation_tokens": 500,
            "tool_name": None, "cwd": "/tmp", "message_id": "msg-1",
        }])
        conn.commit()
        # A record claiming more 1-hour tokens than the stored turn's writes.
        self._write([_make_split_record("msg-1", cache_5m=0, cache_1h=900)])
        self.assertEqual(_backfill_cache_1h(conn, [str(self.filepath)]), 1)
        value = conn.execute(
            "SELECT cache_creation_1h_tokens FROM turns WHERE message_id = 'msg-1'").fetchone()[0]
        conn.close()
        self.assertEqual(value, 500)


class TestRepairUnknownProjects(unittest.TestCase):
    """Sessions an older build stored as project 'unknown' are renamed from
    their turns' cwd on the next scan, with no file re-read."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = Path(self.tmpdir) / "usage.db"
        conn = get_db(self.db_path)
        init_db(conn)
        for sid in ("s-fixable", "s-no-cwd", "s-named"):
            upsert_sessions(conn, [{
                "session_id": sid,
                "project_name": "user/kept" if sid == "s-named" else "unknown",
                "first_timestamp": "2026-11-20T09:00:00Z",
                "last_timestamp": "2026-11-20T10:00:00Z",
                "git_branch": "", "model": "claude-opus-5-5",
                "total_input_tokens": 0, "total_output_tokens": 0,
                "total_cache_read": 0, "total_cache_creation": 0, "turn_count": 0,
            }])
        insert_turns(conn, [
            {"session_id": "s-fixable", "timestamp": "2026-11-20T09:30:00Z",
             "model": "claude-opus-5-5", "input_tokens": 1, "output_tokens": 1,
             "cache_read_tokens": 0, "cache_creation_tokens": 0, "tool_name": None,
             "cwd": "/home/user/later", "message_id": "m2"},
            {"session_id": "s-fixable", "timestamp": "2026-11-20T09:10:00Z",
             "model": "claude-opus-5-5", "input_tokens": 1, "output_tokens": 1,
             "cache_read_tokens": 0, "cache_creation_tokens": 0, "tool_name": None,
             "cwd": "/home/user/first", "message_id": "m1"},
            {"session_id": "s-no-cwd", "timestamp": "2026-11-20T09:10:00Z",
             "model": "claude-opus-5-5", "input_tokens": 1, "output_tokens": 1,
             "cache_read_tokens": 0, "cache_creation_tokens": 0, "tool_name": None,
             "cwd": "", "message_id": "m3"},
        ])
        conn.commit()
        conn.close()

    def test_scan_renames_unknown_sessions_from_earliest_turn_cwd(self):
        empty = Path(self.tmpdir) / "projects"
        empty.mkdir()
        scan(projects_dir=empty, db_path=self.db_path, verbose=False)
        conn = sqlite3.connect(self.db_path)
        names = dict(conn.execute("SELECT session_id, project_name FROM sessions"))
        conn.close()
        self.assertEqual(names["s-fixable"], "user/first")
        self.assertEqual(names["s-no-cwd"], "unknown")   # nothing to go on
        self.assertEqual(names["s-named"], "user/kept")  # never touched


class TestScanFileBoundaries(unittest.TestCase):
    def test_scan_leaves_newline_appended_after_eof_for_next_scan(self):
        from scanner import _complete_lines

        for incremental in (False, True):
            with self.subTest(incremental=incremental), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                transcript = root / "session.jsonl"
                db = root / "usage.db"
                first = _make_assistant_record(input_tokens=100) + "\n"
                second = _make_assistant_record(input_tokens=200)
                third = _make_assistant_record(input_tokens=300) + "\n"
                transcript.write_bytes(first.encode("utf-8"))

                def scan_fixture():
                    return scan(projects_dirs=[root], db_path=db, verbose=False)

                if incremental:
                    scan_fixture()
                with transcript.open("ab") as writer:
                    writer.write(second.encode("utf-8"))

                def append_after_yield(stream):
                    for number, line in _complete_lines(stream):
                        yield number, line
                        if not line.endswith("\n"):
                            # The parser consumed the EOF record. The writer now terminates it.
                            with transcript.open("ab") as writer:
                                writer.write(b"\n")

                # The unseeded scan uses parse_jsonl_file. The seeded scan resumes its cursor.
                with mock.patch("scanner._complete_lines", side_effect=append_after_yield):
                    scan_fixture()
                self.assertEqual(transcript.read_bytes(), (first + second + "\n").encode("utf-8"))

                conn = get_db(db)
                try:
                    cursor = conn.execute("SELECT lines FROM processed_files").fetchone()[0]
                    with transcript.open("ab") as writer:
                        writer.write(third.encode("utf-8"))
                    scan_fixture()
                    turns = conn.execute("SELECT input_tokens FROM turns ORDER BY id").fetchall()
                    self.assertEqual([turn[0] for turn in turns], [100, 200, 300])
                    self.assertEqual(cursor, 2)
                    self.assertEqual(conn.execute("SELECT lines FROM processed_files").fetchone()[0], 3)
                    self.assertEqual(scan_fixture()["skipped"], 1)
                finally:
                    conn.close()

    def test_parse_jsonl_file_counts_complete_final_object_at_eof(self):
        with tempfile.TemporaryDirectory() as work:
            transcript = Path(work) / "session.jsonl"
            first = _make_assistant_record(message_id="first") + "\n"
            second = _make_assistant_record(message_id="second")
            for tail, expected_lines, expected_ids in (
                (second, 2, ["first", "second"]),
                (second[:-1], 1, ["first"]),
                ("[]", 1, ["first"]),
            ):
                with self.subTest(tail=expected_ids, lines=expected_lines):
                    transcript.write_bytes((first + tail).encode("utf-8"))
                    _, turns, _, line_count = parse_jsonl_file(transcript)
                    self.assertEqual(line_count, expected_lines)
                    self.assertEqual([turn["message_id"] for turn in turns], expected_ids)

    def test_scan_counts_complete_eof_record_once_across_later_append(self):
        for already_scanned in (False, True):
            for append_record in (False, True):
                with self.subTest(already_scanned=already_scanned, append_record=append_record), \
                     tempfile.TemporaryDirectory() as work:
                    root = Path(work)
                    transcript = root / "session.jsonl"
                    db = root / "usage.db"

                    def scan_fixture():
                        return scan(projects_dirs=[root], db_path=db, verbose=False)

                    def state():
                        conn = get_db(db)
                        try:
                            lines = conn.execute("SELECT lines FROM processed_files").fetchone()[0]
                            turns = conn.execute("SELECT input_tokens FROM turns ORDER BY id").fetchall()
                            session = conn.execute("SELECT total_input_tokens, turn_count FROM sessions").fetchone()
                            return lines, [turn[0] for turn in turns], tuple(session)
                        finally:
                            conn.close()

                    # Missing message IDs ensure cursor handling alone prevents a replay.
                    transcript.write_bytes((_make_assistant_record(input_tokens=100) + "\n").encode("utf-8"))
                    if already_scanned:
                        scan_fixture()
                    with transcript.open("ab") as f:
                        f.write(_make_assistant_record(input_tokens=200).encode("utf-8"))
                    self.assertEqual(scan_fixture()["turns"], 1 if already_scanned else 2)
                    self.assertEqual(state(), (2, [100, 200], (300, 2)))
                    self.assertEqual(scan_fixture()["skipped"], 1)

                    before_append = transcript.stat()
                    with transcript.open("ab") as f:
                        f.write(b"\n")
                        if append_record:
                            f.write(_make_assistant_record(input_tokens=300).encode("utf-8"))
                    os.utime(transcript, ns=(before_append.st_atime_ns, before_append.st_mtime_ns))
                    self.assertEqual(scan_fixture()["turns"], int(append_record))
                    self.assertEqual(scan_fixture()["skipped"], 1)
                    expected = (3, [100, 200, 300], (600, 3)) if append_record else (2, [100, 200], (300, 2))
                    self.assertEqual(state(), expected)

    def test_partial_final_line_is_ingested_once_after_completion(self):
        for already_scanned in (False, True):
            with self.subTest(already_scanned=already_scanned), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                transcript = root / "session.jsonl"
                db = root / "usage.db"
                initial = _make_assistant_record(message_id="first") + "\n"
                second = _make_assistant_record(message_id="second")
                transcript.write_bytes(initial.encode("utf-8"))

                def scan_fixture():
                    return scan(projects_dirs=[root], db_path=db, verbose=False)

                if already_scanned:
                    scan_fixture()
                with transcript.open("ab") as f:
                    f.write(second[:-5].encode("utf-8"))
                scan_fixture()
                incomplete = transcript.stat()
                if already_scanned:
                    # More bytes arrived, but the final object is still missing its closing brace.
                    with transcript.open("ab") as f:
                        f.write(second[-5:-1].encode("utf-8"))
                    os.utime(transcript, ns=(incomplete.st_atime_ns, incomplete.st_mtime_ns))
                    scan_fixture()
                conn = get_db(db)
                try:
                    partial_lines = conn.execute("SELECT lines FROM processed_files").fetchone()[0]
                    partial_turns = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
                finally:
                    conn.close()

                with transcript.open("ab") as f:
                    f.write(((second[-1:] if already_scanned else second[-5:]) + "\r\n").encode("utf-8"))
                os.utime(transcript, ns=(incomplete.st_atime_ns, incomplete.st_mtime_ns))
                scan_fixture()
                self.assertEqual(scan_fixture()["skipped"], 1)
                conn = get_db(db)
                try:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 2)
                    self.assertEqual(conn.execute("SELECT lines FROM processed_files").fetchone()[0], 2)
                    self.assertEqual(conn.execute("SELECT turn_count FROM sessions").fetchone()[0], 2)
                finally:
                    conn.close()
                self.assertEqual((partial_lines, partial_turns), (1, 1))

    def test_add_column_ignores_only_a_concurrent_add_of_that_column(self):
        with tempfile.TemporaryDirectory() as work:
            db = Path(work) / "usage.db"
            first = get_db(db)
            second = get_db(db)
            try:
                first.execute("CREATE TABLE fixture (id INTEGER)")
                proxy = mock.Mock()

                def execute(sql):
                    if sql.startswith("ALTER TABLE") and "usage_count" in sql:
                        second.execute("ALTER TABLE fixture ADD COLUMN usage_count INTEGER")
                    return first.execute(sql)

                proxy.execute.side_effect = execute
                self.assertFalse(_ensure_column(proxy, "fixture", "usage_count", "INTEGER"))
                self.assertFalse(_ensure_column(first, "fixture", "usage_count", "INTEGER"))
                with self.assertRaises(sqlite3.OperationalError):
                    _ensure_column(first, "missing_table", "usage_count", "INTEGER")
            finally:
                first.close()
                second.close()


if __name__ == "__main__":
    unittest.main()
