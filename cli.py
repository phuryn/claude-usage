"""
cli.py - Command-line interface for Claude Code and Codex usage.

Commands:
  scan      - Scan JSONL files and update the database
  today     - Print today's usage summary
  stats     - Print all-time usage statistics
  dashboard - Scan + open browser + start dashboard server
"""

import os
import re
import sys
import sqlite3
from pathlib import Path
from datetime import datetime, date, timedelta

from scanner import CODEX_LONG_CONTEXT_THRESHOLD, LONG_CONTEXT_SQL, VERSION, local_timestamp_sql

DB_PATH = Path(os.environ.get("CLAUDE_USAGE_DB", Path.home() / ".claude" / "usage.db"))

PRICING = {
    # Anthropic API prices per million tokens, from
    # https://platform.claude.com/docs/en/about-claude/pricing (checked 2026-12-01).
    # cache_write is the 5-minute-TTL write (1.25x input); 1-hour-TTL writes are
    # billed at 2x input, see calc_cost. Cache reads are 0.1x input except where
    # Anthropic set them lower: 0.025x on Fable/Mythos 5.1 and 5.2, 0.05x on
    # Opus 5.5 and Sonnet 5.5. get_pricing picks the longest matching prefix, so
    # "claude-opus-5-5-20261001" resolves to Opus 5.5, never to Opus 5.
    "claude-fable-5-2":  {"input":  8.00, "output": 40.00, "cache_read": 0.20, "cache_write": 10.00},
    "claude-mythos-5-2": {"input":  8.00, "output": 40.00, "cache_read": 0.20, "cache_write": 10.00},
    "claude-fable-5-1":  {"input": 10.00, "output": 50.00, "cache_read": 0.25, "cache_write": 12.50},
    "claude-mythos-5-1": {"input": 10.00, "output": 50.00, "cache_read": 0.25, "cache_write": 12.50},
    "claude-fable-5":    {"input": 10.00, "output": 50.00, "cache_read": 1.00, "cache_write": 12.50},
    "claude-mythos-5":   {"input": 10.00, "output": 50.00, "cache_read": 1.00, "cache_write": 12.50},
    "claude-opus-5-5":   {"input":  4.00, "output": 20.00, "cache_read": 0.20, "cache_write":  5.00},
    "claude-opus-5":     {"input":  5.00, "output": 25.00, "cache_read": 0.50, "cache_write":  6.25},
    "claude-opus-4-8":   {"input":  5.00, "output": 25.00, "cache_read": 0.50, "cache_write":  6.25},
    "claude-opus-4-7":   {"input":  5.00, "output": 25.00, "cache_read": 0.50, "cache_write":  6.25},
    "claude-opus-4-6":   {"input":  5.00, "output": 25.00, "cache_read": 0.50, "cache_write":  6.25},
    "claude-opus-4-5":   {"input":  5.00, "output": 25.00, "cache_read": 0.50, "cache_write":  6.25},
    # Opus 4.1 and Opus 4 are retired but still listed at their own price.
    # There is no bare "claude-opus-4" key, so an unlisted "claude-opus-4-<n>"
    # still takes the "opus" family fallback.
    "claude-opus-4-1":   {"input": 15.00, "output": 75.00, "cache_read": 1.50, "cache_write": 18.75},
    "claude-opus-4-0":   {"input": 15.00, "output": 75.00, "cache_read": 1.50, "cache_write": 18.75},
    "claude-opus-4-20250514": {"input": 15.00, "output": 75.00, "cache_read": 1.50, "cache_write": 18.75},
    "claude-sonnet-5-5": {"input":  2.00, "output": 10.00, "cache_read": 0.10, "cache_write":  2.50},
    # Sonnet 5's launch price became its standard price (the $3/$15 step-up was cancelled).
    "claude-sonnet-5":   {"input":  2.00, "output": 10.00, "cache_read": 0.20, "cache_write":  2.50},
    "claude-sonnet-4-7": {"input":  3.00, "output": 15.00, "cache_read": 0.30, "cache_write":  3.75},
    "claude-sonnet-4-6": {"input":  3.00, "output": 15.00, "cache_read": 0.30, "cache_write":  3.75},
    "claude-sonnet-4-5": {"input":  3.00, "output": 15.00, "cache_read": 0.30, "cache_write":  3.75},
    # Haiku 5.5 costs 5x more for a request whose prompt is over 100K tokens.
    # That needs each request's prompt size, which the aggregated rows here
    # don't keep, so this is the up-to-100K price and long Haiku prompts are
    # underestimated.
    "claude-haiku-5-5":  {"input":  0.10, "output":  0.50, "cache_read": 0.01, "cache_write":  0.125},
    "claude-haiku-4-7":  {"input":  1.00, "output":  5.00, "cache_read": 0.10, "cache_write":  1.25},
    "claude-haiku-4-6":  {"input":  1.00, "output":  5.00, "cache_read": 0.10, "cache_write":  1.25},
    "claude-haiku-4-5":  {"input":  1.00, "output":  5.00, "cache_read": 0.10, "cache_write":  1.25},
}

# OpenAI Standard API prices per million tokens, short then long, from
# https://developers.openai.com/api/docs/pricing (checked 2026-12-01).
# Historical presets also use https://developers.openai.com/api/docs/models/
# model pages. Daybreak Blue and Red use their documented default snapshots,
# gpt-5.6-sol and gpt-5.6-cyber, respectively.
# Reasoning is already included in output. Writes use the 30-minute rate
# because rollouts omit TTL (no writes observed in the sampled responses).
# Long rates apply to the entire request above 272,000 input tokens, including
# cache. A single price row means no long tier. Unlisted write rates add $0.
OPENAI_PRICING = {
    "gpt-6.2-astra": (
        {"input": 8, "cache_read": 0.4, "output": 40, "cache_write": 10, "cache_write_12h": 20},
        {"input": 16, "cache_read": 0.8, "output": 60, "cache_write": 20, "cache_write_12h": 40},
    ),
    "gpt-6.2-sol": (
        {"input": 2, "cache_read": 0.1, "output": 10, "cache_write": 2.5, "cache_write_12h": 5},
        {"input": 4, "cache_read": 0.2, "output": 15, "cache_write": 5, "cache_write_12h": 10},
    ),
    "gpt-6.1-sol": (
        {"input": 2, "cache_read": 0.1, "output": 10, "cache_write": 2.5, "cache_write_12h": 5},
        {"input": 4, "cache_read": 0.2, "output": 15, "cache_write": 5, "cache_write_12h": 10},
    ),
    "gpt-6.1-terra": (
        {"input": 1, "cache_read": 0.05, "output": 5, "cache_write": 1.25, "cache_write_12h": 2.5},
        {"input": 2, "cache_read": 0.1, "output": 7.5, "cache_write": 2.5, "cache_write_12h": 5},
    ),
    "gpt-6-astra": (
        {"input": 10, "cache_read": 1, "output": 50, "cache_write": 12.5, "cache_write_12h": 25},
        {"input": 20, "cache_read": 2, "output": 75, "cache_write": 25, "cache_write_12h": 50},
    ),
    "gpt-6-sol": (
        {"input": 2, "cache_read": 0.2, "output": 10, "cache_write": 2.5, "cache_write_12h": 5},
        {"input": 4, "cache_read": 0.4, "output": 15, "cache_write": 5, "cache_write_12h": 10},
    ),
    "gpt-6-luna": (
        {"input": 0.1, "cache_read": 0.01, "output": 0.5, "cache_write": 0.125, "cache_write_12h": 0.25},
        {"input": 0.2, "cache_read": 0.02, "output": 0.75, "cache_write": 0.25, "cache_write_12h": 0.5},
    ),
    "gpt-5.6-sol": (
        {"input": 4, "cache_read": 0.4, "output": 20, "cache_write": 5, "cache_write_12h": 10},
        {"input": 8, "cache_read": 0.8, "output": 30, "cache_write": 10, "cache_write_12h": 20},
    ),
    "gpt-daybreak-blue-latest": (
        {"input": 4, "cache_read": 0.4, "output": 20, "cache_write": 5, "cache_write_12h": 10},
        {"input": 8, "cache_read": 0.8, "output": 30, "cache_write": 10, "cache_write_12h": 20},
    ),
    "gpt-daybreak-red-latest": (
        {"input": 12.5, "cache_read": 1.25, "output": 75, "cache_write": 15.625, "cache_write_12h": 31.25},
    ),
    "gpt-5.6-terra": (
        {"input": 2, "cache_read": 0.2, "output": 12, "cache_write": 2.5, "cache_write_12h": 5},
        {"input": 4, "cache_read": 0.4, "output": 18, "cache_write": 5, "cache_write_12h": 10},
    ),
    "gpt-5.6-luna": (
        {"input": 0.2, "cache_read": 0.02, "output": 1.2, "cache_write": 0.25, "cache_write_12h": 0.5},
        {"input": 0.4, "cache_read": 0.04, "output": 1.8, "cache_write": 0.5, "cache_write_12h": 1},
    ),
    "gpt-5.5": (
        {"input": 5, "cache_read": 0.5, "output": 30, "cache_write": 0},
        {"input": 10, "cache_read": 1, "output": 45, "cache_write": 0},
    ),
    "gpt-5.4": (
        {"input": 2.5, "cache_read": 0.25, "output": 15, "cache_write": 0},
        {"input": 5, "cache_read": 0.5, "output": 22.5, "cache_write": 0},
    ),
    "gpt-5.4-mini": ({"input": 0.75, "cache_read": 0.075, "output": 4.5, "cache_write": 0},),
    "gpt-5.4-nano": ({"input": 0.2, "cache_read": 0.02, "output": 1.25, "cache_write": 0},),
    "gpt-5.3-codex": ({"input": 1.75, "cache_read": 0.175, "output": 14, "cache_write": 0},),
    "gpt-5.2-codex": ({"input": 1.75, "cache_read": 0.175, "output": 14, "cache_write": 0},),
    "gpt-5.2": ({"input": 1.75, "cache_read": 0.175, "output": 14, "cache_write": 0},),
    "gpt-5.1-codex": ({"input": 1.25, "cache_read": 0.125, "output": 10, "cache_write": 0},),
    "gpt-5.1-codex-max": ({"input": 1.25, "cache_read": 0.125, "output": 10, "cache_write": 0},),
    "gpt-5.1-codex-mini": ({"input": 0.25, "cache_read": 0.025, "output": 2, "cache_write": 0},),
    "gpt-5.1": ({"input": 1.25, "cache_read": 0.125, "output": 10, "cache_write": 0},),
    "gpt-5-codex": ({"input": 1.25, "cache_read": 0.125, "output": 10, "cache_write": 0},),
    "gpt-5": ({"input": 1.25, "cache_read": 0.125, "output": 10, "cache_write": 0},),
    "gpt-5-mini": ({"input": 0.25, "cache_read": 0.025, "output": 2, "cache_write": 0},),
    "gpt-5-nano": ({"input": 0.05, "cache_read": 0.005, "output": 0.4, "cache_write": 0},),
    "gpt-4.1": ({"input": 2, "cache_read": 0.5, "output": 8, "cache_write": 0},),
    "codex-mini-latest": ({"input": 1.5, "cache_read": 0.375, "output": 6, "cache_write": 0},),
    "o3": ({"input": 2, "cache_read": 0.5, "output": 8, "cache_write": 0},),
    "o4-mini": ({"input": 1.1, "cache_read": 0.275, "output": 4.4, "cache_write": 0},),
}


def get_pricing(model, long_context=False, source=None):
    if not model:
        return None
    if source != "claude":
        prices = OPENAI_PRICING.get(model)
        if prices is None:
            # Only a dated snapshot inherits a GPT base price. In particular
            # "-codex" and "-pro" suffixes can identify different models.
            base = re.sub(r"-[0-9]{4}(?:-[0-9]{2}-[0-9]{2}|[0-9]{4})$", "", model)
            prices = OPENAI_PRICING.get(base)
        if prices:
            return prices[int(bool(long_context) and len(prices) == 2)]
    if source == "codex" or re.search(r"(^|[/.:_-])gpt", model, re.I):
        return None
    if model in PRICING:
        return PRICING[model]
    # Longest key the id starts with, ending at a boundary: handles date-suffixed
    # ids, keeps "claude-sonnet-5-5-..." off the shorter "claude-sonnet-5" key,
    # and keeps "claude-fable-5-20260601" (Fable 5 + date) off "claude-fable-5-2".
    prefixes = [key for key in PRICING
                if model.startswith(key) and not model[len(key):len(key) + 1].isalnum()]
    if prefixes:
        return PRICING[max(prefixes, key=len)]
    # Substring fallback: match model family by keyword
    m = model.lower()
    if "fable" in m or "mythos" in m:
        return PRICING["claude-fable-5"]
    if "opus" in m:
        return PRICING["claude-opus-4-8"]
    if "sonnet" in m:
        return PRICING["claude-sonnet-4-6"]
    if "haiku" in m:
        return PRICING["claude-haiku-4-5"]
    return None

# Anthropic bills cache writes at 1.25x base input for the 5-minute TTL and 2x
# for the 1-hour TTL. "cache_write" in PRICING is the 5-minute rate.
CACHE_WRITE_1H_MULTIPLIER = 2.0


def calc_cost(model, inp, out, cache_read, cache_creation, cache_creation_1h=0,
              *, long_context=None, source=None):
    """Cost in USD.

    ``cache_creation`` is the total cache-creation tokens and
    ``cache_creation_1h`` the portion written with a 1-hour TTL, so the
    5-minute portion is the difference. Callers that omit
    ``cache_creation_1h`` bill the whole bucket at the 5-minute rate, which
    preserves the previous behaviour for rows recorded before the split.
    """
    if long_context is None:
        long_context = inp + cache_read + cache_creation > CODEX_LONG_CONTEXT_THRESHOLD
    p = get_pricing(model, long_context, source)
    if not p:
        return 0.0
    cache_creation_1h = max(0, min(cache_creation_1h, cache_creation))
    if cache_creation_1h and (source == "codex" or (source is None and get_pricing(model, source="codex"))):
        cache_creation_1h = 0
    cache_creation_5m = cache_creation - cache_creation_1h
    return (
        inp               * p["input"]       / 1_000_000 +
        out               * p["output"]      / 1_000_000 +
        cache_read        * p["cache_read"]  / 1_000_000 +
        cache_creation_5m * p["cache_write"] / 1_000_000 +
        cache_creation_1h * p["input"] * CACHE_WRITE_1H_MULTIPLIER / 1_000_000
    )

def fmt(n):
    if n >= 1_000_000:
        return f"{n/1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(n)

def fmt_cost(c):
    return f"${c:.4f}"

def hr(char="-", width=60):
    print(char * width)

def require_db():
    if not DB_PATH.exists():
        print("Database not found. Run: python cli.py scan")
        sys.exit(1)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # Ensure the schema is current before querying. The read commands query the
    # `agents` table and the `is_subagent`/`agent_id` columns, so a pre-existing
    # DB from before those were added would raise "no such column" when a read
    # command runs before the next scan migrates it. init_db is idempotent
    # (CREATE ... IF NOT EXISTS + additive column checks), so this is a cheap
    # no-op once migrated. Mirrors get_dashboard_data in dashboard.py.
    from scanner import init_db
    init_db(conn)
    return conn


def usage_breakdown(conn, start=None, end=None):
    """Return display totals by model and day, pricing each request tier first."""
    local_day = local_timestamp_sql("timestamp")
    where = "WHERE day BETWEEN ? AND ?" if start is not None else ""
    rows = conn.execute(f"""
        SELECT {local_day} AS day, COALESCE(NULLIF(model, ''), 'unknown') AS model_name,
               source, {LONG_CONTEXT_SQL} AS long_context,
               SUM(input_tokens) AS inp, SUM(output_tokens) AS out,
               SUM(cache_read_tokens) AS cr, SUM(cache_creation_tokens) AS cc,
               SUM(cache_creation_1h_tokens) AS cc1h, COUNT(*) AS turns
        FROM turns
        {where}
        GROUP BY day, model_name, source, long_context
    """, (start, end) if where else ())
    by_model = {}
    by_day = {}
    fields = ("inp", "out", "cr", "cc", "turns")
    for r in rows:
        key = (r["model_name"], r["source"])
        model = by_model.setdefault(key, dict.fromkeys((*fields, "cost"), 0))
        day = by_day.setdefault(r["day"], dict.fromkeys((*fields, "cost"), 0))
        cost = calc_cost(key[0], r["inp"] or 0, r["out"] or 0, r["cr"] or 0,
                         r["cc"] or 0, r["cc1h"] or 0, long_context=r["long_context"], source=key[1])
        for field in fields:
            model[field] += r[field] or 0
            day[field] += r[field] or 0
        model["cost"] += cost
        day["cost"] += cost
    models = sorted(by_model, key=lambda key: (-by_model[key]["inp"] - by_model[key]["out"], key))
    return [(key, by_model[key]) for key in models], by_day


def model_cost(model, source, cost):
    return "n/a" if source == "codex" and not get_pricing(model, source=source) else fmt_cost(cost)


# ── Commands ──────────────────────────────────────────────────────────────────

def cmd_scan(projects_dir=None):
    from scanner import scan
    scan(projects_dir=Path(projects_dir) if projects_dir else None)


def cmd_today():
    conn = require_db()
    today = date.today().isoformat()

    local_day = local_timestamp_sql("timestamp")
    rows, _ = usage_breakdown(conn, today, today)

    sessions = conn.execute(f"""
        SELECT COUNT(*) AS cnt FROM (
            SELECT DISTINCT session_id, source FROM turns WHERE {local_day} = ?
        )
    """, (today,)).fetchone()

    subagent = conn.execute(f"""
        SELECT
            COUNT(*) as turns,
            SUM(input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens) as tokens
        FROM turns
        WHERE {local_day} = ?
          AND COALESCE(is_subagent, 0) = 1
    """, (today,)).fetchone()

    print()
    hr()
    print(f"  Today's Usage  ({today})")
    hr()

    if not rows:
        print("  No usage recorded today.")
        print()
        conn.close()
        return

    total_inp = total_out = total_cr = total_cc = total_turns = 0
    total_cost = 0.0

    for (model, source), r in rows:
        total_cost += r["cost"]
        total_inp += r["inp"] or 0
        total_out += r["out"] or 0
        total_cr  += r["cr"]  or 0
        total_cc  += r["cc"]  or 0
        total_turns += r["turns"]
        print(f"  {model:<30}  turns={r['turns']:<4}  in={fmt(r['inp']):<8}  "
              f"out={fmt(r['out']):<8}  cost={model_cost(model, source, r['cost'])}")

    hr()
    print(f"  {'TOTAL':<30}  turns={total_turns:<4}  in={fmt(total_inp):<8}  out={fmt(total_out):<8}  cost={fmt_cost(total_cost)}")
    print()
    print(f"  Sessions today:   {sessions['cnt']}")
    print(f"  Subagent tokens:  {fmt(subagent['tokens'] or 0)}  ({fmt(subagent['turns'] or 0)} turns)")
    print(f"  Cache read:       {fmt(total_cr)}")
    print(f"  Cache creation:   {fmt(total_cc)}")
    hr()
    print()
    conn.close()


def cmd_week():
    conn = require_db()

    today_d = date.today()
    start_d = today_d - timedelta(days=6)
    start = start_d.isoformat()
    end = today_d.isoformat()

    local_day = local_timestamp_sql("timestamp")
    by_model, per_day = usage_breakdown(conn, start, end)

    sessions = conn.execute(f"""
        SELECT COUNT(*) AS cnt FROM (
            SELECT DISTINCT session_id, source FROM turns
            WHERE {local_day} BETWEEN ? AND ?
        )
    """, (start, end)).fetchone()

    print()
    hr()
    print(f"  Weekly Usage  ({start} to {end})")
    hr()

    if not by_model:
        print("  No usage recorded in the last 7 days.")
        print()
        conn.close()
        return

    print("  By Day:")
    for i in range(7):
        d = (start_d + timedelta(days=i)).isoformat()
        b = per_day.get(d, {"turns": 0, "inp": 0, "out": 0, "cost": 0.0})
        print(f"    {d}  turns={b['turns']:<4}  in={fmt(b['inp']):<8}  out={fmt(b['out']):<8}  cost={fmt_cost(b['cost'])}")

    hr()
    print("  By Model:")

    total_inp = total_out = total_cr = total_cc = total_turns = 0
    total_cost = 0.0
    for (model, source), r in by_model:
        total_cost  += r["cost"]
        total_inp   += r["inp"] or 0
        total_out   += r["out"] or 0
        total_cr    += r["cr"]  or 0
        total_cc    += r["cc"]  or 0
        total_turns += r["turns"]
        print(f"    {model:<30}  turns={r['turns']:<4}  in={fmt(r['inp']):<8}  "
              f"out={fmt(r['out']):<8}  cost={model_cost(model, source, r['cost'])}")

    hr()
    print(f"    {'TOTAL':<30}  turns={total_turns:<4}  in={fmt(total_inp):<8}  out={fmt(total_out):<8}  cost={fmt_cost(total_cost)}")
    print()
    print(f"  Sessions this week:  {sessions['cnt']}")
    print(f"  Cache read:          {fmt(total_cr)}")
    print(f"  Cache creation:      {fmt(total_cc)}")
    hr()
    print()
    conn.close()


def cmd_stats():
    conn = require_db()

    # Session-level info (count, date range)
    session_info = conn.execute(f"""
        SELECT
            COUNT(*)                  as sessions,
            {local_timestamp_sql("MIN(first_timestamp)")} as first_day,
            {local_timestamp_sql("MAX(last_timestamp)")} as last_day
        FROM sessions
    """).fetchone()

    # All-time totals from turns (more accurate — per-turn model attribution)
    totals = conn.execute("""
        SELECT
            SUM(input_tokens)             as inp,
            SUM(output_tokens)            as out,
            SUM(cache_read_tokens)        as cr,
            SUM(cache_creation_tokens)    as cc,
            SUM(cache_creation_1h_tokens) as cc1h,
            COUNT(*)                      as turns
        FROM turns
    """).fetchone()

    # By model from turns (each turn has the actual model used)
    by_model, _ = usage_breakdown(conn)
    model_sessions = {(r["model_name"], r["source"]): r["sessions"] for r in conn.execute("""
        SELECT COALESCE(NULLIF(model, ''), 'unknown') AS model_name, source,
               COUNT(DISTINCT session_id) AS sessions
        FROM turns GROUP BY model_name, source
    """)}

    # Top 5 projects from turns (join with sessions for project name)
    top_projects = conn.execute("""
        SELECT project_name, SUM(inp) AS inp, SUM(out) AS out,
               SUM(turns) AS turns, COUNT(session_id) AS sessions
        FROM (
            SELECT COALESCE(s.project_name, 'unknown') AS project_name, t.session_id,
                   SUM(t.input_tokens) AS inp, SUM(t.output_tokens) AS out, COUNT(*) AS turns
            FROM turns t
            LEFT JOIN sessions s ON t.session_id = s.session_id AND t.source = s.source
            GROUP BY project_name, t.session_id, t.source
        )
        GROUP BY project_name
        ORDER BY inp + out DESC
        LIMIT 5
    """).fetchall()

    # Subagent totals (subagent tokens are included in the all-time totals above)
    subagent = conn.execute("""
        SELECT
            COUNT(*) as turns,
            SUM(input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens) as tokens
        FROM turns
        WHERE COALESCE(is_subagent, 0) = 1
    """).fetchone()

    # Match the dashboard's 30 local calendar days ending today.
    today = date.today()
    start = today - timedelta(days=29)
    daily_avg = conn.execute(f"""
        SELECT
            AVG(daily_inp) as avg_inp,
            AVG(daily_out) as avg_out
        FROM (
            SELECT
                {local_timestamp_sql("timestamp")} as day,
                SUM(input_tokens) as daily_inp,
                SUM(output_tokens) as daily_out
            FROM turns
            WHERE day BETWEEN ? AND ?
            GROUP BY day
        )
    """, (start.isoformat(), today.isoformat())).fetchone()

    # Build total cost across all models
    total_cost = sum(r["cost"] for _, r in by_model)

    print()
    hr("=")
    tool_name = "claude-usage" if any(source == "codex" for (_, source), _ in by_model) else "Claude Code Usage"
    print(f"  {tool_name} - All-Time Statistics")
    hr("=")

    first_date = session_info["first_day"] or ""
    last_date = session_info["last_day"] or ""
    print(f"  Period:           {first_date} to {last_date}")
    print(f"  Total sessions:   {session_info['sessions'] or 0:,}")
    print(f"  Total turns:      {fmt(totals['turns'] or 0)}")
    print(f"  Subagent turns:   {fmt(subagent['turns'] or 0)}")
    print()
    print(f"  Input tokens:     {fmt(totals['inp'] or 0):<12}  (uncached prompt tokens)")
    print(f"  Output tokens:    {fmt(totals['out'] or 0):<12}  (generated tokens)")
    print(f"  Cache read:       {fmt(totals['cr'] or 0)}")
    print(f"  Cache creation:   {fmt(totals['cc'] or 0)}")
    print(f"  Subagent tokens:  {fmt(subagent['tokens'] or 0):<12}  (included in totals)")
    print()
    print(f"  Est. total cost:  ${total_cost:.4f}")
    hr()

    print("  By Model:")
    for (model, source), r in by_model:
        print(f"    {model:<30}  sessions={model_sessions[(model, source)]:<4}  turns={fmt(r['turns']):<6}  "
              f"in={fmt(r['inp']):<8}  out={fmt(r['out']):<8}  cost={model_cost(model, source, r['cost'])}")

    hr()
    print("  Top Projects:")
    for r in top_projects:
        print(f"    {(r['project_name'] or 'unknown'):<40}  sessions={r['sessions']:<3}  "
              f"turns={fmt(r['turns'] or 0):<6}  tokens={fmt((r['inp'] or 0)+(r['out'] or 0))}")

    if daily_avg["avg_inp"]:
        hr()
        print("  Daily Average (last 30 days):")
        print(f"    Input:   {fmt(int(daily_avg['avg_inp'] or 0))}")
        print(f"    Output:  {fmt(int(daily_avg['avg_out'] or 0))}")

    hr("=")
    print()
    conn.close()


def cmd_dashboard(projects_dir=None, host=None, port=None, no_browser=False, surface=None):
    import threading

    from dashboard import RESCAN_LOCK, serve

    host = host or os.environ.get("HOST", "localhost")
    port = int(port or os.environ.get("PORT", "8080"))

    # Keep the startup scan in a background thread so the server can bind and
    # serve without waiting for a large ~/.claude/projects backlog, which can
    # take well over a minute. The VS Code extension can verify the dashboard
    # page as soon as the server binds. Usage fills in as the scan commits.
    #
    # Capture cmd_scan into a local so the background thread closes over the
    # current binding — keeps the test suite's mock.patch(cli.cmd_scan) effective
    # and prevents the thread from ever touching the real DB after a patch lifts.
    scan = cmd_scan

    def background_scan():
        with RESCAN_LOCK:
            print("Scanning in the background...")
            scan(projects_dir=projects_dir)
            print("Background scan complete.")

    threading.Thread(target=background_scan, daemon=True).start()

    # Open a browser for users running this as a script (see README). The VS Code
    # extension passes --no-browser since it embeds the dashboard in a webview.
    on_ready = None
    if not no_browser:
        import webbrowser

        def on_ready(url):
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()

    serve(host=host, port=port, surface=surface,
          projects_dirs=[projects_dir] if projects_dir else None, on_ready=on_ready)


# ── Entry point ───────────────────────────────────────────────────────────────

USAGE = """
claude-usage — Claude Code and Codex

Usage:
  python cli.py scan [--projects-dir PATH]   Scan JSONL files and update database
  python cli.py today                        Show today's usage summary
  python cli.py week                         Show last 7 days (per-day + by-model)
  python cli.py stats                        Show all-time statistics
  python cli.py dashboard [--projects-dir PATH] [--host HOST] [--port PORT] [--no-browser] [--surface SURFACE]
                                                 Scan + start dashboard (opens a browser unless --no-browser)
  python cli.py --version                    Print the version and exit
"""

COMMANDS = {
    "scan": cmd_scan,
    "today": cmd_today,
    "week": cmd_week,
    "stats": cmd_stats,
    "dashboard": cmd_dashboard,
}

def parse_named_arg(args, flag):
    """Extract a --flag VALUE pair from an argument list."""
    for i, arg in enumerate(args):
        if arg == flag and i + 1 < len(args):
            return args[i + 1]
    return None

def main():
    """Console entry point (``claude-usage``) and ``python cli.py`` dispatch."""
    if len(sys.argv) >= 2 and sys.argv[1] in ("--version", "-V", "version"):
        print(VERSION)
        sys.exit(0)

    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(USAGE)
        sys.exit(0)

    command = sys.argv[1]
    rest = sys.argv[2:]
    projects_dir = parse_named_arg(rest, "--projects-dir")

    if command == "dashboard":
        cmd_dashboard(
            projects_dir=projects_dir,
            host=parse_named_arg(rest, "--host"),
            port=parse_named_arg(rest, "--port"),
            no_browser="--no-browser" in rest,
            surface=parse_named_arg(rest, "--surface"),
        )
    elif command == "scan" and projects_dir:
        cmd_scan(projects_dir=projects_dir)
    else:
        COMMANDS[command]()


if __name__ == "__main__":
    main()
