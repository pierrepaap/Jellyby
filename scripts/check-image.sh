#!/bin/bash
# Hard image checks without booting: mount the built image and verify the
# appliance is fully installed. Any FAIL here means the image is broken and
# must not be published. Complements scripts/test-image-qemu.sh, which boots
# the image (best-effort under QEMU; no emulated Pi networking on raspi4b).
#
# Run on a Linux host with root:
#   sudo bash scripts/check-image.sh <image.img> [pi4|zero3]    (default: pi4)
#
# pi4:   Raspberry Pi OS layout — p1 = FAT boot (config.txt), p2 = rootfs.
# zero3: Armbian layout — single ext4 rootfs on p1 with /boot inside it.
set -euo pipefail

IMG="${1:?usage: check-image.sh <image> [pi4|zero3]}"
BOARD="${2:-pi4}"
[ -f "$IMG" ] || { echo "image not found: $IMG"; exit 1; }
case "$BOARD" in pi4|zero3) ;; *) echo "unknown board: $BOARD"; exit 1 ;; esac

LOOP=$(sudo losetup -fP --show "$IMG")
# The partition nodes (${LOOP}p1, p2) appear asynchronously: wait for them,
# or the mount below races and fails with "special device does not exist".
sudo partprobe "$LOOP" 2>/dev/null || true
sudo udevadm settle 2>/dev/null || true
for _ in $(seq 1 20); do
  [ -b "${LOOP}p1" ] && break
  sleep 0.5
done
MNT=$(mktemp -d /tmp/jellyby-check.XXXXXX)
cleanup() {
  sudo umount "$MNT/boot/firmware" 2>/dev/null || true
  sudo umount "$MNT" 2>/dev/null || true
  sudo losetup -d "$LOOP" 2>/dev/null || true
  rmdir "$MNT" 2>/dev/null || true
}
trap cleanup EXIT

# mount_part <partition number> <dir>: via the loop partition node, or, if the
# kernel did not create one (e.g. it rejected the partition table), via the
# partition's byte offset read from the table with sfdisk.
mount_part() {
  local n="$1" dir="$2"
  if [ -b "${LOOP}p${n}" ]; then
    sudo mount "${LOOP}p${n}" "$dir"
    return
  fi
  echo "note: ${LOOP}p${n} missing (kernel rejected the partition table?) — mounting by offset"
  sudo sfdisk -l "$IMG" || true
  if sudo sfdisk -d "$IMG" 2>/dev/null | grep -q 'type=ee'; then
    echo "FAIL: $IMG has a GPT whose backup header is beyond the end of the file"
    echo "      (truncated after shrinking?) — fix with: sgdisk -e $IMG"
    exit 1
  fi
  local start
  start=$(sudo sfdisk -d "$IMG" | awk -v n="$n" '$1 ~ ("[^0-9]" n "$") { for (i = 1; i <= NF; i++) if ($i == "start=") { v = $(i+1); sub(",", "", v); print v } }')
  [ -n "$start" ] || { echo "FAIL: partition $n not found in $IMG"; exit 1; }
  sudo mount -o "loop,offset=$((start * 512))" "$IMG" "$dir"
}

if [ "$BOARD" = "pi4" ]; then
  mount_part 2 "$MNT"
  sudo mkdir -p "$MNT/boot/firmware"
  mount_part 1 "$MNT/boot/firmware"
else
  mount_part 1 "$MNT"
fi

fail=0
check() { # check <description> <command...>
  local desc="$1"; shift
  if "$@" >/dev/null 2>&1; then
    echo "PASS: $desc"
  else
    echo "FAIL: $desc"
    fail=1
  fi
}

check "root filesystem present"           sudo test -d "$MNT/etc/systemd/system"
check "board marker is $BOARD"            test "$(sudo cat "$MNT/etc/jellyby/board" 2>/dev/null)" = "$BOARD"
check "mpv board profile installed"       sudo cmp -s "$MNT/opt/jellyby/mpv/board.conf" "$MNT/opt/jellyby/mpv/board-$BOARD.conf"

if [ "$BOARD" = "pi4" ]; then
  CFG="$MNT/boot/firmware/config.txt"
  check "boot config present"               sudo test -f "$CFG"
  check "boot config has vc4-kms-v3d"       sudo grep -q 'dtoverlay=vc4-kms-v3d' "$CFG"
  check "boot config has gpu_mem=256"       sudo grep -q 'gpu_mem=256' "$CFG"
  check "boot config has max_framebuffers=2" sudo grep -q 'max_framebuffers=2' "$CFG"
  check "boot config has disable_splash=1"  sudo grep -q 'disable_splash=1' "$CFG"
  check "kernel cmdline has root="           sudo grep -q 'root=' "$MNT/boot/firmware/cmdline.txt"
  check "kernel cmdline forces HDMI-A-1 on"  sudo grep -qE 'video=HDMI-A-1:[^ ]*e' "$MNT/boot/firmware/cmdline.txt"
  check "HDMI audio default (asound.conf)"  sudo grep -q 'vc4hdmi0' "$MNT/etc/asound.conf"
  check "SSH enabled at first boot"         sudo test -f "$MNT/boot/firmware/ssh"
  check "default user configured"           sudo test -f "$MNT/boot/firmware/userconf.txt"
else
  check "armbianEnv.txt present"            sudo test -f "$MNT/boot/armbianEnv.txt"
  check "kernel image present in /boot"     sudo sh -c "ls '$MNT'/boot/vmlinuz-* >/dev/null 2>&1 || ls '$MNT'/boot/Image >/dev/null 2>&1"
  check "Rockchip udev rule installed"      sudo test -f "$MNT/etc/udev/rules.d/99-jellyby-rockchip.rules"
  check "hardware-decoding mpv installed"   sudo test -x "$MNT/opt/jellyby-mpv/bin/mpv"
  check "jellyby-mpv on PATH"               sudo test -x "$MNT/usr/bin/jellyby-mpv"
  check "Armbian first-login wizard disabled" sudo test ! -e "$MNT/root/.not_logged_in_yet"
  check "default user pi exists"            sudo grep -q '^pi:' "$MNT/etc/passwd"
  check "pi user is in sudo group"          sudo grep -Eq "^sudo:[^:]*:[^:]*:([^,]*,)?pi(,.*)?$" "$MNT/etc/group"
fi

for f in \
  /usr/bin/cage \
  /usr/sbin/seatd \
  /usr/local/bin/cec-kbd \
  /usr/local/bin/readsb \
  /usr/local/bin/readsb-wrapper \
  /usr/bin/mpv \
  /usr/local/share/jellyby/readsb-rtlsdr \
  /etc/modprobe.d/jellyby-rtlsdr.conf \
  /opt/jellyby/server.py \
  /opt/jellyby/kiosk.sh \
  /opt/jellyby/wayland-session.sh \
  /opt/jellyby/play.sh \
  /opt/jellyby/resolve_stream.py \
  /opt/jellyby/netapply.sh \
  /opt/jellyby/mpv/mpv.conf \
  /opt/jellyby/mpv/board.conf \
  /etc/jellyby/board \
  /opt/jellyby/mpv/input.conf \
  /opt/jellyby/www/index.html \
  /opt/jellyby/www/app.js \
  /etc/jellyby/apps.json \
  /etc/jellyby/cec-keymap.conf \
  /etc/jellyby/players.json \
  /etc/sudoers.d/jellyby \
  /etc/default/readsb; do
  check "installed: $f" sudo test -e "$MNT$f"
done

# Wayland stack asserts: the compositor + wrapper must be present/executable,
# and the X11 stack must be GONE entirely (this branch is breaking — no Xorg,
# no xorg.conf, no jellyby-x unit, no DRM sudoers, no mpv input forwarder).
check "wayland-session.sh is executable" sudo test -x "$MNT/opt/jellyby/wayland-session.sh"
check "NO Xorg binary"                  sudo test ! -e "$MNT/usr/bin/Xorg"
# (Armbian ships its own xorg.conf.d/01-armbian-defaults.conf: harmless)
check "NO Jellyby xorg config"           sudo test ! -e "$MNT/etc/X11/xorg.conf.d/99-jellyby.conf"
check "NO jellyby-x unit"                sudo test ! -e "$MNT/etc/systemd/system/jellyby-x.service"
check "NO jellyby-kiosk unit"            sudo test ! -e "$MNT/etc/systemd/system/jellyby-kiosk.service"
check "NO jellyby-mpv-input unit"        sudo test ! -e "$MNT/etc/systemd/system/jellyby-mpv-input.service"
check "NO mpv_input_forward.py"          sudo test ! -e "$MNT/opt/jellyby/mpv_input_forward.py"
check "NO sudoers jellyby-drm"           sudo test ! -e "$MNT/etc/sudoers.d/jellyby-drm"

for s in jellyby-web jellyby-wayland cec-kbd readsb; do
  check "service enabled: $s" sudo test -L "$MNT/etc/systemd/system/multi-user.target.wants/$s.service"
done
check "service enabled: seatd" sudo test -L "$MNT/etc/systemd/system/multi-user.target.wants/seatd.service"
check "ssh service enabled" sudo test -L "$MNT/etc/systemd/system/multi-user.target.wants/ssh.service"

check "media user in video group" sudo grep -Eq "^video:[^:]*:[^:]*:([^,]*,)?media(,.*)?$" "$MNT/etc/group"
check "media user in audio group" sudo grep -Eq "^audio:[^:]*:[^:]*:([^,]*,)?media(,.*)?$" "$MNT/etc/group"
check "media user in seat group (seatd ACL)" sudo grep -Eq "^seat:[^:]*:[^:]*:([^,]*,)?media(,.*)?$" "$MNT/etc/group"
# stat -c %U/%G would resolve names against the HOST passwd, not the image's,
# so compare numeric uid/gid taken from the image's own passwd/group.
MEDIA_UID=$(sudo sed -n 's/^media:[^:]*:\([0-9]*\):.*/\1/p' "$MNT/etc/passwd")
MEDIA_GID=$(sudo sed -n 's/^media:[^:]*:\([0-9]*\):.*/\1/p' "$MNT/etc/group")
check "media user exists" test -n "$MEDIA_UID"
check "media user is not UID 1000 (Pi userconf renames UID 1000)" test "$MEDIA_UID" != "1000"
check "/etc/jellyby owned by media (launcher saves settings)" test "$(sudo stat -c '%u' "$MNT/etc/jellyby")" = "$MEDIA_UID"
check "cec-kbd does not need libcec" sudo sh -c "! grep -q libcec '$MNT/usr/local/bin/cec-kbd'"
check "players.json is media:media 0600" test "$(sudo stat -c '%u %g %a' "$MNT/etc/jellyby/players.json")" = "$MEDIA_UID $MEDIA_GID 600"
check "sudoers syntax valid" sudo visudo -cf "$MNT/etc/sudoers.d/jellyby"
check "apps.json is valid JSON" sudo python3 -m json.tool "$MNT/etc/jellyby/apps.json"
check "players.json is valid JSON" sudo python3 -m json.tool "$MNT/etc/jellyby/players.json"

if [ "$fail" -ne 0 ]; then
  echo "IMAGE CHECKS FAILED: $IMG"
  exit 1
fi
echo "IMAGE CHECKS OK: $IMG"
