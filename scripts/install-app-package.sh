#!/usr/bin/env bash
# Verify and unpack a Jellyby app bundle. Does not install OS dependencies or
# run setup.sh unless --setup is explicitly supplied.
#
# Usage:
#   sudo scripts/install-app-package.sh jellyby-app-VERSION.tar.gz [--setup|--dry-run]
#   sudo jellyby-app-VERSION-install.sh jellyby-app-VERSION.tar.gz [--setup|--dry-run]
# Environment (optional): JELLYBY_INSTALL_ROOT, JELLYBY_VERSION.
set -euo pipefail

for tool in python3 tar install; do
  command -v "$tool" >/dev/null 2>&1 || { echo "Required tool not found: $tool" >&2; exit 1; }
done

if [[ $# -lt 1 || $# -gt 2 ]]; then
  echo "usage: $0 <jellyby-app-VERSION.tar.gz> [--setup|--dry-run]" >&2
  exit 2
fi
ARCHIVE=$1
RUN_SETUP=0
DRY_RUN=0
case "${2:-}" in
  "") ;;
  --setup) RUN_SETUP=1 ;;
  --dry-run) DRY_RUN=1 ;;
  *) echo "usage: $0 <jellyby-app-VERSION.tar.gz> [--setup|--dry-run]" >&2; exit 2 ;;
esac

if [[ ! -r "$ARCHIVE" ]]; then
  echo "Archive not readable: $ARCHIVE" >&2
  exit 1
fi
ARCHIVE="$(cd "$(dirname "$ARCHIVE")" && pwd)/$(basename "$ARCHIVE")"
case "$ARCHIVE" in
  */jellyby-app-*.tar.gz) ;;
  *) echo "Expected a jellyby-app-VERSION.tar.gz archive" >&2; exit 2 ;;
esac
BASE="$(basename "$ARCHIVE" .tar.gz)"
VERSION=${BASE#jellyby-app-}
if [[ ! "$VERSION" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "Invalid version in archive filename: $VERSION" >&2
  exit 2
fi
MANIFEST="${ARCHIVE%.tar.gz}.manifest.json"
if [[ ! -r "$MANIFEST" ]]; then
  echo "Manifest not readable next to archive: $BASE.manifest.json" >&2
  exit 1
fi

# The manifest binds the human-selected version, source commit and archive hash.
if ! python3 - "$MANIFEST" "$ARCHIVE" "$VERSION" <<'PY'
import hashlib
import json
import os
import sys
import tarfile

manifest_path, archive, version = sys.argv[1:]
with open(manifest_path, encoding="utf-8") as f:
    manifest = json.load(f)
expected_version = manifest.get("version")
if (manifest.get("format") != 1 or manifest.get("package") != "jellyby-app"
        or not expected_version or expected_version != version):
    raise SystemExit("Manifest package/version does not match archive filename")
archive_name = manifest.get("archive")
if archive_name != os.path.basename(archive):
    raise SystemExit("Manifest archive name does not match supplied archive")
commit = manifest.get("source_commit", "")
if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
    raise SystemExit("Manifest has an invalid source commit")
digest = hashlib.sha256()
with open(archive, "rb") as f:
    for block in iter(lambda: f.read(1024 * 1024), b""):
        digest.update(block)
actual = digest.hexdigest()
if actual != manifest.get("archive_sha256"):
    raise SystemExit("Archive SHA256 does not match manifest")
# Also validate a detached .sha256 when supplied; the manifest remains mandatory.
checksum_path = archive + ".sha256"
if os.path.isfile(checksum_path):
    with open(checksum_path, encoding="utf-8") as f:
        fields = f.read().strip().split()
    if len(fields) != 2 or fields[0] != actual or fields[1].lstrip("*") != os.path.basename(archive):
        raise SystemExit("Detached SHA256 file does not match archive")
with tarfile.open(archive, "r:gz") as tf:
    for member in tf.getmembers():
        name = member.name
        if (name.startswith("/") or ".." in name.split("/")
                or not (member.isfile() or member.isdir())
                or member.issym() or member.islnk()):
            raise SystemExit("Unsafe archive member: " + name)
print("Verified SHA256, manifest and archive paths")
print("Source commit: " + commit)
PY
then
  exit 1
fi

if [[ "$DRY_RUN" == "1" ]]; then
  echo "Dry run only; no files extracted and setup.sh was not run."
  exit 0
fi

INSTALL_ROOT=${JELLYBY_INSTALL_ROOT:-/opt/jellyby-app}
DEST="$INSTALL_ROOT/$VERSION"
if [[ "$DEST" != "$INSTALL_ROOT"/* ]]; then
  echo "Unsafe installation path" >&2
  exit 2
fi
if [[ $EUID -ne 0 && -z "${JELLYBY_INSTALL_ROOT:-}" ]]; then
  echo "Please run as root, or set JELLYBY_INSTALL_ROOT for a non-system test install" >&2
  exit 1
fi
if [[ -e "$DEST" || -L "$DEST" ]]; then
  echo "Version already installed; refusing to overwrite: $DEST" >&2
  exit 1
fi
install -d "$INSTALL_ROOT"
install -d -m 755 "$DEST"
# Paths were checked above; no archive content is executed during extraction.
tar -xzf "$ARCHIVE" -C "$DEST" --no-same-owner --no-same-permissions
# A release stamp is consumed only by an explicitly requested setup run.
printf '%s\n' "$VERSION" > "$DEST/.jellyby-app-version"
printf '%s\n' "$VERSION" > "$INSTALL_ROOT/current-version"

echo "App source installed to $DEST"
echo "Existing /etc/jellyby configuration was not read or changed."
if [[ "$RUN_SETUP" == "1" ]]; then
  echo "==> Running the existing system provisioning script (explicit --setup)"
  JELLYBY_VERSION="${JELLYBY_VERSION:-$VERSION}" "$DEST/setup.sh"
else
  cat <<EOF
No system packages, services, kernel settings or jellyby-mpv were installed.
Review $DEST/setup.sh, then explicitly run:
  sudo JELLYBY_VERSION=$VERSION $DEST/setup.sh
For ZERO 3 hardware decoding, install the separate pinned package:
  sudo $DEST/scripts/install-mpv-rockchip.sh
EOF
fi
