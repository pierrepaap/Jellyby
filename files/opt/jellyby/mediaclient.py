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
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 10


def _redacted_path(url):
    """Request path only (query string / api_key stripped) for log/error text."""
    try:
        p = urllib.parse.urlsplit(url)
        return p.path or url
    except Exception:
        return url


def _log(level, msg):
    """Tagged log line ([mediaclient]); stderr -> journald via the caller."""
    sys.stderr.write(f"[mediaclient] {level} {msg}\n")
    sys.stderr.flush()
CLIENT_HDR = ('MediaBrowser Client="Jellyby", Device="jellyby-pi", '
              'DeviceId="jellyby-pi-439574", Version="1.0"')
PLAYABLE_TYPES = ("Movie", "Episode", "Video", "MusicVideo", "Audio")


class MediaError(Exception):
    """Any failure talking to the media server (auth, HTTP, parse)."""


def _norm_item(it):
    """Normalize a Jellyfin/Emby item to the small JSON the UI needs."""
    tags = it.get("ImageTags") or {}
    ud = it.get("UserData") or {}
    return {
        "id": str(it.get("Id", "")),
        "name": str(it.get("Name", "")),
        "type": str(it.get("Type", "")),
        "isFolder": bool(it.get("IsFolder")),
        "series": str(it.get("SeriesName", "") or ""),
        "series_id": str(it.get("SeriesId", "") or ""),
        "poster": bool(tags.get("Primary")),
        "resume": int(ud.get("PlaybackPositionTicks", 0) or 0),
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
                req = urllib.request.Request(self.base + p + path, data=data,
                                              headers=headers, method=method)
                with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                    body = r.read()
                if self._prefix is None:
                    self._prefix = p
                if raw:
                    return body
                return json.loads(body.decode("utf-8")) if body else {}
            except urllib.error.HTTPError as e:
                last_err = e
                # 401/403 = auth problem: no point trying other prefixes
                if e.code in (401, 403):
                    raise MediaError(
                        f"HTTP {e.code} from {self.kind} server on {_redacted_path(self.base + p + path)}")
            except Exception as e:  # noqa: BLE001 - report and try next prefix
                last_err = e
        raise MediaError(f"{self.kind} request failed on {_redacted_path(self.base + (self._prefix or '') + path)}: {last_err}")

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
                f"&UserId={uid}&Fields=SeriesId")
        if parent_type == "Series":
            return self._get_items(f"/Shows/{parent_id}/Seasons?UserId={uid}")
        return self._get_items(
            f"/Users/{uid}/Items?ParentId={parent_id}"
            f"&SortBy=SortName&SortOrder=Ascending&Fields=SeriesId")

    def latest(self, limit=1):
        """Most recently added playable items (used when no item is pinned)."""
        return self._get_items(
            f"/Items?UserId={self.user_id}&Recursive=true"
            f"&IncludeItemTypes=Movie,Episode&SortBy=DateCreated"
            f"&SortOrder=Descending&Limit={limit}")

    def resume(self):
        return self._get_items(
            f"/Users/{self.user_id}/Items/Resume?Limit=20&Fields=SeriesId")

    def latest_in(self, parent_id, limit=16):
        """Most recently added items inside one library (view).

        /Users/{uid}/Items/Latest returns a bare JSON array (not the usual
        {"Items": [...]} envelope), so normalise it directly here.
        """
        res = self._req(
            f"/Users/{self.user_id}/Items/Latest?ParentId={parent_id}"
            f"&Limit={limit}&Fields=SeriesId&GroupItems=true")
        if isinstance(res, list):
            return [_norm_item(i) for i in res
                    if isinstance(i, dict) and i.get("Id")]
        return []

    def next_up(self, limit=16):
        """Next episode to watch for shows already in progress."""
        return self._get_items(
            f"/Shows/NextUp?UserId={self.user_id}&Limit={limit}"
            f"&Fields=SeriesId")

    def home_sections(self):
        """Native-style home screen: one titled section per content area.

        Order mirrors Jellyfin/Emby's own home: Continue Watching, Next Up,
        then 'Latest <Library>' for each library, and finally a Libraries row
        so the full library grids are still one click away. Each section is
        {"title": str, "items": [...]}; empty sections are dropped by the
        caller. Failures in any one query degrade to an empty list so a single
        slow/unsupported endpoint never blanks the whole screen.
        """
        def safe(fn):
            try:
                return fn()
            except MediaError:
                return []

        libs = safe(self.libraries)
        sections = []
        resume = [it for it in safe(self.resume)
                  if not it["isFolder"] and it["resume"] > 0]
        if resume:
            sections.append({"title": "Continue Watching", "items": resume})
        nxt = safe(self.next_up)
        if nxt:
            sections.append({"title": "Next Up", "items": nxt})
        # 'Latest in <Library>' for the libraries that hold playable media.
        for lib in libs:
            items = safe(lambda lib=lib: self.latest_in(lib["id"]))
            if items:
                sections.append({"title": "Latest in " + lib["name"],
                                 "items": items})
        if libs:
            sections.append({"title": "Libraries", "items": libs})
        return sections

    def item(self, item_id):
        res = self._req(f"/Users/{self.user_id}/Items/{item_id}")
        return _norm_item(res)

    def _raw_item(self, item_id):
        """Full server item incl. MediaSources, for playback-profile decisions."""
        return self._req(
            f"/Users/{self.user_id}/Items/{item_id}?Fields=MediaSources")

    # ---- play -----------------------------------------------------------

    # The Radxa ZERO 3E (RK3566) HW decoder (Rockchip MPP via jellyby-mpv
    # rkmpp-copy) reliably HARDWARE-decodes only 8-bit H.264/HEVC up to 1080p
    # SDR. On this board the rkmpp-copy path CANNOT copy back 10-bit frames
    # ("Could not copy back hardware decoded frame") so every 10-bit HEVC file
    # -- which is most modern HEVC movies/TV -- silently falls to SOFTWARE
    # decode on the 4x A55 @ 1 GB, i.e. unwatchably slow / stalling playback
    # (the reported "insanely slow" movies). 4K and HDR make it worse. The fix
    # is to let the SERVER transcode those sources to 8-bit H.264 <=1080p SDR
    # (measured: HW-decodes at rkmpp-copy, ~10% CPU) while leaving already
    # board-friendly sources on the fast zero-cost DIRECT-PLAY path.
    HWDEC_MAX_WIDTH = 1920
    HWDEC_MAX_HEIGHT = 1080
    HWDEC_CODECS = ("h264", "hevc", "h265", "avc", "mpeg4", "vp8")

    def _primary_video_stream(self, media_source):
        for s in (media_source.get("MediaStreams") or []):
            if s.get("Type") == "Video":
                return s
        return {}

    def _board_can_direct_play(self, media_source):
        """True only if THIS board's HW decoder can handle the source as-is.

        Conservative: anything 10-bit, >1080p, HDR/Dolby Vision, or a codec the
        MPP decoder does not cover is routed to the server transcoder instead.
        """
        v = self._primary_video_stream(media_source)
        if not v:
            return False
        codec = str(v.get("Codec") or "").lower()
        if codec not in self.HWDEC_CODECS:
            return False
        bd = v.get("BitDepth")
        if bd is not None and int(bd) > 8:
            return False
        pix = str(v.get("PixelFormat") or "").lower()
        if "10" in pix or "12" in pix or "p010" in pix:
            return False
        rng = str(v.get("VideoRange") or v.get("VideoRangeType") or "").upper()
        if rng and rng not in ("SDR", ""):
            return False  # HDR10 / HLG / Dolby Vision -> transcode to SDR
        w, h = v.get("Width"), v.get("Height")
        if w and int(w) > self.HWDEC_MAX_WIDTH:
            return False
        if h and int(h) > self.HWDEC_MAX_HEIGHT:
            return False
        return True

    def _transcode_url(self, item_id, media_source_id, start_ticks):
        """Negotiate a server transcode to 8-bit H.264 <=1080p SDR via
        PlaybackInfo, returning an absolute HLS URL mpv can HW-decode."""
        profile = {"DeviceProfile": {
            "MaxStreamingBitrate": 12000000,
            "MaxStaticBitrate": 12000000,
            "DirectPlayProfiles": [{
                "Container": "mp4,mkv,ts", "Type": "Video",
                "VideoCodec": "h264", "AudioCodec": "aac,ac3,mp3"}],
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
                     "Value": str(self.HWDEC_MAX_WIDTH), "IsRequired": True},
                    {"Condition": "LessThanEqual", "Property": "Height",
                     "Value": str(self.HWDEC_MAX_HEIGHT), "IsRequired": True},
                    {"Condition": "EqualsAny", "Property": "VideoRangeType",
                     "Value": "SDR", "IsRequired": False}]}],
        }}
        path = (f"/Items/{item_id}/PlaybackInfo?UserId={self.user_id}"
                f"&StartTimeTicks={start_ticks}&AutoOpenLiveStream=true")
        if media_source_id:
            path += f"&MediaSourceId={media_source_id}"
        res = self._req(path, method="POST", payload=profile)
        for ms in (res.get("MediaSources") or []):
            tu = ms.get("TranscodingUrl")
            if tu:
                base = f"{self.base}{self._prefix or ''}"
                return (base + tu) if tu.startswith("/") else tu
        return None

    def resolve_stream(self, item_id):
        """Best playable URL for mpv on THIS board.

        Fast path: board-friendly sources (8-bit H.264/HEVC <=1080p SDR) are
        DIRECT-PLAYED unchanged -- the original file, zero server load, full
        quality. Sources the RK3566 HW decoder cannot handle (10-bit, >1080p,
        HDR) are negotiated as a server transcode to 8-bit H.264 <=1080p SDR so
        mpv HW-decodes them instead of crawling in software. Returns
        (url, start_ticks). Any api_key/token rides in the query string so
        mpv's plain HTTP GET is authorized; the caller keeps it out of argv.
        If probing/negotiation fails we fall back to direct-play rather than
        break playback outright.
        """
        start = 0
        media_source_id = ""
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
        except MediaError:
            # Could not inspect the source: keep the historic direct-play
            # behaviour so we never make a working item worse.
            direct = True

        if not direct:
            try:
                turl = self._transcode_url(item_id, media_source_id, start)
                if turl:
                    return turl, start
                _log("WARN", f"transcode negotiation returned no URL for item={item_id}, trying direct play")
            except MediaError as e:
                _log("WARN", f"transcode failed for item={item_id}: {e} — trying direct play")  # fall through to direct-play as a last resort

        url = (f"{self.base}{self._prefix or ''}/Videos/{item_id}"
               f"/stream?static=true&api_key={self.token}")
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
                err = self._probe_stream(url)
            except MediaError:
                pass  # keep the original error for the message below
        if err is not None:
            raise MediaError(f"stream not playable: {err}")
        return url, start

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
            _log("WARN", f"stream probe failed status/error={e!r} path={_redacted_path(url)}")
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
        """Primary image bytes for an item (proxied; token stays server-side)."""
        return self._req(
            f"/Items/{item_id}/Images/Primary"
            f"?MaxWidth={maxwidth}&quality=90", raw=True)
