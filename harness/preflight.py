#!/usr/bin/env python3
"""Fail before GPU allocation unless the installed native runtime is attributable."""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parent.parent
LOG_LIMIT_BYTES = 64 * 1024


def git_head(tree: str) -> str:
    result = subprocess.run(
        ["git", "-C", tree, "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", result):
        raise RuntimeError("DYNAMO_TREE did not resolve to a full commit")
    return result


def stop_processes(processes: list[subprocess.Popen]) -> None:
    for process in reversed(processes):
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    for process in processes:
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)


def bound_logs(directory: Path) -> None:
    marker = b"[... earlier preflight log bytes omitted ...]\n"
    for path in directory.glob("*.log"):
        content = path.read_bytes()
        if len(content) > LOG_LIMIT_BYTES:
            path.write_bytes(marker + content[-(LOG_LIMIT_BYTES - len(marker)) :])


def readiness_gate(
    python: str, tree: str, runtime_root: Path, diagnostics: Path
) -> dict:
    """Prove the installed native runtime keeps a CPU worker out of routing."""
    processes: list[subprocess.Popen] = []
    streams = []
    base_env = {
        **os.environ,
        "ETCD_ENDPOINTS": "http://127.0.0.1:23790",
        "NATS_SERVER": "nats://127.0.0.1:42220",
        "DYN_DISCOVERY_BACKEND": "etcd",
        "DYN_SYSTEM_PORT": "9102",
        "DYN_START_UNREADY": "true",
        "TMPDIR": str(runtime_root),
        "TMP": str(runtime_root),
        "TEMP": str(runtime_root),
    }

    def start(command: list[str], log_name: str, env: dict[str, str]) -> None:
        stream = (diagnostics / log_name).open("w")
        streams.append(stream)
        processes.append(
            subprocess.Popen(
                command,
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        )

    try:
        start(
            [
                os.environ.get("ETCD_BIN", "etcd"),
                "--data-dir",
                str(runtime_root / "etcd"),
                "--listen-client-urls",
                "http://127.0.0.1:23790",
                "--advertise-client-urls",
                "http://127.0.0.1:23790",
                "--listen-peer-urls",
                "http://127.0.0.1:23800",
                "--initial-advertise-peer-urls",
                "http://127.0.0.1:23800",
                "--initial-cluster",
                "default=http://127.0.0.1:23800",
            ],
            "etcd.log",
            base_env,
        )
        start(
            [
                os.environ.get("NATS_BIN", "nats-server"),
                "-js",
                "-p",
                "42220",
                "-sd",
                str(runtime_root / "nats"),
            ],
            "nats.log",
            base_env,
        )
        time.sleep(2)
        worker = Path(tree) / "tests" / "router" / "counter_worker.py"
        if not worker.is_file():
            raise RuntimeError("DYNAMO_TREE lacks the readiness counter worker")
        start(
            [
                python,
                str(worker),
                str(runtime_root / "count.txt"),
                "cpu",
                "preflight.counter.generate",
                "--discovery-backend",
                "etcd",
                "--request-plane",
                "tcp",
                "--router-mode",
                "round-robin",
            ],
            "worker.log",
            base_env,
        )

        deadline = time.time() + 90
        last_error = None
        while time.time() < deadline:
            if processes[-1].poll() is not None:
                raise RuntimeError(
                    f"CPU readiness worker exited {processes[-1].returncode}"
                )
            try:
                response = httpx.get("http://127.0.0.1:9102/health", timeout=2)
                body = response.json()
                if response.status_code == 200:
                    raise RuntimeError(
                        "CPU readiness worker became ready instead of start_unready"
                    )
                if response.status_code == 503 and body.get("reason") == "start_unready":
                    refused = httpx.post(
                        "http://127.0.0.1:9102/engine/ready",
                        json={"worker_id": "0"},
                        timeout=2,
                    )
                    refused_body = refused.json()
                    if refused.status_code == 409 and refused_body.get("worker_id"):
                        return {
                            "status": "passed",
                            "health_status": 503,
                            "health_reason": "start_unready",
                            "wrong_worker_release_status": 409,
                        }
            except httpx.HTTPError as error:
                last_error = error
            time.sleep(0.5)
        raise TimeoutError(f"CPU readiness gate timed out: {last_error}")
    finally:
        stop_processes(processes)
        for stream in streams:
            stream.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="retain bounded preflight logs and RCA in this private directory",
    )
    args = parser.parse_args()
    diagnostics = args.output_dir
    if diagnostics is not None:
        if diagnostics.exists() and any(diagnostics.iterdir()):
            raise FileExistsError(f"preflight output directory is not empty: {diagnostics}")
        diagnostics.mkdir(parents=True, exist_ok=True)
        diagnostics.chmod(0o700)
    runtime_root = Path(tempfile.mkdtemp(prefix="dynamo-readiness-"))
    runtime_root.chmod(0o700)
    log_root = diagnostics or runtime_root
    python = os.environ["DYNAMO_PYTHON"]
    tree = os.environ["DYNAMO_TREE"]
    try:
        commit = git_head(tree)
        command = [
            python,
            str(REPO / "harness" / "provenance.py"),
            "--expected-source",
            tree,
            "--source-commit",
            commit,
        ]
        attestation = os.environ.get("DYNAMO_BUILD_ATTESTATION")
        if attestation:
            command.extend(["--attestation", attestation])
        report = json.loads(
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        binding = report.get("source_binding", {})
        if binding.get("status") != "verified":
            raise RuntimeError(
                "Dynamo runtime/source binding preflight failed: "
                f"{binding.get('status', 'missing')}/"
                f"{binding.get('method', 'unknown')}"
            )
        subprocess.run(
            [python, "-c", "import dynamo._core"],
            check=True,
            capture_output=True,
            text=True,
        )
        result = {
            "schema_version": 1,
            "status": "passed",
            "dynamo_commit": commit,
            "source_binding": binding,
            "native_runtime": report["packages"]["ai-dynamo-runtime"],
            "readiness": readiness_gate(python, tree, runtime_root, log_root),
        }
        if diagnostics is not None:
            bound_logs(diagnostics)
            (diagnostics / "report.json").write_text(
                json.dumps(result, indent=2, sort_keys=True) + "\n"
            )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except Exception as error:
        if diagnostics is not None:
            bound_logs(diagnostics)
            rca = {
                "schema_version": 1,
                "status": "failed",
                "error_type": type(error).__name__,
                "error": str(error),
                "logs": {
                    path.name: path.read_text(errors="replace").splitlines()[-100:]
                    for path in sorted(diagnostics.glob("*.log"))
                },
            }
            (diagnostics / "rca.json").write_text(
                json.dumps(rca, indent=2, sort_keys=True) + "\n"
            )
        raise
    finally:
        shutil.rmtree(runtime_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
