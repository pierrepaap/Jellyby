# Install

Jellyby runs on the **Raspberry Pi 4** (supported, tested) and, experimentally,
the **Radxa ZERO 3E/3W**. See the [supported boards table](../README.md#supported-boards)
for the differences. `setup.sh` detects the board by itself and installs the
matching mpv hardware-decode profile.

After installing, continue with [Using the launcher](usage.md#using-the-launcher).

## App source bundle (not an OS image)

Manual **build-app-package** workflow runs provide a board-independent
`jellyby-app-VERSION.tar.gz`, its `.sha256`, a JSON manifest (source commit,
version, checksum and the separate `jellyby-mpv` reference), and a versioned
installer. Published releases also provide these assets **only after the
workflow file has been merged to the default branch (`main`)**; while it exists
only on `alternate`, release publishing does not trigger it automatically. Use
Actions → **build-app-package** → **Run workflow** → `alternate` once that
workflow is available to Actions there. Automatic release builds check out the
exact release tag, not `main`. This is the exact committed source tree, **not** a
flashable Raspberry Pi OS/Armbian image and not a Debian package. It contains no
base OS, kernel, compiled CEC/readsb binaries, `jellyby-mpv` binary, credentials,
or real `/etc/jellyby/players.json` (only the repository's empty public template).

Download all four files into one directory. The installer requires Bash,
Python 3, tar and standard coreutils; then verify and unpack without
provisioning the OS:

```bash
sudo ./jellyby-app-VERSION-install.sh ./jellyby-app-VERSION.tar.gz
```

The installer checks the manifest, SHA256 and archive paths, then extracts to
the root-owned `/opt/jellyby-app/VERSION/` (refusing to overwrite an existing
version). It **does not run `setup.sh` by default** and does not read or change
`/etc/jellyby`. To opt into the existing full system provisioning after review:

```bash
sudo ./jellyby-app-VERSION-install.sh ./jellyby-app-VERSION.tar.gz --setup
# Or, after a no-setup installation:
cd /opt/jellyby-app/VERSION
sudo JELLYBY_VERSION=VERSION ./setup.sh
```

`setup.sh` still installs OS packages, compiles CEC/readsb, configures services
and preserves existing user configuration. Base OS/kernel support and board
hardware decoding remain separate prerequisites. In particular, ZERO 3 needs
the separately pinned `jellyby-mpv`; install it from the unpacked source with
`sudo scripts/install-mpv-rockchip.sh` (or supply a local package as documented
below). The app bundle itself does not download or install it.

To build locally from a clean checkout (output must be outside the checkout):

```bash
bash scripts/package-app.sh VERSION /tmp/jellyby-app-package
```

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

## Option D — Radxa ZERO 3E/3W (experimental)

> Supported — verified on ZERO 3E hardware (2026-12-08): image boot, board
> auto-detection, service health, device permissions, and `rkmpp` **hardware
> decode** are all confirmed (decode verified via `rkmpp-copy`; see
> [First checks](#first-checks-on-the-zero-3) and the video-decoding note
> below). Still unverified end-to-end on hardware: CEC remote-control key
> mapping, HDMI audio routing (no default `asound.conf`), and on-screen
> zero-copy `--hwdec=rkmpp` playback via the kiosk.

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

> **Video decoding — install the `jellyby-mpv` package for hardware decode.**
> Without it, Jellyby uses Debian's stock mpv, which **cannot** use the RK3566
> hardware decoder: `rkmpp` is absent from `mpv --hwdec=help`, so
> `board-zero3.conf`'s `hwdec=rkmpp,…` silently falls back to **software**
> decode (fine for 1080p H.264, too slow for 4K/HEVC). Verified on ZERO 3E
> hardware (2026-12-08): the stock Trixie vendor image ships **mpv 0.40.0**
> (FFmpeg 7.1.2) with **no MPP linkage** — the comma-list `hwdec` syntax itself
> is fine (0.40 ≥ 0.36), but there is nothing for `rkmpp` to bind to.
>
> The supported fix is **`jellyby-mpv`**: a self-contained Debian package that
> bundles mpv 0.40.0 built against
> [ffmpeg-rockchip](https://github.com/nyanmisaka/ffmpeg-rockchip) (7.1, with
> Rockchip MPP + RGA) under `/opt/jellyby-mpv`. It **does not replace** the
> system mpv or system libav* — it installs alongside them with a private,
> rpath-linked prefix, so Debian security updates for the system libraries are
> unaffected. It exposes `/usr/bin/jellyby-mpv`, and Jellyby's `play.sh` uses
> that binary automatically on the ZERO 3 when it is installed. The package is
> built reproducibly in CI (`.github/workflows/build-mpv-rockchip.yml`).
>
> **Prebuilt image (D1):** once a release ships a `jellyby-mpv` asset, the
> `jellyby-zero3.img.xz` image already has it installed and held — hardware
> decode works out of the box, nothing to do.
>
> **On a running board (no reimage):** install it with the bundled script. It
> downloads the `jellyby-mpv` release pinned in `mpv-package.conf` (or takes a local `.deb`
> path), installs it, holds it, and verifies `rkmpp`:
>
> ```bash
> # one-liner (fetches the installer from main and runs it):
> curl -fsSL https://raw.githubusercontent.com/pierrepaap/Jellyby/main/scripts/install-mpv-rockchip.sh | sudo bash
>
> # or, from a checkout:
> cd ~/Jellyby
> sudo scripts/install-mpv-rockchip.sh                 # pinned release
> # or: sudo scripts/install-mpv-rockchip.sh ./jellyby-mpv_*_arm64.deb
> ```
>
> (`setup.sh` re-runs also work via `JELLYBY_MPV_DEBS="<path-or-url> ..."`, and
> will `apt-mark hold jellyby-mpv` for you.)
>
> Then confirm the decoder is actually present and used:
>
> ```bash
> jellyby-mpv --hwdec=help | grep rkmpp                # should list rkmpp
> jellyby-mpv --hwdec=rkmpp --msg-level=vd=v <file>    # "Using hardware decoding (rkmpp)"
> ```
>
> Until both of those succeed, HW decode is **not** confirmed working — the
> stock mpv lacks `rkmpp` entirely. **Keep the default `cma=256M`** on the
> ZERO 3E — do **not** raise it to 512M on a 1 GB board (see the CMA note
> below). Rollback is clean:
> `sudo apt-mark unhold jellyby-mpv && sudo apt remove jellyby-mpv` (the system
> mpv keeps working).

**Memory / CMA notes (ZERO 3E, 1 GB).** Keep the default `cma=256M` in
`/boot/armbianEnv.txt`. Measured on real ZERO 3E (1 GB) hardware (2026-12-08): a
1080p H.264/HEVC rkmpp decode uses only ~20 MB of CMA, and the full 1080p
playback path (HDMI framebuffer + Chromium GPU surfaces + decode reference
frames) stays under ~100 MB — leaving >150 MB of CMA headroom at 256M, with no
allocation failures observed. **Do not set `cma=512M` on a 1 GB board:** CMA is
reserved (not shared) memory, so 512M leaves only ~450 MB of normal RAM for the
OS + Chromium kiosk + mpv — below the measured idle working set (~410 MB used
with the kiosk up) — causing SD-card swap thrash and likely OOM, while
over-reserving memory the decoder never uses. **4K:** the RK3566 can
hardware-decode 4K (verified), but with 1 GB RAM the ZERO 3E should be treated
as a **1080p-grade player** — 4K is not recommended here because total RAM (not
CMA) is the limiter: a 4K decode plus a 4K framebuffer and Chromium's heavier 4K
surfaces crowd the limited free RAM. Use a higher-RAM board (e.g. a 2–4 GB
RK3566/RK3588 device) for 4K; there a modest `cma` bump to ~320–384M is the
step, and only if CMA allocation failures actually appear.
>
> See [Settings reference](configuration.md#settings-reference) for
> `JELLYBY_MPV_DEBS` and `ZERO3_MPV_DEBS`.

> **HDMI audio.** Verified on ZERO 3E hardware (2026-12-08): the HDMI audio
> card exists (`aplay -l` shows `card 0: rockchiphdmi0 [rockchip-hdmi0]`,
> device 0), but the ZERO 3 has **no `/etc/asound.conf`** — the shipped
> `asound-pi4.conf` default is Pi-4 only. If audio doesn't route to HDMI, read
> the real card/device from `aplay -l` and either create `/etc/asound.conf`
> pointing the default PCM at the HDMI card, or pass mpv an explicit
> `--audio-device`. Don't hardcode a card index — it may differ on your box.

### First checks on the ZERO 3

Over SSH:

```bash
cat /proc/device-tree/model; echo                      # expect "Radxa ZERO 3"
cat /etc/jellyby/board                                 # expect "zero3" (auto-detected)
ip -br link                                            # wired interface name (see note)
ls /dev/cec0 /dev/mpp_service /dev/rga /dev/dma_heap   # CEC + decoder device nodes exist?
cec-ctl -d /dev/cec0 --show-topology                   # TV and other HDMI devices visible?
journalctl -u cec-kbd -b                               # adapter opened, address claimed, keys
aplay -l                                               # HDMI audio card name
# HW decode: with jellyby-mpv installed, use it; stock mpv has no rkmpp
jellyby-mpv --hwdec=rkmpp --msg-level=vd=v <video-file> # "Using hardware decoding (rkmpp)"
```

**Wired interface name.** Verified on ZERO 3E hardware (2026-12-08): with the
vendor (6.1) kernel the Ethernet interface is **`end1`** — not `eth0` and not
`end0`. Use whatever `ip -br link` reports when you reference it (e.g. in the
[network-recovery command](configuration.md#network-settings)).

**Verified on ZERO 3E hardware (2026-12-08):** board auto-detection works
(`/proc/device-tree/model` = "Radxa ZERO 3" → `/etc/jellyby/board` = `zero3`);
the udev rule is applied (decoder/RGA/dma_heap/CEC nodes are `0660`, group
`video`, and the `media` service user is in `video`+`render`+`audio`); all
Jellyby services are active and the web UI is bound to `127.0.0.1:8901`
(localhost-only by design); DRM reports `HDMI-A-1 connected`; CMA is 256M;
kernel `6.1.172-vendor-rk35xx` (Debian Trixie). `/dev/cec0` exists with the
correct perms and `cec-kbd` is active — but the **actual remote key mapping is
still unconfirmed** (owner-to-verify); treat CEC end-to-end as experimental.

- `/dev/cec0` missing → the board's device tree needs a CEC overlay
  (`overlays=...` in `/boot/armbianEnv.txt`); the remote won't work until then.
  A keyboard plugged into the board works meanwhile.
- Keys don't arrive → see [CEC remote mapping](usage.md#cec-remote-mapping).
- No "Using hardware decoding" line → mpv is not MPP-enabled: the stock Debian
  mpv lacks `rkmpp` and decodes in software (see the video decoding note above).
