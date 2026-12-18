"""Offline audit report regression fixtures; no live verification requests."""
import json
import unittest
from html.parser import HTMLParser

from radar.coverage import compute_coverage
from radar.report import render_audit_html


def source(sid, covers, **fields):
    return {
        "id": sid, "url": "https://example.invalid/" + sid, "title": sid, "platform": "web",
        "covers": covers, "quotes": ["Sample quote"], "status": "selected",
        "evidence_level": "docs", "license_status": "clear", **fields,
    }


def audit_fixture():
    pack = {
        "pack": "sample", "title": "Audit fixture",
        "modules": [{"id": unit, "name": label} for unit, label in
                    (("M01", "Zero"), ("M02", "One"), ("M03", "Ordered"))],
        "subsystems": [],
    }
    sources = [
        source("ordered-a", ["M03"], quote_verified="true", quote_verified_by="human"),
        source("one-source", ["M02"], quote_verified="true", quote_verified_by="web", quote_verified_this_run=False),
        source("ordered-b", ["M03"], quote_verified="true", quote_verified_by="web", quote_verified_this_run=True),
        source("excluded", ["M01", "M02"], status="rejected"),
        source("claim-only", ["M03"], quote_verified="true"),
    ]
    coverage = compute_coverage(pack, sources)
    # The output row is authoritative. Give it a different order and selection
    # than raw covers/ledger order, as an additional report contract check.
    ordered = coverage["modules"][2]
    ordered["sources"] = ["ordered-b", "ordered-a"]
    ordered["source_count"] = 2
    return pack, sources, coverage


class AuditMarkup(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.units = {}
        self.sources = {}
        self.card = None
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button" and "data-unit" in attrs:
            self.units[attrs["data-unit"]] = attrs
        if tag == "article" and "src-item" in attrs.get("class", "").split():
            self.card = {"attrs": attrs, "text": []}
        if self.card is not None and tag == "span" and "dot" in attrs.get("class", "").split():
            self.card["dot"] = attrs["class"].split()

    def handle_endtag(self, tag):
        if tag == "article" and self.card is not None:
            sid = self.card["attrs"].get("data-source-id")
            if sid is not None:
                self.sources[json.loads(sid)] = self.card
            self.card = None

    def handle_data(self, data):
        if self.card is not None:
            self.card["text"].append(data)

    def text(self, source_id):
        return "".join(self.sources[source_id]["text"])


class TestAuditReport(unittest.TestCase):
    def test_drilldown_uses_formal_source_ids_in_order_and_keeps_rejections_in_total_ledger(self):
        pack, sources, coverage = audit_fixture()
        doc = render_audit_html(pack, sources, coverage, {"options": {}})
        parsed = AuditMarkup(doc)
        for row in coverage["modules"]:
            self.assertEqual(json.loads(parsed.units[row["id"]].get("data-source-ids", "null")), row["sources"])
        self.assertEqual(list(parsed.sources), [row["id"] for row in sources])
        self.assertEqual(parsed.sources["excluded"]["attrs"]["data-status"], "rejected")
        self.assertIn("已拒绝（不计覆盖）", parsed.text("excluded"))
        self.assertIn("0源", doc)
        self.assertIn("1源", doc)

    def test_verification_labels_follow_per_source_provenance_not_run_options(self):
        pack, _, _ = audit_fixture()
        cases = [
            ("human", {"quote_verified": "true", "quote_verified_by": "human"}, "人工核验 · 引文匹配"),
            ("history", {"quote_verified": "true", "quote_verified_by": "web", "quote_verified_this_run": False},
             "历史联网核验 · 引文匹配"),
            ("current", {"quote_verified": "true", "quote_verified_by": "web", "quote_verified_this_run": True},
             "本轮联网核验 · 引文匹配"),
            ("current-mismatch", {"quote_verified": "false", "quote_verified_by": "web", "quote_verified_this_run": True},
             "本轮联网核验 · 引文不匹配"),
            ("web-no-round", {"quote_verified": "true", "quote_verified_by": "web"}, "联网核验（轮次无法确认）"),
            ("no-method", {"quote_verified": "true", "quote_verified_this_run": True}, "核验方式无法确认"),
            ("unchecked", {"quote_verified": "unknown"}, "未核验"),
            ("inconclusive", {"quote_verified": "unknown", "quote_verified_by": "web", "quote_verified_this_run": True},
             "本轮联网核验未得出结论"),
            ("verify-error", {"quote_verified": "unknown", "quote_verified_by": "web",
                              "quote_verified_this_run": True, "quote_verify_error": "synthetic timeout"}, "联网核验失败 · 未核验"),
            ("web-error", {"quote_verified": "true", "quote_verified_by": "web",
                           "quote_verified_this_run": True, "web_error": "synthetic failure"}, "联网核验有错误 · 结果待复核"),
            ("history-web-error", {"quote_verified": "true", "quote_verified_by": "web", "quote_verified_this_run": False,
                                   "web_error": "synthetic failure"}, "历史联网核验 · 引文匹配 · 网页读取失败"),
        ]
        sources = [source(sid, ["M02"], **fields) for sid, fields, _ in cases]
        coverage = compute_coverage(pack, sources)
        doc = render_audit_html(pack, sources, coverage, {"options": {"verify_quotes": True, "web": True}})
        parsed = AuditMarkup(doc)
        for sid, _, expected in cases:
            with self.subTest(sid=sid):
                text = parsed.text(sid)
                self.assertIn(expected, text)
                if sid not in {"current", "current-mismatch"}:
                    self.assertNotIn("本轮联网核验 · 引文匹配", text)
        self.assertIn("已启用联网步骤（各来源状态见账本）", doc)

    def test_stored_success_cannot_verify_an_empty_or_whitespace_only_quote(self):
        pack, _, _ = audit_fixture()
        sources = [
            source("no-quotes", ["M02"], quotes=[], quote_verified="true",
                   quote_verified_by="web", quote_verified_this_run=False),
            source("blank-quotes", ["M02"], quotes=["   "], quote_verified="true", quote_verified_by="human"),
            source("valid-quote", ["M02"], quotes=["  ", "Concise evidence"], quote_verified="true",
                   quote_verified_by="web", quote_verified_this_run=True),
        ]
        coverage = compute_coverage(pack, sources)
        doc = render_audit_html(pack, sources, coverage, {"options": {"verify_quotes": True}})
        parsed = AuditMarkup(doc)
        for sid in ("no-quotes", "blank-quotes"):
            with self.subTest(sid=sid):
                self.assertIn("无有效引文 · 未核验", parsed.text(sid))
                self.assertNotIn("引文匹配", parsed.text(sid))
                self.assertIn("MENTION · 提及", parsed.text(sid))
                self.assertNotIn("ok-dim", parsed.sources[sid]["dot"])
        self.assertIn("本轮联网核验 · 引文匹配", parsed.text("valid-quote"))
        self.assertIn("ok-dim", parsed.sources["valid-quote"]["dot"])
