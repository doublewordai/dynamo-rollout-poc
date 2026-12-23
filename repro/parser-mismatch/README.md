# Repro: worker parser config is not part of WorkerSet compatibility

A worker started with a different `--dyn-tool-call-parser` than the workers
already serving a model joins the same WorkerSet without a warning. Each
frontend keeps the parser of the first model card it saw. A frontend that starts
later can pick the new worker's parser, so two frontends serve the same model
and the same worker with different output parsing.

For rollout validation this means a check sent through a shared frontend, even
pinned to the candidate with `nvext.backend_instance_id`, cannot see a
candidate's parser config. The fault appears only after the old workers leave
and a frontend restarts.

## Run

Needs one GPU with about 9 GB free, the operator-built Dynamo environment from
the canonical [`harness/README.md`](../../harness/README.md), and the `etcd` and
`nats-server` binaries. The script starts and stops everything itself (local
etcd on 23790, NATS on 42220, frontends on 8100 and 8101). This reproducer
demonstrates the parser limitation; it does not produce rollout evidence.

```bash
DYNAMO_PYTHON=/path/to/venv/bin/python \
ETCD_BIN=/path/to/etcd NATS_BIN=/path/to/nats-server \
python3 repro.py   # writes .rollout/repro/parser-mismatch
                  # needs httpx; exits 1 when the divergence reproduces
```

## Steps and expected output

1. Frontend A and worker W1 (`hermes`, correct for Qwen3) start.
2. Worker W2 (`pythonic`, wrong) joins. Frontend A logs no rejection.
3. A tool call through A pinned to W2 returns `tool_calls`: A parses W2's output
   with W1's parser.
4. W1 stops. A tool call through A still returns `tool_calls`.
5. Frontend B starts. A tool call through B, served by the same W2, returns
   `<tool_call>…</tool_call>` as plain content. A still returns `tool_calls`.

The frontends' `Selected model parser route` log lines show `hermes` on A and
`pythonic` on B. `.rollout/repro/parser-mismatch/result.json` has the full
result; the adjacent `*.log` files contain the process logs.
