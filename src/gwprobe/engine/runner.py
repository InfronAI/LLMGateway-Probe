"""Execute reproducible measurements against live targets or saved baselines."""

import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from urllib.request import ProxyHandler, build_opener

from gwprobe.analysis.assessment import findings, schema_matches
from gwprobe.analysis.identity import collect, identify, signals
from gwprobe.catalog.generators import expand
from gwprobe.catalog.loader import substitute
from gwprobe.engine.baselines import digest, load_baseline, search_limit
from gwprobe.engine.dialogue import next_turn
from gwprobe.engine.grouping import run_groups
from gwprobe.protocols.requests import ANTHROPIC, CHAT, GEMINI, RESPONSES, render
from gwprobe.protocols.transport import exchange
from gwprobe.storage import json_text


def now():
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def tag_request(body, q, marker):
    key = {
        CHAT: "messages",
        ANTHROPIC: "messages",
        RESPONSES: "input",
        GEMINI: "contents",
    }[q]
    messages = body.get(key)
    if isinstance(messages, str):
        body[key] += "\n" + marker
    elif isinstance(messages, list):
        for m in reversed(messages):
            if isinstance(m, dict) and m.get("role") == "user":
                field = "parts" if q == GEMINI else "content"
                if isinstance(m.get(field), str):
                    m[field] += "\n" + marker
                elif isinstance(m.get(field), list):
                    m[field].append(
                        {
                            "text": marker,
                            **(
                                {}
                                if q == GEMINI
                                else {
                                    "type": "input_text" if q == RESPONSES else "text"
                                }
                            ),
                        }
                    )
                break


def scenario(p, target, q, model, run_id, flip=False):
    body = render(deepcopy(p), q, model)
    if flip:
        key = "__stream" if q == GEMINI else "stream"
        body[key] = not body.get(key)
    if target.get("upstream_mock") and p.get("mock_script"):
        tag_request(body, q, f"[[mock:{p['mock_script']}#{run_id}]]")
    agent = p.get(
        "agent",
        {"max_turns": 2, **p["followup"]} if p.get("followup") else {"max_turns": 1},
    )
    pending = list(agent.get("then", []))
    turns, called, state = [], [], set()
    for n in range(agent.get("max_turns", 8)):
        turn = exchange(target, q, body, p)
        turns.append(turn)
        ir = turn["ir"]
        called += [c["name"] for c in ir["tool_calls"] if c.get("name")]
        if not ir["ok"]:
            break
        pause = q == ANTHROPIC and ir.get("finish") == "pause"
        if ir["tool_calls"] or pause:
            body = next_turn(
                q, body, ir, p, state, mutate=agent.get("mutate") if n == 0 else None
            )
        elif pending:
            body = next_turn(q, body, ir, p, state, step=pending.pop(0))
        else:
            break
    incomplete = bool(
        p.get("agent")
        and turns
        and turns[-1]["ir"]["ok"]
        and (
            turns[-1]["ir"]["tool_calls"]
            or pending
            or turns[-1]["ir"].get("finish") == "pause"
        )
    )
    return turns, called, incomplete


def skip_reason(probe, target, q):
    for skip, why in [
        (q not in target.get("protocols", []), "protocol not enabled on target"),
        (not target.get("models", {}).get(q), "no model configured"),
        (probe.get("mock_only") and not target.get("upstream_mock"), "mock-only probe"),
        (probe.get("real_only") and target.get("upstream_mock"), "real-only probe"),
    ]:
        if skip:
            return why
    return None


def run_probe(probe, target, q, plugins=None, extractors=()):
    model = target.get("models", {}).get(q)
    rid = secrets.token_hex(6)
    run = {
        "run_id": rid,
        "target": target["name"],
        "protocol": q,
        "probe_id": probe["id"],
        "model": model,
        "turns": [],
        "sent_bodies": [],
        "notes": [],
    }
    if reason := skip_reason(probe, target, q):
        return {**run, "skipped": reason}
    if h := probe.get("http"):
        body = json.loads(json_text(h.get("body", {})).replace("{model}", model))
        run["turns"] = [exchange(target, q, body, probe)]
    elif spec := probe.get("limit"):

        def trial(n):
            p = expand(
                substitute(
                    {k: v for k, v in probe.items() if k != "limit"},
                    {spec.get("var", "n"): n},
                ),
                plugins,
            )
            body = render(p, q, model)
            if target.get("upstream_mock") and p.get("mock_script"):
                tag_request(body, q, f"[[mock:{p['mock_script']}#limit{rid}]]")
            turn = exchange(target, q, body, p)
            ir = turn["ir"]
            mode = spec.get("verify")
            ignored = ir["ok"] and (
                mode in ("schema_valid", "json_text")
                and not schema_matches(
                    ir["text"],
                    p["request"].get("response_format", {}).get("schema")
                    if mode == "schema_valid"
                    else None,
                )
                or mode == "tool_call"
                and not ir["tool_calls"]
            )
            # Keep a bounded amount of wire evidence even for multi-megabyte boundary requests.
            for key in ("request_body", "json"):
                value = turn["exchange"].get(key)
                if (
                    value is not None
                    and len(payload := json_text(value).encode()) > 65536
                ):
                    turn["exchange"][key] = {"__omitted_bytes": len(payload)}
            if len(ir.get("text", "")) > 65536:
                ir["text"] = ir["text"][:65536]
            if len(json_text(ir.get("body")).encode()) > 65536:
                ir.pop("body", None)
            turn["exchange"]["raw"] = turn["exchange"]["raw"][:65536]
            run["turns"][:] = [turn]
            return {
                "status": ir["status"],
                "ok": ir["ok"] and not ignored,
                "ignored": ignored,
                "message": (ir.get("error") or {}).get("message"),
            }

        run["limit"] = search_limit(spec, trial)
    else:
        turns, called, incomplete = scenario(probe, target, q, model, rid)
        run.update(turns=turns, called_tools=called, incomplete=incomplete)
        for n in range(1, probe.get("samples", 1)):
            if not target.get("upstream_mock"):
                time.sleep(probe.get("sequential_ms", 0) / 1000)
            more, names, inc = scenario(probe, target, q, model, rid + "s" + str(n))
            run.setdefault("samples", []).append(
                {
                    "ir": [
                        {k: v for k, v in t["ir"].items() if k != "body"} for t in more
                    ],
                    "called": names,
                    "incomplete": inc,
                }
            )
        if probe.get("twin"):
            run["twin"] = scenario(probe, target, q, model, rid + "t", True)[0][0]
    run["sent_bodies"] = [t["exchange"]["request_body"] for t in run["turns"]]
    journal = (target.get("upstream_mock") or {}).get("journal_url")
    if journal and not probe.get("limit"):
        try:
            with build_opener(ProxyHandler({})).open(
                journal.rstrip("/") + "/_mock/journal?run=" + rid, timeout=5
            ) as r:
                entries = json.loads(r.read(16 * 1024 * 1024 + 1))
                if not isinstance(entries, list):
                    raise ValueError("invalid journal")
                run["mock"] = entries
        except (OSError, ValueError) as exc:
            run["journal_error"] = str(exc)
    kind = probe.get("classify")
    if kind and run["turns"]:
        first = run["turns"][0]["ir"]
        if not first["ok"]:
            outcome = f"rejected({first['status']})" if first["status"] else "error"
        elif kind == "tool_name":
            calls = first["tool_calls"]
            outcome = (
                "not_called"
                if not calls
                else "accepted"
                if calls[0]["name"] == probe["request"]["tools"][0]["name"]
                else "renamed:" + str(calls[0]["name"])
            )
        elif kind == "sampling_conflict":
            outcome = "accepted"
        else:
            outcome = "enforced"
            for ir in [
                run["turns"][-1]["ir"],
                *(s["ir"][-1] for s in run.get("samples", []) if s["ir"]),
            ]:
                if ir.get("finish") in ("length", "refusal", "content_filter"):
                    outcome = ir["finish"]
                    break
                if ir["ok"] and not schema_matches(
                    ir["text"], probe["request"]["response_format"]["schema"]
                ):
                    outcome = "violated"
                    break
        run["outcome"] = outcome
    run["signals"] = signals(probe, run)
    for extract in extractors:
        run["signals"].extend(extract(probe, run) or [])
    return run


def suite(
    catalog,
    probes,
    config,
    names,
    protocols,
    baseline=None,
    baseline_dir=None,
    concurrency=4,
    group_test=False,
    cancel=None,
    on_event=None,
):
    if not names or set(names + ([baseline] if baseline else [])) - config.keys():
        raise ValueError("Unknown target or baseline")
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    plan = [(p, q) for p in probes for q in p["protocols"] if q in protocols]
    if not plan:
        raise ValueError("No probes matched the selection")
    data = {
        "started": now(),
        "targets": names,
        "probes": probes,
        "runs": [],
        "findings": [],
        "fingerprints": {},
        "features": {},
        "attribution": {},
        "gateway": {},
        "route_identities": [],
    }
    if baseline or baseline_dir:
        data["baseline"] = baseline or str(baseline_dir)
    data["execution_mode"] = "group_test" if group_test else "atomic"

    total = len(plan) * (len(names) + int(bool(baseline)))
    processed = 0
    if on_event:
        on_event({"type": "plan", "total": total})

    def execute(target, pool, phase):
        from threading import Lock

        limit_lock = Lock()

        def one(pair):
            p, q = pair
            if cancel is not None and cancel.is_set():
                return {
                    "probe_id": p["id"],
                    "protocol": q,
                    "target": target["name"],
                    "turns": [],
                    "notes": [],
                    "skipped": "cancelled",
                }
            if p.get("limit"):
                with limit_lock:
                    return run_probe(
                        p, target, q, catalog.generators, catalog.extractors.values()
                    )
            return run_probe(
                p, target, q, catalog.generators, catalog.extractors.values()
            )

        nonlocal processed
        rows = (
            run_groups(plan, target, one, pool) if group_test else pool.map(one, plan)
        )
        for row in rows:
            if on_event:
                processed += 1
                on_event(
                    {
                        "type": "run",
                        "phase": phase,
                        "index": processed,
                        "total": total,
                        **{
                            k: row[k]
                            for k in ("probe_id", "protocol", "target", "skipped")
                            if k in row
                        },
                    }
                )
            yield row

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        refs = load_baseline(baseline_dir) if baseline_dir else {}
        if baseline:
            refs = {
                (r["probe_id"], r["protocol"]): r
                for r in execute(config[baseline], pool, "baseline")
            }
        for name in names:
            rows = list(execute(config[name], pool, "target"))
            for r in rows:
                p = catalog.probes[r["probe_id"]]
                ref = refs.get((p["id"], r["protocol"]))
                if "baseline" in data:
                    state = (
                        "missing"
                        if not ref
                        else "changed_probe"
                        if ref.get("probe_digest") and ref["probe_digest"] != digest(p)
                        else "skipped"
                        if ref.get("skipped")
                        else "recorded"
                    )
                    r["baseline"] = {
                        "state": state,
                        **(
                            {k: ref[k] for k in ("target", "model") if k in ref}
                            if ref
                            else {}
                        ),
                    }
                    if state != "recorded":
                        ref = None
                    elif "limit" in ref:
                        r["baseline"]["limit"] = {
                            k: v
                            for k, v in ref["limit"].items()
                            if k in ("value", "first_reject", "bounded", "ignored")
                        }
                data["findings"].extend(findings(p, r, ref))
                if not r.get("skipped"):
                    for check in catalog.checks.values():
                        data["findings"].extend(check(p, r, ref) or [])
            data["runs"].extend(rows)
            fv = collect(rows)
            data["features"][name] = fv
            profiles = catalog.profiles.values()
            data["attribution"][name] = identify(
                profiles, fv, "upstream", catalog.operators
            )
            data["gateway"][name] = identify(profiles, fv, "gateway", catalog.operators)
            for q in protocols:
                route = [r for r in rows if r["protocol"] == q and not r.get("skipped")]
                if route:
                    fv = collect(route)
                    data["route_identities"].append(
                        {
                            "target": name,
                            "protocol": q,
                            "upstream": identify(
                                profiles, fv, "upstream", catalog.operators
                            ),
                            "gateway": identify(
                                profiles, fv, "gateway", catalog.operators
                            ),
                        }
                    )
    if cancel is not None and cancel.is_set():
        data["cancelled"] = True
    data["finished"] = now()
    return data
