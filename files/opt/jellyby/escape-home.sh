#!/bin/sh
# Jellyby escape hatch: long-press HOME on the CEC remote runs this (as root,
# from cec-kbd) and guarantees a return to the Jellyby launcher from ANY state.
#
#   web-stuck / frozen Chromium (kiosk active): restart jellyby-kiosk, which
#     always boots the tab back to http://127.0.0.1:8901/ regardless of page.
#   mpv playing (X11 path): kill the player; the kiosk underneath (or its
#     restart) shows the launcher again.
#   bare-DRM playback (kiosk/X stopped): cec-kbd keeps running independent of
#     X, so this still fires; killing mpv ends playback and the play.sh
#     restore trap brings jellyby-x/jellyby-kiosk back — the systemctl start
#     below is belt-and-braces for that path.
pkill -x mpv 2>/dev/null
pkill -x jellyby-mpv 2>/dev/null
if systemctl is-active --quiet jellyby-kiosk; then
  systemctl restart jellyby-kiosk
else
  systemctl start jellyby-x jellyby-kiosk 2>/dev/null
fi
