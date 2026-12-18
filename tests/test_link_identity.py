"""One X post / one YouTube video is one source, whatever host the link uses.

Also: captions must belong to the video that was asked for, and the caption
track choice must not depend on list order. Fixed samples, no network.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from radar import readers
from radar.coverage import compute_coverage
from radar.draft import draft_seeds_from_urls
from radar.model import canonical_url, link_identity, load_pack, merge_sources, source_host
from radar.readers import choose_caption_track, read_youtube
from radar.verify import verify_source
from tests.test_readers import CAPTION_XML, PACK, X_JSON, YT_URL, ledger_src, player, track

POST = "2133463707174977862"
SAME_POST = ["https://x.com/someone/status/" + POST,
             "https://twitter.com/someone/status/" + POST,
             "https://mobile.twitter.com/someone/status/%s?s=20" % POST,
             "https://mobile.x.com/Someone/status/%s/photo/1" % POST,
             "https://www.x.com/i/status/" + POST,
             "https://x.com/i/web/status/" + POST,
             "https://fxtwitter.com/someone/status/" + POST,
             "https://vxtwitter.com/other_handle/statuses/" + POST]
SAME_VIDEO = ["https://www.youtube.com/watch?v=abcdefghijk",
              "https://youtu.be/abcdefghijk?t=10",
              "https://m.youtube.com/watch?feature=share&v=abcdefghijk",
              "https://www.youtube.com/shorts/abcdefghijk",
              "https://www.youtube.com/embed/abcdefghijk",
              "https://music.youtube.com/watch?v=abcdefghijk&list=PL1"]


def cap(lang, kind=None, vid="abcdefghijk"):
    url = "https://www.youtube.com/api/timedtext?v=%s&lang=%s" % (vid, lang)
    return track(lang, kind, url + ("&kind=asr" if kind == "asr" else ""))


class Case(unittest.TestCase):
    def setUp(self):
        readers._CACHE.clear()
        self.addCleanup(readers._CACHE.clear)
        self.pack = load_pack(PACK)

    def row(self, sources, item="M02"):
        cov = compute_coverage(self.pack, merge_sources(sources))
        return next(r for r in cov["modules"] if r["id"] == item)


class TestOnePostOneSource(Case):
    def test_every_spelling_of_one_post_has_one_identity(self):
        self.assertEqual({link_identity(u) for u in SAME_POST}, {("x", POST)})
        self.assertEqual(len({canonical_url(u) for u in SAME_POST}), 1)
        self.assertEqual({source_host(u) for u in SAME_POST}, {"x.com"})

    def test_every_spelling_of_one_video_has_one_identity(self):
        self.assertEqual({link_identity(u) for u in SAME_VIDEO}, {("youtube", "abcdefghijk")})
        self.assertEqual(len({canonical_url(u) for u in SAME_VIDEO}), 1)
        self.assertEqual({source_host(u) for u in SAME_VIDEO}, {"youtube.com"})

    def test_different_posts_and_non_post_links_stay_apart(self):
        self.assertNotEqual(canonical_url("https://x.com/a/status/11111"),
                            canonical_url("https://x.com/a/status/22222"))
        self.assertIsNone(link_identity("https://x.com/someone"))
        self.assertIsNone(link_identity("https://example.com/someone/status/" + POST))
        self.assertIsNone(link_identity("https://www.youtube.com/@channel"))
        self.assertEqual(canonical_url("https://Example.com/a/?utm_source=x"), "https://example.com/a")

    def test_draft_keeps_one_record_for_x_and_twitter_links(self):
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(X_JSON, 200, None)):
            payload, _, _ = draft_seeds_from_urls(self.pack, SAME_POST[:3], covers=["M02"])
        self.assertEqual(len(payload["sources"]), 1)

    def test_same_post_on_two_domains_is_one_verified_independent_source(self):
        row = self.row([ledger_src("a", SAME_POST[0], ["M02"]), ledger_src("b", SAME_POST[1], ["M02"])])
        self.assertEqual(row["source_count"], 1)
        self.assertEqual(row["verified_independent_count"], 1)
        self.assertEqual(row["independent_count"], 1)
        self.assertNotEqual(row["level"], "strong")

    def test_two_posts_reached_through_two_domains_are_still_one_host(self):
        row = self.row([ledger_src("a", "https://x.com/a/status/11111", ["M02"]),
                        ledger_src("b", "https://twitter.com/b/status/22222", ["M02"]),
                        ledger_src("c", "https://fxtwitter.com/c/status/33333", ["M02"])])
        self.assertEqual(row["source_count"], 3)
        self.assertEqual(row["verified_independent_count"], 1)
        self.assertNotEqual(row["level"], "strong")

    def test_post_plus_a_real_second_site_still_counts_two(self):
        row = self.row([ledger_src("a", SAME_POST[0], ["M02"]),
                        ledger_src("b", "https://example.org/doc", ["M02"])])
        self.assertEqual(row["verified_independent_count"], 2)


class TestCaptionBelongsToTheVideo(Case):
    def test_caption_address_of_another_video_is_refused_before_download(self):
        other = cap("en", "asr", vid="zzzzzzzzzzz")
        with mock.patch("radar.readers.safe_curl_fetch",
                        return_value=(player([other]), 200, None)) as call:
            info, _, err = read_youtube(YT_URL)
        self.assertIsNone(info)
        self.assertIn("不是同一个", err)
        self.assertEqual(call.call_count, 1)  # captions were never fetched

    def test_missing_or_repeated_video_id_is_refused(self):
        for url in ["https://www.youtube.com/api/timedtext?lang=en",
                    "https://www.youtube.com/api/timedtext?v=abcdefghijk&v=zzzzzzzzzzz&lang=en"]:
            with mock.patch("radar.readers.safe_curl_fetch",
                            return_value=(player([track("en", "asr", url)]), 200, None)) as call:
                info, _, err = read_youtube(YT_URL)
            self.assertIsNone(info, url)
            self.assertIn("不是同一个", err)
            self.assertEqual(call.call_count, 1)

    def test_caption_address_in_another_language_is_refused(self):
        wrong = track("en", "asr", "https://www.youtube.com/api/timedtext?v=abcdefghijk&lang=fr")
        with mock.patch("radar.readers.safe_curl_fetch", return_value=(player([wrong]), 200, None)):
            self.assertIn("语言", read_youtube(YT_URL)[2])

    def test_verify_does_not_pass_quotes_from_another_videos_captions(self):
        other = cap("en", "asr", vid="zzzzzzzzzzz")
        src = ledger_src("yt", YT_URL, ["M02"], quotes=["hi everyone so I've wanted"],
                         quote_verified="unknown", quote_verified_by=None)
        with mock.patch("radar.readers.safe_curl_fetch",
                        side_effect=[(player([other]), 200, None), (CAPTION_XML, 200, None)]):
            out = verify_source(src)
        self.assertNotEqual(out.get("quote_verified"), "true")


class TestTrackChoiceIgnoresOrder(Case):
    def test_two_human_languages_without_auto_track_are_not_guessed(self):
        fr, en = cap("fr"), cap("en")
        for order in ([fr, en], [en, fr]):
            chosen, err = choose_caption_track(order)
            self.assertIsNone(chosen)
            self.assertIn("判断不了", err)
            with mock.patch("radar.readers.safe_curl_fetch",
                            return_value=(player(order), 200, None)) as call:
                info, _, rerr = read_youtube(YT_URL)
            self.assertIsNone(info)
            self.assertIn("en、fr", rerr)
            self.assertEqual(call.call_count, 1)

    def test_auto_track_names_the_spoken_language_in_any_order(self):
        fr, en, asr = cap("fr"), cap("en-US"), cap("en", "asr")
        for order in ([fr, en, asr], [asr, fr, en], [en, asr, fr], [fr, asr, en]):
            self.assertIs(choose_caption_track(order)[0], en)
        for order in ([fr, asr], [asr, fr]):
            self.assertIs(choose_caption_track(order)[0], asr)

    def test_regional_variants_of_one_language_pick_the_same_track_in_any_order(self):
        gb, us = cap("en-GB"), cap("en-US")
        self.assertIs(choose_caption_track([gb, us])[0], choose_caption_track([us, gb])[0])

    def test_single_human_language_is_read_and_marked_unconfirmed(self):
        with mock.patch("radar.readers.safe_curl_fetch",
                        side_effect=[(player([cap("fr")]), 200, None), (CAPTION_XML, 200, None)]):
            info, _, err = read_youtube(YT_URL)
        self.assertIsNone(err)
        self.assertEqual(info["marks"]["caption_lang_basis"], "only_track")

    def test_auto_tracks_in_two_languages_are_not_guessed(self):
        chosen, err = choose_caption_track([cap("en", "asr"), cap("es", "asr")])
        self.assertIsNone(chosen)
        self.assertIn("判断不了", err)


if __name__ == "__main__":
    unittest.main()
