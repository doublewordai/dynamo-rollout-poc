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
        "isolation": {"requests_per_frontend": 2},
        "background_traffic": {"interval_seconds": 0.1},
        "release": {"timeout_seconds": 10, "poll_interval_seconds": 0.01},
        "artifacts_dir": "artifacts",
        "traffic_probe": {
            "endpoint": "/v1/chat/completions",
            "body": {"model": "test-model", "messages": []},
        },
        "checks": [
            {
                "name": name,
                "endpoint": "/v1/chat/completions",
                "body": {"model": "test-model", "messages": []},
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

    def test_rejects_artifact_directory_outside_working_tree(self):
        config = base_config()
        config["artifacts_dir"] = "../outside"
        with self.assertRaisesRegex(validator.ValidationFailure, "artifacts_dir"):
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

    def test_http_error_names_frontend_check_worker_and_reason(self):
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
            failures = validator.run_checks(mock.Mock(), config, counts)

        self.assertEqual(len(failures), 2)
        self.assertIn("frontend-0/tool-call: candidate unavailable", failures[0])
        failure_event = next(
            event
            for event in validator.EVENTS
            if event["event"] == "check_failed"
        )
        self.assertEqual(failure_event["frontend"], "frontend-0")
        self.assertEqual(failure_event["check"], "tool-call")
        self.assertEqual(failure_event["worker_id"], "42")
        self.assertEqual(failure_event["reason"], "candidate unavailable")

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
                    return_value=["frontend-0/tool-call: broken parser"],
                ),
                mock.patch.object(validator, "release_candidate") as release,
                mock.patch.object(validator, "wait_for_release") as wait,
            ):
                outcome = validator.main()

            self.assertEqual(outcome, 1)
            release.assert_not_called()
            wait.assert_not_called()
            result = json.loads((artifact_path / "result.json").read_text())
            self.assertEqual(result["outcome"], "rejected")
            self.assertEqual(
                result["failures"],
                ["frontend-0/tool-call: broken parser"],
            )


class AssertionTests(unittest.TestCase):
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
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"worker_id": 99, "ready": True},
            )
        )
        with httpx.Client(transport=transport) as client:
            with self.assertRaisesRegex(validator.ValidationFailure, "another worker"):
                validator.release_candidate(client, base_config())

    def test_both_frontends_use_same_release_clock(self):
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
                "rejected",
                failures=["broken parser"],
            )

            self.assertEqual(
                json.loads((bundle / "manifest.json").read_text()), run_manifest
            )
            log = (bundle / "validator.jsonl").read_text().splitlines()
            self.assertEqual(json.loads(log[0])["event"], "check_failed")
            result = json.loads((bundle / "result.json").read_text())
            self.assertEqual(result["outcome"], "rejected")
            self.assertTrue((bundle / "external" / "README.txt").is_file())


if __name__ == "__main__":
    unittest.main()


FRONTEND = {"name": "frontend-0", "url": "http://frontend-0"}


def sse(chunks, done=True):
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


class StreamingTests(unittest.TestCase):
    def stream_check(self, body):
        def handler(request):
            return httpx.Response(200, content=body)

        spec = {
            "endpoint": "/v1/chat/completions",
            "stream": True,
            "body": {"model": "m", "messages": [], "stream": True},
        }
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return validator.send_request(client, base_config(), FRONTEND, spec, pinned=True)

    def test_token_split_answer_is_assembled_before_matching(self):
        worker = {"worker_id": {"decode_worker_id": 42}}
        result = self.stream_check(sse([
            {"choices": [{"delta": {"content": "STREAM"}}], "nvext": worker},
            {"choices": [{"delta": {"content": "_OK"}}], "nvext": worker},
            {"choices": [{"delta": {}, "finish_reason": "stop"}], "nvext": worker},
        ]))
        self.assertNotIn("STREAM_OK", result["text"])
        validator.assert_expected(
            "streaming",
            {"status": 200, "assertions": [{"content_contains": "STREAM_OK"}]},
            result,
        )
        self.assertEqual(result["worker"], "42")

    def test_truncated_stream_fails(self):
        result = self.stream_check(sse(
            [{"choices": [{"delta": {"content": "STREAM_OK"}}]}], done=False
        ))
        with self.assertRaisesRegex(validator.ValidationFailure, "DONE"):
            validator.assert_expected("streaming", {"status": 200}, result)


class ToolFollowupTests(unittest.TestCase):
    def check(self):
        return {
            "name": "tool-call",
            "endpoint": "/v1/chat/completions",
            "body": {
                "model": "m",
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [{"type": "function", "function": {"name": "get_weather"}}],
            },
            "followup": {
                "tool_result": {"celsius": 18},
                "assertions": [{"content_contains": "18"}],
            },
        }

    def first(self):
        return {
            "json": {"choices": [{"message": {"tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": "{\"city\": \"Toronto\"}"},
            }]}}]},
        }

    def run_followup(self, reply):
        seen = {}

        def handler(request):
            seen.update(json.loads(request.content))
            return httpx.Response(200, json={
                "choices": [{"message": {"content": reply}}],
                "nvext": {"worker_id": {"decode_worker_id": 42}},
            })

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result = validator.send_followup(
                client, base_config(), FRONTEND, self.check(), self.first()
            )
        return seen, result

    def test_followup_answers_the_call_and_pins_the_candidate(self):
        seen, result = self.run_followup("It is 18 degrees.")
        roles = [message["role"] for message in seen["messages"]]
        self.assertEqual(roles, ["user", "assistant", "tool"])
        self.assertEqual(seen["messages"][2]["tool_call_id"], "call-1")
        self.assertEqual(seen["nvext"]["backend_instance_id"], 42)
        self.assertNotIn("tool_choice", seen)
        self.assertEqual(result["worker"], "42")

    def test_followup_that_ignores_the_result_fails(self):
        with self.assertRaisesRegex(validator.ValidationFailure, "followup"):
            self.run_followup("I cannot check the weather.")

    def test_missing_tool_call_fails(self):
        first = {"json": {"choices": [{"message": {"content": "<tool_call>..."}}]}}
        with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
            with self.assertRaisesRegex(validator.ValidationFailure, "no tool call"):
                validator.send_followup(client, base_config(), FRONTEND, self.check(), first)


class ExampleConfigTests(unittest.TestCase):
    def test_example_tool_check_does_not_force_the_tool(self):
        import yaml

        config = yaml.safe_load(Path("config.example.yaml").read_text())
        tool = next(check for check in config["checks"] if check["name"] == "tool-call")
        self.assertNotIn("tool_choice", tool["body"])
        self.assertIn("followup", tool)


class LeakedMarkupTests(unittest.TestCase):
    def test_leaked_tool_markup_fails(self):
        result = {"status": 200, "text": "", "json": {}, "content": "<tool_call>\n</tool_call>"}
        with self.assertRaisesRegex(validator.ValidationFailure, "<tool_call>"):
            validator.assert_expected(
                "tool-call",
                {"status": 200, "assertions": [{"content_contains": ""}, {"content_not_contains": "<tool_call>"}]},
                result,
            )
