#!/usr/bin/env node
/**
 * Publish a released .vsix to Open VSX.
 *
 * Adapted from the sibling grok-build-vscode repo's script of the same name.
 * Both extensions live in the same verified Open VSX namespace (PawelHuryn).
 *
 * What it publishes is the .vsix attached to the GitHub Release, never a local
 * rebuild, so Open VSX gets byte-for-byte what GitHub got:
 *
 *   gh release download vX.Y.Z --pattern "claude-usage-phuryn-X.Y.Z.vsix"
 *   npm run publish:ovsx -- --vsix path/to/claude-usage-phuryn-X.Y.Z.vsix
 *
 * The token comes from OVSX_PAT or OPEN_VSX_API_KEY in the environment, or from
 * OPEN_VSX_API_KEY in this folder's .env (gitignored), or in the sibling
 * grok-build-vscode checkout's .env (same namespace key). Without one, `ovsx` opens
 * an interactive prompt, which in a non-interactive shell fails with "User force
 * closed the prompt" — a message that says nothing about the real problem.
 */
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const pkg = JSON.parse(readFileSync(path.join(root, "package.json"), "utf8"));
const version = pkg.version;

const argv = process.argv.slice(2);
const vsixArg = argv.includes("--vsix") ? argv[argv.indexOf("--vsix") + 1] : "";
const downloadHint = `Download the release's own: gh release download v${version} --pattern "${pkg.name}-${version}.vsix"`;
if (!vsixArg || vsixArg.startsWith("--")) {
  console.error("Pass --vsix <path> with the GitHub Release asset.");
  console.error(downloadHint);
  process.exit(1);
}
const vsix = path.resolve(vsixArg);

if (!existsSync(vsix)) {
  console.error(`No ${vsix}.`);
  console.error(downloadHint);
  process.exit(1);
}
// Publishing yesterday's .vsix under today's version is invisible until someone installs it.
if (!path.basename(vsix).includes(`-${version}.vsix`)) {
  console.error(`${path.basename(vsix)} is not version ${version} (package.json) — refusing to publish a mismatch.`);
  process.exit(1);
}

const ovsx = path.join(root, "node_modules", "ovsx", "bin", "ovsx");
if (!existsSync(ovsx)) {
  console.error("Open VSX CLI is missing. Run npm ci in vscode-extension first.");
  process.exit(1);
}

/**
 * OPEN_VSX_API_KEY from a gitignored .env: this folder's own first, then the
 * sibling grok-build-vscode checkout's, which holds the key for the same
 * PawelHuryn namespace. Read only, never copied.
 */
function tokenFromEnvFile(envPath) {
  if (!existsSync(envPath)) return "";
  for (const line of readFileSync(envPath, "utf8").split(/\r?\n/)) {
    const m = /^\s*OPEN_VSX_API_KEY\s*=\s*(.*)$/.exec(line);
    if (m) return m[1].trim().replace(/^["']|["']$/g, "");
  }
  return "";
}

const token = process.env.OVSX_PAT || process.env.OPEN_VSX_API_KEY
  || tokenFromEnvFile(path.join(root, ".env"))
  || tokenFromEnvFile(path.resolve(root, "..", "..", "grok-build-vscode", ".env"));
if (!token) {
  console.error("No Open VSX token. Set OVSX_PAT or OPEN_VSX_API_KEY, or OPEN_VSX_API_KEY in vscode-extension/.env or ../grok-build-vscode/.env.");
  console.error("Tokens come from https://open-vsx.org/user-settings/tokens");
  process.exit(1);
}

console.log(`Publishing ${path.basename(vsix)} to Open VSX...`);
try {
  execFileSync(process.execPath, [ovsx, "publish", vsix], {
    stdio: "inherit",
    cwd: root,
    env: { ...process.env, OVSX_PAT: token },
  });
} catch {
  process.exit(1);
}
