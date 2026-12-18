"""Regression tests for the seven mutation-test blind spots in appendix A."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from radar.adapters import github_search
from radar.claims import validate_claims
from radar.model import RadarError, load_pack
from radar.snowball import snowball as run_snowball
from radar.verify import verify_sources
from radar.web import enrich_web

PACK = ROOT / "packs/weak-current/pack.json"


def _source(sid, url="https://example.com/a", **extra):
    out = {"id": sid, "platform": "web", "url": url, "title": sid,
           "artifact_type": "article", "access_status": "public",
           "license": "unknown", "license_status": "needs_review",
           "evidence_level": "real_artifact", "covers": ["M01"],
           "quotes": ["a real quote sentence"], "status": "selected",
           "why_selected": "test"}
    out.update(extra)
    return out


class TestBlindSpots(unittest.TestCase):
    def setUp(self):
        self.pack = load_pack(PACK)

    def test_snowball_skips_rejected_parent(self):
        parent = _source("R", "https://github.com/o/r", platform="github", status="rejected")
        with mock.patch("radar.snowball.github_forks") as forks:
            out, warnings = run_snowball([parent], self.pack)
        self.assertEqual(out, [])
        self.assertEqual(warnings, [])
        forks.assert_not_called()

    def test_enrich_web_respect_robots_skips_and_records_error(self):
        src = _source("W1", "https://example.com/doc")
        with mock.patch("radar.web.robots_allowed", return_value=False), \
                mock.patch("radar.web.fetch_text",
                           side_effect=AssertionError("robots-disallowed page fetched")):
            out, warnings = enrich_web([src], respect_robots=True)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["web_error"], "robots.txt disallowed")
        self.assertNotIn("web_extract_status", out[0])
        self.assertTrue(warnings)
        self.assertIn("robots.txt disallowed", warnings[0])

    def test_verify_sources_obeys_limit(self):
        sources = [_source("S1"), _source("S2"), _source("S3")]
        calls = []

        def fake_verify(src, timeout=20):
            calls.append(src["id"])
            out = dict(src)
            out["quote_verified"] = "true"
            return out

        with mock.patch("radar.verify.verify_source", side_effect=fake_verify):
            out, warnings = verify_sources(sources, limit=2)
        self.assertEqual(calls, ["S1", "S2"])
        self.assertEqual(len(out), 3)
        self.assertEqual(out[0]["quote_verified"], "true")
        self.assertEqual(out[1]["quote_verified"], "true")
        self.assertNotIn("quote_verified", out[2])
        self.assertEqual(warnings, [])

    def test_validate_claims_rejects_self_contradiction(self):
        data = {"schema_version": 1, "pack": "weak-current", "claims": [{
            "id": "C1", "statement": "s", "covers": ["M01"],
            "sources": ["A"], "contradicts": ["C1"]}]}
        with self.assertRaises(RadarError) as ctx:
            validate_claims(data, self.pack, {"A": {"id": "A"}})
        self.assertIn("不能指向自己", str(ctx.exception))

    def test_github_search_caps_per_page_and_supports_sort(self):
        with mock.patch("radar.adapters._curl_json", return_value=({"items": []}, None)) as curl:
            github_search("q", self.pack, limit=99)
            url = curl.call_args.args[0]
            self.assertIn("per_page=10", url)
            self.assertIn("sort=updated", url)
            github_search("q", self.pack, limit=99, sort="best-match")
            url2 = curl.call_args.args[0]
            self.assertIn("per_page=10", url2)
            self.assertNotIn("sort=updated", url2)
            self.assertNotIn("order=desc", url2)
            self.assertIn("per_page=10", url2)

    def test_github_search_reports_filtered_candidates(self):
        items = [
            {"full_name": "y/hit", "description": "弱电 报价", "topics": [],
             "html_url": "https://github.com/y/hit", "license": {"spdx_id": "MIT"}},
            {"full_name": "x/skip", "description": "nothing relevant", "topics": [],
             "html_url": "https://github.com/x/skip"},
        ]
        with mock.patch("radar.adapters._curl_json", return_value=({"items": items}, None)):
            out, warn = github_search("弱电", self.pack)
        self.assertEqual(len(out), 1)
        self.assertIn("共返回 2 条", warn)
        self.assertIn("过滤 1 条", warn)


if __name__ == "__main__":
    unittest.main()
