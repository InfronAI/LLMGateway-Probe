"""Batch independent structured-output checks, rerunning ambiguous members alone."""

import json
import secrets
from collections import defaultdict
from copy import deepcopy

from gwprobe.analysis.assessment import schema_matches
from gwprobe.analysis.identity import at
from gwprobe.storage import json_text


def eligible(p, q, target):
    schema = at(p, "request.response_format.schema") or {}
    return (
        p.get("classify") == "schema"
        and schema.get("type") == "object"
        and set(schema.get("properties", {})) == {"v"}
        and not set(schema) & {"$defs", "definitions", "if"}
        and not set(p) & {"agent", "followup", "http", "limit", "extra", "raw"}
        and p.get("samples", 1) == 1
        and not p["id"].endswith(
            ("additional-properties-false", "recursive-ref", "optional-property")
        )
        and not p.get("reference", {}).get(q, "").startswith("rejected")
        and q in target["protocols"]
        and target.get("models", {}).get(q)
        and not (
            p.get("real_only")
            and target.get("upstream_mock")
            or p.get("mock_only")
            and not target.get("upstream_mock")
        )
    )


def run_groups(plan, target, run_one, pool):
    groups = defaultdict(list)
    singles = []
    for p, q in plan:
        if eligible(p, q, target):
            groups[q].append(p)
        else:
            singles.append((p, q))

    def batch(members, q):
        if len(members) == 1:
            return [run_one((members[0], q))]
        uid = secrets.token_hex(6)
        props = {
            f"k{i}": at(p, "request.response_format.schema.properties.v")
            for i, p in enumerate(members)
        }
        p = deepcopy(members[0])
        p.update(
            id="__BATCH-" + uid,
            mock_script="json_output",
            request={
                "messages": [
                    {
                        "role": "user",
                        "content": "Return a JSON object matching the specified schema, populating every required property.",
                    }
                ],
                "max_tokens": max(400, 128 * len(props)),
                "response_format": {
                    "name": "batch_result",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": props,
                        "required": list(props),
                        "additionalProperties": False,
                    },
                },
            },
        )
        r = run_one((p, q))
        ir = r["turns"][-1]["ir"] if r["turns"] else {}
        if ir.get("status") in (400, 413, 422):
            mid = (len(members) + 1) // 2
            return batch(members[:mid], q) + batch(members[mid:], q)
        try:
            val = (
                json.loads(ir.get("text", ""))
                if ir.get("ok")
                and ir.get("finish") not in ("length", "refusal", "content_filter")
                else None
            )
        except ValueError:
            val = None
        out = []
        for i, m in enumerate(members):
            k = f"k{i}"
            valid = (
                isinstance(val, dict)
                and k in val
                and schema_matches(json_text(val[k]), props[k])
            )
            entry = (
                {
                    **r,
                    "run_id": r["run_id"] + "_" + k,
                    "probe_id": m["id"],
                    "outcome": "enforced",
                    "notes": ["Verified in composite schema " + uid],
                }
                if valid
                else run_one((m, q))
            )
            entry["batch"] = {"id": uid, "size": len(members), "bisected": not valid}
            out.append(entry)
        return out

    rows = list(pool.map(run_one, singles))
    for q, group in groups.items():
        for i in range(0, len(group), 6):
            rows.extend(batch(group[i : i + 6], q))
    indexed = {(r["probe_id"], r["protocol"]): r for r in rows}
    return [indexed[p["id"], q] for p, q in plan]
