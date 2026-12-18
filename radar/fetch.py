"""Optional network refresh for source state (v0.2.5)."""
from __future__ import annotations

import hashlib
from datetime import datetime

from .web import parse_response_headers, safe_curl_request


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_headers(text):
    """Parse the last header block (redirects can produce several)."""
    return parse_response_headers(text)


def apply_fetch(source, status, headers, content_hash, error=None):
    out = dict(source)
    out["http_status"] = status
    out["last_seen"] = _now()
    if content_hash:
        out["content_hash"] = content_hash
    if headers.get("etag"):
        out["etag"] = headers["etag"]
    if headers.get("last-modified"):
        out["last_modified"] = headers["last-modified"]
    if error:
        out["fetch_error"] = str(error)[:240]
    if status == 200:
        out["access_status"] = "public"
    elif status == 401:
        out["access_status"] = "login_required"
    elif status == 403:
        out["access_status"] = "blocked"
    elif status == 404:
        out["access_status"] = "deleted"
    return out


def fetch_one(url, timeout=20):
    """Returns (status, headers, sha256, error) through the unified safe curl fetch."""
    if not str(url).startswith(("http://", "https://")):
        return 0, {}, None, "非 http(s) URL"
    raw, status, headers, err = safe_curl_request(
        url, timeout=timeout, max_bytes=8 * 1024 * 1024, allow_binary=True)
    digest = hashlib.sha256(raw).hexdigest() if raw is not None else None
    return status, headers or {}, digest, err


def fetch_sources(sources, limit=0, timeout=20):
    """Refresh selected sources; returns (sources, warnings)."""
    out, warnings = [], []
    count = 0
    for src in sources:
        if limit and count >= limit:
            out.append(src)
            continue
        if src.get("status") == "rejected":
            out.append(src)
            continue
        status, headers, digest, err = fetch_one(src.get("url", ""), timeout=timeout)
        if err:
            warnings.append("%s: %s" % (src.get("id"), err[:160]))
        out.append(apply_fetch(src, status, headers, digest, err))
        count += 1
    return out, warnings
