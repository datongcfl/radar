"""Markdown/JSONL writers for a radar run."""
from __future__ import annotations

import html
import json
from pathlib import Path

from .coverage import gap_rows
from .model import level_for_source, write_json

_LEVEL_LABEL = {
    "strong": "STRONG · 强证",
    "evidence": "EVIDENCE · 证据",
    "mention": "MENTION · 提及",
    "none": "NONE · 空白",
}


def _esc(value):
    return html.escape(str(value or ""), quote=True)


def _safe_http_url(url):
    raw = str(url or "").strip()
    return raw if raw.lower().startswith(("http://", "https://")) else ""


def render_audit_html(pack, sources, coverage, state):
    """Render a zero-CDN, single-file shadcn/ui-styled HTML audit report."""
    summary = coverage.get("summary", {})
    units = list(coverage.get("modules", [])) + list(coverage.get("subsystems", []))
    opts = (state or {}).get("options") or {}
    verify_mode = "联网原文核验" if (opts.get("verify_quotes") or opts.get("web")) else "离线账本审计"
    created_at = str((state or {}).get("created_at") or "")[:19].replace("T", " ")
    radar_ver = (state or {}).get("radar_version") or ""

    # Compute platform bias and license warnings without mutating state
    plat_counts = {}
    for s in sources:
        if s.get("status") != "rejected":
            p = s.get("platform") or "web"
            plat_counts[p] = plat_counts.get(p, 0) + 1
    active_total = sum(plat_counts.values())
    bias_notes = []
    if active_total >= 3:
        for p, cnt in sorted(plat_counts.items(), key=lambda x: -x[1]):
            if cnt / active_total >= 0.9:
                bias_notes.append("平台偏置：%.0f%% 来源集中于 %s" % (cnt * 100 / active_total, p))
    prop_cnt = sum(1 for s in sources if s.get("license_status") == "proprietary")
    if prop_cnt:
        bias_notes.append("含 %d 条专有许可来源（不可直接代码复用）" % prop_cnt)

    unit_cards = []
    for u in units:
        lvl = u.get("level", "none")
        if lvl not in _LEVEL_LABEL:
            lvl = "none"
        sids = u.get("sources") or []
        single_badge = '<span class="pill warn">单源待印证</span>' if u.get("single_source") else ""
        src_str = ", ".join(_esc(x) for x in sids) if sids else "暂无覆盖来源"
        unit_cards.append(
            '<button type="button" class="unit-card lvl-%s" data-unit="%s">'
            '<div class="unit-top"><span class="mono muted">%s · %s</span>'
            '<span class="lvl-pill lvl-%s">%s</span></div>'
            '<div class="unit-name">%s</div>'
            '<div class="unit-meta"><span>%d 来源 · %d 独立域</span>%s</div>'
            '<div class="unit-srcs mono muted">%s</div>'
            '</button>' % (
                _esc(lvl),
                _esc(u.get("id")),
                _esc(u.get("id")),
                "子系统" if u.get("kind") == "subsystem" else "模块",
                _esc(lvl),
                _esc(lvl.upper()),
                _esc(u.get("name")),
                int(u.get("source_count") or 0),
                int(u.get("independent_count") or 0),
                single_badge,
                src_str,
            )
        )

    source_cards = []
    for s in sources:
        lvl = level_for_source(s)
        safe_url = _safe_http_url(s.get("url"))
        title_text = _esc(s.get("title") or s.get("url") or s.get("id"))
        title_html = (
            '<a class="src-link" href="%s" target="_blank" rel="noopener noreferrer">%s ↗</a>'
            % (_esc(safe_url), title_text)
            if safe_url else '<span class="src-title">%s</span>' % title_text
        )
        covers_attr = " ".join(_esc(c) for c in (s.get("covers") or []))
        quotes_html = "".join(
            '<blockquote class="quote">“%s”</blockquote>' % _esc(q)
            for q in (s.get("quotes") or [])[:2] if str(q).strip()
        )
        qv = s.get("quote_verified", "unknown")
        qv_by = s.get("quote_verified_by") or ""
        qv_badge = (
            '<span class="pill ok">原文已核验 (%s)</span>' % _esc(qv_by or "web")
            if qv == "true" else
            ('<span class="pill err">引文不匹配</span>' if qv == "false" else '<span class="pill">待核验</span>')
        )
        lic_status = s.get("license_status") or "needs_review"
        lic_cls = "ok" if lic_status == "clear" else ("err" if lic_status == "proprietary" else "warn")
        lic_html = '<span class="pill %s">%s (%s)</span>' % (
            lic_cls, _esc(s.get("license") or "unknown"), _esc(lic_status)
        )
        lim = s.get("limitations") or ""
        lim_text = "; ".join(str(x) for x in lim) if isinstance(lim, list) else str(lim)
        lim_html = '<div class="src-lim">边界：%s</div>' % _esc(lim_text) if lim_text else ""
        source_cards.append(
            '<article class="src-card" data-covers="%s">'
            '<div class="src-head">'
            '<div class="src-left"><span class="mono accent">%s</span>%s</div>'
            '<div class="src-badges"><span class="lvl-pill lvl-%s">%s</span>%s%s</div>'
            '</div>'
            '%s'
            '<div class="src-foot"><span class="mono muted">覆盖：%s</span>'
            '<span class="muted">%s · %s</span></div>'
            '%s'
            '</article>' % (
                covers_attr,
                _esc(s.get("id")),
                title_html,
                _esc(lvl),
                _esc(lvl.upper()),
                qv_badge,
                lic_html,
                quotes_html,
                _esc(", ".join(s.get("covers") or []) or "-"),
                _esc(s.get("platform") or "web"),
                _esc(s.get("access_status") or "public"),
                lim_html,
            )
        )

    warnings_html = "".join(
        '<div class="alert">%s</div>' % _esc(w) for w in bias_notes
    )

    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s · Radar Audit</title>
<style>
:root{--bg:#09090b;--card:#111114;--subtle:rgba(255,255,255,.04);--border:rgba(255,255,255,.10);--text:#fafafa;--muted:#a1a1aa;--dim:#71717a;--strong:#f59e0b;--evidence:#34d399;--mention:#38bdf8;--none:#ef4444;}
html.light{--bg:#fafaf9;--card:#ffffff;--subtle:rgba(9,9,11,.04);--border:rgba(9,9,11,.12);--text:#09090b;--muted:#52525b;--dim:#71717a;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Inter","PingFang SC","Microsoft YaHei",sans-serif;font-size:13.5px;line-height:1.55;-webkit-font-smoothing:antialiased;}
.wrap{max-width:1080px;margin:0 auto;padding:28px 20px 56px;}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;}
.muted{color:var(--muted);} .accent{color:var(--evidence);font-weight:600;}
header{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;flex-wrap:wrap;padding-bottom:18px;border-bottom:1px solid var(--border);}
h1{margin:0 0 4px;font-size:21px;font-weight:700;letter-spacing:-.02em;}
.sub{font-size:12px;color:var(--muted);display:flex;gap:10px;flex-wrap:wrap;align-items:center;}
.btn{background:var(--card);border:1px solid var(--border);color:var(--text);padding:6px 12px;border-radius:8px;font-size:12px;cursor:pointer;}
.btn:hover{border-color:var(--muted);}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:18px 0;}
.kpi{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:12px 14px;}
.kpi-num{font-size:24px;font-weight:700;line-height:1.2;margin-top:4px;}
.alerts{display:flex;flex-direction:column;gap:6px;margin-bottom:16px;}
.alert{padding:9px 12px;border-radius:8px;border:1px solid rgba(245,158,11,.35);background:rgba(245,158,11,.08);color:var(--strong);font-size:12px;}
.sec-head{display:flex;justify-content:space-between;align-items:center;margin:22px 0 10px;gap:10px;}
h2{margin:0;font-size:14.5px;font-weight:600;}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:10px;}
.unit-card{text-align:left;background:var(--card);border:1px solid var(--border);border-left:3px solid var(--dim);border-radius:10px;padding:11px 12px;color:inherit;cursor:pointer;transition:border-color .15s;}
.unit-card:hover,.unit-card.active{border-color:var(--text);}
.unit-card.lvl-strong{border-left-color:var(--strong);} .unit-card.lvl-evidence{border-left-color:var(--evidence);} .unit-card.lvl-mention{border-left-color:var(--mention);} .unit-card.lvl-none{border-left-color:var(--none);}
.unit-top{display:flex;justify-content:space-between;align-items:center;font-size:11px;margin-bottom:5px;}
.unit-name{font-size:13.5px;font-weight:600;margin-bottom:5px;}
.unit-meta{display:flex;gap:6px;align-items:center;flex-wrap:wrap;font-size:11px;color:var(--muted);}
.unit-srcs{font-size:10.5px;margin-top:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.lvl-pill{padding:1px 7px;border-radius:5px;font:600 10px ui-monospace,monospace;}
.lvl-pill.lvl-strong{background:rgba(245,158,11,.15);color:var(--strong);}
.lvl-pill.lvl-evidence{background:rgba(52,211,153,.15);color:var(--evidence);}
.lvl-pill.lvl-mention{background:rgba(56,189,248,.15);color:var(--mention);}
.lvl-pill.lvl-none{background:rgba(239,68,68,.15);color:var(--none);}
.pill{display:inline-block;padding:1px 7px;border-radius:5px;font-size:10.5px;border:1px solid var(--border);background:var(--subtle);color:var(--muted);}
.pill.ok{color:var(--evidence);border-color:rgba(52,211,153,.35);} .pill.warn{color:var(--strong);border-color:rgba(245,158,11,.35);} .pill.err{color:var(--none);border-color:rgba(239,68,68,.35);}
.src-list{display:flex;flex-direction:column;gap:9px;}
.src-card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:12px 14px;}
.src-card.hidden{display:none;}
.src-head{display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap;}
.src-left{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}
.src-badges{display:flex;gap:5px;flex-wrap:wrap;align-items:center;}
.src-link,.src-title{color:var(--text);font-weight:600;text-decoration:none;}
.src-link:hover{text-decoration:underline;color:var(--mention);}
.quote{margin:8px 0;padding:7px 10px;border-left:2px solid var(--mention);background:var(--subtle);border-radius:0 6px 6px 0;font-size:12px;color:var(--muted);}
.src-foot{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;font-size:11.5px;margin-top:6px;}
.src-lim{font-size:11.5px;color:var(--muted);margin-top:4px;}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>%s · 商业与证据审计体检单</h1>
      <div class="sub">
        <span class="mono">pack: %s</span>
        <span class="pill ok">%s</span>
        %s
        %s
      </div>
    </div>
    <button type="button" class="btn" id="themeBtn">浅色 / 暗夜切换</button>
  </header>

  <section class="kpis">
    <div class="kpi"><div class="mono muted" style="font-size:11px;">STRONG · 强证</div><div class="kpi-num" style="color:var(--strong);">%d</div></div>
    <div class="kpi"><div class="mono muted" style="font-size:11px;">EVIDENCE · 证据</div><div class="kpi-num" style="color:var(--evidence);">%d</div></div>
    <div class="kpi"><div class="mono muted" style="font-size:11px;">MENTION · 提及</div><div class="kpi-num" style="color:var(--mention);">%d</div></div>
    <div class="kpi"><div class="mono muted" style="font-size:11px;">NONE · 空白</div><div class="kpi-num" style="color:var(--none);">%d</div></div>
    <div class="kpi"><div class="mono muted" style="font-size:11px;">TOTAL SOURCES</div><div class="kpi-num">%d</div></div>
  </section>

  %s

  <div class="sec-head">
    <h2>1. Overview · 模块×子系统覆盖矩阵（点击卡片下钻过滤来源）</h2>
    <button type="button" class="btn" id="resetFilterBtn" style="display:none;">显示全部来源</button>
  </div>
  <section class="grid" id="unitGrid">%s</section>

  <div class="sec-head">
    <h2 id="ledgerHeading">2. Dive · 原始来源与引文账本（%d 条）</h2>
  </div>
  <section class="src-list" id="srcList">%s</section>
</div>
<script>
const themeBtn = document.getElementById('themeBtn');
themeBtn.onclick = () => document.documentElement.classList.toggle('light');
const unitCards = Array.from(document.querySelectorAll('.unit-card'));
const srcCards = Array.from(document.querySelectorAll('.src-card'));
const resetBtn = document.getElementById('resetFilterBtn');
const heading = document.getElementById('ledgerHeading');
function filterByUnit(uid) {
  let shown = 0;
  unitCards.forEach(c => c.classList.toggle('active', !!uid && c.dataset.unit === uid));
  srcCards.forEach(card => {
    const covers = (card.dataset.covers || '').split(/\\s+/);
    const hit = !uid || covers.includes(uid);
    card.classList.toggle('hidden', !hit);
    if (hit) shown++;
  });
  resetBtn.style.display = uid ? 'inline-block' : 'none';
  heading.textContent = uid
    ? '2. Dive · 模块 ' + uid + ' 关联来源（' + shown + ' 条）'
    : '2. Dive · 原始来源与引文账本（' + srcCards.length + ' 条）';
}
unitCards.forEach(c => c.addEventListener('click', () => {
  const same = c.classList.contains('active');
  filterByUnit(same ? '' : c.dataset.unit);
}));
resetBtn.addEventListener('click', () => filterByUnit(''));
</script>
</body>
</html>
""" % (
        _esc(pack.get("title") or pack.get("pack")),
        _esc(pack.get("title") or pack.get("pack")),
        _esc(pack.get("pack")),
        _esc(verify_mode),
        ('<span class="mono">v%s</span>' % _esc(radar_ver)) if radar_ver else "",
        ('<span>%s</span>' % _esc(created_at)) if created_at else "",
        int(summary.get("strong") or 0),
        int(summary.get("evidence") or 0),
        int(summary.get("mention") or 0),
        int(summary.get("none") or 0),
        len(sources),
        ('<div class="alerts">%s</div>' % warnings_html) if warnings_html else "",
        "".join(unit_cards),
        len(sources),
        "".join(source_cards),
    )


def _md(text):
    return str(text or "").replace("|", "\\|")


def _source_row(s):
    lic = s.get("license", "unknown")
    if s.get("license_status") == "proprietary":
        lic += "（不可复用）"
    elif s.get("license_status") == "needs_review":
        lic += "（需复核）"
    return "| `%s` | [%s](%s) | %s | %s | %s | %s |" % (
        s["id"], _md(s["title"]), s["url"], s.get("platform", ""),
        level_for_source(s), lic, s.get("access_status", ""),
    )


def render_toc(pack, coverage):
    lines = [
        "# %s · 雷达目录" % pack["title"],
        "",
        "Pack: `%s` v%s" % (pack["pack"], pack.get("version", "")),
        "",
        "## 管理模块",
        "",
        "| ID | 模块 | 覆盖 | 来源数 | 最强来源 |",
        "| --- | --- | --- | ---: | --- |",
    ]
    for row in coverage["modules"]:
        single = "（单源）" if row.get("single_source") else ""
        lines.append("| `%s` | %s | **%s**%s | %d | %s |" % (
            row["id"], _md(row["name"]), row["level"], single, row["source_count"],
            row["strongest"] or "—"))
    lines.extend(["", "## 子系统", "",
                  "| ID | 子系统 | 覆盖 | 来源数 | 最强来源 |",
                  "| --- | --- | --- | ---: | --- |"])
    for row in coverage["subsystems"]:
        single = "（单源）" if row.get("single_source") else ""
        lines.append("| `%s` | %s | **%s**%s | %d | %s |" % (
            row["id"], _md(row["name"]), row["level"], single, row["source_count"],
            row["strongest"] or "—"))
    lines.extend(["", "## 怎么读", "",
                  "- `strong`：有一手证据/可验证数据；`evidence`：文档/README 有流程或字段；",
                  "- `mention`：只提到名字；`none`：没有来源；",
                  "- 覆盖度不是质量排名，它只说明“这块有没有证据、下一步该补什么”。", ""])
    return "\n".join(lines)


def render_coverage(pack, sources, coverage):
    smap = {s["id"]: s for s in sources}
    lines = ["# 覆盖度明细", "",
             "| 层级 | 数量 |", "| --- | ---: |"]
    for k, v in coverage["summary"].items():
        lines.append("| %s | %d |" % (k, v))
    lines.extend(["", "## 管理模块", ""])
    for row in coverage["modules"]:
        lines.append("### %s %s — %s" % (row["id"], row["name"], row["level"]))
        lines.append("")
        if not row["sources"]:
            lines.append("没有来源。")
        else:
            lines.append("| 来源 | 平台 | 等级 | 许可 | 访问 |")
            lines.append("| --- | --- | --- | --- | --- |")
            for sid in row["sources"]:
                s = smap[sid]
                lines.append("| `%s` | %s | %s | %s | %s |" % (
                    sid, s["platform"], level_for_source(s),
                    s.get("license", ""), s.get("access_status", "")))
        lines.append("")
    lines.extend(["## 子系统", ""])
    for row in coverage["subsystems"]:
        lines.append("- **%s %s** — %s（%d 个来源）" % (
            row["id"], row["name"], row["level"], row["source_count"]))
    same = [r for r in coverage["modules"] + coverage["subsystems"]
            if r.get("independent_count", 0) < 2 and r.get("evidence_count", 0) >= 2]
    lines.extend(["", "## 同源待印证", "",
                  "这些模块有 ≥2 条证据，但来自同一 host；不能当独立互证。", ""])
    if same:
        for row in same:
            lines.append("- `%s` %s（独立 host %d）" % (
                row["id"], row["name"], row.get("independent_count", 0)))
    else:
        lines.append("- 无")
    lines.append("")
    return "\n".join(lines)


def render_gaps(pack, coverage):
    gaps = gap_rows(coverage, "evidence")
    single = [r for r in coverage["modules"] + coverage["subsystems"] if r.get("single_source")]
    lines = ["# 缺口清单", "",
             "## 没有证据的模块", ""]
    if not gaps:
        lines.append("没有缺口：所有模块至少有 `evidence` 级来源。")
    for row in gaps:
        lines.append("## %s %s — %s" % (row["id"], row["name"], row["level"]))
        lines.append("")
        lines.append("下一轮查询建议：")
        arts = next((x.get("artifacts") for x in pack["modules"] + pack["subsystems"]
                     if x["id"] == row["id"]), None) or ["资料"]
        art_str = arts[0] if arts else "资料"
        for tpl in pack.get("query_templates", []):
            try:
                q = tpl.format(module=row["name"], artifact=art_str,
                               industry=pack["title"],
                               subsystem=row["name"], platform="github")
            except Exception:
                q = tpl
            lines.append("- `%s`" % q)
        lines.append("")
    lines.extend(["", "## 单源待印证", "",
                  "这些模块只有 1 个来源；按单源规则，最高只能算 `evidence`，需要第二源。", ""])
    if single:
        for row in single:
            lines.append("- `%s` %s（%s，来源 `%s`）" % (
                row["id"], row["name"], row["level"], ", ".join(row["sources"])))
    else:
        lines.append("- 无")
    same = [r for r in coverage["modules"] + coverage["subsystems"]
            if r.get("independent_count", 0) < 2 and r.get("evidence_count", 0) >= 2]
    lines.extend(["", "## 同源待印证", "",
                  "这些模块有 ≥2 条证据，但来自同一 host；不能当独立互证。", ""])
    if same:
        for row in same:
            lines.append("- `%s` %s（独立 host %d）" % (
                row["id"], row["name"], row.get("independent_count", 0)))
    else:
        lines.append("- 无")
    lines.append("")
    return "\n".join(lines)


def render_report(pack, sources, coverage, state):
    # 低星但覆盖 ≥2 格：星数低但信息密度高，才值得单独提醒
    covered_by = {}
    for s in sources:
        for cid in s.get("covers", []):
            covered_by.setdefault(s["id"], set()).add(cid)
    low = [s for s in sources
           if isinstance(s.get("stars"), int) and s["stars"] <= 50
           and len(covered_by.get(s["id"], set())) >= 2]
    issues = [s for s in sources if s.get("access_status") != "public"
              or s.get("license_status") != "clear"]
    lines = [
        "# %s · 雷达运行报告" % state.get("title", pack["title"]),
        "",
        "Run: `%s` · Pack: `%s` v%s · Radar: v%s" % (
            state.get("run_id", ""), pack["pack"], pack.get("version", ""),
            state.get("radar_version", "?")),
        "",
        "## 一句话",
        "",
        "本次用 %d 条来源，覆盖 %d 个管理模块 + %d 个子系统；强/证据/提及/空 = %d/%d/%d/%d。" % (
            len(sources), len(coverage["modules"]), len(coverage["subsystems"]),
            coverage["summary"]["strong"], coverage["summary"]["evidence"],
            coverage["summary"]["mention"], coverage["summary"]["none"]),
        "",
        "## 平台覆盖",
        "",
        "| 平台 | 来源数 |",
        "| --- | ---: |",
    ]
    for p, n in sorted(coverage["platforms"].items()):
        lines.append("| %s | %d |" % (p, n))
    total = len(sources)
    for p, n in coverage["platforms"].items():
        if total and n / total >= 0.9 and len(coverage["platforms"]) == 1:
            lines.extend(["",
                          "> ⚠️ **平台偏置**：%d/%d 来源全部来自单一平台 `%s`。"
                          "此结论只代表该平台视野，不代表行业全貌；"
                          "换平台（gitee/web/registry）补搜可降低偏置。" % (n, total, p)])
            break
    lines.extend(["", "## 低星但高覆盖的发现", ""])
    if low:
        for s in low:
            lines.append("- `%s` [%s](%s) — %d★，覆盖 %d 格，%s" % (
                s["id"], _md(s["title"]), s["url"], s["stars"],
                len(covered_by.get(s["id"], set())), s.get("why_selected", "")))
    else:
        lines.append("- 本次没有「低星（≤50）但覆盖 ≥2 格」的来源；这不代表没有低星好资料。")
    lines.extend(["", "## 访问/许可需要注意", ""])
    if issues:
        for s in issues:
            lines.append("- `%s` access=%s, license_status=%s：%s" % (
                s["id"], s.get("access_status"), s.get("license_status"),
                s.get("limitations", "") or "需人工复核"))
    else:
        lines.append("- 本次来源均为 public + clear。")
    singles = [r for r in coverage["modules"] + coverage["subsystems"] if r.get("single_source")]
    lines.extend(["", "## 单源模块", ""])
    if singles:
        for r in singles:
            lines.append("- `%s` %s（%s）" % (r["id"], r["name"], r["level"]))
    else:
        lines.append("- 无")
    lines.extend(["", "## 来源清单", "",
                  "| ID | 标题 | 平台 | 等级 | 许可 | 访问 |",
                  "| --- | --- | --- | --- | --- | --- |"])
    for s in sources:
        lines.append(_source_row(s))
    lines.extend(["", "## 边界", "",
                  "- 大多数来源只到 metadata/readme/docs，不等于代码已验证；",
                  "- 专有来源只进参考池，不进可复用池；",
                  "- 覆盖度不是完整性证明，只是“有没有证据”的导航。", ""])
    return "\n".join(lines)


def write_run(out_dir, pack, sources, coverage, state):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for stale in ("changes.md", "changes.json", "diff.md"):
        path = out / stale
        if path.exists():
            path.unlink()
    with (out / "sources.jsonl").open("w", encoding="utf-8") as fh:
        for s in sources:
            fh.write(json.dumps(s, ensure_ascii=False) + "\n")
    write_json(out / "coverage.json", coverage)
    write_json(out / "state.json", state)
    (out / "toc.md").write_text(render_toc(pack, coverage), encoding="utf-8")
    (out / "coverage.md").write_text(render_coverage(pack, sources, coverage), encoding="utf-8")
    (out / "gaps.md").write_text(render_gaps(pack, coverage), encoding="utf-8")
    (out / "report.md").write_text(render_report(pack, sources, coverage, state), encoding="utf-8")
    (out / "audit.html").write_text(render_audit_html(pack, sources, coverage, state), encoding="utf-8")
