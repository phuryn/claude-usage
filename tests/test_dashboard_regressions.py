"""Exercise the dashboard's shipped JavaScript and local HTTP entry points."""

import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

import cli
import dashboard
import scanner
from test_codex import context, meta, response, usage, write_records
from test_scanner import _make_assistant_record


class TestDashboardScript(unittest.TestCase):
    def run_script(self, script):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        source = re.search(r"<script>\n(.*?)(?=\ninitFooterMeta\(\);)",
                           dashboard.HTML_TEMPLATE, re.S).group(1)
        harness = r"""
const elements = {};
class Chart {
  static defaults = { plugins: { tooltip: { callbacks: {} } } };
  constructor(ctx, config) { this.config = config; }
  destroy() {}
}
const window = { location: { search: '' }, matchMedia: () => ({ matches: false }) };
const document = {
  addEventListener() {},
  getElementById(id) { return elements[id] ||= { getContext() {} }; },
  querySelectorAll() { return []; },
  createElement() {
    return { get innerHTML() {
      return this.textContent.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    }};
  },
};
"""
        result = subprocess.run([node, "-"], input=harness + source + "\n" + script,
                                capture_output=True, encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_tool_range_and_model_filters_keep_all_dashboard_totals_in_sync(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            projects = root / "projects"
            projects.mkdir()
            rollouts = root / "codex" / "sessions"
            rollouts.mkdir(parents=True)
            db = root / "usage.db"
            today, yesterday = [
                datetime(2026, 4, day, 12).astimezone(timezone.utc).isoformat()
                for day in (8, 7)
            ]
            claude = json.loads(_make_assistant_record(
                session_id="shared", message_id="response:short", model="claude-opus-4-7",
                cwd="/demo/workbench", timestamp=today, input_tokens=1_000_000,
                output_tokens=0, cache_read=0, cache_creation=0))
            claude["gitBranch"] = "main"
            write_records(projects / "claude.jsonl", [claude])
            write_records(rollouts / "rollout-fixture.jsonl", [
                meta(timestamp=yesterday), context(),
                response("other-day", usage(1_000_000, 0, 0, 0), yesterday),
                response("short", usage(272_000, 170_000, 2000, 10_000), today),
                response("long", usage(272_001, 170_001, 2000, 10_000), today),
                context("gpt-5.2-codex", "legacy"),
                response("legacy", usage(300_000, 100_000, 0, 50_000), today, turn_id="legacy"),
                context("gpt-synthetic-unpriced", "unpriced"),
                response("other-model", usage(200, 200, 0, 0), today, turn_id="unpriced"),
            ])
            with mock.patch.object(scanner, "DEFAULT_PROJECTS_DIRS", [projects]), \
                    mock.patch.dict(os.environ, {"CODEX_HOME": str(root / "codex")}):
                scanner.scan(db_path=db, verbose=False)
            snapshot = dashboard.get_dashboard_data(db)
        codex = next(row for row in snapshot["sessions_all"] if row["source"] == "codex")
        self.assertEqual({r["long_context"] for r in codex["by_model"] if r["model"] == "gpt-6.2-sol"},
                         {False, True})

        actual = self.run_script("rawData = " + json.dumps(snapshot) + r""";
getRangeBounds = () => ({start: "2026-04-08", end: "2026-04-08"});
renderDailyChart = renderModelChart = renderProjectChart = renderSubagentChart = () => {};
let stats, hourly, exports;
renderStats = value => { stats = value; };
renderHourlyChart = value => { hourly = value; };
downloadCSV = (name, header, rows) => { exports[name] = {header, rows}; };
const outcomes = [];
for (const [tool, models] of [
  ['all', rawData.all_models],
  ['claude', rawData.all_models],
  ['codex', rawData.all_models],
  ['codex', ['gpt-6.2-sol']],
  ['codex', ['gpt-synthetic-unpriced']],
  ['codex', ['claude-opus-4-7']],
  ['codex', ['gpt-5.2-codex']],
]) {
  selectedModels = new Set(models);
  setTool(tool);
  exports = {};
  exportSessionsCSV(); exportProjectsCSV(); exportProjectBranchCSV(); exportModelCSV();
  outcomes.push({
    stats, exports, hours: hourly.hours.reduce((sum, h) => sum + h.totalTurns, 0),
    peakHidden: elements['peak-legend'].hidden,
    noteHidden: ['cache', 'subagent', 'dispatch'].map(key => elements[key + '-source-note'].hidden),
    hit: elements['cache-range-hit-rate'].textContent,
    writeShare: elements['cache-write-share'].textContent,
    unpriced: elements['model-cost-body'].innerHTML.includes('n/a'),
  });
}
console.log(JSON.stringify(outcomes));
""")
        expectations = [
            (6.9835002, 5, ["Claude Code", "Codex"], "23.9%", "0.2%"),
            (5.0, 1, ["Claude Code"], "0.0%", "0.0%"),
            (1.9835002, 4, ["Codex"], "52.1%", "0.8%"),
            (0.9160002, 2, ["Codex"], "62.5%", "1.6%"),
            (0, 1, ["Codex"], "100.0%", "—"),
            (0, 0, [], "—", "—"),
            (1.0675, 1, ["Codex"], "33.3%", "0.0%"),
        ]
        self.assertEqual(len(actual), len(expectations))
        for i, (result, (cost, turns, tools, hit, share)) in enumerate(zip(actual, expectations)):
            with self.subTest(case=i):
                self.assertAlmostEqual(result["stats"]["cost"], cost)
                self.assertEqual(result["stats"]["turns"], turns)
                self.assertEqual(result["hours"], turns)
                self.assertEqual((result["hit"], result["writeShare"]), (hit, share))
                self.assertEqual(result["peakHidden"], i >= 2)
                self.assertEqual(result["noteHidden"], [i < 2] * 3)
                self.assertEqual(result["unpriced"], i in (0, 2, 4))
                for name, export in result["exports"].items():
                    if name != "cost_by_model":
                        self.assertEqual(export["header"][1], "Tool")
                        self.assertEqual(sorted(row[1] for row in export["rows"]), tools)
                    self.assertAlmostEqual(sum(float(row[-1]) for row in export["rows"]), cost, places=4)

    def test_cache_hit_rate_and_write_share_match_fixture_db(self):
        opus, sonnet, local = "claude-opus-4-7", "claude-sonnet-4-6", "gemma"
        fixture = [
            # Day in April, model, uncached input, output, cache read, write, 1h write.
            (7, opus, 500, 35, 40_000, 500, 0),
            (11, opus, 250, 250, 97_000, 2_750, 1_000),
            (11, opus, 7, 0, 0, 3, 0),  # Tiny miss must barely move the rate.
            (12, sonnet, 12, 0, 130, 25, 10),
            (13, opus, 0, 50, 0, 0, 0),  # Output only leaves a gap.
            (14, local, 1, 0, 90, 9, 3),  # Counts toward hit rate, not billed.
            (14, opus, 0, 0, 0, 0, 0),
            (15, opus, 800, 150, 98_200, 1_000, 1_000),
            (16, opus, 700, 50, 98_000, 1_300, 500),
        ]
        with tempfile.TemporaryDirectory() as work:
            projects = Path(work) / "projects"
            projects.mkdir()
            records = []
            for idx, (day, model, inp, out, read, write, write_1h) in enumerate(fixture):
                timestamp = datetime(2026, 4, day, 12).astimezone(timezone.utc).isoformat()
                record = json.loads(_make_assistant_record(
                    model=model, timestamp=timestamp, input_tokens=inp, output_tokens=out,
                    cache_read=read, cache_creation=write, message_id=f"turn-{idx}"))
                record["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": write_1h}
                records.append(json.dumps(record))
            (projects / "session.jsonl").write_text("\n".join(records) + "\n", encoding="utf-8")
            db = Path(work) / "usage.db"
            scanner.scan(projects_dirs=[projects], db_path=db, verbose=False)
            data = dashboard.get_dashboard_data(db)
            conn = scanner.get_db(db)
            try:
                turns = conn.execute("""
                    SELECT timestamp, model, input_tokens, output_tokens, cache_read_tokens,
                           cache_creation_tokens, cache_creation_1h_tokens FROM turns
                """).fetchall()
            finally:
                conn.close()
        data["generated_at"] = "2026-04-16 13:00:00"
        cases = [
            ("7d", [opus], 10, 16), ("month", [opus], 1, 30),
            ("7d", [opus, sonnet, local], 10, 16), ("7d", [local], 10, 16),
            ("today", [opus], 16, 16), ("all", [opus], 7, 16),
            ("7d", [], 10, 16),
        ]
        filters = [(range_name, models) for range_name, models, _, _ in cases]
        actual = self.run_script(f"rawData = {json.dumps(data)}; const filters = {json.dumps(filters)};" + r"""
let cost, points;
const actualCacheHitSeries = cacheHitSeries;
cacheHitSeries = (...args) => { points = actualCacheHitSeries(...args); return points; };
renderStats = totals => { cost = totals.cost; };
renderDailyChart = renderHourlyChart = renderModelChart = renderProjectChart = renderSubagentChart = () => {};
const results = filters.map(([range, models]) => {
  selectedRange = range;
  selectedModels = new Set(models);
  applyFilter();
  const config = charts.cache?.config;
  const tooltip = config?.options.plugins.tooltip.callbacks.label({ dataIndex: points.findIndex(p => p.rate !== null) });
  return {
    points, cost,
    hit: elements['cache-range-hit-rate'].textContent,
    share: elements['cache-write-share'].textContent,
    hidden: elements['cache-chart-wrap'].hidden,
    values: config?.data.datasets[0].data,
    labels: config?.data.labels,
    spanGaps: config?.data.datasets[0].spanGaps,
    axis: config ? [config.options.scales.y.min, config.options.scales.y.max] : null,
    tooltip,
  };
});
console.log(JSON.stringify(results));
""")
        for result, (range_name, models, first_day, last_day) in zip(actual, cases):
            with self.subTest(range=range_name, models=models):
                start = date(2026, 4, first_day)
                days = [start + timedelta(days=n) for n in range(last_day - first_day + 1)]
                buckets = {day: [] for day in days}
                for stamp, model, *counts in turns:
                    day = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().date()
                    if day in buckets and model in models:
                        buckets[day].append((model, *counts))

                tokens = reads = write_cost = total_cost = 0
                self.assertEqual(len(result["points"]), len(days))
                for point, (day, rows) in zip(result["points"], buckets.items()):
                    day_tokens = sum(inp + read + write for _, inp, _, read, write, _ in rows)
                    day_reads = sum(row[3] for row in rows)
                    day_write_cost = sum(cli.calc_cost(model, 0, 0, 0, write, write_1h)
                                         for model, _, _, _, write, write_1h in rows)
                    day_rate = 100 * day_reads / day_tokens if day_tokens else None
                    self.assertEqual(point["day"], day.isoformat())
                    self.assertEqual(point["tokens"], day_tokens)
                    self.assertAlmostEqual(point["writeCost"], day_write_cost)
                    if day_rate is None:
                        self.assertIsNone(point["rate"])
                    else:
                        self.assertAlmostEqual(point["rate"], day_rate)
                    tokens += day_tokens
                    reads += day_reads
                    write_cost += day_write_cost
                    total_cost += sum(cli.calc_cost(*row) for row in rows)

                self.assertAlmostEqual(result["cost"], total_cost)
                self.assertLessEqual(write_cost, total_cost)
                self.assertEqual(result["hit"], f"{100 * reads / tokens:.1f}%" if tokens else "—")
                self.assertEqual(result["share"], f"{100 * write_cost / total_cost:.1f}%" if total_cost else "—")
                self.assertEqual(result["hidden"], len(days) == 1 or tokens == 0)
                if not result["hidden"]:
                    self.assertEqual(result["values"], [p["rate"] for p in result["points"]])
                    self.assertEqual(result["labels"], [day.isoformat() for day in days])
                    self.assertFalse(result["spanGaps"])
                    low, high = result["axis"]
                    self.assertGreaterEqual(high - low, 5)
                    self.assertLessEqual(high, 100)
                    self.assertGreaterEqual(low, 0)
                    self.assertEqual(len(result["tooltip"]), 3)
                    self.assertTrue(result["tooltip"][0].startswith(" Hit rate: "))
                    self.assertTrue(result["tooltip"][1].startswith(" Prompt tokens: "))
                    self.assertTrue(result["tooltip"][2].startswith(" Cache-write cost: $"))

    def test_cache_hit_rate_axis_fits_data_with_whole_percentage_ticks(self):
        actual = self.run_script(r"""
const inspect = rates => {
  const { min, max, ticks } = cacheRateAxis(rates.map(rate => ({rate})));
  return { min, max, precision: ticks?.precision, limit: ticks?.maxTicksLimit,
    autoStep: ticks?.stepSize === undefined, label: ticks?.callback(25) };
};
const fitted = [];
for (let spread = 5; spread <= 100; spread++) {
  const low = (100 - spread) / 3;
  const high = low + spread;
  fitted.push({ low, high, ...inspect([low, null, high]) });
}
console.log(JSON.stringify({ fitted, tight: [[0, 0.1], [51.1, 51.2], [99.9, 100]].map(inspect) }));
""")
        for axis in actual["fitted"] + actual["tight"]:
            self.assertEqual(axis["precision"], 0)
            self.assertEqual(axis["limit"], 6)
            self.assertTrue(axis["autoStep"])
            self.assertEqual(axis["label"], "25%")
        for axis in actual["fitted"]:
            self.assertLessEqual(axis["min"], axis["low"])
            self.assertGreaterEqual(axis["max"], axis["high"])
            self.assertGreaterEqual(axis["min"], 0)
            self.assertLessEqual(axis["max"], 100)
            self.assertGreaterEqual(axis["max"] - axis["min"], 5)
        self.assertEqual([(a["min"], a["max"]) for a in actual["tight"]],
                         [(0, 5), (48, 53), (95, 100)])

    def test_tables_and_exports_use_same_filtered_usage_as_estimated_cost(self):
        with tempfile.TemporaryDirectory() as work:
            projects = Path(work) / "projects"
            projects.mkdir()
            opus = json.loads(_make_assistant_record(
                model="claude-opus-4-7",
                timestamp=datetime(2026, 4, 8, 12).astimezone(timezone.utc).isoformat(),
                input_tokens=0, output_tokens=0, cache_read=0,
                cache_creation=500_000, message_id="opus"))
            opus["message"]["usage"]["cache_creation"] = {"ephemeral_1h_input_tokens": 500_000}
            opus["gitBranch"] = "main"
            sonnet = _make_assistant_record(
                model="claude-sonnet-4-6",
                timestamp=datetime(2026, 4, 9, 12).astimezone(timezone.utc).isoformat(),
                input_tokens=1_000_000, output_tokens=0, cache_read=0,
                cache_creation=0, message_id="sonnet")
            (projects / "session.jsonl").write_text(json.dumps(opus) + "\n" + sonnet + "\n",
                                                    encoding="utf-8")
            db = Path(work) / "usage.db"
            scanner.scan(projects_dirs=[projects], db_path=db, verbose=False)
            data = dashboard.get_dashboard_data(db)

        actual = self.run_script("rawData = " + json.dumps(data) + r""";
const results = [];
let stats, exports;
renderStats = value => { stats = value; };
renderDailyChart = renderHourlyChart = renderModelChart = renderProjectChart = renderSubagentChart = () => {};
downloadCSV = (name, header, rows) => { exports[name] = rows; };
for (const [models, bounds] of [
  [["claude-opus-4-7"], {}],
  [["claude-sonnet-4-6"], {}],
  [rawData.all_models, { start: "2026-04-08", end: "2026-04-08" }],
  [rawData.all_models, { start: "2026-04-09", end: "2026-04-09" }],
  [["claude-sonnet-4-6"], { start: "2026-04-08", end: "2026-04-09" }],
]) {
  selectedModels = new Set(models);
  getRangeBounds = () => bounds;
  exports = {};
  applyFilter();
  exportSessionsCSV(); exportProjectsCSV(); exportProjectBranchCSV();
  results.push({ stats, exports, tables: ['sessions', 'project-cost', 'project-branch-cost']
    .map(id => elements[id + '-body'].innerHTML) });
}
console.log(JSON.stringify(results));
""")
        expected = [(5, 0, 500000), (3, 1000000, 0), (5, 0, 500000),
                    (3, 1000000, 0), (3, 1000000, 0)]
        self.assertEqual(len(actual), len(expected))
        for result, (cost, inp, cache) in zip(actual, expected):
            with self.subTest(cost=cost, input_tokens=inp):
                self.assertEqual(result["stats"]["cost"], cost)
                self.assertEqual(result["stats"]["sessions"], 1)
                self.assertEqual(set(result["exports"]), {"sessions", "projects", "projects_by_branch"})
                for rows in result["exports"].values():
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0][-6], 1)
                    self.assertEqual(rows[0][-5], inp)
                    self.assertEqual(rows[0][-2], cache)
                    self.assertEqual(rows[0][-1], f"{cost:.4f}")
                for markup in result["tables"]:
                    self.assertRegex(markup, rf"\${cost}[.,]0000")

    def test_hourly_toggle_uses_the_stored_hour_for_each_mode(self):
        actual = self.run_script(r"""
rawData = { server_utc_offset_minutes: -480 };
const rows = [
  { day: "2026-11-01", hour: 7, local_hour: 0, turns: 1 },
  { day: "2026-11-01", hour: 8, local_hour: 1, turns: 1 },
  { day: "2026-11-01", hour: 9, local_hour: 1, turns: 1 },
];
const counts = mode => aggregateHourly(rows, mode).hours
  .filter(h => h.totalTurns).map(h => [h.hour, h.totalTurns]);
console.log(JSON.stringify({ local: counts('local'), utc: counts('utc') }));
""")
        self.assertEqual(actual, {"local": [[0, 1], [1, 2]], "utc": [[7, 1], [8, 1], [9, 1]]})

    def test_hourly_local_label_names_the_clock_used_for_buckets(self):
        labels = self.run_script(r"""
console.log(JSON.stringify([tzDisplayName('local'), tzDisplayName('utc')]));
""")
        self.assertEqual(labels, ["Server local", "UTC"])

    def test_hourly_peak_shading_uses_the_snapshot_offset(self):
        peaks = self.run_script(r"""
process.env.TZ = 'America/Los_Angeles';
const shaded = mode => aggregateHourly([], mode).hours.filter(h => h.peak).map(h => h.hour);
rawData = { server_utc_offset_minutes: 345 };
const east = shaded('local');
rawData = { server_utc_offset_minutes: -210 };
const west = shaded('local');
rawData = {};
console.log(JSON.stringify({ east, west, legacy: shaded('local'), utc: shaded('utc') }));
""")
        self.assertEqual(peaks, {"east": list(range(18, 24)), "west": list(range(9, 15)),
                                 "legacy": [], "utc": list(range(12, 18))})

    def test_hourly_peak_tooltip_splits_averages_by_tool_in_all_view(self):
        actual = self.run_script(r"""
hourlyTZ = 'utc';
const rows = [
  { day: '2026-04-08', hour: 12, source: 'claude', turns: 2, output: 100 },
  { day: '2026-04-08', hour: 12, source: 'codex', turns: 1, output: 300 },
  { day: '2026-04-09', hour: 12, source: 'codex', turns: 3, output: 500 },
  { day: '2026-04-09', hour: 11, source: 'codex', turns: 2, output: 180 },
];
const agg = aggregateHourly(rows, 'utc');
renderHourlyChart(agg, true);
const config = charts.hourly.config;
const tooltip = config.options.plugins.tooltip.callbacks;
const [turns, output] = config.data.datasets;
const render = (dataset, hour) => tooltip.label({ dataset, dataIndex: hour, parsed: { y: dataset.data[hour] } });
console.log(JSON.stringify({
  peakTurns: render(turns, 12), peakOutput: render(output, 12), offPeak: render(turns, 11),
  emptySplit: render(output, 13), chartTotals: [turns.data[12], output.data[12]],
}));
""")
        self.assertEqual(actual["peakTurns"],
                         [" Avg turns: 3.00", "   Claude Code: 1.00", "   Codex: 2.00"])
        self.assertEqual(actual["peakOutput"],
                         [" Avg output: 450", "   Claude Code: 50", "   Codex: 400"])
        self.assertEqual(actual["offPeak"], " Avg turns: 1.00")
        self.assertEqual(actual["emptySplit"], [" Avg output: 0", "   Claude Code: 0", "   Codex: 0"])
        self.assertEqual(actual["chartTotals"], [3, 450])

    def test_calendar_ranges_use_server_day_with_browser_on_either_side_of_midnight(self):
        actual = self.run_script(r"""
const RealDate = Date;
const ranges = ['today', 'week', 'month', 'prev-month', '7d'];
const results = [
  ['America/Los_Angeles', '2026-06-01T00:30:00Z', '2026-06-01 00:30:00'],
  ['Asia/Kathmandu', '2026-05-31T20:30:00Z', '2026-05-31 20:30:00'],
].map(([zone, instant, generated_at]) => {
  process.env.TZ = zone;
  const now = new RealDate(instant);
  globalThis.Date = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [now])); }
  };
  rawData = { generated_at };
  return {
    browserDay: now.getDate(),
    bounds: ranges.map(range => {
      const { start, end } = getRangeBounds(range);
      return [start, end];
    }),
    refresh: ranges.map(range => rangeIncludesToday(range)),
  };
});
console.log(JSON.stringify(results));
""")
        refresh = [True, True, True, False, True]
        self.assertEqual(actual, [
            {"browserDay": 31, "refresh": refresh, "bounds": [
                ["2026-06-01", "2026-06-01"], ["2026-06-01", "2026-06-07"],
                ["2026-06-01", "2026-06-30"], ["2026-05-01", "2026-05-31"],
                ["2026-05-26", "2026-06-01"],
            ]},
            {"browserDay": 1, "refresh": refresh, "bounds": [
                ["2026-05-31", "2026-05-31"], ["2026-05-25", "2026-05-31"],
                ["2026-05-01", "2026-05-31"], ["2026-04-01", "2026-04-30"],
                ["2026-05-25", "2026-05-31"],
            ]},
        ])

    def test_rolling_ranges_include_usage_from_a_server_day_ahead(self):
        actual = self.run_script(r"""
process.env.TZ = 'America/Los_Angeles';
const RealDate = Date;
const now = new RealDate('2026-03-10T00:00:00Z'); // March 9, 5 p.m. in the browser.
globalThis.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [now])); }
};
const model = 'claude-sonnet-5';
const daily = ['2025-12-09', '2026-03-03', '2026-03-10', '2026-03-11'].map(day => ({
  day, model, input: 1000000, output: 0, cache_read: 0, cache_creation: 0, turns: 1,
}));
rawData = { generated_at: '2026-03-10 00:00:00', daily_by_model: daily, sessions_all: [] };
selectedModels = new Set([model]);
let cost, days;
renderStats = totals => { cost = totals.cost; };
renderDailyChart = rows => { days = rows.map(row => row.day); };
renderHourlyChart = renderModelChart = renderProjectChart = renderSubagentChart = () => {};
const results = ['7d', '30d', '90d'].map(range => {
  selectedRange = range;
  applyFilter();
  return { cost, days, refresh: rangeIncludesToday(range) };
});
console.log(JSON.stringify({ browserDay: now.getDate(), results }));
""")
        self.assertEqual(actual, {
            "browserDay": 9,
            "results": [{"cost": 2, "days": ["2026-03-10"], "refresh": True}]
            + [{"cost": 4, "days": ["2026-03-03", "2026-03-10"], "refresh": True}] * 2,
        })

    def test_rolling_ranges_use_named_server_start_dates_and_a_closed_end(self):
        bounds = self.run_script(r"""
process.env.TZ = 'America/Los_Angeles';
const RealDate = Date;
const today = new RealDate(2026, 2, 9, 0, 15);
globalThis.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [today])); }
};
rawData = { generated_at: '2026-03-09 07:15:00' };
console.log(JSON.stringify(['7d', '30d', '90d'].map(range => getRangeBounds(range))));
""")
        self.assertEqual(bounds, [
            {"start": "2026-03-03", "end": "2026-03-09"},
            {"start": "2026-02-08", "end": "2026-03-09"},
            {"start": "2025-12-10", "end": "2026-03-09"},
        ])

    def test_rolling_range_keeps_first_day_across_late_evening_dst_jump(self):
        bounds = self.run_script(r"""
process.env.TZ = 'America/Nuuk';
const RealDate = Date;
const today = new RealDate(2026, 3, 3, 23, 30);
globalThis.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [today])); }
};
rawData = { generated_at: '2026-04-03 23:30:00' };
console.log(JSON.stringify(getRangeBounds('7d')));
""")
        self.assertEqual(bounds, {"start": "2026-03-28", "end": "2026-04-03"})

    def test_open_page_refreshes_across_server_midnight(self):
        result = self.run_script(r"""
const RealDate = Date;
let nowReads = 0;
globalThis.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [nowReads++ ? '2026-04-04T00:00:00' : '2026-04-03T23:59:59'])); }
};
window.location.search = '?range=today';
selectedRange = readURLRange();
const events = [], renders = [];
let tick;
let generated_at = '2026-04-03 23:59:59';
global.setInterval = (callback, delay) => { tick = callback; events.push(delay); return 1; };
global.clearInterval = id => { events.push(['clear', id]); tick = undefined; };
global.fetch = async (url, options) => {
  events.push([url, options?.method || 'GET']);
  return { json: async () => ({ all_models: [], generated_at }) };
};
applyFilter = () => { renders.push(getRangeBounds(selectedRange)); };
updateURL = () => {};
(async () => {
  scheduleAutoRefresh();
  await loadData();
  generated_at = '2026-04-04 00:00:00';
  await tick();
  const updated = elements.meta.innerHTML;
  await setRange('prev-month');
  console.log(JSON.stringify({ events, nowReads, renders, updated, previous: elements.meta.innerHTML, stopped: !tick }));
})();
""")
        self.assertEqual(result, {
            "events": [["/api/data", "GET"], 30000, ["/api/rescan", "POST"],
                       ["/api/data", "GET"], ["clear", 1], ["/api/data", "GET"]],
            "nowReads": 0,
            "renders": [{"start": "2026-04-03", "end": "2026-04-03"},
                        {"start": "2026-04-04", "end": "2026-04-04"},
                        {"start": "2026-03-01", "end": "2026-03-31"}],
            "updated": "Updated: 2026-04-04 00:00:00<br>Auto-refresh in 30s",
            "previous": "Updated: 2026-04-04 00:00:00",
            "stopped": True,
        })

    def test_selecting_previous_month_after_server_month_rollover(self):
        actual = self.run_script(r"""
selectedRange = 'prev-month';
let generated_at = '2026-03-31 23:59:59';
const renders = [];
let intervals = 0, loads = 0;
global.setInterval = () => ++intervals;
global.clearInterval = () => {};
global.fetch = async () => {
  loads++;
  const snapshot = { all_models: [], generated_at };
  return { json: async () => snapshot };
};
applyFilter = () => { renders.push(getRangeBounds(selectedRange)); };
updateURL = () => {};
(async () => {
  await loadData();
  generated_at = '2026-04-01 00:00:00';
  const today = setRange('today');
  const previous = setRange('prev-month');
  await Promise.all([today, previous]);
  console.log(JSON.stringify({ renders, loads, intervals, stopped: autoRefreshTimer === null }));
})();
""")
        self.assertEqual(actual, {
            "renders": [{"start": "2026-02-01", "end": "2026-02-28"},
                        {"start": "2026-03-01", "end": "2026-03-31"}],
            "loads": 3,
            "intervals": 1,
            "stopped": True,
        })

    def test_outstanding_refresh_cannot_replace_range_selection_snapshot(self):
        actual = self.run_script(r"""
selectedRange = 'today';
const renders = [];
let finishOldLoad;
rawData = { generated_at: '2026-03-31 23:59:58' };
global.setInterval = () => 1;
global.clearInterval = () => {};
global.fetch = () => new Promise(resolve => { finishOldLoad = resolve; });
applyFilter = () => { renders.push(getRangeBounds(selectedRange)); };
updateURL = () => {};
(async () => {
  const old = loadData();
  global.fetch = async () => ({ json: async () => ({ all_models: [], generated_at: '2026-04-01 00:00:00' }) });
  await setRange('prev-month');
  finishOldLoad({ json: async () => ({ all_models: [], generated_at: '2026-03-31 23:59:59' }) });
  await old;
  console.log(JSON.stringify({ renders, date: rawData.generated_at, stopped: autoRefreshTimer === null }));
})();
""")
        self.assertEqual(actual, {
            "renders": [{"start": "2026-03-01", "end": "2026-03-31"}],
            "date": "2026-04-01 00:00:00",
            "stopped": True,
        })

    def test_failed_previous_month_load_retries_until_the_range_renders(self):
        actual = self.run_script(r"""
selectedRange = 'today';
const renders = [], delays = [], requests = [];
let failures = 0;
let retry;
global.setTimeout = (callback, delay) => { retry = callback; delays.push(delay); return 1; };
global.clearTimeout = () => { retry = undefined; };
global.setInterval = () => 1;
global.clearInterval = () => {};
global.fetch = async (url, options) => {
  requests.push([url, options?.method || 'GET']);
  if (failures-- > 0) throw new TypeError('Failed to fetch');
  return { json: async () => ({ all_models: [], generated_at: '2026-04-04 00:00:00' }) };
};
applyFilter = () => { renders.push(getRangeBounds(selectedRange)); };
updateURL = () => {};
(async () => {
  await loadData();
  failures = 2;
  await setRange('prev-month');
  const firstError = elements.meta.innerHTML;
  if (retry) await retry();
  const retryError = elements.meta.innerHTML;
  if (retry) await retry();
  console.log(JSON.stringify({ renders, delays, requests, firstError, retryError,
    loaded: elements.meta.innerHTML, stopped: autoRefreshTimer === null, pending: !!retry }));
})();
""")
        self.assertEqual(actual, {
            "renders": [{"start": "2026-04-04", "end": "2026-04-04"},
                        {"start": "2026-03-01", "end": "2026-03-31"}],
            "delays": [3000, 3000],
            "requests": [["/api/data", "GET"]] * 4,
            "firstError": "Failed to fetch — retrying…",
            "retryError": "Failed to fetch — retrying…",
            "loaded": "Updated: 2026-04-04 00:00:00",
            "stopped": True,
            "pending": False,
        })

    def test_new_range_cancels_failed_selection_retry(self):
        actual = self.run_script(r"""
selectedRange = 'today';
const renders = [];
let retry, loads = 0;
global.setTimeout = (callback) => { retry = callback; return 1; };
global.clearTimeout = () => { retry = undefined; };
global.setInterval = () => 1;
global.clearInterval = () => {};
global.fetch = async () => {
  const data = ++loads === 2 ? { error: 'Server unavailable' } :
    { all_models: [], generated_at: '2026-04-04 00:00:00' };
  return { json: async () => data };
};
applyFilter = () => { renders.push(selectedRange); };
updateURL = () => {};
(async () => {
  await loadData();
  await setRange('prev-month');
  const wasRetrying = !!retry;
  await setRange('7d');
  console.log(JSON.stringify({ renders, loads, wasRetrying, pending: !!retry }));
})();
""")
        self.assertEqual(actual, {"renders": ["today", "7d"], "loads": 3,
                                  "wasRetrying": True, "pending": False})

    def test_first_load_waits_for_server_time_without_rendering_or_rescanning(self):
        actual = self.run_script(r"""
selectedRange = 'today';
const events = [];
let retry;
let data = { all_models: [] };
global.setTimeout = (callback, delay) => { retry = callback; events.push(delay); };
global.setInterval = (_, delay) => { events.push(delay); return 1; };
global.fetch = async (url, options) => {
  events.push([url, options?.method || 'GET']);
  return { json: async () => data };
};
applyFilter = () => { events.push(getRangeBounds(selectedRange)); };
(async () => {
  await loadData();
  const pending = elements.meta.innerHTML;
  data = { all_models: [], generated_at: '2026-04-04 00:00:00' };
  if (retry) await retry();
  console.log(JSON.stringify({ events, pending, loaded: elements.meta.innerHTML }));
})();
""")
        self.assertEqual(actual, {
            "events": [["/api/data", "GET"], 3000, ["/api/data", "GET"], 30000,
                       {"start": "2026-04-04", "end": "2026-04-04"}],
            "pending": "Waiting for server time — retrying…",
            "loaded": "Updated: 2026-04-04 00:00:00<br>Auto-refresh in 30s",
        })

    def test_refresh_tick_scans_before_loading_and_skips_overlapping_ticks(self):
        actual = self.run_script(r"""
const events = [];
let tick, finishScan;
rawData = { generated_at: '2026-04-03 23:59:59' };
global.setInterval = (callback, delay) => { tick = callback; events.push(delay); };
global.fetch = (url, options) => {
  events.push([url, options.method]);
  return new Promise(resolve => { finishScan = resolve; });
};
loadData = async () => { events.push('load'); };
scheduleAutoRefresh();
(async () => {
  const first = tick();
  if (events.includes('load')) events.push('loaded too soon');
  await tick();
  if (finishScan) finishScan();
  await first;
  console.log(JSON.stringify(events));
})();
""")
        self.assertEqual(actual, [30000, ["/api/rescan", "POST"], "load", "load"])

    def test_refresh_updates_model_choices_without_resetting_explicit_filter(self):
        actual = self.run_script(r"""
let models = ['claude-opus-4-7'];
global.setInterval = () => 1;
global.fetch = async () => ({ json: async () => ({ all_models: models, generated_at: '2026-04-03 23:59:59' }) });
applyFilter = () => {};
(async () => {
  await loadData();
  models.push('claude-sonnet-4-6');
  await loadData();
  const defaultSelection = [...selectedModels];
  window.location.search = '?models=';
  selectedModels.clear();
  models.push('claude-haiku-4-5');
  await loadData();
  console.log(JSON.stringify({ defaultSelection, selection: [...selectedModels], options: allModelsList }));
})();
""")
        self.assertEqual(actual, {"defaultSelection": ["claude-opus-4-7", "claude-sonnet-4-6"],
                                  "selection": [],
                                  "options": ["claude-opus-4-7", "claude-sonnet-4-6", "claude-haiku-4-5"]})

    def test_transcript_labels_round_trip_through_html_and_attributes(self):
        markup = self.run_script(r"""
const label = 'Release "draft" & <notes>';
buildFilterUI([label]);
const usage = { input: 1, output: 1, cache_read: 0, cache_creation: 0, turns: 1 };
renderSessionsTable([{ ...usage, session_id: 'session', project: label, topic: label,
  last: '2026-04-08', model: label, duration_min: 1 }]);
renderTopDispatches([{ ...usage, agent_type: label, model: label,
  start: '2026-04-08', tool_uses: label, duration_ms: 10 }]);
console.log(JSON.stringify(['model-checkboxes', 'sessions-body', 'dispatches-body']
  .map(id => elements[id].innerHTML)));
""")

        class Capture(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tags = []
                self.content = []

            def handle_starttag(self, tag, attrs):
                self.tags.append((tag, dict(attrs)))

            def handle_data(self, text):
                self.content.append(text)

        parsed = [Capture() for _ in markup]
        for parser, snippet in zip(parsed, markup):
            parser.feed(snippet)
        label = 'Release "draft" & <notes>'
        with self.subTest(surface="model filter"):
            attrs = dict(parsed[0].tags)
            self.assertEqual(attrs["label"]["title"], label)
            self.assertEqual(attrs["label"]["data-model"], label)
            self.assertEqual(attrs["input"]["value"], label)
        with self.subTest(surface="session title"):
            titles = [attrs["title"] for _, attrs in parsed[1].tags if "title" in attrs]
            self.assertEqual(titles, [label])
            self.assertIn(label, parsed[1].content)
        with self.subTest(surface="dispatch tool count"):
            self.assertNotIn("notes", dict(parsed[2].tags))
            self.assertEqual(parsed[2].content.count(label), 3)


class TestDashboardRequests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.projects = self.work / "projects"
        self.projects.mkdir()
        self.db = self.work / "usage.db"
        for patch in (mock.patch.object(dashboard, "DB_PATH", self.db),
                      mock.patch.dict(os.environ, {"CODEX_HOME": str(self.work / "codex")}),
                      mock.patch.object(scanner, "DEFAULT_PROJECTS_DIRS", [self.projects])):
            patch.start()
            self.addCleanup(patch.stop)
        self.server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port

    def request(self, method, path, headers=None, port=None):
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=5)
        try:
            conn.request(method, path, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def test_rescan_imports_new_codex_usage_with_default_roots(self):
        sessions = self.work / "codex" / "sessions"
        sessions.mkdir(parents=True)
        rollout = sessions / "rollout-fixture.jsonl"
        write_records(rollout, [meta(), context(), response("first", usage(300, 100, 0, 50))])
        status, _ = self.request("POST", "/api/rescan")
        self.assertEqual(status, 200)
        write_records(rollout, [response("second", usage(400, 200, 0, 100))], "a")
        status, body = self.request("POST", "/api/rescan")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["updated"], 1)
        status, body = self.request("GET", "/api/data")
        self.assertEqual(status, 200)
        snapshot = json.loads(body)
        self.assertEqual(snapshot["codex_models"], ["gpt-6.2-sol"])
        self.assertEqual([(r["source"], r["turns"], r["input"], r["cache_read"])
                          for r in snapshot["sessions_all"]], [("codex", 2, 400, 300)])

    def test_loopback_requires_local_host_and_same_post_origin(self):
        for method, path, headers, expected in (
            ("GET", "/api/data", {"Host": "usage.example.test"}, 403),
            ("GET", "/", {"Host": f"localhost:{self.port}"}, 200),
            ("POST", "/api/rescan", {"Origin": "https://example.test"}, 403),
            ("POST", "/api/rescan", {"Origin": f"http://127.0.0.1:{self.port + 1}"}, 403),
            ("POST", "/api/rescan", {"Origin": "null"}, 403),
            ("POST", "/api/rescan", {"Sec-Fetch-Site": "cross-site"}, 403),
            ("POST", "/api/rescan", {"Origin": f"http://127.0.0.1:{self.port}"}, 200),
            ("POST", "/api/rescan", {"Host": f"localhost:{self.port}",
                                     "Origin": f"http://localhost:{self.port}"}, 200),
        ):
            with self.subTest(method=method, headers=headers):
                self.assertEqual(self.request(method, path, headers)[0], expected)

    def test_dashboard_identity_page_does_not_read_the_snapshot(self):
        with mock.patch.object(dashboard, "get_dashboard_data") as snapshot:
            status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>Claude Code Usage Dashboard</title>", body)
        self.assertIn(b"fetch('/api/data')", body)
        snapshot.assert_not_called()

    def test_wildcard_bind_accepts_lan_hostname(self):
        with dashboard.ThreadingHTTPServer(("0.0.0.0", 0), dashboard.DashboardHandler) as server:
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            status, _ = self.request("POST", "/api/rescan", {"Host": "usage.example.test:9898",
                                     "Origin": "http://usage.example.test:9898"}, server.server_port)
            thread.join(5)
            self.assertEqual(status, 200)

    def test_docker_bind_requires_loopback_host_and_same_post_origin(self):
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_DOCKER": "1"}), \
             dashboard.ThreadingHTTPServer(("0.0.0.0", 0), dashboard.DashboardHandler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                for method, route, host, origin, expected in (
                    ("GET", "/", "external.example:9898", None, 403),
                    ("GET", "/api/data", "127.0.0.1:9898", None, 200),
                    ("GET", "/api/data", "localhost:9898", None, 200),
                    ("GET", "/api/data", "[::1]:9898", None, 200),
                    ("POST", "/api/rescan", "127.0.0.1:9898", "http://127.0.0.1:9999", 403),
                    ("POST", "/api/rescan", "127.0.0.1:9898", "http://127.0.0.1:9898", 200),
                ):
                    with self.subTest(method=method, host=host, origin=origin):
                        headers = {"Host": host}
                        if origin:
                            headers["Origin"] = origin
                        self.assertEqual(self.request(method, route, headers, server.server_port)[0], expected)
            finally:
                server.shutdown()
                thread.join()

    def test_post_does_not_overlap_startup_or_another_post(self):
        for startup in (True, False):
            with self.subTest(startup=startup):
                entered = threading.Event()
                release = threading.Event()
                done = threading.Event()
                scan_threads = []
                result = {"new": 0, "updated": 0, "skipped": 0}

                def slow_scan(**kwargs):
                    scan_threads.append(threading.current_thread())
                    entered.set()
                    release.wait(5)
                    done.set()
                    return result

                def check_busy():
                    self.assertTrue(entered.wait(5))
                    status, payload = self.request("POST", "/api/rescan")
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(payload), {"busy": True})

                if startup:
                    with mock.patch.object(cli, "cmd_scan", side_effect=slow_scan), \
                         mock.patch.object(scanner, "scan", return_value=result) as rescan, \
                         mock.patch.object(dashboard, "serve", side_effect=lambda **kwargs: check_busy()):
                        try:
                            cli.cmd_dashboard(no_browser=True)
                        finally:
                            release.set()
                            self.assertTrue(done.wait(5))
                            scan_threads[0].join(5)
                        rescan.assert_not_called()
                else:
                    calls = []

                    def first_scan(**kwargs):
                        calls.append(kwargs)
                        return slow_scan(**kwargs) if len(calls) == 1 else result

                    with mock.patch.object(scanner, "scan", side_effect=first_scan):
                        thread = threading.Thread(target=self.request, args=("POST", "/api/rescan"))
                        thread.start()
                        try:
                            check_busy()
                        finally:
                            release.set()
                            thread.join(6)
                    self.assertEqual(len(calls), 1)

    def test_cli_rescan_keeps_custom_projects_dir(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        script = """
import sys
from pathlib import Path
import cli, dashboard, scanner
scanner.DEFAULT_PROJECTS_DIRS = [Path(sys.argv[1])]
sys.argv = ['cli.py', 'dashboard', '--no-browser', '--port', sys.argv[2],
            '--projects-dir', sys.argv[3]]
cli.main()
"""
        custom = self.work / "custom"
        custom.mkdir()
        self.projects.joinpath("default.jsonl").write_text(
            _make_assistant_record(session_id="default") + "\n", encoding="utf-8")
        custom.joinpath("start.jsonl").write_text(_make_assistant_record(session_id="start") + "\n",
                                                 encoding="utf-8")
        with subprocess.Popen([sys.executable, "-c", script, str(self.projects), str(port), str(custom)],
                              env={**os.environ, "CLAUDE_USAGE_DB": str(self.db)},
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        _, payload = self.request("GET", "/api/data", port=port)
                        if json.loads(payload).get("sessions_all"):
                            break
                    except (OSError, http.client.HTTPException):
                        pass
                    self.assertIsNone(process.poll(), "dashboard process exited before startup")
                    time.sleep(0.02)
                else:
                    self.fail("startup scan did not appear in /api/data")
                custom.joinpath("next.jsonl").write_text(_make_assistant_record(session_id="next") + "\n",
                                                        encoding="utf-8")
                while time.monotonic() < deadline:
                    status, payload = self.request("POST", "/api/rescan", port=port)
                    self.assertEqual(status, 200)
                    if not json.loads(payload).get("busy"):
                        break
                    time.sleep(0.02)
                else:
                    self.fail("rescan stayed busy after startup")
                _, payload = self.request("GET", "/api/data", port=port)
                ids = {s["session_id"] for s in json.loads(payload)["sessions_all"]}
                self.assertEqual(ids, {"start", "next"})
            finally:
                process.terminate()

    def test_default_browser_and_printed_urls_use_the_ipv4_listener(self):
        urls = []
        output = io.StringIO()
        browser_opened = threading.Event()

        def remember(url):
            urls.append(url)
            browser_opened.set()

        with mock.patch.object(cli, "cmd_scan"), mock.patch("time.sleep"), \
             mock.patch("webbrowser.open", side_effect=remember), \
             mock.patch.object(dashboard.ThreadingHTTPServer, "serve_forever",
                               side_effect=lambda: browser_opened.wait(5)), redirect_stdout(output):
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            cli.cmd_dashboard(host="localhost", port=port)
            self.assertTrue(browser_opened.is_set())
        expected = f"http://127.0.0.1:{port}"
        self.assertEqual(urls, [expected])
        self.assertIn(expected, output.getvalue())
