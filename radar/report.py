"""Markdown/JSONL writers for a radar run."""
from __future__ import annotations

import html
import json
from pathlib import Path

from .coverage import gap_rows
from .model import level_for_source, source_label, write_json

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


def _audit_quotes(source):
    return [quote for quote in (source.get("quotes") or []) if isinstance(quote, str) and quote.strip()]


def _audit_quote_label(source):
    """Describe ledger provenance without inferring a source's result from run options."""
    unsupported_fmt = source.get("web_extract_status") == "unsupported_format"
    if not _audit_quotes(source):
        if unsupported_fmt:
            return "无有效引文 · 可访问 · 格式不支持自动抽取（请人工阅读或改用 HTML 文档页）"
        return "无有效引文 · 未核验"
    result = source.get("quote_verified")
    method = source.get("quote_verified_by")
    this_run = source.get("quote_verified_this_run")
    web_error = bool(source.get("web_error")) and not unsupported_fmt
    # An explicit quote check error is not a result. A stored fetch error and
    # same-run result without separate provenance are ambiguous; show that instead.
    verify_error = (not unsupported_fmt) and (
        source.get("quote_verify_error") or (method == "web" and this_run is True and web_error))
    if result not in {"true", "false"}:
        if unsupported_fmt:
            return "可访问 · 格式不支持自动抽取（请人工阅读或改用 HTML 文档页）"
        if verify_error:
            return "联网核验失败 · 未核验"
        if web_error:
            return "未核验 · 网页读取失败"
        if method == "web" and this_run is True:
            return "本轮联网核验未得出结论"
        return "未核验"
    if verify_error:
        return "联网核验有错误 · 结果待复核"
    if method == "human":
        provenance = "人工核验"
    elif method == "web":
        if this_run is True:
            provenance = "本轮联网核验"
        elif this_run is False:
            provenance = "历史联网核验"
        else:
            provenance = "联网核验（轮次无法确认）"
    else:
        provenance = "核验方式无法确认"
    outcome = "引文匹配" if result == "true" else "引文不匹配"
    if unsupported_fmt:
        suffix = " · 格式不支持自动抽取（请人工阅读或改用 HTML 页）"
    elif web_error:
        suffix = " · 网页读取失败"
    else:
        suffix = ""
    return "%s · %s%s" % (provenance, outcome, suffix)


def render_audit_html(pack, sources, coverage, state):
    """Render a zero-CDN, single-file shadcn/ui-styled HTML audit report."""
    summary = coverage.get("summary", {})
    units = list(coverage.get("modules", [])) + list(coverage.get("subsystems", []))
    opts = (state or {}).get("options") or {}
    verify_mode = ("已启用联网步骤（各来源状态见账本）"
                   if (opts.get("verify_quotes") or opts.get("web")) else "离线账本审计")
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

    unit_rows_mod = []
    unit_rows_sub = []
    for u in units:
        lvl = u.get("level", "none")
        if lvl not in _LEVEL_LABEL:
            lvl = "none"
        sids = u.get("sources") or []
        is_single = bool(u.get("single_source"))
        dot_cls = "warn" if (is_single or lvl == "none") else "ok-dim"
        single_txt = " · 单源" if is_single else ""
        src_str = " ".join(_esc(x) for x in sids[:4]) + (" +%d" % (len(sids) - 4) if len(sids) > 4 else "")
        if not sids:
            src_str = "—"
        row_html = (
            '<button type="button" class="unit-row" data-unit="%s" data-source-ids="%s" aria-pressed="false">'
            '<span class="dot %s" title="%s"></span>'
            '<span class="mono unit-id">%s</span>'
            '<span class="unit-name">%s</span>'
            '<span class="unit-stat mono">%d源 / %d域%s</span>'
            '<span class="unit-srcs mono">%s</span>'
            '</button>' % (
                _esc(u.get("id")),
                _esc(json.dumps(sids, ensure_ascii=False)),
                dot_cls,
                _esc(_LEVEL_LABEL[lvl]),
                _esc(u.get("id")),
                _esc(u.get("name")),
                int(u.get("source_count") or 0),
                int(u.get("independent_count") or 0),
                single_txt,
                src_str,
            )
        )
        if u.get("kind") == "subsystem":
            unit_rows_sub.append(row_html)
        else:
            unit_rows_mod.append(row_html)

    _lic_zh = {"clear": "可复用", "proprietary": "专有不可复用", "needs_review": "待复核"}
    _status_zh = {"selected": "已入选", "needs_review": "待复核", "rejected": "已拒绝（不计覆盖）"}
    source_cards = []
    for s in sources:
        quotes = _audit_quotes(s)
        # Keep the card conservative on older ledgers that counted a blank quote.
        # The official coverage rows above are not recomputed.
        lvl = level_for_source(s if quotes or not s.get("quotes") else {**s, "quotes": []})
        safe_url = _safe_http_url(s.get("url"))
        title_text = _esc(s.get("title") or s.get("url") or s.get("id"))
        title_html = (
            '<a class="src-link" href="%s" target="_blank" rel="noopener noreferrer">%s ↗</a>'
            % (_esc(safe_url), title_text)
            if safe_url else '<span class="src-title">%s</span>' % title_text
        )
        quotes_html = "".join(
            '<blockquote class="quote">“%s”</blockquote>' % _esc(q)
            for q in quotes[:2]
        )
        qv = s.get("quote_verified", "unknown")
        qv_text = _audit_quote_label(s)
        status = s.get("status")
        status_text = _status_zh.get(status, "状态未记录")
        lic_status = s.get("license_status") or "needs_review"
        lic_label = _lic_zh.get(lic_status, lic_status)
        lic_text = "%s（%s）" % (_esc(s.get("license") or "未知"), _esc(lic_label))
        needs_attn = (not quotes or qv != "true" or lic_status != "clear" or s.get("quote_verified_by") not in {"human", "web"}
                      or s.get("quote_verify_error") or s.get("web_error") or status != "selected")
        dot_cls = "err" if (qv == "false" or lic_status == "proprietary") else ("warn" if needs_attn else "ok-dim")
        lim = s.get("limitations") or ""
        lim_text = "; ".join(str(x) for x in lim) if isinstance(lim, list) else str(lim)
        lim_html = '<div class="src-lim">边界：%s</div>' % _esc(lim_text) if lim_text else ""
        source_cards.append(
            '<article class="src-item" data-source-id="%s" data-status="%s">'
            '<div class="src-head">'
            '<div class="src-left"><span class="dot %s" title="%s"></span><span class="mono src-id">%s</span>%s</div>'
            '<div class="src-meta">%s · %s · %s · %s</div>'
            '</div>'
            '%s'
            '<div class="src-foot"><span class="mono muted">账本标注 %s</span>'
            '<span class="muted">%s · %s</span></div>'
            '%s'
            '</article>' % (
                _esc(json.dumps(s.get("id"), ensure_ascii=False)),
                _esc(status),
                dot_cls,
                _esc(_LEVEL_LABEL[lvl]),
                _esc(s.get("id")),
                title_html,
                _esc(_LEVEL_LABEL[lvl]),
                _esc(status_text),
                _esc(qv_text),
                lic_text,
                quotes_html,
                _esc(", ".join(s.get("covers") or []) or "-"),
                _esc(source_label(s)),
                _esc("公开" if (s.get("access_status") or "public") == "public" else s.get("access_status")),
                lim_html,
            )
        )

    stat_parts = []
    for key, label in [("strong", "强证"), ("evidence", "证据"), ("mention", "提及"), ("none", "空白")]:
        val = int(summary.get(key) or 0)
        if val > 0:
            stat_parts.append(
                '<span class="stat-chip"><span class="dot lvl-%s"></span>%s <strong class="mono">%d</strong></span>'
                % (key, label, val)
            )
    stat_parts.append('<span class="stat-chip">来源 <strong class="mono">%d</strong></span>' % len(sources))
    if bias_notes:
        stat_parts.append('<span class="stat-note">%s</span>' % _esc(" · ".join(bias_notes)))

    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s · Radar Audit</title>
<style>
:root{--bg:#09090b;--surface:#111114;--hover:rgba(255,255,255,.035);--border:rgba(255,255,255,.08);--border-strong:rgba(255,255,255,.18);--text:#f4f4f5;--muted:#a1a1aa;--dim:#71717a;--strong:#f59e0b;--evidence:#34d399;--mention:#38bdf8;--none:#ef4444;}
html.light{--bg:#fafaf9;--surface:#ffffff;--hover:rgba(9,9,11,.035);--border:rgba(9,9,11,.09);--border-strong:rgba(9,9,11,.22);--text:#09090b;--muted:#52525b;--dim:#71717a;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Inter","PingFang SC","Microsoft YaHei",sans-serif;font-size:13px;line-height:1.55;-webkit-font-smoothing:antialiased;}
.wrap{max-width:1040px;margin:0 auto;padding:32px 24px 72px;}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;}
.muted{color:var(--muted);}
header{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap;padding-bottom:16px;border-bottom:1px solid var(--border);}
h1{margin:0 0 6px;font-size:20px;font-weight:600;letter-spacing:-.02em;}
.sub{font-size:12px;color:var(--dim);display:flex;gap:12px;flex-wrap:wrap;align-items:center;}
.btn{background:transparent;border:1px solid var(--border);color:var(--muted);padding:5px 11px;border-radius:6px;font-size:12px;cursor:pointer;transition:all .15s;}
.btn:hover{border-color:var(--border-strong);color:var(--text);}
.telemetry{display:flex;flex-wrap:wrap;align-items:center;gap:16px;padding:12px 0;border-bottom:1px solid var(--border);font-size:12px;color:var(--muted);}
.stat-chip{display:inline-flex;align-items:center;gap:6px;}
.stat-chip strong{color:var(--text);font-weight:600;}
.stat-note{color:var(--strong);font-size:11.5px;margin-left:auto;}
.dot{width:6px;height:6px;border-radius:50%%;display:inline-block;flex-shrink:0;background:var(--dim);}
.dot.ok-dim{background:rgba(161,161,170,.35);} .dot.warn{background:var(--strong);} .dot.err{background:var(--none);}
.dot.lvl-strong{background:var(--strong);} .dot.lvl-evidence{background:var(--evidence);} .dot.lvl-mention{background:var(--mention);} .dot.lvl-none{background:var(--none);}
.sec-head{display:flex;justify-content:space-between;align-items:baseline;margin:28px 0 12px;gap:10px;}
h2{margin:0;font-size:13px;font-weight:600;color:var(--text);letter-spacing:.01em;}
.matrix-cols{display:grid;grid-template-columns:1fr 1fr;gap:24px;}
@media(max-width:780px){.matrix-cols{grid-template-columns:1fr;}}
.col-label{font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:.06em;padding-bottom:6px;border-bottom:1px solid var(--border);}
.unit-table{display:flex;flex-direction:column;}
.unit-row{width:100%%;display:grid;grid-template-columns:10px 44px 1fr auto auto;align-items:center;gap:10px;padding:9px 8px;background:transparent;border:0;border-bottom:1px solid var(--border);color:inherit;text-align:left;cursor:pointer;transition:background .12s;}
.unit-row:hover{background:var(--hover);}
.unit-row.active{background:var(--hover);box-shadow:inset 2px 0 0 var(--text);}
.unit-id{font-size:11.5px;color:var(--dim);}
.unit-name{font-size:13px;font-weight:500;color:var(--text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.unit-stat{font-size:11px;color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums;}
.unit-srcs{font-size:11px;color:var(--dim);white-space:nowrap;}
.src-list{display:flex;flex-direction:column;border-top:1px solid var(--border);}
.src-item{padding:18px 4px;border-bottom:1px solid var(--border);}
.ledger-note{color:var(--muted);}
.src-head{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap;}
.src-left{display:flex;align-items:center;gap:8px;flex-wrap:wrap;}
.src-id{font-size:11.5px;color:var(--dim);}
.src-meta{font-size:11.5px;color:var(--muted);}
.src-link,.src-title{color:var(--text);font-weight:500;text-decoration:none;}
.src-link:hover{text-decoration:underline;color:var(--mention);}
.quote{margin:10px 0 8px 14px;padding:2px 0 2px 12px;border-left:1px solid var(--border-strong);font-size:12.5px;color:var(--muted);}
.src-foot{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;font-size:11px;color:var(--dim);margin-top:10px;padding-left:14px;}
.src-lim{font-size:11px;color:var(--dim);margin-top:6px;padding-left:14px;}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>%s</h1>
      <div class="sub">
        <span class="mono">%s</span>
        <span>%s</span>
        %s
        %s
      </div>
    </div>
    <button type="button" class="btn" id="themeBtn">切换主题</button>
  </header>

  <section class="telemetry">%s</section>

  <div class="sec-head">
    <h2>覆盖矩阵</h2>
    <button type="button" class="btn" id="resetFilterBtn" style="display:none;">显示全部</button>
  </div>
  <section class="matrix-cols" id="unitGrid">
    <div><div class="col-label mono">管理模块 · Modules</div><div class="unit-table">%s</div></div>
    <div><div class="col-label mono">子系统 · Subsystems</div><div class="unit-table">%s</div></div>
  </section>

  <div class="sec-head">
    <h2 id="ledgerHeading">来源与引文账本（%d）</h2>
  </div>
  <p class="ledger-note" id="ledgerNote" role="status" hidden></p>
  <section class="src-list" id="srcList">%s</section>
</div>
<script>
const themeBtn = document.getElementById('themeBtn');
themeBtn.onclick = () => document.documentElement.classList.toggle('light');
const unitCards = Array.from(document.querySelectorAll('.unit-row'));
const srcList = document.getElementById('srcList');
const srcCards = Array.from(srcList.querySelectorAll('.src-item'));
const sourceById = new Map(srcCards.filter(card => card.dataset.status !== 'rejected')
  .map(card => [JSON.parse(card.dataset.sourceId), card]));
const resetBtn = document.getElementById('resetFilterBtn');
const heading = document.getElementById('ledgerHeading');
const note = document.getElementById('ledgerNote');
function filterByUnit(unit) {
  unitCards.forEach(card => {
    card.classList.toggle('active', card === unit);
    card.setAttribute('aria-pressed', String(card === unit));
  });
  const ids = unit ? JSON.parse(unit.dataset.sourceIds) : [];
  const cards = unit ? ids.map(id => sourceById.get(id)).filter(Boolean) : srcCards;
  srcList.replaceChildren(...cards);
  resetBtn.style.display = unit ? 'inline-block' : 'none';
  heading.textContent = unit
    ? '来源与引文账本 · ' + unit.dataset.unit + '（' + cards.length + '）'
    : '来源与引文账本（' + srcCards.length + '）';
  note.textContent = !unit ? ''
    : !ids.length ? '此单元没有计入覆盖的来源。'
    : cards.length !== ids.length ? '覆盖表中的部分来源在总账本不可用，未显示。' : '';
  note.hidden = !note.textContent;
}
unitCards.forEach(card => card.addEventListener('click', () => {
  filterByUnit(card.classList.contains('active') ? null : card);
}));
resetBtn.addEventListener('click', () => filterByUnit(null));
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
        "".join(stat_parts),
        "".join(unit_rows_mod),
        "".join(unit_rows_sub),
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
        s["id"], _md(s["title"]), s["url"], source_label(s) if s.get("platform") else "",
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
                    sid, source_label(s), level_for_source(s),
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
              or s.get("license_status") != "clear"
              or s.get("web_extract_status") == "unsupported_format"]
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
            if s.get("web_extract_status") == "unsupported_format":
                lines.append("- `%s` access=%s, format=unsupported, license_status=%s：%s（请人工阅读原文件或替换为 HTML 文档页）" % (
                    s["id"], s.get("access_status"), s.get("license_status"),
                    s.get("web_error") or s.get("quote_verify_error") or s.get("limitations", "") or "格式不支持自动抽取"))
            else:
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
