"""Evaluate declared contracts and distinguish observations from baseline differences."""

import json
import re

from jsonschema import Draft202012Validator, SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from gwprobe.analysis.comparison import compare_responses
from gwprobe.analysis.identity import at
from gwprobe.analysis.journal import compare_journal
from gwprobe.engine.baselines import compare_limits
from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES


def schema_matches(text, schema=None):
    try:
        value = json.loads(text)
        return schema is None or Draft202012Validator(
            schema, registry=Registry()
        ).is_valid(value)
    except (ValueError, TypeError, SchemaError, Unresolvable, RecursionError):
        return False


def paths(value, path):
    level = [value]
    for key in path.split("."):
        level = [
            v
            for item in level
            for v in (
                item
                if key == "*" and isinstance(item, list)
                else [item[key]]
                if isinstance(item, dict) and key in item
                else [item[int(key)]]
                if isinstance(item, list) and key.isdigit() and int(key) < len(item)
                else []
            )
        ]
    return level


def contract(expect, ir, run, probe, turn):
    calls, text, metrics = ir["tool_calls"], ir["text"], ir["metrics"]
    issues = []

    def check(key, condition):
        if key in expect and not condition:
            issues.append((key, expect[key]))

    check("ok", expect.get("ok") == ir["ok"])
    check("status", ir["status"] in expect.get("status", []))
    check("finish", ir.get("finish") in expect.get("finish", []))
    check(
        "reasoning_present",
        bool(ir["reasoning_present"]) == expect.get("reasoning_present"),
    )
    check("tool_calls_min", len(calls) >= expect.get("tool_calls_min", 0))
    check("tool_calls_max", len(calls) <= expect.get("tool_calls_max", len(calls)))
    check(
        "allowed_tool_names",
        all(c.get("name") in expect.get("allowed_tool_names", []) for c in calls),
    )
    check(
        "called_tools",
        set(expect.get("called_tools", [])).issubset(run.get("called_tools", [])),
    )
    check("turns_min", len(run["turns"]) >= expect.get("turns_min", 1))
    check("agent_done", bool(expect.get("agent_done")) != bool(run.get("incomplete")))
    stream = ir.get("stream") or {}
    check("stream_valid", bool(stream) and not stream.get("violations"))
    check(
        "stream_error", bool(stream and ir.get("error")) == expect.get("stream_error")
    )
    check("server_tool", bool(ir["server_tools"]) == expect.get("server_tool"))
    if expect.get("schema_key_order"):
        schema = at(probe, "request.response_format.schema") or {}
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            obj = None
        keys = schema.get("propertyOrdering", list(schema.get("properties", {})))
        check(
            "schema_key_order",
            isinstance(obj, dict)
            and [k for k in obj if k in keys] == [k for k in keys if k in obj],
        )
    check("web_citations", bool(ir["citations"]) == expect.get("web_citations"))
    check("usage_chunk", bool(stream.get("usage_chunks")) == expect.get("usage_chunk"))
    check("json_text", schema_matches(text))
    if expect.get("schema_valid"):
        check(
            "schema_valid",
            schema_matches(text, at(probe, "request.response_format.schema")),
        )
    check(
        "text_matches",
        all(re.search(s, text, re.I) for s in expect.get("text_matches", [])),
    )
    check(
        "text_not_matches",
        all(not re.search(s, text, re.I) for s in expect.get("text_not_matches", [])),
    )
    check("text_max_chars", len(text) <= expect.get("text_max_chars", len(text)))
    check("citations_min", ir.get("citations", 0) >= expect.get("citations_min", 0))
    check("candidates", len(ir.get("candidates", [])) == expect.get("candidates"))
    check("cached_min", metrics.get("cached", -1) >= expect.get("cached_min", 0))
    check(
        "input_tokens_max",
        metrics.get("input", float("inf")) <= expect.get("input_tokens_max", 0),
    )
    if "input_tokens_range" in expect:
        low, high = expect["input_tokens_range"]
        check("input_tokens_range", low <= metrics.get("input", -1) <= high)
    check("body_has", all(paths(ir.get("body"), p) for p in expect.get("body_has", [])))
    check(
        "body_matches",
        all(
            any(re.search(pattern, str(val), re.I) for val in paths(ir.get("body"), p))
            for p, pattern in expect.get("body_matches", {}).items()
        ),
    )
    check(
        "headers_equal",
        all(
            turn["exchange"]["headers"].get(k.lower()) == v
            for k, v in expect.get("headers_equal", {}).items()
        ),
    )
    return issues


def findings(probe, run, base=None):
    result = []

    def add(
        label, code, message, tier="contract", turn=None, severity="S2", evidence=None
    ):
        result.append(
            {
                "probe_id": probe["id"],
                "target": run["target"],
                "protocol": run["protocol"],
                "label": label,
                "code": code,
                "message": message,
                "evidence_tier": tier,
                "severity": severity,
                **({"turn": turn} if turn else {}),
                **({"evidence": evidence} if evidence is not None else {}),
            }
        )

    if run.get("skipped"):
        return result
    if run.get("journal_error"):
        add("INCONCLUSIVE", "JOURNAL_UNAVAILABLE", run["journal_error"], severity="S4")
    if "limit" in run:
        comparison = compare_limits(run["limit"], (base or {}).get("limit"))
        if comparison["relation"] in ("stricter", "looser"):
            add(
                "LIMIT_DIFF",
                "LIMIT_DIFF",
                comparison["relation"],
                "baseline_diff",
                evidence=comparison,
            )
        if run["limit"]["bounded"] == "inconclusive":
            add(
                "INCONCLUSIVE",
                "LIMIT_UNVERIFIED",
                "Boundary could not be established",
                severity="S4",
            )
        return result
    compare_journal(probe, run, add)
    q, turns = run["protocol"], run["turns"]
    for i, turn in enumerate(turns, 1):
        ir = turn["ir"]
        if (
            ir["status"] == 0
            or (ir["status"] == 429 or ir["status"] >= 500)
            and ir["status"] not in probe.get("expect", {}).get("status", [])
        ):
            add(
                "INCONCLUSIVE",
                "ACCESS_FAILED",
                f"HTTP {ir['status']}",
                "transport",
                i,
                "S4",
            )
            continue
        expect = dict(probe.get("expect_each", {}))
        if i == len(turns):
            expect.update(probe.get("expect", {}))
            expect.update(probe.get("expect_by_protocol", {}).get(q, {}))
        if i == 1:
            expect.update(probe.get("expect_first", {}))
        for field, wanted in contract(expect, ir, run, probe, turn):
            add(
                "SEMANTIC_DEGRADED",
                "EXPECT_" + field.upper(),
                f"Expectation {field} failed",
                turn=i,
                evidence={"expected": wanted},
            )
        if ir["ok"] and ir.get("usage"):
            metrics = ir["metrics"]
            usage = ir["usage"]
            numeric = [
                v
                for v in [*usage.values(), *metrics.values()]
                if type(v) in (int, float)
            ]
            if any(v < 0 for v in numeric) or (
                "input" in metrics and metrics.get("cached", 0) > metrics["input"]
            ):
                add(
                    "USAGE_ARITH",
                    "USAGE_OUT_OF_RANGE",
                    "Negative token count or cached count exceeds input",
                    turn=i,
                )
            total = usage.get("total_tokens")
            if (
                isinstance(total, int)
                and "input" in metrics
                and "output" in metrics
                and total != metrics["input"] + metrics["output"]
            ):
                add(
                    "USAGE_ARITH",
                    "USAGE_TOTAL",
                    "Total tokens differs from input plus output",
                    turn=i,
                )
        if at(ir, "error.envelope") == "invalid":
            add("TYPE_CHANGED", "MALFORMED_RESPONSE", ir["error"]["message"], turn=i)
        if (
            ir["ok"]
            and not probe.get("http")
            and not turn["exchange"]["url"].split("?")[0].endswith("/count_tokens")
        ):
            envelope = {
                CHAT: "choices",
                RESPONSES: "output",
                ANTHROPIC: "content",
                GEMINI: "candidates",
            }[q]
            if not isinstance(ir["body"].get(envelope), list) and not (
                q == GEMINI and "promptFeedback" in ir["body"]
            ):
                add(
                    "FIELD_DROPPED",
                    "MISSING_ENVELOPE",
                    f"Missing {envelope} array",
                    turn=i,
                )
            for call in ir["tool_calls"]:
                if call.get("arguments_type") != (
                    "string" if q in (CHAT, RESPONSES) else "object"
                ):
                    add(
                        "TYPE_CHANGED",
                        "TOOL_ARGUMENT_TYPE",
                        f"Tool arguments are {call.get('arguments_type')}",
                        turn=i,
                    )
        if stream := ir.get("stream"):
            for msg in dict.fromkeys(stream["violations"]):
                add("STREAM_GRAMMAR", "STREAM_GRAMMAR", msg, turn=i)
        if base and i <= len(base.get("turns", [])):
            ref = base["turns"][i - 1]["ir"]
            if ref["status"] == 0 or ref["status"] == 429 or ref["status"] >= 500:
                continue
            compare_responses(ir, ref, probe, i, add, q)
            if ref["ok"] != ir["ok"]:
                add(
                    "REJECT_FLIP" if ref["ok"] else "ACCEPT_FLIP",
                    "BASE_ACCEPTANCE_CHANGED",
                    f"Direct HTTP {ref['status']}, gateway HTTP {ir['status']}",
                    "baseline_diff",
                    i,
                )
            elif not ir["ok"] and at(ir, "error.envelope") != at(ref, "error.envelope"):
                add(
                    "ENVELOPE_CHANGED",
                    "BASE_ERROR_ENVELOPE",
                    "Error envelope differs from direct",
                    "baseline_diff",
                    i,
                )
            elif ir["ok"]:
                for field in ("usage", "reasoning_field"):
                    if ref.get(field) and not ir.get(field):
                        add(
                            "FIELD_DROPPED",
                            "BASE_FIELD_DROPPED",
                            f"Response field {field} missing compared with direct",
                            "baseline_diff",
                            i,
                        )
                configured = probe.get("compare_fields", {}).get(q, [])
                for field in set(ref.get("usage") or {}) - set(ir.get("usage") or {}):
                    if (
                        "usageMetadata." if q == GEMINI else "usage."
                    ) + field in configured:
                        continue
                    add(
                        "FIELD_DROPPED",
                        "BASE_USAGE_FIELD",
                        f"Missing usage.{field}",
                        "baseline_diff",
                        i,
                    )
    if (
        base
        and base.get("outcome")
        and run.get("outcome")
        and base["outcome"] != run["outcome"]
    ):
        add(
            "ENUM_REMAPPED",
            "BASE_OUTCOME",
            "Classification differs from direct",
            "baseline_diff",
            evidence={"direct": base["outcome"], "gateway": run["outcome"]},
        )
    if probe.get("expect", {}).get("cache_stable"):
        repeats = (
            [
                turns[-1]["ir"],
                *(
                    sample["ir"][-1]
                    for sample in run.get("samples", [])
                    if sample.get("ir")
                ),
            ]
            if turns
            else []
        )
        counts = [
            view["metrics"]["input"]
            for view in repeats
            if view["ok"] and "input" in view["metrics"]
        ]
        if len(counts) >= 3 and max(counts) - min(counts) > max(counts) * 0.1:
            add(
                "USAGE_ARITH",
                "CACHE_INPUT_DRIFT",
                "Identical repeated requests report inconsistent input counts",
                "behavioral",
                evidence={"counts": counts},
            )
    if run.get("twin") and turns:
        twin = run["twin"]["ir"]
        for violation in (twin.get("stream") or {}).get("violations", []):
            add("STREAM_GRAMMAR", "TWIN_STREAM_GRAMMAR", violation)
        if twin.get("ok") and turns[0]["ir"]["ok"]:
            for key in ("tool_calls", "text", "reasoning_present"):
                if bool(twin.get(key)) != bool(turns[0]["ir"].get(key)):
                    add(
                        "SEMANTIC_DEGRADED",
                        "TWIN_" + key.upper(),
                        f"Presence of {key} differs between streaming and non-streaming requests",
                        "behavioral",
                    )
    return [f for f in result if f["label"] not in probe.get("tolerate", [])]
