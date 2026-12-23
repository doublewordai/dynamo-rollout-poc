import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import leak_check, run_case, summarise


class RuntimeLayoutTests(unittest.TestCase):
    def test_runtime_environment_stays_under_rollout_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".rollout"
            environment = run_case.runtime_environment(root, {})

            self.assertEqual(environment["ROLLOUT_ROOT"], str(root))
            for name, value in environment.items():
                if name != "ROLLOUT_ROOT":
                    Path(value).relative_to(root)
            self.assertEqual(
                environment["PYTHONPYCACHEPREFIX"], str(root / "cache/python")
            )
            self.assertEqual(environment["TMPDIR"], str(root / "tmp"))

    def test_runtime_environment_preserves_caller_cache_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".rollout"
            caller_cache = Path(directory) / "shared-huggingface"
            environment = run_case.runtime_environment(
                root,
                {
                    "HF_HOME": str(caller_cache),
                    "TRITON_CACHE_DIR": str(Path(directory) / "shared-triton"),
                },
            )

            self.assertEqual(environment["HF_HOME"], str(caller_cache))
            self.assertEqual(
                environment["TRITON_CACHE_DIR"],
                str(Path(directory) / "shared-triton"),
            )
            self.assertEqual(
                environment["TORCH_HOME"], str(root / "cache" / "torch")
            )
            self.assertEqual(environment["TMPDIR"], str(root / "tmp"))

    def test_shell_runtime_environment_preserves_caller_caches(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".rollout"
            caller_cache = Path(directory) / "shared-huggingface"
            script = Path(__file__).resolve().parents[1] / "runtime-env.sh"
            command = (
                f'source "{script}"\n'
                f'configure_rollout_environment "{root}"\n'
                'printf "%s\\n%s\\n" "$HF_HOME" "$TMPDIR"\n'
            )
            environment = {**os.environ, "HF_HOME": str(caller_cache)}

            result = subprocess.run(
                ["bash", "-c", command],
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )

            self.assertEqual(
                result.stdout.splitlines(),
                [str(caller_cache), str(root / "tmp")],
            )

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
                        "outcome": "released_unconfirmed",
                        "release": {"state": "release_state_unknown"},
                    }
                )
            )
            summary = {}

            run_case.record_validator_result(summary, artifacts)

        self.assertEqual(summary["validator_outcome"], "released_unconfirmed")
        self.assertEqual(summary["release_state"], "release_state_unknown")

    def test_missing_validator_result_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, "expected one"):
                run_case.record_validator_result({}, Path(directory))


class HarnessReleaseStateTests(unittest.TestCase):
    def write_run(self, root: Path, outcome: str, release_state: str) -> Path:
        run = root / "case"
        artifacts = run / "validator-artifacts" / "bundle"
        artifacts.mkdir(parents=True)
        (run / "summary.json").write_text(
            json.dumps(
                {
                    "case": "case",
                    "candidate_worker_id": "42",
                    "validator_exit": 3,
                    "validator_outcome": outcome,
                }
            )
        )
        (run / "probe.jsonl").write_text("")
        (run / "validator.stdout.jsonl").write_text("")
        (artifacts / "result.json").write_text(
            json.dumps({"outcome": outcome, "release": {"state": release_state}})
        )
        return run

    def test_unknown_release_is_not_reported_as_held(self):
        with tempfile.TemporaryDirectory() as directory:
            result = leak_check.main(
                self.write_run(
                    Path(directory),
                    "released_unconfirmed",
                    "release_state_unknown",
                )
            )

        self.assertEqual(result["release_state"], "release_state_unknown")
        self.assertIsNone(result["released"])

    def test_acknowledged_release_is_reported_as_released(self):
        with tempfile.TemporaryDirectory() as directory:
            result = leak_check.main(
                self.write_run(
                    Path(directory),
                    "released_unconfirmed",
                    "released_observation_incomplete",
                )
            )

        self.assertTrue(result["released"])

    def test_summary_prefers_recorded_outcome_over_exit_code(self):
        self.assertEqual(
            summarise.outcome(
                {
                    "validator_exit": 3,
                    "validator_outcome": "released_unconfirmed",
                }
            ),
            "released unconfirmed",
        )


if __name__ == "__main__":
    unittest.main()
