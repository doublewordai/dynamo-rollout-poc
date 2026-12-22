import json
import tempfile
import unittest
from pathlib import Path

from harness import leak_check, run_case, summarise


class RuntimeLayoutTests(unittest.TestCase):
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
