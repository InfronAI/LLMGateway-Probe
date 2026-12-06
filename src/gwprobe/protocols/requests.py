"""Translate a semantic probe into a protocol-specific request body."""

from copy import deepcopy

from gwprobe.catalog.loader import merge

CHAT, ANTHROPIC, RESPONSES, GEMINI = (
    "openai_chat",
    "anthropic_messages",
    "openai_responses",
    "gemini_generate",
)


def fields(source, names):
    return {k: source[k] for k in names if k in source}


def tools_for(q, tools):
    declarations = []
    for tool in tools:
        definition = {"name": tool["name"]}
        if tool.get("description"):
            definition["description"] = tool["description"]
        schema_key = {ANTHROPIC: "input_schema", GEMINI: "parametersJsonSchema"}.get(
            q, "parameters"
        )
        definition[schema_key] = tool["parameters"]
        if q != GEMINI and "strict" in tool:
            definition["strict"] = tool["strict"]
        if q == CHAT:
            definition = {"type": "function", "function": definition}
        elif q == RESPONSES:
            definition = {"type": "function", **definition}
        declarations.append(definition)
    return (
        [{"functionDeclarations": declarations}]
        if q == GEMINI and declarations
        else declarations
    )


def openai(q, req, model, messages):
    responses = q == RESPONSES
    body = {"model": model}
    if responses:
        if req.get("responses_typed"):
            messages = [
                {
                    "type": "message",
                    "role": m["role"],
                    "content": [
                        {
                            "type": "output_text"
                            if m["role"] == "assistant"
                            else "input_text",
                            "text": m["content"],
                        }
                    ],
                }
                for m in messages
            ]
        body["input"] = messages
        if req.get("system"):
            body["instructions"] = req["system"]
    else:
        body["messages"] = (
            [{"role": "system", "content": req["system"]}] if req.get("system") else []
        ) + messages
        body.update(
            fields(req, ("stop", "presence_penalty", "frequency_penalty", "seed"))
        )
    if "max_tokens" in req:
        body[
            "max_output_tokens"
            if responses
            else req.get("max_tokens_field", "max_completion_tokens")
        ] = req["max_tokens"]
    body.update(fields(req, ("parallel_tool_calls", "temperature", "top_p")))
    if choice := req.get("tool_choice"):
        if isinstance(choice, dict):
            choice = {
                "type": "function",
                **(
                    {"name": choice["name"]}
                    if responses
                    else {"function": {"name": choice["name"]}}
                ),
            }
        body["tool_choice"] = choice
    if rf := req.get("response_format"):
        fmt = {
            "name": rf["name"],
            "schema": rf["schema"],
            "strict": rf.get("strict", True),
        }
        if responses:
            body["text"] = {"format": {"type": "json_schema", **fmt}}
        else:
            body["response_format"] = {"type": "json_schema", "json_schema": fmt}
    r = req.get("reasoning", {})
    effort = "none" if r.get("mode") == "off" else r.get("effort")
    if responses:
        reasoning = ({"effort": effort} if effort else {}) | (
            {"summary": "auto"} if r.get("summary") else {}
        )
        if reasoning:
            body["reasoning"] = reasoning
    elif effort:
        body["reasoning_effort"] = effort
    if req.get("stream"):
        body["stream"] = True
        if not responses and req.get("include_usage"):
            body["stream_options"] = {"include_usage": True}
    return body


def anthropic(req, model, messages, system):
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": req.get("max_tokens", 1024),
    }
    if system:
        body["system"] = (
            [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            if req.get("cache_system")
            else system
        )
    choice = req.get("tool_choice")
    tc = {}
    if choice:
        tc = (
            {"type": "tool", "name": choice["name"]}
            if isinstance(choice, dict)
            else {"type": {"required": "any"}.get(choice, choice)}
        )
    if req.get("parallel_tool_calls") is False and tc.get("type") != "none":
        tc.setdefault("type", "auto")
        tc["disable_parallel_tool_use"] = True
    if tc:
        body["tool_choice"] = tc
    config = {}
    if rf := req.get("response_format"):
        config["format"] = {"type": "json_schema", "schema": rf["schema"]}
    if r := req.get("reasoning"):
        if r.get("mode") == "off":
            body["thinking"] = {"type": "disabled"}
        else:
            if r.get("budget"):
                body["thinking"] = {"type": "enabled", "budget_tokens": r["budget"]}
            elif r.get("effort") or r.get("mode") == "on":
                body["thinking"] = {"type": "adaptive"}
            if r.get("effort"):
                config["effort"] = r["effort"]
    if config:
        body["output_config"] = config
    if "stop" in req:
        body["stop_sequences"] = req["stop"]
    if req.get("stream"):
        body["stream"] = True
    return body | fields(req, ("temperature", "top_p", "top_k"))


def gemini(req, messages, system):
    body = {
        "contents": [
            {
                "role": "model" if m["role"] == "assistant" else "user",
                "parts": [{"text": m["content"]}],
            }
            for m in messages
        ]
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if choice := req.get("tool_choice"):
        cfg = (
            {"mode": "ANY", "allowedFunctionNames": [choice["name"]]}
            if isinstance(choice, dict)
            else {"mode": {"required": "ANY", "auto": "AUTO", "none": "NONE"}[choice]}
        )
        body["toolConfig"] = {"functionCallingConfig": cfg}
    keys = {
        "max_tokens": "maxOutputTokens",
        "temperature": "temperature",
        "top_p": "topP",
        "top_k": "topK",
        "presence_penalty": "presencePenalty",
        "frequency_penalty": "frequencyPenalty",
        "seed": "seed",
        "stop": "stopSequences",
    }
    gc = {dest: req[src] for src, dest in keys.items() if src in req}
    if rf := req.get("response_format"):
        gc.update(responseMimeType="application/json", responseJsonSchema=rf["schema"])
    if r := req.get("reasoning"):
        tc = {}
        if r.get("mode") == "off":
            tc["thinkingBudget"] = 0
        else:
            if r.get("budget"):
                tc["thinkingBudget"] = r["budget"]
            elif effort := r.get("effort"):
                tc["thinkingLevel"] = (
                    effort.upper()
                    if effort in ("minimal", "low", "medium", "high", "xhigh")
                    else effort
                )
            if tc or r.get("summary") or r.get("mode") == "on":
                tc["includeThoughts"] = True
        if tc:
            gc["thinkingConfig"] = tc
    if gc:
        body["generationConfig"] = gc
    if req.get("stream"):
        body["__stream"] = True
    return body


def attach(q, body, attachments):
    messages = body.get({RESPONSES: "input", GEMINI: "contents"}.get(q, "messages"), [])
    m = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    if not m or not attachments:
        return
    pieces = []
    for a in attachments:
        mime, data, url = a["media_type"], a.get("data"), a.get("url")
        uri = url or f"data:{mime};base64,{data}"
        filename = a.get("name", "doc.pdf")
        image = a["kind"] == "image"
        if q == GEMINI:
            pieces.append(
                {"fileData": {"mimeType": mime, "fileUri": url}}
                if url
                else {"inlineData": {"mimeType": mime, "data": data}}
            )
        elif q == ANTHROPIC:
            source = (
                {"type": "url", "url": url}
                if url
                else {"type": "base64", "media_type": mime, "data": data}
            )
            pieces.append({"type": a["kind"], "source": source})
        elif q == CHAT:
            file = {
                "filename": filename,
                **({"file_data": uri} if data else {"file_url": url}),
            }
            pieces.append(
                {"type": "image_url", "image_url": {"url": uri}}
                if image
                else {"type": "file", "file": file}
            )
        else:
            file = (
                {"filename": filename, "file_data": uri} if data else {"file_url": url}
            )
            pieces.append(
                {"type": "input_image", "image_url": uri}
                if image
                else {"type": "input_file", **file}
            )
    if q == GEMINI:
        m["parts"].extend(pieces)
    else:
        content = m["content"]
        if isinstance(content, str):
            content = [
                {"type": "input_text" if q == RESPONSES else "text", "text": content}
            ]
        m["content"] = pieces + content if q == ANTHROPIC else content + pieces


def render(probe, protocol, model):
    req = probe["request"]
    if "raw" in probe:
        body = {**deepcopy(probe["raw"]["body"]), "model": model}
    else:
        messages = [fields(m, ("role", "content")) for m in req.get("messages", [])]
        if protocol in (CHAT, RESPONSES):
            body = openai(protocol, req, model, messages)
        else:
            system = "\n\n".join(
                filter(
                    None,
                    [
                        req.get("system"),
                        *(
                            m["content"]
                            for m in messages
                            if m["role"] in ("system", "developer")
                        ),
                    ],
                )
            )
            messages = [m for m in messages if m["role"] in ("user", "assistant")]
            body = (
                anthropic(req, model, messages, system)
                if protocol == ANTHROPIC
                else gemini(req, messages, system)
            )
        tools = tools_for(protocol, req.get("tools", [])) + req.get(
            "raw_tools", {}
        ).get(protocol, [])
        if tools:
            body["tools"] = tools
        attach(protocol, body, req.get("attachments"))
    body = merge(body, probe.get("extra", {}).get(protocol, {}), True)
    for key in probe.get("omit", {}).get(protocol, []):
        body.pop(key, None)
    return body
