# Operator run harness

`run_case.py` runs one experiment case on one machine with one GPU. It starts
everything itself and stops it at the end:

- etcd on port 23790 and NATS on port 42220;
- two frontends on ports 8100 and 8101, in the routing mode you choose;
- an incumbent vLLM worker (system port 9101) that is ready and serving;
- a candidate vLLM worker (system port 9102) started with
  `DYN_START_UNREADY=true`, optionally with one fault;
- a probe thread that sends steady unpinned traffic through both frontends for
  the whole run, independent of the validator.

Once both frontends list the candidate as unready, the harness reads the
candidate's worker ID from the 409 that `POST /engine/ready` returns for a wrong
ID, writes a validator config from `config.example.yaml`, and runs
`validator.py`.

## Requirements

- Linux with Python 3.11 or newer, a GPU-compatible vLLM environment, Rust
  1.96.1 (the pinned checkout's `rust-toolchain.toml`), `clang`, `cmake`,
  `protobuf-compiler`, `libssl-dev`, Python headers and `maturin[patchelf]`.
- The `etcd` and `nats-server` binaries.
- Linux `/proc`, used to prove that the spawned preflight processes own their
  dynamically allocated loopback listeners.
- A dedicated operator-controlled host or container network namespace. The GPU
  harness uses fixed local service ports and must not share a namespace with
  unrelated etcd, NATS, frontend or worker processes.
- About 9 GB of free GPU memory for the default model, Qwen/Qwen3-0.6B. Each
  worker takes a third of the GPU.

The pinned Dynamo source documents the native build as `maturin build --release`
under `lib/bindings/python`, followed by installing that wheel and the Python
package from the same checkout. The steps below make that source/runtime match
explicit. They do not turn the unsigned manifest into supply-chain provenance.

## 1. Pin the tooling and Dynamo inputs

Run from a fresh clone of this repository. During PR review, detach at the
current PR #5 head so later pushes cannot change the code under test:

```bash
set -euo pipefail
umask 077

git fetch origin pull/5/head:refs/remotes/origin/pr-5
git checkout --detach refs/remotes/origin/pr-5

export POC_TREE="$(pwd -P)"
export POC_COMMIT="$(git rev-parse HEAD)"
export DYNAMO_COMMIT=78f8c4c65bfc92beb7506f4a9f6ffc0a1c19d455
export ROLLOUT_ROOT="$POC_TREE/.rollout"
export OPERATOR_WORK="$ROLLOUT_ROOT/operator-work"
export DYNAMO_TREE="$OPERATOR_WORK/dynamo"
mkdir -p "$OPERATOR_WORK"

# Set this once to storage that survives individual run directories.
export DYNAMO_CACHE_ROOT="${DYNAMO_CACHE_ROOT:?set an operator-owned cache root}"
[[ "$DYNAMO_CACHE_ROOT" = /* ]]
export PIP_CACHE_DIR="$DYNAMO_CACHE_ROOT/pip"
export UV_CACHE_DIR="$DYNAMO_CACHE_ROOT/uv"
export XDG_CACHE_HOME="$DYNAMO_CACHE_ROOT/xdg"
export HF_HOME="$DYNAMO_CACHE_ROOT/huggingface"
export TORCH_HOME="$DYNAMO_CACHE_ROOT/torch"
export TRITON_CACHE_DIR="$DYNAMO_CACHE_ROOT/triton"
export CUDA_CACHE_PATH="$DYNAMO_CACHE_ROOT/cuda"
export VLLM_CACHE_ROOT="$DYNAMO_CACHE_ROOT/vllm"
mkdir -p "$PIP_CACHE_DIR" "$UV_CACHE_DIR" "$XDG_CACHE_HOME" "$HF_HOME" \
  "$TORCH_HOME" "$TRITON_CACHE_DIR" "$CUDA_CACHE_PATH" "$VLLM_CACHE_ROOT"

git clone --no-checkout https://github.com/ai-dynamo/dynamo.git "$DYNAMO_TREE"
git -C "$DYNAMO_TREE" fetch origin "$DYNAMO_COMMIT"
git -C "$DYNAMO_TREE" checkout --detach "$DYNAMO_COMMIT"

test "$(git -C "$POC_TREE" rev-parse HEAD)" = "$POC_COMMIT"
test "$(git -C "$DYNAMO_TREE" rev-parse HEAD)" = "$DYNAMO_COMMIT"
test -z "$(git -C "$POC_TREE" status --porcelain)"
test -z "$(git -C "$DYNAMO_TREE" status --porcelain)"
(cd "$DYNAMO_TREE" && rustc --version) | grep -F 'rustc 1.96.1'
command -v git python3 clang cmake protoc nvidia-smi etcd nats-server >/dev/null
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader
```

If PR #5 has merged, detach at the reviewed merge commit instead of fetching
the PR ref. Never run publishable cases from a moving branch.

## 2. Build and install the pinned runtime

Use an operator-controlled Linux environment whose CUDA, PyTorch and vLLM
versions are compatible with the target GPU. The pinned Dynamo project declares
Python 3.11+ and its `vllm` extra pins the engine dependency. Installing the
extra is the reproducible default; an operator-provided framework image may be
used instead, but its immutable digest must be recorded.

```bash
python3 -m venv "$OPERATOR_WORK/dynamo-env"
export DYNAMO_PYTHON="$OPERATOR_WORK/dynamo-env/bin/python"
export WHEEL_DIR="$OPERATOR_WORK/wheels"
mkdir -p "$WHEEL_DIR"

"$DYNAMO_PYTHON" -m pip install --upgrade pip
"$DYNAMO_PYTHON" -m pip install 'maturin[patchelf]' "${DYNAMO_TREE}[vllm]"

(
  cd "$DYNAMO_TREE/lib/bindings/python"
  "$DYNAMO_PYTHON" -m maturin build --release --out "$WHEEL_DIR"
)

shopt -s nullglob
runtime_wheels=("$WHEEL_DIR"/ai_dynamo_runtime-*.whl)
shopt -u nullglob
test "${#runtime_wheels[@]}" -eq 1
"$DYNAMO_PYTHON" -m pip install --force-reinstall --no-deps "${runtime_wheels[0]}"
"$DYNAMO_PYTHON" -m pip install --no-deps --editable "$DYNAMO_TREE"

"$DYNAMO_PYTHON" -c 'import dynamo._core, vllm; print("runtime imports passed")'
"$DYNAMO_PYTHON" -m pip check
```

Do not run the build concurrently with a GPU case. A failed import or
`pip check` is a stop condition, not a reason to continue to preflight.

## 3. Create the build manifest and run CPU preflight

The operator creates the unsigned manifest only after installing both packages.
It matches the installed distribution hashes to the named checkout; it does not
prove that the native binary was produced exclusively from that source.

```bash
export BUILD_MANIFEST="$OPERATOR_WORK/build-manifest.json"

"$DYNAMO_PYTHON" "$POC_TREE/harness/provenance.py" \
  --expected-source "$DYNAMO_TREE" \
  --source-commit "$DYNAMO_COMMIT" \
  --write-build-manifest "$BUILD_MANIFEST"
export DYNAMO_BUILD_MANIFEST="$BUILD_MANIFEST"

cd "$POC_TREE"
./run-tests.sh
export VALIDATOR_PYTHON="$ROLLOUT_ROOT/env/bin/python"
export ETCD_BIN="$(command -v etcd)"
export NATS_BIN="$(command -v nats-server)"

"$VALIDATOR_PYTHON" harness/preflight.py \
  --output-dir "$OPERATOR_WORK/preflight-$POC_COMMIT"
```

Proceed only when preflight exits `0` and its `report.json` records all of:

- `status: passed`;
- `source_binding.status: matched`;
- `source_binding.method: build_manifest`;
- `source_binding.trust: unsigned_build_manifest`;
- `/health` as `503` with reason `start_unready`; and
- the wrong-worker release request as `409`.

Any mismatch, child exit, listener-ownership failure, premature `200`, missing
report or non-zero exit stops the run before GPU allocation. Preserve the
private preflight diagnostics for root-cause analysis; do not publish raw logs.
If a preflight must be repeated, give it a new empty `--output-dir`; retained
diagnostics are immutable RCA inputs, not a directory to overwrite.

## 4. Run the four fresh GPU cases

The commands below implement the four-case matrix defined in
[`deploy/README.md`](../deploy/README.md#experiment-matrix). Run them in order,
one at a time, without reusing a released worker or case directory.

```bash
cd "$POC_TREE"
export HARDWARE_LABEL="one <GPU model>"

# Matrix case 1: KV, healthy.
"$VALIDATOR_PYTHON" harness/run_case.py --mode kv --case kv-good \
  --hardware "$HARDWARE_LABEL"

# Matrix case 2: KV, deterministic engine fault.
"$VALIDATOR_PYTHON" harness/run_case.py --mode kv --case kv-enginefault \
  --hardware "$HARDWARE_LABEL" \
  --candidate-hf-overrides '{"rms_norm_eps": 1.0}'

# Matrix case 3: round-robin, healthy.
"$VALIDATOR_PYTHON" harness/run_case.py --mode round-robin --case rr-good \
  --hardware "$HARDWARE_LABEL"

# Matrix case 4: round-robin, wrong weights under the same served model name.
"$VALIDATOR_PYTHON" harness/run_case.py --mode round-robin --case rr-wrongweights \
  --hardware "$HARDWARE_LABEL" \
  --candidate-weights /operator/input/Qwen3-0.6B-Base
```

Replace `/operator/input/Qwen3-0.6B-Base` with the operator-controlled local
path. `run_case.py` returning `0` means the harness completed; it does not by
itself mean that the validator accepted the candidate. After each case, inspect
its `summary.json`, its single validator `result.json`, and:

```bash
"$VALIDATOR_PYTHON" harness/leak_check.py "$ROLLOUT_ROOT/runs/<case>"
```

The required outcomes and acceptance/rejection criteria live only in
[`deploy/README.md`](../deploy/README.md#acceptance-criteria). Stop the matrix on
any `harness_error`, missing/duplicate validator result, unexpected outcome,
unexplained request, probe error or source/runtime mismatch. Diagnose with raw
private artifacts, then start a fresh case; never reinterpret an incomplete run
as evidence.

## 5. Generate, review and hand off evidence

Only after all four cases satisfy the deployment contract:

```bash
cd "$POC_TREE"
"$VALIDATOR_PYTHON" harness/summarise.py
"$VALIDATOR_PYTHON" harness/evidence.py
"$VALIDATOR_PYTHON" -m json.tool "$ROLLOUT_ROOT/runs/evidence.json" >/dev/null
```

For internal review, the operator hands off:

- the exact `POC_COMMIT` and `DYNAMO_COMMIT`;
- the unsigned `build-manifest.json` and preflight `report.json`;
- `.rollout/runs/aggregate.md`;
- `.rollout/runs/evidence.json`; and
- a statement that the four required outcomes and accounting invariants were
  reviewed against the deployment contract.

Do not include raw logs, metrics snapshots, configs, environment dumps or
private paths in the routine handoff. If RCA requires them, share them
separately through an approved private channel. Publication is governed by the
single [`public evidence policy`](../deploy/README.md#public-evidence-policy):
only reviewed `evidence.json` is a candidate public artifact. The tooling author
must not present an author-operated private run as operator evidence.

## Runtime and output contract

`run_case.py` needs only `httpx` and runs with any Python that has it. It
refuses to reuse an existing case directory. Each summary records source
revisions, clean/dirty booleans, Python and package versions, editable-install
flags, distribution-file hashes for installed packages, and the
`requirements.txt` hash. Evidence generation requires either local-source
binding for both `ai-dynamo` and `ai-dynamo-runtime`, or an unsigned build
manifest that matches their installed distribution hashes to the recorded
commit. This establishes internal consistency for an operator-generated
manifest, not independent supply-chain provenance or proof that a binary was
built exclusively from that source. A checkout commit by itself is not treated
as executed-code identity.
It does not record interpreter paths, checkout paths, environment variables,
hostnames or operating-system inventory.

Temporary IPC state is not a run artifact. Caller-provided `TMPDIR`, `TMP` and
`TEMP` are preserved. Otherwise the harness creates a short private system-temp
directory and removes it in `finally`; durable run state still defaults to
`.rollout/`.

No container image runs here. The validator's required `dynamo_image` metadata
field therefore carries the operator declaration
`source-build:<dynamo_commit>` instead of an image digest. Treat that value as a
declared-source label only; the separate source/runtime match records what the
installed distribution hashes agree with.

## Generated private artifacts

Each case writes `.rollout/runs/<case>/` by default:

- `summary.json`: worker IDs, validator outcome and release state, exit code,
  and health before and after;
- `*.log`: every process's log;
- `metrics-<phase>-<process>.txt`: `/metrics` from both frontends and both
  workers before the candidate starts, while it is held, and at the end;
- `probe.jsonl`: every probe request with its serving worker;
- `validator.stdout.jsonl` and `validator-artifacts/`: the validator's events
  and evidence bundle.

`leak_check.py <case dir>` reports the authoritative candidate server counter
and the sampled probe count before and after release. Counter interpretation and
its non-atomic boundary with release are defined once in
[`deploy/README.md`](../deploy/README.md#acceptance-criteria).

## Generate the public-candidate aggregate

`.rollout/` is git-ignored. The raw logs, `/metrics` snapshots and
`summary.json` can contain local paths, private addresses and host details, so
do not commit them. Build a path-free aggregate document instead:

```bash
python3 harness/evidence.py  # writes .rollout/runs/evidence.json
```

Schema version 3 reconstructs its command from canonical fields, replaces local
model and weight paths, hashes free-form engine overrides, and records source
checkouts separately from executed runtimes, candidate/pinned/unexplained
request counts, outcomes, and SHA-256 hashes for omitted raw files. Generation
fails when runtime/source binding does not match, on missing or duplicate
validator results, and on absolute paths, IP addresses, URLs, or hostnames in
publishable metadata. Review the generated document before committing it.
Apply the deployment contract's
[`public evidence policy`](../deploy/README.md#public-evidence-policy) before
staging it.

## Limits

- Candidate-local parser mismatch is not a valid rejection case; see the
  dedicated [`repro/parser-mismatch/`](../repro/parser-mismatch/).
- `run_case.py` GPU-case ports are fixed, so run one case at a time. The CPU
  preflight allocates fresh ports and proves listener ownership separately.
