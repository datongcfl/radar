"""Read X posts and YouTube captions for links the user feeds in.

Only reads the given link: no search, no login, no translated captions, no
speech-to-text. Every request goes through web.safe_curl_fetch(), so the same
URL/DNS checks apply. When a link cannot be read the error says so; nothing is
made up.

X: the public FxEmbed mirror (api.fxtwitter.com). Endpoint shape borrowed from
escape9th/x-post-reader (MIT).
YouTube: the public player endpoint lists caption tracks; the track in the
video's own language is fetched as-is.
"""
from __future__ import annotations

import html as _html
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlsplit

from .model import link_ref
from .web import _sentences, safe_curl_fetch

X_MIRROR = "api.fxtwitter.com"
YT_HOST = "www.youtube.com"
# The Android app client: its caption URLs need no browser-side token.
_YT_CLIENT_VERSION = "20.10.38"
_YT_UA = "com.google.android.youtube/%s (Linux; U; Android 11) gzip" % _YT_CLIENT_VERSION

_CACHE = {}  # one successful read per link per process


class ReadError(str):
    """A read failure, with what it says about the link's access status.

    access: 'public' when the link itself is reachable but there is nothing to
    read (no captions, undecidable language, no text body, a refused caption
    address); 'login_required'; None when the HTTP status decides.
    """
    access = None

    def __new__(cls, text, access=None):
        self = super().__new__(cls, text)
        self.access = access
        return self


def link_access_status(status, err):
    """access_status for a link that could not be read."""
    hint = getattr(err, "access", None)
    if hint:
        return hint
    return {401: "login_required", 403: "blocked", 404: "deleted"}.get(status, "unreachable")


def _dict(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return value if isinstance(value, str) else ""


# Links are parsed in model.link_ref only, so identity and reading cannot drift apart.
def x_status_ref(url):
    """(handle, status_id) for an X/Twitter post link (any alias or mirror host), else None."""
    ref = link_ref(url)
    return (ref[2], ref[1]) if ref and ref[0] == "x" else None


def youtube_video_id(url):
    """Video id for watch / youtu.be / shorts / live / embed / v links, else None."""
    ref = link_ref(url)
    return ref[1] if ref and ref[0] == "youtube" else None


def link_kind(url):
    """'x', 'youtube' or None."""
    ref = link_ref(url)
    return ref[0] if ref else None


def _iso(ts):
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _article_text(article):
    """Long-form X Article body, when the post carries one."""
    if not isinstance(article, dict):
        return ""
    blocks = _dict(article.get("content")).get("blocks")
    blocks = blocks if isinstance(blocks, list) else []
    parts = [_text(article.get("title"))]
    parts += [_text(b.get("text")) for b in blocks if isinstance(b, dict)]
    return "\n\n".join(p for p in parts if p.strip())


def parse_x_payload(raw, status_id):
    """Mirror JSON -> (info, error)."""
    try:
        data = json.loads(raw or "")
    except ValueError:
        return None, "X 镜像返回的不是 JSON"
    tweet = data.get("tweet") if isinstance(data, dict) else None
    if not isinstance(tweet, dict):
        return None, "X 镜像没有返回帖子（%s）" % str(
            data.get("message") if isinstance(data, dict) else "")[:80]
    if str(tweet.get("id") or "") != str(status_id):
        return None, "X 镜像返回的帖子编号与链接不一致"
    body = "\n\n".join(x for x in (_text(tweet.get("text")).strip(),
                                   _article_text(tweet.get("article"))) if x)
    if not body.strip():
        return None, ReadError("帖子没有文字正文（可能只有图片或视频）", "public")
    author = _dict(tweet.get("author"))
    handle = _text(author.get("screen_name")).strip()
    name = _text(author.get("name")).strip()
    first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    return {
        "kind": "x",
        "title": ("@%s: %s" % (handle, first[:60])) if handle else first[:60],
        "text": body,
        "segments": [ln.strip() for ln in body.splitlines() if ln.strip()],
        "language": _text(tweet.get("lang")),
        "marks": {
            "source_kind": "x_post",
            "author": (("%s (@%s)" % (name, handle)).strip() if handle else name),
            "published_at": _iso(tweet.get("created_timestamp")) or tweet.get("created_at"),
            "stats": {k: tweet.get(k) for k in
                      ("likes", "retweets", "replies", "bookmarks", "views")},
            "read_via": X_MIRROR,
        },
    }, None


def read_x_post(url, timeout=20):
    """Returns (info, http_status, error)."""
    ref = x_status_ref(url)
    if not ref:
        return None, 0, "不是 X 帖子链接"
    api = "https://%s/%s/status/%s" % (X_MIRROR, ref[0], ref[1])
    raw, status, err = safe_curl_fetch(api, headers=["Accept: application/json"], timeout=timeout)
    if err:
        return None, status, "X 镜像（%s）没读到: %s" % (X_MIRROR, err)
    info, perr = parse_x_payload(raw, ref[1])
    return info, status, perr


def parse_timedtext(xml):
    """YouTube caption XML (srv1 <text> or srv3 <p>) -> list of caption lines."""
    out = []
    for m in re.finditer(r"<(p|text)\b[^>]*>(.*?)</\1>", xml or "", re.S):
        line = _html.unescape(re.sub(r"<[^>]+>", "", m.group(2)))
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            out.append(line)
    return out


def _lang_code(track):
    return _text(_dict(track).get("languageCode")).strip()


def _base_lang(track):
    return _lang_code(track).split("-")[0].lower()


def _track_order(track):
    return (_lang_code(track), str(track.get("vssId") or ""), str(track.get("baseUrl") or ""))


def choose_caption_track(tracks):
    """(track, error). The track in the video's own language, never a translated one.

    The result does not depend on the order of the list. The only reliable
    sign of the spoken language in the player response is the auto-generated
    (asr) track: a human-made track in that language wins, otherwise the asr
    track. Without an asr track a single human-made language is taken as is;
    several human-made languages cannot be told apart, so nothing is read.
    A track without a language code makes the language undecidable: nothing is read.
    """
    tracks = tracks if isinstance(tracks, list) else []
    tracks = [t for t in tracks if isinstance(t, dict) and _text(t.get("baseUrl"))]
    if not tracks:
        return None, ReadError("这个视频没有字幕（不做语音转文字）", "public")
    if any(not _base_lang(t) for t in tracks):
        return None, ReadError("有字幕没标语言，判断不了原语言，没读", "public")
    asr = sorted((t for t in tracks if t.get("kind") == "asr"), key=_track_order)
    manual = sorted((t for t in tracks if t.get("kind") != "asr"), key=_track_order)
    if asr:
        langs = sorted({_base_lang(t) for t in asr})
        if len(langs) > 1:
            return None, ReadError(
                "视频有多种语言的自动字幕（%s），判断不了原语言，没读" % "、".join(langs), "public")
        same = [t for t in manual if _base_lang(t) == langs[0]]
        return (same[0] if same else asr[0]), None
    langs = sorted({_base_lang(t) for t in manual})
    if len(langs) > 1:
        return None, ReadError("视频有多种语言的人工字幕（%s）且没有自动字幕，判断不了哪条是原语言，没读"
                               % "、".join(langs), "public")
    return manual[0], None


def pick_caption_track(tracks):
    """The chosen track, or None when there is none or the language is undecidable."""
    return choose_caption_track(tracks)[0]


def _caption_url_error(url, video_id, track=None):
    """Why a caption address must not be fetched, or None when it is the expected one."""
    try:
        parts = urlsplit(_text(url))
    except ValueError:
        return ReadError("字幕地址不是预期的 YouTube 地址，已拒绝", "public")
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    # netloc, not hostname: a port or a user@ part is not the expected address.
    # Parameter names are matched case-insensitively so "TLANG" or "V" cannot slip by.
    names = [k.lower() for k, _ in pairs]
    if not (parts.scheme == "https" and parts.netloc.lower() == YT_HOST
            and parts.path == "/api/timedtext" and "tlang" not in names):
        return ReadError("字幕地址不是预期的 YouTube 地址，已拒绝", "public")
    if any(k != k.lower() for k, _ in pairs if k.lower() in ("v", "lang")):
        return ReadError("字幕地址不是预期的 YouTube 地址，已拒绝", "public")
    if not video_id or [v for k, v in pairs if k == "v"] != [video_id]:
        return ReadError("字幕地址指向的视频与链接不是同一个，已停止核验", "public")
    if track is not None:
        want = _lang_code(track)
        if not want or [v for k, v in pairs if k == "lang"] != [want]:
            return ReadError("字幕地址的语言与所选字幕不一致，已停止核验", "public")
    return None


def _caption_url_ok(url, video_id=None, track=None):
    if video_id is None:
        named = [v for k, v in parse_qsl(urlsplit(_text(url)).query, keep_blank_values=True) if k == "v"]
        video_id = named[0] if named else ""
    return _caption_url_error(url, video_id, track) is None


def _publish_date(video_id, timeout):
    """Best effort: the watch page carries the publish date; failure is not an error."""
    page, _, err = safe_curl_fetch("https://%s/watch?v=%s" % (YT_HOST, video_id), timeout=timeout)
    if err or not page:
        return None
    m = (re.search(r'itemprop="datePublished"\s+content="([^"]+)"', page)
         or re.search(r'"publishDate":"([^"]+)"', page))
    return m.group(1) if m else None


def read_youtube(url, timeout=20, want_date=False):
    """Returns (info, http_status, error). Captions only; no audio transcription."""
    vid = youtube_video_id(url)
    if not vid:
        return None, 0, "不是 YouTube 视频链接"
    body = json.dumps({"context": {"client": {
        "clientName": "ANDROID", "clientVersion": _YT_CLIENT_VERSION,
        "androidSdkVersion": 30, "hl": "en"}}, "videoId": vid})
    raw, status, err = safe_curl_fetch(
        "https://%s/youtubei/v1/player?prettyPrint=false" % YT_HOST,
        headers=["Content-Type: application/json"], timeout=timeout, ua=_YT_UA, data=body)
    if err:
        return None, status, "YouTube 视频信息没读到: %s" % err
    try:
        data = json.loads(raw or "")
    except ValueError:
        return None, status, "YouTube 返回的不是 JSON"
    if not isinstance(data, dict):
        return None, status, "YouTube 返回的不是预期的结构"
    play = _dict(data.get("playabilityStatus"))
    if play.get("status") != "OK":
        state = _text(play.get("status"))
        return None, status, ReadError(
            "YouTube 不给读这个视频: %s %s" % (state, _text(play.get("reason"))[:120]),
            "login_required" if state == "LOGIN_REQUIRED" else None)
    details = _dict(data.get("videoDetails"))
    if details.get("videoId") != vid:
        return None, status, "YouTube 返回的视频编号与链接不一致"
    tracks = _dict(_dict(data.get("captions")).get("playerCaptionsTracklistRenderer")
                   ).get("captionTracks")
    tracks = tracks if isinstance(tracks, list) else []
    track, terr = choose_caption_track(tracks)
    if not track:
        return None, status, terr
    uerr = _caption_url_error(track["baseUrl"], vid, track)
    if uerr:
        return None, status, uerr
    xml, cstatus, cerr = safe_curl_fetch(track["baseUrl"], timeout=timeout)
    if cerr:
        return None, cstatus, "YouTube 字幕没读到: %s" % cerr
    segments = parse_timedtext(xml)
    if not segments:
        return None, cstatus, "YouTube 字幕接口返回空内容"
    auto = track.get("kind") == "asr"
    marks = {
        "source_kind": "youtube_captions",
        "caption_kind": "auto" if auto else "manual",
        "caption_lang": _lang_code(track),
        # asr_track: language confirmed by the auto-generated track; only_track: the
        # single human-made language was taken, the spoken language is not confirmed.
        "caption_lang_basis": ("asr_track" if any(
            isinstance(t, dict) and t.get("kind") == "asr" for t in tracks) else "only_track"),
        "channel": _text(details.get("author")),
        "views": details.get("viewCount"),
        "read_via": YT_HOST,
    }
    if want_date:
        marks["published_at"] = _publish_date(vid, timeout)
    return {
        "kind": "youtube",
        "title": _text(details.get("title")) or vid,
        "text": " ".join(segments),
        "segments": segments,
        "language": _lang_code(track).split("-")[0],
        "marks": marks,
    }, cstatus, None


def read_link(url, timeout=20, want_date=False):
    """Read an X or YouTube link once per process. Returns (info, status, error)."""
    kind = link_kind(url)
    if not kind:
        return None, 0, "不是 X 或 YouTube 链接"
    key = (kind, x_status_ref(url)[1] if kind == "x" else youtube_video_id(url))
    hit = _CACHE.get(key)
    if hit and not (want_date and kind == "youtube" and "published_at" not in hit["marks"]):
        return hit, 200, None
    if kind == "x":
        info, status, err = read_x_post(url, timeout=timeout)
    else:
        info, status, err = read_youtube(url, timeout=timeout, want_date=want_date)
    if info and not err:
        _CACHE[key] = info
    return info, status, err


def link_marks(url):
    """Type marks (source_kind, caption_kind, ...) from a read done earlier in this process."""
    kind = link_kind(url)
    if not kind:
        return {}
    key = (kind, x_status_ref(url)[1] if kind == "x" else youtube_video_id(url))
    return dict((_CACHE.get(key) or {}).get("marks") or {})


def link_page(info):
    """Shape a read result like web.extract_html() output."""
    return {"title": info.get("title") or "", "description": "", "text": info.get("text") or "",
            "truncated": False, "no_license_scan": True, "quotes": candidate_quotes(info)}


def candidate_quotes(info, keywords=None, max_quotes=3):
    """Verbatim candidates: post sentences per line, or runs of caption lines.

    Machine captions have no punctuation, so sentence splitting does not work
    there; consecutive caption lines are joined into 80-180 char runs instead.
    Runs that mention a pack keyword come first.
    """
    segments = info.get("segments") or []
    if info.get("kind") == "youtube":
        pool, cur = [], ""
        for seg in segments:
            nxt = (cur + " " + seg).strip()
            if len(nxt) > 180 and cur:
                pool.append(cur)
                nxt = seg
            cur = nxt
            if len(cur) >= 80:
                pool.append(cur)
                cur = ""
        if cur and not pool:
            pool.append(cur)
    else:
        sents = []
        for line in segments:
            # A line that is only a link (plus an emoji or a bullet) is not a sentence.
            if len(re.sub(r"https?://\S+", "", line).strip()) < 12:
                continue
            sents.extend(s for s in _sentences(line) if not s.endswith("…"))
        pool = [s for s in sents if 25 <= len(s) <= 180] or [s for s in sents if len(s) >= 12]
    kws = [str(k).lower() for k in (keywords or []) if str(k).strip()]
    if kws:
        pool = ([p for p in pool if any(k in p.lower() for k in kws)]
                + [p for p in pool if not any(k in p.lower() for k in kws)])
    return list(dict.fromkeys(pool))[:max_quotes]
