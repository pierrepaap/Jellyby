#!/bin/bash
# Download the jellyby-mpv package pinned in mpv-package.conf into <dir>, check
# its SHA-256 and print the path. Used by setup.sh (also in the image build) and
# install-mpv-rockchip.sh.
set -euo pipefail
DIR="${1:?usage: fetch-mpv-rockchip.sh <dir>}"
# shellcheck source=/dev/null
. "$(dirname "${BASH_SOURCE[0]}")/../mpv-package.conf"
DEB="$DIR/$(basename "${MPV_DEB_URL//%2B/+}")"
curl -fsSL --retry 3 -o "$DEB" "$MPV_DEB_URL"
echo "$MPV_DEB_SHA256  $DEB" | sha256sum -c --quiet - >&2
chmod 644 "$DEB"
echo "$DEB"
