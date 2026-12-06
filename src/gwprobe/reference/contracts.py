"""Request constraints and response features of the local reference server."""

import re
from copy import deepcopy

from gwprobe.analysis.identity import at
from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES


def walk(value):
    yield value
    if isinstance(value, (list, dict)):
        for child in value.values() if isinstance(value, dict) else value:
            yield from walk(child)


def token_count(body):
    return 7 + sum(
        len(
            re.findall(
                r"[^\W\d_]+|\d{1,3}|[^\s\w]|_", re.sub(r"\[\[mock:[^\]]+\]\]", "", v)
            )
        )
        for v in walk(body)
        if isinstance(v, str)
    )


def schema_nodes(node):
    if not isinstance(node, dict):
        return
    yield node
    for name in ("properties", "$defs", "definitions", "patternProperties"):
        for child in node.get(name, {}).values():
            yield from schema_nodes(child)
    for name in ("items", "anyOf", "oneOf", "allOf", "additionalProperties"):
        children = node.get(name)
        for child in children if isinstance(children, list) else [children]:
            yield from schema_nodes(child)


def invalid(q, body):
    cfg = body.get("generationConfig", {}) if q == GEMINI else body
    for key, lo, hi in (
        ("temperature", 0, 1 if q == ANTHROPIC else 2),
        ("top_p", 0, 1),
        ("topP", 0, 1),
        ("top_k", 1, float("inf")),
        ("topK", 1, float("inf")),
        ("max_tokens", 1, float("inf")),
        ("max_completion_tokens", 1, float("inf")),
        ("max_output_tokens", 1, float("inf")),
        ("maxOutputTokens", 1, float("inf")),
        *(
            (k, -2, 2)
            for k in (
                "presence_penalty",
                "frequency_penalty",
                "presencePenalty",
                "frequencyPenalty",
            )
        ),
    ):
        x = cfg.get(key)
        if isinstance(x, (int, float)) and not lo <= x <= hi:
            return f"{key} must be between {lo} and {hi}"
    stop = cfg.get("stop" if q == CHAT else "stopSequences")
    if isinstance(stop, list) and len(stop) > (4 if q == CHAT else 5):
        return "Too many stop sequences"
    if (
        q == ANTHROPIC
        and sum(
            isinstance(v, dict) and "cache_control" in v
            for v in walk([body.get(k) for k in ("system", "messages", "tools")])
        )
        > 4
    ):
        return "A maximum of 4 cache_control blocks is permitted"
    if (
        q == ANTHROPIC
        and at(body, "thinking.type") == "enabled"
        and body.get("temperature", 1) != 1
    ):
        return "temperature must be 1 when thinking is enabled"
    if q == RESPONSES and "include_usage" in (body.get("stream_options") or {}):
        return "Unsupported stream_options.include_usage"
    if q == GEMINI and "responseSchema" in cfg and "responseJsonSchema" in cfg:
        return "responseSchema and responseJsonSchema are mutually exclusive"
    for p in (
        "reasoning_effort",
        "reasoning.effort",
        "output_config.effort",
        "generationConfig.thinkingConfig.thinkingLevel",
    ):
        e = at(body, p)
        if e is not None and str(e).lower() not in (
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        ):
            return "Unsupported " + p
    schemas = []
    if at(body, "text.format.strict"):
        schemas.append(at(body, "text.format.schema"))
    if at(body, "response_format.json_schema.strict"):
        schemas.append(at(body, "response_format.json_schema.schema"))
    if q == ANTHROPIC and at(body, "output_config.format.schema"):
        schemas.append(at(body, "output_config.format.schema"))
    for tool in body.get("tools") or []:
        t = tool.get("function", tool)
        if t.get("strict"):
            schemas.append(t.get("parameters", t.get("input_schema")))
    for schema in schemas:
        for n in schema_nodes(schema):
            if q == ANTHROPIC:
                if (
                    set(n)
                    & {
                        "oneOf",
                        "not",
                        "minimum",
                        "maximum",
                        "exclusiveMinimum",
                        "exclusiveMaximum",
                        "multipleOf",
                        "minLength",
                        "maxLength",
                    }
                    or n.get("minItems", 0) > 1
                ):
                    return "Unsupported schema keyword"
            elif n.get("type") == "object" and (
                n.get("additionalProperties") is not False
                or set(n.get("properties", {})) - set(n.get("required", []))
            ):
                return "Strict schema requires all properties and additionalProperties=false"
    return None


def decorate(q, response, body, spec):
    """Only return optional response fields when the client requested them."""
    search = spec.get("search")
    url = "https://example.com/"
    tool_types = {
        k for t in body.get("tools") or [] for k in (t.get("type", ""), *t.keys())
    }
    if any(
        "code_execution" in k or k in ("codeExecution", "code_interpreter")
        for k in tool_types
    ):
        if q == ANTHROPIC:
            response["content"].insert(
                0,
                {
                    "type": "server_tool_use",
                    "id": "srv_code",
                    "name": "code_execution",
                    "input": {"code": "print(2+2)"},
                },
            )
        elif q == GEMINI:
            response["candidates"][0]["content"]["parts"].append(
                {"codeExecutionResult": {"outcome": "OUTCOME_OK", "output": "4"}}
            )
        elif q == RESPONSES:
            response["output"].append(
                {
                    "type": "code_interpreter_call",
                    "id": "ci_test",
                    "status": "completed",
                    "code": "print(2+2)",
                }
            )
    if q == ANTHROPIC:
        blocks = response["content"]
        if search or spec.get("search_error"):
            name = (
                "web_fetch"
                if any(k.startswith("web_fetch") for k in tool_types)
                else "web_search"
            )
            result = (
                {
                    "type": name + "_tool_result_error",
                    "error_code": spec["search_error"],
                }
                if spec.get("search_error")
                else {"type": "web_fetch_result", "url": url}
                if name == "web_fetch"
                else [{"type": "web_search_result", "title": "Report", "url": url}]
            )
            blocks[:0] = [
                {
                    "type": "server_tool_use",
                    "id": "srv_1",
                    "name": name,
                    "input": {"query": "report"},
                },
                {
                    "type": name + "_tool_result",
                    "tool_use_id": "srv_1",
                    "content": result,
                },
            ]
            for block in blocks:
                if block["type"] == "text":
                    block["citations"] = [
                        {
                            "type": "web_search_result_location",
                            "url": url,
                            "title": "Report",
                            "cited_text": block["text"],
                        }
                    ]
        if spec.get("finish") == "pause":
            response["stop_reason"] = "pause_turn"
        if spec.get("refusal"):
            response["stop_reason"] = "refusal"
    if q == CHAT:
        c = response["choices"][0]
        msg = c["message"]
        if msg.get("reasoning_content") and msg.get("tool_calls"):
            msg["tool_calls"][0]["extra_content"] = {
                "google": {"thought_signature": "sig_" + response["id"]}
            }
        if search:
            msg["annotations"] = [
                {
                    "type": "url_citation",
                    "url_citation": {
                        "start_index": 0,
                        "end_index": len(msg["content"]),
                        "url": url,
                        "title": "Report",
                    },
                }
            ]
        if spec.get("refusal"):
            msg["refusal"] = spec["refusal"]
        if body.get("logprobs"):
            c["logprobs"] = {
                "content": [
                    {
                        "token": "Hello",
                        "logprob": -0.1,
                        "bytes": [72],
                        "top_logprobs": [],
                    }
                ]
            }
        if body.get("prediction"):
            response["usage"]["completion_tokens_details"] = {
                "accepted_prediction_tokens": 1,
                "rejected_prediction_tokens": 0,
            }
    if q == RESPONSES:
        if spec.get("refusal"):
            response["output"].append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "refusal", "refusal": spec["refusal"]}],
                }
            )
        if search:
            response["output"].insert(
                0,
                {
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "query": "report",
                        "sources": [{"type": "url", "url": url}],
                    },
                },
            )
            for part in response["output"]:
                if part["type"] == "message":
                    part["content"][0]["annotations"] = [
                        {
                            "type": "url_citation",
                            "url": url,
                            "title": "Report",
                            "start_index": 0,
                            "end_index": len(part["content"][0]["text"]),
                        }
                    ]
        if body.get("background"):
            response["status"] = "queued"
    if q == GEMINI:
        c = response["candidates"][0]
        if search:
            if "urlContext" in tool_types:
                c["urlContextMetadata"] = {
                    "urlMetadata": [
                        {
                            "retrievedUrl": url,
                            "urlRetrievalStatus": "URL_RETRIEVAL_STATUS_SUCCESS",
                        }
                    ]
                }
            else:
                c["groundingMetadata"] = {
                    "webSearchQueries": ["report"],
                    "groundingChunks": [{"web": {"uri": url, "title": "Report"}}],
                    "groundingSupports": [
                        {
                            "segment": {"startIndex": 0, "endIndex": 1},
                            "groundingChunkIndices": [0],
                        }
                    ],
                }
            if at(body, "toolConfig.includeServerSideToolInvocations"):
                c["content"]["parts"][:0] = [
                    {"toolCall": {"toolType": "GOOGLE_SEARCH_WEB"}},
                    {"toolResponse": {"toolType": "GOOGLE_SEARCH_WEB"}},
                ]
        if body.get("safetySettings"):
            c["safetyRatings"] = [
                {"category": v["category"], "probability": "NEGLIGIBLE"}
                for v in body["safetySettings"]
            ]
        if body.get("serviceTier"):
            response["usageMetadata"]["serviceTier"] = body["serviceTier"]
        if spec.get("thinking"):
            tokens = max(1, len(spec["thinking"]) // 4)
            response["usageMetadata"]["thoughtsTokenCount"] = tokens
            response["usageMetadata"]["totalTokenCount"] += tokens
    if q in (CHAT, GEMINI):
        key = "choices" if q == CHAT else "candidates"
        count = (
            body.get("n", 1)
            if q == CHAT
            else at(body, "generationConfig.candidateCount") or 1
        )
        response[key] = [
            dict(deepcopy(response[key][0]), index=i)
            for i in range(min(8, max(1, count)))
        ]
    return response
