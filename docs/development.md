# Development and testing

- [Launcher on any PC](#launcher-on-any-pc)
- [Updating the UI without reflashing](#updating-the-ui-without-reflashing)
- [Image checks without booting](#image-checks-without-booting)
- [Booting the image in QEMU](#booting-the-image-in-qemu-manual-not-in-ci)
- [What can only be verified on real hardware](#what-can-only-be-verified-on-real-hardware)
- [Release pipeline](#release-pipeline)

## Launcher on any PC

The launcher is a web page and the CEC daemon only sends keyboard events, so a
desktop browser with arrows / Enter / Backspace / F10 behaves like the remote:

```bash
./scripts/serve-local.sh    # then open http://127.0.0.1:8901
```

It uses a temp copy of `files/etc/jellyby/apps.json` and `players.json`, so the
repo and your real credentials are untouched.

## Updating the UI without reflashing

The launcher UI is plain files, so iterating on it never needs a new image:

1. Edit `files/opt/jellyby/www/{index.html,app.js,style.css}` (and
   `files/opt/jellyby/server.py` for API changes).
2. Test locally with `./scripts/serve-local.sh` (above).
3. Deploy to a running board by copying the changed files and restarting the
   web service — no reboot, no reflash:

   ```bash
   scp files/opt/jellyby/www/* pi@<board>:/tmp/www/        # then, on the board:
   sudo cp /tmp/www/* /opt/jellyby/www/
   sudo cp server.py mediaclient.py /opt/jellyby/ 2>/dev/null || true
   sudo systemctl restart jellyby-web                      # kiosk picks it up on refresh
   ```

   (The kiosk browser reloads the page from the local server; a
   `sudo systemctl restart jellyby-wayland` forces an immediate refresh —
   it restarts the cage compositor and with it the kiosk browser.)

## Image checks without booting

```bash
sudo bash scripts/check-image.sh jellyby-pi4.img            # pi4 (default)
sudo bash scripts/check-image.sh jellyby-zero3.img zero3
```

Mounts the image and verifies boot config, installed binaries, enabled
services, permissions and JSON configs. This is what gates releases in CI.

## Booting the image in QEMU (manual, not in CI)

Pi image only. `scripts/test-image-qemu.sh` boots a resized copy of the image, waits for SSH
and runs smoke checks; the serial console is saved to `qemu-console.log`.

```bash
sudo apt install qemu-system-arm qemu-utils sshpass device-tree-compiler
xz -d jellyby-pi4.img.xz
sudo bash scripts/test-image-qemu.sh jellyby-pi4.img 2222   # logs in as pi/jellyby
ssh -p 2222 pi@127.0.0.1
```

Emulation caveats (handled by the script):

- QEMU's raspi machines don't run the VideoCore firmware, so `config.txt` is
  ignored and the kernel/DTB are loaded with `-kernel`/`-dtb` from the image.
- It uses `-M raspi3b`: `raspi4b` has no usable network (the Pi 4 USB
  controller sits on PCIe, which QEMU doesn't emulate).
- On the stock Pi 3 DTB the PL011 UART belongs to Bluetooth; the image's
  `disable-bt` overlay is applied with `fdtoverlay` so `console=ttyAMA0` works.
- No GPU and no HDMI-CEC: the kiosk UI, remote and video playback can't be
  tested there.

## What can only be verified on real hardware

HEVC (incl. 10-bit) hardware decode in mpv, HDMI-CEC remote pairing, actual
playback of your library, readsb with a dongle. Useful checks over SSH on a
Pi 4: `mpv --msg-level=vd=v <file>` (look for "Using hardware decoding
(drm)"; HEVC only — H.264 decodes in software), `v4l2-ctl --list-devices`
(should list `rpivid`), `speaker-test -c2 -t wav` (sound on the TV), and
`journalctl -u cec-kbd -f` while pressing remote buttons. For the ZERO 3, see
[First checks on the ZERO 3](install.md#first-checks-on-the-zero-3).

## Release pipeline

- **[`lint.yml`](../.github/workflows/lint.yml)** runs on every push/PR:
  shellcheck, Python / JS / JSON syntax checks, and two hardware-free tests:
  - `tests/cec_kbd_sim.c`: `cec-kbd` against a simulated kernel CEC adapter
    (address claim, replies to the TV, key → keyboard translation);
  - `tests/test_server.py`: the launcher API against a fake Jellyfin server
    (config save, browse, poster proxy, play → `play.sh` arguments, token
    caching, network input validation).

  Run them locally: `python3 -m unittest discover -s tests -v` and
  `gcc -o /tmp/sim tests/cec_kbd_sim.c && /tmp/sim files/etc/jellyby/cec-keymap.conf`.
- **[`release-image.yml`](../.github/workflows/release-image.yml)** runs when a
  GitHub release is **published** (Releases → New release → tag e.g. `v0.5.0`
  → Publish). One job per board (`pi4`, `zero3`), each of which:
  1. downloads the base image (latest Pi OS Lite 64-bit / Armbian vendor) and
     grows it;
  2. sets up SSH and the default user `pi / jellyby` (on the ZERO 3 it also
     skips Armbian's first-login wizard and locks root);
  3. runs `setup.sh` in a chroot under `qemu-user-static`
     (`JELLYBY_OFFLINE=1 JELLYBY_BOARD=<board>`);
  4. shrinks it with PiShrink (auto-expands on first boot) and compresses it;
  5. gates on `scripts/check-image.sh <image> <board>`;
  6. Pi only: packs the PINN assets and the Imager JSON (with size + sha256);
  7. attaches the image(s) to the release.

  The `zero3` job is **experimental**: if it fails, the Pi image still
  publishes. It can be tuned with GitHub repository variables, see
  [Settings reference](configuration.md#settings-reference).

  **Test build without a release:** Actions tab → *release-image* → *Run
  workflow* → pick a branch. Same build and checks, but nothing is published:
  the images are attached to the run as downloadable artifacts
  (`jellyby-pi4-image`, `jellyby-zero3-image`, kept 14 days).
