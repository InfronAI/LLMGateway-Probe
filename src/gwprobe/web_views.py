"""Server-rendered pages for the local benchmark console."""

import json
from datetime import datetime
from functools import lru_cache
from html import escape
from urllib.parse import quote

from gwprobe.analysis.reporting import bound_text, report_meta
from gwprobe.catalog.presets import PRESETS
from gwprobe.storage import read_results

PROTOCOL_NAMES = {
    "openai_chat": "Chat Completions",
    "openai_responses": "Responses",
    "anthropic_messages": "Anthropic Messages",
    "gemini_generate": "Gemini generateContent",
}


def page(title, body, refresh=False, section=""):
    links = "".join(
        f'<a href="{path}"'
        + (' aria-current="page"' if section == path else "")
        + f">{name}</a>"
        for path, name in (
            ("/", "工作台"),
            ("/new", "运行检测"),
            ("/targets", "目标配置"),
        )
    )
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        + ('<meta http-equiv="refresh" content="2">' if refresh else "")
        + f'<title>{escape(title)} · Gateway Probe</title><link rel="stylesheet" href="/console.css"></head>'
        + '<body><header><div class="top"><a class="brand" href="/"><i class="logo" aria-hidden="true">∿</i>Gateway Probe</a>'
        + f'<nav aria-label="主导航">{links}</nav></div></header><main><h1>{escape(title)}</h1>{body}</main></body></html>'
    )


@lru_cache(maxsize=128)
def saved_meta(folder, meta_stamp, result_stamp):
    meta_path = folder / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_stamp else {}
    return meta if "protocol_counts" in meta else report_meta(read_results(folder))


def history(folders):
    rows = []
    for folder in folders:
        try:
            meta = folder / "meta.json"
            row = saved_meta(
                folder,
                meta.stat().st_mtime_ns if meta.exists() else None,
                (folder / "results.json").stat().st_mtime_ns,
            )
            rows.append({**row, "name": folder.name})
        except (ValueError, KeyError, OSError):
            continue
    return sorted(rows, key=lambda r: r.get("started", ""), reverse=True)


def stamp(value):
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return "—"


def title_for(r):
    return escape(title_for_plain(r, r["name"]))


def status(r):
    if r.get("cancelled"):
        text, style = "已取消", "neutral"
    elif r["issues"]:
        text, style = f"{r['issues']} 项发现", "warn"
    elif r["inconclusive"]:
        text, style = "待确认", "neutral"
    elif not r["executed"]:
        text, style = "全部跳过", "neutral"
    else:
        text, style = "无发现", "good"
    return f'<span class="status {style}">{text}</span>'


def dashboard(rows, selected):
    counts = {
        q: sum(r["protocol_counts"].get(q, 0) for r in rows) for q in PROTOCOL_NAMES
    }
    total = sum(counts.values())
    bars = "".join(
        f'<div class="barrow"><span>{name}</span><meter aria-label="{name} 执行占比" min="0" max="{max(total, 1)}" value="{counts[q]}"></meter><b>{counts[q]:,}</b></div>'
        for q, name in PROTOCOL_NAMES.items()
    )
    intro = (
        f'<section class="overview"><div><h2>累计协议测量</h2><div class="big">{total:,}<small>次</small></div>'
        f'<div class="stats"><span><b>{len(rows)}</b> 份报告</span><span><b>{sum(r["issues"] for r in rows)}</b> 项发现</span></div></div>'
        f'<div class="bars"><h2>各协议执行次数</h2>{bars}</div></section>'
    )
    filters = (("all", "全部"), ("issues", "有发现"), ("mock", "Mock"))
    tabs = "".join(
        f'<a href="/?filter={k}#history"'
        + (' aria-current="true"' if selected == k else "")
        + f">{label}</a>"
        for k, label in filters
    )
    items = []
    for r in rows:
        mock = (r.get("measurement") or {}).get("source") == "mock"
        if selected == "issues" and not r["issues"] or selected == "mock" and not mock:
            continue
        path = "/reports/" + quote(r["name"], safe="")
        items.append(
            f'<tr><td><a class="reportlink" href="{path}">{title_for(r)}</a> '
            + ('<span class="tag">Mock</span>' if mock else "")
            + f'<small>{escape(stamp(r.get("started")))}</small></td><td>{escape(", ".join(PROTOCOL_NAMES.get(q, q) for q in r["protocol_counts"]))}</td><td class="num">{r["executed"]:,}</td><td>{status(r)}</td></tr>'
        )
    table = (
        '<div class="scroll"><table><thead><tr><th>检测报告</th><th>协议</th><th>已执行</th><th>结果</th></tr></thead><tbody>'
        + "".join(items)
        + "</tbody></table></div>"
        if items
        else '<p class="empty">当前没有匹配的报告。</p>'
    )
    return page(
        "检测工作台",
        intro
        + '<section class="panel" id="history"><div class="heading"><h2>检测记录</h2><a class="primary" href="/new">＋ 运行检测</a></div><nav class="filters" aria-label="报告筛选">'
        + tabs
        + "</nav>"
        + table
        + "</section>",
        section="/",
    )


def options(values, empty=None):
    return (f'<option value="">{escape(empty)}</option>' if empty else "") + "".join(
        f'<option value="{escape(k)}">{escape(v)}</option>' for k, v in values
    )


def protocol_boxes():
    return (
        '<fieldset><legend>检测协议</legend><div class="choices">'
        + "".join(
            f'<label><input type="checkbox" name="protocol" value="{q}" checked>{name}</label>'
            for q, name in PROTOCOL_NAMES.items()
        )
        + "</div></fieldset>"
    )


def new_run(targets, snapshots, token):
    sel = [(k, k) for k in targets]
    presets = options(
        (k, v["title"] + (" · 高成本" if v["high"] else "")) for k, v in PRESETS.items()
    )
    return page(
        "运行检测",
        f'<form class="panel form" action="/run" method="post"><input type="hidden" name="token" value="{escape(token)}"><div class="fields"><label>检测目标<select name="target">{options(sel, "本地 Mock 自检")}</select></label><label>探针预设<select name="preset">{presets}</select></label></div>'
        + protocol_boxes()
        + "<details><summary>基线与探针范围</summary><p>真实目标可选择直连目标或基线快照。本地自检使用内置对照。</p>"
        + f'<div class="fields"><label>直连目标<select name="baseline">{options(sel, "未选择")}</select></label><label>基线快照<select name="baseline_dir">{options([(s["name"], s["name"]) for s in snapshots], "未选择")}</select></label></div>'
        + '<label>探针 ID 前缀<input name="only" placeholder="例如 A1,D1"></label></details><footer><a href="/targets">配置目标</a><button class="primary">开始检测</button></footer></form>',
        section="/new",
    )


def target_form(targets, token):
    existing = "".join(
        f"<li><strong>{escape(k)}</strong> <span>{escape(v['base_url'])}</span></li>"
        for k, v in targets.items()
    )
    return page(
        "目标配置",
        '<section class="panel"><h2>已保存目标</h2>'
        + (
            "<ul>" + existing + "</ul>"
            if existing
            else "<p>尚未配置目标。可以先运行本地 Mock 自检。</p>"
        )
        + "</section>"
        + f'<form class="panel form" action="/targets" method="post"><h2>保存目标</h2><input type="hidden" name="token" value="{escape(token)}"><div class="fields"><label>目标名称<input required name="name"></label><label>Base URL<input type="url" required name="base_url" placeholder="https://gateway.example.com"></label><label>模型 ID<input required name="model"></label><label>密钥环境变量<input name="api_key_env" placeholder="GATEWAY_API_KEY"></label></div>'
        + protocol_boxes()
        + '<footer><span>同名目标将更新配置。</span><button class="primary">保存目标</button></footer></form>',
        section="/targets",
    )


def report_page(name, data, diag):
    meta = report_meta(data)
    base = "/reports/" + quote(name, safe="")
    mock = (meta.get("measurement") or {}).get("source") == "mock"
    header = f'<div class="heading"><a href="/">← 检测记录</a>{status(meta)}</div>'
    if mock:
        header += '<p class="notice">Mock 测量 · 以下结果来自本地模拟服务。</p>'
    header += f'<section class="panel"><h2>运行摘要</h2><p>目标　{escape(", ".join(meta.get("targets", [])))}　 /　基线　{escape(meta.get("baseline") or "未配置")}</p><p>{escape(stamp(meta.get("started")))} · 已执行 {meta["executed"]} 项 · 跳过 {meta["runs"] - meta["executed"]} 项 · 待确认 {meta["inconclusive"]} 条</p></section>'
    sections = []
    for r in diag["routes"]:
        bounds = "".join(
            f"<tr><td>{escape(b['probe_id'])}</td><td>{escape(bound_text(b['target']))}</td><td>{escape(bound_text(b['baseline']))}</td><td>{b.get('delta', '—')}</td></tr>"
            for b in r["boundaries"]
        )
        issues = []
        for f in r["issues"]:
            evidence = f.get("evidence") or {}
            change = ""
            if "direct" in evidence and "gateway" in evidence:
                change = f" <small>基线 {escape(str(evidence['direct']))} → 目标 {escape(str(evidence['gateway']))}</small>"
            issues.append(
                f"<li><b>{escape(f['probe_id'])}</b> · {escape(f['message'])}{change}</li>"
            )
        issues = "".join(issues)
        upstream = r.get("upstream", {}).get("best") or {}
        gateway = r.get("gateway", {}).get("best") or {}
        ident = " · ".join(
            label + " " + escape(value)
            for label, value in (
                ("模型家族", upstream.get("model_family", "未知")),
                ("上游", upstream.get("family", "未知")),
                ("框架", gateway.get("family", "未知")),
            )
        )
        confidence = {"none": "未知", "low": "低", "medium": "中", "high": "高"}
        if gateway:
            ident += (
                "（置信度"
                + confidence.get(r["gateway"].get("confidence"), "未知")
                + "）"
            )
        sections.append(
            f'<section class="panel"><h2>{escape(PROTOCOL_NAMES.get(r["protocol"], r["protocol"]))}</h2><p>{escape(r["target"])} · {r["records"]} 条记录 · {ident}</p>'
            + (
                '<div class="scroll"><table><thead><tr><th>边界探针</th><th>目标</th><th>基线</th><th>差值（目标 − 基线）</th></tr></thead><tbody>'
                + bounds
                + "</tbody></table></div>"
                if bounds
                else ""
            )
            + ("<ul>" + issues + "</ul>" if issues else "")
            + "</section>"
        )
    return page(
        title_for_plain(meta, name),
        header
        + "".join(sections)
        + f'<footer class="panel actions"><a href="{base}/report.html">完整报告与证据 ↗</a><a href="{base}/results.json" download>下载原始 JSON</a></footer>',
    )


def title_for_plain(meta, name):
    return (
        (meta.get("measurement") or {}).get("title")
        or " / ".join(meta.get("targets", []))
        or name
    )
