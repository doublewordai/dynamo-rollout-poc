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

- An operator-built Dynamo runtime that includes the readiness stack
  (ai-dynamo/dynamo#19598 to ai-dynamo/dynamo#19618), with `ai-dynamo` and
  `ai-dynamo-runtime` installed in a venv together with vLLM. For non-editable
  wheels, the build manifest matches installed distribution hashes to the
  recorded checkout; it does not prove exclusive source-to-binary derivation.
- The `etcd` and `nats-server` binaries.
- Linux `/proc`, used to prove that the spawned preflight processes own their
  dynamically allocated loopback listeners.
- About 9 GB of free GPU memory for the default model, Qwen/Qwen3-0.6B. Each
  worker takes a third of the GPU.

## Operator run

```bash
export DYNAMO_PYTHON=/path/to/dynamo-venv/bin/python
export DYNAMO_TREE=/path/to/dynamo-checkout       # records the commit SHA
export ETCD_BIN=/path/to/etcd NATS_BIN=/path/to/nats-server
export VALIDATOR_PYTHON=.rollout/env/bin/python    # created by ./run-tests.sh

# For a non-editable native wheel, the operator writes this unsigned manifest
# after building and installing the pinned checkout. It matches installed
# distribution hashes to the named commit; it is not supply-chain provenance.
$DYNAMO_PYTHON harness/provenance.py \
  --expected-source "$DYNAMO_TREE" \
  --source-commit "$(git -C "$DYNAMO_TREE" rev-parse HEAD)" \
  --write-build-manifest /operator/output/build-manifest.json
export DYNAMO_BUILD_MANIFEST=/operator/output/build-manifest.json

# Required before allocating a GPU. It uses dynamic ports, unique NATS
# credentials, child liveness and Linux socket ownership checks.
python3 harness/preflight.py

# Healthy candidate: expect release.
python3 harness/run_case.py --mode kv --case kv-good

# Engine fault, same model card: expect the candidate to stay held.
python3 harness/run_case.py --mode kv --case kv-enginefault \
  --candidate-hf-overrides '{"rms_norm_eps": 1.0}'

# Wrong weights under the same model name: expect the candidate to stay held.
python3 harness/run_case.py --mode round-robin --case rr-wrongweights \
  --candidate-weights /path/to/Qwen3-0.6B-Base

python3 harness/summarise.py  # writes .rollout/runs/aggregate.md
```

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

## Evidence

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

## Sanitized evidence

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

## Limits

- Candidate-local parser mismatch is not a valid rejection case; see the
  dedicated [`repro/parser-mismatch/`](../repro/parser-mismatch/).
- `run_case.py` GPU-case ports are fixed, so run one case at a time. The CPU
  preflight allocates fresh ports and proves listener ownership separately.
