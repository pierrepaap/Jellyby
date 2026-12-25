#!/bin/sh
# Jellyby escape hatch: long-press HOME on the CEC remote runs this (as root,
# from cec-kbd) and guarantees a return to the Jellyby launcher from ANY state.
#
#   web-stuck / frozen Chromium (kiosk running under cage): restart
#     jellyby-wayland — cage execs wayland-session.sh -> kiosk.sh, which always
#     boots the tab back to http://127.0.0.1:8901/ regardless of page.
#   mpv playing: kill the player; the kiosk underneath (still under the
#     compositor) shows the launcher again. No DRM handoff exists any more, so
#     no restore trap is needed — the compositor never goes down.
#
# ERROR-HANDLING (2026-12-12 phase-2 batch 2, audit item #6): every action is
# logged with an [escape-home] prefix to stderr AND to the journal under tag
# jellyby-escape. cec-kbd launches us as `/opt/jellyby/escape-home.sh
# >/dev/null 2>&1 &` — i.e. with our stderr discarded — so without the journal
# lines a failed escape would be a silent black screen with nothing logged.
# The systemctl calls deliberately no longer discard stderr and their
# return codes are captured and logged.

elog() {
  echo "[escape-home] $*" >&2
  if command -v systemd-cat >/dev/null 2>&1; then
    echo "[escape-home] $*" | systemd-cat -t jellyby-escape 2>/dev/null
  elif command -v logger >/dev/null 2>&1; then
    echo "[escape-home] $*" | logger -t jellyby-escape 2>/dev/null
  fi
}

elog "escape triggered (pid $$)"

pkill -x mpv 2>/dev/null
elog "pkill -x mpv rc=$? (1 = no mpv running, normal)"
pkill -x jellyby-mpv 2>/dev/null
elog "pkill -x jellyby-mpv rc=$? (1 = no jellyby-mpv running, normal)"

if systemctl is-active --quiet jellyby-wayland; then
  elog "jellyby-wayland active -> systemctl restart jellyby-wayland"
  systemctl restart jellyby-wayland
  elog "systemctl restart jellyby-wayland rc=$?"
else
  elog "jellyby-wayland NOT active -> systemctl start jellyby-wayland"
  systemctl start jellyby-wayland
  elog "systemctl start jellyby-wayland rc=$?"
fi

# Verify the launcher actually came back: a failed start/restart must be
# visible in the journal instead of leaving a silent black screen.
if systemctl is-active --quiet jellyby-wayland; then
  elog "OK jellyby-wayland is active - launcher restored"
else
  elog "ERROR jellyby-wayland NOT active after escape (see journalctl -u jellyby-wayland)"
fi
