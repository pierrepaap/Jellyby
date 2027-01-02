#!/usr/bin/env python3
"""Jellyby launcher server.

Serves the kiosk UI from /opt/jellyby/www and a small API on 127.0.0.1:8901:
  GET  /                 -> launcher page
  GET  /static/<file>    -> static assets
  GET  /api/config       -> current app list (/etc/jellyby/apps.json)
  POST /api/config       -> replace app list (typed entries, see validate_apps)
  GET  /api/status       -> systemd state of the Jellyby services + release version
  POST /api/launch       -> {"name": ...} launch an app (mpv tile -> native MPV on
                            the Wayland compositor via play.sh; browser tile or
                            mpv fallback -> caller opens the browser tab)
  GET  /api/network      -> current network state (nmcli on pi4, ip/netplan on zero3)
  POST /api/network      -> apply dhcp|static config via netapply.sh
                            (sudo nmcli on pi4, sudo netplan on zero3)
  GET  /api/media/libraries?app=<name>   -> media libraries of a jellyfin/emby app
  GET  /api/media/items?app=<name>&parent=<id>[&type=..&series=..]
                                          -> children (folders, seasons, episodes)
  GET  /api/media/resume?app=<name>      -> continue-watching items
  GET  /api/media/home?app=<name>        -> native-style home sections
                            (Continue Watching, Next Up, Latest in <lib>, Libraries)
  GET  /api/media/poster?app=<name>&item=<id> -> poster image bytes (token stays server-side)
  POST /api/media/play    -> {"app":..., "item":...} resolve a direct stream URL
                            and launch system mpv via play.sh (browser fallback)
  POST /api/media/played  -> {"app":..., "item":..., "played": true|false} toggle
                            the item's Played flag on the jellyfin/emby server
                            (POST/DELETE /Users/{userId}/PlayedItems/{itemId})
  POST /api/system/reboot
  POST /api/system/poweroff

The API binds to localhost only; the kiosk browser is the only client.
Python 3 standard library only.
"""
import ipaddress
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from mediaclient import MediaClient, MediaError

HOST = os.environ.get("JELLYBY_HOST", "127.0.0.1")
PORT = int(os.environ.get("JELLYBY_PORT", "8901"))
WWW_DIR = os.environ.get("JELLYBY_WWW_DIR", "/opt/jellyby/www")
CONFIG_PATH = os.environ.get("JELLYBY_CONFIG", "/etc/jellyby/apps.json")
PLAYERS_PATH = os.environ.get("JELLYBY_PLAYERS", "/etc/jellyby/players.json")
PLAY_SH = os.environ.get("JELLYBY_PLAY_SH", "/opt/jellyby/play.sh")
NETAPPLY_SH = "/opt/jellyby/netapply.sh"
# Board marker written by setup.sh (pi4|zero3) — the same file kiosk.sh and
# netapply.sh read. Decides the network backend: pi4 = NetworkManager/nmcli,
# zero3 = netplan/systemd-networkd.
BOARD_PATH = os.environ.get("JELLYBY_BOARD_FILE", "/etc/jellyby/board")
# Build/release stamp written by setup.sh (release tag in CI, else the short
# commit or "dev"). Read lazily so an unstamped dev checkout just shows "dev".
VERSION_PATH = os.environ.get("JELLYBY_VERSION_FILE", "/etc/jellyby/version")

# Separate subtitle files of the title being played (see write_mpv_include).
SUBS_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir(),
                        "jellyby-subs")

# netplan drop-in written by netapply.sh on zero3 (checked for "method").
NETPLAN_DROPIN = os.environ.get("JELLYBY_NETPLAN_DIR", "/etc/netplan") + "/99-jellyby-{iface}.yaml"
# zero3 state sources (env-overridable for tests; /etc/netplan on the board)
SYS_CLASS_NET = os.environ.get("JELLYBY_SYS_CLASS_NET", "/sys/class/net")
RESOLV_CONF = os.environ.get("JELLYBY_RESOLV_CONF", "/etc/resolv.conf")


def read_board():
    try:
        with open(BOARD_PATH, "r") as f:
            return f.read().strip()
    except Exception:
        return ""


def write_mpv_include(client, extras):
    """Turn resolve_stream() extras into a 0600 mpv include file (its URLs carry
    the api_key, so they must not be on mpv's command line). "" if not needed."""
    lines = []
    fetched = []
    for n, (label, url) in enumerate(extras["subs"], 1):
        data = client.fetch_text(url)
        if not data:
            log("WARN", f"separate subtitle {n} unavailable or empty; skipping it")
            continue
        fetched.append((n, label, data))
    if extras["tracks"] or fetched:
        # Kept until the next playback: mpv opens them while starting.
        shutil.rmtree(SUBS_DIR, ignore_errors=True)
        os.makedirs(SUBS_DIR, mode=0o700)
        sid = extras["sid"]
        available = {n for n, _, _ in fetched}
        failed = [n for n in range(1, len(extras["subs"]) + 1)
                  if n not in available]
        if isinstance(sid, int) and failed:
            # Direct play: embedded tracks, then separate files. Transcode:
            # separate files, then the original's embedded tracks.
            if extras["tracks"]:
                if sid <= len(extras["subs"]):
                    sid = (sid - sum(n < sid for n in failed)
                           if sid in available else "no")
                else:
                    sid -= len(failed)
            else:
                embedded = extras.get("embedded_subs")
                if embedded is None and sid <= len(extras["subs"]):
                    # With no track split, only the all-separate case is
                    # unambiguous; do not guess for an embedded selection.
                    embedded = 0
                if embedded is None:
                    # Old callers did not supply the direct-play track split;
                    # do not risk selecting a different track after a failure.
                    sid = "no"
                elif sid > embedded:
                    n = sid - embedded
                    sid = (sid - sum(x < n for x in failed)
                           if n in available else "no")
        for n, label, data in fetched:
            path = os.path.join(SUBS_DIR, f"{label} {n}.srt")
            with open(path, "wb") as f:
                f.write(data)
            lines.append(f'sub-files-append="{path}"')
        if extras["tracks"]:
            lines.append(f'external-files-append="{extras["tracks"]}"')
        if sid is not None:
            lines.append(f"sid={sid}")
    if not lines:
        return ""
    with tempfile.NamedTemporaryFile("w", prefix="jellyby-mpv.", suffix=".conf",
                                     delete=False, encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")   # NamedTemporaryFile creates 0600
        return f.name


def remove_files(*paths):
    """Delete temp files holding an api_key when playback did not start."""
    for path in paths:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def read_version():
    try:
        with open(VERSION_PATH, "r") as f:
            v = f.read().strip()
        return v or "dev"
    except Exception:
        return "dev"
MAX_APPS = 24
MAX_BODY = 65536
URL_RE = re.compile(r"^https?://[^\s]+$", re.IGNORECASE)
IFACE_RE = re.compile(r"^[A-Za-z0-9._-]{1,15}$")
APP_TYPES = ("mpv", "browser")
APP_SERVERS = ("jellyfin", "emby", "plex", "url")
MPV_SERVERS = ("jellyfin", "emby")  # only these have a stdlib-resolvable stream API
SERVICES = ("readsb", "cec-kbd", "jellyby-web", "jellyby-wayland")
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def log(level, msg):
    """Journal-friendly tagged log line (component [web]); stderr -> journald."""
    sys.stderr.write(f"[web] {level} {msg}\n")
    sys.stderr.flush()


def load_apps():
    """Load apps.json, normalising legacy {name,url} entries to typed ones."""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("apps"), list):
            return {"apps": [normalize_app(a) for a in data["apps"]]}
    except (OSError, ValueError) as e:
        log("WARN", f"load_apps failed: {e!r} (using empty app list)")
    return {"apps": []}


def normalize_app(app):
    if not isinstance(app, dict):
        return {"name": "", "type": "browser", "server": "url", "url": "", "item": ""}
    return {
        "name": str(app.get("name", "")),
        "type": app.get("type", "browser") if app.get("type", "browser") in APP_TYPES else "browser",
        "server": app.get("server", "url") if app.get("server", "url") in APP_SERVERS else "url",
        "url": str(app.get("url", "")),
        "item": str(app.get("item", ""))[:64],
    }


def validate_apps(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("apps"), list):
        raise ValueError("payload must be {\"apps\": [...]}")
    apps = payload["apps"]
    if len(apps) > MAX_APPS:
        raise ValueError(f"too many apps (max {MAX_APPS})")
    out = []
    for app in apps:
        if not isinstance(app, dict):
            raise ValueError("each app must be an object with name and url")
        name = str(app.get("name", "")).strip()
        url = str(app.get("url", "")).strip()
        atype = app.get("type", "browser")
        server = app.get("server", "url")
        item = str(app.get("item", "")).strip()[:64]
        if not name or len(name) > 40:
            raise ValueError("app name must be 1-40 characters")
        if not url or len(url) > 2048 or not URL_RE.match(url):
            raise ValueError(f"invalid url for {name!r} (must start with http:// or https://)")
        if atype not in APP_TYPES:
            raise ValueError(f"invalid type for {name!r} (mpv or browser)")
        if server not in APP_SERVERS:
            raise ValueError(f"invalid server for {name!r} (jellyfin, emby, plex or url)")
        if atype == "mpv" and server not in MPV_SERVERS:
            raise ValueError(f"mpv playback for {name!r} only supports jellyfin/emby servers")
        entry = {"name": name, "type": atype, "server": server, "url": url}
        if item:
            entry["item"] = item
        out.append(entry)
    return {"apps": out}


def save_apps(apps):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(apps, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)


def load_players():
    try:
        with open(PLAYERS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("players"), dict):
            return data["players"]
    except (OSError, ValueError) as e:
        log("WARN", f"load_players failed: {e!r} (using empty/default players)")
    return {}


def save_players(players):
    """Persist players.json (tokens gained via authenticate) atomically."""
    tmp = PLAYERS_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"players": players}, f, indent=2)
        f.write("\n")
    os.replace(tmp, PLAYERS_PATH)


def media_client(app):
    """MediaClient for one mpv app; caches tokens, re-auths when stale.

    Tokens are persisted back into players.json (media:media 0600) so the
    password is only used when the token stops working. Never echo tokens.
    """
    if app.get("type") != "mpv" or app.get("server") not in ("jellyfin", "emby"):
        raise ValueError(f"app {app.get('name')!r} is not a jellyfin/emby mpv app")
    players = load_players()
    cred = players.get(app["name"], {})
    c = MediaClient(app["server"], app["url"])
    # Hand the stored credentials to the client up front so resolve_stream()
    # can re-authenticate ONCE on a transient stream pre-flight failure
    # (e.g. a 400 while the token is being rotated), no matter which branch
    # below produces the working token.
    user = str(cred.get("username", ""))
    pw = str(cred.get("password", ""))
    if user and pw:
        c.register_credentials(user, pw)
    token = str(cred.get("token", ""))
    uid = str(cred.get("user_id", ""))
    if token and uid:
        c.set_auth(token, uid)
        try:
            c.check_auth()
            return c
        except MediaError:
            c.set_auth("", "")
    if not user or not pw:
        raise ValueError(f"no credentials for {app['name']!r} "
                         f"(set username/password in {PLAYERS_PATH} over SSH)")
    token, uid = c.authenticate(user, pw)
    cred["token"] = token
    cred["user_id"] = uid
    players[app["name"]] = cred
    try:
        save_players(players)
    except OSError as e:
        log("ERROR", f"save_players failed: {e!r} (token not persisted, lost on restart)")
    return c


def find_app(name):
    return next((a for a in load_apps()["apps"] if a["name"] == name), None)


def service_status():
    status = {}
    for svc in SERVICES:
        try:
            r = subprocess.run(
                ["systemctl", "is-active", svc],
                capture_output=True, text=True, timeout=5,
            )
            status[svc] = (r.stdout or "unknown").strip()
        except Exception:
            status[svc] = "unknown"
    return status


def _resolvectl_dns(iface):
    """Live DNS servers from systemd-resolved. iface=None -> global/default;
    otherwise the per-link servers. Returns a list of IPv4 strings (loopback
    stub addresses filtered by the caller). Empty list if resolvectl is absent
    or fails (e.g. in unit tests, where it falls back to resolv.conf)."""
    cmd = ["resolvectl", "dns"]
    if iface:
        cmd.append(iface)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    servers = []
    for line in (r.stdout or "").splitlines():
        # `resolvectl dns` prints e.g. "Link 2 (end1): 192.168.178.1" or, with
        # an explicit iface, just "192.168.178.1 fd0b::...". Take the tokens
        # after any trailing "):" and keep only IPv4 literals.
        part = line.split("):", 1)[1] if "):" in line else line
        for tok in part.replace(",", " ").split():
            try:
                ip = ipaddress.ip_address(tok)
            except ValueError:
                continue
            if ip.version == 4:
                servers.append(str(ip))
    return servers


def _networkctl_method(iface):
    """Live method from systemd-networkd via `networkctl` (media-readable, no
    root needed). Returns "manual" if the iface has a static IPv4 address,
    "auto" if its IPv4 address comes from DHCP, or None if networkctl is
    unavailable / gives no usable answer (caller then falls back).
    """
    try:
        r = subprocess.run(
            ["networkctl", "--json=short", "status", iface],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout:
        return None
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return None
    # Addresses carry a ConfigSource: "static", "DHCPv4", "DHCPv6", "foreign"...
    # Decide from the IPv4 address source (Family 2 = AF_INET).
    for addr in data.get("Addresses", []):
        if addr.get("Family") != 2:
            continue
        src = (addr.get("ConfigSource") or "").lower()
        if src == "static":
            return "manual"
        if src.startswith("dhcp"):
            return "auto"
    return None


def _netplan_iface_config(iface):
    """When no 99-jellyby drop-in exists, report whether some other netplan
    file configures `iface` statically. Returns (connection_filename, method).
    method is "manual" if a file sets dhcp4: false (or an explicit address) for
    this iface, else "auto". Best-effort text scan (no YAML dep); never raises.
    """
    netdir = os.path.dirname(NETPLAN_DROPIN)
    try:
        names = sorted(n for n in os.listdir(netdir) if n.endswith((".yaml", ".yml")))
    except OSError:
        return "", "auto"
    for fn in names:
        path = os.path.join(netdir, fn)
        try:
            with open(path, "r") as f:
                body = f.read()
        except OSError:
            continue
        # Cheap relevance check: the file must mention this exact iface.
        if iface not in body:
            continue
        low = body.lower()
        if ("dhcp4: false" in low or "dhcp4: no" in low) or "addresses:" in low:
            return fn, "manual"
    return "", "auto"


def network_state_zero3():
    """Read-only network state on zero3 (netplan/systemd-networkd, no
    NetworkManager). Builds the same JSON shape as the nmcli path:
    {"interfaces": [{name,type,state,connection,method,address,gateway,dns[]}]}
    from `ip -j` output, /sys/class/net, the netplan drop-in and resolv.conf.
    """
    out = {"interfaces": []}
    try:
        r = subprocess.run(["ip", "-j", "addr", "show"],
                           capture_output=True, text=True, timeout=10)
        links = json.loads(r.stdout or "[]")
    except Exception as e:
        out["error"] = str(e)
        return out
    gw_r = subprocess.run(["ip", "-j", "route", "show", "default"],
                          capture_output=True, text=True, timeout=10)
    gateway = ""
    try:
        for route in json.loads(gw_r.stdout or "[]"):
            via = route.get("gateway")
            if via:
                gateway = via
                break
    except Exception:
        pass
    # DNS: /etc/resolv.conf on a systemd-resolved box is the STUB resolver
    # (nameserver 127.0.0.53) — it never shows the real upstream DNS, so the UI
    # used to display/apply 127.0.0.53 instead of the actual resolver. Ask
    # systemd-resolved for the live per-link DNS first; fall back to
    # /etc/resolv.conf but drop loopback stub addresses so a stub-only
    # resolv.conf yields [] rather than a bogus 127.x value.
    global_dns = _resolvectl_dns(None)

    def dns_for(name):
        servers = _resolvectl_dns(name) or global_dns
        if not servers:
            try:
                with open(RESOLV_CONF, "r") as f:
                    servers = [l.split()[1] for l in f
                               if l.startswith("nameserver ") and len(l.split()) > 1]
            except OSError:
                servers = []
        out = []
        for s in servers:
            try:
                ip = ipaddress.ip_address(s)
            except ValueError:
                continue
            if ip.is_loopback:
                continue
            out.append(s)
        return out
    for link in links:
        name = link.get("ifname", "")
        if not name or name == "lo":
            continue
        iface = {"name": name, "type": "ethernet", "state": link.get("operstate", ""),
                 "connection": "", "method": "", "address": "", "gateway": "",
                 "dns": []}
        try:
            with open(os.path.join(SYS_CLASS_NET, name, "type")) as f:
                # 1 = ethernet (ARPHRD_ETHER); anything else -> "other"
                iface["type"] = "ethernet" if f.read().strip() == "1" else "other"
        except OSError:
            pass
        for a in link.get("addr_info", []):
            if a.get("family") == "inet" and a.get("local"):
                iface["address"] = f"{a['local']}/{a.get('prefixlen', '')}"
                break
        iface["gateway"] = gateway
        iface["dns"] = dns_for(name)
        # method/connection: report whether the live config is static or DHCP.
        # The netplan YAML is root-only (0600) but jellyby-web runs as the
        # unprivileged `media` user, so ask systemd-networkd (media-readable)
        # via `networkctl` which reports the authoritative ConfigSource. Fall
        # back to our own 0644 drop-in name / a netplan-dir scan only if
        # networkctl is unavailable (e.g. in unit tests).
        method = _networkctl_method(name)
        dropin = NETPLAN_DROPIN.format(iface=name)
        if os.path.exists(dropin):
            iface["connection"] = os.path.basename(dropin)
            if method is None:
                try:
                    with open(dropin, "r") as f:
                        body = f.read()
                    method = "auto" if "dhcp4: true" in body else "manual"
                except OSError:
                    method = "manual"
        else:
            conn, scan_method = _netplan_iface_config(name)
            iface["connection"] = conn
            if method is None:
                method = scan_method
        iface["method"] = method or "auto"
        out["interfaces"].append(iface)
    return out


def network_state():
    """Read-only network state. Backend chosen from /etc/jellyby/board:
    zero3 -> netplan/systemd-networkd (no nmcli on that board), else
    NetworkManager (nmcli needs no root for this)."""
    if read_board() == "zero3":
        return network_state_zero3()
    out = {"interfaces": []}
    try:
        r = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"],
            capture_output=True, text=True, timeout=10,
        )
        for line in r.stdout.splitlines():
            parts = line.split(":")
            if len(parts) < 4 or parts[0] in ("", "lo"):
                continue
            dev, dtype, dstate, con = parts[0], parts[1], parts[2], parts[3] or ""
            iface = {"name": dev, "type": dtype, "state": dstate, "connection": con,
                     "method": "", "address": "", "gateway": "", "dns": []}
            try:
                d = subprocess.run(
                    ["nmcli", "-t", "-f", "IP4.ADDRESS,IP4.GATEWAY,IP4.DNS", "device", "show", dev],
                    capture_output=True, text=True, timeout=10,
                )
                for l in d.stdout.splitlines():
                    k, _, v = l.partition(":")
                    if k == "IP4.ADDRESS" and v:
                        iface["address"] = v.split(",")[0]
                    elif k == "IP4.GATEWAY" and v:
                        iface["gateway"] = v
                    elif k == "IP4.DNS" and v:
                        iface["dns"] = [x for x in v.split(",") if x]
            except Exception:
                pass
            if con:
                try:
                    m = subprocess.run(
                        ["nmcli", "-t", "-f", "ipv4.method", "connection", "show", con],
                        capture_output=True, text=True, timeout=10,
                    )
                    iface["method"] = m.stdout.strip().split(":", 1)[-1]
                except Exception:
                    pass
            out["interfaces"].append(iface)
    except Exception as e:
        out["error"] = str(e)
    return out


def validate_network(payload):
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    iface = str(payload.get("interface", "")).strip()
    mode = str(payload.get("mode", "")).strip()
    if not IFACE_RE.match(iface):
        raise ValueError("invalid interface name")
    if not os.path.isdir(os.path.join(SYS_CLASS_NET, iface)):
        raise ValueError(f"interface {iface!r} does not exist")
    if mode not in ("dhcp", "static"):
        raise ValueError("mode must be dhcp or static")
    if payload.get("confirm") is not True:
        raise ValueError("set confirm=true to apply (a wrong static config can drop SSH)")
    args = [iface, mode]
    if mode == "static":
        addr = str(payload.get("address", "")).strip()
        gw = str(payload.get("gateway", "")).strip()
        dns = payload.get("dns", [])
        try:
            # ip_interface keeps the host part (192.168.1.50/24); ip_network
            # would collapse it to the subnet address (192.168.1.0/24).
            ifc = ipaddress.ip_interface(addr)
        except ValueError:
            raise ValueError("address must be valid IPv4/CIDR, e.g. 192.168.1.50/24")
        net = ifc.network
        if ifc.version != 4 or net.prefixlen < 8 or net.prefixlen > 32 or "/" not in addr:
            raise ValueError("address must be IPv4 with prefix /8../32, e.g. 192.168.1.50/24")
        if net.prefixlen < 31 and ifc.ip in (net.network_address, net.broadcast_address):
            raise ValueError("address is the subnet or broadcast address, pick a host address")
        try:
            g = ipaddress.ip_address(gw)
        except ValueError:
            raise ValueError("gateway must be a valid IPv4 address")
        if g.version != 4 or g not in net:
            raise ValueError("gateway must be inside the address subnet")
        if not isinstance(dns, list) or len(dns) > 3:
            raise ValueError("dns must be a list of up to 3 IPv4 addresses")
        dnsout = []
        for d in dns:
            try:
                di = ipaddress.ip_address(str(d).strip())
            except ValueError:
                raise ValueError(f"invalid dns server {d!r}")
            if di.version != 4:
                raise ValueError("dns servers must be IPv4")
            dnsout.append(str(di))
        args += [ifc.with_prefixlen, str(g), ",".join(dnsout)]
    return args


class Handler(BaseHTTPRequestHandler):
    server_version = "Jellyby/1.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_cacheable(self, code, body, ctype, max_age):
        """Like _send but browser-cacheable (C2): posters are immutable per
        item id, so Chromium's HTTP cache can serve repeat renders without
        re-hitting this server at all. ETag = md5 of the body; a matching
        If-None-Match gets a bodyless 304. Only used for /api/media/poster."""
        if isinstance(body, str):
            body = body.encode("utf-8")
        etag = hashlib.md5(body).hexdigest()
        if self.headers.get("If-None-Match") == '"' + etag + '"':
            self.send_response(304)
            self.send_header("ETag", '"' + etag + '"')
            self.send_header("Cache-Control", f"public, max-age={max_age}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", f"public, max-age={max_age}")
        self.send_header("ETag", '"' + etag + '"')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode("utf-8"))

    def _serve_file(self, name):
        if "/" in name or ".." in name:
            return self._json({"error": "forbidden"}, 403)
        full = os.path.join(WWW_DIR, name)
        if not os.path.isfile(full):
            return self._json({"error": "not found"}, 404)
        ctype = STATIC_TYPES.get(os.path.splitext(name)[1].lower(), "application/octet-stream")
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype)

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return None
        return self.rfile.read(length)

    def _query(self):
        return {k: v[0] for k, v in
                urllib.parse.parse_qs(self.path.split("?", 1)[1]).items()} \
            if "?" in self.path else {}

    def _media_app(self):
        q = self._query()
        name = str(q.get("app", "")).strip()
        if not name:
            raise ValueError("missing app parameter")
        app = find_app(name)
        if app is None:
            raise LookupError(f"no app named {name!r}")
        return app

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            return self._serve_file("index.html")
        if path.startswith("/static/"):
            return self._serve_file(path[len("/static/"):])
        if path == "/api/config":
            return self._json(load_apps())
        if path == "/api/status":
            return self._json({"services": service_status(), "version": read_version()})
        if path == "/api/network":
            return self._json(network_state())
        if path == "/api/players":
            players = load_players()
            out = {}
            for name, cred in players.items():
                has = bool(str(cred.get("username", "")) and str(cred.get("password", "")))
                out[name] = {"hasCredentials": has}
            return self._json({"players": out})
        if path.startswith("/api/media/"):
            return self._do_media_get(path)
        return self._json({"error": "not found"}, 404)

    def _do_media_get(self, path):
        try:
            app = self._media_app()
            client = media_client(app)
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        except LookupError as e:
            return self._json({"error": str(e)}, 404)
        except MediaError as e:
            return self._json({"error": str(e)}, 502)
        try:
            if path == "/api/media/libraries":
                return self._json({"app": app["name"], "items": client.libraries()})
            if path == "/api/media/resume":
                return self._json({"app": app["name"], "items": client.resume()})
            if path == "/api/media/home":
                return self._json({"app": app["name"],
                                   "sections": client.home_sections()})
            if path == "/api/media/items":
                q = self._query()
                parent = str(q.get("parent", "")).strip()
                if not parent:
                    return self._json({"error": "missing parent parameter"}, 400)
                items = client.children(parent, str(q.get("type", "")),
                                        str(q.get("series", "")))
                return self._json({"app": app["name"], "items": items})
            if path == "/api/media/poster":
                q = self._query()
                item = str(q.get("item", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", item):
                    return self._json({"error": "invalid item"}, 400)
                data = client.poster(item)
                # C2: browser-cacheable poster (immutable per item id);
                # 1 h is plenty for a kiosk grid and bounds staleness.
                return self._send_cacheable(200, data, "image/jpeg", max_age=3600)
        except MediaError as e:
            return self._json({"error": str(e)}, 502)
        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        raw = self._read_body()
        if raw is None:
            return self._json({"error": "invalid or too large body"}, 400)
        if path == "/api/config":
            try:
                payload = json.loads(raw.decode("utf-8"))
                apps = validate_apps(payload)
            except (ValueError, UnicodeDecodeError) as e:
                return self._json({"error": str(e)}, 400)
            try:
                save_apps(apps)
            except OSError as e:
                return self._json({"error": f"cannot save config: {e}"}, 500)
            return self._json({"ok": True, "apps": apps["apps"]})
        if path == "/api/players":
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return self._json({"error": "invalid JSON body"}, 400)
            name = str(payload.get("name", "")).strip()
            username = str(payload.get("username", "")).strip()
            password = str(payload.get("password", ""))
            if not name or len(name) > 40:
                return self._json({"error": "app name must be 1-40 characters"}, 400)
            if len(username) > 128 or len(password) > 256:
                return self._json({"error": "username/password too long"}, 400)
            app = find_app(name)
            if app is None:
                return self._json({"error": f"no app named {name!r}"}, 404)
            if app.get("type") != "mpv" or app.get("server") not in MPV_SERVERS:
                return self._json({"error": "credentials apply only to jellyfin/emby mpv tiles"}, 400)
            players = load_players()
            cred = players.get(name, {})
            cred["username"] = username
            cred["password"] = password
            # new credentials invalidate any cached token so the next browse re-auths
            cred.pop("token", None)
            cred.pop("user_id", None)
            players[name] = cred
            try:
                save_players(players)
            except OSError as e:
                return self._json({"error": f"cannot save credentials: {e}"}, 500)
            return self._json({"ok": True, "name": name,
                               "hasCredentials": bool(username and password)})
        if path == "/api/launch":
            try:
                payload = json.loads(raw.decode("utf-8"))
                name = str(payload.get("name", "")).strip()
            except (ValueError, UnicodeDecodeError):
                return self._json({"error": "invalid JSON body"}, 400)
            app = next((a for a in load_apps()["apps"] if a["name"] == name), None)
            if app is None:
                return self._json({"error": f"no app named {name!r}"}, 404)
            if app["type"] != "mpv":
                return self._json({"ok": True, "mode": "browser", "url": app["url"]})
            # mpv tile: launch native player; browser is the graceful fallback
            try:
                r = subprocess.run(
                    [PLAY_SH, name], capture_output=True, text=True, timeout=25,
                )
            except subprocess.TimeoutExpired:
                log("WARN", f"play.sh app={name} timed out after 25s -> browser fallback")
                return self._json({"ok": True, "mode": "browser", "url": app["url"],
                                   "fallback": True, "reason": "timeout"})
            except OSError as e:
                log("ERROR", f"play.sh app={name} could not run: {e}")
                return self._json({"error": f"cannot launch player: {e}"}, 500)
            if r.returncode == 0:
                return self._json({"ok": True, "mode": "mpv"})
            _reason = (r.stderr or "").strip().splitlines()[-1] if r.stderr else "resolve failed"
            log("WARN", f"play.sh app={name} rc={r.returncode} -> browser fallback, reason={_reason}")
            return self._json({"ok": True, "mode": "browser", "url": app["url"],
                               "fallback": True,
                               "reason": _reason})
        if path == "/api/media/play":
            try:
                payload = json.loads(raw.decode("utf-8"))
                app = find_app(str(payload.get("app", "")).strip())
                if app is None:
                    return self._json({"error": "no such app"}, 404)
                item = str(payload.get("item", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", item):
                    return self._json({"error": "invalid item"}, 400)
                client = media_client(app)
                url, start_ticks, extras = client.resolve_stream(item)
            except (ValueError, UnicodeDecodeError) as e:
                return self._json({"error": str(e)}, 400)
            except MediaError as e:
                return self._json({"ok": True, "mode": "browser", "url": app["url"],
                                   "fallback": True, "reason": str(e)})
            # Hand the URL to play.sh via a 0600 file: the api_key must not
            # appear in mpv's argv (/proc/<pid>/cmdline is world-readable).
            start = int(payload.get("start", start_ticks) or 0)
            args = [PLAY_SH, app["name"], "--url-file", "PLACEHOLDER"]
            if start > 0:
                args += ["--start", str(start // 10_000_000)]
            include = write_mpv_include(client, extras)
            if include:
                args += ["--include-file", include]
            tmp_name = ""
            try:
                with tempfile.NamedTemporaryFile("w", suffix=".m3u", delete=False,
                                                 encoding="utf-8") as tf:
                    tmp_name = tf.name
                    os.chmod(tf.name, 0o600)
                    tf.write(url + "\n")
                    tf.flush()
                args[args.index("PLACEHOLDER")] = tmp_name
                r = subprocess.run(args, capture_output=True, text=True, timeout=25)
            except (subprocess.TimeoutExpired, OSError) as e:
                remove_files(tmp_name, include)
                log("WARN", f"play.sh app={app.get('name')} item={item} failed to run: {e} -> browser fallback")
                return self._json({"ok": True, "mode": "browser", "url": app["url"],
                                   "fallback": True, "reason": str(e)})
            if r.returncode != 0:
                remove_files(tmp_name, include)
                _reason = (r.stderr or "").strip().splitlines()[-1] if r.stderr else "play failed"
                log("WARN", f"play.sh app={app.get('name')} item={item} rc={r.returncode} -> browser fallback, reason={_reason}")
                return self._json({"ok": True, "mode": "browser", "url": app["url"],
                                   "fallback": True,
                                   "reason": _reason})
            return self._json({"ok": True, "mode": "mpv"})
        if path == "/api/media/played":
            # Mutation endpoint: the base _send already sets
            # Cache-Control: no-store, so the response is never cached. A
            # failed toggle answers 502 with the reason; the UI shows an
            # error toast and leaves the tile unchanged (it never flips
            # optimistically).
            try:
                payload = json.loads(raw.decode("utf-8"))
                app = find_app(str(payload.get("app", "")).strip())
                if app is None:
                    return self._json({"error": "no such app"}, 404)
                item = str(payload.get("item", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", item):
                    return self._json({"error": "invalid item"}, 400)
                played = payload.get("played")
                if not isinstance(played, bool):
                    return self._json({"error": "played must be true or false"}, 400)
                client = media_client(app)
                client.set_played(item, played)
            except (ValueError, UnicodeDecodeError) as e:
                return self._json({"error": str(e)}, 400)
            except MediaError as e:
                _app = app.get("name") if isinstance(app, dict) else "?"
                log("WARN", f"set_played app={_app} item={item} played={played} failed: {e}")
                return self._json({"error": str(e)}, 502)
            log("INFO", f"set_played app={app['name']} item={item} played={played} ok")
            return self._json({"ok": True, "item": item, "played": played})
        if path == "/api/network":
            try:
                payload = json.loads(raw.decode("utf-8"))
                args = validate_network(payload)
            except (ValueError, UnicodeDecodeError) as e:
                return self._json({"error": str(e)}, 400)
            # On pi4 netapply.sh self-escalates its individual nmcli calls with
            # `sudo -n` (sudoers scopes those subcommands), so the script itself
            # may run unprivileged. On zero3 the script WRITES the netplan YAML
            # into /etc/netplan (root-only) and runs `netplan generate/apply`,
            # so the WHOLE script must run as root. jellyby-web runs as the
            # unprivileged `media` user, so prefix the invocation with `sudo -n`
            # — /etc/sudoers.d/jellyby allows exactly `/opt/jellyby/netapply.sh *`
            # NOPASSWD (the script strictly re-validates its own argv). Without
            # this the first file op (`mktemp` in /etc/netplan) fails with
            # "Permission denied" and apply is broken on zero3.
            if read_board() == "zero3" and os.geteuid() != 0:
                cmd = ["/usr/bin/sudo", "-n", NETAPPLY_SH] + args
            else:
                cmd = [NETAPPLY_SH] + args  # pi4: nmcli calls self-sudo (sudoers)
            try:
                r = subprocess.run(
                    cmd,
                    capture_output=True, text=True, timeout=60,
                )
            except Exception as e:
                return self._json({"error": f"apply failed: {e}"}, 500)
            if r.returncode != 0:
                return self._json({"error": (r.stderr or r.stdout or "apply failed").strip()}, 500)
            return self._json({"ok": True, "output": r.stdout.strip()})
        if path in ("/api/system/reboot", "/api/system/poweroff"):
            action = "reboot" if path.endswith("reboot") else "poweroff"
            # 2026-12-12 phase-2 batch 2 (audit item #5): the old code fired
            # Popen() and immediately answered {"ok": true} without ever
            # checking the result — if sudoers denied the call (or systemctl
            # failed) the UI showed "Rebooting..." while nothing happened.
            # Now run it synchronously with a short timeout and capture
            # output; on failure answer HTTP 500 with the reason and log
            # [web] ERROR to the journal. On success keep the old behaviour.
            try:
                r = subprocess.run(
                    ["/usr/bin/sudo", "-n", "/usr/bin/systemctl", action],
                    capture_output=True, text=True, timeout=30,
                )
            except Exception as e:
                sys.stderr.write(f"[web] ERROR {action} failed to run: {e}\n")
                sys.stderr.flush()
                return self._json({"error": f"{action} failed: {e}"}, 500)
            if r.returncode != 0:
                detail = (r.stderr or r.stdout or "").strip()
                sys.stderr.write(
                    f"[web] ERROR {action} failed rc={r.returncode} stderr={detail}\n")
                sys.stderr.flush()
                return self._json(
                    {"error": f"{action} failed (rc={r.returncode}): {detail}"}, 500)
            sys.stderr.write(f"[web] {action} accepted rc=0\n")
            sys.stderr.flush()
            return self._json({"ok": True, "action": action})
        return self._json({"error": "not found"}, 404)


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    sys.stderr.write(f"Jellyby launcher listening on http://{HOST}:{PORT}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
