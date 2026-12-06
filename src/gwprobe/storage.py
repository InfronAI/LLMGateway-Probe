"""Catalog locations, YAML 1.2 input and atomic report persistence."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

import yaml

PACKAGE = Path(__file__).resolve().parent
DATA = PACKAGE / "data" if (PACKAGE / "data/catalog").is_dir() else PACKAGE.parents[1]
PROTOCOLS = ("openai_chat", "anthropic_messages", "openai_responses", "gemini_generate")


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """Match YAML core semantics used by the original catalog (not YAML 1.1)."""


Loader.yaml_implicit_resolvers = {
    k: [
        (tag, pattern)
        for tag, pattern in entries
        if tag
        not in {
            "tag:yaml.org,2002:bool",
            "tag:yaml.org,2002:timestamp",
            "tag:yaml.org,2002:int",
        }
    ]
    for k, entries in Loader.yaml_implicit_resolvers.items()
}
Loader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$", re.I), list("tTfF")
)
Loader.add_implicit_resolver(
    "tag:yaml.org,2002:int",
    re.compile(r"^[-+]?(?:[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$"),
    list("-+0123456789"),
)
Loader.add_constructor(
    "tag:yaml.org,2002:int",
    lambda loader, node: int(
        node.value, 0 if "x" in node.value or "o" in node.value else 10
    ),
)


def yaml_read(path):
    with Path(path).open(encoding="utf-8") as f:
        return yaml.load(f, Loader=Loader)


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def atomic_text(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, encoding="utf-8", delete=False
    ) as f:
        temp = Path(f.name)
        try:
            f.write(content)
            f.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def read_results(path):
    path = Path(path)
    return json.loads(
        (path / "results.json" if path.is_dir() else path).read_text(encoding="utf-8")
    )


def targets(path):
    raw = yaml_read(path) if Path(path).is_file() else {"targets": {}}
    if not isinstance(raw, dict) or not isinstance(raw.get("targets"), dict):
        raise ValueError(f"{path}: expected a targets mapping")
    output = {}
    for name, target in raw["targets"].items():
        if not isinstance(target, dict) or not isinstance(target.get("base_url"), str):
            raise ValueError(f"{name}: base_url is required")
        output[name] = {
            **target,
            "name": name,
            "api_key": target.get("api_key")
            or os.getenv(target.get("api_key_env", "")),
            "protocols": target.get("protocols", list(target.get("models", {}))),
        }
    return output


def env_values(path):
    values = {}
    if Path(path).is_file():
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][\w]*)\s*=\s*(.*)$", line)
            if match:
                name, value = match.groups()
                if (
                    value.startswith(('"', "'"))
                    and len(value) > 1
                    and value[-1] == value[0]
                ):
                    value = value[1:-1]
                else:
                    value = value.split("#", 1)[0].strip()
                values[name] = value
    return values


def load_env(path):
    for name, value in env_values(path).items():
        os.environ.setdefault(name, value)
