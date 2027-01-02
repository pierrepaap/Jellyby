#!/usr/bin/env python3
"""Small stdlib Jellyfin/Emby client for the Jellyby launcher.

Imported by server.py; also usable standalone (resolve_stream.py wraps it).
Talks to the configured server base URL only, using urllib.request.

Auth model: username+password live in /etc/jellyby/players.json (0600,
owned by 'media'). On first use we authenticate once and keep the returned
AccessToken + UserId; the caller persists them back so the password is
only needed when the token goes stale.

Playback progress is NOT reported back to the server in v1 (TODO:
POST /Sessions/Playing{,/Progress,/Stopped} so "resume" syncs everywhere).
"""
import collections
import http.client
import json
import os
import queue
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TIMEOUT = 10
# FIX-3 (reliability over raw speed): the full-parallel C1 fan-out proved
# flaky on the TV — a slow library request that hit the per-connection socket
# timeout (10 s, shared with the pool) made that section silently come back
# empty, and a burst of simultaneous opens could drop several at once. The
# user explicitly asked for a GATE + RETRY, so the fan-out is now BOUNDED and
# every media request is retried on transient failure before giving up.
CLIENT_HDR = ('MediaBrowser Client="Jellyby", Device="jellyby-pi", '
              'DeviceId="jellyby-pi-439574", Version="1.0"')
PLAYABLE_TYPES = ("Movie", "Episode", "Video", "MusicVideo", "Audio")
# Gate: worker ceiling for the per-library "Latest in" fan-out. The old C1
# code fired one worker per library with NO cap (up to 32); the burst could
# overrun the server / the connection pool and made timeouts likelier. A
# bounded pool of 6 keeps the board+server comfortable while still cutting
# the serial chain to ~ceil(N/6) round-trips. The connection pool is sized to
# >= this ceiling so workers never stall on pool exhaustion.
HOME_FANOUT_MAX_WORKERS = 6
# Per-request reliability: each request gets its own (shorter than the pool
# default) socket timeout and is retried up to RETRY_ATTEMPTS times with a
# short linear backoff on timeout / connection errors / 5xx. 401/403 are auth
# problems — never retried here (handled by the existing re-auth path in
# resolve_stream). A transient slow answer therefore SUCCEEDS on retry
# instead of silently yielding an empty section.
REQ_TIMEOUT = 8          # seconds per attempt (socket connect+read)
RETRY_ATTEMPTS = 3       # total attempts = 1 initial + 2 retries
RETRY_BACKOFF = 0.4      # seconds; sleeps RETRY_BACKOFF * attempt between tries
POOL_SIZE = max(HOME_FANOUT_MAX_WORKERS, 8)  # >= worker ceiling + headroom
# C2: hard caps for the in-process poster cache (count + total bytes).
# ~96 posters / ~8 MB is conservative for the ~1 GB board.
POSTER_CACHE_MAX_ENTRIES = 96
POSTER_CACHE_MAX_BYTES = 8 * 1024 * 1024


def _log(level, msg):
    """Journal-friendly tagged log line (component [mediaclient]); stderr -> journald."""
    sys.stderr.write(f"[mediaclient] {level} {msg}\n")
    sys.stderr.flush()


class _ConnPool:
    """Small bounded pool of persistent keep-alive http.client connections.

    stdlib equivalent of a requests.Session connection pool (this project
    is stdlib-only; `requests` is not installed on the board): acquire()
    hands out a live pooled connection or opens a new one up to `size`,
    release() returns it for reuse, discard() closes a broken one. If all
    `size` connections are checked out, acquire() opens a temporary overflow
    connection that is closed (not pooled) on release, so parallel workers
    never serialize on the pool. Worker use is short (one request), so the
    pool drains back to idle between grid loads.
    """

    def __init__(self, host, port, use_tls, size):
        self._host = host
        self._port = port
        self._use_tls = use_tls
        self._size = max(1, size)
        self._idle = queue.LifoQueue()
        self._lock = threading.Lock()
        self._opened = 0

    def _new_conn(self):
        if self._use_tls:
            ctx = ssl.create_default_context()
            return http.client.HTTPSConnection(self._host, self._port,
                                               timeout=REQ_TIMEOUT, context=ctx)
        return http.client.HTTPConnection(self._host, self._port,
                                          timeout=REQ_TIMEOUT)

    def acquire(self):
        try:
            return self._idle.get_nowait()
        except queue.Empty:
            pass
        with self._lock:
            overflow = self._opened >= self._size
            if not overflow:
                self._opened += 1
        try:
            conn = self._new_conn()
        except Exception:
            with self._lock:
                if not overflow:
                    self._opened -= 1
            raise
        conn._pool_overflow = overflow
        return conn

    def release(self, conn):
        if getattr(conn, "_pool_overflow", False):
            self._close(conn)
            return
        self._idle.put(conn)

    def discard(self, conn):
        self._close(conn)
        with self._lock:
            if not getattr(conn, "_pool_overflow", False) and self._opened > 0:
                self._opened -= 1

    @staticmethod
    def _close(conn):
        try:
            conn.close()
        except Exception:
            pass


_POOLS = {}
_POOLS_LOCK = threading.Lock()


def _get_pool(host, port, use_tls):
    """One shared connection pool per media server (host, port, tls).

    FIX-3: pool sized to POOL_SIZE (>= HOME_FANOUT_MAX_WORKERS) so the
    bounded parallel fan-out can never fail/stall on pool exhaustion —
    overflow connections (if ever needed) are closed on release, but with
    the worker ceiling <= pool size every worker gets a pooled connection.
    """
    key = (host, port, use_tls)
    with _POOLS_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            pool = _ConnPool(host, port, use_tls, size=POOL_SIZE)
            _POOLS[key] = pool
        return pool


class _LRU:
    """Tiny bounded LRU (OrderedDict) with both an entry-count and a
    total-bytes cap, so the cache can never grow unbounded on the small
    board. Thread-safe. Evicts least-recently-used first."""

    def __init__(self, max_entries, max_bytes):
        self._d = collections.OrderedDict()
        self._bytes = 0
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            v = self._d.get(key)
            if v is not None:
                self._d.move_to_end(key)
            return v

    def put(self, key, value):
        with self._lock:
            if key in self._d:
                self._bytes -= len(self._d[key])
                del self._d[key]
            self._d[key] = value
            self._bytes += len(value)
            while self._d and (len(self._d) > self._max_entries
                                or self._bytes > self._max_bytes):
                _, old = self._d.popitem(last=False)
                self._bytes -= len(old)


_POSTER_CACHE = _LRU(POSTER_CACHE_MAX_ENTRIES, POSTER_CACHE_MAX_BYTES)


class MediaError(Exception):
    """Any failure talking to the media server (auth, HTTP, parse)."""


ITEM_FIELDS = "SeriesId,ProductionYear,CommunityRating"


def _read_board():
    """Board marker written by setup.sh ("pi4"/"zero3"), "" if unknown."""
    try:
        with open(os.environ.get("JELLYBY_BOARD_FILE", "/etc/jellyby/board")) as f:
            return f.read().strip()
    except OSError:
        return ""


def _norm_item(it):
    """Normalize a Jellyfin/Emby item to the small JSON the UI needs."""
    tags = it.get("ImageTags") or {}
    ud = it.get("UserData") or {}
    year = it.get("ProductionYear")
    try:
        year = int(year) if year is not None else None
    except (TypeError, ValueError):
        year = None
    rating = it.get("CommunityRating")
    try:
        rating = round(float(rating), 1) if rating is not None else None
    except (TypeError, ValueError):
        rating = None
    progress = ud.get("PlayedPercentage")
    try:
        progress = float(progress) if progress is not None else None
    except (TypeError, ValueError):
        progress = None
    return {
        "id": str(it.get("Id", "")),
        "name": str(it.get("Name", "")),
        "type": str(it.get("Type", "")),
        "isFolder": bool(it.get("IsFolder")),
        "series": str(it.get("SeriesName", "") or ""),
        "series_id": str(it.get("SeriesId", "") or ""),
        "poster": bool(tags.get("Primary")),
        "resume": int(ud.get("PlaybackPositionTicks", 0) or 0),
        "played": bool(ud.get("Played")),
        "year": year,
        "rating": rating,
        "progress": progress,
    }


class MediaClient:
    """Jellyfin/Emby API client for one server."""

    def __init__(self, kind, base):
        if kind not in ("jellyfin", "emby"):
            raise MediaError(f"unsupported server kind {kind!r}")
        self.kind = kind
        self.base = base.rstrip("/")
        # Emby is often served under /emby; probe both prefixes once.
        self._prefixes = ["/emby", ""] if kind == "emby" else [""]
        self._prefix = None
        self.token = ""
        self.user_id = ""
        # C1: parsed origin + shared keep-alive pool, so the serial chain of
        # API calls (libraries/resume/next_up/latest-in per library) reuses
        # pooled TCP connections instead of opening a fresh socket each time.
        u = urllib.parse.urlsplit(self.base)
        self._scheme = (u.scheme or "http").lower()
        if self._scheme not in ("http", "https"):
            raise MediaError(f"unsupported server url scheme {u.scheme!r}")
        self._host = u.hostname or ""
        self._port = u.port or (443 if self._scheme == "https" else 80)
        self._use_tls = self._scheme == "https"
        self._pool = _get_pool(self._host, self._port, self._use_tls)

    def set_auth(self, token, user_id):
        self.token = token
        self.user_id = user_id

    # ---- low level ------------------------------------------------------

    def _req(self, path, method="GET", payload=None, token=None, raw=False):
        data = None
        if token is None:
            token = self.token
        # Jellyfin 12.x / modern Emby require the standard Authorization header;
        # the session token rides inside it as Token="...", not X-Emby-Token.
        auth = CLIENT_HDR + (', Token="' + token + '"' if token else '')
        headers = {"Authorization": auth, "Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        prefixes = [self._prefix] if self._prefix else self._prefixes
        last_err = None
        for p in prefixes:
            try:
                body = self._pooled_request(p + path, method, data, headers)
                if self._prefix is None:
                    self._prefix = p
                if raw:
                    return body
                return json.loads(body.decode("utf-8")) if body else {}
            except urllib.error.HTTPError as e:
                last_err = e
                # 401/403 = auth problem: no point trying other prefixes
                if e.code in (401, 403):
                    raise MediaError(f"HTTP {e.code} from {self.kind} server")
            except Exception as e:  # noqa: BLE001 - report and try next prefix
                last_err = e
        raise MediaError(f"{self.kind} request failed: {last_err}")

    def _pooled_request(self, path, method, data, headers):
        """One HTTP request over a pooled keep-alive connection, with RETRY.

        FIX-3: each attempt runs on a pooled connection whose socket timeout
        is REQ_TIMEOUT (shorter than the old shared TIMEOUT so one slow
        answer can't hold a worker for the full 10 s). On a transient failure
        (socket timeout / connection reset / broken keep-alive / HTTP 5xx)
        the request is RETRIED up to RETRY_ATTEMPTS total attempts with a
        short linear backoff, discarding the broken connection each time. Only
        after the last attempt does it raise. 401/403 are NOT retried here
        (auth problem, handled by resolve_stream's re-auth path). http.client
        does not follow redirects; the Jellyfin/Emby API endpoints used here
        answer directly (no 3xx), so a redirect surfaces as an HTTPError like
        urllib would. The token rides only in the Authorization header — never
        in the URL or in any log line.
        """
        last_err = None
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            conn = self._pool.acquire()
            try:
                conn.request(method, path, body=data, headers=headers)
                resp = conn.getresponse()
                body = resp.read()
                status = resp.status
                if status >= 400:
                    self._pool.discard(conn)
                    err = urllib.error.HTTPError(
                        self.base + path, status, resp.reason or "",
                        resp.headers, None)
                    if status in (401, 403) or status < 500:
                        raise err  # client error: retry won't help
                    last_err = err  # 5xx: retryable
                else:
                    self._pool.release(conn)
                    return body
            except urllib.error.HTTPError:
                raise
            except Exception as e:  # timeout / reset / broken keep-alive
                self._pool.discard(conn)
                last_err = e
            if attempt < RETRY_ATTEMPTS:
                time.sleep(RETRY_BACKOFF * attempt)
        raise last_err if last_err is not None else MediaError("request failed")

    def _get_items(self, path):
        res = self._req(path)
        items = res.get("Items") or []
        return [_norm_item(i) for i in items if isinstance(i, dict) and i.get("Id")]

    # ---- auth -----------------------------------------------------------

    def authenticate(self, username, password):
        auth = self._req("/Users/AuthenticateByName", method="POST",
                         payload={"Username": username, "Pw": password},
                         token=None)
        token = str(auth.get("AccessToken", ""))
        uid = str((auth.get("User") or {}).get("Id", ""))
        if not token or not uid:
            raise MediaError("server returned no access token")
        self.set_auth(token, uid)
        return token, uid

    def check_auth(self):
        """Raise if the current token does not work anymore."""
        if not self.token or not self.user_id:
            raise MediaError("not authenticated")
        self._req(f"/Users/{self.user_id}/Views")

    # ---- browse ---------------------------------------------------------

    def libraries(self):
        res = self._req(f"/Users/{self.user_id}/Views")
        items = res.get("Items") or []
        return [_norm_item(i) for i in items if isinstance(i, dict) and i.get("Id")]

    def children(self, parent_id, parent_type="", series_id=""):
        """Children of a view/folder, or Seasons/Episodes for shows."""
        uid = self.user_id
        if parent_type == "Season" and series_id:
            return self._get_items(
                f"/Shows/{series_id}/Episodes?SeasonId={parent_id}"
                f"&UserId={uid}&Fields={ITEM_FIELDS}")
        if parent_type == "Series":
            return self._get_items(
                f"/Shows/{parent_id}/Seasons?UserId={uid}&Fields={ITEM_FIELDS}")
        return self._get_items(
            f"/Users/{uid}/Items?ParentId={parent_id}"
            f"&SortBy=SortName&SortOrder=Ascending&Fields={ITEM_FIELDS}")

    def latest(self, limit=1):
        """Most recently added playable items (used when no item is pinned)."""
        return self._get_items(
            f"/Items?UserId={self.user_id}&Recursive=true"
            f"&IncludeItemTypes=Movie,Episode&SortBy=DateCreated"
            f"&SortOrder=Descending&Limit={limit}&Fields={ITEM_FIELDS}")

    def resume(self):
        return self._get_items(
            f"/Users/{self.user_id}/Items/Resume?Limit=20&Fields={ITEM_FIELDS}")

    def latest_in(self, parent_id, limit=16):
        """Most recently added items inside one library (view).

        /Users/{uid}/Items/Latest returns a bare JSON array (not the usual
        {"Items": [...]} envelope), so normalise it directly here.
        """
        res = self._req(
            f"/Users/{self.user_id}/Items/Latest?ParentId={parent_id}"
            f"&Limit={limit}&Fields={ITEM_FIELDS}&GroupItems=true")
        if isinstance(res, list):
            return [_norm_item(i) for i in res
                    if isinstance(i, dict) and i.get("Id")]
        return []

    def next_up(self, limit=16):
        """Next episode to watch for shows already in progress."""
        return self._get_items(
            f"/Shows/NextUp?UserId={self.user_id}&Limit={limit}"
            f"&Fields={ITEM_FIELDS}")

    def home_sections(self):
        """Native-style home screen: one titled section per content area.

        Order mirrors Jellyfin/Emby's own home: Continue Watching, Next Up,
        then 'Latest <Library>' for each library, and finally a Libraries row
        so the full library grids are still one click away. Each section is
        {"title": str, "items": [...]}; empty sections are dropped by the
        caller. Failures in any one query degrade to an empty list so a single
        slow/unsupported endpoint never blanks the whole screen.
        """
        def safe(fn, label="query"):
            try:
                return fn()
            except MediaError as e:
                _log("WARN", f"{label} failed after retries: {e}")
                return []
            except Exception as e:  # noqa: BLE001 - never blank silently
                _log("WARN", f"{label} failed after retries: {e!r}")
                return []

        libs = safe(self.libraries, "libraries")
        sections = []
        resume = [it for it in safe(self.resume, "resume")
                  if not it["isFolder"] and it["resume"] > 0]
        if resume:
            sections.append({"title": "Continue Watching", "items": resume})
        nxt = safe(self.next_up, "next_up")
        if nxt:
            sections.append({"title": "Next Up", "items": nxt})
        # 'Latest in <Library>' for the libraries that hold playable media.
        # C1: fetch the per-library "Latest in" rows CONCURRENTLY instead of
        # one serial blocking call per library. Each worker's future is
        # tagged with its library INDEX and results are written into a
        # pre-sized list, so the sections are reassembled in the exact
        # library order of the old serial loop — parallelism must never
        # reorder the grid. A failed library degrades to an empty section
        # (same as the old safe()) and logs a warning; the executor is
        # created and shut down within this call, so no threads leak.
        if libs:
            # FIX-3 (gate): the per-library "Latest in" fan-out is now BOUNDED
            # to HOME_FANOUT_MAX_WORKERS (6) concurrent requests instead of one
            # worker per library with no cap — the old unbounded burst could
            # overrun the server and made per-request timeouts likelier, which
            # silently dropped sections. The connection pool is sized >=
            # this ceiling so workers never stall on pool exhaustion. Each
            # worker's future is tagged with its library INDEX and results are
            # written into a pre-sized list, so the sections are reassembled
            # in the exact library order of the old serial loop — parallelism
            # must never reorder the grid. A library whose call still FAILS
            # after retries degrades to an empty section AND is logged with a
            # WARN (so failed-vs-genuinely-empty is distinguishable in the
            # journal); the executor is created and shut down within this
            # call, so no threads leak.
            workers = max(1, min(len(libs), HOME_FANOUT_MAX_WORKERS))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(self.latest_in, lib["id"]): i
                           for i, lib in enumerate(libs)}
                results = [None] * len(libs)
                for fut in futures:
                    i = futures[fut]
                    try:
                        results[i] = fut.result()
                    except MediaError as e:
                        _log("WARN", f"latest_in lib={libs[i]['name']!r} "
                                      f"failed after retries: {e}")
                        results[i] = []
                    except Exception as e:  # noqa: BLE001 - never blank silently
                        _log("WARN", f"latest_in lib={libs[i]['name']!r} "
                                      f"failed after retries: {e!r}")
                        results[i] = []
            for lib, items in zip(libs, results):
                if not items:
                    # A library that came back EMPTY may be a transient
                    # empty-200 (or a failed-after-retries worker that was
                    # logged above) -- do ONE re-fetch of latest_in before
                    # giving up, and log so empty-after-retry is
                    # distinguishable from a genuine error in the journal.
                    # A failed re-fetch must NOT crash: swallow to empty.
                    try:
                        items = self.latest_in(lib["id"])
                    except MediaError as e:
                        _log("WARN", f"latest_in lib={lib['name']!r} "
                                      f"retry raised after retries: {e}")
                        items = []
                    except Exception as e:  # noqa: BLE001 - never blank silently
                        _log("WARN", f"latest_in lib={lib['name']!r} "
                                      f"retry raised: {e!r}")
                        items = []
                    if not items:
                        _log("WARN", f"latest_in lib={lib['name']!r} "
                                      f"empty-after-retry (upstream 0 items)")
                if items:
                    sections.append({"title": "Latest in " + lib["name"],
                                     "items": items})
        if libs:
            sections.append({"title": "Libraries", "items": libs})
        return sections

    def item(self, item_id):
        res = self._req(f"/Users/{self.user_id}/Items/{item_id}")
        return _norm_item(res)

    def set_played(self, item_id, played):
        """Toggle the item's Played flag on the server. Jellyfin and Emby
        share the same user-scoped endpoint:
          played   -> POST   /Users/{userId}/PlayedItems/{itemId}
          unplayed -> DELETE /Users/{userId}/PlayedItems/{itemId}
        userId is the authenticated session user, derived exactly like
        libraries()/resume() already do. Marking played also clears the
        resume position server-side, so the item leaves Continue Watching.
        """
        path = f"/Users/{self.user_id}/PlayedItems/{item_id}"
        if played:
            self._req(path, method="POST", payload={})
        else:
            self._req(path, method="DELETE")
        return bool(played)

    def _raw_item(self, item_id):
        """Full server item incl. MediaSources, for playback-profile decisions."""
        return self._req(
            f"/Users/{self.user_id}/Items/{item_id}?Fields={ITEM_FIELDS}")

    # ---- play -----------------------------------------------------------

    # What the board plays as-is (everything else is transcoded by the server):
    # codec -> (max width, max height, max bit depth), 4:2:0 only.
    #
    # zero3 (RK3566, jellyby-mpv hwdec=rkmpp under Wayland): MPP decodes 10-bit
    # and 4K, and the RGA filter in board-zero3.conf makes 10-bit displayable.
    # No AV1 decoder on this chip, so AV1 stays with the server. mpeg4 is
    # decoded by the CPU (see hwdec-codecs there), which is fine at its sizes.
    # Other boards keep the older conservative limits (8-bit, 1080p, SDR).
    DIRECT_ZERO3 = {
        "h264": (4096, 2304, 8), "avc": (4096, 2304, 8),
        "hevc": (4096, 2304, 10), "h265": (4096, 2304, 10),
        "vp9": (4096, 2304, 10), "vp8": (1920, 1088, 8),
        "mpeg4": (1920, 1088, 8), "mpeg2video": (1920, 1088, 8),
    }
    # HDR10/HLG/Dolby Vision also decode fine on zero3, but converting them to
    # SDR keeps its GPU near full load: a 4K HDR film reached the 85 C throttle
    # point after 4 minutes and then dropped more and more frames (2026-12-26,
    # heatsink, open case). So the server converts HDR. With better cooling, set
    # this to True to stream those files directly.
    DIRECT_HDR_ZERO3 = False
    DIRECT_DEFAULT = {c: (1920, 1080, 8) for c in
                      ("h264", "avc", "hevc", "h265", "mpeg4", "vp8")}
    # Limits of the H.264 the server is asked to produce when it transcodes.
    TRANSCODE_MAX_WIDTH = 1920
    TRANSCODE_MAX_HEIGHT = 1080

    def _primary_video_stream(self, media_source):
        for s in (media_source.get("MediaStreams") or []):
            if s.get("Type") == "Video":
                return s
        return {}

    def _board_can_direct_play(self, media_source):
        """True only if THIS board plays the source smoothly as-is."""
        zero3 = _read_board() == "zero3"
        v = self._primary_video_stream(media_source)
        limits = (self.DIRECT_ZERO3 if zero3 else self.DIRECT_DEFAULT).get(
            str(v.get("Codec") or "").lower())
        if limits is None:
            return False
        max_w, max_h, max_depth = limits
        if zero3 and v.get("IsInterlaced"):
            # The decoder deinterlaces to 50/60 fps, which the GPU cannot draw
            # without dropping frames. Let the server deinterlace instead.
            return False
        pix = str(v.get("PixelFormat") or "").lower()
        depth = int(v.get("BitDepth") or 0)
        if not depth:
            depth = 12 if "12" in pix else 10 if "10" in pix else 8
        if depth > max_depth or "422" in pix or "444" in pix:
            return False
        if int(v.get("Width") or 0) > max_w or int(v.get("Height") or 0) > max_h:
            return False
        return self._range_ok(v, zero3 and self.DIRECT_HDR_ZERO3)

    @staticmethod
    def _range_ok(v, hdr_ok):
        """SDR always; HDR10/HLG only if hdr_ok (the board tone-maps it itself).

        Dolby Vision is fine only with an HDR10/HLG/SDR base layer (profiles 7
        and 8), which is what gets shown. Profile 5 has no such layer and would
        come out green/purple, so it (and anything unclear) is transcoded.
        """
        kind = " ".join(str(v.get(k) or "") for k in (
            "VideoRange", "VideoRangeType", "ExtendedVideoType",
            "ExtendedVideoSubType")).lower().replace("_", "")
        if "dovi" in kind or "dolby" in kind or v.get("DvProfile"):
            base_layer = ("doviwith" in kind or "doviprofile7" in kind
                          or "doviprofile8" in kind)
            return hdr_ok and base_layer and "invalid" not in kind
        if "hdr" in kind or "hlg" in kind:
            return hdr_ok
        return True

    @staticmethod
    def _preferred_audio(media_source):
        """Index of the audio stream to transcode: English, then French (same
        order as alang in mpv.conf), else None = the server's default."""
        audio = [s for s in (media_source.get("MediaStreams") or [])
                 if s.get("Type") == "Audio"]
        for langs in (("eng", "en"), ("fre", "fra", "fr")):
            match = [s for s in audio
                     if str(s.get("Language") or "").lower() in langs]
            if match:
                best = next((s for s in match if s.get("IsDefault")), match[0])
                return best.get("Index")
        return None

    def _transcode_url(self, item_id, media_source_id, start_ticks,
                       audio_index=None):
        """Negotiate a server transcode to 8-bit H.264 <=1080p SDR via
        PlaybackInfo, returning an absolute HLS URL mpv can HW-decode.

        Conversion happens live while playing. We only get here for sources the
        board cannot play itself, so direct play and copying the video as-is
        are ruled out explicitly. SubtitleStreamIndex=-1: never burn subtitles
        into the picture (they come from the original file, see
        resolve_stream)."""
        profile = {"EnableDirectPlay": False, "EnableDirectStream": False,
                   "EnableTranscoding": True, "AllowVideoStreamCopy": False,
                   "DeviceProfile": {
            "MaxStreamingBitrate": 12000000,
            "MaxStaticBitrate": 12000000,
            "DirectPlayProfiles": [],
            "TranscodingProfiles": [{
                "Container": "ts", "Type": "Video", "VideoCodec": "h264",
                "AudioCodec": "aac", "Protocol": "hls",
                "Context": "Streaming", "MaxAudioChannels": "6",
                "MinSegments": 1, "BreakOnNonKeyFrames": True}],
            "CodecProfiles": [{
                "Type": "Video", "Codec": "h264", "Conditions": [
                    {"Condition": "LessThanEqual",
                     "Property": "VideoBitDepth", "Value": "8",
                     "IsRequired": True},
                    {"Condition": "LessThanEqual", "Property": "Width",
                     "Value": str(self.TRANSCODE_MAX_WIDTH), "IsRequired": True},
                    {"Condition": "LessThanEqual", "Property": "Height",
                     "Value": str(self.TRANSCODE_MAX_HEIGHT), "IsRequired": True},
                    {"Condition": "EqualsAny", "Property": "VideoRangeType",
                     "Value": "SDR", "IsRequired": False},
                    {"Condition": "NotEquals", "Property": "IsInterlaced",
                     "Value": "true", "IsRequired": False}]}],
        }}
        path = (f"/Items/{item_id}/PlaybackInfo?UserId={self.user_id}"
                f"&StartTimeTicks={start_ticks}&AutoOpenLiveStream=true"
                f"&SubtitleStreamIndex=-1&EnableDirectPlay=false"
                f"&EnableDirectStream=false&AllowVideoStreamCopy=false")
        if audio_index is not None:
            path += f"&AudioStreamIndex={audio_index}"
        if media_source_id:
            path += f"&MediaSourceId={media_source_id}"
        res = self._req(path, method="POST", payload=profile)
        for ms in (res.get("MediaSources") or []):
            tu = ms.get("TranscodingUrl")
            if tu:
                base = f"{self.base}{self._prefix or ''}"
                return (base + tu) if tu.startswith("/") else tu
        return None

    SUB_LANGS = {"eng": 0, "en": 0, "fre": 1, "fra": 1, "fr": 1}  # as slang

    def _extras(self, item_id, media_source, direct):
        """What mpv loads next to the stream:

        tracks  URL of the original file, for a transcode only: that carries
                one audio track and no subtitles, so all others are read from
                the original. (Asking the server to extract a single subtitle
                takes minutes on big files.)
        subs    [(label, url)] text subtitles stored as separate files next to
                the video; the stream never contains those.
        sid     mpv subtitle track to preselect, "no", or None = mpv decides.
                Needed because mpv does not auto-select from "tracks" and would
                prefer any separate file over a better embedded track.
        embedded_subs  direct-play only, when present: number of embedded
                subtitle tracks, used to renumber sid after a skipped download.
        """
        base = f"{self.base}{self._prefix or ''}/Videos/{item_id}"
        ms_id = str(media_source.get("Id") or item_id)
        embedded, separate = [], []
        for s in media_source.get("MediaStreams") or []:
            if s.get("Type") != "Subtitle":
                continue
            if not s.get("IsExternal"):
                embedded.append(s)
            elif s.get("IsTextSubtitleStream") and self._sub_lang(s) in (0, 1, 2):
                separate.append(s)
        separate = sorted(separate, key=self._sub_rank)[:6]
        names = ("English", "French", "Unknown language")
        subs = [(names[self._sub_lang(s)],
                 f"{base}/{ms_id}/Subtitles/{s.get('Index')}/0/Stream.srt"
                 f"?api_key={self.token}") for s in separate]
        if direct and not subs:
            return {"tracks": "", "subs": [], "sid": None}
        # mpv numbers the stream's own tracks first, then separate files, then
        # the tracks of the original file.
        order = embedded + separate if direct else separate + embedded
        wanted = [s for s in order if self._sub_lang(s) < 2]
        sid = (order.index(min(wanted, key=self._sub_rank)) + 1
               if wanted else "no")
        # mpv titles untitled tracks after the last path component of the URL:
        # end it in /original so that the api_key is never shown on screen.
        tracks = "" if direct else (
            f"{base}/stream?static=true&MediaSourceId={ms_id}"
            f"&api_key={self.token}&title=/original")
        extras = {"tracks": tracks, "subs": subs, "sid": sid}
        if direct and embedded:
            extras["embedded_subs"] = len(embedded)
        return extras

    def _sub_lang(self, s):
        """0 English, 1 French, 2 unknown, 3 any other language."""
        lang = str(s.get("Language") or "und").lower()
        lang = lang.replace("_", "-").split("-", 1)[0]
        return self.SUB_LANGS.get(lang, 2 if lang in ("und", "unk") else 3)

    def _sub_rank(self, s):
        return (self._sub_lang(s), bool(s.get("IsForced")))

    def fetch_text(self, url, limit=4_000_000):
        """Small text file (a subtitle) as bytes; None if unavailable."""
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.read(limit)
        except Exception:  # noqa: BLE001 - playback must not depend on it
            return None

    def resolve_stream(self, item_id):
        """Best playable URL for mpv on THIS board.

        Sources this board handles itself (see DIRECT_ZERO3) are
        DIRECT-PLAYED: the original file, no server load, full quality. The
        rest (HDR, AV1, interlaced, old DivX 3, ...) is negotiated as a live
        server transcode to 8-bit H.264 <=1080p SDR.

        Returns (url, start_ticks, extras). extras tells the caller what mpv
        should load next to the stream, see _extras(). Any api_key/token rides in the query string so
        mpv's plain HTTP GET is authorized; the caller keeps it out of argv.
        If probing/negotiation fails we fall back to direct-play rather than
        break playback outright.
        """
        start = 0
        media_source_id = ""
        audio_index = None
        ms = {}
        direct = True
        try:
            raw = self._raw_item(item_id)
            try:
                start = int(((raw.get("UserData") or {})
                             .get("PlaybackPositionTicks")) or 0)
            except (TypeError, ValueError):
                start = 0
            sources = raw.get("MediaSources") or []
            if sources:
                ms = sources[0]
                media_source_id = str(ms.get("Id") or "")
                direct = self._board_can_direct_play(ms)
                audio_index = self._preferred_audio(ms)
        except MediaError:
            # Could not inspect the source: keep the historic direct-play
            # behaviour so we never make a working item worse.
            direct = True

        if not direct:
            try:
                turl = self._transcode_url(item_id, media_source_id, start,
                                           audio_index)
                if turl:
                    return turl, start, self._extras(item_id, ms, False)
            except MediaError:
                pass  # fall through to direct-play as a last resort

        url = (f"{self.base}{self._prefix or ''}/Videos/{item_id}"
               f"/stream?static=true&api_key={self.token}")
        if media_source_id:
            url += f"&MediaSourceId={media_source_id}"
        err = self._probe_stream(url)
        if err is not None and self._is_retryable(err):
            # Transient server-side rejections (a 400/401 while the stored
            # token is being rotated, or a stale token) are common;
            # re-authenticate ONCE with a fresh token and retry the same
            # probe before giving up. Other errors (404 = no such item,
            # network down) are not fixed by a new token, so they fall through
            # immediately — same behaviour as before for those cases.
            try:
                self._reauth_from_credentials()
                url = (f"{self.base}{self._prefix or ''}/Videos/{item_id}"
                       f"/stream?static=true&api_key={self.token}")
                if media_source_id:
                    url += f"&MediaSourceId={media_source_id}"
                err = self._probe_stream(url)
            except MediaError:
                pass  # keep the original error for the message below
        if err is not None:
            raise MediaError(f"stream not playable: {err}")
        return url, start, self._extras(item_id, ms, True)

    @staticmethod
    def _is_retryable(err):
        """True when re-authenticating once could plausibly fix the probe:
        400/401/403 (token stale or being rotated). 404 / DNS / timeout are
        not auth problems, so no retry."""
        return any(s in err for s in ("400", "401", "403"))

    def _probe_stream(self, url):
        """GET 1 byte of the stream URL; None on success, error string on
        failure. Never raises."""
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                r.read(1)
            return None
        except Exception as e:  # noqa: BLE001
            return str(e)

    def _reauth_from_credentials(self):
        """Re-issue the access token using the username/password the caller
        registered via register_credentials(). Raises MediaError if no
        credentials are known or the server rejects them."""
        user = getattr(self, "_cred_user", "")
        pw = getattr(self, "_cred_pw", "")
        if not user or not pw:
            raise MediaError("no credentials to re-authenticate")
        self.authenticate(user, pw)

    def register_credentials(self, username, password):
        """Remember username/password so resolve_stream() can re-authenticate
        once on a transient pre-flight failure. Called by server.py."""
        self._cred_user = username
        self._cred_pw = password

    def poster(self, item_id, maxwidth=400):
        """Primary image bytes for an item (proxied; token stays server-side).

        C2: repeat renders are served from a small BOUNDED in-process LRU
        (hard caps on both entry count and total bytes, keyed by item id so
        a different item can never be served stale) instead of re-fetching
        the full JPEG from the server on every grid render. Errors are
        never cached — only successful (200) bodies go into the LRU.
        """
        key = (item_id, maxwidth)
        cached = _POSTER_CACHE.get(key)
        if cached is not None:
            return cached
        data = self._req(
            f"/Items/{item_id}/Images/Primary"
            f"?MaxWidth={maxwidth}&quality=90", raw=True)
        _POSTER_CACHE.put(key, data)
        return data
