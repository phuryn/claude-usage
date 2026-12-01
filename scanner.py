"""
scanner.py - Scans Claude Code and Codex JSONL logs into SQLite.
"""

import json
import os
import glob
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

# Single source of truth for the app version reported by the CLI (`--version`)
# and the dashboard footer. CHANGELOG.md is the canonical version reference, but
# it isn't bundled into the .vsix — only the three Python files are — so the
# runtime version has to live here as a constant. Keep this in lockstep with the
# top CHANGELOG heading and vscode-extension/package.json (a parity test guards
# all three; see tests/test_version.py).
VERSION = "1.7.1"

PROJECTS_DIR = Path.home() / ".claude" / "projects"
XCODE_PROJECTS_DIR = Path.home() / "Library" / "Developer" / "Xcode" / "CodingAssistant" / "ClaudeAgentConfig" / "projects"
DB_PATH = Path(os.environ.get("CLAUDE_USAGE_DB", Path.home() / ".claude" / "usage.db"))
DEFAULT_PROJECTS_DIRS = [PROJECTS_DIR, XCODE_PROJECTS_DIR]
CODEX_LONG_CONTEXT_THRESHOLD = 272_000
LONG_CONTEXT_SQL = (
    "source = 'codex' AND "
    f"input_tokens + cache_read_tokens + cache_creation_tokens > {CODEX_LONG_CONTEXT_THRESHOLD}"
)

SESSIONS_SCHEMA = """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id      TEXT,
        project_name    TEXT,
        first_timestamp TEXT,
        last_timestamp  TEXT,
        git_branch      TEXT,
        total_input_tokens      INTEGER DEFAULT 0,
        total_output_tokens     INTEGER DEFAULT 0,
        total_cache_read        INTEGER DEFAULT 0,
        total_cache_creation    INTEGER DEFAULT 0,
        total_cache_creation_1h INTEGER DEFAULT 0,
        model           TEXT,
        turn_count      INTEGER DEFAULT 0,
        topic           TEXT,
        source          TEXT NOT NULL DEFAULT 'claude' CHECK (source IN ('claude', 'codex')),
        PRIMARY KEY (session_id, source)
    )
"""

# Higher number = higher priority when choosing a session's primary model.
# Fable / Mythos are Anthropic's most capable class, so they outrank Opus.
MODEL_PRIORITY = {"fable": 5, "mythos": 5, "opus": 3, "sonnet": 2, "haiku": 1}


def _model_priority(model):
    """Return a priority score for a model name (higher = more capable)."""
    if not model:
        return 0
    m = model.lower()
    for keyword, priority in MODEL_PRIORITY.items():
        if keyword in m:
            return priority
    return 0


def get_db(db_path=DB_PATH):
    # Ensure the parent directory exists — on a fresh install or CI runner
    # ~/.claude may not yet exist, and sqlite3.connect needs the parent dir.
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def local_timestamp_sql(timestamp, pattern="%Y-%m-%d"):
    """Build a local calendar expression for a stored ISO 8601 timestamp."""
    # Strip fractional seconds before SQLite parses the instant. SQLite
    # versions can round across midnight or across a DST offset change.
    # Keep Z or the explicit offset following the fraction.
    whole_second = (
        f"CASE WHEN substr({timestamp}, 5, 1) = '-' THEN "
        f"substr({timestamp}, 1, 19) || ltrim(substr({timestamp}, 20), '.0123456789') END"
    )
    return f"strftime('{pattern}', {whole_second}, 'localtime')"


def init_db(conn):
    conn.execute(SESSIONS_SCHEMA)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS turns (
            id                      INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id              TEXT,
            timestamp               TEXT,
            model                   TEXT,
            input_tokens            INTEGER DEFAULT 0,
            output_tokens           INTEGER DEFAULT 0,
            cache_read_tokens       INTEGER DEFAULT 0,
            cache_creation_tokens   INTEGER DEFAULT 0,
            cache_creation_1h_tokens INTEGER DEFAULT 0,
            tool_name               TEXT,
            cwd                     TEXT,
            message_id              TEXT,
            is_subagent             INTEGER DEFAULT 0,
            agent_id                TEXT,
            source                  TEXT NOT NULL DEFAULT 'claude' CHECK (source IN ('claude', 'codex')),
            rollout_path            TEXT
        );

        CREATE TABLE IF NOT EXISTS processed_files (
            path    TEXT PRIMARY KEY,
            mtime   REAL,
            lines   INTEGER,
            size    INTEGER
        );

        CREATE TABLE IF NOT EXISTS agents (
            agent_id              TEXT PRIMARY KEY,
            agent_type            TEXT,
            dispatched_in_session TEXT,
            completed_at          TEXT,
            status                TEXT,
            total_tokens          INTEGER,
            total_duration_ms     INTEGER,
            tool_use_count        INTEGER
        );

        CREATE TABLE IF NOT EXISTS schema_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id);
        CREATE INDEX IF NOT EXISTS idx_turns_timestamp ON turns(timestamp);
        CREATE INDEX IF NOT EXISTS idx_agents_type ON agents(agent_type);
    """)
    # Add message_id column if upgrading from older schema
    _ensure_column(conn, "turns", "message_id", "TEXT")
    _ensure_column(conn, "processed_files", "size", "INTEGER")
    # Subagent attribution columns (added in a later schema version)
    _ensure_column(conn, "turns", "is_subagent", "INTEGER DEFAULT 0")
    _ensure_column(conn, "turns", "agent_id", "TEXT")
    # The 1-hour-TTL share of cache_creation_tokens, billed at 2x input instead
    # of 1.25x. Rows scanned before it existed are filled once by
    # _backfill_cache_1h (scan(), schema_meta 'cache_1h_backfill_done').
    _ensure_column(conn, "turns", "cache_creation_1h_tokens", "INTEGER DEFAULT 0")
    _ensure_column(conn, "sessions", "total_cache_creation_1h", "INTEGER DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_turns_subagent ON turns(is_subagent)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_turns_agent_id ON turns(agent_id)")
    # Session topic (from custom-title / ai-title records; added in a later
    # schema version). The one-time backfill of pre-existing sessions is driven
    # by scan() via the schema_meta 'topic_backfill_done' marker (not by the
    # column-add event), so it also covers DBs that gained the column from an
    # earlier build that predated the backfill.
    _ensure_column(conn, "sessions", "topic", "TEXT")
    _ensure_column(conn, "turns", "source",
                   "TEXT NOT NULL DEFAULT 'claude' CHECK (source IN ('claude', 'codex'))")
    # Only legacy Codex token_count rows need a file owner. If explicit response
    # records later appear, the fallback rows for that file are superseded.
    _ensure_column(conn, "turns", "rollout_path", "TEXT")
    if "source" not in {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}:
        # Serialize the copy and index change against startup scan and readers.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if "source" not in {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}:
                conn.execute("ALTER TABLE sessions RENAME TO sessions_before_sources")
                conn.execute(SESSIONS_SCHEMA)
                conn.execute("""
                    INSERT INTO sessions (
                        session_id, project_name, first_timestamp, last_timestamp, git_branch,
                        total_input_tokens, total_output_tokens, total_cache_read,
                        total_cache_creation, total_cache_creation_1h, model, turn_count, topic
                    )
                    SELECT session_id, project_name, first_timestamp, last_timestamp, git_branch,
                           total_input_tokens, total_output_tokens, total_cache_read,
                           total_cache_creation, total_cache_creation_1h, model, turn_count, topic
                    FROM sessions_before_sources
                """)
                conn.execute("DROP TABLE sessions_before_sources")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_first ON sessions(first_timestamp)")
    # Create the scoped index before dropping the old one.
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_turns_source_message_id
        ON turns(source, message_id) WHERE message_id IS NOT NULL AND message_id != ''
    """)
    conn.execute("DROP INDEX IF EXISTS idx_turns_message_id")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_turns_rollout_path ON turns(rollout_path) WHERE rollout_path IS NOT NULL")
    conn.commit()


def _ensure_column(conn, table, column, decl):
    """Add a column to an existing table if it isn't already present.

    Returns True if the column was just added (an upgrade of an existing DB),
    False if it was already there (fresh DB or already-migrated).
    """
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        except sqlite3.OperationalError as exc:
            # The dashboard reader and startup scan can inspect the old schema
            # together. The second ALTER is redundant once the first succeeds.
            if str(exc).lower() != f"duplicate column name: {column.lower()}":
                raise
            return False
        return True
    return False


def _meta_get(conn, key):
    """Read a value from the schema_meta key/value table (None if absent)."""
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _meta_set(conn, key, value):
    """Upsert a value into the schema_meta key/value table."""
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
        (key, value))


def _extract_title(record):
    """Extract a session title from a custom-title or ai-title record."""
    rtype = record.get("type")
    if rtype == "custom-title":
        return record.get("customTitle")
    if rtype == "ai-title":
        return record.get("aiTitle")
    return None


def _backfill_topics(conn, jsonl_files):
    """One-time backfill of topics for a DB created before topic support.

    Transcript files scanned before the topic column existed are already in
    processed_files, so an incremental scan skips them and never sees the
    custom-title / ai-title records they already contain. Re-read just those
    records (turns are left untouched, so token totals cannot drift) and set the
    topic for any session that doesn't have one yet. Runs once, gated by a flag
    in schema_meta (see scan()). Returns the number of sessions filled.
    """
    needing = {r["session_id"] for r in conn.execute(
        "SELECT session_id FROM sessions WHERE source = 'claude' AND (topic IS NULL OR topic = '')")}
    if not needing:
        return 0

    titles = {}          # session_id -> chosen title
    has_custom = set()   # sessions whose topic came from a custom-title record
    for filepath in jsonl_files:
        try:
            with open(filepath, encoding="utf-8", errors="replace") as f:
                for line in f:
                    # Cheap prefilter: only title records carry the substring
                    # "title" (in their "custom-title" / "ai-title" type), so we
                    # skip JSON-parsing the ~99% of lines that are turns.
                    if "title" not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    title = _extract_title(record)
                    if not title:
                        continue
                    sid = record.get("sessionId")
                    if sid not in needing:
                        continue
                    # custom-title wins; ai-title only if no custom-title seen.
                    if record.get("type") == "custom-title":
                        titles[sid] = title
                        has_custom.add(sid)
                    elif sid not in has_custom:
                        titles.setdefault(sid, title)
        except Exception as e:
            print(f"  Warning: error reading {filepath}: {e}")

    for sid, title in titles.items():
        conn.execute(
            "UPDATE sessions SET topic = ? WHERE source = 'claude' AND session_id = ? "
            "AND (topic IS NULL OR topic = '')", (title, sid))
    conn.commit()
    return len(titles)


def _backfill_agent_types(conn, jsonl_files):
    """One-time backfill of subagent names for a DB scanned before attribution.

    Same shape as _backfill_topics: files already in processed_files are skipped
    by an incremental scan, so their ``attributionAgent`` records are never seen
    and those agents keep rendering as 'unknown'. Re-read just those records
    (turns are left untouched, so token totals cannot drift) and name any agent
    that has no name yet — including agents with no ``agents`` row at all, which
    is the usual case for background dispatches. Runs once, gated by a flag in
    schema_meta (see scan()). Returns the number of agents named.
    """
    # Fresh DB: the main scan reads attributionAgent itself, so don't read
    # every transcript twice on the first run.
    if conn.execute("SELECT 1 FROM turns LIMIT 1").fetchone() is None:
        return 0
    named = {r["agent_id"] for r in conn.execute(
        "SELECT agent_id FROM agents WHERE agent_type IS NOT NULL AND agent_type != ''")}

    found = {}  # agent_id -> agent_type
    for filepath in jsonl_files:
        try:
            with open(filepath, encoding="utf-8", errors="replace") as f:
                for line in f:
                    # Cheap prefilter: skip JSON-parsing lines that cannot match.
                    if "attributionAgent" not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    attribution = extract_agent_attribution(record)
                    if attribution is None:
                        continue
                    if attribution["agent_id"] in named:
                        continue
                    found.setdefault(attribution["agent_id"], attribution["agent_type"])
        except Exception as e:
            print(f"  Warning: error reading {filepath}: {e}")

    if found:
        upsert_agents(conn, [
            {"source": "attribution", "agent_id": aid, "agent_type": atype}
            for aid, atype in found.items()
        ])
        conn.commit()
    return len(found)


def _recompute_session_totals(conn, codex_session=None):
    """Set every session's token totals to the sums of its turns."""
    turn_session = "turns.session_id = sessions.session_id AND turns.source = sessions.source"
    where = "WHERE session_id = ? AND source = 'codex'" if codex_session else ""
    conn.execute(f"""
        UPDATE sessions SET
            total_input_tokens = COALESCE((SELECT SUM(input_tokens) FROM turns WHERE {turn_session}), 0),
            total_output_tokens = COALESCE((SELECT SUM(output_tokens) FROM turns WHERE {turn_session}), 0),
            total_cache_read = COALESCE((SELECT SUM(cache_read_tokens) FROM turns WHERE {turn_session}), 0),
            total_cache_creation = COALESCE((SELECT SUM(cache_creation_tokens) FROM turns WHERE {turn_session}), 0),
            total_cache_creation_1h = COALESCE((SELECT SUM(cache_creation_1h_tokens) FROM turns WHERE {turn_session}), 0),
            turn_count = COALESCE((SELECT COUNT(*) FROM turns WHERE {turn_session}), 0)
        {where}
    """, (codex_session,) if codex_session else ())
    if codex_session:
        # Codex has no Claude-style capability ranking. Keep the latest
        # attributed model from the turns actually retained after deduplication.
        conn.execute("""
            UPDATE sessions SET model = (
                SELECT model FROM turns
                WHERE session_id = ? AND source = 'codex' AND model != ''
                ORDER BY timestamp DESC, rowid DESC LIMIT 1
            )
            WHERE session_id = ? AND source = 'codex'
        """, (codex_session, codex_session))


def _repair_unknown_projects(conn):
    """Name sessions still filed under project 'unknown' from their turns' cwd.

    Follow-up to the parse fix for sessions whose first record carries no cwd
    (a title record): that fix only helps sessions scanned from now on, while
    sessions stored by an older build keep 'unknown' unless their transcript
    grows. Turns store cwd, so the earliest one with a cwd names the session
    without re-reading any file. Cheap enough to run every scan: it touches
    only sessions still named 'unknown'. Returns the number renamed.
    """
    rows = conn.execute("""
        SELECT s.session_id, s.source,
               (SELECT t.cwd FROM turns t
                 WHERE t.session_id = s.session_id AND t.source = s.source
                   AND t.cwd IS NOT NULL AND t.cwd != ''
                 ORDER BY t.timestamp LIMIT 1) AS cwd
        FROM sessions s
        WHERE s.project_name = 'unknown' OR s.project_name IS NULL OR s.project_name = ''
    """).fetchall()
    fixed = [(project_name_from_cwd(r["cwd"]), r["session_id"], r["source"]) for r in rows if r["cwd"]]
    if fixed:
        conn.executemany("UPDATE sessions SET project_name = ? WHERE session_id = ? AND source = ?", fixed)
    return len(fixed)


def _cache_1h_tokens(usage):
    """The 1-hour-TTL share of a response's cache writes (0 when not split)."""
    breakdown = usage.get("cache_creation") if isinstance(usage, dict) else None
    if not isinstance(breakdown, dict):
        return 0
    return breakdown.get("ephemeral_1h_input_tokens", 0) or 0


def _backfill_cache_1h(conn, jsonl_files):
    """One-time backfill of the 1-hour cache-write split for a DB scanned before
    cache_creation_1h_tokens existed.

    Same shape as _backfill_topics: an incremental scan skips files already in
    processed_files, so their turns would keep 0 and every cache write would
    stay priced at the 5-minute rate. Re-read the usage records of those files
    and set only that column (clamped to the turn's cache writes), so no other
    total can drift; the last record per message wins, as in parse_jsonl_file.
    Transcripts already deleted from disk can't be re-read, so their turns keep
    the old price. Runs once, gated by a flag in schema_meta (see scan()).
    Returns the number of turns updated.
    """
    if conn.execute("SELECT 1 FROM turns LIMIT 1").fetchone() is None:
        return 0
    updated = 0
    for filepath in jsonl_files:
        found = {}  # message_id -> 1h tokens; all records of a message share a file
        try:
            with open(filepath, encoding="utf-8", errors="replace") as f:
                for line in f:
                    # Cheap prefilter: only responses that report the split.
                    if "ephemeral_1h_input_tokens" not in line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(record, dict) or record.get("type") != "assistant":
                        continue
                    msg = record.get("message")
                    if not isinstance(msg, dict) or not msg.get("id"):
                        continue
                    found[msg["id"]] = _cache_1h_tokens(msg.get("usage"))
        except Exception as e:
            print(f"  Warning: error reading {filepath}: {e}")
            continue
        rows = [(tokens, mid) for mid, tokens in found.items() if tokens > 0]
        if rows:
            # The two message_id terms repeat the unique index's WHERE so SQLite
            # can use that partial index instead of scanning turns per row.
            cur = conn.executemany("""
                UPDATE turns SET cache_creation_1h_tokens = MIN(?, cache_creation_tokens)
                WHERE source = 'claude' AND message_id = ? AND message_id IS NOT NULL AND message_id != ''
            """, rows)
            if cur.rowcount and cur.rowcount > 0:
                updated += cur.rowcount
    if updated:
        _recompute_session_totals(conn)
    conn.commit()
    return updated


def project_name_from_cwd(cwd):
    """Derive a friendly project name from cwd path."""
    if not cwd:
        return "unknown"
    # Normalize to forward slashes, take last 2 components
    parts = cwd.replace("\\", "/").rstrip("/").split("/")
    if len(parts) >= 2:
        return "/".join(parts[-2:])
    return parts[-1] if parts else "unknown"


def is_subagent_record(record, source_path=""):
    """True if a record belongs to a dispatched subagent (Task/Agent tool).

    Subagents are detected three ways: an explicit ``isSidechain`` flag, an
    ``agentId`` on the record (or its ``data`` wrapper), or a transcript path
    under a ``subagents`` directory (Claude Code writes one jsonl per subagent).
    """
    if record.get("isSidechain"):
        return True
    if record.get("agentId"):
        return True
    data = record.get("data")
    if isinstance(data, dict) and data.get("agentId"):
        return True
    sp = str(source_path).replace("\\", "/").lower()
    return "/subagents/" in sp


def record_agent_id(record):
    """Pull the subagent id off a record, if any (top-level or data wrapper)."""
    agent_id = record.get("agentId")
    if not agent_id:
        data = record.get("data")
        if isinstance(data, dict):
            agent_id = data.get("agentId")
    return agent_id


def extract_agent_dispatch(record):
    """Pull subagent identity from a parent's tool_result record.

    Claude Code writes a ``toolUseResult`` dict on the user-side record that
    closes out an Agent/Task tool invocation. It carries ``agentId`` (matching
    the subagent jsonl's records) and ``agentType`` (the human-readable type
    such as 'general-purpose' or 'Explore') plus aggregate stats.
    """
    if record.get("type") != "user":
        return None
    tur = record.get("toolUseResult")
    if not isinstance(tur, dict):
        return None
    agent_id = tur.get("agentId")
    agent_type = tur.get("agentType")
    if not agent_id or not agent_type:
        return None
    return {
        "source": "dispatch",
        "agent_id": agent_id,
        "agent_type": agent_type,
        "dispatched_in_session": record.get("sessionId"),
        "completed_at": record.get("timestamp", ""),
        "status": tur.get("status"),
        "total_tokens": tur.get("totalTokens"),
        "total_duration_ms": tur.get("totalDurationMs"),
        "tool_use_count": tur.get("totalToolUseCount"),
    }


def extract_agent_attribution(record):
    """Pull the subagent's name off one of its *own* transcript records.

    ``extract_agent_dispatch`` reads the parent's closing ``toolUseResult``,
    which only carries ``agentType`` when the dispatch ran synchronously and
    completed. A background dispatch (``isAsync``) logs a launch record with
    ``status: 'async_launched'`` and no ``agentType`` at all, so those agents
    end up with no row in ``agents`` and render as 'unknown'.

    Every assistant record inside the subagent's own jsonl carries
    ``attributionAgent`` (the same human-readable name: 'general-purpose',
    'Explore', a plugin agent like 'health:coach') alongside ``agentId``, so
    the name is recoverable regardless of how the dispatch was launched or
    whether it ever finished. This yields a name-only record; the parent's
    dispatch record remains the source for stats and status.
    """
    agent_type = record.get("attributionAgent")
    if not agent_type:
        return None
    agent_id = record_agent_id(record)
    if not agent_id:
        return None
    return {"source": "attribution", "agent_id": agent_id, "agent_type": agent_type}


def upsert_agents(conn, agents):
    """Insert or update agent metadata, routed by each record's ``source``.

    Full dispatch records (from the parent's ``toolUseResult``) overwrite every
    column — last write wins per agent_id, as before. Attribution records carry
    a name only, and never clobber a name already learned from a dispatch.
    Dispatches are applied first so that ordering is independent of the order
    files happen to be scanned in.
    """
    if not agents:
        return

    dispatches = [a for a in agents if a.get("source", "dispatch") != "attribution"]
    attributions = [a for a in agents if a.get("source") == "attribution"]

    if dispatches:
        conn.executemany("""
            INSERT INTO agents
                (agent_id, agent_type, dispatched_in_session, completed_at,
                 status, total_tokens, total_duration_ms, tool_use_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_id) DO UPDATE SET
                agent_type            = excluded.agent_type,
                dispatched_in_session = excluded.dispatched_in_session,
                completed_at          = excluded.completed_at,
                status                = excluded.status,
                total_tokens          = excluded.total_tokens,
                total_duration_ms     = excluded.total_duration_ms,
                tool_use_count        = excluded.tool_use_count
        """, [
            (a["agent_id"], a["agent_type"], a.get("dispatched_in_session"),
             a.get("completed_at"), a.get("status"),
             a.get("total_tokens"), a.get("total_duration_ms"), a.get("tool_use_count"))
            for a in dispatches
        ])

    if attributions:
        # COALESCE(NULLIF(...)) keeps an existing dispatch-derived name; it only
        # fills a row that has none (or that this statement just created).
        conn.executemany("""
            INSERT INTO agents (agent_id, agent_type)
            VALUES (?, ?)
            ON CONFLICT(agent_id) DO UPDATE SET
                agent_type = COALESCE(NULLIF(agents.agent_type, ''), excluded.agent_type)
        """, [(a["agent_id"], a["agent_type"]) for a in attributions])


def _complete_lines(stream):
    """Yield terminated lines and a final JSON object even without a newline."""
    for line_number, line in enumerate(stream, 1):
        if line.endswith("\n"):
            yield line_number, line
            continue

        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return
        if isinstance(record, dict):
            yield line_number, line
        # A later read could see a newline appended to the record we just counted.
        return


def parse_jsonl_file(filepath):
    """Parse a JSONL file and return (session_metas, turns, agents, line_count).

    Deduplicates streaming events by message.id — Claude Code logs multiple
    JSONL records per API response, all sharing the same message.id. Only the
    last record per message_id is kept (it has the final usage tallies).
    """
    seen_messages = {}  # message_id -> turn dict (dedup streaming records)
    turns_no_id = []    # turns without a message_id (kept as-is)
    session_meta = {}   # session_id -> dict
    agents = {}         # agent_id -> dispatch dict
    line_count = 0

    try:
        with open(filepath, encoding="utf-8", errors="replace", newline="\n") as f:
            for line_count, line in _complete_lines(f):
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue

                rtype = record.get("type")
                if rtype not in ("assistant", "user", "custom-title", "ai-title"):
                    continue

                session_id = record.get("sessionId")
                if not session_id:
                    continue

                # Extract session title from title records
                title = _extract_title(record)
                if title:
                    if session_id not in session_meta:
                        session_meta[session_id] = {
                            "session_id": session_id,
                            "project_name": "unknown",
                            "first_timestamp": "",
                            "last_timestamp": "",
                            "git_branch": "",
                            "model": None,
                            "topic": None,
                        }
                    meta = session_meta[session_id]
                    # custom-title always wins; ai-title only if no custom-title set
                    if rtype == "custom-title":
                        meta["topic"] = title
                    elif rtype == "ai-title" and not meta.get("topic"):
                        meta["topic"] = title
                    continue

                if rtype == "user":
                    dispatch = extract_agent_dispatch(record)
                    if dispatch is not None:
                        agents[dispatch["agent_id"]] = dispatch

                attribution = extract_agent_attribution(record)
                if attribution is not None:
                    agents.setdefault(attribution["agent_id"], attribution)

                timestamp = record.get("timestamp", "")
                cwd = record.get("cwd", "")
                git_branch = record.get("gitBranch", "")

                # Update session metadata from any record
                if session_id not in session_meta:
                    session_meta[session_id] = {
                        "session_id": session_id,
                        "project_name": project_name_from_cwd(cwd),
                        "first_timestamp": timestamp,
                        "last_timestamp": timestamp,
                        "git_branch": git_branch,
                        "model": None,
                        "topic": None,
                    }
                else:
                    meta = session_meta[session_id]
                    # A session first seen via a title record (custom-title /
                    # ai-title carry no cwd) was created as "unknown"; adopt the
                    # project from the first record that does carry a cwd.
                    if cwd and meta["project_name"] == "unknown":
                        meta["project_name"] = project_name_from_cwd(cwd)
                    if timestamp and (not meta["first_timestamp"] or timestamp < meta["first_timestamp"]):
                        meta["first_timestamp"] = timestamp
                    if timestamp and (not meta["last_timestamp"] or timestamp > meta["last_timestamp"]):
                        meta["last_timestamp"] = timestamp
                    if git_branch and not meta["git_branch"]:
                        meta["git_branch"] = git_branch

                if rtype == "assistant":
                    msg = record.get("message", {})
                    usage = msg.get("usage", {})
                    model = msg.get("model", "")
                    message_id = msg.get("id", "")

                    input_tokens = usage.get("input_tokens", 0) or 0
                    output_tokens = usage.get("output_tokens", 0) or 0
                    cache_read = usage.get("cache_read_input_tokens", 0) or 0
                    cache_creation = usage.get("cache_creation_input_tokens", 0) or 0
                    # Cache writes bill at 1.25x input for the 5-minute TTL and 2x
                    # for the 1-hour TTL. Older logs carry no breakdown, in which
                    # case the whole bucket stays on the 5-minute rate as before.
                    cache_creation_1h = _cache_1h_tokens(usage)
                    if cache_creation_1h > cache_creation:
                        cache_creation_1h = cache_creation

                    # Only record turns that have actual token usage
                    if input_tokens + output_tokens + cache_read + cache_creation == 0:
                        continue

                    # Extract tool name from content if present
                    tool_name = None
                    for item in msg.get("content", []):
                        if isinstance(item, dict) and item.get("type") == "tool_use":
                            tool_name = item.get("name")
                            break

                    if model:
                        session_meta[session_id]["model"] = model

                    turn = {
                        "session_id": session_id,
                        "timestamp": timestamp,
                        "model": model,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "cache_read_tokens": cache_read,
                        "cache_creation_tokens": cache_creation,
                        "cache_creation_1h_tokens": cache_creation_1h,
                        "tool_name": tool_name,
                        "cwd": cwd,
                        "message_id": message_id,
                        "is_subagent": 1 if is_subagent_record(record, filepath) else 0,
                        "agent_id": record_agent_id(record),
                    }

                    # Dedup: last record per message_id wins (final usage tallies)
                    if message_id:
                        seen_messages[message_id] = turn
                    else:
                        turns_no_id.append(turn)

    except Exception as e:
        print(f"  Warning: error reading {filepath}: {e}")

    turns = turns_no_id + list(seen_messages.values())
    return list(session_meta.values()), turns, list(agents.values()), line_count


def _codex_token_buckets(usage):
    """Convert provider input (including cache) into disjoint buckets."""
    if not isinstance(usage, dict):
        return None
    fields = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
    values = tuple(usage.get(field, 0) for field in fields)
    if any(type(value) is not int or value < 0 for value in values):
        return None
    inp, read, write, out = values
    if read + write > inp:
        return None
    return inp - read - write, read, write, out


def parse_codex_rollout(filepath, old_lines=0):
    """Recover rollout context and collect usage beyond the saved line cursor."""
    meta = None
    model = ""
    models_by_turn = {}
    seen_responses = {}
    legacy_turns = []
    previous_total = None
    has_responses = False
    line_count = 0

    with open(filepath, encoding="utf-8", errors="replace", newline="\n") as stream:
        for line_count, line in _complete_lines(stream):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            kind = record.get("type")
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            timestamp = record.get("timestamp") or ""

            if kind == "session_meta" and meta is None:
                # id identifies the rollout's thread. session_id can be the
                # root shared by several threads, each with its own cwd/model.
                session_id = payload.get("id") or payload.get("session_id")
                if not session_id:
                    continue
                cwd = payload.get("cwd") or ""
                meta = {
                    "session_id": session_id,
                    "source": "codex",
                    "project_name": project_name_from_cwd(cwd),
                    "first_timestamp": payload.get("timestamp") or timestamp,
                    "last_timestamp": timestamp,
                    "git_branch": (payload.get("git") or {}).get("branch") or "",
                }
                continue
            if meta is None:
                continue
            if kind == "turn_context":
                model = payload.get("model") or ""
                if payload.get("turn_id"):
                    models_by_turn[payload["turn_id"]] = model
                continue

            fallback = False
            turn_model = model
            if kind == "token_usage_record" and payload.get("response_id"):
                if payload.get("thread_id") and payload["thread_id"] != meta["session_id"]:
                    continue
                buckets = _codex_token_buckets(payload.get("usage"))
                if buckets is None:
                    continue
                has_responses = True
                if line_count <= old_lines:
                    continue
                message_id = "response:" + payload["response_id"]
                turn_model = models_by_turn.get(payload.get("turn_id"), model)
            elif (not has_responses and kind == "event_msg" and
                  payload.get("type") == "token_count" and isinstance(payload.get("info"), dict)):
                info = payload["info"]
                total = _codex_token_buckets(info.get("total_token_usage"))
                if total is None or total == previous_total:
                    continue
                last = _codex_token_buckets(info.get("last_token_usage"))
                delta = (tuple(new - old for new, old in zip(total, previous_total))
                         if previous_total is not None else last)
                previous_total = total
                # A context-only or spending-only update can leave the last
                # request unchanged. Price only snapshots attributable to one
                # request; a larger cumulative jump might span multiple tiers.
                if line_count <= old_lines or last != delta:
                    continue
                message_id = "token_count:" + json.dumps([meta["session_id"], line_count])
                buckets = last
                fallback = True
            else:
                continue

            if buckets is None or (fallback and not any(buckets)):
                continue
            inp, read, write, out = buckets
            turn = {
                "session_id": meta["session_id"], "source": "codex",
                "timestamp": timestamp, "model": turn_model,
                "input_tokens": inp, "output_tokens": out,
                "cache_read_tokens": read, "cache_creation_tokens": write,
                "message_id": message_id, "tool_name": None, "cwd": cwd,
            }
            if fallback:
                turn["rollout_path"] = str(filepath)
                legacy_turns.append(turn)
            else:
                seen_responses[message_id] = turn

    turns = list(seen_responses.values()) if has_responses else legacy_turns
    if turns:
        meta["last_timestamp"] = max(t["timestamp"] for t in turns)
    return meta, turns, line_count, has_responses


def aggregate_sessions(session_metas, turns):
    """Aggregate turn data back into session-level stats."""
    from collections import defaultdict, Counter

    session_stats = defaultdict(lambda: {
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_cache_read": 0,
        "total_cache_creation": 0,
        "total_cache_creation_1h": 0,
        "turn_count": 0,
        "model": None,
    })
    session_model_counts = defaultdict(Counter)

    for t in turns:
        s = session_stats[t["session_id"]]
        s["total_input_tokens"] += t["input_tokens"]
        s["total_output_tokens"] += t["output_tokens"]
        s["total_cache_read"] += t["cache_read_tokens"]
        s["total_cache_creation"] += t["cache_creation_tokens"]
        s["total_cache_creation_1h"] += t.get("cache_creation_1h_tokens", 0)
        s["turn_count"] += 1
        if t["model"] and t.get("source", "claude") == "claude":
            session_model_counts[t["session_id"]][t["model"]] += 1

    for sid, counts in session_model_counts.items():
        if counts:
            session_stats[sid]["model"] = max(counts, key=lambda model: (_model_priority(model), counts[model]))

    # Merge into session_metas
    result = []
    for meta in session_metas:
        sid = meta["session_id"]
        stats = session_stats[sid]
        result.append({**meta, **stats})
    return result


def upsert_sessions(conn, sessions):
    for s in sessions:
        # Check if session exists
        source = s.get("source", "claude")
        session_key = (s["session_id"], source)
        existing = conn.execute(
            "SELECT model, topic FROM sessions WHERE session_id = ? AND source = ?", session_key
        ).fetchone()

        # A session seen only via a title record (custom-title / ai-title carry a
        # sessionId but no timestamp) has no real content. Don't let it INSERT a
        # phantom, token-less row; if the session already exists it still falls
        # through to the UPDATE below and sets its topic.
        if existing is None and not s.get("first_timestamp"):
            continue

        if existing is None:
            conn.execute("""
                INSERT INTO sessions
                    (session_id, project_name, first_timestamp, last_timestamp,
                     git_branch, total_input_tokens, total_output_tokens,
                     total_cache_read, total_cache_creation, total_cache_creation_1h,
                     model, turn_count, topic, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                s["session_id"], s["project_name"], s["first_timestamp"],
                s["last_timestamp"], s["git_branch"],
                s["total_input_tokens"], s["total_output_tokens"],
                s["total_cache_read"], s["total_cache_creation"],
                s.get("total_cache_creation_1h", 0),
                s["model"], s["turn_count"], s.get("topic"), source
            ))
        else:
            # Update: add new tokens on top of existing (since we only insert new turns)
            # Keep the highest-priority model (e.g. opus over haiku from subagents)
            existing_model = existing["model"]
            new_model = s["model"]
            if source == "claude" and _model_priority(new_model) > _model_priority(existing_model):
                model_to_set = new_model
            else:
                model_to_set = existing_model

            # Update topic if the new scan found one and the existing is empty
            new_topic = s.get("topic")
            existing_topic = existing["topic"]
            topic_to_set = new_topic if new_topic else existing_topic

            # A row created from a title-only prefix may carry project "unknown";
            # a later chunk that saw a cwd gets to fill it in (never the reverse).
            conn.execute("""
                UPDATE sessions SET
                    project_name = COALESCE(NULLIF(project_name, 'unknown'), ?),
                    last_timestamp = MAX(last_timestamp, ?),
                    total_input_tokens = total_input_tokens + ?,
                    total_output_tokens = total_output_tokens + ?,
                    total_cache_read = total_cache_read + ?,
                    total_cache_creation = total_cache_creation + ?,
                    total_cache_creation_1h = total_cache_creation_1h + ?,
                    turn_count = turn_count + ?,
                    model = ?,
                    topic = ?
                WHERE session_id = ? AND source = ?
            """, (
                s["project_name"],
                s["last_timestamp"],
                s["total_input_tokens"], s["total_output_tokens"],
                s["total_cache_read"], s["total_cache_creation"],
                s.get("total_cache_creation_1h", 0),
                s["turn_count"], model_to_set, topic_to_set,
                *session_key
            ))


def insert_turns(conn, turns):
    # A scan that lands mid-stream sees only the partial snapshots written so
    # far for the response being generated, and stores the turn with those
    # partial tallies. OR IGNORE then makes that first write permanent: every
    # later scan re-reads the final record and drops it on the unique
    # message_id index, so the turn stays frozen at the partial count and the
    # end-of-scan recompute (see scan()) sums the frozen value.
    #
    # Upsert on the higher output_tokens instead. The record with the largest
    # output is the complete one, verified on this repo's own corpus: of 2678
    # message_ids with more than one record, all 2678 have the last record
    # equal to the field-wise maximum. The row is updated in place and never
    # deleted, so the append-only history the dashboard relies on is preserved.
    conn.executemany("""
        INSERT INTO turns
            (session_id, timestamp, model, input_tokens, output_tokens,
             cache_read_tokens, cache_creation_tokens, cache_creation_1h_tokens,
             tool_name, cwd, message_id, is_subagent, agent_id, source, rollout_path)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, message_id) WHERE message_id IS NOT NULL AND message_id != ''
        DO UPDATE SET
            timestamp                = excluded.timestamp,
            model                    = excluded.model,
            input_tokens             = excluded.input_tokens,
            output_tokens            = excluded.output_tokens,
            cache_read_tokens        = excluded.cache_read_tokens,
            cache_creation_tokens    = excluded.cache_creation_tokens,
            cache_creation_1h_tokens = excluded.cache_creation_1h_tokens,
            tool_name                = excluded.tool_name,
            is_subagent              = excluded.is_subagent,
            agent_id                 = excluded.agent_id
        WHERE (excluded.source = 'claude' AND excluded.output_tokens > turns.output_tokens)
           OR (excluded.source = 'codex' AND excluded.session_id = turns.session_id)
    """, [
        (t["session_id"], t["timestamp"], t["model"],
         t["input_tokens"], t["output_tokens"],
         t["cache_read_tokens"], t["cache_creation_tokens"],
         t.get("cache_creation_1h_tokens", 0),
         t["tool_name"], t["cwd"], t.get("message_id", ""),
         t.get("is_subagent", 0), t.get("agent_id"), t.get("source", "claude"), t.get("rollout_path"))
        for t in turns
    ])


def scan(projects_dir=None, projects_dirs=None, db_path=DB_PATH, verbose=True):
    conn = get_db(db_path)
    init_db(conn)

    if projects_dirs:
        dirs_to_scan = [Path(d) for d in projects_dirs]
    elif projects_dir:
        dirs_to_scan = [Path(projects_dir)]
    else:
        dirs_to_scan = DEFAULT_PROJECTS_DIRS

    jsonl_files = []
    for d in dirs_to_scan:
        if not d.exists():
            continue
        if verbose:
            print(f"Scanning {d} ...")
        jsonl_files.extend(glob.glob(str(d / "**" / "*.jsonl"), recursive=True))
    jsonl_files.sort()
    codex_files = []
    if not projects_dirs and not projects_dir:
        codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
        codex_sessions = codex_home / "sessions"
        codex_files = sorted(str(path) for path in codex_sessions.rglob("rollout-*.jsonl"))
        if verbose and codex_files:
            print(f"Scanning {codex_sessions} ...")
        # A path has one parser and one cursor, even with overlapping roots.
        codex_file_set = set(codex_files)
        jsonl_files = [path for path in jsonl_files if path not in codex_file_set]

    # One-time topic backfill for DBs whose sessions predate topic support: fill
    # topics from title records in already-processed transcripts that an
    # incremental scan would otherwise never revisit. Runs once, gated by the
    # schema_meta 'topic_backfill_done' marker. It runs before the main loop, so
    # on a fresh DB the sessions table is still empty and this no-ops; only DBs
    # with pre-existing untitled sessions do real work.
    if _meta_get(conn, "topic_backfill_done") != "1":
        filled = _backfill_topics(conn, jsonl_files)
        _meta_set(conn, "topic_backfill_done", "1")
        conn.commit()
        if verbose and filled:
            print(f"Backfilled topic for {filled} existing session(s).")

    # One-time backfill of the 1-hour cache-write split for turns stored before
    # the column existed (same gating as the topic backfill above).
    if _meta_get(conn, "cache_1h_backfill_done") != "1":
        filled = _backfill_cache_1h(conn, jsonl_files)
        _meta_set(conn, "cache_1h_backfill_done", "1")
        conn.commit()
        if verbose and filled:
            print(f"Backfilled the 1-hour cache-write split for {filled} existing turn(s).")

    # Same for subagent names: DBs scanned before attributionAgent was read have
    # unnamed agents (shown as 'unknown') that an incremental scan would never
    # revisit. No-ops on a fresh DB, where the agents table is still empty.
    if _meta_get(conn, "agent_type_backfill_done") != "1":
        named = _backfill_agent_types(conn, jsonl_files)
        _meta_set(conn, "agent_type_backfill_done", "1")
        conn.commit()
        if verbose and named:
            print(f"Backfilled name for {named} existing subagent dispatch(es).")

    new_files = 0
    updated_files = 0
    skipped_files = 0
    total_turns = 0
    total_sessions = set()

    for filepath, source in [(path, "claude") for path in jsonl_files] + [
        (path, "codex") for path in codex_files
    ]:
        try:
            stat = os.stat(filepath)
        except OSError:
            continue

        row = conn.execute(
            "SELECT mtime, lines, size FROM processed_files WHERE path = ?",
            (filepath,)
        ).fetchone()

        # Size catches an append even on filesystems with coarse mtimes.
        if row and row["mtime"] == stat.st_mtime and row["size"] in (None, stat.st_size):
            skipped_files += 1
            continue

        is_new = row is None
        if verbose:
            status = "NEW" if is_new else "UPD"
            print(f"  [{status}] {filepath}")

        if source == "codex":
            old_lines = row["lines"] if row else 0
            # A shortened rollout may have an entirely different prefix.
            if row and row["size"] is not None and stat.st_size < row["size"]:
                old_lines = 0
            try:
                meta, turns, line_count, has_responses = parse_codex_rollout(filepath, old_lines)
            except OSError:
                continue
            with conn:
                removed = (conn.execute("DELETE FROM turns WHERE rollout_path = ?", (filepath,)).rowcount
                           if has_responses else 0)
                if meta and turns:
                    upsert_sessions(conn, aggregate_sessions([meta], turns))
                    insert_turns(conn, turns)
                    total_sessions.add((source, meta["session_id"]))
                    total_turns += len(turns)
                if meta and (turns or removed):
                    _recompute_session_totals(conn, meta["session_id"])
                conn.execute("""
                    INSERT OR REPLACE INTO processed_files (path, mtime, lines, size)
                    VALUES (?, ?, ?, ?)
                """, (filepath, stat.st_mtime, line_count, stat.st_size))
            if is_new and turns:
                new_files += 1
            elif not is_new and line_count > old_lines:
                updated_files += 1
            elif not is_new:
                skipped_files += 1
            continue

        if is_new:
            # New file: full parse (single read, returns line count)
            session_metas, turns, agents, line_count = parse_jsonl_file(filepath)
            upsert_agents(conn, agents)

            if turns or session_metas:
                sessions = aggregate_sessions(session_metas, turns)
                upsert_sessions(conn, sessions)
                insert_turns(conn, turns)
                for s in sessions:
                    total_sessions.add((source, s["session_id"]))
                total_turns += len(turns)
                new_files += 1

        else:
            # Updated file: read once, process only new lines
            old_lines = row["lines"] if row else 0
            seen_messages = {}  # message_id -> turn (dedup streaming)
            turns_no_id = []
            new_session_metas = {}
            agents = {}         # agent_id -> dispatch dict
            line_count = 0

            try:
                with open(filepath, encoding="utf-8", errors="replace", newline="\n") as f:
                    for line_count, line in _complete_lines(f):
                        if line_count <= old_lines:
                            continue
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        rtype = record.get("type")
                        if rtype not in ("assistant", "user", "custom-title", "ai-title"):
                            continue

                        session_id = record.get("sessionId")
                        if not session_id:
                            continue

                        # Extract session title from title records
                        title = _extract_title(record)
                        if title:
                            if session_id not in new_session_metas:
                                new_session_metas[session_id] = {
                                    "session_id": session_id,
                                    "project_name": "unknown",
                                    "first_timestamp": "",
                                    "last_timestamp": "",
                                    "git_branch": "",
                                    "model": None,
                                    "topic": None,
                                }
                            meta = new_session_metas[session_id]
                            if rtype == "custom-title":
                                meta["topic"] = title
                            elif rtype == "ai-title" and not meta.get("topic"):
                                meta["topic"] = title
                            continue

                        if rtype == "user":
                            dispatch = extract_agent_dispatch(record)
                            if dispatch is not None:
                                agents[dispatch["agent_id"]] = dispatch

                        attribution = extract_agent_attribution(record)
                        if attribution is not None:
                            agents.setdefault(attribution["agent_id"], attribution)

                        timestamp = record.get("timestamp", "")
                        cwd = record.get("cwd", "")

                        # Track session metadata from new lines
                        if session_id not in new_session_metas:
                            new_session_metas[session_id] = {
                                "session_id": session_id,
                                "project_name": project_name_from_cwd(cwd),
                                "first_timestamp": timestamp,
                                "last_timestamp": timestamp,
                                "git_branch": record.get("gitBranch", ""),
                                "model": None,
                                "topic": None,
                            }
                        else:
                            meta = new_session_metas[session_id]
                            if cwd and meta["project_name"] == "unknown":
                                meta["project_name"] = project_name_from_cwd(cwd)
                            if timestamp and (not meta["last_timestamp"] or timestamp > meta["last_timestamp"]):
                                meta["last_timestamp"] = timestamp
                            if timestamp and (not meta["first_timestamp"] or timestamp < meta["first_timestamp"]):
                                meta["first_timestamp"] = timestamp

                        if rtype == "assistant":
                            msg = record.get("message", {})
                            usage = msg.get("usage", {})
                            model = msg.get("model", "")
                            message_id = msg.get("id", "")

                            input_tokens = usage.get("input_tokens", 0) or 0
                            output_tokens = usage.get("output_tokens", 0) or 0
                            cache_read = usage.get("cache_read_input_tokens", 0) or 0
                            cache_creation = usage.get("cache_creation_input_tokens", 0) or 0
                            # Cache writes bill at 1.25x input for the 5-minute TTL and 2x
                            # for the 1-hour TTL. Older logs carry no breakdown, in which
                            # case the whole bucket stays on the 5-minute rate as before.
                            cache_creation_1h = _cache_1h_tokens(usage)
                            if cache_creation_1h > cache_creation:
                                cache_creation_1h = cache_creation

                            if input_tokens + output_tokens + cache_read + cache_creation == 0:
                                continue

                            tool_name = None
                            for item in msg.get("content", []):
                                if isinstance(item, dict) and item.get("type") == "tool_use":
                                    tool_name = item.get("name")
                                    break

                            if model:
                                new_session_metas[session_id]["model"] = model

                            turn = {
                                "session_id": session_id,
                                "timestamp": timestamp,
                                "model": model,
                                "input_tokens": input_tokens,
                                "output_tokens": output_tokens,
                                "cache_read_tokens": cache_read,
                                "cache_creation_tokens": cache_creation,
                                "cache_creation_1h_tokens": cache_creation_1h,
                                "tool_name": tool_name,
                                "cwd": cwd,
                                "message_id": message_id,
                                "is_subagent": 1 if is_subagent_record(record, filepath) else 0,
                                "agent_id": record_agent_id(record),
                            }

                            if message_id:
                                seen_messages[message_id] = turn
                            else:
                                turns_no_id.append(turn)
            except Exception as e:
                print(f"  Warning: {e}")

            if line_count <= old_lines:
                # The file changed without advancing the line cursor.
                conn.execute("UPDATE processed_files SET mtime = ?, size = ? WHERE path = ?",
                             (stat.st_mtime, stat.st_size, filepath))
                conn.commit()
                skipped_files += 1
                continue

            new_turns = turns_no_id + list(seen_messages.values())
            upsert_agents(conn, list(agents.values()))

            if new_turns or new_session_metas:
                sessions = aggregate_sessions(list(new_session_metas.values()), new_turns)
                upsert_sessions(conn, sessions)
                insert_turns(conn, new_turns)
                for s in sessions:
                    total_sessions.add((source, s["session_id"]))
                total_turns += len(new_turns)
            updated_files += 1

        # Record file as processed (line_count already known from the single read)
        conn.execute("""
            INSERT OR REPLACE INTO processed_files (path, mtime, lines, size)
            VALUES (?, ?, ?, ?)
        """, (filepath, stat.st_mtime, line_count, stat.st_size))
        conn.commit()

    # Recompute session totals from actual turns in DB.
    # This ensures correctness when insert_turns skips or replaces a duplicate
    # turn but upsert_sessions had already added its tokens additively.
    if new_files or updated_files:
        _recompute_session_totals(conn)
        conn.commit()

    if _repair_unknown_projects(conn):
        conn.commit()

    if verbose:
        print(f"\nScan complete:")
        print(f"  New files:     {new_files}")
        print(f"  Updated files: {updated_files}")
        print(f"  Skipped files: {skipped_files}")
        print(f"  Turns added:   {total_turns}")
        print(f"  Sessions seen: {len(total_sessions)}")

    conn.close()
    return {"new": new_files, "updated": updated_files, "skipped": skipped_files,
            "turns": total_turns, "sessions": len(total_sessions)}


if __name__ == "__main__":
    import sys
    projects_dir = None
    for i, arg in enumerate(sys.argv[1:]):
        if arg == "--projects-dir" and i + 1 < len(sys.argv[1:]):
            projects_dir = Path(sys.argv[i + 2])
            break
    scan(projects_dir=projects_dir)
