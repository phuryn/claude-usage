import { createServer, request as httpRequest } from "node:http";
import type { IncomingMessage, RequestOptions } from "node:http";
import type { AddressInfo } from "node:net";
import { setImmediate as nextTurn } from "node:timers/promises";
import type { ExtensionContext, WebviewView } from "vscode";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { activate, deactivate } from "../src/extension";
import type { DashboardSidebar } from "../src/sidebar";
import { DashboardTelemetry } from "../src/telemetry";

const mocks = vi.hoisted(() => ({
  editor: { appName: "", appHost: "", remoteName: undefined as string | undefined, uiKind: 1, language: "", isTelemetryEnabled: true },
  setting: vi.fn(),
  request: vi.fn(),
  registerProvider: vi.fn(),
  registerCommand: vi.fn(),
  executeCommand: vi.fn(),
  kernel: vi.fn(),
}));
vi.mock("node:https", () => ({ request: mocks.request }));
vi.mock("node:os", () => ({ release: mocks.kernel }));
vi.mock("vscode", () => ({
  env: mocks.editor,
  UIKind: { Desktop: 1, Web: 2 },
  ExtensionMode: { Production: 1, Development: 2 },
  workspace: { getConfiguration: () => ({ get: mocks.setting }) },
  window: {
    createOutputChannel: () => ({ appendLine() {}, dispose() {} }),
    registerWebviewViewProvider: mocks.registerProvider,
    showErrorMessage: vi.fn(),
  },
  commands: { registerCommand: mocks.registerCommand, executeCommand: mocks.executeCommand },
}), { virtual: true });
vi.mock("../src/install-mode", () => ({ resolveInstallMode: () => ({ kind: "none" }) }));

type Capture = {
  raw: string;
  headers: IncomingMessage["headers"];
  path: string | undefined;
  method: string | undefined;
};
const received: Capture[] = [];
let hang = false;
let disconnected = false;
const server = createServer((req, res) => {
  req.setEncoding("utf8");
  let raw = "";
  req.on("data", chunk => { raw += chunk; });
  req.on("end", () => {
    received.push({ raw, headers: req.headers, path: req.url, method: req.method });
    if (hang) {
      res.once("close", () => { disconnected = true; });
    } else {
      res.writeHead(204).end();
    }
  });
});

function fakeContext(id = "PawelHuryn.claude-usage-phuryn") {
  const values = new Map<string, unknown>();
  const update = vi.fn(async (key: string, value: string) => { values.set(key, value); });
  const context = {
    globalState: { get: (key: string) => values.get(key), update },
    extension: { id, packageJSON: { version: "1.6.0", description: "private manifest text" } },
    extensionMode: 1,
    extensionUri: { fsPath: "/private/extension" },
    subscriptions: [],
  };
  return { context: context as unknown as ExtensionContext, values, update, manifest: context.extension.packageJSON };
}

function makeView() {
  const visibilityListeners: Array<() => void> = [];
  const view = {
    visible: true,
    webview: { html: "", options: {} },
    onDidDispose() {},
    onDidChangeVisibility(listener: () => void) { visibilityListeners.push(listener); },
  };
  return {
    view: view as unknown as WebviewView,
    setVisible(visible: boolean) {
      view.visible = visible;
      visibilityListeners.forEach(listener => listener());
    },
  };
}

function eventAt(index: number) {
  return JSON.parse(received[index].raw)[0];
}

beforeAll(async () => {
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
});

beforeEach(() => {
  vi.clearAllMocks();
  received.length = 0;
  hang = false;
  disconnected = false;
  Object.assign(mocks.editor, {
    appName: "Visual Studio Code - Insiders", appHost: "desktop", remoteName: undefined,
    uiKind: 1, language: "en", isTelemetryEnabled: true,
  });
  mocks.setting.mockImplementation((key, defaultValue) => key === "telemetry.enabled" ? true : defaultValue);
  mocks.kernel.mockReturnValue("10.0.26200");
  mocks.request.mockImplementation((url: URL, options: RequestOptions, response: (res: IncomingMessage) => void) => {
    // Rewrite the destination only. The production POST options and body reach
    // a real loopback server, and no test can reach the analytics host.
    const port = (server.address() as AddressInfo).port;
    return httpRequest(`http://127.0.0.1:${port}${url.pathname}`, options, response);
  });
});

afterEach(() => {
  deactivate();
  vi.restoreAllMocks();
});

afterAll(async () => {
  await new Promise<void>(resolve => server.close(() => resolve()));
});

describe("dashboard opening telemetry", () => {
  it("captures the allowlisted payload from activation, a reveal, and the Open Dashboard command", async () => {
    const { context, update } = fakeContext("PAWELHURYN.Claude-Usage-Phuryn");
    const { view, setVisible } = makeView();
    activate(context);
    const [id, provider] = mocks.registerProvider.mock.calls[0] as [string, DashboardSidebar];
    expect(id).toBe("claudeUsage.dashboard");
    const command = mocks.registerCommand.mock.calls.find(([id]) => id === "claudeUsage.open")?.[1];
    mocks.executeCommand.mockImplementation(async () => setVisible(true));
    provider.resolveWebviewView(view);
    await vi.waitFor(() => expect(received).toHaveLength(1));

    expect(mocks.request.mock.calls[0][0].href).toBe("https://eu.aptabase.com/api/v0/events");
    const request = received[0];
    expect(request.headers).toMatchObject({
      "app-key": "A-EU-0774811958",
      "content-type": "application/json",
      "content-length": String(Buffer.byteLength(request.raw)),
    });
    expect([request.method, request.path]).toEqual(["POST", "/api/v0/events"]);
    const uuid = expect.stringMatching(/^[a-f0-9-]{36}$/);
    expect(JSON.parse(request.raw)).toEqual([{
      timestamp: expect.stringMatching(/^\d{4}-\d{2}-\d{2}T.*Z$/),
      sessionId: uuid,
      eventName: "dashboard_opened",
      systemProps: {
        appVersion: "1.6.0", osName: expect.stringMatching(/^(Windows|macOS|Linux|Other)$/),
        osVersion: "10.0.26200", locale: "en", isDebug: false, sdkVersion: "claude-usage-phuryn@1.6.0",
      },
      props: { installId: uuid, editor: "VS Code Insiders", ui: "desktop", remote: "none" },
    }]);
    expect(eventAt(0).sessionId).not.toBe(eventAt(0).props.installId);
    expect(update).toHaveBeenCalledTimes(1);

    await command();
    provider.refresh();
    provider.setStatus("A path should never leave the extension");
    await nextTurn();
    expect(mocks.request).toHaveBeenCalledTimes(1);

    setVisible(false);
    await command();
    await vi.waitFor(() => expect(received).toHaveLength(2));
    expect(eventAt(1).props.installId).toBe(eventAt(0).props.installId);
    expect(eventAt(1).sessionId).toBe(eventAt(0).sessionId);
  });

  it.each([
    ["editor off", false, true, undefined, undefined],
    ["extension setting off", true, false, undefined, undefined],
    ["fork", true, true, "Fork.claude-usage-phuryn", undefined],
    ["empty key", true, true, undefined, ""],
    ["malformed key", true, true, undefined, "A-EU-123notvalid"],
    ["unknown region", true, true, undefined, "A-XX-0774811958"],
    ["key with trailing newline", true, true, undefined, "A-EU-0774811958\n"],
  ] as const)("does not send with %s", async (_, editorEnabled, extensionEnabled, id, key) => {
    mocks.editor.isTelemetryEnabled = editorEnabled;
    mocks.setting.mockReturnValue(extensionEnabled);
    const { context, update } = fakeContext(id);
    new DashboardTelemetry(context, key).reportDashboardOpened();
    await nextTurn();
    expect(mocks.request).not.toHaveBeenCalled();
    expect(update).not.toHaveBeenCalled();
  });

  it("honors setting changes on the next opening without reloading or backfilling", async () => {
    const { context } = fakeContext();
    const telemetry = new DashboardTelemetry(context);
    mocks.setting.mockReturnValue(false);
    telemetry.reportDashboardOpened();
    await nextTurn();
    expect(mocks.request).not.toHaveBeenCalled();
    mocks.setting.mockReturnValue(true);
    telemetry.reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(1));
    mocks.editor.isTelemetryEnabled = false;
    telemetry.reportDashboardOpened();
    await nextTurn();
    expect(mocks.request).toHaveBeenCalledTimes(1);
    mocks.editor.isTelemetryEnabled = true;
    telemetry.reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(2));
  });

  it.each([
    ["Cursor", "desktop", 1, "wsl", "Cursor", "desktop", "wsl"],
    ["Windsurf", "desktop", 1, "ssh-remote", "Windsurf", "desktop", "ssh"],
    ["VSCodium", "desktop", 1, "attached-container", "VSCodium", "desktop", "dev-container"],
    ["Visual Studio Code", "desktop", 1, "dev-container", "VS Code", "desktop", "dev-container"],
    ["", "github.dev", 2, "codespaces", "VS Code", "web", "codespaces"],
    ["C:\\Users\\Alice", "/alice", 2, "ssh-remote+alice@box", "Other", "web", "other"],
    ["Alice Smith", "private.host", 99, "__proto__", "Other", "other", "other"],
  ] as const)("maps editor %s and remote %s to closed categories", async (appName, appHost, uiKind, remoteName, editor, ui, remote) => {
    Object.assign(mocks.editor, { appName, appHost, uiKind, remoteName });
    const { context } = fakeContext();
    new DashboardTelemetry(context).reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(1));
    expect(eventAt(0).props).toEqual({ installId: expect.any(String), editor, ui, remote });
  });

  it("discards unsafe system strings and a corrupt stored install id", async () => {
    const { context, values, manifest } = fakeContext();
    values.set("claudeUsage.telemetry.installId", "/home/alice");
    mocks.editor.language = "alice/private";
    mocks.kernel.mockReturnValue("6.8.12-alice-private-host");
    manifest.version = "1.6.0-/private";
    new DashboardTelemetry({ ...context, extensionMode: 2 }).reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(1));
    expect(received[0].raw).not.toMatch(/alice|private/);
    expect(eventAt(0).systemProps).toMatchObject({
      appVersion: "", osVersion: "6.8.12", locale: "", isDebug: true, sdkVersion: "claude-usage-phuryn@unknown",
    });
    expect(eventAt(0).props.installId).toBe(values.get("claudeUsage.telemetry.installId"));
  });

  it("keeps a structured locale within Aptabase's ten-character limit", async () => {
    const { context } = fakeContext();
    const telemetry = new DashboardTelemetry(context);
    mocks.editor.language = "zh-Hans-CN";
    telemetry.reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(1));
    mocks.editor.language = "zho-Hans-CN";
    telemetry.reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(2));
    expect(eventAt(0).systemProps.locale).toBe("zh-Hans-CN");
    expect(eventAt(1).systemProps.locale).toBe("");
  });

  it("shares the install id across openings and host recreation, and rotates an idle session", async () => {
    const { context, update } = fakeContext();
    const now = Date.now();
    const dateNow = vi.spyOn(Date, "now").mockReturnValue(now);
    const telemetry = new DashboardTelemetry(context);
    telemetry.reportDashboardOpened();
    telemetry.reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(2));
    dateNow.mockReturnValue(now + 3_600_001);
    telemetry.reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(3));
    new DashboardTelemetry(context).reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(4));
    expect(update).toHaveBeenCalledTimes(1);
    expect(new Set(received.map((_request, index) => eventAt(index).props.installId)).size).toBe(1);
    const sessions = received.map((_request, index) => eventAt(index).sessionId);
    expect(sessions[0]).toBe(sessions[1]);
    expect(new Set(sessions).size).toBe(3);
  });

  it("drops the event if opting out while the install id is being saved", async () => {
    const { context, update } = fakeContext();
    let finish!: () => void;
    update.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    new DashboardTelemetry(context).reportDashboardOpened();
    await nextTurn();
    expect(update).toHaveBeenCalledTimes(1);
    mocks.setting.mockReturnValue(false);
    finish();
    await nextTurn();
    expect(mocks.request).not.toHaveBeenCalled();
  });

  it("silently drops events when building the event or persisting state fails", async () => {
    const { context, update } = fakeContext();
    update.mockRejectedValueOnce(new Error("storage failure"));
    const telemetry = new DashboardTelemetry(context);
    expect(() => telemetry.reportDashboardOpened()).not.toThrow();
    await nextTurn();
    expect(mocks.request).not.toHaveBeenCalled();
    mocks.kernel.mockImplementationOnce(() => { throw new Error("kernel unavailable"); });
    expect(() => telemetry.reportDashboardOpened()).not.toThrow();
    await nextTurn();
    expect(mocks.request).not.toHaveBeenCalled();
  });

  it("closes a stuck loopback request at the deadline without retrying", async () => {
    hang = true;
    const { context } = fakeContext();
    new DashboardTelemetry(context).reportDashboardOpened();
    await vi.waitFor(() => expect(received).toHaveLength(1));
    await vi.waitFor(() => expect(disconnected).toBe(true), { timeout: 6_000 });
    expect(mocks.request).toHaveBeenCalledTimes(1);
  }, 8_000);
});
