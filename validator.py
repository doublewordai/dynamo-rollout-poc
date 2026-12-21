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
from typing import Any

import httpx
import yaml


class ValidationFailure(Exception):
    pass


# 0: accepted and released. 1: candidate rejected and held.
# 2: configuration error. 3: the experiment itself failed (no verdict).
EXIT_ACCEPTED = 0
EXIT_REJECTED = 1
EXIT_FAILED = 3


EVENTS: list[dict[str, Any]] = []
EVENT_LOG_PATH: Path | None = None
EVENT_LOCK = threading.Lock()
WorkerCounts = dict[str, Counter[str]]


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

    artifacts_dir = Path(require_string(config.get("artifacts_dir"), "artifacts_dir"))
    if (
        artifacts_dir.is_absolute()
        or artifacts_dir == Path(".")
        or ".." in artifacts_dir.parts
    ):
        raise ValidationFailure(
            "artifacts_dir must be a relative directory without '..'"
        )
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
    require_mapping(spec.get("body"), f"{name}.body")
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
) -> dict[str, Any]:
    """Read an SSE stream and assemble the deltas.

    A string the model emits as several tokens arrives in several chunks, so
    assertions must run on the assembled content, never on the raw lines.
    """
    lines: list[str] = []
    serving_worker: str | None = None
    content: list[str] = []
    reasoning: list[str] = []
    finish_reason: str | None = None
    done = False
    for line in response.iter_lines():
        if not line:
            continue
        lines.append(line)
        if not line.startswith("data:"):
            continue
        data = line.removeprefix("data:").strip()
        if data == "[DONE]":
            done = True
            continue
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            continue
        serving_worker = response_worker(config, response, payload) or serving_worker
        for choice in payload.get("choices") or []:
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                content.append(delta["content"])
            if isinstance(delta.get("reasoning_content"), str):
                reasoning.append(delta["reasoning_content"])
            finish_reason = choice.get("finish_reason") or finish_reason
    return {
        "text": "\n".join(lines),
        "worker": serving_worker,
        "content": "".join(content),
        "reasoning": "".join(reasoning),
        "finish_reason": finish_reason,
        "done": done,
    }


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
            parsed = parse_stream(config, response)
            return {"status": response.status_code, "json": None, "stream": True, **parsed}

    response = client.post(url, json=body)
    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError):
        payload = None
    content = None
    try:
        content = get_path(payload, "choices.0.message.content")
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    return {
        "status": response.status_code,
        "text": response.text,
        "json": payload,
        "content": content if isinstance(content, str) else None,
        "stream": False,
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

    if result.get("stream") and result["status"] == 200:
        if not result.get("done") or not result.get("finish_reason"):
            raise ValidationFailure(
                f"{check_name}: stream ended without [DONE] and a finish_reason"
            )

    for rule in expect.get("assertions", []):
        if "content_contains" in rule:
            expected = str(rule["content_contains"]).lower()
            content = result.get("content") or ""
            if expected not in content.lower():
                raise ValidationFailure(
                    f"{check_name}: content does not contain {expected!r}: "
                    f"{content[:300]!r}"
                )
            continue

        if "content_not_contains" in rule:
            forbidden = str(rule["content_not_contains"])
            content = result.get("content") or ""
            if forbidden in content:
                raise ValidationFailure(
                    f"{check_name}: content contains {forbidden!r}: {content[:300]!r}"
                )
            continue

        if "body_contains" in rule:
            expected = str(rule["body_contains"])
            if expected not in result["text"]:
                raise ValidationFailure(
                    f"{check_name}: response body does not contain {expected!r}"
                )
            continue

        path = require_string(rule.get("json_path"), f"{check_name}.json_path")
        try:
            actual = get_path(result["json"], path)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ValidationFailure(
                f"{check_name}: response is missing {path}"
            ) from error

        if isinstance(actual, str) and rule.get("strip", True):
            actual = actual.strip()
        if "equals" in rule and actual != rule["equals"]:
            raise ValidationFailure(
                f"{check_name}: {path} expected {rule['equals']!r}, "
                f"received {actual!r}"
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


def send_followup(
    client: httpx.Client,
    config: dict[str, Any],
    frontend: dict[str, str],
    check: dict[str, Any],
    first: dict[str, Any],
    *,
    pinned: bool = True,
) -> dict[str, Any]:
    """Answer the first response's tool call and send the next turn.

    The second turn goes through the tool-call parser's view of the history,
    so a parser that cannot round-trip its own calls fails here.
    """
    followup = check["followup"]
    message = get_path(first["json"], "choices.0.message")
    calls = message.get("tool_calls") or []
    if not calls:
        raise ValidationFailure(f"{check['name']}: no tool call to answer")
    body = copy.deepcopy(check["body"])
    body.pop("tool_choice", None)
    body["messages"] = list(body["messages"]) + [
        {"role": "assistant", "content": None, "tool_calls": calls},
        {
            "role": "tool",
            "tool_call_id": calls[0].get("id", "call-0"),
            "content": json.dumps(followup["tool_result"]),
        },
    ]
    result = send_request(
        client,
        config,
        frontend,
        {"endpoint": check["endpoint"], "body": body},
        pinned=pinned,
    )
    assert_expected(
        f"{check['name']}/followup",
        {"status": 200, "assertions": followup.get("assertions", [])},
        result,
    )
    return result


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
        "isolation_passed",
        requests_per_frontend=attempts,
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
                assert_expected(check["name"], check["expect"], result)
                results = [result]
                if check.get("followup"):
                    results.append(
                        send_followup(client, config, frontend, check, result)
                    )
                if check.get("require_candidate", True):
                    for item in results:
                        if item["worker"] is None:
                            raise ValidationFailure(
                                f"{check['name']}: response does not identify the serving worker"
                            )
                        if item["worker"] != candidate:
                            raise ValidationFailure(
                                f"{check['name']}: expected candidate {candidate}, "
                                f"received worker {item['worker']}"
                            )
                emit(
                    "info",
                    "check_passed",
                    check=check["name"],
                    frontend=frontend["name"],
                    worker=result["worker"],
                    status=result["status"],
                )
            except (httpx.HTTPError, ValidationFailure) as error:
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


def release_candidate(
    client: httpx.Client,
    config: dict[str, Any],
) -> float:
    url = config["candidate"]["admin_url"].rstrip("/") + "/engine/ready"
    candidate = worker_id(config["candidate"]["worker_id"])
    started = time.monotonic()
    response = client.post(url, json={"worker_id": candidate})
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
    emit(
        "info",
        "candidate_released",
        worker_id=str(candidate),
        request_elapsed_ms=round((time.monotonic() - started) * 1000, 2),
    )
    return started


def wait_for_release(
    client: httpx.Client,
    config: dict[str, Any],
    release_started: float,
) -> dict[str, dict[str, int]]:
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
                emit(
                    "info",
                    "release_observed",
                    frontend=name,
                    worker_id=candidate,
                    attempts=attempts[name],
                    elapsed_ms=round(
                        (time.monotonic() - release_started) * 1000,
                        2,
                    ),
                )
                del pending[name]
        if pending:
            time.sleep(interval)

    if pending:
        raise ValidationFailure(
            f"candidate {candidate} did not receive unpinned traffic through "
            f"{', '.join(sorted(pending))} within {timeout}s"
        )
    return plain_worker_counts(counts)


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
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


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
            "schema_version": 1,
            "run_id": run_id,
            "outcome": outcome,
            "manifest": run_manifest,
            "events": EVENTS,
            **fields,
        },
    )


def main() -> int:
    global EVENT_LOG_PATH

    EVENTS.clear()
    EVENT_LOG_PATH = None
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

    try:
        with httpx.Client(timeout=timeout) as client:
            run_isolation(client, config, counts)

            traffic = BackgroundTraffic(config)
            traffic.start()
            try:
                failures = run_checks(client, config, counts)
            finally:
                traffic.stop()
                background_counts = plain_worker_counts(traffic.counts)

            if failures:
                emit(
                    "error",
                    "validation_rejected",
                    worker_id=str(config["candidate"]["worker_id"]),
                    failures=failures,
                    worker_counts=plain_worker_counts(counts),
                )
                write_results(
                    artifact_path,
                    run_manifest,
                    run_id,
                    "rejected",
                    failures=failures,
                    worker_counts=plain_worker_counts(counts),
                    background_worker_counts=background_counts,
                )
                return 1

            release_started = release_candidate(client, config)
            post_release_counts = wait_for_release(
                client,
                config,
                release_started,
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
            "accepted",
            worker_counts=plain_worker_counts(counts),
            background_worker_counts=background_counts,
            post_release_worker_counts=post_release_counts,
        )
        return 0

    except (httpx.HTTPError, ValidationFailure) as error:
        emit(
            "error",
            "validation_failed",
            worker_id=str(config["candidate"]["worker_id"]),
            reason=str(error),
            worker_counts=plain_worker_counts(counts),
        )
        write_results(
            artifact_path,
            run_manifest,
            run_id,
            "failed",
            reason=str(error),
            worker_counts=plain_worker_counts(counts),
            background_worker_counts=background_counts,
        )
        return EXIT_FAILED
    except Exception as error:
        emit(
            "error",
            "internal_error",
            worker_id=str(config["candidate"]["worker_id"]),
            error_type=type(error).__name__,
            reason=str(error),
        )
        write_results(
            artifact_path,
            run_manifest,
            run_id,
            "failed",
            reason=str(error),
            error_type=type(error).__name__,
            worker_counts=plain_worker_counts(counts),
            background_worker_counts=background_counts,
        )
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
