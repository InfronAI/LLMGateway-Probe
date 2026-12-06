"""Evidence collection and independent upstream and gateway profile scoring."""

import operator
import re
from collections import defaultdict

from gwprobe.protocols.responses import json_type
from gwprobe.storage import json_text


def at(value, path):
    for key in path.split(".") if path else []:
        if isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        elif isinstance(value, dict):
            value = value.get(key)
        else:
            return None
    return value


def normalized(text):
    text = re.sub(
        r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", "<uuid>", text, flags=re.I
    )
    text = re.sub(r"\b[0-9a-f]{16,}\b", "<hex>", text, flags=re.I)
    return " ".join(text.split())[:400]


def head(value):
    if re.fullmatch(r"[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}", value, re.I):
        return "<uuid>"
    if re.fullmatch(r"[\da-f]{16,}", value, re.I):
        return f"<hex:{len(value)}>"
    hit = re.match(r"[a-zA-Z]+[_-](?:[a-z]+[_-])?(?:0\d)?", value)
    return hit[0] if hit else value[:4]


def signals(probe, run):
    q, key = run["protocol"], probe["id"]
    data = {}
    turns = run.get("turns", [])
    if turns:
        ir, ex = turns[-1]["ir"], turns[-1]["exchange"]
        headers = ex.get("headers", {})
        if headers:
            data[q + ".hdr.names"] = sorted(headers)
        for name, value in headers.items():
            if name in (
                "set-cookie",
                "cookie",
                "authorization",
                "x-api-key",
                "x-goog-api-key",
                "api-key",
            ):
                continue
            data[q + ".hdr." + name] = (
                "<present>"
                if "ratelimit" in name
                else value.split(";")[0]
                if name == "content-type"
                else value[:16]
            )
        body = ir.get("body")
        if ir["ok"] and isinstance(body, dict) and not probe.get("http"):
            data[q + ".resp.keys"] = sorted(body)
            for prefix, v in (
                ("resp.id", body.get("id") or body.get("responseId")),
                (
                    "resp.tool_id",
                    next((c["id"] for c in ir["tool_calls"] if c.get("id")), None),
                ),
            ):
                if isinstance(v, str) and v:
                    data[q + "." + prefix + "_head"] = head(v)
                    data[q + "." + prefix + "_len"] = len(v)
            for name, v in (
                ("resp.model", body.get("model") or body.get("modelVersion")),
                ("resp.finish_raw", ir.get("finish_raw")),
                ("resp.reasoning_field", ir.get("reasoning_field")),
                ("stream.grammar", at(ir, "stream.grammar")),
            ):
                if v:
                    data[q + "." + name] = v
            if isinstance(ir.get("usage"), dict):
                data[q + ".resp.usage_keys"] = sorted(ir["usage"])
        elif not ir["ok"]:
            err = ir.get("error", {})
            for name in ("type", "envelope", "code"):
                if err.get(name) is not None:
                    data[q + ".err." + name] = str(err[name])
            if re.match(
                r"^litellm\.(?:exceptions\.)?[A-Za-z]+Error\b",
                str(err.get("message", "")),
                re.I,
            ):
                data[q + ".err.wrapper"] = "litellm"
            if err.get("message"):
                data[q + ".err.message." + key] = normalized(err["message"])
            data[q + ".err.status." + key] = ex["status"]
        for s in probe.get("signals", []):
            pos = s.get("turn", len(turns)) - 1
            if not 0 <= pos < len(turns):
                continue
            ir, ex = turns[pos]["ir"], turns[pos]["exchange"]
            path = s.get("path", "")
            source = {
                "body": at(ir.get("body"), path),
                "header": ex["headers"].get(path.lower()),
                "status": ex["status"],
                "metric": ir.get("metrics", {}).get(path),
                "error": at(ir, "error.message"),
                "text": ir.get("text"),
                "stream": at(ir, "stream.grammar"),
            }.get(s["from"])
            mode = s.get("as", "normalized" if s["from"] == "error" else "raw")
            if mode == "present":
                value = source is not None
            elif source is None:
                continue
            elif mode == "type":
                value = json_type(source)
            elif mode in ("len", "keys") and isinstance(source, (str, list, dict)):
                value = len(source) if mode == "len" else sorted(source)
            elif mode == "head" and isinstance(source, str):
                value = head(source)
            elif mode.startswith("prefix:") and isinstance(source, str):
                value = source[: int(mode[7:])]
            elif mode == "normalized" and isinstance(source, str):
                value = normalized(source)
            else:
                value = source
            data[s["id"]] = value
    if limit := run.get("limit"):
        base = "limit." + probe["limit"].get("signal", key)
        data[base + ".bounded"] = limit["bounded"]
        if (
            "value" in limit
            and not limit.get("ignored")
            and limit["bounded"] != "inconclusive"
        ):
            name = base if limit["bounded"] == "exact" else base + ".accepted_at_least"
            data[name] = data[q + "." + name] = limit["value"]
        if limit.get("reject_message"):
            data[base + ".reject_message"] = normalized(limit["reject_message"])
    return [
        {"id": k, "value": v, "probe_id": key, "protocol": q} for k, v in data.items()
    ]


def collect(runs):
    features = {}

    def add(key, value, probes):
        by_value = features.setdefault(key, {})
        row = by_value.setdefault(json_text(value), {"value": value, "probes": []})
        row["probes"].extend(p for p in probes if p not in row["probes"])

    for run in runs:
        limit = run.get("limit") or {}
        observations = run.get("signals") or []
        unbounded = set()
        if limit.get("ignored") or limit and limit["bounded"] != "exact":
            unbounded = {
                s["id"][:-8]
                for s in observations
                if s["id"].startswith("limit.") and s["id"].endswith(".bounded")
            }
        for s in observations:
            key, val, ids = s["id"], s["value"], [s.get("probe_id", run["probe_id"])]
            if key in unbounded or key.removeprefix(run["protocol"] + ".") in unbounded:
                continue
            add(key, val, ids)
            if re.fullmatch(r"anchor\.tok\.\w+", key):
                add(
                    "anchor.tok." + run["protocol"] + "." + key.split(".")[-1], val, ids
                )
            if ".err.message." in key and isinstance(val, str):
                hit = re.match(
                    r"^(litellm)\.\w+Error\b|^([\w.-]+Exception)\s*[-:]", val
                )
                if hit:
                    add(
                        key.split(".err.message.")[0] + ".err.wrapper",
                        hit[1] or hit[2],
                        ids,
                    )
    for key, vals in list(features.items()):
        match = re.fullmatch(r"anchor\.tok\.(\w+)\.(\w+)", key)
        if match and match[2] != "base" and len(vals) == 1:
            base = features.get("anchor.tok." + match[1] + ".base", {})
            if len(base) == 1:
                a, b = next(iter(vals.values())), next(iter(base.values()))
                if isinstance(a["value"], (int, float)) and isinstance(
                    b["value"], (int, float)
                ):
                    add(
                        "anchor.tok_delta." + match[1] + "." + match[2],
                        a["value"] - b["value"],
                        b["probes"] + a["probes"],
                    )
    return {k: list(vals.values()) for k, vals in features.items()}


OPS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "in": lambda o, e: o in e,
    "contains": operator.contains,
    "regex": lambda o, e: isinstance(o, str) and bool(re.search(e, o)),
    "gt": operator.gt,
    "ge": operator.ge,
    "lt": operator.lt,
    "le": operator.le,
    "between": lambda o, e: e[0] <= o <= e[1],
}


def evaluate_rule(rule, features, operators=None):
    ops = OPS if not operators else {**OPS, **operators}
    key, op = rule["signal"], rule["op"]

    def lookup(name):
        if name.startswith("*."):
            return [v for k, vs in features.items() if k.endswith(name[1:]) for v in vs]
        return features.get(name, [])

    observations = lookup(key)
    if op in ("present", "absent"):
        hdr = key.rpartition(".hdr.")
        names = lookup(hdr[0] + ".hdr.names") if hdr[1] else []
        matches = [row for row in names if hdr[2].lower() in row["value"]]
        seen = bool(observations or matches)
        verdict = (seen if op == "present" else not seen) if seen or names else None
        observations = observations or matches or names
    elif observations and op in ops:
        tested = []
        for obs in observations:
            v, e = obs["value"], rule.get("value")
            if (
                op == "contains"
                and (".err.message." in key or key.endswith(".reject_message"))
                and isinstance(v, str)
                and isinstance(e, str)
            ):
                v, e = normalized(v), normalized(e)
            try:
                tested.append(bool(ops[op](v, e)))
            except (TypeError, ValueError):
                tested.append(False)
        verdict = (all if rule.get("mode") == "all" else any)(tested)
    else:
        verdict = None
    hit = {
        **rule,
        "observed": [o["value"] for o in observations][:3],
        "probes": list(dict.fromkeys(p for o in observations for p in o["probes"]))[:8],
    }
    return verdict, hit


def identify(profiles, features, layer, operators=None):
    ranked = []
    for profile in profiles:
        if profile.get("layer", "upstream") != layer:
            continue
        score = {
            k: profile[k]
            for k in ("id", "family", "title", "model_family", "verified")
            if k in profile
        }
        weights = defaultdict(float)
        matched = []
        for rule in profile["rules"]:
            verdict, hit = evaluate_rule(rule, features, operators)
            weights[verdict] += rule.get("weight", 1) * (
                2 if rule.get("decisive") else 1
            )
            if verdict:
                matched.append(hit)
            elif verdict is False and rule.get("decisive"):
                score["excluded"] = rule["signal"]
        good, bad = weights[True], weights[False]
        tested, total = good + bad, sum(weights.values())
        score.update(
            score=good - 1.5 * bad,
            support=good / tested if tested else 0,
            coverage=tested / total if total else 0,
            matched=matched,
            w_matched=good,
        )
        ranked.append(score)
    ranked.sort(key=lambda r: ("excluded" in r, -r["score"]))
    live = [r for r in ranked if "excluded" not in r and r["w_matched"]]
    passed = [
        r
        for r in live
        if r["coverage"] >= 0.25
        and r["support"] >= 0.6
        and r["w_matched"] >= 4
        and any(hit["op"] != "absent" for hit in r["matched"])
    ]
    result = {
        "confidence": "none",
        "ranked": [
            {
                k: v
                for k, v in r.items()
                if k in ("id", "family", "score", "support", "coverage", "excluded")
            }
            for r in ranked
        ],
        "notes": [],
        "claim_issues": [],
        "by_model_family": [],
    }
    if len(passed) > 1 and passed[0]["score"] == passed[1]["score"]:
        result["notes"].append("多个来源获得相同分数，无法区分。")
        return result
    if passed:
        best = passed[0]
        second = next((r for r in live if r is not best), {})
        margin = best["score"] - second.get("score", 0)
        result["best"] = best
        result["confidence"] = (
            "high"
            if best["support"] >= 0.9 and best["w_matched"] >= 10 and margin >= 5
            else "medium"
            if best["support"] >= 0.75 and best["w_matched"] >= 5 and margin >= 2
            else "low"
        )
        if not any(r.get("verified") for r in best["matched"]):
            result["notes"].append("命中的规则来自文档，尚待实测。")
        for r in passed:
            family = r.get("model_family")
            if family and all(
                f["model_family"] != family for f in result["by_model_family"]
            ):
                result["by_model_family"].append(
                    {
                        "model_family": family,
                        "best_profile": r["id"],
                        "score": r["score"],
                        "support": r["support"],
                    }
                )
    elif live:
        closest = max(live, key=lambda r: r["support"] * r["w_matched"])
        result["closest"] = {k: closest[k] for k in ("id", "support", "coverage")}
    return result
