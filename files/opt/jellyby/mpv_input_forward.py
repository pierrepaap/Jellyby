#!/usr/bin/env python3
"""Jellyby mpv input forwarder (direct-DRM path).

WHY THIS EXISTS
---------------
On the Radxa ZERO 3 the zero-copy rkmpp playback path runs mpv as a bare
DRM-KMS master with NO X server (play.sh stops jellyby-x/jellyby-kiosk for the
duration of playback -- see play.sh "direct-DRM" branch). Under the old X11
path the CEC remote worked like this:

    projector remote --(HDMI-CEC)--> cec-kbd --(/dev/uinput)--> X input stack
                                                               --> mpv (X window)

mpv received keys because X read the uinput evdev device and delivered them to
the focused mpv window. With NO X running, mpv on bare DRM has no input source
at all: this mpv build exposes no evdev/libinput/sdl input backend
(`--list-options` has input-ipc-server, input-conf, input-terminal, cursor,
but NOTHING that reads /dev/input/event* directly), and play.sh launches it
detached via systemd-cat so there is no controlling TTY/stdin either. Result:
every remote key is dead -- no audio/subtitle switching, and the HOME "leave
the movie" escape never reaches mpv. (Confirmed on board 2026-12-13.)

WHAT THIS DOES
--------------
This daemon bridges the gap WITHOUT touching cec-kbd (the only input device):

    cec-kbd --(/dev/uinput: "Jellyby CEC keyboard" evdev)--> THIS daemon
            --(mpv JSON IPC on a unix socket)--> mpv

cec-kbd still emits exactly the same evdev keystrokes it always has (the CEC
keymap stays authoritative). This daemon reads that SAME virtual keyboard
device and, while an mpv IPC socket is present (i.e. during direct-DRM
playback), translates the relevant keys into mpv IPC commands. When mpv exits
the socket disappears and we go back to idle-watching; keys are ignored while
there is no playback (the kiosk/X owns the remote then, as before).

The key->action map MIRRORS /opt/jellyby/mpv/input.conf so remote behaviour is
identical to the X11 path:

    UP            -> cycle audio          (+ OSD)
    DOWN          -> cycle sub            (+ OSD)
    ENTER/KPENTER -> cycle sub-visibility (+ OSD)   [OK toggles subs on/off]
    SPACE         -> cycle pause          (play/pause)
    LEFT / RIGHT  -> seek -5 / +5          (fine seek, unchanged)
    SHIFT+LEFT    -> seek -10  (remote REWIND / skip-back transport button)
    SHIFT+RIGHT   -> seek +30  (remote FAST-FORWARD / skip-fwd transport button)
    HOME          -> quit   <-- the ESCAPE HATCH during playback: mpv exits,
                                play.sh's restore trap brings back X+kiosk.
    BACKSPACE     -> quit   (projector BACK/EXIT/RETURN all map to backspace)
    S / ESC / Q   -> quit
    F2/F3/F4      -> cycle audio / sub / sub-visibility   (colour-key fallback)
    1/2/3         -> cycle audio / sub / sub-visibility   (number fallback)
    F1            -> on-screen help

Runs as root (needs to read the root:input evdev node and connect to the
socket inside media's 0700 runtime dir -- root bypasses DAC). Installed as the
jellyby-mpv-input.service systemd unit, Restart=always, independent of X so it
survives the kiosk/X stop exactly like cec-kbd does.

stdlib only (no python3-evdev on the board). All log lines carry a
[mpv-input] tag and go to the journal under systemd unit jellyby-mpv-input.
"""
import glob
import json
import os
import select
import socket
import struct
import sys
import time

# ---------------------------------------------------------------------------
# Config (kept in sync with play.sh and the CEC keymap).
# The direct-DRM mpv is launched with --input-ipc-server=$XDG_RUNTIME_DIR/mpvsocket
# and jellyby-web runs with XDG_RUNTIME_DIR=/run/jellyby-web, so the socket path
# is fixed and predictable:
SOCKET_PATH = os.environ.get("JELLYBY_MPV_SOCKET", "/run/jellyby-web/mpvsocket")
# The virtual keyboard cec-kbd creates via /dev/uinput (UI_DEV_SETUP name).
EVDEV_NAME = os.environ.get("JELLYBY_CEC_EVDEV_NAME", "Jellyby CEC keyboard")

# struct input_event on 64-bit Linux: struct timeval {long tv_sec; long tv_usec;}
# (2x 8-byte long on aarch64) + __u16 type + __u16 code + __s32 value = 24 bytes.
EV_FORMAT = "llHHi"
EV_SIZE = struct.calcsize(EV_FORMAT)  # 24 on aarch64

EV_KEY = 0x01
# input_event.value: 1=press, 0=release, 2=autorepeat. (Named EV_KEY_PRESS to
# avoid colliding with the KEY_DOWN *arrow* evdev code defined below.)
EV_KEY_PRESS = 1

# evdev key codes (verified against the board's linux/input-event-codes.h).
KEY_LEFTSHIFT = 42
KEY_RIGHTSHIFT = 54
SHIFT_KEYS = (KEY_LEFTSHIFT, KEY_RIGHTSHIFT)
KEY_ESC = 1
KEY_1 = 2
KEY_2 = 3
KEY_3 = 4
KEY_BACKSPACE = 14
KEY_Q = 16
KEY_W = 17
KEY_ENTER = 28
KEY_S = 31
KEY_SPACE = 57
KEY_F1 = 59
KEY_F2 = 60
KEY_F3 = 61
KEY_F4 = 62
KEY_KPENTER = 96
KEY_HOME = 102
KEY_UP = 103
KEY_LEFT = 105
KEY_RIGHT = 106
KEY_DOWN = 108

# cec-kbd emits the remote's transport buttons as modifier+arrow pairs
# (tap_spec: KEY_LEFTSHIFT press, then the arrow press, then releases), so
# REWIND (0x48) / skip-back (0x4c) arrive as SHIFT+LEFT and FAST-FORWARD (0x49)
# / skip-fwd (0x4b) as SHIFT+RIGHT. With the shift held we do a real jump
# instead of the fine +/-5s seek; plain arrows keep the fine seek.
SEEK_SHIFT_LEFT = -10   # rewind / skip-back
SEEK_SHIFT_RIGHT = 30   # fast-forward / skip-fwd
SHIFT_SEEK = {KEY_LEFT: SEEK_SHIFT_LEFT, KEY_RIGHT: SEEK_SHIFT_RIGHT}

# key -> list of mpv IPC command arrays (mirrors input.conf). Each entry is a
# list of "command" argument arrays sent in order. OSD feedback uses show-text,
# exactly like the X11 input.conf bindings so the projector shows the change.
#
# NOTE: a HOME/BACK/stop/quit press == "leave the movie". That is the escape
# hatch on the direct-DRM path: `quit` makes mpv exit, which trips play.sh's
# detached restore trap (start jellyby-x then jellyby-kiosk) -> launcher back.
KEYMAP = {
    # NOTE: JSON-IPC array-form commands do NOT expand ${...} properties
    # (only input.conf's flat-text parser does), so every show-text that
    # contains a ${...} token is prefixed with "expand-properties" as the
    # FIRST array element -- otherwise the OSD shows the literal "${audio}".
    KEY_UP:       [["cycle", "audio"], ["expand-properties", "show-text", "Audio: ${audio} / ${aid}", 2500]],
    KEY_DOWN:     [["cycle", "sub"],   ["expand-properties", "show-text", "Subtitles: ${sub} / ${sid}", 2500]],
    KEY_ENTER:    [["cycle", "sub-visibility"], ["expand-properties", "show-text", "Subtitles ${sub-visibility}", 2000]],
    KEY_KPENTER:  [["cycle", "sub-visibility"], ["expand-properties", "show-text", "Subtitles ${sub-visibility}", 2000]],
    KEY_SPACE:    [["cycle", "pause"]],
    KEY_LEFT:     [["seek", -5]],
    KEY_RIGHT:    [["seek", 5]],
    KEY_HOME:     [["quit"]],
    KEY_BACKSPACE:[["quit"]],
    KEY_S:        [["quit"]],
    KEY_ESC:      [["quit"]],
    KEY_Q:        [["quit"]],
    # colour-key fallback (remotes that have red/green/yellow)
    KEY_F2:       [["cycle", "audio"], ["expand-properties", "show-text", "Audio: ${audio} / ${aid}", 2500]],
    KEY_F3:       [["cycle", "sub"],   ["expand-properties", "show-text", "Subtitles: ${sub} / ${sid}", 2500]],
    KEY_F4:       [["cycle", "sub-visibility"], ["expand-properties", "show-text", "Subtitles ${sub-visibility}", 2000]],
    KEY_F1:       [["show-text", "UP=audio  DOWN=subtitle  OK=subs on/off  BACK/HOME=exit", 4000]],
    # number-key fallback
    KEY_1:        [["cycle", "audio"], ["expand-properties", "show-text", "Audio: ${audio} / ${aid}", 2500]],
    KEY_2:        [["cycle", "sub"],   ["expand-properties", "show-text", "Subtitles: ${sub} / ${sid}", 2500]],
    KEY_3:        [["cycle", "sub-visibility"], ["expand-properties", "show-text", "Subtitles ${sub-visibility}", 2000]],
}


def log(msg):
    sys.stderr.write("[mpv-input] %s\n" % msg)
    sys.stderr.flush()


def find_evdev_node(name):
    """Return /dev/input/eventN whose device name matches `name`, else None."""
    for ev in sorted(glob.glob("/dev/input/event*")):
        base = os.path.basename(ev)
        try:
            with open("/sys/class/input/%s/device/name" % base) as f:
                if f.read().strip() == name:
                    return ev
        except OSError:
            continue
    return None


def send_ipc(sock, command):
    """Send one mpv IPC command array; best-effort, never raise upward."""
    try:
        sock.sendall((json.dumps({"command": command}) + "\n").encode())
        return True
    except OSError as e:
        log("IPC send failed (%s): %s" % (command, e))
        return False


def playback_session(sock_path, evdev_path):
    """One playback session: connect to mpv IPC + read evdev until either ends.

    Returns when the IPC socket is gone (mpv exited) or the evdev device
    disappears (cec-kbd restarted); the outer loop then idles again.
    """
    try:
        ipc = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        ipc.settimeout(5)
        ipc.connect(sock_path)
        ipc.settimeout(None)
    except OSError as e:
        # Connection refused usually means a stale socket from an mpv that just
        # exited (the play.sh restore trap removes it a moment later). Back off
        # so we don't busy-spin / spam the journal while it lingers.
        log("could not connect to mpv IPC %s: %s" % (sock_path, e))
        time.sleep(1.0)
        return
    try:
        evfd = os.open(evdev_path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as e:
        log("could not open evdev %s: %s" % (evdev_path, e))
        ipc.close()
        return

    log("playback session: forwarding %s -> mpv IPC %s" % (evdev_path, sock_path))
    buf = b""
    shift_held = False
    try:
        while True:
            # Poll both the evdev fd (new key events) and the IPC socket (so we
            # notice mpv closing the connection on quit/exit promptly).
            r, _, _ = select.select([evfd, ipc.fileno()], [], [], 1.0)
            if ipc.fileno() in r:
                try:
                    data = ipc.recv(4096)
                except OSError:
                    data = b""
                if not data:
                    log("mpv IPC closed (playback ended)")
                    break
                # we don't need the async replies; drain and ignore
            if evfd in r:
                try:
                    chunk = os.read(evfd, EV_SIZE * 64)
                except OSError as e:
                    # 19 = ENODEV: device vanished (cec-kbd restart) -> end session
                    log("evdev read error: %s" % e)
                    break
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= EV_SIZE:
                    _, _, etype, ecode, evalue = struct.unpack(EV_FORMAT, buf[:EV_SIZE])
                    buf = buf[EV_SIZE:]
                    if etype != EV_KEY:
                        continue
                    if ecode in SHIFT_KEYS:
                        # track the modifier across press/release (ignore autorepeat)
                        if evalue == EV_KEY_PRESS:
                            shift_held = True
                        elif evalue == 0:
                            shift_held = False
                        continue
                    if evalue != EV_KEY_PRESS:
                        continue  # only act on key-press (ignore release/autorepeat)
                    if ecode in SHIFT_SEEK and shift_held:
                        seek = SHIFT_SEEK[ecode]
                        shift_held = False  # consume: one jump per shift+arrow pair
                        log("key code %d + shift -> seek %+d" % (ecode, seek))
                        send_ipc(ipc, ["seek", seek])
                        continue
                    if ecode not in SHIFT_SEEK:
                        shift_held = False  # defensive: a stray shift can't wedge
                    cmds = KEYMAP.get(ecode)
                    if not cmds:
                        continue
                    log("key code %d -> %s" % (ecode, [c[0] for c in cmds]))
                    for c in cmds:
                        if not send_ipc(ipc, c):
                            break
            # If the socket file disappeared out from under us, stop.
            if not os.path.exists(sock_path):
                log("mpv socket gone (playback ended)")
                break
    finally:
        try:
            os.close(evfd)
        except OSError:
            pass
        try:
            ipc.close()
        except OSError:
            pass
    log("playback session ended")


def main():
    log("started; watching for mpv IPC socket at %s (evdev '%s')" % (SOCKET_PATH, EVDEV_NAME))
    while True:
        # idle until an mpv IPC socket appears (direct-DRM playback starting)
        if not os.path.exists(SOCKET_PATH):
            time.sleep(0.5)
            continue
        evdev_path = find_evdev_node(EVDEV_NAME)
        if evdev_path is None:
            # cec-kbd not up yet / device not created; wait and retry.
            log("mpv socket present but evdev '%s' not found yet; retrying" % EVDEV_NAME)
            time.sleep(0.5)
            continue
        playback_session(SOCKET_PATH, evdev_path)
        # brief settle so we don't busy-spin if the socket lingers a moment
        time.sleep(0.3)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
