"""Normalize four response envelopes while retaining the original wire evidence."""

import json
import re

from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES
from gwprobe.storage import json_text


def json_type(v):
    return {
        str: "string",
        dict: "object",
        list: "array",
        bool: "boolean",
        int: "number",
        float: "number",
        type(None): "null",
    }.get(type(v), "unknown")


def objects(items):
    return (
        [item for item in items if isinstance(item, dict)]
        if isinstance(items, list)
        else []
    )


def text_content(value):
    if isinstance(value, str):
        return value
    return "".join(
        part.get("text", "")
        for part in objects(value)
        if isinstance(part.get("text"), str)
    )


def tool(call_id, name, raw, **extra):
    try:
        args = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        args = None
    return {
        "id": call_id,
        "name": name,
        "arguments_raw": raw,
        "arguments_type": json_type(raw),
        "arguments_valid": isinstance(args, dict),
        **({"arguments": args} if isinstance(args, dict) else {}),
        **extra,
    }


def detect_error(body):
    if isinstance(body, list) and body:
        body = body[0]
    if not isinstance(body, dict):
        return {"envelope": "unknown", "message": str(body)[:300]}
    err = body.get("error")
    if not isinstance(err, dict):
        return {
            "envelope": "unknown",
            "message": body.get("message") or json_text(body)[:300],
            "type": body.get("type"),
        }
    google = isinstance(err.get("code"), int) and isinstance(err.get("status"), str)
    return {
        "envelope": "anthropic"
        if body.get("type") == "error"
        else "google"
        if google
        else "openai",
        "type": err.get("status" if google else "type"),
        "code": err.get("code"),
        "message": err.get("message", ""),
        **({"details": err["details"]} if "details" in err else {}),
    }


FINISH = {
    "stop": "stop",
    "completed": "stop",
    "end_turn": "stop",
    "stop_sequence": "stop",
    "STOP": "stop",
    "length": "length",
    "max_tokens": "length",
    "MAX_TOKENS": "length",
    "max_output_tokens": "length",
    "model_context_window_exceeded": "length",
    "function_call": "tool_call",
    "tool_calls": "tool_call",
    "tool_use": "tool_call",
    "refusal": "refusal",
    "pause_turn": "pause",
    **dict.fromkeys(
        (
            "SAFETY",
            "RECITATION",
            "BLOCKLIST",
            "PROHIBITED_CONTENT",
            "SPII",
            "IMAGE_SAFETY",
            "content_filter",
        ),
        "content_filter",
    ),
}


def candidate(q, item, index):
    text = reasoning = ""
    calls, server = [], []
    citations = 0
    field = None
    if q == CHAT:
        msg = item.get("message") or {}
        text = text_content(msg.get("content"))
        for f in ("reasoning_content", "reasoning", "reasoning_details"):
            if msg.get(f) is not None:
                field, reasoning = f, text_content(msg[f])
                break
        for t in objects(msg.get("tool_calls")) or (
            [{"function": msg["function_call"]}] if msg.get("function_call") else []
        ):
            custom = "custom" in t
            fn = t.get("custom" if custom else "function") or {}
            calls.append(
                tool(
                    t.get("id"),
                    fn.get("name"),
                    fn.get("input" if custom else "arguments"),
                    **({"custom": True} if custom else {}),
                )
            )
        raw = item.get("finish_reason")
        citations = sum(
            a.get("type") == "url_citation" for a in objects(msg.get("annotations"))
        )
        if citations:
            server.append("web_search")
        finish = "refusal" if msg.get("refusal") else FINISH.get(raw)
    else:
        for p in objects((item.get("content") or {}).get("parts")):
            if p.get("thought"):
                field = "thought"
                reasoning += text_content(p.get("text"))
            else:
                text += text_content(p.get("text"))
            if fn := p.get("functionCall"):
                calls.append(
                    tool(
                        fn.get("id"),
                        fn.get("name"),
                        fn.get("args", {}),
                        signature=p.get("thoughtSignature"),
                    )
                )
            if p.get("toolCall") or p.get("toolResponse"):
                server.append("server_tool")
            if p.get("executableCode") or p.get("codeExecutionResult"):
                server.append("code_execution")
        if item.get("urlContextMetadata"):
            server.append("urlContext")
        grounding = item.get("groundingMetadata") or {}
        citations = len(grounding.get("groundingChunks", []))
        if grounding.get("webSearchQueries") or citations:
            server.append("googleSearch")
        raw = item.get("finishReason")
        finish = "tool_call" if calls and raw == "STOP" else FINISH.get(raw)
    return {
        "index": item.get("index", index),
        "text": text,
        "tool_calls": calls,
        "server_tools": server,
        "citations": citations,
        "reasoning_field": field,
        "reasoning_chars": len(reasoning),
        "reasoning_present": bool(reasoning),
        "finish_raw": raw,
        "finish": finish or ("other" if raw else None),
    }


def token_sum(*values):
    return sum(values) if all(type(v) in (int, float) for v in values) else None


def usage_metrics(q, usage):
    def details_at(name):
        value = usage.get(name)
        return value if isinstance(value, dict) else {}

    if q == GEMINI:
        metrics = {
            "input": usage.get("promptTokenCount"),
            "output": token_sum(
                usage.get("candidatesTokenCount", 0), usage.get("thoughtsTokenCount", 0)
            ),
            "cached": usage.get("cachedContentTokenCount"),
            "tool_input": usage.get("toolUsePromptTokenCount"),
            "reasoning": usage.get("thoughtsTokenCount"),
        }
    elif q == ANTHROPIC:
        creation = details_at("cache_creation")
        read = usage.get("cache_read_input_tokens", 0)
        write = usage.get(
            "cache_creation_input_tokens",
            token_sum(
                *(
                    creation.get(k, 0)
                    for k in ("ephemeral_1h_input_tokens", "ephemeral_5m_input_tokens")
                )
            ),
        )
        metrics = {
            "input": token_sum(usage.get("input_tokens", 0), read, write),
            "output": usage.get("output_tokens"),
            "cached": read,
            "cache_write": write,
            "cache_write_5m": creation.get("ephemeral_5m_input_tokens"),
            "cache_write_1h": creation.get("ephemeral_1h_input_tokens"),
            "reasoning": details_at("output_tokens_details").get("thinking_tokens"),
        }
    else:
        inp, out = (
            ("prompt_tokens", "completion_tokens")
            if q == CHAT
            else ("input_tokens", "output_tokens")
        )
        details = details_at(inp + "_details")
        metrics = {
            "input": usage.get(inp),
            "output": usage.get(out),
            "cached": details.get(
                "cached_tokens", usage.get("prompt_cache_hit_tokens")
            ),
            "cache_write": details.get("cache_write_tokens"),
            "reasoning": details_at(out + "_details").get("reasoning_tokens"),
        }
    return {
        k: v
        for k, v in metrics.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    }


def _parse(q, status, body):
    ir = {
        "protocol": q,
        "status": status,
        "ok": False,
        "text": "",
        "reasoning_present": False,
        "reasoning_chars": 0,
        "tool_calls": [],
        "server_tools": [],
        "citations": 0,
        "metrics": {},
        "body": body,
    }
    if (
        not isinstance(body, dict)
        or not 200 <= status < 300
        or body.get("error")
        or body.get("status") in ("failed", "cancelled")
    ):
        ir["error"] = detect_error(body)
        return ir
    ir["ok"] = True
    if q in (CHAT, GEMINI):
        key = "choices" if q == CHAT else "candidates"
        choices = [candidate(q, x, i) for i, x in enumerate(objects(body.get(key)))]
        ir.update(
            next(
                (c for c in choices if c["index"] == 0),
                choices[0] if choices else candidate(q, {}, 0),
            )
        )
        ir["candidates"] = choices
    else:
        for item in objects(body.get("content" if q == ANTHROPIC else "output")):
            kind = item.get("type", "")
            if kind in ("text", "message"):
                parts = [item] if kind == "text" else objects(item.get("content"))
                ir["text"] += "".join(text_content(b.get("text")) for b in parts)
                ir["citations"] += sum(
                    len(b.get("citations", b.get("annotations", []))) for b in parts
                )
            elif kind in ("thinking", "redacted_thinking", "reasoning"):
                ir.update(
                    reasoning_present=True,
                    reasoning_field="thinking" if q == ANTHROPIC else "reasoning",
                )
                ir["reasoning_chars"] += len(
                    text_content(
                        item.get("thinking") or item.get("data") or item.get("summary")
                    )
                )
            elif kind == "tool_use":
                ir["tool_calls"].append(
                    tool(item.get("id"), item.get("name"), item.get("input"))
                )
            elif kind in ("function_call", "custom_tool_call"):
                custom = kind.startswith("custom")
                ir["tool_calls"].append(
                    tool(
                        item.get("call_id"),
                        item.get("name"),
                        item.get("input" if custom else "arguments"),
                        item_id=item.get("id"),
                        custom=custom,
                    )
                )
            elif kind == "server_tool_use" or kind.endswith("_call"):
                ir["server_tools"].append(item.get("name", kind))
        raw = body.get("stop_reason") if q == ANTHROPIC else body.get("status")
        ir["finish_raw"] = raw
        ir["finish"] = (
            FINISH.get((body.get("incomplete_details") or {}).get("reason"), "length")
            if raw == "incomplete"
            else "tool_call"
            if ir["tool_calls"] and raw == "completed"
            else FINISH.get(raw, "other" if raw else None)
        )
    if q == RESPONSES and any(
        b.get("type") == "refusal"
        for item in objects(body.get("output"))
        for b in objects(item.get("content"))
    ):
        ir["finish"] = "refusal"
    usage = body.get("usageMetadata" if q == GEMINI else "usage")
    if isinstance(usage, dict):
        ir["usage"] = usage
        ir["metrics"] = usage_metrics(q, usage)
    return ir


def sse_frames(raw):
    for frame in re.split(r"\n\n+", raw.replace("\r\n", "\n").replace("\r", "\n")):
        name, data = None, []
        for line in frame.split("\n"):
            key, sep, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if key == "data":
                data.append(value if sep else "")
            elif key == "event":
                name = value
        if data:
            yield {"data": "\n".join(data), **({"event": name} if name else {})}


def _parse_stream(q, status, events):
    body, choices, output, blocks = {}, {}, {}, {}
    violations, tokens = [], []
    done = False
    usage_chunks = 0
    open_blocks = set()
    for index, frame in enumerate(events):
        data = frame["data"]
        if done:
            violations.append("data after terminal event")
        if data == "[DONE]":
            done = True
            tokens.append("DONE")
            if q != CHAT:
                violations.append("unexpected [DONE]")
            continue
        try:
            event = json.loads(data)
            if not isinstance(event, dict):
                raise ValueError("expected object")
        except ValueError:
            violations.append("invalid JSON event")
            continue
        kind = event.get("type") or frame.get("event", "data")
        if frame.get("event") and event.get("type") and frame["event"] != event["type"]:
            violations.append("event type disagrees with event name")
        tokens.append(kind)
        if q == RESPONSES and (
            kind == "response.keep_alive"
            or not (kind.startswith("response.") or kind == "error")
        ):
            violations.append("unrecognized Responses event " + kind)
        if (
            q == CHAT
            and body.get("id")
            and event.get("id")
            and body["id"] != event["id"]
        ):
            violations.append("completion id changed during stream")
        if event.get("error"):
            if any(f["data"] != "[DONE]" for f in events[index + 1 :]):
                violations.append("stream continues with payload after an error")
            body = event
            break
        if q == CHAT:
            body.update({k: v for k, v in event.items() if k != "choices"})
            usage_chunks += int(isinstance(event.get("usage"), dict))
            if isinstance(event.get("usage"), dict) and event.get("choices"):
                violations.append("usage chunk contains choices")
            for chunk in objects(event.get("choices")):
                i = chunk.get("index", 0)
                choice = choices.setdefault(i, {"index": i, "message": {}, "calls": {}})
                message = choice["message"]
                delta = chunk.get("delta") or {}
                for field in ("content", "reasoning", "reasoning_content", "refusal"):
                    if isinstance(delta.get(field), str):
                        message[field] = message.get(field, "") + delta[field]
                for k in ("annotations", "reasoning_details"):
                    if k in delta:
                        message.setdefault(k, []).extend(objects(delta[k]))
                if chunk.get("finish_reason"):
                    choice["finish_reason"] = chunk["finish_reason"]
                for item in objects(delta.get("tool_calls")):
                    call = choice["calls"].setdefault(
                        item.get("index", 0),
                        {"type": "function", "function": {"arguments": ""}},
                    )
                    if "extra_content" in item:
                        call["extra_content"] = item["extra_content"]
                    if item.get("id"):
                        call["id"] = item["id"]
                    for key, val in (item.get("function") or {}).items():
                        if isinstance(val, str):
                            call["function"][key] = call["function"].get(key, "") + val
        elif q == ANTHROPIC:
            idx = event.get("index", 0)
            if kind == "message_start":
                body = dict(event.get("message") or {})
            elif kind == "content_block_stop":
                if idx not in open_blocks:
                    violations.append("content block closed without a matching start")
                open_blocks.discard(idx)
            elif kind == "content_block_start":
                if idx in open_blocks:
                    violations.append("duplicate content block start")
                open_blocks.add(idx)
                blocks[idx] = dict(event.get("content_block") or {})
            elif kind == "content_block_delta":
                if idx not in blocks:
                    violations.append("delta without content_block_start")
                block = blocks.setdefault(idx, {})
                delta_type = (event.get("delta") or {}).get("type")
                expected = {
                    "thinking_delta": "thinking",
                    "signature_delta": "thinking",
                    "text_delta": "text",
                    "input_json_delta": "tool_use",
                }.get(delta_type)
                if (
                    expected
                    and block.get("type") != expected
                    and not (
                        expected == "tool_use"
                        and block.get("type") == "server_tool_use"
                    )
                ):
                    violations.append("delta incompatible with content block type")
                for k, v in (event.get("delta") or {}).items():
                    if k != "type" and isinstance(v, str):
                        block[k] = block.get(k, "") + v
            elif kind == "message_delta":
                body.update(event.get("delta", {}))
                body.setdefault("usage", {}).update(event.get("usage", {}))
                usage_chunks += int(bool(event.get("usage")))
            elif kind == "message_stop":
                done = True
        elif q == RESPONSES:
            if isinstance(event.get("response"), dict):
                body.update(event["response"])
            i = event.get("output_index", 0)
            if kind in ("response.output_item.added", "response.output_item.done"):
                item = dict(event.get("item") or {})
                if (
                    kind == "response.output_item.done"
                    and i in output
                    and any(
                        output[i].get(k) and item.get(k) != output[i][k]
                        for k in ("id", "call_id", "name")
                    )
                ):
                    violations.append("output item identity changed before completion")
                output[i] = item
            elif kind == "response.output_text.delta":
                part = output.setdefault(i, {"type": "message"})
                parts = part.setdefault("content", [])
                idx = event.get("content_index", 0)
                if not isinstance(idx, int) or not 0 <= idx <= len(parts):
                    violations.append("invalid content_index")
                    continue
                if idx == len(parts):
                    parts.append({"type": "output_text", "text": ""})
                parts[idx]["text"] = parts[idx].get("text", "") + event.get("delta", "")
            elif kind == "response.function_call_arguments.delta":
                item = output.setdefault(i, {"type": "function_call"})
                item["arguments"] = item.get("arguments", "") + event.get("delta", "")
            if kind in (
                "response.completed",
                "response.incomplete",
                "response.failed",
                "response.cancelled",
            ):
                done = True
        else:
            body.update({k: v for k, v in event.items() if k != "candidates"})
            for i, chunk in enumerate(objects(event.get("candidates"))):
                dst = choices.setdefault(
                    chunk.get("index", i), {"content": {"role": "model", "parts": []}}
                )
                dst.update({k: v for k, v in chunk.items() if k != "content"})
                dst["content"]["parts"].extend(
                    objects((chunk.get("content") or {}).get("parts"))
                )
            usage_chunks += int("usageMetadata" in event)
    if q != GEMINI and not done and not body.get("error"):
        violations.append("missing terminal event")
    if q == CHAT:
        for c in choices.values():
            calls = c.pop("calls")
            if calls:
                c["message"]["tool_calls"] = [calls[k] for k in sorted(calls)]
        body["choices"] = list(choices.values())
    elif q == ANTHROPIC and blocks:
        for block in blocks.values():
            if "partial_json" in block:
                try:
                    block["input"] = json.loads(block.pop("partial_json"))
                except ValueError:
                    violations.append("invalid tool input JSON")
        body["content"] = [blocks[k] for k in sorted(blocks)]
    elif q == RESPONSES and not body.get("output"):
        body["output"] = [output[k] for k in sorted(output)]
    elif q == GEMINI:
        body["candidates"] = list(choices.values())
    ir = parse(q, status, body)
    if ir["ok"] and any(not c.get("name") for c in ir["tool_calls"]):
        violations.append("tool call has no name")
    ir["stream"] = {
        "grammar": " ".join(tokens),
        "violations": violations,
        "warnings": [],
        "usage_chunks": usage_chunks,
        "done": done,
    }
    return ir


def malformed(q, status, body, exc):
    ir = _parse(q, status, None)
    ir.update(
        body=body,
        error={"envelope": "invalid", "message": f"Malformed {q} response: {exc}"},
    )
    return ir


def parse(q, status, body):
    try:
        return _parse(q, status, body)
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
    ) as exc:
        return malformed(q, status, body, exc)


def parse_stream(q, status, events):
    try:
        return _parse_stream(q, status, events)
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
    ) as exc:
        ir = malformed(q, status, None, exc)
        ir["stream"] = {
            "grammar": "",
            "violations": [ir["error"]["message"]],
            "warnings": [],
            "usage_chunks": 0,
            "done": False,
        }
        return ir
