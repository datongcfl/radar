"""Regression tests for PR 2: quote verification, repo refs, draft quality and diff keys."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from radar.diff import diff_runs
from radar.draft import draft_source
from radar.model import (_default_title, _infer_platform, load_pack, parse_repo_ref)
from radar.snowball import parse_github_repo
from radar.state import compare_sources
from radar.verify import _repo, source_text
from radar.web import verify_quotes

PACK = ROOT / "packs/weak-current/pack.json"


class TestQuoteThreshold(unittest.TestCase):
    def test_single_char_html_and_badge_never_verify_true(self):
        cases = [
            ("a", "this is a test " * 30),
            ("的", "这是一段的正文内容 " * 60),
            ("<img src=\"https://example.com/a.png\" alt=\"logo\">",
             "hello <img src=\"https://example.com/a.png\" alt=\"logo\"> world " * 60),
            ("[![](https://img.shields.io/badge/x.svg)](https://ci.example.com)",
             "badge [![](https://img.shields.io/badge/x.svg)](https://ci.example.com) here " * 60),
        ]
        for quote, text in cases:
            self.assertEqual(verify_quotes([quote], text), "false", quote)
        self.assertNotEqual(verify_quotes(["a"], "this is a test"), "true")
        # Baseline numeric quote (3 effective chars) still verifies.
        self.assertEqual(verify_quotes(["增长5%"], "增长5％"), "true")
        self.assertEqual(verify_quotes(["弱电 工程"], "这是弱电工程报价页面"), "true")


class TestVerifyRepoAndBlocks(unittest.TestCase):
    def test_issue_and_pull_pages_do_not_use_repo_readme(self):
        html = "<html><body><main><p>Issue body sentence about the bug.</p></main></body></html>"
        for url in ("https://github.com/o/r/issues/999",
                    "https://github.com/o/r/pull/5"):
            with mock.patch("radar.verify._curl_text",
                            side_effect=AssertionError("README fetched for %s" % url)), \
                    mock.patch("radar.verify.fetch_text", return_value=(html, 200, None)) as fetch:
                text, status, err = source_text({"platform": "github", "url": url})
            self.assertIsNone(err)
            self.assertIn("Issue body sentence", text)
            fetch.assert_called_once()

    def test_readme_and_description_cannot_splice_a_quote(self):
        with mock.patch("radar.verify._curl_text", side_effect=[
                ("README ends with alpha", 200, None),
                ('{"description": "beta begins here"}', 200, None)]):
            text, _, err = source_text({"platform": "github", "url": "https://github.com/o/r"})
        self.assertIsNone(err)
        self.assertIn("README ends with alpha\n\nbeta begins here", text)
        self.assertNotEqual(verify_quotes(["alpha beta"], text), "true")

    def test_host_and_suffix_parsing(self):
        self.assertIsNone(parse_repo_ref("https://evilgithub.com/o/r"))
        self.assertIsNone(parse_github_repo("https://evilgithub.com/o/r"))
        self.assertIsNone(_repo("https://evilgithub.com/o/r"))
        ref = parse_repo_ref("https://github.com/o/my.github-tool.git")
        self.assertEqual(ref.repo, "my.github-tool")
        self.assertEqual(ref.subkind, "root")
        self.assertEqual(_repo("https://github.com/o/my.github-tool"), ("o", "my.github-tool"))
        self.assertEqual(parse_github_repo("https://github.com/o/my.github-tool"),
                         "o/my.github-tool")
        self.assertEqual(_default_title("https://github.com/o/my.github-tool"), "o/my.github-tool")
        self.assertEqual(_default_title("https://evilgithub.com/o/r"), "r")
        self.assertEqual(_infer_platform("https://www.openproject.org/docs/x"), "web")


class TestDraftQuality(unittest.TestCase):
    def test_english_readme_with_badges_and_chinese_switch(self):
        readme = (
            "<img src=\"https://example.com/logo.png\" alt=\"logo\">\n\n"
            "[![Build Status](https://img.shields.io/badge/build-passing-green.svg)]"
            "(https://ci.example.com)\n\n"
            "English | [中文](https://example.com/zh)\n\n"
            "## Overview\n\n"
            "Frigate is a complete local NVR designed for Home Assistant with AI object detection.\n\n"
            "It records video and keeps every event in a local database for review.\n\n"
            "| --- | --- |\n\n"
            "Run it on a small server and check the dashboard for live camera status.\n"
        )
        meta = {"full_name": "blakeblackshear/frigate", "description": "NVR for Home Assistant",
                "license": {"spdx_id": "MIT"}, "stargazers_count": 1000}
        pack = load_pack(PACK)
        with mock.patch("radar.draft._curl_json", return_value=(meta, None)), \
                mock.patch("radar.draft._curl_text", return_value=(readme, 200, None)):
            src, err = draft_source("https://github.com/blakeblackshear/frigate",
                                    pack, "SRC-001", covers=["S05"])
        self.assertIsNone(err)
        self.assertEqual(src["language"], "en")
        self.assertTrue(src["quotes"])
        for quote in src["quotes"]:
            lowered = quote.lower()
            self.assertNotIn("<img", lowered)
            self.assertNotIn("shields.io", lowered)
            self.assertNotIn("![", quote)
            self.assertFalse(quote.startswith("#"))
        self.assertTrue(any("complete local NVR" in q for q in src["quotes"]))

    def test_chinese_readme_stays_zh(self):
        readme = "弱电工程管理系统覆盖项目立项、合同、采购与成本管理以及竣工资料归档。\n"
        meta = {"full_name": "demo/elv", "description": "弱电管理系统",
                "license": {"spdx_id": "MIT"}, "stargazers_count": 2}
        pack = load_pack(PACK)
        with mock.patch("radar.draft._curl_json", return_value=(meta, None)), \
                mock.patch("radar.draft._curl_text", return_value=(readme, 200, None)):
            src, err = draft_source("https://github.com/demo/elv", pack, "SRC-002",
                                    covers=["M01"])
        self.assertIsNone(err)
        self.assertEqual(src["language"], "zh")


class TestDiffCanonicalKeys(unittest.TestCase):
    def _run(self, path, pack, level, sources):
        path.mkdir(parents=True, exist_ok=True)
        (path / "coverage.json").write_text(json.dumps({
            "modules": [{"id": "M01", "name": "A", "level": level}],
            "subsystems": [], "summary": {}}), encoding="utf-8")
        (path / "sources.jsonl").write_text(
            "\n".join(json.dumps(s, ensure_ascii=False) for s in sources) + "\n",
            encoding="utf-8")
        (path / "state.json").write_text(json.dumps({"pack": pack}), encoding="utf-8")

    def test_twitter_and_x_same_post_not_added_or_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            old_url = "https://twitter.com/someone/status/2133463707174977862"
            new_url = "https://x.com/someone/status/2133463707174977862"
            old_dir, new_dir = tmp / "old", tmp / "new"
            self._run(old_dir, "p", "evidence", [{"id": "S1", "url": old_url}])
            self._run(new_dir, "p", "evidence", [{"id": "S1", "url": new_url}])
            text = diff_runs(old_dir, new_dir)
            self.assertIn("新增来源：0", text)
            self.assertIn("移除来源：0", text)
            changes = compare_sources(
                [{"id": "S1", "url": old_url}], [{"id": "S1", "url": new_url}])
            self.assertEqual(changes["added"], [])
            self.assertEqual(changes["removed"], [])

    def test_different_pack_does_not_compare_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            old_dir, new_dir = tmp / "old", tmp / "new"
            self._run(old_dir, "pack-a", "mention", [{"id": "S1", "url": "https://a.example/x"}])
            self._run(new_dir, "pack-b", "strong", [{"id": "S2", "url": "https://b.example/y"}])
            text = diff_runs(old_dir, new_dir)
            self.assertIn("不同 pack", text)
            self.assertIn("无变化/不比较", text)
            self.assertNotIn("| `M01` |", text)
            self.assertIn("新增来源：1", text)
            self.assertIn("移除来源：1", text)


if __name__ == "__main__":
    unittest.main()
