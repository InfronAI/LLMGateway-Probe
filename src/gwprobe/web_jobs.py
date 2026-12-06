"""Shared execution path for form and JSON submissions to the local console."""

import hashlib
import re
import secrets
from threading import Event

from gwprobe.analysis.reporting import write_report
from gwprobe.catalog.presets import PRESETS, selfcheck_measurement
from gwprobe.engine.runner import now, suite
from gwprobe.reference.server import mock_server
from gwprobe.storage import PROTOCOLS, json_text
from gwprobe.web_scope import describe
from gwprobe.web_targets import job_targets


class ScopeChanged(ValueError):
    """A confirmed preview no longer matches the requested job."""


def safe_child(root, name):
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
        or name in (".", "..")
    ):
        raise ValueError("Invalid name")
    child = root / name
    if not child.resolve().is_relative_to(root.resolve()):
        raise ValueError("Invalid directory")
    return child


def prepare(server, body):
    kind = body.get("kind", "run")
    if kind not in ("run", "selfcheck"):
        raise ValueError("Unknown measurement kind")
    if "preset" in body and (
        not isinstance(body["preset"], str) or body["preset"] not in PRESETS
    ):
        raise ValueError("Unknown preset")
    cfg, names = job_targets(server.config, body)
    ids, qs = body.get("probes"), body.get("protocols")
    if not isinstance(ids, list) or not ids or set(ids) - server.catalog.probes.keys():
        raise ValueError("Select existing probes")
    if not isinstance(qs, list) or not qs or set(qs) - set(PROTOCOLS):
        raise ValueError("Select supported protocols")
    probes = [server.catalog.probes[k] for k in dict.fromkeys(ids)]
    count = sum(q in qs for p in probes for q in p["protocols"])
    if not count:
        raise ValueError("No matching probe/protocol pair")
    baseline = body.get("baseline") or None
    snapshot = (
        safe_child(server.baselines, body["baseline_dir"])
        if body.get("baseline_dir")
        else None
    )
    if kind == "selfcheck" and (baseline or snapshot):
        raise ValueError(
            "本地自检使用内置基线。使用直连目标或快照时，请先选择真实检测目标。"
        )
    if snapshot and (not (snapshot / "index.json").is_file() or baseline):
        raise ValueError("Choose one existing baseline")
    if kind == "run" and (
        not names or set(names) - cfg.keys() or baseline and baseline not in cfg
    ):
        raise ValueError("Unknown target or baseline")
    concurrency = int(body.get("concurrency", 4))
    if not 1 <= concurrency <= 16:
        raise ValueError("Concurrency must be between 1 and 16")

    def mock_targets(url):
        return {
            n: {
                "name": n,
                "base_url": url,
                "protocols": qs,
                "models": dict.fromkeys(qs, "mock-model"),
                "upstream_mock": {"journal_url": url},
            }
            for n in ("direct", "baseline")
        }

    if kind == "selfcheck":
        mocks = mock_targets("")
        routes = [("baseline", mocks["baseline"]), ("target", mocks["direct"])]
    else:
        routes = ([("baseline", cfg[baseline])] if baseline else []) + [
            ("target", cfg[name]) for name in names
        ]
    scope = {
        **describe(probes, qs, routes, body.get("group_test")),
        "kind": kind,
        "targets": names,
        "protocols": qs,
        "probes": ids,
        "pairs": count,
        "baseline": baseline,
        "baseline_dir": snapshot.name if snapshot else None,
    }
    selection = {
        n: {k: cfg[n].get(k) for k in ("base_url", "models", "protocols", "paths")}
        for n in [*names, *([baseline] if baseline else [])]
        if n in cfg
    }
    scope["revision"] = hashlib.sha256(
        json_text(
            [scope, selection, concurrency, bool(body.get("group_test"))]
        ).encode()
    ).hexdigest()

    def work(folder, cancel, emit):
        kwargs = {
            "concurrency": concurrency,
            "group_test": bool(body.get("group_test")),
            "cancel": cancel,
            "on_event": emit,
        }
        if kind == "selfcheck":
            with mock_server(scripts=server.catalog.scripts) as url:
                mocks = mock_targets(url)
                data = suite(
                    server.catalog, probes, mocks, ["direct"], qs, "baseline", **kwargs
                )
        else:
            data = suite(
                server.catalog, probes, cfg, names, qs, baseline, snapshot, **kwargs
            )
        if kind == "selfcheck":
            data["measurement"] = selfcheck_measurement(body.get("preset"))
        write_report(folder, data, server.catalog.profiles.values())
        counts = dict(S1=0, S2=0, S3=0, S4=0, inconclusive=0)
        for finding in data["findings"]:
            key = (
                "inconclusive"
                if finding["label"] == "INCONCLUSIVE"
                else finding.get("severity")
            )
            if key in counts:
                counts[key] += 1
        return counts

    return scope, work


def submit(server, body):
    if body.get("probes") == []:
        body = {**body, "probes": list(server.catalog.probes)}
    scope, work = prepare(server, body)
    if body.get("revision") and body["revision"] != scope.get("revision"):
        raise ScopeChanged("The selection changed. Preview the job again.")
    job = now().replace(":", "-") + "-" + secrets.token_hex(3)
    stop = Event()
    with server.lock:
        server.cancels[job] = stop
        server.kinds[job] = scope["kind"]
        server.events[job] = []

        def emit(event):
            with server.lock:
                server.events[job].append(event)

        server.jobs[job] = server.pool.submit(work, server.out / job, stop, emit)
    return job


def job_status(server, job):
    task = server.jobs[job]
    status = (
        "running"
        if not task.done()
        else "cancelled"
        if server.cancels[job].is_set()
        else "failed"
        if task.exception()
        else "done"
    )
    return {
        "id": job,
        "kind": server.kinds[job],
        "status": status,
        **({"report": job} if task.done() and not task.exception() else {}),
    }
