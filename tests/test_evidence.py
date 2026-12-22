import argparse
import json
import tempfile
import unittest
from pathlib import Path

from harness import evidence, provenance, run_case


class EvidenceTests(unittest.TestCase):
    def write_run(self, root: Path, hardware: str = "generic-gpu") -> Path:
        run = root / "kv-good-1"
        bundle = run / "validator-artifacts" / "bundle"
        bundle.mkdir(parents=True)
        summary = {
            "case": "kv-good-1",
            "mode": "kv",
            "model": "example/model",
            "hardware": hardware,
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
        self.assertEqual(case["candidate_requests"], 10)
        self.assertEqual(case["pinned_accounted"], 10)
        self.assertEqual(case["unexplained"], 0)
        self.assertIn("frontend-0.log", case["omitted_file_sha256"])
        self.assertEqual(case["events"][0]["event"], "isolation_counted")
        self.assertNotIn("private_field", encoded)
        self.assertNotIn("/" + "Users/", encoded)
        self.assertNotIn("private raw text", encoded)

    def test_runtime_environment_stays_under_rollout_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".rollout"
            environment = run_case.runtime_environment(root)

            self.assertEqual(environment["ROLLOUT_ROOT"], str(root))
            for name, value in environment.items():
                if name != "ROLLOUT_ROOT":
                    Path(value).relative_to(root)
            self.assertEqual(
                environment["PYTHONPYCACHEPREFIX"], str(root / "cache/python")
            )
            self.assertEqual(environment["TMPDIR"], str(root / "tmp"))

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


if __name__ == "__main__":
    unittest.main()
