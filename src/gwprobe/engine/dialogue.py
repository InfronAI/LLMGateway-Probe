"""Replay tool calls using only deterministic, in-memory tool fixtures."""

import ast
import math
import operator
import re
from copy import deepcopy

from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES, tools_for
from gwprobe.storage import json_text


def calculate(expr):
    ops = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.Mod: operator.mod,
        ast.Pow: operator.pow,
        ast.USub: operator.neg,
        ast.UAdd: operator.pos,
    }

    def read(n):
        if isinstance(n, ast.Constant) and type(n.value) in (int, float):
            return float(n.value)
        if isinstance(n, ast.UnaryOp) and type(n.op) in ops:
            return ops[type(n.op)](read(n.operand))
        if isinstance(n, ast.BinOp) and type(n.op) in ops:
            return ops[type(n.op)](read(n.left), read(n.right))
        raise ValueError

    try:
        if len(expr) > 256:
            raise ValueError
        result = read(ast.parse(expr.replace("^", "**"), mode="eval").body)
        if math.isfinite(result):
            return {"result": result}
    except (ValueError, TypeError, SyntaxError, ArithmeticError):
        pass
    return {"error": "invalid arithmetic expression"}


def simulate(call, probe, state):
    name, args = call.get("name"), call.get("arguments", {})
    sims = probe.get("agent", {}).get("sim", {})
    s = sims.get(name, sims.get("*", {}))
    data = s.get("data", {})
    op = s.get("builtin")
    if op == "calculator":
        return calculate(
            str(args.get("expression", args.get("expr", args.get("input", ""))))
        )
    if op == "echo":
        return args
    if op == "time":
        return {"iso": "2026-11-26T09:30:00Z", "timezone": "UTC"}
    if op == "weather":
        city = str(args.get("city", args.get("location", "unknown")))
        h = 2166136261
        for byte in city.lower().encode():
            h = ((h ^ byte) * 16777619) & 0xFFFFFFFF
        return {
            "city": city,
            "temperature_c": 8 + h % 20,
            "condition": ("sunny", "rainy", "cloudy", "windy")[h % 4],
        }
    if op == "kv":
        key = str(args.get("key", ""))
        return (
            {"key": key, "value": data[key]}
            if key in data
            else {"error": "key not found: " + key}
        )
    if op == "search":
        words = set(
            re.findall(r"\w+", str(args.get("query", args.get("q", ""))).lower())
        )
        items = [
            (
                len(
                    words
                    & set(
                        re.findall(r"\w+", (doc["title"] + " " + doc["text"]).lower())
                    )
                ),
                doc,
            )
            for doc in data.get("docs", [])
        ]
        return {
            "results": [
                {
                    "id": doc["id"],
                    "title": doc["title"],
                    "url": doc.get("url"),
                    "snippet": doc["text"][:160],
                }
                for score, doc in sorted(items, key=lambda x: -x[0])[:3]
                if score
            ]
        }
    if op in ("fetch", "read_file"):
        path = next(
            (
                args[k]
                for k in ("path", "file_path", "filePath", "file", "url", "id")
                if k in args
            ),
            "",
        )
        return data.get("files", data.get("pages", {})).get(
            path, {"error": "no such file or page"}
        )
    if op == "list_dir":
        return [
            key for key in data.get("files", {}) if key.startswith(args.get("path", ""))
        ]
    if op == "bash":
        cmd = args.get("command", args.get("cmd", ""))
        cmd = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        return data.get("commands", {}).get(
            cmd,
            data.get("files", {}).get(cmd[4:], "(no output)")
            if cmd.startswith("cat ")
            else "(no output)",
        )
    if op == "flaky":
        if name not in state:
            state.add(name)
            return {"error": "temporary failure, please retry"}
    if op == "fail" or "error" in s:
        return {"error": s.get("error", "tool failed")}
    if op == "large_log":
        return "\n".join(
            [
                f"[INFO] step-{i + 1:03} compiled module_{i + 1}.ts cleanly (0 warnings, 14ms)"
                for i in range(data.get("lines", 360))
            ]
            + [
                "[FATAL] build aborted with final_error_code="
                + data.get("code", "ERR-9427-OMEGA")
            ]
        )
    legacy = probe.get("followup", {}).get("tool_results", {})
    return s.get("result", legacy.get(name, legacy.get("*", {"ok": True})))


def next_turn(q, previous, ir, probe, state, step=None, mutate=None):
    b, response = deepcopy(previous), ir["body"]
    options = probe.get("agent", {})
    replies = []
    for call in ir["tool_calls"] if not step else []:
        value = simulate(call, probe, state)
        text = value if isinstance(value, str) else json_text(value)
        if q == CHAT:
            reply = {"role": "tool", "tool_call_id": call.get("id"), "content": text}
            if options.get("tool_result_name"):
                reply["name"] = call.get("name")
        elif q == ANTHROPIC:
            reply = {
                "type": "tool_result",
                "tool_use_id": call.get("id"),
                "content": text,
            }
            if isinstance(value, dict) and "error" in value:
                reply["is_error"] = True
        elif q == RESPONSES:
            reply = {
                "type": "custom_tool_call_output"
                if call.get("custom")
                else "function_call_output",
                "call_id": call.get("id"),
                "output": text,
            }
            if options.get("tool_output") == "array":
                reply["output"] = [{"type": "input_text", "text": text}]
        else:
            fn = {
                "name": call.get("name"),
                "response": value if isinstance(value, dict) else {"result": value},
            }
            if call.get("id"):
                fn["id"] = call["id"]
            reply = {"functionResponse": fn}
        replies.append(reply)
    if options.get("reverse_results"):
        replies.reverse()
    if q == CHAT:
        message = deepcopy((response.get("choices") or [{}])[0].get("message", {}))
        message.setdefault("role", "assistant")
        if options.get("reasoning_replay") in ("omit", "empty", "as_text"):
            val = message.pop("reasoning_content", "")
            if options["reasoning_replay"] == "empty":
                message["reasoning_content"] = ""
            elif options["reasoning_replay"] == "as_text":
                message["content"] = val + (message.get("content") or "")
        b["messages"].extend([message, *replies])
    elif q == ANTHROPIC:
        b["messages"].append(
            {"role": "assistant", "content": deepcopy(response.get("content", []))}
        )
        if replies:
            b["messages"].append({"role": "user", "content": replies})
    elif q == RESPONSES:
        if options.get("chain") == "previous_response_id" and response.get("id"):
            b["previous_response_id"] = response["id"]
            b["input"] = []
        else:
            b["input"].extend(deepcopy(response.get("output", [])))
        b["input"].extend(replies)
    else:
        b["contents"].append(
            deepcopy(
                (response.get("candidates") or [{}])[0].get(
                    "content", {"role": "model", "parts": []}
                )
            )
        )
        if replies:
            b["contents"].append({"role": "user", "parts": replies})
    if mutate:

        def change(obj):
            if isinstance(obj, list):
                for item in obj:
                    change(item)
            if isinstance(obj, dict):
                for k, v in list(obj.items()):
                    if k in (
                        "signature",
                        "thoughtSignature",
                        "thought_signature",
                        "encrypted_content",
                    ) and isinstance(v, str):
                        if mutate == "drop_signature":
                            del obj[k]
                        elif mutate == "empty_signature":
                            obj[k] = ""
                        else:
                            obj[k] = v[:-1] + ("a" if v[-1:] != "a" else "b")
                    else:
                        change(v)

        change(b)
    if step:
        text = step.get("user", "")
        if q == GEMINI:
            b["contents"].append({"role": "user", "parts": [{"text": text}]})
        else:
            b["input" if q == RESPONSES else "messages"].append(
                {"role": "user", "content": text}
            )
        if "tools" in step:
            b["tools"] = tools_for(q, step["tools"])
        if "system" in step:
            if q == GEMINI:
                b["systemInstruction"] = {"parts": [{"text": step["system"]}]}
            elif q == CHAT:
                b["messages"] = [{"role": "system", "content": step["system"]}] + [
                    m for m in b["messages"] if m["role"] != "system"
                ]
            else:
                b["instructions" if q == RESPONSES else "system"] = step["system"]
    return b
