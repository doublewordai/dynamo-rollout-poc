#!/usr/bin/env python3

import argparse
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml


class ValidationFailure(Exception):
    pass


class ExperimentFailure(Exception):
    """The harness cannot make a trustworthy admission decision."""


class IsolationFailure(ExperimentFailure):
    def __init__(self, message: str, evidence: dict[str, Any]):
        super().__init__(message)
        self.evidence = evidence


EVENTS: list[dict[str, Any]] = []
# Pinned requests whose response named the candidate as the serving worker.
PINNED_SERVED = 0
GENERATE_REQUESTS = re.compile(
    r"^dynamo_component_requests_total\{([^}]*)\}\s+(\S+)$", re.MULTILINE
)
EVENT_LOG_PATH: Path | None = None
EVENT_LOCK = threading.Lock()
WorkerCounts = dict[str, Counter[str]]
REPO = Path(__file__).resolve().parent


def rollout_root() -> Path:
    root = Path(os.environ.get("ROLLOUT_ROOT", ".rollout"))
    if not root.is_absolute():
        root = REPO / root
    return root.resolve()


def artifact_root(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = REPO / path
    path = path.resolve()
    root = rollout_root()
    try:
        path.relative_to(root)
    except ValueError as error:
        raise ValidationFailure(
            f"artifacts_dir must be inside ROLLOUT_ROOT ({root})"
        ) from error
    if path == root:
        raise ValidationFailure("artifacts_dir must be below ROLLOUT_ROOT")
    return path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def emit(level: str, event: str, **fields: Any) -> None:
    record = {
        "timestamp": utc_now(),
        "level": level,
        "event": event,
        **fields,
    }
    line = json.dumps(record, sort_keys=True)
    with EVENT_LOCK:
        EVENTS.append(record)
        if EVENT_LOG_PATH is not None:
            with EVENT_LOG_PATH.open("a") as stream:
                stream.write(line + "\n")
    print(line, flush=True)


def new_worker_counts(config: dict[str, Any]) -> WorkerCounts:
    return {frontend["name"]: Counter() for frontend in config["frontends"]}


def plain_worker_counts(counts: WorkerCounts) -> dict[str, dict[str, int]]:
    return {frontend: dict(worker_counts) for frontend, worker_counts in counts.items()}


def require_mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationFailure(f"{name} must be an object")
    return value


def require_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationFailure(f"{name} must be a non-empty string")
    return value


def require_positive_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValidationFailure(f"{name} must be greater than zero")
    return float(value)


def validate_config(config: dict[str, Any]) -> None:
    metadata = require_mapping(config.get("metadata"), "metadata")
    for field in (
        "dynamo_commit",
        "model",
        "engine",
        "hardware",
        "routing_mode",
        "dynamo_image",
    ):
        require_string(metadata.get(field), f"metadata.{field}")
    if not re.fullmatch(r"[0-9a-fA-F]{40}", metadata["dynamo_commit"]):
        raise ValidationFailure("metadata.dynamo_commit must be a full 40-character SHA")
    image = metadata["dynamo_image"]
    if image.startswith("source-build:"):
        # A run from a local build executes no image; it names the commit instead.
        if image.removeprefix("source-build:") != metadata["dynamo_commit"]:
            raise ValidationFailure(
                "metadata.dynamo_image source-build:<sha> must match metadata.dynamo_commit"
            )
    elif not re.fullmatch(r"[^\s@]+@sha256:[0-9a-fA-F]{64}", image):
        raise ValidationFailure(
            "metadata.dynamo_image must be an immutable @sha256 digest reference "
            "or source-build:<dynamo_commit>"
        )
    if metadata["routing_mode"] not in {"kv", "round-robin"}:
        raise ValidationFailure(
            "metadata.routing_mode must be 'kv' or 'round-robin'"
        )

    frontends = config.get("frontends")
    if not isinstance(frontends, list) or len(frontends) != 2:
        raise ValidationFailure("frontends must contain exactly two entries")
    frontend_names: set[str] = set()
    for index, frontend_value in enumerate(frontends):
        frontend = require_mapping(frontend_value, f"frontends.{index}")
        name = require_string(frontend.get("name"), f"frontends.{index}.name")
        require_string(frontend.get("url"), f"frontends.{index}.url")
        if name in frontend_names:
            raise ValidationFailure(f"duplicate frontend name: {name}")
        frontend_names.add(name)

    candidate = require_mapping(config.get("candidate"), "candidate")
    if candidate.get("worker_id") in (None, ""):
        raise ValidationFailure("candidate.worker_id is required")
    require_string(candidate.get("admin_url"), "candidate.admin_url")

    request = require_mapping(config.get("request"), "request")
    require_positive_number(
        request.get("timeout_seconds"), "request.timeout_seconds"
    )
    require_string(request.get("pin_field"), "request.pin_field")

    identity = require_mapping(config.get("worker_identity"), "worker_identity")
    header = identity.get("header")
    path = identity.get("json_path")
    if header is not None and not isinstance(header, str):
        raise ValidationFailure("worker_identity.header must be null or a string")
    if path is not None and not isinstance(path, str):
        raise ValidationFailure("worker_identity.json_path must be null or a string")
    if not header and not path:
        raise ValidationFailure(
            "worker_identity must configure a header or json_path"
        )

    isolation = require_mapping(config.get("isolation"), "isolation")
    attempts = isolation.get("requests_per_frontend")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts <= 0:
        raise ValidationFailure(
            "isolation.requests_per_frontend must be a positive integer"
        )
    if not isinstance(isolation.get("require_server_counter"), bool):
        raise ValidationFailure(
            "isolation.require_server_counter must be true or false"
        )

    background = require_mapping(
        config.get("background_traffic"), "background_traffic"
    )
    require_positive_number(
        background.get("interval_seconds"),
        "background_traffic.interval_seconds",
    )

    release = require_mapping(config.get("release"), "release")
    require_positive_number(release.get("timeout_seconds"), "release.timeout_seconds")
    require_positive_number(
        release.get("poll_interval_seconds"),
        "release.poll_interval_seconds",
    )

    artifacts_dir = require_string(config.get("artifacts_dir"), "artifacts_dir")
    config["artifacts_dir"] = str(artifact_root(artifacts_dir))
    validate_request_spec(config.get("traffic_probe"), "traffic_probe")

    checks = config.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ValidationFailure("checks must be a non-empty list")
    names: set[str] = set()
    for index, check_value in enumerate(checks):
        check = validate_request_spec(check_value, f"checks.{index}")
        name = require_string(check.get("name"), f"checks.{index}.name")
        if name in names:
            raise ValidationFailure(f"duplicate check name: {name}")
        names.add(name)
        expect = require_mapping(check.get("expect"), f"checks.{index}.expect")
        status = expect.get("status")
        statuses = status if isinstance(status, list) else [status]
        if not statuses or any(
            isinstance(item, bool) or not isinstance(item, int) for item in statuses
        ):
            raise ValidationFailure(
                f"checks.{index}.expect.status must be an integer or list of integers"
            )
        assertions = expect.get("assertions", [])
        if not isinstance(assertions, list) or any(
            not isinstance(rule, dict) for rule in assertions
        ):
            raise ValidationFailure(
                f"checks.{index}.expect.assertions must be a list of objects"
            )

    required = {
        "text",
        "streaming",
        "structured-output",
        "tool-call",
        "reasoning",
        "invalid-request",
    }
    missing = sorted(required - names)
    if missing:
        raise ValidationFailure(f"checks are missing: {', '.join(missing)}")


def validate_request_spec(value: Any, name: str) -> dict[str, Any]:
    spec = require_mapping(value, name)
    require_string(spec.get("endpoint"), f"{name}.endpoint")
    body = require_mapping(spec.get("body"), f"{name}.body")
    if isinstance(body.get("messages"), list):
        max_tokens = body.get("max_tokens")
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or max_tokens <= 0
        ):
            raise ValidationFailure(
                f"{name}.body.max_tokens must be a positive integer"
            )
    return spec


def load_config(path: str) -> tuple[dict[str, Any], str]:
    raw = os.path.expandvars(Path(path).read_text())
    unresolved = sorted(set(re.findall(r"\$\{[^}]+\}", raw)))
    if unresolved:
        raise ValidationFailure(
            f"Unresolved configuration variables: {', '.join(unresolved)}"
        )

    config = yaml.safe_load(raw)
    if not isinstance(config, dict):
        raise ValidationFailure("Configuration must be a YAML object")
    validate_config(config)
    return config, hashlib.sha256(raw.encode()).hexdigest()


def worker_id(value: Any) -> Any:
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return value


def get_path(value: Any, path: str) -> Any:
    current = value
    for part in path.split("."):
        if isinstance(current, list):
            current = current[int(part)]
        elif isinstance(current, dict):
            current = current[part]
        else:
            raise KeyError(path)
    return current


def response_worker(
    config: dict[str, Any],
    response: httpx.Response,
    payload: Any | None,
) -> str | None:
    identity = config["worker_identity"]
    header = identity.get("header")
    if header and response.headers.get(header):
        return response.headers[header]

    path = identity.get("json_path")
    if path and payload is not None:
        try:
            value = get_path(payload, path)
            return None if value is None else str(value)
        except (KeyError, IndexError, TypeError, ValueError):
            return None
    return None


def prepare_nvext(
    config: dict[str, Any],
    body: dict[str, Any],
    *,
    pinned: bool,
) -> None:
    nvext = body.setdefault("nvext", {})
    if not isinstance(nvext, dict):
        raise ValidationFailure("request body nvext must be an object")

    extra_fields = nvext.setdefault("extra_fields", [])
    if not isinstance(extra_fields, list):
        raise ValidationFailure("request body nvext.extra_fields must be a list")
    if "worker_id" not in extra_fields:
        extra_fields.append("worker_id")

    if pinned:
        pin_field = config["request"]["pin_field"]
        nvext[pin_field] = worker_id(config["candidate"]["worker_id"])


def make_unique(body: dict[str, Any]) -> None:
    """Avoid repeatedly presenting an identical KV-cache-affine prompt."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return
    last = messages[-1]
    if not isinstance(last, dict):
        return
    content = last.get("content")
    if isinstance(content, str):
        last["content"] = f"{content} request={uuid.uuid4()}"


def parse_stream(
    config: dict[str, Any],
    response: httpx.Response,
) -> tuple[str, str | None, bool, bool, str]:
    lines: list[str] = []
    content: list[str] = []
    serving_worker: str | None = None
    saw_done = False
    saw_finish_reason = False
    for line in response.iter_lines():
        if not line:
            continue
        lines.append(line)
        if not line.startswith("data:"):
            continue
        data = line.removeprefix("data:").strip()
        if data == "[DONE]":
            saw_done = True
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError as error:
            raise ExperimentFailure("stream contains malformed JSON data") from error
        serving_worker = response_worker(config, response, payload) or serving_worker
        try:
            choice = payload["choices"][0]
            delta_content = choice.get("delta", {}).get("content")
            if isinstance(delta_content, str):
                content.append(delta_content)
            if choice.get("finish_reason") is not None:
                saw_finish_reason = True
        except (KeyError, IndexError, TypeError):
            continue
    return (
        "".join(content),
        serving_worker,
        saw_done,
        saw_finish_reason,
        "\n".join(lines),
    )


def send_request(
    client: httpx.Client,
    config: dict[str, Any],
    frontend: dict[str, str],
    request_spec: dict[str, Any],
    *,
    pinned: bool,
    unique: bool = False,
) -> dict[str, Any]:
    body = copy.deepcopy(request_spec["body"])
    prepare_nvext(config, body, pinned=pinned)
    if unique:
        make_unique(body)

    url = frontend["url"].rstrip("/") + request_spec["endpoint"]
    if request_spec.get("stream", False):
        with client.stream("POST", url, json=body) as response:
            text, serving_worker, saw_done, saw_finish_reason, raw_text = parse_stream(
                config, response
            )
            return {
                "status": response.status_code,
                "text": text,
                "json": None,
                "worker": serving_worker,
                "stream_done": saw_done,
                "stream_finish_reason": saw_finish_reason,
                "raw_text": raw_text,
            }

    response = client.post(url, json=body)
    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError):
        payload = None
    return {
        "status": response.status_code,
        "text": response.text,
        "json": payload,
        "worker": response_worker(config, response, payload),
    }


def assert_expected(
    check_name: str,
    expect: dict[str, Any],
    result: dict[str, Any],
) -> None:
    expected_status = expect["status"]
    allowed = expected_status if isinstance(expected_status, list) else [expected_status]
    if result["status"] not in allowed:
        raise ValidationFailure(
            f"{check_name}: expected status {allowed}, received "
            f"{result['status']}: {result['text'][:500]}"
        )

    for rule in expect.get("assertions", []):
        if "body_contains" in rule:
            expected = str(rule["body_contains"])
            if expected not in result["text"]:
                raise ValidationFailure(
                    f"{check_name}: response body does not contain {expected!r}"
                )
            continue
        if "body_not_contains" in rule:
            unexpected = str(rule["body_not_contains"])
            if unexpected in result["text"]:
                raise ValidationFailure(
                    f"{check_name}: response body contains {unexpected!r}"
                )
            continue

        path = require_string(rule.get("json_path"), f"{check_name}.json_path")
        try:
            actual = get_path(result["json"], path)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ValidationFailure(
                f"{check_name}: response is missing {path}"
            ) from error

        if "equals" in rule and actual != rule["equals"]:
            raise ValidationFailure(
                f"{check_name}: {path} expected {rule['equals']!r}, "
                f"received {actual!r}"
            )
        if "equals_trimmed" in rule:
            if not isinstance(actual, str) or actual.strip() != rule["equals_trimmed"]:
                raise ValidationFailure(
                    f"{check_name}: trimmed {path} expected "
                    f"{rule['equals_trimmed']!r}, received {actual!r}"
                )
        if rule.get("non_empty") and (
            actual is None or not isinstance(actual, str) or not actual.strip()
        ):
            raise ValidationFailure(f"{check_name}: {path} must be non-empty")

        if rule.get("valid_json") or "parsed_equals" in rule:
            if not isinstance(actual, str):
                raise ValidationFailure(f"{check_name}: {path} is not a JSON string")
            try:
                parsed = json.loads(actual)
            except json.JSONDecodeError as error:
                raise ValidationFailure(
                    f"{check_name}: {path} is not valid JSON: {error}"
                ) from error
            if "parsed_equals" in rule and parsed != rule["parsed_equals"]:
                raise ValidationFailure(
                    f"{check_name}: parsed {path} expected "
                    f"{rule['parsed_equals']!r}, received {parsed!r}"
                )


def probe_unpinned(
    client: httpx.Client,
    config: dict[str, Any],
    frontend: dict[str, str],
) -> str:
    result = send_request(
        client,
        config,
        frontend,
        config["traffic_probe"],
        pinned=False,
        unique=True,
    )
    if result["status"] != 200:
        raise ValidationFailure(
            f"{frontend['name']}: unpinned request returned "
            f"{result['status']}: {result['text'][:500]}"
        )
    serving_worker = result["worker"]
    if serving_worker is None:
        raise ValidationFailure(
            f"{frontend['name']}: response does not identify the serving worker"
        )
    candidate = str(config["candidate"]["worker_id"])
    if serving_worker == candidate:
        raise ValidationFailure(
            f"{frontend['name']}: held candidate {candidate} received unpinned traffic"
        )
    return serving_worker


def run_isolation(
    client: httpx.Client,
    config: dict[str, Any],
    counts: WorkerCounts,
) -> None:
    attempts = config["isolation"]["requests_per_frontend"]
    for frontend in config["frontends"]:
        for _ in range(attempts):
            counts[frontend["name"]][probe_unpinned(client, config, frontend)] += 1
    emit(
        "info",
        "isolation_samples_passed",
        requests_per_frontend=attempts,
        authoritative=False,
        worker_counts=plain_worker_counts(counts),
    )


class BackgroundTraffic:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.counts = new_worker_counts(config)
        self.failures: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name="rollout-background-traffic",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()
        emit(
            "info" if not self.failures else "error",
            "background_traffic_stopped",
            worker_counts=plain_worker_counts(self.counts),
            failures=self.failures,
        )
        if self.failures:
            raise ValidationFailure(self.failures[0])

    def _run(self) -> None:
        timeout = self.config["request"]["timeout_seconds"]
        interval = self.config["background_traffic"]["interval_seconds"]
        try:
            with httpx.Client(timeout=timeout) as client:
                while not self._stop.is_set():
                    for frontend in self.config["frontends"]:
                        if self._stop.is_set():
                            break
                        try:
                            worker = probe_unpinned(client, self.config, frontend)
                            self.counts[frontend["name"]][worker] += 1
                        except (httpx.HTTPError, ValidationFailure) as error:
                            message = f"{frontend['name']}: {error}"
                            self.failures.append(message)
                            emit(
                                "error",
                                "background_traffic_failed",
                                frontend=frontend["name"],
                                reason=str(error),
                            )
                            self._stop.set()
                            break
                    self._stop.wait(interval)
        except Exception as error:
            self.failures.append(f"background traffic error: {error}")


def run_checks(
    client: httpx.Client,
    config: dict[str, Any],
    counts: WorkerCounts,
) -> list[str]:
    global PINNED_SERVED
    failures: list[str] = []
    candidate = str(config["candidate"]["worker_id"])
    for check in config["checks"]:
        for frontend in config["frontends"]:
            counts[frontend["name"]][probe_unpinned(client, config, frontend)] += 1
            try:
                result = send_request(
                    client,
                    config,
                    frontend,
                    check,
                    pinned=True,
                )
                if result["worker"] == candidate:
                    PINNED_SERVED += 1
                if check.get("stream", False) and result["status"] == 200:
                    if not result.get("stream_done"):
                        raise ExperimentFailure(
                            f"{check['name']}: stream ended without [DONE]"
                        )
                    if not result.get("stream_finish_reason"):
                        raise ExperimentFailure(
                            f"{check['name']}: stream ended without a finish_reason"
                        )
                assert_expected(check["name"], check["expect"], result)
                if check.get("require_candidate", True):
                    if result["worker"] is None:
                        raise ExperimentFailure(
                            f"{check['name']}: response does not identify the serving worker"
                        )
                    if result["worker"] != candidate:
                        raise ExperimentFailure(
                            f"{check['name']}: expected candidate {candidate}, "
                            f"received worker {result['worker']}"
                        )
                emit(
                    "info",
                    "check_passed",
                    check=check["name"],
                    frontend=frontend["name"],
                    worker=result["worker"],
                    status=result["status"],
                )
            except httpx.HTTPError as error:
                raise ExperimentFailure(
                    f"{frontend['name']}/{check['name']}: request failed: {error}"
                ) from error
            except ExperimentFailure as error:
                raise ExperimentFailure(
                    f"{frontend['name']}/{check['name']}: {error}"
                ) from error
            except ValidationFailure as error:
                message = str(error)
                failures.append(f"{frontend['name']}/{check['name']}: {message}")
                emit(
                    "error",
                    "check_failed",
                    check=check["name"],
                    frontend=frontend["name"],
                    worker_id=candidate,
                    reason=message,
                )
            counts[frontend["name"]][probe_unpinned(client, config, frontend)] += 1
    return failures


def candidate_generate_requests(
    client: httpx.Client,
    config: dict[str, Any],
) -> int | None:
    """Generate requests the candidate has handled, from its own /metrics."""
    url = config["candidate"]["admin_url"].rstrip("/") + "/metrics"
    try:
        response = client.get(url)
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    values = [
        float(value)
        for labels, value in GENERATE_REQUESTS.findall(response.text)
        if 'dynamo_endpoint="generate"' in labels
    ]
    return int(sum(values)) if values else None


def count_isolation(
    client: httpx.Client,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Check the held candidate served only the validator's pinned requests.

    The candidate's request counter covers every request it handled since it
    started, up to the moment it is read. Reading it and POST /engine/ready are
    not atomic, so the count is complete through this snapshot only. Without
    the counter, fall back to the sampled probes.
    """
    served = candidate_generate_requests(client, config)
    if served is None:
        evidence = {"method": "sampled_client_probes", "authoritative": False}
        if config["isolation"]["require_server_counter"]:
            emit("error", "isolation_counter_unavailable", **evidence)
            raise IsolationFailure(
                "candidate generate-request counter is required but unavailable",
                evidence,
            )
        return evidence
    evidence = {
        "method": "candidate_request_counter",
        "authoritative": True,
        "scope": "complete_through_snapshot",
        "snapshot_at": utc_now(),
        "candidate_generate_requests": served,
        "pinned_requests_served": PINNED_SERVED,
        "unpinned_requests": served - PINNED_SERVED,
    }
    if served != PINNED_SERVED:
        emit("error", "isolation_counted", **evidence)
        raise IsolationFailure(
            f"held candidate handled {served} generate requests, but the "
            f"validator's pinned requests account for {PINNED_SERVED}",
            evidence,
        )
    emit("info", "isolation_counted", **evidence)
    return evidence


def release_candidate(
    client: httpx.Client,
    config: dict[str, Any],
    release: dict[str, Any] | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> float:
    if release is None:
        release = new_release_evidence(config)
    url = config["candidate"]["admin_url"].rstrip("/") + "/engine/ready"
    candidate = worker_id(config["candidate"]["worker_id"])
    started = time.monotonic()
    release.update(
        attempted=True,
        state="release_state_unknown",
        request_started_at=utc_now(),
    )
    emit("info", "release_attempted", worker_id=str(candidate))
    if checkpoint is not None:
        checkpoint()
    response = client.post(url, json={"worker_id": candidate})
    release["response_status"] = response.status_code
    if response.status_code == 409:
        try:
            refusal = response.json()
        except (json.JSONDecodeError, ValueError):
            refusal = {}
        actual_worker = refusal.get("worker_id")
        # Dynamo's wrong-worker contract is a non-applying 409 that names the
        # actual worker. No other 4xx response is assumed to be non-applying.
        if actual_worker is not None and str(actual_worker) != str(candidate):
            release.update(
                state="release_refused",
                refused_at=utc_now(),
                refused_worker_id=str(actual_worker),
            )
            emit(
                "error",
                "release_refused",
                requested_worker_id=str(candidate),
                actual_worker_id=str(actual_worker),
                response_status=response.status_code,
            )
            if checkpoint is not None:
                checkpoint()
            raise ValidationFailure(
                f"release refused for worker {candidate}: endpoint names "
                f"worker {actual_worker}"
            )
    if response.status_code != 200:
        raise ValidationFailure(
            f"release returned {response.status_code}: {response.text[:500]}"
        )
    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError) as error:
        raise ValidationFailure("release response is not JSON") from error
    if payload.get("worker_id") is None or str(payload["worker_id"]) != str(candidate):
        raise ValidationFailure(f"release response names another worker: {payload}")
    if payload.get("ready") is not True:
        raise ValidationFailure(f"release did not report ready=true: {payload}")
    release.update(
        state="released_observation_incomplete",
        acknowledged_at=utc_now(),
        acknowledged_worker_id=str(payload["worker_id"]),
        ready=True,
    )
    emit(
        "info",
        "candidate_released",
        worker_id=str(candidate),
        request_elapsed_ms=round((time.monotonic() - started) * 1000, 2),
    )
    if checkpoint is not None:
        checkpoint()
    return started


def wait_for_release(
    client: httpx.Client,
    config: dict[str, Any],
    release_started: float,
    release: dict[str, Any] | None = None,
) -> dict[str, dict[str, int]]:
    if release is None:
        release = new_release_evidence(config)
        release.update(attempted=True, state="released_observation_incomplete")
    candidate = str(config["candidate"]["worker_id"])
    timeout = config["release"]["timeout_seconds"]
    interval = config["release"]["poll_interval_seconds"]
    deadline = release_started + timeout
    pending = {frontend["name"]: frontend for frontend in config["frontends"]}
    attempts = Counter({name: 0 for name in pending})
    counts = new_worker_counts(config)

    while pending and time.monotonic() < deadline:
        for name, frontend in list(pending.items()):
            attempts[name] += 1
            release["frontends"][name]["attempts"] = attempts[name]
            result = send_request(
                client,
                config,
                frontend,
                config["traffic_probe"],
                pinned=False,
                unique=True,
            )
            if result["status"] == 200 and result["worker"] is not None:
                counts[name][result["worker"]] += 1
            if result["status"] == 200 and result["worker"] == candidate:
                elapsed_ms = round(
                    (time.monotonic() - release_started) * 1000,
                    2,
                )
                release["frontends"][name].update(
                    observed=True,
                    observed_at=utc_now(),
                    elapsed_ms=elapsed_ms,
                )
                emit(
                    "info",
                    "release_observed",
                    frontend=name,
                    worker_id=candidate,
                    attempts=attempts[name],
                    elapsed_ms=elapsed_ms,
                )
                del pending[name]
        if pending:
            time.sleep(interval)

    if pending:
        release["pending_frontends"] = sorted(pending)
        emit(
            "error",
            "release_observation_incomplete",
            worker_id=candidate,
            pending_frontends=release["pending_frontends"],
        )
        raise ValidationFailure(
            f"candidate {candidate} did not receive unpinned traffic through "
            f"{', '.join(sorted(pending))} within {timeout}s"
        )
    release.update(
        state="released_observed",
        observed_at=utc_now(),
        pending_frontends=[],
    )
    return plain_worker_counts(counts)


def new_release_evidence(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "attempted": False,
        "state": "not_attempted",
        "worker_id": str(config["candidate"]["worker_id"]),
        "frontends": {
            frontend["name"]: {"observed": False, "attempts": 0}
            for frontend in config["frontends"]
        },
    }


def failure_outcome(release: dict[str, Any]) -> str:
    if release["state"] in {"not_attempted", "release_refused"}:
        return "held_no_verdict"
    return "released_unconfirmed"


def prior_ambiguous_release(
    config: dict[str, Any], current_artifact: Path
) -> dict[str, str] | None:
    candidate = str(config["candidate"]["worker_id"])
    root = rollout_root() / "runs"
    for result_path in sorted(root.rglob("result.json")):
        if result_path.parent == current_artifact:
            continue
        try:
            result = json.loads(result_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        release = result.get("release", {})
        if str(release.get("worker_id")) != candidate:
            continue
        if release.get("state") not in {
            "release_state_unknown",
            "released_observation_incomplete",
        }:
            continue
        return {
            "run_id": str(result.get("run_id", "unknown")),
            "state": str(release["state"]),
        }
    return None


def git_revision() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def manifest(
    config: dict[str, Any],
    config_digest: str,
    config_path: str,
) -> dict[str, Any]:
    return {
        **config["metadata"],
        "validator_commit": git_revision(),
        "config_sha256": config_digest,
        "config_file": Path(config_path).name,
        "frontend_names": [item["name"] for item in config["frontends"]],
        "candidate_worker_id": str(config["candidate"]["worker_id"]),
        "invocation": f"./run-poc.sh {Path(config_path).name}",
    }


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w") as stream:
        stream.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def create_artifact_bundle(
    config: dict[str, Any],
    run_manifest: dict[str, Any],
    run_id: str,
) -> Path:
    global EVENT_LOG_PATH

    started = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    routing_mode = re.sub(
        r"[^a-zA-Z0-9_.-]+", "-", config["metadata"]["routing_mode"]
    )
    path = Path(config["artifacts_dir"]) / f"{started}-{routing_mode}-{run_id}"
    path.mkdir(parents=True, exist_ok=False)
    external = path / "external"
    external.mkdir()
    (external / "README.txt").write_text(
        "Place sanitized frontend, incumbent, and candidate logs for this run here.\n"
        "Do not add credentials, private addresses, or raw configuration files.\n"
    )
    write_json_atomic(path / "manifest.json", run_manifest)
    EVENT_LOG_PATH = path / "validator.jsonl"
    EVENT_LOG_PATH.touch()
    return path


def write_results(
    artifact_path: Path,
    run_manifest: dict[str, Any],
    run_id: str,
    outcome: str,
    **fields: Any,
) -> None:
    write_json_atomic(
        artifact_path / "result.json",
        {
            "schema_version": 2,
            "run_id": run_id,
            "outcome": outcome,
            "manifest": run_manifest,
            "events": EVENTS,
            **fields,
        },
    )


def main() -> int:
    global EVENT_LOG_PATH, PINNED_SERVED

    EVENTS.clear()
    EVENT_LOG_PATH = None
    PINNED_SERVED = 0
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()
    run_id = str(uuid.uuid4())

    try:
        config, config_digest = load_config(args.config)
    except (OSError, yaml.YAMLError, ValidationFailure) as error:
        emit("error", "configuration_failed", run_id=run_id, reason=str(error))
        return 2

    run_manifest = manifest(config, config_digest, args.config)
    try:
        artifact_path = create_artifact_bundle(config, run_manifest, run_id)
    except OSError as error:
        emit("error", "artifact_setup_failed", run_id=run_id, reason=str(error))
        return 2
    emit(
        "info",
        "artifact_bundle_created",
        run_id=run_id,
        artifact_directory=str(artifact_path),
    )
    timeout = config["request"]["timeout_seconds"]
    counts = new_worker_counts(config)
    background_counts: dict[str, dict[str, int]] = {}
    isolation_evidence = {
        "method": "sampled_client_probes",
        "authoritative": False,
    }
    release = new_release_evidence(config)

    def checkpoint_release() -> None:
        write_results(
            artifact_path,
            run_manifest,
            run_id,
            failure_outcome(release),
            isolation_evidence=isolation_evidence,
            worker_counts=plain_worker_counts(counts),
            background_worker_counts=background_counts,
            release=release,
        )

    try:
        prior = prior_ambiguous_release(config, artifact_path)
        if prior is not None:
            release.update(
                state=prior["state"],
                prior_run_id=prior["run_id"],
                rerun_blocked=True,
            )
            raise ExperimentFailure(
                "candidate has an ambiguous prior release; use a fresh worker "
                "or reconcile that run before retrying"
            )
        with httpx.Client(timeout=timeout) as client:
            run_isolation(client, config, counts)

            traffic = BackgroundTraffic(config)
            traffic.start()
            try:
                failures = run_checks(client, config, counts)
            finally:
                traffic.stop()
                background_counts = plain_worker_counts(traffic.counts)
            isolation_evidence = count_isolation(client, config)

            if failures:
                emit(
                    "error",
                    "validation_rejected",
                    worker_id=str(config["candidate"]["worker_id"]),
                    failures=failures,
                    isolation_evidence=isolation_evidence,
                    worker_counts=plain_worker_counts(counts),
                )
                write_results(
                    artifact_path,
                    run_manifest,
                    run_id,
                    "held_rejected",
                    failures=failures,
                    isolation_evidence=isolation_evidence,
                    worker_counts=plain_worker_counts(counts),
                    background_worker_counts=background_counts,
                    release=release,
                )
                return 1

            release_started = release_candidate(
                client,
                config,
                release,
                checkpoint_release,
            )
            post_release_counts = wait_for_release(
                client,
                config,
                release_started,
                release,
            )

        emit(
            "info",
            "validation_accepted",
            worker_id=str(config["candidate"]["worker_id"]),
            worker_counts=plain_worker_counts(counts),
        )
        write_results(
            artifact_path,
            run_manifest,
            run_id,
            "released_confirmed",
            isolation_evidence=isolation_evidence,
            worker_counts=plain_worker_counts(counts),
            background_worker_counts=background_counts,
            post_release_worker_counts=post_release_counts,
            release=release,
        )
        return 0

    except (httpx.HTTPError, ValidationFailure, ExperimentFailure) as error:
        if isinstance(error, IsolationFailure):
            isolation_evidence = error.evidence
        emit(
            "error",
            "validation_failed",
            worker_id=str(config["candidate"]["worker_id"]),
            reason=str(error),
            release_state=release["state"],
            worker_counts=plain_worker_counts(counts),
        )
        outcome = failure_outcome(release)
        write_results(
            artifact_path,
            run_manifest,
            run_id,
            outcome,
            reason=str(error),
            isolation_evidence=isolation_evidence,
            worker_counts=plain_worker_counts(counts),
            background_worker_counts=background_counts,
            release=release,
        )
        return 3
    except Exception as error:
        emit(
            "error",
            "internal_error",
            worker_id=str(config["candidate"]["worker_id"]),
            error_type=type(error).__name__,
            reason=str(error),
            release_state=release["state"],
        )
        outcome = failure_outcome(release)
        write_results(
            artifact_path,
            run_manifest,
            run_id,
            outcome,
            reason=str(error),
            error_type=type(error).__name__,
            isolation_evidence=isolation_evidence,
            worker_counts=plain_worker_counts(counts),
            background_worker_counts=background_counts,
            release=release,
        )
        return 3


if __name__ == "__main__":
    sys.exit(main())
