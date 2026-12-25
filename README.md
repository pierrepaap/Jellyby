# Jellyby

> **Branch note:** the `alternate` branch is the **Wayland kiosk port** — a
> breaking replacement of the whole X11 display stack (Xorg + openbox +
> unclutter + the zero3 bare-DRM hack) with a single-app **Wayland compositor
> (cage)**. The two branches are mutually incompatible: flash the X11 build
> from `main` or the Wayland build from `alternate`, never mix files between
> them. On `main` everything below describes the X11 stack; on `alternate` the
> display stack is Wayland (see the Architecture section on that branch).

A small appliance image for the **Raspberry Pi 4** (and, experimentally, the
**Radxa ZERO 3E/3W**) that boots straight into a
fullscreen launcher for your **Jellyfin**, **Emby** and **Plex** (or any other
web) servers — no Kodi, no sync, no plugins, just like a smart-TV app — driven
entirely by your **TV/projector remote over HDMI-CEC**.

- Jellyfin/Emby libraries are browsed in the launcher and played in **native
  mpv** with hardware HEVC decoding (direct play, no transcode).
- Anything else (Plex, other web UIs) opens in a **Chromium kiosk** tab.
- The same Pi can run **readsb** with an RTL-SDR dongle; the tar1090 map runs
  in a container on another machine.
- Everything is a systemd service, manageable over **SSH**.

**Quickstart:** flash the ready-to-flash image with Raspberry Pi Imager
([Install → Option A](docs/install.md#option-a--raspberry-pi-imager-ready-to-flash-image)),
boot the Pi on HDMI0 + Ethernet, then
[use the launcher](docs/usage.md#using-the-launcher) with your TV remote.

## Documentation

- **[Install](docs/install.md)** — Raspberry Pi Imager, stock Pi OS, PINN
  multiboot, and the experimental Radxa ZERO 3 setup (incl. first-boot checks).
- **[Using Jellyby](docs/usage.md)** — the launcher, mpv-vs-browser playback,
  CEC remote mapping, and readsb (ADS-B).
- **[Configuration](docs/configuration.md)** — network settings, the full
  settings-reference (env vars like `JELLYBY_BOARD`, `JELLYBY_MPV_DEBS`,
  `JELLYBY_HOLD_KERNEL`), and the on-disk config files.
- **[Development and testing](docs/development.md)** — running the launcher on
  a PC, updating the UI without reflashing, image checks, QEMU, and the release
  pipeline.

## Supported boards

| | Raspberry Pi 4 | Radxa ZERO 3E / 3W (experimental) |
|---|---|---|
| Status | supported, tested on `main` (X11 build); the `alternate` Wayland build is **not yet hardware-proven** | **supported on `main` — verified on ZERO 3E (2026-12-08)** (X11 build); the `alternate` Wayland build is a well-formed spike, **not yet hardware-proven** (cage + Chromium ozone-wayland + true zero-copy rkmpp on the RK3566 vendor kernel are all unverified) |
| Base OS | Raspberry Pi OS Lite 64-bit | Armbian, **vendor (6.1) kernel** |
| Display stack | **Wayland: cage kiosk compositor** (this branch) — X11 on `main` | **Wayland: cage kiosk compositor** (this branch) — X11 + bare-DRM hack on `main` |
| HEVC hardware decode | rpivid via v4l2-request (Pi OS's mpv), `hwdec=drm` | Rockchip MPP — needs an **MPP-enabled mpv** (see below); `hwdec=rkmpp` = true zero-copy under Wayland |
| HDMI-CEC | `/dev/cec0` (vc4-kms) | `/dev/cec0` (dw-hdmi) present & `cec-kbd` active (verified 2026-12-08 on the X11 build) |
| Boot config | `config.txt` (written by `setup.sh`) | `/boot/armbianEnv.txt` (left as shipped) |
| Image | `jellyby-pi4.img.xz`, Imager, PINN | `jellyby-zero3.img.xz` (flash with Etcher / `dd`) |
| RAM | 2 GB+ | 1 GB works but is tight (Chromium + 4K mpv) — 2 GB+ preferred |

`setup.sh` detects the board by itself and installs the matching mpv
hardware-decode profile (board auto-detection verified on ZERO 3E, 2026-12-08).
ZERO 3 install steps:
[Install → Option D](docs/install.md#option-d--radxa-zero-3e3w-experimental).

## Architecture

```
 remote --HDMI-CEC--> Pi 4 / ZERO 3
                        │
 ┌──────────────────────┼────────────────────────────────────────────┐
 │ cec-kbd (/dev/cec* → /dev/uinput) → cage (Wayland kiosk compositor) │
 │   │                    │ libinput reads the CEC keyboard          │
 │   │            ┌───────┴──────────┐                              │
 │   │            │ Chromium kiosk   │  launcher: http://127.0.0.1:8901
 │   │            │ --ozone-platform │  server.py + www/ (tiles, browse)
 │   │            │   =wayland       │        │                      │
 │   │            └──────────────────┘  play.sh → mpv (Wayland client,│
 │   │                                     │  hwdec=drm on pi4 /       │
 │   │                                     │  rkmpp zero-copy zero3)   │
 │   │            Jellyfin/Emby API    Plex / any web UI              │
 └──────────────────────┼────────────────────────────────────────────┘
                        │
 readsb (RTL-SDR) --beast:30005--> LAN --> remote host: tar1090 (docker)
```

One compositor owns the display: **cage** (single-app kiosk, wlroots) runs as
user `media` with seat access via **seatd** (a system service has no logind session).
cage is in Debian Trixie (the Armbian base) as package `cage`; if a future
base ever drops it, `labwc` (also in Trixie) is the fallback wlroots
compositor — point `jellyby-wayland.service` at `labwc` with an autostart that
execs `wayland-session.sh` instead of swapping the whole stack.
Chromium is a Wayland client (`--ozone-platform=wayland`), and mpv is too —
so there is no DRM handoff, no bare-KMS mode, no input-forward shim: on the
ZERO 3 `hwdec=rkmpp` gets true zero-copy because the compositor passes the
MPP dmabuf planes, and the CEC remote reaches mpv through libinput like any
Wayland client. (On `main` this is the old X11 stack: Xorg + openbox +
unclutter + a bare-DRM mpv hack with an IPC input forwarder.)

| Piece | Service | Notes |
|---|---|---|
| Launcher UI + API | `jellyby-web` | `python3 /opt/jellyby/server.py`, bound to 127.0.0.1:8901 |
| Display + kiosk | `jellyby-wayland` | `cage` → `wayland-session.sh` → `kiosk.sh` (Chromium `--kiosk --ozone-platform=wayland`) |
| Native player | on demand | system `mpv` fullscreen as a Wayland client, started by `/opt/jellyby/play.sh` |
| Seat access | `seatd` | daemon giving `media` (group `seat`) DRM master + libinput |
| CEC remote → keyboard | `cec-kbd` | small C daemon on the kernel CEC API (`/dev/cec*`), injects keys via uinput; the compositor's libinput delivers them |
| ADS-B receiver | `readsb` | options in `/etc/default/readsb` |
| SSH | `ssh` | enabled |

## Security notes

- The prebuilt images' default login is **pi / jellyby** — change it on first
  boot, use SSH keys, or set your own user in Imager (Pi). On the ZERO 3 image,
  Armbian's default root password is locked.
- Kiosk Chromium runs **with its sandbox** (no `--no-sandbox`), relying on
  unprivileged user namespaces (default on Pi OS Bookworm and later), since it loads
  remote web UIs.
- The launcher API listens on **127.0.0.1 only**.
- The kiosk user (`media`) may only run, via sudo: `systemctl reboot`,
  `systemctl poweroff`, `systemctl restart readsb`, and specific
  `nmcli connection/device` subcommands used by `netapply.sh`
  (see [`/etc/sudoers.d/jellyby`](files/etc/sudoers.d/jellyby)).
- Media-server credentials and tokens are kept in `players.json` (0600) and
  stream URLs reach mpv via a 0600 playlist file, not the command line.

## Repo layout

```
setup.sh                       provisioning (on the Pi as root, or in the CI chroot)
files/                         installed into / by setup.sh
  etc/systemd/system/          service units (jellyby-web/-wayland, cec-kbd, readsb)
  etc/jellyby/                 apps.json, players.json, cec-keymap.conf
  etc/sudoers.d/jellyby        the kiosk user's allowed privileged commands
  etc/udev/rules.d/            Rockchip decoder/CEC device permissions (ZERO 3 only)
  etc/default/readsb           readsb options
  opt/jellyby/                 server.py, mediaclient.py, resolve_stream.py, play.sh,
                               netapply.sh, kiosk.sh, wayland-session.sh, cec_kbd.c, www/ (launcher UI),
                               mpv/ (mpv.conf + board-pi4.conf / board-zero3.conf hwdec profiles)
  usr/local/bin/               readsb-wrapper.sh
scripts/
  serve-local.sh               run the launcher on any PC
  check-image.sh               no-boot image checks (release gate)
  test-image-qemu.sh           boot an image in QEMU and smoke-test over SSH
  gen-pinn.py                  generate PINN metafiles
  ci-apt.sh                    resilient apt install for CI runners
pinn/                          PINN templates: partition_setup.sh, icon, marketing.tar
imager/jellyby.json            Raspberry Pi Imager repo list (reference copy)
docs/remote-tar1090/           docker-compose for the remote map host
.github/workflows/             lint.yml, release-image.yml
```
