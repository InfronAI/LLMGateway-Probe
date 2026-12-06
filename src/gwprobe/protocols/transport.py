"""HTTP capture with credential redaction and incremental SSE arrival times."""

import http.client
import json
import re
import socket
import time
from urllib.parse import quote, urlsplit

from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES
from gwprobe.protocols.responses import parse, parse_stream, sse_frames
from gwprobe.storage import json_text

MAX_BYTES = 16 * 1024 * 1024
INVALID_KEY = "sk-gwprobe-invalid-key-0000000000"
SECRET = {
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-goog-api-key",
    "api-key",
    "cookie",
    "set-cookie",
}


def redact(headers):
    return {
        k.lower(): (
            "***"
            if k.lower() in SECRET
            or re.search(r"token|secret", k, re.I)
            and not re.search("tokens", k, re.I)
            else v
        )
        for k, v in headers.items()
    }


def exchange(target, protocol, body, probe):
    stream = bool(body.get("stream") or body.get("__stream"))
    model = str(body.get("model", target.get("models", {}).get(protocol, "")))
    path = {
        CHAT: "/v1/chat/completions",
        RESPONSES: "/v1/responses",
        ANTHROPIC: "/v1/messages",
        GEMINI: "/v1beta/models/{model}:"
        + ("streamGenerateContent?alt=sse" if stream else "generateContent"),
    }[protocol]
    base = target.get("paths", {}).get(protocol, path)
    http_spec = probe.get("http") or {}
    raw = probe.get("raw") or {}
    path = http_spec.get("path") or probe.get("path", {}).get(protocol)
    if not path and "?" in raw.get("path", ""):
        path = "+?" + raw["path"].split("?", 1)[1]
    path = base + path[1:] if path and path.startswith("+") else path or base
    url = (
        target["base_url"].rstrip("/")
        + "/"
        + path.lstrip("/").replace("{model}", quote(model, safe=""))
    )
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
        raise ValueError(
            "Expected an HTTP or HTTPS target URL without embedded credentials"
        )
    key = INVALID_KEY if probe.get("auth") == "invalid" else target.get("api_key") or ""
    auth = (
        {
            "x-api-key": key,
            "anthropic-version": target.get("anthropic_version", "2023-06-01"),
        }
        if protocol == ANTHROPIC
        else {"x-goog-api-key": key}
        if protocol == GEMINI
        else {"authorization": "Bearer " + key}
    )
    headers = {
        "content-type": "application/json",
        "accept": "text/event-stream" if stream else "application/json",
    }
    if not http_spec.get("no_auth"):
        headers.update(auth)
    headers.update(
        {
            k.lower(): v
            for k, v in raw.get("headers", {}).items()
            if k.lower()
            not in SECRET | {"host", "content-length", "connection", "accept-encoding"}
            and not k.lower().startswith("x-stainless-")
            and v != "***"
        }
    )
    for more in (
        target.get("headers", {}),
        http_spec.get("headers", {}),
        probe.get("headers", {}).get(protocol, {}),
    ):
        headers.update({k.lower(): v for k, v in more.items()})
    headers = {k: str(v) for k, v in headers.items() if v != "__delete__"}
    wire = {k: v for k, v in body.items() if k != "__stream"}
    method = http_spec.get("method", "GET") if http_spec else "POST"
    payload = (
        json_text(wire).encode()
        if method not in ("GET", "DELETE", "OPTIONS")
        and (not http_spec or "body" in http_spec)
        else None
    )
    result = {
        "url": url,
        "method": method,
        "request_headers": redact(headers),
        "request_body": wire,
        "headers": {},
        "status": 0,
        "raw": "",
    }
    start = time.monotonic()

    def elapsed():
        return (time.monotonic() - start) * 1000

    cls = (
        http.client.HTTPSConnection
        if parsed.scheme == "https"
        else http.client.HTTPConnection
    )
    conn = cls(
        parsed.hostname, parsed.port, timeout=target.get("timeout_ms", 120000) / 1000
    )
    try:
        conn.request(
            method,
            parsed.path + ("?" + parsed.query if parsed.query else ""),
            body=payload,
            headers=headers,
        )
        res = conn.getresponse()
        result.update(
            status=res.status, headers=redact(dict(res.getheaders())), ttfb_ms=elapsed()
        )
        if "text/event-stream" in res.getheader("content-type", ""):
            events, lines, frame, total = [], [], [], 0
            while True:
                line = res.readline(MAX_BYTES - total + 1)
                if not line:
                    break
                total += len(line)
                if total > MAX_BYTES:
                    raise ValueError("response exceeded byte limit")
                lines.append(line)
                frame.append(line)
                if not line.strip(b"\r\n"):
                    events.extend(
                        {**e, "t_ms": elapsed()}
                        for e in sse_frames(b"".join(frame).decode("utf-8", "replace"))
                    )
                    frame = []
                if len(events) > 50000:
                    raise ValueError("stream exceeded event limit")
            if frame:
                events.extend(
                    {**e, "t_ms": elapsed()}
                    for e in sse_frames(b"".join(frame).decode("utf-8", "replace"))
                )
            result.update(events=events, raw=b"".join(lines).decode("utf-8", "replace"))
            ir = parse_stream(protocol, res.status, events)
        else:
            data = res.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("response exceeded byte limit")
            result["raw"] = data.decode("utf-8", "replace")
            try:
                result["json"] = json.loads(result["raw"])
            except ValueError:
                pass
            ir = parse(protocol, res.status, result.get("json", result["raw"]))
        if (
            http_spec
            and 200 <= res.status < 300
            and not isinstance((result.get("json") or {}), dict)
        ):
            ir["ok"] = True
    except (OSError, http.client.HTTPException, ValueError, socket.timeout) as e:
        result.update(status=0, error=str(e))
        ir = parse(protocol, 0, str(e))
    finally:
        conn.close()
    result["latency_ms"] = elapsed()
    return {"exchange": result, "ir": ir}
