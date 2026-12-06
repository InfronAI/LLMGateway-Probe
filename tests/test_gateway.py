"""Regression checks for the Python implementation and the published wire catalog."""

import copy
import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gwprobe.analysis.assessment import findings
from gwprobe.analysis.reporting import diagnosis, diff, failed_gate
from gwprobe.catalog.generators import expand
from gwprobe.catalog.loader import Catalog, substitute
from gwprobe.engine.baselines import load_baseline, save_baseline, search_limit
from gwprobe.engine.runner import suite
from gwprobe.protocols.requests import ANTHROPIC, CHAT, render
from gwprobe.protocols.responses import parse, parse_stream, sse_frames
from gwprobe.protocols.transport import redact
from gwprobe.reference.server import mock_server
from gwprobe.storage import PROTOCOLS, read_results

ROOT = Path(__file__).resolve().parents[1]


def checksum(obj):
    def normalize(value):
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, list):
            return [normalize(v) for v in value]
        if isinstance(value, dict):
            return {k: normalize(v) for k, v in value.items()}
        return value

    return hashlib.sha256(
        json.dumps(
            normalize(obj), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


class CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = Catalog()

    def test_published_catalog_and_wire_requests(self):
        golden = json.loads(
            (ROOT / "tests/fixtures/catalog_digests.json").read_text(encoding="utf-8")
        )
        definitions = {}
        requests = {q: {} for q in PROTOCOLS}
        for name, p in self.c.probes.items():
            if name.startswith("KR-claude-"):
                continue
            definitions[name] = {k: v for k, v in p.items() if k != "file"}
            if l := p.get("limit"):
                p = expand(
                    substitute(
                        {k: v for k, v in p.items() if k != "limit"},
                        {l.get("var", "n"): l.get("start", l["min"])},
                    )
                )
            for q in p["protocols"]:
                requests[q][name + "/" + q] = render(p, q, "test-model")
        self.assertEqual(checksum(definitions), golden["catalog"])
        self.assertEqual(
            {q: checksum(entries) for q, entries in requests.items()},
            golden["requests"],
        )

    def test_diagnosis_questions_and_field_evidence(self):
        from gwprobe.analysis.comparison import compare_responses
        from gwprobe.catalog.presets import question_coverage

        cross_protocol = {p["id"] for p in self.c.select(preset="cross-protocol")}
        self.assertIn("E4b-json-schema-nested-nullable", cross_protocol)
        groups = list(question_coverage(self.c.probes.values()))
        self.assertEqual(
            {g["id"] for g in groups},
            {"wire_changes", "limits", "upstream", "gateway", "compatibility"},
        )
        self.assertTrue(all(min(g["by_protocol"].values()) > 0 for g in groups))
        self.assertEqual(
            {p["id"] for p in self.c.select(max_cost="high", preset="diagnosis")},
            {k for g in groups for k in g["probes"]},
        )
        probe = self.c.probes["A5-response-fields"]
        fields = {
            "openai_chat": ("usage", "completion_tokens"),
            "openai_responses": ("usage", "output_tokens"),
            "anthropic_messages": ("usage", "output_tokens"),
            "gemini_generate": ("usageMetadata", "candidatesTokenCount"),
        }
        for q, (root, key) in fields.items():
            with self.subTest(q=q):
                base = parse(q, 200, {root: {key: 12}})
                actual = parse(q, 200, {root: {key: None}})
                self.assertTrue(actual["ok"])
                for value, expected in [
                    (actual, "TYPE_CHANGED"),
                    (parse(q, 200, {root: {}}), "MISSING"),
                    (base, None),
                ]:
                    rows = []

                    def add(label, code, *args, **kwargs):
                        if code == "BASE_FIELD_" + root + "." + key:
                            rows.append((label, kwargs["evidence"]))

                    compare_responses(value, base, probe, 1, add, q)
                    self.assertEqual(
                        [r[0] for r in rows], [expected] if expected else []
                    )
                    if rows:
                        self.assertEqual(rows[0][1]["direct"], "number")

    def test_identity_needs_positive_distinguishing_evidence(self):
        from gwprobe.analysis.identity import identify, signals

        for message, expected in [
            ("litellm.BadRequestError: rejected", True),
            ("A user mentioned litellm.BadRequestError", False),
        ]:
            observation = {
                "target": "test",
                "protocol": CHAT,
                "turns": [
                    {
                        "ir": parse(CHAT, 400, {"error": {"message": message}}),
                        "exchange": {"status": 400, "headers": {}},
                    }
                ],
            }
            rows = signals({"id": "test"}, observation)
            self.assertEqual(
                any(r["id"] == CHAT + ".err.wrapper" for r in rows), expected
            )
        profiles = self.c.profiles.values()

        def signal(key, value):
            return {key: [{"value": value, "probes": ["fixture"]}]}

        self.assertNotIn(
            "best",
            identify(
                profiles, signal("openai_chat.hdr.names", ["content-type"]), "upstream"
            ),
        )
        self.assertNotIn(
            "best",
            identify(profiles, signal("openai_chat.hdr.server", "uvicorn"), "gateway"),
        )
        for name in ("vLLM", "SGLang", "llama.cpp", "one-api", "OpenRouter"):
            result = identify(
                profiles, signal("openai_chat.hdr.server", name + "/1"), "gateway"
            )
            self.assertEqual(result["best"]["family"], name)
            self.assertEqual(result["confidence"], "low")
        one = self.c.profiles["declared-vllm"]
        self.assertNotIn(
            "best",
            identify(
                [one, {**one, "id": "tie"}],
                signal("openai_chat.hdr.server", "vllm"),
                "gateway",
            ),
        )

    def test_historical_attribution_by_protocol(self):
        source = read_results(ROOT / "examples/results/litellm")
        route = diagnosis(
            source, self.c.profiles.values(), ["litellm-anth"], [ANTHROPIC], True
        )["routes"][0]
        self.assertIn("deepseek", route["upstream"]["best"]["id"].lower())
        self.assertIn("litellm", route["gateway"]["best"]["id"].lower())

    def test_roundtrips_stream_snapshot_and_corrupt_wire(self):
        probes = [
            self.c.probes[k]
            for k in ("A1-single-tool-roundtrip", "D1-stream-tool-call")
        ]
        with mock_server() as url, TemporaryDirectory() as tmp:
            t = {
                "name": "direct",
                "base_url": url,
                "api_key": "secret-value",
                "upstream_mock": {"journal_url": url},
                "protocols": PROTOCOLS,
                "models": dict.fromkeys(PROTOCOLS, "model"),
            }
            config = {"direct": t}
            data = suite(self.c, probes, config, ["direct"], PROTOCOLS)
            self.assertEqual(data["findings"], [])
            self.assertEqual({r["protocol"] for r in data["runs"]}, set(PROTOCOLS))
            self.assertTrue(
                all(
                    len(r["turns"]) >= 2
                    for r in data["runs"]
                    if r["probe_id"] == probes[0]["id"]
                )
            )
            self.assertNotIn("secret-value", json.dumps(data))
            save_baseline(tmp, data, "direct")
            first = (Path(tmp) / "index.json").read_text(encoding="utf-8")
            self.assertEqual(len(load_baseline(tmp)), 8)
            save_baseline(tmp, data, "direct")
            self.assertNotEqual(
                (Path(tmp) / "index.json").read_text(encoding="utf-8"), first
            )
            ref = suite(self.c, probes, config, ["direct"], PROTOCOLS, baseline_dir=tmp)
            self.assertEqual(ref["findings"], [])
            self.assertEqual(
                {r["baseline"]["state"] for r in ref["runs"]}, {"recorded"}
            )
            r = copy.deepcopy(
                next(
                    r
                    for r in ref["runs"]
                    if r["protocol"] == CHAT and r["probe_id"] == probes[0]["id"]
                )
            )
            r["mock"][0]["body"]["temperature"] = 0.99
            ir = r["turns"][0]["ir"]
            ir["tool_calls"][0]["arguments_type"] = "object"
            problems = findings(probes[0], r)
            codes = {f["code"] for f in problems}
            self.assertIn("TOOL_ARGUMENT_TYPE", codes)
            self.assertIn("MOCK_REQUEST_TEMPERATURE", codes)
            changed = {**ref, "findings": problems}
            self.assertTrue(failed_gate(changed, "S2"))
            self.assertEqual(len(diff(ref, changed)["regressions"]), len(problems))

    def test_cli_from_an_unrelated_working_directory(self):
        with TemporaryDirectory() as cwd:
            p = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "gwprobe",
                    "selfcheck",
                    "--only",
                    "A1-single-tool-roundtrip",
                    "--out",
                    "output",
                ],
                cwd=cwd,
                capture_output=True,
                text=True,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(len(read_results(Path(cwd) / "output")["runs"]), 4)
            self.assertTrue((Path(cwd) / "output/report.html").is_file())


class ProtocolTests(unittest.TestCase):
    def test_fragmented_sse_arguments_and_terminal(self):
        chunks = [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {"name": "read", "arguments": '{"a":'},
                                }
                            ]
                        },
                    }
                ]
            },
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": "1}"}}
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        ]
        raw = "".join("data: " + json.dumps(x) + "\r\n\r\n" for x in chunks)
        ir = parse_stream(CHAT, 200, list(sse_frames(raw)))
        self.assertEqual(ir["tool_calls"][0]["arguments"], {"a": 1})
        self.assertTrue(ir["stream"]["violations"])
        self.assertFalse(
            parse_stream(CHAT, 200, list(sse_frames(raw + "data: [DONE]\n\n")))[
                "stream"
            ]["violations"]
        )

    def test_error_envelope_and_redaction(self):
        self.assertEqual(
            parse(
                ANTHROPIC,
                400,
                {
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "missing"},
                },
            )["error"]["envelope"],
            "anthropic",
        )
        self.assertEqual(
            redact(
                {"X-Api-Key": "secret", "Set-Cookie": "token", "x-tokens-limit": "100"}
            ),
            {"x-api-key": "***", "set-cookie": "***", "x-tokens-limit": "100"},
        )

    def test_limit_retries_and_semantic_failures(self):
        spec = {"min": 1, "max": 16, "retry_delay_ms": 0}
        seen = set()

        def attempt(n):
            if n not in seen:
                seen.add(n)
                return {"status": 429}
            return {"status": 200 if n <= 7 else 400, "ok": n <= 7}

        result = search_limit(spec, attempt)
        self.assertEqual(
            (result["bounded"], result["value"], result["first_reject"]),
            ("exact", 7, 8),
        )
        ignored = search_limit(
            spec, lambda n: {"status": 200, "ok": False, "ignored": True}
        )
        self.assertEqual(ignored["bounded"], "inconclusive")
        self.assertTrue(ignored["ignored"])


if __name__ == "__main__":
    unittest.main()
