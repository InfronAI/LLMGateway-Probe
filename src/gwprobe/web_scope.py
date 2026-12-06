"""Describe the requests a user is about to start using the same skip rules as the runner."""

from gwprobe.engine.grouping import eligible
from gwprobe.engine.runner import skip_reason


def describe(probes, protocols, routes, grouped):
    counts = dict(target=0, baseline=0, skipped=0, fixed_requests=0, adaptive_runs=0)
    entries = []
    summaries = {}
    for probe in probes:
        qs = [q for q in probe["protocols"] if q in protocols]
        entry = {
            k: v
            for k, v in probe.items()
            if k
            in (
                "id",
                "title",
                "group",
                "description",
                "cost",
                "oracle",
                "pack",
                "scope",
                "expect",
                "expect_each",
                "expect_first",
                "expect_by_protocol",
                "expect_rate",
                "compare",
                "classify",
                "reference",
                "limit",
                "expect_limit",
            )
        }
        turns = (
            probe["agent"].get("max_turns", 8)
            if "agent" in probe
            else 2
            if probe.get("followup")
            else 1
        )
        entry.update(
            protocols=qs,
            turns=turns,
            samples=probe.get("samples", 1),
            twin=bool(probe.get("twin")),
            target=0,
            baseline=0,
            skipped=0,
        )
        for phase, target in routes:
            for q in qs:
                key = phase, target["name"], q
                route = summaries.setdefault(
                    key,
                    {
                        "name": target["name"],
                        "phase": phase,
                        "protocol": q,
                        "model": target["models"].get(q),
                        "runs": 0,
                        "skipped": 0,
                        "skips": {},
                    },
                )
                reason = skip_reason(probe, target, q)
                if reason:
                    route["skips"][reason] = route["skips"].get(reason, 0) + 1
                    route["skipped"] += 1
                    entry["skipped"] += 1
                    counts["skipped"] += 1
                    continue
                route["runs"] += 1
                entry[phase] += 1
                counts[phase] += 1
                if (
                    turns > 1
                    or probe.get("limit")
                    or (grouped and eligible(probe, q, target))
                ):
                    counts["adaptive_runs"] += 1
                else:
                    counts["fixed_requests"] += (
                        1 if probe.get("http") else entry["samples"] + entry["twin"]
                    )
        entries.append(entry)
    return {"entries": entries, "routes": list(summaries.values()), "counts": counts}
