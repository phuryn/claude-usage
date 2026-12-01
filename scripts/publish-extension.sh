#!/usr/bin/env bash
set -euo pipefail

# Publish a released .vsix to Open VSX and the VS Code Marketplace.
#
# USAGE
#   scripts/publish-extension.sh vX.Y.Z [--skip-ovsx] [--skip-marketplace]
#
# Run it after tag-on-merge.yml has created the GitHub Release for vX.Y.Z. Both
# stores get the release's own .vsix, byte for byte, never a local rebuild.
#
#   1. Open VSX: vscode-extension/scripts/publish-ovsx.mjs with the namespace
#      token (OVSX_PAT / OPEN_VSX_API_KEY, vscode-extension/.env, or the sibling
#      grok-build-vscode/.env, which holds the same PawelHuryn namespace key).
#      Skipped when Open VSX already serves the version.
#   2. VS Code Marketplace: dispatches .github/workflows/marketplace-publish.yml
#      (Trusted Publishing, `vsce publish --oidc`, no token anywhere) and fails
#      if that run fails.
#   3. Polls the public gallery until it serves the version. Verification
#      usually takes about 10 minutes; uploaded is not the same as installable.
#
# Mirrors grok-build-vscode's release.ps1 steps 9 and 9b under this extension's
# own names (publisher PawelHuryn, extension claude-usage-phuryn), so neither
# repo's tooling overwrites the other's. See AGENTS.md "Versioning and releases".

REPO_SLUG="phuryn/claude-usage"
EXT_ID="PawelHuryn.claude-usage-phuryn"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

TAG="${1:-}"
case "$TAG" in
  v[0-9]*.[0-9]*.[0-9]*) ;;
  *) echo "usage: $0 vX.Y.Z [--skip-ovsx] [--skip-marketplace]" >&2; exit 1 ;;
esac
shift
SKIP_OVSX=0; SKIP_MP=0
for a in "$@"; do
  case "$a" in
    --skip-ovsx) SKIP_OVSX=1 ;;
    --skip-marketplace) SKIP_MP=1 ;;
    *) echo "unknown option: $a" >&2; exit 1 ;;
  esac
done
VERSION="${TAG#v}"
VSIX_NAME="claude-usage-phuryn-${VERSION}.vsix"

gallery_version() {
  curl -s -X POST "https://marketplace.visualstudio.com/_apis/public/gallery/extensionquery" \
    -H "Content-Type: application/json" -H "Accept: application/json;api-version=7.2-preview.1" \
    -d "{\"filters\":[{\"criteria\":[{\"filterType\":7,\"value\":\"$EXT_ID\"}]}],\"flags\":17}" \
    | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{const v=JSON.parse(s).results[0].extensions[0].versions.map(x=>x.version);console.log(v.join(" "))}catch{console.log("")}})'
}

ovsx_has_version() {
  curl -s -o /dev/null -w "%{http_code}" "https://open-vsx.org/api/PawelHuryn/claude-usage-phuryn/$VERSION" | grep -q '^200$'
}

# The package.json version on this checkout must match, or publish-ovsx.mjs refuses.
# Git Bash paths (/c/..., /tmp/...) mean nothing to a Windows node; hand it native ones.
native_path() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }

PKG_VERSION="$(cd "$REPO_DIR/vscode-extension" && node -p "require('./package.json').version")"
[ "$PKG_VERSION" = "$VERSION" ] || { echo "❌  vscode-extension/package.json is $PKG_VERSION, not $VERSION — check out the release first." >&2; exit 1; }

# ── 1. Open VSX ──────────────────────────────────────────────────────────────
if [ "$SKIP_OVSX" = 1 ]; then
  echo "⏭   Open VSX skipped (--skip-ovsx)"
elif ovsx_has_version; then
  echo "✅  Open VSX already serves $VERSION"
else
  WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
  echo "⬇️   Downloading $VSIX_NAME from the $TAG release..."
  gh release download "$TAG" --repo "$REPO_SLUG" --pattern "$VSIX_NAME" --dir "$WORK"
  ( cd "$REPO_DIR/vscode-extension" && npm ci && npm run publish:ovsx -- --vsix "$(native_path "$WORK/$VSIX_NAME")" )
fi

# ── 2. VS Code Marketplace (Trusted Publishing) ──────────────────────────────
if [ "$SKIP_MP" = 1 ]; then
  echo "⏭   Marketplace skipped (--skip-marketplace): gh workflow run marketplace-publish.yml --repo $REPO_SLUG --ref main -f release_tag=$TAG"
  exit 0
fi
if gallery_version | tr ' ' '\n' | grep -qx "$VERSION"; then
  echo "✅  The VS Code Marketplace already serves $VERSION"
  exit 0
fi

echo "🚀  Dispatching marketplace-publish.yml for $TAG..."
BEFORE="$(gh run list --repo "$REPO_SLUG" --workflow=marketplace-publish.yml --limit 1 --json databaseId --jq '.[0].databaseId // 0')"
gh workflow run marketplace-publish.yml --repo "$REPO_SLUG" --ref main -f release_tag="$TAG"
RUN=""
for _ in $(seq 1 30); do
  sleep 4
  RUN="$(gh run list --repo "$REPO_SLUG" --workflow=marketplace-publish.yml --limit 1 --json databaseId --jq '.[0].databaseId // 0')"
  [ "$RUN" != "$BEFORE" ] && [ "$RUN" != "0" ] && break
  RUN=""
done
[ -n "$RUN" ] || { echo "❌  The dispatched run never appeared — check: gh run list --repo $REPO_SLUG --workflow=marketplace-publish.yml" >&2; exit 1; }
if ! gh run watch "$RUN" --repo "$REPO_SLUG" --exit-status >/dev/null; then
  echo "❌  marketplace-publish.yml run $RUN failed:" >&2
  gh run view "$RUN" --repo "$REPO_SLUG" --log-failed | tail -20 >&2
  exit 1
fi
echo "✅  Uploaded (run $RUN). Waiting for Marketplace verification..."

# ── 3. Wait until the public gallery serves it ──────────────────────────────
for i in $(seq 1 40); do
  if gallery_version | tr ' ' '\n' | grep -qx "$VERSION"; then
    echo "✅  PUBLISHED $VERSION — live in the VS Code Marketplace (poll $i)"
    exit 0
  fi
  sleep 30
done
echo "⚠️   Uploaded, but after 20 minutes the gallery still does not serve $VERSION." >&2
echo "    Check the publisher page for a validation error (e.g. the virus scan)." >&2
exit 1
