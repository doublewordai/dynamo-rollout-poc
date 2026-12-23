import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from harness import leak_check, preflight, run_case, summarise


class RuntimeLayoutTests(unittest.TestCase):
    def test_runtime_environment_uses_short_private_ephemeral_tmp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".rollout"
            environment, managed_tmp = run_case.runtime_environment(root, {})

            self.assertEqual(environment["ROLLOUT_ROOT"], str(root))
            self.assertEqual(
                environment["PYTHONPYCACHEPREFIX"], str(root / "cache/python")
            )
            self.assertIsNotNone(managed_tmp)
            self.assertEqual(environment["TMPDIR"], str(managed_tmp))
            self.assertEqual(environment["TMP"], str(managed_tmp))
            self.assertEqual(environment["TEMP"], str(managed_tmp))
            self.assertLess(len(environment["TMPDIR"]), 80)
            self.assertEqual(managed_tmp.stat().st_mode & 0o777, 0o700)
            shutil.rmtree(managed_tmp)

    def test_runtime_environment_preserves_caller_cache_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".rollout"
            caller_cache = Path(directory) / "shared-huggingface"
            caller_tmp = Path(directory) / "caller-tmp"
            environment, managed_tmp = run_case.runtime_environment(
                root,
                {
                    "HF_HOME": str(caller_cache),
                    "TRITON_CACHE_DIR": str(Path(directory) / "shared-triton"),
                    "TMPDIR": str(caller_tmp),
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
            self.assertEqual(environment["TMPDIR"], str(caller_tmp))
            self.assertEqual(environment["TMP"], str(caller_tmp))
            self.assertIsNone(managed_tmp)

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
            caller_tmp = Path(directory) / "caller-tmp"
            environment = {
                **os.environ,
                "HF_HOME": str(caller_cache),
                "TMPDIR": str(caller_tmp),
            }

            result = subprocess.run(
                ["bash", "-c", command],
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )

            self.assertEqual(
                result.stdout.splitlines(),
                [str(caller_cache), str(caller_tmp)],
            )

    def test_shell_runtime_environment_cleans_managed_tmp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / ".rollout"
            script = Path(__file__).resolve().parents[1] / "runtime-env.sh"
            command = (
                f'source "{script}"\n'
                f'configure_rollout_environment "{root}"\n'
                'managed_tmp="$ROLLOUT_MANAGED_TMP"\n'
                'cleanup_rollout_environment\n'
                'printf "%s\\n" "$managed_tmp"\n'
                'test ! -e "$managed_tmp"\n'
            )
            environment = {
                name: value
                for name, value in os.environ.items()
                if name not in {"TMPDIR", "TMP", "TEMP"}
            }

            result = subprocess.run(
                ["bash", "-c", command],
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )

        self.assertTrue(result.stdout.strip().startswith("/tmp/dynamo-rollout."))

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


class CandidateReadinessTests(unittest.TestCase):
    def test_start_unready_is_the_only_accepted_initial_state(self):
        transitions = []
        response = httpx.Response(503, json={"reason": "start_unready"})

        with mock.patch.object(run_case.httpx, "get", return_value=response):
            health = run_case.wait_for_start_unready(
                "http://candidate", transitions, timeout=1, interval=0
            )

        self.assertEqual(health, {"reason": "start_unready"})
        self.assertEqual(transitions[0]["status"], 503)

    def test_premature_ready_fails_without_waiting_for_timeout(self):
        transitions = []
        response = httpx.Response(200, json={"status": "ready"})

        with mock.patch.object(run_case.httpx, "get", return_value=response):
            with self.assertRaisesRegex(
                run_case.ReadinessPreconditionFailed, "became ready before"
            ):
                run_case.wait_for_start_unready(
                    "http://candidate", transitions, timeout=900, interval=0
                )

        self.assertEqual(transitions[0]["status"], 200)

    def test_runtime_binding_must_be_verified(self):
        run_case.require_verified_runtime(
            {"source_binding": {"status": "verified", "method": "local_source_tree"}}
        )
        with self.assertRaisesRegex(RuntimeError, "not verified"):
            run_case.require_verified_runtime(
                {"source_binding": {"status": "unverified", "method": "none"}}
            )


class PreflightOutputTests(unittest.TestCase):
    def test_only_bounded_diagnostics_survive_ephemeral_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "diagnostics"
            observed = {}
            report = {
                "source_binding": {
                    "status": "verified",
                    "method": "build_attestation",
                },
                "packages": {
                    "ai-dynamo-runtime": {
                        "installed": True,
                        "distribution_files_sha256": "a" * 64,
                    }
                },
            }

            def fake_gate(_python, _tree, runtime_root, diagnostics):
                observed["runtime_root"] = runtime_root
                (runtime_root / "etcd").mkdir()
                (runtime_root / "etcd" / "member.db").write_bytes(b"service state")
                for name in ("etcd.log", "nats.log", "worker.log"):
                    (diagnostics / name).write_bytes(b"x" * (preflight.LOG_LIMIT_BYTES + 100))
                return {
                    "status": "passed",
                    "health_status": 503,
                    "health_reason": "start_unready",
                    "wrong_worker_release_status": 409,
                }

            completed = subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(report), stderr=""
            )
            environment = {
                "DYNAMO_PYTHON": "/runtime/python",
                "DYNAMO_TREE": "/source/dynamo",
            }
            with mock.patch.dict(os.environ, environment, clear=True), mock.patch(
                "sys.argv", ["preflight.py", "--output-dir", str(output)]
            ), mock.patch.object(preflight, "git_head", return_value="b" * 40), mock.patch.object(
                preflight.subprocess, "run", return_value=completed
            ), mock.patch.object(preflight, "readiness_gate", side_effect=fake_gate):
                self.assertEqual(preflight.main(), 0)

            self.assertFalse(observed["runtime_root"].exists())
            self.assertEqual(
                {path.name for path in output.iterdir()},
                {"etcd.log", "nats.log", "worker.log", "report.json"},
            )
            self.assertTrue(
                all(
                    path.stat().st_size <= preflight.LOG_LIMIT_BYTES
                    for path in output.glob("*.log")
                )
            )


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
