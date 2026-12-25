#!/bin/bash
# Jellyby Wayland kiosk session: the single app the cage compositor runs
# (jellyby-wayland.service: cage -s -- /opt/jellyby/wayland-session.sh).
#
# cage already owns KMS and forces the one surface fullscreen (and draws no
# cursor on a pointer-less TV), so this wrapper only has to make sure the
# launcher web server is up and then exec the kiosk browser as a normal
# Wayland client. cage runs this script as its child and exports
# WAYLAND_DISPLAY (=wayland-0) + XDG_RUNTIME_DIR into our environment.
set -euo pipefail

echo "[wayland-session] compositor up (WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-unset}, XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-unset}); waiting for the launcher on 127.0.0.1:8901 ..."
ready=0
for _ in $(seq 1 30); do
  # bash /dev/tcp probe (no curl dependency); the old kiosk.sh waited on X
  # here — under Wayland the equivalent readiness signal is the launcher API.
  if (exec 3<>/dev/tcp/127.0.0.1/8901) 2>/dev/null; then
    ready=1
    break
  fi
  sleep 1
done
if [ "$ready" -ne 1 ]; then
  echo "[wayland-session] WARN launcher not reachable after 30s; starting the kiosk anyway (Chromium retries the page)" >&2
fi

echo "[wayland-session] exec /opt/jellyby/kiosk.sh"
exec /opt/jellyby/kiosk.sh
