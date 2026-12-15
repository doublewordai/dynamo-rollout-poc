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

Each invocation creates one self-contained directory under `artifacts/`, named
with its UTC start time, routing mode and run ID:

```text
artifacts/<timestamp>-<routing-mode>-<run-id>/
├── manifest.json
├── result.json
├── validator.jsonl
└── external/
    └── README.txt
```

`validator.jsonl` receives structured events as the run proceeds. `result.json`
contains the final outcome, events and worker counts. `manifest.json` contains
the reproducibility metadata. Put sanitized frontend and worker logs in
`external/`. Raw `config.yaml` is deliberately not copied because it may contain
private addresses or credentials.

## Tests

```bash
./run-tests.sh
```

## Experiment matrix

Run all four cases against the same model, engine, hardware and Dynamo image.
Change only the routing mode or parser configuration named by the case.

| Case | Routing mode | Candidate parser | Required outcome |
| --- | --- | --- | --- |
| 1 | KV | Correct | Accepted and released |
| 2 | KV | Deliberately mismatched | Rejected and held |
| 3 | Round-robin | Correct | Accepted and released |
| 4 | Round-robin | Deliberately mismatched | Rejected and held |

For every case:

1. Verify the configured Dynamo commit and immutable image digest.
2. Start both frontends and the ready incumbent worker.
3. Start a fresh candidate and confirm `/health` reports the startup hold.
4. Set `ROUTING_MODE` and the other configuration variables for the case.
5. Run `./run-poc.sh config.yaml` once.
6. Preserve the validator result, frontend logs and worker request counts before
   changing the deployment for the next case.

Do not reuse a released candidate for a rejection case. Each candidate process
must start with a new worker identity and a fresh startup hold.

## Acceptance criteria

An acceptance case passes only when:

- zero unpinned requests reach the candidate before release;
- every pinned capability check reaches the candidate and passes through both
  frontends;
- background incumbent traffic has no non-200 responses;
- `POST /engine/ready` names the expected worker and returns `ready: true`;
- both frontends subsequently route an unpinned request to the candidate; and
- the result records release-observation latency for each frontend from the
  same release clock.

A rejection case passes only when:

- the tool-call check detects the deliberately mismatched parser;
- the validator exits non-zero without calling `POST /engine/ready`;
- the candidate receives zero unpinned requests;
- the incumbent continues serving through both frontends without errors; and
- the result names the worker, failed check, frontend and failure reason.

Treat missing worker attribution, incomplete results or an unexpected validator
exception as a failed experiment, not as evidence of acceptance or rejection.

## Evidence package

The validator creates one artifact directory per run. Keep that directory as
the evidence package for the case; add the following sanitized external evidence
to its `external/` directory:

- the generated validator JSON result and JSONL event log;
- the Dynamo commit and immutable image digest;
- the validator commit;
- model, engine, parser and routing-mode descriptions;
- a non-identifying hardware description, such as GPU model and count;
- per-frontend and per-worker request counts;
- the relevant sanitized logs; and
- the exact reproducible commands with secrets and private addresses replaced
  by descriptive placeholders.

The entire `artifacts/` tree is ignored intentionally. Review and sanitize a run
directory before copying it into a case-specific location for publication.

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

Keep Git commit IDs, approved public image digests, aggregate request counts and
non-identifying hardware descriptions intact because they are needed to
reproduce and assess the result. Have a second person review the staged diff
before it is pushed to the public repository.
