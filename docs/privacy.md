# Privacy

Claude Usage reads Claude Code transcripts and Codex rollouts and keeps the SQLite database, usage reports, and cost estimates on the machine running the tool. The CLI, standalone browser dashboard, Docker image, and Homebrew installation send no telemetry. The dashboard page embedded in the VS Code sidebar also sends no telemetry. The extension host can send one anonymous event when the sidebar opens.

## Sidebar-opening telemetry

The official VS Code extension sends `dashboard_opened` when the dashboard sidebar first becomes visible or becomes visible again after being hidden. This includes a sidebar restored on window reload. Running **Claude Usage: Open Dashboard** while the sidebar is already visible adds no event. Refreshes, rescans, range changes, and errors add no events.

The extension makes a small HTTPS POST to Aptabase in the EU. The request times out after five seconds. Failed events are dropped.

| Field | Example | Why it is sent |
|---|---|---|
| `eventName` | `dashboard_opened` | Count openings of the dashboard sidebar. |
| `timestamp` | `2026-12-01T10:00:00.000Z` | Place openings in time. |
| `sessionId` | A random UUID | Group openings in one extension host process. The ID rotates after more than one hour between events or when the host restarts. |
| `props.installId` | A random UUID | Count distinct installs. The editor keeps it in the extension's global state on that installation and excludes it from Settings Sync. Separate editors or profiles can have separate IDs. |
| `props.editor` | `VS Code Insiders`, `Cursor`, `Windsurf`, `VSCodium` | Understand which editors people use. Unrecognized names are reported as `Other`. |
| `props.ui` | `desktop`, `web`, `other` | Distinguish desktop from browser-based editor UIs. |
| `props.remote` | `wsl`, `ssh`, `dev-container`, `codespaces`, `tunnel`, `none`, `other` | Understand which remote environments people use. The field contains a known category. |
| `systemProps.appVersion` | `1.6.0` | See which extension versions are in use. |
| `systemProps.osName` | `Windows`, `macOS`, `Linux` | Understand which operating system runs the extension. |
| `systemProps.osVersion` | `10.0.26200` | See the numeric kernel or build version. Custom kernel suffixes are discarded. |
| `systemProps.locale` | `en`, `pt-BR` | Understand which editor UI languages are in use. |
| `systemProps.isDebug` | `false` | Separate installed builds from extension development hosts in Aptabase. |
| `systemProps.sdkVersion` | `claude-usage-phuryn@1.6.0` | Identify this client in Aptabase. The extension uses Node's HTTPS library. |
| Country and region | `Poland` | Aptabase derives coarse geography from the request IP. |

OS fields describe the machine running the Node extension host. In a remote window, that can be the WSL environment, SSH server, container, or Codespace. The editor and UI fields describe the editor you see. Aptabase uses the request IP to derive location and a daily pseudonymous identifier. Aptabase does not store the IP itself. [Aptabase privacy policy](https://aptabase.com/legal/privacy).

## What telemetry never includes

- Transcripts, prompts, responses, code, token counts, costs, model names, projects, branches, sessions, or subagent details.
- File or workspace names, paths, Python configuration, dashboard ports, remote hostnames, raw editor-provided names, or error text.
- Accounts, logins, email addresses, hardware identifiers, or machine names. The install ID is generated at random.

## How to opt out

The editor must allow usage telemetry, `claudeUsage.telemetry.enabled` must be on, and the extension ID must be `PawelHuryn.claude-usage-phuryn` (case-insensitive). A fork published under a different ID does not report to the official project. The Aptabase ingestion key is public.

To opt out, set **Claude Usage › Telemetry: Enabled** to off or set `"claudeUsage.telemetry.enabled": false` in your editor settings. You can also disable usage telemetry globally through `telemetry.telemetryLevel`. These settings apply to subsequent openings without a reload.

## Other network requests

- The dashboard loads Chart.js 4.4.0 from jsDelivr. The browser checks the script against its Subresource Integrity hash.
- The standalone dashboard checks GitHub's public releases API for a newer version and caches a successful result for 24 hours in the browser. The embedded dashboard leaves update checks to the editor. The lookup sends no usage data.
- The extension probes the local dashboard server on `127.0.0.1`. The dashboard itself loads data from its own server and requests a rescan from that server during auto-refresh and when you click **Rescan**. CSV downloads are generated in the page.
- Links to Anthropic pricing, OpenAI pricing, GitHub, the VS Code Marketplace, and the newsletter open only when followed. Installing or updating through an editor, package manager, Git, or Docker uses that tool's normal download sources.
