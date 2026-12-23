#!/usr/bin/env python3
"""Run one rollout-validation case on one machine.

Starts its own etcd and NATS, two frontends, one ready incumbent worker and one
candidate worker started with DYN_START_UNREADY=true. A probe thread sends
steady unpinned traffic through both frontends for the whole run, independent
of the validator. Once the candidate is held and discovered, the harness runs
validator.py against it and records the verdict.

Evidence goes to <out>/<case>/: process logs, frontend and worker /metrics
snapshots, the probe log, the validator's events and artifacts, and
summary.json. Use leak_check.py and summarise.py to read it.

Environment:
  DYNAMO_PYTHON  python of a venv with ai-dynamo and vLLM installed (required)
  DYNAMO_TREE    Dynamo checkout used to build that runtime (required)
  DYNAMO_BUILD_MANIFEST  unsigned operator build manifest for non-editable wheels
  ETCD_BIN, NATS_BIN  etcd and nats-server binaries (default: on PATH)
  VALIDATOR_PYTHON    python with requirements.txt installed (default: this one)
  ROLLOUT_ROOT        repo-managed run state (default: <repo>/.rollout)

Caller-provided cache and temporary directories are preserved. Without a caller
temporary directory, short private IPC state is created under the system temp
directory and deleted after the run.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

import httpx

try:
    from .sanitize import canonical_command
except ImportError:
    from sanitize import canonical_command

REPO = Path(__file__).resolve().parent.parent
ETCD_PORT, ETCD_PEER, NATS_PORT = 23790, 23800, 42220
FRONTENDS = [("frontend-0", 8100), ("frontend-1", 8101)]
INCUMBENT_SYS, CANDIDATE_SYS = 9101, 9102
GOOD_PARSER = "hermes"

procs: list[tuple[str, subprocess.Popen]] = []
ARTIFACTS_TEMPLATE_LINE = "artifacts_dir: ${ROLLOUT_ROOT}/runs"


class HarnessInterrupted(Exception):
    pass


class ReadinessPreconditionFailed(RuntimeError):
    pass


def interrupt_handler(signum, _frame) -> None:
    raise HarnessInterrupted(f"received signal {signum}")


def runtime_environment(
    root: Path,
    environ: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], Path | None]:
    source = os.environ if environ is None else environ
    cache = root / "cache"
    caller_tmp = source.get("TMPDIR") or source.get("TMP") or source.get("TEMP")
    managed_tmp = None
    if caller_tmp:
        default_tmp = Path(caller_tmp)
    else:
        managed_tmp = Path(tempfile.mkdtemp(prefix="dynamo-rollout-"))
        managed_tmp.chmod(0o700)
        default_tmp = managed_tmp
    paths = {
        "ROLLOUT_ROOT": root,
        "PYTHONPYCACHEPREFIX": cache / "python",
        "PIP_CACHE_DIR": Path(source.get("PIP_CACHE_DIR") or cache / "pip"),
        "UV_CACHE_DIR": Path(source.get("UV_CACHE_DIR") or cache / "uv"),
        "XDG_CACHE_HOME": Path(source.get("XDG_CACHE_HOME") or cache / "xdg"),
        "HF_HOME": Path(source.get("HF_HOME") or cache / "huggingface"),
        "TORCH_HOME": Path(source.get("TORCH_HOME") or cache / "torch"),
        "TRITON_CACHE_DIR": Path(
            source.get("TRITON_CACHE_DIR") or cache / "triton"
        ),
        "CUDA_CACHE_PATH": Path(
            source.get("CUDA_CACHE_PATH") or cache / "cuda"
        ),
        "VLLM_CACHE_ROOT": Path(
            source.get("VLLM_CACHE_ROOT") or cache / "vllm"
        ),
        "TMPDIR": Path(source.get("TMPDIR") or default_tmp),
        "TMP": Path(source.get("TMP") or default_tmp),
        "TEMP": Path(source.get("TEMP") or default_tmp),
    }
    for path in set(paths.values()):
        Path(path).mkdir(parents=True, exist_ok=True)
    return {name: str(path) for name, path in paths.items()}, managed_tmp


def wait_for_start_unready(
    admin: str,
    transitions: list[dict[str, object]],
    timeout: float = 180,
    interval: float = 1,
) -> dict:
    """Wait for the one valid pre-admission state and fail on premature readiness."""
    deadline = time.time() + timeout
    last_state: tuple[object, object] | None = None
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            response = httpx.get(f"{admin}/health", timeout=5)
            try:
                body = response.json()
            except ValueError:
                body = {}
            reason = body.get("reason") if isinstance(body, dict) else None
            state = (response.status_code, reason)
            if state != last_state:
                transitions.append(
                    {
                        "status": response.status_code,
                        "reason": reason,
                        "elapsed_seconds": round(timeout - (deadline - time.time()), 1),
                    }
                )
                last_state = state
            if response.status_code == 503 and reason == "start_unready":
                return body
            if 200 <= response.status_code < 300:
                raise ReadinessPreconditionFailed(
                    "candidate became ready before the required start_unready hold; "
                    "the installed Dynamo runtime does not satisfy the rollout precondition"
                )
        except ReadinessPreconditionFailed:
            raise
        except Exception as error:  # noqa: BLE001
            last_error = error
        for name, process in procs:
            if process.poll() is not None:
                raise RuntimeError(
                    f"{name} exited ({process.returncode}) while waiting for candidate hold"
                )
        time.sleep(interval)
    raise TimeoutError(f"timed out waiting for candidate /health start_unready: {last_error}")


def render_case_config(template: str, artifacts: Path) -> str:
    if template.count(ARTIFACTS_TEMPLATE_LINE) != 1:
        raise ValueError(
            "validator config must contain exactly one canonical artifacts_dir line"
        )
    replacement = f"artifacts_dir: {json.dumps(str(artifacts))}"
    return template.replace(ARTIFACTS_TEMPLATE_LINE, replacement)


def record_validator_result(summary: dict, artifacts: Path) -> None:
    result_files = list(artifacts.glob("*/result.json"))
    if len(result_files) != 1:
        raise RuntimeError(
            f"expected one validator result under {artifacts}, found {len(result_files)}"
        )
    result = json.loads(result_files[0].read_text())
    summary["validator_outcome"] = result.get("outcome")
    summary["release_state"] = result.get("release", {}).get("state")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def start(name: str, argv: list[str], env: dict, out: Path) -> subprocess.Popen:
    fh = open(out / f"{name}.log", "w")
    p = subprocess.Popen(argv, env=env, stdout=fh, stderr=subprocess.STDOUT,
                         start_new_session=True)
    procs.append((name, p))
    log(f"started {name} pid={p.pid}")
    return p


def stop_all() -> None:
    for _, p in reversed(procs):
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    deadline = time.time() + 30
    for _, p in procs:
        try:
            p.wait(timeout=max(1, deadline - time.time()))
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
    procs.clear()


def wait_until(fn, timeout: float, what: str, interval: float = 2.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            value = fn()
            if value:
                return value
        except Exception as e:  # noqa: BLE001
            last = e
        for name, p in procs:
            if p.poll() is not None:
                raise RuntimeError(f"{name} exited ({p.returncode}) while waiting for {what}")
        time.sleep(interval)
    raise TimeoutError(f"timed out waiting for {what}: {last}")


def worker_argv(py: str, model: str, parser: str, weights: str | None = None,
                hf_overrides: str | None = None) -> list[str]:
    extra = ["--served-model-name", model] if weights else []
    if hf_overrides:
        extra += ["--hf-overrides", hf_overrides]
    return [py, "-m", "dynamo.vllm", "--model", weights or model, *extra,
            "--gpu-memory-utilization", "0.33", "--max-model-len", "4096",
            "--enforce-eager",
            "--dyn-tool-call-parser", parser,
            "--dyn-reasoning-parser", "qwen3",
            "--structured-outputs-config.reasoning_parser", "qwen3"]


def chat(client: httpx.Client, port: int, model: str) -> httpx.Response:
    body = {"model": model, "max_tokens": 8,
            "messages": [{"role": "user", "content": f"Say hi {time.time()}"}],
            "chat_template_kwargs": {"enable_thinking": False},
            "nvext": {"extra_fields": ["worker_id"]}}
    return client.post(f"http://127.0.0.1:{port}/v1/chat/completions", json=body)


def served_by(resp: httpx.Response) -> str | None:
    try:
        return str(resp.json()["nvext"]["worker_id"]["decode_worker_id"])
    except Exception:  # noqa: BLE001
        return None


def snapshot_metrics(out: Path, label: str) -> None:
    targets = FRONTENDS + [("incumbent", INCUMBENT_SYS), ("candidate", CANDIDATE_SYS)]
    for name, port in targets:
        try:
            text = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=5).text
        except Exception as e:  # noqa: BLE001
            text = f"unavailable: {e}\n"
        (out / f"metrics-{label}-{name}.txt").write_text(text)


class Probe:
    """Unpinned traffic through both frontends, recording the serving worker."""

    def __init__(self, model: str, out: Path):
        self.model, self.fh = model, open(out / "probe.jsonl", "a")
        self.counts = {n: Counter() for n, _ in FRONTENDS}
        self.errors: list[str] = []
        self.stop_evt = threading.Event()
        self.t = threading.Thread(target=self.run, daemon=True)

    def run(self) -> None:
        with httpx.Client(timeout=60) as c:
            while not self.stop_evt.is_set():
                for name, port in FRONTENDS:
                    try:
                        r = chat(c, port, self.model)
                        w = served_by(r) if r.status_code == 200 else None
                        if r.status_code != 200:
                            self.errors.append(f"{name}: {r.status_code} {r.text[:200]}")
                        self.counts[name][w or f"status-{r.status_code}"] += 1
                        self.fh.write(json.dumps({"t": time.time(), "frontend": name,
                                                  "status": r.status_code, "worker": w}) + "\n")
                    except Exception as e:  # noqa: BLE001
                        self.errors.append(f"{name}: {e!r}")
                self.fh.flush()
                self.stop_evt.wait(0.2)

    def start(self):
        self.t.start()
        return self

    def stop(self) -> dict:
        self.stop_evt.set()
        self.t.join()
        return {n: dict(c) for n, c in self.counts.items()}


def git_head(path: str | None) -> str:
    if not path:
        return ""
    return subprocess.run(["git", "-C", path, "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()


def git_clean(path: str) -> bool:
    result = subprocess.run(
        ["git", "-C", path, "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    return not result.stdout


def runtime_provenance(
    python: str,
    source_tree: str | None = None,
    source_commit: str | None = None,
    build_manifest: str | None = None,
) -> dict:
    command = [python, str(REPO / "harness" / "provenance.py")]
    if source_tree:
        command.extend(["--expected-source", source_tree])
    if source_commit:
        command.extend(["--source-commit", source_commit])
    if build_manifest:
        command.extend(["--build-manifest", build_manifest])
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require_matched_runtime(report: dict) -> None:
    binding = report.get("source_binding", {})
    if binding.get("status") != "matched":
        raise RuntimeError(
            "Dynamo runtime/source binding does not match "
            f"({binding.get('status', 'missing')}/{binding.get('method', 'unknown')}); "
            "use an editable native build from DYNAMO_TREE or provide a build manifest"
        )


def sanitized_command(args: argparse.Namespace) -> list[str]:
    return canonical_command(
        mode=args.mode,
        case=args.case,
        model=args.model,
        candidate_parser=args.candidate_parser,
        hardware=args.hardware,
        candidate_weights=args.candidate_weights,
        candidate_hf_overrides=args.candidate_hf_overrides,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--mode", choices=["kv", "round-robin"], required=True)
    ap.add_argument("--case", required=True, help="name of the output directory")
    ap.add_argument("--model", default="Qwen/Qwen3-0.6B")
    ap.add_argument("--candidate-parser", default=GOOD_PARSER,
                    help="tool-call parser for the candidate (the incumbent uses hermes)")
    ap.add_argument("--candidate-weights", default=None,
                    help="serve these weights under --model's name (wrong-weights fault)")
    ap.add_argument("--candidate-hf-overrides", default=None,
                    help="engine-only config override for the candidate, e.g. "
                         "'{\"rms_norm_eps\": 1.0}' (engine fault, same model card)")
    ap.add_argument("--config", default=str(REPO / "config.example.yaml"),
                    help="validator config template")
    ap.add_argument("--hardware", default="unspecified",
                    help="free-text label recorded in the run metadata; keep it generic")
    ap.add_argument("--out", help="case root (default: ROLLOUT_ROOT/runs)")
    args = ap.parse_args()

    configured_root = Path(os.environ.get("ROLLOUT_ROOT", str(REPO / ".rollout")))
    if not configured_root.is_absolute():
        configured_root = REPO / configured_root
    rollout_root = configured_root.resolve()
    py = os.environ["DYNAMO_PYTHON"]
    validator_py = os.environ.get("VALIDATOR_PYTHON", sys.executable)
    commit = git_head(os.environ.get("DYNAMO_TREE"))
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        sys.exit("DYNAMO_TREE must point at the Dynamo checkout DYNAMO_PYTHON was built from")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", args.case):
        sys.exit("--case must be a single name of letters, digits, '.', '_' or '-'")
    root = Path(args.out).resolve() if args.out else rollout_root / "runs"
    try:
        root.relative_to(rollout_root)
    except ValueError:
        sys.exit(f"--out must be inside ROLLOUT_ROOT ({rollout_root})")
    out = root / args.case
    if out.parent != root:
        sys.exit(f"--case must name a directory directly under {root}")
    if out.exists():
        sys.exit(f"{out} already exists; pick another --case or remove it yourself")
    out.mkdir(parents=True)
    runtime_env, managed_tmp = runtime_environment(rollout_root)
    os.environ.update(runtime_env)
    sys.pycache_prefix = runtime_env["PYTHONPYCACHEPREFIX"]
    dynamo_runtime = runtime_provenance(
        py,
        source_tree=os.environ["DYNAMO_TREE"],
        source_commit=commit,
        build_manifest=os.environ.get("DYNAMO_BUILD_MANIFEST"),
    )
    summary: dict = {"case": args.case, "mode": args.mode, "model": args.model,
                     "candidate_parser": args.candidate_parser,
                     # Name only: a full local path is host detail.
                     "candidate_weights": args.candidate_weights and Path(args.candidate_weights).name,
                     "candidate_hf_overrides": args.candidate_hf_overrides,
                     "dynamo_commit": commit,
                     "poc_commit": git_head(str(REPO)),
                     "hardware": args.hardware,
                     "command": sanitized_command(args),
                     "provenance": {
                         "dynamo_source_clean": git_clean(os.environ["DYNAMO_TREE"]),
                         "poc_source_clean": git_clean(str(REPO)),
                         "dynamo_runtime": dynamo_runtime,
                         "validator_runtime": runtime_provenance(validator_py),
                         "requirements_sha256": file_sha256(REPO / "requirements.txt"),
                     },
                     "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

    try:
        require_matched_runtime(dynamo_runtime)
    except RuntimeError as error:
        summary["harness_error"] = repr(error)
        if managed_tmp is not None:
            shutil.rmtree(managed_tmp, ignore_errors=True)
        (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        log(f"harness error: {error!r}")
        return 3

    base_env = {**os.environ, **runtime_env,
                "ETCD_ENDPOINTS": f"http://127.0.0.1:{ETCD_PORT}",
                "NATS_SERVER": f"nats://127.0.0.1:{NATS_PORT}",
                "DYN_DISCOVERY_BACKEND": "etcd",
                "DYN_LOG": "info"}
    base_env.pop("VIRTUAL_ENV", None)
    probe = None
    for handled_signal in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(handled_signal, interrupt_handler)
    try:
        start("etcd", [os.environ.get("ETCD_BIN", "etcd"), "--data-dir", str(out / "etcd-data"),
                       "--listen-client-urls", f"http://127.0.0.1:{ETCD_PORT}",
                       "--advertise-client-urls", f"http://127.0.0.1:{ETCD_PORT}",
                       "--listen-peer-urls", f"http://127.0.0.1:{ETCD_PEER}",
                       "--initial-advertise-peer-urls", f"http://127.0.0.1:{ETCD_PEER}",
                       "--initial-cluster", f"default=http://127.0.0.1:{ETCD_PEER}"], base_env, out)
        start("nats", [os.environ.get("NATS_BIN", "nats-server"), "-js", "-p", str(NATS_PORT),
                       "-sd", str(out / "nats-data")], base_env, out)
        time.sleep(2)
        for name, port in FRONTENDS:
            start(name, [py, "-m", "dynamo.frontend", "--http-port", str(port),
                         "--router-mode", args.mode], base_env, out)
        start("incumbent", worker_argv(py, args.model, GOOD_PARSER),
              {**base_env, "DYN_SYSTEM_PORT": str(INCUMBENT_SYS)}, out)

        def incumbent_served():
            with httpx.Client(timeout=30) as c:
                return all(chat(c, port, args.model).status_code == 200 for _, port in FRONTENDS)
        wait_until(incumbent_served, 900, "incumbent serving through both frontends", 5)
        with httpx.Client(timeout=30) as c:
            summary["incumbent_worker_id"] = served_by(chat(c, FRONTENDS[0][1], args.model))
        log(f"incumbent {summary['incumbent_worker_id']} serving")

        probe = Probe(args.model, out).start()
        snapshot_metrics(out, "before-candidate")
        start("candidate", worker_argv(py, args.model, args.candidate_parser,
                                       args.candidate_weights, args.candidate_hf_overrides),
              {**base_env, "DYN_SYSTEM_PORT": str(CANDIDATE_SYS), "DYN_START_UNREADY": "true"}, out)
        admin = f"http://127.0.0.1:{CANDIDATE_SYS}"

        def engine_up():
            # A wrong worker_id returns 409 naming this worker once its endpoint is registered.
            r = httpx.post(f"{admin}/engine/ready", json={"worker_id": "0"}, timeout=5)
            return r.status_code == 409 and r.json().get("worker_id")

        def discovered():
            ids = set()
            for _, port in FRONTENDS:
                h = httpx.get(f"http://127.0.0.1:{port}/health?instances=true", timeout=5).json()
                unready = [i for i in h.get("instances", [])
                           if i.get("endpoint") == "generate" and i.get("ready", True) is False]
                if not unready:
                    return None
                ids.update(str(i["instance_id"]) for i in unready)
            return ids

        health_transitions: list[dict[str, object]] = []
        summary["candidate_health_transitions"] = health_transitions
        summary["held_health"] = wait_for_start_unready(admin, health_transitions)
        cand_id = str(wait_until(engine_up, 900, "candidate endpoint registered", 3))
        summary["candidate_worker_id"] = cand_id
        summary["discovered_unready"] = sorted(wait_until(discovered, 120,
                                                          "frontends list candidate unready"))
        log(f"candidate {cand_id} held and discovered unready")
        time.sleep(10)  # let the probe hit a discovered, held worker
        snapshot_metrics(out, "held")

        cfg = out / "config.yaml"
        artifacts = out / "validator-artifacts"
        cfg.write_text(render_case_config(Path(args.config).read_text(), artifacts))
        env = {**base_env,
               "FRONTEND_0_URL": f"http://127.0.0.1:{FRONTENDS[0][1]}",
               "FRONTEND_1_URL": f"http://127.0.0.1:{FRONTENDS[1][1]}",
               "CANDIDATE_WORKER_ID": cand_id, "CANDIDATE_ADMIN_URL": admin,
               "MODEL": args.model, "DYNAMO_COMMIT": summary["dynamo_commit"],
               # No image runs here: the workers come from a source build.
               "DYNAMO_IMAGE": f"source-build:{commit}", "ENGINE": "vllm",
               "HARDWARE": args.hardware, "ROUTING_MODE": args.mode}
        t0 = time.time()
        v = subprocess.run([validator_py, str(REPO / "validator.py"), "--config", str(cfg)],
                           cwd=REPO, env=env, capture_output=True, text=True)
        (out / "validator.stdout.jsonl").write_text(v.stdout)
        (out / "validator.stderr.txt").write_text(v.stderr)
        summary["validator_exit"] = v.returncode
        summary["validator_seconds"] = round(time.time() - t0, 1)
        if v.returncode != 2 or artifacts.exists():
            record_validator_result(summary, artifacts)
        summary["candidate_health_after"] = httpx.get(f"{admin}/health", timeout=5).json()
        log(f"validator exit {v.returncode}")

        time.sleep(15)  # post-verdict traffic window
        snapshot_metrics(out, "end")
        summary["probe_counts"] = probe.stop()
        summary["probe_errors"] = probe.errors[:20]
        summary["probe_error_count"] = len(probe.errors)
        summary["finished"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return 0
    except (Exception, KeyboardInterrupt) as e:  # noqa: BLE001
        summary["harness_error"] = repr(e)
        log(f"harness error: {e!r}")
        return 3
    finally:
        if probe is not None and "probe_counts" not in summary:
            summary["probe_counts"] = probe.stop()
        stop_all()
        for d in ("etcd-data", "nats-data"):
            shutil.rmtree(out / d, ignore_errors=True)
        if managed_tmp is not None:
            shutil.rmtree(managed_tmp, ignore_errors=True)
        (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
        log(f"summary written to {out / 'summary.json'}")


if __name__ == "__main__":
    sys.exit(main())
