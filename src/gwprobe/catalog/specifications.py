"""Read machine-readable provider descriptions without importing external SDK code."""

import ast
import json
import re
from collections import defaultdict
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

from gwprobe.engine.runner import now
from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES
from gwprobe.reference.server import sample
from gwprobe.storage import DATA, atomic_text, json_text, yaml_read


def sdk_definitions(root):
    classes, aliases = {}, {}
    for file in sorted(root.rglob("*.py")):
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                classes[node.name] = node
            elif isinstance(node, (ast.AnnAssign, ast.Assign)):
                target = (
                    node.target if isinstance(node, ast.AnnAssign) else node.targets[0]
                )
                if isinstance(target, ast.Name) and node.value:
                    aliases[target.id] = node.value

    def annotation(node, seen):
        if isinstance(node, ast.Name):
            if node.id in classes:
                return {"$ref": node.id}
            if node.id in aliases and node.id not in seen:
                return annotation(aliases[node.id], seen | {node.id})
            return {
                "type": {
                    "str": "string",
                    "float": "number",
                    "int": "integer",
                    "bool": "boolean",
                    "list": "array",
                    "dict": "object",
                }.get(node.id, "string")
            }
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in classes:
                return {"$ref": node.value}
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return {
                "anyOf": [annotation(node.left, seen), annotation(node.right, seen)]
            }
        if isinstance(node, ast.Subscript):
            kind = ast.unparse(node.value).split(".")[-1]
            children = (
                node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            )
            if kind == "Literal":
                return {
                    "enum": [n.value for n in children if isinstance(n, ast.Constant)]
                }
            if kind in ("Sequence", "List", "list", "Iterable", "Array", "Collection"):
                return {"type": "array", "items": annotation(children[0], seen)}
            if kind == "Union":
                return {"anyOf": [annotation(n, seen) for n in children]}
            if kind in ("Required", "NotRequired", "Annotated", "Optional"):
                return annotation(children[0], seen)
            if kind in ("dict", "Dict", "Mapping"):
                return {"type": "object"}
        return {"type": "string"}

    result = {}
    for name, node in classes.items():
        props = {
            n.target.id: annotation(n.annotation, set())
            for n in node.body
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
        }
        bases = [
            {"$ref": base.id}
            for base in node.bases
            if isinstance(base, ast.Name) and base.id in classes
        ]
        result[name] = {
            "type": "object",
            "properties": props,
            **({"allOf": bases} if bases else {}),
        }
    result.update(
        {
            name: annotation(node, {name})
            for name, node in aliases.items()
            if name not in result
        }
    )
    return result


def leaves(schemas, root, owner):
    def walk(node, owner, path, refs):
        if not isinstance(node, dict):
            return
        if "$ref" in node:
            ref = node["$ref"].split("/")[-1]
            if ref not in refs and ref in schemas:
                yield from walk(schemas[ref], ref, path, refs | {ref})
            return
        for kind in ("oneOf", "anyOf", "allOf"):
            for child in node.get(kind, []):
                yield from walk(child, owner, path, refs)
        if "items" in node:
            yield from walk(node["items"], owner, path + (0,), refs)
        for name, child in (node.get("properties") or {}).items():
            if child.get("readOnly"):
                continue
            newpath = path + (name,)
            resolved = schemas.get(child.get("$ref", "").split("/")[-1], child)
            base = {"owner": owner, "name": name, "kind": "field", "path": newpath}
            yield {**base, "value": sample(resolved)}
            for v in resolved.get("enum", []):
                yield {
                    **base,
                    "field": name,
                    "name": str(v),
                    "kind": "enum",
                    "value": v,
                }
            yield from walk(child, owner + "." + name, newpath, refs)

    yield from walk(root, owner, (), set())


def documents(args):
    if args.gemini:
        doc = json.loads(args.gemini.read_text(encoding="utf-8"))
        schemas = doc.get("schemas", {})

        def methods(resources):
            for res in resources.values():
                yield from res.get("methods", {}).items()
                yield from methods(res.get("resources", {}))

        for name, method in methods(doc.get("resources", {})):
            request = method.get("request", {})
            if request:
                yield (
                    "gemini",
                    GEMINI,
                    name,
                    schemas,
                    request,
                    request.get("$ref", name),
                )
    if args.openai:
        doc = yaml_read(args.openai)
        schemas = doc.get("components", {}).get("schemas", {})
        for endpoint, operations in doc.get("paths", {}).items():
            method = operations.get("post") or {}
            body = method.get("requestBody", {})
            if "$ref" in body:
                body = (
                    doc.get("components", {})
                    .get("requestBodies", {})
                    .get(body["$ref"].split("/")[-1], {})
                )
            schema = body.get("content", {}).get("application/json", {}).get("schema")
            if schema:
                protocol = (
                    CHAT
                    if endpoint.endswith("/chat/completions")
                    else RESPONSES
                    if endpoint.endswith("/responses")
                    else None
                )
                yield "openai", protocol, endpoint, schemas, schema, endpoint
    for root, vendor, types in [
        (
            args.openai_sdk,
            "openai",
            (
                ("CompletionCreateParamsBase", CHAT),
                ("ResponseCreateParamsBase", RESPONSES),
            ),
        ),
        (args.anthropic_sdk, "anthropic", (("MessageCreateParamsBase", ANTHROPIC),)),
    ]:
        if root:
            schemas = sdk_definitions(root)
            for name, q in types:
                if name in schemas:
                    yield vendor, q, name, schemas, {"$ref": name}, name


def wire_patch(path, value):
    for key in reversed(path):
        value = [value] if isinstance(key, int) else {key: value}
    return value


def supplementary_probes(args, dest):
    def write(name, prefix, q, items):
        if not items:
            return
        recipe = {
            "id": prefix + "-" + chr(36) + "{key}",
            "group": "AUTO",
            "title": "Field acceptance",
            "cost": "low",
            "oracle": ["baseline_diff"],
            "protocols": [q],
            "request": {
                "messages": [
                    {"role": "user", "content": "Reply with the single word OK."}
                ],
                "max_tokens": 16,
            },
            "expand": items,
        }
        atomic_text(
            dest / "probes" / (name + ".yaml"),
            yaml.safe_dump(recipe, allow_unicode=True, sort_keys=False),
        )

    def tools(filename, prefix, q, declarations):
        items = [
            {
                "key": key.replace("_", "-"),
                "override": {
                    "title": q + " tool " + key,
                    "request": {"raw_tools": {q: [value]}},
                },
            }
            for key, value in sorted(declarations.items())
        ]
        write(filename, "AUTO-tool-" + prefix, q, items)

    def branches(node, schemas, seen):
        if "$ref" in node:
            name = node["$ref"]
            if name in schemas and name not in seen:
                yield from branches(schemas[name], schemas, seen | {name})
        elif "anyOf" in node:
            for sub in node["anyOf"]:
                yield from branches(sub, schemas, seen)
        else:
            yield node

    if args.gemini:
        schemas = json.loads(args.gemini.read_text(encoding="utf-8")).get("schemas", {})
        tools(
            "gemini-tools",
            "gem",
            GEMINI,
            {
                k: {k: {}}
                for k in schemas.get("Tool", {}).get("properties", {})
                if k != "functionDeclarations"
            },
        )
    for root, q, alias, filename, prefix in (
        (args.openai_sdk, RESPONSES, "ToolParam", "openai-tools", "oai-resp"),
        (args.anthropic_sdk, ANTHROPIC, "BetaToolUnionParam", "anthropic-tools", "ant"),
    ):
        if not root:
            continue
        schemas = sdk_definitions(root)
        decls = {}
        for node in branches(schemas.get(alias, {}), schemas, set()):
            props = node.get("properties", {})
            for kind in props.get("type", {}).get("enum", []):
                if kind == "function":
                    continue
                declared = {
                    k: sample(v)
                    for k, v in props.items()
                    if k
                    in (
                        "name",
                        "vector_store_ids",
                        "environment",
                        "container",
                        "display_width_px",
                        "display_height_px",
                    )
                }
                decls[kind] = {**declared, "type": kind}
        tools(filename, prefix, q, decls)
        if q == ANTHROPIC:
            names = {
                str(value)
                for variant in branches(
                    schemas.get("AnthropicBetaParam", {}), schemas, set()
                )
                for value in variant.get("enum", [])
            }
            items = [
                {
                    "key": "header-anthropic-beta-" + v,
                    "override": {
                        "title": "anthropic-beta " + v,
                        "headers": {q: {"anthropic-beta": v}},
                    },
                }
                for v in sorted(names)
            ]
            write("anthropic-beta-headers", "AUTO-ant-beta", q, items)


def specs_command(c, args):
    generated = args.command == "spec-gen"
    rows, groups = {}, defaultdict(list)
    for vendor, q, surface, schemas, node, owner in documents(args):
        for leaf in leaves(schemas, node, owner):
            if generated and (
                q is None
                or q == GEMINI
                and surface not in ("generateContent", "streamGenerateContent")
            ):
                continue
            token = (
                leaf["field"] + "=" + leaf["name"]
                if leaf["kind"] == "enum"
                else leaf["name"]
            )
            key = vendor + "|" + leaf["owner"] + "." + token
            row = {**leaf, "key": key, "vendor": vendor, "surfaces": [surface]}
            if key in rows:
                if surface not in rows[key]["surfaces"]:
                    rows[key]["surfaces"].append(surface)
            else:
                rows[key] = row
            if generated:
                sdk = surface in (
                    "CompletionCreateParamsBase",
                    "ResponseCreateParamsBase",
                )
                groups[q, sdk].append(row)
    if not rows:
        raise ValueError("No request fields found in the supplied specifications")
    if generated:
        dest = args.out or DATA / "catalog/packs/auto"
        atomic_text(
            dest / "pack.yaml",
            yaml.safe_dump(
                {
                    "name": "auto",
                    "vendor": "generic",
                    "description": "Generated request acceptance probes",
                }
            ),
        )
        for (q, sdk), group in groups.items():
            prefix = {
                GEMINI: "gem",
                CHAT: "oai-sdk-chat" if sdk else "oai-chat",
                RESPONSES: "oai-sdk-resp" if sdk else "oai-resp",
                ANTHROPIC: "ant",
            }[q]
            seen, items = set(), []
            for r in group:
                if r["key"] in seen:
                    continue
                seen.add(r["key"])
                slug = re.sub(
                    "[^a-z0-9]+", "-", r["key"].split("|", 1)[1].lower()
                ).strip("-")
                if any(i["key"] == slug for i in items):
                    slug += f"-{len(items)}"
                patch = wire_patch(r["path"], r["value"])
                items.append(
                    {
                        "key": slug,
                        "override": {
                            "covers": [r["key"]],
                            "title": f"{q} {r['key']}",
                            "extra": {q: patch},
                        },
                    }
                )
            probe = {
                "id": "AUTO-" + prefix + "-" + chr(36) + "{key}",
                "group": "AUTO",
                "title": "Field acceptance",
                "protocols": [q],
                "cost": "low",
                "oracle": ["baseline_diff"],
                "request": {
                    "messages": [
                        {"role": "user", "content": "Reply with the single word OK."}
                    ],
                    "max_tokens": 16,
                },
                "expand": items,
            }
            filename = {
                GEMINI: "gemini-generate",
                CHAT: "openai-sdk-chat" if sdk else "openai-chat",
                RESPONSES: "openai-sdk-responses" if sdk else "openai-responses",
                ANTHROPIC: "anthropic-messages",
            }[q]
            atomic_text(
                dest / "probes" / (filename + ".yaml"),
                yaml.safe_dump(probe, allow_unicode=True, sort_keys=False),
            )
        supplementary_probes(args, dest)
        return 0
    covers = {key for p in c.probes.values() for key in p.get("covers", [])}
    corpus = "\n".join(json_text(p) for p in c.probes.values())
    ignore = [
        *yaml_read(DATA / "specs/ignore.yaml").get("ignore", []),
        {"field": "model", "reason": "SDK model name literal"},
        {"owner": "Candidate*", "reason": "response structure"},
        *(
            {
                "vendor": "gemini",
                field: value,
                "reason": "response structure or placeholder",
            }
            for field, value in (
                ("name", "*_UNSPECIFIED"),
                ("name", "UNSPECIFIED"),
                ("owner", "GenerateContentResponse*"),
                ("owner", "ModelStatus*"),
            )
        ),
    ]
    uncovered, excluded, totals = [], [], {}
    for key, r in sorted(rows.items()):
        row = {k: v for k, v in r.items() if k not in ("path", "value")}
        reason = next(
            (
                rule["reason"]
                for rule in ignore
                if all(
                    fnmatchcase(str(row.get(k, "")), v)
                    for k, v in rule.items()
                    if k in ("owner", "field", "name", "vendor")
                )
            ),
            None,
        )
        if reason:
            excluded.append({**row, "reason": reason})
            continue
        exact = key in covers
        covered = exact
        row["mode"] = (
            "exact" if exact else "name" if json_text(r["name"]) in corpus else "none"
        )
        t = totals.setdefault(
            r["vendor"],
            dict.fromkeys(
                (
                    "fields",
                    "fields_covered",
                    "fields_exact",
                    "enums",
                    "enums_covered",
                    "enums_exact",
                ),
                0,
            ),
        )
        pref = r["kind"] + "s"
        t[pref] += 1
        t[pref + "_covered"] += int(covered)
        t[pref + "_exact"] += int(exact)
        if not covered:
            core = any(
                re.search(
                    r"messages|responses|completions|generateContent|Request|CreateParamsBase",
                    surface,
                    re.I,
                )
                for surface in r["surfaces"]
            )
            uncovered.append({**row, "tier": "core" if core else "extended"})
    out = args.out or Path("out/spec-diff")
    result = {
        "generated": now(),
        "totals": totals,
        "uncovered": uncovered,
        "ignored": len(excluded),
        "excluded": excluded,
    }
    atomic_text(out / "spec-diff.json", json_text(result))
    atomic_text(
        out / "spec-diff.md",
        "# Specification coverage\n\n"
        + "\n".join(
            "- " + r["key"]
            for r in uncovered
            if args.tier == "all" or r["tier"] == "core"
        )
        + "\n",
    )
    snap = DATA / "specs/baseline.json"
    keys = sorted(r["key"] for r in uncovered if r["tier"] == "core")
    if args.update:
        atomic_text(snap, json_text({"generated": now(), "uncovered_core": keys}))
    elif args.check:
        return int(
            bool(
                set(keys)
                - set(json.loads(snap.read_text(encoding="utf-8"))["uncovered_core"])
            )
        )
    return 0
