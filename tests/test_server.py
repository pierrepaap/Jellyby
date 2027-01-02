#!/usr/bin/env python3
"""End-to-end tests for the launcher API (files/opt/jellyby/server.py).

Runs the real server against a fake Jellyfin server, with play.sh replaced by
a stub that records how it was called. No Pi, mpv or network needed:

    python3 -m unittest discover -s tests -v
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN, UID = "tok123", "u1"
MOVIE = {"Id": "m1", "Name": "Film", "Type": "Movie", "IsFolder": False,
         "ImageTags": {"Primary": "x"}, "UserData": {"PlaybackPositionTicks": 600_000_000}}
LIBRARY = {"Id": "lib1", "Name": "Movies", "Type": "CollectionFolder", "IsFolder": True}


class FakeJellyfin(BaseHTTPRequestHandler):
    auth_calls = 0
    stream_400_once = False   # when set, the first /stream probe answers 400
    stream_always_400 = False  # when set, every /stream probe answers 400
    stream_probes = 0

    def log_message(self, *a):
        pass

    def _out(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authed(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        # Modern Jellyfin 12.x / Emby carry the session token inside the
        # Authorization header as Token="...", which mediaclient.py now sends.
        # Accept that scheme as well as the legacy X-Emby-Token / api_key forms.
        auth = self.headers.get("Authorization", "")
        if ('Token="' + TOKEN + '"') in auth:
            return True
        return self.headers.get("X-Emby-Token") == TOKEN or q.get("api_key") == [TOKEN]

    def do_POST(self):
        if self.path == "/Users/AuthenticateByName":
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            FakeJellyfin.auth_calls += 1
            if body == {"Username": "alice", "Pw": "secret"}:
                return self._out(200, {"AccessToken": TOKEN, "User": {"Id": UID}})
            return self._out(401, {})
        self._out(404, {})

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._authed():
            return self._out(401, {})
        routes = {
            f"/Users/{UID}/Views": {"Items": [LIBRARY]},
            f"/Users/{UID}/Items": {"Items": [MOVIE]},
            f"/Users/{UID}/Items/Resume": {"Items": [MOVIE]},
            f"/Users/{UID}/Items/m1": MOVIE,
        }
        if path in routes:
            return self._out(200, routes[path])
        if path == "/Videos/m1/stream":
            FakeJellyfin.stream_probes += 1
            if FakeJellyfin.stream_always_400:
                return self._out(400, {})
            if FakeJellyfin.stream_400_once and FakeJellyfin.stream_probes == 1:
                # simulate a transient 400 (token being rotated): only the
                # FIRST probe fails; after re-auth the retry must succeed.
                return self._out(400, {})
            return self._out(200, b"\x00" * 64, "video/x-matroska")
        if path == "/Items/m1/Images/Primary":
            return self._out(200, b"\xff\xd8\xff fake jpeg", "image/jpeg")
        self._out(404, {})


def serve(handler):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


class LauncherTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jf = serve(FakeJellyfin)
        jf_url = f"http://127.0.0.1:{cls.jf.server_address[1]}"
        cls.tmp = tempfile.mkdtemp(prefix="jellyby-test-")
        etc = os.path.join(cls.tmp, "etc")  # stands in for /etc/jellyby (media-owned)
        os.mkdir(etc)
        cls.apps = os.path.join(etc, "apps.json")
        cls.players = os.path.join(etc, "players.json")
        with open(cls.apps, "w") as f:
            json.dump({"apps": [
                {"name": "Jellyfin", "type": "mpv", "server": "jellyfin", "url": jf_url},
                {"name": "Plex", "type": "browser", "server": "plex", "url": "http://plex.local:32400/web"},
                {"name": "Broken", "type": "mpv", "server": "jellyfin", "url": "http://127.0.0.1:9"},
            ]}, f)
        with open(cls.players, "w") as f:
            json.dump({"players": {"Jellyfin": {"username": "alice", "password": "secret"},
                                   "Broken": {"username": "x", "password": "y"}}}, f)
        os.chmod(cls.players, 0o600)
        cls.record = os.path.join(cls.tmp, "play-record.json")
        cls.play_sh = os.path.join(cls.tmp, "play.sh")
        with open(cls.play_sh, "w") as f:
            f.write("#!/usr/bin/env python3\nimport json, sys\n"
                    "args = sys.argv[1:]\n"
                    "url = open(args[args.index('--url-file') + 1]).read().strip()\n"
                    f"json.dump({{'args': args, 'url': url}}, open({cls.record!r}, 'w'))\n")
        os.chmod(cls.play_sh, 0o755)

        os.environ.update(JELLYBY_CONFIG=cls.apps, JELLYBY_PLAYERS=cls.players,
                          JELLYBY_PLAY_SH=cls.play_sh,
                          JELLYBY_WWW_DIR=os.path.join(REPO, "files/opt/jellyby/www"))
        sys.path.insert(0, os.path.join(REPO, "files/opt/jellyby"))
        import server  # noqa: E402  (reads the env above at import)
        cls.server_mod = server
        cls.httpd = serve(server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.jf.shutdown()

    def call(self, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read()
                return r.status, (json.loads(body) if r.headers.get_content_type() == "application/json" else body)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def q(self, **kw):
        return urllib.parse.urlencode(kw)

    # --- static + config ---------------------------------------------------

    def test_ui_served(self):
        for path in ("/", "/static/app.js", "/static/style.css"):
            code, body = self.call(path)
            self.assertEqual(code, 200, path)
            self.assertTrue(body)

    def test_static_path_traversal_blocked(self):
        code, _ = self.call("/static/..%2f..%2fserver.py")
        self.assertIn(code, (403, 404))

    def test_config_roundtrip_and_validation(self):
        code, cfg = self.call("/api/config")
        self.assertEqual(code, 200)
        names = [a["name"] for a in cfg["apps"]]
        self.assertEqual(names[:2], ["Jellyfin", "Plex"])
        new = cfg["apps"] + [{"name": "Docs", "type": "browser", "server": "url", "url": "https://example.org"}]
        code, res = self.call("/api/config", {"apps": new})
        self.assertEqual(code, 200, res)
        with open(self.apps) as f:
            self.assertIn("Docs", [a["name"] for a in json.load(f)["apps"]])
        code, res = self.call("/api/config", {"apps": cfg["apps"]})  # restore
        self.assertEqual(code, 200, res)
        for bad in ({"apps": [{"name": "", "url": "http://x"}]},
                    {"apps": [{"name": "X", "url": "ftp://x"}]},
                    {"apps": [{"name": "X", "url": "http://x", "type": "mpv", "server": "plex"}]}):
            code, _ = self.call("/api/config", bad)
            self.assertEqual(code, 400, bad)

    def test_browser_launch(self):
        code, res = self.call("/api/launch", {"name": "Plex"})
        self.assertEqual((code, res["mode"]), (200, "browser"))

    # --- media browse + play ------------------------------------------------

    def test_browse_and_play(self):
        app = "Jellyfin"
        code, libs = self.call("/api/media/libraries?" + self.q(app=app))
        self.assertEqual(code, 200, libs)
        self.assertEqual(libs["items"][0]["name"], "Movies")
        code, items = self.call("/api/media/items?" + self.q(app=app, parent="lib1"))
        self.assertEqual((code, items["items"][0]["id"]), (200, "m1"))
        code, res = self.call("/api/media/resume?" + self.q(app=app))
        self.assertEqual(res["items"][0]["resume"], 600_000_000)
        code, img = self.call("/api/media/poster?" + self.q(app=app, item="m1"))
        self.assertEqual(code, 200)
        self.assertTrue(img.startswith(b"\xff\xd8"))

        code, res = self.call("/api/media/play", {"app": app, "item": "m1", "start": 600_000_000})
        self.assertEqual((code, res.get("mode")), (200, "mpv"), res)
        with open(self.record) as f:
            rec = json.load(f)
        self.assertEqual(rec["args"][0], app)
        self.assertIn("--start", rec["args"])
        self.assertEqual(rec["args"][rec["args"].index("--start") + 1], "60")
        self.assertIn("/Videos/m1/stream?static=true&api_key=" + TOKEN, rec["url"])
        self.assertNotIn(TOKEN, " ".join(rec["args"]), "api_key must not be in argv")

        # token persisted (so the password isn't needed per request), still 0600
        with open(self.players) as f:
            cred = json.load(f)["players"][app]
        self.assertEqual((cred["token"], cred["user_id"]), (TOKEN, UID))
        self.assertEqual(stat.S_IMODE(os.stat(self.players).st_mode), 0o600)
        before = FakeJellyfin.auth_calls
        self.call("/api/media/libraries?" + self.q(app=app))
        self.assertEqual(FakeJellyfin.auth_calls, before, "cached token should be reused")

    def test_play_retries_auth_once_on_transient_400(self):
        """Stage 2: a transient 400 on the first stream probe must trigger
        exactly ONE re-auth + retry, after which playback still resolves to
        mpv (no browser fallback)."""
        app = "Jellyfin"
        FakeJellyfin.stream_400_once = True
        FakeJellyfin.stream_probes = 0
        auth_before = FakeJellyfin.auth_calls
        try:
            code, res = self.call("/api/media/play", {"app": app, "item": "m1"})
            self.assertEqual((code, res.get("mode")), (200, "mpv"), res)
            self.assertEqual(FakeJellyfin.stream_probes, 2,
                             "expected exactly one retry of the stream probe")
            self.assertEqual(FakeJellyfin.auth_calls, auth_before + 1,
                             "expected exactly one re-authentication")
        finally:
            FakeJellyfin.stream_400_once = False

    def test_play_falls_back_only_after_retry_also_fails(self):
        """If the retry also fails, the API still answers with the (now
        in-app) browser-fallback payload — app.js renders it as the Jellyby
        overlay instead of navigating to the server web UI."""
        app = "Jellyfin"
        # Make EVERY stream probe fail with 400 (not just the first), so the
        # retry also fails and resolve_stream must raise -> browser fallback.
        FakeJellyfin.stream_400_once = False
        FakeJellyfin.stream_always_400 = True
        FakeJellyfin.stream_probes = 0
        try:
            code, res = self.call("/api/media/play", {"app": app, "item": "m1"})
            self.assertEqual(code, 200, res)
            self.assertEqual(res.get("mode"), "browser")
            self.assertTrue(res.get("fallback"))
            self.assertIn("url", res)
            self.assertEqual(FakeJellyfin.stream_probes, 2,
                             "probe + exactly one retry before fallback")
        finally:
            FakeJellyfin.stream_always_400 = False

    def test_mpv_include(self):
        server = sys.modules["server"]
        c = mock.Mock()
        c.fetch_text.side_effect = [b"srt", None]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(server, "SUBS_DIR", os.path.join(d, "s")):
            path = server.write_mpv_include(c, {
                "tracks": "http://srv/o?api_key=k&title=/original", "sid": 3,
                "subs": [("English", "u1"), ("French", "u2")]})
            with open(path) as f:
                lines = f.read().splitlines()
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            os.unlink(path)
            self.assertEqual(len(os.listdir(os.path.join(d, "s"))), 1)
        self.assertTrue(lines[0].endswith('/English 1.srt"'))
        self.assertEqual(lines[1:], ['external-files-append="http://srv/o?api_key=k'
                                     '&title=/original"', "sid=2"])
        self.assertEqual(server.write_mpv_include(
            c, {"tracks": "", "subs": [], "sid": None}), "")

    def test_mpv_include_skips_failed_and_empty_subtitles(self):
        server = sys.modules["server"]
        for downloads in ([None], [b""]):
            c = mock.Mock()
            c.fetch_text.side_effect = downloads
            with tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(server, "SUBS_DIR", os.path.join(d, "s")), \
                    mock.patch.object(server, "log") as log:
                path = server.write_mpv_include(c, {
                    "tracks": "", "sid": 1, "subs": [("English", "secret-url")]})
                self.assertEqual(path, "")
                self.assertFalse(os.path.exists(os.path.join(d, "s")))
                warning = log.call_args.args[1]
                self.assertNotIn("secret-url", warning)

        c = mock.Mock()
        c.fetch_text.side_effect = [None, b"french", b""]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(server, "SUBS_DIR", os.path.join(d, "s")), \
                mock.patch.object(server, "log") as log:
            path = server.write_mpv_include(c, {
                "tracks": "", "sid": 2, "embedded_subs": 0,
                "subs": [("English", "u1"), ("French", "u2"), ("Unknown language", "u3")]})
            with open(path) as f:
                lines = f.read().splitlines()
            os.unlink(path)
            self.assertEqual([n for n in os.listdir(os.path.join(d, "s"))],
                             ["French 2.srt"])
        self.assertEqual(lines, ['sub-files-append="' + os.path.join(d, "s", "French 2.srt") + '"',
                                 "sid=1"])
        self.assertEqual(log.call_count, 2)
        self.assertNotIn("u1", str(log.call_args_list))
        self.assertNotIn("u3", str(log.call_args_list))

    def test_mpv_include_never_selects_missing_subtitle(self):
        server = sys.modules["server"]
        c = mock.Mock()
        c.fetch_text.side_effect = [None, b"french"]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(server, "SUBS_DIR", os.path.join(d, "s")), \
                mock.patch.object(server, "log"):
            path = server.write_mpv_include(c, {
                "tracks": "http://srv/original", "sid": 1,
                "subs": [("English", "u1"), ("French", "u2")]})
            with open(path) as f:
                lines = f.read().splitlines()
            os.unlink(path)
        self.assertEqual(lines[-1], "sid=no")
        self.assertNotIn("99:00:00", "\n".join(lines))

    def test_mpv_include_remaps_embedded_sid_after_failures(self):
        server = sys.modules["server"]
        c = mock.Mock()
        c.fetch_text.side_effect = [None]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(server, "SUBS_DIR", os.path.join(d, "s")), \
                mock.patch.object(server, "log"):
            path = server.write_mpv_include(c, {
                "tracks": "http://srv/original", "sid": 3, "embedded_subs": 2,
                "subs": [("English", "u1")]})
            with open(path) as f:
                lines = f.read().splitlines()
            os.unlink(path)
        self.assertEqual(lines[-1], "sid=2")

        c.fetch_text.side_effect = [None, b"french"]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(server, "SUBS_DIR", os.path.join(d, "s")), \
                mock.patch.object(server, "log"):
            path = server.write_mpv_include(c, {
                "tracks": "", "sid": 1, "embedded_subs": 1,
                "subs": [("English", "u1"), ("French", "u2")]})
            with open(path) as f:
                lines = f.read().splitlines()
            os.unlink(path)
        self.assertEqual(lines[-1], "sid=1")

    def test_unreachable_server_reports_error(self):
        code, res = self.call("/api/media/libraries?" + self.q(app="Broken"))
        self.assertEqual(code, 502)
        self.assertIn("error", res)

    def test_media_input_validation(self):
        self.assertEqual(self.call("/api/media/libraries?" + self.q(app="Nope"))[0], 404)
        self.assertEqual(self.call("/api/media/libraries?" + self.q(app="Plex"))[0], 400)
        self.assertEqual(self.call("/api/media/poster?" + self.q(app="Jellyfin", item="../x"))[0], 400)
        self.assertEqual(self.call("/api/media/play", {"app": "Jellyfin", "item": "a b"})[0], 400)

    # --- network validation (never reaches nmcli here) ----------------------

    def test_network_validation(self):
        v = self.server_mod.validate_network
        with mock.patch.object(self.server_mod, "SYS_CLASS_NET", "/sys/class/net"):
            iface = sorted(os.listdir("/sys/class/net"))[0]
            self.assertEqual(v({"interface": iface, "mode": "dhcp", "confirm": True}), [iface, "dhcp"])
            ok = v({"interface": iface, "mode": "static", "confirm": True,
                    "address": "192.168.1.50/24", "gateway": "192.168.1.1", "dns": ["1.1.1.1"]})
            self.assertEqual(ok, [iface, "static", "192.168.1.50/24", "192.168.1.1", "1.1.1.1"])
            for bad in ({"interface": iface, "mode": "dhcp"},  # no confirm
                        {"interface": "eth0; rm -rf /", "mode": "dhcp", "confirm": True},
                        {"interface": iface, "mode": "static", "confirm": True,
                         "address": "192.168.1.50/24", "gateway": "10.0.0.1", "dns": []},
                        {"interface": iface, "mode": "static", "confirm": True,
                         "address": "192.168.1.0/24", "gateway": "192.168.1.1", "dns": []},
                        {"interface": iface, "mode": "static", "confirm": True,
                         "address": "192.168.1.50", "gateway": "192.168.1.1", "dns": []}):
                with self.assertRaises(ValueError):
                    v(bad)

    # --- apply invocation: zero3 must escalate the whole script -------------

    def test_apply_zero3_prefixes_sudo(self):
        # Bug 1: jellyby-web runs as unprivileged `media`; on zero3 netapply.sh
        # writes /etc/netplan (root-only) so the WHOLE script must run as root.
        # The POST handler must invoke `sudo -n /opt/jellyby/netapply.sh ...`.
        iface = sorted(os.listdir("/sys/class/net"))[0]
        captured = {}

        def fake_run(cmd, **kw):
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "applied", "")

        with mock.patch.object(self.server_mod, "read_board", return_value="zero3"), \
                mock.patch.object(self.server_mod.os, "geteuid", return_value=1000), \
                mock.patch.object(self.server_mod, "SYS_CLASS_NET", "/sys/class/net"), \
                mock.patch.object(self.server_mod.subprocess, "run", side_effect=fake_run):
            code, res = self.call("/api/network",
                                  {"interface": iface, "mode": "dhcp", "confirm": True})
        self.assertEqual(code, 200, res)
        self.assertEqual(captured["cmd"][:3],
                         ["/usr/bin/sudo", "-n", self.server_mod.NETAPPLY_SH])
        self.assertEqual(captured["cmd"][3:], [iface, "dhcp"])

    def test_apply_pi4_no_sudo_prefix(self):
        # pi4: the script self-sudoes its nmcli calls, so it is invoked directly
        # (no outer sudo) and must not regress.
        iface = sorted(os.listdir("/sys/class/net"))[0]
        captured = {}

        def fake_run(cmd, **kw):
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(cmd, 0, "applied", "")

        with mock.patch.object(self.server_mod, "read_board", return_value="pi4"), \
                mock.patch.object(self.server_mod, "SYS_CLASS_NET", "/sys/class/net"), \
                mock.patch.object(self.server_mod.subprocess, "run", side_effect=fake_run):
            code, res = self.call("/api/network",
                                  {"interface": iface, "mode": "dhcp", "confirm": True})
        self.assertEqual(code, 200, res)
        self.assertEqual(captured["cmd"][0], self.server_mod.NETAPPLY_SH)
        self.assertNotIn("/usr/bin/sudo", captured["cmd"])

    # --- credentials (/api/players) ----------------------------------------

    def test_players_credentials_flow(self):
        # status never leaks the password/token, only a boolean
        code, res = self.call("/api/players")
        self.assertEqual(code, 200, res)
        self.assertTrue(res["players"]["Jellyfin"]["hasCredentials"])
        self.assertEqual(set(res["players"]["Jellyfin"].keys()), {"hasCredentials"})

        # set credentials on a jellyfin mpv tile via the API (no SSH)
        code, res = self.call("/api/players",
                              {"name": "Jellyfin", "username": "bob", "password": "pw2"})
        self.assertEqual(code, 200, res)
        self.assertTrue(res["hasCredentials"])

        # persisted server-side at 0600, password present on disk only
        self.assertEqual(stat.S_IMODE(os.stat(self.players).st_mode), 0o600)
        with open(self.players) as f:
            disk = json.load(f)["players"]["Jellyfin"]
        self.assertEqual(disk["username"], "bob")
        self.assertEqual(disk["password"], "pw2")
        # new credentials invalidate any cached token
        self.assertNotIn("token", disk)

        # rejected: credentials on a browser (non jellyfin/emby) tile
        code, _ = self.call("/api/players",
                            {"name": "Plex", "username": "x", "password": "y"})
        self.assertEqual(code, 400)
        # rejected: unknown tile
        code, _ = self.call("/api/players",
                            {"name": "Nope", "username": "x", "password": "y"})
        self.assertEqual(code, 404)


class Zero3NetworkStateTest(unittest.TestCase):
    """zero3 backend: network_state() must parse `ip -j` JSON + drop-in into the
    same shape as the nmcli path, without ever calling nmcli."""

    IP_ADDR = json.dumps([
        {"ifindex": 1, "ifname": "lo", "operstate": "UNKNOWN",
         "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8}]},
        {"ifindex": 2, "ifname": "end1", "operstate": "UP",
         "addr_info": [{"family": "inet", "local": "192.168.1.50", "prefixlen": 24}]},
        {"ifindex": 3, "ifname": "wlan0", "operstate": "DOWN", "addr_info": []},
    ])
    IP_ROUTE = json.dumps([
        {"dst": "default", "gateway": "192.168.1.1", "dev": "end1"},
    ])

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jellyby-zero3-")
        self.sysnet = os.path.join(self.tmp, "sysnet")
        os.makedirs(os.path.join(self.sysnet, "end1"))
        with open(os.path.join(self.sysnet, "end1", "type"), "w") as f:
            f.write("1\n")
        os.makedirs(os.path.join(self.sysnet, "wlan0"))
        with open(os.path.join(self.sysnet, "wlan0", "type"), "w") as f:
            f.write("1\n")
        self.netplan = os.path.join(self.tmp, "netplan")
        os.makedirs(self.netplan)
        self.resolv = os.path.join(self.tmp, "resolv.conf")
        with open(self.resolv, "w") as f:
            f.write("# stub\nnameserver 192.168.1.1\nnameserver 1.1.1.1\n")
        sys.path.insert(0, os.path.join(REPO, "files/opt/jellyby"))
        import server
        self.server_mod = server
        self.env = {
            "JELLYBY_SYS_CLASS_NET": self.sysnet,
            "JELLYBY_NETPLAN_DIR": self.netplan,
            "JELLYBY_RESOLV_CONF": self.resolv,
        }

    def run_state(self, dropin=None):
        if dropin is not None:
            with open(os.path.join(self.netplan, "99-jellyby-end1.yaml"), "w") as f:
                f.write(dropin)
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            r = subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["ip", "-j", "addr"]:
                r.stdout = self.IP_ADDR
            elif cmd[:3] == ["ip", "-j", "route"]:
                r.stdout = self.IP_ROUTE
            return r

        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(self.server_mod, "SYS_CLASS_NET", self.sysnet), \
                mock.patch.object(self.server_mod, "NETPLAN_DROPIN",
                                  os.path.join(self.netplan, "99-jellyby-{iface}.yaml")), \
                mock.patch.object(self.server_mod, "RESOLV_CONF", self.resolv), \
                mock.patch.object(self.server_mod.subprocess, "run", side_effect=fake_run):
            out = self.server_mod.network_state_zero3()
        for c in calls:
            self.assertNotIn("nmcli", c[0], "zero3 path must not call nmcli")
        return out

    def test_parses_ip_json_into_nmcli_shape(self):
        out = self.run_state()
        ifaces = {i["name"]: i for i in out["interfaces"]}
        self.assertEqual(set(ifaces), {"end1", "wlan0"}, "lo must be skipped")
        end1 = ifaces["end1"]
        self.assertEqual(end1["type"], "ethernet")
        self.assertEqual(end1["state"], "UP")
        self.assertEqual(end1["address"], "192.168.1.50/24")
        self.assertEqual(end1["gateway"], "192.168.1.1")
        self.assertEqual(end1["dns"], ["192.168.1.1", "1.1.1.1"])
        # no drop-in -> dhcp ("auto"), no connection file
        self.assertEqual(end1["method"], "auto")
        self.assertEqual(end1["connection"], "")
        # keys match the nmcli branch exactly
        self.assertEqual(set(end1.keys()),
                         {"name", "type", "state", "connection", "method",
                          "address", "gateway", "dns"})
        self.assertEqual(ifaces["wlan0"]["address"], "")
        self.assertEqual(ifaces["wlan0"]["state"], "DOWN")

    def test_dropin_sets_method_and_connection(self):
        static = "network:\n  version: 2\n  ethernets:\n    end1:\n      dhcp4: false\n"
        out = self.run_state(dropin=static)
        end1 = {i["name"]: i for i in out["interfaces"]}["end1"]
        self.assertEqual(end1["method"], "manual")
        self.assertEqual(end1["connection"], "99-jellyby-end1.yaml")
        dhcp = "network:\n  version: 2\n  ethernets:\n    end1:\n      dhcp4: true\n"
        out = self.run_state(dropin=dhcp)
        end1 = {i["name"]: i for i in out["interfaces"]}["end1"]
        self.assertEqual(end1["method"], "auto")
        self.assertEqual(end1["connection"], "99-jellyby-end1.yaml")

    def test_dns_from_resolvectl_preferred_over_resolv_conf(self):
        # Bug 2: /etc/resolv.conf is the systemd-resolved STUB (127.0.0.53); the
        # real resolver must come from `resolvectl dns <iface>`.
        with open(self.resolv, "w") as f:
            f.write("# stub\nnameserver 127.0.0.53\n")
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            r = subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["ip", "-j", "addr"]:
                r.stdout = self.IP_ADDR
            elif cmd[:3] == ["ip", "-j", "route"]:
                r.stdout = self.IP_ROUTE
            elif cmd[:2] == ["resolvectl", "dns"]:
                # per-link query for end1 returns the real LAN resolver
                if len(cmd) > 2 and cmd[2] == "end1":
                    r.stdout = "192.168.178.1 fd0b::1\n"
                else:
                    r.stdout = ""
            return r

        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(self.server_mod, "SYS_CLASS_NET", self.sysnet), \
                mock.patch.object(self.server_mod, "NETPLAN_DROPIN",
                                  os.path.join(self.netplan, "99-jellyby-{iface}.yaml")), \
                mock.patch.object(self.server_mod, "RESOLV_CONF", self.resolv), \
                mock.patch.object(self.server_mod.subprocess, "run", side_effect=fake_run):
            out = self.server_mod.network_state_zero3()
        end1 = {i["name"]: i for i in out["interfaces"]}["end1"]
        # real IPv4 resolver, IPv6 dropped, stub 127.0.0.53 never shown
        self.assertEqual(end1["dns"], ["192.168.178.1"])
        self.assertNotIn("127.0.0.53", end1["dns"])

    def test_dns_resolv_conf_fallback_filters_loopback_stub(self):
        # resolvectl unavailable (empty) -> fall back to resolv.conf, but the
        # loopback stub entry must be filtered out (never surfaced to the UI).
        with open(self.resolv, "w") as f:
            f.write("nameserver 127.0.0.53\nnameserver 192.168.178.1\n")
        out = self.run_state()  # fake_run returns empty for resolvectl
        end1 = {i["name"]: i for i in out["interfaces"]}["end1"]
        self.assertEqual(end1["dns"], ["192.168.178.1"])

    def test_static_detected_from_non_jellyby_netplan_file(self):
        # Bug 2 (secondary): a hand-written/Armbian static file (not the jellyby
        # drop-in) must still make the UI report method=manual, not "auto".
        with open(os.path.join(self.netplan, "20-static-end1.yaml"), "w") as f:
            f.write("network:\n  version: 2\n  ethernets:\n    end1:\n"
                    "      dhcp4: no\n      addresses:\n        - 192.168.178.247/24\n")
        out = self.run_state()  # no 99-jellyby drop-in present
        end1 = {i["name"]: i for i in out["interfaces"]}["end1"]
        self.assertEqual(end1["method"], "manual")
        self.assertEqual(end1["connection"], "20-static-end1.yaml")

    def test_method_from_networkctl_static_source(self):
        # The netplan YAML is root-only; method must come from networkctl
        # (media-readable). ConfigSource "static" on the IPv4 address -> manual,
        # even with no readable drop-in.
        netctl = json.dumps({"Addresses": [
            {"Family": 2, "Address": [192, 168, 1, 50], "ConfigSource": "static"},
            {"Family": 10, "Address": [0] * 16, "ConfigSource": "DHCPv6"},
        ]})

        def fake_run(cmd, **kw):
            r = subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["ip", "-j", "addr"]:
                r.stdout = self.IP_ADDR
            elif cmd[:3] == ["ip", "-j", "route"]:
                r.stdout = self.IP_ROUTE
            elif cmd[:1] == ["networkctl"] and "end1" in cmd:
                r.stdout = netctl
            return r

        with mock.patch.dict(os.environ, self.env, clear=False), \
                mock.patch.object(self.server_mod, "SYS_CLASS_NET", self.sysnet), \
                mock.patch.object(self.server_mod, "NETPLAN_DROPIN",
                                  os.path.join(self.netplan, "99-jellyby-{iface}.yaml")), \
                mock.patch.object(self.server_mod, "RESOLV_CONF", self.resolv), \
                mock.patch.object(self.server_mod.subprocess, "run", side_effect=fake_run):
            out = self.server_mod.network_state_zero3()
        end1 = {i["name"]: i for i in out["interfaces"]}["end1"]
        self.assertEqual(end1["method"], "manual")

    def test_network_state_dispatches_on_board_marker(self):
        with tempfile.NamedTemporaryFile("w", suffix="-board", delete=False) as bf:
            bf.write("zero3\n")
            board_file = bf.name
        try:
            with mock.patch.object(self.server_mod, "BOARD_PATH", board_file), \
                    mock.patch.object(self.server_mod, "network_state_zero3",
                                      return_value={"interfaces": []}) as z, \
                    mock.patch.object(self.server_mod.subprocess, "run") as run:
                self.server_mod.network_state()
                z.assert_called_once()
                run.assert_not_called()  # must not touch nmcli on zero3
            with open(board_file, "w") as f:
                f.write("pi4\n")
            with mock.patch.object(self.server_mod, "BOARD_PATH", board_file), \
                    mock.patch.object(self.server_mod, "network_state_zero3") as z:
                self.server_mod.network_state()  # falls through to nmcli path
                z.assert_not_called()
        finally:
            os.unlink(board_file)


class NetapplyZero3Test(unittest.TestCase):
    """netapply.sh zero3 branch: bad args must exit non-zero BEFORE writing any
    file (fake board file + fake sysfs/netplan dirs; never touches the real
    /etc/netplan, never runs netplan apply)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jellyby-netapply-")
        self.board = os.path.join(self.tmp, "board")
        with open(self.board, "w") as f:
            f.write("zero3\n")
        self.sysnet = os.path.join(self.tmp, "sysnet")
        os.makedirs(os.path.join(self.sysnet, "end1"))
        self.netplan_dir = os.path.join(self.tmp, "netplan")
        os.makedirs(self.netplan_dir)
        # fake netplan that only "generates" (records the call); apply is
        # never reached unless generate is called first — we assert ordering.
        self.fakebin = os.path.join(self.tmp, "bin")
        os.makedirs(self.fakebin)
        self.calls = os.path.join(self.tmp, "calls")
        with open(os.path.join(self.fakebin, "netplan"), "w") as f:
            f.write("#!/bin/sh\necho \"$1\" >> %s\n" % self.calls)
        os.chmod(os.path.join(self.fakebin, "netplan"), 0o755)
        self.script = os.path.join(REPO, "files/opt/jellyby/netapply.sh")
        self.env = dict(os.environ)
        self.env.update({
            "JELLYBY_BOARD_FILE": self.board,
            "JELLYBY_SYS_CLASS_NET": self.sysnet,
            "JELLYBY_NETPLAN_DIR": self.netplan_dir,
            "JELLYBY_NETPLAN_BIN": os.path.join(self.fakebin, "netplan"),
            # tests run unprivileged: no sudo wrapper (script uses SUDO="" only
            # for root, so override it explicitly here)
            "JELLYBY_SUDO": "",
            "PATH": self.fakebin + ":" + self.env["PATH"],
        })

    def run_script(self, *args):
        return subprocess.run(["sh", self.script] + list(args),
                              capture_output=True, text=True, env=self.env, timeout=30)

    def test_bad_args_exit_nonzero_and_write_nothing(self):
        bad = [
            ("end1; rm -rf /", "dhcp"),                      # iface charset
            ("end1", "bogus"),                               # bad mode
            ("end1", "static", "192.168.1.50/24"),           # missing gw
            ("end1", "static", "192.168.1.50/24", "10.0.0.1"),          # gw outside subnet
            ("end1", "static", "192.168.1.0/24", "192.168.1.1"),        # network addr
            ("end1", "static", "192.168.1.255/24", "192.168.1.1"),      # broadcast
            ("end1", "static", "192.168.1.50/33", "192.168.1.1"),       # bad prefix
            ("end1", "static", "192.168.1.50", "192.168.1.1"),          # no CIDR
            ("end1", "static", "2001:db8::1/64", "2001:db8::1"),        # not IPv4
            ("end1", "static", "192.168.1.50/24", "192.168.1.1",
             "1.1.1.1,8.8.8.8,9.9.9.9,1.0.0.1"),            # >3 dns
            ("end1", "static", "192.168.1.50/24", "192.168.1.1", "bogus"),  # bad dns
            ("nope0", "dhcp"),                               # iface not in sysfs
            ("end1", "dhcp", "extra"),                       # dhcp takes no args
        ]
        for args in bad:
            r = self.run_script(*args)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertEqual(os.listdir(self.netplan_dir), [],
                             "no file may be written for bad args %r" % (args,))
        self.assertFalse(os.path.exists(self.calls), "netplan must not run for bad args")

    def test_dhcp_writes_valid_dropin_and_calls_generate_before_apply(self):
        r = self.run_script("end1", "dhcp")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("applied dhcp on end1 (netplan)", r.stdout)
        dropin = os.path.join(self.netplan_dir, "99-jellyby-end1.yaml")
        self.assertTrue(os.path.isfile(dropin))
        with open(dropin) as f:
            body = f.read()
        self.assertIn("version: 2", body)
        self.assertIn("end1:", body)
        self.assertIn("dhcp4: true", body)
        mode = stat.S_IMODE(os.stat(dropin).st_mode)
        # 0600: netplan warns about world-readable YAML; the UI reads the live
        # method from networkctl, not this file, so root-only is correct.
        self.assertEqual(mode & 0o777, 0o600)
        with open(self.calls) as f:
            order = f.read().split()
        self.assertEqual(order, ["generate", "apply"], "generate must run before apply")

    def test_static_writes_full_netplan_yaml_and_backs_up_existing(self):
        dropin = os.path.join(self.netplan_dir, "99-jellyby-end1.yaml")
        with open(dropin, "w") as f:
            f.write("network:\n  version: 2\n  ethernets:\n    end1:\n      dhcp4: true\n")
        r = self.run_script("end1", "static", "192.168.1.50/24", "192.168.1.1",
                            "1.1.1.1, 8.8.8.8")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(dropin) as f:
            body = f.read()
        self.assertIn("dhcp4: false", body)
        self.assertIn("- 192.168.1.50/24", body)
        self.assertIn("to: default", body)
        self.assertIn("via: 192.168.1.1", body)
        self.assertIn("- 1.1.1.1", body)
        self.assertIn("- 8.8.8.8", body)
        # dns values were normalized (whitespace stripped) before writing:
        # each entry appears exactly once, as a clean list item
        self.assertEqual(body.count("8.8.8.8"), 1)
        self.assertRegex(body, r"(?m)^\s+- 8\.8\.8\.8$")
        # previous drop-in backed up
        baks = [n for n in os.listdir(self.netplan_dir) if n.startswith("99-jellyby-end1.yaml.bak.")]
        self.assertEqual(len(baks), 1)
        with open(self.calls) as f:
            self.assertEqual(f.read().split(), ["generate", "apply"])

    def test_pi4_board_keeps_nmcli_path(self):
        with open(self.board, "w") as f:
            f.write("pi4\n")
        # nmcli is absent on this host -> the nmcli branch must be taken and fail
        # on nmcli, proving the zero3 branch was NOT used (no netplan file).
        r = self.run_script("end1", "dhcp")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(os.listdir(self.netplan_dir), [])
        self.assertFalse(os.path.exists(self.calls))


if __name__ == "__main__":
    unittest.main()
