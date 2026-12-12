#!/bin/sh
# netapply.sh <interface> <dhcp|static> [address/cidr gateway dns,csv]
# Applies a network config. The backend is chosen from the board marker
# /etc/jellyby/board (written by setup.sh; the same file kiosk.sh reads):
#   pi4   -> NetworkManager: the changing nmcli calls go through "sudo -n",
#            which /etc/sudoers.d/jellyby allows for these specific nmcli
#            subcommands only (no blanket root).
#   zero3 -> netplan (systemd-networkd, no NetworkManager): strictly
#            re-validates its arguments below, writes
#            /etc/netplan/99-jellyby-<iface>.yaml atomically (backing up any
#            previous drop-in to .bak.<yyyymmdd-hhmmss>), checks it with
#            `netplan generate` and only then runs `netplan apply`. The whole
#            script is allowed in sudoers precisely because of the strict
#            in-script validation.
# Called by server.py (/api/network) as the unprivileged kiosk user.
# Also usable over SSH for recovery (already root, no sudo needed):
#   sudo /opt/jellyby/netapply.sh eth0 dhcp        # revert to DHCP (pi4)
#   sudo /opt/jellyby/netapply.sh end1 dhcp        # revert to DHCP (zero3)
set -eu

BOARD="$(cat "${JELLYBY_BOARD_FILE:-/etc/jellyby/board}" 2>/dev/null || true)"

if [ "$BOARD" = "zero3" ]; then
  NETPLAN_DIR="${JELLYBY_NETPLAN_DIR:-/etc/netplan}"
  SYS_CLASS_NET="${JELLYBY_SYS_CLASS_NET:-/sys/class/net}"
  NETPLAN_BIN="${JELLYBY_NETPLAN_BIN:-netplan}"
  if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
  else
    # "-" (not ":-"): an explicitly empty JELLYBY_SUDO must stay empty
    SUDO="${JELLYBY_SUDO-sudo -n}"
  fi
  if [ $# -lt 2 ]; then
    echo "usage: netapply.sh <iface> <dhcp|static> [addr/cidr gw dns,csv]" >&2
    exit 2
  fi
  iface="$1"
  mode="$2"
  shift 2
  case "$mode" in
    dhcp)
      if [ $# -gt 0 ]; then
        echo "dhcp mode takes no extra arguments" >&2
        exit 2
      fi
      addr=""; gw=""; dns=""
      ;;
    static)
      if [ $# -lt 2 ]; then
        echo "static mode needs <addr/cidr> <gateway> [dns,csv]" >&2
        exit 2
      fi
      addr="$1"; gw="$2"; dns="${3:-}"
      ;;
    *)
      echo "mode must be dhcp or static" >&2
      exit 2
      ;;
  esac

  # Strict re-validation: this script is sudo-executable, so it must not trust
  # the caller. Same rules as server.py validate_network(). Any failure exits
  # non-zero BEFORE any file is written. The validator also prints the
  # normalized values (one per line) that the YAML writer below consumes, so
  # no raw caller input ever reaches the file.
  vals="$(JELLYBY_SYS_CLASS_NET="$SYS_CLASS_NET" python3 - "$iface" "$mode" "$addr" "$gw" "$dns" <<'PYEOF'
import ipaddress
import os
import re
import sys

iface, mode, addr, gw, dns = sys.argv[1:6]


def fail(msg):
    sys.stderr.write("netapply: %s\n" % msg)
    sys.exit(1)


if not re.fullmatch(r"[A-Za-z0-9._-]{1,15}", iface):
    fail("invalid interface name %r" % iface)
sysnet = os.environ.get("JELLYBY_SYS_CLASS_NET", "/sys/class/net")
if not os.path.isdir(os.path.join(sysnet, iface)):
    fail("interface %r does not exist" % iface)
if mode not in ("dhcp", "static"):
    fail("mode must be dhcp or static")
if mode == "static":
    try:
        ifc = ipaddress.ip_interface(addr)
    except ValueError:
        fail("address must be valid IPv4/CIDR, e.g. 192.168.1.50/24")
    net = ifc.network
    if ifc.version != 4 or net.prefixlen < 8 or net.prefixlen > 32 or "/" not in addr:
        fail("address must be IPv4 with prefix /8../32, e.g. 192.168.1.50/24")
    if net.prefixlen < 31 and ifc.ip in (net.network_address, net.broadcast_address):
        fail("address is the subnet or broadcast address, pick a host address")
    try:
        g = ipaddress.ip_address(gw)
    except ValueError:
        fail("gateway must be a valid IPv4 address")
    if g.version != 4 or g not in net:
        fail("gateway must be inside the address subnet")
    servers = [d.strip() for d in dns.split(",") if d.strip()]
    if len(servers) > 3:
        fail("dns must be up to 3 comma-separated IPv4 addresses")
    for d in servers:
        try:
            di = ipaddress.ip_address(d)
        except ValueError:
            fail("invalid dns server %r" % d)
        if di.version != 4:
            fail("dns servers must be IPv4")
    print(ifc.with_prefixlen)
    print(str(g))
    for s in servers:
        print(str(ipaddress.ip_address(s)))
else:
    print("")
    print("")
PYEOF
)"
  if [ "$mode" = "dhcp" ]; then
    addr=""; gw=""; dns=""
  else
    addr="$(printf '%s\n' "$vals" | sed -n 1p)"
    gw="$(printf '%s\n' "$vals" | sed -n 2p)"
    dns="$(printf '%s\n' "$vals" | sed -n '3,$p' | paste -sd, -)"
  fi

  dropin="$NETPLAN_DIR/99-jellyby-$iface.yaml"
  [ -d "$NETPLAN_DIR" ] || mkdir -p "$NETPLAN_DIR"
  tmp="$(mktemp "$NETPLAN_DIR/.99-jellyby-$iface.XXXXXX")"
  {
    echo "network:"
    echo "  version: 2"
    echo "  ethernets:"
    echo "    $iface:"
    if [ "$mode" = "dhcp" ]; then
      echo "      dhcp4: true"
    else
      echo "      dhcp4: false"
      echo "      addresses:"
      echo "        - $addr"
      echo "      routes:"
      echo "        - to: default"
      echo "          via: $gw"
      if [ -n "$dns" ]; then
        echo "      nameservers:"
        echo "        addresses:"
        printf '%s\n' "$dns" | tr ',' '\n' | sed 's/[[:space:]]//g' | while read -r d; do
          if [ -n "$d" ]; then
            echo "          - $d"
          fi
        done
      fi
    fi
  } > "$tmp"
  # 0600: netplan warns "Permissions ... are too open" for world-readable YAML
  # (it can hold wifi secrets), matching Armbian's own 10-*.yaml at 0600. The
  # UI no longer needs to read this file — server.py reads the live method from
  # `networkctl` instead — so root-only is both correct and warning-free.
  chmod 600 "$tmp"
  if [ "$(id -u)" -eq 0 ]; then
    chown root:root "$tmp"
  fi
  if [ -f "$dropin" ]; then
    cp -a "$dropin" "$dropin.bak.$(date +%Y%m%d-%H%M%S)"
  fi
  mv "$tmp" "$dropin"
  # Validate the generated config BEFORE applying it; never apply a config
  # that does not generate cleanly.
  $SUDO "$NETPLAN_BIN" generate
  $SUDO "$NETPLAN_BIN" apply
  echo "[netapply] OK backend=netplan iface=$iface mode=$mode dropin=$dropin"
  echo "applied $mode on $iface (netplan)"
  exit 0
fi

NMCLI=/usr/bin/nmcli
if [ "$(id -u)" -eq 0 ]; then
  SUDO=""
else
  SUDO="sudo -n"
fi

iface="$1"
mode="$2"
shift 2

con=$($NMCLI -t -f NAME,DEVICE connection show --active | awk -F: -v d="$iface" '$2 == d {print $1; exit}')
if [ -z "$con" ]; then
  # no active profile for this device: create one for ethernet; wifi needs an
  # existing profile (SSID/password) — set it up once with nmtui over SSH.
  if [ "$(cat "/sys/class/net/$iface/type" 2>/dev/null)" = "1" ]; then
    $SUDO $NMCLI connection add type ethernet ifname "$iface" con-name "jellyby-$iface" autoconnect yes
    con="jellyby-$iface"
  else
    echo "no active connection on $iface and it is not ethernet; create a wifi profile first (nmtui)" >&2
    exit 2
  fi
fi

if [ "$mode" = "dhcp" ]; then
  $SUDO $NMCLI connection modify "$con" ipv4.method auto ipv4.addresses "" ipv4.gateway "" ipv4.dns ""
else
  addr="$1"
  gw="$2"
  dns="${3:-}"
  $SUDO $NMCLI connection modify "$con" ipv4.method manual ipv4.addresses "$addr" ipv4.gateway "$gw" ipv4.dns "$dns"
fi

$SUDO $NMCLI connection up "$con"
$SUDO $NMCLI device reapply "$iface" 2>/dev/null || true
echo "[netapply] OK backend=nmcli iface=$iface mode=$mode connection=$con"
echo "applied $mode on $iface (connection $con)"
