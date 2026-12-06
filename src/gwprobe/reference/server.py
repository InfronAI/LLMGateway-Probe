"""Local deterministic upstream for exercising the four HTTP protocol adapters."""

import json
import re
import secrets
import time
from collections import defaultdict
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

from gwprobe.analysis.identity import at
from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES
from gwprobe.protocols.responses import parse
from gwprobe.protocols.transport import INVALID_KEY, redact
from gwprobe.reference.contracts import decorate, invalid, token_count, walk
from gwprobe.reference.scripts import script_turn
from gwprobe.storage import json_text

PERSONAS = json.loads(
    Path(__file__).with_name("personas.json").read_text(encoding="utf-8")
)
MARKER = re.compile(r"\[\[mock:([a-z0-9_]+)#([a-z0-9]+)\]\]", re.I)


def sample(schema):
    if not isinstance(schema, dict):
        return None
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    for key in ("anyOf", "oneOf", "allOf"):
        if schema.get(key):
            return sample(schema[key][0])
    kind = schema.get("type", "object" if "properties" in schema else "string")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "null")
    kind = kind.lower()
    if kind == "object":
        return {
            k: sample(v)
            for k in dict.fromkeys(
                [*schema.get("propertyOrdering", []), *schema.get("properties", {})]
            )
            if (v := schema.get("properties", {}).get(k)) is not None
        }
    if kind == "array":
        return [
            sample(schema.get("items", {}))
            for _ in range(max(1, schema.get("minItems", 0)))
        ]
    if kind in ("integer", "number"):
        return schema.get("minimum", 1)
    if kind == "boolean":
        return True
    return None if kind == "null" else "x" * max(1, schema.get("minLength", 1))


def measure(body):
    sizes = defaultdict(int)

    def visit(v, depth=0):
        if isinstance(v, list):
            for item in v:
                visit(item, depth)
        elif isinstance(v, dict):
            image_data = None
            if v.get("type") in ("input_image", "image_url", "image"):
                sizes["images"] += 1
                value = v.get("image_url") or (v.get("source") or {}).get("data")
                if isinstance(value, dict):
                    value = value.get("url")
                if isinstance(value, str) and (
                    value.startswith("data:") or v.get("type") == "image"
                ):
                    image_data = value.split(",", 1)[-1]
            inline = v.get("inlineData") or v.get("inline_data")
            if isinstance(inline, dict) and str(
                inline.get("mimeType", inline.get("mime_type", ""))
            ).startswith("image/"):
                sizes["images"] += 1
                image_data = inline.get("data")
            if isinstance(image_data, str):
                size = (
                    len(image_data) * 3 // 4
                    - len(image_data)
                    + len(image_data.rstrip("="))
                )
                sizes["image_bytes"] = max(sizes["image_bytes"], size)
            for key, item in v.items():
                if key in (
                    "enum",
                    "anyOf",
                    "properties",
                    "stop",
                    "stop_sequences",
                    "stopSequences",
                ) and isinstance(item, (list, dict)):
                    metric = {
                        "enum": "enum_size",
                        "anyOf": "anyof",
                        "properties": "properties",
                    }.get(key, "stop")
                    sizes[metric] = max(sizes[metric], len(item))
                if key == "properties":
                    sizes["depth"] = max(sizes["depth"], depth + 1)
                visit(item, depth + int(key == "properties"))

    visit(body)
    tools = [
        d.get("function", d)
        for t in body.get("tools", [])
        if isinstance(t, dict)
        for d in t.get("functionDeclarations", [t])
    ]
    sizes["tools"] = len(tools)
    for d in tools:
        for key, metric in (
            ("name", "tool_name_len"),
            ("description", "tool_desc_len"),
        ):
            sizes[metric] = max(sizes[metric], len(str(d.get(key, ""))))
    sizes["messages"] = len(
        body.get("messages", body.get("contents", body.get("input", [])))
    )
    cfg = body.get("generationConfig") or {}
    sizes["max_tokens"] = (
        body.get(
            "max_tokens",
            body.get(
                "max_completion_tokens",
                body.get("max_output_tokens", cfg.get("maxOutputTokens", 0)),
            ),
        )
        or 0
    )
    sizes["temperature_x10"] = (
        body.get("temperature", cfg.get("temperature", 0)) or 0
    ) * 10
    return sizes, tools


def reply(
    q, body, script, model, persona, state, previous, lenient=False, scripts=None
):
    problem = invalid(q, body)
    if problem and not lenient:
        return 400, {"error": {"type": "invalid_request_error", "message": problem}}
    known = state.get("signatures", set())
    sigs = set(signatures(body))
    if not lenient and known and sigs - known:
        return 400, {
            "error": {
                "type": "invalid_request_error",
                "message": "Invalid reasoning signature",
            }
        }
    if body.get("previous_response_id") and not previous:
        return 404, {
            "error": {
                "type": "previous_response_not_found",
                "message": "Unknown previous response",
            }
        }
    sizes, tools = measure(body)
    for metric, limit in persona.get("limits", {}).items():
        if sizes[metric] > limit:
            name = {
                "image_bytes": "image size",
                "enum_size": "enum values",
                "stop": "stop sequences",
                "tool_name_len": "tool name length",
                "depth": "nesting depth",
                "temperature_x10": "temperature",
            }.get(metric, metric)
            v, limit = (
                (sizes[metric] / 10, limit / 10)
                if metric == "temperature_x10"
                else (sizes[metric], limit)
            )
            style = persona.get("error_style")
            if style == "bedrock":
                code, msg = (
                    "ValidationException",
                    f"ValidationException: Input validation failed: {name} ({v}) exceeds the limit of {limit} for this model",
                )
            elif style == "azure":
                code, msg = (
                    "BadRequest",
                    f"Azure OpenAI/Foundry: the request contains {v} {name}, the maximum is {limit}.",
                )
            elif style == "anthropic":
                code, msg = (
                    "invalid_request_error",
                    f"messages: too many {name}: {v} > {limit}",
                )
            else:
                code, msg = (
                    "invalid_request_error",
                    f"Invalid request: {name}: got {v}, expected at most {limit}.",
                )
            return 400, {"error": {"type": code, "message": msg}}
    messages = body.get(
        {
            CHAT: "messages",
            ANTHROPIC: "messages",
            RESPONSES: "input",
            GEMINI: "contents",
        }[q]
    )
    if (
        not messages
        or isinstance(messages, list)
        and any(isinstance(m, dict) and m.get("role") == "wizard" for m in messages)
    ):
        return 400, {
            "error": {
                "type": "invalid_request_error",
                "message": "invalid or missing messages",
            }
        }
    if not lenient and q == ANTHROPIC and "max_tokens" not in body:
        return 400, {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "max_tokens is required",
            },
        }
    for declaration in tools:
        schema = declaration.get("parameters", declaration.get("input_schema", {}))
        if (
            not lenient
            and declaration.get("strict")
            and (
                schema.get("type") != "object"
                or schema.get("additionalProperties") is not False
            )
        ):
            return 400, {
                "error": {
                    "type": "invalid_request_error",
                    "message": "Invalid strict tool schema",
                }
            }
    schema = next(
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
    if schema is not None and q in (CHAT, RESPONSES):
        strict = at(body, "response_format.json_schema.strict") or at(
            body, "text.format.strict"
        )
        if (
            not lenient
            and strict
            and (schema.get("type") != "object" or "anyOf" in schema)
        ):
            return 400, {
                "error": {
                    "type": "invalid_request_error",
                    "message": "Strict response schema requires a root object",
                }
            }
    context = body
    if previous:
        context = {
            **body,
            "input": [*previous["input"], *previous["output"], *body.get("input", [])],
        }
    spec = (
        scripts[script](q, context, tools)
        if scripts and script in scripts
        else script_turn(script, q, context, tools, schema, sample)
    )
    state["spec"] = spec
    if e := spec.get("error"):
        return e["status"], {
            "error": {"type": "invalid_request_error", "message": e["message"]}
        }
    text, thinking = spec.get("text", ""), spec.get("thinking", "")
    choice = body.get(
        "tool_choice", at(body, "toolConfig.functionCallingConfig") or "auto"
    )
    wanted = (
        (
            choice.get("name")
            or at(choice, "function.name")
            or (choice.get("allowedFunctionNames") or [None])[0]
        )
        if isinstance(choice, dict)
        else None
    )
    disabled = (
        choice == "none"
        or isinstance(choice, dict)
        and (choice.get("type") == "none" or choice.get("mode") == "NONE")
    )
    calls = []
    plans = spec.get("calls", [])
    if isinstance(choice, dict) and choice.get("type") == "allowed_tools":
        allowed = choice.get("tools") or at(choice, "allowed_tools.tools") or []
        wanted = next(
            (t.get("name") or at(t, "function.name") for t in allowed), wanted
        )
    if isinstance(choice, dict) and choice.get("mode") == "VALIDATED" and not plans:
        wanted = None
    if wanted and not any(c.get("name") == wanted for c in plans):
        t = next((t for t in tools if t.get("name") == wanted), None)
        if t:
            args = sample(
                t.get(
                    "parameters",
                    t.get("input_schema", t.get("parametersJsonSchema", {})),
                )
            )
            plans = [{"name": wanted, "args": args if isinstance(args, dict) else {}}]
    if body.get("parallel_tool_calls") is False or at(
        body, "tool_choice.disable_parallel_tool_use"
    ):
        plans = plans[:1]
    for i, call in enumerate(plans if not disabled and tools else []):
        t = tools[min(call.get("tool", 0), len(tools) - 1)]
        calls.append(
            {
                "id": persona.get("ids", {}).get("tool", "call_")
                + secrets.token_hex(4),
                "name": call.get("name", t.get("name", "tool")),
                "args": call.get("args", {}),
                **{k: call[k] for k in ("custom", "raw_args") if k in call},
            }
        )
    tokens = token_count(context)
    prev = state.get("tokens", 0)
    cached = min(tokens, int(prev * 0.9) // 64 * 64) if prev >= 256 else 0
    state["tokens"] = tokens
    cut = spec.get("finish") == "length"
    rid = secrets.token_hex(8)
    if q == CHAT:
        msg = {"role": "assistant", "content": text}
        if calls:
            msg["tool_calls"] = [
                {
                    "id": c["id"],
                    "type": "function",
                    "function": {
                        "name": c["name"],
                        "arguments": c.get("raw_args", json_text(c["args"])),
                    },
                }
                for c in calls
            ]
        if thinking:
            msg["reasoning_content"] = thinking
        return 200, {
            "id": "chatcmpl-" + rid,
            "model": model,
            "object": "chat.completion",
            "created": 1,
            "choices": [
                {
                    "index": 0,
                    "message": msg,
                    "finish_reason": "length"
                    if cut
                    else "tool_calls"
                    if calls
                    else "stop",
                }
            ],
            "usage": {
                "prompt_tokens_details": {"cached_tokens": cached},
                "prompt_tokens": tokens,
                "completion_tokens": 5,
                "total_tokens": tokens + 5,
            },
        }
    if q == ANTHROPIC:
        content = (
            [{"type": "thinking", "thinking": thinking, "signature": "sig_" + rid}]
            if thinking
            else []
        ) + ([{"type": "text", "text": text}] if text else [])
        content.extend(
            {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]}
            for c in calls
        )
        return 200, {
            "id": persona.get("ids", {}).get("message", "msg_") + rid,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": "max_tokens" if cut else "tool_use" if calls else "end_turn",
            "usage": {
                "input_tokens": tokens - cached,
                "cache_read_input_tokens": cached,
                "output_tokens": 5,
            },
        }
    if q == RESPONSES:
        output = [
            {
                "type": "function_call",
                "id": "fc_" + c["id"],
                "call_id": c["id"],
                "name": c["name"],
                "arguments": c.get("raw_args", json_text(c["args"])),
                "status": "completed",
            }
            for c in calls
        ]
        for c, item in zip(calls, output):
            if "custom" in c:
                item.update(type="custom_tool_call", input=c["custom"])
                item.pop("arguments")
        if text:
            output.append(
                {
                    "type": "message",
                    "id": "msg_" + rid,
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": text, "annotations": []}
                    ],
                }
            )
        if thinking:
            output.insert(
                0,
                {
                    "type": "reasoning",
                    "id": "rs_" + rid,
                    "summary": [{"type": "summary_text", "text": thinking}],
                    "encrypted_content": "sig_" + rid,
                },
            )
        return 200, {
            "id": "resp_" + rid,
            "object": "response",
            "created_at": 1,
            "model": model,
            "status": "incomplete" if cut else "completed",
            "incomplete_details": {"reason": "max_output_tokens"} if cut else None,
            "output": output,
            "usage": {
                "input_tokens_details": {"cached_tokens": cached},
                "input_tokens": tokens,
                "output_tokens": 5,
                "total_tokens": tokens + 5,
            },
        }
    parts = (
        ([{"text": thinking, "thought": True}] if thinking else [])
        + [{"functionCall": c, "thoughtSignature": "sig_" + rid} for c in calls]
        + ([{"text": text}] if text else [])
    )
    return 200, {
        "responseId": rid,
        "modelVersion": model,
        "candidates": [
            {
                "index": 0,
                "content": {"role": "model", "parts": parts},
                "finishReason": "MAX_TOKENS" if cut else "STOP",
            }
        ],
        "usageMetadata": {
            "cachedContentTokenCount": cached,
            "promptTokenCount": tokens,
            "candidatesTokenCount": 5,
            "totalTokenCount": tokens + 5,
        },
    }


def signatures(body):
    for v in walk(body):
        if isinstance(v, dict):
            for k in (
                "thought_signature",
                "thoughtSignature",
                "signature",
                "encrypted_content",
            ):
                if isinstance(v.get(k), str) and (
                    k != "encrypted_content" or v.get("type") == "reasoning"
                ):
                    yield v[k]


def stream(q, body, request):
    def frame(obj, event=None):
        return (
            (("event: " + event + "\n") if event else "")
            + "data: "
            + json_text(obj)
            + "\n\n"
        )

    if q == GEMINI:
        return frame(body)
    if q == CHAT:
        base = {k: body[k] for k in ("id", "model", "created")} | {
            "object": "chat.completion.chunk"
        }
        chunks = ""
        for c in body["choices"]:
            delta = dict(c["message"])
            if "tool_calls" in delta:
                delta["tool_calls"] = [
                    {**t, "index": i} for i, t in enumerate(delta["tool_calls"])
                ]
            chunks += frame(
                base
                | {
                    "choices": [
                        {"index": c["index"], "delta": delta, "finish_reason": None}
                    ]
                }
            )
            chunks += frame(
                base
                | {
                    "choices": [
                        {
                            "index": c["index"],
                            "delta": {},
                            "finish_reason": c["finish_reason"],
                        }
                    ]
                }
            )
        if at(request, "stream_options.include_usage"):
            chunks += frame(base | {"choices": [], "usage": body["usage"]})
        return chunks + "data: [DONE]\n\n"
    data = []
    if q == RESPONSES:
        data.append(
            (
                "response.created",
                {"response": {**body, "status": "in_progress", "output": []}},
            )
        )
        for i, item in enumerate(body["output"]):
            data.extend(
                [
                    ("response.output_item.added", {"output_index": i, "item": item}),
                    ("response.output_item.done", {"output_index": i, "item": item}),
                ]
            )
        data.append(("response.completed", {"response": body}))
    else:
        data.append(
            ("message_start", {"message": {**body, "content": [], "stop_reason": None}})
        )
        for i, block in enumerate(body["content"]):
            data.extend(
                [
                    ("content_block_start", {"index": i, "content_block": block}),
                    ("content_block_stop", {"index": i}),
                ]
            )
        data.extend(
            [
                (
                    "message_delta",
                    {
                        "delta": {"stop_reason": body["stop_reason"]},
                        "usage": body["usage"],
                    },
                ),
                ("message_stop", {}),
            ]
        )
    return "".join(frame({"type": event, **value}, event) for event, value in data)


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if self.server.verbose:
            super().log_message(fmt, *args)

    def send(self, status, obj, headers=None, sse=False):
        data = (obj if sse else json_text(obj)).encode()
        self.send_response(status)
        self.send_header(
            "Content-Type", "text/event-stream" if sse else "application/json"
        )
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlsplit(self.path)
        if path.path.endswith("/_mock/journal"):
            key = parse_qs(path.query).get("run", [""])[0]
            with self.server.lock:
                return self.send(200, list(self.server.journal.get(key, [])))
        if path.path.endswith("/models"):
            return self.send(
                200,
                {"object": "list", "data": [{"id": "mock-model", "object": "model"}]},
            )
        return self.send(404, {"error": {"message": "unknown endpoint"}})

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= 32 * 1024 * 1024:
            return self.send(413, {"error": {"message": "invalid content length"}})
        try:
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.send(400, {"error": {"message": "invalid JSON request"}})
        path = urlsplit(self.path).path
        if any(INVALID_KEY in str(v) for v in self.headers.values()):
            return self.send(
                401,
                {
                    "error": {
                        "type": "authentication_error",
                        "message": "Invalid API key",
                    }
                },
            )
        counting = path.endswith("/count_tokens")
        q = next(
            (
                q
                for suffix, q in (
                    ("/chat/completions", CHAT),
                    ("/messages", ANTHROPIC),
                    ("/responses", RESPONSES),
                    (":generateContent", GEMINI),
                    (":streamGenerateContent", GEMINI),
                )
                if path.endswith(suffix)
            ),
            None,
        )
        if counting:
            q = ANTHROPIC
        if not q:
            return self.send(404, {"error": {"message": "unknown endpoint"}})
        marker = MARKER.search(json_text(body))
        script, key = marker.groups() if marker else ("text_only", None)
        pid = re.search(r"/p/([^/]+)/", path)
        persona = PERSONAS.get(pid[1] if pid else "", {})
        headers = {
            k: re.sub(r"\{(?:uuid|req|hex)\}", lambda _: secrets.token_hex(12), v)
            for k, v in persona.get("headers", {}).items()
        }
        with self.server.lock:
            previous = self.server.responses.get(body.get("previous_response_id"))
            if previous and not key:
                script, key = previous["script"], previous["run"]
            state = self.server.states.setdefault(key, {}) if key else {}
            if len(self.server.states) > 5000:
                self.server.states.pop(next(iter(self.server.states)))
        spec = {}
        try:
            if counting:
                status, result = 200, {"input_tokens": token_count(body)}
            else:
                status, result = reply(
                    q,
                    body,
                    script,
                    body.get("model", "mock-model"),
                    persona,
                    state,
                    previous,
                    self.server.lenient,
                    self.server.scripts,
                )
                spec = state.get("spec", {})
                if status == 200:
                    decorate(q, result, body, spec)
                    state.setdefault("signatures", set()).update(signatures(result))
                    if (
                        q == RESPONSES
                        and key
                        and (
                            script == "memory_followup"
                            or "previous_response_id" in body
                        )
                    ):
                        with self.server.lock:
                            self.server.responses[result["id"]] = {
                                "run": key,
                                "script": script,
                                "input": [
                                    *(
                                        previous["input"] + previous["output"]
                                        if previous
                                        else []
                                    ),
                                    *body["input"],
                                ],
                                "output": result["output"],
                            }
                            if len(self.server.responses) > 5000:
                                self.server.responses.pop(
                                    next(iter(self.server.responses))
                                )
                if spec.get("error"):
                    headers.update(spec["error"].get("headers", {}))
        except (ValueError, TypeError, AttributeError, KeyError):
            status, result = (
                400,
                {
                    "error": {
                        "type": "invalid_request_error",
                        "message": "malformed request",
                    }
                },
            )
        if (
            status >= 400
            and isinstance(result, dict)
            and isinstance(result.get("error"), dict)
        ):
            err = result["error"]
            if q == ANTHROPIC:
                result = {"type": "error", "error": err}
            elif q == GEMINI:
                result = {
                    "error": {
                        "code": status,
                        "status": {
                            400: "INVALID_ARGUMENT",
                            401: "UNAUTHENTICATED",
                            404: "NOT_FOUND",
                            429: "RESOURCE_EXHAUSTED",
                        }.get(status, "INTERNAL"),
                        "message": err.get("message", ""),
                    }
                }
            else:
                result = {"error": {"code": None, "param": None, **err}}
        if key and not key.startswith("limit"):
            with self.server.lock:
                entries = self.server.journal[key]
                entries.append(
                    {
                        "run": key,
                        "script": script,
                        "protocol": q,
                        "path": path,
                        "turn": len(entries) + 1,
                        "headers": redact(dict(self.headers)),
                        "body": body,
                        "status": status,
                        "t": time.time() * 1000,
                        "violations": [],
                        "emitted": [
                            {"name": c.get("name"), "args": c.get("arguments_raw")}
                            for c in parse(q, status, result)["tool_calls"]
                        ],
                    }
                )
        streaming = status == 200 and (
            body.get("stream") or path.endswith(":streamGenerateContent")
        )
        if streaming and spec.get("stream_error"):
            return self.send(
                200,
                'data: {"type":"error","error":{"message":"upstream stream interrupted"}}\n\n',
                headers,
                True,
            )
        self.send(
            status, stream(q, result, body) if streaming else result, headers, streaming
        )


@contextmanager
def mock_server(host="127.0.0.1", port=0, verbose=False, lenient=False, scripts=None):
    server = ThreadingHTTPServer((host, port), MockHandler)
    server.journal = defaultdict(list)
    server.states = {}
    server.responses = {}
    server.lock = Lock()
    server.verbose = verbose
    server.lenient = lenient
    server.scripts = scripts
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
