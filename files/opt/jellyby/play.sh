#!/bin/bash
# play.sh <app-name> [--url-file <file>] [--include-file <file>] [--start <seconds>]
#
# Resolve the stream for a Jellyfin/Emby app and play it with mpv fullscreen on
# the Wayland kiosk compositor (cage, jellyby-wayland.service), returning to
# the launcher when mpv exits (remote exit key = Ctrl+W -> 'quit' in
# input.conf). mpv is an ordinary Wayland client: the compositor passes dmabuf
# planes, so on the zero3 hwdec=rkmpp is TRUE zero-copy and the CEC keyboard
# reaches mpv through libinput — no bare-DRM mode, no IPC forwarder, no sudo.
# The binary is board-aware: the system mpv everywhere (Pi 4 rpivid V4L2
# hwdec), except on the ZERO 3 where the self-contained HW-decode build
# /usr/bin/jellyby-mpv (rkmpp) is used when installed — see MPV_BIN below.
#
# --url-file: play the (already resolved) URL contained in <file> instead of
#   resolving here. The URL carries the api_key in its query string, so it is
#   passed to mpv via --playlist=<file> — never on the command line, where
#   other users could see it in /proc/<pid>/cmdline. The file is deleted.
# --include-file: extra mpv options (separate subtitles, original file as source
#   of audio/subtitle tracks), written 0600 by server.py. Deleted after start.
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
INCLUDE_FILE=""
START=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --url-file) URL_FILE="${2:?--url-file needs a value}"; shift 2 ;;
    --include-file) INCLUDE_FILE="${2:?--include-file needs a value}"; shift 2 ;;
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

# mpv runs as a Wayland client of the cage compositor: point it at the
# compositor's socket directory (jellyby-wayland.service RuntimeDirectory,
# 0700 media:media — we run as media, so we can connect). jellyby-web's own
# XDG_RUNTIME_DIR (/run/jellyby-web) does NOT hold the wayland socket. This
# script is NOT a child of cage (it runs under jellyby-web.service), so it
# cannot inherit WAYLAND_DISPLAY from the compositor and must set it: cage
# names its socket wayland-0 (wl_display_add_socket_auto in a runtime dir with
# no other compositor socket — see jellyby-wayland.service), so wayland-0 is
# the deterministic value.
export XDG_RUNTIME_DIR="${JELLYBY_WL_XDG_RUNTIME_DIR:-/run/jellyby-wayland}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"

INCLUDE_ARG=()
if [ -n "$INCLUDE_FILE" ] && [ -r "$INCLUDE_FILE" ]; then
  INCLUDE_ARG=(--include="$INCLUDE_FILE")
fi

START_ARG=()
if [ -n "$START" ]; then
  START_ARG=(--start="+${START}")
fi

# Launch mpv detached so this script returns immediately; the launcher UI stays
# underneath (same compositor surface) and is visible again when mpv exits.
# The stream URL (with its api_key) is handed over via the playlist file, not
# via argv. mpv output is routed to the journal (tag jellyby-mpv), so hwdec
# errors are diagnosable; fallback is a per-run logfile when systemd-cat is
# unavailable.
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
  ${INCLUDE_ARG[@]+"${INCLUDE_ARG[@]}"} ${START_ARG[@]+"${START_ARG[@]}"}
MPV_PID=$!
plog "mpv launched pid=$MPV_PID app=$APP on the Wayland compositor (WAYLAND_DISPLAY=$WAYLAND_DISPLAY) (output -> journal tag jellyby-mpv)"
echo "mpv launched (pid $MPV_PID) for $APP"
# Detect an immediate crash (exit within ~1s of launch) and log it — exit 0
# ("launched") must not hide a player that died on startup.
mpv_rc=0
sleep 1
if ! kill -0 "$MPV_PID" 2>/dev/null; then
  wait "$MPV_PID" || mpv_rc=$?
  plog "ERROR mpv exited rc=$mpv_rc (see jellyby-mpv journal)"
fi

# mpv reads the playlist at startup; give it a moment before wiping the key
(sleep 5; rm -f "$URL_FILE" ${INCLUDE_FILE:+"$INCLUDE_FILE"}) >/dev/null 2>&1 &
exit 0
