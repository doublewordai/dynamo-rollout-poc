# dynamo-rollout-poc

An open experiment to check that a new [Dynamo](https://github.com/ai-dynamo/dynamo)
worker can be **held out of routing, validated with real requests, and only
then released**. It runs on the upstream worker-readiness stack. Results will
be reported back to the Dynamo community.

## The rollout problem

How do we check that a new model config serves production-like traffic
correctly before it joins the hot request path? And if it doesn't, how do we
stop the rollout automatically?

Today a worker that registers takes traffic at once, and a Ready Pod only
means the engine started. It does not mean the engine serves correctly. In our
own tests we deliberately rolled out a wrong tool-call parser. Every worker
went Ready and the deployment looked healthy, but tool calling was broken on
all of them. Only real requests sent to each worker caught it.

What we need:

1. A new worker starts **unready**. Automatic routing never sends it traffic.
2. A **validator** sends real requests pinned to that worker, through the same
   frontend that clients use.
3. **On pass**, the validator marks the worker ready and it starts taking
   traffic. **On fail**, the worker stays held, the existing workers keep
   serving, and the failure is visible to monitoring.

```text
             unpinned traffic                    pinned validation requests
 clients ─────────────────────► frontends ◄────────────────────────── validator
                                  │    │                                  │
                  (ready only)    │    │  (named worker only)             │
                                  ▼    ▼                                  │
                         existing    candidate ◄── POST /engine/ready ────┘
                         worker      worker         (on pass only)
                                     (DYN_START_UNREADY=true)
```

## What this builds on

The upstream stack by Thomas Montfort and Stefan Schimanski, tracked by the
design proposals
[#19574](https://github.com/ai-dynamo/dynamo/issues/19574) (etcd discovery)
and [#19256](https://github.com/ai-dynamo/dynamo/issues/19256) (Kubernetes
discovery). Pull requests, in stack order:

| PR | What it adds |
| --- | --- |
| [#19598](https://github.com/ai-dynamo/dynamo/pull/19598) | A `ready` flag on endpoint instances; every router mode skips unready instances |
| [#19599](https://github.com/ai-dynamo/dynamo/pull/19599) | The frontend routes a request that names a worker to the worker set that owns it |
| [#19600](https://github.com/ai-dynamo/dynamo/pull/19600) | KV selection skips unready workers unless the caller names one |
| [#19601](https://github.com/ai-dynamo/dynamo/pull/19601) | Kubernetes discovery shows a registered, not-Ready Pod as an unready instance |
| [#19897](https://github.com/ai-dynamo/dynamo/pull/19897) | A per-worker admission probe on the frontend |
| [#19602](https://github.com/ai-dynamo/dynamo/pull/19602) | `DYN_START_UNREADY=true` and `POST /engine/ready` on the worker (etcd discovery) |
| [#20020](https://github.com/ai-dynamo/dynamo/pull/20020) | The operator holds a worker Pod until its frontends admit it |
| [#19618](https://github.com/ai-dynamo/dynamo/pull/19618) | Kind end-to-end tests for the operator gate |

All of these were open as of 14 Dec 2026. Record the exact commit you build
from with every result.

Useful details from #19602:

- A worker is pinned with `nvext.backend_instance_id` in the request body.
- `POST /engine/ready` with `{"worker_id": ...}` on the worker's system status
  server releases the worker. It is one-way.
- There is no status route yet ([#19804](https://github.com/ai-dynamo/dynamo/issues/19804)).
  Until there is, the worker ID comes from the 409 response of
  `POST /engine/ready`, and the unready state from `/health`.
- `DYN_START_UNREADY` is refused under Kubernetes discovery, where Pod
  readiness decides instead.

## Scope (agreed 14 Dec 2026)

**Deployment**

- etcd discovery.
- Two frontends.
- One existing (ready) worker plus one candidate worker started with
  `DYN_START_UNREADY=true`.

**Routing modes:** KV and round-robin.

**Validator checks,** pinned to the candidate:

- text
- streaming
- structured output
- tool calls
- reasoning parsing
- invalid requests are rejected cleanly

**Outcomes:** the validator distinguishes conclusive rejection, failure without
a verdict, confirmed release and unconfirmed release. The operational contract
and exit codes are defined in [`deploy/README.md`](deploy/README.md).

**Failure cases:** wrong weights or a deliberately broken engine configuration.
Both faults are observable through a shared frontend and must leave the candidate
held.

**Known limitation:** tool and reasoning parsing are frontend-owned, so the
shared-frontend checks cannot prove candidate-local parser compatibility. The
mechanism and reproducer are documented in
[`repro/parser-mismatch/`](repro/parser-mismatch/).

**Observability (must have):** a failed validation must emit error logs and
signals that alerting can be built on. They must name the worker, the check
that failed and the reason. In production, an agent or controller watching
the fleet would act on these and roll back automatically. That automation is
out of scope here, but the signals it needs are in scope.

**Deferred**

- multimodal input
- performance (tokens/sec, TTFT, inter-token latency)
- request migration during a rolling update
- disaggregated prefill/decode
- Kubernetes discovery and the operator gate

## Run and evaluate

- [`deploy/README.md`](deploy/README.md) owns the validator configuration,
  admission outcomes, acceptance criteria and evidence-review policy.
- [`harness/README.md`](harness/README.md) owns local end-to-end execution,
  generated files and aggregate results.
- [`repro/parser-mismatch/`](repro/parser-mismatch/) owns the parser limitation
  reproducer.

Repo-managed run state defaults to the disposable `.rollout/` tree through
`ROLLOUT_ROOT`. Caller-provided model, compiler and package cache locations are
preserved and may therefore live outside that tree. The referenced runbooks
document managed output paths where relevant.

All generated state is contained under `ROLLOUT_ROOT`, which defaults to
`.rollout/`: the local environment, case runs, parser reproduction output,
Python and dependency caches, and temporary files. Set `ROLLOUT_ROOT` to move
that single disposable tree.

## Contributing

Scripts and configs go in this repo through pull requests. Use
conventional-commit titles, e.g. `feat(validator): add tool-call check`. Raw
`.rollout/` data must not be committed; add only reviewed, sanitized aggregate
evidence to version control.
