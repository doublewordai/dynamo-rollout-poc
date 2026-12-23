# Deployment contract

The first POC does not prescribe Doubleword's deployment mechanism.

Before running the validator, provide:

- Two individually addressable frontend replicas.
- One existing worker that is ready.
- One candidate worker started with `DYN_START_UNREADY=true`.
- etcd discovery.
- The candidate worker's system-status address.
- A rollout configuration that does not remove the existing worker while the
  candidate remains unready.

Do not add concrete Kubernetes manifests until the engine, model, image, parser
arguments and Doubleword deployment conventions have been selected.

## Dynamo build

The readiness implementation is not on Dynamo `main`. For an experimental
etcd run, the minimum stack ends at upstream PR #19602. Its 4 Dec 2026 head was:

```text
78f8c4c65bfc92beb7506f4a9f6ffc0a1c19d455
```

This is a reproducible experimental target, not a claim of compatibility with
current Dynamo `main`: the root PR #19598 currently conflicts with `main` and
must be rebased by the upstream owners before merge. Do not use a floating
branch or image tag in recorded evidence.

The experiment operator, not the tooling author, builds and installs the pinned
runtime. For a non-editable native wheel, the operator creates the unsigned
build manifest and runs the CPU preflight before allocating a GPU. The manifest
only matches installed distribution hashes to its named commit; it is not
independent supply-chain provenance or proof of exclusive source-to-binary
derivation. The commands and runtime-hygiene contract live only in the canonical
[`harness/README.md`](../harness/README.md).

## Run the validator

```bash
cp config.example.yaml config.yaml

export FRONTEND_0_URL=http://frontend-0.example
export FRONTEND_1_URL=http://frontend-1.example
export CANDIDATE_WORKER_ID=1234
export CANDIDATE_ADMIN_URL=http://candidate.example:9090
export MODEL=your-model
export DYNAMO_COMMIT=exact-dynamo-git-sha
export DYNAMO_IMAGE=immutable-image-reference
export ENGINE=vllm
export HARDWARE=hardware-description
export ROUTING_MODE=kv  # or round-robin

./run-poc.sh config.yaml
```

Every request asks Dynamo to return `nvext.worker_id`, and the validator checks
`nvext.worker_id.decode_worker_id` against the candidate.

Each invocation creates one self-contained directory under
`${ROLLOUT_ROOT:-.rollout}/runs/`, named
with its UTC start time, routing mode and run ID:

```text
.rollout/runs/<timestamp>-<routing-mode>-<run-id>/
├── manifest.json
├── result.json
├── validator.jsonl
└── external/
    └── README.txt
```

`validator.jsonl` receives structured events as the run proceeds. `result.json`
contains the final outcome, release state, events and worker counts.
`manifest.json` contains the reproducibility metadata. Put sanitized frontend
and worker logs in `external/`. Raw `config.yaml` is deliberately not copied
because it may contain private addresses or credentials.

## Tests

```bash
./run-tests.sh
```

## Experiment matrix

Run all four cases against the same model, engine, hardware and Dynamo image.
Change only the routing mode or candidate fault named by the case.

| Case | Routing mode | Candidate fault | Required outcome |
| --- | --- | --- | --- |
| 1 | KV | None | Accepted and released |
| 2 | KV | Wrong weights or broken engine configuration | Rejected and held |
| 3 | Round-robin | None | Accepted and released |
| 4 | Round-robin | Wrong weights or broken engine configuration | Rejected and held |

For every case:

1. Record the configured Dynamo commit and immutable image digest, or confirm
   that the canonical operator preflight passed for a local runtime.
2. Start both frontends and the ready incumbent worker.
3. Start a fresh candidate and confirm `/health` reports the startup hold.
4. Set `ROUTING_MODE` and the other configuration variables for the case.
5. Run `./run-poc.sh config.yaml` once.
6. Preserve the validator result, frontend logs and worker request counts before
   changing the deployment for the next case.

Do not reuse a released candidate for a rejection case. Each candidate process
must start with a new worker identity and a fresh startup hold.

Do not use candidate-local parser settings as a negative case. They are
frontend-owned; the limitation and its reproducer live in
[`repro/parser-mismatch/`](../repro/parser-mismatch/).

## Acceptance criteria

An acceptance case passes only when:

- no validator or background probe is served by the candidate before release;
- every pinned capability check reaches the candidate and passes through both
  frontends;
- background incumbent traffic has no non-200 responses;
- `POST /engine/ready` names the expected worker and returns `ready: true`;
- both frontends subsequently route an unpinned request to the candidate; and
- the result records release-observation latency for each frontend from the
  same release clock.

A rejection case passes only when:

- a pinned capability check detects the wrong-weights or engine fault;
- the validator exits non-zero without calling `POST /engine/ready`;
- authoritative server counters or logs show that the candidate received zero
  unpinned requests;
- the incumbent continues serving through both frontends without errors; and
- the result names the worker, failed check, frontend and failure reason.

Treat missing worker attribution, incomplete results or an unexpected validator
exception as a failed experiment, not as evidence of acceptance or rejection.

The process exit codes preserve that distinction:

- `0`: `released_confirmed`;
- `1`: `held_rejected`;
- `2`: configuration or artifact setup failed; and
- `3`: `held_no_verdict` or `released_unconfirmed`.

The top-level `outcome` is the operational verdict:

- `held_rejected`: checks conclusively rejected the candidate before release;
- `held_no_verdict`: validation stopped before release without a conclusive
  rejection;
- `released_confirmed`: release was acknowledged and observed through both
  frontends;
- `released_unconfirmed`: release was attempted, but acknowledgement or
  frontend observation was incomplete.

The `release.state` field makes exit `3` actionable:

- `not_attempted`: no release request was sent;
- `release_refused`: the readiness endpoint returned the documented,
  non-applying `409` for a worker-ID mismatch. The candidate was not released;
- `release_state_unknown`: a release request was sent, but no trustworthy
  acknowledgement was received. Do not assume the candidate is held and do not
  retry automatically;
- `released_observation_incomplete`: the worker acknowledged release, but one or
  more frontends had not routed an unpinned request to it when validation ended;
- `released_observed`: the worker acknowledged release and both frontends
  observed it.

The validator writes and flushes a conservative `released_unconfirmed`
checkpoint before sending the release request, then replaces it after
acknowledgement and final observation. A later run against the same worker is
blocked when retained artifacts contain an ambiguous release. Use a fresh
worker or reconcile the earlier run instead of retrying blindly.

The built-in probes provide sampled isolation evidence. For an authoritative
count, the validator reads `dynamo_component_requests_total` for the generate
endpoint from `<candidate.admin_url>/metrics` just before it calls
`POST /engine/ready`, or before it exits with a rejection. That counter covers
every request the candidate has handled since it started. The validator compares
it with the pinned requests whose responses named the candidate:

- equal: the `isolation_counted` event and `result.json` record
  `"authoritative": true`, `"scope": "complete_through_snapshot"` and zero
  unpinned requests. That is, zero unpinned requests are server-counted through
  the final pre-release snapshot. The snapshot and `POST /engine/ready` are not
  atomic, so a request arriving between them is not counted;
- more: the validator records `held_no_verdict` and exits `3` without releasing
  the candidate, because a held candidate served unexplained traffic;
- counter unavailable with `isolation.require_server_counter: true`: the
  validator records `held_no_verdict` and exits `3` without releasing;
- counter unavailable with strict mode disabled: the evidence remains sampled
  and cannot establish server-counted isolation.

## Evidence package

The validator creates one artifact directory per run containing its manifest,
result and JSONL events. Keep it as the evidence package for the case and add
only the following sanitized external evidence to its `external/` directory:

- the immutable image digest or unsigned operator build manifest reference;
- a non-identifying hardware description, such as GPU model and count;
- per-frontend and per-worker request counts;
- the relevant sanitized logs; and
- the exact reproducible commands with secrets and private addresses replaced
  by descriptive placeholders.

The entire `.rollout/` tree is ignored intentionally. Review and sanitize any
evidence before adding it to version control.

## Public-repository review

Before committing evidence, inspect every file and remove or replace:

- credentials, tokens, cookies, authorization headers and signed URLs;
- internal frontend, worker, service, registry or cluster addresses;
- cloud account, project, tenant, namespace and cluster identifiers;
- hostnames, node names, serial numbers and provider instance IDs;
- local filesystem paths, operating-system usernames and personal email
  addresses;
- private image repository names and unapproved model identifiers; and
- stack traces or HTTP errors that embed any of the values above.

Keep Git commit IDs, approved public image digests, unsigned build-manifest
hashes, aggregate request counts and non-identifying hardware descriptions
intact because they are needed to reproduce and assess the result. Have a
second person review the staged diff before it is pushed to the public
repository.
