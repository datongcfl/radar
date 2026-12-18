"""Offline tests for the X / YouTube link readers (fixed samples, no network)."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from radar import readers
from radar.draft import draft_seeds_from_urls
from radar.model import level_for_source, load_pack
from radar.readers import (candidate_quotes, link_kind, parse_timedtext, parse_x_payload,
                           pick_caption_track, read_link, read_x_post, read_youtube,
                           x_status_ref, youtube_video_id)
from radar.verify import verify_source
from radar.web import enrich_web

PACK = ROOT / "packs/weak-current/pack.json"
X_URL = "https://x.com/someone/status/2133463707174977862"
YT_URL = "https://www.youtube.com/watch?v=abcdefghijk"

X_TEXT = ("弱电项目的立项与项目台账怎么管，这里整理了一套完整的做法。\n\n"
          "① 报价与成本\n每个项目的报价单和成本明细要分开记录，方便月底核对项目利润。\n"
          "🔗 https://example.com/link")
X_JSON = json.dumps({"code": 200, "message": "OK", "tweet": {
    "id": "2133463707174977862", "text": X_TEXT, "lang": "zh",
    "created_timestamp": 1797492360, "likes": 35, "retweets": 4, "replies": 0,
    "bookmarks": 50, "views": 3860,
    "author": {"name": "某人", "screen_name": "someone"}}}, ensure_ascii=False)

CAPTION_XML = (
    '<?xml version="1.0" encoding="utf-8" ?><timedtext format="3"><body>'
    '<p t="719" d="4681" w="1"><s ac="0">hi</s><s t="161"> everyone</s><s t="1161"> so</s>'
    '<s t="1321"> I&#39;ve</s><s t="1440"> wanted</s></p>'
    '<p t="2750" d="2650" w="1" a="1">\n</p>'
    '<p t="2760" d="5000" w="1"><s>to</s><s> make</s><s> this</s><s> video</s><s> about</s>'
    '<s> project</s><s> cost</s><s> tracking</s></p>'
    '<p t="5400" d="4000" w="1"><s>and</s><s> how</s><s> a</s><s> small</s><s> team</s>'
    '<s> keeps</s><s> every</s><s> quote</s><s> in</s><s> one</s><s> ledger</s></p>'
    '</body></timedtext>')
CAPTION_TEXT = ("hi everyone so I've wanted to make this video about project cost tracking "
                "and how a small team keeps every quote in one ledger")


def player(tracks, status="OK", reason=None, vid="abcdefghijk"):
    return json.dumps({
        "playabilityStatus": {"status": status, "reason": reason},
        "videoDetails": {"videoId": vid, "title": "Cost tracking talk",
                         "author": "Some Channel", "viewCount": "1234"},
        "captions": {"playerCaptionsTracklistRenderer": {"captionTracks": tracks}}})


def track(lang="en", kind="asr", url="https://www.youtube.com/api/timedtext?v=abcdefghijk&lang=en"):
    out = {"baseUrl": url, "languageCode": lang}
    if kind:
        out["kind"] = kind
    return out


def ledger_src(sid, url, covers, evidence="real_artifact", **extra):
    out = {"id": sid, "platform": "web", "url": url, "title": sid, "artifact_type": "article",
           "access_status": "public", "license": "unknown", "license_status": "needs_review",
           "evidence_level": evidence, "covers": covers, "quotes": ["an original sentence"],
           "status": "selected", "why_selected": "test",
           "quote_verified": "true", "quote_verified_by": "web"}
    out.update(extra)
    return out


class ReaderCase(unittest.TestCase):
    def setUp(self):
        readers._CACHE.clear()
        self.addCleanup(readers._CACHE.clear)


class TestLinkKind(ReaderCase):
    def test_x_links(self):
        self.assertEqual(x_status_ref(X_URL), ("someone", "2133463707174977862"))
        for url in ["https://twitter.com/a_b/status/1234567890?s=20",
                    "https://mobile.twitter.com/a/status/1234567890/photo/1",
                    "https://www.x.com/i/status/1234567890"]:
            self.assertEqual(link_kind(url), "x", url)
        for url in ["https://x.com/someone", "https://x.com/search?q=radar",
                    "https://x.com.evil.example/a/status/1234567890",
                    "https://notx.com/a/status/1234567890", "https://example.com/a/status/1"]:
            self.assertIsNone(link_kind(url), url)

    def test_youtube_links(self):
        for url in [YT_URL, "https://youtu.be/abcdefghijk?t=10",
                    "https://m.youtube.com/watch?list=PL1&v=abcdefghijk",
                    "https://www.youtube.com/shorts/abcdefghijk",
                    "https://www.youtube.com/live/abcdefghijk",
                    "https://www.youtube.com/embed/abcdefghijk"]:
            self.assertEqual(youtube_video_id(url), "abcdefghijk", url)
            self.assertEqual(link_kind(url), "youtube", url)
        for url in ["https://www.youtube.com/@channel", "https://www.youtube.com/watch?v=short",
                    "https://www.youtube.com/results?search_query=radar",
                    "https://youtube.com.evil.example/watch?v=abcdefghijk",
                    "https://example.com/watch?v=abcdefghijk"]:
            self.assertIsNone(link_kind(url), url)


class TestXReader(ReaderCase):
    def test_parse_payload_keeps_body_and_marks(self):
        info, err = parse_x_payload(X_JSON, "2133463707174977862")
        self.assertIsNone(err)
        self.assertEqual(info["text"], X_TEXT)
        marks = info["marks"]
        self.assertEqual(marks["source_kind"], "x_post")
        self.assertEqual(marks["author"], "某人 (@someone)")
        self.assertEqual(marks["published_at"], "2026-12-17T07:26:00+00:00")
        self.assertEqual(marks["stats"]["views"], 3860)
        self.assertEqual(marks["read_via"], "api.fxtwitter.com")

    def test_parse_payload_appends_long_form_article(self):
        data = json.loads(X_JSON)
        data["tweet"]["article"] = {"title": "长文标题", "content": {"blocks": [
            {"text": "长文第一段的原话。"}, {"text": "长文第二段的原话。"}]}}
        info, err = parse_x_payload(json.dumps(data), "2133463707174977862")
        self.assertIsNone(err)
        self.assertIn("长文第二段的原话。", info["text"])

    def test_parse_payload_refuses_wrong_or_empty_posts(self):
        self.assertIn("编号", parse_x_payload(X_JSON, "999999999999")[1])
        self.assertIn("没有返回帖子", parse_x_payload('{"code":404,"message":"NOT_FOUND"}', "1")[1])
        self.assertIn("不是 JSON", parse_x_payload("<html>", "1")[1])
        empty = json.loads(X_JSON)
        empty["tweet"]["text"] = ""
        self.assertIn("没有文字正文", parse_x_payload(json.dumps(empty), "2133463707174977862")[1])

    def test_read_uses_only_the_mirror_through_safe_fetch(self):
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(X_JSON, 200, None)) as call:
            info, status, err = read_x_post(X_URL)
        self.assertIsNone(err)
        self.assertEqual(status, 200)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args[0][0],
                         "https://api.fxtwitter.com/someone/status/2133463707174977862")

    def test_mirror_down_is_reported_not_invented(self):
        with mock.patch("radar.readers.safe_curl_fetch",
                        return_value=(None, 429, "HTTP 429")) as call:
            info, status, err = read_link(X_URL)
        self.assertIsNone(info)
        self.assertEqual(status, 429)
        self.assertIn("没读到", err)
        self.assertIn("HTTP 429", err)
        self.assertEqual(call.call_count, 1)  # no retry, no second mirror
        self.assertEqual(readers._CACHE, {})

    def test_candidate_quotes_are_verbatim_lines(self):
        info, _ = parse_x_payload(X_JSON, "2133463707174977862")
        quotes = candidate_quotes(info)
        self.assertTrue(quotes)
        for q in quotes:
            self.assertIn(q, X_TEXT)
            self.assertNotIn("\n", q)
            self.assertNotIn("http", q)  # a bare link line is not a sentence


class TestYouTubeReader(ReaderCase):
    def test_parse_timedtext_srv3_and_srv1(self):
        self.assertEqual(parse_timedtext(CAPTION_XML), [
            "hi everyone so I've wanted",
            "to make this video about project cost tracking",
            "and how a small team keeps every quote in one ledger"])
        srv1 = ('<transcript><text start="0" dur="2">first &amp;amp; line</text>'
                '<text start="2" dur="2">second\nline</text></transcript>')
        self.assertEqual(parse_timedtext(srv1), ["first &amp; line", "second line"])
        self.assertEqual(parse_timedtext(""), [])

    def test_pick_track_prefers_human_captions_in_the_spoken_language(self):
        asr = track("en", "asr")
        human_en = track("en-US", None)
        human_zh = track("zh-Hans", None)
        self.assertIs(pick_caption_track([human_zh, asr, human_en]), human_en)
        self.assertIs(pick_caption_track([human_zh, asr]), asr)
        self.assertIs(pick_caption_track([human_zh]), human_zh)
        self.assertIsNone(pick_caption_track([]))
        self.assertIsNone(pick_caption_track([{"languageCode": "en"}]))

    def test_read_auto_captions(self):
        replies = [(player([track()]), 200, None), (CAPTION_XML, 200, None)]
        with mock.patch("radar.readers.safe_curl_fetch", side_effect=replies) as call:
            info, status, err = read_youtube(YT_URL)
        self.assertIsNone(err)
        self.assertEqual(info["text"], CAPTION_TEXT)
        self.assertEqual(info["title"], "Cost tracking talk")
        self.assertEqual(info["marks"]["source_kind"], "youtube_captions")
        self.assertEqual(info["marks"]["caption_kind"], "auto")
        self.assertEqual(info["marks"]["channel"], "Some Channel")
        first, second = call.call_args_list
        self.assertEqual(first[0][0], "https://www.youtube.com/youtubei/v1/player?prettyPrint=false")
        self.assertEqual(json.loads(first[1]["data"])["videoId"], "abcdefghijk")
        self.assertNotIn("tlang", second[0][0])

    def test_read_manual_captions_and_publish_date(self):
        page = '<meta itemprop="datePublished" content="2026-02-05T10:00:00-08:00">'
        replies = [(player([track(), track("en", None)]), 200, None),
                   (CAPTION_XML, 200, None), (page, 200, None)]
        with mock.patch("radar.readers.safe_curl_fetch", side_effect=replies):
            info, _, err = read_youtube(YT_URL, want_date=True)
        self.assertIsNone(err)
        self.assertEqual(info["marks"]["caption_kind"], "manual")
        self.assertEqual(info["marks"]["published_at"], "2026-02-05T10:00:00-08:00")

    def test_no_captions_is_reported_without_transcribing(self):
        with mock.patch("radar.readers.safe_curl_fetch",
                        return_value=(player([]), 200, None)) as call:
            info, _, err = read_youtube(YT_URL)
        self.assertIsNone(info)
        self.assertIn("没有字幕", err)
        self.assertEqual(call.call_count, 1)

    def test_blocked_video_and_rate_limit_stop_at_once(self):
        blocked = player([track()], status="LOGIN_REQUIRED", reason="Sign in to confirm")
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(blocked, 200, None)) as call:
            info, _, err = read_youtube(YT_URL)
        self.assertIsNone(info)
        self.assertIn("LOGIN_REQUIRED", err)
        self.assertEqual(call.call_count, 1)
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(None, 429, "HTTP 429")) as call:
            info, status, err = read_youtube(YT_URL)
        self.assertEqual((info, status), (None, 429))
        self.assertIn("HTTP 429", err)
        self.assertEqual(call.call_count, 1)

    def test_caption_url_must_be_youtube_and_untranslated(self):
        for bad in ["https://evil.example/api/timedtext?v=abcdefghijk",
                    "http://www.youtube.com/api/timedtext?v=abcdefghijk",
                    "https://www.youtube.com/api/timedtext?v=abcdefghijk&tlang=zh-Hans",
                    "https://www.youtube.com/other?v=abcdefghijk"]:
            with mock.patch("radar.readers.safe_curl_fetch",
                            return_value=(player([track(url=bad)]), 200, None)) as call:
                info, _, err = read_youtube(YT_URL)
            self.assertIsNone(info, bad)
            self.assertIn("已拒绝", err)
            self.assertEqual(call.call_count, 1, bad)

    def test_empty_caption_body_and_wrong_video_are_errors(self):
        with mock.patch("radar.readers.safe_curl_fetch",
                        side_effect=[(player([track()]), 200, None), ("", 200, None)]):
            self.assertIn("空内容", read_youtube(YT_URL)[2])
        with mock.patch("radar.readers.safe_curl_fetch",
                        return_value=(player([track()], vid="zzzzzzzzzzz"), 200, None)):
            self.assertIn("不一致", read_youtube(YT_URL)[2])

    def test_caption_candidates_are_runs_of_caption_lines(self):
        info = {"kind": "youtube", "segments": parse_timedtext(CAPTION_XML)}
        quotes = candidate_quotes(info)
        self.assertTrue(quotes)
        for q in quotes:
            self.assertIn(q, CAPTION_TEXT)
        long_info = {"kind": "youtube", "segments": ["plain filler words go here"] * 8
                     + ["this run talks about the ledger"] + ["more filler words go here"] * 8}
        first = candidate_quotes(long_info, keywords=["ledger"])[0]
        self.assertIn("ledger", first)
        self.assertLessEqual(len(first), 180)


class TestDraftAndVerify(ReaderCase):
    def setUp(self):
        super().setUp()
        self.pack = load_pack(PACK)

    def test_draft_x_post(self):
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(X_JSON, 200, None)):
            payload, warnings, _ = draft_seeds_from_urls(self.pack, [X_URL], covers=["M02"])
        self.assertEqual(warnings, [])
        s = payload["sources"][0]
        self.assertEqual(s["source_kind"], "x_post")
        self.assertEqual(s["platform"], "web")
        self.assertEqual(s["covers"], ["M02"])
        self.assertEqual(s["quote_verified"], "unknown")
        self.assertEqual(s["license_status"], "needs_review")
        self.assertIn("镜像", s["limitations"])
        self.assertTrue(s["quotes"])
        for q in s["quotes"]:
            self.assertIn(q, X_TEXT)

    def test_draft_youtube_marks_captions(self):
        replies = [(player([track()]), 200, None), (CAPTION_XML, 200, None), (None, 0, "HTTP 500")]
        with mock.patch("radar.readers.safe_curl_fetch", side_effect=replies):
            payload, warnings, _ = draft_seeds_from_urls(self.pack, [YT_URL], covers=["M02"])
        self.assertEqual(warnings, [])
        s = payload["sources"][0]
        self.assertEqual(s["source_kind"], "youtube_captions")
        self.assertEqual(s["caption_kind"], "auto")
        self.assertIsNone(s["published_at"])  # date is best effort
        self.assertIn("不能 strong", s["limitations"])
        for q in s["quotes"]:
            self.assertIn(q, CAPTION_TEXT)

    def test_draft_reports_unreadable_link(self):
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(None, 404, "HTTP 404")):
            payload, warnings, _ = draft_seeds_from_urls(self.pack, [X_URL], covers=["M02"])
        self.assertEqual(payload["sources"], [])
        self.assertIn("没读到", warnings[0])

    def test_verify_x_quotes_against_post_body(self):
        good = ledger_src("S1", X_URL, ["M02"], quotes=["每个项目的报价单和成本明细要分开记录"])
        bad = ledger_src("S2", X_URL, ["M02"], quotes=["帖子里根本没有的一句话，纯属改写总结出来的内容"])
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(X_JSON * 1, 200, None)):
            out_good = verify_source(good)
            out_bad = verify_source(bad)
        self.assertEqual(out_good["quote_verified"], "true")
        self.assertEqual(out_good["source_kind"], "x_post")
        self.assertEqual(out_bad["quote_verified"], "false")
        self.assertEqual(level_for_source(out_bad), "mention")

    def test_verify_failure_stays_unknown(self):
        s = ledger_src("S1", YT_URL, ["M02"])
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(None, 429, "HTTP 429")):
            out = verify_source(s)
        self.assertEqual(out["quote_verified"], "unknown")
        self.assertIn("HTTP 429", out["quote_verify_error"])

    def test_long_transcript_is_not_treated_as_a_cut_page(self):
        long_text = "plain filler words go here " * 9000   # > 200000 chars, read whole
        s = ledger_src("S1", YT_URL, ["M02"], quotes=["a sentence nobody said in this video at all"])
        with mock.patch("radar.verify.read_link",
                        return_value=({"text": long_text, "marks": {}}, 200, None)):
            out = verify_source(s)
        self.assertEqual(out["quote_verified"], "false")

    def test_web_enrich_reads_links_instead_of_the_js_shell(self):
        s = ledger_src("S1", YT_URL, ["M02"], quotes=["a small team keeps every quote in one ledger"])
        replies = [(player([track()]), 200, None), (CAPTION_XML, 200, None)]
        with mock.patch("radar.readers.safe_curl_fetch", side_effect=replies), \
                mock.patch("radar.web.fetch_text") as page_fetch:
            out, warnings = enrich_web([s])
        page_fetch.assert_not_called()
        self.assertEqual(warnings, [])
        self.assertEqual(out[0]["quote_verified"], "true")
        self.assertEqual(out[0]["caption_kind"], "auto")
        self.assertEqual(out[0]["license"], "unknown")


if __name__ == "__main__":
    unittest.main()
