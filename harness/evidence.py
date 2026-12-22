#!/usr/bin/env python3
"""Build a sanitized, aggregate evidence document from harness results."""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def default_results() -> Path:
    root = Path(os.environ.get("ROLLOUT_ROOT", str(REPO / ".rollout")))
    if not root.is_absolute():
        root = REPO / root
    return root / "runs"


cache_root = default_results().parent / "cache" / "python"
cache_root.mkdir(parents=True, exist_ok=True)
sys.pycache_prefix = str(cache_root)
sys.path.insert(0, str(Path(__file__).resolve().parent))
from leak_check import main as leak_check  # noqa: E402

PRIVATE_TEXT = re.compile(
    r"/Users/|/home/|/private/|[A-Za-z]:\\|(?:\d{1,3}\.){3}\d{1,3}"
)
OMITTED = (
    ".log",
    "metrics-",
    "probe.jsonl",
    "validator.jsonl",
    "validator.stdout.jsonl",
    "validator.stderr.txt",
)
EVENT_FIELDS = {
    "check_passed": ("check", "frontend", "worker", "status"),
    "isolation_counted": (
        "method",
        "authoritative",
        "scope",
        "snapshot_at",
        "candidate_generate_requests",
        "pinned_requests_served",
        "unpinned_requests",
    ),
    "release_attempted": ("worker_id",),
    "candidate_released": ("worker_id", "request_elapsed_ms"),
    "release_observed": ("frontend", "worker_id", "attempts", "elapsed_ms"),
    "validation_accepted": ("worker_id",),
    "validation_rejected": ("worker_id",),
    "validation_failed": ("worker_id", "release_state"),
}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def validator_result(run: Path) -> dict:
    results = list((run / "validator-artifacts").glob("*/result.json"))
    if len(results) != 1:
        return {}
    return json.loads(results[0].read_text())


def omitted_hashes(run: Path) -> dict[str, str]:
    files = [
        path
        for path in run.rglob("*")
        if path.is_file()
        and (
            path.name.endswith(OMITTED[0])
            or path.name.startswith(OMITTED[1])
            or path.name in OMITTED[2:]
        )
    ]
    return {
        path.relative_to(run).as_posix(): sha256_file(path)
        for path in sorted(files)
    }


def selected_events(result: dict) -> list[dict]:
    selected = []
    for event in result.get("events", []):
        name = event.get("event")
        if name not in EVENT_FIELDS:
            continue
        selected.append(
            {
                "event": name,
                "timestamp": event.get("timestamp"),
                **{key: event.get(key) for key in EVENT_FIELDS[name]},
            }
        )
    return selected


def assert_sanitized(value: object) -> None:
    encoded = json.dumps(value, sort_keys=True)
    match = PRIVATE_TEXT.search(encoded)
    if match:
        raise ValueError(f"evidence contains disallowed host detail: {match.group(0)}")


def case_evidence(run: Path) -> dict:
    summary = json.loads((run / "summary.json").read_text())
    result = validator_result(run)
    leak = leak_check(run)
    counted = leak.get("server_validator_count") or {}
    manifest = result.get("manifest", {})
    evidence = {
        "case": summary["case"],
        "mode": summary.get("mode"),
        "model": summary.get("model"),
        "hardware": summary.get("hardware", "unspecified"),
        "command": summary.get("command", []),
        "outcome": result.get("outcome", summary.get("validator_outcome")),
        "release_state": result.get("release", {}).get("state"),
        "candidate_requests": counted.get("candidate_generate_requests"),
        "pinned_accounted": counted.get("pinned_requests_served"),
        "unexplained": counted.get("unpinned_requests"),
        "client_errors": leak.get("probe_errors"),
        "validator_seconds": summary.get("validator_seconds"),
        "revisions": {
            "dynamo": summary.get("dynamo_commit"),
            "validator": manifest.get("validator_commit", summary.get("poc_commit")),
        },
        "provenance": summary.get("provenance", {}),
        "events": selected_events(result),
        "omitted_file_sha256": omitted_hashes(run),
    }
    assert_sanitized(evidence)
    return evidence


def build(results: Path) -> dict:
    cases = [
        case_evidence(run)
        for run in sorted(results.iterdir())
        if (run / "summary.json").is_file()
    ]
    return {"schema_version": 1, "cases": cases}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("results", nargs="?", type=Path, default=default_results())
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    document = build(args.results)
    encoded = json.dumps(document, indent=2, sort_keys=True) + "\n"
    output = args.output or args.results / "evidence.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(encoded)
    temporary.replace(output)
    print(encoded, end="")


if __name__ == "__main__":
    main()
