"""Replay paired HTTP records captured from the original synthetic fault suite.

The fixture contains requests, responses and controlled upstream observations.
Both sides are decoded by the current adapters before evaluating each case.
"""

import copy
import gzip
import json
import unittest
from pathlib import Path

from gwprobe.analysis.assessment import findings
from gwprobe.catalog.loader import Catalog
from gwprobe.protocols.responses import parse, parse_stream


def decode(record):
    for turn in [*record["turns"], *([record["twin"]] if "twin" in record else [])]:
        exchange = turn["exchange"]
        protocol = record["protocol"]
        turn["ir"] = (
            parse_stream(protocol, exchange["status"], exchange["events"])
            if "events" in exchange
            else parse(
                protocol, exchange["status"], exchange.get("json", exchange.get("raw"))
            )
        )
    return record


class RecordedCompatibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probes = Catalog().probes
        with gzip.open(
            Path(__file__).with_name("fixtures") / "compatibility_cases.json.gz",
            "rt",
            encoding="utf-8",
        ) as stream:
            cls.cases = json.load(stream)

    def test_observed_differences_and_clean_controls(self):
        self.assertEqual(len(self.cases), 104)
        self.assertEqual(len({case["id"] for case in self.cases}), 57)
        for sample in self.cases:
            with self.subTest(fault=sample["id"], mode=sample["mode"]):
                p = self.probes[sample["probe"]]
                affected = decode(sample["run"])
                direct = decode(sample["baseline"])
                codes = set(sample["detection_codes"])
                self.assertTrue(
                    codes
                    & {
                        f["code"]
                        for f in findings(p, affected, direct)
                        if f["label"] != "INCONCLUSIVE"
                    }
                )
                self.assertFalse(
                    codes
                    & {
                        f["code"]
                        for f in findings(p, direct, direct)
                        if f["label"] != "INCONCLUSIVE"
                    }
                )

    def test_reserialized_tool_arguments_preserve_meaning(self):
        from gwprobe.analysis.journal import compare_journal

        q = "openai_chat"
        payload = {"messages": [{"role": "user", "content": "test"}]}
        args = {"a": 1, "b": 2}
        ir = parse(
            q,
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "c",
                                    "type": "function",
                                    "function": {
                                        "name": "read",
                                        "arguments": json.dumps(args, indent=2),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        )
        run = {
            "protocol": q,
            "turns": [{"ir": ir, "exchange": {"request_body": payload}}],
            "mock": [
                {
                    "turn": 1,
                    "protocol": q,
                    "status": 200,
                    "body": copy.deepcopy(payload),
                    "emitted": [{"name": "read", "args": '{"b":2,"a":1}'}],
                }
            ],
        }
        issues = []
        compare_journal({}, run, lambda *args, **kwargs: issues.append(args))
        self.assertEqual(issues, [])
