"""Standalone HTML evidence tables for the technical report."""

import html
import json
from collections import defaultdict


def escape(value):
    return html.escape(str(value))


def preview(value):
    text = json.dumps(value, ensure_ascii=False, indent=2)
    return escape(text[:1600] + (" …" if len(text) > 1600 else ""))


def evidence_table(data):
    fs = defaultdict(list)
    for f in data.get("findings", []):
        fs[(f["target"], f["protocol"], f["probe_id"])].append(f)
    index = {p["id"]: p for p in data.get("probes", [])}
    routes = defaultdict(list)
    for r in data.get("runs", []):
        routes[r["target"], r["protocol"]].append(r)
    content = [
        '<h2>逐项测量</h2><p><a href="results.json">下载完整请求、响应和流式事件</a></p>'
    ]
    for (name, q), runs in routes.items():
        content.append(
            f"<details><summary>{escape(name)} · {escape(q)}（{len(runs)} 项）</summary>"
        )
        for r in runs:
            pid = r["probe_id"]
            p = index.get(pid, {})
            turns = r.get("turns") or []
            findings = fs[name, q, pid]
            status = (
                str(turns[-1]["ir"]["status"])
                if turns
                else r.get("skipped") or r.get("outcome") or "无逐轮记录"
            )
            content.append(
                f"<details><summary>{escape(pid)} · {escape(status)}"
                + (f" · {len(findings)} 项观测" if findings else "")
                + "</summary>"
            )
            if p:
                content.append("<p>" + escape(p.get("title", pid)) + "</p>")
            for f in findings:
                content.append(
                    "<p>"
                    + escape(f.get("severity", ""))
                    + " "
                    + escape(f.get("code", f["label"]))
                    + " · "
                    + escape(f.get("message", ""))
                    + "</p>"
                )
            for i, t in enumerate(turns, 1):
                ex, ir = t.get("exchange", {}), t.get("ir", {})
                metrics = ir.get("metrics") or {}
                content.append(
                    f"<details><summary>第 {i} 轮 · HTTP {escape(ir.get('status', '?'))} · {escape(round(ex.get('latency_ms', 0)))} ms</summary>"
                )
                for label, val in (
                    ("请求", ex.get("request_body")),
                    ("响应", ir.get("body")),
                    ("Usage", metrics or None),
                    ("SSE", (ir.get("stream") or {}).get("grammar")),
                ):
                    if val is not None:
                        content.append(f"<p>{label}</p><pre>{preview(val)}</pre>")
                content.append("</details>")
            content.append("</details>")
        content.append("</details>")
    return "".join(content)
