"""Regression tests for PR 1: one safe curl path for fetch, adapters and verify."""
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from radar import cli, fetch
from radar.adapters import _curl_json
from radar.fetch import fetch_one, parse_headers

PACK = ROOT / "packs/weak-current/pack.json"
SEEDS = ROOT / "seeds/weak-current.json"
PUBLIC = [(2, 1, 6, "", ("93.184.216.34", 443))]


def _write_response(cmd, body, header, status="200"):
    hdr_idx = cmd.index("-D") + 1
    out_idx = cmd.index("-o") + 1
    if header is not None:
        Path(cmd[hdr_idx]).write_text(header, encoding="utf-8")
    if body is not None:
        Path(cmd[out_idx]).write_text(body, encoding="utf-8")
    return mock.Mock(returncode=0, stdout=status, stderr="")


class TestFetchUnified(unittest.TestCase):
    def test_fetch_one_blocks_private_and_non_http_before_curl(self):
        with mock.patch("radar.web.subprocess.run") as run:
            for bad in ("http://127.0.0.1:8080/secret",
                        "http://169.254.169.254/latest/meta-data/",
                        "http://10.0.0.1/admin",
                        "file:///etc/passwd",
                        "ftp://example.com/a"):
                status, headers, digest, err = fetch_one(bad)
                self.assertEqual(status, 0, bad)
                self.assertIsNone(digest, bad)
                self.assertIsNotNone(err, bad)
        run.assert_not_called()

    def test_fetch_one_rejects_non_http_before_unified_request(self):
        with mock.patch("radar.fetch.safe_curl_request",
                        side_effect=AssertionError("unified request called")) as req:
            status, headers, digest, err = fetch_one("file:///etc/passwd")
        self.assertEqual(status, 0)
        self.assertIsNone(digest)
        self.assertIn("非 http(s)", err)
        req.assert_not_called()

    def test_fetch_one_public_redirect_to_private_is_blocked(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return _write_response(
                cmd, None,
                "HTTP/1.1 302 Found\r\nLocation: http://internal.example.com/admin\r\n",
                status="302")

        dns = [PUBLIC, [(2, 1, 6, "", ("127.0.0.1", 80))]]
        with mock.patch("radar.web.socket.getaddrinfo", side_effect=dns), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            status, headers, digest, err = fetch_one("https://public.example.com/start")
        self.assertIsNotNone(err)
        self.assertIn("私网", err)
        self.assertIsNone(digest)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("-L", calls[0])

    def test_fetch_one_uses_safe_curl_and_hashes_body(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return _write_response(
                cmd, "abc",
                "HTTP/1.1 200 OK\r\nETag: \"v1\"\r\nLast-Modified: Wed, 01 Jan 2026 00:00:00 GMT\r\n")

        with mock.patch("radar.web.socket.getaddrinfo", return_value=PUBLIC), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            status, headers, digest, err = fetch_one("https://example.com/doc")
        self.assertIsNone(err)
        self.assertEqual(status, 200)
        self.assertEqual(headers["etag"], '"v1"')
        self.assertEqual(digest, hashlib.sha256(b"abc").hexdigest())
        self.assertEqual(len(calls), 1)
        cmd = calls[0]
        self.assertEqual(cmd[:2], ["curl", "-q"])
        self.assertNotIn("-L", cmd)
        self.assertIn("--noproxy", cmd)
        self.assertIn("--resolve", cmd)
        self.assertNotIn("radar-mvp/0.3", " ".join(cmd))

    def test_parse_headers_uses_only_last_http_block(self):
        text = ("HTTP/1.1 302 Found\r\nETag: \"old\"\r\nLocation: https://b.example/x\r\n\r\n"
                "HTTP/2 200\r\nContent-Type: text/html\r\n\r\n")
        headers = parse_headers(text)
        self.assertEqual(headers["content-type"], "text/html")
        self.assertNotIn("etag", headers)
        self.assertNotIn("location", headers)

        text2 = ("HTTP/1.1 200 OK\r\nETag: \"old\"\r\n\r\n"
                 "HTTP/2 200\r\nETag: \"new\"\r\n\r\n")
        self.assertEqual(parse_headers(text2)["etag"], '"new"')

    def test_fetch_one_fake_ip_follows_the_same_opt_in(self):
        dns = [(2, 1, 6, "", ("198.18.55.43", 443))]
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return _write_response(cmd, "body", "HTTP/1.1 200 OK\r\n")

        with mock.patch("radar.web.socket.getaddrinfo", return_value=dns), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("RADAR_ALLOW_FAKE_IP", None)
                status, _, digest, err = fetch_one("https://fake.example.com/x")
            self.assertIsNotNone(err)
            self.assertIsNone(digest)
            self.assertEqual(calls, [])
            with mock.patch.dict(os.environ, {"RADAR_ALLOW_FAKE_IP": "1"}):
                status, _, digest, err = fetch_one("https://fake.example.com/x")
            self.assertIsNone(err)
            self.assertEqual(status, 200)
            self.assertIsNotNone(digest)
            self.assertNotIn("--noproxy", calls[0])
            self.assertNotIn("--resolve", calls[0])


class TestAdaptersUnified(unittest.TestCase):
    def test_curl_json_blocks_private_without_sending_token(self):
        with mock.patch("radar.web.subprocess.run") as run:
            data, err = _curl_json("http://127.0.0.1:8080/internal", token="secret_tok")
        self.assertIsNone(data)
        self.assertIsNotNone(err)
        run.assert_not_called()

    def test_curl_json_strips_authorization_on_cross_origin_redirect(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if len(calls) == 1:
                return _write_response(
                    cmd, None,
                    "HTTP/1.1 302 Found\r\nLocation: https://cdn.example.com/data.json\r\n",
                    status="302")
            return _write_response(cmd, '{"ok": true}', "HTTP/1.1 200 OK\r\n")

        dns = [PUBLIC, [(2, 1, 6, "", ("140.82.121.6", 443))]]
        with mock.patch("radar.web.socket.getaddrinfo", side_effect=dns), \
                mock.patch("radar.web.subprocess.run", side_effect=fake_run):
            data, err = _curl_json("https://api.example.com/search", token="secret_tok")
        self.assertIsNone(err)
        self.assertEqual(data, {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertIn("Authorization: Bearer secret_tok", calls[0])
        hop2 = " ".join(calls[1]).lower()
        self.assertNotIn("authorization:", hop2)
        self.assertIn("accept: application/json", hop2)


class TestCLIUnified(unittest.TestCase):
    def test_verify_quotes_needs_curl_before_any_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with mock.patch("radar.cli.shutil.which", return_value=None), \
                    contextlib.redirect_stderr(err):
                rc = cli.main(["run", "--pack", str(PACK), "--seeds", str(SEEDS),
                               "--title", "T", "--out", str(Path(tmp) / "out"),
                               "--verify-quotes"])
        self.assertEqual(rc, 1)
        self.assertIn("curl", err.getvalue())
        self.assertIn("--verify-quotes", err.getvalue())

    def test_web_and_verify_quotes_fetches_each_page_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            seeds = tmp / "seeds.json"
            seeds.write_text(json.dumps({
                "schema_version": 1, "pack": "weak-current",
                "sources": [{
                    "id": "S1", "platform": "web",
                    "url": "https://example.com/doc",
                    "title": "doc", "artifact_type": "article",
                    "access_status": "public", "license": "unknown",
                    "license_status": "needs_review",
                    "evidence_level": "real_artifact",
                    "covers": ["M01"],
                    "quotes": ["弱电工程报价与清单管理"],
                    "status": "selected", "why_selected": "test",
                }],
            }, ensure_ascii=False), encoding="utf-8")
            html = ("<html><head><title>Doc</title></head><body><main>"
                    "<p>弱电工程报价与清单管理说明，覆盖询价、成本与合同边界。</p>"
                    "</main></body></html>")
            with mock.patch("radar.web.fetch_text", return_value=(html, 200, None)) as web_fetch, \
                    mock.patch("radar.verify.source_text",
                               side_effect=AssertionError("second fetch attempted")):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["run", "--pack", str(PACK), "--seeds", str(seeds),
                                   "--title", "T", "--out", str(tmp / "run"),
                                   "--web", "--verify-quotes"])
            self.assertEqual(rc, 0)
            self.assertEqual(web_fetch.call_count, 1)
            rows = [json.loads(line) for line in
                    (tmp / "run" / "sources.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["quote_verified"], "true")
            self.assertEqual(rows[0]["quote_verified_by"], "web")
            self.assertTrue(rows[0]["quote_verified_this_run"])

    def test_web_and_verify_quotes_retries_truncated_unknown_at_200k(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            quote = "Exact specification sentence located after twenty thousand characters."
            long_html = ("<html><head><title>Long Doc</title></head><body><main><p>"
                         + ("Filler documentation text. " * 900)
                         + "</p><p>" + quote + "</p></main></body></html>")
            seeds = tmp / "seeds.json"
            seeds.write_text(json.dumps({
                "schema_version": 1, "pack": "weak-current",
                "sources": [{
                    "id": "L1", "platform": "web",
                    "url": "https://example.com/longdoc",
                    "title": "Long Doc", "artifact_type": "article",
                    "access_status": "public", "license": "MIT",
                    "license_status": "clear", "evidence_level": "real_artifact",
                    "covers": ["M01"], "quotes": [quote],
                    "status": "selected", "why_selected": "test",
                }],
            }, ensure_ascii=False), encoding="utf-8")
            with mock.patch("radar.web.fetch_text", return_value=(long_html, 200, None)) as web_fetch, \
                    mock.patch("radar.verify.fetch_text", return_value=(long_html, 200, None)) as verify_fetch, \
                    mock.patch("radar.cli.shutil.which", return_value="curl"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = cli.main(["run", "--pack", str(PACK), "--seeds", str(seeds),
                                   "--title", "T", "--out", str(tmp / "run"),
                                   "--web", "--verify-quotes"])
            self.assertEqual(rc, 0)
            self.assertEqual(web_fetch.call_count, 1)
            self.assertEqual(verify_fetch.call_count, 1)
            rows = [json.loads(line) for line in
                    (tmp / "run" / "sources.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["quote_verified"], "true")
            self.assertEqual(rows[0]["quote_verified_by"], "web")
            self.assertTrue(rows[0]["quote_verified_this_run"])


if __name__ == "__main__":
    unittest.main()
