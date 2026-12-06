"""Exercise the packaged web and specification entry points locally."""

import argparse
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

urlopen = build_opener(ProxyHandler({})).open

from http.server import ThreadingHTTPServer

from gwprobe.catalog.loader import Catalog
from gwprobe.catalog.specifications import sdk_definitions, specs_command
from gwprobe.reference.server import mock_server
from gwprobe.storage import atomic_text
from gwprobe.web import Console


class Tools(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = Catalog()

    def test_discovery_and_sdk_are_read_without_import(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdk = root / "sdk"
            atomic_text(
                sdk / "types.py",
                'raise RuntimeError("Must never import an SDK fixture")\nclass MessageCreateParamsBase:\n    style: Literal["short", "long"]\n',
            )
            self.assertEqual(
                sdk_definitions(sdk)["MessageCreateParamsBase"]["properties"]["style"][
                    "enum"
                ],
                ["short", "long"],
            )
            spec = root / "gemini.json"
            spec.write_text(
                json.dumps(
                    {
                        "schemas": {
                            "GenerateContentRequest": {
                                "type": "object",
                                "properties": {"newField": {"type": "string"}},
                            }
                        },
                        "resources": {
                            "models": {
                                "methods": {
                                    "generateContent": {
                                        "request": {"$ref": "GenerateContentRequest"}
                                    }
                                }
                            }
                        },
                    }
                )
            )
            a = argparse.Namespace(
                gemini=spec,
                openai=None,
                openai_sdk=None,
                anthropic_sdk=None,
                out=root / "packs/generated",
                command="spec-gen",
            )
            self.assertEqual(specs_command(self.catalog, a), 0)
            self.assertTrue(list((a.out / "probes").glob("*.yaml")))
            a.command = "spec-diff"
            a.out = root / "audit"
            a.tier = "all"
            a.update = a.check = False
            self.assertEqual(specs_command(self.catalog, a), 0)
            self.assertTrue(
                any(
                    r["name"] == "newField"
                    for r in json.loads(
                        (a.out / "spec-diff.json").read_text(encoding="utf-8")
                    )["uncovered"]
                )
            )

    def test_local_console_host_and_csrf(self):
        with (
            TemporaryDirectory() as tmp,
            ThreadingHTTPServer(("127.0.0.1", 0), Console) as server,
        ):
            root = Path(tmp)
            server.catalog, server.out, server.config, server.lock, server.token = (
                self.catalog,
                root / "reports",
                root / "targets.yaml",
                Lock(),
                "test",
            )
            server.baselines = root / "baselines"
            t = Thread(target=server.serve_forever, daemon=True)
            t.start()
            url = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(url) as resp:
                    self.assertIn("运行检测", resp.read().decode())
                with self.assertRaises(HTTPError) as err:
                    urlopen(
                        Request(url + "/api/config", headers={"Host": "other.invalid"})
                    )
                self.assertEqual(err.exception.code, 403)
                with self.assertRaises(HTTPError) as err:
                    urlopen(Request(url + "/targets", data=b"token=wrong"))
                self.assertEqual(err.exception.code, 403)
            finally:
                server.shutdown()
                t.join()

    def test_json_job_evidence_and_saved_baseline(self):
        with (
            TemporaryDirectory() as tmp,
            ThreadPoolExecutor(max_workers=1) as pool,
            ThreadingHTTPServer(("127.0.0.1", 0), Console) as server,
        ):
            root = Path(tmp)
            server.catalog, server.out, server.config, server.baselines = (
                self.catalog,
                root / "reports",
                root / "targets.yaml",
                root / "baselines",
            )
            server.events = {}
            server.lock, server.jobs, server.cancels, server.kinds, server.pool = (
                Lock(),
                {},
                {},
                {},
                pool,
            )
            th = Thread(target=server.serve_forever, daemon=True)
            th.start()
            url = f"http://127.0.0.1:{server.server_port}"

            def post(path, body, method="POST"):
                request = Request(
                    url + path,
                    method=method,
                    data=json.dumps(body).encode(),
                    headers={"x-gwprobe": "1", "Content-Type": "application/json"},
                )
                with urlopen(request, timeout=10) as response:
                    return json.load(response)

            try:
                req = {
                    "kind": "selfcheck",
                    "probes": ["A1-single-tool-roundtrip"],
                    "protocols": ["openai_chat"],
                }
                self.assertEqual(post("/api/jobs/preview", req)["pairs"], 1)
                job = post("/api/jobs", req)["id"]
                server.jobs[job].result(timeout=12)
                with urlopen(url + "/?filter=mock") as response:
                    self.assertIn("/reports/" + job, response.read().decode())
                with urlopen(url + "/reports/" + job) as response:
                    self.assertIn("Mock 测量", response.read().decode())
                with urlopen(url + "/?filter=issues") as response:
                    self.assertNotIn("/reports/" + job, response.read().decode())

                with urlopen(url + f"/api/jobs/{job}/events") as response:
                    events = [
                        json.loads(line[6:])
                        for line in response.read().splitlines()
                        if line.startswith(b"data: ")
                    ]
                self.assertEqual(
                    [ev["type"] for ev in events], ["plan", "run", "run", "done"]
                )
                self.assertEqual(events[-1]["counts"]["inconclusive"], 0)
                with urlopen(
                    url
                    + f"/api/reports/{job}/evidence?probe=A1-single-tool-roundtrip&protocol=openai_chat&target=direct"
                ) as response:
                    data = json.load(response)
                    self.assertEqual(len(data["run"]["turns"]), 2)
                    self.assertFalse(data["findings"])
                baselines = post(
                    f"/api/reports/{job}/baseline",
                    {"name": "recorded", "target": "direct"},
                )
                self.assertEqual(baselines[0]["name"], "recorded")
                with mock_server() as upstream:
                    secret = "fixture-only-test"
                    form = {
                        "base_url": upstream + "/v1/chat/completions",
                        "protocols": ["openai_chat"],
                        "models": {"openai_chat": "mock-model"},
                        "api_key": secret,
                    }
                    saved = post("/api/targets/demo", form, "PUT")
                    self.assertTrue(saved["targets"][0]["key_set"])
                    self.assertNotIn(secret, json.dumps(saved))
                    self.assertNotIn(secret, server.config.read_text(encoding="utf-8"))
                    self.assertIn("DEMO_API_KEY=" + secret, (root / ".env").read_text(encoding="utf-8"))
                    discovered = post("/api/probe-models", form)
                    self.assertEqual(discovered["models"], ["mock-model"])
                    self.assertEqual(discovered["detected_protocol"], "openai_chat")
                    inline_req = {
                        **req,
                        "kind": "run",
                        "inline_target": {
                            "name": "inline",
                            "base_url": upstream,
                            "model": "mock-model",
                            "api_key": "temporary-test-value",
                        },
                    }
                    preview = post("/api/jobs/preview", inline_req)
                    with self.assertRaises(HTTPError) as err:
                        post("/api/jobs", {**inline_req, "revision": "stale"})
                    self.assertEqual(err.exception.code, 409)
                    inline_job = post(
                        "/api/jobs", {**inline_req, "revision": preview["revision"]}
                    )["id"]
                    server.jobs[inline_job].result(timeout=12)
                    result = (server.out / inline_job / "results.json").read_text(encoding="utf-8")
                    self.assertNotIn("temporary-test-value", result)
                    self.assertEqual(json.loads(result)["targets"], ["inline"])
                    self.assertFalse(post("/api/targets/demo", {}, "DELETE")["targets"])

            finally:
                server.shutdown()
                th.join()

    def test_native_pack_plugin(self):
        from gwprobe.analysis.identity import evaluate_rule
        from gwprobe.engine.runner import run_probe
        from gwprobe.protocols.requests import CHAT

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pack = root / "local"
            atomic_text(
                pack / "plugin.py",
                "def register(catalog):\n    catalog.register_generator('answer', lambda args: 'sample')\n    catalog.register_op('equals_local', lambda left, right: left == right)\n    catalog.register_script('local_reply', lambda protocol, body, tools: {'text': 'native fixture'})\n",
            )
            atomic_text(
                pack / "probes/local.yaml",
                "id: TEST-local\ntitle: Native plugin\nmock_script: local_reply\nrequest:\n  messages: [{role: user, content: {$gen: answer}}]\n",
            )
            catalog = Catalog(pack_dirs=[root], include=["local"])
            p = catalog.probes["TEST-local"]
            self.assertEqual(p["request"]["messages"][0]["content"], "sample")
            rule = {"signal": "local", "op": "equals_local", "value": "sample"}
            self.assertTrue(
                evaluate_rule(
                    rule,
                    {"local": [{"value": "sample", "probes": []}]},
                    catalog.operators,
                )[0]
            )
            with mock_server(scripts=catalog.scripts) as url:
                target = {
                    "name": "local",
                    "base_url": url,
                    "models": {CHAT: "mock"},
                    "protocols": [CHAT],
                    "upstream_mock": {"journal_url": url},
                }
                self.assertEqual(
                    run_probe(p, target, CHAT)["turns"][0]["ir"]["text"],
                    "native fixture",
                )
