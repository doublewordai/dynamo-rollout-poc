#!/usr/bin/env python3
"""Print a Markdown table of every run_case.py output under a results directory."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from leak_check import main as leak_check  # noqa: E402

OUTCOME = {0: "released", 1: "held (rejected)", 2: "config error", 3: "no verdict"}


def outcome(summary: dict) -> str:
    recorded = summary.get("validator_outcome")
    if recorded:
        return recorded.replace("_", " ")
    return OUTCOME.get(
        summary.get("validator_exit"), summary.get("harness_error", "n/a")
    )


def fault(s: dict) -> str:
    if s.get("candidate_weights"):
        return "wrong weights"
    if s.get("candidate_hf_overrides"):
        return "engine config"
    if s.get("candidate_parser") != "hermes":
        return f"parser ({s['candidate_parser']})"
    return "none"


def main(results: Path) -> None:
    print("| Case | Router | Fault in candidate | Outcome | Server count while held "
          "| Unpinned before release (server) | Probe hits before release | "
          "Probe hits after release | Client errors |")
    print("|---|---|---|---|---|---|---|---|---|")
    for d in sorted(p for p in results.iterdir() if (p / "summary.json").exists()):
        s = json.loads((d / "summary.json").read_text())
        lk = leak_check(d)
        counted = lk["server_validator_count"] or {}
        print(f"| {d.name} | {s['mode']} | {fault(s)} "
              f"| {outcome(s)} "
              f"| {lk['server_candidate_requests_while_held']} "
              f"| {counted.get('unpinned_requests', 'n/a')} "
              f"| {lk['probe_candidate_hits_before_release']}/{lk['probe_before_release']} "
              f"| {lk['probe_candidate_hits_after_release']}/{lk['probe_after_release']} "
              f"| {lk['probe_errors']} |")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "results"))
