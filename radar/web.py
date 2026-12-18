"""Minimal web extraction + license hints (v0.3), standard library only."""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import subprocess
import tempfile
import unicodedata
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from . import __version__

UA = "radar-mvp/%s" % __version__
MAX_FETCH_BYTES = 5242880
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".arpa", ".localdomain")


def _is_disallowed_ip(ip_obj):
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_disallowed_ip(ip_obj.ipv4_mapped)
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


# Fake-IP proxies (Clash/Mihomo/sing-box TUN) answer every DNS query with an
# address in 198.18.0.0/15. It is a benchmarking range, not a LAN, but it is
# still "reserved", so it stays blocked unless the user opts in explicitly.
FAKE_IP_ENV = "RADAR_ALLOW_FAKE_IP"
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _fake_ip_allowed(ip_obj):
    """Opt-in only, DNS answers only (never IP literals), this one range only."""
    if os.environ.get(FAKE_IP_ENV, "").strip().lower() not in ("1", "true", "yes"):
        return False
    return isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _FAKE_IP_NET


_SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


def resolve_public_url(url):
    """Validate URL and resolve DNS once, returning (normalized_url, approved_ip, host, port, err).

    normalized_url strips trailing dots from host so DNS verification, curl --resolve,
    and the actual URL passed to curl always use the exact same hostname.
    approved_ip is None when host is already a literal public IP.
    """
    raw = str(url or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        return None, None, None, None, "URL 格式非法: %s" % exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None, None, None, None, "非 http(s) URL"
    if parts.username is not None or parts.password is not None:
        return None, None, None, None, "拒绝包含 userinfo 的 URL"
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        return None, None, None, None, "URL 缺少主机名"
    if host == "localhost" or any(host.endswith(suf) for suf in _BLOCKED_HOST_SUFFIXES):
        return None, None, None, None, "拒绝本地或内网主机名: %s" % host
    try:
        explicit_port = parts.port
    except ValueError:
        return None, None, None, None, "URL 端口非法"
    if explicit_port is not None and (explicit_port <= 0 or explicit_port > 65535):
        return None, None, None, None, "URL 端口非法: %s" % explicit_port
    port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    host_for_netloc = ("[%s]" % host) if (ip_literal is not None and isinstance(ip_literal, ipaddress.IPv6Address)) else host
    netloc = ("%s:%d" % (host_for_netloc, explicit_port)) if explicit_port is not None else host_for_netloc
    normalized_url = urlunsplit((scheme, netloc, parts.path or "", parts.query or "", ""))
    if ip_literal is not None:
        if _is_disallowed_ip(ip_literal):
            return None, None, None, None, "拒绝私网/回环/保留 IP 地址: %s" % host
        return normalized_url, None, host, port, None
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return None, None, None, None, "主机名解析失败: %s (%s)" % (host, exc)
    if not infos:
        return None, None, None, None, "主机名无可用解析记录: %s" % host
    approved_ip = None
    for info in infos:
        sockaddr = info[4]
        addr = sockaddr[0].split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(addr)
        except ValueError:
            return None, None, None, None, "解析结果含非法 IP: %s" % addr
        if _is_disallowed_ip(resolved_ip) and not _fake_ip_allowed(resolved_ip):
            hint = ""
            if isinstance(resolved_ip, ipaddress.IPv4Address) and resolved_ip in _FAKE_IP_NET:
                hint = "（像是代理的 fake-ip 模式；确认是自己的代理后可设 %s=1 放行该网段）" % FAKE_IP_ENV
            return None, None, None, None, "拒绝解析到私网/回环/保留地址的域名: %s -> %s%s" % (host, addr, hint)
        if approved_ip is None:
            approved_ip = ("[%s]" % addr) if isinstance(resolved_ip, ipaddress.IPv6Address) else addr
    return normalized_url, approved_ip, host, port, None


def validate_public_url(url):
    """Ensure URL is public http(s) without userinfo or private/loopback/link-local targets."""
    _, _, _, _, err = resolve_public_url(url)
    return err


def parse_response_headers(text):
    """Parse the last HTTP response header block, lowercasing header names.

    A proxy may write a CONNECT response before the real one, and redirects can
    leave several blocks in one capture; a new status line resets the map so
    stale ETag/Location/Content-Type headers from an earlier hop cannot leak.
    """
    headers = {}
    for line in (text or "").splitlines():
        if line.upper().startswith("HTTP/"):
            headers = {}
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers[key.strip().lower()] = value.strip()
    return headers


def _extract_location(header_text):
    return parse_response_headers(header_text).get("location")


_BINARY_CONTENT_TYPES = frozenset({
    "application/octet-stream",
    "application/zip",
    "application/gzip",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
})


def _extract_content_type(header_text):
    """Return the last Content-Type media type (lowercased, without parameters)."""
    ct = parse_response_headers(header_text).get("content-type", "")
    return ct.split(";", 1)[0].strip().lower()


def _detect_binary_response(header_text, raw_bytes):
    """Return a Chinese error string when the response is PDF or binary, else None."""
    ct = _extract_content_type(header_text)
    if ct == "application/pdf" or raw_bytes.startswith(b"%PDF-"):
        return "不支持直接抽取 PDF 二进制内容（请人工核对或提供 HTML 文档页）"
    if ct.startswith(("image/", "audio/", "video/", "font/")) or ct in _BINARY_CONTENT_TYPES:
        return "不支持的二进制内容类型: %s" % ct
    if b"\x00" in raw_bytes[:1024]:
        return "检测到二进制响应内容，跳过正文抽取"
    return None


def safe_curl_request(url, headers=None, timeout=20, max_bytes=MAX_FETCH_BYTES, max_redirects=5,
                      ua=UA, data=None, allow_binary=False):
    """Core public http(s) request via curl; returns (raw_bytes, status, headers_dict, err).

    Uses no -L, disables .curlrc (-q) and proxies (--noproxy '*'), pins the
    approved IP per hop via --resolve, re-validates every redirect target and
    strips sensitive headers on cross-origin redirects. data (str) makes it a
    POST through the same checks; POST never follows a redirect.
    Non-2xx HTTP responses come back with their body and headers and err=None;
    safe_curl_fetch turns them into the historical "HTTP <status>" error.
    """
    current = str(url or "").strip()
    active_headers = list(headers or [])
    initial_origin = None
    for _ in range(max_redirects + 1):
        norm_url, approved_ip, host, port, err = resolve_public_url(current)
        if err:
            return None, 0, {}, err
        cur_origin = (urlsplit(norm_url).scheme.lower(), host, port)
        if initial_origin is None:
            initial_origin = cur_origin
        elif cur_origin != initial_origin:
            active_headers = [
                h for h in active_headers
                if str(h).split(":", 1)[0].strip().lower() not in _SENSITIVE_HEADERS
            ]
        with tempfile.TemporaryDirectory() as tmp:
            hdr = Path(tmp) / "headers.txt"
            body = Path(tmp) / "body.bin"
            # A fake-ip answer (opt-in only) is a placeholder handed out by the
            # user's own proxy: the proxy picks the real target, so pinning the
            # placeholder or bypassing the proxy would only break the request.
            via_proxy = False
            if approved_ip:
                try:
                    via_proxy = _fake_ip_allowed(ipaddress.ip_address(approved_ip))
                except ValueError:
                    via_proxy = False
            cmd = ["curl", "-q", "-sS"]
            if not via_proxy:
                cmd += ["--noproxy", "*"]
            cmd += [
                "--max-time", str(timeout),
                "-H", "User-Agent: %s" % ua,
                "--max-filesize", str(max_bytes),
                "-D", str(hdr), "-o", str(body), "-w", "%{http_code}",
            ]
            if approved_ip and host and port and not via_proxy:
                cmd += ["--resolve", "%s:%d:%s" % (host, port, approved_ip)]
            for h in active_headers:
                cmd += ["-H", h]
            if data is not None:
                post = Path(tmp) / "post.bin"
                post.write_text(str(data), encoding="utf-8")
                cmd += ["--data-binary", "@%s" % post]
            cmd.append(norm_url)
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout + 5,
                )
            except Exception as exc:
                return None, 0, {}, "curl 异常: %s" % exc
            try:
                status = int((proc.stdout or "0").strip())
            except ValueError:
                status = 0
            hdr_text = hdr.read_text(encoding="utf-8", errors="replace") if hdr.exists() else ""
            resp_headers = parse_response_headers(hdr_text)
            if proc.returncode != 0:
                return None, status, resp_headers, (
                    proc.stderr or "curl exit %s" % proc.returncode).strip()[:240]
            if status in (301, 302, 303, 307, 308):
                if data is not None:
                    return None, status, resp_headers, "HTTP %s：POST 请求不跟随重定向" % status
                loc = resp_headers.get("location")
                if not loc:
                    return None, status, resp_headers, "HTTP %s 缺少 Location 头" % status
                current = urljoin(norm_url, loc)
                continue
            if body.exists() and body.stat().st_size > max_bytes:
                return None, status, resp_headers, "响应体超过上限 (%d bytes)" % max_bytes
            raw_bytes = body.read_bytes() if body.exists() else b""
            if status == 200 and not allow_binary:
                bin_err = _detect_binary_response(hdr_text, raw_bytes)
                if bin_err:
                    return None, status, resp_headers, bin_err
            return raw_bytes, status, resp_headers, None
    return None, 0, {}, "重定向次数超过上限 (%d)" % max_redirects


def safe_curl_fetch(url, headers=None, timeout=20, max_bytes=MAX_FETCH_BYTES, max_redirects=5, ua=UA,
                    data=None):
    """Fetch public http(s) text via curl without -L, disabling .curlrc (-q) and proxies (--noproxy '*'),
    stripping sensitive headers on cross-origin redirects, and pinning approved IP per hop via --resolve.

    data (str) turns the request into a POST with that body. A POST goes through
    the same URL/DNS checks but never follows a redirect.
    """
    raw, status, _, err = safe_curl_request(
        url, headers=headers, timeout=timeout, max_bytes=max_bytes,
        max_redirects=max_redirects, ua=ua, data=data, allow_binary=False)
    if err:
        return None, status, err
    if status != 200:
        return None, status, "HTTP %s" % status
    return (raw or b"").decode("utf-8", errors="replace"), status, None


_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img",
    "input", "link", "meta", "param", "source", "track", "wbr",
})
_HARD_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
_BOILERPLATE_TAGS = frozenset({"nav", "header", "footer", "aside", "form"})
_BOILERPLATE_ROLES = frozenset({
    "navigation", "banner", "contentinfo", "complementary", "search", "dialog",
})
_BLOCK_TAGS = frozenset({
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "dt", "dd", "tr",
    "blockquote", "pre", "section", "article", "main", "div", "hr",
    "figcaption", "caption",
    "aside", "header", "footer", "nav", "form", "ul", "ol", "dl", "table",
    "figure", "details", "summary", "address",
})
_CELL_TAGS = frozenset({"td", "th"})
_COOKIE_TOKEN_RE = re.compile(
    r"^(?:cookie[-_]?(?:banner|consent|notice|bar|popup|modal|overlay)|"
    r"onetrust[-_].*|cc-window|gdpr[-_]?(?:banner|notice|modal)|"
    r"consent[-_]?(?:banner|modal))$",
    re.I,
)
_BOILERPLATE_QUOTE_RE = re.compile(
    r"(skip to (?:main )?content|accept all cookies|manage cookies|"
    r"cookie preferences|privacy policy|speak to a[n]? .+ expert|"
    r"contact sales|talk to (?:sales|a .*expert)|please contact a representative|"
    r"request a demo|book a demo|get a quote|subscribe to our newsletter|"
    r"toggle navigation|all rights reserved|版权所有)",
    re.I,
)


def _has_cookie_token(cls_val, id_val):
    for raw in ("%s %s" % (cls_val or "", id_val or "")).split():
        if "[" in raw or "--" in raw or ":" in raw:
            continue
        if _COOKIE_TOKEN_RE.match(raw):
            return True
    return False


_FORM_CONTROL_TAGS = frozenset({"input", "textarea", "select", "button", "label"})
_FORM_REGION_TAGS = frozenset({"nav", "header", "footer", "aside"})


# "search" must start a word: "research newsletter" is not a search field.
_SEARCH_HINT_RE = re.compile(r"(?<![a-z])(?:search|query|keyword)|搜索|检索|查找", re.I)
_SEARCH_FIELD_NAMES = frozenset({"q", "s", "kw", "wd", "k"})
_SEARCH_TEXT_TYPES = frozenset({"", "text", "search"})
_NON_SUBMIT_TYPES = frozenset({"hidden", "button", "reset"})


def _is_search_field(tag, attrs):
    """Only a free-text input can be a search box; email/tel/password etc. never are."""
    if tag != "input":
        return False
    kind = (attrs.get("type") or "").strip().lower()
    if kind == "search":
        return True
    if kind not in _SEARCH_TEXT_TYPES:
        return False
    if (attrs.get("name") or "").strip().lower() in _SEARCH_FIELD_NAMES:
        return True
    hints = " ".join(str(attrs.get(k) or "") for k in ("name", "id", "placeholder", "aria-label"))
    return bool(_SEARCH_HINT_RE.search(hints))


class _FormScanner(HTMLParser):
    """Find <form> elements that only wrap content (ASP.NET-style page wrapper).

    A form is a wrapper only when it owns no visible control: input (other than
    type hidden/button/reset), textarea, select, label, or button (other than
    type=button/reset). A control belongs to every form it sits in, wherever it
    sits, including a submit button in the form's own <footer>; a control placed
    outside the form but tied to it with a form="id" attribute also counts.

    The single exception is a self-contained site-search widget *inside* the
    form: a nav/header/footer/aside region whose data fields, nested regions
    included, are all search fields. Its search box, buttons and labels are not
    counted. One e-mail (or any other business) field anywhere in the region
    makes every non-search control in it count. A search box that is not inside
    such a region of the form (a region around the form does not qualify) is an
    ordinary control of that form.
    Any real sign-up, search or contact form therefore stays boilerplate.
    Known limit: an untyped <button> (HTML default is submit) inside a document,
    e.g. a print button, makes the form count as real and the page is not read.
    """

    def __init__(self):
        super().__init__()
        # entries: [tag, data]; data is the form index for "form", a stats dict
        # {"control", "search", "field"} for a region tag, None otherwise.
        self.stack = []
        self.count = 0
        self.has_control = set()
        self.form_ids = {}        # id -> form index
        self.remote_controls = set()  # form="id" targets

    def _charge_forms(self, upto):
        """Charge the forms above stack[upto], up to the next enclosing region."""
        for k in range(upto - 1, -1, -1):
            tag, data = self.stack[k]
            if tag == "form":
                self.has_control.add(data)
            elif tag in _FORM_REGION_TAGS:
                return  # that region decides for the forms above it

    def _note_control(self, is_search, is_field):
        """Record one control on every enclosing region; charge forms not shielded by one."""
        shielded = False
        for k in range(len(self.stack) - 1, -1, -1):
            tag, data = self.stack[k]
            if tag in _FORM_REGION_TAGS:
                shielded = True
                if is_search:
                    data["search"] = True
                else:
                    data["control"] = True
                    if is_field:
                        data["field"] = True
            elif tag == "form" and not shielded:
                self.has_control.add(data)

    def _close(self, k):
        """Pop entries k.. ; a region that is not a pure search widget charges its forms."""
        for m in range(len(self.stack) - 1, k - 1, -1):
            tag, data = self.stack[m]
            if tag in _FORM_REGION_TAGS and data["control"] and (data["field"] or not data["search"]):
                self._charge_forms(m)
        del self.stack[k:]

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in _FORM_CONTROL_TAGS:
            kind = (attrs.get("type") or "").strip().lower()
            counts = not (tag in ("input", "button") and kind in _NON_SUBMIT_TYPES)
            target = (attrs.get("form") or "").strip()
            if counts and target:
                self.remote_controls.add(target)
            elif counts:
                is_field = (tag in ("textarea", "select")
                            or (tag == "input" and kind not in ("submit", "image")))
                self._note_control(_is_search_field(tag, attrs), is_field)
        if tag in _VOID_TAGS:
            return
        if tag == "form":
            self.stack.append(["form", self.count])
            if attrs.get("id"):
                self.form_ids.setdefault(attrs["id"].strip(), self.count)
            self.count += 1
        elif tag in _FORM_REGION_TAGS:
            self.stack.append([tag, {"control": False, "search": False, "field": False}])
        else:
            self.stack.append([tag, None])

    def handle_endtag(self, tag):
        # Match the real tag name: </header> closes the header and an unclosed
        # <nav> inside it; a stray </nav> closes nothing. Only </form> ends a form.
        for k in range(len(self.stack) - 1, -1, -1):
            if self.stack[k][0] == tag:
                self._close(k)
                break
            if self.stack[k][0] == "form":
                break

    def wrapper_forms(self):
        self._close(0)
        for target in self.remote_controls:
            if target in self.form_ids:
                self.has_control.add(self.form_ids[target])
        return frozenset(i for i in range(self.count) if i not in self.has_control)


class _Extractor(HTMLParser):
    def __init__(self, wrapper_forms=frozenset()):
        super().__init__()
        self.title, self.desc = [], ""
        self.in_title = False
        self.wrapper_forms = wrapper_forms
        self.form_index = 0
        # (tag, hard_skip, boilerplate_skip, is_main, callout)
        self.stack = []
        self.raw_chunks = []
        self.body_chunks = []    # everything verifiable
        self.quote_chunks = []   # body minus in-article <aside>/<header> callouts
        self.main_chunks = []    # quote_chunks restricted to <main>/<article>

    def _hard_skip(self):
        return any(item[1] for item in self.stack)

    def _boilerplate_skip(self):
        return any(item[2] for item in self.stack)

    def _in_main(self):
        return any(item[3] for item in self.stack)

    def _in_callout(self):
        return any(item[4] for item in self.stack)

    def _emit(self, piece):
        if self._hard_skip():
            return
        self.raw_chunks.append(piece)
        if not self._boilerplate_skip():
            self.body_chunks.append(piece)
            if not self._in_callout():
                self.quote_chunks.append(piece)
                if self._in_main():
                    self.main_chunks.append(piece)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
            return
        if tag == "meta":
            name = (attrs.get("name") or attrs.get("property") or "").lower()
            if name in {"description", "og:description"} and not self.desc:
                self.desc = attrs.get("content") or ""
            return

        role = (attrs.get("role") or "").strip().lower()
        hard = tag in _HARD_SKIP_TAGS
        other_boilerplate = (
            role in _BOILERPLATE_ROLES
            or attrs.get("aria-hidden") == "true"
            or (tag not in ("html", "body", "main", "article")
                and _has_cookie_token(attrs.get("class"), attrs.get("id")))
        )
        # An <aside> callout or an article's own <header> inside <main>/<article>
        # is real content: verifiable, but never an automatic quote candidate.
        callout = (tag in ("aside", "header") and not other_boilerplate
                   and self._in_main() and not self._boilerplate_skip())
        tag_boilerplate = tag in _BOILERPLATE_TAGS and not callout
        if tag == "form":
            if self.form_index in self.wrapper_forms:
                tag_boilerplate = False
            self.form_index += 1
        boilerplate = tag_boilerplate or other_boilerplate
        is_main = (tag in ("main", "article") or role == "main") and not hard and not boilerplate
        if tag == "br":
            self._emit(" ")
            return
        if tag in _BLOCK_TAGS:
            # Before the push: a skipped or callout block still splits the text
            # around it, in the streams it is kept out of as well.
            self._emit("\n")
        if tag not in _VOID_TAGS:
            self.stack.append((tag, hard, boilerplate, is_main, callout))
        if tag in _BLOCK_TAGS:
            self._emit("\n")
        elif tag in _CELL_TAGS:
            self._emit(" | ")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
            return
        if tag in _BLOCK_TAGS:
            self._emit("\n")
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        if tag in _BLOCK_TAGS:
            self._emit("\n")  # after the pop, for the streams the block was kept out of

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data.strip())
            return
        if self._hard_skip():
            return
        cleaned = re.sub(r"[ \t\r\f\v\n]+", " ", data)
        if cleaned:
            self._emit(cleaned)


def _clean_blocks(chunks):
    raw = "".join(chunks)
    lines = []
    for line in raw.splitlines():
        line = re.sub(r"[ \t\r\f\v]+", " ", line)
        line = re.sub(r"\s*\|\s*(?:\|\s*)+", " | ", line)
        line = line.strip(" |\t")
        line = re.sub(r"\s+([,.;:!?，。！？；：])", r"\1", line)
        if line:
            lines.append(line)
    return "\n\n".join(lines)


def _split_raw_sentences(block):
    """Split a single block into raw sentences without length filtering or truncation."""
    out = []
    for chunk in re.split(r"(?<=[。！？])", block or ""):
        for part in re.split(r"(?<=[.!?])\s+", chunk):
            part = part.strip()
            if part:
                out.append(part)
    return out


def _sentences(text):
    """Split block-by-block so headings/table rows never glue into one sentence."""
    out = []
    for block in (text or "").splitlines():
        block = block.strip()
        if len(block) < 12:
            continue
        for part in _split_raw_sentences(block):
            if len(part) < 12:
                continue
            if len(part) > 240:
                part = part[:240].rstrip() + "…"
            out.append(part)
    return out


def is_boilerplate_quote(sentence):
    """Return True for navigation/cookie/CTA noise or multi-column menu strips."""
    s = (sentence or "").strip()
    if not s:
        return True
    if _BOILERPLATE_QUOTE_RE.search(s):
        return True
    if s.count(" | ") >= 4:
        segs = [seg.strip() for seg in s.split(" | ") if seg.strip()]
        if segs and (sum(len(seg) for seg in segs) / len(segs)) < 18:
            return True
    return False


def non_boilerplate_text(text):
    """Drop boilerplate/CTA sentences from block-separated text without truncating real content."""
    kept_blocks = []
    for block in re.split(r"\r?\n[ \t]*\r?\n+", text or ""):
        block = block.strip()
        if not block:
            continue
        sents = _split_raw_sentences(block)
        if sents:
            kept_sents = [s for s in sents if not is_boilerplate_quote(s)]
            if kept_sents:
                kept_blocks.append(" ".join(kept_sents))
        elif not is_boilerplate_quote(block):
            kept_blocks.append(block)
    return "\n\n".join(kept_blocks)


def extract_html(html, max_chars=20000):
    parser = _Extractor()
    try:
        parser.feed(html or "")
    except Exception:
        pass
    if not _clean_blocks(parser.body_chunks):
        # Nothing at all outside <form>: the page may be wrapped whole in one
        # form (ASP.NET style). Re-read it, opening only forms that hold no
        # visible control of their own; nav, footer, cookie banners and callouts
        # inside are still handled as usual. Sign-up, search and contact forms
        # all have a control, so they stay boilerplate and a form-only page
        # yields no quotes and no coverage.
        scanner = _FormScanner()
        try:
            scanner.feed(html or "")
        except Exception:
            pass
        wrappers = scanner.wrapper_forms()
        if wrappers:
            wrapped = _Extractor(wrapper_forms=wrappers)
            try:
                wrapped.feed(html or "")
            except Exception:
                pass
            if _clean_blocks(wrapped.body_chunks):
                parser = wrapped
    main_text = _clean_blocks(parser.main_chunks)
    body_text = _clean_blocks(parser.body_chunks)
    quote_text = _clean_blocks(parser.quote_chunks)
    raw_text = _clean_blocks(parser.raw_chunks)
    chosen = main_text if len(main_text) >= 200 else quote_text
    truncated = len(chosen) > max_chars
    text = chosen[:max_chars]
    verify_text = body_text[:max_chars]
    verify_truncated = len(body_text) > max_chars
    license_text = raw_text[:max_chars]
    clean_sents = [s for s in _sentences(text) if not is_boilerplate_quote(s)]
    if not clean_sents and len(main_text) >= 200 and quote_text:
        clean_sents = [s for s in _sentences(quote_text[:max_chars]) if not is_boilerplate_quote(s)]
    preferred = [s for s in clean_sents if 20 <= len(s) <= 220 and not s.endswith("…")]
    pool = preferred or clean_sents
    quotes = list(dict.fromkeys(pool))[:3]
    desc = parser.desc.strip()
    if (not quotes and non_boilerplate_text(quote_text)
            and len(desc) >= 20 and not is_boilerplate_quote(desc)):
        quotes.append(desc[:240])
    return {"title": re.sub(r"\s+", " ", " ".join(parser.title)).strip(),
            "description": desc, "text": text,
            "verify_text": verify_text,
            "quote_text": quote_text[:max_chars],
            "verify_truncated": verify_truncated,
            "license_text": license_text,
            "truncated": truncated,
            "quotes": quotes}


def detect_license(text, url=""):
    """Return (license, status, evidence).

    Standard MIT/BSD texts that include a copyright 'All rights reserved' line stay clear;
    standalone proprietary notices return proprietary; conflicting permissive + proprietary
    declarations on the same page are downgraded to needs_review.
    """
    t = (text or "").lower()
    path = (urlsplit(url).path or "").lower()
    is_license_file = path.endswith(("/license", "/license.txt", "/license.md", "/licence", "/copying"))
    has_arr = "all rights reserved" in t
    has_hard_proprietary = ("版权所有" in t or "proprietary notice" in t)

    permissive_strong = [
        (r"permission is hereby granted, free of charge, to any person obtaining a copy", "MIT"),
        (r"licensed under the apache license,? version 2\.0", "Apache-2.0"),
        (r"this source code form is subject to the terms of the mozilla public license", "MPL-2.0"),
        (r"this is free and unencumbered software released into the public domain", "Unlicense"),
        (r"cc0 1\.0 universal", "CC0-1.0"),
    ]
    for pattern, lic in permissive_strong:
        m = re.search(pattern, t, re.S)
        if m:
            if has_hard_proprietary:
                return lic, "needs_review", "conflicting license & proprietary notice: %s" % m.group(0)[:50]
            if has_arr and not is_license_file and len(t) > 2500:
                return lic, "needs_review", "conflicting all rights reserved on non-license page: %s" % m.group(0)[:50]
            return lic, "clear", m.group(0)[:80]

    copyleft_strong = [
        (r"gnu affero general public license", "AGPL-3.0"),
        (r"gnu lesser general public license", "LGPL-3.0"),
    ]
    for pattern, lic in copyleft_strong:
        m = re.search(pattern, t, re.S)
        if m:
            return lic, "needs_review", "copyleft: %s" % m.group(0)[:60]

    m = re.search(r"gnu general public license", t, re.S)
    if m:
        if re.search(r"version 3|v3", t):
            return "GPL-3.0", "needs_review", "copyleft: %s" % m.group(0)
        if re.search(r"version 2|v2", t):
            return "GPL-2.0", "needs_review", "copyleft: %s" % m.group(0)
        return "GPL", "needs_review", "GNU GPL without version"

    m = re.search(r"redistribution and use in source and binary forms", t, re.S)
    if m:
        bsd_lic = "BSD-3-Clause" if "neither the name" in t else ("BSD-2-Clause" if ("2." in t and "3." not in t) else "BSD")
        if bsd_lic == "BSD":
            return "BSD", "needs_review", "BSD without clause count"
        if has_hard_proprietary or (has_arr and not is_license_file and len(t) > 2500):
            return bsd_lic, "needs_review", "conflicting BSD & proprietary notice"
        return bsd_lic, "clear", m.group(0)

    if has_arr or has_hard_proprietary:
        return "proprietary", "proprietary", "all rights reserved / 版权所有"

    weak = [
        (r"\bmit license\b", "MIT", True),
        (r"\bapache license\b|apache-2\.0|apache", "Apache-2.0", True),
        (r"\bgnu general public license\b", "GPL", False),
        (r"\bmozilla public license\b", "MPL-2.0", True),
        (r"\bbsd license\b", "BSD", True),
    ]
    for pattern, lic, permissive in weak:
        m = re.search(pattern, t, re.S)
        if m:
            status = ("clear" if (permissive and path.endswith(("/license", "/license.txt", "/licence")))
                      else "needs_review")
            return lic, status, "weak mention: %s" % m.group(0)[:60]
    return "unknown", "needs_review", ""


def _strip_markdown(text):
    text = re.sub(r"<!--.*?-->", "", text or "", flags=re.S)
    text = re.sub(r"<[A-Za-z/!?][^<>]*>", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    return re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)


# Symbols that change what a number means. Everything else is layout.
_NUM_PREFIX = set("+-−±<>≤≥=≈~")
_NUM_SUFFIX = set("%‰‱°")
_NUM_INNER = set(".,:/'×^") | _NUM_PREFIX | _NUM_SUFFIX
_BOUNDARY = " "
_SENTENCE_BREAK = set("。！？；，、）（)(][")


def _is_currency(ch):
    return unicodedata.category(ch) == "Sc"


def _norm(text):
    """Drop punctuation/whitespace, but keep what changes a number.

    Quotes must be original sentences, so "1.5" is not "15", "-5%" is not
    "+5%", "5%" is not "5‰", "<5" is not ">5", "$5" is not "€5" and ".5" is
    not "5". Whitespace around those symbols is still ignored.
    """
    # NFKC folds full-width forms (－ ％ ＋ ５) into their ASCII twins.
    t = unicodedata.normalize("NFKC", _strip_markdown(text)).lower()
    t = re.sub(r"[‐‑‒–—−]", "-", t)

    def lead(solid):
        """Unit/currency symbols that belong to the number before the run."""
        n = 0
        while n < len(solid) and (solid[n] in _NUM_SUFFIX or _is_currency(solid[n])):
            n += 1
        return solid[:n], solid[n:]

    def trail(solid, run, before):
        """Sign/comparison/currency (or a leading decimal point) for the number after."""
        if solid.endswith(".") and run.endswith("."):
            return "."
        n = len(solid)
        while n and (solid[n - 1] in _NUM_PREFIX or _is_currency(solid[n - 1])):
            n -= 1
        kept = solid[n:].replace("−", "-")
        if kept == "-" and run == "-" and before.isascii() and before.isalnum():
            return ""                # "top-5": hyphen glued to a latin word
        return kept

    def repl(m):
        run = m.group()
        before = t[m.start() - 1] if m.start() else ""
        after = t[m.end()] if m.end() < len(t) else ""
        solid = re.sub(r"\s+", "", run)
        if before.isdigit() and after.isdigit():
            if solid == run and not (set(run) & _SENTENCE_BREAK):
                # Tight run inside one number or expression: 1.5, 16:9, 3-5, 5%-10%.
                kept = "".join(c for c in solid if c in _NUM_INNER or _is_currency(c))
                return kept or _BOUNDARY
            if solid and set(solid) <= {"-", "~"}:
                return solid[0]      # a spaced range ("3 - 5 years") is one expression
            # Two separate numbers ("5%。2025", "1. 5 items").
            head, rest = lead(solid)
            return head + _BOUNDARY + trail(rest, run, "")
        keep = ""
        rest = solid
        if before.isdigit():
            keep, rest = lead(solid)
        if after.isdigit():
            keep += trail(rest, run, before)
        return keep

    return re.sub(r"[\W_]+", repl, t)


def _contains(page, quote):
    """Substring match that refuses to cut a number in half.

    After _norm() every remaining non-alphanumeric character is part of a
    number (or a neutral boundary between two numbers), so a quote edge that
    lands on a digit must not have more number right next to it on the page.
    """
    if not quote or not any(c.isalnum() for c in quote):
        return False

    def more_number(ch):
        return bool(ch) and ch != _BOUNDARY and (ch.isdigit() or not ch.isalnum())

    start = page.find(quote)
    while start != -1:
        end = start + len(quote)
        before = page[start - 1] if start else ""
        after = page[end] if end < len(page) else ""
        head_cut = (quote[0].isdigit() or not quote[0].isalnum()) and more_number(before)
        tail_cut = (quote[-1].isdigit() or not quote[-1].isalnum()) and more_number(after)
        if not head_cut and not tail_cut:
            return True
        start = page.find(quote, start + 1)
    return False


def _split_verify_blocks(text):
    """Split on blank-line block boundaries so cross-block splices never verify."""
    blocks = []
    for raw in re.split(r"\r?\n[ \t]*\r?\n+", text or ""):
        normed = _norm(raw)
        if normed:
            blocks.append(normed)
    return blocks


# Baseline numeric quotes such as "增长5%" have 3 effective chars; one/two-char
# fragments ("a", "的") stay unverifiable.
MIN_QUOTE_CHARS = 3


def _effective_chars(normalized):
    return sum(1 for ch in normalized if ch.isalnum())


def verify_quotes(quotes, text, truncated=False, min_chars_for_false=300):
    """Return true/false/unknown by normalized block-scoped substring match.

    A quote needs at least MIN_QUOTE_CHARS effective letters/digits/CJK after
    normalization (and stripping HTML/markdown) to count as verified. A short
    complete document (e.g. a post or caption track) is still enough to judge a
    missing quote false via min_chars_for_false.
    """
    quotes = [q for q in (quotes or []) if q and q.strip()]
    if not quotes:
        return "unknown"
    blocks = _split_verify_blocks(text)
    matched = True
    for q in quotes:
        norm_q = _norm(q)
        if (_effective_chars(norm_q) < MIN_QUOTE_CHARS
                or not any(_contains(block, norm_q) for block in blocks)):
            matched = False
            break
    if matched:
        return "true"
    if truncated:
        return "unknown"
    if sum(len(b) for b in blocks) >= min_chars_for_false:
        return "false"
    return "unknown"


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def apply_web(source, page, status=200):
    out = dict(source)
    if page.get("title") and (not out.get("title") or out["title"] == out.get("url")):
        out["title"] = page["title"]
    old = [q for q in (out.get("quotes") or []) if q and str(q).strip()]
    extracted = page.get("quotes", [])
    # Curated quotes are kept exactly as given (content, order, count).
    # Candidates are only filled in when the source has no quote yet.
    out["quotes"] = list(old) if old else list(dict.fromkeys(extracted))[:5]
    # Same scope as verify.source_text(): body text only. A sentence that only
    # appears in <title> or meta description is not body evidence.
    verify_body = page["verify_text"] if "verify_text" in page else page.get("text", "")
    verify_trunc = bool(page["verify_truncated"]) if "verify_truncated" in page else bool(page.get("truncated", False))
    if old:
        out["quote_verified"] = verify_quotes(
            old, verify_body, truncated=verify_trunc)
        out["quote_verified_by"] = "web"
        out["quote_verified_this_run"] = True
        out.pop("quote_verify_error", None)
    else:
        # Extracted candidate quotes must not self-certify as verified evidence.
        out["quote_verified"] = "unknown"
        out["quote_verified_by"] = None
        out["quote_verified_this_run"] = False
        if extracted:
            out["quote_source"] = "web_extract"
    out["web_text_chars"] = len(page.get("text", ""))
    out["web_extracted"] = True
    out.pop("web_extract_status", None)
    out.pop("web_error", None)
    out["last_seen"] = _now()
    out["http_status"] = status
    if status == 200:
        out["access_status"] = "public"
    if page.get("no_license_scan"):
        return out  # a post or a caption track says nothing about a code license
    lic, lic_status, evidence = detect_license(
        " ".join([page.get("title", ""), page.get("description", ""),
                  page.get("license_text") or page.get("text", "")]),
        out.get("url", ""))
    if lic_status == "clear" and out.get("license_status") in (None, "", "unknown", "needs_review"):
        out["license"], out["license_status"] = lic, "clear"
        out["license_evidence"] = evidence
    elif lic_status == "proprietary" and out.get("license_status") in (None, "", "unknown", "needs_review"):
        out["license"], out["license_status"] = "proprietary", "proprietary"
        out["license_evidence"] = evidence
    elif lic != "unknown" and out.get("license") in (None, "", "unknown"):
        out["license"] = lic
        out["license_evidence"] = evidence
    return out


def fetch_text(url, timeout=20):
    """Returns (text, status, error). Non-2xx and private/redirect SSRF targets are rejected."""
    return safe_curl_fetch(url, timeout=timeout, max_bytes=MAX_FETCH_BYTES, ua=UA)


def robots_allowed(url, timeout=10):
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return True
    robots_url = "%s://%s/robots.txt" % (parts.scheme, parts.netloc)
    text, status, err = fetch_text(robots_url, timeout=timeout)
    if err or not text:
        return True  # robots unreachable: do not block, but caller can warn
    parser = RobotFileParser()
    parser.parse(text.splitlines())
    return parser.can_fetch(UA, url)


def is_unsupported_format_error(err):
    """Return True when a reachable HTTP 200 resource is PDF/binary rather than unreachable."""
    msg = str(err or "")
    return msg.startswith((
        "不支持直接抽取 PDF",
        "不支持的二进制内容类型",
        "检测到二进制响应内容",
    ))


def enrich_web(sources, limit=5, timeout=20, respect_robots=False):
    out, warnings = [], []
    count = 0
    for src in sources:
        if limit and count >= limit:
            out.append(src)
            continue
        if src.get("status") == "rejected" or src.get("platform") not in {"web", "docs"}:
            out.append(src)
            continue
        if respect_robots and not robots_allowed(src.get("url", ""), timeout=timeout):
            item = dict(src)
            item["web_error"] = "robots.txt disallowed"
            item.pop("web_extract_status", None)
            warnings.append("%s: robots.txt disallowed" % src.get("id"))
            out.append(item)
            count += 1
            continue
        from .readers import (link_access_status, link_kind, link_page,  # lazy: readers imports this module
                              read_link)
        url = src.get("url", "")
        page = None
        if link_kind(url):
            # X post / YouTube captions: a static page fetch would only see a JS shell.
            info, status, err = read_link(url, timeout=timeout)
            if info and not err:
                page = link_page(info)
            elif not err:
                err = "没读到"
        else:
            text, status, err = fetch_text(url, timeout=timeout)
        if err:
            item = dict(src)
            item["web_error"] = err[:240]
            item["http_status"] = status
            if status == 200 and is_unsupported_format_error(err):
                item["access_status"] = "public"
                item["web_extract_status"] = "unsupported_format"
            elif link_kind(url):
                # A post or video that answers but has nothing to read (no captions,
                # no text body) is still public; only a real failure is unreachable.
                item.pop("web_extract_status", None)
                item["access_status"] = link_access_status(status, err)
                # Nothing was read, so nothing was verified in this run.
                item["quote_verified"] = "unknown"
                item["quote_verified_by"] = None
                item["quote_verified_this_run"] = False
            else:
                item.pop("web_extract_status", None)
                item["access_status"] = {401: "login_required", 403: "blocked",
                                         404: "deleted"}.get(status, "unreachable")
            warnings.append("%s: %s" % (src.get("id"), err[:160]))
            out.append(item)
            count += 1
            continue
        if page is not None:
            item = apply_web(src, page, status=status)
            item.update(info.get("marks") or {})
            out.append(item)
        else:
            out.append(apply_web(src, extract_html(text), status=status))
        count += 1
    return out, warnings
