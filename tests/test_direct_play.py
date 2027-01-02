"""Which sources are streamed as-is and which the server must transcode."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "files", "opt", "jellyby"))
import mediaclient  # noqa: E402


def src(codec="hevc", w=1920, h=1080, depth=10, pix="yuv420p10le", **extra):
    v = dict(Type="Video", Codec=codec, Width=w, Height=h, BitDepth=depth,
             PixelFormat=pix, VideoRange="SDR", **{})
    v.update(extra)
    return {"MediaStreams": [{"Type": "Audio", "Codec": "aac"}, v]}


def sub(index, lang, external=False, **extra):
    return dict(Type="Subtitle", Index=index, Language=lang, IsExternal=external,
                IsTextSubtitleStream=True, **extra)


H264 = dict(codec="h264", depth=8, pix="yuv420p")
UHD = dict(w=3840, h=2160)
HDR = (src(**UHD, VideoRange="HDR", VideoRangeType="HDR10"),
       src(**UHD, VideoRange="HDR", VideoRangeType="HDR10Plus"),
       src(**H264, VideoRange="HDR", VideoRangeType="HDR10"),
       src(**UHD, VideoRange="HDR", VideoRangeType="DOVIWithHDR10", DvProfile=8),
       src(**UHD, VideoRange="HDR 10", ExtendedVideoSubType="Hdr10"),
       src(**UHD, VideoRange="DolbyVision", ExtendedVideoType="DolbyVision",
           ExtendedVideoSubType="DoviProfile81"))
DV5 = (src(**UHD, VideoRange="HDR", VideoRangeType="DOVI", DvProfile=5),
       src(**UHD, VideoRange="DolbyVision", ExtendedVideoSubType="DoviProfile50"),
       src(**UHD, VideoRange="DolbyVision"))


class DirectPlay(unittest.TestCase):
    def ok(self, board, source):
        with tempfile.NamedTemporaryFile("w") as f:
            f.write(board + "\n")
            f.flush()
            old = os.environ.get("JELLYBY_BOARD_FILE")
            os.environ["JELLYBY_BOARD_FILE"] = f.name
            try:
                c = mediaclient.MediaClient("jellyfin", "http://127.0.0.1:1")
                return c._board_can_direct_play(source)
            finally:
                if old is None:
                    del os.environ["JELLYBY_BOARD_FILE"]
                else:
                    os.environ["JELLYBY_BOARD_FILE"] = old

    def test_zero3_direct(self):
        for s in (src(**H264), src(), src(**UHD), src(**H264, **UHD),
                  src(codec="mpeg4", depth=8, pix="yuv420p"),
                  src(codec="mpeg2video", depth=8, pix="yuv420p")):
            self.assertTrue(self.ok("zero3", s), s)

    def test_zero3_transcoded(self):
        for s in (src(codec="av1"), src(codec="msmpeg4v3", depth=8, pix="yuv420p"),
                  src(codec="h264"), src(depth=12, pix="yuv420p12le"),
                  src(pix="yuv422p10le"), src(w=7680, h=4320),
                  src(BitDepth=None, codec="h264"), src(**H264, IsInterlaced=True),
                  {"MediaStreams": []}):
            self.assertFalse(self.ok("zero3", s), s)

    def test_zero3_hdr_goes_to_the_server(self):
        for s in HDR + DV5:
            self.assertFalse(self.ok("zero3", s), s)

    def test_zero3_hdr_switch(self):
        old = mediaclient.MediaClient.DIRECT_HDR_ZERO3
        mediaclient.MediaClient.DIRECT_HDR_ZERO3 = True
        try:
            for s in HDR:
                self.assertTrue(self.ok("zero3", s), s)
                self.assertFalse(self.ok("pi4", s), s)
            for s in DV5:
                self.assertFalse(self.ok("zero3", s), s)
        finally:
            mediaclient.MediaClient.DIRECT_HDR_ZERO3 = old

    def test_transcode_request(self):
        c = mediaclient.MediaClient("jellyfin", "http://srv")
        c.token, c.user_id = "tok", "u"
        ms = src(codec="av1")
        ms["Id"] = "ms1"
        ms["MediaStreams"] += [
            {"Type": "Audio", "Index": 1, "Language": "ita", "IsDefault": True},
            {"Type": "Audio", "Index": 2, "Language": "fre"},
            {"Type": "Audio", "Index": 3, "Language": "eng"},
            sub(4, "dut"), sub(5, "eng"), sub(6, "fre", True), sub(7, "ger", True)]
        calls = []

        def req(path, **kw):
            calls.append((path, kw))
            if "/PlaybackInfo" in path:
                return {"MediaSources": [{"TranscodingUrl": "/videos/x/master.m3u8"}]}
            return {"MediaSources": [ms], "UserData": {"PlaybackPositionTicks": 7}}

        c._req = req
        url, start, extras = c.resolve_stream("it1")
        self.assertEqual((url, start), ("http://srv/videos/x/master.m3u8", 7))
        self.assertEqual(extras["tracks"], "http://srv/Videos/it1/stream?static=true"
                         "&MediaSourceId=ms1&api_key=tok&title=/original")
        # separate French file is mpv track 1, embedded Dutch 2, English 3
        self.assertEqual([n for n, _ in extras["subs"]], ["French"])
        self.assertEqual(extras["sid"], 3)
        path, kw = calls[-1]
        self.assertIn("&SubtitleStreamIndex=-1", path)
        self.assertIn("&AudioStreamIndex=3", path)
        self.assertFalse(kw["payload"]["AllowVideoStreamCopy"])
        self.assertEqual(kw["payload"]["DeviceProfile"]["DirectPlayProfiles"], [])

    def test_direct_play_extras(self):
        c = mediaclient.MediaClient("jellyfin", "http://srv")
        c.token = "tok"

        def ex(*subs):
            return c._extras("it", {"Id": "ms", "MediaStreams": list(subs)}, True)

        # nothing separate: leave everything to mpv
        self.assertEqual(ex(sub(2, "eng")), {"tracks": "", "subs": [], "sid": None})
        e = ex(sub(0, "eng", True), sub(1, "fre", True), sub(3, "ger"))
        self.assertEqual([n for n, _ in e["subs"]], ["English", "French"])
        self.assertEqual((e["sid"], e["tracks"]), (2, ""))
        self.assertEqual(e["embedded_subs"], 1)
        # embedded English wins over separate French, full over forced
        self.assertEqual(ex(sub(0, "fre", True), sub(3, "eng", IsForced=True),
                            sub(4, "eng"))["sid"], 2)
        self.assertEqual(ex(sub(0, None, True))["sid"], "no")

    def test_subtitle_language_aliases(self):
        c = mediaclient.MediaClient("jellyfin", "http://srv")
        for lang in ("en", "eng", "EN", "en-US", "eng_GB"):
            self.assertEqual(c._sub_lang(sub(0, lang)), 0, lang)
        for lang in ("fr", "fre", "fra", "fr-FR", "FRA_ca"):
            self.assertEqual(c._sub_lang(sub(0, lang)), 1, lang)
        for lang in (None, "und", "unk"):
            self.assertEqual(c._sub_lang(sub(0, lang)), 2, lang)
        for lang in ("de", "ger", "de-DE", "es", "spa"):
            self.assertEqual(c._sub_lang(sub(0, lang)), 3, lang)

    def test_direct_stream_includes_media_source_id(self):
        c = mediaclient.MediaClient("jellyfin", "http://srv")
        c.token, c.user_id = "tok", "u"
        ms = src(**H264)
        ms["Id"] = "source-1"
        c._req = lambda *a, **kw: {"MediaSources": [ms]}
        c._probe_stream = lambda url: None
        url, _, _ = c.resolve_stream("it1")
        self.assertEqual(url, "http://srv/Videos/it1/stream?static=true"
                         "&api_key=tok&MediaSourceId=source-1")

    def test_other_boards_unchanged(self):
        self.assertTrue(self.ok("pi4", src(**H264)))
        self.assertTrue(self.ok("pi4", src(**H264, IsInterlaced=True)))
        self.assertTrue(self.ok("pi4", src(depth=8, pix="yuv420p")))
        for s in (src(), src(**H264, **UHD),
                  src(depth=8, pix="yuv420p", VideoRange="HDR", VideoRangeType="HDR10")):
            self.assertFalse(self.ok("pi4", s), s)


if __name__ == "__main__":
    unittest.main()
