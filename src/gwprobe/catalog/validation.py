"""Validate cross references between installed probes, capabilities and profiles."""

import re
from fnmatch import fnmatchcase

from gwprobe.analysis.identity import OPS
from gwprobe.catalog.presets import DIAGNOSTICS, PRESETS
from gwprobe.storage import DATA, PROTOCOLS


def lint(c):
    issues, produced = [], set()
    if c.probes_dir.resolve() == (DATA / "catalog/probes").resolve():
        for name, rule in PRESETS.items():
            if set(rule.get("protocols", [])) - set(PROTOCOLS):
                issues.append(("error", name, "unknown preset protocol"))
            for key in rule.get("probes", []):
                if key not in c.probes and not (
                    key.startswith("ID-") and "identity" not in c.packs
                ):
                    issues.append(("error", name, "unknown preset probe " + key))
            if "pattern" in rule:
                try:
                    re.compile(rule["pattern"])
                except (re.error, TypeError):
                    issues.append(("error", name, "invalid preset pattern"))
        for question, group in DIAGNOSTICS.items():
            for pattern in group["probes"]:
                if (
                    pattern.startswith("ID-")
                    and "identity" not in c.packs
                    or pattern.startswith("LIM-")
                    and "boundaries" not in c.packs
                ):
                    continue
                if not any(fnmatchcase(key, pattern) for key in c.probes):
                    issues.append(
                        ("error", question, "unknown diagnostic selector " + pattern)
                    )
    for p in c.probes.values():
        if fields := p.get("compare_fields"):
            if (
                not isinstance(fields, dict)
                or set(fields) != set(p["protocols"])
                or "baseline_diff" not in p["oracle"]
            ):
                issues.append(
                    (
                        "error",
                        p["id"],
                        "compare_fields needs baseline_diff and a field list for every protocol",
                    )
                )
            elif any(
                not isinstance(paths, list)
                or not paths
                or any(
                    not isinstance(path, str)
                    or not re.fullmatch(r"[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*", path)
                    for path in paths
                )
                for paths in fields.values()
            ):
                issues.append(("error", p["id"], "invalid response field path"))
        cap = p.get("capability", [])
        for k in [cap] if isinstance(cap, str) else cap:
            if k not in c.capabilities:
                issues.append(("error", p["id"], "unknown capability " + k))
        produced.update(s["id"] for s in p.get("signals", []))
        if l := p.get("limit"):
            produced.add("limit." + l.get("signal", p["id"]))
            if p["cost"] == "zero":
                issues.append(("warn", p["id"], "limit search sends multiple requests"))
        elif "expect_limit" in p:
            issues.append(("error", p["id"], "expect_limit without limit"))
        if "compare" in p and p["compare"].get("against") not in c.probes:
            issues.append(("error", p["id"], "missing comparison probe"))
    for k in c.links.keys() - c.capabilities.keys():
        issues.append(("error", k, "unknown capability link"))
    for k, cap in c.capabilities.items():
        for pat in cap.get("probes", []) + c.links.get(k, []):
            if not any(fnmatchcase(key, pat) for key in c.probes):
                issues.append(("error", k, "unknown probe " + pat))
    if "anchor.tok.base" in produced:
        for k in tuple(produced):
            if re.fullmatch(r"anchor\.tok\.[\w-]+", k) and not k.endswith(".base"):
                produced.update(
                    "anchor.tok_delta." + p + k.split(".")[-1]
                    for p in ("", *(q + "." for q in PROTOCOLS))
                )
    for pr in c.profiles.values():
        for rule in pr["rules"]:
            if rule.get("op") not in set(OPS) | {"present", "absent"} | set(
                c.operators
            ):
                issues.append(("error", pr["id"], "unknown profile operator"))
            if rule.get("op") == "regex":
                try:
                    re.compile(rule.get("value"))
                except (re.error, TypeError):
                    issues.append(("error", pr["id"], "invalid regex"))
            k = rule["signal"]
            if re.match(
                r"^(\*|openai_chat|openai_responses|anthropic_messages|gemini_generate)\.(hdr|resp|err|stream)\.",
                k,
            ):
                continue
            if (
                k not in produced
                and re.sub(r"\.(bounded|reject_message)$", "", k) not in produced
            ):
                issues.append(("warn", pr["id"], "no probe supplies " + k))
    return issues
