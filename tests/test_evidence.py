import argparse
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import evidence, provenance, run_case, sanitize


class EvidenceTests(unittest.TestCase):
    def write_run(
        self,
        root: Path,
        hardware: str = "generic-gpu",
        model: str = "example/model",
        candidate_weights: str | None = None,
    ) -> Path:
        run = root / "kv-good-1"
        bundle = run / "validator-artifacts" / "bundle"
        bundle.mkdir(parents=True)
        summary = {
            "case": "kv-good-1",
            "mode": "kv",
            "model": model,
            "hardware": hardware,
            "candidate_parser": "hermes",
            "candidate_weights": candidate_weights,
            "candidate_hf_overrides": None,
            "candidate_worker_id": "42",
            "validator_exit": 0,
            "validator_seconds": 12.5,
            "dynamo_commit": "a" * 40,
            "poc_commit": "b" * 40,
            "command": ["python3", "harness/run_case.py", "--case", "kv-good-1"],
            "provenance": {
                "dynamo_source_clean": True,
                "poc_source_clean": True,
                "requirements_sha256": "c" * 64,
                "dynamo_runtime": {
                    "python_version": "3.12.0",
                    "packages": {
                        "ai-dynamo": {"installed": True},
                        "ai-dynamo-runtime": {
                            "installed": True,
                            "distribution_files_sha256": "d" * 64,
                        },
                    },
                    "source_binding": {
                        "status": "matched",
                        "method": "build_manifest",
                        "trust": "unsigned_build_manifest",
                    },
                },
                "validator_runtime": {
                    "python_version": "3.12.0",
                    "packages": {"httpx": {"installed": True}},
                },
            },
        }
        (run / "summary.json").write_text(json.dumps(summary))
        (run / "probe.jsonl").write_text("")
        private_text = "private raw text /" + "Users/example/machine\n"
        (run / "frontend-0.log").write_text(private_text)
        events = [
            {
                "event": "isolation_counted",
                "candidate_generate_requests": 10,
                "pinned_requests_served": 10,
                "unpinned_requests": 0,
            }
        ]
        (run / "validator.stdout.jsonl").write_text(
            "\n".join(json.dumps(event) for event in events) + "\n"
        )
        (bundle / "result.json").write_text(
            json.dumps(
                {
                    "outcome": "released_confirmed",
                    "release": {"state": "released_observed"},
                    "manifest": {"validator_commit": "b" * 40},
                    "events": [
                        {
                            "event": "isolation_counted",
                            "authoritative": True,
                            "scope": "complete_through_snapshot",
                            "candidate_generate_requests": 10,
                            "pinned_requests_served": 10,
                            "unpinned_requests": 0,
                            "private_field": "/" + "Users/example/device",
                        }
                    ],
                }
            )
        )
        return run

    def test_build_contains_counts_and_hashes_but_not_raw_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_run(root)
            document = evidence.build(root)

        encoded = json.dumps(document)
        case = document["cases"][0]
        self.assertEqual(document["schema_version"], 3)
        self.assertEqual(case["candidate_requests"], 10)
        self.assertEqual(case["pinned_accounted"], 10)
        self.assertEqual(case["unexplained"], 0)
        self.assertEqual(case["model"], "example/model")
        self.assertEqual(
            case["declared_source"]["dynamo_checkout"],
            {"commit": "a" * 40, "clean": True},
        )
        self.assertEqual(case["source_runtime_binding"]["status"], "matched")
        self.assertIn("ai-dynamo-runtime", case["executed_runtime"]["dynamo"]["packages"])
        self.assertIn("frontend-0.log", case["omitted_file_sha256"])
        self.assertEqual(case["events"][0]["event"], "isolation_counted")
        self.assertNotIn("private_field", encoded)
        self.assertNotIn("/" + "Users/", encoded)
        self.assertNotIn("private raw text", encoded)

    def test_case_config_writes_artifacts_directly_under_case(self):
        artifacts = Path("/rollout/runs/kv-good/validator-artifacts")
        template = "metadata: {}\nartifacts_dir: ${ROLLOUT_ROOT}/runs\n"

        rendered = run_case.render_case_config(template, artifacts)

        self.assertIn(f'artifacts_dir: "{artifacts}"', rendered)
        self.assertNotIn("${ROLLOUT_ROOT}", rendered)

    def test_case_config_rejects_a_changed_artifact_template(self):
        with self.assertRaisesRegex(ValueError, "exactly one"):
            run_case.render_case_config("artifacts_dir: somewhere-else\n", Path("run"))

    def test_validator_result_populates_exact_summary_outcome(self):
        with tempfile.TemporaryDirectory() as directory:
            artifacts = Path(directory) / "validator-artifacts"
            bundle = artifacts / "bundle"
            bundle.mkdir(parents=True)
            (bundle / "result.json").write_text(
                json.dumps(
                    {
                        "outcome": "released_confirmed",
                        "release": {"state": "released_observed"},
                    }
                )
            )
            summary = {}

            run_case.record_validator_result(summary, artifacts)

        self.assertEqual(summary["validator_outcome"], "released_confirmed")
        self.assertEqual(summary["release_state"], "released_observed")

    def test_missing_validator_result_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, "expected one"):
                run_case.record_validator_result({}, Path(directory))

    def test_rejects_host_paths_in_selected_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = self.write_run(root, hardware="/" + "Users/example/device")
            with self.assertRaisesRegex(ValueError, "host detail"):
                evidence.case_evidence(run)

    def test_missing_validator_result_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = self.write_run(root)
            result = next((run / "validator-artifacts").glob("*/result.json"))
            result.unlink()

            with self.assertRaisesRegex(ValueError, "exactly one validator result"):
                evidence.case_evidence(run)

    def test_multiple_validator_results_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = self.write_run(root)
            extra = run / "validator-artifacts" / "extra"
            extra.mkdir()
            (extra / "result.json").write_text("{}")

            with self.assertRaisesRegex(ValueError, "found 2"):
                evidence.case_evidence(run)

    def test_rejects_ipv6_and_hostname_metadata(self):
        for hardware in (
            "2001:db8::7",
            "[2001:db8::7]:8000",
            "gpu-worker-7.internal.example",
        ):
            with self.subTest(hardware=hardware), tempfile.TemporaryDirectory() as directory:
                run = self.write_run(Path(directory), hardware=hardware)
                with self.assertRaisesRegex(ValueError, "host detail"):
                    evidence.case_evidence(run)

    def test_release_refusal_event_is_forward_compatible(self):
        result = {
            "events": [
                {
                    "event": "release_refused",
                    "requested_worker_id": "42",
                    "actual_worker_id": "99",
                    "response_status": 409,
                }
            ]
        }

        self.assertEqual(
            evidence.selected_events(result)[0],
            {
                "event": "release_refused",
                "timestamp": None,
                "requested_worker_id": "42",
                "actual_worker_id": "99",
                "response_status": 409,
            },
        )

    def test_private_omitted_filename_is_not_published(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = self.write_run(root)
            (run / "gpu-worker-7.internal.example.log").write_text("private")

            case = evidence.case_evidence(run)

        encoded = json.dumps(case["omitted_file_sha256"])
        self.assertNotIn("gpu-worker-7.internal.example", encoded)
        self.assertIn("omitted-", encoded)

    def test_case_evidence_accepts_canonical_local_model_and_weights(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self.write_run(
                Path(directory),
                model="/mnt/models/Qwen3-0.6B",
                candidate_weights="/private/weights/da87bfb",
            )

            case = evidence.case_evidence(run)

        self.assertEqual(case["model"], "<model>/Qwen3-0.6B")
        self.assertIn("<model>/Qwen3-0.6B", case["command"])
        self.assertIn("<weights>/da87bfb", case["command"])
        self.assertNotIn("/mnt/models", json.dumps(case))
        self.assertNotIn("/private/weights", json.dumps(case))

    def test_unbound_runtime_binding_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self.write_run(Path(directory))
            summary_path = run / "summary.json"
            summary = json.loads(summary_path.read_text())
            summary["provenance"]["dynamo_runtime"]["source_binding"] = {
                "status": "unbound",
                "method": "none",
            }
            summary_path.write_text(json.dumps(summary))

            with self.assertRaisesRegex(ValueError, "binding must match"):
                evidence.case_evidence(run)

    def test_document_sanitizer_allows_only_exact_canonical_local_tokens(self):
        sanitize.assert_document_sanitized(
            {"model": "<model>/Qwen3", "weights": "<weights>/da87bfb"}
        )

        rejected = (
            "prefix<weights>/etc",
            "<weights>/../etc",
            "<weights>//etc",
            "<weights>/a/b",
            "<weights>/",
            "/mnt/x",
            "--model=/mnt/x",
            "a >/etc/x",
            "https://models.internal.example/Qwen3",
            "models.internal.example",
            "2001:db8::7",
        )
        for value in rejected:
            with self.subTest(value=value), self.assertRaisesRegex(
                ValueError, "host detail"
            ):
                sanitize.assert_document_sanitized({"value": value})


class ProvenanceTests(unittest.TestCase):
    def test_missing_distribution_is_explicit(self):
        self.assertEqual(
            provenance.distribution_record("not-a-real-rollout-package"),
            {"installed": False},
        )

    def test_sanitized_command_replaces_weights_path(self):
        args = argparse.Namespace(
            mode="kv",
            case="kv-good-1",
            model="example/model",
            candidate_parser="hermes",
            hardware="generic-gpu",
            candidate_weights="/" + "private/example/model-weights",
            candidate_hf_overrides=None,
        )

        command = run_case.sanitized_command(args)

        self.assertIn("<weights>/model-weights", command)
        self.assertNotIn("/" + "private/example", json.dumps(command))

    def test_absolute_models_are_normalized_in_command(self):
        models = (
            "/mnt/models/Qwen3",
            "/root/models/Qwen3",
            "/tmp/models/Qwen3",
            r"C:\\models\\Qwen3",
            r"\\server\\models\\Qwen3",
            "https://models.internal.example/private/Qwen3",
            "models.internal.example",
        )
        for model in models:
            with self.subTest(model=model):
                args = argparse.Namespace(
                    mode="kv",
                    case="kv-good-1",
                    model=model,
                    candidate_parser="hermes",
                    hardware="generic-gpu",
                    candidate_weights=None,
                    candidate_hf_overrides=None,
                )

                command = run_case.sanitized_command(args)

                expected = (
                    "<model>/redacted"
                    if model == "models.internal.example"
                    else "<model>/Qwen3"
                )
                self.assertIn(expected, command)
                self.assertNotIn(model, command)

    def test_hf_overrides_are_hashed_not_copied(self):
        private_override = '{"path":"/mnt/private/config"}'
        args = argparse.Namespace(
            mode="kv",
            case="kv-good-1",
            model="example/model",
            candidate_parser="hermes",
            hardware="generic-gpu",
            candidate_weights=None,
            candidate_hf_overrides=private_override,
        )

        command = run_case.sanitized_command(args)

        self.assertIn("--candidate-hf-overrides-sha256", command)
        self.assertNotIn(private_override, json.dumps(command))

    def test_editable_distribution_is_explicit_and_hash_is_not_source_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "package.py"
            package.write_text("value = 1\n")

            class Distribution:
                version = "1.2.3"
                files = [Path("package.py")]

                def locate_file(self, item):
                    return root / item

                def read_text(self, name):
                    if name == "direct_url.json":
                        return json.dumps({"dir_info": {"editable": True}})
                    return None

            with mock.patch.object(
                provenance.importlib.metadata,
                "distribution",
                return_value=Distribution(),
            ):
                record = provenance.distribution_record("ai-dynamo")

        self.assertTrue(record["editable"])
        self.assertIn("distribution_files_sha256", record)
        self.assertNotIn("content_sha256", record)

    def test_native_runtime_is_in_provenance_package_set(self):
        self.assertIn("ai-dynamo-runtime", provenance.PACKAGES)

    def test_source_binding_requires_both_dynamo_distributions(self):
        packages = {
            "ai-dynamo": {"installed": True, "source_tree_match": True},
            "ai-dynamo-runtime": {"installed": False},
        }

        binding = provenance.source_binding(packages, "a" * 40, None)

        self.assertEqual(binding["status"], "mismatch")
        self.assertEqual(binding["missing"], ["ai-dynamo-runtime"])

    def test_build_manifest_matches_commit_and_distribution_hashes(self):
        packages = {
            "ai-dynamo": {
                "installed": True,
                "source_tree_match": True,
                "distribution_files_sha256": "a" * 64,
            },
            "ai-dynamo-runtime": {
                "installed": True,
                "source_tree_match": False,
                "distribution_files_sha256": "b" * 64,
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            build_manifest = Path(directory) / "build-manifest.json"
            build_manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "manifest_kind": "unsigned_build_manifest",
                        "source_commit": "c" * 40,
                        "distribution_files_sha256": {
                            "ai-dynamo": "a" * 64,
                            "ai-dynamo-runtime": "b" * 64,
                        },
                    }
                )
            )

            binding = provenance.source_binding(packages, "c" * 40, build_manifest)
            wrong_commit = provenance.source_binding(
                packages, "d" * 40, build_manifest
            )
            value = json.loads(build_manifest.read_text())
            value["distribution_files_sha256"]["ai-dynamo-runtime"] = "e" * 64
            build_manifest.write_text(json.dumps(value))
            wrong_hash = provenance.source_binding(
                packages, "c" * 40, build_manifest
            )

        self.assertEqual(
            binding,
            {
                "status": "matched",
                "method": "build_manifest",
                "trust": "unsigned_build_manifest",
            },
        )
        self.assertEqual(wrong_commit["status"], "mismatch")
        self.assertEqual(wrong_hash["status"], "mismatch")


if __name__ == "__main__":
    unittest.main()
