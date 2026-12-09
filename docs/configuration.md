# Configuration

- [Network settings](#network-settings)
- [Settings reference](#settings-reference)
- [Configuration files](#configuration-files)

## Network settings

Settings → Network works on both boards. The backend is chosen from the board
marker `/etc/jellyby/board` (written by `setup.sh`, the same file `kiosk.sh`
reads) — not by probing for installed binaries:

- **Raspberry Pi 4** (`pi4`): NetworkManager. The card shows live `nmcli`
  state; applying runs `sudo /opt/jellyby/netapply.sh`, which may only run
  specific `nmcli` subcommands (see `/etc/sudoers.d/jellyby`).
- **Radxa ZERO 3E** (`zero3`): no NetworkManager — netplan +
  systemd-networkd. The card shows state read from `ip -j` / `/sys/class/net`,
  the live resolver from `resolvectl` (not the `127.0.0.53` systemd-resolved
  stub in `/etc/resolv.conf`), and the DHCP-vs-static method from
  `networkctl`. Applying writes a strictly validated
  `/etc/netplan/99-jellyby-<iface>.yaml` (mode `0600`, checked with
  `netplan generate` before `netplan apply`; any previous drop-in is backed up
  to `.bak.<yyyymmdd-hhmmss>`). `jellyby-web` runs as the unprivileged `media`
  user, so on `zero3` it invokes `sudo -n /opt/jellyby/netapply.sh …` — the
  whole script runs as root (it writes `/etc/netplan`, root-only) and is
  sudo-allowed because it re-validates its arguments in-script.

Either way the card lets you switch an interface between **DHCP** and
**static** (address/CIDR, gateway, up to 3 DNS servers) with the remote.
Input is strictly validated server-side, and applying requires the two-step
**confirm=true** on the Apply button — a wrong static config can drop your
SSH session.

**Locked out by a bad static config?** From a local console, first find your
wired interface name, then reset it to DHCP:

```bash
ip -br link            # or: ls /sys/class/net
sudo /opt/jellyby/netapply.sh <interface> dhcp
```

On zero3 that same command is the recovery path, e.g.
`sudo /opt/jellyby/netapply.sh end1 dhcp`.

The interface name depends on the board and kernel. On the **Raspberry Pi 4**
it is `eth0`. On the **Radxa ZERO 3E with the vendor (6.1) kernel** the wired
interface is typically **`end1`** (not `eth0`/`end0`) — verified on ZERO 3E
hardware (2026-12-08). Substitute whatever `ip -br link` reports.

## Settings reference

All Jellyby options are environment variables. They are **optional** — the
defaults are right for a normal install. There are three places they go:

**1. On the command line of `setup.sh`** (on the board, at install time — put
them *after* `sudo` so sudo keeps them), e.g.
`sudo JELLYBY_THEATER=1 ./setup.sh`. Re-running `setup.sh` with different
values is safe.

| Variable | Default | Effect |
|---|---|---|
| `JELLYBY_BOARD` | auto-detected | `pi4` or `zero3`. Only needed if detection fails (you'll be asked) |
| `JELLYBY_MPV_DEBS` | empty | ZERO 3 only: space-separated paths or URLs of MPP-enabled mpv `.deb`s (e.g. the `jellyby-mpv` package) to install alongside Debian's mpv for `rkmpp` hardware decode. `setup.sh` `apt-mark hold`s `jellyby-mpv`. On a running board prefer `scripts/install-mpv-rockchip.sh` |
| `JELLYBY_HOLD_KERNEL` | `1` | ZERO 3 only: `0` = don't `apt-mark hold` the kernel packages |
| `JELLYBY_THEATER` | `0` | `1` = also install Jellyfin Media Player (flatpak) / Emby Theater |
| `JELLYBY_OFFLINE` | `0` | CI only (image build in a chroot) — don't set by hand |

**2. In the `cec-kbd` service** (on the board, any time):

| Variable | Default | Effect |
|---|---|---|
| `CEC_KBD_ACTIVATE` | `0` | `1` = at start, turn the TV on and switch it to the Jellyby input |
| `CEC_KBD_PORT` | all `/dev/cec0`–`3` | only use these CEC devices, e.g. `/dev/cec0` |

```bash
sudo systemctl edit cec-kbd
#   add these lines, save:
#   [Service]
#   Environment=CEC_KBD_ACTIVATE=1
sudo systemctl restart cec-kbd
```

**3. As GitHub repository variables** (only if you build release images: on
GitHub → repo **Settings → Secrets and variables → Actions → Variables** tab →
*New repository variable*). They're read by the image build when a release
is published:

| Variable | Default | Effect |
|---|---|---|
| `ZERO3_BASE_IMAGE_URL` | `https://dl.armbian.com/radxa-zero3/Trixie_vendor_minimal` | Armbian image the ZERO 3 build starts from — set it if the default link stops working |
| `ZERO3_MPV_DEBS` | empty (auto) | Override: URLs/paths of MPP-enabled mpv `.deb`s baked into the ZERO 3 image. Left empty, the image build auto-downloads the latest `jellyby-mpv` release asset (built by `build-mpv-rockchip.yml`) and installs it |

## Configuration files

| File | Purpose | Edit via |
|---|---|---|
| `/etc/jellyby/apps.json` | launcher tiles (name / type / server / url / item) | launcher Settings or SSH |
| `/etc/jellyby/players.json` | media-server credentials + cached tokens (`media:media`, 0600) | SSH |
| `/etc/jellyby/cec-keymap.conf` | CEC button → key mapping | SSH |
| `/etc/default/readsb` | readsb options + optional push target | SSH |
