#!/bin/bash
# Launch the kiosk browser against the local Jellyby launcher, as a Wayland
# client of the cage compositor (jellyby-wayland.service -> wayland-session.sh
# -> this script). cage owns KMS and forces this single surface fullscreen
# (and draws no cursor on a pointer-less TV), so there is no X-readiness wait,
# no openbox, no unclutter, no xdotool any more.
#
# Sandbox stays ENABLED (the launcher loads remote web UIs). On Pi OS Bookworm
# unprivileged user namespaces are on by default (kernel.unprivileged_userns_clone=1);
# if Chromium ever complains, set that sysctl — do NOT re-add --no-sandbox.
set -euo pipefail

BIN="$(command -v chromium || command -v chromium-browser)"
if [ -z "$BIN" ]; then
  echo "[kiosk] ERROR chromium binary not found (tried chromium, chromium-browser)" >&2
  exit 2
fi

# Under Wayland the display is already up when this runs (the compositor is our
# parent process): cage exports WAYLAND_DISPLAY (=wayland-0) and XDG_RUNTIME_DIR
# into the environment of the session it spawns, so we inherit both here.
if [ -z "${WAYLAND_DISPLAY:-}" ]; then
  echo "[kiosk] WARN WAYLAND_DISPLAY unset — running outside the compositor?" >&2
else
  echo "[kiosk] Wayland compositor up (WAYLAND_DISPLAY=$WAYLAND_DISPLAY, XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-unset})"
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
# globally here. If a future browser tile needs the real desktop UA, give it
# its own launch path instead of relying on this flag.
TV_UA="Mozilla/5.0 (PlayStation; PlayStation 4/12.00) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Safari/605.1.15"

# --kiosk is kept even under the compositor: it makes Chromium itself request
# fullscreen/undecorated behaviour, which cage then maps to its single
# fullscreen surface. --ozone-platform=wayland + UseOzonePlatform select the
# native Wayland backend (no XWayland involved).
# Chromium's profile lock is a symlink named <hostname>-<pid>. After an unclean
# stop plus a hostname change it looks like "in use on another computer" and
# Chromium waits on a dialog instead of starting. This script is the only user
# of the profile, so with no Chromium of ours running the lock is stale.
if ! pgrep -u "$(id -u)" -x "chromium|chromium-browse" >/dev/null 2>&1; then
  rm -f /home/media/.config/jellyby/Singleton{Lock,Cookie,Socket}
fi

exec "$BIN" \
  "${EXTRA_FLAGS[@]}" \
  --ozone-platform=wayland \
  --enable-features=UseOzonePlatform \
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
