#!/bin/bash
# Launch the kiosk browser against the local Jellyby launcher.
# Sandbox stays ENABLED (the launcher loads remote web UIs). On Pi OS Bookworm
# unprivileged user namespaces are on by default (kernel.unprivileged_userns_clone=1);
# if Chromium ever complains, set that sysctl — do NOT re-add --no-sandbox.
set -euo pipefail

BIN="$(command -v chromium || command -v chromium-browser)"
if [ -z "$BIN" ]; then
  echo "[kiosk] ERROR chromium binary not found (tried chromium, chromium-browser)" >&2
  exit 2
fi

# wait for X to be ready instead of relying on Restart=always
echo "[kiosk] waiting for X display :0 ..."
_xready=0
for _ in $(seq 1 30); do
  if [ -e /tmp/.X11-unix/X0 ] && xset -display :0 q >/dev/null 2>&1; then
    _xready=1
    break
  fi
  sleep 1
done
if [ "$_xready" -ne 1 ]; then
  echo "[kiosk] ERROR X did not come up in 30s (/tmp/.X11-unix/X0 missing or xset failed); launching chromium anyway, it will likely fail" >&2
fi

# Minimal window manager: gives keyboard focus to mpv when it opens on top
# of the browser and back to the browser when it exits. Without one, X keeps
# focus on Chromium and the remote cannot control or quit mpv.
if command -v openbox >/dev/null 2>&1 && ! pgrep -u "$(id -u)" -x openbox >/dev/null; then
  openbox >/dev/null 2>&1 &
fi

# Hide the X pointer ALWAYS (remote-only TV kiosk, no mouse attached): without
# this the X cursor sits parked mid-screen during Chromium/YouTube playback.
# unclutter-xfixes with --timeout 0 hides immediately and re-hides on any
# pointer activity; --start-hidden hides it from session start. The pgrep guard
# makes it idempotent: a kiosk restart never stacks multiple instances. It runs
# in the kiosk unit's cgroup, so it dies with the session and is relaunched
# here on the next start (no separate always-on service).
if command -v unclutter >/dev/null 2>&1; then
  if pgrep -u "$(id -u)" -x unclutter >/dev/null 2>&1; then
    echo "[kiosk] cursor-hide: unclutter already running (pid $(pgrep -u "$(id -u)" -x unclutter | tr '\n' ' ')), not stacking" >&2
  else
    unclutter --timeout 0 --start-hidden >/dev/null 2>&1 &
    echo "[kiosk] cursor-hide: unclutter --timeout 0 --start-hidden started (pid $!)" >&2
  fi
elif command -v xdotool >/dev/null 2>&1; then
  # Fallback when unclutter is not installed: park the pointer off-screen.
  xdotool mousemove 9999 9999
  echo "[kiosk] cursor-hide: WARN unclutter not found, fallback xdotool mousemove 9999 9999" >&2
else
  echo "[kiosk] cursor-hide: WARN neither unclutter nor xdotool installed; X pointer will stay visible" >&2
fi

# Low-RAM boards (Radxa ZERO 3, 1-2 GB) share memory with mpv: cap renderers.
EXTRA_FLAGS=()
if [ "$(cat /etc/jellyby/board 2>/dev/null || true)" = "zero3" ]; then
  EXTRA_FLAGS=(--renderer-process-limit=2 --disable-features=BackForwardCache)
fi

# Load bundled unpacked extensions (e.g. the YouTube "no Shorts" filter). Each
# subdirectory of /opt/jellyby/extensions that holds a manifest.json is loaded.
# Keep this optional: a missing/empty dir must never stop the kiosk booting.
EXT_DIR=/opt/jellyby/extensions
if [ -d "$EXT_DIR" ]; then
  exts=""
  for d in "$EXT_DIR"/*/; do
    [ -f "$d/manifest.json" ] || continue
    d="${d%/}"
    exts="${exts:+$exts,}$d"
  done
  if [ -n "$exts" ]; then
    # --disable-extensions-except pins loading to exactly our unpacked set.
    EXTRA_FLAGS+=(--load-extension="$exts" --disable-extensions-except="$exts")
  fi
fi

# YouTube leanback UA.
#
# www.youtube.com/tv is User-Agent gated: with Chromium's desktop UA it returns
# a ~6 KB stub, with a smart-TV / console UA it returns the full d-pad-navigable
# leanback (TVHTML5) app. The earlier attempt to rewrite the UA per-site with an
# MV3 declarativeNetRequest extension FAILED: Chromium 156 rejects a static DNR
# rule that sets the User-Agent request header ("rules.json: Internal error
# while parsing rules"), so the whole extension never loaded. User-Agent is a
# header DNR modifyHeaders cannot set on this build.
#
# Since the ONLY browser tile is YouTube (Jellyfin/Emby are native-mpv tiles)
# and the local Jellyby launcher UI renders fine under this UA, we set the UA
# globally here. If a future browser tile needs the real desktop UA, give it its
# own launch path instead of relying on this flag.
TV_UA="Mozilla/5.0 (PlayStation; PlayStation 4/12.00) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Safari/605.1.15"

exec "$BIN" \
  "${EXTRA_FLAGS[@]}" \
  --user-agent="$TV_UA" \
  --kiosk \
  --password-store=basic \
  --disable-breakpad \
  --no-first-run \
  --no-default-browser-check \
  --disable-session-crashed-bubble \
  --noerrdialogs \
  --disable-infobars \
  --autoplay-policy=no-user-gesture-required \
  --user-data-dir=/home/media/.config/jellyby \
  "http://127.0.0.1:8901/"
