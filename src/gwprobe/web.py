"""Local web console for the gateway compatibility benchmark."""

import json
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from hmac import compare_digest
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, quote, unquote, urlsplit

import yaml

from gwprobe.analysis.reporting import diagnosis
from gwprobe.catalog.presets import PRESETS
from gwprobe.engine.baselines import save_baseline
from gwprobe.storage import (
    PROTOCOLS,
    json_text,
    read_results,
)
from gwprobe.web_jobs import ScopeChanged, job_status, prepare, safe_child, submit
from gwprobe.web_targets import configured_targets, discover_models, update_target
from gwprobe.web_views import (
    dashboard,
    history,
    new_run,
    page,
    report_page,
    target_form,
)


class Console(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send(self, status, data, mime="text/html; charset=utf-8"):
        b = data if isinstance(data, bytes) else data.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def reports(self):
        return sorted(
            (p for p in self.server.out.glob("*") if (p / "results.json").is_file()),
            reverse=True,
        )

    def authorized_host(self):
        try:
            host = urlsplit("//" + self.headers.get("Host", ""))
            allowed = {self.server.server_address[0], self.server.server_name}
            if self.server.server_address[0] in ("127.0.0.1", "::1"):
                allowed.update(("localhost", "127.0.0.1", "::1"))
            return (
                host.hostname in allowed
                and (host.port or 80) == self.server.server_port
            )
        except ValueError:
            return False

    def api(self, status, obj):
        self.send(status, json_text(obj), "application/json")

    def snapshots(self):
        return [
            {"name": p.parent.name, **json.loads(p.read_text(encoding="utf-8"))}
            for p in sorted(self.server.baselines.glob("*/index.json"))
            if p.resolve().is_relative_to(self.server.baselines.resolve())
        ]

    def config_payload(self):
        s = self.server
        cfg = configured_targets(s.config)
        safe = [
            {
                k: v
                for k, v in t.items()
                if k in ("name", "base_url", "protocols", "models", "api_key_env")
            }
            | {"key_set": bool(t.get("api_key"))}
            for t in cfg.values()
        ]
        return {
            "targets": safe,
            "protocols": PROTOCOLS,
            "probes": [
                {
                    k: p[k]
                    for k in (
                        "id",
                        "group",
                        "title",
                        "protocols",
                        "cost",
                        "pack",
                    )
                    if k in p
                }
                for p in s.catalog.probes.values()
            ],
            "presets": [
                {"id": k, **{f: v[f] for f in ("title", "protocols", "high")}}
                for k, v in PRESETS.items()
            ],
        }

    def do_GET(self):
        if not self.authorized_host():
            return self.send(403, "Invalid host")
        s = self.server
        path = urlsplit(self.path).path
        try:
            if path == "/console.css":
                self.send(
                    200,
                    Path(__file__).with_name("console.css").read_bytes(),
                    "text/css; charset=utf-8",
                )
            elif path == "/":
                selected = parse_qs(urlsplit(self.path).query).get("filter", ["all"])[0]
                self.send(200, dashboard(history(self.reports()), selected))
            elif path == "/new":
                self.send(
                    200,
                    new_run(configured_targets(s.config), self.snapshots(), s.token),
                )
            elif path == "/targets":
                self.send(200, target_form(configured_targets(s.config), s.token))
            elif path == "/api/config":
                self.api(200, self.config_payload())
            elif path == "/api/reports":
                self.api(
                    200,
                    [
                        {
                            "name": p.name,
                            **(
                                json.loads(
                                    (p / "meta.json").read_text(encoding="utf-8")
                                )
                                if (p / "meta.json").is_file()
                                else {}
                            ),
                        }
                        for p in self.reports()
                    ],
                )
            elif path == "/api/baselines":
                self.api(200, self.snapshots())
            elif path.startswith("/api/reports/"):
                parts = path.split("/")
                folder = safe_child(s.out, unquote(parts[3]))
                if not (folder / "results.json").is_file():
                    return self.api(404, {"error": "Unknown report"})
                part = parts[4] if len(parts) > 4 else ""
                if part in (
                    "report.html",
                    "customer.html",
                    "report.md",
                    "customer.md",
                    "summary.md",
                ):
                    self.send(
                        200,
                        (folder / part).read_bytes(),
                        "text/html; charset=utf-8"
                        if part.endswith(".html")
                        else "text/plain; charset=utf-8",
                    )
                else:
                    data = read_results(folder)
                    if part == "overview":
                        self.api(
                            200,
                            diagnosis(
                                data,
                                s.catalog.profiles.values(),
                                operators=s.catalog.operators,
                            ),
                        )
                    elif part == "evidence":
                        qs = parse_qs(urlsplit(self.path).query)

                        def matches(row):
                            return all(
                                row.get(k) == qs.get(v, [None])[0]
                                for k, v in (
                                    ("probe_id", "probe"),
                                    ("target", "target"),
                                    ("protocol", "protocol"),
                                )
                            )

                        run = next((r for r in data["runs"] if matches(r)), None)
                        self.api(
                            200,
                            {
                                "run": run,
                                "findings": [f for f in data["findings"] if matches(f)],
                            },
                        ) if run else self.api(404, {"error": "Unknown run"})
                    elif not part:
                        self.api(200, data)
                    else:
                        self.api(404, {"error": "Unknown report view"})
            elif path == "/api/jobs/current":
                with s.lock:
                    current = next(
                        (k for k, job in reversed(s.jobs.items()) if not job.done()),
                        None,
                    )
                self.api(200, job_status(s, current) if current else None)
            elif path.startswith("/api/jobs/") and path.endswith("/events"):
                job = path.split("/")[-2]
                if job not in s.jobs:
                    return self.api(404, {"error": "Unknown job"})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                cursor = 0
                try:
                    while True:
                        with s.lock:
                            state = job_status(s, job)
                            events = s.events[job][cursor:]
                        cursor += len(events)
                        if state["status"] != "running":
                            counts = (
                                s.jobs[job].result()
                                if state["status"] == "done"
                                else None
                            )
                            events.append(
                                {
                                    "type": "done",
                                    **state,
                                    **(
                                        {"counts": counts} if counts is not None else {}
                                    ),
                                }
                            )
                        for event in events:
                            self.wfile.write(
                                ("data: " + json_text(event) + "\n\n").encode()
                            )
                        self.wfile.flush()
                        if state["status"] != "running":
                            break
                        time.sleep(0.25)
                except (BrokenPipeError, ConnectionResetError):
                    return
            elif path.startswith("/jobs/"):
                job = path.split("/")[-1]
                with s.lock:
                    task = s.jobs.get(job)
                if task is None:
                    if (safe_child(s.out, job) / "results.json").is_file():
                        self.send_response(303)
                        self.send_header("Location", "/reports/" + quote(job))
                        self.end_headers()
                        return
                    return self.send(
                        404, page("任务不存在", '<a href="/">返回工作台</a>')
                    )
                if not task.done():
                    with s.lock:
                        events = s.events[job]
                        plan = next(
                            (e["total"] for e in events if e["type"] == "plan"), 0
                        )
                        completed = sum(e["type"] == "run" for e in events)
                    progress = f'<section class="panel"><h2>采集进度</h2><p>已完成 {completed} / {plan} 条测量</p><progress value="{completed}" max="{max(plan, 1)}"></progress></section>'
                    return self.send(200, page("检测中", progress, True))
                error = task.exception()
                if error:
                    return self.send(500, page("检测失败", escape(str(error))))
                self.send(
                    200,
                    page(
                        "检测完成",
                        f'<section class="panel"><a class="primary" href="/reports/{quote(job)}">查看报告</a></section>',
                    ),
                )
            elif path.startswith("/reports/"):
                parts = path.split("/")
                if len(parts) == 3:
                    folder = safe_child(s.out, unquote(parts[2]))
                    if not (folder / "results.json").is_file():
                        return self.send(
                            404, page("报告不存在", '<a href="/">返回工作台</a>')
                        )
                    data = read_results(folder)
                    return self.send(
                        200,
                        report_page(
                            folder.name,
                            data,
                            diagnosis(
                                data,
                                s.catalog.profiles.values(),
                                operators=s.catalog.operators,
                            ),
                        ),
                    )
                if len(parts) != 4 or parts[3] not in (
                    "report.html",
                    "customer.html",
                    "report.md",
                    "results.json",
                ):
                    return self.send(404, "Not found")
                report = next(
                    (p for p in self.reports() if quote(p.name) == parts[2]), None
                )
                f = report / parts[3] if report else None
                if (
                    not f
                    or not f.is_file()
                    or not f.resolve().is_relative_to(s.out.resolve())
                ):
                    return self.send(404, "Not found")
                self.send(
                    200,
                    f.read_bytes(),
                    {
                        "html": "text/html; charset=utf-8",
                        "json": "application/json",
                        "md": "text/plain; charset=utf-8",
                    }[f.suffix[1:]],
                )
            else:
                self.send(404, "Not found")
        except (ValueError, KeyError, OSError) as e:
            self.send(400, page("错误", escape(str(e))))

    def do_PUT(self):
        self.write_request()

    def do_DELETE(self):
        self.write_request()

    def do_POST(self):
        self.write_request()

    def write_request(self):
        if not self.authorized_host():
            return self.send(403, "Invalid host")
        origin = self.headers.get("Origin")
        if origin and origin != "http://" + self.headers["Host"]:
            return self.send(403, "Invalid origin")
        s = self.server
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 <= size <= 65536 or (
                size == 0 and not self.path.startswith("/api/")
            ):
                return self.send(413, "Invalid form length")
            raw = self.rfile.read(size)
            if self.path.startswith("/api/"):
                if self.headers.get("x-gwprobe") != "1":
                    return self.api(403, {"error": "Missing x-gwprobe header"})
                body = json.loads(raw or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("Expected a JSON object")
                parts = urlsplit(self.path).path.split("/")
                if self.command in ("PUT", "DELETE"):
                    if len(parts) != 4 or parts[2] != "targets":
                        return self.api(404, {"error": "Unknown endpoint"})
                    with s.lock:
                        update_target(
                            s.config,
                            unquote(parts[3]),
                            body if self.command == "PUT" else None,
                        )
                        payload = self.config_payload()
                    return self.api(200, payload)
                if self.path == "/api/probe-models":
                    return self.api(200, discover_models(body))
                if self.path == "/api/jobs/preview":
                    return self.api(200, prepare(s, body)[0])
                if self.path == "/api/jobs":
                    return self.api(200, {"id": submit(s, body)})
                if len(parts) == 5 and parts[2] == "jobs" and parts[4] == "cancel":
                    s.cancels[parts[3]].set()
                    return self.api(200, {"ok": True})
                if len(parts) == 5 and parts[2] == "reports" and parts[4] == "baseline":
                    data = read_results(safe_child(s.out, unquote(parts[3])))
                    save_baseline(
                        safe_child(s.baselines, body["name"]), data, body["target"]
                    )
                    return self.api(200, self.snapshots())
                return self.api(404, {"error": "Unknown endpoint"})
            if self.command != "POST":
                return self.send(405, "Unsupported method")
            fields = parse_qs(raw.decode())

            def val(k):
                return fields.get(k, [""])[0]

            if not compare_digest(val("token"), s.token):
                return self.send(403, "Invalid form token")
            qs = fields.get("protocol", [])
            if self.path not in ("/targets", "/run"):
                return self.send(404, "Not found")
            if not qs or set(qs) - set(PROTOCOLS):
                return self.send(400, "Choose a supported protocol")
            if self.path == "/targets":
                with s.lock:
                    update_target(
                        s.config,
                        val("name"),
                        {
                            "base_url": val("base_url"),
                            "models": dict.fromkeys(qs, val("model")),
                            "api_key_env": val("api_key_env"),
                            "protocols": qs,
                        },
                    )
                dest = "/targets"
            else:
                preset = val("preset")
                probes = s.catalog.select(
                    [p for p in val("only").split(",") if p],
                    "high" if PRESETS[preset]["high"] else "low",
                    preset,
                )
                if not probes:
                    return self.send(400, "No matching probes")
                name = val("target")
                job = submit(
                    s,
                    {
                        "kind": "run" if name else "selfcheck",
                        "preset": preset,
                        "targets": [name] if name else [],
                        "baseline": val("baseline"),
                        "baseline_dir": val("baseline_dir"),
                        "probes": [p["id"] for p in probes],
                        "protocols": qs,
                    },
                )
                dest = "/jobs/" + job
            self.send_response(303)
            self.send_header("Location", dest)
            self.end_headers()
        except ScopeChanged as e:
            self.api(409, {"error": str(e)})
        except (ValueError, TypeError, KeyError, OSError, yaml.YAMLError) as e:
            if self.path.startswith("/api/"):
                return self.api(400, {"error": str(e)})
            self.send(400, page("错误", escape(str(e))))


def serve(catalog, args):
    server = ThreadingHTTPServer((args.host, args.port), Console)
    server.lock, server.catalog, server.config, server.out = (
        Lock(),
        catalog,
        args.targets,
        Path("out"),
    )
    server.baselines = Path("baselines")
    server.cancels, server.kinds, server.events = {}, {}, {}
    server.token, server.jobs, server.pool = (
        secrets.token_hex(24),
        {},
        ThreadPoolExecutor(max_workers=2),
    )
    url = f"http://{args.host}:{server.server_port}"
    print(url, file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        server.pool.shutdown(wait=True, cancel_futures=True)
