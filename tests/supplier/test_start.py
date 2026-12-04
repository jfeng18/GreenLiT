"""Tests for the supplier one-command entrypoint."""

import io
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from supplier import preflight, run_vera_tests, start


class QuickStartTest(unittest.TestCase):
    def test_dry_run_includes_preflight_but_no_execution(self):
        with mock.patch.object(start.preflight, "collect_preflight", return_value={"standard_ready": True}), \
                mock.patch.object(start.run_vera_tests, "run_phase", return_value=(0, {"execution_status": "DRY_RUN"})) as run:
            code, report = start.main(["standard"])
        self.assertEqual(code, 0)
        self.assertEqual(report["execution_status"], "DRY_RUN")
        self.assertTrue(report["preflight"]["standard_ready"])
        self.assertFalse(run.call_args.kwargs["execute"])

    def test_nmi_execute_forwards_disruptive_gate_and_fresh_collector(self):
        with mock.patch.object(start.preflight, "collect_preflight", return_value={"nmi_perf_ready": True}) as collector, \
                mock.patch.object(start.run_vera_tests, "run_phase", return_value=(0, {"execution_status": "PASS"})) as run:
            code, _ = start.main([
                "nmi-perf", "--execute", "--allow-disruptive", "--output", "/tmp/example",
                "--glt", "/opt/vera/bin/glt-test-suite",
                "--glt-python", "/opt/vera/bin/python3", "--ext-dir", "/opt/vera/external",
            ])
        self.assertEqual(code, 0)
        self.assertTrue(run.call_args.kwargs["allow_disruptive"])
        self.assertTrue(run.call_args.kwargs["execute"])
        self.assertEqual(run.call_args.kwargs["output"], "/tmp/example")
        self.assertEqual(run.call_args.kwargs["glt"], "/opt/vera/bin/glt-test-suite")
        refreshed = run.call_args.kwargs["preflight_collector"]
        self.assertIs(refreshed.func, collector)
        self.assertEqual(refreshed.keywords["glt"], "/opt/vera/bin/glt-test-suite")
        self.assertEqual(refreshed.keywords["glt_python"], "/opt/vera/bin/python3")
        self.assertEqual(refreshed.keywords["ext_dir"], "/opt/vera/external")

    def test_disruptive_execute_requires_explicit_authorization(self):
        with mock.patch.object(start.preflight, "collect_preflight") as collector, \
                mock.patch.object(start.run_vera_tests, "run_phase") as run, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            code, report = start.main(["nmi-hardlockup", "--execute"])
        self.assertEqual(code, 2)
        self.assertIn("--allow-disruptive", report["error"])
        self.assertIn("--allow-disruptive", stderr.getvalue())
        collector.assert_not_called()
        run.assert_not_called()

    def test_standard_execute_does_not_set_disruptive(self):
        with mock.patch.object(start.preflight, "collect_preflight", return_value={"standard_ready": True}), \
                mock.patch.object(start.run_vera_tests, "run_phase", return_value=(0, {"execution_status": "PASS"})) as run:
            start.main(["standard", "--execute", "--output", "/tmp/example"])
        self.assertFalse(run.call_args.kwargs["allow_disruptive"])

    def test_preflight_failure_returns_error_code(self):
        with mock.patch.object(start.preflight, "collect_preflight", side_effect=OSError("no config")):
            self.assertEqual(start.main(["standard"])[0], 2)

    def test_direct_script_dry_run_entrypoint(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            ["python3", "supplier/start.py", "late-cpu"],
            cwd=root, check=False, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DRY_RUN", result.stdout)

    def test_direct_script_error_uses_stderr(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            ["python3", "supplier/start.py", "nmi-hardlockup", "--execute"],
            cwd=root, check=False, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("--allow-disruptive", result.stderr)


if __name__ == "__main__":
    unittest.main()
