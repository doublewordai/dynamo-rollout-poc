#!/usr/bin/env python3
"""Reproduce: a worker whose tool-call parser differs from the WorkerSet's joins
silently; frontends keep the first parser they saw, so a new frontend can serve
the same model with a different parser.

Starts its own etcd, NATS, frontends and two vLLM workers on one GPU:
  1. frontend A + worker W1 (--dyn-tool-call-parser hermes, correct for Qwen3)
  2. worker W2 (--dyn-tool-call-parser pythonic, wrong) joins
  3. tool call through A pinned to W2           -> parsed (A uses W1's parser)
  4. stop W1; tool call through A               -> parsed (A still uses hermes)
  5. start frontend B; tool call through B      -> NOT parsed (B loaded W2's card)

Environment:
  DYNAMO_PYTHON  python of a venv with ai-dynamo + vLLM installed (required)
  ETCD_BIN, NATS_BIN  etcd and nats-server binaries (default: on PATH)
  MODEL          default Qwen/Qwen3-0.6B
  ROLLOUT_ROOT   repo-managed run state (default: <repo>/.rollout)
  OUT            output directory (default: ROLLOUT_ROOT/repro/parser-mismatch)
"""
import json
import re
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

PY = os.environ["DYNAMO_PYTHON"]
ETCD = os.environ.get("ETCD_BIN", "etcd")
NATS = os.environ.get("NATS_BIN", "nats-server")
MODEL = os.environ.get("MODEL", "Qwen/Qwen3-0.6B")
REPO = Path(__file__).resolve().parents[2]
ROLLOUT_ROOT = Path(os.environ.get("ROLLOUT_ROOT", str(REPO / ".rollout")))
if not ROLLOUT_ROOT.is_absolute():
    ROLLOUT_ROOT = REPO / ROLLOUT_ROOT
ROLLOUT_ROOT = ROLLOUT_ROOT.resolve()
OUT = Path(os.environ.get("OUT", str(ROLLOUT_ROOT / "repro" / "parser-mismatch"))).resolve()
try:
    OUT.relative_to(ROLLOUT_ROOT)
except ValueError:
    sys.exit(f"OUT must be inside ROLLOUT_ROOT ({ROLLOUT_ROOT})")
CACHE = ROLLOUT_ROOT / "cache"
RUNTIME_ENV = {
    "ROLLOUT_ROOT": str(ROLLOUT_ROOT),
    "PYTHONPYCACHEPREFIX": str(CACHE / "python"),
    "PIP_CACHE_DIR": os.environ.get("PIP_CACHE_DIR") or str(CACHE / "pip"),
    "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR") or str(CACHE / "uv"),
    "XDG_CACHE_HOME": os.environ.get("XDG_CACHE_HOME") or str(CACHE / "xdg"),
    "HF_HOME": os.environ.get("HF_HOME") or str(CACHE / "huggingface"),
    "TORCH_HOME": os.environ.get("TORCH_HOME") or str(CACHE / "torch"),
    "TRITON_CACHE_DIR": os.environ.get("TRITON_CACHE_DIR")
    or str(CACHE / "triton"),
    "CUDA_CACHE_PATH": os.environ.get("CUDA_CACHE_PATH")
    or str(CACHE / "cuda"),
    "VLLM_CACHE_ROOT": os.environ.get("VLLM_CACHE_ROOT")
    or str(CACHE / "vllm"),
    "TMPDIR": str(ROLLOUT_ROOT / "tmp"),
    "TMP": str(ROLLOUT_ROOT / "tmp"),
    "TEMP": str(ROLLOUT_ROOT / "tmp"),
}
for runtime_path in set(RUNTIME_ENV.values()):
    Path(runtime_path).mkdir(parents=True, exist_ok=True)
os.environ.update(RUNTIME_ENV)
sys.pycache_prefix = RUNTIME_ENV["PYTHONPYCACHEPREFIX"]
A, B = 8100, 8101
ENV = {**os.environ, **RUNTIME_ENV, "ETCD_ENDPOINTS": "http://127.0.0.1:23790", "NATS_SERVER": "nats://127.0.0.1:42220"}
ENV.pop("VIRTUAL_ENV", None)
procs: dict[str, subprocess.Popen] = {}
TOOLS = [{"type": "function", "function": {
    "name": "get_weather", "description": "Get the weather for a city",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}}]


def interrupted(signum, _frame):
    raise KeyboardInterrupt(f"received signal {signum}")


def start(name, argv, **extra):
    procs[name] = subprocess.Popen(argv, env={**ENV, **extra}, stdout=open(OUT / f"{name}.log", "w"),
                                   stderr=subprocess.STDOUT, start_new_session=True)


def stop(name):
    p = procs.pop(name)
    os.killpg(p.pid, signal.SIGTERM)
    try:
        p.wait(60)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)


def worker(name, parser, port):
    start(name, [PY, "-m", "dynamo.vllm", "--model", MODEL, "--gpu-memory-utilization", "0.33",
                 "--max-model-len", "4096", "--enforce-eager", "--dyn-tool-call-parser", parser,
                 "--dyn-reasoning-parser", "qwen3"], DYN_SYSTEM_PORT=str(port))


def frontend(name, port):
    start(name, [PY, "-m", "dynamo.frontend", "--http-port", str(port), "--router-mode", "round-robin"])


def chat(port, body, timeout=120):
    body = {"model": MODEL, "temperature": 0, "chat_template_kwargs": {"enable_thinking": False},
            **body, "nvext": {"extra_fields": ["worker_id"], **body.get("nvext", {})}}
    return httpx.post(f"http://127.0.0.1:{port}/v1/chat/completions", json=body, timeout=timeout)


def worker_of(r):
    return str(r.json()["nvext"]["worker_id"]["decode_worker_id"])


def tool_call(port, pin=None):
    body = {"messages": [{"role": "user", "content": "What is the weather in Toronto? Use the get_weather tool."}],
            "tools": TOOLS}
    if pin:
        body["nvext"] = {"backend_instance_id": int(pin)}
    r = chat(port, body)
    m = r.json()["choices"][0]["message"]
    return {"status": r.status_code, "served_by": worker_of(r), "tool_calls": bool(m.get("tool_calls")),
            "content": (m.get("content") or "")[:100]}


def until(fn, what, timeout=900):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            v = fn()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
        for n, p in procs.items():
            if p.poll() is not None:
                raise RuntimeError(f"{n} exited while waiting for {what}; see {OUT}/{n}.log")
        time.sleep(3)
    raise TimeoutError(what)


def seen_workers(port, n=12):
    return {worker_of(chat(port, {"max_tokens": 2, "messages": [{"role": "user", "content": f"hi {i}"}]}))
            for i in range(n)}


def main():
    if OUT.exists() and any(OUT.iterdir()):
        sys.exit(f"{OUT} is not empty; set OUT to a new directory or empty it yourself")
    OUT.mkdir(parents=True, exist_ok=True)
    for handled_signal in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(handled_signal, interrupted)
    result = {"model": MODEL}
    try:
        start("etcd", [ETCD, "--data-dir", str(OUT / "etcd"), "--listen-client-urls", "http://127.0.0.1:23790",
                       "--advertise-client-urls", "http://127.0.0.1:23790", "--listen-peer-urls",
                       "http://127.0.0.1:23800", "--initial-advertise-peer-urls", "http://127.0.0.1:23800",
                       "--initial-cluster", "default=http://127.0.0.1:23800"])
        start("nats", [NATS, "-js", "-p", "42220", "-sd", str(OUT / "nats")])
        time.sleep(2)
        frontend("frontend-a", A)
        worker("w1-hermes", "hermes", 9101)
        w1 = until(lambda: seen_workers(A, 2), "W1 serving")
        worker("w2-pythonic", "pythonic", 9102)
        w2 = until(lambda: (seen_workers(A) - w1) or None, "W2 serving")
        w1, w2 = w1.pop(), w2.pop()
        result["w1_hermes"], result["w2_pythonic"] = w1, w2
        result["1_A_pinned_to_W2"] = tool_call(A, pin=w2)
        stop("w1-hermes")
        time.sleep(15)
        result["2_A_after_W1_stopped"] = tool_call(A)
        frontend("frontend-b", B)
        until(lambda: chat(B, {"max_tokens": 2, "messages": [{"role": "user", "content": "hi"}]}).status_code == 200,
              "frontend B serving")
        result["3_B_new_frontend"] = tool_call(B)
        result["3_A_same_moment"] = tool_call(A)
        for name in ("frontend-a", "frontend-b"):
            for line in (OUT / f"{name}.log").read_text(errors="replace").splitlines():
                line = re.sub(r"\x1b\[[0-9;]*m", "", line)
                if "Selected model parser route" in line:
                    result[f"{name}_parser_route"] = line.split("Selected model parser route", 1)[1].strip()[:160]
    finally:
        for name in list(procs)[::-1]:
            stop(name)
        shutil.rmtree(OUT / "etcd", ignore_errors=True)
        shutil.rmtree(OUT / "nats", ignore_errors=True)
        (OUT / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result, indent=2))
    divergent = result.get("3_A_same_moment", {}).get("tool_calls") and not result.get("3_B_new_frontend", {}).get("tool_calls")
    return 1 if divergent else 0  # 1 = bug reproduced


if __name__ == "__main__":
    sys.exit(main())
