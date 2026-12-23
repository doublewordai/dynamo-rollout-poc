#!/usr/bin/env python3
"""Fail before GPU allocation unless the installed native runtime is attributable."""

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import socket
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


def allocate_loopback_ports(count: int) -> list[int]:
    reservations = []
    try:
        for _ in range(count):
            reservation = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            reservation.bind(("127.0.0.1", 0))
            reservations.append(reservation)
        return [reservation.getsockname()[1] for reservation in reservations]
    finally:
        for reservation in reservations:
            reservation.close()


def require_processes_alive(processes: list[tuple[str, subprocess.Popen]]) -> None:
    exited = [
        f"{name} exited {process.returncode}"
        for name, process in processes
        if process.poll() is not None
    ]
    if exited:
        raise RuntimeError("; ".join(exited))


def process_socket_inodes(pid: int, proc_root: Path = Path("/proc")) -> set[str]:
    fd_root = proc_root / str(pid) / "fd"
    try:
        links = [path.readlink().as_posix() for path in fd_root.iterdir()]
    except OSError as error:
        raise RuntimeError(f"cannot inspect sockets owned by pid {pid}: {error}") from error
    return {
        match.group(1)
        for link in links
        if (match := re.fullmatch(r"socket:\[(\d+)\]", link))
    }


def listening_socket_inodes(port: int, proc_root: Path = Path("/proc")) -> set[str]:
    matches = set()
    for name in ("tcp", "tcp6"):
        path = proc_root / "net" / name
        try:
            lines = path.read_text().splitlines()[1:]
        except OSError as error:
            raise RuntimeError(f"cannot inspect listening TCP sockets: {error}") from error
        for line in lines:
            fields = line.split()
            if len(fields) < 10 or fields[3] != "0A":
                continue
            if int(fields[1].rsplit(":", 1)[1], 16) == port:
                matches.add(fields[9])
    return matches


def require_listener_owned(
    name: str,
    process: subprocess.Popen,
    ports: tuple[int, ...],
    proc_root: Path = Path("/proc"),
) -> None:
    if not sys.platform.startswith("linux"):
        raise RuntimeError("endpoint ownership checks require Linux /proc")
    owned = process_socket_inodes(process.pid, proc_root)
    for port in ports:
        listeners = listening_socket_inodes(port, proc_root)
        if not listeners or owned.isdisjoint(listeners):
            raise RuntimeError(f"{name} does not own expected listener on 127.0.0.1:{port}")


def wait_for_listener_ownership(
    name: str,
    process: subprocess.Popen,
    ports: tuple[int, ...],
    timeout: float = 10,
) -> None:
    deadline = time.time() + timeout
    last_error = None
    while time.time() < deadline:
        require_processes_alive([(name, process)])
        try:
            require_listener_owned(name, process, ports)
            return
        except RuntimeError as error:
            last_error = error
        time.sleep(0.1)
    raise RuntimeError(f"endpoint ownership check failed: {last_error}")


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
    etcd_client, etcd_peer, nats_port, system_port = allocate_loopback_ports(4)
    nats_token = secrets.token_hex(24)
    processes: list[tuple[str, subprocess.Popen]] = []
    streams = []
    base_env = {
        **os.environ,
        "ETCD_ENDPOINTS": f"http://127.0.0.1:{etcd_client}",
        "NATS_SERVER": f"nats://{nats_token}@127.0.0.1:{nats_port}",
        "DYN_DISCOVERY_BACKEND": "etcd",
        "DYN_SYSTEM_PORT": str(system_port),
        "DYN_START_UNREADY": "true",
        "TMPDIR": str(runtime_root),
        "TMP": str(runtime_root),
        "TEMP": str(runtime_root),
    }

    def start(command: list[str], log_name: str, env: dict[str, str]) -> None:
        stream = (diagnostics / log_name).open("w")
        streams.append(stream)
        processes.append(
            (
                log_name.removesuffix(".log"),
                subprocess.Popen(
                    command,
                    env=env,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                ),
            )
        )

    try:
        start(
            [
                os.environ.get("ETCD_BIN", "etcd"),
                "--data-dir",
                str(runtime_root / "etcd"),
                "--listen-client-urls",
                f"http://127.0.0.1:{etcd_client}",
                "--advertise-client-urls",
                f"http://127.0.0.1:{etcd_client}",
                "--listen-peer-urls",
                f"http://127.0.0.1:{etcd_peer}",
                "--initial-advertise-peer-urls",
                f"http://127.0.0.1:{etcd_peer}",
                "--initial-cluster",
                f"default=http://127.0.0.1:{etcd_peer}",
            ],
            "etcd.log",
            base_env,
        )
        start(
            [
                os.environ.get("NATS_BIN", "nats-server"),
                "-js",
                "-p",
                str(nats_port),
                "--auth",
                nats_token,
                "-sd",
                str(runtime_root / "nats"),
            ],
            "nats.log",
            base_env,
        )
        require_processes_alive(processes)
        wait_for_listener_ownership(
            "etcd", processes[0][1], (etcd_client, etcd_peer)
        )
        wait_for_listener_ownership("nats", processes[1][1], (nats_port,))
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
            require_processes_alive(processes)
            try:
                response = httpx.get(
                    f"http://127.0.0.1:{system_port}/health", timeout=2
                )
                body = response.json()
                if response.status_code == 200:
                    raise RuntimeError(
                        "CPU readiness worker became ready instead of start_unready"
                    )
                if response.status_code == 503 and body.get("reason") == "start_unready":
                    wait_for_listener_ownership(
                        "worker", processes[-1][1], (system_port,), timeout=2
                    )
                    refused = httpx.post(
                        f"http://127.0.0.1:{system_port}/engine/ready",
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
        stop_processes([process for _, process in processes])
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
        build_manifest = os.environ.get("DYNAMO_BUILD_MANIFEST")
        if build_manifest:
            command.extend(["--build-manifest", build_manifest])
        report = json.loads(
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        )
        binding = report.get("source_binding", {})
        if binding.get("status") != "matched":
            raise RuntimeError(
                "Dynamo runtime/source binding preflight mismatch: "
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
