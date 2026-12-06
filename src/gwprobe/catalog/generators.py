"""Deterministic fixtures for schema, attachment and request-size probes."""

import base64
import math
import struct
import zlib
from copy import deepcopy


def word(index, length, prefix=""):
    letters = ""
    while True:
        index, digit = divmod(index, 26)
        letters = chr(97 + digit) + letters
        if not index:
            break
    return (prefix + letters).rjust(length, "x")[-length:] if length else ""


def png(w, h, seed=1, color=None, noise=False):
    def chunk(name, data):
        return (
            struct.pack(">I", len(data))
            + name
            + data
            + struct.pack(">I", zlib.crc32(name + data))
        )

    rgb = bytes(color or (seed & 255, seed >> 8 & 255, 0))
    if noise:
        state = seed or 1
        raw = bytearray()
        for _ in range(h):
            raw.append(0)
            for _ in range(w * 3):
                state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
                raw.append(state >> 24)
    else:
        raw = (b"\x00" + rgb * w) * h
    header = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def pdf(pages=1, text=""):
    pages = max(1, pages)
    kids = " ".join(f"{i + 3} 0 R" for i in range(pages))
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>",
    ]
    for i in range(pages):
        resources = (
            f" /Resources << /Font << /F1 {3 + pages} 0 R >> >> /Contents {4 + pages} 0 R"
            if i == 0 and text
            else ""
        )
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200]{resources} >>"
        )
    if text:
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 18 Tf 20 120 Td ({escaped}) Tj ET\n"
        objs.extend(
            [
                "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
                f"<< /Length {len(stream)} >>\nstream\n{stream}endstream",
            ]
        )
    output = "%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(output))
        output += f"{i} 0 obj\n{obj}\nendobj\n"
    xref = len(output)
    output += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n"
    output += "".join(f"{offset:010d} 00000 n \n" for offset in offsets)
    output += (
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    )
    return output.encode("latin1", errors="replace")


def b64(data):
    return base64.b64encode(data).decode("ascii")


def object_schema(name, inner):
    return {
        "type": "object",
        "properties": {name: inner},
        "required": [name],
        "additionalProperties": False,
    }


def generate(name, a):
    count = a.get("count", 0)
    if name in ("string", "unicode", "repeat"):
        if name == "repeat":
            return a.get("text", "x") * a.get("times", 1)
        return a.get("char", "a" if name == "string" else "é") * a.get("len", 10)
    if name == "text":
        size = a["tokens"] * 4 if "tokens" in a else a.get("chars", 100)
        words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet".split()
        chunks, length, i = [], 0, 0
        while length < size:
            chunk = f"{words[i % len(words)]}{i % 97} "
            chunks.append(chunk)
            length += len(chunk)
            i += 1
        return "".join(chunks)[:size]
    if name == "seq":
        return [
            f"{a.get('prefix', 'item')}{i + a.get('start', 0)}" for i in range(count)
        ]
    if name == "list":
        return [deepcopy(a.get("item")) for _ in range(count)]
    if name == "enum_values":
        return [word(i, a.get("len", 6), a.get("prefix", "")) for i in range(count)]
    if name == "enum_numbers":
        return list(range(a.get("start", 0), a.get("start", 0) + count))
    if name in ("props", "names"):
        keys = [f"{a.get('prefix', 'p')}{i}" for i in range(count)]
        return (
            keys
            if name == "names"
            else {
                k: deepcopy(a.get("schema", {"type": a.get("type", "string")}))
                for k in keys
            }
        )
    if name == "nested_schema":
        schema = a.get("leaf", {"type": "string"})
        for _ in range(a.get("depth", 1)):
            schema = object_schema(a.get("key", "c"), schema)
        return schema
    if name == "anyof_branches":
        return {
            "anyOf": [
                object_schema(f"b{i}", {"type": "string"})
                for i in range(a.get("count", 1))
            ]
        }
    if name == "tool_name":
        return word(0, a.get("len", 8), "t")
    if name == "tools":
        return [
            {
                "name": word(i, a["name_len"], "t")
                if a.get("name_len")
                else f"{a.get('prefix', 'tool_')}{i}",
                "description": "d" * a["desc_len"]
                if a.get("desc_len")
                else a.get("desc", f"Tool number {i}."),
                "parameters": deepcopy(
                    a.get("parameters", object_schema("q", {"type": "string"}))
                ),
                **({"strict": bool(a["strict"])} if "strict" in a else {}),
            }
            for i in range(count)
        ]
    if name == "messages":
        count = a.get("count", 1)
        return [
            (
                {"role": "user", "content": a.get("user", f"Message {i + 1}.")}
                if (count - i) % 2
                else {"role": "assistant", "content": a.get("assistant", "OK.")}
            )
            for i in range(count)
        ]
    if name == "png_b64":
        return b64(
            png(
                a.get("w", 8),
                a.get("h", 8),
                a.get("seed", 1),
                noise=a.get("noise", False),
            )
        )
    if name == "images":
        w, h, noise = a.get("w", 8), a.get("h", 8), a.get("noise", False)
        if "bytes_target" in a:
            w = h = max(8, int(math.sqrt(a["bytes_target"] / 3)))
            noise = True
        colors = {"red": (230, 20, 20), "green": (20, 200, 20), "blue": (20, 20, 230)}
        result = []
        for i in range(a.get("count", 1)):
            names = a.get("colors", [])
            color = names[i] if i < len(names) else a.get("color")
            result.append(
                {
                    "kind": "image",
                    "media_type": "image/png",
                    "name": f"img{i}.png",
                    "data": b64(
                        png(w, h, i + 1 + a.get("seed", 0), colors.get(color), noise)
                    ),
                }
            )
        return result
    if name in ("pdf", "pdf_b64"):
        data = b64(pdf(a.get("pages", 1), a.get("text", "")))
        return (
            data
            if name == "pdf_b64"
            else [
                {
                    "kind": "document",
                    "media_type": "application/pdf",
                    "data": data,
                    "name": "doc.pdf",
                }
            ]
        )
    if name == "concat":
        return [item for group in a.get("lists", []) for item in group]
    if name == "kv":
        return {
            f"{a.get('prefix', 'k')}{i}": a.get("number") or "v" * a.get("value_len", 4)
            for i in range(count)
        }
    if name == "div":
        return a["value"] / a.get("by", 1)
    if name == "system_blocks":
        return [
            {
                "type": "text",
                "text": f"Block {i}. {'x' * a.get('pad', 0)}".strip(),
                **(
                    {"cache_control": {"type": "ephemeral"}}
                    if a.get("cache_control", True)
                    else {}
                ),
            }
            for i in range(a.get("count", 1))
        ]
    raise ValueError(f"Unknown generator: {name}")


def expand(value, plugins=None):
    if isinstance(value, list):
        return [expand(item, plugins) for item in value]
    if isinstance(value, dict):
        fields = {k: expand(v, plugins) for k, v in value.items() if k != "$gen"}
        if "$gen" in value:
            name = value["$gen"]
            return (
                plugins[name](fields)
                if plugins and name in plugins
                else generate(name, fields)
            )
        return fields
    return value
