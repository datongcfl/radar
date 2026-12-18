import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from radar.coverage import compute_coverage, gap_rows
from radar.report import render_audit_html, render_gaps, render_report
from radar.state import compare_sources, render_changes
from radar.adapters import parse_gitee_items, gitee_search, github_search, collect_github, collect_gitee
from radar.draft import draft_seeds_from_urls
from radar.fetch import apply_fetch, parse_headers
from radar.snowball import parse_github_repo, fork_source, snowball as run_snowball
from radar.web import extract_html, detect_license, apply_web, enrich_web, verify_quotes, validate_public_url, safe_curl_fetch
from radar.verify import source_text, verify_source, verify_sources
from radar.model import level_for_source
from radar.adapters import infer_covers
from radar.claims import compute_confidence, evaluate_claims, write_claims
from radar.diff import diff_runs
from radar.model import (RadarError, canonical_url, enforce_web_verification, load_pack,
                         load_seeds, merge_sources, validate_source, _infer_platform)

PACK = ROOT / "packs/weak-current/pack.json"
SEEDS = ROOT / "seeds/weak-current.json"


def src(sid, covers, evidence="readme", quotes=None, status="selected"):
    return {
        "id": sid, "platform": "github", "url": "https://example.com/%s" % sid,
        "title": sid, "artifact_type": "readme", "access_status": "public",
        "license": "MIT", "license_status": "clear", "evidence_level": evidence,
        "covers": covers, "quotes": quotes if quotes is not None else ["quote"],
        "status": status, "why_selected": "test",
        "quote_verified": "true", "quote_verified_by": "web",
    }


class TestModel(unittest.TestCase):
    def test_canonical_url(self):
        self.assertEqual(canonical_url("https://www.Example.com/a/?utm_source=x#frag"),
                         "https://example.com/a")
        self.assertEqual(canonical_url("https://example.com/a"), "https://example.com/a")
        self.assertEqual(canonical_url("http://example.com:8080/a?b=2&a=1"),
                         "https://example.com:8080/a?a=1&b=2")
        self.assertEqual(canonical_url("https://user:pw@example.com/a"),
                         "https://example.com/a")
        self.assertEqual(canonical_url("http://example.com/a"),
                         canonical_url("https://example.com/a"))
        self.assertEqual(canonical_url("http://example.com:80/a"),
                         canonical_url("https://example.com/a"))
        self.assertEqual(canonical_url("https://example.com:443/a"),
                         canonical_url("https://example.com/a"))

    def test_infer_covers_short_keywords(self):
        pack = {"modules": [
            {"id": "M01", "name": "AI", "keywords": ["ai"]},
            {"id": "M02", "name": "DC", "keywords": ["dc"]},
            {"id": "M03", "name": "UPS", "keywords": ["ups"]},
        ], "subsystems": []}
        self.assertEqual(infer_covers("maintain container", pack), [])
        self.assertEqual(infer_covers("docs and broadcast", pack), [])
        self.assertEqual(infer_covers("groups", pack), [])
        self.assertEqual(infer_covers("edge ai gateway", pack), ["M01"])
        self.assertEqual(infer_covers("UPS status", pack), ["M03"])

    def test_infer_platform_exact_host(self):
        self.assertEqual(_infer_platform("https://notgithub.com/a/b"), "web")
        self.assertEqual(_infer_platform("https://evilgitee.com/x"), "web")
        self.assertEqual(_infer_platform("https://www.github.com/a/b"), "github")

    def test_merge_keeps_covers_and_quotes(self):
        a = src("A", ["M01", "M02"], quotes=["qa"])
        b = src("B", ["M03"], evidence="production", quotes=["qb"])
        b["url"] = a["url"]
        b["access_status"] = "blocked"
        merged = merge_sources([a, b])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["covers"], ["M01", "M02", "M03"])
        self.assertEqual(merged[0]["quotes"], ["qa", "qb"])
        self.assertEqual(merged[0]["access_status"], "blocked")
        self.assertEqual(merged[0]["_merged_from"], ["A", "B"])

    def test_merge_false_quote_wins(self):
        a = src("A", ["M01"], quotes=["qa"]); a["quote_verified"] = "false"
        b = src("B", ["M01"], quotes=["qb"]); b["url"] = a["url"]; b["quote_verified"] = "unknown"
        merged = merge_sources([a, b])[0]
        self.assertEqual(merged["quote_verified"], "false")

    def test_rejected_does_not_pollute_selected(self):
        a = src("A", ["M01"], quotes=["qa"])
        b = src("B", ["M02"], quotes=["qb"], status="rejected")
        b["url"] = a["url"]
        merged = merge_sources([a, b])[0]
        self.assertEqual(merged["status"], "selected")
        self.assertEqual(merged["covers"], ["M01"])
        self.assertEqual(merged["quotes"], ["qa"])

    def test_enforce_web_verification(self):
        a = src("A", ["M01"], evidence="real_artifact")
        a["quote_verified"] = "true"; a["quote_verified_by"] = "web"
        a["quote_verified_this_run"] = False
        enforce_web_verification([a])
        self.assertEqual(a["quote_verified"], "unknown")
        self.assertIsNone(a["quote_verified_by"])
        self.assertEqual(level_for_source(a), "evidence")

    def test_merge_rejects_duplicate_ids(self):
        a = src("A", ["M01"]); b = src("A", ["M02"]); b["url"] = "https://example.com/other"
        with self.assertRaises(RadarError):
            merge_sources([a, b])

    def test_pack_and_seeds_valid(self):
        pack = load_pack(PACK)
        seeds = load_seeds(SEEDS, pack)
        self.assertEqual(len(pack["modules"]), 14)
        self.assertEqual(len(pack["subsystems"]), 23)
        self.assertEqual(len(seeds), 53)

    def test_second_pack_valid(self):
        pack = load_pack(ROOT / "packs/pet-hospital/pack.json")
        seeds = load_seeds(ROOT / "seeds/pet-hospital.json", pack)
        self.assertEqual(len(pack["modules"]), 6)
        self.assertEqual(len(pack["subsystems"]), 6)
        self.assertEqual(len(seeds), 22)

    def test_data_center_pack_valid(self):
        pack = load_pack(ROOT / "packs/data-center-ops/pack.json")
        seeds = load_seeds(ROOT / "seeds/data-center-ops.json", pack)
        self.assertEqual(len(pack["modules"]), 10)
        self.assertEqual(len(pack["subsystems"]), 16)
        self.assertEqual(len(seeds), 40)

    def test_video_pack_valid(self):
        pack = load_pack(ROOT / "packs/video-kb/pack.json")
        seeds = load_seeds(ROOT / "seeds/video-kb.json", pack)
        self.assertEqual(len(pack["modules"]), 10)
        self.assertEqual(len(pack["subsystems"]), 16)
        self.assertEqual(len(seeds), 32)

    def test_minimal_seed_defaults(self):
        pack = load_pack(PACK)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "minimal.json"
            path.write_text(json.dumps({
                "schema_version": 1, "pack": "weak-current",
                "sources": [{
                    "id": "MIN-001", "url": "https://example.com/doc",
                    "evidence_level": "docs", "covers": ["M01"],
                    "quotes": [], "status": "selected",
                }],
            }), encoding="utf-8")
            seeds = load_seeds(path, pack)
        item = seeds[0]
        self.assertEqual(item["platform"], "web")
        self.assertEqual(item["artifact_type"], "article")
        self.assertEqual(item["access_status"], "public")
        self.assertEqual(item["license"], "unknown")
        self.assertEqual(item["license_status"], "needs_review")
        self.assertEqual(item["why_selected"], "")

    def test_strict_rejects_minimal(self):
        pack = load_pack(PACK)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "minimal.json"
            path.write_text(json.dumps({
                "schema_version": 1, "pack": "weak-current",
                "sources": [{
                    "id": "MIN-001", "url": "https://example.com/doc",
                    "evidence_level": "docs", "covers": ["M01"],
                    "quotes": [], "status": "selected",
                }],
            }), encoding="utf-8")
            with self.assertRaises(RadarError):
                load_seeds(path, pack, strict=True)

    def test_bad_cover_rejected(self):
        pack = load_pack(PACK)
        with self.assertRaises(RadarError):
            validate_source(src("X", ["M99"]), pack)


class TestCoverage(unittest.TestCase):
    def setUp(self):
        self.pack = {"modules": [{"id": "M01", "name": "项目"}],
                     "subsystems": [{"id": "S01", "name": "视频"}]}

    def test_single_source_capped_at_evidence(self):
        cov = compute_coverage(self.pack, [src("A", ["M01"], evidence="real_artifact")])
        row = cov["modules"][0]
        self.assertEqual(row["level"], "evidence")
        self.assertTrue(row["single_source"])

    def test_two_sources_can_be_strong(self):
        b = src("B", ["M01"], evidence="docs")
        b["url"] = "https://other.example/B"
        cov = compute_coverage(self.pack, [
            src("A", ["M01"], evidence="real_artifact"),
            b,
        ])
        self.assertEqual(cov["modules"][0]["level"], "strong")
        self.assertFalse(cov["modules"][0]["single_source"])

    def test_same_host_is_not_strong(self):
        b = src("B", ["M01"], evidence="real_artifact")
        b["url"] = "https://example.com/B2"
        cov = compute_coverage(self.pack, [
            src("A", ["M01"], evidence="real_artifact"), b,
        ])
        self.assertEqual(cov["modules"][0]["level"], "evidence")
        self.assertEqual(cov["modules"][0]["independent_count"], 1)

    def test_mention_does_not_erase_single_source(self):
        a = src("A", ["M01"], evidence="real_artifact")
        b = src("B", ["M01"], quotes=[])
        b["url"] = "https://other.example/B"
        cov = compute_coverage(self.pack, [a, b])
        self.assertTrue(cov["modules"][0]["single_source"])
        self.assertEqual(cov["modules"][0]["evidence_count"], 1)

    def test_unverified_quote_caps_evidence(self):
        a = src("A", ["M01"], evidence="real_artifact")
        a["quote_verified"] = "unknown"
        b = src("B", ["M01"], evidence="docs"); b["url"] = "https://other.example/B"
        cov = compute_coverage(self.pack, [a, b])
        self.assertEqual(cov["modules"][0]["level"], "evidence")

    def test_human_true_is_not_strong(self):
        a = src("A", ["M01"], evidence="real_artifact")
        a["quote_verified"] = "true"; a["quote_verified_by"] = "human"
        b = src("B", ["M01"], evidence="docs"); b["url"] = "https://other.example/B"
        cov = compute_coverage(self.pack, [a, b])
        self.assertEqual(cov["modules"][0]["level"], "evidence")

    def test_false_quote_is_mention(self):
        a = src("A", ["M01"], evidence="real_artifact")
        a["quote_verified"] = "false"
        cov = compute_coverage(self.pack, [a])
        self.assertEqual(cov["modules"][0]["level"], "mention")

    def test_one_verified_one_unknown_not_strong(self):
        a = src("A", ["M01"], evidence="real_artifact")
        b = src("B", ["M01"], evidence="docs")
        b["url"] = "https://other.example/B"; b["quote_verified"] = "unknown"
        b["quote_verified_by"] = None
        cov = compute_coverage(self.pack, [a, b])
        self.assertEqual(cov["modules"][0]["level"], "evidence")
        self.assertEqual(cov["modules"][0]["verified_count"], 1)

    def test_bad_access_is_mention(self):
        a = src("A", ["M01"], evidence="production")
        a["access_status"] = "deleted"
        cov = compute_coverage(self.pack, [a])
        self.assertEqual(cov["modules"][0]["level"], "mention")

    def test_reusable_requires_clear(self):
        a = src("A", ["M01"]); a["license_status"] = "needs_review"
        b = src("B", ["M01"]); b["license_status"] = "clear"; b["url"] = "https://other.example/B"
        cov = compute_coverage(self.pack, [a, b])
        self.assertTrue(cov["modules"][0]["reusable"])

    def test_no_quote_is_mention(self):
        cov = compute_coverage(self.pack, [src("A", ["M01"], quotes=[])])
        self.assertEqual(cov["modules"][0]["level"], "mention")

    def test_rejected_does_not_count(self):
        cov = compute_coverage(self.pack, [src("A", ["M01"], status="rejected")])
        self.assertEqual(cov["modules"][0]["level"], "none")

    def test_gaps_report_includes_single_source(self):
        cov = compute_coverage(self.pack, [src("A", ["M01"], evidence="real_artifact")])
        text = render_gaps(self.pack, cov)
        self.assertIn("单源待印证", text)
        self.assertIn("M01", text)


    def test_gap_query_artifact_not_joined_list(self):
        # {artifact} 插值应取第一个 artifact，而不是把数组拼成 "readme, docs"
        pack = {"title": "T",
                "modules": [{"id": "M01", "name": "模块", "artifacts": ["readme", "docs"]}],
                "subsystems": [{"id": "S01", "name": "子", "artifacts": ["code"]}],
                "query_templates": ["{module} {artifact} 开源"]}
        cov = compute_coverage(pack, [])  # M01/S01 均无来源 → 均进 gaps
        text = render_gaps(pack, cov)
        self.assertIn("模块 readme 开源", text)
        self.assertNotIn("readme, docs", text)

    def test_gap_query_without_artifacts_field(self):
        # pack 项缺 artifacts 字段时不应崩溃，回退为"资料"
        pack = {"title": "T",
                "modules": [{"id": "M01", "name": "模块"}],
                "subsystems": [{"id": "S01", "name": "子"}],
                "query_templates": ["{module} {artifact} 开源"]}
        cov = compute_coverage(pack, [])
        text = render_gaps(pack, cov)
        self.assertIn("模块 资料 开源", text)

    def test_platform_bias_warning_single_platform(self):
        # 90%+ 来源来自单一平台时应输出平台偏置警告
        state = {"title": "T", "run_id": "r1"}
        pack = {"title": "T", "modules": self.pack["modules"], "subsystems": self.pack["subsystems"], "pack": "p", "version": "0"}
        text = render_report(pack, [src("A", ["M01"])], compute_coverage(self.pack, [src("A", ["M01"])]), state)
        self.assertIn("平台偏置", text)

    def test_platform_bias_no_warning_multi_platform(self):
        state = {"title": "T", "run_id": "r1"}
        pack = {"title": "T", "modules": self.pack["modules"], "subsystems": self.pack["subsystems"], "pack": "p", "version": "0"}
        two = [src("A", ["M01"]), src("B", ["M01"])]
        two[1]["platform"] = "gitee"
        cov = compute_coverage(self.pack, two)
        text = render_report(pack, two, cov, state)
        self.assertNotIn("平台偏置", text)

    def test_low_star_high_coverage_listed(self):
        # 低星（≤50）但覆盖 ≥2 格的来源应被列出
        state = {"title": "T", "run_id": "r1"}
        pack = {"title": "T", "modules": self.pack["modules"], "subsystems": self.pack["subsystems"], "pack": "p", "version": "0"}
        low = src("A", ["M01", "S01"])
        low["stars"] = 3
        cov = compute_coverage(self.pack, [low])
        text = render_report(pack, [low], cov, state)
        self.assertIn("低星但高覆盖", text)
        self.assertIn("覆盖 2 格", text)

    def test_render_audit_html_escapes_xss_and_blocks_js_urls(self):
        pack = {
            "pack": "xss-test", "title": '<script>alert("t")</script>', "version": "0.1.0",
            "modules": [{"id": "M01", "name": '<img src=x onerror=alert(1)>'}],
            "subsystems": [],
        }
        bad = src("BAD-1", ["M01"], quotes=['<script>alert("q")</script>'])
        bad["title"] = '<script>alert("src")</script>'
        bad["url"] = "javascript:alert(1)"
        cov = compute_coverage(pack, [bad])
        html_doc = render_audit_html(pack, [bad], cov, {"radar_version": "1.7.0", "options": {}})
        self.assertNotIn("<script>alert", html_doc)
        self.assertIn("&lt;script&gt;alert", html_doc)
        self.assertNotIn('href="javascript:', html_doc)
        self.assertNotIn("cdn.", html_doc.lower())


class TestClaims(unittest.TestCase):
    def _strong(self, sid, host):
        s = src(sid, ["M01"], evidence="real_artifact", quotes=["q"])
        s["url"] = "https://%s.example/x" % host
        return s

    def test_strong_two_hosts(self):
        by = {"A": self._strong("A", "a"), "B": self._strong("B", "b")}
        claim = {"id": "C1", "statement": "s", "covers": ["M01"],
                 "sources": ["A", "B"], "contradicts": []}
        r = compute_confidence(claim, by)
        self.assertEqual(r["confidence"], 0.8)
        self.assertEqual(r["label"], "high")
        self.assertEqual(r["reasons"], [])

    def test_single_source_cap(self):
        by = {"A": self._strong("A", "a")}
        claim = {"id": "C1", "statement": "s", "covers": ["M01"],
                 "sources": ["A"], "contradicts": []}
        r = compute_confidence(claim, by)
        self.assertEqual(r["confidence"], 0.55)
        self.assertIn("single_source", r["reasons"])

    def test_no_quote_cap(self):
        s = self._strong("A", "a"); s["quotes"] = []
        claim = {"id": "C1", "statement": "s", "covers": ["M01"],
                 "sources": ["A"], "contradicts": []}
        r = compute_confidence(claim, {"A": s})
        self.assertEqual(r["confidence"], 0.3)
        self.assertIn("no_quote", r["reasons"])

    def test_contradiction_contested(self):
        by = {"A": self._strong("A", "a"), "B": self._strong("B", "b")}
        claim = {"id": "C1", "statement": "s", "covers": ["M01"],
                 "sources": ["A", "B"], "contradicts": ["C2"]}
        r = compute_confidence(claim, by)
        self.assertEqual(r["status"], "contested")
        self.assertEqual(r["confidence"], 0.4)

    def test_unsupported_by_sources(self):
        by = {"A": self._strong("A", "a")}
        by["A"]["covers"] = ["M01"]
        claim = {"id": "BAD1", "statement": "M12 有发票", "covers": ["M12"],
                 "sources": ["A"], "contradicts": []}
        r = compute_confidence(claim, by)
        self.assertEqual(r["confidence"], 0.30)
        self.assertIn("unsupported_by_sources", r["reasons"])
        with tempfile.TemporaryDirectory() as tmp:
            row = dict(claim); row.update(r)
            write_claims(tmp, [row], {"run": "x", "pack": "weak-current"})
            text = (Path(tmp) / "review.csv").read_text(encoding="utf-8")
        self.assertIn("改主张", text)

    def test_no_verified_source_cap(self):
        by = {"A": self._strong("A", "a")}
        by["A"]["quote_verified"] = "unknown"
        claim = {"id": "C1", "statement": "s", "covers": ["M01"],
                 "sources": ["A"], "contradicts": []}
        r = compute_confidence(claim, by)
        self.assertEqual(r["confidence"], 0.4)
        self.assertIn("no_verified_source", r["reasons"])

    def test_verified_cover_mismatch(self):
        by = {"A": self._strong("A", "a")}
        claim = {"id": "C1", "statement": "s", "covers": ["M12"],
                 "sources": ["A"], "contradicts": []}
        r = compute_confidence(claim, by)
        self.assertEqual(r["confidence"], 0.3)
        self.assertIn("unsupported_by_verified_sources", r["reasons"])

    def test_proprietary_cap(self):
        by = {"A": self._strong("A", "a")}
        by["A"]["license_status"] = "proprietary"
        claim = {"id": "C1", "statement": "s", "covers": ["M01"],
                 "sources": ["A"], "contradicts": []}
        r = compute_confidence(claim, by)
        self.assertEqual(r["confidence"], 0.4)
        self.assertIn("proprietary_reference", r["reasons"])

    def test_contradiction_bidirectional(self):
        pack = load_pack(PACK)
        a = self._strong("A", "a"); b = self._strong("B", "b")
        data = {"schema_version": 1, "pack": "weak-current", "claims": [
            {"id": "C1", "statement": "A", "covers": ["M01"], "sources": ["A"], "contradicts": ["C2"]},
            {"id": "C2", "statement": "B", "covers": ["M01"], "sources": ["B"], "contradicts": []},
        ]}
        rows = {r["id"]: r for r in evaluate_claims(data, pack, [a, b])}
        self.assertEqual(rows["C1"]["status"], "contested")
        self.assertEqual(rows["C2"]["status"], "contested")
        self.assertIn("contradiction", rows["C2"]["reasons"])

    def test_csv_injection_sanitized(self):
        row = {"id": "C1", "statement": "=cmd|' /C calc'!A0", "confidence": 0.5,
               "label": "medium", "status": "open", "sources": ["A"],
               "reasons": [], "contradicts": []}
        with tempfile.TemporaryDirectory() as tmp:
            write_claims(tmp, [row], {"run": "x", "pack": "weak-current"})
            text = (Path(tmp) / "review.csv").read_text(encoding="utf-8")
        self.assertIn("'=cmd", text)

    def test_unknown_source_rejected(self):
        pack = load_pack(PACK)
        data = {"schema_version": 1, "pack": "weak-current", "claims": [{
            "id": "C1", "statement": "s", "covers": ["M01"], "sources": ["NOPE"]}]}
        with self.assertRaises(RadarError):
            evaluate_claims(data, pack, [])


class TestWeb(unittest.TestCase):
    def test_extract_html(self):
        page = extract_html("<html><head><title>弱电报价</title>"
                            "<meta name='description' content='这是一个用于弱电工程报价与成本管理的页面内容'>"
                            "</head><body><script>bad()</script><p>弱电工程报价清单与成本管理说明。</p></body></html>")
        self.assertEqual(page["title"], "弱电报价")
        self.assertNotIn("bad()", page["text"])
        self.assertTrue(page["quotes"])

    def test_detect_license(self):
        mit = "Permission is hereby granted, free of charge, to any person obtaining a copy"
        # Standard MIT header often includes a copyright 'All rights reserved' line -> MIT/clear
        self.assertEqual(detect_license(mit + "\nAll rights reserved")[:2], ("MIT", "clear"))
        # Conflicting permissive + hard proprietary notice or long non-LICENSE webpage -> needs_review
        self.assertEqual(detect_license(mit + "\n版权所有")[:2], ("MIT", "needs_review"))
        self.assertEqual(detect_license(mit + "\nProprietary notice")[:2], ("MIT", "needs_review"))
        long_corp_page = ("Enterprise commercial platform documentation. " * 90) + mit + "\nAll rights reserved."
        self.assertEqual(detect_license(long_corp_page, url="https://corp.example/docs")[:2], ("MIT", "needs_review"))
        self.assertEqual(detect_license(long_corp_page, url="https://github.com/org/repo/blob/main/LICENSE")[:2], ("MIT", "clear"))
        self.assertEqual(detect_license(mit)[:2], ("MIT", "clear"))
        self.assertEqual(detect_license("licensed under the Apache License, Version 2.0")[:2],
                         ("Apache-2.0", "clear"))
        self.assertEqual(detect_license("GNU General Public License Version 3")[:2],
                         ("GPL-3.0", "needs_review"))
        self.assertEqual(detect_license("GNU Affero General Public License")[:2],
                         ("AGPL-3.0", "needs_review"))
        self.assertEqual(detect_license("All rights reserved.")[:2], ("proprietary", "proprietary"))
        self.assertEqual(detect_license("A 项目采用 Apache 协议")[:2], ("Apache-2.0", "needs_review"))
        self.assertEqual(detect_license("MIT License")[:2], ("MIT", "needs_review"))
        self.assertEqual(detect_license("hello")[:2], ("unknown", "needs_review"))

    def test_verify_quotes(self):
        self.assertEqual(verify_quotes(["弱电 工程"], "这是弱电工程报价页面"), "true")
        self.assertEqual(verify_quotes(["不存在的句子"], "短页面"), "unknown")
        self.assertEqual(verify_quotes(["不存在的句子"], "长页面" * 200), "false")
        self.assertEqual(verify_quotes(["不存在的句子"], "长页面" * 200, truncated=True), "unknown")

    def test_extract_html_marks_truncated(self):
        page = "<html><body>" + ("padding sentence. " * 2000) + "<p>THE REAL QUOTE IS AT THE END.</p></body></html>"
        ex = extract_html(page, max_chars=2000)
        self.assertTrue(ex["truncated"])
        self.assertEqual(verify_quotes(["THE REAL QUOTE IS AT THE END."], ex["text"], truncated=ex["truncated"]), "unknown")

    def test_apply_web_empty_quotes_does_not_self_certify_strong(self):
        pack = {"pack": "p", "title": "T",
                "modules": [{"id": "M01", "name": "Alpha", "artifacts": ["docs"], "keywords": ["alpha"]}],
                "subsystems": [{"id": "S01", "name": "Beta", "artifacts": ["docs"], "keywords": ["beta"]}]}
        page = {"title": "Doc", "description": "", "truncated": False,
                "text": "Alpha is fully described in this documentation page with implementation details.",
                "quotes": ["Alpha is fully described in this documentation page with implementation details."]}
        srcs = []
        for i, host in enumerate(("a.example.com", "b.example.com"), 1):
            s = src("W%d" % i, ["M01"], evidence="real_artifact", quotes=[])
            s["platform"] = "web"
            s["url"] = "https://%s/doc" % host
            srcs.append(apply_web(s, page))
        self.assertEqual(srcs[0]["quote_verified"], "unknown")
        self.assertIsNone(srcs[0]["quote_verified_by"])
        self.assertFalse(srcs[0]["quote_verified_this_run"])
        self.assertEqual(compute_coverage(pack, srcs)["modules"][0]["level"], "evidence")

    def test_web_output_reloads_and_grades(self):
        pack = load_pack(PACK)
        source = src("W1", ["M01"], evidence="real_artifact", quotes=["弱电工程报价"])
        source["url"] = "https://example.com/w1"
        page = {"title": "T", "description": "", "quotes": [],
                "text": "弱电工程报价与成本管理说明。" * 30}
        out = apply_web(source, page)
        self.assertEqual(out["quote_verified"], "true")
        self.assertEqual(out["quote_verified_by"], "web")
        self.assertTrue(out["quote_verified_this_run"])
        loaded = validate_source({k: v for k, v in out.items()
                                  if k not in {"_merged_from"}}, pack, strict=False)
        self.assertEqual(level_for_source(loaded), "strong")

    def test_apply_web_false_quote_is_mention(self):
        source = src("W2", ["M01"], evidence="real_artifact", quotes=["不存在的句子"])
        source["url"] = "https://example.com/w2"
        out = apply_web(source, {"title": "T", "description": "", "quotes": [],
                                 "text": "长正文" * 500})
        self.assertEqual(out["quote_verified"], "false")
        self.assertEqual(level_for_source(out), "mention")

    def test_apply_web(self):
        out = apply_web({"id": "A", "url": "https://example.com", "title": "x",
                         "license": "unknown", "license_status": "needs_review"},
                        {"title": "T", "description": "",
                         "text": "Permission is hereby granted, free of charge, to any person obtaining a copy",
                         "quotes": ["q"]})
        self.assertEqual(out["license"], "MIT")
        self.assertEqual(out["license_status"], "clear")
        self.assertIn("q", out["quotes"])

    def test_chinese_quotes_not_glued(self):
        text = ("这是弱电工程报价与成本管理的第一段内容，覆盖询价、清单和毛利。"
                "这是第二段内容，说明合同、采购和施工进度的边界。")
        page = extract_html("<p>%s</p>" % text)
        self.assertGreaterEqual(len(page["quotes"]), 2)
        for q in page["quotes"]:
            self.assertLessEqual(len(q), 241)

    def test_web_404_not_success(self):
        src = {"id": "W1", "url": "https://example.com/404", "platform": "web",
               "status": "selected", "access_status": "public", "title": "x"}
        with mock.patch("radar.web.fetch_text", return_value=(None, 404, "HTTP 404")):
            out, warnings = enrich_web([src], limit=1)
        self.assertEqual(out[0]["web_error"], "HTTP 404")
        self.assertEqual(out[0]["http_status"], 404)
        self.assertNotEqual(out[0]["access_status"], "public")
        self.assertTrue(warnings)


class TestFetch(unittest.TestCase):
    def test_parse_headers_and_apply(self):
        headers = parse_headers("HTTP/2 200\r\nETag: \"abc\"\r\nLast-Modified: Wed, 01 Jan 2026 00:00:00 GMT\r\n")
        self.assertEqual(headers["etag"], '"abc"')
        out = apply_fetch({"id": "A", "url": "https://example.com"}, 200, headers, "hash1")
        self.assertEqual(out["access_status"], "public")
        self.assertEqual(out["content_hash"], "hash1")
        self.assertEqual(out["etag"], '"abc"')
        self.assertIn("last_seen", out)

    def test_apply_fetch_auth_statuses(self):
        self.assertEqual(apply_fetch({}, 401, {}, None)["access_status"], "login_required")
        self.assertEqual(apply_fetch({}, 403, {}, None)["access_status"], "blocked")
        self.assertEqual(apply_fetch({}, 404, {}, None)["access_status"], "deleted")


class TestSnowball(unittest.TestCase):
    def test_parse_github_repo(self):
        self.assertEqual(parse_github_repo("https://github.com/demo/elv"), "demo/elv")
        self.assertIsNone(parse_github_repo("https://gitee.com/demo/elv"))

    def test_fork_source_inherits_covers(self):
        parent = src("A", ["M01", "S01"])
        parent["url"] = "https://github.com/demo/elv"
        fork = {"full_name": "other/elv", "html_url": "https://github.com/other/elv",
                "stargazers_count": 1, "language": "Python", "license": {"spdx_id": "MIT"}}
        out = fork_source(fork, parent, 1)
        self.assertEqual(out["platform"], "github")
        self.assertEqual(out["covers"], ["M01", "S01"])
        self.assertEqual(out["license_status"], "clear")
        self.assertIn("fork of A", out["why_selected"])

    def test_snowball_uses_forks(self):
        parent = src("A", ["M01"])
        parent["url"] = "https://github.com/demo/elv"
        forks = [{"full_name": "other/elv", "html_url": "https://github.com/other/elv",
                  "stargazers_count": 1, "license": {"spdx_id": "MIT"}}]
        with mock.patch("radar.snowball.github_forks", return_value=(forks, None)):
            out, warns = run_snowball([parent], {"modules": [{"id": "M01", "name": "项目", "keywords": ["项目"]}], "subsystems": [{"id": "S01", "name": "子系统", "keywords": ["子系统"]}]})
        self.assertEqual(len(out), 1)
        self.assertEqual(warns, [])
        self.assertEqual(out[0]["covers"], ["M01"])


class TestGitee(unittest.TestCase):
    def test_parse_gitee_items(self):
        pack = load_pack(PACK)
        items = [{
            "full_name": "demo/elv-quote", "html_url": "https://gitee.com/demo/elv-quote",
            "description": "弱电 报价 清单", "stargazers_count": 3,
            "updated_at": "2026-11-01T00:00:00+08:00", "language": "Python",
        }]
        out = parse_gitee_items(items, pack, "弱电 报价")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["platform"], "gitee")
        self.assertEqual(out[0]["license"], "unknown")
        self.assertEqual(out[0]["license_status"], "needs_review")
        self.assertIn("M06", out[0]["covers"])

    def test_gitee_offset_ids(self):
        pack = load_pack(PACK)
        items = [{"full_name": "demo/elv", "html_url": "https://gitee.com/demo/elv",
                  "description": "弱电 报价", "stargazers_count": 1}]
        out = parse_gitee_items(items, pack, "q", id_offset=3)
        self.assertEqual(out[0]["id"], "GT-004")

    def test_github_offset_ids(self):
        pack = load_pack(PACK)
        item = {"full_name": "demo/elv", "html_url": "https://github.com/demo/elv",
                "description": "弱电 报价", "stargazers_count": 1}
        with mock.patch("radar.adapters._curl_json", return_value=({"items": [item]}, None)):
            out, err = github_search("q", pack, id_offset=5)
        self.assertIsNone(err)
        self.assertEqual(out[0]["id"], "GH-006")

    def test_gitee_without_token_is_explicit(self):
        pack = load_pack(PACK)
        got, warn = gitee_search("弱电", pack, token=None)
        self.assertEqual(got, [])
        self.assertIn("GITEE_TOKEN", warn)

    def test_multi_query_github_gitee_ids_do_not_collide(self):
        pack = load_pack(PACK)
        def gh_item(name, desc, lic="MIT"):
            return {"full_name": name, "description": desc, "topics": [],
                    "html_url": "https://github.com/" + name,
                    "license": {"spdx_id": lic}, "updated_at": "2026", "stargazers_count": 1}
        gh_responses = [
            ({"items": [gh_item("x/skip1", "nothing"), gh_item("y/hit1", "弱电 报价")]}, None),
            ({"items": [gh_item("z/hit2", "弱电 报价", "GPL-3.0"), gh_item("w/skip2", "nothing")]}, None),
            ({"items": [gh_item("u/skip3", "nothing"), gh_item("v/hit3", "弱电 报价")]}, None),
        ]
        with mock.patch("radar.adapters._curl_json", side_effect=gh_responses):
            got, warns = collect_github(pack, limit_per_query=2, max_queries=3)
        self.assertEqual(len(warns), 3)
        self.assertIn("过滤 1 条", warns[0])
        self.assertEqual([g["id"] for g in got], ["GH-001", "GH-002", "GH-003"])
        self.assertEqual(got[1]["license_status"], "needs_review")

        def gt_item(name, desc):
            return {"full_name": name, "description": desc,
                    "html_url": "https://gitee.com/" + name,
                    "license": "MIT", "updated_at": "2026", "stargazers_count": 1}
        gt_responses = [
            ([gt_item("x/skip1", "nothing"), gt_item("y/hit1", "弱电 报价")], None),
            ([gt_item("z/hit2", "弱电 报价"), gt_item("w/skip2", "nothing")], None),
            ([gt_item("u/skip3", "nothing"), gt_item("v/hit3", "弱电 报价")], None),
        ]
        gt_pack = dict(pack)
        gt_pack["source_map"] = {"gitee": ["q1", "q2", "q3"]}
        with mock.patch("radar.adapters._curl_json", side_effect=gt_responses):
            got_gt, warns_gt = collect_gitee(gt_pack, limit_per_query=2, max_queries=3, token="tok")
        self.assertEqual(len(warns_gt), 3)
        self.assertIn("过滤 1 条", warns_gt[0])
        self.assertEqual([g["id"] for g in got_gt], ["GT-001", "GT-002", "GT-003"])


class TestCLIErrors(unittest.TestCase):
    def test_missing_run_prints_fail_not_traceback(self):
        proc = subprocess.run([sys.executable, "-m", "radar", "diff", "--from", "/nope/a",
                               "--to", "/nope/b"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("[fail]", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_run_cleans_stale_scan_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            cmd = [sys.executable, "-m", "radar", "run", "--pack", str(PACK),
                   "--seeds", str(SEEDS), "--title", "T", "--out", str(out)]
            subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True)
            (out / "changes.md").write_text("stale", encoding="utf-8")
            (out / "diff.md").write_text("stale", encoding="utf-8")
            subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True)
            self.assertFalse((out / "changes.md").exists())
            self.assertFalse((out / "diff.md").exists())


class TestChanges(unittest.TestCase):
    def test_added_removed_changed(self):
        a = src("A", ["M01"]); a["quotes"] = ["old"]
        b = src("B", ["S01"])
        a2 = src("A", ["M01"]); a2["quotes"] = ["new"]
        c = src("C", ["M01"])
        result = compare_sources([a, b], [a2, c])
        self.assertEqual([x["id"] for x in result["added"]], ["C"])
        self.assertEqual([x["id"] for x in result["removed"]], ["B"])
        self.assertEqual(len(result["changed"]), 1)
        self.assertIn("quotes", result["changed"][0]["fields"])
        self.assertIn("新增", render_changes(result))

    def test_no_change(self):
        a = src("A", ["M01"])
        result = compare_sources([a], [dict(a)])
        self.assertEqual(result["added"], [])
        self.assertEqual(result["removed"], [])
        self.assertEqual(result["changed"], [])
        self.assertEqual(result["unchanged"], 1)


class TestCLI(unittest.TestCase):
    def test_run_and_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            out1 = tmp / "run1"
            subprocess.run([sys.executable, "-m", "radar", "run", "--pack", str(PACK),
                            "--seeds", str(SEEDS), "--title", "测试", "--out", str(out1)],
                           cwd=ROOT, check=True, capture_output=True, text=True)
            for name in ["sources.jsonl", "coverage.json", "toc.md", "coverage.md",
                         "gaps.md", "report.md", "audit.html", "state.json"]:
                self.assertTrue((out1 / name).exists(), name)
            audit_html = (out1 / "audit.html").read_text(encoding="utf-8")
            self.assertNotIn("cdn.", audit_html.lower())
            self.assertNotIn("<script src=", audit_html.lower())

            data = json.loads(SEEDS.read_text(encoding="utf-8"))
            data["sources"] = [s for s in data["sources"] if s["id"] != "SRC-013"]
            seeds2 = tmp / "seeds2.json"
            seeds2.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            out2 = tmp / "run2"
            subprocess.run([sys.executable, "-m", "radar", "run", "--pack", str(PACK),
                            "--seeds", str(seeds2), "--title", "测试", "--out", str(out2)],
                           cwd=ROOT, check=True, capture_output=True, text=True)
            diff = tmp / "diff.md"
            diff_runs(out1, out2, out=diff)
            text = diff.read_text(encoding="utf-8")
            self.assertIn("移除来源", text)
            self.assertIn("SRC-013", text)

            scan_out = tmp / "scan"
            subprocess.run([sys.executable, "-m", "radar", "scan", "--pack", str(PACK),
                            "--seeds", str(seeds2), "--title", "测试", "--out", str(scan_out),
                            "--since", str(out1)], cwd=ROOT, check=True, capture_output=True, text=True)
            self.assertTrue((scan_out / "diff.md").exists())
            self.assertTrue((scan_out / "changes.md").exists())
            self.assertIn("SRC-013", (scan_out / "diff.md").read_text(encoding="utf-8"))
            self.assertIn("SRC-013", (scan_out / "changes.md").read_text(encoding="utf-8"))
            state = json.loads((scan_out / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["mode"], "scan")
            self.assertEqual(state["since"], str(out1))
            self.assertEqual(state["radar_version"], "1.7.0")
            self.assertIn("radar_commit", state)
            self.assertIn("Radar: v1.7.0", (scan_out / "report.md").read_text(encoding="utf-8"))

            claims_file = tmp / "claims.json"
            claims_file.write_text(json.dumps({
                "schema_version": 1, "pack": "weak-current",
                "claims": [{"id": "C1", "statement": "测试主张", "covers": ["M01"],
                            "sources": ["SRC-001"], "contradicts": []}],
            }, ensure_ascii=False), encoding="utf-8")
            claims_out = tmp / "claims"
            subprocess.run([sys.executable, "-m", "radar", "claims", "--pack", str(PACK),
                            "--run", str(out1), "--claims", str(claims_file),
                            "--out", str(claims_out)], cwd=ROOT, check=True,
                           capture_output=True, text=True)
            self.assertTrue((claims_out / "claims.md").exists())
            self.assertTrue((claims_out / "review.csv").exists())
            self.assertEqual(json.loads((claims_out / "state.json").read_text())["radar_version"], "1.7.0")


class TestVerify(unittest.TestCase):
    def test_verify_source_true(self):
        with mock.patch("radar.verify.source_text", return_value=("弱电工程报价与成本管理说明", 200, None)):
            out = verify_source({"id": "A", "url": "https://example.com", "platform": "web",
                                 "quotes": ["弱电工程报价"]})
        self.assertEqual(out["quote_verified"], "true")
        self.assertEqual(out["quote_verified_by"], "web")
        self.assertTrue(out["quote_verified_this_run"])

    def test_verify_quotes_strip_markdown_links(self):
        text = "Please see the [website](https://apps.ankiweb.net) to learn more."
        self.assertEqual(verify_quotes(["Please see the website to learn more."], text), "true")

    def test_github_blob_file_included(self):
        with mock.patch("radar.verify._curl_text", return_value=("Templates is a core plugin.", 200, None)) as call:
            text, status, err = source_text({"platform": "github",
                                             "url": "https://github.com/o/r/blob/main/docs/T.md"})
        self.assertIsNone(err)
        self.assertIn("Templates is a core plugin", text)
        self.assertIn("/repos/o/r/contents/docs/T.md?ref=main", call.call_args.args[0])
        self.assertIn("Accept: application/vnd.github.raw", call.call_args.kwargs["headers"])

    def test_github_description_included(self):
        with mock.patch("radar.verify._curl_text", side_effect=[
                ("README body", 200, None),
                ('{"description": "repo description text"}', 200, None)]):
            text, status, err = source_text({"platform": "github",
                                             "url": "https://github.com/o/r"})
        self.assertIsNone(err)
        self.assertIn("repo description text", text)

    def test_verify_source_false(self):
        with mock.patch("radar.verify.source_text", return_value=("短", 200, None)):
            out = verify_source({"id": "A", "url": "https://example.com", "platform": "web",
                                 "quotes": ["不存在的句子"]})
        self.assertEqual(out["quote_verified"], "unknown")

    def test_verify_source_error(self):
        with mock.patch("radar.verify.source_text", return_value=(None, 500, "HTTP 500")):
            out = verify_source({"id": "A", "url": "https://example.com", "platform": "web",
                                 "quotes": ["q"]})
        self.assertEqual(out["quote_verified"], "unknown")
        self.assertIn("HTTP 500", out["quote_verify_error"])

    def test_verify_sources_skips_no_quote(self):
        out, warnings = verify_sources([{"id": "A", "url": "https://example.com", "quotes": []}])
        self.assertEqual(len(out), 1)
        self.assertEqual(warnings, [])


class TestSchemas(unittest.TestCase):
    def test_schema_files_load(self):
        for path in sorted((ROOT / "schemas").glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("$schema", data)
            self.assertIn("$id", data)


class TestAutomation(unittest.TestCase):
    def test_fail_on_change_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base"
            subprocess.run([sys.executable, "-m", "radar", "run", "--pack", str(PACK),
                            "--seeds", str(SEEDS), "--title", "T", "--out", str(base)],
                           cwd=ROOT, check=True, capture_output=True, text=True)
            seed2 = Path(tmp) / "seeds2.json"
            data = json.loads(SEEDS.read_text(encoding="utf-8"))
            data["sources"] = [x for x in data["sources"] if x["id"] != "SRC-013"]
            seed2.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            out = Path(tmp) / "scan"
            proc = subprocess.run([sys.executable, "-m", "radar", "scan", "--pack", str(PACK),
                                   "--seeds", str(seed2), "--title", "T", "--out", str(out),
                                   "--base", str(base), "--fail-on-change"],
                                  cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2)
            self.assertTrue((out / "changes.md").exists())


@unittest.skipUnless(os.name == "posix", "scan_all.sh 需要 POSIX shell；Windows 用 Git Bash 手动运行")
class TestScanAllScript(unittest.TestCase):
    def test_pointer_and_exit_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "packs").mkdir(); (root / "seeds").mkdir(); (root / "runs").mkdir()
            for name in ("weak-current", "video-kb", "pet-hospital"):
                (root / "packs" / name).mkdir()
                (root / "packs" / name / "pack.json").write_text("{}", encoding="utf-8")
                (root / "seeds" / f"{name}.json").write_text("{}", encoding="utf-8")
                (root / "runs" / f"{name}-demo").mkdir()
                (root / "runs" / f"{name}-demo" / "sentinel").write_text("x", encoding="utf-8")
            bin_dir = root / "bin"; bin_dir.mkdir()
            fake = bin_dir / "python3"
            fake.write_text('#!/usr/bin/env bash\ncase "$*" in *weak-current*) exit "${WEAK_RC:-0}";; *video-kb*) exit "${VIDEO_RC:-0}";; *) exit 0;; esac\n', encoding="utf-8")
            fake.chmod(0o755)
            env = {"PACK_ROOT": str(root/"packs"), "SEED_ROOT": str(root/"seeds"),
                   "BASE_ROOT": str(root/"runs"), "STAMP": "one",
                   "PATH": str(bin_dir) + ":" + str(Path("/usr/bin"))}
            env = dict(os.environ, **env)
            subprocess.run([str(ROOT/"scripts/scan_all.sh")], cwd=ROOT, env=env,
                           check=True, capture_output=True, text=True)
            self.assertIn("weak-current-scan-one", (root/"runs/weak-current-last.txt").read_text())
            self.assertTrue((root/"runs/weak-current-demo/sentinel").exists())
            self.assertEqual(len(list((root/"runs/weak-current-demo").iterdir())), 1)
            for name in ("weak-current", "video-kb", "pet-hospital"):
                (root / "runs" / f"{name}-scan-one").mkdir()
            # second run must use the first run as base
            log = root / "args.log"
            fake.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "' + str(log) + '"\ncase "$*" in *weak-current*) exit 0;; *video-kb*) exit 2;; *) exit 0;; esac\n', encoding="utf-8")
            fake.chmod(0o755)
            env["STAMP"] = "two"
            p = subprocess.run([str(ROOT/"scripts/scan_all.sh")], cwd=ROOT, env=env,
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 2)
            args = log.read_text()
            self.assertIn("--base " + str(root/"runs/weak-current-scan-one"), args)
            # failure must dominate change
            fake.write_text('#!/usr/bin/env bash\nexit "${WEAK_RC:-0}"\n', encoding="utf-8")
            fake.chmod(0o755)
            env["STAMP"] = "three"; env["WEAK_RC"] = "1"; env["VIDEO_RC"] = "2"
            p = subprocess.run([str(ROOT/"scripts/scan_all.sh")], cwd=ROOT, env=env,
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 1)


class TestAudit(unittest.TestCase):
    def test_ledger_audit(self):
        proc = subprocess.run([sys.executable, str(ROOT / "tools/audit_ledger.py"),
                               "--expect-strong", "9", "--expect-evidence", "20"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        proc_ph = subprocess.run([sys.executable, str(ROOT / "tools/audit_ledger.py"),
                                  "--pack", "packs/pet-hospital/pack.json",
                                  "--seeds", "seeds/pet-hospital.json",
                                  "--run", "runs/pet-hospital-demo",
                                  "--expect-strong", "12", "--expect-evidence", "0"],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(proc_ph.returncode, 0, proc_ph.stdout + proc_ph.stderr)

    def test_ledger_audit_missing_run_fails(self):
        proc = subprocess.run([sys.executable, str(ROOT / "tools/audit_ledger.py"),
                               "--run", "runs/does-not-exist"],
                              capture_output=True, text=True, timeout=30)
        self.assertNotEqual(proc.returncode, 0)


class TestDraft(unittest.TestCase):
    def test_draft_seeds_from_urls_dedup_and_validate(self):
        pack = load_pack(PACK)
        html = ("<html><head><title>弱电立项规范</title></head>"
                "<body><p>弱电项目立项与项目台账管理系统需要覆盖项目编码、立项审批与阶段跟踪的完整流程。</p>"
                "<p>Permission is hereby granted, free of charge, to any person obtaining a copy</p></body></html>")
        with mock.patch("radar.draft.fetch_text", return_value=(html, 200, None)):
            payload, warnings, skipped = draft_seeds_from_urls(
                pack,
                ["https://gitee.com/eywe-butler/eywe", "https://example.com/initiation-guide"],
                covers=["M02"],
                existing_seeds_path=SEEDS,
            )
        self.assertEqual(warnings, [])
        self.assertEqual(skipped, ["https://gitee.com/eywe-butler/eywe"])
        self.assertEqual(len(payload["sources"]), 1)
        s = payload["sources"][0]
        self.assertEqual(s["id"], "SRC-054")
        self.assertEqual(s["status"], "needs_review")
        self.assertEqual(s["quote_verified"], "unknown")
        self.assertEqual(s["license"], "MIT")
        self.assertEqual(s["license_status"], "clear")
        self.assertTrue(s["quotes"])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "draft.json"
            p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            loaded = load_seeds(p, pack, strict=False)
            self.assertEqual(len(loaded), 1)


class TestP0SecurityAndEvidenceRegressions(unittest.TestCase):
    def test_empty_string_quote_cannot_be_strong(self):
        s = src("E1", ["M01"], evidence="real_artifact", quotes=[""])
        self.assertEqual(level_for_source(s), "mention")
        s["quote_verified_this_run"] = True
        enforce_web_verification([s])
        self.assertEqual(s["quote_verified"], "unknown")
        self.assertIsNone(s["quote_verified_by"])

    def test_merge_does_not_bypass_require_web_verify(self):
        a = src("A", ["M01"], evidence="real_artifact", quotes=["verified quote"])
        a["quote_verified_this_run"] = True
        b = src("B", ["M01"], evidence="real_artifact", quotes=["unverified seed quote"])
        b["url"] = a["url"]
        b["quote_verified_this_run"] = False
        merged = merge_sources([a, b])
        self.assertEqual(len(merged), 1)
        self.assertFalse(merged[0]["quote_verified_this_run"])
        enforce_web_verification(merged)
        self.assertEqual(merged[0]["quote_verified"], "unknown")
        self.assertEqual(level_for_source(merged[0]), "evidence")

    def test_www_and_trailing_dot_count_as_same_host(self):
        pack = {"modules": [{"id": "M01", "name": "模块"}], "subsystems": []}
        a = src("A", ["M01"], evidence="real_artifact")
        a["url"] = "https://example.com/a"
        b = src("B", ["M01"], evidence="real_artifact")
        b["url"] = "https://www.example.com./b"
        cov = compute_coverage(pack, [a, b])
        row = cov["modules"][0]
        self.assertEqual(row["independent_count"], 1)
        self.assertEqual(row["level"], "evidence")

    def test_rejected_and_mention_sources_do_not_boost_claim_confidence(self):
        a = src("A", ["M01"], evidence="real_artifact", quotes=["real quote"])
        a["url"] = "https://alpha.example/a"
        rej = src("R", ["M01"], evidence="real_artifact", quotes=["rejected quote"], status="rejected")
        rej["url"] = "https://beta.example/r"
        claim = {"id": "C1", "statement": "s", "covers": ["M01"],
                 "sources": ["A", "R"], "contradicts": []}
        res = compute_confidence(claim, {"A": a, "R": rej})
        self.assertEqual(res["distinct_hosts"], 1)
        self.assertEqual(res["confidence"], 0.55)
        self.assertIn("single_source", res["reasons"])
        self.assertEqual(res["status"], "open")

        # Mention-only (no quote) different host also cannot corroborate to high
        m = src("M", ["M01"], evidence="docs", quotes=[])
        m["url"] = "https://gamma.example/m"
        res2 = compute_confidence({"id": "C2", "statement": "s", "covers": ["M01"],
                                   "sources": ["A", "M"], "contradicts": []}, {"A": a, "M": m})
        self.assertEqual(res2["distinct_hosts"], 1)
        self.assertEqual(res2["confidence"], 0.55)
        self.assertIn("single_source", res2["reasons"])

    def test_scan_rejects_same_base_and_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "same"
            subprocess.run([sys.executable, "-m", "radar", "run", "--pack", str(PACK),
                            "--seeds", str(SEEDS), "--title", "T", "--out", str(run_dir)],
                           cwd=ROOT, check=True, capture_output=True, text=True)
            sentinel = run_dir / "state.json"
            before = sentinel.read_text(encoding="utf-8")
            proc = subprocess.run([sys.executable, "-m", "radar", "scan", "--pack", str(PACK),
                                   "--seeds", str(SEEDS), "--title", "T",
                                   "--base", str(run_dir), "--out", str(run_dir)],
                                  cwd=ROOT, capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("不能指向同一目录", proc.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), before)

    def test_validate_public_url_blocks_ssrf(self):
        for bad in [
            "http://127.0.0.1:7100/api/desk",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/admin",
            "http://192.168.1.1/",
            "http://[::1]:8080/",
            "http://[::ffff:127.0.0.1]/",
            "http://localhost/secret",
            "https://user:pass@example.com/",
            "file:///etc/passwd",
        ]:
            self.assertIsNotNone(validate_public_url(bad), "Expected SSRF block for %s" % bad)
        with mock.patch("radar.web.socket.getaddrinfo",
                        return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
            self.assertIsNone(validate_public_url("https://example.com/public"))
        with mock.patch("radar.web.socket.getaddrinfo",
                        return_value=[(2, 1, 6, "", ("127.0.0.1", 80))]):
            self.assertIsNotNone(validate_public_url("https://rebind.example.com/"))

    def test_safe_curl_fetch_pins_resolved_ip_against_dns_rebinding(self):
        # First DNS lookup returns public IP; a hypothetical second lookup would return 127.0.0.1.
        # safe_curl_fetch must resolve ONCE and pass --resolve host:port:approved-ip to curl.
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text("<html>ok</html>", encoding="utf-8")
            return mock.Mock(returncode=0, stdout="200", stderr="")

        dns_seq = [
            [(2, 1, 6, "", ("93.184.216.34", 443))],
            [(2, 1, 6, "", ("127.0.0.1", 443))],
        ]
        with mock.patch("radar.web.socket.getaddrinfo", side_effect=dns_seq) as dns_mock, \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            text, status, err = safe_curl_fetch("https://rebind.example.com/page")
        self.assertIsNone(err)
        self.assertEqual(status, 200)
        self.assertEqual(text, "<html>ok</html>")
        self.assertEqual(dns_mock.call_count, 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("--resolve", calls[0])
        res_idx = calls[0].index("--resolve") + 1
        self.assertEqual(calls[0][res_idx], "rebind.example.com:443:93.184.216.34")
        self.assertNotIn("-L", calls[0])

    def test_safe_curl_fetch_revalidates_and_blocks_private_redirect(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            hdr_idx = cmd.index("-D") + 1
            Path(cmd[hdr_idx]).write_text("HTTP/1.1 302 Found\r\nLocation: http://internal.example.com/admin\r\n", encoding="utf-8")
            return mock.Mock(returncode=0, stdout="302", stderr="")

        dns_seq = [
            [(2, 1, 6, "", ("93.184.216.34", 443))],
            [(2, 1, 6, "", ("127.0.0.1", 80))],
        ]
        with mock.patch("radar.web.socket.getaddrinfo", side_effect=dns_seq), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            text, status, err = safe_curl_fetch("https://public.example.com/start")
        self.assertIsNone(text)
        self.assertIsNotNone(err)
        self.assertIn("私网", err)
        # Second hop was blocked BEFORE invoking curl a second time!
        self.assertEqual(len(calls), 1)

    def test_safe_curl_fetch_normalizes_trailing_dot_and_isolates_curlrc_and_proxy(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text("ok", encoding="utf-8")
            return mock.Mock(returncode=0, stdout="200", stderr="")

        with mock.patch("radar.web.socket.getaddrinfo",
                        return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            text, status, err = safe_curl_fetch("https://Example.COM.:443/doc?a=1")
        self.assertIsNone(err)
        self.assertEqual(status, 200)
        self.assertEqual(text, "ok")
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        # -q must be the very first argument to disable ~/.curlrc
        self.assertEqual(cmd[:2], ["curl", "-q"])
        # --noproxy '*' isolates environment proxies so DNS is never delegated to a proxy
        np_idx = cmd.index("--noproxy")
        self.assertEqual(cmd[np_idx + 1], "*")
        # --resolve host and actual URL host must both be normalized without trailing dot
        res_idx = cmd.index("--resolve")
        self.assertEqual(cmd[res_idx + 1], "example.com:443:93.184.216.34")
        self.assertEqual(cmd[-1], "https://example.com:443/doc?a=1")

    def test_malformed_url_and_port_zero_return_error_not_exception(self):
        for bad in [
            "http://[::1/",
            "http://example\uff1a80/path",
            "https://example.com:0/path",
            "http://93.184.216.34:0/",
        ]:
            err = validate_public_url(bad)
            self.assertIsNotNone(err, "Expected error for %s" % bad)
            text, status, fetch_err = safe_curl_fetch(bad)
            self.assertIsNone(text)
            self.assertEqual(status, 0)
            self.assertIsNotNone(fetch_err)

    def test_safe_curl_fetch_strips_sensitive_headers_on_cross_origin_redirect(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            hdr_idx = cmd.index("-D") + 1
            out_idx = cmd.index("-o") + 1
            if len(calls) == 1:
                Path(hdr_idx and cmd[hdr_idx]).write_text(
                    "HTTP/1.1 302 Found\r\nLocation: https://cdn.example.com/raw/readme.md\r\n",
                    encoding="utf-8",
                )
                return mock.Mock(returncode=0, stdout="302", stderr="")
            Path(cmd[out_idx]).write_text("hello", encoding="utf-8")
            return mock.Mock(returncode=0, stdout="200", stderr="")

        dns_seq = [
            [(2, 1, 6, "", ("140.82.121.6", 443))],
            [(2, 1, 6, "", ("93.184.216.34", 443))],
        ]
        headers = [
            "Authorization: Bearer ghp_secret",
            "Cookie: session=abc",
            "Proxy-Authorization: Basic xyz",
            "Accept: application/vnd.github.raw",
        ]
        with mock.patch("radar.web.socket.getaddrinfo", side_effect=dns_seq), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            text, status, err = safe_curl_fetch("https://api.github.com/repos/o/r/contents/README.md", headers=headers)
        self.assertIsNone(err)
        self.assertEqual(status, 200)
        self.assertEqual(text, "hello")
        self.assertEqual(len(calls), 2)
        # First hop carries all caller headers
        self.assertIn("Authorization: Bearer ghp_secret", calls[0])
        # Second hop (cross-origin) strips sensitive headers while keeping Accept
        hop2_str = " ".join(calls[1]).lower()
        self.assertNotIn("authorization:", hop2_str)
        self.assertNotIn("cookie:", hop2_str)
        self.assertNotIn("proxy-authorization:", hop2_str)
        self.assertIn("Accept: application/vnd.github.raw", calls[1])

    def test_compare_sources_tracks_status_and_quote_verified(self):
        old = src("A", ["M01"])
        new = dict(old)
        new["status"] = "needs_review"
        new["quote_verified"] = "unknown"
        res = compare_sources([old], [new])
        self.assertEqual(len(res["changed"]), 1)
        self.assertIn("status", res["changed"][0]["fields"])
        self.assertIn("quote_verified", res["changed"][0]["fields"])


class TestEvidenceIntegrity(unittest.TestCase):
    """Regression tests for the 2026-12-16 review (quote verify + claim scoring)."""

    def test_norm_keeps_decimal_point(self):
        body = "Use 15 seconds for the timeout. " * 20
        self.assertNotEqual(verify_quotes(["Use 1.5 seconds"], body), "true")
        self.assertEqual(verify_quotes(["Use 1.5 seconds"], "Use 1.5 seconds here"), "true")
        self.assertNotEqual(verify_quotes(["about 1,000 users"], "about 1000 users " * 30), "true")

    def test_norm_still_ignores_layout_noise(self):
        self.assertEqual(verify_quotes(["弱电 工程"], "这是弱电工程报价页面"), "true")
        self.assertEqual(verify_quotes(["find 57% of WCAG issues"],
                                       "you can find **57% of\nWCAG issues** automatically"), "true")
        self.assertEqual(verify_quotes(["Step 3. Next, run it"], "step 3.  next run it"), "true")

    def test_apply_web_keeps_curated_quotes_untouched(self):
        quotes = ["q%d 弱电工程报价" % i for i in range(6)]
        source = src("W3", ["M01"], quotes=list(quotes))
        page = {"title": "T", "description": "", "quotes": ["Skip to main content"],
                "text": " ".join(quotes) + " Skip to main content"}
        once = apply_web(source, page)
        twice = apply_web(once, page)
        self.assertEqual(once["quotes"], quotes)
        self.assertEqual(twice["quotes"], quotes)
        self.assertEqual(once["quote_verified"], "true")

    def test_apply_web_fills_candidates_only_when_empty(self):
        source = src("W4", ["M01"], quotes=[])
        out = apply_web(source, {"title": "T", "description": "", "quotes": ["candidate sentence"],
                                 "text": "candidate sentence " * 40})
        self.assertEqual(out["quotes"], ["candidate sentence"])
        self.assertEqual(out["quote_verified"], "unknown")

    def test_apply_web_meta_description_is_not_body_evidence(self):
        quote = "This sentence only lives in the meta description."
        source = src("W5", ["M01"], quotes=[quote])
        page = extract_html("<html><head><title>T</title><meta name='description' content='%s'>"
                            "</head><body><p>%s</p></body></html>" % (quote, "Unrelated body text. " * 40))
        out = apply_web(source, page)
        self.assertNotEqual(out["quote_verified"], "true")

    def _two(self, second_verified):
        a = src("A", ["M01"]); a["url"] = "https://a.example.com/x"
        b = src("B", ["M01"]); b["url"] = "https://b.example.com/y"
        b["quote_verified"] = second_verified
        return {"A": a, "B": b}

    def test_claim_unverified_second_source_is_single_source(self):
        claim = {"id": "C1", "statement": "s", "covers": ["M01"], "sources": ["A", "B"]}
        r = compute_confidence(claim, self._two("false"))
        self.assertIn("single_source", r["reasons"])
        self.assertEqual(r["status"], "open")
        self.assertLessEqual(r["confidence"], 0.55)
        self.assertEqual(r["counted_sources"], 1)

    def test_claim_two_verified_hosts_still_accepted(self):
        claim = {"id": "C1", "statement": "s", "covers": ["M01"], "sources": ["A", "B"]}
        r = compute_confidence(claim, self._two("true"))
        self.assertEqual(r["reasons"], [])
        self.assertEqual(r["status"], "accepted")

    def test_claim_same_host_twice_is_single_source(self):
        by = self._two("true")
        by["B"]["url"] = "https://a.example.com/other"
        claim = {"id": "C1", "statement": "s", "covers": ["M01"], "sources": ["A", "B"]}
        self.assertIn("single_source", compute_confidence(claim, by)["reasons"])

    def test_claim_zero_verified_keeps_040_cap(self):
        by = self._two("unknown")
        by["A"]["quote_verified"] = "unknown"
        claim = {"id": "C1", "statement": "s", "covers": ["M01"], "sources": ["A", "B"]}
        r = compute_confidence(claim, by)
        self.assertIn("no_verified_source", r["reasons"])
        self.assertLessEqual(r["confidence"], 0.40)

    def test_claim_partial_cover_is_not_accepted(self):
        claim = {"id": "C1", "statement": "s", "covers": ["M01", "M10"], "sources": ["A", "B"]}
        r = compute_confidence(claim, self._two("true"))
        self.assertIn("partial_cover", r["reasons"])
        self.assertEqual(r["uncovered"], ["M10"])
        self.assertNotEqual(r["status"], "accepted")

    def test_contradiction_rule_survives(self):
        claim = {"id": "C1", "statement": "s", "covers": ["M01"], "sources": ["A", "B"],
                 "contradicts": ["C2"]}
        r = compute_confidence(claim, self._two("true"))
        self.assertEqual(r["status"], "contested")
        self.assertLessEqual(r["confidence"], 0.40)

    def test_quote_cannot_cut_a_number_in_half(self):
        self.assertNotEqual(verify_quotes(["5 seconds"], "wait 1.5 seconds " * 30), "true")
        self.assertNotEqual(verify_quotes(["wait 1"], "wait 1.5 seconds " * 30), "true")
        self.assertNotEqual(verify_quotes(["takes 5 seconds"], "takes 15 seconds " * 30), "true")
        self.assertEqual(verify_quotes(["5 seconds"], "wait 5 seconds then go"), "true")
        self.assertEqual(verify_quotes(["top-5 results"], "the top 5 results are"), "true")

    def test_sign_before_number_matters(self):
        self.assertNotEqual(verify_quotes(["变化为+5%"], "本季度变化为-5%。" * 60), "true")
        self.assertEqual(verify_quotes(["变化为-5%"], "本季度变化为-5%。"), "true")

    def test_punctuation_only_quote_never_verifies(self):
        self.assertNotEqual(verify_quotes(["..."], "任意正文内容。" * 80), "true")
        self.assertNotEqual(verify_quotes(["real words", "…"], "real words " * 60), "true")

    def test_rejected_source_cannot_fill_a_cover(self):
        by = self._two("true")
        c = src("C", ["M10"], status="rejected"); c["url"] = "https://c.example.com/z"
        by["C"] = c
        claim = {"id": "C1", "statement": "s", "covers": ["M01", "M10"], "sources": ["A", "B", "C"]}
        r = compute_confidence(claim, by)
        self.assertIn("partial_cover", r["reasons"])
        self.assertIn("M10", r["uncovered"])
        self.assertNotEqual(r["status"], "accepted")

    def test_sign_after_latin_word_and_space_matters(self):
        self.assertNotEqual(verify_quotes(["growth +5%"], "growth -5% this quarter. " * 30), "true")
        self.assertEqual(verify_quotes(["growth -5%"], "growth -5% this quarter."), "true")

    def test_percent_is_not_permille(self):
        self.assertNotEqual(verify_quotes(["利率为5%"], "本期利率为5‰。" * 60), "true")
        self.assertEqual(verify_quotes(["利率为5%"], "本期利率为5%。"), "true")

    def test_marketing_source_cannot_fill_a_cover(self):
        by = self._two("true")
        c = src("C", ["M10"], evidence="marketing"); c["url"] = "https://c.example.com/z"
        by["C"] = c
        claim = {"id": "C1", "statement": "s", "covers": ["M01", "M10"], "sources": ["A", "B", "C"]}
        r = compute_confidence(claim, by)
        self.assertIn("partial_cover", r["reasons"])
        self.assertNotEqual(r["status"], "accepted")

    def test_number_meaning_table(self):
        pad = " 其余正文内容用来凑够长度。" * 40
        wrong = [("增长 + 5%", "增长 - 5%"), ("利率为5 %", "利率为5 ‰"),
                 ("timeout .5 seconds", "timeout 5 seconds"),
                 ("timeout 5 seconds", "timeout .5 seconds"),
                 ("延迟 <5 秒", "延迟 >5 秒"), ("costs $5", "costs €5"),
                 ("increase of 5", "increase of 5%"), ("costs 5", "costs $ 5 only"),
                 ("ratio 16:9", "ratio 169"), ("温度 5 度", "温度 -5 度")]
        for quote, body in wrong:
            self.assertNotEqual(verify_quotes([quote], body + pad), "true", (quote, body))
        right = [("增长 + 5%", "增长 +5%"), ("利率为5 %", "利率为 5%"),
                 ("timeout .5 seconds", "timeout  .5 seconds"),
                 ("延迟 <5 秒", "延迟 < 5 秒"), ("costs $5", "costs $ 5"),
                 ("has 5 items", "it has (5 items) now"), ("version 3", "see version 3. Next"),
                 ("version 3", "**version 3**, then"), ("5 items", "1) 5 items"),
                 ("WCAG 2.1 AA", "meets WCAG 2.1 AA."), ("top-5 results", "top 5 results")]
        for quote, body in right:
            self.assertEqual(verify_quotes([quote], body), "true", (quote, body))

    def test_number_meaning_table_round4(self):
        pad = " 其余正文内容用来凑够长度。" * 40
        wrong = [("延迟 >=5 秒", "延迟 <=5 秒"), ("利润 $5 million", "利润 -$5 million"),
                 ("利润 -$5 million", "利润 $5 million"), ("延迟 >5 秒", "延迟 >=5 秒")]
        for quote, body in wrong:
            self.assertNotEqual(verify_quotes([quote], body + pad), "true", (quote, body))
        right = [("增长5%", "增长5%。2025年持平"), ("5 items", "1. 5 items"),
                 ("延迟 >=5 秒", "延迟 >= 5 秒"), ("利润 -$5 million", "利润 - $5 million"),
                 ("2025年持平", "增长5%。2025年持平"), ("in 2024", "in 2024, 30 teams joined"),
                 ("30 teams joined", "in 2024, 30 teams joined"), ("1,000 users", "over 1,000 users")]
        for quote, body in right:
            self.assertEqual(verify_quotes([quote], body), "true", (quote, body))

    def test_fullwidth_and_ranges(self):
        pad = " 其余正文内容用来凑够长度。" * 40
        wrong = [("增长5%", "增长－5%"), ("5 years", "3–5 years"), ("-5 years", "3 - 5 years"),
                 ("5 years", "3 - 5 years"), ("3 years", "3–5 years")]
        for quote, body in wrong:
            self.assertNotEqual(verify_quotes([quote], body + pad), "true", (quote, body))
        right = [("增长5%", "增长5％"), ("增长-5%", "增长－5%"), ("3-5 years", "3–5 years"),
                 ("3–5 years", "3 - 5 years"), ("２０２５年", "2025年发布")]
        for quote, body in right:
            self.assertEqual(verify_quotes([quote], body), "true", (quote, body))


class TestFakeIpOptIn(unittest.TestCase):
    def _dns(self, addr):
        return mock.patch("radar.web.socket.getaddrinfo",
                          return_value=[(2, 1, 6, "", (addr, 443))])

    def test_fake_ip_blocked_by_default_with_hint(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RADAR_ALLOW_FAKE_IP", None)
            with self._dns("198.18.55.43"):
                err = validate_public_url("https://example.com/x")
        self.assertIsNotNone(err)
        self.assertIn("RADAR_ALLOW_FAKE_IP", err)

    def test_fake_ip_allowed_only_when_opted_in(self):
        with mock.patch.dict(os.environ, {"RADAR_ALLOW_FAKE_IP": "1"}):
            with self._dns("198.18.55.43"):
                self.assertIsNone(validate_public_url("https://example.com/x"))
            with self._dns("198.19.255.254"):
                self.assertIsNone(validate_public_url("https://example.com/x"))

    def test_opt_in_does_not_open_anything_else(self):
        with mock.patch.dict(os.environ, {"RADAR_ALLOW_FAKE_IP": "1"}):
            for addr in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254",
                         "100.64.0.1", "172.16.0.1", "0.0.0.0"):
                with self._dns(addr):
                    self.assertIsNotNone(validate_public_url("https://example.com/x"), addr)
            # IP literals in the range stay blocked: only DNS answers qualify.
            self.assertIsNotNone(validate_public_url("http://198.18.0.1/admin"))
            self.assertIsNotNone(validate_public_url("http://localhost/secret"))

    def test_opt_in_value_must_be_explicit(self):
        with mock.patch.dict(os.environ, {"RADAR_ALLOW_FAKE_IP": "0"}):
            with self._dns("198.18.55.43"):
                self.assertIsNotNone(validate_public_url("https://example.com/x"))

    def _cmd_for(self, addr, env):
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            Path(cmd[cmd.index("-o") + 1]).write_text("hello", encoding="utf-8")
            return mock.Mock(returncode=0, stdout="200", stderr="")

        from radar.web import safe_curl_fetch
        with mock.patch.dict(os.environ, env), self._dns(addr), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            text, status, err = safe_curl_fetch("https://example.com/x")
        self.assertIsNone(err)
        return seen["cmd"]

    def test_fake_ip_request_goes_through_user_proxy(self):
        cmd = self._cmd_for("198.18.55.43", {"RADAR_ALLOW_FAKE_IP": "1"})
        self.assertNotIn("--noproxy", cmd)
        self.assertNotIn("--resolve", cmd)
        self.assertEqual(cmd[1], "-q")
        self.assertNotIn("-L", cmd)

    def test_public_ip_stays_pinned_even_when_opted_in(self):
        cmd = self._cmd_for("93.184.216.34", {"RADAR_ALLOW_FAKE_IP": "1"})
        self.assertIn("--noproxy", cmd)
        self.assertIn("--resolve", cmd)


class TestWebCleanExtraction(unittest.TestCase):
    def test_strips_nav_header_footer_cookie_and_prefers_main(self):
        html = (
            "<html><head><title>PX4 Tech Specs</title></head><body>"
            "<header><nav><a href='/'>Products</a> <a href='/sales'>Contact Sales</a></nav></header>"
            "<div class='cookie-banner'>Accept all cookies and privacy policy.</div>"
            "<aside>Related Links and Sidebar Menu</aside>"
            "<main><article>"
            "<h1>PX4 Intelligent Rack PDU</h1>"
            "<p>The PX4 series supports billing grade metering at the inlet and outlet level.</p>"
            "<p>Each outlet provides real-time current, voltage, and active power telemetry.</p>"
            "</article></main>"
            "<footer>Copyright 2026 Example Corp. All rights reserved.</footer>"
            "</body></html>"
        )
        page = extract_html(html)
        self.assertNotIn("Contact Sales", page["text"])
        self.assertNotIn("Accept all cookies", page["text"])
        self.assertNotIn("Sidebar Menu", page["text"])
        self.assertIn("PX4 Intelligent Rack PDU", page["text"])
        self.assertIn("All rights reserved", page["license_text"])
        self.assertTrue(page["quotes"])
        self.assertFalse(any("Accept all cookies" in q or "Contact Sales" in q for q in page["quotes"]))

    def test_block_and_table_boundaries_preserved_and_verified(self):
        html = (
            "<html><body><main>"
            "<h2>Metering Matrix</h2>"
            "<p>Inlet metering is standard across all units.</p>"
            "<table><tr><th>Model</th><th>Metering</th></tr>"
            "<tr><td>PX 4000</td><td>Outlet Metered</td></tr>"
            "<tr><td>PX 1000</td><td>Input Metered</td></tr></table>"
            "</main></body></html>"
        )
        page = extract_html(html)
        self.assertIn("Metering Matrix\n\nInlet metering is standard across all units.", page["text"])
        self.assertIn("PX 4000 | Outlet Metered", page["text"])
        self.assertIn("PX 1000 | Input Metered", page["text"])
        self.assertEqual(verify_quotes(["PX 4000 Outlet Metered"], page["verify_text"]), "true")

    def test_cross_block_splice_rejected_but_inline_tags_verified(self):
        pad = "<p>" + ("Additional specification detail for body length. " * 10) + "</p>"
        html_heading = "<html><body><main><h1>Outlet metering</h1><p>is standard.</p>" + pad + "</main></body></html>"
        page_heading = extract_html(html_heading)
        self.assertEqual(verify_quotes(["Outlet metering is standard."], page_heading["verify_text"]), "false")

        html_paras = "<html><body><main><p>First paragraph sentence.</p><p>Second paragraph sentence.</p>" + pad + "</main></body></html>"
        page_paras = extract_html(html_paras)
        self.assertEqual(verify_quotes(["First paragraph sentence. Second paragraph sentence."], page_paras["verify_text"]), "false")

        html_inline = "<html><body><main><p>Outlet <strong>metering</strong> is <a href='/spec'>standard</a>.</p></main></body></html>"
        page_inline = extract_html(html_inline)
        self.assertEqual(verify_quotes(["Outlet metering is standard."], page_inline["verify_text"]), "true")

    def test_sibling_section_verified_when_article_over_200_chars_and_truncated_unknown(self):
        from radar.verify import verify_source
        article_body = "Primary article overview sentence with enough characters to exceed two hundred characters easily. " * 4
        sibling_quote = "Exact sibling section quote for verification."
        html = (
            "<html><body>"
            f"<article><p>{article_body}</p></article>"
            f"<section><p>{sibling_quote}</p></section>"
            "</body></html>"
        )
        with mock.patch("radar.verify.fetch_text", return_value=(html, 200, None)):
            res = verify_source({"id": "S1", "platform": "web", "url": "https://example.com/doc",
                                 "quotes": [sibling_quote]})
        self.assertEqual(res["quote_verified"], "true")

        page = extract_html(html, max_chars=250)
        self.assertTrue(page["verify_truncated"])
        out = apply_web({"id": "S1", "url": "https://example.com/doc", "quotes": [sibling_quote]}, page)
        self.assertEqual(out["quote_verified"], "unknown")

    def test_nav_and_cta_only_page_yields_empty_quotes_and_metadata(self):
        pack = load_pack(PACK)
        cta = "<p>Contact sales today to speak with our enterprise team.</p>" * 12
        html = (
            "<html><head><title>Vendor Landing</title></head><body>"
            "<nav><a href='/a'>Products</a> <a href='/b'>Pricing</a></nav>"
            f"{cta}"
            "<footer>Permission is hereby granted, free of charge, to any person obtaining a copy</footer>"
            "</body></html>"
        )
        page = extract_html(html)
        self.assertEqual(page["quotes"], [])
        with mock.patch("radar.draft.fetch_text", return_value=(html, 200, None)):
            payload, warnings, _ = draft_seeds_from_urls(pack, ["https://example.com/cta-only"], covers=["M01"])
        self.assertEqual(warnings, [])
        self.assertEqual(payload["sources"][0]["quotes"], [])
        self.assertEqual(payload["sources"][0]["evidence_level"], "metadata")
        self.assertEqual(payload["sources"][0]["license"], "MIT")

    def test_web_draft_title_alone_does_not_trigger_covers_but_explicit_covers_kept(self):
        pack = load_pack(PACK)
        html = (
            "<html><head><title>BOQ 报价清单</title></head><body><main>"
            "<p>日常巡检记录设备运行状态与现场维保工单闭环。</p>"
            "</main></body></html>"
        )
        with mock.patch("radar.draft.fetch_text", return_value=(html, 200, None)):
            auto_payload, _, _ = draft_seeds_from_urls(pack, ["https://example.com/patrol"])
            explicit_payload, _, _ = draft_seeds_from_urls(pack, ["https://example.com/patrol"], covers=["M06"])
        auto_covers = auto_payload["sources"][0]["covers"]
        self.assertNotIn("M06", auto_covers)
        self.assertIn("M13", auto_covers)
        self.assertEqual(explicit_payload["sources"][0]["covers"], ["M06"])

    def test_reachable_pdf_records_public_access_and_unsupported_format_in_report(self):
        from radar.report import render_audit_html, render_report
        pack = load_pack(PACK)
        src_item = {"id": "PDF-1", "url": "https://example.com/manual.pdf", "platform": "web",
                    "title": "Manual PDF", "status": "selected", "access_status": "public",
                    "license": "unknown", "license_status": "needs_review",
                    "evidence_level": "docs", "covers": ["M01"], "quotes": []}
        with mock.patch("radar.web.fetch_text",
                        return_value=(None, 200, "不支持直接抽取 PDF 二进制内容（请人工核对或提供 HTML 文档页）")):
            out, warnings = enrich_web([src_item], limit=1)
        self.assertEqual(out[0]["http_status"], 200)
        self.assertEqual(out[0]["access_status"], "public")
        self.assertEqual(out[0]["web_extract_status"], "unsupported_format")
        self.assertTrue(warnings)

        cov = compute_coverage(pack, out)
        state = {"run_id": "r1", "title": "T", "created_at": "2026-12-18T00:00:00",
                 "radar_version": "0.1", "options": {"web": True}}
        md = render_report(pack, out, cov, state)
        html_rep = render_audit_html(pack, out, cov, state)
        self.assertIn("format=unsupported", md)
        self.assertIn("人工阅读", md)
        self.assertIn("格式不支持自动抽取", html_rep)
        self.assertNotIn("网页读取失败", html_rep)

    def test_void_tags_and_tailwind_classes_and_js_tabs_do_not_drop_body(self):
        html = (
            "<html><body>"
            "<header><form><input type='search' name='q'><br><img src='logo.png'></form></header>"
            "<div class='grid [--fd-header-height:0px] [--fd-sidebar-width:268px]'>"
            "<section class='tabcontent' style='display:none'>"
            "<p>SmartHotel360 has implemented a Hotel Management solution built on Azure Digital Twins.</p>"
            "<p>Power feeds can be designated as primary or redundant in rack configurations.</p>"
            "</section></div>"
            "</body></html>"
        )
        page = extract_html(html)
        self.assertIn("SmartHotel360 has implemented a Hotel Management solution", page["text"])
        self.assertIn("Power feeds can be designated as primary or redundant", page["text"])

    def test_header_only_page_not_treated_as_body_and_footer_license_kept(self):
        html = (
            "<html><body>"
            "<header><p>Only header navigation text exists on this minimal landing page.</p></header>"
            "<footer>Permission is hereby granted, free of charge, to any person obtaining a copy</footer>"
            "</body></html>"
        )
        page = extract_html(html)
        self.assertEqual(page["text"], "")
        self.assertEqual(page["quotes"], [])
        out = apply_web({"id": "W1", "url": "https://example.com/doc", "title": "x",
                         "license": "unknown", "license_status": "needs_review"}, page)
        self.assertEqual(out["license"], "MIT")
        self.assertEqual(out["license_status"], "clear")

    def test_binary_and_pdf_guard_allows_json_and_blocks_pdf(self):
        from radar.web import _detect_binary_response, safe_curl_fetch
        self.assertIsNone(_detect_binary_response("Content-Type: application/json; charset=utf-8\r\n", b'{"ok":true}'))
        self.assertIsNone(_detect_binary_response("Content-Type: text/plain\r\n", b"hello"))
        self.assertIn("PDF", _detect_binary_response("Content-Type: application/pdf\r\n", b"%PDF-1.7"))
        self.assertIn("PDF", _detect_binary_response("Content-Type: text/html\r\n", b"%PDF-1.4\n..."))
        self.assertIn("二进制", _detect_binary_response("Content-Type: application/octet-stream\r\n", b"abc"))
        self.assertIn("二进制", _detect_binary_response("Content-Type: text/html\r\n", b"abc\x00def"))

        def fake_pdf_run(cmd, **kw):
            Path(cmd[cmd.index("-D") + 1]).write_text("HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n", encoding="utf-8")
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"%PDF-1.7\n%binary")
            return mock.Mock(returncode=0, stdout="200", stderr="")

        with mock.patch("radar.web.resolve_public_url", return_value=("https://example.com/a.pdf", "93.184.216.34", "example.com", 443, None)), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_pdf_run):
            text, status, err = safe_curl_fetch("https://example.com/a.pdf")
        self.assertIsNone(text)
        self.assertEqual(status, 200)
        self.assertIn("PDF", err)

    def test_draft_ignores_nav_for_covers_and_warns_on_pdf(self):
        pack = load_pack(PACK)
        html = (
            "<html><head><title>工程日志工具</title></head><body>"
            "<nav><a href='/bidding'>报价 投标 清单 BOQ</a></nav>"
            "<main><p>施工日志与进度计划记录每日现场施工进度与隐蔽工程整改情况。</p></main>"
            "</body></html>"
        )
        with mock.patch("radar.draft.fetch_text", return_value=(html, 200, None)):
            payload, warnings, _ = draft_seeds_from_urls(pack, ["https://example.com/log"])
        self.assertEqual(warnings, [])
        self.assertEqual(len(payload["sources"]), 1)
        covers = payload["sources"][0]["covers"]
        self.assertIn("M09", covers)
        self.assertNotIn("M06", covers)

        with mock.patch("radar.draft.fetch_text", return_value=(None, 200, "不支持直接抽取 PDF 二进制内容")):
            payload2, warnings2, _ = draft_seeds_from_urls(pack, ["https://example.com/spec.pdf"])
        self.assertEqual(len(payload2["sources"]), 0)
        self.assertTrue(any("PDF" in w for w in warnings2))

    def test_long_paragraph_not_truncated_during_draft_covers_and_docs_level(self):
        from radar.web import non_boilerplate_text
        pack = load_pack(PACK)
        long_para = (
            "This engineering delivery workspace coordinates field survey records, "
            "equipment inventory tracking, construction progress logs, hidden work "
            "acceptance checklists, maintenance ticket dispatch, role permission "
            "auditing, supplier price comparison sheets, and delivery handoff "
            "workflows across multi-site building integration teams while "
            "continuously reconciling material consumption and producing the final "
            "BOQ."
        )
        self.assertGreater(len(long_para), 350)
        self.assertNotIn("…", non_boilerplate_text(long_para))
        html = f"<html><head><title>工程平台</title></head><body><main><p>{long_para}</p></main></body></html>"
        with mock.patch("radar.draft.fetch_text", return_value=(html, 200, None)):
            payload, warnings, _ = draft_seeds_from_urls(pack, ["https://example.com/long-body"])
        self.assertEqual(warnings, [])
        src_out = payload["sources"][0]
        self.assertEqual(src_out["evidence_level"], "docs")
        self.assertIn("M06", src_out["covers"])

    def test_pdf_then_html_clears_stale_unsupported_format_and_updates_reports(self):
        from radar.report import render_audit_html, render_report
        from radar.verify import verify_source
        pack = load_pack(PACK)
        quote = "PX4 supports inlet and outlet metering across all circuits."
        src_item = {"id": "SRC-REPLAY", "url": "https://example.com/spec", "platform": "web",
                    "title": "Spec", "status": "selected", "access_status": "public",
                    "license": "unknown", "license_status": "needs_review",
                    "evidence_level": "docs", "covers": ["M01"], "quotes": [quote]}
        with mock.patch("radar.web.fetch_text",
                        return_value=(None, 200, "不支持直接抽取 PDF 二进制内容（请人工核对或提供 HTML 文档页）")):
            pdf_out, _ = enrich_web([src_item], limit=1)
        self.assertEqual(pdf_out[0]["access_status"], "public")
        self.assertEqual(pdf_out[0]["web_extract_status"], "unsupported_format")

        html = f"<html><body><main><p>{quote}</p></main></body></html>"
        with mock.patch("radar.web.fetch_text", return_value=(html, 200, None)):
            html_out, warnings = enrich_web(pdf_out, limit=1)
        self.assertEqual(warnings, [])
        self.assertEqual(html_out[0]["quote_verified"], "true")
        self.assertNotIn("web_extract_status", html_out[0])
        self.assertNotIn("web_error", html_out[0])

        cov = compute_coverage(pack, html_out)
        state = {"run_id": "r2", "title": "T", "created_at": "2026-12-18T00:00:00",
                 "radar_version": "0.1", "options": {"web": True}}
        md = render_report(pack, html_out, cov, state)
        html_rep = render_audit_html(pack, html_out, cov, state)
        self.assertNotIn("format=unsupported", md)
        self.assertNotIn("格式不支持自动抽取", html_rep)
        self.assertIn("引文匹配", html_rep)

        with mock.patch("radar.verify.fetch_text", return_value=(html, 200, None)):
            ver_out = verify_source(pdf_out[0])
        self.assertEqual(ver_out["quote_verified"], "true")
        self.assertNotIn("web_extract_status", ver_out)
        self.assertNotIn("quote_verify_error", ver_out)


if __name__ == "__main__":
    unittest.main()
