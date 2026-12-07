"""Tests for the supplier guided entrypoint."""

import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from supplier import start


class QuickStartTest(unittest.TestCase):
    def test_no_args_defaults_to_human_check_and_dry_run(self):
        with mock.patch.object(
                start.preflight, "collect_preflight",
                return_value={"standard_ready": True, "warnings": []},
        ), mock.patch.object(
            start.run_vera_tests, "run_phase",
            return_value=(0, {"execution_status": "DRY_RUN"}),
        ) as run, mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            code, report = start.main([])
        self.assertEqual(code, 0)
        self.assertEqual(report["execution_status"], "DRY_RUN")
        self.assertFalse(run.call_args.kwargs["execute"])
        self.assertIn("READY", stdout.getvalue())
        self.assertIn("NOT_RUN", stdout.getvalue())

    def test_non_vera_check_is_clear_and_returns_two(self):
        report = {
            "standard_ready": False,
            "blockers": ["CPU identity is not NVIDIA Olympus (host architecture: x86_64)"],
            "nmi_backend": {"status": "NOT_VERA"},
            "warnings": [],
        }
        with mock.patch.object(start.preflight, "collect_preflight", return_value=report), \
                mock.patch.object(start.run_vera_tests, "run_phase",
                                  return_value=(0, {"execution_status": "DRY_RUN"})), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            code, _ = start.main(["check"])
        self.assertEqual(code, 2)
        self.assertIn("NOT_VERA", stdout.getvalue())
        self.assertIn("x86_64", stdout.getvalue())
        self.assertIn("must not run", stdout.getvalue())

    def test_check_reports_operator_identity_source_without_value(self):
        report = {
            "standard_ready": True,
            "dut_id": "secret-dut-id",
            "dut_identity_source": "operator_file",
            "warnings": [],
        }
        with mock.patch.object(start.preflight, "collect_preflight", return_value=report), \
                mock.patch.object(start.run_vera_tests, "run_phase",
                                  return_value=(0, {"execution_status": "DRY_RUN"})), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
            code, _ = start.main(["check"])
        self.assertEqual(code, 0)
        self.assertIn("/etc/greenlit/vera-dut-id", stdout.getvalue())
        self.assertNotIn("secret-dut-id", stdout.getvalue())

    def test_check_json_and_saved_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "check"
            with mock.patch.object(
                    start.preflight, "collect_preflight",
                    return_value={"standard_ready": True, "warnings": []},
            ), mock.patch.object(
                start.run_vera_tests, "run_phase",
                return_value=(0, {"execution_status": "DRY_RUN"}),
            ), mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                code, report = start.main([
                    "check", "--output", str(output), "--json",
                ])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout.getvalue())["execution_status"], "DRY_RUN")
            self.assertEqual(report["output"], str(output))
            self.assertTrue((output / "preflight.json").is_file())
            self.assertTrue((output / "check-report.json").is_file())

    def test_nmi_run_forwards_disruptive_gate_and_fresh_collector(self):
        with mock.patch.object(
                start.preflight, "collect_preflight", return_value={"nmi_perf_ready": True}
        ) as collector, mock.patch.object(
            start.run_vera_tests, "run_phase",
            return_value=(0, {"execution_status": "PASS", "coverage_status": "FAIL"}),
        ) as run, mock.patch("sys.stdout", new_callable=io.StringIO):
            code, _ = start.main([
                "run", "nmi-perf", "--allow-disruptive", "--output", "/tmp/example",
                "--glt", "/opt/vera/bin/glt-test-suite",
                "--glt-python", "/opt/vera/bin/python3", "--ext-dir", "/opt/vera/external",
            ])
        self.assertEqual(code, 0)
        self.assertTrue(run.call_args.kwargs["allow_disruptive"])
        self.assertTrue(run.call_args.kwargs["execute"])
        self.assertEqual(run.call_args.kwargs["output"], "/tmp/example")
        refreshed = run.call_args.kwargs["preflight_collector"]
        self.assertIs(refreshed.func, collector)
        self.assertEqual(refreshed.keywords["glt"], "/opt/vera/bin/glt-test-suite")
        self.assertEqual(refreshed.keywords["glt_python"], "/opt/vera/bin/python3")
        self.assertEqual(refreshed.keywords["ext_dir"], "/opt/vera/external")

    def test_disruptive_run_requires_explicit_authorization(self):
        with mock.patch.object(start.preflight, "collect_preflight") as collector, \
                mock.patch.object(start.run_vera_tests, "run_phase") as run, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            code, report = start.main(["run", "nmi-hardlockup"])
        self.assertEqual(code, 2)
        self.assertIn("--allow-disruptive", report["error"])
        self.assertIn("--allow-disruptive", stderr.getvalue())
        collector.assert_not_called()
        run.assert_not_called()

    def test_json_errors_are_machine_readable(self):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            code, report = start.main(["run", "nmi-hardlockup", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stdout.getvalue())["status"], "ERROR")
        self.assertEqual(report["hardware_verified"], False)
        self.assertEqual(stderr.getvalue(), "")

    def test_run_defaults_to_standard_without_disruptive(self):
        with mock.patch.object(
                start.preflight, "collect_preflight", return_value={"standard_ready": True}
        ), mock.patch.object(
            start.run_vera_tests, "run_phase",
            return_value=(0, {"execution_status": "PASS"}),
        ) as run, mock.patch("sys.stdout", new_callable=io.StringIO):
            code, _ = start.main(["run"])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[0], "standard")
        self.assertFalse(run.call_args.kwargs["allow_disruptive"])

    def test_preflight_failure_returns_error_code(self):
        with mock.patch.object(
                start.preflight, "collect_preflight", side_effect=OSError("no config")
        ), mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(start.main(["check"])[0], 2)

    def make_existing_venv(self, root):
        venv = root / "venv"
        (venv / "bin").mkdir(parents=True, exist_ok=True)
        (venv / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
        for name in ("pip", "python", "glt-test-suite"):
            (venv / "bin" / name).write_text("", encoding="utf-8")
        return venv

    def setup_with_temp_paths(self, root, extra=()):
        venv = self.make_existing_venv(root)
        with mock.patch.object(start, "DEFAULT_VENV", str(venv)), \
                mock.patch.object(start, "DEFAULT_CONFIG_DIR", str(root / "config")), \
                mock.patch.object(start.preflight, "validate_root_owned_path"), \
                mock.patch.object(start, "run_checked") as checked, mock.patch.object(
                start.preflight, "probe_glt_environment", return_value={"ready": True}
        ), mock.patch("sys.stdout", new_callable=io.StringIO):
            code, report = start.main(["setup", *extra])
        return code, report, checked

    def test_setup_is_repeatable_and_stages_config(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            code, report, checked = self.setup_with_temp_paths(root)
            self.assertEqual(code, 0)
            self.assertGreater(report["config_copied"], 0)
            self.assertEqual(checked.call_count, 1)
            self.assertIn("install", checked.call_args.args[0])
            self.assertFalse(report["hardware_verified"])
            code, second, _ = self.setup_with_temp_paths(root)
            self.assertEqual(code, 0)
            self.assertGreater(second["config_unchanged"], 0)

    def test_setup_rejects_unsafe_venv_python_before_pip(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            venv = self.make_existing_venv(root)
            checked_paths = []

            def validate(path):
                checked_paths.append(Path(path))
                if Path(path) == venv / "bin/python":
                    raise ValueError("unsafe venv interpreter")

            with mock.patch.object(start, "DEFAULT_VENV", str(venv)), \
                    mock.patch.object(start, "DEFAULT_CONFIG_DIR", str(root / "config")), \
                    mock.patch.object(start.preflight, "validate_root_owned_path",
                                      side_effect=validate), \
                    mock.patch.object(start, "run_checked") as checked, \
                    mock.patch.object(start.preflight, "probe_glt_environment") as probe, \
                    mock.patch("sys.stderr", new_callable=io.StringIO):
                code, report = start.main(["setup"])
            self.assertEqual(code, 2)
            self.assertIn("unsafe venv interpreter", report["error"])
            self.assertIn(venv / "bin/python", checked_paths)
            checked.assert_not_called()
            probe.assert_not_called()

    def test_setup_uses_restrictive_umask(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_existing_venv(root)
            with mock.patch.object(start, "DEFAULT_VENV", str(root / "venv")), \
                    mock.patch.object(start, "DEFAULT_CONFIG_DIR", str(root / "config")), \
                    mock.patch.object(start.preflight, "validate_root_owned_path"), \
                    mock.patch.object(start, "run_checked"), \
                    mock.patch.object(start.preflight, "probe_glt_environment",
                                      return_value={"ready": True}), \
                    mock.patch.object(start.os, "umask", side_effect=(0o022, 0o022)) as umask, \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                code, _ = start.main(["setup"])
            self.assertEqual(code, 0)
            self.assertEqual(umask.call_args_list, [mock.call(0o077), mock.call(0o022)])

    def test_setup_creates_missing_venv_before_pip_install(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            venv = root / "missing-parent" / "new-venv"
            calls = []

            def fake_run(command, timeout):
                calls.append(command)
                if command[1:3] == ["-m", "venv"]:
                    (venv / "bin").mkdir(parents=True)
                    (venv / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
                    (venv / "bin/python").write_text("", encoding="utf-8")

            with mock.patch.object(start, "DEFAULT_VENV", str(venv)), \
                    mock.patch.object(start, "DEFAULT_CONFIG_DIR", str(root / "config")), \
                    mock.patch.object(start.preflight, "validate_root_owned_path"), \
                    mock.patch.object(start, "run_checked", side_effect=fake_run), \
                    mock.patch.object(start.preflight, "probe_glt_environment",
                                      return_value={"ready": True}), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                code, _ = start.main(["setup"])
            self.assertEqual(code, 0)
            self.assertEqual(calls[0][1:3], ["-m", "venv"])
            self.assertEqual(calls[1][0], str(venv / "bin/python"))
            self.assertEqual(calls[1][1:3], ["-m", "pip"])

    def test_setup_offline_wheelhouse_and_config_conflict(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.make_existing_venv(root)
            source = next((start.SOURCE_ROOT / "confs/glt-confs.d").iterdir())
            target = root / "config" / source.name
            target.parent.mkdir(parents=True)
            target.write_text("locally modified", encoding="utf-8")
            with mock.patch.object(start, "DEFAULT_VENV", str(root / "venv")), \
                    mock.patch.object(start, "DEFAULT_CONFIG_DIR", str(root / "config")), \
                    mock.patch.object(start.preflight, "validate_root_owned_path"), \
                    mock.patch.object(start, "run_checked") as checked, mock.patch.object(
                    start.preflight, "probe_glt_environment", return_value={"ready": True}
            ), mock.patch("sys.stderr", new_callable=io.StringIO):
                code, _ = start.main(["setup", "--wheelhouse", "/wheels"])
            self.assertEqual(code, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), "locally modified")
            self.assertIn("--no-index", checked.call_args.args[0])
            self.assertIn("/wheels", checked.call_args.args[0])

    def test_bundle_hashes_results_and_refuses_overwrite_and_symlink(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            results = root / "results"
            results.mkdir()
            payload = results / "run-report.json"
            payload.write_text('{"status":"FAIL"}\n', encoding="utf-8")
            output = root / "bundle.tar.gz"
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                code, report = start.main([
                    "bundle", "--results", str(results), "--output", str(output), "--json",
                ])
            self.assertEqual(code, 0)
            self.assertEqual(report["sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
            with tarfile.open(output) as archive:
                self.assertIn("results/run-report.json", archive.getnames())
                manifest = json.loads(
                    archive.extractfile("bundle-manifest.json").read().decode("utf-8")
                )
            self.assertEqual(
                manifest["files"][0]["sha256"], hashlib.sha256(payload.read_bytes()).hexdigest()
            )
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(start.main([
                    "bundle", "--results", str(results), "--output", str(output),
                ])[0], 2)
            second = root / "symlink.tar.gz"
            (results / "link").symlink_to(payload)
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(start.main([
                    "bundle", "--results", str(results), "--output", str(second),
                ])[0], 2)
            self.assertFalse(second.exists())
            linked_root = root / "linked-results"
            linked_root.symlink_to(results, target_is_directory=True)
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(start.main([
                    "bundle", "--results", str(linked_root),
                    "--output", str(root / "root-symlink.tar.gz"),
                ])[0], 2)
            self.assertFalse((root / "root-symlink.tar.gz").exists())

    def test_direct_script_check_and_disruptive_error(self):
        root = Path(__file__).resolve().parents[2]
        checked = subprocess.run(
            ["python3", "supplier/start.py", "check"],
            cwd=root, check=False, capture_output=True, text=True, timeout=30,
        )
        self.assertIn(checked.returncode, (0, 2))
        self.assertIn("Hardware execution: NOT_RUN", checked.stdout)
        rejected = subprocess.run(
            ["python3", "supplier/start.py", "run", "nmi-hardlockup"],
            cwd=root, check=False, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(rejected.returncode, 2)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("--allow-disruptive", rejected.stderr)


if __name__ == "__main__":
    unittest.main()
