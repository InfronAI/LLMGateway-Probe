"""Command-line entry point for the gateway compatibility detector."""

import argparse
import json
import os
import re
import sys
import threading
from collections import Counter
from pathlib import Path

import yaml

from gwprobe.analysis.identity import collect, identify
from gwprobe.analysis.reporting import (
    diagnosis,
    diff,
    failed_gate,
    report_text,
    write_report,
)
from gwprobe.catalog.loader import COSTS, Catalog
from gwprobe.catalog.presets import PRESETS, question_coverage, selfcheck_measurement
from gwprobe.engine.baselines import save_baseline
from gwprobe.engine.runner import now, suite
from gwprobe.reference.server import mock_server
from gwprobe.storage import (
    DATA,
    PROTOCOLS,
    atomic_text,
    load_env,
    read_results,
    targets,
)


def parser():
    p = argparse.ArgumentParser(prog="gwprobe", description="LLM 网关黑盒兼容性检测器")
    sub = p.add_subparsers(dest="command", required=True)
    for name, desc in {
        "list": "列出探针",
        "packs": "列出扩展包",
        "coverage": "检查能力覆盖",
        "lint": "校验探针引用",
        "run": "运行探针",
        "baseline": "保存直连基线",
        "selfcheck": "与本地 mock 对照",
        "mock": "启动本地参考服务",
        "diagnose": "按协议诊断历史结果",
        "attribute": "重新匹配来源档案",
        "render": "生成离线报告",
        "diff": "比较两次测量",
        "profile-from-run": "从实测记录建立档案",
        "spec-diff": "对照官方规范",
        "spec-gen": "生成规范探针",
        "ui": "启动本地 Web 控制台",
    }.items():
        cmd = sub.add_parser(name, help=desc, description=desc)
        cmd.add_argument("--probes", type=Path)
        cmd.add_argument("--profiles", type=Path)
        cmd.add_argument("--packs-dir")
        cmd.add_argument("--packs")
        cmd.add_argument("--no-packs")
        if name in ("list", "run", "baseline", "selfcheck", "ui"):
            cmd.add_argument("--only", help="Comma-separated probe ID prefixes")
            cmd.add_argument("--preset", choices=PRESETS)
            cmd.add_argument("--max-cost", choices=COSTS)
        if name in ("run", "baseline", "selfcheck", "diagnose", "ui"):
            cmd.add_argument("--protocol")
        if name in ("run", "baseline", "ui"):
            cmd.add_argument("--targets", type=Path, default=Path("targets.yaml"))
        if name in ("run", "baseline", "attribute", "diagnose", "profile-from-run"):
            cmd.add_argument(
                "--target", required=name in ("run", "baseline", "profile-from-run")
            )
        if name in ("run", "selfcheck", "baseline"):
            cmd.add_argument("--group-test", action="store_true")
            cmd.add_argument("--concurrency", type=int, default=4)
        if name == "run":
            source = cmd.add_mutually_exclusive_group()
            source.add_argument("--baseline")
            source.add_argument("--baseline-dir", type=Path)
        if name in ("run", "selfcheck", "baseline", "render", "spec-diff", "spec-gen"):
            cmd.add_argument("--out", type=Path, required=name == "baseline")
        if name in ("diff", "run", "selfcheck", "render"):
            cmd.add_argument("--fail-on")
        if name == "coverage":
            cmd.add_argument(
                "--by-question",
                action="store_true",
                help="按五个诊断问题统计各协议的探针数",
            )
        if name in ("coverage", "diagnose", "diff", "attribute"):
            cmd.add_argument("--json", action="store_true")
        if name in ("render", "diagnose"):
            cmd.add_argument("--reattribute", action="store_true")
        if name in ("diagnose", "attribute", "profile-from-run", "render"):
            cmd.add_argument("--from", dest="source", required=True, type=Path)
        if name == "diff":
            cmd.add_argument("before", type=Path)
            cmd.add_argument("after", type=Path)
        if name == "profile-from-run":
            cmd.add_argument("--id", required=True)
            cmd.add_argument("--family", required=True)
            cmd.add_argument("--model-family")
            cmd.add_argument(
                "--layer", choices=["upstream", "gateway"], default="upstream"
            )
            cmd.add_argument("--minus-from", type=Path)
            cmd.add_argument("--minus-target")
        if name in ("spec-gen", "spec-diff"):
            for flag in ("openai", "gemini", "openai-sdk", "anthropic-sdk"):
                cmd.add_argument("--" + flag, type=Path)
            if name == "spec-diff":
                cmd.add_argument("--check", action="store_true")
                cmd.add_argument("--update", action="store_true")
                cmd.add_argument("--tier", choices=("core", "all"), default="core")
        if name in ("mock", "ui"):
            cmd.add_argument("--host", default="127.0.0.1")
            cmd.add_argument(
                "--port",
                type=int,
                default={"ui": 7788, "mock": 8787}[name],
            )
        if name == "mock":
            cmd.add_argument("--verbose", action="store_true")
            cmd.add_argument(
                "--lenient",
                action="store_true",
                help="Accept reference-server request validation violations",
            )
    return p


def split(s):
    return [v.strip() for v in s.split(",") if v.strip()] if s else []


def selected(c, a):
    maximum = a.max_cost or ("high" if PRESETS.get(a.preset, {}).get("high") else "low")
    return c.select(split(a.only), maximum, a.preset)


def selected_protocols(a):
    values = (
        split(a.protocol)
        or PRESETS.get(getattr(a, "preset", None), {}).get("protocols")
        or list(PROTOCOLS)
    )
    if set(values) - set(PROTOCOLS):
        raise ValueError("Unknown protocol: " + ",".join(set(values) - set(PROTOCOLS)))
    return list(dict.fromkeys(values))


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def learned(c, a, data):
    if not re.fullmatch(r"[\w.-]+", a.id, re.ASCII):
        raise ValueError("Invalid profile ID")
    names = split(a.target)
    for name in names:
        if name not in data["targets"]:
            raise ValueError("Unknown target " + name)
    observed = [
        data.get("features", {}).get(n)
        or collect(r for r in data["runs"] if r["target"] == n)
        for n in names
    ]

    def headers(fv):
        return {
            h
            for k, evs in fv.items()
            if k.endswith(".hdr.names")
            for e in evs
            for h in e["value"]
        }

    hdrs = set.intersection(*(headers(fv) for fv in observed))
    if a.minus_from:
        base = read_results(a.minus_from)
        n = a.minus_target or names[0]
        if n not in base["targets"]:
            raise ValueError("Unknown subtraction target " + n)
        hdrs -= headers(
            base.get("features", {}).get(n)
            or collect(r for r in base["runs"] if r["target"] == n)
        )
    rules = [
        {"signal": "*.hdr." + h, "op": "present", "weight": 3, "verified": True}
        for h in sorted(hdrs)
        if h.startswith(("x-", "anthropic-", "openai-", "apim-", "azureml-"))
    ]
    if not a.minus_from:
        for k in sorted(set.intersection(*(set(fv) for fv in observed))):
            if not (
                k.endswith((".id_head", ".tool_id_head", ".err.wrapper"))
                or k.startswith("limit.")
            ):
                continue
            vals = observed[0][k]
            if len(vals) == 1 and all(
                len(fv[k]) == 1 and fv[k][0]["value"] == vals[0]["value"]
                for fv in observed
            ):
                rules.append(
                    {
                        "signal": k,
                        "op": "eq",
                        "value": vals[0]["value"],
                        "weight": 2,
                        "verified": True,
                    }
                )
    profile = {
        "id": a.id,
        "title": a.id,
        "family": a.family,
        "layer": a.layer,
        "verified": True,
        "rules": rules,
    }
    if a.model_family:
        profile["model_family"] = a.model_family
    path = (a.profiles or DATA / "catalog/profiles") / "measured" / (a.id + ".yaml")
    atomic_text(path, yaml.safe_dump(profile, sort_keys=False, allow_unicode=True))
    print(path)


def execute(a):
    cmd = a.command
    c = Catalog(
        a.probes,
        a.profiles,
        (a.packs_dir or "").split(os.pathsep) if a.packs_dir else [],
        split(a.packs) if a.packs else None,
        split(a.no_packs),
    )
    if cmd == "mock":
        with mock_server(a.host, a.port, a.verbose, a.lenient, c.scripts) as url:
            print(url, flush=True)
            threading.Event().wait()
        return 0
    if cmd == "list":
        for p in selected(c, a):
            print(
                f"{p['id']:<34} {p['cost']:<5} {'+'.join(p['oracle']):<22} {','.join(p['protocols'])}\n    {p['title']}"
            )
    elif cmd == "packs":
        counts = Counter(p.get("pack") for p in c.probes.values())
        for k, m in c.packs.items():
            print(f"{k:<20} {counts[k]:>4}  {m.get('description', '')}")
    elif cmd == "coverage":
        rows = list(
            question_coverage(c.probes.values()) if a.by_question else c.coverage()
        )
        if a.json:
            emit(rows)
        elif a.by_question:
            for r in rows:
                print(
                    r["title"],
                    len(r["probes"]),
                    " · ".join(f"{q}={n}" for q, n in r["by_protocol"].items()),
                )
        else:
            for r in rows:
                print(r["state"], r["id"], len(r["probes"]))
    elif cmd == "lint":
        from gwprobe.catalog.validation import lint

        issues = lint(c)
        for level, where, message in issues:
            print(f"{level} {where}: {message}", file=sys.stderr)
        print(f"{len(c.probes)} probes, {len(c.packs)} packs, {len(issues)} issues")
        return int(any(i[0] == "error" for i in issues))
    elif cmd == "ui":
        from gwprobe.web import serve

        serve(c, a)
    elif cmd in ("spec-diff", "spec-gen"):
        from gwprobe.catalog.specifications import specs_command

        return specs_command(c, a)
    elif cmd in ("run", "baseline", "selfcheck"):
        protocols = selected_protocols(a)
        probes = selected(c, a)
        if cmd == "selfcheck":
            with mock_server(scripts=c.scripts) as url:
                cfg = {
                    k: {
                        "name": k,
                        "base_url": url,
                        "api_key": "mock",
                        "models": dict.fromkeys(PROTOCOLS, "mock-model"),
                        "protocols": PROTOCOLS,
                        "upstream_mock": {"journal_url": url},
                    }
                    for k in ("mock-baseline", "mock-direct")
                }
                data = suite(
                    c,
                    probes,
                    cfg,
                    ["mock-direct"],
                    protocols,
                    "mock-baseline",
                    concurrency=a.concurrency,
                    group_test=a.group_test,
                )
        else:
            cfg = targets(a.targets)
            data = suite(
                c,
                probes,
                cfg,
                split(a.target),
                protocols,
                getattr(a, "baseline", None),
                getattr(a, "baseline_dir", None),
                a.concurrency,
                a.group_test,
            )
        if cmd == "selfcheck":
            data["measurement"] = selfcheck_measurement(a.preset)
        if cmd == "baseline":
            save_baseline(a.out, data, a.target)
        else:
            path = a.out or Path("out") / now().replace(":", "-")
            write_report(path, data, c.profiles.values())
            skipped = sum(bool(run.get("skipped")) for run in data["runs"])
            print(
                f"{len(data['runs'])} runs ({skipped} skipped), {len(data['findings'])} findings: {path / 'report.html'}"
            )
            if cmd == "selfcheck" and skipped == len(data["runs"]):
                return 1
            return int(
                failed_gate(data, a.fail_on)
                or cmd == "selfcheck"
                and any(f["label"] != "INCONCLUSIVE" for f in data["findings"])
            )
    elif cmd == "diff":
        changes = diff(read_results(a.before), read_results(a.after))
        if a.json:
            emit(changes)
        else:
            for category, rows in changes.items():
                print(f"{category}: {len(rows)}")
                for f in rows:
                    print(
                        f"  {f['target']}/{f['protocol']} {f['probe_id']} {f['label']}"
                    )
        if a.fail_on == "regression":
            return int(bool(changes["regressions"] or changes["worsened"]))
        if a.fail_on:
            return int(failed_gate(read_results(a.after), a.fail_on))
    else:
        data = read_results(a.source)
        names = split(getattr(a, "target", None)) or data["targets"]
        if set(names) - set(data["targets"]):
            raise ValueError("Unknown target in saved report")
        if cmd == "profile-from-run":
            learned(c, a, data)
        elif cmd == "diagnose":
            d = diagnosis(
                data,
                c.profiles.values(),
                names,
                selected_protocols(a),
                a.reattribute,
                c.operators,
            )
            if a.json:
                emit(d)
            else:
                print(report_text(d, True))
        elif cmd == "attribute":
            all_results = {}
            for n in names:
                fv = collect(r for r in data["runs"] if r["target"] == n)
                fv = {**data.get("features", {}).get(n, {}), **fv}
                result = {
                    l: identify(c.profiles.values(), fv, l, c.operators)
                    for l in ("upstream", "gateway")
                }
                if a.json:
                    all_results[n] = result
                else:
                    for l, v in result.items():
                        print(
                            n,
                            l,
                            (v.get("best") or {}).get("id", "unknown"),
                            v["confidence"],
                        )
            if a.json:
                emit(all_results)
        elif cmd == "render":
            path = a.out or (a.source if a.source.is_dir() else a.source.parent)
            if a.reattribute:
                data["route_identities"] = diagnosis(
                    data, c.profiles.values(), reattribute=True, operators=c.operators
                )["routes"]
            write_report(path, data, c.profiles.values(), views_only=not a.out)
            print(path / "report.html")
            return int(failed_gate(data, a.fail_on))
    return 0


def main(argv=None):
    p = parser()
    a = p.parse_args(argv)
    try:
        load_env(Path(".env"))
        return execute(a)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, yaml.YAMLError) as exc:
        print(f"gwprobe: {exc}", file=sys.stderr)
        return 2
