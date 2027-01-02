#!/usr/bin/env bash
# Package the exact committed source tree as a board-independent Jellyby app.
# Usage: scripts/package-app.sh <version> <output-dir-outside-checkout>
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "usage: $0 <version> <output-dir-outside-checkout>" >&2
  exit 2
fi
VERSION=$1
OUT_DIR=$2
# Require the tools used for reproducible archiving and verification up front.
for tool in git gzip python3 sha256sum awk tar install mktemp; do
  command -v "$tool" >/dev/null 2>&1 || { echo "Required tool not found: $tool" >&2; exit 1; }
done
if [[ ! "$VERSION" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "Invalid version (use letters, digits, dot, underscore or dash): $VERSION" >&2
  exit 2
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
COMMIT="$(git rev-parse --verify HEAD)"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
case "$OUT_DIR" in
  "$REPO_ROOT"|"$REPO_ROOT"/*)
    echo "Output directory must be outside the checkout: $OUT_DIR" >&2
    exit 2
    ;;
esac

# git archive ignores working-tree changes. Never silently package a different
# source tree from the one the developer sees; CI checkouts are naturally clean.
if [[ -n "$(git status --porcelain --untracked-files=all)" ]]; then
  echo "Refusing to package a dirty checkout; commit or stash source changes first:" >&2
  git status --short >&2
  exit 1
fi

# This is a reference for the separate ZERO 3 hardware-decoder package, not a
# downloaded or bundled binary. The public, empty players.json template remains
# the only players file in the archive; real /etc/jellyby configs are never read.
# shellcheck source=/dev/null
. "$REPO_ROOT/mpv-package.conf"
: "${MPV_DEB_URL:?MPV_DEB_URL missing from mpv-package.conf}"
: "${MPV_DEB_SHA256:?MPV_DEB_SHA256 missing from mpv-package.conf}"

BASE="jellyby-app-$VERSION"
ARCHIVE="$BASE.tar.gz"
MANIFEST="$BASE.manifest.json"
CHECKSUM="$ARCHIVE.sha256"
INSTALLER="$BASE-install.sh"
TMP="$(mktemp -d "$OUT_DIR/.package-app.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

# git archive supplies commit-controlled paths/mtimes; gzip -n omits its own
# timestamp and filename. No base image, build output or working-tree files enter.
git archive --format=tar HEAD | gzip -n -9 > "$TMP/$ARCHIVE"
# Refuse links/special files and unsafe paths before publishing the archive.
python3 - "$TMP/$ARCHIVE" <<'PY'
import sys
import tarfile

with tarfile.open(sys.argv[1], "r:gz") as tf:
    for member in tf.getmembers():
        if (member.name.startswith("/") or ".." in member.name.split("/")
                or not (member.isfile() or member.isdir())):
            raise SystemExit("Unsafe archive member: " + member.name)
PY
SHA256="$(sha256sum "$TMP/$ARCHIVE" | awk '{print $1}')"
(
  cd "$TMP"
  sha256sum "$ARCHIVE" > "$CHECKSUM"
)

python3 - "$TMP/$MANIFEST" "$VERSION" "$COMMIT" "$ARCHIVE" "$SHA256" \
  "$MPV_DEB_URL" "$MPV_DEB_SHA256" <<'PY'
import json
import sys

path, version, commit, archive, sha256, mpv_url, mpv_sha256 = sys.argv[1:]
manifest = {
    "format": 1,
    "package": "jellyby-app",
    "version": version,
    "source_commit": commit,
    "archive": archive,
    "archive_sha256": sha256,
    "custom_mpv": {
        "package": "jellyby-mpv",
        "board": "zero3",
        "included": False,
        "url": mpv_url,
        "sha256": mpv_sha256,
        "installer": "scripts/install-mpv-rockchip.sh",
    },
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(manifest, f, indent=2, sort_keys=True)
    f.write("\n")
PY

# Also ship the installer outside the archive so it can verify the archive
# before anything is extracted.
cp "$REPO_ROOT/scripts/install-app-package.sh" "$TMP/$INSTALLER"
chmod 755 "$TMP/$INSTALLER"

for file in "$ARCHIVE" "$MANIFEST" "$CHECKSUM" "$INSTALLER"; do
  if [[ -e "$OUT_DIR/$file" ]]; then
    echo "Refusing to overwrite existing output: $OUT_DIR/$file" >&2
    exit 1
  fi
done
mv "$TMP/$ARCHIVE" "$TMP/$MANIFEST" "$TMP/$CHECKSUM" "$TMP/$INSTALLER" "$OUT_DIR/"

echo "Source commit: $COMMIT"
echo "Created app package (no base OS image or jellyby-mpv binary):"
printf '  %s\n' "$OUT_DIR/$ARCHIVE" "$OUT_DIR/$CHECKSUM" \
  "$OUT_DIR/$MANIFEST" "$OUT_DIR/$INSTALLER"
