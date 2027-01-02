# Using Jellyby

- [Using the launcher](#using-the-launcher)
- [Playback: mpv vs browser](#playback-mpv-vs-browser)
- [CEC remote mapping](#cec-remote-mapping)
- [readsb (ADS-B)](#readsb-ads-b)

## Using the launcher

- **Home**: one tile per configured app.
  - `mpv` tiles (Jellyfin/Emby) are marked **⌘ Browse** and open the **browse
    view**: a continue-watching row, then libraries → shows → seasons →
    episodes. OK on a title plays it in mpv; the remote's **exit** key quits
    mpv and returns to the launcher.
  - `browser` tiles open the URL in a Chromium tab.
  - The remote's **Back / exit** button navigates *inside* the launcher (up one
    level, or back to Home) — it no longer closes the kiosk. On a Jellyfin/Emby
    tile that has no login yet you get a **Sign in** screen; add the username and
    password in Settings (below) — no SSH needed.
- **Settings** (menu key / gear tile, `F10`):
  - add, edit or delete apps with the **on-screen keyboard** (saved to
    `/etc/jellyby/apps.json`). For Jellyfin/Emby (`mpv`) tiles the editor also
    has **User** / **Pass** fields — enter your server login there and it is
    stored in `/etc/jellyby/players.json` (0600), no SSH required. A tile still
    pointing at a shipped `*.local` example URL is tagged **example — edit me**;
  - network configuration (see [Network settings](configuration.md#network-settings));
  - service states and **Reboot** / **Power off** (press twice to confirm).

## Playback: mpv vs browser

No browser on these boards can hardware-decode HEVC/H.265 — only mpv/ffmpeg
can. On the Pi 4 that goes through the kernel's rpivid V4L2 stateless decoder,
which requires `dtoverlay=vc4-kms-v3d` and `gpu_mem=256` in `config.txt`
(`setup.sh` adds them); on the Radxa ZERO 3 through Rockchip MPP (see
[Supported boards](../README.md#supported-boards)). So each app in
`/etc/jellyby/apps.json` is **typed**:

```json
{ "apps": [
  { "name": "Jellyfin", "type": "mpv",     "server": "jellyfin", "url": "http://jellyfin.local:8096", "item": "" },
  { "name": "Emby",     "type": "mpv",     "server": "emby",     "url": "http://emby.local:8096",     "item": "" },
  { "name": "Plex",     "type": "browser", "server": "plex",     "url": "http://plex.local:32400/web" }
] }
```

**`type: "mpv"`** (Jellyfin / Emby)

- The launcher talks to the server API via `mediaclient.py` (stdlib only;
  Emby's `/emby` base path is auto-detected):
  `GET /api/media/libraries`, `/api/media/items`, `/api/media/resume`.
- Posters are proxied through `/api/media/poster`, so the auth token never
  reaches the UI.
- Playing (`POST /api/media/play`) streams the **original file** when the board
  can play it. ZERO 3: H.264, HEVC and VP9 up to 4K and 10-bit. The server
  transcodes the rest (HDR and Dolby Vision, AV1, interlaced video, DivX 3);
  that stream is hardware-decoded as well. HDR would play directly, but the
  board overheats on it (`DIRECT_HDR_ZERO3` in `mediaclient.py`).
  Conversion is live, only while playing. Subtitles are never burned in: mpv
  opens the original file next to the converted picture for all audio and
  subtitle tracks, and separate `.srt` files are loaded too (also for direct
  play). English, then French, is preselected but hidden until Down (which
  also shows the selected track) or OK is pressed.
  Pi 4: 8-bit SDR up to 1080p. It starts mpv as a
  Wayland client of the **cage kiosk compositor** (`jellyby-wayland.service`)
  with `/opt/jellyby/mpv/mpv.conf` (`gpu-context=wayland`,
  fullscreen) plus the board's hwdec profile `board.conf` (`drm` on Pi 4,
  `rkmpp` with `vo=gpu` and an RGA conversion to 8-bit, max. 1080p, on ZERO 3). The
  URL is passed via a 0600 playlist file, never on the command line.
- Credentials live in `/etc/jellyby/players.json`, keyed by app name (edit over
  SSH). After the first login the AccessToken + UserId are stored there and
  reused until they go stale.
- If a stream can't be resolved (server down, bad credentials), the API answers
  `mode: "browser"` and the launcher opens the web UI instead.
- Limitation: playback progress is **not** reported back to the server yet;
  "resume" uses the server-side position.

**`type: "browser"`** opens the URL in a Chromium tab. Legacy `{name, url}`
entries are still accepted and treated as `browser`.

## CEC remote mapping

[`/etc/jellyby/cec-keymap.conf`](../files/etc/jellyby/cec-keymap.conf) maps CEC
buttons to keyboard keys:

```
select    = enter
backward  = backspace
exit      = ctrl+w
root_menu = f10
play      = space
volume_up = volumeup
```

After editing: `sudo systemctl restart cec-kbd`.

During mpv playback, **Up** cycles audio tracks. **Down** cycles subtitle
tracks and shows the selected track; cycling to **no subtitles** hides them.
**OK / Enter** explicitly toggles subtitle visibility without changing the
selected track. The number-key fallbacks are **1** for audio, **2** for
subtitles, and **3** for visibility.

`cec-kbd` talks to the kernel's CEC devices (`/dev/cec0`, plus `/dev/cec1`
for the Pi 4's second HDMI port) directly. It registers as a playback device
named **Jellyby** and answers the TV's routing queries, so the TV sends the
remote's keys to it.

**Debugging:**

- `journalctl -u cec-kbd -f` shows the adapter it opened, its HDMI address,
  and every key received (`CEC key 0x01 -> up`, or `unmapped CEC key 0x..`
  for buttons you can then add to the keymap).
- No keys at all → on the TV, enable HDMI-CEC (brand names: Anynet+, SimpLink,
  Bravia Sync, …) and select the Jellyby input once.
- Low-level view of the bus: `cec-ctl -d /dev/cec0 --monitor` (from
  `v4l-utils`; stop `cec-kbd` first).

### Projector shows "no signal" after standby

If powering the projector/TV off and on leaves it on **"no input"** until you
replug the HDMI cable, the Pi stopped driving the port when the display slept.
Screen blanking is already off (the cage compositor does not blank), so the
cause is HDMI hotplug under the full-KMS driver: the legacy
`hdmi_force_hotplug=1` is **ignored** by `vc4-kms-v3d`, and this image sets
`disable_fw_kms_setup=1`. The KMS-correct fix is a kernel cmdline `video=`
parameter whose trailing `e` forces the connector enabled regardless of
hotplug. New images set this automatically; on an existing install add it once
(adjust the mode to your projector; `1920x1080@60` is a safe default) and
reboot:

```bash
# append to the SINGLE line in /boot/firmware/cmdline.txt, then reboot
sudo sed -i '1 s|$| video=HDMI-A-1:1920x1080@60e|' /boot/firmware/cmdline.txt
sudo reboot
```

Check the connector name first with `for c in /sys/class/drm/*/status; do
echo "$c $(cat $c)"; done` — on the Pi 4 it is `HDMI-A-1` (the port nearest
USB-C, HDMI0). After reboot the Pi keeps a live 1080p signal even while the
projector is asleep, so waking it shows the launcher immediately.

## readsb (ADS-B)

The Pi runs **only readsb** and serves Beast output on TCP **30005**. The map
runs in a tar1090 container elsewhere — see
[`docs/remote-tar1090/docker-compose.yml`](remote-tar1090/docker-compose.yml):
set `BEASTHOST` to the Pi's IP and open `http://<remote-host>:8080`.

```bash
sudo nano /etc/default/readsb    # READSB_OPTIONS; optional READSB_REMOTE_HOST/PORT to push beast_out
sudo systemctl restart readsb
sudo systemctl status readsb     # check the dongle is detected
```

Plug the RTL-SDR dongle in before (re)starting the service.
