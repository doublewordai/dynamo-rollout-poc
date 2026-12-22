# Local run harness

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

- A Dynamo build that includes the readiness stack (ai-dynamo/dynamo#19598 to
  ai-dynamo/dynamo#19618), installed in a venv together with vLLM.
- The `etcd` and `nats-server` binaries.
- About 9 GB of free GPU memory for the default model, Qwen/Qwen3-0.6B. Each
  worker takes a third of the GPU.

## Run

```bash
export DYNAMO_PYTHON=/path/to/dynamo-venv/bin/python
export DYNAMO_TREE=/path/to/dynamo-checkout       # records the commit SHA
export ETCD_BIN=/path/to/etcd NATS_BIN=/path/to/nats-server
export VALIDATOR_PYTHON=.rollout/env/bin/python    # created by ./run-tests.sh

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
refuses to reuse an existing case directory.

No container image runs here, so the run metadata records
`dynamo_image: source-build:<dynamo_commit>` instead of an image digest.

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

`leak_check.py <case dir>` gives two independent leak counts:

- **Server:** the candidate's own `dynamo_component_requests_total` for the
  generate endpoint. It covers every request the worker handled, so it is
  authoritative. The harness reads it after the probe has run against the held
  candidate for 10 seconds, and the validator reads it again just before
  release. The count is complete through that last snapshot; reading it and
  `POST /engine/ready` are not atomic.
- **Probe:** the harness's probe requests served by the candidate, split at the
  validator's `candidate_released` event. This is a sample.

## Publishing results

`.rollout/` is git-ignored. The raw logs, `/metrics` snapshots and
`summary.json` can contain local paths, private addresses and host details, so
do not commit them. Publish aggregate tables, such as `summarise.py` output,
and public code identifiers only.

## Limits

- The incumbent always uses the `hermes` tool-call parser. Changing the
  candidate's parser with `--candidate-parser` is not a valid rejection case;
  see the parser limitation in the top-level README and
  `repro/parser-mismatch/`.
- Ports are fixed, so run one case at a time.
