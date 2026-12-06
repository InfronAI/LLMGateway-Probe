"""Target configuration and model discovery for the local console."""

import http.client
import json
import re
from urllib.parse import urlsplit

import yaml

from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES
from gwprobe.storage import PROTOCOLS, atomic_text, env_values, targets, yaml_read


def normalize_url(raw):
    if not isinstance(raw, str):
        raise ValueError("Expected an HTTP or HTTPS URL")
    url = raw.strip().rstrip("/")
    u = urlsplit(url)
    if (
        u.scheme not in ("http", "https")
        or not u.hostname
        or u.username is not None
        or u.query
        or u.fragment
    ):
        raise ValueError(
            "Expected an HTTP or HTTPS base URL without credentials, a query or a fragment"
        )
    for suffix, protocol in (
        ("/v1/chat/completions", CHAT),
        ("/v1/responses", RESPONSES),
        ("/v1/messages", ANTHROPIC),
        ("/v1beta/models", GEMINI),
        ("/v1beta", GEMINI),
        ("/v1", None),
    ):
        if u.path.lower().endswith(suffix):
            return url[: -len(suffix)].rstrip("/"), protocol
    return url, None


def discover_models(body):
    base, hint = normalize_url(body.get("base_url"))
    gemini = (body.get("protocol") or hint) == GEMINI
    u = urlsplit(base)
    conn = (
        http.client.HTTPSConnection
        if u.scheme == "https"
        else http.client.HTTPConnection
    )(u.hostname, u.port, timeout=10)
    meta = {"normalized_base_url": base}
    if hint:
        meta["detected_protocol"] = hint
    headers = {"accept": "application/json"}
    if key := body.get("api_key"):
        headers.update(
            {"x-goog-api-key": key}
            if gemini
            else {
                "authorization": "Bearer " + key,
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
            }
        )
    try:
        conn.request(
            "GET",
            u.path + ("/v1beta/models" if gemini else "/v1/models"),
            headers=headers,
        )
        response = conn.getresponse()
        limit = 2 * 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            return {
                **meta,
                "ok": False,
                "status": response.status,
                "error": "Model list exceeds 2 MiB",
            }
        if not 200 <= response.status < 300:
            return {
                **meta,
                "ok": False,
                "status": response.status,
                "error": f"HTTP {response.status}",
            }
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Invalid model list")
        ids = {
            item[k].removeprefix("models/")
            for field, k in (("models", "name"), ("data", "id"))
            for item in data.get(field, [])
            if isinstance(item, dict) and isinstance(item.get(k), str) and item[k]
        }
        return {**meta, "ok": True, "models": sorted(ids)}
    except (OSError, http.client.HTTPException, ValueError):
        return {**meta, "ok": False, "error": "Could not read the model list"}
    finally:
        conn.close()


def configured_targets(path):
    cfg = targets(path)
    values = env_values(path.with_name(".env"))
    for target in cfg.values():
        if target.get("api_key_env") in values:
            target["api_key"] = values[target["api_key_env"]]
    return cfg


def update_target(path, name, body):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) or ".." in name:
        raise ValueError("Invalid target name")
    cfg = yaml_read(path) if path.is_file() else {"targets": {}}
    entries = cfg["targets"]
    if body is None:
        entries.pop(name, None)
    else:
        base, _ = normalize_url(body.get("base_url"))
        protocols, models = body.get("protocols"), body.get("models")
        if (
            not isinstance(protocols, list)
            or not protocols
            or set(protocols) - set(PROTOCOLS)
            or not isinstance(models, dict)
        ):
            raise ValueError("Choose protocols and models")
        updated = {
            **entries.get(name, {}),
            "base_url": base,
            "protocols": protocols,
            "models": {
                q: m.strip()
                for q, m in models.items()
                if q in PROTOCOLS and isinstance(m, str) and m.strip()
            },
        }
        env = (
            body.get("api_key_env")
            or updated.get("api_key_env")
            or re.sub(r"[^A-Z0-9_]", "_", name.upper()) + "_API_KEY"
        )
        if env[0].isdigit():
            env = "_" + env
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env):
            raise ValueError("Invalid key environment variable")
        updated["api_key_env"] = env
        if "paths" in body:
            updated["paths"] = {
                q: v
                for q, v in body["paths"].items()
                if q in PROTOCOLS and isinstance(v, str)
            }
        if v := body.get("anthropic_version"):
            updated["anthropic_version"] = v
        if v := body.get("upstream_mock_url"):
            updated["upstream_mock"] = {"journal_url": normalize_url(v)[0]}
        if key := body.get("api_key"):
            if not isinstance(key, str) or any(c in key for c in "\r\n\x00"):
                raise ValueError("Invalid key")
            envfile = path.with_name(".env")
            old = (
                envfile.read_text(encoding="utf-8").splitlines()
                if envfile.exists()
                else []
            )
            lines = [
                line
                for line in old
                if not re.match(r"^\s*(?:export\s+)?" + env + r"\s*=", line)
            ]
            atomic_text(
                envfile,
                "\n".join(
                    [
                        *lines,
                        env
                        + "="
                        + (
                            f'"{key}"'
                            if "#" in key
                            or key.strip() != key
                            or key.startswith(('"', "'"))
                            else key
                        ),
                    ]
                )
                + "\n",
            )
            updated.pop("api_key", None)
        entries[name] = updated
    atomic_text(path, yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False))


def job_targets(path, body):
    cfg = configured_targets(path)
    names = body.get("targets") or []
    if not isinstance(names, list) or any(not isinstance(n, str) for n in names):
        raise ValueError("Expected a list of target names")
    inline = body.get("inline_target")
    if inline is None or body.get("kind") == "selfcheck":
        return cfg, names
    if not isinstance(inline, dict):
        raise ValueError("Invalid inline target")
    base, hint = normalize_url(inline.get("base_url"))
    qs = body.get("protocols") or ([hint] if hint else PROTOCOLS)
    if not isinstance(qs, (list, tuple)) or set(qs) - set(PROTOCOLS):
        raise ValueError("Choose supported protocols")
    model_map = inline.get("models", {})
    if not isinstance(model_map, dict):
        raise ValueError("Invalid model mapping")
    models = {
        q: m
        for q in qs
        if isinstance(m := model_map.get(q, inline.get("model")), str) and m.strip()
    }
    if not models:
        raise ValueError("Choose a model for the inline target")
    stem = inline.get("name") or urlsplit(base).hostname
    if not isinstance(stem, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", stem):
        stem = "quick-target"
    name = stem
    i = 1
    while name in cfg:
        i += 1
        name = f"{stem}-{i}"
    cfg[name] = {
        "name": name,
        "base_url": base,
        "protocols": list(models),
        "models": models,
        **{
            k: inline[k]
            for k in ("api_key", "paths", "anthropic_version")
            if k in inline
        },
    }
    return cfg, [name]
