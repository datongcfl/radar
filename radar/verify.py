"""Verify quotes against source content (v1.1), no third-party deps."""
from __future__ import annotations

import json
from datetime import datetime

from .model import parse_repo_ref
from .readers import link_kind, link_marks, read_link
from .web import (MAX_FETCH_BYTES, UA, extract_html, fetch_text,
                  is_unsupported_format_error, safe_curl_fetch, verify_quotes)


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _repo(url):
    ref = parse_repo_ref(url)
    if not ref or ref.subkind == "other":
        return None
    return ref.owner, ref.repo


def _github_file(url):
    ref = parse_repo_ref(url)
    if ref and ref.platform == "github" and ref.subkind == "blob":
        branch, path = ref.subpath
        return ref.owner, ref.repo, branch, path
    return None


def _curl_text(url, headers=None, timeout=20):
    return safe_curl_fetch(url, headers=headers, timeout=timeout, max_bytes=MAX_FETCH_BYTES, ua=UA)


def source_text(src, timeout=20):
    """Best-effort text for a source. Returns (text, status, error)."""
    url = src.get("url", "")
    platform = src.get("platform")
    if link_kind(url):
        # X post / YouTube captions: read by link type, whatever platform the seed says.
        info, status, err = read_link(url, timeout=timeout)
        if err or not info:
            return None, status, err or "没读到"
        return info["text"], status or 200, None
    if platform == "github":
        ref = parse_repo_ref(url)
        if ref and ref.platform == "github" and ref.subkind in ("root", "blob"):
            repo = (ref.owner, ref.repo)
            headers = ["Accept: application/vnd.github.raw"]
            import os
            if os.environ.get("GITHUB_TOKEN"):
                headers.append("Authorization: Bearer %s" % os.environ["GITHUB_TOKEN"])
            if ref.subkind == "blob":
                branch, path = ref.subpath
                return _curl_text(
                    "https://api.github.com/repos/%s/%s/contents/%s?ref=%s" % (
                        repo[0], repo[1], path, branch),
                    headers=headers, timeout=timeout)
            readme, status, err = _curl_text(
                "https://api.github.com/repos/%s/%s/readme" % repo,
                headers=headers, timeout=timeout)
            meta, _, _ = _curl_text(
                "https://api.github.com/repos/%s/%s" % repo,
                headers=["Accept: application/vnd.github+json"] + ([headers[-1]] if len(headers) > 1 else []),
                timeout=timeout)
            desc = ""
            try:
                desc = json.loads(meta or "{}").get("description") or ""
            except Exception:
                desc = ""
            text = "\n\n".join(x for x in (readme or "", desc) if x)
            if text:
                return text, status or 200, None
            return None, status, err or "GitHub README/description 为空"
    if platform == "gitee":
        ref = parse_repo_ref(url)
        if ref and ref.platform == "gitee" and ref.subkind == "root":
            repo = (ref.owner, ref.repo)
            last = None
            for branch in ("main", "master"):
                text, status, err = _curl_text(
                    "https://gitee.com/%s/%s/raw/%s/README.md" % (repo[0], repo[1], branch),
                    timeout=timeout)
                if not err:
                    return text, status, None
                last = (text, status, err)
            return last
    text, status, err = fetch_text(url, timeout=timeout)
    if err:
        return None, status, err
    page = extract_html(text, max_chars=200000)
    return page.get("verify_text") or page.get("text", ""), status, None


def verify_source(src, timeout=20):
    out = dict(src)
    text, status, err = source_text(src, timeout=timeout)
    out["quote_verified_by"] = "web"
    out["quote_verified_at"] = _now()
    out["quote_verified_this_run"] = True
    if err:
        out["quote_verified"] = "unknown"
        out["quote_verify_error"] = err[:200]
        if status == 200 and is_unsupported_format_error(err):
            out["http_status"] = status
            out["access_status"] = "public"
            out["web_extract_status"] = "unsupported_format"
        else:
            out.pop("web_extract_status", None)
            hint = getattr(err, "access", None)
            if hint and link_kind(src.get("url", "")):
                # X / YouTube link that answered but had nothing to read, or wants a login.
                out["http_status"] = status
                out["access_status"] = hint
        return out
    out.pop("quote_verify_error", None)
    out.pop("web_extract_status", None)
    out.pop("web_error", None)
    # Web pages are cut at 200000 chars; a post, a caption track and a single
    # GitHub blob are read whole, so a missing quote there is a hard false.
    url = src.get("url", "")
    complete = bool(link_kind(url)) or bool(_github_file(url))
    cut = len(text or "") >= 200000 and not complete
    out["quote_verified"] = verify_quotes(
        src.get("quotes") or [], text, truncated=cut,
        min_chars_for_false=1 if complete else 300)
    out["quote_verify_chars"] = len(text or "")
    out.update(link_marks(src.get("url", "")))
    return out


def verify_sources(sources, limit=0, timeout=20):
    out, warnings = [], []
    count = 0
    for src in sources:
        if limit and count >= limit:
            out.append(src)
            continue
        if src.get("status") == "rejected" or not (src.get("quotes") or []):
            out.append(src)
            continue
        item = verify_source(src, timeout=timeout)
        if item.get("quote_verify_error"):
            warnings.append("%s: %s" % (src.get("id"), item["quote_verify_error"]))
        out.append(item)
        count += 1
    return out, warnings
