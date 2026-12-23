import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

import validator


def base_config():
    return {
        "metadata": {
            "dynamo_commit": "a" * 40,
            "dynamo_image": "registry.example/dynamo@sha256:" + "b" * 64,
            "model": "test-model",
            "engine": "test-engine",
            "hardware": "test-hardware",
            "routing_mode": "kv",
        },
        "frontends": [
            {"name": "frontend-0", "url": "http://frontend-0"},
            {"name": "frontend-1", "url": "http://frontend-1"},
        ],
        "candidate": {"worker_id": "42", "admin_url": "http://candidate"},
        "request": {"timeout_seconds": 10, "pin_field": "backend_instance_id"},
        "worker_identity": {
            "header": None,
            "json_path": "nvext.worker_id.decode_worker_id",
        },
        "isolation": {
            "requests_per_frontend": 2,
            "require_server_counter": True,
        },
        "background_traffic": {"interval_seconds": 0.1},
        "release": {"timeout_seconds": 10, "poll_interval_seconds": 0.01},
        "artifacts_dir": ".rollout/artifacts",
        "traffic_probe": {
            "endpoint": "/v1/chat/completions",
            "body": {"model": "test-model", "messages": [], "max_tokens": 16},
        },
        "checks": [
            {
                "name": name,
                "endpoint": "/v1/chat/completions",
                "body": {
                    "model": "test-model",
                    "messages": [],
                    "max_tokens": 16,
                },
                "expect": {"status": 200},
            }
            for name in (
                "text",
                "streaming",
                "structured-output",
                "tool-call",
                "reasoning",
                "invalid-request",
            )
        ],
    }


class ConfigTests(unittest.TestCase):
    def test_valid_config(self):
        validator.validate_config(base_config())

    def test_requires_exactly_two_frontends(self):
        config = base_config()
        config["frontends"].pop()
        with self.assertRaisesRegex(validator.ValidationFailure, "exactly two"):
            validator.validate_config(config)

    def test_rejects_unknown_routing_mode(self):
        config = base_config()
        config["metadata"]["routing_mode"] = "random"
        with self.assertRaisesRegex(validator.ValidationFailure, "routing_mode"):
            validator.validate_config(config)

    def test_requires_full_dynamo_commit(self):
        config = base_config()
        config["metadata"]["dynamo_commit"] = "main"
        with self.assertRaisesRegex(validator.ValidationFailure, "40-character"):
            validator.validate_config(config)

    def test_requires_immutable_image_digest(self):
        config = base_config()
        config["metadata"]["dynamo_image"] = "registry.example/dynamo:latest"
        with self.assertRaisesRegex(validator.ValidationFailure, "immutable"):
            validator.validate_config(config)

    def test_requires_output_cap_for_generation_requests(self):
        config = base_config()
        del config["checks"][0]["body"]["max_tokens"]
        with self.assertRaisesRegex(validator.ValidationFailure, "max_tokens"):
            validator.validate_config(config)

    def test_load_config_reports_unresolved_variables(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("metadata: ${MISSING_ROLLOUT_TEST_VALUE}\n")
            with mock.patch.dict("os.environ", {}, clear=True):
                with self.assertRaisesRegex(
                    validator.ValidationFailure,
                    "Unresolved configuration variables",
                ):
                    validator.load_config(str(path))

    def test_rejects_artifact_directory_outside_rollout_root(self):
        config = base_config()
        config["artifacts_dir"] = "../outside"
        with self.assertRaisesRegex(validator.ValidationFailure, "artifacts_dir"):
            validator.validate_config(config)

    def test_requires_explicit_server_counter_policy(self):
        config = base_config()
        del config["isolation"]["require_server_counter"]
        with self.assertRaisesRegex(
            validator.ValidationFailure, "require_server_counter"
        ):
            validator.validate_config(config)


class SourceBuildImageTests(unittest.TestCase):
    def test_source_build_must_name_the_recorded_commit(self):
        config = base_config()
        config["metadata"]["dynamo_image"] = "source-build:" + "a" * 40
        validator.validate_config(config)
        config["metadata"]["dynamo_image"] = "source-build:" + "c" * 40
        with self.assertRaisesRegex(validator.ValidationFailure, "must match"):
            validator.validate_config(config)


class RequestTests(unittest.TestCase):
    def test_prepare_nvext_requests_attribution_and_pins_candidate(self):
        body = {"nvext": {"extra_fields": ["timing"]}}
        validator.prepare_nvext(base_config(), body, pinned=True)
        self.assertEqual(body["nvext"]["backend_instance_id"], 42)
        self.assertEqual(body["nvext"]["extra_fields"], ["timing", "worker_id"])

    def test_send_request_reads_actual_dynamo_worker_response(self):
        seen = {}

        def handler(request):
            seen.update(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "ok"}}],
                    "nvext": {"worker_id": {"decode_worker_id": 42}},
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result = validator.send_request(
                client,
                base_config(),
                {"name": "frontend-0", "url": "http://frontend-0"},
                base_config()["traffic_probe"],
                pinned=False,
            )

        self.assertEqual(result["worker"], "42")
        self.assertIn("worker_id", seen["nvext"]["extra_fields"])

    def test_stream_content_is_reassembled_across_sse_chunks(self):
        body = "\n".join(
            (
                'data: {"choices":[{"delta":{"content":"STREAM"},"finish_reason":null}],"nvext":{"worker_id":{"decode_worker_id":42}}}',
                "",
                'data: {"choices":[{"delta":{"content":"_OK"},"finish_reason":null}]}',
                "",
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
                "",
                "data: [DONE]",
                "",
            )
        )
        response = httpx.Response(
            200,
            text=body,
            request=httpx.Request("POST", "http://frontend-0/v1/chat/completions"),
        )

        content, worker, saw_done, saw_finish_reason, raw = validator.parse_stream(
            base_config(), response
        )

        self.assertEqual(content, "STREAM_OK")
        self.assertEqual(worker, "42")
        self.assertTrue(saw_done)
        self.assertTrue(saw_finish_reason)
        self.assertIn("data: [DONE]", raw)

    def test_malformed_sse_data_is_an_experiment_failure(self):
        response = httpx.Response(
            200,
            text="data: {not-json}\n\n",
            request=httpx.Request("POST", "http://frontend-0/v1/chat/completions"),
        )

        with self.assertRaisesRegex(validator.ExperimentFailure, "malformed JSON"):
            validator.parse_stream(base_config(), response)


class BackgroundTrafficTests(unittest.TestCase):
    def test_candidate_leak_fails_background_traffic(self):
        traffic = validator.BackgroundTraffic(base_config())
        with mock.patch.object(
            validator,
            "probe_unpinned",
            side_effect=validator.ValidationFailure(
                "held candidate 42 received unpinned traffic"
            ),
        ):
            traffic._run()

        self.assertEqual(len(traffic.failures), 1)
        self.assertIn("held candidate 42", traffic.failures[0])


class CheckFailureTests(unittest.TestCase):
    def setUp(self):
        validator.EVENTS.clear()

    def test_http_error_is_an_experiment_failure_not_a_rejection(self):
        config = base_config()
        config["checks"] = [config["checks"][3]]
        counts = validator.new_worker_counts(config)
        request = httpx.Request("POST", "http://frontend-0/v1/chat/completions")

        with (
            mock.patch.object(validator, "probe_unpinned", return_value="1"),
            mock.patch.object(
                validator,
                "send_request",
                side_effect=httpx.ConnectError("candidate unavailable", request=request),
            ),
        ):
            with self.assertRaisesRegex(
                validator.ExperimentFailure,
                "frontend-0/tool-call: request failed: candidate unavailable",
            ):
                validator.run_checks(mock.Mock(), config, counts)

        self.assertFalse(
            any(event["event"] == "check_failed" for event in validator.EVENTS)
        )

    def test_incomplete_stream_is_an_experiment_failure(self):
        config = base_config()
        config["checks"] = [config["checks"][1]]
        config["checks"][0]["stream"] = True
        counts = validator.new_worker_counts(config)
        result = {
            "status": 200,
            "text": "STREAM_OK",
            "json": None,
            "worker": "42",
            "stream_done": False,
            "stream_finish_reason": True,
        }

        with (
            mock.patch.object(validator, "probe_unpinned", return_value="1"),
            mock.patch.object(validator, "send_request", return_value=result),
        ):
            with self.assertRaisesRegex(
                validator.ExperimentFailure, "stream ended without"
            ):
                validator.run_checks(mock.Mock(), config, counts)

    def test_failed_check_never_releases_candidate(self):
        config = base_config()
        traffic = mock.Mock()
        traffic.counts = validator.new_worker_counts(config)

        with tempfile.TemporaryDirectory() as directory:
            artifact_path = Path(directory)
            with (
                mock.patch("sys.argv", ["validator.py"]),
                mock.patch.object(
                    validator,
                    "load_config",
                    return_value=(config, "a" * 64),
                ),
                mock.patch.object(
                    validator,
                    "manifest",
                    return_value={"model": "test-model"},
                ),
                mock.patch.object(
                    validator,
                    "create_artifact_bundle",
                    return_value=artifact_path,
                ),
                mock.patch.object(validator.httpx, "Client"),
                mock.patch.object(validator, "run_isolation"),
                mock.patch.object(
                    validator,
                    "BackgroundTraffic",
                    return_value=traffic,
                ),
                mock.patch.object(
                    validator,
                    "run_checks",
                    return_value=["frontend-0/text: broken engine output"],
                ),
                mock.patch.object(
                    validator,
                    "count_isolation",
                    return_value={
                        "method": "candidate_request_counter",
                        "authoritative": True,
                        "unpinned_requests": 0,
                    },
                ),
                mock.patch.object(validator, "release_candidate") as release,
                mock.patch.object(validator, "wait_for_release") as wait,
            ):
                outcome = validator.main()

            self.assertEqual(outcome, 1)
            release.assert_not_called()
            wait.assert_not_called()
            result = json.loads((artifact_path / "result.json").read_text())
            self.assertEqual(result["outcome"], "held_rejected")
            self.assertEqual(result["release"]["state"], "not_attempted")
            self.assertFalse(result["release"]["attempted"])
            self.assertEqual(
                result["failures"],
                ["frontend-0/text: broken engine output"],
            )

    def test_experiment_failure_uses_no_verdict_outcome_and_exit_three(self):
        config = base_config()
        traffic = mock.Mock()
        traffic.counts = validator.new_worker_counts(config)

        with tempfile.TemporaryDirectory() as directory:
            artifact_path = Path(directory)
            with (
                mock.patch("sys.argv", ["validator.py"]),
                mock.patch.object(
                    validator,
                    "load_config",
                    return_value=(config, "a" * 64),
                ),
                mock.patch.object(
                    validator,
                    "manifest",
                    return_value={"model": "test-model"},
                ),
                mock.patch.object(
                    validator,
                    "create_artifact_bundle",
                    return_value=artifact_path,
                ),
                mock.patch.object(validator.httpx, "Client"),
                mock.patch.object(validator, "run_isolation"),
                mock.patch.object(
                    validator,
                    "BackgroundTraffic",
                    return_value=traffic,
                ),
                mock.patch.object(
                    validator,
                    "run_checks",
                    side_effect=validator.ExperimentFailure("missing worker ID"),
                ),
                mock.patch.object(validator, "release_candidate") as release,
            ):
                outcome = validator.main()

            self.assertEqual(outcome, 3)
            release.assert_not_called()
            result = json.loads((artifact_path / "result.json").read_text())
            self.assertEqual(result["outcome"], "held_no_verdict")
            self.assertEqual(result["release"]["state"], "not_attempted")
            self.assertIn("missing worker ID", result["reason"])


class AssertionTests(unittest.TestCase):
    def test_text_equals_trimmed_accepts_formatting_whitespace(self):
        result = {
            "status": 200,
            "text": "",
            "json": {"choices": [{"message": {"content": "\n\nROLLOUT_OK "}}]},
        }
        expect = {
            "status": 200,
            "assertions": [
                {
                    "json_path": "choices.0.message.content",
                    "equals_trimmed": "ROLLOUT_OK",
                }
            ],
        }

        validator.assert_expected("text", expect, result)

    def test_body_not_contains_rejects_leaked_tool_markup(self):
        result = {
            "status": 200,
            "text": '{"content":"<tool_call>"}',
            "json": {},
        }
        expect = {
            "status": 200,
            "assertions": [{"body_not_contains": "<tool_call>"}],
        }
        with self.assertRaisesRegex(validator.ValidationFailure, "contains"):
            validator.assert_expected("tool-call", expect, result)

    def test_structured_output_requires_exact_parsed_value(self):
        result = {
            "status": 200,
            "text": "",
            "json": {"choices": [{"message": {"content": '{"status":"wrong"}'}}]},
        }
        expect = {
            "status": 200,
            "assertions": [
                {
                    "json_path": "choices.0.message.content",
                    "valid_json": True,
                    "parsed_equals": {"status": "ready"},
                }
            ],
        }
        with self.assertRaisesRegex(validator.ValidationFailure, "parsed"):
            validator.assert_expected("structured-output", expect, result)

    def test_reasoning_rejects_null(self):
        result = {
            "status": 200,
            "text": "",
            "json": {"choices": [{"message": {"reasoning_content": None}}]},
        }
        expect = {
            "status": 200,
            "assertions": [
                {
                    "json_path": "choices.0.message.reasoning_content",
                    "non_empty": True,
                }
            ],
        }
        with self.assertRaisesRegex(validator.ValidationFailure, "non-empty"):
            validator.assert_expected("reasoning", expect, result)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        validator.EVENTS.clear()

    def test_release_response_must_name_candidate(self):
        release = validator.new_release_evidence(base_config())
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"worker_id": 99, "ready": True},
            )
        )
        with httpx.Client(transport=transport) as client:
            with self.assertRaisesRegex(validator.ValidationFailure, "another worker"):
                validator.release_candidate(client, base_config(), release)

        self.assertTrue(release["attempted"])
        self.assertEqual(release["state"], "release_state_unknown")
        self.assertEqual(release["response_status"], 200)

    def test_valid_release_is_incomplete_until_frontends_observe_it(self):
        release = validator.new_release_evidence(base_config())
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"worker_id": 42, "ready": True},
            )
        )
        with httpx.Client(transport=transport) as client:
            validator.release_candidate(client, base_config(), release)

        self.assertEqual(release["state"], "released_observation_incomplete")
        self.assertEqual(release["acknowledged_worker_id"], "42")
        self.assertTrue(release["ready"])

    def test_known_wrong_worker_409_is_a_definite_refusal(self):
        release = validator.new_release_evidence(base_config())
        checkpoints = []
        transport = httpx.MockTransport(
            lambda request: httpx.Response(409, json={"worker_id": 99})
        )

        with httpx.Client(transport=transport) as client:
            with self.assertRaisesRegex(validator.ValidationFailure, "release refused"):
                validator.release_candidate(
                    client,
                    base_config(),
                    release,
                    lambda: checkpoints.append(dict(release)),
                )

        self.assertEqual(release["state"], "release_refused")
        self.assertEqual(release["refused_worker_id"], "99")
        self.assertEqual(validator.failure_outcome(release), "held_no_verdict")
        self.assertEqual(
            [checkpoint["state"] for checkpoint in checkpoints],
            ["release_state_unknown", "release_refused"],
        )

    def test_undocumented_409_remains_ambiguous(self):
        release = validator.new_release_evidence(base_config())
        transport = httpx.MockTransport(
            lambda request: httpx.Response(409, json={"detail": "conflict"})
        )

        with httpx.Client(transport=transport) as client:
            with self.assertRaisesRegex(validator.ValidationFailure, "returned 409"):
                validator.release_candidate(client, base_config(), release)

        self.assertEqual(release["state"], "release_state_unknown")
        self.assertEqual(validator.failure_outcome(release), "released_unconfirmed")

    def test_other_4xx_remains_ambiguous_even_if_it_names_another_worker(self):
        release = validator.new_release_evidence(base_config())
        transport = httpx.MockTransport(
            lambda request: httpx.Response(400, json={"worker_id": 99})
        )

        with httpx.Client(transport=transport) as client:
            with self.assertRaisesRegex(validator.ValidationFailure, "returned 400"):
                validator.release_candidate(client, base_config(), release)

        self.assertEqual(release["state"], "release_state_unknown")
        self.assertEqual(validator.failure_outcome(release), "released_unconfirmed")

    def test_connection_loss_before_worker_is_released_unconfirmed(self):
        release = validator.new_release_evidence(base_config())
        checkpoints = []
        client = mock.Mock()
        request = httpx.Request("POST", "http://candidate/engine/ready")
        client.post.side_effect = httpx.ConnectError(
            "connection lost before delivery", request=request
        )

        with self.assertRaises(httpx.ConnectError):
            validator.release_candidate(
                client,
                base_config(),
                release,
                lambda: checkpoints.append(dict(release)),
            )

        self.assertEqual(release["state"], "release_state_unknown")
        self.assertEqual(validator.failure_outcome(release), "released_unconfirmed")
        self.assertEqual(checkpoints[-1]["state"], "release_state_unknown")

    def test_response_loss_after_worker_applies_release_is_unconfirmed(self):
        release = validator.new_release_evidence(base_config())
        worker = {"released": False}

        def handler(request):
            worker["released"] = True
            raise httpx.ReadError("response lost", request=request)

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(httpx.ReadError):
                validator.release_candidate(client, base_config(), release)

        self.assertTrue(worker["released"])
        self.assertEqual(release["state"], "release_state_unknown")
        self.assertEqual(validator.failure_outcome(release), "released_unconfirmed")

    def test_crash_checkpoint_precedes_release_request(self):
        release = validator.new_release_evidence(base_config())
        client = mock.Mock()

        def crash():
            raise RuntimeError("simulated crash before request")

        with self.assertRaisesRegex(RuntimeError, "before request"):
            validator.release_candidate(
                client, base_config(), release, checkpoint=crash
            )

        client.post.assert_not_called()
        self.assertEqual(release["state"], "release_state_unknown")

    def test_crash_after_release_keeps_acknowledged_checkpoint_state(self):
        release = validator.new_release_evidence(base_config())
        worker = {"released": False}
        checkpoint_states = []

        def handler(request):
            worker["released"] = True
            return httpx.Response(200, json={"worker_id": 42, "ready": True})

        def checkpoint():
            checkpoint_states.append(release["state"])
            if len(checkpoint_states) == 2:
                raise RuntimeError("simulated crash after release")

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(RuntimeError, "after release"):
                validator.release_candidate(
                    client, base_config(), release, checkpoint=checkpoint
                )

        self.assertTrue(worker["released"])
        self.assertEqual(
            checkpoint_states,
            ["release_state_unknown", "released_observation_incomplete"],
        )
        self.assertEqual(release["state"], "released_observation_incomplete")

    def test_both_frontends_use_same_release_clock(self):
        release = validator.new_release_evidence(base_config())
        release.update(attempted=True, state="released_observation_incomplete")
        responses = [
            {"status": 200, "worker": "1"},
            {"status": 200, "worker": "42"},
            {"status": 200, "worker": "42"},
        ]
        with (
            mock.patch.object(validator, "send_request", side_effect=responses),
            mock.patch.object(
                validator.time,
                "monotonic",
                side_effect=[100.1, 100.2, 100.3, 100.4],
            ),
            mock.patch.object(validator.time, "sleep"),
        ):
            counts = validator.wait_for_release(
                mock.Mock(),
                base_config(),
                release_started=100.0,
                release=release,
            )

        observations = [
            event for event in validator.EVENTS if event["event"] == "release_observed"
        ]
        self.assertEqual(
            {event["frontend"] for event in observations},
            {"frontend-0", "frontend-1"},
        )
        self.assertEqual(
            counts,
            {"frontend-0": {"1": 1, "42": 1}, "frontend-1": {"42": 1}},
        )
        self.assertEqual(
            sorted(event["elapsed_ms"] for event in observations),
            [200.0, 400.0],
        )
        self.assertEqual(release["state"], "released_observed")
        self.assertTrue(release["frontends"]["frontend-0"]["observed"])
        self.assertTrue(release["frontends"]["frontend-1"]["observed"])

    def test_timeout_preserves_released_but_incomplete_state(self):
        config = base_config()
        config["release"]["timeout_seconds"] = 0.05
        release = validator.new_release_evidence(config)
        release.update(attempted=True, state="released_observation_incomplete")
        with (
            mock.patch.object(
                validator,
                "send_request",
                return_value={"status": 200, "worker": "1"},
            ),
            mock.patch.object(
                validator.time,
                "monotonic",
                side_effect=[100.0, 100.1],
            ),
            mock.patch.object(validator.time, "sleep"),
        ):
            with self.assertRaisesRegex(
                validator.ValidationFailure,
                "did not receive unpinned traffic",
            ):
                validator.wait_for_release(
                    mock.Mock(), config, release_started=100.0, release=release
                )

        self.assertEqual(release["state"], "released_observation_incomplete")
        self.assertEqual(
            release["pending_frontends"], ["frontend-0", "frontend-1"]
        )

    def run_failed_release(self, release_side_effect, wait_side_effect=None):
        config = base_config()
        traffic = mock.Mock()
        traffic.counts = validator.new_worker_counts(config)
        with tempfile.TemporaryDirectory() as directory:
            artifact_path = Path(directory)
            with (
                mock.patch("sys.argv", ["validator.py"]),
                mock.patch.object(
                    validator, "load_config", return_value=(config, "a" * 64)
                ),
                mock.patch.object(
                    validator, "manifest", return_value={"model": "test-model"}
                ),
                mock.patch.object(
                    validator,
                    "create_artifact_bundle",
                    return_value=artifact_path,
                ),
                mock.patch.object(validator.httpx, "Client"),
                mock.patch.object(validator, "run_isolation"),
                mock.patch.object(
                    validator, "BackgroundTraffic", return_value=traffic
                ),
                mock.patch.object(validator, "run_checks", return_value=[]),
                mock.patch.object(
                    validator,
                    "count_isolation",
                    return_value={
                        "method": "sampled_client_probes",
                        "authoritative": False,
                    },
                ),
                mock.patch.object(
                    validator, "release_candidate", side_effect=release_side_effect
                ),
                mock.patch.object(
                    validator, "wait_for_release", side_effect=wait_side_effect
                ),
            ):
                exit_code = validator.main()
            result = json.loads((artifact_path / "result.json").read_text())
        return exit_code, result

    def test_ambiguous_release_is_recorded_as_unknown(self):
        def fail_release(client, config, release, checkpoint):
            release.update(attempted=True, state="release_state_unknown")
            request = httpx.Request("POST", "http://candidate/engine/ready")
            raise httpx.ReadTimeout("acknowledgement lost", request=request)

        exit_code, result = self.run_failed_release(fail_release)

        self.assertEqual(exit_code, 3)
        self.assertEqual(result["outcome"], "released_unconfirmed")
        self.assertTrue(result["release"]["attempted"])

    def test_acknowledged_release_observation_failure_is_not_held(self):
        def acknowledge(client, config, release, checkpoint):
            release.update(
                attempted=True,
                state="released_observation_incomplete",
                acknowledged_worker_id="42",
                ready=True,
            )
            return 100.0

        exit_code, result = self.run_failed_release(
            acknowledge,
            validator.ValidationFailure("frontend-1 did not observe candidate"),
        )

        self.assertEqual(exit_code, 3)
        self.assertEqual(result["outcome"], "released_unconfirmed")
        self.assertEqual(
            result["release"]["state"], "released_observation_incomplete"
        )

    def test_ambiguous_prior_run_blocks_rerun_for_same_worker(self):
        config = base_config()
        with tempfile.TemporaryDirectory() as directory:
            rollout = Path(directory) / ".rollout"
            runs = rollout / "runs"
            prior = runs / "prior-case" / "validator-artifacts" / "prior-run"
            current = runs / "current-case" / "validator-artifacts" / "current-run"
            prior.mkdir(parents=True)
            current.mkdir(parents=True)
            config["artifacts_dir"] = str(current.parent)
            (prior / "result.json").write_text(
                json.dumps(
                    {
                        "run_id": "prior-id",
                        "outcome": "released_unconfirmed",
                        "release": {
                            "worker_id": "42",
                            "state": "release_state_unknown",
                        },
                    }
                )
            )

            with mock.patch.dict("os.environ", {"ROLLOUT_ROOT": str(rollout)}):
                found = validator.prior_ambiguous_release(config, current)

        self.assertEqual(
            found, {"run_id": "prior-id", "state": "release_state_unknown"}
        )


METRICS = """# TYPE dynamo_component_requests_total counter
dynamo_component_requests_total{dynamo_endpoint="generate",worker_id="2a"} %d
dynamo_component_requests_total{dynamo_endpoint="clear_kv_blocks",worker_id="2a"} 7
"""


class IsolationCounterTests(unittest.TestCase):
    def setUp(self):
        validator.EVENTS.clear()
        validator.PINNED_SERVED = 0

    def client(self, status, body=""):
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(status, text=body)
            )
        )

    def test_counter_matching_pinned_requests_is_authoritative(self):
        validator.PINNED_SERVED = 5
        with self.client(200, METRICS % 5) as client:
            evidence = validator.count_isolation(client, base_config())
        self.assertTrue(evidence["authoritative"])
        self.assertEqual(evidence["scope"], "complete_through_snapshot")
        self.assertEqual(evidence["unpinned_requests"], 0)
        self.assertEqual(evidence["candidate_generate_requests"], 5)

    def test_extra_candidate_requests_are_an_experiment_failure(self):
        validator.PINNED_SERVED = 5
        with self.client(200, METRICS % 6) as client:
            with self.assertRaisesRegex(
                validator.IsolationFailure, "handled 6"
            ) as caught:
                validator.count_isolation(client, base_config())
        self.assertEqual(validator.EVENTS[-1]["unpinned_requests"], 1)
        self.assertEqual(caught.exception.evidence["unpinned_requests"], 1)

    def test_missing_metrics_falls_back_to_sampled_probes(self):
        config = base_config()
        config["isolation"]["require_server_counter"] = False
        with self.client(404) as client:
            evidence = validator.count_isolation(client, config)
        self.assertEqual(
            evidence,
            {"method": "sampled_client_probes", "authoritative": False},
        )

    def test_missing_required_counter_is_no_verdict(self):
        with self.client(404) as client:
            with self.assertRaisesRegex(
                validator.IsolationFailure, "counter is required"
            ) as caught:
                validator.count_isolation(client, base_config())
        self.assertFalse(caught.exception.evidence["authoritative"])

    def test_pinned_requests_served_by_candidate_are_counted(self):
        config = base_config()
        config["checks"] = config["checks"][:1]
        config["checks"][0]["require_candidate"] = False
        responses = [
            {"status": 200, "text": "", "json": {}, "worker": "1"},
            {"status": 200, "text": "", "json": {}, "worker": "42"},
        ]
        with (
            mock.patch.object(validator, "probe_unpinned", return_value="1"),
            mock.patch.object(validator, "send_request", side_effect=responses),
        ):
            validator.run_checks(mock.Mock(), config, validator.new_worker_counts(config))
        self.assertEqual(validator.PINNED_SERVED, 1)


class ManifestTests(unittest.TestCase):
    def test_manifest_records_only_config_basename(self):
        with mock.patch.object(validator, "git_revision", return_value="c" * 40):
            result = validator.manifest(
                base_config(),
                "d" * 64,
                "/private/machine-specific/path/config.yaml",
            )

        self.assertEqual(result["config_file"], "config.yaml")
        self.assertEqual(result["invocation"], "./run-poc.sh config.yaml")
        self.assertNotIn("machine-specific", json.dumps(result))


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        validator.EVENTS.clear()
        validator.EVENT_LOG_PATH = None

    def tearDown(self):
        validator.EVENT_LOG_PATH = None

    def test_bundle_contains_manifest_log_result_and_external_drop_zone(self):
        config = base_config()
        run_manifest = {"model": "test-model"}
        with tempfile.TemporaryDirectory() as directory:
            # This helper is tested directly after configuration validation is
            # covered separately, so use the temporary directory as its root.
            config["artifacts_dir"] = directory
            bundle = validator.create_artifact_bundle(
                config, run_manifest, "test-run-id"
            )
            validator.emit("error", "check_failed", reason="broken parser")
            validator.write_results(
                bundle,
                run_manifest,
                "test-run-id",
                "held_rejected",
                failures=["broken parser"],
            )

            self.assertEqual(
                json.loads((bundle / "manifest.json").read_text()), run_manifest
            )
            log = (bundle / "validator.jsonl").read_text().splitlines()
            self.assertEqual(json.loads(log[0])["event"], "check_failed")
            result = json.loads((bundle / "result.json").read_text())
            self.assertEqual(result["outcome"], "held_rejected")
            self.assertTrue((bundle / "external" / "README.txt").is_file())


if __name__ == "__main__":
    unittest.main()
