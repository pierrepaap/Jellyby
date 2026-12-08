# Install

Jellyby runs on the **Raspberry Pi 4** (supported, tested) and, experimentally,
the **Radxa ZERO 3E/3W**. See the [supported boards table](../README.md#supported-boards)
for the differences. `setup.sh` detects the board by itself and installs the
matching mpv hardware-decode profile.

After installing, continue with [Using the launcher](usage.md#using-the-launcher).

## Option A — Raspberry Pi Imager (ready-to-flash image)

1. In **Raspberry Pi Imager**, open Settings (gear) → **add a custom repository**:
   `https://github.com/pierrepaap/Jellyby/releases/latest/download/jellyby-imager.json`
   (older Imager without that setting: use "Use custom" with
   [`imager/jellyby.json`](../imager/jellyby.json)).
2. Choose **OS → Jellyby (Raspberry Pi 4) → Jellyby Pi 4 (64-bit)**, pick the SD
   card, and set hostname / Wi-Fi / your own user in the customisation dialog
   (recommended).
3. Flash, then boot the Pi with the display on **HDMI0** (the micro-HDMI port
   next to the USB-C power socket — audio goes there by default) and Ethernet
   (or the Wi-Fi set in step 2).

> The image ships with SSH enabled and a default login **pi / jellyby** unless
> you set your own user in Imager. Change it immediately (`passwd` or SSH keys).

## Option B — build on a stock Raspberry Pi OS Lite

1. Flash **Raspberry Pi OS Lite (64-bit, Trixie or Bookworm)** with SSH enabled.
2. Then:

   ```bash
   ssh pi@<pi-ip>
   sudo apt-get update && sudo apt-get install -y git
   git clone https://github.com/pierrepaap/Jellyby.git
   cd Jellyby
   sudo ./setup.sh
   sudo reboot
   ```

`setup.sh` installs packages, compiles `cec-kbd` and readsb on the Pi (a few
minutes) and writes the required `config.txt` lines. It is idempotent and does
not overwrite an edited `/etc/jellyby/apps.json` or keymap on re-runs.

Optional: `sudo JELLYBY_THEATER=1 ./setup.sh` also installs Jellyfin Media
Player (flatpak) / Emby Theater (.deb). System mpv stays the decode path either
way.

## Option C — PINN multiboot entry

Each release also ships [PINN](https://github.com/procount/pinn) assets, so
Jellyby can sit alongside other OSes on one SD card:

1. Add the Jellyby list to PINN's options, on the **same single line** as
   the existing ones (space-separated):

   ```
   alt_image_source=http://github.com/pierrepaap/Jellyby/releases/latest/download/os_list_v3.json
   ```

   - Use **`http://`**, not `https://`: PINN silently drops
     `alt_image_source` URLs that don't start with `http://`. GitHub
     redirects to https and PINN follows the redirect.
   - Only the **last** `alt_image_source` on the line is used.
   - Either edit `recovery.cmdline` on PINN's partition from another
     computer, or from a running PINN: Maintenance menu → select the
     **PINN** entry → **Edit Config** → `cmdline.txt` tab (or **Edit
     Options** → `alt_image_source`), save, then reboot PINN.
2. Reboot PINN with the network connected — **Jellyby** appears in the OS
   list (tab "Media"). It is only listed on a Pi 4, Pi 400 or CM4.
3. **Empty card / reinstall everything:** tick it with any other OSes and
   press Install. ⚠️ Install erases every OS already on the card.
4. **Add it to a card that already has OSes** — replace a Project Space or
   an OS you no longer want:
   1. On the Main Menu, tick **Jellyby** (do *not* press Install).
   2. Switch to the Maintenance toolbar (`more` button, or `M`), select the
      Project Space / OS to replace, and press **Replace**.
   3. In the dialog, choose **Jellyby** in the drop-down next to it, then OK.

   The target must have two partitions (FAT boot + ext4 root) and be big
   enough: about 70 MB of boot data and ~3.2 GB of root data. A default
   Project Space (100 MB FAT + 500 MB ext4) only fits if its ext4 grew into
   the free space on the card. Other OSes are left untouched.
5. PINN writes the partitions and runs `partition_setup.sh`, which rewrites
   `cmdline.txt`/`fstab` to the new partitions. The rootfs expands on first
   boot.

**Offline install (no network in PINN):** download `os.json`,
`partitions.json`, `partition_setup.sh`, `boot.tar.xz`, `root.tar.xz`,
`Jellyby.png` and `marketing.tar` from the release into `os/Jellyby/` at the
root of either **PINN's own FAT partition** or the **first partition of a USB
stick**. PINN looks for one tarball per partition named after its label, so
the root tarball must be called `root.tar.xz` (releases up to v0.6.2 ship it
as `rootfs.tar.xz` — rename it).

## Option D — Radxa ZERO 3E/3W (experimental, untested on hardware)

You need: the board, a microSD card (16 GB+), a **micro-HDMI** cable to the
display, Ethernet (the 3E has no Wi-Fi), and a USB-C power supply.

There are two ways in. **D1** is simplest but only works once a release has
been published with a `jellyby-zero3.img.xz` asset; **D2** works today.

### D1 — prebuilt image

1. Download `jellyby-zero3.img.xz` from the
   [latest release](https://github.com/pierrepaap/Jellyby/releases/latest).
2. Flash it with [balenaEtcher](https://etcher.balena.io/) (or Raspberry Pi
   Imager → *Use custom*), or from Linux:
   `xz -dc jellyby-zero3.img.xz | sudo dd of=/dev/sdX bs=4M status=progress`.
3. Boot the board with HDMI + Ethernet. Find its IP on your router and log in:
   `ssh pi@<ip>` — password **jellyby** (root is locked). Change it: `passwd`.
4. Continue with [First checks](#first-checks-on-the-zero-3) below.

### D2 — install on top of Armbian

1. **Flash Armbian.** From the
   [Armbian Radxa ZERO 3 page](https://www.armbian.com/radxa-zero-3/), download
   a **minimal / server** image with the **vendor** kernel (Debian Trixie or
   Bookworm) and flash it to the microSD as above.
2. **First boot.** Boot with HDMI + Ethernet, then `ssh root@<ip>`
   (password `1234`). Armbian's first-login wizard asks for a new root password
   and lets you create your own user — do that, then log in as that user.
3. **Install Jellyby:**

   ```bash
   sudo apt-get update && sudo apt-get install -y git
   git clone https://github.com/pierrepaap/Jellyby.git
   cd Jellyby
   sudo ./setup.sh
   sudo reboot
   ```

   `setup.sh` detects the board by itself. It installs everything, puts the
   decoder/CEC device nodes in the `video` group (udev rule) and holds the
   kernel packages so an upgrade can't drop the vendor kernel.
4. After the reboot the launcher appears on HDMI. Continue with the checks.

> **Video decoding.** Without extra steps, Jellyby uses Debian's mpv, which
> **cannot** use the RK3566 hardware decoder: playback works but decodes in
> software (fine for 1080p H.264, too slow for 4K/HEVC). Once you have .deb
> packages of an mpv built against
> [ffmpeg-rockchip](https://github.com/nyanmisaka/ffmpeg-rockchip), re-run the
> installer with them — it is safe to re-run:
>
> ```bash
> cd ~/Jellyby
> sudo JELLYBY_MPV_DEBS="/home/me/debs/mpv_*.deb /home/me/debs/libmpv2_*.deb" ./setup.sh
> ```
>
> See [Settings reference](configuration.md#settings-reference) for what this variable takes.

### First checks on the ZERO 3

Over SSH:

```bash
ls /dev/cec0 /dev/mpp_service /dev/rga /dev/dma_heap   # CEC + decoder device nodes exist?
cec-ctl -d /dev/cec0 --show-topology                   # TV and other HDMI devices visible?
journalctl -u cec-kbd -b                               # adapter opened, address claimed, keys
aplay -l                                               # HDMI audio card name
mpv --hwdec=rkmpp --msg-level=vd=v <video-file>        # look for "Using hardware decoding (rkmpp)"
```

- `/dev/cec0` missing → the board's device tree needs a CEC overlay
  (`overlays=...` in `/boot/armbianEnv.txt`); the remote won't work until then.
  A keyboard plugged into the board works meanwhile.
- Keys don't arrive → see [CEC remote mapping](usage.md#cec-remote-mapping).
- No "Using hardware decoding" line → mpv is not MPP-enabled (see the
  video decoding note above).
