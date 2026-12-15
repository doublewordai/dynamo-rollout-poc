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
        "results_file": "results/latest.json",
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


if __name__ == "__main__":
    unittest.main()
