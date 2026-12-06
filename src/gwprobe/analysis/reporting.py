"""Offline diagnosis, report rendering and comparison for both result formats."""

import html
from collections import defaultdict
from pathlib import Path

from gwprobe.analysis.identity import collect, identify
from gwprobe.engine.baselines import compare_limits
from gwprobe.storage import atomic_text, json_text


def diagnosis(
    data, profiles, targets=None, protocols=None, reattribute=False, operators=None
):
    groups = defaultdict(list)
    for r in data.get("runs", []):
        if (not targets or r["target"] in targets) and (
            not protocols or r["protocol"] in protocols
        ):
            groups[r["target"], r["protocol"]].append(r)
    routes = []
    profiles = list(profiles)
    for (name, q), runs in groups.items():
        fs = [
            f
            for f in data.get("findings", [])
            if f["target"] == name and f["protocol"] == q
        ]
        detail = [
            r for r in runs if r.get("turns") or (r.get("limit") or {}).get("trials")
        ]
        recorded_ids = {r["probe_id"] for r in detail}
        identity = next(
            (
                i
                for i in data.get("route_identities", [])
                if i["target"] == name and i["protocol"] == q
            ),
            {},
        )
        if reattribute or not identity:
            fv = collect(runs)
            identity = {
                "upstream": identify(profiles, fv, "upstream", operators),
                "gateway": identify(profiles, fv, "gateway", operators),
            }
        boundaries = []
        for r in runs:
            if l := r.get("limit"):
                base = (r.get("baseline") or {}).get("limit")
                boundaries.append(
                    {
                        "probe_id": r["probe_id"],
                        "target": {
                            k: v
                            for k, v in l.items()
                            if k in ("bounded", "value", "first_reject", "ignored")
                        },
                        "baseline": base,
                        **compare_limits(l, base),
                    }
                )
        changes = []
        for f in fs:
            code = f.get("code", "")
            source = (
                "upstream_request"
                if f["label"] == "REQUEST_REWRITE" and code.startswith("MOCK_")
                else "upstream_response"
                if code.startswith(("MOCK_RESPONSE_", "MOCK_ERROR_STATUS"))
                else "baseline_observation"
                if f.get("evidence_tier") == "baseline_diff"
                and f["label"] not in ("LIMIT_DIFF", "INCONCLUSIVE")
                else None
            )
            if source:
                changes.append(
                    {
                        "source": source,
                        "observation": f.get("message", ""),
                        **{
                            k: f[k]
                            for k in ("probe_id", "turn", "code", "label", "evidence")
                            if k in f
                        },
                    }
                )
        routes.append(
            {
                "target": name,
                "protocol": q,
                "records": len(runs),
                "detailed": len(detail),
                "skipped": sum(bool(r.get("skipped")) for r in runs),
                "models": sorted({r["model"] for r in runs if r.get("model")}),
                "paired_records": sum(
                    (r.get("baseline") or {}).get("state") == "recorded" for r in runs
                ),
                "journal_records": sum(bool(r.get("mock")) for r in runs),
                "changes": changes,
                "boundaries": boundaries,
                "issues": [
                    f
                    for f in fs
                    if f["label"] != "INCONCLUSIVE" and f["probe_id"] in recorded_ids
                ],
                "unverified": len(
                    {f["probe_id"] for f in fs if f["label"] == "INCONCLUSIVE"}
                ),
                **{k: identity[k] for k in ("upstream", "gateway") if k in identity},
            }
        )
    return {
        "version": 1,
        "measurement": data.get("measurement") or {},
        "baseline": data.get("baseline"),
        "cancelled": bool(data.get("cancelled")),
        "routes": routes,
    }


def bound_text(l):
    if not l or l.get("ignored") or l["bounded"] == "inconclusive":
        return "未确定"
    if l["bounded"] == "exact":
        return str(l["value"])
    return (f"≥ {l['value']}" if "value" in l else "") + (
        f" < {l['first_reject']}" if "first_reject" in l else ""
    )


def summary(route):
    lines = [
        f"## {route['target']} · {route['protocol']}",
        "",
        f"{route['records']} 条测量，{route['paired_records']} 条带直连对照，{route['skipped']} 条跳过。",
    ]
    for field, label in (("upstream", "推理供应商"), ("gateway", "网关框架")):
        a = route.get(field) or {}
        best = a.get("best") or {}
        lines.append(
            f"- {label}：{best.get('family', '未知')}"
            + (
                f"（模型家族 {best['model_family']}）"
                if best.get("model_family")
                else ""
            )
            + f" · {a.get('confidence', 'none')}"
        )
    lines.append(f"- 请求与响应变化：{len(route['changes'])} 项有对照证据")
    lines.append(f"- 规模边界：{len(route['boundaries'])} 项")
    lines.append(
        f"- 兼容性问题：{len(route['issues'])} 项，另有 {route['unverified']} 项未确定"
    )
    return "\n".join(lines)


def report_text(diag, detailed):
    blocks = [
        "# LLM Gateway 兼容性报告",
        f"直连基线：{diag.get('baseline') or '未配置'}",
    ]
    if (diag.get("measurement") or {}).get("source") == "mock":
        blocks.append("本地 Mock 测量，使用模拟服务及其配置的边界。")
    for r in diag["routes"]:
        blocks.append(summary(r))
        if detailed:
            rows = [
                f"- {b['probe_id']}：网关 {bound_text(b['target'])}，基线 {bound_text(b['baseline'])}（{b['relation']}）"
                for b in r["boundaries"]
            ]
            rows += [
                f"- {f.get('severity', '')} {f['probe_id']} · {f.get('code', f['label'])} · {f.get('message', '')}"
                for f in r["issues"]
            ]
            if rows:
                blocks.append("\n".join(rows))
    return "\n\n".join(blocks) + "\n"


def html_report(text, appendix=""):
    chunks = []
    for line in text.splitlines():
        if line.startswith("## "):
            chunks.append("<h2>" + html.escape(line[3:]) + "</h2>")
        elif line.startswith("# "):
            chunks.append("<h1>" + html.escape(line[2:]) + "</h1>")
        elif line:
            chunks.append("<p>" + html.escape(line) + "</p>")
    return (
        '<!doctype html><html lang="zh"><meta charset="utf-8"><title>Gateway 兼容性报告</title><style>body{max-width:76ch;margin:3rem auto;padding:0 1rem;font:16px/1.6 system-ui;color:#213042}h2{border-top:1px solid #bbb;padding-top:1em}p,summary{overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f2f5f8;padding:.65rem}details{margin:.55rem 0 .55rem .6rem}summary{cursor:pointer}</style><main>'
        + "\n".join(chunks)
        + appendix
        + "</main></html>"
    )


def report_meta(data):
    meta = {
        k: data[k]
        for k in (
            "started",
            "finished",
            "targets",
            "baseline",
            "cancelled",
            "measurement",
        )
        if k in data
    }
    protocols = defaultdict(int)
    for row in data["runs"]:
        protocols[row["protocol"]] += int(not row.get("skipped"))
    findings = data.get("findings", [])
    return {
        **meta,
        "runs": len(data["runs"]),
        "executed": sum(protocols.values()),
        "protocol_counts": dict(protocols),
        "issues": sum(f["label"] != "INCONCLUSIVE" for f in findings),
        "inconclusive": sum(f["label"] == "INCONCLUSIVE" for f in findings),
    }


def write_report(path, data, profiles, views_only=False):
    path = Path(path)
    diag = diagnosis(data, profiles)
    if not views_only:
        atomic_text(path / "results.json", json_text(data))
        atomic_text(path / "meta.json", json_text(report_meta(data)))
    from gwprobe.analysis.evidence import evidence_table

    detail, brief = report_text(diag, True), report_text(diag, False)
    for name, content in (
        ("report.md", detail),
        ("report.html", html_report(detail, evidence_table(data))),
        ("customer.md", brief),
        ("summary.md", brief),
        ("customer.html", html_report(brief)),
    ):
        atomic_text(path / name, content)


def diff(before, after):
    def index(data):
        return {
            (f["target"], f["protocol"], f["probe_id"], f.get("code") or f["label"]): f
            for f in data.get("findings", [])
            if f["label"] != "INCONCLUSIVE"
        }

    a, b = index(before), index(after)
    return {
        "regressions": [b[k] for k in sorted(b.keys() - a.keys())],
        "fixes": [a[k] for k in sorted(a.keys() - b.keys())],
        "worsened": [
            b[k]
            for k in sorted(a.keys() & b.keys())
            if b[k]["severity"] < a[k]["severity"]
        ],
    }


def failed_gate(data, threshold):
    if not threshold:
        return False
    from gwprobe.catalog.presets import matches

    probes = {p["id"]: p for p in data.get("probes", [])}
    failures = [f for f in data.get("findings", []) if f["label"] != "INCONCLUSIVE"]
    runs = [r for r in data["runs"] if not r.get("skipped")]
    grouped = defaultdict(list)
    for r in runs:
        if r.get("turns"):
            grouped[r["target"], r["protocol"]].append(r["turns"][0]["ir"]["status"])
    failed = any(
        all(s in (0, 401, 403, 404, 429) or s >= 500 for s in statuses)
        for statuses in grouped.values()
    )
    if threshold.startswith("core:"):
        failures = [
            f
            for f in failures
            if f["probe_id"] in probes
            and matches("compatibility", probes[f["probe_id"]])
        ]
        threshold = threshold[5:]
    if threshold in ("S1", "S2", "S3", "S4"):
        return failed or any(f.get("severity", "S4") <= threshold for f in failures)
    if threshold in ("failed", "limited", "degraded"):
        limit = {"failed": "", "limited": "S2", "degraded": "S4"}[threshold]
        return failed or any(f.get("severity", "S4") <= limit for f in failures)
    raise ValueError(f"Unknown gate {threshold}")
