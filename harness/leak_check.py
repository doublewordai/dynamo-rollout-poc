#!/usr/bin/env python3
"""Count candidate traffic before and after release for one run_case.py output.

Two independent counts:
  - server: the candidate worker's own generate-request counter
    (dynamo_component_requests_total) from its /metrics snapshot taken while it
    was held, and the validator's isolation_counted event if present. These are
    authoritative: they cover every request the worker handled.
  - probe: the harness's unpinned probe requests, split at the validator's
    candidate_released event. These are sampled.

Prints one JSON object.
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

GENERATE = re.compile(r'^dynamo_component_requests_total\{([^}]*)\}\s+(\S+)$', re.M)


def generate_requests(metrics: Path) -> int | None:
    if not metrics.exists():
        return None
    found = [float(v) for labels, v in GENERATE.findall(metrics.read_text())
             if 'dynamo_endpoint="generate"' in labels]
    return int(sum(found)) if found else None


def released_status(release_state: str | None, released_at: float | None) -> bool | None:
    if release_state == "release_state_unknown":
        return None
    if release_state is None:
        return released_at is not None
    return release_state in {"released_observation_incomplete", "released_observed"}


def main(out: Path) -> dict:
    s = json.loads((out / "summary.json").read_text())
    cand = s.get("candidate_worker_id")
    released_at = None
    counted = None
    release_state = None
    result_files = list((out / "validator-artifacts").glob("*/result.json"))
    if len(result_files) == 1:
        result = json.loads(result_files[0].read_text())
        release_state = result.get("release", {}).get("state")
    events = out / "validator.stdout.jsonl"
    if events.exists():
        for line in events.read_text().splitlines():
            e = json.loads(line)
            if e["event"] == "candidate_released":
                released_at = datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).timestamp()
            elif e["event"] == "isolation_counted":
                counted = {k: e.get(k) for k in
                           ("candidate_generate_requests", "pinned_requests_served", "unpinned_requests")}

    before = after = cand_before = cand_after = errors = 0
    for line in (out / "probe.jsonl").read_text().splitlines():
        p = json.loads(line)
        errors += p["status"] != 200
        if released_at is None or p["t"] < released_at:
            before += 1
            cand_before += p["worker"] == cand
        else:
            after += 1
            cand_after += p["worker"] == cand

    return {
        "case": s["case"],
        "validator_exit": s.get("validator_exit"),
        "release_state": release_state,
        "released": released_status(release_state, released_at),
        "server_candidate_requests_while_held": generate_requests(out / "metrics-held-candidate.txt"),
        "server_validator_count": counted,
        "probe_before_release": before,
        "probe_candidate_hits_before_release": cand_before,
        "probe_after_release": after,
        "probe_candidate_hits_after_release": cand_after,
        "probe_errors": errors,
    }


if __name__ == "__main__":
    print(json.dumps(main(Path(sys.argv[1]))))
