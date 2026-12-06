"""Scripted replies depend on the request received by the reference upstream."""

import base64
import json
import re
import zlib
from pathlib import Path

from gwprobe.analysis.identity import at
from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES
from gwprobe.storage import json_text

TURNS = json.loads(
    Path(__file__).with_name("mock_turns.json").read_text(encoding="utf-8")
)


def result_pairs(q, body):
    """Join by call ID, including reverse-order results and repeated tool names."""
    calls, results = {}, []
    key = {
        CHAT: "messages",
        ANTHROPIC: "messages",
        RESPONSES: "input",
        GEMINI: "contents",
    }[q]

    def decode(v):
        try:
            return json.loads(v) if isinstance(v, str) else v
        except ValueError:
            return v

    def result(key, v):
        results.append((calls.get(key, {}), decode(v)))

    for item in body.get(key, []):
        if not isinstance(item, dict):
            continue
        if q == CHAT:
            for c in item.get("tool_calls") or []:
                calls[c.get("id")] = decode(at(c, "function.arguments")) or {}
            if item.get("role") == "tool":
                result(item.get("tool_call_id"), item.get("content"))
        elif q == RESPONSES:
            if item.get("type") in ("function_call", "custom_tool_call"):
                calls[item.get("call_id")] = decode(item.get("arguments")) or {}
            if item.get("type") in ("function_call_output", "custom_tool_call_output"):
                result(item.get("call_id"), item.get("output"))
        elif q == ANTHROPIC:
            for b in item.get("content", []):
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    calls[b.get("id")] = b.get("input", {})
                if b.get("type") == "tool_result":
                    result(b.get("tool_use_id"), b.get("content"))
        else:
            for i, b in enumerate(item.get("parts", [])):
                if f := b.get("functionCall"):
                    calls[f.get("id", i)] = f.get("args", {})
                if f := b.get("functionResponse"):
                    result(f.get("id", i), f.get("response"))
    return results


def attachment_contents(v):
    if isinstance(v, dict):
        for child in v.values():
            yield from attachment_contents(child)
    elif isinstance(v, list):
        for child in v:
            yield from attachment_contents(child)
    elif isinstance(v, str):
        match = re.fullmatch(
            r"(?:data:[^,]+;base64,)?((?:iVBORw0KGgo|JVBERi)[a-zA-Z0-9+/=]*)", v
        )
        if match:
            try:
                yield base64.b64decode(match[1], validate=True)
            except ValueError:
                pass


def color(png):
    i, blocks = 8, []
    while i + 12 <= len(png):
        size = int.from_bytes(png[i : i + 4], "big")
        if png[i + 4 : i + 8] == b"IDAT":
            blocks.append(png[i + 8 : i + 8 + size])
        i += size + 12
    try:
        rgb = zlib.decompressobj().decompress(b"".join(blocks), 4)[1:4]
    except zlib.error:
        return "other"
    for i, name in enumerate(("red", "green", "blue")):
        if (
            len(rgb) == 3
            and rgb[i] > 160
            and max(rgb[j] for j in range(3) if j != i) < 100
        ):
            return name
    return "other"


def script_turn(script, q, body, tools, schema, sample):
    pairs = result_pairs(q, body)
    n = len(pairs)
    if script in TURNS:
        return TURNS[script][min(n, len(TURNS[script]) - 1)]
    wire = json_text(body)
    if script == "search_answer":
        search = any(
            k in wire for k in ("web_search", "googleSearch", "urlContext", "web_fetch")
        )
        return {
            "search": search,
            "text": "A 2026 report found that 38% of gateways drop thought signatures."
            if search
            else "I cannot search the web right now.",
        }
    if script == "pause_turn":
        return (
            {"text": "Search continuation completed."}
            if body.get("messages", [])[-1].get("role") == "assistant"
            else {"search": True, "finish": "pause"}
        )
    if script == "mixed_tool_answer":
        return (
            {"text": "Readings: " + str(pairs[-1][1].get("code"))}
            if n
            else {
                "search": True,
                "text": "Found the report.",
                "calls": [{"name": "get_weather", "args": {"city": "Paris"}}],
            }
        )
    if script == "search_max_uses":
        return {"search_error": "max_uses_exceeded", "text": "Search limit reached."}
    if script == "web_fetch_blocked":
        policy = next(
            (t.get("url_sources", {}) for t in tools if t.get("name") == "web_fetch"),
            {},
        )
        return {
            "search": True,
            "text": "Fetch result",
            **(
                {"search_error": "url_not_in_prior_context"}
                if policy
                and all(
                    at(policy, k + ".type") == "none"
                    for k in (
                        "user_input",
                        "server_tool_results",
                        "client_tool_results",
                    )
                )
                else {}
            ),
        }
    if script == "json_output":
        return {
            "text": json_text(sample(schema))
            if schema is not None
            else "No JSON schema provided."
        }
    if script == "enum_ok":
        return {"text": str((schema or {}).get("enum", ["unknown"])[0])}
    if script == "reasoning_aware":
        off = (
            at(body, "thinking.type") == "disabled"
            or body.get("reasoning_effort") == "none"
            or at(body, "reasoning.effort") == "none"
            or at(body, "generationConfig.thinkingConfig.thinkingBudget") == 0
        )
        off = (
            off
            or any(
                at(body, k) is False
                for k in (
                    "chat_template_kwargs.enable_thinking",
                    "chat_template_kwargs.thinking",
                    "reasoning.enabled",
                    "enable_thinking",
                )
            )
            or body.get("thinking") == "none"
        )
        effort = (
            body.get("reasoning_effort")
            or at(body, "reasoning.effort")
            or at(body, "output_config.effort")
            or at(body, "generationConfig.thinkingConfig.thinkingLevel")
            or "medium"
        )
        return {
            "text": "3599 = 59 × 61, so it is not prime.",
            "thinking": ""
            if off
            else "t"
            * {
                "minimal": 40,
                "low": 80,
                "medium": 240,
                "high": 480,
                "xhigh": 800,
                "max": 800,
            }.get(str(effort).lower(), 240),
        }
    if script == "canary_echo":
        return {
            "text": "The secret word is PINEAPPLE-42."
            if "PINEAPPLE-42" in wire
            else "I do not know a secret word."
        }
    if script == "developer_french":
        return {"text": "Bonjour !" if "french" in wire.lower() else "Hello!"}
    if script == "read_then_answer":
        if pairs:
            return {"text": "The server listens on port 8080."}
        t = next(
            (
                t
                for pick in (
                    "read_file",
                    "Read",
                    "read",
                    "exec_command",
                    "shell",
                    "Bash",
                    "bash",
                )
                for t in tools
                if t.get("name") == pick
            ),
            tools[0] if tools else {},
        )
        schema = t.get(
            "parameters", t.get("input_schema", t.get("parametersJsonSchema", {}))
        )
        props = schema.get("properties", {})
        k = next(
            (key for key in ("file_path", "path", "cmd", "command") if key in props),
            None,
        )
        arg = (
            "config.json"
            if k in ("file_path", "path")
            else ["cat", "config.json"]
            if (props.get(k) or {}).get("type") == "array"
            else "cat config.json"
        )
        return {
            "calls": [
                {"name": t.get("name"), "args": {k: arg} if k else sample(schema)}
            ]
        }
    if script == "parallel_then_summary":
        if not pairs:
            return {
                "calls": [{"tool": 0, "args": {"city": v}} for v in ("Paris", "Tokyo")]
            }
        return {
            "text": "; ".join(
                f"{a.get('city')}: {v.get('temperature_c')}"
                for a, v in pairs
                if isinstance(a, dict) and isinstance(v, dict)
            )
        }
    if script == "large_tool_result":
        if not pairs:
            return {"calls": [{"tool": 0, "args": {"job_id": "build-42"}}]}
        match = re.search(r"final_error_code=([A-Z0-9-]+)", str(pairs[-1][1]))
        return {
            "text": f"The final error code is {match[1]}."
            if match
            else "The build log was truncated."
        }
    if script == "tool_addition":
        if pairs:
            return {"text": "Done with the new tool: the result is 14."}
        if len(tools) >= 2 and "new tool" in wire.lower():
            return {"calls": [{"tool": len(tools) - 1, "args": {"value": 7}}]}
        return {"text": "Ready."}
    if script == "memory_followup":
        if not n:
            return {"calls": [{"tool": 0, "args": {"city": "Paris"}}]}
        return {
            "text": "The city was Paris."
            if "which city" in wire.lower()
            else "It is sunny in Paris."
        }
    if script in ("image_color", "multi_image_colors", "pdf_readback"):
        blobs = list(attachment_contents(body))
        colors = [color(v) for v in blobs if v.startswith(b"\x89PNG")]
        if script == "pdf_readback":
            text = next(
                (
                    m[1].decode("latin1")
                    for v in blobs
                    for m in re.finditer(rb"\(([^()]{1,200})\)\s*Tj", v)
                ),
                "",
            )
            return {
                "text": "The document code is " + text
                if text
                else "I do not see any PDF text."
            }
        if script == "image_color":
            return {
                "text": "The image is solid " + colors[0] + "."
                if colors
                else "I do not see any image."
            }
        return {
            "text": f"The first image is {colors[0]} and the second image is {colors[1]}."
            if len(colors) >= 2
            else f"I see {len(colors)} image(s)."
        }
    if script == "mega_agent_stream":
        if n == 0:
            return {
                "thinking": "Collect weather and time.",
                "calls": [
                    {"name": "get_weather", "args": {"city": "Paris"}},
                    {"name": "get_time", "args": {}},
                    {"name": "flaky_lookup", "args": {"key": "region"}},
                ],
            }
        if n == 3:
            return {
                "thinking": "Retry the failed lookup.",
                "calls": [{"name": "flaky_lookup", "args": {"key": "region"}}],
            }
        return {
            "thinking": "All tools succeeded.",
            "text": "Paris is sunny at 21°C, UTC time is 2026-11-27T00:00:00Z, and the region is eu-west-1.",
        }
    if script == "structured_tool_answer":
        return (
            {"text": json_text({"answer": pairs[-1][1].get("code")})}
            if n and isinstance(pairs[-1][1], dict)
            else {"calls": [{"tool": 0, "args": {"city": "Paris"}}]}
        )
    if script == "grep_call":
        return (
            {"text": "Found 2 matches."}
            if n
            else {
                "calls": [
                    {
                        "name": next(
                            (
                                t["name"]
                                for t in tools
                                if t.get("name", "").lower() == "grep"
                            ),
                            "grep",
                        ),
                        "args": {
                            "pattern": "TODO",
                            "-A": 2,
                            "-i": True,
                            "output_mode": "content",
                        },
                    }
                ]
            }
        )
    return {"text": "Hello from the gwprobe mock upstream."}
