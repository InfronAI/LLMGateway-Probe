"""Stable probe digests, immutable baseline generations and integer search intervals."""

import hashlib
import json
import math
import re
import secrets
import shutil
import time
from pathlib import Path

from gwprobe.storage import PROTOCOLS, atomic_text, json_text


def digest(probe):
    data = {k: v for k, v in probe.items() if k not in ("file", "title", "description")}

    # Persist integer-valued JSON numbers in the same form as historical snapshots.
    def numbers(value):
        if isinstance(value, float) and value.is_integer() and abs(value) < 1e21:
            return int(value)
        if isinstance(value, list):
            return [numbers(v) for v in value]
        if isinstance(value, dict):
            return {k: numbers(v) for k, v in value.items()}
        return value

    stable = json.dumps(
        numbers(data), ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return hashlib.sha256(stable.encode()).hexdigest()


def load_baseline(path):
    path = Path(path)
    index = path / "index.json"
    generation = (
        json.loads(index.read_text(encoding="utf-8")).get("generation")
        if index.exists()
        else None
    )
    if generation is not None:
        if not re.fullmatch(r"runs-[a-zA-Z0-9]+", generation):
            raise ValueError("Invalid baseline generation")
        path = path / generation
    result = {}
    if not path.is_dir():
        raise ValueError(f"Baseline directory not found: {path}")
    for f in path.glob("*.json"):
        if f.name == "index.json":
            continue
        r = json.loads(f.read_text(encoding="utf-8"))
        key = r["probe_id"], r["protocol"]
        if (
            key in result
            or key[1] not in PROTOCOLS
            or not isinstance(r.get("turns"), list)
        ):
            raise ValueError(f"Invalid baseline record: {f}")
        result[key] = r
    return result


def save_baseline(path, data, target):
    root = Path(path)
    runs = [r for r in data["runs"] if r["target"] == target]
    if not runs:
        raise ValueError(f"No baseline records for {target}")
    probes = {p["id"]: p for p in data.get("probes", [])}
    folder = root / ("runs-" + secrets.token_hex(8))
    folder.mkdir(parents=True)
    try:
        for r in runs:
            name, q = r["probe_id"], r["protocol"]
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or q not in PROTOCOLS:
                raise ValueError("Invalid baseline record name")
            file = folder / f"{name}.{q}.json"
            if file.exists():
                raise ValueError(f"Duplicate baseline record: {name}/{q}")
            record = {k: v for k, v in r.items() if k != "baseline"}
            if name in probes:
                record["probe_digest"] = digest(probes[name])
            atomic_text(file, json_text(record))
        atomic_text(
            root / "index.json",
            json_text(
                {
                    "target": target,
                    "created": data["finished"],
                    "runs": len(runs),
                    "generation": folder.name,
                }
            ),
        )
    except BaseException:
        shutil.rmtree(folder)
        raise


def compare_limits(a, b):
    if (
        not a
        or not b
        or any(x.get("ignored") or x["bounded"] == "inconclusive" for x in (a, b))
    ):
        return {"relation": "unknown"}
    if a["bounded"] == b["bounded"] == "exact":
        delta = a["value"] - b["value"]
        return {
            "relation": "equal" if not delta else "stricter" if delta < 0 else "looser",
            "delta": delta,
        }
    for x, y, relation in ((a, b, "stricter"), (b, a, "looser")):
        if "first_reject" in x and "value" in y and x["first_reject"] <= y["value"]:
            return {"relation": relation}
    return {"relation": "overlap"}


def search_limit(spec, trial):
    lo = hi = None
    minimum, maximum = spec["min"], spec["max"]
    n = max(minimum, min(maximum, spec.get("start", minimum)))
    result = {"var": spec.get("var", "n"), "trials": [], "bounded": "inconclusive"}
    growth = max(1.5, spec.get("growth", 2))
    cap = max(1, spec.get("max_trials", 24))
    while len(result["trials"]) < cap:
        for attempt in range(3):
            o = trial(n)
            status = o["status"]
            verdict = (
                "ok"
                if o.get("ok")
                else "reject"
                if status in spec.get("reject_status", [400, 413, 422])
                else "inconclusive"
            )
            if o.get("ignored"):
                result["ignored"] = True
            if verdict != "inconclusive" or result.get("ignored") or attempt == 2:
                break
            time.sleep(spec.get("retry_delay_ms", 400 * (attempt + 1)) / 1000)
        result["trials"].append(
            {
                "n": n,
                "status": status,
                "verdict": verdict,
                **({"message": o["message"]} if o.get("message") else {}),
            }
        )
        if verdict == "inconclusive":
            result["bounded"] = "inconclusive"
            break
        if verdict == "ok":
            lo = result["value"] = n
        else:
            hi = result["first_reject"] = n
            result["reject_status"] = status
            if o.get("message"):
                result["reject_message"] = o["message"]
        if lo == maximum:
            result["bounded"] = "at_least_max"
            break
        if hi == minimum:
            result["bounded"] = "below_min"
            break
        if lo is not None and hi is not None:
            if hi - lo <= 1:
                result["bounded"] = "exact"
                break
            n = (lo + hi) // 2
        elif lo is None:
            n = max(minimum, math.floor(hi / growth))
        else:
            n = min(maximum, max(lo + 1, math.ceil(lo * growth)))
        result["bounded"] = "range"
    return result
