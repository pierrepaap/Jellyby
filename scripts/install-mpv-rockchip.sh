#!/bin/bash
# Install (or update) the self-contained MPP-hardware-decode mpv on a running
# Radxa ZERO 3E/3W, WITHOUT reimaging. Idempotent and safe to re-run.
#
# This installs the `jellyby-mpv` package built by the build-mpv-rockchip CI
# workflow. It does NOT touch the system mpv or system libav*: jellyby-mpv lives
# entirely under /opt/jellyby-mpv and exposes /usr/bin/jellyby-mpv. Jellyby's
# play.sh prefers that binary on the zero3 board (see files/opt/jellyby/play.sh).
#
# Usage (on the board):
#   sudo scripts/install-mpv-rockchip.sh /path/to/jellyby-mpv_*.deb
#   sudo scripts/install-mpv-rockchip.sh            # version pinned in mpv-package.conf
#
# Rollback:  sudo apt-mark unhold jellyby-mpv && sudo apt remove jellyby-mpv
#            (the system mpv is untouched and keeps working either way)
set -euo pipefail

PKG="jellyby-mpv"

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root: sudo $0 [deb-path]" >&2
  exit 1
fi

DEB="${1:-}"
TMP=""
cleanup() { [[ -n "$TMP" ]] && rm -rf "$TMP"; }
trap cleanup EXIT

if [[ -z "$DEB" ]]; then
  echo "==> No .deb given; downloading the version pinned in mpv-package.conf"
  TMP="$(mktemp -d /tmp/jellyby-mpv.XXXXXX)"
  chmod 755 "$TMP"
  DEB="$(bash "$(dirname "$0")/fetch-mpv-rockchip.sh" "$TMP")"
fi

[[ -r "$DEB" ]] || { echo "deb not readable: $DEB" >&2; exit 1; }
echo "==> Installing $DEB"
apt-mark unhold "$PKG" >/dev/null 2>&1 || true   # apt refuses to change a held package
# apt resolves the stock-lib Depends (libdrm2, libgbm1, libplacebo, ...)
apt-get install -y "./$DEB" 2>/dev/null || apt-get install -y "$DEB"

echo "==> Holding $PKG (so an apt upgrade can't replace the HW-decode build)"
apt-mark hold "$PKG"

echo "==> Verifying rkmpp is present"
if grep -qi rkmpp < <(/usr/bin/jellyby-mpv --hwdec=help 2>/dev/null); then
  echo "PASS: jellyby-mpv lists rkmpp"
else
  echo "WARN: rkmpp not listed by jellyby-mpv --hwdec=help" >&2
  echo "      (check /dev/mpp_service exists and the board is actually a zero3)" >&2
fi

echo
echo "Installed: $(dpkg-query -W -f='${Version}' "$PKG" 2>/dev/null || echo '?')"
echo "Jellyby's play.sh will use /usr/bin/jellyby-mpv automatically on zero3."
echo "Confirm real hardware decode on a sample file:"
echo "    jellyby-mpv --hwdec=rkmpp --msg-level=vd=v <file>   # 'Using hardware decoding (rkmpp)'"
echo "Rollback:  sudo apt-mark unhold $PKG && sudo apt remove $PKG   # system mpv unaffected"
