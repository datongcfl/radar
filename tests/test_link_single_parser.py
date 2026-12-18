"""One parser for X / YouTube links, strict caption-track language, honest access status.

Review round on PR #60: identity and reading must agree on every link, a track
without a language code must not skip the language check, a link that answers
but has nothing to read is not "unreachable", and odd JSON must not crash.
Fixed samples, no network.
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from radar import readers
from radar.coverage import compute_coverage
from radar.model import (canonical_url, is_caption_source, level_for_source, link_identity,
                         load_pack, source_host)
from radar.readers import (_caption_url_error, choose_caption_track, link_access_status, link_kind,
                           parse_x_payload, read_link, read_x_post, read_youtube, x_status_ref,
                           youtube_video_id)
from radar.verify import verify_source
from radar.web import enrich_web
from tests.test_readers import CAPTION_XML, PACK, X_JSON, YT_URL, ledger_src, player, track

POST = "2133463707174977862"
VID = "abcdefghijk"
X_LINKS = ["https://x.com/someone/status/" + POST,
           "https://twitter.com/someone/status/" + POST,
           "https://m.twitter.com/someone/status/" + POST,
           "https://m.x.com/someone/status/" + POST,
           "https://mobile.x.com/Someone/status/%s/photo/1" % POST,
           "https://www.x.com/i/status/" + POST,
           "https://x.com/i/web/status/" + POST,
           "https://fxtwitter.com/someone/status/" + POST,
           "https://d.fxtwitter.com/someone/status/" + POST,
           "https://api.fxtwitter.com/someone/status/" + POST,
           "https://vxtwitter.com/other_handle/statuses/" + POST,
           "https://api.vxtwitter.com/someone/status/" + POST,
           "https://fixupx.com/someone/status/" + POST,
           "https://fixvx.com/someone/status/" + POST,
           "HTTPS://X.COM:443/someone/status/%s?s=20#top" % POST]
YT_LINKS = ["https://www.youtube.com/watch?v=" + VID,
            "https://youtube.com/watch?v=%s&v=%s" % (VID, VID),
            "https://m.youtube.com/watch?feature=share&v=" + VID,
            "https://music.youtube.com/watch?v=%s&list=PL1" % VID,
            "https://youtu.be/%s?t=10" % VID,
            "https://www.youtube.com/shorts/" + VID,
            "https://www.youtube.com/live/" + VID,
            "https://www.youtube.com/embed/" + VID,
            "https://www.youtube-nocookie.com/embed/" + VID,
            "https://www.youtube.com/v/" + VID,
            "https://gaming.youtube.com/watch?v=" + VID]
NOT_ONE_VIDEO = ["https://www.youtube.com/watch?v=aaaaaaaaaaa&v=bbbbbbbbbbb",
                 "https://www.youtube.com/watch?v=bbbbbbbbbbb&v=aaaaaaaaaaa",
                 "https://www.youtube.com/watch?v=&v=aaaaaaaaaaa",
                 "https://youtu.be/aaaaaaaaaaa?v=bbbbbbbbbbb",
                 "https://www.youtube.com/shorts/aaaaaaaaaaa?v=bbbbbbbbbbb",
                 "https://www.youtube.com/embed/videoseries?list=PL1",
                 "https://www.youtube.com/embed/live_stream?channel=UC1",
                 "https://www.youtube.com/watch?V=aaaaaaaaaaa",
                 "https://www.youtube.com/playlist?list=PL1",
                 "ftp://www.youtube.com/watch?v=aaaaaaaaaaa",
                 "https://notyoutube.com/watch?v=aaaaaaaaaaa",
                 "https://youtube.com.evil.example/watch?v=aaaaaaaaaaa",
                 "https://notx.com/someone/status/" + POST,
                 "https://x.com.evil.example/someone/status/" + POST,
                 "https://x.com/someone/status/12",
                 "https://x.com/someone/likes/" + POST]


class Base(unittest.TestCase):
    def setUp(self):
        readers._CACHE.clear()
        self.addCleanup(readers._CACHE.clear)


class TestOneParser(Base):
    def test_every_x_alias_is_one_identity_one_host_and_is_read(self):
        for url in X_LINKS:
            with self.subTest(url=url):
                self.assertEqual(link_identity(url), ("x", POST))
                self.assertEqual(source_host(url), "x.com")
                self.assertEqual(link_kind(url), "x")
                self.assertEqual(x_status_ref(url)[1], POST)
        self.assertEqual(len({canonical_url(u) for u in X_LINKS}), 1)

    def test_every_youtube_alias_is_one_identity_one_host_and_is_read(self):
        for url in YT_LINKS:
            with self.subTest(url=url):
                self.assertEqual(link_identity(url), ("youtube", VID))
                self.assertEqual(source_host(url), "youtube.com")
                self.assertEqual(link_kind(url), "youtube")
                self.assertEqual(youtube_video_id(url), VID)
                self.assertTrue(is_caption_source({"url": url}))
        self.assertEqual(len({canonical_url(u) for u in YT_LINKS}), 1)

    def test_identity_and_reader_never_disagree(self):
        for url in X_LINKS + YT_LINKS + NOT_ONE_VIDEO:
            with self.subTest(url=url):
                ident = link_identity(url)
                self.assertEqual(link_kind(url), ident[0] if ident else None)
                if ident and ident[0] == "youtube":
                    self.assertEqual(youtube_video_id(url), ident[1])
                if ident and ident[0] == "x":
                    self.assertEqual(x_status_ref(url)[1], ident[1])

    def test_ambiguous_or_foreign_links_are_not_one_post_or_video(self):
        for url in NOT_ONE_VIDEO:
            with self.subTest(url=url):
                self.assertIsNone(link_identity(url))
                self.assertIsNone(link_kind(url))
                self.assertEqual(read_link(url)[0], None)

    def test_the_video_that_is_fetched_is_the_one_in_the_identity(self):
        url = "https://www.youtube.com/watch?v=%s&v=%s&t=3" % (VID, VID)
        replies = [(player([track()]), 200, None), (CAPTION_XML, 200, None)]
        with mock.patch("radar.readers.safe_curl_fetch", side_effect=replies) as call:
            info, _, err = read_youtube(url)
        self.assertIsNone(err)
        self.assertEqual(json.loads(call.call_args_list[0][1]["data"])["videoId"], link_identity(url)[1])

    def test_handle_less_and_mirror_links_reach_the_mirror(self):
        want = {"https://x.com/i/web/status/" + POST: "i",
                "https://www.x.com/i/status/" + POST: "i",
                "https://m.twitter.com/someone/status/" + POST: "someone",
                "https://fxtwitter.com/someone/status/" + POST: "someone",
                "https://d.fxtwitter.com/someone/status/" + POST: "someone"}
        for url, handle in want.items():
            with self.subTest(url=url):
                with mock.patch("radar.readers.safe_curl_fetch", return_value=(X_JSON, 200, None)) as call:
                    info, status, err = read_x_post(url)
                self.assertIsNone(err)
                self.assertEqual(call.call_args[0][0],
                                 "https://api.fxtwitter.com/%s/status/%s" % (handle, POST))

    def test_alias_links_do_not_fall_back_to_the_js_shell(self):
        for url in ("https://x.com/i/web/status/" + POST, "https://m.x.com/someone/status/" + POST,
                    "https://fxtwitter.com/someone/status/" + POST):
            with self.subTest(url=url):
                readers._CACHE.clear()
                s = ledger_src("S1", url, ["M02"], quotes=["每个项目的报价单和成本明细要分开记录"])
                with mock.patch("radar.readers.safe_curl_fetch", return_value=(X_JSON, 200, None)), \
                        mock.patch("radar.web.fetch_text") as page_fetch:
                    out, warnings = enrich_web([s])
                page_fetch.assert_not_called()
                self.assertEqual(out[0]["source_kind"], "x_post")
                self.assertEqual(out[0]["quote_verified"], "true")

    def test_subdomain_mirrors_are_not_a_second_independent_source(self):
        pack = load_pack(PACK)
        srcs = [ledger_src("S1", "https://m.x.com/someone/status/" + POST, ["M02"]),
                ledger_src("S2", "https://d.fxtwitter.com/someone/status/" + POST, ["M02"]),
                ledger_src("S3", "https://api.vxtwitter.com/other/status/2133463707174977999", ["M02"])]
        row = next(r for r in compute_coverage(pack, srcs)["modules"] if r["id"] == "M02")
        self.assertNotEqual(row["level"], "strong")
        other = ledger_src("S4", "https://example.org/a", ["M02"])
        row = next(r for r in compute_coverage(pack, srcs + [other])["modules"] if r["id"] == "M02")
        self.assertEqual(row["level"], "strong")  # a really different host still counts


class TestCaptionLanguage(Base):
    def test_track_without_language_code_is_not_read(self):
        ok = "https://www.youtube.com/api/timedtext?v=%s&lang=fr" % VID
        for code in (None, "", "   ", 5, ["en"]):
            for extra in ([], [track("en", "asr")], [track("en", None)]):
                with self.subTest(code=code, extra=extra):
                    bad = {"baseUrl": ok, "languageCode": code}
                    for order in ([bad] + extra, extra + [bad]):
                        chosen, err = choose_caption_track(order)
                        self.assertIsNone(chosen)
                        self.assertIn("没标语言", err)

    def test_read_stops_before_fetching_an_unlabelled_track(self):
        bad = {"baseUrl": "https://www.youtube.com/api/timedtext?v=%s&lang=fr" % VID, "languageCode": ""}
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(player([bad]), 200, None)) as call:
            info, status, err = read_youtube(YT_URL)
        self.assertIsNone(info)
        self.assertEqual(call.call_count, 1)

    def test_caption_address_needs_a_language_when_a_track_is_given(self):
        base = "https://www.youtube.com/api/timedtext?v=%s" % VID
        self.assertIsNone(_caption_url_error(base + "&lang=en", VID, {"languageCode": "en"}))
        for tr in ({"languageCode": ""}, {}, {"languageCode": None}):
            self.assertIsNotNone(_caption_url_error(base + "&lang=en", VID, tr))
        for url in (base, base + "&lang=fr", base + "&lang=en&lang=fr", base + "&lang=en&lang=en",
                    base + "&lang=", base + "&LANG=en", base + "&lang=en&LANG=fr"):
            with self.subTest(url=url):
                self.assertIsNotNone(_caption_url_error(url, VID, {"languageCode": "en"}))

    def test_caption_address_must_be_exactly_the_youtube_host(self):
        q = "/api/timedtext?v=%s&lang=en" % VID
        tr = {"languageCode": "en"}
        self.assertIsNone(_caption_url_error("https://www.youtube.com" + q, VID, tr))
        self.assertIsNone(_caption_url_error("https://WWW.YouTube.com" + q, VID, tr))
        for url in ("https://www.youtube.com:8443" + q, "https://www.youtube.com:443" + q,
                    "https://user@www.youtube.com" + q, "https://user:pw@www.youtube.com" + q,
                    "https://www.youtube.com." + q, "https://youtube.com" + q,
                    "https://www.youtube.com@evil.example" + q, "//www.youtube.com" + q,
                    "https://www.youtube.com" + q + "&tlang=zh", "https://www.youtube.com" + q + "&TLANG=zh",
                    "https://www.youtube.com" + q + "&tLang=", "https://www.youtube.com" + q + "&V=" + VID,
                    "https://www.youtube.com" + q + "&v=" + VID, "https://[bad" + q, None, 5):
            with self.subTest(url=url):
                self.assertIsNotNone(_caption_url_error(url, VID, tr))
        self.assertIsNotNone(_caption_url_error("https://www.youtube.com/api/timedtext?lang=en", "", tr))


class TestAccessStatus(Base):
    def _enrich(self, url, replies):
        s = ledger_src("S1", url, ["M02"])
        with mock.patch("radar.readers.safe_curl_fetch", side_effect=replies):
            out, warnings = enrich_web([s])
        return out[0]

    def test_public_video_without_readable_captions_stays_public(self):
        two = [track("fr", None, "https://www.youtube.com/api/timedtext?v=%s&lang=fr" % VID),
               track("en", None)]
        cases = {"没有字幕": [], "多种语言": two,
                 "没标语言": [{"baseUrl": "https://www.youtube.com/api/timedtext?v=%s&lang=en" % VID}],
                 "不是同一个": [track("en", "asr", "https://www.youtube.com/api/timedtext?v=zzzzzzzzzzz&lang=en")]}
        for word, tracks in cases.items():
            with self.subTest(word=word):
                readers._CACHE.clear()
                item = self._enrich(YT_URL, [(player(tracks), 200, None)])
                self.assertIn(word, item["web_error"])
                self.assertEqual(item["access_status"], "public")
                self.assertEqual(item["http_status"], 200)

    def test_post_without_text_stays_public(self):
        empty = json.loads(X_JSON)
        empty["tweet"]["text"] = ""
        item = self._enrich("https://x.com/someone/status/" + POST, [(json.dumps(empty), 200, None)])
        self.assertEqual(item["access_status"], "public")
        self.assertIn("没有文字正文", item["web_error"])

    def test_login_wall_is_login_required_not_unreachable(self):
        wall = player([track()], status="LOGIN_REQUIRED", reason="Sign in to confirm your age")
        item = self._enrich(YT_URL, [(wall, 200, None)])
        self.assertEqual(item["access_status"], "login_required")

    def test_real_failures_keep_their_status(self):
        gone = player([track()], status="ERROR", reason="Video unavailable")
        self.assertEqual(self._enrich(YT_URL, [(gone, 200, None)])["access_status"], "unreachable")
        for status, want in ((404, "deleted"), (403, "blocked"), (401, "login_required"),
                             (429, "unreachable"), (0, "unreachable"), (500, "unreachable")):
            with self.subTest(status=status):
                readers._CACHE.clear()
                item = self._enrich(YT_URL, [(None, status, "HTTP %s" % status)])
                self.assertEqual(item["access_status"], want)
        self.assertEqual(self._enrich(YT_URL, [(player([track()]), 200, None), (None, 404, "HTTP 404")]
                                      )["access_status"], "deleted")
        self.assertEqual(link_access_status(200, "plain text error"), "unreachable")

    def test_nothing_to_read_never_becomes_evidence(self):
        item = self._enrich(YT_URL, [(player([]), 200, None)])
        # The seed arrived marked as verified; a read that found nothing must clear that.
        self.assertEqual(item["quote_verified"], "unknown")
        self.assertIsNone(item["quote_verified_by"])
        self.assertFalse(item["quote_verified_this_run"])
        self.assertNotEqual(level_for_source(item), "strong")

    def test_verify_records_the_same_status(self):
        s = ledger_src("S1", YT_URL, ["M02"], access_status="unreachable")
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(player([]), 200, None)):
            out = verify_source(s)
        self.assertEqual(out["quote_verified"], "unknown")
        self.assertEqual(out["access_status"], "public")
        wall = player([track()], status="LOGIN_REQUIRED", reason="Sign in")
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(wall, 200, None)):
            out = verify_source(ledger_src("S1", YT_URL, ["M02"]))
        self.assertEqual(out["access_status"], "login_required")
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(None, 429, "HTTP 429")):
            out = verify_source(ledger_src("S1", YT_URL, ["M02"]))
        self.assertEqual(out["access_status"], "public")  # a throttled check says nothing about access


class TestOddJson(Base):
    def test_player_shapes_that_are_not_objects_do_not_crash(self):
        good = json.loads(player([track()]))
        shapes = ["[]", "null", "5", '"text"', "true", "{}",
                  json.dumps({"playabilityStatus": "OK"}),
                  json.dumps({"playabilityStatus": ["OK"]}),
                  json.dumps(dict(good, videoDetails="x")),
                  json.dumps(dict(good, videoDetails=[1])),
                  json.dumps(dict(good, captions="x")),
                  json.dumps(dict(good, captions=[1])),
                  json.dumps(dict(good, captions={"playerCaptionsTracklistRenderer": "x"})),
                  json.dumps(dict(good, captions={"playerCaptionsTracklistRenderer": {"captionTracks": "x"}})),
                  json.dumps(dict(good, captions={"playerCaptionsTracklistRenderer": {"captionTracks": {"a": 1}}})),
                  json.dumps(dict(good, captions={"playerCaptionsTracklistRenderer": {"captionTracks": [
                      "x", 5, None, {"baseUrl": 7, "languageCode": "en"}, {"baseUrl": ["u"]}]}}))]
        for raw in shapes:
            with self.subTest(raw=raw[:60]):
                with mock.patch("radar.readers.safe_curl_fetch", return_value=(raw, 200, None)) as call:
                    info, status, err = read_youtube(YT_URL)
                self.assertIsNone(info)
                self.assertTrue(err)
                self.assertEqual(call.call_count, 1)

    def test_odd_title_and_channel_do_not_crash(self):
        data = json.loads(player([track()]))
        data["videoDetails"].update(title=["t"], author={"n": 1})
        replies = [(json.dumps(data), 200, None), (CAPTION_XML, 200, None)]
        with mock.patch("radar.readers.safe_curl_fetch", side_effect=replies):
            info, _, err = read_youtube(YT_URL)
        self.assertIsNone(err)
        self.assertEqual(info["title"], VID)
        self.assertEqual(info["marks"]["channel"], "")

    def test_x_shapes_that_are_not_objects_do_not_crash(self):
        base = json.loads(X_JSON)
        for raw in ("[]", "null", "5", '"x"', json.dumps({"tweet": "x"}), json.dumps({"tweet": [1]}),
                    json.dumps({"message": {"a": 1}})):
            with self.subTest(raw=raw):
                info, err = parse_x_payload(raw, POST)
                self.assertIsNone(info)
                self.assertTrue(err)
        for key, value in (("author", "someone"), ("author", ["a"]), ("author", None), ("author", 5),
                           ("article", "x"), ("article", {"content": "x"}), ("article", {"content": [1]}),
                           ("article", {"content": {"blocks": "x"}}),
                           ("article", {"content": {"blocks": [1, "a", {"text": 5}]}, "title": 9}),
                           ("lang", 5), ("created_timestamp", "soon")):
            with self.subTest(key=key, value=value):
                data = json.loads(X_JSON)
                data["tweet"][key] = value
                info, err = parse_x_payload(json.dumps(data), POST)
                self.assertIsNone(err)
                self.assertIn("报价单", info["text"])
        for text in (5, ["a"], {"a": 1}, None, "   "):
            with self.subTest(text=text):
                data = json.loads(X_JSON)
                data["tweet"]["text"] = text
                info, err = parse_x_payload(json.dumps(data), POST)
                self.assertIsNone(info)
                self.assertIn("没有文字正文", err)
        self.assertEqual(base["tweet"]["author"]["screen_name"], "someone")

    def test_missing_handle_leaves_no_dangling_at_sign(self):
        for author in ({}, {"name": "某人"}, {"screen_name": ""}, {"screen_name": 5, "name": "某人"}, None):
            with self.subTest(author=author):
                data = json.loads(X_JSON)
                data["tweet"]["author"] = author
                info, err = parse_x_payload(json.dumps(data), POST)
                self.assertIsNone(err)
                self.assertFalse(info["title"].startswith("@"))
                self.assertNotIn("(@)", info["marks"]["author"])
                self.assertNotIn("@", info["marks"]["author"])


if __name__ == "__main__":
    unittest.main()
