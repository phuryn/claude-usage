import { randomUUID } from "node:crypto";
import * as https from "node:https";
import { release } from "node:os";
import * as vscode from "vscode";

// Public ingestion key for this extension's EU Aptabase project.
const APTABASE_APP_KEY = "A-EU-0774811958";
const OFFICIAL_EXTENSION_ID = "pawelhuryn.claude-usage-phuryn";
const INSTALL_ID_KEY = "claudeUsage.telemetry.installId";
const SESSION_IDLE_MS = 60 * 60 * 1000;
const REQUEST_DEADLINE_MS = 5_000;
const UUID_V4 = /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/i;

const EDITORS = new Map([
  ["visual studio code", "VS Code"],
  ["visual studio code - insiders", "VS Code Insiders"],
  ["visual studio code insiders", "VS Code Insiders"],
  ["code - oss", "Code - OSS"],
  ["cursor", "Cursor"],
  ["windsurf", "Windsurf"],
  ["vscodium", "VSCodium"],
  ["vscodium - insiders", "VSCodium Insiders"],
  ["antigravity", "Antigravity"],
  ["antigravity ide", "Antigravity"],
]);
const VS_CODE_WEB_HOSTS = new Set(["vscode.dev", "github.dev", "codespaces"]);
const REMOTES = new Map([
  ["wsl", "wsl"],
  ["ssh-remote", "ssh"],
  ["dev-container", "dev-container"],
  ["attached-container", "dev-container"],
  ["codespaces", "codespaces"],
  ["tunnel", "tunnel"],
]);
const OS_NAMES = new Map([["win32", "Windows"], ["darwin", "macOS"], ["linux", "Linux"]]);

function aptabaseEndpoint(key: string): URL | undefined {
  const region = /^A-(EU|US)-[0-9]{10}$/.exec(key)?.[1];
  if (region) return new URL(`https://${region.toLowerCase()}.aptabase.com/api/v0/events`);
}

function environmentProps() {
  const { appName, appHost, remoteName, uiKind } = vscode.env;
  const ui = uiKind === vscode.UIKind.Web ? "web" : uiKind === vscode.UIKind.Desktop ? "desktop" : "other";
  const knownEditor = typeof appName === "string" ? EDITORS.get(appName.toLowerCase()) : undefined;
  return {
    editor: knownEditor ?? (ui === "web" && VS_CODE_WEB_HOSTS.has(appHost) ? "VS Code" : "Other"),
    ui,
    remote: remoteName === undefined ? "none" : REMOTES.get(remoteName) ?? "other",
  };
}

function buildEvent(context: vscode.ExtensionContext, installId: string, sessionId: string, now: number) {
  const version = context.extension.packageJSON.version;
  const appVersion = typeof version === "string" && /^[0-9]{1,6}(\.[0-9]{1,6}){2}$/.test(version) ? version : "";
  const language = vscode.env.language;
  const locale = typeof language === "string" && language.length <= 10
    && /^[a-z]{2,3}(?:-[a-z]{4})?(?:-[a-z]{2}|-[0-9]{3})?$/i.test(language)
    ? language : "";
  return {
    timestamp: new Date(now).toISOString(),
    sessionId,
    eventName: "dashboard_opened",
    systemProps: {
      appVersion,
      osName: OS_NAMES.get(process.platform) ?? "Other",
      // Custom kernel builds can append arbitrary text to the release string.
      osVersion: /^[0-9]{1,6}(?:\.[0-9]{1,6}){1,4}/.exec(release())?.[0] ?? "",
      locale,
      isDebug: context.extensionMode !== vscode.ExtensionMode.Production,
      sdkVersion: `claude-usage-phuryn@${appVersion || "unknown"}`,
    },
    props: { installId, ...environmentProps() },
  };
}

function postEvent(endpoint: URL, appKey: string, event: ReturnType<typeof buildEvent>): void {
  const body = JSON.stringify([event]);
  const request = https.request(endpoint, {
    method: "POST",
    agent: false,
    headers: {
      "App-Key": appKey,
      "Content-Type": "application/json",
      "Content-Length": Buffer.byteLength(body),
    },
  }, response => {
    response.on("error", () => {});
    response.resume();
  });
  // An absolute deadline covers DNS, connection, and even a trickling response.
  const deadline = setTimeout(() => request.destroy(), REQUEST_DEADLINE_MS).unref();
  request.once("close", () => clearTimeout(deadline));
  request.on("error", () => {});
  request.end(body);
}

export class DashboardTelemetry {
  private session: { id: string; lastEventAt: number } | undefined;
  private pendingInstallId: Promise<string> | undefined;

  constructor(private readonly context: vscode.ExtensionContext, private readonly appKey = APTABASE_APP_KEY) {}

  reportDashboardOpened(): void {
    setImmediate(() => void this.send().catch(() => {
      // Telemetry must never surface in the editor or affect the dashboard.
    }));
  }

  private allowsSend(): boolean {
    return vscode.env.isTelemetryEnabled === true
      && vscode.workspace.getConfiguration("claudeUsage").get("telemetry.enabled", true) === true
      && this.context.extension.id.toLowerCase() === OFFICIAL_EXTENSION_ID;
  }

  private async installId(): Promise<string> {
    if (this.pendingInstallId) return this.pendingInstallId;
    const state = this.context.globalState;
    const saved = state.get<unknown>(INSTALL_ID_KEY);
    if (typeof saved === "string" && UUID_V4.test(saved)) return saved;
    const id = randomUUID();
    this.pendingInstallId = Promise.resolve(state.update(INSTALL_ID_KEY, id)).then(() => id);
    try {
      return await this.pendingInstallId;
    } finally {
      this.pendingInstallId = undefined;
    }
  }

  private async send(): Promise<void> {
    if (!this.allowsSend()) return;
    const endpoint = aptabaseEndpoint(this.appKey);
    if (!endpoint) return;
    const installId = await this.installId();
    // The setting can change while the editor is persisting the install id.
    if (!this.allowsSend()) return;
    const now = Date.now();
    const sessionId = this.session && now - this.session.lastEventAt <= SESSION_IDLE_MS
      ? this.session.id : randomUUID();
    const event = buildEvent(this.context, installId, sessionId, now);
    postEvent(endpoint, this.appKey, event);
    this.session = { id: sessionId, lastEventAt: now };
  }
}
