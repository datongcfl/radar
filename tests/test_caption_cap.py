"""Offline tests: caption sources are capped below strong; POST goes through safe fetch."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from radar.claims import compute_confidence
from radar.coverage import compute_coverage
from radar.model import is_caption_source, level_for_source, load_pack, source_label
from radar.web import safe_curl_fetch

PACK = ROOT / "packs/weak-current/pack.json"
X_URL = "https://x.com/someone/status/2133463707174977862"
YT_URL = "https://www.youtube.com/watch?v=abcdefghijk"


def ledger_src(sid, url, covers, evidence="real_artifact", **extra):
    out = {"id": sid, "platform": "web", "url": url, "title": sid, "artifact_type": "article",
           "access_status": "public", "license": "unknown", "license_status": "needs_review",
           "evidence_level": evidence, "covers": covers, "quotes": ["an original sentence"],
           "status": "selected", "why_selected": "test",
           "quote_verified": "true", "quote_verified_by": "web"}
    out.update(extra)
    return out


class TestCaptionCap(unittest.TestCase):
    def setUp(self):
        self.pack = load_pack(PACK)

    def test_caption_source_never_reaches_strong(self):
        yt = ledger_src("YT", YT_URL, ["M02"], source_kind="youtube_captions", caption_kind="auto")
        self.assertEqual(level_for_source(yt), "evidence")
        # The cap follows the URL, so dropping the mark or renaming the platform changes nothing.
        bare = ledger_src("YT2", "https://youtu.be/abcdefghijk", ["M02"], platform="docs")
        self.assertTrue(is_caption_source(bare))
        self.assertEqual(level_for_source(bare), "evidence")
        manual = ledger_src("YT3", YT_URL, ["M02"], caption_kind="manual")
        self.assertEqual(level_for_source(manual), "evidence")
        self.assertEqual(source_label(yt), "web·机器字幕")
        self.assertEqual(source_label(manual), "web·人工字幕")

    def test_x_post_and_plain_web_are_not_capped(self):
        x = ledger_src("X1", X_URL, ["M02"], source_kind="x_post")
        self.assertFalse(is_caption_source(x))
        self.assertEqual(level_for_source(x), "strong")
        self.assertEqual(source_label(x), "web·X帖")
        self.assertEqual(level_for_source(ledger_src("W1", "https://example.com/a", ["M02"])), "strong")

    def test_captions_cannot_lift_a_row_to_strong(self):
        web_a = ledger_src("W1", "https://a.example.com/doc", ["M02"])
        web_b = ledger_src("W2", "https://b.example.org/doc", ["M02"])
        yt = ledger_src("YT", YT_URL, ["M02"], source_kind="youtube_captions")

        def level(sources):
            cov = compute_coverage(self.pack, sources)
            return [r for r in cov["modules"] if r["id"] == "M02"][0]["level"]

        self.assertEqual(level([web_a, web_b]), "strong")       # control
        self.assertEqual(level([web_a, yt]), "evidence")        # captions are not the second host
        self.assertEqual(level([yt, ledger_src("YT2", "https://youtu.be/zzzzzzzzzzz", ["M02"])]),
                         "evidence")
        self.assertEqual(level([web_a, web_b, yt]), "strong")   # and they do not drag others down

    def test_claim_confidence_stays_at_medium_or_below_on_captions(self):
        web_a = ledger_src("W1", "https://a.example.com/doc", ["M02"])
        web_b = ledger_src("W2", "https://b.example.org/doc", ["M02"])
        yt = ledger_src("YT", YT_URL, ["M02"], source_kind="youtube_captions")
        yt2 = ledger_src("YT2", "https://youtu.be/zzzzzzzzzzz", ["M02"])
        by_id = {s["id"]: s for s in (web_a, web_b, yt, yt2)}

        def conf(ids):
            return compute_confidence({"id": "C1", "statement": "s", "covers": ["M02"],
                                       "sources": ids}, by_id)

        self.assertEqual(conf(["W1", "W2"])["label"], "high")   # control
        only_captions = conf(["YT", "YT2"])
        self.assertEqual(only_captions["label"], "medium")
        self.assertEqual(only_captions["best_level"], "evidence")
        self.assertIn("single_source", only_captions["reasons"])
        mixed = conf(["W1", "YT"])
        self.assertNotEqual(mixed["label"], "high")
        self.assertIn("single_source", mixed["reasons"])


class TestSafeFetchPost(unittest.TestCase):
    DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]

    def test_post_body_goes_through_the_same_checks(self):
        calls, bodies = [], []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            bodies.append(Path(cmd[cmd.index("--data-binary") + 1][1:]).read_text(encoding="utf-8"))
            Path(cmd[cmd.index("-o") + 1]).write_text("{}", encoding="utf-8")
            return mock.Mock(returncode=0, stdout="200", stderr="")

        with mock.patch("radar.web.socket.getaddrinfo", return_value=self.DNS), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            text, status, err = safe_curl_fetch("https://api.example.com/x", data='{"a": 1}')
        self.assertIsNone(err)
        self.assertEqual((text, status), ("{}", 200))
        self.assertEqual(bodies, ['{"a": 1}'])
        self.assertIn("--resolve", calls[0])
        self.assertNotIn("-L", calls[0])
        with mock.patch("radar.web.subprocess.run") as run:
            _, _, err = safe_curl_fetch("http://127.0.0.1/x", data="{}")
        self.assertIsNotNone(err)
        run.assert_not_called()

    def test_post_never_follows_a_redirect(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            Path(cmd[cmd.index("-D") + 1]).write_text(
                "HTTP/1.1 307 Temporary Redirect\r\nLocation: https://other.example.com/x\r\n",
                encoding="utf-8")
            return mock.Mock(returncode=0, stdout="307", stderr="")

        with mock.patch("radar.web.socket.getaddrinfo", return_value=self.DNS), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            text, status, err = safe_curl_fetch("https://api.example.com/x", data="{}")
        self.assertIsNone(text)
        self.assertEqual(status, 307)
        self.assertIn("不跟随重定向", err)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
