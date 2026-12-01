# Rejected review findings

Findings from independent review rounds and audits that are real in code but too rare, or too contrived, to fix. Each was triaged by harm, who hits it and how often, and whether it crosses a line (lost or wrong cost data shown silently, private data leaving the machine, code reaching users). When a later review reports one of these cases again, match it against this file instead of fixing it. New evidence that people actually hit one (an issue, a report) reopens it.

Rounds are numbered in one sequence per repository; "Audit" is the 2026-12-01 static security audit.

| Round | Finding | Why it is not fixed | Rejected |
| --- | --- | --- | --- |
| 001 #1 | After an upgrade, a CLI report run before the first scan prices old 1-hour cache writes at the 5-minute rate. | Once per upgrade, and the first scan corrects it; the dashboard and extension scan at start. | 2026-12-01 |
| 001 #3 | If the first scan after upgrading points `--projects-dir` elsewhere, history in the default folder keeps the old 1-hour pricing and unnamed dispatches. | Needs two uncommon conditions at once; the extension never passes `--projects-dir`. | 2026-12-01 |
| 001 #4, 002 #3, 003 #2, 004 | A record that an older release's scan caught mid-write keeps its partial counts, or stays skipped behind a saved cursor. | Only state an old release wrote at the instant of a write; current releases stop at an unterminated line. | 2026-12-01 |
| 001 #10, 002 #6 | Top Subagent Dispatches prices a dispatch that switched models at one model's rate. | A model switch mid-dispatch is rare; totals and every other view price per turn. | 2026-12-01 |
| 002 #2 | A bookmarked past-month view opened during a long first scan shows the first snapshot until reload. | Needs a past-range bookmark and a long first scan of unscanned history; a reload fixes it. | 2026-12-01 |
| 002 #7 | A CLI scan and a dashboard scan running at the same moment can double-count turns that lack message ids. | Claude Code always writes message ids, and the two scans must overlap. | 2026-12-01 |
| Audit A7 | CSV cells starting with `=` can become formulas in a spreadsheet. | Needs crafted text in the user's own transcripts, an export, and clicking through the spreadsheet's warning. | 2026-12-01 |
| Audit A8 | A model or agent label equal to a JavaScript built-in name (`constructor`) drops out of a table. | No real model id has such a name. | 2026-12-01 |
| Audit A12 | Another local process can take the extension's port during startup. | Needs hostile software already running on the machine. | 2026-12-01 |
| 012 #3 | Another container on Docker's default bridge network can reach the dashboard's listener directly and send a loopback `Host`. | Needs hostile software already running on the machine (as Audit A12); the launcher uses its own network. | 2026-12-01 |
| 013 #2 | Clicking the Sessions CSV link between choosing a range and its snapshot arriving exports the previous range's sessions. | Needs two acts inside one local fetch, normally milliseconds; the export follows the rendered table. | 2026-12-01 |
| 014 #1 | `install.sh` run from WSL against a Windows checkout made with CRLF line endings fails at its first line. | The README clones inside WSL; reusing a Windows `autocrlf` checkout from WSL is uncommon, and the failure is immediate and visible. | 2026-12-01 |
| 014 #2 | A source install deletes `.vsix` files kept in `vscode-extension/` before building. | That folder holds the script's own build output; every release `.vsix` stays downloadable from GitHub Releases. | 2026-12-01 |
| 015 #1 | A VSIX built from source, or from a fork that keeps the official publisher and name, reports to the official telemetry project; an extension development host reports with `isDebug` set. | Those builds run the official code under the official id, with the same gates and opt-out; a fork published to a marketplace needs its own publisher, so the id gate stops it. The sibling extension works the same way. | 2026-12-01 |
| 015 #2 | One turn without a timestamp hides the All Time cache hit-rate line (the range figures still show). | Claude Code timestamps every assistant record; the failure is a missing line, never a wrong figure. | 2026-12-01 |
| 015 #3 | An editor that reports a made-up locale shaped like `en-acme-us` sends it in the locale field. | Editors take the locale from their language packs; a private four-letter subtag would be a contrived editor build, and the field still holds only a locale-shaped value. | 2026-12-01 |
| 015 #4 | Turning telemetry off within the seconds an opening's request is still connecting lets that one event finish. | The event records an opening made while telemetry was on; later openings send nothing. | 2026-12-01 |
| 008 #4 | A subagent dispatch that runs across midnight is filtered by its start day. | Rare; the dispatch still counts once, on one day. | 2026-12-01 |
| 008 #5 | Timestamps carrying an explicit offset instead of `Z` land in the wrong hour in the hourly chart's UTC mode. | Claude Code always writes `Z`; only hand-made sources differ. | 2026-12-01 |
| 009 #2 | `cli.py stats` averages per active day, not per calendar day. | A long-standing definition, not a defect; changing it would be a design change. | 2026-12-01 |
| 009 #3 | A corrupted `usage.db` leaves the VS Code sidebar on "Loading…" instead of the startup error with Retry. | Needs a damaged database; Retry never repaired one either. | 2026-12-01 |
| 009 #4 | Editing the page `<title>` in a custom checkout makes the sidebar's readiness check fail. | Contrived; the check identifies the dashboard by that title on purpose. | 2026-12-01 |
