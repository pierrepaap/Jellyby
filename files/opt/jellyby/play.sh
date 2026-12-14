#!/bin/bash
# play.sh <app-name> [--url-file <file>] [--start <seconds>]
#
# Resolve the stream for a Jellyfin/Emby app and play it with mpv in fullscreen
# on DISPLAY :0, returning to the launcher when mpv exits (remote exit key =
# Ctrl+W -> 'quit' in input.conf). The binary is board-aware: the system mpv
# everywhere (Pi 4 rpivid V4L2 hwdec), except on the ZERO 3 where the
# self-contained HW-decode build /usr/bin/jellyby-mpv (rkmpp) is used when
# installed — see the MPV_BIN selection below.
#
# --url-file: play the (already resolved) URL contained in <file> instead of
#   resolving here. The URL carries the api_key in its query string, so it is
#   passed to mpv via --playlist=<file> — never on the command line, where
#   other users could see it in /proc/<pid>/cmdline. The file is deleted.
# --start: resume position in seconds for mpv --start=.
#
# Exit codes: 0 = mpv launched, 3 = resolution failed (caller falls back to
# the browser URL), 2 = usage/config error.
#
# Credentials/item come from /etc/jellyby/players.json (media:media 0600),
# keyed by app name; the app entry in /etc/jellyby/apps.json carries
# {type: "mpv", server: "jellyfin"|"emby", url: ...}.
set -euo pipefail

APPS_JSON="${JELLYBY_CONFIG:-/etc/jellyby/apps.json}"
PLAYERS_JSON="${JELLYBY_PLAYERS:-/etc/jellyby/players.json}"
MPV_CONFIG_DIR="${JELLYBY_MPV_CONFIG:-/opt/jellyby/mpv}"
RESOLVE="${JELLYBY_RESOLVE:-/opt/jellyby/resolve_stream.py}"
BOARD_FILE="${JELLYBY_BOARD_FILE:-/etc/jellyby/board}"

# All diagnostics carry a [play] tag. They go to stderr (captured by the
# caller — server.py relays the last line in API fallback reasons — and shown
# on manual runs) AND to the journal via `systemd-cat -t jellyby-play`, so they
# are greppable with `journalctl -t jellyby-play` no matter how this script
# was spawned. (error-handling batch 1, 2026-12-12)
plog() {
  echo "[play] $*" >&2
  if command -v systemd-cat >/dev/null 2>&1; then
    printf '[play] %s\n' "$*" | systemd-cat -t jellyby-play 2>/dev/null || true
  fi
}

# server.py treats ANY nonzero exit of this script as a browser-fallback
# decision; emit one greppable journal line per fallback with app + rc + reason
# (reason = the captured resolve stderr tail when set, else see [play] lines
# above). 2026-12-12 batch 3 (audit MED: fallback was invisible in the journal).
# shellcheck disable=SC2154  # rc IS assigned: first statement of the EXIT trap string is rc=$?
trap 'rc=$?; if [ "$rc" -ne 0 ]; then plog "fallback app=${APP:-unknown} rc=$rc reason=$( [ -n "${_rerr:-}" ] && printf %s "$_rerr" || echo "nonzero exit (see [play] lines above)" )"; fi' EXIT

# Board-aware mpv selection. On the Radxa ZERO 3 (board == zero3) the stock
# Debian mpv has no Rockchip MPP decoder, so playback falls back to software.
# If the self-contained HW-decode build (package jellyby-mpv, installed under
# /opt/jellyby-mpv with /usr/bin/jellyby-mpv on PATH) is present, use it; the
# board-zero3.conf hwdec=rkmpp,... profile then binds to the real decoder.
# Every other board (Pi 4 rpivid) stays on the system mpv — unchanged.
MPV_BIN="${JELLYBY_MPV_BIN:-mpv}"
if [ -z "${JELLYBY_MPV_BIN:-}" ]; then
  _board="$(cat "$BOARD_FILE" 2>/dev/null || true)"
  if [ "$_board" = "zero3" ] && command -v jellyby-mpv >/dev/null 2>&1; then
    MPV_BIN=jellyby-mpv
  fi
fi

APP="${1:?usage: play.sh <app-name> [--url-file <file>] [--start <seconds>]}"
shift || true
URL_FILE=""
START=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --url-file) URL_FILE="${2:?--url-file needs a value}"; shift 2 ;;
    --start)    START="${2:?--start needs a value}"; shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

# prints: server base-url username password item   (item last: it may be empty)
read -r SERVER BASE USER PASS ITEM < <(python3 - "$APPS_JSON" "$PLAYERS_JSON" "$APP" <<'PY'
import json, sys
apps = json.load(open(sys.argv[1]))["apps"]
app = next((a for a in apps if a.get("name") == sys.argv[3]), None)
if app is None:
    sys.exit(2)
players = {}
try:
    players = json.load(open(sys.argv[2]))["players"]
except Exception:
    pass
cred = players.get(app["name"], {})
print(app.get("server", "url"), app.get("url", ""),
      cred.get("username", ""), cred.get("password", ""),
      app.get("item") or cred.get("item", ""))
PY
) || exit 2

if [ -n "$URL_FILE" ]; then
  [ -r "$URL_FILE" ] || { echo "url file not readable: $URL_FILE" >&2; exit 2; }
else
  if [ "$SERVER" != "jellyfin" ] && [ "$SERVER" != "emby" ]; then
    echo "app '$APP' is not a jellyfin/emby mpv app" >&2
    exit 2
  fi
  URL_FILE="$(mktemp /tmp/jellyby-url.XXXXXX)" || exit 2
  chmod 600 "$URL_FILE"
  # Capture resolve stderr instead of discarding it: it carries the WHY of a
  # resolution failure (auth vs network vs item). Its tail is included in the
  # exit-3 reason, which server.py relays to the UI fallback overlay.
  RESOLVE_ERR="$(mktemp /tmp/jellyby-resolve-err.XXXXXX)" || exit 2
  if ! python3 "$RESOLVE" "$SERVER" "$BASE" "$USER" "$PASS" "$ITEM" > "$URL_FILE" 2>"$RESOLVE_ERR"; then
    _rerr="$(tail -c 300 "$RESOLVE_ERR" 2>/dev/null | tr '\n' ' ' || true)"
    rm -f "$URL_FILE" "$RESOLVE_ERR"
    plog "ERROR resolve failed app=$APP base=$BASE reason=${_rerr:-<no stderr captured>}"
    echo "could not resolve a stream from $BASE — browser fallback [resolve: ${_rerr:-no stderr}]" >&2
    exit 3
  fi
  rm -f "$RESOLVE_ERR"
fi

export DISPLAY="${DISPLAY:-:0}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp}"

# --- zero3 direct-DRM zero-copy path (rkmpp2 promotion, 2026-12-11) -----------
# On the Radxa ZERO 3 the kiosk runs on shared X11 (vo=gpu gpu-context=x11egl),
# where zero-copy rkmpp cannot get a DRM fd and falls back to software. The
# proven zero-copy invocation needs a bare DRM-KMS display, so for direct-DRM
# playback we stop the kiosk (Xorg) first, run mpv on the raw DRM device, and
# the detached restore trap brings the kiosk back when mpv exits. Server-side
# transcode (browser fallback) remains the documented fallback for anything
# that still fails. Winning invocation, proven 8-bit AND 10-bit Main10:
#   --vo=gpu --gpu-context=drm --gpu-hwdec-interop=drmprime --hwdec=rkmpp
# Failure handling (2026-12-12): the branch decision is always logged; if the
# `sudo -n systemctl stop` is denied/fails we ABORT direct-DRM and fall back to
# the normal X11 args instead of launching a DRM mpv that would fight X for DRM
# master (black screen, no log). The restore trap waits on the known child pid
# (works for both `mpv` and `jellyby-mpv`) and logs every restore step rc.
# Fixed, predictable mpv IPC socket path for the direct-DRM input forwarder
# (jellyby-mpv-input.service). On bare DRM-KMS (no X) mpv reads NO /dev/input
# device on its own, so remote keys would be dead; the forwarder reads the
# CEC virtual keyboard and drives mpv over this socket (audio/sub cycling AND
# the HOME/BACK "leave the movie" escape -> mpv quit -> restore trap below).
# XDG_RUNTIME_DIR is /run/jellyby-web (jellyby-web.service RuntimeDirectory);
# the forwarder watches exactly this path. (2026-12-13 drm-input fix)
MPV_IPC_SOCKET="${XDG_RUNTIME_DIR:-/tmp}/mpvsocket"

EXTRA_MPV_ARGS=()
DIRECT_DRM=0
if [ "${_board:-}" = "zero3" ] && [ "${JELLYBY_DIRECT_DRM:-0}" = "1" ]; then
  DIRECT_DRM=1
fi
plog "direct-drm: JELLYBY_DIRECT_DRM=${JELLYBY_DIRECT_DRM:-unset} board=${_board:-unknown} -> using $([ "$DIRECT_DRM" = 1 ] && echo direct-DRM || echo X11) args"

STOPPED=0
if [ "$DIRECT_DRM" = "1" ]; then
  # --input-ipc-server lets jellyby-mpv-input.service forward CEC remote keys
  # (and the HOME/BACK escape) into this bare-DRM mpv, which has no input
  # backend of its own. Stale socket from a prior crashed run is removed first.
  rm -f "$MPV_IPC_SOCKET" 2>/dev/null || true
  EXTRA_MPV_ARGS=(--vo=gpu --gpu-context=drm --gpu-hwdec-interop=drmprime --hwdec=rkmpp --input-ipc-server="$MPV_IPC_SOCKET")
  if command -v sudo >/dev/null 2>&1; then
    # stop kiosk for the duration of playback so mpv can own DRM master.
    stop_rc=0
    _e="$(sudo -n systemctl stop jellyby-kiosk 2>&1)" || stop_rc=$?
    [ "$stop_rc" -eq 0 ] || plog "ERROR sudo stop jellyby-kiosk rc=$stop_rc: $(printf '%s' "$_e" | tail -c 200 | tr '\n' ' ')"
    if [ "$stop_rc" -eq 0 ]; then
      _e="$(sudo -n systemctl stop jellyby-x 2>&1)" || stop_rc=$?
      [ "$stop_rc" -eq 0 ] || plog "ERROR sudo stop jellyby-x rc=$stop_rc: $(printf '%s' "$_e" | tail -c 200 | tr '\n' ' ')"
    fi
    if [ "$stop_rc" -ne 0 ]; then
      plog "ERROR sudo stop failed rc=$stop_rc, aborting direct-DRM, falling back to X11 playback args"
      DIRECT_DRM=0
      EXTRA_MPV_ARGS=()
    else
      STOPPED=1
      plog "stopped jellyby-kiosk + jellyby-x (rc=0), direct-DRM armed"
    fi
  else
    plog "WARN sudo not available, cannot stop kiosk — aborting direct-DRM, falling back to X11 playback args"
    DIRECT_DRM=0
    EXTRA_MPV_ARGS=()
  fi
fi

START_ARG=()
if [ -n "$START" ]; then
  START_ARG=(--start="+${START}")
fi

# Launch mpv detached so this script returns immediately; the launcher UI stays
# underneath and is visible again when mpv exits. The stream URL (with its
# api_key) is handed over via the playlist file, not via argv.
# mpv output is routed to the journal (tag jellyby-mpv) instead of /dev/null,
# so "Failed to acquire DRM master" / hwdec errors are diagnosable; fallback
# is a per-run logfile when systemd-cat is unavailable.
launch_mpv() {
  if command -v systemd-cat >/dev/null 2>&1; then
    nohup "$MPV_BIN" "$@" > >(exec systemd-cat -t jellyby-mpv) 2>&1 &
  else
    local _log
    _log="${XDG_RUNTIME_DIR:-/tmp}/jellyby-play-$(date +%s).log"
    nohup "$MPV_BIN" "$@" >>"$_log" 2>&1 &
  fi
}
launch_mpv --config-dir="$MPV_CONFIG_DIR" --playlist="$URL_FILE" \
  "${START_ARG[@]}" ${EXTRA_MPV_ARGS[@]+"${EXTRA_MPV_ARGS[@]}"}
MPV_PID=$!
plog "mpv launched pid=$MPV_PID app=$APP mode=$([ "$DIRECT_DRM" = 1 ] && echo direct-DRM || echo X11) (output -> journal tag jellyby-mpv)"
echo "mpv launched (pid $MPV_PID) for $APP"
# Detect an immediate crash (exit within ~1s of launch) and log it — exit 0
# ("launched") must not hide a player that died on startup.
mpv_rc=0
sleep 1
if ! kill -0 "$MPV_PID" 2>/dev/null; then
  wait "$MPV_PID" || mpv_rc=$?
  plog "ERROR mpv exited rc=$mpv_rc (see jellyby-mpv journal)"
fi

# Detached kiosk-restore trap (armed only when we actually stopped kiosk+X):
# wait on the known child pid — on zero3 the player binary is jellyby-mpv, so
# `pgrep -x mpv` would miss it; the child pid is exact for both. Then restart
# X + kiosk with per-step rc logging and an is-active verification. Runs
# independently of this shell / the SSH session dying.
if [ "$STOPPED" = "1" ]; then
  RESTORE_LOG="${XDG_RUNTIME_DIR:-/tmp}/jellyby-play-restore.log"
  # shellcheck disable=SC2016  # intentional: the inner single quotes are literal text inside the sh -c payload, not shell syntax
  nohup sh -c '
    MPV_PID='"$MPV_PID"'
    MPV_IPC_SOCKET="'"$MPV_IPC_SOCKET"'"
    jlog() {
      if command -v systemd-cat >/dev/null 2>&1; then
        printf "[play] %s\n" "$*" | systemd-cat -t jellyby-play 2>/dev/null || echo "[play] $*" >&2
      else
        echo "[play] $*" >&2
      fi
    }
    jlog "restore: trap armed, waiting for mpv pid $MPV_PID to exit"
    while kill -0 "$MPV_PID" 2>/dev/null; do sleep 2; done
    jlog "restore: mpv pid $MPV_PID exited, restarting jellyby-x"
    rm -f "$MPV_IPC_SOCKET" 2>/dev/null || true
    sudo -n systemctl start jellyby-x; rc=$?
    jlog "restore: systemctl start jellyby-x rc=$rc"
    sleep 3
    sudo -n systemctl start jellyby-kiosk; rc=$?
    jlog "restore: systemctl start jellyby-kiosk rc=$rc"
    if systemctl is-active --quiet jellyby-kiosk; then
      jlog "restore: jellyby-kiosk is active, launcher restored"
    else
      jlog "restore: WARN jellyby-kiosk NOT active after start"
    fi
  ' >>"$RESTORE_LOG" 2>&1 &
  plog "restore trap armed (pid $!) for mpv pid=$MPV_PID"
fi

# mpv reads the playlist at startup; give it a moment before wiping the key
(sleep 5; rm -f "$URL_FILE") >/dev/null 2>&1 &
exit 0
