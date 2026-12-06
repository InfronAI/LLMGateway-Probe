"""Compare paired wire observations, retaining the distinction between counts and content."""

from gwprobe.analysis.identity import at
from gwprobe.protocols.responses import json_type


def field_type(body, path):
    for name in path.split("."):
        if not isinstance(body, dict) or name not in body:
            return "missing"
        body = body[name]
    return json_type(body)


def compare_responses(actual, direct, probe, turn, add, protocol):
    def difference(label, code, field, a, b):
        add(
            label,
            code,
            f"{field} differs from the direct response",
            "baseline_diff",
            turn,
            evidence={"field": field, "direct": b, "gateway": a},
        )

    if actual["status"] != direct["status"] and actual["ok"] == direct["ok"]:
        difference(
            "ENUM_REMAPPED", "BASE_STATUS", "status", actual["status"], direct["status"]
        )
    if not actual["ok"] and not direct["ok"]:
        for k in ("envelope", "type", "code"):
            a, b = at(actual, "error." + k), at(direct, "error." + k)
            if a != b:
                difference(
                    "ENUM_REMAPPED", "BASE_ERROR_" + k.upper(), "error." + k, a, b
                )
        return
    if not (actual["ok"] and direct["ok"]):
        return
    for field in probe.get("compare_fields", {}).get(protocol, []):
        a = field_type(actual.get("body"), field)
        b = field_type(direct.get("body"), field)
        if a != b:
            label = (
                "MISSING"
                if a == "missing"
                else "EXTRA"
                if b == "missing"
                else "TYPE_CHANGED"
            )
            difference(label, "BASE_FIELD_" + field, field, a, b)
    for k in ("finish", "reasoning_field"):
        if actual.get(k) != direct.get(k):
            difference(
                "ENUM_REMAPPED", "BASE_" + k.upper(), k, actual.get(k), direct.get(k)
            )
    for k in ("model", "modelVersion"):
        a, b = at(actual, "body." + k), at(direct, "body." + k)
        if b and a != b:
            difference("ENUM_REMAPPED", "BASE_MODEL", k, a, b)
    for k in ("citations", "server_tools", "tool_calls"):
        a = actual.get(k, 0)
        b = direct.get(k, 0)
        if isinstance(a, list):
            a = len(a)
        if isinstance(b, list):
            b = len(b)
        if bool(a) != bool(b):
            difference("MISSING" if b else "EXTRA", "BASE_" + k.upper(), k, a, b)
    if (
        direct["text"]
        and not actual["text"]
        and not actual["tool_calls"]
        and not actual.get("server_tools")
    ):
        difference(
            "MISSING", "BASE_TEXT_MISSING", "text length", 0, len(direct["text"])
        )
    am, bm = actual["metrics"], direct["metrics"]
    for k in ("reasoning", "cached"):
        if bm.get(k, 0) > 0 and am.get(k) == 0:
            difference("USAGE_ARITH", "BASE_" + k.upper() + "_ZERO", k, 0, bm[k])
    if (
        actual.get("stream")
        and direct.get("stream")
        and actual["text"] == direct["text"]
        and bool(actual["text"])
        and am.get("output", 0) > 0
        and bm.get("output", 0) > 0
        and am["output"] * 1.7 < bm["output"]
    ):
        difference(
            "USAGE_ARITH",
            "BASE_STREAM_OUTPUT_UNDERCOUNT",
            "output tokens",
            am["output"],
            bm["output"],
        )
    if bm.get("input", 0) > 0 and am.get("input", 0) > max(
        bm["input"] * 1.5, bm["input"] + 32
    ):
        difference(
            "USAGE_ARITH",
            "BASE_INPUT_INFLATED",
            "input tokens",
            am["input"],
            bm["input"],
        )
    for k, a, b in zip(
        range(len(actual["tool_calls"])), actual["tool_calls"], direct["tool_calls"]
    ):
        for field in ("arguments_valid", "arguments_type"):
            if a.get(field) != b.get(field):
                difference(
                    "TYPE_CHANGED",
                    "BASE_TOOL_" + field.upper(),
                    f"tool_calls[{k}].{field}",
                    a.get(field),
                    b.get(field),
                )
    stream, base_stream = actual.get("stream"), direct.get("stream")
    if bool(stream) != bool(base_stream):
        difference(
            "MISSING", "BASE_STREAM_MODE", "stream", bool(stream), bool(base_stream)
        )
    elif (
        stream
        and base_stream
        and bool(stream.get("usage_chunks")) != bool(base_stream.get("usage_chunks"))
    ):
        difference(
            "MISSING",
            "BASE_STREAM_USAGE",
            "usage chunks",
            stream.get("usage_chunks"),
            base_stream.get("usage_chunks"),
        )
