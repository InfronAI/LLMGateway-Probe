"""Shared probe selections for the CLI and web console."""

import re
from fnmatch import fnmatchcase

from gwprobe.storage import DATA, PROTOCOLS, yaml_read

_catalog = yaml_read(DATA / "catalog/presets.yaml")
PRESETS = _catalog["presets"]
SCOPE_PATTERNS = {
    name: re.compile(pattern) for name, pattern in _catalog["scope_patterns"].items()
}
DIAGNOSTICS = yaml_read(DATA / "catalog/diagnostics.yaml")


def diagnostic_questions(probe_id):
    return [
        key
        for key, rule in DIAGNOSTICS.items()
        if any(fnmatchcase(probe_id, pattern) for pattern in rule["probes"])
    ]


def question_coverage(probes):
    for key, rule in DIAGNOSTICS.items():
        selected = [
            p
            for p in probes
            if any(fnmatchcase(p["id"], pattern) for pattern in rule["probes"])
        ]
        yield {
            "id": key,
            "title": rule["title"],
            "probes": [p["id"] for p in selected],
            "by_protocol": {
                q: sum(q in p["protocols"] for p in selected) for q in PROTOCOLS
            },
        }


def matches(name, probe):
    if name not in PRESETS:
        raise ValueError(f"Unknown preset: {name}")
    key, pack = probe["id"], probe.get("pack")
    rule = PRESETS[name]
    if "probes" in rule:
        return key in rule["probes"]
    if "pattern" in rule:
        return bool(re.match(rule["pattern"], key))
    scope = probe.get("scope")
    platform = (
        scope == "platform"
        or scope not in ("edge", "protocol")
        and bool(SCOPE_PATTERNS["platform"].match(key))
    )
    if name == "platform":
        return platform
    if name in ("compatibility", "compatibility-full"):
        if (
            probe.get("mock_only")
            or platform
            or key.startswith(("K-", "KR-"))
            or pack == "auto"
        ):
            return False
        if name == "compatibility-full":
            return (
                pack != "identity"
                and probe["cost"] != "high"
                and not probe.get("limit")
            )
        edge = (
            scope == "edge"
            or scope != "protocol"
            and (
                SCOPE_PATTERNS["edge"].match(key)
                or any(probe.get(k) for k in ("limit", "classify", "compare"))
            )
        )
        return not edge
    if name == "diagnosis":
        return bool(diagnostic_questions(key))
    return {
        "billing": key.startswith("H"),
        "identity": key.startswith("ID-"),
        "boundaries": bool(probe.get("limit") or key.startswith("LIM-")),
        "fields": pack == "auto",
        "all": True,
    }[name]


def selfcheck_measurement(preset=None):
    label = PRESETS.get(preset, {}).get("title")
    return {"source": "mock", "title": "本地自检" + (" · " + label if label else "")}
