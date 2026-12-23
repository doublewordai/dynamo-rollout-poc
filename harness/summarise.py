#!/usr/bin/env python3
"""Write a Markdown table of every run_case.py output in a run directory."""
import argparse
import json
import os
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


def render(results: Path) -> str:
    rows = [
        "| Case | Router | Fault in candidate | Outcome | Server count while held "
        "| Unpinned before release (server) | Probe hits before release | "
        "Probe hits after release | Client errors |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for d in sorted(p for p in results.iterdir() if (p / "summary.json").exists()):
        s = json.loads((d / "summary.json").read_text())
        lk = leak_check(d)
        counted = lk["server_validator_count"] or {}
        rows.append(
            f"| {d.name} | {s['mode']} | {fault(s)} "
            f"| {outcome(s)} "
            f"| {lk['server_candidate_requests_while_held']} "
            f"| {counted.get('unpinned_requests', 'n/a')} "
            f"| {lk['probe_candidate_hits_before_release']}/{lk['probe_before_release']} "
            f"| {lk['probe_candidate_hits_after_release']}/{lk['probe_after_release']} "
            f"| {lk['probe_errors']} |"
        )
    return "\n".join(rows) + "\n"


def main(results: Path, output: Path) -> None:
    document = render(results)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(document)
    temporary.replace(output)
    print(document, end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("results", nargs="?", type=Path, default=default_results())
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    main(args.results, args.output or args.results / "aggregate.md")
