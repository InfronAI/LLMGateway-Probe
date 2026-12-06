"""Discover packs, expand declarative probes and resolve cross-pack references."""

import importlib.util
import os
import re
from copy import deepcopy
from pathlib import Path

from gwprobe.catalog.generators import expand
from gwprobe.storage import DATA, PROTOCOLS, json_text, yaml_read

COSTS = ("zero", "low", "high")
VARIABLE = re.compile(r"\$\{(\w+)\}")


def substitute(value, variables):
    if isinstance(value, dict):
        return {k: substitute(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(item, variables) for item in value]
    if isinstance(value, str) and "\x24{" in value:
        match = VARIABLE.fullmatch(value)
        if match:
            return deepcopy(variables.get(match[1], value))

        def replace(m):
            item = variables.get(m[1], m[0])
            return item if isinstance(item, str) else json_text(item)

        return VARIABLE.sub(replace, value)
    return value


def merge(base, patch, preserve_null=False):
    out = dict(base)
    for key, value in patch.items():
        if value is None and not preserve_null:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value, preserve_null)
        else:
            out[key] = deepcopy(value)
    return out


def variants(raw):
    if "expand" not in raw:
        yield raw
        return
    template = {k: v for k, v in raw.items() if k != "expand"}
    for item in raw["expand"]:
        variables = {**item.get("vars", {}), "key": item["key"]}
        probe = substitute(template, variables)
        patch = substitute(item.get("override", {}), variables)
        for field in ("extra", "raw"):
            if field in patch:
                nested = patch.pop(field)
                if nested is None:
                    probe.pop(field, None)
                else:
                    probe[field] = merge(probe.get(field, {}), nested, True)
        yield merge(probe, patch)


def yaml_files(root):
    return sorted(
        p for p in root.rglob("*") if p.is_file() and p.suffix in (".yaml", ".yml")
    )


class Catalog:
    def __init__(
        self, probes=None, profiles=None, pack_dirs=(), include=None, exclude=()
    ):
        catalog = DATA / "catalog"
        self.probes_dir = Path(probes or catalog / "probes")
        self.packs, self.generators = {}, {}
        self.operators, self.scripts, self.extractors, self.checks = {}, {}, {}, {}
        self.capabilities, self.profiles, self.probes = {}, {}, {}
        self.links = {}
        roots = [
            catalog / "packs",
            *filter(None, os.getenv("GWPROBE_PACKS", "").split(os.pathsep)),
            *pack_dirs,
        ]
        for root in dict.fromkeys(Path(r).resolve() for r in roots):
            for directory in sorted(root.glob("*")):
                if not directory.is_dir() or directory.name.startswith(("_", ".")):
                    continue
                manifest = directory / "pack.yaml"
                meta = yaml_read(manifest) if manifest.exists() else {}
                name = meta.get("name", directory.name)
                if name in exclude or include is not None and name not in include:
                    continue
                if name in self.packs:
                    raise ValueError(f"Duplicate pack {name}")
                self.packs[name] = {**meta, "name": name, "directory": directory}
                plugin = directory / "plugin.py"
                if plugin.is_file():
                    spec = importlib.util.spec_from_file_location(
                        f"gwprobe_pack_{name}", plugin
                    )
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    module.register(self)
        self._profiles(Path(profiles or catalog / "profiles"))
        self._capabilities(Path("capabilities"))
        tools = {}
        self._probes(self.probes_dir, tools, None)
        for name, pack in self.packs.items():
            directory = pack["directory"]
            if (directory / "probes").is_dir():
                self._probes(directory / "probes", tools, name)
            self._profiles(directory / "profiles")
            self._capabilities(directory / "capabilities")
        self.probes = dict(sorted(self.probes.items(), key=lambda x: x[0].casefold()))

    @staticmethod
    def _register(registry, name, fn):
        if name in registry or not callable(fn):
            raise ValueError("Invalid or duplicate extension " + name)
        registry[name] = fn

    def register_generator(self, name, fn):
        self._register(self.generators, name, fn)

    def register_op(self, name, fn):
        self._register(self.operators, name, fn)

    def register_script(self, name, fn):
        self._register(self.scripts, name, fn)

    def register_signal_extractor(self, name, fn):
        self._register(self.extractors, name, fn)

    def register_oracle_check(self, name, fn):
        self._register(self.checks, name, fn)

    def _probes(self, root, tools, pack):
        if not root.is_dir():
            raise ValueError(f"Probe directory not found: {root}")
        for f in yaml_files(root / "_tools"):
            tools[f.stem] = yaml_read(f)["tools"]
        for f in yaml_files(root):
            if any(p.startswith("_") for p in f.relative_to(root).parts):
                continue
            for probe in variants(yaml_read(f)):
                p = {
                    "group": "",
                    "cost": "low",
                    "protocols": list(PROTOCOLS),
                    "oracle": ["shape"],
                    **probe,
                }
                if "limit" not in p:
                    p = expand(p, self.generators)
                request = p["request"]
                if "tools_ref" in request:
                    ref = request.pop("tools_ref")
                    if ref not in tools:
                        raise ValueError(f"{f}: unknown toolset {ref}")
                    request["tools"] = request.get("tools", []) + deepcopy(tools[ref])
                if (
                    p["id"] in self.probes
                    or not p.get("title")
                    or set(p["protocols"]) - set(PROTOCOLS)
                ):
                    raise ValueError(f"{f}: invalid or duplicate probe {p['id']}")
                if p["cost"] not in COSTS or set(p["oracle"]) - {
                    "shape",
                    "baseline_diff",
                    "should_fail",
                    "stat",
                    "timing",
                }:
                    raise ValueError(f"{f}: unknown cost or oracle")
                try:
                    p["file"] = os.path.relpath(f)
                except ValueError:
                    # Windows cannot express a relative path across drive letters.
                    p["file"] = str(f.resolve())
                if pack:
                    p["pack"] = pack
                self.probes[p["id"]] = p

    def _profiles(self, root):
        for f in yaml_files(root):
            data = yaml_read(f)
            for profile in data.get("profiles", [data] if "id" in data else []):
                name = profile["id"]
                if name in self.profiles or not isinstance(profile.get("rules"), list):
                    raise ValueError(f"{f}: invalid or duplicate profile {name}")
                self.profiles[name] = {"title": name, "family": name, **profile}

    def _capabilities(self, root):
        for f in yaml_files(root):
            data = yaml_read(f)
            for key, ids in data.get("links", {}).items():
                self.links.setdefault(key, []).extend(
                    ids if isinstance(ids, list) else [ids]
                )
            for cap in data.get("capabilities", []):
                if cap["id"] in self.capabilities:
                    raise ValueError(f"{f}: duplicate capability {cap['id']}")
                self.capabilities[cap["id"]] = {**cap, "file": str(f)}

    def select(self, only=None, max_cost="low", preset=None):
        from gwprobe.catalog.presets import matches

        return [
            p
            for p in self.probes.values()
            if COSTS.index(p["cost"]) <= COSTS.index(max_cost)
            and (not only or p["id"].startswith(tuple(only)))
            and (not preset or matches(preset, p))
        ]

    def coverage(self):
        from fnmatch import fnmatchcase

        for key, cap in self.capabilities.items():
            ids = cap.get("probes", []) + self.links.get(key, [])
            related = [
                p
                for p in self.probes.values()
                if key == p.get("capability")
                or isinstance(p.get("capability"), list)
                and key in p["capability"]
                or any(fnmatchcase(p["id"], pattern) for pattern in ids)
            ]

            def semantic(p):
                contracts = [
                    p.get(k) or {} for k in ("expect", "expect_first", "expect_each")
                ] + list(p.get("expect_by_protocol", {}).values())
                return any(
                    p.get(k) for k in ("limit", "classify", "twin", "compare")
                ) or any(set(e) - {"ok", "status"} for e in contracts)

            state = (
                "not_testable"
                if cap.get("not_testable")
                else "covered"
                if any(semantic(p) for p in related)
                else "accept_only"
                if related
                else "uncovered"
            )
            yield {
                "id": key,
                "vendor": cap.get("vendor"),
                **({"since": cap["since"]} if "since" in cap else {}),
                "state": state,
                "probes": [p["id"] for p in related],
            }
