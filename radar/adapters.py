"""Optional GitHub adapter. Seeds work offline; this is opt-in."""
from __future__ import annotations

import json
import re
import urllib.parse

from .web import safe_curl_fetch

CLEAR_LICENSES = {"MIT", "Apache-2.0", "BSD-3-Clause", "BSD-2-Clause", "0BSD",
                  "ISC", "MPL-2.0", "PostgreSQL", "Unlicense", "CC0-1.0"}


def _curl_json(url, token=None, accept="application/json"):
    headers = ["Accept: %s" % accept]
    if token:
        headers.append("Authorization: Bearer %s" % token)
    text, status, err = safe_curl_fetch(url, headers=headers, timeout=25)
    if err:
        return None, err
    try:
        return json.loads(text), None
    except Exception as exc:
        return None, "JSON 解析失败: %s" % exc


def _keyword_hit(text, keyword):
    kw = str(keyword or "").strip().lower()
    if not kw:
        return False
    # Short ASCII tokens (ai/dc/ups/bim/kv) need word boundaries; Chinese and
    # longer phrases keep substring matching.
    if len(kw) <= 4 and re.fullmatch(r"[a-z0-9]+", kw):
        return re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(kw), text) is not None
    return kw in text


def infer_covers(text, pack, limit=6):
    text = (text or "").lower()
    hits = []
    for item in pack["modules"] + pack["subsystems"]:
        names = [item["name"]] + list(item.get("keywords", []))
        if any(_keyword_hit(text, n) for n in names if str(n).strip()):
            hits.append(item["id"])
    return hits[:limit]


def github_search(query, pack, limit=3, token=None, id_offset=0, sort="updated"):
    url = ("https://api.github.com/search/repositories?q="
           + urllib.parse.quote(query))
    if sort == "best-match":
        url += "&per_page=%d" % max(1, min(limit, 10))
    else:
        url += "&sort=updated&order=desc&per_page=%d" % max(1, min(limit, 10))
    data, err = _curl_json(url, token)
    if err:
        return [], "GitHub 查询失败: %s" % err
    if not isinstance(data, dict) or "items" not in data:
        return [], "GitHub 返回异常: %s" % str(data)[:200]
    out = []
    items = data.get("items", [])
    filtered = 0
    for item in items:
        desc = item.get("description") or ""
        text = " ".join([item.get("full_name", ""), desc] + list(item.get("topics") or []))
        covers = infer_covers(text, pack)
        if not covers:
            filtered += 1
            continue
        lic = (item.get("license") or {}).get("spdx_id") or "unknown"
        out.append({
            "id": "GH-%03d" % (id_offset + len(out) + 1),
            "platform": "github",
            "url": item.get("html_url", ""),
            "title": item.get("full_name", ""),
            "artifact_type": "code",
            "language": "unknown",
            "retrieved_at": item.get("updated_at"),
            "http_status": 200,
            "access_status": "public",
            "license": lic,
            "license_status": "clear" if lic in CLEAR_LICENSES else "needs_review",
            "evidence_level": "metadata",
            "derived_from_real_data": False,
            "stars": item.get("stargazers_count"),
            "covers": covers,
            "borrow_scope": ["workflow"],
            "quotes": [],
            "limitations": "仅 GitHub metadata，未读正文/代码",
            "status": "needs_review",
            "why_selected": "GitHub search: %s" % query,
        })
    warn = None
    if filtered:
        warn = "查询 %s 共返回 %d 条，因描述未命中关键词过滤 %d 条" % (
            query, len(items), filtered)
    return out, warn


def collect_github(pack, limit_per_query=3, max_queries=3, token=None, sort="updated"):
    sources, warnings = [], []
    queries = (pack.get("source_map") or {}).get("github", [])[:max_queries]
    offset = 0
    for q in queries:
        got, warn = github_search(q, pack, limit=limit_per_query, token=token,
                                  id_offset=offset, sort=sort)
        sources.extend(got)
        offset += len(got)
        if warn:
            warnings.append(warn)
    return sources, warnings


def parse_gitee_items(items, pack, query, id_offset=0):
    out = []
    for item in items or []:
        text = " ".join([item.get("full_name", ""), item.get("description") or ""])
        covers = infer_covers(text, pack)
        if not covers:
            continue
        lic = item.get("license") if isinstance(item.get("license"), str) else "unknown"
        out.append({
            "id": "GT-%03d" % (id_offset + len(out) + 1),
            "platform": "gitee",
            "url": item.get("html_url", ""),
            "title": item.get("full_name", ""),
            "artifact_type": "code",
            "language": item.get("language") or "unknown",
            "retrieved_at": item.get("updated_at"),
            "http_status": 200,
            "access_status": "public",
            "license": lic,
            "license_status": "clear" if lic in CLEAR_LICENSES else "needs_review",
            "evidence_level": "metadata",
            "derived_from_real_data": False,
            "stars": item.get("stargazers_count"),
            "covers": covers,
            "borrow_scope": ["workflow"],
            "quotes": [],
            "limitations": "仅 Gitee metadata，未读正文/代码",
            "status": "needs_review",
            "why_selected": "Gitee search: %s" % query,
        })
    return out


def gitee_search(query, pack, limit=3, token=None, id_offset=0):
    if not token:
        return [], "Gitee 需要 GITEE_TOKEN；已跳过（不静默返回空）"
    url = ("https://gitee.com/api/v5/search/repositories?q="
           + urllib.parse.quote(query)
           + "&per_page=%d" % max(1, min(limit, 10)))
    data, err = _curl_json(url, token)
    if err:
        return [], "Gitee 查询失败: %s" % err
    if isinstance(data, dict):
        msg = data.get("message") or str(data)[:200]
        return [], "Gitee 返回异常: %s" % msg
    if not isinstance(data, list):
        return [], "Gitee 返回异常: %s" % str(data)[:200]
    out = parse_gitee_items(data, pack, query, id_offset=id_offset)
    filtered = len(data) - len(out)
    warn = None
    if filtered:
        warn = "查询 %s 共返回 %d 条，因描述未命中关键词过滤 %d 条" % (
            query, len(data), filtered)
    return out, warn


def collect_gitee(pack, limit_per_query=3, max_queries=3, token=None):
    sources, warnings = [], []
    queries = (pack.get("source_map") or {}).get("gitee", [])[:max_queries]
    offset = 0
    for q in queries:
        got, warn = gitee_search(q, pack, limit=limit_per_query, token=token,
                                 id_offset=offset)
        sources.extend(got)
        offset += len(got)
        if warn:
            warnings.append(warn)
    return sources, warnings
