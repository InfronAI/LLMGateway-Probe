"""Compare client and controlled upstream evidence from the same run/turn."""

import json

from gwprobe.analysis.identity import at
from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES


def semantic(q, body):
    messages = body.get(
        {
            CHAT: "messages",
            ANTHROPIC: "messages",
            GEMINI: "contents",
            RESPONSES: "input",
        }[q],
        [],
    )
    if not isinstance(messages, list):
        messages = []
    system = {
        ANTHROPIC: "system",
        RESPONSES: "instructions",
        GEMINI: "systemInstruction",
    }.get(q)
    if system:
        text = body.get(system)
        if isinstance(text, dict):
            text = text.get("parts")
        if isinstance(text, list):
            text = "\n\n".join(b.get("text", "") for b in text if isinstance(b, dict))
    else:
        text = "\n\n".join(
            m.get("content", "")
            for m in messages
            if isinstance(m, dict)
            and m.get("role") == "system"
            and isinstance(m.get("content"), str)
        )
    tools = []
    for t in body.get("tools") or []:
        if not isinstance(t, dict):
            continue
        for d in t.get("functionDeclarations", [t.get("function", t)]):
            if "name" in d:
                tools.append(
                    {k: d.get(k) for k in ("name", "strict")}
                    | {
                        "schema": d.get(
                            "parameters",
                            d.get("input_schema", d.get("parametersJsonSchema")),
                        )
                    }
                )
    rf = next(
        (
            v
            for k in (
                "response_format.json_schema.schema",
                "text.format.schema",
                "output_config.format.schema",
                "generationConfig.responseJsonSchema",
                "generationConfig.responseSchema",
            )
            if (v := at(body, k)) is not None
        ),
        None,
    )
    cfg = body.get("generationConfig") or {}
    return {
        "system": text or "",
        "tools": tools,
        "response_format": rf,
        "max_tokens": next(
            (
                body[k]
                for k in ("max_tokens", "max_output_tokens", "max_completion_tokens")
                if k in body
            ),
            cfg.get("maxOutputTokens"),
        ),
        "stop": body.get("stop", body.get("stop_sequences", cfg.get("stopSequences"))),
        "temperature": body.get("temperature", cfg.get("temperature")),
    }


def compare_journal(probe, run, add):
    if "mock" not in run:
        return
    entries = run["mock"]
    if (
        not entries
        and probe.get("mock_script")
        and run["turns"]
        and run["turns"][0]["ir"]["ok"]
    ):
        add(
            "INCONCLUSIVE",
            "MOCK_NO_UPSTREAM_REQUEST",
            "No matching request at the controlled upstream",
            severity="S4",
        )
    for entry in entries:
        i = entry.get("turn", 0)
        if not 1 <= i <= len(run["turns"]) or not isinstance(entry.get("body"), dict):
            continue
        q = run["protocol"]
        turn = run["turns"][i - 1]
        sent = turn["exchange"]["request_body"]
        if entry.get("protocol") not in (CHAT, RESPONSES, ANTHROPIC, GEMINI):
            continue
        before, after = semantic(q, sent), semantic(entry["protocol"], entry["body"])
        for key in before:
            if before[key] != after[key]:
                add(
                    "REQUEST_REWRITE",
                    "MOCK_REQUEST_" + key.upper(),
                    f"Controlled upstream received different {key}",
                    "deterministic",
                    i,
                    evidence={"field": key, "upstream_protocol": entry["protocol"]},
                )
        if q == entry["protocol"]:
            for key in (
                "tool_choice",
                "parallel_tool_calls",
                "thinking",
                "reasoning",
                "reasoning_effort",
                "top_p",
                "stream",
                "stream_options",
            ):
                if sent.get(key) != entry["body"].get(key):
                    add(
                        "REQUEST_REWRITE",
                        "MOCK_REQUEST_PARAMETER",
                        f"Upstream changed {key}",
                        "deterministic",
                        i,
                        evidence={"field": key},
                    )
        ir = turn["ir"]
        if entry.get("status") != ir["status"]:
            add(
                "ENUM_REMAPPED",
                "MOCK_ERROR_STATUS_REMAPPED",
                f"Upstream {entry.get('status')}, client {ir['status']}",
                "deterministic",
                i,
            )
        emitted = entry.get("emitted")
        if (
            isinstance(emitted, list)
            and ir["ok"]
            and len(emitted) != len(ir["tool_calls"])
        ):
            add(
                "RESPONSE_REWRITE",
                "MOCK_RESPONSE_TOOL_COUNT_MISMATCH",
                "Tool call count changed in transit",
                "deterministic",
                i,
            )

        if q == entry["protocol"]:
            for k in sorted(set(sent) | set(entry["body"])):
                if k not in (
                    "stream",
                    "tool_choice",
                    "tools",
                    "temperature",
                    "response_format",
                    "responseSchema",
                    "stop",
                    "max_tokens",
                    "max_completion_tokens",
                    "max_output_tokens",
                    "top_p",
                    "thinking",
                    "reasoning_effort",
                    "reasoning",
                    "parallel_tool_calls",
                    "stream_options",
                ) and sent.get(k) != entry["body"].get(k):
                    add(
                        "REQUEST_REWRITE",
                        "MOCK_REQUEST_FIELD",
                        f"Upstream changed {k}",
                        "deterministic",
                        i,
                        evidence={"field": k},
                    )
        if ir["ok"] and isinstance(emitted, list):

            def arguments(val):
                if isinstance(val, str):
                    try:
                        return json.loads(val)
                    except ValueError:
                        pass
                return val

            for client, up in zip(ir["tool_calls"], emitted):
                if client.get("name") != up.get("name") or arguments(
                    client.get("arguments_raw")
                ) != arguments(up.get("args")):
                    add(
                        "RESPONSE_REWRITE",
                        "MOCK_RESPONSE_TOOL_CHANGED",
                        "Tool name or arguments changed in transit",
                        "deterministic",
                        i,
                    )
        sig = entry.get("signature_check")
        if sig in ("mismatch", "forged") and not (
            probe.get("agent", {}).get("mutate")
            or probe.get("followup", {}).get("mutate")
        ):
            add(
                "SIGNATURE_FORGED",
                "MOCK_SIGNATURE_CHANGED",
                "Upstream received a different reasoning signature",
                "deterministic",
                i,
            )
