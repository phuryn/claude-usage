"""
dashboard.py - Local web dashboard served on localhost:8080.
"""

import ipaddress
import json
import os
import re
import sqlite3
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
from pathlib import Path
from datetime import datetime, timezone

from scanner import LONG_CONTEXT_SQL, VERSION, init_db, local_timestamp_sql

DB_PATH = Path(os.environ.get("CLAUDE_USAGE_DB", Path.home() / ".claude" / "usage.db"))

# Which surface is rendering the dashboard: "web" (standalone `cli.py dashboard`)
# or "vscode" (embedded in the extension's sidebar webview). serve() sets this
# from the --surface flag the extension passes. The footer reads it to decide
# what to show — the web build promotes the VS Code extension and offers a
# "check GitHub for a newer release" update link; the embedded build shows just
# the version (VS Code updates the extension itself, and a GitHub-release check
# would misfire there because the Marketplace publish lags the GitHub release).
SURFACE = "web"
RESCAN_LOCK = threading.Lock()


def get_dashboard_data(db_path=DB_PATH):
    if not db_path.exists():
        return {"error": "Database not found. Run: python cli.py scan"}

    conn = sqlite3.connect(db_path, timeout=30.0)
    # The dashboard reads while a background scan may be committing (cmd_dashboard
    # serves first, scans in a background thread; /api/rescan scans in-process too).
    # Wait briefly for write locks instead of raising "database is locked".
    conn.row_factory = sqlite3.Row
    # Ensure the schema is current before querying. cmd_dashboard binds and serves
    # *before* its background scan runs init_db, so on the first load after an
    # upgrade a pre-existing DB may still be on the old schema — the subagent
    # queries below reference the `agents` table and the `is_subagent`/`agent_id`
    # columns and would raise "no such table: agents" until the scan caught up.
    # init_db is idempotent (CREATE ... IF NOT EXISTS + additive column checks),
    # so this is a cheap no-op once migrated.
    init_db(conn)
    # Keep the totals and session breakdown on the same database snapshot.
    conn.execute("BEGIN")

    # ── All models (for filter UI) ────────────────────────────────────────────
    # GROUP BY uses the normalised expression too so NULL and '' don't end up
    # as two separate "unknown" rows.
    model_rows = conn.execute("""
        SELECT COALESCE(NULLIF(model, ''), 'unknown') as model
        FROM turns
        GROUP BY COALESCE(NULLIF(model, ''), 'unknown')
        ORDER BY SUM(input_tokens + output_tokens) DESC
    """).fetchall()
    all_models = [r["model"] for r in model_rows]

    local_day = local_timestamp_sql("timestamp")

    # ── Hourly per-day per-model ────────────────────────────────────────────
    # Keep both hours so the toggle respects each timestamp's offset.
    hourly_rows = conn.execute(f"""
        SELECT
            source,
            {local_timestamp_sql("timestamp", "%Y-%m-%dT%H")} as local_bucket,
            CAST(substr(timestamp, 12, 2) AS INTEGER) as hour,
            COALESCE(NULLIF(model, ''), 'unknown')    as model,
            SUM(output_tokens)                        as output,
            COUNT(*)                                  as turns
        FROM turns
        WHERE timestamp IS NOT NULL AND length(timestamp) >= 13
        GROUP BY source, local_bucket, hour, COALESCE(NULLIF(model, ''), 'unknown')
        ORDER BY local_bucket, hour, model
    """).fetchall()

    # Validate grouped rows here to avoid a second SQL time conversion per turn.
    hourly_by_model = [{
        "source": r["source"],
        "day":    r["local_bucket"][:10],
        "hour":   r["hour"],
        "local_hour": int(r["local_bucket"][11:]),
        "model":  r["model"],
        "output": r["output"] or 0,
        "turns":  r["turns"] or 0,
    } for r in hourly_rows if r["local_bucket"] is not None and 0 <= r["hour"] < 24]

    # ── All sessions (client filters by range and model) ──────────────────────
    session_rows = conn.execute(f"""
        SELECT
            session_id, source, project_name, first_timestamp, last_timestamp,
            total_input_tokens, total_output_tokens,
            total_cache_read, total_cache_creation, total_cache_creation_1h,
            model, turn_count, git_branch, topic,
            {local_timestamp_sql("last_timestamp", "%Y-%m-%d %H:%M")} as last_local
        FROM sessions
        ORDER BY last_timestamp DESC
    """).fetchall()

    # Cards and session tables share the same day/model buckets and pricing.
    # An empty day keeps undated usage in All Time without matching a range.
    breakdown_rows = conn.execute(f"""
        SELECT
            session_id, source, {LONG_CONTEXT_SQL} AS long_context,
            COALESCE({local_day}, '') as day,
            COALESCE(NULLIF(model, ''), 'unknown') as model,
            SUM(input_tokens)          as input,
            SUM(output_tokens)         as output,
            SUM(cache_read_tokens)     as cache_read,
            SUM(cache_creation_tokens) as cache_creation,
            SUM(cache_creation_1h_tokens) as cache_creation_1h,
            COUNT(*) as turns
        FROM turns
        GROUP BY session_id, source, day, COALESCE(NULLIF(model, ''), 'unknown'), long_context
    """).fetchall()

    session_breakdown = {}
    session_daily = {}
    daily_totals = {}
    codex_models = set()
    for r in breakdown_rows:
        session_id, day, model = r["session_id"], r["day"], r["model"]
        source, long_context = r["source"], bool(r["long_context"])
        if source == "codex":
            codex_models.add(model)
        session_key = (session_id, source)
        price_key = (model, long_context)
        price_fields = {"model": model, "source": source, "long_context": long_context}
        by_model = session_breakdown.setdefault(session_key, {})
        model_totals = by_model.setdefault(price_key, dict(price_fields))
        daily = {**price_fields, "day": day, "turns": r["turns"]}
        day_totals = daily_totals.setdefault((day, source, *price_key), {**price_fields, "day": day, "turns": 0})
        day_totals["turns"] += daily["turns"]
        for field in ("input", "output", "cache_read", "cache_creation", "cache_creation_1h"):
            daily[field] = r[field] or 0
            model_totals[field] = model_totals.get(field, 0) + daily[field]
            day_totals[field] = day_totals.get(field, 0) + daily[field]
        session_daily.setdefault(session_key, []).append(daily)

    sessions_all = []
    for r in session_rows:
        try:
            t1 = datetime.fromisoformat(r["first_timestamp"].replace("Z", "+00:00"))
            t2 = datetime.fromisoformat(r["last_timestamp"].replace("Z", "+00:00"))
            duration_min = round((t2 - t1).total_seconds() / 60, 1)
        except Exception:
            duration_min = 0
        session_key = (r["session_id"], r["source"])
        sessions_all.append({
            # Full id: the table truncates for display, but the CSV export
            # needs the whole thing (an 8-char prefix isn't uniquely useful).
            "session_id":    r["session_id"],
            "source":        r["source"],
            "project":       r["project_name"] or "unknown",
            "branch":        r["git_branch"] or "",
            "topic":         r["topic"] or "",
            "last":          r["last_local"] or "",
            "last_date":     (r["last_local"] or "")[:10],
            "last_timestamp": r["last_timestamp"] or "",
            "duration_min":  duration_min,
            "model":         r["model"] or "unknown",
            "turns":         r["turn_count"] or 0,
            "input":         r["total_input_tokens"] or 0,
            "output":        r["total_output_tokens"] or 0,
            "cache_read":    r["total_cache_read"] or 0,
            "cache_creation": r["total_cache_creation"] or 0,
            "cache_creation_1h": r["total_cache_creation_1h"] or 0,
            "by_model":      list(session_breakdown.get(session_key, {}).values()),
            "by_day_model":  session_daily.get(session_key, []),
        })

    # ── Subagent breakdown by type, by day & model ────────────────────────────
    # JOIN turns to agents (parent tool_result metadata captured by the scanner).
    # acompact-* ids are Claude Code's auto-compaction subagent (no parent
    # dispatch record); anything else without a match is shown as 'unknown'.
    AGENT_TYPE_EXPR = (
        "COALESCE(a.agent_type, "
        "CASE WHEN t.agent_id LIKE 'acompact-%' THEN 'auto-compact' "
        "ELSE 'unknown' END)"
    )

    subagent_daily_rows = conn.execute(f"""
        SELECT
            COALESCE({local_timestamp_sql("t.timestamp")}, '') as day,
            {AGENT_TYPE_EXPR}                        as agent_type,
            COALESCE(NULLIF(t.model, ''), 'unknown') as model,
            SUM(t.input_tokens)                      as input,
            SUM(t.output_tokens)                     as output,
            SUM(t.cache_read_tokens)                 as cache_read,
            SUM(t.cache_creation_tokens)             as cache_creation,
            SUM(t.cache_creation_1h_tokens)          as cache_creation_1h,
            COUNT(DISTINCT t.agent_id)               as dispatches,
            COUNT(*)                                 as turns
        FROM turns t
        LEFT JOIN agents a ON t.agent_id = a.agent_id
        WHERE t.source = 'claude' AND t.is_subagent = 1
        GROUP BY day, agent_type, model
        ORDER BY day, agent_type
    """).fetchall()

    subagent_by_type = [{
        "day":            r["day"],
        "agent_type":     r["agent_type"],
        "model":          r["model"],
        "input":          r["input"] or 0,
        "output":         r["output"] or 0,
        "cache_read":     r["cache_read"] or 0,
        "cache_creation": r["cache_creation"] or 0,
        "cache_creation_1h": r["cache_creation_1h"] or 0,
        "dispatches":     r["dispatches"] or 0,
        "turns":          r["turns"] or 0,
    } for r in subagent_daily_rows]

    # ── Top individual subagent dispatches (one row per agent_id) ─────────────
    top_dispatch_rows = conn.execute(f"""
        SELECT
            t.agent_id                               as agent_id,
            {AGENT_TYPE_EXPR}                        as agent_type,
            COALESCE(NULLIF(t.model, ''), 'unknown') as model,
            {local_timestamp_sql("MIN(t.timestamp)", "%Y-%m-%d %H:%M")} as start_local,
            SUM(t.input_tokens)                      as input,
            SUM(t.output_tokens)                     as output,
            SUM(t.cache_read_tokens)                 as cache_read,
            SUM(t.cache_creation_tokens)             as cache_creation,
            SUM(t.cache_creation_1h_tokens)          as cache_creation_1h,
            COUNT(*)                                 as turns,
            a.dispatched_in_session                  as parent_session,
            a.total_duration_ms                      as duration_ms,
            a.tool_use_count                         as tool_uses,
            a.status                                 as status
        FROM turns t
        LEFT JOIN agents a ON t.agent_id = a.agent_id
        WHERE t.source = 'claude' AND t.is_subagent = 1 AND t.agent_id IS NOT NULL
        GROUP BY t.agent_id
        ORDER BY (SUM(t.input_tokens) + SUM(t.output_tokens)
                  + SUM(t.cache_read_tokens) + SUM(t.cache_creation_tokens)) DESC
    """).fetchall()

    top_dispatches = [{
        "source":         "claude",
        "agent_id":       r["agent_id"],
        "agent_type":     r["agent_type"],
        "model":          r["model"],
        "start":          r["start_local"] or "",
        "start_date":     (r["start_local"] or "")[:10],
        "input":          r["input"] or 0,
        "output":         r["output"] or 0,
        "cache_read":     r["cache_read"] or 0,
        "cache_creation": r["cache_creation"] or 0,
        "cache_creation_1h": r["cache_creation_1h"] or 0,
        "turns":          r["turns"] or 0,
        "duration_ms":    r["duration_ms"],
        "tool_uses":      r["tool_uses"],
        "status":         r["status"],
    } for r in top_dispatch_rows]

    conn.close()

    now = datetime.now(timezone.utc).astimezone()
    return {
        "all_models":      all_models,
        "codex_models":    sorted(codex_models),
        "daily_by_model":  [daily_totals[key] for key in sorted(daily_totals)],
        "hourly_by_model": hourly_by_model,
        "sessions_all":    sessions_all,
        "subagent_by_type": subagent_by_type,
        "top_dispatches":  top_dispatches,
        "generated_at":    now.strftime("%Y-%m-%d %H:%M:%S"),
        "server_utc_offset_minutes": int(now.utcoffset().total_seconds() / 60),
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Claude Code Usage Dashboard</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"
        integrity="sha384-e6nUZLBkQ86NJ6TVVKAeSaK8jWa3NhkYWZFomE39AvDbQWeie9PlQqM3pmYW5d1g"
        crossorigin="anonymous"></script>
<script>window.APP_CONFIG = __APP_CONFIG_JSON__;</script>
<script>
// Resolve the theme before first paint to avoid a flash of the wrong scheme.
// Preference lives in localStorage ('dark' | 'light' | 'system'); 'system'
// follows the OS. The full theme logic (toggle, chart repaint) is further down.
(function() {
  let pref = 'system';
  try {
    const v = localStorage.getItem('cu_theme');
    if (v === 'dark' || v === 'light' || v === 'system') pref = v;
  } catch (e) {}
  const dark = pref === 'dark' || (pref === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
})();
</script>
<style>
  :root {
    --bg: #161617;      /* page base */
    --card: #1E1F20;    /* raised one step above the page */
    --border: #2C2D2E;
    --text: #BFBFBF;
    --muted: #4F4F50;
    --detail: #8B8B8D;
    --control-edge: #6F6F70;
    --accent: #d97757;
    --blue: #48A0C7;
    --green: #74C991;
    --red: #C74E39;
    --raised: #2E2F31;  /* hover / raised surfaces — top of the elevation ladder */
    --selected: #262626;  /* selected chips / tabs (neutral, not accent) */
    --scroll-track: #121314;
    --scroll-thumb: #28292B;
    --scroll-thumb-hover: #8B8B8D;
    --shadow-panel: 0 8px 24px rgba(0,0,0,0.35);
    --shadow-bar: 0 2px 8px rgba(0,0,0,0.18);
    --jump-h: 45px;  /* sticky jump-bar height; JS keeps it in sync for scroll offsets */
    color-scheme: dark;  /* native controls (select, scrollbars) match the theme */
  }
  /* Light theme — same warm/neutral family as the dark palette, mirrored onto
     paper surfaces. Text accents (--blue/--green/--accent/--red) are darker
     than their dark-theme cousins so they keep contrast on white; the chart
     palette in JS (CHART_THEMES) stays in sync with these. */
  html[data-theme="light"] {
    --bg: #F4F2EE;
    --card: #FDFCFB;
    --border: #E2E0DA;
    --text: #3A3A38;
    --muted: #8F8D85;
    --accent: #C05F3C;
    --blue: #2F7FA6;
    --green: #3D8B5F;
    --red: #B0402C;
    --raised: #EFECE7;
    --selected: #E7E4DE;
    --scroll-track: #ECEAE5;
    --scroll-thumb: #CFCDC7;
    --scroll-thumb-hover: #97958E;
    --shadow-panel: 0 8px 24px rgba(0,0,0,0.14);
    --shadow-bar: 0 2px 8px rgba(0,0,0,0.07);
    color-scheme: light;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; font-size: 14px; }

  /* VS Code-style scrollbars. The dashboard renders inside a webview iframe,
     which doesn't inherit VS Code's --vscode-* theme variables, so we set the
     scrollbar here: no arrows, grey thumb over a recessed track, in a 21px
     gutter. Colors come from the theme variables above. */
  * { scrollbar-width: auto; scrollbar-color: var(--scroll-thumb) var(--scroll-track); }
  ::-webkit-scrollbar { width: 21px; height: 21px; }
  ::-webkit-scrollbar-track { background: var(--scroll-track); }
  ::-webkit-scrollbar-thumb { background-color: var(--scroll-thumb); border: 3px solid transparent; background-clip: padding-box; }
  ::-webkit-scrollbar-thumb:hover { background-color: var(--scroll-thumb-hover); }
  ::-webkit-scrollbar-thumb:active { background-color: var(--scroll-thumb-hover); }
  ::-webkit-scrollbar-corner { background: var(--scroll-track); }

  header { background: var(--card); border-bottom: 1px solid var(--border); padding: 16px 24px; display: flex; align-items: center; justify-content: space-between; }
  header h1 { font-size: 18px; font-weight: 600; color: var(--text); }
  header .header-title { display: flex; align-items: center; gap: 10px; }
  /* The icon is a monochrome silhouette (white shape on transparent). We paint
     it with the title color via a CSS mask + background-color, so it matches
     `header h1` — the lightest text color. */
  header .header-icon {
    width: 26px; height: 26px; flex-shrink: 0; display: block;
    background-color: var(--text);
    -webkit-mask: url("icon.svg") no-repeat center / contain;
    mask: url("icon.svg") no-repeat center / contain;
  }
  header .meta { color: var(--muted); font-size: 12px; text-align: right; line-height: 1.5; margin-right: 20px; }
  .header-actions { display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
  /* Theme picker — icon-only trigger showing the selected mode (sun / moon /
     monitor); the dropdown lists all three with icon + label. Same open/close
     mechanics as the model filter panel. */
  .theme-select { position: relative; flex-shrink: 0; }
  .theme-trigger { display: flex; align-items: center; justify-content: center; width: 30px; height: 27px; padding: 0; background: var(--card); border: 1px solid var(--border); border-radius: 6px; color: var(--muted); cursor: pointer; transition: border-color 0.15s, color 0.15s; }
  .theme-trigger:hover, .theme-trigger.open { border-color: var(--accent); color: var(--text); }
  .theme-trigger svg { display: none; }
  .theme-trigger[data-pref="light"] .theme-icon-light,
  .theme-trigger[data-pref="dark"] .theme-icon-dark,
  .theme-trigger[data-pref="system"] .theme-icon-system { display: block; }
  .theme-panel { position: absolute; top: calc(100% + 6px); right: 0; z-index: 60; min-width: 120px; display: flex; flex-direction: column; gap: 2px; padding: 6px; background: var(--card); border: 1px solid var(--border); border-radius: 8px; box-shadow: var(--shadow-panel); }
  .theme-panel[hidden] { display: none; }
  .theme-option { display: flex; align-items: center; gap: 8px; padding: 6px 10px; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--muted); font-size: 12px; cursor: pointer; text-align: left; white-space: nowrap; transition: background 0.12s, color 0.12s; }
  .theme-option:hover { background: var(--raised); color: var(--text); }
  .theme-option.active { background: var(--selected); color: var(--text); border-color: var(--border); font-weight: 600; }
  .theme-option svg { flex-shrink: 0; }
  #rescan-btn { background: var(--card); border: 1px solid var(--border); color: var(--muted); padding: 4px 12px; border-radius: 6px; cursor: pointer; font-size: 12px; }
  #rescan-btn:hover { color: var(--text); border-color: var(--accent); }
  #rescan-btn:disabled { opacity: 0.5; cursor: not-allowed; }

  #filter-bar { background: var(--card); border-bottom: 1px solid var(--border); padding: 10px 24px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .filter-label { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); white-space: nowrap; }
  .filter-sep { width: 1px; height: 22px; background: var(--border); flex-shrink: 0; }
  /* Model multi-select: a compact trigger in the bar that opens a grouped panel. */
  .model-select { position: relative; flex-shrink: 0; }
  .model-trigger { display: flex; align-items: center; gap: 8px; min-width: 170px; max-width: 320px; padding: 5px 10px; background: var(--card); border: 1px solid var(--border); border-radius: 6px; color: var(--text); font-size: 12px; cursor: pointer; transition: border-color 0.15s; }
  .model-trigger:hover, .model-trigger.open { border-color: var(--accent); }
  #model-trigger-label { flex: 1; text-align: left; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .model-caret { color: var(--muted); font-size: 10px; flex-shrink: 0; transition: transform 0.15s; }
  .model-trigger.open .model-caret { transform: rotate(180deg); }
  .model-panel { position: absolute; top: calc(100% + 6px); left: 0; z-index: 50; min-width: 250px; max-width: 340px; max-height: 360px; overflow-y: auto; background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 8px; box-shadow: var(--shadow-panel); }
  .model-panel[hidden] { display: none; }
  .model-panel-actions { display: flex; gap: 6px; padding-bottom: 8px; margin-bottom: 4px; border-bottom: 1px solid var(--border); }
  .model-group-label { font-size: 10px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); padding: 8px 8px 4px; }
  .model-cb-label { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-radius: 6px; cursor: pointer; font-size: 12px; color: var(--muted); transition: background 0.12s, color 0.12s; user-select: none; }
  .model-cb-label:hover { background: var(--raised); color: var(--text); }
  .model-cb-label.checked { color: var(--text); }
  .model-cb-label input { display: none; }
  .model-cb-box { width: 15px; height: 15px; flex-shrink: 0; border-radius: 4px; border: 1px solid var(--border); display: flex; align-items: center; justify-content: center; font-size: 10px; line-height: 1; color: transparent; transition: background 0.12s, border-color 0.12s; }
  .model-cb-label.checked .model-cb-box { background: var(--accent); border-color: var(--accent); color: #fff; }
  .model-cb-text { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .filter-btn { padding: 3px 10px; border-radius: 4px; border: 1px solid var(--border); background: transparent; color: var(--muted); font-size: 11px; cursor: pointer; white-space: nowrap; }
  .filter-btn:hover { border-color: var(--accent); color: var(--text); }
  /* Date range — a compact dropdown. The old segmented button row (8 buttons)
     wrapped badly in the narrow VS Code panel; a single select stays put. Styled
     to match the model trigger. */
  .range-select { position: relative; flex-shrink: 0; }
  .range-select select { appearance: none; -webkit-appearance: none; min-width: 150px; padding: 5px 30px 5px 10px; background: var(--card); border: 1px solid var(--border); border-radius: 6px; color: var(--text); font-size: 12px; cursor: pointer; transition: border-color 0.15s; }
  .range-select select:hover, .range-select select:focus { border-color: var(--accent); outline: none; }
  .range-select::after { content: "\25BE"; position: absolute; right: 11px; top: 50%; transform: translateY(-50%); color: var(--muted); font-size: 10px; pointer-events: none; }
  .range-select option { background: var(--card); color: var(--text); }
  .filter-group { display: flex; align-items: center; gap: 10px; }
  .tool-filter select { min-width: auto; border-color: var(--control-edge); }
  .tool-filter .filter-label, .tool-filter .range-select::after { color: var(--detail); }
  .tool-filter select:hover, .tool-filter select:focus { border-color: var(--accent); }
  .tool-filter select:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .tool-filter[hidden], .peak-legend[hidden] { display: none; }
  .tool-column { white-space: nowrap; color: var(--detail); }
  .source-note { color: var(--detail); font-size: 12px; }
  @media (max-width: 768px) { .tool-filter select { min-height: 44px; } }
  @media (max-width: 560px) {
    #filter-bar:has(.tool-filter:not([hidden])) {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    #filter-bar:has(.tool-filter:not([hidden])) .filter-group {
      align-items: stretch;
      flex-direction: column;
      gap: 4px;
    }
    #filter-bar:has(.tool-filter:not([hidden])) .filter-sep { display: none; }
    #filter-bar:has(.tool-filter:not([hidden])) :is(.model-trigger, select) {
      width: 100%;
      min-width: 0;
      min-height: 44px;
    }
    #filter-bar:has(.tool-filter:not([hidden])) .date-filter { grid-column: 1 / -1; }
    #filter-bar:has(.tool-filter:not([hidden])) .model-panel {
      max-width: min(340px, calc(100vw - 72px));
      min-width: min(250px, calc(100vw - 72px));
    }
  }

  .container { max-width: 1400px; margin: 0 auto; padding: 24px; }
  .stats-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 16px; margin-bottom: 24px; }
  .stat-card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 16px; }
  .stat-card .label { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 6px; }
  .stat-card .value { font-size: 22px; font-weight: 700; }
  .stat-card .sub { color: var(--muted); font-size: 11px; margin-top: 4px; }

  .charts-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 24px; }
  /* min-width:0 lets the grid column shrink below the canvas's intrinsic
     pixel width; without it, narrowing the window can't narrow the container,
     so Chart.js's ResizeObserver never fires until a data refresh rebuilds the
     canvas. (Expanding already works — 1fr columns grow freely.) */
  .chart-card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 20px; min-width: 0; }
  .chart-card.wide { grid-column: 1 / -1; }
  .chart-card h2 { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 16px; }
  #sec-daily > h2, #sec-cache > h2 { color: var(--text); }
  #sec-cache:has(.chart-wrap[hidden]) { align-self: start; }
  .chart-wrap { position: relative; height: 240px; }
  .chart-wrap.tall { height: 300px; }
  .cache-summary { display: flex; flex-wrap: wrap; gap: 16px; margin-bottom: 16px; }
  .cache-summary dt { font-size: 11px; }
  .cache-summary dd { font-size: 22px; font-weight: 700; }
  .chart-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 16px; }
  .chart-header h2 { margin-bottom: 0; }
  .chart-header-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .chart-day-count { font-size: 11px; color: var(--muted); }
  .tz-group { display: flex; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
  .tz-btn { padding: 3px 10px; background: transparent; border: none; border-right: 1px solid var(--border); color: var(--muted); font-size: 11px; cursor: pointer; transition: background 0.15s, color 0.15s; text-transform: uppercase; letter-spacing: 0.05em; font-weight: 600; }
  .tz-btn:last-child { border-right: none; }
  .tz-btn:hover { background: var(--raised); color: var(--text); }
  .tz-btn.active { background: var(--selected); color: var(--text); }
  .peak-legend { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; color: var(--muted); }
  .peak-legend:has(#peak-legend-scope:not([hidden])) { color: var(--detail); }
  .peak-swatch { width: 10px; height: 10px; background: var(--red); border-radius: 2px; display: inline-block; }

  table { width: 100%; border-collapse: collapse; }
  th { text-align: left; padding: 8px 12px; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); border-bottom: 1px solid var(--border); white-space: nowrap; }
  th.sortable { cursor: pointer; user-select: none; }
  th.sortable:hover { color: var(--text); }
  .sort-icon { font-size: 9px; opacity: 0.8; }
  td { padding: 10px 12px; border-bottom: 1px solid var(--border); font-size: 13px; }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: var(--raised); }
  .model-tag { display: inline-block; padding: 2px 7px; border-radius: 4px; font-size: 11px; background: rgba(72,160,199,0.15); color: var(--blue); }
  .cost { color: var(--green); font-family: monospace; }
  .cost-na { color: var(--muted); font-family: monospace; font-size: 11px; }
  .num { font-family: monospace; }
  .muted { color: var(--muted); }
  .topic-cell { box-sizing: border-box; min-width: 160px; max-width: 260px; overflow-wrap: anywhere; font-size: 12px; color: var(--text); }
  .untitled { color: var(--muted); font-style: italic; }
  .section-title { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 12px; }
  .section-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
  .section-header .section-title { margin-bottom: 0; }
  .export-btn { background: var(--card); border: 1px solid var(--border); color: var(--muted); padding: 3px 10px; border-radius: 5px; cursor: pointer; font-size: 11px; }
  .export-btn:hover { color: var(--text); border-color: var(--accent); }
  .table-card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 20px; margin-bottom: 24px; overflow-x: auto; }
  .table-foot { display: flex; justify-content: flex-end; align-items: center; gap: 12px; margin-top: 12px; }
  .table-foot:empty { margin-top: 0; }
  .show-more-btn { background: transparent; border: 1px solid var(--border); color: var(--muted); padding: 4px 12px; border-radius: 6px; cursor: pointer; font-size: 12px; }
  .show-more-btn:hover { color: var(--text); border-color: var(--accent); }
  .show-more-link { color: var(--blue); text-decoration: none; font-size: 12px; cursor: pointer; }
  .show-more-link:hover { text-decoration: underline; }

  footer { border-top: 1px solid var(--border); padding: 20px 24px; margin-top: 8px; }
  .footer-content { max-width: 1400px; margin: 0 auto; }
  .footer-content p { color: var(--muted); font-size: 12px; line-height: 1.7; margin-bottom: 4px; }
  .footer-content .pricing-note { color: var(--detail); }
  .footer-content p:last-child { margin-bottom: 0; }
  .footer-content a { color: var(--blue); text-decoration: none; }
  .footer-content a:hover { text-decoration: underline; }
  .footer-content a.update-link { color: var(--accent); font-weight: 600; }

  /* Jump bar — a sticky table-of-contents for a long report. Styled as a sibling
     of the filter bar (same card surface + bottom border) so it reads as part of
     the same control strip. It pins to the viewport top once the header/filter
     scroll away. z-index sits below the model panel (50) so the dropdown still
     overlays it. */
  /* Sticky table-of-contents for the long report: three compact entries —
     Overview, plus Graphs and Tables menus that reveal their sections on hover
     (or keyboard focus). Stays small so it never crowds the narrow VS Code panel. */
  #jump-bar { position: sticky; top: 0; z-index: 20; background: var(--card); border-bottom: 1px solid var(--border); padding: 7px 24px; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; box-shadow: var(--shadow-bar); }
  .jump-menu { position: relative; }
  .jump-trigger { display: inline-flex; align-items: center; gap: 6px; padding: 3px 11px; border-radius: 6px; border: 1px solid transparent; background: transparent; color: var(--muted); font-size: 12px; cursor: pointer; transition: background 0.12s, color 0.12s, border-color 0.12s; }
  .jump-trigger svg { display: block; }
  .jump-caret { font-size: 9px; }
  .jump-trigger:hover, .jump-menu:focus-within .jump-trigger { color: var(--text); background: var(--raised); }
  .jump-trigger.active { color: var(--text); border-color: var(--border); }
  .jump-panel { position: absolute; top: calc(100% + 5px); left: 0; z-index: 50; min-width: 160px; display: none; flex-direction: column; gap: 2px; padding: 6px; background: var(--card); border: 1px solid var(--border); border-radius: 8px; box-shadow: var(--shadow-panel); }
  /* Invisible bridge over the 5px gap so the menu doesn't close as the pointer
     travels from the trigger down to the panel. */
  .jump-panel::before { content: ""; position: absolute; left: 0; right: 0; top: -8px; height: 8px; }
  .jump-menu-end .jump-panel { left: auto; right: 0; }
  .jump-menu:hover .jump-panel, .jump-menu:focus-within .jump-panel { display: flex; }
  .jump-link { padding: 3px 11px; border-radius: 6px; border: 1px solid transparent; background: transparent; color: var(--muted); font-size: 12px; cursor: pointer; white-space: nowrap; transition: background 0.12s, color 0.12s, border-color 0.12s; }
  .jump-panel .jump-link { display: block; width: 100%; text-align: left; padding: 5px 10px; }
  .jump-link:hover { color: var(--text); background: var(--raised); }
  .jump-link.active { color: var(--text); background: var(--selected); border-color: var(--border); font-weight: 600; }
  /* Inline info affordance (e.g. the dispatches table) — native title tooltip. */
  .info-icon { display: inline-flex; align-items: center; vertical-align: middle; margin-left: 3px; color: var(--muted); cursor: help; }
  .info-icon svg { display: block; }
  .info-icon:hover { color: var(--text); }
  /* Anchored sections clear the sticky bar when jumped/collapsed to. */
  .stats-row, .chart-card, .table-card { scroll-margin-top: calc(var(--jump-h) + 14px); }

  /* Collapsible cards — a full section fold, independent of in-table Show
     more/less (which only pages rows). Collapsing hides the card body and its
     header controls, leaving just the caret + title. State persists per card in
     localStorage. */
  .card-caret { display: inline-block; width: 0.9em; margin-right: 7px; font-size: 14px; line-height: 1; color: inherit; transform: rotate(90deg); transition: transform 0.15s; }
  .collapsed .card-caret { transform: rotate(0deg); }
  .chart-card > h2, .chart-header > h2, .section-title { cursor: pointer; user-select: none; }
  .chart-card > h2:hover, .chart-header > h2:hover, .section-title:hover { color: var(--text); }
  .jump-link:focus-visible, .jump-trigger:focus-visible, .info-icon:focus-visible, .chart-card > h2:focus-visible, .chart-header > h2:focus-visible, .section-title:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .chart-card.collapsed > h2, .chart-card.collapsed > .chart-header { margin-bottom: 0; }
  .table-card.collapsed > .section-title, .table-card.collapsed > .section-header { margin-bottom: 0; }
  .chart-card.collapsed > *:not(h2):not(.chart-header),
  .chart-card.collapsed .chart-header > *:not(h2),
  .table-card.collapsed > *:not(.section-title):not(.section-header),
  .table-card.collapsed .section-header > *:not(.section-title) { display: none; }

  @media (max-width: 768px) { .charts-grid { grid-template-columns: 1fr; } .chart-card.wide { grid-column: 1; } }
</style>
</head>
<body>
<header>
  <div class="header-title">
    <span class="header-icon" role="img" aria-label="Claude Usage"></span>
    <h1>Claude Code Usage</h1>
  </div>
  <div class="meta" id="meta">Loading...</div>
  <div class="header-actions">
    <div class="theme-select" id="theme-select">
      <button class="theme-trigger" id="theme-trigger" data-pref="system" aria-haspopup="true" aria-expanded="false" aria-label="Color theme" title="Color theme" onclick="toggleThemePanel(event)">
        <svg class="theme-icon-light" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>
        <svg class="theme-icon-dark" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>
        <svg class="theme-icon-system" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="20" height="14" x="2" y="3" rx="2"/><line x1="8" x2="16" y1="21" y2="21"/><line x1="12" x2="12" y1="17" y2="21"/></svg>
      </button>
      <div class="theme-panel" id="theme-panel" hidden>
        <button class="theme-option" data-theme="light" onclick="setTheme('light')"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>Light</button>
        <button class="theme-option" data-theme="dark" onclick="setTheme('dark')"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>Dark</button>
        <button class="theme-option" data-theme="system" onclick="setTheme('system')"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="20" height="14" x="2" y="3" rx="2"/><line x1="8" x2="16" y1="21" y2="21"/><line x1="12" x2="12" y1="17" y2="21"/></svg>Auto</button>
      </div>
    </div>
    <button id="rescan-btn" onclick="triggerRescan()" title="Scan for new usage since the last update. Adds new turns without affecting existing history.">&#x21bb; Rescan</button>
  </div>
</header>

<div id="filter-bar">
  <div class="filter-group">
    <div class="filter-label">Models</div>
    <div class="model-select" id="model-select">
      <button class="model-trigger" id="model-trigger" aria-haspopup="true" aria-expanded="false" onclick="toggleModelPanel(event)">
        <span id="model-trigger-label">All models</span>
        <span class="model-caret">&#9662;</span>
      </button>
      <div class="model-panel" id="model-panel" hidden>
        <div class="model-panel-actions">
          <button class="filter-btn" onclick="selectAllModels()">All</button>
          <button class="filter-btn" onclick="clearAllModels()">None</button>
        </div>
        <div id="model-checkboxes"></div>
      </div>
    </div>
  </div>
  <div class="filter-group tool-filter" id="tool-filter" hidden>
    <label class="filter-label" for="tool-select">Tool</label>
    <div class="range-select">
      <select id="tool-select" onchange="setTool(this.value)">
        <option value="all">All</option>
        <option value="claude">Claude Code</option>
        <option value="codex">Codex</option>
      </select>
    </div>
  </div>
  <div class="filter-sep"></div>
  <div class="filter-group date-filter">
    <label class="filter-label" for="range-select">Range</label>
    <div class="range-select">
      <select id="range-select" aria-label="Date range" onchange="setRange(this.value)">
        <option value="today">Today</option>
        <option value="week">This Week</option>
        <option value="month">This Month</option>
        <option value="prev-month">Previous Month</option>
        <option value="7d">Last 7 Days</option>
        <option value="30d">Last 30 Days</option>
        <option value="90d">Last 90 Days</option>
        <option value="all">All Time</option>
      </select>
    </div>
  </div>
</div>

<nav id="jump-bar" aria-label="Jump to section">
  <button class="jump-link" data-target="stats-row">Overview</button>
  <div class="jump-menu">
    <button type="button" class="jump-trigger" aria-haspopup="true" aria-expanded="false">
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3v18h18"/><path d="M8 17v-4"/><path d="M13 17V8"/><path d="M18 17v-7"/></svg>
      Graphs <span class="jump-caret">&#9662;</span>
    </button>
    <div class="jump-panel">
      <button class="jump-link" data-target="sec-daily">Daily</button>
      <button class="jump-link" data-target="sec-cache">Cache</button>
      <button class="jump-link" data-target="sec-hourly">Distribution</button>
      <button class="jump-link" data-target="sec-models">By Model</button>
      <button class="jump-link" data-target="sec-projects">Top Projects</button>
      <button class="jump-link" data-target="sec-subagents">Subagents</button>
    </div>
  </div>
  <div class="jump-menu jump-menu-end">
    <button type="button" class="jump-trigger" aria-haspopup="true" aria-expanded="false">
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v18"/><rect width="18" height="18" x="3" y="3" rx="2"/><path d="M3 9h18"/><path d="M3 15h18"/></svg>
      Tables <span class="jump-caret">&#9662;</span>
    </button>
    <div class="jump-panel">
      <button class="jump-link" data-target="sec-cost-model">Cost by Model</button>
      <button class="jump-link" data-target="sec-dispatches">Dispatches</button>
      <button class="jump-link" data-target="sec-sessions">Sessions</button>
      <button class="jump-link" data-target="sec-cost-project">Cost by Project</button>
      <button class="jump-link" data-target="sec-cost-branch">Cost by Project &amp; Branch</button>
    </div>
  </div>
</nav>

<div class="container">
  <div class="stats-row" id="stats-row"></div>
  <div class="charts-grid">
    <div class="chart-card" id="sec-daily" data-card="daily">
      <h2><span class="card-caret">&#9656;</span><span id="daily-chart-title">Daily Token Usage</span></h2>
      <div class="chart-wrap tall"><canvas id="chart-daily"></canvas></div>
    </div>
    <div class="chart-card" id="sec-cache" data-card="cache">
      <h2><span class="card-caret">&#9656;</span>Cache Hit Rate</h2>
      <dl class="cache-summary">
        <div><dt>Range hit rate</dt><dd id="cache-range-hit-rate">—</dd></div>
        <div><dt>Cache writes / Est. Cost</dt><dd id="cache-write-share">—</dd></div>
      </dl>
      <div class="chart-wrap" id="cache-chart-wrap" hidden>
        <canvas id="chart-cache" role="img" aria-label="Daily cache hit rate in percent"></canvas>
      </div>
      <p class="source-note" id="cache-source-note" hidden>1-hour cache write data is specific to Claude Code.</p>
    </div>
    <div class="chart-card wide" id="sec-hourly" data-card="hourly">
      <div class="chart-header">
        <h2><span class="card-caret">&#9656;</span><span id="hourly-chart-title">Average Hourly Distribution</span></h2>
        <div class="chart-header-right">
          <span class="peak-legend" id="peak-legend" title="Mon–Fri 05:00–11:00 PT — Anthropic peak-hour throttling window"><span class="peak-swatch"></span><span>Peak hours (PT)<span id="peak-legend-scope" hidden> · Claude Code only</span></span></span>
          <span class="source-note" id="peak-source-note" hidden>Anthropic peak hours apply to Claude Code only.</span>
          <span class="chart-day-count" id="hourly-day-count"></span>
          <div class="tz-group">
            <button class="tz-btn" data-tz="local" onclick="setHourlyTZ('local')">Local</button>
            <button class="tz-btn" data-tz="utc"   onclick="setHourlyTZ('utc')">UTC</button>
          </div>
        </div>
      </div>
      <div class="chart-wrap"><canvas id="chart-hourly"></canvas></div>
    </div>
    <div class="chart-card" id="sec-models" data-card="model-chart">
      <h2><span class="card-caret">&#9656;</span>By Model</h2>
      <div class="chart-wrap"><canvas id="chart-model"></canvas></div>
    </div>
    <div class="chart-card" id="sec-projects" data-card="project-chart">
      <h2><span class="card-caret">&#9656;</span>Top Projects by Tokens</h2>
      <div class="chart-wrap"><canvas id="chart-project"></canvas></div>
    </div>
    <div class="chart-card wide" id="sec-subagents" data-card="subagent-chart">
      <h2><span class="card-caret">&#9656;</span><span id="subagent-chart-title">Subagent Tokens by Type</span></h2>
      <div class="chart-wrap" id="subagent-chart-wrap"><canvas id="chart-subagent"></canvas></div>
      <p class="source-note" id="subagent-source-note" hidden>Subagent usage is available for Claude Code.</p>
    </div>
  </div>
  <div class="table-card" id="sec-cost-model" data-card="cost-by-model">
    <div class="section-title"><span class="card-caret">&#9656;</span>Cost by Model</div>
    <table>
      <thead><tr>
        <th>Model</th>
        <th class="sortable" onclick="setModelSort('turns')">Turns <span class="sort-icon" id="msort-turns"></span></th>
        <th class="sortable" onclick="setModelSort('input')">Input <span class="sort-icon" id="msort-input"></span></th>
        <th class="sortable" onclick="setModelSort('output')">Output <span class="sort-icon" id="msort-output"></span></th>
        <th class="sortable" onclick="setModelSort('cache_read')">Cache Read <span class="sort-icon" id="msort-cache_read"></span></th>
        <th class="sortable" onclick="setModelSort('cache_creation')">Cache Creation <span class="sort-icon" id="msort-cache_creation"></span></th>
        <th class="sortable" onclick="setModelSort('cost')">Est. Cost <span class="sort-icon" id="msort-cost"></span></th>
      </tr></thead>
      <tbody id="model-cost-body"></tbody>
    </table>
    <div class="table-foot" id="model-cost-foot"></div>
  </div>
  <div class="table-card" id="sec-dispatches" data-card="dispatches">
    <div class="section-header"><div class="section-title"><span class="card-caret">&#9656;</span>Top Subagent Dispatches <span class="info-icon" tabindex="0" role="img" aria-label="About this table" title="Ranked by total tokens. &quot;unknown&quot; means the parent dispatch record wasn't found."><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/></svg></span></div><button class="export-btn" onclick="exportDispatchesCSV()" title="Export all filtered subagent dispatches to CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Type</th><th>Started</th><th>Model</th><th>Turns</th><th>Tool Uses</th>
        <th>Duration</th><th>Input</th><th>Output</th><th>Cache Read</th><th>Tokens</th><th>Est. Cost</th>
      </tr></thead>
      <tbody id="dispatches-body"></tbody>
    </table>
    <div class="table-foot" id="dispatches-foot"></div>
    <p class="source-note" id="dispatch-source-note" hidden>Subagent dispatches are available for Claude Code.</p>
  </div>
  <div class="table-card" id="sec-sessions" data-card="sessions">
    <div class="section-header"><div class="section-title"><span class="card-caret">&#9656;</span>Recent Sessions</div><button class="export-btn" onclick="exportSessionsCSV()" title="Export all filtered sessions to CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Session</th>
        <th class="tool-column" hidden>Tool</th>
        <th>Project</th>
        <th>Title</th>
        <th class="sortable" onclick="setSessionSort('last')">Last Active <span class="sort-icon" id="sort-icon-last"></span></th>
        <th class="sortable" onclick="setSessionSort('duration_min')">Duration <span class="sort-icon" id="sort-icon-duration_min"></span></th>
        <th>Model</th>
        <th class="sortable" onclick="setSessionSort('turns')">Turns <span class="sort-icon" id="sort-icon-turns"></span></th>
        <th class="sortable" onclick="setSessionSort('input')">Input <span class="sort-icon" id="sort-icon-input"></span></th>
        <th class="sortable" onclick="setSessionSort('output')">Output <span class="sort-icon" id="sort-icon-output"></span></th>
        <th class="sortable" onclick="setSessionSort('cost')">Est. Cost <span class="sort-icon" id="sort-icon-cost"></span></th>
      </tr></thead>
      <tbody id="sessions-body"></tbody>
    </table>
    <div class="table-foot" id="sessions-foot"></div>
  </div>
  <div class="table-card" id="sec-cost-project" data-card="cost-by-project">
    <div class="section-header"><div class="section-title"><span class="card-caret">&#9656;</span>Cost by Project</div><button class="export-btn" onclick="exportProjectsCSV()" title="Export all projects to CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Project</th>
        <th class="tool-column" hidden>Tool</th>
        <th class="sortable" onclick="setProjectSort('sessions')">Sessions <span class="sort-icon" id="psort-sessions"></span></th>
        <th class="sortable" onclick="setProjectSort('turns')">Turns <span class="sort-icon" id="psort-turns"></span></th>
        <th class="sortable" onclick="setProjectSort('input')">Input <span class="sort-icon" id="psort-input"></span></th>
        <th class="sortable" onclick="setProjectSort('output')">Output <span class="sort-icon" id="psort-output"></span></th>
        <th class="sortable" onclick="setProjectSort('cost')">Est. Cost <span class="sort-icon" id="psort-cost"></span></th>
      </tr></thead>
      <tbody id="project-cost-body"></tbody>
    </table>
    <div class="table-foot" id="project-cost-foot"></div>
  </div>
  <div class="table-card" id="sec-cost-branch" data-card="cost-by-branch">
    <div class="section-header"><div class="section-title"><span class="card-caret">&#9656;</span>Cost by Project &amp; Branch</div><button class="export-btn" onclick="exportProjectBranchCSV()" title="Export project+branch breakdown to CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Project</th>
        <th class="tool-column" hidden>Tool</th>
        <th>Branch</th>
        <th class="sortable" onclick="setProjectBranchSort('sessions')">Sessions <span class="sort-icon" id="pbsort-sessions"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('turns')">Turns <span class="sort-icon" id="pbsort-turns"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('input')">Input <span class="sort-icon" id="pbsort-input"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('output')">Output <span class="sort-icon" id="pbsort-output"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('cost')">Est. Cost <span class="sort-icon" id="pbsort-cost"></span></th>
      </tr></thead>
      <tbody id="project-branch-cost-body"></tbody>
    </table>
    <div class="table-foot" id="project-branch-cost-foot"></div>
  </div>
</div>

<footer>
  <div class="footer-content">
    <p class="pricing-note">Estimates use December 2026 <a href="https://claude.com/pricing#api" target="_blank">Anthropic</a> and <a href="https://developers.openai.com/api/docs/pricing" target="_blank">OpenAI</a> API prices for models with known rates. The estimates show what API usage would cost. Subscription charges for Claude or ChatGPT follow your plan.</p>
    <p>
      GitHub: <a href="https://github.com/phuryn/claude-usage" target="_blank">https://github.com/phuryn/claude-usage</a>
      &nbsp;&middot;&nbsp;
      Created by: <a href="https://www.productcompass.pm" target="_blank">The Product Compass Newsletter</a>
      &nbsp;&middot;&nbsp;
      License: MIT
    </p>
    <p id="footer-meta"></p>
  </div>
</footer>

<script>
// ── Helpers ────────────────────────────────────────────────────────────────
function esc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// ── State ──────────────────────────────────────────────────────────────────
let rawData = null;
let selectedModels = new Set();
let selectedTool = 'all';
const TOOL_LABELS = { claude: 'Claude Code', codex: 'Codex' };
let allModelsList = [];
let selectedRange = '30d';
let charts = {};
let sessionSortCol = 'last';
let modelSortCol = 'cost';
let modelSortDir = 'desc';
let projectSortCol = 'cost';
let projectSortDir = 'desc';
let branchSortCol = 'cost';
let branchSortDir = 'desc';
let lastFilteredSessions = [];
let lastByModel = [];
let lastByProject = [];
let lastByProjectBranch = [];
let lastFilteredDispatches = [];
let sessionSortDir = 'desc';

// Tables reveal rows in steps: 10 -> 25 -> 50, capped at 50 because rendering
// more than that visibly hurts performance. Past 50 the footer offers a
// "Download CSV to see more" link instead of another in-table step, plus a
// Show less button that resets straight back to 10. Limits persist across
// re-renders so sorting/filtering keeps the user's chosen depth (visible rows
// always reflect the active sort).
const TABLE_STEPS = [10, 25, 50];
const TABLE_MAX = TABLE_STEPS[TABLE_STEPS.length - 1];  // hard cap on in-table rows
// Don't paginate a table that barely exceeds the first step — paging away one or
// two rows just to show a "Show more" button is more annoying than helpful. Below
// this many rows a table always renders in full (no toggle).
const PAGINATE_THRESHOLD = 12;
function nextTableLimit(current, total) {
  for (const s of TABLE_STEPS) {
    if (s > current && s < total) return s;
  }
  return Math.min(total, TABLE_MAX);  // reveal everything, but never past the cap
}
// Rows to actually show: everything when the table is small enough to skip
// paging, otherwise the user's current step.
function shownCount(limit, total) {
  return total <= PAGINATE_THRESHOLD ? total : limit;
}
let modelLimit = TABLE_STEPS[0];
let sessionsLimit = TABLE_STEPS[0];
let projectLimit = TABLE_STEPS[0];
let branchLimit = TABLE_STEPS[0];
let dispatchesLimit = TABLE_STEPS[0];
let hourlyTZ = 'local';  // 'local' or 'utc'

// ── Peak-hour config ───────────────────────────────────────────────────────
// Anthropic throttles Mon–Fri 05:00–11:00 PT. We approximate as fixed UTC hours
// 12–17 (matches PDT; during PST the window shifts by 1h — accepted simplification).
const PEAK_HOURS_UTC = new Set([12, 13, 14, 15, 16, 17]);

function isPeakHour(displayHour, tzMode) {
  if (tzMode === 'utc') return PEAK_HOURS_UTC.has(displayHour);
  const offsetMinutes = rawData?.server_utc_offset_minutes;
  if (!Number.isFinite(offsetMinutes)) return false;
  const offsetHours = Math.round(offsetMinutes / 60);
  return PEAK_HOURS_UTC.has(((displayHour - offsetHours) % 24 + 24) % 24);
}

function formatHourLabel(h) {
  return String(h).padStart(2, '0') + ':00';
}

function tzDisplayName(tzMode) {
  return tzMode === 'utc' ? 'UTC' : 'Server local';
}

// ── Pricing (Anthropic API, December 2026) ─────────────────────────────────
const PRICING = {
  // Anthropic API prices per million tokens, from
  // https://platform.claude.com/docs/en/about-claude/pricing (checked 2026-12-01).
  // Keep in sync with cli.py PRICING (a parity test checks all four prices).
  // cache_write is the 5-minute-TTL write (1.25x input); 1-hour-TTL writes are
  // billed at 2x input, see calcCost. Haiku 5.5 is its up-to-100K-token price:
  // prompts over 100K cost 5x, which per-day rows can't tell apart.
  'claude-fable-5-2':  { input:  8.00, output: 40.00, cache_write:  10.00, cache_read: 0.20 },
  'claude-mythos-5-2': { input:  8.00, output: 40.00, cache_write:  10.00, cache_read: 0.20 },
  'claude-fable-5-1':  { input: 10.00, output: 50.00, cache_write:  12.50, cache_read: 0.25 },
  'claude-mythos-5-1': { input: 10.00, output: 50.00, cache_write:  12.50, cache_read: 0.25 },
  'claude-fable-5':    { input: 10.00, output: 50.00, cache_write:  12.50, cache_read: 1.00 },
  'claude-mythos-5':   { input: 10.00, output: 50.00, cache_write:  12.50, cache_read: 1.00 },
  'claude-opus-5-5':   { input:  4.00, output: 20.00, cache_write:   5.00, cache_read: 0.20 },
  'claude-opus-5':     { input:  5.00, output: 25.00, cache_write:   6.25, cache_read: 0.50 },
  'claude-opus-4-8':   { input:  5.00, output: 25.00, cache_write:   6.25, cache_read: 0.50 },
  'claude-opus-4-7':   { input:  5.00, output: 25.00, cache_write:   6.25, cache_read: 0.50 },
  'claude-opus-4-6':   { input:  5.00, output: 25.00, cache_write:   6.25, cache_read: 0.50 },
  'claude-opus-4-5':   { input:  5.00, output: 25.00, cache_write:   6.25, cache_read: 0.50 },
  'claude-sonnet-5-5': { input:  2.00, output: 10.00, cache_write:   2.50, cache_read: 0.10 },
  'claude-sonnet-5':   { input:  2.00, output: 10.00, cache_write:   2.50, cache_read: 0.20 },
  'claude-sonnet-4-7': { input:  3.00, output: 15.00, cache_write:   3.75, cache_read: 0.30 },
  'claude-sonnet-4-6': { input:  3.00, output: 15.00, cache_write:   3.75, cache_read: 0.30 },
  'claude-sonnet-4-5': { input:  3.00, output: 15.00, cache_write:   3.75, cache_read: 0.30 },
  'claude-haiku-5-5':  { input:  0.10, output:  0.50, cache_write:  0.125, cache_read: 0.01 },
  'claude-haiku-4-7':  { input:  1.00, output:  5.00, cache_write:   1.25, cache_read: 0.10 },
  'claude-haiku-4-6':  { input:  1.00, output:  5.00, cache_write:   1.25, cache_read: 0.10 },
  'claude-haiku-4-5':  { input:  1.00, output:  5.00, cache_write:   1.25, cache_read: 0.10 },
};

// OpenAI Standard API prices per million tokens, short then long, from
// https://developers.openai.com/api/docs/pricing (checked 2026-12-01).
// Historical presets also use https://developers.openai.com/api/docs/models/
// model pages. Daybreak Blue and Red use their documented default snapshots,
// gpt-5.6-sol and gpt-5.6-cyber, respectively.
// Reasoning is included in output. Writes use 30-minute pricing because rollouts
// omit TTL (no writes observed in the sampled responses). Long rates apply to
// the whole request above 272,000 input tokens, including cache.
const OPENAI_PRICING = {
  'gpt-6.2-astra': [
    { input: 8, cache_read: 0.4, output: 40, cache_write: 10, cache_write_12h: 20 },
    { input: 16, cache_read: 0.8, output: 60, cache_write: 20, cache_write_12h: 40 },
  ],
  'gpt-6.2-sol': [
    { input: 2, cache_read: 0.1, output: 10, cache_write: 2.5, cache_write_12h: 5 },
    { input: 4, cache_read: 0.2, output: 15, cache_write: 5, cache_write_12h: 10 },
  ],
  'gpt-6.1-sol': [
    { input: 2, cache_read: 0.1, output: 10, cache_write: 2.5, cache_write_12h: 5 },
    { input: 4, cache_read: 0.2, output: 15, cache_write: 5, cache_write_12h: 10 },
  ],
  'gpt-6.1-terra': [
    { input: 1, cache_read: 0.05, output: 5, cache_write: 1.25, cache_write_12h: 2.5 },
    { input: 2, cache_read: 0.1, output: 7.5, cache_write: 2.5, cache_write_12h: 5 },
  ],
  'gpt-6-astra': [
    { input: 10, cache_read: 1, output: 50, cache_write: 12.5, cache_write_12h: 25 },
    { input: 20, cache_read: 2, output: 75, cache_write: 25, cache_write_12h: 50 },
  ],
  'gpt-6-sol': [
    { input: 2, cache_read: 0.2, output: 10, cache_write: 2.5, cache_write_12h: 5 },
    { input: 4, cache_read: 0.4, output: 15, cache_write: 5, cache_write_12h: 10 },
  ],
  'gpt-6-luna': [
    { input: 0.1, cache_read: 0.01, output: 0.5, cache_write: 0.125, cache_write_12h: 0.25 },
    { input: 0.2, cache_read: 0.02, output: 0.75, cache_write: 0.25, cache_write_12h: 0.5 },
  ],
  'gpt-5.6-sol': [
    { input: 4, cache_read: 0.4, output: 20, cache_write: 5, cache_write_12h: 10 },
    { input: 8, cache_read: 0.8, output: 30, cache_write: 10, cache_write_12h: 20 },
  ],
  'gpt-daybreak-blue-latest': [
    { input: 4, cache_read: 0.4, output: 20, cache_write: 5, cache_write_12h: 10 },
    { input: 8, cache_read: 0.8, output: 30, cache_write: 10, cache_write_12h: 20 },
  ],
  'gpt-daybreak-red-latest': [
    { input: 12.5, cache_read: 1.25, output: 75, cache_write: 15.625, cache_write_12h: 31.25 },
  ],
  'gpt-5.6-terra': [
    { input: 2, cache_read: 0.2, output: 12, cache_write: 2.5, cache_write_12h: 5 },
    { input: 4, cache_read: 0.4, output: 18, cache_write: 5, cache_write_12h: 10 },
  ],
  'gpt-5.6-luna': [
    { input: 0.2, cache_read: 0.02, output: 1.2, cache_write: 0.25, cache_write_12h: 0.5 },
    { input: 0.4, cache_read: 0.04, output: 1.8, cache_write: 0.5, cache_write_12h: 1 },
  ],
  'gpt-5.5': [
    { input: 5, cache_read: 0.5, output: 30, cache_write: 0 },
    { input: 10, cache_read: 1, output: 45, cache_write: 0 },
  ],
  'gpt-5.4': [
    { input: 2.5, cache_read: 0.25, output: 15, cache_write: 0 },
    { input: 5, cache_read: 0.5, output: 22.5, cache_write: 0 },
  ],
  'gpt-5.4-mini': [{ input: 0.75, cache_read: 0.075, output: 4.5, cache_write: 0 }],
  'gpt-5.4-nano': [{ input: 0.2, cache_read: 0.02, output: 1.25, cache_write: 0 }],
  'gpt-5.3-codex': [{ input: 1.75, cache_read: 0.175, output: 14, cache_write: 0 }],
  'gpt-5.2-codex': [{ input: 1.75, cache_read: 0.175, output: 14, cache_write: 0 }],
  'gpt-5.2': [{ input: 1.75, cache_read: 0.175, output: 14, cache_write: 0 }],
  'gpt-5.1-codex': [{ input: 1.25, cache_read: 0.125, output: 10, cache_write: 0 }],
  'gpt-5.1-codex-max': [{ input: 1.25, cache_read: 0.125, output: 10, cache_write: 0 }],
  'gpt-5.1-codex-mini': [{ input: 0.25, cache_read: 0.025, output: 2, cache_write: 0 }],
  'gpt-5.1': [{ input: 1.25, cache_read: 0.125, output: 10, cache_write: 0 }],
  'gpt-5-codex': [{ input: 1.25, cache_read: 0.125, output: 10, cache_write: 0 }],
  'gpt-5': [{ input: 1.25, cache_read: 0.125, output: 10, cache_write: 0 }],
  'gpt-5-mini': [{ input: 0.25, cache_read: 0.025, output: 2, cache_write: 0 }],
  'gpt-5-nano': [{ input: 0.05, cache_read: 0.005, output: 0.4, cache_write: 0 }],
  'gpt-4.1': [{ input: 2, cache_read: 0.5, output: 8, cache_write: 0 }],
  'codex-mini-latest': [{ input: 1.5, cache_read: 0.375, output: 6, cache_write: 0 }],
  'o3': [{ input: 2, cache_read: 0.5, output: 8, cache_write: 0 }],
  'o4-mini': [{ input: 1.1, cache_read: 0.275, output: 4.4, cache_write: 0 }],
};

function isBillable(model, source) {
  return getPricing(model, false, source) !== null;
}

function getPricing(model, longContext = false, source) {
  if (!model) return null;
  if (source !== 'claude') {
    const base = model.replace(/-[0-9]{4}(?:-[0-9]{2}-[0-9]{2}|[0-9]{4})$/, '');
    const prices = OPENAI_PRICING[model] ?? OPENAI_PRICING[base];
    if (Array.isArray(prices)) return longContext && prices[1] ? prices[1] : prices[0];
  }
  if (source === 'codex' || /(^|[/.:_-])gpt/i.test(model)) return null;
  if (Object.prototype.hasOwnProperty.call(PRICING, model)) return PRICING[model];
  // Longest key the id starts with, ending at a boundary: handles date-suffixed
  // ids, keeps 'claude-sonnet-5-5-...' off the shorter 'claude-sonnet-5' key,
  // and keeps 'claude-fable-5-20260601' (Fable 5 + date) off 'claude-fable-5-2'.
  let best = null;
  for (const key of Object.keys(PRICING)) {
    if (!model.startsWith(key) || /[a-z0-9]/i.test(model.charAt(key.length))) continue;
    if (!best || key.length > best.length) best = key;
  }
  if (best) return PRICING[best];
  const m = model.toLowerCase();
  if (m.includes('fable') || m.includes('mythos')) return PRICING['claude-fable-5'];
  if (m.includes('opus'))   return PRICING['claude-opus-4-8'];
  if (m.includes('sonnet')) return PRICING['claude-sonnet-4-6'];
  if (m.includes('haiku'))  return PRICING['claude-haiku-4-5'];
  return null;
}

// Cache writes bill at 1.25x base input for the 5-minute TTL (p.cache_write)
// and 2x for the 1-hour TTL. cacheCreation is the total and cacheCreation1h
// the 1-hour portion, so the remainder is the 5-minute portion. Omitting the
// last argument bills everything at the 5-minute rate, as before.
const CACHE_WRITE_1H_MULTIPLIER = 2.0;

function calcCost(model, inp, out, cacheRead, cacheCreation, cacheCreation1h = 0, longContext = false, source) {
  const p = getPricing(model, longContext, source);
  if (!p) return 0;
  let cc1h = Math.max(0, Math.min(cacheCreation1h, cacheCreation));
  if (cc1h && (source === 'codex' || (source == null && getPricing(model, false, 'codex')))) cc1h = 0;
  const shortWrites = cacheCreation - cc1h;
  return (
    inp       * p.input       / 1e6 +
    out       * p.output      / 1e6 +
    cacheRead * p.cache_read  / 1e6 +
    shortWrites * p.cache_write / 1e6 +
    cc1h      * p.input * CACHE_WRITE_1H_MULTIPLIER / 1e6
  );
}

// Cost of any row the server sends (daily, session, dispatch) or the client
// aggregates: every one carries cache_creation_1h, so going through here means
// no call site can forget the 1-hour share and price it at the 5-minute rate.
function rowCost(r) {
  return calcCost(r.model, r.input, r.output, r.cache_read, r.cache_creation,
                  r.cache_creation_1h || 0, r.long_context, r.source);
}

function cacheWriteCost(r) {
  return rowCost({ ...r, input: 0, output: 0, cache_read: 0 });
}

// Prices a session's tokens per turn model (via its by_model breakdown)
// instead of its single primary model, so sub-agent turns on cheaper models
// aren't billed at the session's main-model rate. Falls back to rowCost on
// the session totals for old DBs / an empty breakdown.
function sessionCost(s) {
  if (s.by_model && s.by_model.length) {
    return s.by_model.reduce((sum, m) => sum + rowCost(m), 0);
  }
  return rowCost(s);
}

// A session can be billable even when its primary model isn't (e.g. a
// non-billable main model that dispatched a billable sub-agent), so this
// checks the whole breakdown rather than just s.model.
function sessionIsBillable(s) {
  if (s.by_model && s.by_model.length) {
    return s.by_model.some(m => isBillable(m.model, m.source));
  }
  return isBillable(s.model, s.source);
}

// ── Formatting ─────────────────────────────────────────────────────────────
function fmt(n) {
  if (n >= 1e9) return (n/1e9).toFixed(2)+'B';
  if (n >= 1e6) return (n/1e6).toFixed(2)+'M';
  if (n >= 1e3) return (n/1e3).toFixed(1)+'K';
  return n.toLocaleString();
}
function fmtCost(c)    { return '$' + c.toLocaleString(undefined, { minimumFractionDigits: 4, maximumFractionDigits: 4 }); }
function fmtCostBig(c) { return '$' + c.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }

// ── Chart colors ───────────────────────────────────────────────────────────
// Warm/neutral palette kept in sync with the CSS :root variables so charts match
// the Claude Code interface (less blue). Chart legends/axes use C.axis (a touch
// lighter than --muted so small labels stay legible on the dark card); grid uses
// C.border. The theme-dependent keys are swapped in place by applyTheme() —
// every chart is destroyed and rebuilt on render, so a repaint picks them up.
const CHART_THEMES = {
  dark: {
    text:   '#BFBFBF',
    muted:  '#4F4F50',
    axis:   '#6F6F70',
    border: '#2C2D2E',
    card:   '#1E1F20',
    blue:   '#48A0C7',
    green:  '#74C991',
    red:    '#C74E39',
    accent: '#d97757',
  },
  light: {  // mirrors the html[data-theme="light"] CSS variables
    text:   '#3A3A38',
    muted:  '#8F8D85',
    axis:   '#75736C',
    border: '#E6E4DE',
    card:   '#FDFCFB',
    blue:   '#2F7FA6',
    green:  '#3D8B5F',
    red:    '#B0402C',
    accent: '#C05F3C',
  },
};
const C = {
  ...CHART_THEMES.dark,
  amber:  '#D9A84E',
  purple: '#9B7EC7',
  teal:   '#5BB8A3',
  mauve:  '#C77E9B',
};
const TOKEN_COLORS = {
  input:          'rgba(72,160,199,0.85)',   // blue
  output:         'rgba(217,119,87,0.85)',    // accent / coral
  cache_read:     'rgba(116,201,145,0.75)',   // green
  cache_creation: 'rgba(217,168,78,0.75)',    // amber
};
// Hover lifts on a dark theme: bars/series go to full opacity (a touch brighter).
const TOKEN_HOVER = {
  input:          'rgba(72,160,199,1)',
  output:         'rgba(217,119,87,1)',
  cache_read:     'rgba(116,201,145,1)',
  cache_creation: 'rgba(217,168,78,1)',
};
// Donut / categorical palette — warm, Anthropic-leaning (clay, tan, sage, dusty
// blue, mauve, ochre, taupe, terracotta) rather than a saturated rainbow.
const MODEL_COLORS = ['#D97757','#C9A26B','#7FA98C','#6E97A8','#B98AA0','#D9A84E','#A88B6A','#C2705A'];

// Subagent type swatches (table tag tint) — warm/neutral, matching the palette.
const AGENT_TYPE_COLORS = {
  'general-purpose':   '#6E97A8',
  'Explore':           '#9B7EC7',
  'Plan':              '#D9A84E',
  'claude-code-guide': '#48A0C7',
  'auto-compact':      '#A88B6A',
  'unknown':           '#4F4F50',
};
function colorForAgentType(t) {
  return Object.prototype.hasOwnProperty.call(AGENT_TYPE_COLORS, t) ? AGENT_TYPE_COLORS[t] : '#7FA98C';
}
function fmtDuration(ms) {
  if (!ms || ms < 0) return '—';
  const s = Math.round(ms / 1000);
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60), r = s % 60;
  if (m < 60) return r ? `${m}m${r}s` : `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h${m % 60}m`;
}

// Tooltip color swatches: solid fill, no border (Chart.js's default draws a
// bordered box that looked offset/inconsistent). Lines use their solid stroke
// color instead of the translucent area fill.
Chart.defaults.color = C.axis;
// This page recreates charts when filters change. Chart.js 4.4.0 can run a
// delayed resize after a chart is destroyed, so use its immediate resize path.
Chart.defaults.resizeDelay = 0;
// multiKeyBackground defaults to white and is drawn behind each tooltip swatch,
// peeking out as a thin white border on plain-box charts — make it transparent.
Chart.defaults.plugins.tooltip.multiKeyBackground = 'transparent';
Chart.defaults.plugins.tooltip.callbacks.labelColor = (ctx) => {
  const ds = ctx.dataset || {};
  let col = Array.isArray(ds.backgroundColor) ? ds.backgroundColor[ctx.dataIndex] : ds.backgroundColor;
  if (ds.type === 'line') col = ds.borderColor;
  return { borderColor: col, backgroundColor: col, borderWidth: 0 };
};

// ── Theme ──────────────────────────────────────────────────────────────────
// Preference ('dark' | 'light' | 'system') persists in localStorage; the head
// script applied it before first paint. Here we keep the chart palette, the
// html[data-theme] attribute, and the header toggle in sync, and follow OS
// changes live while in 'system' mode.
const THEME_KEY = 'cu_theme';
const systemDarkMQ = window.matchMedia('(prefers-color-scheme: dark)');

function themePref() {
  try {
    const v = localStorage.getItem(THEME_KEY);
    if (v === 'dark' || v === 'light' || v === 'system') return v;
  } catch (e) {}
  return 'system';
}

function applyTheme() {
  const pref = themePref();
  const theme = (pref === 'dark' || (pref === 'system' && systemDarkMQ.matches)) ? 'dark' : 'light';
  document.documentElement.dataset.theme = theme;
  Object.assign(C, CHART_THEMES[theme]);
  Chart.defaults.color = C.axis;
  const trigger = document.getElementById('theme-trigger');
  if (trigger) trigger.dataset.pref = pref;  // CSS shows the matching icon
  document.querySelectorAll('.theme-option').forEach(btn =>
    btn.classList.toggle('active', btn.dataset.theme === pref)
  );
  if (rawData) applyFilter();  // repaint charts with the new palette
}

function setTheme(pref) {
  try { localStorage.setItem(THEME_KEY, pref); } catch (e) {}
  applyTheme();
  closeThemePanel();
}

function toggleThemePanel(event) {
  if (event) event.stopPropagation();
  const panel = document.getElementById('theme-panel');
  const trigger = document.getElementById('theme-trigger');
  const open = panel.hidden;
  panel.hidden = !open;
  trigger.classList.toggle('open', open);
  trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
}

function closeThemePanel() {
  const panel = document.getElementById('theme-panel');
  if (!panel || panel.hidden) return;
  panel.hidden = true;
  const trigger = document.getElementById('theme-trigger');
  trigger.classList.remove('open');
  trigger.setAttribute('aria-expanded', 'false');
}

document.addEventListener('click', (e) => {
  const sel = document.getElementById('theme-select');
  if (sel && !sel.contains(e.target)) closeThemePanel();
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeThemePanel(); });

// Older webviews may only support the deprecated addListener API.
if (systemDarkMQ.addEventListener) systemDarkMQ.addEventListener('change', () => { if (themePref() === 'system') applyTheme(); });
else if (systemDarkMQ.addListener) systemDarkMQ.addListener(() => { if (themePref() === 'system') applyTheme(); });

// Legend visibility must survive repaints (filter changes, auto-refresh, sort) —
// the charts are destroyed and rebuilt each render, which otherwise resets any
// series the user toggled off. We track hidden series by label per chart and
// reapply on rebuild: dataset charts via `dataset.hidden`, the doughnut via
// per-slice data visibility (see applyModelHidden).
const hiddenSeries = { daily: new Set(), hourly: new Set(), project: new Set(), model: new Set(), subagent: new Set() };
function legendToggle(key) {
  return (e, item, legend) => {
    const ci = legend.chart;
    const ds = ci.data.datasets[item.datasetIndex];
    ds.hidden = !ds.hidden;
    if (ds.hidden) hiddenSeries[key].add(ds.label); else hiddenSeries[key].delete(ds.label);
    ci.update();
  };
}

// ── Time range ─────────────────────────────────────────────────────────────
const RANGE_LABELS = { 'today': 'Today', 'week': 'This Week', 'month': 'This Month', 'prev-month': 'Previous Month', '7d': 'Last 7 Days', '30d': 'Last 30 Days', '90d': 'Last 90 Days', 'all': 'All Time' };
const RANGE_TICKS  = { 'today': 1, 'week': 7, 'month': 15, 'prev-month': 15, '7d': 7, '30d': 15, '90d': 13, 'all': 12 };
const VALID_RANGES = Object.keys(RANGE_LABELS);

function rangeIncludesToday(range) {
  if (!rawData) return false;
  const today = rawData.generated_at.slice(0, 10);
  const { start, end } = getRangeBounds(range, today);
  return (!start || today >= start) && (!end || today <= end);
}

function getRangeBounds(range, today = rawData.generated_at.slice(0, 10)) {
  if (range === 'all') return { start: null, end: null };
  if (range === 'today') return { start: today, end: today };

  // Use UTC for arithmetic on the server's date, independent of browser DST.
  const date = new Date(today + 'T00:00:00Z');
  const year = date.getUTCFullYear();
  const month = date.getUTCMonth();
  const day = date.getUTCDate();
  const iso = (m, d) => new Date(Date.UTC(year, m, d)).toISOString().slice(0, 10);
  if (range === 'week') {
    const monday = day - (date.getUTCDay() + 6) % 7;
    return { start: iso(month, monday), end: iso(month, monday + 6) };
  }
  if (range === 'month') {
    return { start: iso(month, 1), end: iso(month + 1, 0) };
  }
  if (range === 'prev-month') {
    return { start: iso(month - 1, 1), end: iso(month, 0) };
  }
  const days = range === '7d' ? 7 : range === '30d' ? 30 : 90;
  return { start: iso(month, day - days + 1), end: today };
}

function readURLRange() {
  const p = new URLSearchParams(window.location.search).get('range');
  return VALID_RANGES.includes(p) ? p : '30d';
}

function setRange(range) {
  selectedRange = range;
  const sel = document.getElementById('range-select');
  if (sel) sel.value = range;  // keep the dropdown in sync with programmatic calls
  updateURL();
  scheduleAutoRefresh();
  return loadData(true);
}

function setHourlyTZ(mode) {
  hourlyTZ = mode;
  document.querySelectorAll('.tz-btn').forEach(btn =>
    btn.classList.toggle('active', btn.dataset.tz === mode)
  );
  applyFilter();
}

// ── Model filter ───────────────────────────────────────────────────────────
function modelPriority(m) {
  const ml = m.toLowerCase();
  if (ml.includes('fable') || ml.includes('mythos')) return 0;
  if (ml.includes('opus'))   return 1;
  if (ml.includes('sonnet')) return 2;
  if (ml.includes('haiku'))  return 3;
  return 4;
}

function sortedModels(models) {
  return [...models].sort((a, b) => {
    const pa = modelPriority(a), pb = modelPriority(b);
    return pa !== pb ? pa - pb : a.localeCompare(b);
  });
}

// Compact display name for the collapsed trigger, e.g. "claude-opus-4-8" ->
// "Opus 4.8", "claude-fable-5" -> "Fable 5". Non-Anthropic ids fall back to the
// basename with any provider prefix and trailing date suffix stripped.
function shortModelName(m) {
  const ml = m.toLowerCase();
  let family = null;
  if (ml.includes('fable'))       family = 'Fable';
  else if (ml.includes('mythos')) family = 'Mythos';
  else if (ml.includes('opus'))   family = 'Opus';
  else if (ml.includes('sonnet')) family = 'Sonnet';
  else if (ml.includes('haiku'))  family = 'Haiku';
  if (family) {
    // Minor version is 1-2 digits, so a date suffix ("claude-sonnet-4-20250514")
    // isn't read as one.
    const two = m.match(/(\d+)[._-](\d{1,2})(?!\d)/);
    if (two) return family + ' ' + two[1] + '.' + two[2];
    const one = m.match(/(\d+)/);
    return one ? family + ' ' + one[1] : family;
  }
  let base = m.split('/').pop().split(':')[0];
  base = base.replace(/[-_]?\d{6,}.*$/, '');
  return base || m;
}

function readURLModels(allModels) {
  const param = new URLSearchParams(window.location.search).get('models');
  if (param === null) return new Set(defaultModels(allModels));
  const fromURL = new Set(param.split(',').map(s => s.trim()).filter(Boolean));
  return new Set(allModels.filter(m => fromURL.has(m)));
}

function defaultModels(allModels) {
  const codexModels = new Set(rawData?.codex_models);
  const defaults = allModels.filter(m => !codexModels.has(m) && isBillable(m, 'claude'));
  return [...new Set([...(defaults.length ? defaults : allModels), ...codexModels])];
}

function isDefaultModelSelection(allModels) {
  const expected = defaultModels(allModels);
  if (selectedModels.size !== expected.length) return false;
  return expected.every(m => selectedModels.has(m));
}

function buildFilterUI(allModels) {
  allModelsList = [...allModels];
  selectedModels = readURLModels(allModels);
  const sorted = sortedModels(allModels);
  const codexModels = new Set(rawData?.codex_models);
  const groups = [
    ['Anthropic', sorted.filter(m => !codexModels.has(m) && isBillable(m, 'claude'))],
    ['Codex', sorted.filter(m => codexModels.has(m))],
    ['Other providers', sorted.filter(m => !codexModels.has(m) && !isBillable(m, 'claude'))],
  ].filter(([, models]) => models.length);
  const rowHTML = m => {
    const checked = selectedModels.has(m);
    return `<label class="model-cb-label ${checked ? 'checked' : ''}" data-model="${esc(m)}" title="${esc(m)}">
      <input type="checkbox" value="${esc(m)}" ${checked ? 'checked' : ''} onchange="onModelToggle(this)">
      <span class="model-cb-box">&#10003;</span>
      <span class="model-cb-text">${esc(m)}</span>
    </label>`;
  };
  let html = '';
  for (const [label, models] of groups) {
    if (groups.length > 1) html += `<div class="model-group-label">${label}</div>`;
    html += models.map(rowHTML).join('');
  }
  document.getElementById('model-checkboxes').innerHTML = html;
  updateModelTriggerLabel();
}

// Collapsed trigger text, in priority order:
//   "All models"     — everything selected
//   "No models"      — nothing selected
//   "All Anthropic"  — every Anthropic model (opus/sonnet/haiku/mythos/fable)
//                      selected and no other provider; "+N" if some others too
//   "Fable 5, Opus 4.7 +5" — otherwise, first two names + overflow count
function updateModelTriggerLabel() {
  const labelEl = document.getElementById('model-trigger-label');
  if (!labelEl) return;
  const n = selectedModels.size;
  if (n === 0)                    { labelEl.textContent = 'No models';  return; }
  if (n === allModelsList.length) { labelEl.textContent = 'All models'; return; }
  const anthropic = allModelsList.filter(m => isBillable(m, 'claude'));
  const others    = allModelsList.filter(m => !isBillable(m, 'claude'));
  if (anthropic.length && anthropic.every(m => selectedModels.has(m))) {
    // n < total (handled above), so when others exist at least one is unselected.
    const otherSel = others.filter(m => selectedModels.has(m)).length;
    labelEl.textContent = otherSel ? 'All Anthropic +' + otherSel : 'All Anthropic';
    return;
  }
  const chosen = sortedModels(allModelsList).filter(m => selectedModels.has(m));
  const shown = chosen.slice(0, 2).map(shortModelName);
  const extra = chosen.length - shown.length;
  labelEl.textContent = shown.join(', ') + (extra > 0 ? ' +' + extra : '');
}

function toggleModelPanel(event) {
  if (event) event.stopPropagation();
  const panel = document.getElementById('model-panel');
  const trigger = document.getElementById('model-trigger');
  const open = panel.hidden;
  panel.hidden = !open;
  trigger.classList.toggle('open', open);
  trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
}

function closeModelPanel() {
  const panel = document.getElementById('model-panel');
  if (!panel || panel.hidden) return;
  panel.hidden = true;
  const trigger = document.getElementById('model-trigger');
  trigger.classList.remove('open');
  trigger.setAttribute('aria-expanded', 'false');
}

// Close the panel on outside click or Escape. Clicks inside #model-select
// (including the checkboxes and All/None) keep it open so multiple models can
// be toggled in one pass.
document.addEventListener('click', (e) => {
  const sel = document.getElementById('model-select');
  if (sel && !sel.contains(e.target)) closeModelPanel();
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModelPanel(); });

function onModelToggle(cb) {
  const label = cb.closest('label');
  if (cb.checked) { selectedModels.add(cb.value);    label.classList.add('checked'); }
  else            { selectedModels.delete(cb.value); label.classList.remove('checked'); }
  updateModelTriggerLabel();
  updateURL();
  applyFilter();
}

function selectAllModels() {
  document.querySelectorAll('#model-checkboxes input').forEach(cb => {
    cb.checked = true; selectedModels.add(cb.value); cb.closest('label').classList.add('checked');
  });
  updateModelTriggerLabel(); updateURL(); applyFilter();
}

function clearAllModels() {
  document.querySelectorAll('#model-checkboxes input').forEach(cb => {
    cb.checked = false; selectedModels.delete(cb.value); cb.closest('label').classList.remove('checked');
  });
  updateModelTriggerLabel(); updateURL(); applyFilter();
}

// ── URL persistence ────────────────────────────────────────────────────────
function updateURL() {
  const allModels = Array.from(document.querySelectorAll('#model-checkboxes input')).map(cb => cb.value);
  const params = new URLSearchParams();
  if (selectedRange !== '30d') params.set('range', selectedRange);
  if (!isDefaultModelSelection(allModels)) params.set('models', Array.from(selectedModels).join(','));
  const search = params.toString() ? '?' + params.toString() : '';
  history.replaceState(null, '', window.location.pathname + search);
}

// ── Session sort ───────────────────────────────────────────────────────────
function setSessionSort(col) {
  if (sessionSortCol === col) {
    sessionSortDir = sessionSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    sessionSortCol = col;
    sessionSortDir = 'desc';
  }
  updateSortIcons();
  applyFilter();
}

function updateSortIcons() {
  document.querySelectorAll('.sort-icon').forEach(el => el.textContent = '');
  const icon = document.getElementById('sort-icon-' + sessionSortCol);
  if (icon) icon.textContent = sessionSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortSessions(sessions) {
  return [...sessions].sort((a, b) => {
    let av, bv;
    if (sessionSortCol === 'cost') {
      av = sessionCost(a);
      bv = sessionCost(b);
    } else if (sessionSortCol === 'duration_min') {
      av = parseFloat(a.duration_min) || 0;
      bv = parseFloat(b.duration_min) || 0;
    } else if (sessionSortCol === 'last') {
      // Local wall times can repeat or go backwards when daylight saving ends.
      av = a.last_timestamp;
      bv = b.last_timestamp;
    } else {
      av = a[sessionSortCol] ?? 0;
      bv = b[sessionSortCol] ?? 0;
    }
    if (av < bv) return sessionSortDir === 'desc' ? 1 : -1;
    if (av > bv) return sessionSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

// ── Aggregation & filtering ────────────────────────────────────────────────
function setTool(tool) {
  selectedTool = tool;
  applyFilter();
}

function inTool(source) {
  return selectedTool === 'all' || (source || 'claude') === selectedTool;
}

function applyFilter() {
  if (!rawData || appliedLoad < rangeLoad) return;

  const { start, end } = getRangeBounds(selectedRange);

  const inRangeAndModel = r =>
    inTool(r.source) && selectedModels.has(r.model) && (!start || r.day >= start) && (!end || r.day <= end);
  const filteredDaily = rawData.daily_by_model.filter(inRangeAndModel);

  // Daily chart: aggregate by day
  const dailyMap = Object.create(null);
  for (const r of filteredDaily) {
    if (!dailyMap[r.day]) dailyMap[r.day] = { day: r.day, input: 0, output: 0, cache_read: 0, cache_creation: 0, cost: 0, cache_write_cost: 0 };
    const d = dailyMap[r.day];
    d.input          += r.input;
    d.output         += r.output;
    d.cache_read     += r.cache_read;
    d.cache_creation += r.cache_creation;
    d.cost           += rowCost(r);
    d.cache_write_cost += cacheWriteCost(r);
  }
  const daily = Object.values(dailyMap).sort((a, b) => a.day.localeCompare(b.day));

  // By model: aggregate tokens + turns from daily data
  const modelMap = Object.create(null);
  for (const r of filteredDaily) {
    if (!modelMap[r.model]) modelMap[r.model] = { model: r.model, input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0, sessions: 0, cost: 0, billable: false };
    const m = modelMap[r.model];
    m.input          += r.input;
    m.output         += r.output;
    m.cache_read     += r.cache_read;
    m.cache_creation += r.cache_creation;
    m.turns          += r.turns;
    m.cost           += rowCost(r);
    m.billable      ||= isBillable(r.model, r.source);
  }

  const filteredSessions = [];
  for (const session of rawData.sessions_all) {
    if (!inTool(session.source)) continue;
    const usage = session.by_day_model.filter(inRangeAndModel);
    if (!usage.length) continue;
    const models = new Set(usage.map(r => r.model));
    const row = { ...session, by_model: usage };
    if (!models.has(row.model)) {
      row.model = (row.source === 'codex' ? [...models].sort() : sortedModels(models))[0];
    }
    for (const field of ['input', 'output', 'cache_read', 'cache_creation', 'cache_creation_1h', 'turns']) {
      row[field] = usage.reduce((sum, r) => sum + r[field], 0);
    }
    for (const model of models) modelMap[model].sessions++;
    filteredSessions.push(row);
  }

  const byModel = Object.values(modelMap).sort((a, b) => (b.input + b.output) - (a.input + a.output));

  // By project: aggregate from filtered sessions
  const projMap = Object.create(null);
  for (const s of filteredSessions) {
    const key = JSON.stringify([s.project, s.source || 'claude']);
    if (!projMap[key]) projMap[key] = { project: s.project, source: s.source, input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0, sessions: 0, cost: 0 };
    const p = projMap[key];
    p.input          += s.input;
    p.output         += s.output;
    p.cache_read     += s.cache_read;
    p.cache_creation += s.cache_creation;
    p.turns          += s.turns;
    p.sessions++;
    p.cost += sessionCost(s);
  }
  const byProject = Object.values(projMap).sort((a, b) => (b.input + b.output) - (a.input + a.output));

  // By project+branch: aggregate from filtered sessions
  const projBranchMap = Object.create(null);
  for (const s of filteredSessions) {
    const key = JSON.stringify([s.project, s.branch, s.source || 'claude']);
    if (!projBranchMap[key]) projBranchMap[key] = { project: s.project, source: s.source, branch: s.branch || '', input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0, sessions: 0, cost: 0 };
    const pb = projBranchMap[key];
    pb.input          += s.input;
    pb.output         += s.output;
    pb.cache_read     += s.cache_read;
    pb.cache_creation += s.cache_creation;
    pb.turns          += s.turns;
    pb.sessions++;
    pb.cost += sessionCost(s);
  }
  const byProjectBranch = Object.values(projBranchMap).sort((a, b) => b.cost - a.cost);

  // Totals
  const totals = {
    sessions:       filteredSessions.length,
    turns:          byModel.reduce((s, m) => s + m.turns, 0),
    input:          byModel.reduce((s, m) => s + m.input, 0),
    output:         byModel.reduce((s, m) => s + m.output, 0),
    cache_read:     byModel.reduce((s, m) => s + m.cache_read, 0),
    cache_creation: byModel.reduce((s, m) => s + m.cache_creation, 0),
    cost:           byModel.reduce((s, m) => s + m.cost, 0),
    subagent_tokens: (rawData.subagent_by_type || [])
      .filter(inRangeAndModel)
      .reduce((s, r) => s + r.input + r.output + r.cache_read + r.cache_creation, 0),
  };

  // Apply the same local-day range before choosing the local or UTC hour.
  const hourlySrc = (rawData.hourly_by_model || []).filter(inRangeAndModel);
  const codexOnly = selectedTool === 'codex';
  const splitPeak = selectedTool === 'all' && rawData.codex_models?.length > 0;
  const hourlyAgg = aggregateHourly(hourlySrc, hourlyTZ, !codexOnly);
  document.getElementById('peak-legend').hidden = codexOnly;
  document.getElementById('peak-legend-scope').hidden = !splitPeak;
  document.getElementById('peak-source-note').hidden = !codexOnly;
  document.getElementById('cache-source-note').hidden = !codexOnly;
  document.getElementById('subagent-source-note').hidden = !codexOnly;
  document.getElementById('subagent-chart-wrap').hidden = codexOnly;
  document.querySelectorAll('#sec-dispatches table, #sec-dispatches .export-btn').forEach(el => {
    el.hidden = codexOnly;
  });
  document.getElementById('dispatch-source-note').hidden = !codexOnly;

  // Subagent breakdown by type (filtered by range + selected models)
  const subagentTypeMap = Object.create(null);
  for (const r of (rawData.subagent_by_type || [])) {
    if (!inRangeAndModel(r)) continue;
    const k = r.agent_type;
    if (!subagentTypeMap[k]) subagentTypeMap[k] = { agent_type: k, input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0 };
    const m = subagentTypeMap[k];
    m.input += r.input; m.output += r.output;
    m.cache_read += r.cache_read; m.cache_creation += r.cache_creation;
    m.turns += r.turns;
  }
  const byAgentType = Object.values(subagentTypeMap).sort((a, b) =>
    (b.input + b.output + b.cache_read + b.cache_creation) -
    (a.input + a.output + a.cache_read + a.cache_creation));

  // Top dispatches: filter by range + selected model. Keep the full filtered set
  // (already ranked by tokens server-side) so the table can page it like Recent
  // Sessions — show more/less plus CSV export of everything.
  const filteredDispatches = (rawData.top_dispatches || []).filter(d =>
    inRangeAndModel({ ...d, day: d.start_date })
  );

  // Update daily chart title
  document.getElementById('daily-chart-title').textContent = 'Daily Token Usage \u2014 ' + RANGE_LABELS[selectedRange];
  document.getElementById('hourly-chart-title').textContent = 'Average Hourly Distribution \u2014 ' + RANGE_LABELS[selectedRange];
  document.getElementById('subagent-chart-title').textContent = 'Subagent Tokens by Type \u2014 ' + RANGE_LABELS[selectedRange];

  renderStats(totals);
  renderDailyChart(daily);
  const history = rawData.daily_by_model.filter(r => inTool(r.source));
  const cacheStart = start ?? history[0]?.day;
  const cacheEnd = end ?? history[history.length - 1]?.day;
  const writeCost = daily.reduce((sum, d) => sum + d.cache_write_cost, 0);
  renderCacheHitChart(dailyMap, totals, writeCost, cacheStart, cacheEnd);
  renderHourlyChart(hourlyAgg, splitPeak);
  renderModelChart(byModel);
  renderProjectChart(byProject);
  renderSubagentChart(byAgentType);
  lastFilteredDispatches = filteredDispatches;
  renderTopDispatches(lastFilteredDispatches);
  lastFilteredSessions = sortSessions(filteredSessions);
  lastByModel = byModel;
  lastByProject = sortProjects(byProject);
  lastByProjectBranch = sortProjectBranch(byProjectBranch);
  renderSessionsTable(lastFilteredSessions);
  renderModelCostTable(lastByModel);
  renderProjectCostTable(lastByProject);
  renderProjectBranchCostTable(lastByProjectBranch);
}

// ── Renderers ──────────────────────────────────────────────────────────────
function renderStats(t) {
  const rangeLabel = RANGE_LABELS[selectedRange].toLowerCase();
  const stats = [
    { label: 'Sessions',       value: t.sessions.toLocaleString(), sub: rangeLabel },
    { label: 'Turns',          value: fmt(t.turns),                sub: rangeLabel },
    { label: 'Input Tokens',   value: fmt(t.input),                sub: rangeLabel },
    { label: 'Output Tokens',  value: fmt(t.output),               sub: rangeLabel },
    { label: 'Subagent Tokens', value: selectedTool === 'codex' ? '—' : fmt(t.subagent_tokens || 0),
      sub: selectedTool === 'codex' ? 'Claude Code only' : 'included in totals' },
    { label: 'Cache Read',     value: fmt(t.cache_read),           sub: 'from prompt cache' },
    { label: 'Cache Creation', value: fmt(t.cache_creation),       sub: 'writes to prompt cache' },
    { label: 'Est. Cost',      value: fmtCostBig(t.cost),          sub: 'API pricing, Dec 2026', color: C.green },
  ];
  document.getElementById('stats-row').innerHTML = stats.map(s => `
    <div class="stat-card">
      <div class="label">${s.label}</div>
      <div class="value" style="${s.color ? 'color:' + s.color : ''}">${esc(s.value)}</div>
      ${s.sub ? `<div class="sub">${esc(s.sub)}</div>` : ''}
    </div>
  `).join('');
}

// Bucket rows into 24 hours (display-TZ), summing turns + output, and count
// the unique days in the input so the caller can compute per-day averages.
function aggregateHourly(rows, tzMode, showPeak = true) {
  const byHour = Array.from({ length: 24 }, () => ({
    claude: { turns: 0, output: 0 },
    codex: { turns: 0, output: 0 },
  }));
  const days = new Set();
  for (const r of rows) {
    const displayHour = tzMode === 'utc' ? r.hour : r.local_hour;
    const bucket = byHour[displayHour][r.source === 'codex' ? 'codex' : 'claude'];
    bucket.turns += r.turns || 0;
    bucket.output += r.output || 0;
    if (r.day) days.add(r.day);
  }
  const dayCount = days.size;
  const hours = byHour.map((byTool, hour) => {
    const { claude, codex } = byTool;
    const totalTurns = claude.turns + codex.turns;
    return {
      hour, byTool, totalTurns,
      avgTurns:  dayCount ? totalTurns / dayCount : 0,
      avgOutput: dayCount ? (claude.output + codex.output) / dayCount : 0,
      peak:      showPeak && isPeakHour(hour, tzMode),
    };
  });
  return { hours, dayCount };
}

function renderHourlyChart(agg, splitPeak = false) {
  const dayCountEl = document.getElementById('hourly-day-count');
  dayCountEl.textContent = agg.dayCount
    ? agg.dayCount + ' day' + (agg.dayCount === 1 ? '' : 's') + ' averaged · ' + tzDisplayName(hourlyTZ)
    : 'No data · ' + tzDisplayName(hourlyTZ);

  const ctx = document.getElementById('chart-hourly').getContext('2d');
  if (charts.hourly) charts.hourly.destroy();

  const labels = agg.hours.map(h => formatHourLabel(h.hour));
  const turns  = agg.hours.map(h => h.avgTurns);
  const output = agg.hours.map(h => h.avgOutput);
  const barColors      = agg.hours.map(h => h.peak ? 'rgba(199,78,57,0.9)' : TOKEN_COLORS.input);
  const barHoverColors = agg.hours.map(h => h.peak ? 'rgba(199,78,57,1)'   : TOKEN_HOVER.input);

  charts.hourly = new Chart(ctx, {
    data: {
      labels: labels,
      datasets: [
        {
          type: 'bar',
          label: 'Avg turns / hour',
          hidden: hiddenSeries.hourly.has('Avg turns / hour'),
          data: turns,
          backgroundColor: barColors,
          hoverBackgroundColor: barHoverColors,
          pointStyle: 'rect',
          yAxisID: 'y',
          order: 2,
        },
        {
          type: 'line',
          label: 'Avg output tokens / hour',
          hidden: hiddenSeries.hourly.has('Avg output tokens / hour'),
          data: output,
          borderColor: TOKEN_COLORS.output,
          backgroundColor: 'rgba(217,119,87,0.15)',
          borderWidth: 2,
          pointRadius: 2,
          pointHoverRadius: 4,
          pointHoverBackgroundColor: TOKEN_HOVER.output,
          pointStyle: 'circle',
          pointBackgroundColor: TOKEN_COLORS.output,
          pointBorderColor: TOKEN_COLORS.output,
          tension: 0.3,
          yAxisID: 'y1',
          order: 1,
        },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { onClick: legendToggle('hourly'), labels: { color: C.axis, usePointStyle: true, boxWidth: 8, boxHeight: 8 } },
        tooltip: {
          usePointStyle: true,
          callbacks: {
            title: (items) => {
              if (!items.length) return '';
              const idx = items[0].dataIndex;
              const h = agg.hours[idx];
              const base = formatHourLabel(h.hour) + ' ' + tzDisplayName(hourlyTZ);
              return h.peak ? base + ' · Peak — Anthropic US hours' : base;
            },
            label: (item) => {
              const isTurns = item.dataset.yAxisID === 'y';
              const format = isTurns ? value => value.toFixed(2) : fmt;
              const total = (isTurns ? ' Avg turns: ' : ' Avg output: ') + format(item.parsed.y);
              const hour = agg.hours[item.dataIndex];
              if (!splitPeak || !hour.peak) return total;

              // Use the chart's day count for both tools so their averages add up.
              const metric = isTurns ? 'turns' : 'output';
              const split = Object.entries(hour.byTool).map(([source, usage]) =>
                '   ' + TOOL_LABELS[source] + ': ' + format(usage[metric] / (agg.dayCount || 1))
              );
              return [total, ...split];
            },
          }
        },
      },
      scales: {
        x: { ticks: { color: C.axis, minRotation: 0, maxRotation: 90, autoSkip: false, font: { size: 10 } }, grid: { color: C.border } },
        y:  { position: 'left',  beginAtZero: true, ticks: { color: C.axis, callback: v => v.toFixed(1) },     grid: { color: C.border }, title: { display: true, text: 'Avg turns / hour',         color: C.axis, font: { size: 11 } } },
        y1: { position: 'right', beginAtZero: true, ticks: { color: C.axis, callback: v => fmt(v) }, grid: { drawOnChartArea: false },   title: { display: true, text: 'Avg output tokens / hour', color: C.axis, font: { size: 11 } } },
      }
    }
  });
}

function renderDailyChart(daily) {
  const ctx = document.getElementById('chart-daily').getContext('2d');
  if (charts.daily) charts.daily.destroy();
  charts.daily = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: daily.map(d => d.day),
      datasets: [
        { label: 'Input',          hidden: hiddenSeries.daily.has('Input'),          data: daily.map(d => d.input),          backgroundColor: TOKEN_COLORS.input,          hoverBackgroundColor: TOKEN_HOVER.input,          stack: 'io',    yAxisID: 'y1' },
        { label: 'Output',         hidden: hiddenSeries.daily.has('Output'),         data: daily.map(d => d.output),         backgroundColor: TOKEN_COLORS.output,         hoverBackgroundColor: TOKEN_HOVER.output,         stack: 'io',    yAxisID: 'y1' },
        { label: 'Cache Read',     hidden: hiddenSeries.daily.has('Cache Read'),     data: daily.map(d => d.cache_read),     backgroundColor: TOKEN_COLORS.cache_read,     hoverBackgroundColor: TOKEN_HOVER.cache_read,     stack: 'cache', yAxisID: 'y' },
        { label: 'Cache Creation', hidden: hiddenSeries.daily.has('Cache Creation'), data: daily.map(d => d.cache_creation), backgroundColor: TOKEN_COLORS.cache_creation, hoverBackgroundColor: TOKEN_HOVER.cache_creation, stack: 'cache', yAxisID: 'y' },
        { type: 'line', label: 'Est. Cost', hidden: hiddenSeries.daily.has('Est. Cost'), data: daily.map(d => d.cost), borderColor: C.accent, backgroundColor: 'transparent', pointBackgroundColor: C.accent, pointRadius: 3, tension: 0.3, yAxisID: 'y2' },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: { onClick: legendToggle('daily'), labels: { color: C.axis, boxWidth: 12 } },
        tooltip: { callbacks: {
          label: item => item.dataset.label === 'Est. Cost'
            ? ` Est. Cost: ${fmtCost(item.raw)}`
            : ` ${item.dataset.label}: ${fmt(item.raw)}`
        }}
      },
      scales: {
        x:  { ticks: { color: C.axis, maxTicksLimit: RANGE_TICKS[selectedRange] }, grid: { color: C.border } },
        y:  { position: 'left',  ticks: { color: C.green,  callback: v => fmt(v) },         grid: { color: C.border },          title: { display: true, text: 'Cache',         color: C.green } },
        y1: { position: 'right', ticks: { color: C.blue,   callback: v => fmt(v) },         grid: { drawOnChartArea: false },    title: { display: true, text: 'Input / Output', color: C.blue } },
        y2: { position: 'right', ticks: { color: C.accent, callback: v => '$' + v.toFixed(2) }, grid: { drawOnChartArea: false }, title: { display: true, text: 'Est. Cost', color: C.accent }, offset: true },
      }
    }
  });
}

function promptTokens(row) {
  return row.input + row.cache_creation + row.cache_read;
}

function cacheHitRate(row) {
  const tokens = promptTokens(row);
  return tokens > 0 ? 100 * row.cache_read / tokens : null;
}

function cacheHitSeries(dailyMap, start, end) {
  const points = [];
  if (!start || !end) return points;
  // Calendar keys are server-local dates. UTC arithmetic steps over them
  // without browser time zones or DST changing the number of dates.
  const last = Date.parse(end + 'T00:00:00Z');
  for (const date = new Date(start + 'T00:00:00Z'); date.getTime() <= last;
       date.setUTCDate(date.getUTCDate() + 1)) {
    const day = date.toISOString().slice(0, 10);
    const row = dailyMap[day];
    points.push({ day, rate: row ? cacheHitRate(row) : null,
      tokens: row ? promptTokens(row) : 0, writeCost: row?.cache_write_cost ?? 0 });
  }
  return points;
}

function cacheRateAxis(points) {
  let low = 100, high = 0;
  for (const { rate } of points) {
    if (rate === null) continue;
    low = Math.min(low, rate);
    high = Math.max(high, rate);
  }
  // Leave at least five percentage points visible around tight clusters.
  const max = Math.min(100, Math.max(5, Math.ceil(high + 1)));
  const min = Math.max(0, Math.min(max - 5, Math.floor(low - 1)));
  // Let Chart.js choose a whole-number step that fits the tick limit.
  return { min, max, ticks: { color: C.text, precision: 0, maxTicksLimit: 6, callback: value => value + '%' } };
}

function renderCacheHitChart(dailyMap, totals, writeCost, start, end) {
  const percent = value => value === null ? '—' : value.toFixed(1) + '%';
  const writeShare = totals.cost > 0 && writeCost >= 0 && writeCost <= totals.cost
    ? 100 * (writeCost / totals.cost) : null;
  document.getElementById('cache-range-hit-rate').textContent = percent(cacheHitRate(totals));
  document.getElementById('cache-write-share').textContent = percent(writeShare);

  if (charts.cache) charts.cache.destroy();
  charts.cache = null;
  const points = cacheHitSeries(dailyMap, start, end);
  const wrap = document.getElementById('cache-chart-wrap');
  wrap.hidden = points.length < 2 || !points.some(p => p.rate !== null);
  if (wrap.hidden) return;

  charts.cache = new Chart(document.getElementById('chart-cache').getContext('2d'), {
    type: 'line',
    data: {
      labels: points.map(p => p.day),
      datasets: [{
        data: points.map(p => p.rate), borderColor: C.green, pointBackgroundColor: C.green,
        borderWidth: 2, pointRadius: 2, pointHitRadius: 8, spanGaps: false,
      }],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { label: item => {
          const point = points[item.dataIndex];
          return [
            ` Hit rate: ${percent(point.rate)}`,
            ` Prompt tokens: ${point.tokens.toLocaleString()}`,
            ` Cache-write cost: ${fmtCost(point.writeCost)}`,
          ];
        } } },
      },
      scales: {
        x: { ticks: { color: C.text, maxTicksLimit: RANGE_TICKS[selectedRange], maxRotation: 0 }, grid: { color: C.border } },
        y: { ...cacheRateAxis(points),
          grid: { color: C.border }, border: { display: false } },
      },
    },
  });
}

function renderModelChart(byModel) {
  const ctx = document.getElementById('chart-model').getContext('2d');
  if (charts.model) charts.model.destroy();
  if (!byModel.length) { charts.model = null; return; }
  charts.model = new Chart(ctx, {
    type: 'doughnut',
    data: {
      labels: byModel.map(m => m.model),
      datasets: [{ data: byModel.map(m => m.input + m.output), backgroundColor: MODEL_COLORS, hoverBackgroundColor: MODEL_COLORS, hoverOffset: 8, borderWidth: 2, borderColor: C.card, hoverBorderColor: C.card }]
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: {
          position: 'bottom',
          labels: { color: C.axis, boxWidth: 12, font: { size: 11 } },
          onClick: (e, item, legend) => {
            const ci = legend.chart;
            ci.toggleDataVisibility(item.index);
            const label = ci.data.labels[item.index];
            if (!ci.getDataVisibility(item.index)) hiddenSeries.model.add(label); else hiddenSeries.model.delete(label);
            ci.update();
          },
        },
        tooltip: { callbacks: { label: ctx => ` ${ctx.label}: ${fmt(ctx.raw)} tokens` } }
      }
    }
  });
  // Reapply any slices the user toggled off in a previous render.
  byModel.forEach((m, i) => {
    if (hiddenSeries.model.has(m.model) && charts.model.getDataVisibility(i)) charts.model.toggleDataVisibility(i);
  });
  charts.model.update();
}

function renderProjectChart(byProject) {
  const projects = new Map();
  for (const row of byProject) {
    if (!projects.has(row.project)) projects.set(row.project, { project: row.project, input: 0, output: 0 });
    const project = projects.get(row.project);
    project.input += row.input;
    project.output += row.output;
  }
  const top = [...projects.values()].sort((a, b) => (b.input + b.output) - (a.input + a.output)).slice(0, 10);
  const ctx = document.getElementById('chart-project').getContext('2d');
  if (charts.project) charts.project.destroy();
  if (!top.length) { charts.project = null; return; }
  charts.project = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: top.map(p => p.project.length > 22 ? '\u2026' + p.project.slice(-20) : p.project),
      datasets: [
        { label: 'Input',  hidden: hiddenSeries.project.has('Input'),  data: top.map(p => p.input),  backgroundColor: TOKEN_COLORS.input,  hoverBackgroundColor: TOKEN_HOVER.input },
        { label: 'Output', hidden: hiddenSeries.project.has('Output'), data: top.map(p => p.output), backgroundColor: TOKEN_COLORS.output, hoverBackgroundColor: TOKEN_HOVER.output },
      ]
    },
    options: {
      indexAxis: 'y', responsive: true, maintainAspectRatio: false,
      plugins: { legend: { onClick: legendToggle('project'), labels: { color: C.axis, boxWidth: 12 } } },
      scales: {
        x: { ticks: { color: C.axis, callback: v => fmt(v) }, grid: { color: C.border } },
        y: { ticks: { color: C.axis, font: { size: 11 } }, grid: { color: C.border } },
      }
    }
  });
}

function renderSubagentChart(byType) {
  const ctx = document.getElementById('chart-subagent').getContext('2d');
  if (charts.subagent) charts.subagent.destroy();
  if (!byType.length) { charts.subagent = null; return; }
  charts.subagent = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: byType.map(t => t.agent_type),
      datasets: [
        { label: 'Input',          hidden: hiddenSeries.subagent.has('Input'),          data: byType.map(t => t.input),          backgroundColor: TOKEN_COLORS.input,          hoverBackgroundColor: TOKEN_HOVER.input,          stack: 'tokens' },
        { label: 'Output',         hidden: hiddenSeries.subagent.has('Output'),         data: byType.map(t => t.output),         backgroundColor: TOKEN_COLORS.output,         hoverBackgroundColor: TOKEN_HOVER.output,         stack: 'tokens' },
        { label: 'Cache Read',     hidden: hiddenSeries.subagent.has('Cache Read'),     data: byType.map(t => t.cache_read),     backgroundColor: TOKEN_COLORS.cache_read,     hoverBackgroundColor: TOKEN_HOVER.cache_read,     stack: 'tokens' },
        { label: 'Cache Creation', hidden: hiddenSeries.subagent.has('Cache Creation'), data: byType.map(t => t.cache_creation), backgroundColor: TOKEN_COLORS.cache_creation, hoverBackgroundColor: TOKEN_HOVER.cache_creation, stack: 'tokens' },
      ]
    },
    options: {
      indexAxis: 'y', responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: { onClick: legendToggle('subagent'), labels: { color: C.axis, boxWidth: 12 } },
        tooltip: { callbacks: {
          label: ctx => ` ${ctx.dataset.label}: ${fmt(ctx.raw)}`,
          footer: items => {
            const total = items.reduce((s, it) => s + it.raw, 0);
            const row = byType[items[0].dataIndex];
            return ` Total: ${fmt(total)} · ${row.turns} turns`;
          }
        } }
      },
      scales: {
        x: { stacked: true, ticks: { color: C.axis, callback: v => fmt(v) }, grid: { color: C.border } },
        y: { stacked: true, ticks: { color: C.axis, font: { size: 11 } }, grid: { color: C.border } },
      }
    }
  });
}

function renderTopDispatches(rows) {
  const body = document.getElementById('dispatches-body');
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="11" class="muted" style="text-align:center;padding:24px">No subagent dispatches in selected range.</td></tr>';
    renderTableToggle('dispatches-foot', 0, dispatchesLimit, 'lessDispatchRows', 'moreDispatchRows', 'exportDispatchesCSV');
    return;
  }
  const shown = rows.slice(0, shownCount(dispatchesLimit, rows.length));
  body.innerHTML = shown.map(d => {
    const tokensTotal = d.input + d.output + d.cache_read + d.cache_creation;
    const cost = rowCost(d);
    const costCell = isBillable(d.model, d.source)
      ? `<td class="cost">${fmtCost(cost)}</td>`
      : `<td class="cost-na">n/a</td>`;
    const col = colorForAgentType(d.agent_type);
    const typeStyle = `background:${col}22;color:${col};border:1px solid ${col}44`;
    return `<tr>
      <td><span class="model-tag" style="${typeStyle}">${esc(d.agent_type)}</span></td>
      <td class="muted">${esc(d.start || '—')}</td>
      <td><span class="model-tag">${esc(d.model)}</span></td>
      <td class="num">${d.turns}</td>
      <td class="num">${esc(d.tool_uses ?? '—')}</td>
      <td class="muted">${fmtDuration(d.duration_ms)}</td>
      <td class="num">${fmt(d.input)}</td>
      <td class="num">${fmt(d.output)}</td>
      <td class="num">${fmt(d.cache_read)}</td>
      <td class="num"><strong>${fmt(tokensTotal)}</strong></td>
      ${costCell}
    </tr>`;
  }).join('');
  renderTableToggle('dispatches-foot', rows.length, dispatchesLimit, 'lessDispatchRows', 'moreDispatchRows', 'exportDispatchesCSV');
}

// Fills a table card's footer with the row-reveal control. Three states:
//   - more rows fit under the cap        -> "Show more" (plus "Show less" once expanded)
//   - cap reached but more records exist -> "Download CSV to see all (N)" + "Show less"
//   - every row is already visible       -> "Show less"
// "Show less" is hidden at the initial step (nothing to collapse yet). Renders
// nothing when the whole table fits in the first step. Carets: more = down (▾),
// less = up (▴).
function renderTableToggle(footId, total, limit, lessName, moreName, csvName) {
  const foot = document.getElementById(footId);
  if (!foot) return;
  if (total <= PAGINATE_THRESHOLD) { foot.innerHTML = ''; return; }
  const less = '<button class="show-more-btn" onclick="' + lessName + '()">Show less ▴</button>';
  const more = '<button class="show-more-btn" onclick="' + moreName + '()">Show more ▾</button>';
  let html;
  if (limit < total && limit < TABLE_MAX) {
    // more rows fit under the cap; Show less only once we're past the first step
    html = (limit > TABLE_STEPS[0] ? less : '') + more;
  } else if (limit < total) {           // cap reached, remaining rows only via CSV
    html = '<a class="show-more-link" href="#" onclick="' + csvName + '(); return false;">Download CSV to see all (' + total + ')</a>' + less;
  } else {                              // everything already visible
    html = less;
  }
  foot.innerHTML = html;
}

// After collapsing a table, bring its top back into view — the user may have
// scrolled down through the expanded rows.
function scrollTableToTop(bodyId) {
  const card = document.getElementById(bodyId)?.closest('.table-card');
  if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// "Show more" advances one step (capped at TABLE_MAX); "Show less" resets to the
// first step and scrolls back to the top of that table.
function moreModelRows()   { modelLimit    = nextTableLimit(modelLimit,    lastByModel.length);        renderModelCostTable(lastByModel); }
function lessModelRows()   { modelLimit    = TABLE_STEPS[0]; renderModelCostTable(lastByModel);            scrollTableToTop('model-cost-body'); }
function moreSessionRows() { sessionsLimit = nextTableLimit(sessionsLimit, lastFilteredSessions.length); renderSessionsTable(lastFilteredSessions); }
function lessSessionRows() { sessionsLimit = TABLE_STEPS[0]; renderSessionsTable(lastFilteredSessions);    scrollTableToTop('sessions-body'); }
function moreProjectRows() { projectLimit  = nextTableLimit(projectLimit,  lastByProject.length);       renderProjectCostTable(lastByProject); }
function lessProjectRows() { projectLimit  = TABLE_STEPS[0]; renderProjectCostTable(lastByProject);        scrollTableToTop('project-cost-body'); }
function moreBranchRows()  { branchLimit   = nextTableLimit(branchLimit,   lastByProjectBranch.length); renderProjectBranchCostTable(lastByProjectBranch); }
function lessBranchRows()  { branchLimit   = TABLE_STEPS[0]; renderProjectBranchCostTable(lastByProjectBranch); scrollTableToTop('project-branch-cost-body'); }
function moreDispatchRows(){ dispatchesLimit = nextTableLimit(dispatchesLimit, lastFilteredDispatches.length); renderTopDispatches(lastFilteredDispatches); }
function lessDispatchRows(){ dispatchesLimit = TABLE_STEPS[0]; renderTopDispatches(lastFilteredDispatches);            scrollTableToTop('dispatches-body'); }

function renderSessionsTable(sessions) {
  const shown = sessions.slice(0, shownCount(sessionsLimit, sessions.length));
  document.getElementById('sessions-body').innerHTML = shown.map(s => {
    const cost = sessionCost(s);
    const costCell = sessionIsBillable(s)
      ? `<td class="cost">${fmtCost(cost)}</td>`
      : `<td class="cost-na">n/a</td>`;
    const titleCell = s.topic
      ? `<td class="topic-cell" title="${esc(s.topic)}">${esc(s.topic)}</td>`
      : `<td class="topic-cell"><span class="untitled">Untitled</span></td>`;
    return `<tr>
      <td class="muted" style="font-family:monospace">${esc(s.session_id.slice(0, 8))}&hellip;</td>
      ${toolCell(s)}
      <td>${esc(s.project)}</td>
      ${titleCell}
      <td class="muted">${esc(s.last)}</td>
      <td class="muted">${esc(s.duration_min)}m</td>
      <td><span class="model-tag">${esc(s.model)}</span></td>
      <td class="num">${s.turns}</td>
      <td class="num">${fmt(s.input)}</td>
      <td class="num">${fmt(s.output)}</td>
      ${costCell}
    </tr>`;
  }).join('');
  renderTableToggle('sessions-foot', sessions.length, sessionsLimit, 'lessSessionRows', 'moreSessionRows', 'exportSessionsCSV');
}

function toolCell(row) {
  return rawData?.codex_models?.length
    ? `<td class="tool-column">${TOOL_LABELS[row.source || 'claude']}</td>` : '';
}

function setModelSort(col) {
  if (modelSortCol === col) {
    modelSortDir = modelSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    modelSortCol = col;
    modelSortDir = 'desc';
  }
  updateModelSortIcons();
  applyFilter();
}

function updateModelSortIcons() {
  document.querySelectorAll('[id^="msort-"]').forEach(el => el.textContent = '');
  const icon = document.getElementById('msort-' + modelSortCol);
  if (icon) icon.textContent = modelSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortModels(byModel) {
  return [...byModel].sort((a, b) => {
    let av, bv;
    if (modelSortCol === 'cost') {
      av = a.cost;
      bv = b.cost;
    } else {
      av = a[modelSortCol] ?? 0;
      bv = b[modelSortCol] ?? 0;
    }
    if (av < bv) return modelSortDir === 'desc' ? 1 : -1;
    if (av > bv) return modelSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

function renderModelCostTable(byModel) {
  const sorted = sortModels(byModel);
  const shown = sorted.slice(0, shownCount(modelLimit, sorted.length));
  document.getElementById('model-cost-body').innerHTML = shown.map(m => {
    const costCell = m.billable
      ? `<td class="cost">${fmtCost(m.cost)}</td>`
      : `<td class="cost-na">n/a</td>`;
    return `<tr>
      <td><span class="model-tag">${esc(m.model)}</span></td>
      <td class="num">${fmt(m.turns)}</td>
      <td class="num">${fmt(m.input)}</td>
      <td class="num">${fmt(m.output)}</td>
      <td class="num">${fmt(m.cache_read)}</td>
      <td class="num">${fmt(m.cache_creation)}</td>
      ${costCell}
    </tr>`;
  }).join('');
  renderTableToggle('model-cost-foot', sorted.length, modelLimit, 'lessModelRows', 'moreModelRows', 'exportModelCSV');
}

// ── Project cost table sorting ────────────────────────────────────────────
function setProjectSort(col) {
  if (projectSortCol === col) {
    projectSortDir = projectSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    projectSortCol = col;
    projectSortDir = 'desc';
  }
  updateProjectSortIcons();
  applyFilter();
}

function updateProjectSortIcons() {
  document.querySelectorAll('[id^="psort-"]').forEach(el => el.textContent = '');
  const icon = document.getElementById('psort-' + projectSortCol);
  if (icon) icon.textContent = projectSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortProjects(byProject) {
  return [...byProject].sort((a, b) => {
    const av = a[projectSortCol] ?? 0;
    const bv = b[projectSortCol] ?? 0;
    if (av < bv) return projectSortDir === 'desc' ? 1 : -1;
    if (av > bv) return projectSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

function renderProjectCostTable(byProject) {
  const sorted = sortProjects(byProject);
  const shown = sorted.slice(0, shownCount(projectLimit, sorted.length));
  document.getElementById('project-cost-body').innerHTML = shown.map(p => {
    return `<tr>
      <td>${esc(p.project)}</td>
      ${toolCell(p)}
      <td class="num">${p.sessions}</td>
      <td class="num">${fmt(p.turns)}</td>
      <td class="num">${fmt(p.input)}</td>
      <td class="num">${fmt(p.output)}</td>
      <td class="cost">${fmtCost(p.cost)}</td>
    </tr>`;
  }).join('');
  renderTableToggle('project-cost-foot', sorted.length, projectLimit, 'lessProjectRows', 'moreProjectRows', 'exportProjectsCSV');
}

// ── Project+Branch cost table sorting ────────────────────────────────────
function setProjectBranchSort(col) {
  if (branchSortCol === col) {
    branchSortDir = branchSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    branchSortCol = col;
    branchSortDir = 'desc';
  }
  updateProjectBranchSortIcons();
  applyFilter();
}

function updateProjectBranchSortIcons() {
  document.querySelectorAll('[id^="pbsort-"]').forEach(el => el.textContent = '');
  const icon = document.getElementById('pbsort-' + branchSortCol);
  if (icon) icon.textContent = branchSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortProjectBranch(rows) {
  // Sort by the selected column (default: cost desc), consistent with the Cost by
  // Model / Cost by Project tables. Project name is only a stable tiebreaker when
  // the sorted column ties, so a project's branches stay grouped & deterministic
  // without overriding the primary order.
  return [...rows].sort((a, b) => {
    const av = a[branchSortCol] ?? 0;
    const bv = b[branchSortCol] ?? 0;
    if (av < bv) return branchSortDir === 'desc' ? 1 : -1;
    if (av > bv) return branchSortDir === 'desc' ? -1 : 1;
    const pa = (a.project || '').toLowerCase();
    const pb = (b.project || '').toLowerCase();
    return pa < pb ? -1 : pa > pb ? 1 : 0;
  });
}

function renderProjectBranchCostTable(rows) {
  const sorted = sortProjectBranch(rows);
  const shown = sorted.slice(0, shownCount(branchLimit, sorted.length));
  document.getElementById('project-branch-cost-body').innerHTML = shown.map(pb => {
    return `<tr>
      <td>${esc(pb.project)}</td>
      ${toolCell(pb)}
      <td class="muted" style="font-family:monospace">${esc(pb.branch || '\u2014')}</td>
      <td class="num">${pb.sessions}</td>
      <td class="num">${fmt(pb.turns)}</td>
      <td class="num">${fmt(pb.input)}</td>
      <td class="num">${fmt(pb.output)}</td>
      <td class="cost">${fmtCost(pb.cost)}</td>
    </tr>`;
  }).join('');
  renderTableToggle('project-branch-cost-foot', sorted.length, branchLimit, 'lessBranchRows', 'moreBranchRows', 'exportProjectBranchCSV');
}

// ── CSV Export ────────────────────────────────────────────────────────────
function csvField(val) {
  const s = String(val);
  if (s.includes(',') || s.includes('"') || s.includes('\n')) {
    return '"' + s.replace(/"/g, '""') + '"';
  }
  return s;
}

function csvTimestamp() {
  const d = new Date();
  return d.getFullYear() + '-' + String(d.getMonth()+1).padStart(2,'0') + '-' + String(d.getDate()).padStart(2,'0')
    + '_' + String(d.getHours()).padStart(2,'0') + String(d.getMinutes()).padStart(2,'0');
}

function downloadCSV(reportType, header, rows) {
  const lines = [header.map(csvField).join(',')];
  for (const row of rows) {
    lines.push(row.map(csvField).join(','));
  }
  const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8;' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = reportType + '_' + csvTimestamp() + '.csv';
  a.click();
  URL.revokeObjectURL(a.href);
}

function exportModelCSV() {
  const header = ['Model', 'Turns', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Est. Cost'];
  const rows = sortModels(lastByModel).map(m => {
    return [m.model, m.turns, m.input, m.output, m.cache_read, m.cache_creation, m.cost.toFixed(4)];
  });
  downloadCSV('cost_by_model', header, rows);
}

function exportTool(source, heading = false) {
  return rawData?.codex_models?.length ? [heading ? 'Tool' : TOOL_LABELS[source || 'claude']] : [];
}

function exportSessionsCSV() {
  const header = ['Session', ...exportTool(null, true), 'Project', 'Title', 'Last Active', 'Duration (min)', 'Model', 'Turns', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Est. Cost'];
  const rows = lastFilteredSessions.map(s => {
    const cost = sessionCost(s);
    return [s.session_id, ...exportTool(s.source), s.project, s.topic, s.last, s.duration_min, s.model, s.turns, s.input, s.output, s.cache_read, s.cache_creation, cost.toFixed(4)];
  });
  downloadCSV('sessions', header, rows);
}

function exportProjectsCSV() {
  const header = ['Project', ...exportTool(null, true), 'Sessions', 'Turns', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Est. Cost'];
  const rows = lastByProject.map(p => {
    return [p.project, ...exportTool(p.source), p.sessions, p.turns, p.input, p.output, p.cache_read, p.cache_creation, p.cost.toFixed(4)];
  });
  downloadCSV('projects', header, rows);
}

function exportProjectBranchCSV() {
  const header = ['Project', ...exportTool(null, true), 'Branch', 'Sessions', 'Turns', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Est. Cost'];
  const rows = lastByProjectBranch.map(pb => {
    return [pb.project, ...exportTool(pb.source), pb.branch, pb.sessions, pb.turns, pb.input, pb.output, pb.cache_read, pb.cache_creation, pb.cost.toFixed(4)];
  });
  downloadCSV('projects_by_branch', header, rows);
}

function exportDispatchesCSV() {
  const header = ['Type', 'Agent ID', 'Started', 'Model', 'Turns', 'Tool Uses', 'Duration (ms)', 'Input', 'Output', 'Cache Read', 'Cache Creation', 'Total Tokens', 'Est. Cost', 'Status'];
  const rows = lastFilteredDispatches.map(d => {
    const total = d.input + d.output + d.cache_read + d.cache_creation;
    const cost = rowCost(d);
    return [d.agent_type, d.agent_id, d.start, d.model, d.turns,
            d.tool_uses != null ? d.tool_uses : '', d.duration_ms != null ? d.duration_ms : '',
            d.input, d.output, d.cache_read, d.cache_creation, total, cost.toFixed(4), d.status || ''];
  });
  downloadCSV('subagent_dispatches', header, rows);
}

// ── Rescan ────────────────────────────────────────────────────────────────
async function triggerRescan() {
  const btn = document.getElementById('rescan-btn');
  btn.disabled = true;
  btn.textContent = '\u21bb Scanning...';
  try {
    const resp = await fetch('/api/rescan', { method: 'POST' });
    const d = await resp.json();
    btn.textContent = d.busy
      ? '\u21bb Rescan (already scanning)'
      : '\u21bb Rescan (' + d.new + ' new, ' + d.updated + ' updated)';
    await loadData();
  } catch(e) {
    btn.textContent = '\u21bb Rescan (error)';
    console.error(e);
  }
  setTimeout(() => { btn.textContent = '\u21bb Rescan'; btn.disabled = false; }, 3000);
}

// ── Data loading ───────────────────────────────────────────────────────────
let lastLoad = 0;
let appliedLoad = 0;
let rangeLoad = 0;
let loadRetryTimer = null;
async function loadData(forRange = false) {
  clearTimeout(loadRetryTimer);
  loadRetryTimer = null;
  const load = ++lastLoad;
  if (forRange) rangeLoad = load;
  try {
    const resp = await fetch('/api/data');
    const d = await resp.json();
    // A selected range needs a snapshot requested after the selection. An
    // older response must also never overwrite a snapshot already rendered.
    if (load < Math.max(rangeLoad, appliedLoad)) return;
    if (d.error || !d.generated_at) {
      throw new Error(d.error || 'Waiting for server time');
    }
    clearTimeout(loadRetryTimer);
    loadRetryTimer = null;
    const isFirstLoad = rawData === null;
    const codexModelsChanged = JSON.stringify(d.codex_models) !== JSON.stringify(rawData?.codex_models);
    rawData = d;
    appliedLoad = load;
    scheduleAutoRefresh();

    if (isFirstLoad) {
      // Mark default TZ button active
      document.querySelectorAll('.tz-btn').forEach(btn =>
        btn.classList.toggle('active', btn.dataset.tz === hourlyTZ)
      );
      updateSortIcons();
      updateModelSortIcons();
      updateProjectSortIcons();
      updateProjectBranchSortIcons();
    }
    const hasCodex = Boolean(d.codex_models?.length);
    if (!hasCodex && selectedTool !== 'all') {
      selectedTool = 'all';
      document.getElementById('tool-select').value = selectedTool;
    }
    document.getElementById('tool-filter').hidden = !hasCodex;
    document.querySelectorAll('th.tool-column').forEach(el => el.hidden = !hasCodex);
    if (isFirstLoad || codexModelsChanged || d.all_models.length !== allModelsList.length ||
        d.all_models.some(model => !allModelsList.includes(model))) {
      buildFilterUI(d.all_models);
    }

    applyFilter();
  } catch(e) {
    if (load !== lastLoad) return;
    const needsSnapshot = rawData === null || appliedLoad < rangeLoad;
    const retrying = needsSnapshot || rangeIncludesToday(selectedRange);
    const meta = document.getElementById('meta');
    if (meta) meta.innerHTML = esc(e.message) + (retrying ? ' — retrying…' : '');
    // A selected range still needs its first snapshot, even when it never polls.
    if (needsSnapshot) loadRetryTimer = setTimeout(loadData, 3000);
  }
}

let autoRefreshTimer = null;
let autoRescanInFlight = false;
async function autoRefreshTick() {
  if (!autoRescanInFlight) {
    autoRescanInFlight = true;
    try {
      await fetch('/api/rescan', { method: 'POST' });
    } catch (e) {
      console.error(e);
    } finally {
      autoRescanInFlight = false;
    }
  }
  await loadData();
}

function scheduleAutoRefresh() {
  if (!rawData) return;
  const includesToday = rangeIncludesToday(selectedRange);
  const refreshNote = includesToday ? '<br>Auto-refresh in 30s' : '';
  document.getElementById('meta').innerHTML = 'Updated: ' + esc(rawData.generated_at) + refreshNote;

  if (includesToday && autoRefreshTimer === null) {
    autoRefreshTimer = setInterval(autoRefreshTick, 30000);
  } else if (!includesToday && autoRefreshTimer !== null) {
    clearInterval(autoRefreshTimer);
    autoRefreshTimer = null;
  }
}

// ── Footer meta: version, extension promo, update check ──────────────────────
// APP_CONFIG is injected server-side (see do_GET). { version, surface }.
const APP_CONFIG = window.APP_CONFIG || { version: '', surface: 'web' };
const REPO_URL = 'https://github.com/phuryn/claude-usage';
const MARKETPLACE_URL = 'https://marketplace.visualstudio.com/items?itemName=PawelHuryn.claude-usage-phuryn';
const UPDATE_CACHE_KEY = 'cu_update_check';
const UPDATE_CACHE_TTL = 24 * 60 * 60 * 1000;  // re-check GitHub at most once a day

// Compare dotted numeric versions ("1.3.0"); leading "v" tolerated. Returns
// true only when `latest` is strictly ahead of `current`.
function isNewer(latest, current) {
  const a = String(latest).replace(/^v/, '').split('.').map(n => parseInt(n, 10) || 0);
  const b = String(current).replace(/^v/, '').split('.').map(n => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const x = a[i] || 0, y = b[i] || 0;
    if (x > y) return true;
    if (x < y) return false;
  }
  return false;
}

function appendUpdateLink(latest) {
  const el = document.getElementById('footer-meta');
  if (!el || !el.innerHTML) return;
  const a = document.createElement('a');
  a.className = 'update-link';
  a.href = REPO_URL + '/releases/latest';
  a.target = '_blank';
  a.rel = 'noopener';
  a.textContent = 'Update to v' + latest;
  el.insertAdjacentHTML('beforeend', '&nbsp;&middot;&nbsp;');
  el.appendChild(a);
}

// Web only. Asks GitHub's public releases API whether a newer release exists and,
// if so, appends an "Update to vX.Y.Z" link. Cached in localStorage for 24h and
// fully fail-silent (offline / rate-limited / blocked -> no link, no error). No
// usage data is sent; this is a plain unauthenticated GET of release metadata.
function checkForUpdate(current) {
  let cached = null;
  try { cached = JSON.parse(localStorage.getItem(UPDATE_CACHE_KEY) || 'null'); } catch (e) {}
  if (cached && cached.latest && cached.ts && (Date.now() - cached.ts) < UPDATE_CACHE_TTL) {
    if (isNewer(cached.latest, current)) appendUpdateLink(cached.latest);
    return;
  }
  fetch('https://api.github.com/repos/phuryn/claude-usage/releases/latest', {
    headers: { 'Accept': 'application/vnd.github+json' }
  })
    .then(r => r.ok ? r.json() : null)
    .then(data => {
      if (!data || !data.tag_name) return;
      const latest = String(data.tag_name).replace(/^v/, '');
      try { localStorage.setItem(UPDATE_CACHE_KEY, JSON.stringify({ ts: Date.now(), latest: latest })); } catch (e) {}
      if (isNewer(latest, current)) appendUpdateLink(latest);
    })
    .catch(() => {});  // fail-silent: never let a version check disrupt the dashboard
}

function initFooterMeta() {
  const el = document.getElementById('footer-meta');
  if (!el) return;
  const v = APP_CONFIG.version || '';
  const parts = [];
  if (v) {
    parts.push('Version <a href="' + REPO_URL + '/releases/tag/v' + esc(v) + '" target="_blank" rel="noopener">v' + esc(v) + '</a>');
  }
  // The web build promotes the extension; the embedded build is already in it.
  if (APP_CONFIG.surface !== 'vscode') {
    parts.push('<a href="' + MARKETPLACE_URL + '" target="_blank" rel="noopener">Get the VS Code extension</a>');
  }
  el.innerHTML = parts.join('&nbsp;&middot;&nbsp;');
  // VS Code auto-updates the extension, so only the web build checks for updates.
  if (v && APP_CONFIG.surface !== 'vscode') checkForUpdate(v);
}

// ── Section nav + collapsible cards ─────────────────────────────────────────
// The dashboard is one long scroll. The sticky jump bar teleports between
// sections; collapsible cards fold away the ones you don't use. Collapse state
// persists per card in localStorage and is independent of in-table Show
// more/less (which only pages rows within a single table).
const COLLAPSE_KEY = 'cu_collapsed_cards';
const prefersReducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

function loadCollapsedSet() {
  try { return new Set(JSON.parse(localStorage.getItem(COLLAPSE_KEY) || '[]')); }
  catch (e) { return new Set(); }
}
function saveCollapsedSet(set) {
  try { localStorage.setItem(COLLAPSE_KEY, JSON.stringify([...set])); } catch (e) {}
}

// Charts created while their card is collapsed (display:none) lay out at zero
// size; resize them once the card is shown again so Chart.js repaints to fit.
function resizeChartsIn(card) {
  card.querySelectorAll('canvas').forEach(cv => {
    const ch = Object.values(charts).find(c => c && c.canvas === cv);
    if (ch) ch.resize();
  });
}

function setCardCollapsed(card, collapsed) {
  card.classList.toggle('collapsed', collapsed);
  const title = card.querySelector('h2, .section-title');
  if (title) title.setAttribute('aria-expanded', String(!collapsed));
}

function toggleCard(card) {
  const collapsed = !card.classList.contains('collapsed');
  setCardCollapsed(card, collapsed);
  const set = loadCollapsedSet();
  if (collapsed) set.add(card.dataset.card); else set.delete(card.dataset.card);
  saveCollapsedSet(set);
  if (!collapsed) requestAnimationFrame(() => resizeChartsIn(card));
}

function jumpToSection(id) {
  const el = document.getElementById(id);
  if (!el) return;
  if (el.dataset.card && el.classList.contains('collapsed')) toggleCard(el);  // expand before scrolling
  el.scrollIntoView({ behavior: prefersReducedMotion ? 'auto' : 'smooth', block: 'start' });
}

function initSectionNav() {
  const bar = document.getElementById('jump-bar');
  const container = document.querySelector('.container');
  if (!container) return;

  // Keep --jump-h synced to the bar's real height so scroll-margin clears it
  // even when the links wrap to a second row on a narrow panel.
  const syncJumpHeight = () => {
    if (bar) document.documentElement.style.setProperty('--jump-h', bar.offsetHeight + 'px');
  };
  syncJumpHeight();
  window.addEventListener('resize', syncJumpHeight);

  // Restore persisted collapse state + make each title an accessible toggle.
  const collapsed = loadCollapsedSet();
  document.querySelectorAll('[data-card]').forEach(card => {
    const title = card.querySelector('h2, .section-title');
    if (title) {
      title.setAttribute('role', 'button');
      title.setAttribute('tabindex', '0');
      title.title = 'Collapse / expand section';
    }
    setCardCollapsed(card, collapsed.has(card.dataset.card));
  });

  // Toggle a card from its title (caret included). Inner controls (CSV, TZ, sort
  // headers) sit outside the title selector, so they keep their own behaviour.
  const TITLE_SEL = '.chart-card > h2, .chart-header > h2, .table-card > .section-title, .section-header > .section-title';
  const onTitleActivate = (e) => {
    if (e.target.closest('.info-icon')) return;  // info tooltip, not a collapse toggle
    if (e.type === 'keydown') { if (e.key !== 'Enter' && e.key !== ' ') return; e.preventDefault(); }
    const title = e.target.closest(TITLE_SEL);
    const card = title && title.closest('[data-card]');
    if (card) toggleCard(card);
  };
  container.addEventListener('click', onTitleActivate);
  container.addEventListener('keydown', onTitleActivate);

  // Jump links teleport to a section (expanding it first if collapsed). Blur the
  // clicked item so the hover/focus dropdown it lives in closes after the jump.
  if (bar) bar.addEventListener('click', (e) => {
    const link = e.target.closest('.jump-link');
    if (link) { jumpToSection(link.dataset.target); link.blur(); }
  });

  // Mirror open/closed state on the menu triggers for assistive tech, and let
  // Escape close an open menu.
  document.querySelectorAll('.jump-menu').forEach(menu => {
    const trig = menu.querySelector('.jump-trigger');
    const sync = (open) => { if (trig) trig.setAttribute('aria-expanded', String(open)); };
    // A mouse click must not focus (and thus pin) the trigger — otherwise the
    // panel stays open after the pointer leaves and fights the next hover. Tab
    // focus still works (it doesn't go through mousedown), keeping it keyboard-open.
    if (trig) trig.addEventListener('mousedown', (e) => e.preventDefault());
    menu.addEventListener('mouseenter', () => sync(true));
    menu.addEventListener('mouseleave', () => sync(false));
    menu.addEventListener('focusin', () => sync(true));
    menu.addEventListener('focusout', () => sync(false));
    menu.addEventListener('keydown', (e) => { if (e.key === 'Escape' && document.activeElement) document.activeElement.blur(); });
  });

  // Scroll-spy: highlight the link for the topmost section under the bar, and
  // mark the parent Graphs/Tables trigger so the closed menu shows where you are.
  const links = [...document.querySelectorAll('.jump-link')];
  const menus = [...document.querySelectorAll('.jump-menu')];
  const targets = links.map(l => document.getElementById(l.dataset.target)).filter(Boolean)
    .sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);
  let spyScheduled = false;
  const updateActive = () => {
    spyScheduled = false;
    const line = (bar ? bar.offsetHeight : 45) + 16;
    let activeId = targets.length ? targets[0].id : null;
    for (const t of targets) {
      if (t.getBoundingClientRect().top - line <= 1) activeId = t.id; else break;
    }
    // At the very bottom the last (often short) section may never reach the line.
    if (targets.length && (window.innerHeight + window.scrollY) >= document.body.scrollHeight - 4)
      activeId = targets[targets.length - 1].id;
    links.forEach(l => l.classList.toggle('active', l.dataset.target === activeId));
    menus.forEach(menu => {
      const trig = menu.querySelector('.jump-trigger');
      if (trig) trig.classList.toggle('active', !!menu.querySelector('.jump-link.active'));
    });
  };
  window.addEventListener('scroll', () => {
    if (!spyScheduled) { spyScheduled = true; requestAnimationFrame(updateActive); }
  }, { passive: true });
  updateActive();
}

applyTheme();
initFooterMeta();
initSectionNav();
selectedRange = readURLRange();
document.getElementById('range-select').value = selectedRange;
loadData();
</script>
</body>
</html>
"""


def find_icon_file():
    """Locate the extension's icon.svg across both run contexts.

    - Bundled in the .vsix: this file lives at ``python/dashboard.py`` and the
      icon is a sibling-of-parent at ``../resources/icon.svg``.
    - Standalone repo (``python cli.py dashboard``): this file is the repo-root
      ``dashboard.py`` and the icon is at ``vscode-extension/resources/icon.svg``.

    Returns the first existing path, or ``None`` so the /icon.svg route can 404
    gracefully (the header ``<img>`` then just renders empty alt text).
    """
    here = Path(__file__).resolve().parent
    for candidate in (
        here.parent / "resources" / "icon.svg",
        here / "vscode-extension" / "resources" / "icon.svg",
    ):
        if candidate.is_file():
            return candidate
    return None


def browser_url(host, port):
    if host in ("localhost", "", "0.0.0.0"):
        host = "127.0.0.1"
    return f"http://{host}:{port}"


def is_loopback(host):
    if host.lower() in ("localhost", "localhost."):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def allow_request(self, check_origin=False):
        if not is_loopback(self.server.server_address[0]) and os.environ.get("CLAUDE_USAGE_DOCKER") != "1":
            return True

        hosts = self.headers.get_all("Host", [])
        authority = re.fullmatch(r"(\[[0-9a-f:.]+\]|[a-z0-9.]+)(?::([0-9]{1,5}))?",
                                 hosts[0].lower()) if len(hosts) == 1 else None
        if not authority or not is_loopback(authority[1].strip("[]")):
            self.send_error(403, "Loopback Host required")
            return False

        if check_origin:
            origins = self.headers.get_all("Origin", [])
            port = int(authority[2]) if authority[2] else 80
            same_origin = "http://" + authority[1] + (f":{port}" if port != 80 else "")
            cross_site = self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site")
            if (origins and origins != [same_origin]) or (not origins and cross_site):
                self.send_error(403, "Same-origin rescan required")
                return False
        return True

    def do_GET(self):
        if not self.allow_request():
            return
        # self.path includes the query string, but every URL the UI emits has
        # one (e.g. "/?range=all"); compare the bare path so bookmarkable
        # URLs don't fall through to 404.
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            # Inject runtime config (version + surface) the page can't know at
            # author time. json.dumps produces a valid JS object literal for the
            # `window.APP_CONFIG = __APP_CONFIG_JSON__;` placeholder in the head.
            config = json.dumps({"version": VERSION, "surface": SURFACE})
            html = HTML_TEMPLATE.replace("__APP_CONFIG_JSON__", config)
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif path == "/api/data":
            # Pass DB_PATH explicitly: get_dashboard_data's default arg is frozen
            # to the original module global at def time, so a bare call would ignore
            # a monkey-patched dashboard.DB_PATH (same contract as /api/rescan). This
            # also keeps the dashboard reading the configured DB rather than a stale
            # path captured at import.
            data = get_dashboard_data(DB_PATH)
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif path == "/icon.svg":
            icon = find_icon_file()
            if icon is None:
                self.send_response(404)
                self.end_headers()
                return
            body = icon.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(body)

        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        if not self.allow_request(check_origin=path == "/api/rescan"):
            return
        if path == "/api/rescan":
            import scanner
            if not RESCAN_LOCK.acquire(blocking=False):
                result = {"busy": True}
            else:
                try:
                    result = scanner.scan(
                        db_path=DB_PATH,
                        projects_dirs=getattr(self.server, "projects_dirs", None),
                        verbose=False,
                    )
                finally:
                    RESCAN_LOCK.release()
            body = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


def serve(host=None, port=None, surface=None, projects_dirs=None, on_ready=None):
    global SURFACE
    if surface:
        SURFACE = surface
    host = host or os.environ.get("HOST", "localhost")
    port = port or int(os.environ.get("PORT", "8080"))
    with ThreadingHTTPServer((host, port), DashboardHandler) as server:
        server.projects_dirs = projects_dirs
        url = browser_url(*server.server_address)
        print(f"Dashboard running at {url}")
        print("Press Ctrl+C to stop.")
        if on_ready:
            on_ready(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


if __name__ == "__main__":
    serve()
