"""Pack/source loading and validation for the radar MVP."""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections import namedtuple
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

LEVELS = {"none": 0, "mention": 1, "evidence": 2, "strong": 3}
LEVEL_NAMES = {v: k for k, v in LEVELS.items()}

PLATFORMS = {"github", "gitee", "npm", "pypi", "maven", "web", "docs", "tender"}
ACCESS = {"public", "api_limited", "login_required", "paywalled", "blocked",
          "deleted", "proprietary", "unreachable"}
LICENSE_STATUS = {"clear", "needs_review", "proprietary"}
EVIDENCE = {"marketing", "metadata", "readme", "docs", "real_artifact",
            "code_tests", "production"}
STATUS = {"selected", "rejected", "needs_review"}
QUOTE_VERIFIED = {"true", "false", "unknown"}
QUOTE_VERIFIED_BY = {"web", "human"}
ARTIFACTS = {"code", "readme", "prd", "quote_sheet", "subsystem_list",
             "ui_reference", "manual", "benchmark", "article", "docs"}

TRACKING = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
            "spm", "from", "share_token"}

# v0.2.1: the six fields a human/agent must provide.
MINIMAL_FIELDS = ["id", "url", "evidence_level", "covers", "quotes", "status"]
# --strict keeps the v0.1 contract.
STRICT_FIELDS = ["id", "platform", "url", "title", "artifact_type", "access_status",
                 "license", "license_status", "evidence_level", "covers",
                 "status", "why_selected"]


class RadarError(Exception):
    pass


def load_json(path):
    path = Path(path)
    if not path.exists():
        raise RadarError("文件不存在: %s" % path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RadarError("JSON 解析失败: %s (%s)" % (path, exc)) from exc


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.%d.%s.tmp" % (path.name, os.getpid(), uuid.uuid4().hex[:8]))
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def normalized_host(url):
    """Normalize hostname for independent-source deduplication (lowercase, strip trailing dot and www.)."""
    host = (urlsplit(str(url or "").strip()).hostname or "").rstrip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


# The same X post or YouTube video can be reached through several hosts.
# Every subdomain of these counts (m., mobile., api., d., music., ...).
_X_ROOT_HOSTS = ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com")
_YT_ROOT_HOSTS = ("youtube.com", "youtube-nocookie.com")
_X_STATUS_PATH = re.compile(r"^/([A-Za-z0-9_]{1,20}|i(?:/web)?)/status(?:es)?/(\d{5,25})(?:/|$)")
_YT_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
# 11-character path words under /embed/ and /v/ that are players, not videos.
_YT_NOT_AN_ID = frozenset({"videoseries", "live_stream"})


def _under(host, roots):
    return any(host == r or host.endswith("." + r) for r in roots)


def _is_x_host(host):
    return _under(host, _X_ROOT_HOSTS)


def _is_youtube_host(host):
    return host == "youtu.be" or _under(host, _YT_ROOT_HOSTS)


def link_ref(url):
    """('x', post_id, handle) / ('youtube', video_id, None) for a link to one post or video.

    The single place where X and YouTube links are parsed: deduplication,
    independent-source counting and the readers all go through it, so a link
    cannot be one thing for identity and another for reading.
    A link that names two different videos (repeated or conflicting v=) is not
    a link to one video and gives None.
    """
    parts = urlsplit(str(url or "").strip())
    if parts.scheme.lower() not in ("http", "https"):
        return None
    host = normalized_host(url)
    path = parts.path or ""
    if _is_x_host(host):
        mm = _X_STATUS_PATH.match(path)
        if not mm:
            return None
        handle = mm.group(1)
        return ("x", mm.group(2), "i" if handle.startswith("i/") else handle)
    if not _is_youtube_host(host):
        return None
    segs = [seg for seg in path.split("/") if seg]
    named = [v for k, v in parse_qsl(parts.query, keep_blank_values=True) if k == "v"]
    vid = None
    if host == "youtu.be":
        vid = segs[0] if segs else None
    elif segs[:1] == ["watch"]:
        vid = named[0] if named else None
    elif len(segs) >= 2 and segs[0] in {"shorts", "live", "embed", "v"}:
        vid = segs[1]
    if not vid or not _YT_VIDEO_ID.match(vid) or vid in _YT_NOT_AN_ID:
        return None
    if any(v != vid for v in named):
        return None
    return ("youtube", vid, None)


def link_identity(url):
    """('x', post_id) / ('youtube', video_id) for a link to one post or video, else None.

    Identity is the post or video id, not the host or the handle in the path:
    x.com, twitter.com, mobile and mirror links to one post are one source.
    """
    ref = link_ref(url)
    return ref[:2] if ref else None


def source_host(url):
    """Host used to count independent sources: mirrors and alternate domains fold into one."""
    host = normalized_host(url)
    if _is_x_host(host):
        return "x.com"
    if _is_youtube_host(host):
        return "youtube.com"
    return host


def valid_quotes(quotes):
    """Return non-empty string quotes only."""
    return [q.strip() for q in (quotes or []) if isinstance(q, str) and q.strip()]


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def canonical_url(url):
    """Canonicalize for dedup: scheme, netloc (port), query order, tracking."""
    if not url:
        return ""
    ident = link_identity(url)
    if ident:
        return ("https://x.com/i/status/%s" if ident[0] == "x"
                else "https://youtube.com/watch?v=%s") % ident[1]
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    scheme = (parts.scheme or "https").lower()
    if scheme in {"http", "https"}:
        scheme = "https"
    try:
        port = parts.port
    except ValueError:
        port = None
    if port and port not in (80, 443):
        host = "%s:%d" % (host, port)
    path = parts.path.rstrip("/") or "/"
    if path.lower().endswith(".git"):
        path = path[:-4] or "/"
    if host in {"github.com", "gitee.com"}:
        segs = path.split("/")
        if len(segs) > 2:
            segs[1] = segs[1].lower()
            segs[2] = segs[2].lower()
        path = "/".join(segs)
    query = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                   if k.lower() not in TRACKING)
    return urlunsplit((scheme, host, path, urlencode(query), ""))


def _require(cond, msg):
    if not cond:
        raise RadarError(msg)


def load_pack(path):
    data = load_json(path)
    _require(isinstance(data, dict), "pack 顶层必须是对象")
    for key in ("schema_version", "pack", "version", "title", "modules", "subsystems"):
        _require(key in data, "pack 缺少字段 %s" % key)
    _require(data.get("schema_version") == 1, "pack.schema_version 必须是 1")
    _require(str(data.get("pack", "")).strip(), "pack.pack 不能为空")
    _require(str(data.get("title", "")).strip(), "pack.title 不能为空")
    _require(isinstance(data["modules"], list) and data["modules"], "pack.modules 至少 1 条")
    _require(isinstance(data["subsystems"], list) and data["subsystems"], "pack.subsystems 至少 1 条")

    ids = set()
    for kind in ("modules", "subsystems"):
        prefix = "M" if kind == "modules" else "S"
        for i, item in enumerate(data[kind]):
            where = "%s[%d]" % (kind, i)
            _require(isinstance(item, dict), "%s 必须是对象" % where)
            for key in ("id", "name", "artifacts", "keywords"):
                _require(key in item, "%s 缺少 %s" % (where, key))
            _require(re.match(r"^%s\d{2}$" % prefix, str(item["id"])), "%s.id 格式应为 %s01" % (where, prefix))
            _require(item["id"] not in ids, "id 重复: %s" % item["id"])
            ids.add(item["id"])
            _require(str(item["name"]).strip(), "%s.name 不能为空" % where)
            _require(isinstance(item["artifacts"], list) and item["artifacts"], "%s.artifacts 至少 1 条" % where)
            _require(isinstance(item["keywords"], list) and item["keywords"], "%s.keywords 至少 1 条" % where)
    return data


def _is_host(host, domain):
    return host == domain or host.endswith("." + domain)


RepoRef = namedtuple("RepoRef", "platform owner repo subkind subpath")


def parse_repo_ref(url):
    """Parse a GitHub/Gitee repository reference, or return None.

    Only the exact host (or a subdomain) counts, so evilgithub.com is rejected.
    A trailing .git is stripped without touching names like my.github-tool.
    subkind is 'root', 'blob' (subpath is (ref, file_path)) or 'other'
    (issues/pull/releases/discussions/..., subpath is the remaining path).
    """
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return None
    if _is_host(host, "github.com"):
        platform = "github"
    elif _is_host(host, "gitee.com"):
        platform = "gitee"
    else:
        return None
    path = [p for p in (parts.path or "").split("/") if p]
    if len(path) < 2:
        return None
    owner, repo = path[0], path[1]
    if repo.endswith(".git"):
        repo = repo.removesuffix(".git")
    if not owner or not repo:
        return None
    if len(path) == 2:
        return RepoRef(platform, owner, repo, "root", "")
    if path[2] == "blob" and len(path) >= 5:
        return RepoRef(platform, owner, repo, "blob", (path[3], "/".join(path[4:])))
    return RepoRef(platform, owner, repo, "other", "/".join(path[2:]))


def _infer_platform(url):
    host = (urlsplit(url).hostname or "").lower()
    if _is_host(host, "github.com"):
        return "github"
    if _is_host(host, "gitee.com"):
        return "gitee"
    if _is_host(host, "npmjs.com"):
        return "npm"
    if _is_host(host, "pypi.org"):
        return "pypi"
    if _is_host(host, "readthedocs.io"):
        return "docs"
    return "web"


def _default_title(url):
    ref = parse_repo_ref(url)
    if ref and ref.platform == "github":
        return "%s/%s" % (ref.owner, ref.repo)
    parts = urlsplit(url)
    path = [p for p in parts.path.split("/") if p]
    if not path:
        return parts.hostname or url
    return path[-1].replace("-", " ").replace("_", " ")


def _default_artifact(platform):
    return "code" if platform in {"github", "gitee", "npm", "pypi", "maven"} else "article"


def normalize_source(src, pack, index=0, strict=False):
    """Fill v0.2.1 defaults; in strict mode require the v0.1 12 fields."""
    where = "sources[%d]" % index
    _require(isinstance(src, dict), "%s 必须是对象" % where)
    for key in MINIMAL_FIELDS:
        _require(key in src, "%s 缺少最小字段 %s" % (where, key))
    if strict:
        for key in STRICT_FIELDS:
            _require(key in src, "%s --strict 缺少字段 %s" % (where, key))

    out = dict(src)
    url = str(out.get("url", ""))
    _require(url.startswith(("http://", "https://")), "%s.url 必须是 http(s)" % where)
    default_platform = _infer_platform(url)
    out.setdefault("platform", default_platform)
    out.setdefault("title", _default_title(url))
    out.setdefault("artifact_type", _default_artifact(out["platform"]))
    out.setdefault("access_status", "public")
    out.setdefault("license", "unknown")
    out.setdefault("license_status", "needs_review")
    out.setdefault("why_selected", "")
    out.setdefault("language", "unknown")
    out.setdefault("derived_from_real_data", False)
    out.setdefault("borrow_scope", [])
    out.setdefault("limitations", "")
    qv = out.get("quote_verified", "unknown")
    if isinstance(qv, bool):
        qv = "true" if qv else "false"
    out["quote_verified"] = qv
    out.setdefault("quote_verified_by", None)
    out["quote_verified_this_run"] = False

    _require(str(out["id"]).strip(), "%s.id 不能为空" % where)
    _require(out["platform"] in PLATFORMS, "%s.platform 非法: %s" % (where, out["platform"]))
    _require(out["artifact_type"] in ARTIFACTS, "%s.artifact_type 非法" % where)
    _require(out["access_status"] in ACCESS, "%s.access_status 非法" % where)
    _require(out["license_status"] in LICENSE_STATUS, "%s.license_status 非法" % where)
    _require(out["evidence_level"] in EVIDENCE, "%s.evidence_level 非法" % where)
    _require(out["status"] in STATUS, "%s.status 非法" % where)
    _require(isinstance(out["covers"], list) and out["covers"], "%s.covers 至少 1 条" % where)
    valid_ids = {m["id"] for m in pack["modules"]} | {s["id"] for s in pack["subsystems"]}
    for cid in out["covers"]:
        _require(cid in valid_ids, "%s.covers 含不存在的 id: %s" % (where, cid))
    _require(isinstance(out["quotes"], list), "%s.quotes 必须是数组" % where)
    _require(all(isinstance(q, str) for q in out["quotes"]), "%s.quotes 元素必须是字符串" % where)
    _require(out["quote_verified"] in QUOTE_VERIFIED,
             "%s.quote_verified 必须是 true/false/unknown" % where)
    _require(out.get("quote_verified_by") in (None, "", "web", "human"),
             "%s.quote_verified_by 必须是 web/human/空" % where)
    return out


def validate_source(src, pack, index=0, strict=True):
    return normalize_source(src, pack, index=index, strict=strict)


def load_seeds(path, pack, strict=False):
    data = load_json(path)
    _require(isinstance(data, dict), "seeds 顶层必须是对象")
    _require(data.get("schema_version") == 1, "seeds.schema_version 必须是 1")
    _require(data.get("pack") in (None, pack["pack"]), "seeds.pack 与 pack 不一致")
    sources = data.get("sources")
    _require(isinstance(sources, list) and sources, "seeds.sources 至少 1 条")
    seen = set()
    out = []
    for i, src in enumerate(sources):
        item = normalize_source(src, pack, i, strict=strict)
        _require(item["id"] not in seen, "source id 重复: %s" % item["id"])
        seen.add(item["id"])
        out.append(item)
    return out


def enforce_web_verification(sources):
    """Ignore seed-provided marks: only non-empty quotes verified in this run can count."""
    for src in sources:
        if not src.get("quote_verified_this_run") or not valid_quotes(src.get("quotes")):
            src["quote_verified"] = "unknown"
            src["quote_verified_by"] = None
    return sources


def _is_caption_host(host):
    return _is_youtube_host(host)


def is_caption_source(src):
    """YouTube 来源读到的是字幕（机器听写或人工字幕），不是页面原文。

    按 URL 判断，不靠可以被改掉的字段：字幕来源自己最高 evidence，也不能
    充当把别的来源抬到 strong / high 的“第二个独立来源”。
    """
    return (src.get("source_kind") == "youtube_captions"
            or _is_caption_host(normalized_host(src.get("url", ""))))


def source_label(src):
    """Platform plus the source-type mark, for reports."""
    label = src.get("platform") or "web"
    if is_caption_source(src):
        kind = {"auto": "机器字幕", "manual": "人工字幕"}.get(src.get("caption_kind"), "字幕")
        return "%s·%s" % (label, kind)
    if src.get("source_kind") == "x_post":
        return "%s·X帖" % label
    return label


def level_for_source(src):
    if src.get("status") == "rejected":
        return "none"
    if src.get("access_status") in {"deleted", "blocked", "unreachable"}:
        return "mention"
    has_quote = bool(valid_quotes(src.get("quotes")))
    verified = src.get("quote_verified", "unknown")
    by = src.get("quote_verified_by")
    ev = src.get("evidence_level")
    if has_quote and ev in {"real_artifact", "code_tests", "production"}:
        # Strong requires machine verification, not a human declaration.
        if verified == "false":
            return "mention"
        if verified == "true" and by == "web" and not is_caption_source(src):
            return "strong"
        return "evidence"
    if has_quote and ev in {"readme", "docs"}:
        return "mention" if verified == "false" else "evidence"
    return "mention"


ACCESS_RANK = {"public": 0, "api_limited": 1, "login_required": 2,
               "paywalled": 3, "proprietary": 3, "blocked": 4,
               "deleted": 5, "unreachable": 6}


def _merge_status(a, b):
    for value in ("selected", "needs_review", "rejected"):
        if a == value or b == value:
            return value
    return a or b


def merge_sources(sources):
    """Dedup by canonical URL; never lose covers/quotes when replacing metadata."""
    by_url = {}
    for src in sources:
        key = canonical_url(src["url"]) or src["id"]
        if key not in by_url:
            by_url[key] = dict(src)
            by_url[key]["_merged_from"] = [src["id"]]
            continue
        cur = by_url[key]
        merged_from = cur["_merged_from"] + [src["id"]]
        one_rejected = (cur.get("status") == "rejected") != (src.get("status") == "rejected")
        if cur.get("status") == "rejected" and src.get("status") != "rejected":
            covers = list(src.get("covers") or [])
            quotes = list(src.get("quotes") or [])
            stronger = src
        elif src.get("status") == "rejected" and cur.get("status") != "rejected":
            covers = list(cur.get("covers") or [])
            quotes = list(cur.get("quotes") or [])
            stronger = cur
        else:
            covers = sorted(set(cur.get("covers", [])) | set(src.get("covers", [])))
            quotes = list(dict.fromkeys((cur.get("quotes") or []) + (src.get("quotes") or [])))
            stronger = src if LEVELS[level_for_source(src)] > LEVELS[level_for_source(cur)] else cur
        merged = dict(stronger)
        merged["covers"] = covers
        merged["quotes"] = quotes
        merged["_merged_from"] = merged_from
        merged["status"] = _merge_status(cur.get("status"), src.get("status"))
        if one_rejected:
            merged["quote_verified_this_run"] = bool(stronger.get("quote_verified_this_run"))
            merged["quote_verified"] = stronger.get("quote_verified", "unknown")
            merged["quote_verified_by"] = stronger.get("quote_verified_by")
        else:
            # Merging two active entries requires both to have been verified this run
            # so an unverified seed cannot inherit quote_verified_this_run=True via OR.
            merged["quote_verified_this_run"] = bool(
                cur.get("quote_verified_this_run") and src.get("quote_verified_this_run"))
            verified = (cur.get("quote_verified", "unknown"), src.get("quote_verified", "unknown"))
            if "false" in verified:
                merged["quote_verified"] = "false"
            elif all(v == "true" for v in verified):
                merged["quote_verified"] = "true"
            else:
                merged["quote_verified"] = "unknown"
            bys = (cur.get("quote_verified_by"), src.get("quote_verified_by"))
            merged["quote_verified_by"] = ("web" if merged["quote_verified"] == "true" and all(b == "web" for b in bys)
                                           else ("human" if "human" in bys else None))
        merged["access_status"] = max(
            (cur.get("access_status"), src.get("access_status")),
            key=lambda x: ACCESS_RANK.get(x, 0))
        by_url[key] = merged
    out = list(by_url.values())
    ids = [s["id"] for s in out]
    if len(ids) != len(set(ids)):
        raise RadarError("来源 ID 重复: %s" % sorted({x for x in ids if ids.count(x) > 1}))
    return out
