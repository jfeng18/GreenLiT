"""Offline tests for the supplier phased runner."""

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from supplier import greenlit_coverage
from supplier import run_vera_tests as runner


def progress_for(test_ids, result="PASSED", completed=True, extra=None):
    progress = [{"Summary": {"TestTags": ["standard"], "Categories": ["arm64"]}}]
    for test_id in test_ids:
        category, name = test_id.split(":", 1)
        progress.append({name: {
            "Category": category,
            "Result": result,
            "Completed": completed,
            "ResultReason": "fixture",
        }})
    if extra:
        progress.extend(extra)
    return progress


class SupplierRunnerTest(unittest.TestCase):
    def test_contract_ids_match_phase_matrix(self):
        contract = greenlit_coverage.load_contract()
        expected = set(greenlit_coverage.required_test_ids(contract))
        actual = set(runner.NATIVE_STANDARD + runner.EXTERNAL_STANDARD)
        actual.update(runner.UNTRACKED_DISRUPTIVE)
        actual.update((runner.LATE_CPU_TEST, runner.NMI_PERF_TEST, runner.NMI_HARDLOCKUP_TEST))
        self.assertEqual(actual, expected)

    def test_standard_commands_use_only_standard_plans(self):
        native, external = runner.build_commands("standard")
        self.assertEqual(native["command"][1], "--standard")
        self.assertNotIn("--disruptive", native["command"])
        self.assertEqual(native["tests"], list(runner.NATIVE_STANDARD))
        self.assertEqual(external["command"][1], "--ext_executable")
        self.assertEqual(external["tests"], list(runner.EXTERNAL_STANDARD))

    def test_standard_commands_include_declared_progress_dependencies(self):
        native, external = runner.build_commands("standard")
        self.assertIn("hwtracing:test_perf_coresight", native["progress_tests"])
        self.assertNotIn("hwtracing:test_perf_coresight", native["tests"])
        self.assertEqual(native["progress_tests"], runner.progress_test_ids(native["tests"]))
        self.assertEqual(external["progress_tests"], external["tests"])

    def test_progress_dependency_validation_and_strict_results(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "session/test_progress.json"
            path.parent.mkdir(parents=True)
            expected = runner.progress_test_ids([runner.NATIVE_STANDARD[0], "arm64:test_nvidia_perf_events"])
            self.assertEqual(expected[-1], "hwtracing:test_perf_coresight")
            progress = progress_for(expected)
            path.write_text(json.dumps(progress), encoding="utf-8")
            found, loaded = runner.changed_progress({}, root, 0, expected)
            self.assertEqual(found, path)
            self.assertEqual(loaded, progress)
            extra = progress_for(expected + ["cpu:test_unapproved_extra"])
            path.write_text(json.dumps(extra), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                runner.changed_progress({}, root, 0, expected)
            skipped = progress_for(expected)
            for entry in skipped:
                info = entry.get("test_perf_coresight")
                if info:
                    info["Result"] = "SKIPPED"
                    info["Completed"] = False
            execution, reports, _ = runner.evaluate_tests(expected, skipped, 0)
            self.assertEqual(execution, "INCONCLUSIVE")
            self.assertIn(
                "hwtracing:test_perf_coresight",
                [item["id"] for item in reports],
            )

    def test_dry_run_does_not_execute_or_write(self):
        code, report = runner.run_phase("nmi-perf")
        self.assertEqual(code, 0)
        self.assertEqual(report["execution_status"], "DRY_RUN")
        self.assertFalse(report["hardware_verified"])

    def test_disruptive_requires_explicit_opt_in(self):
        with mock.patch.object(runner.os, "geteuid", return_value=0):
            with self.assertRaisesRegex(ValueError, "allow-disruptive"):
                runner.run_phase(
                    "late-cpu", execute=True,
                    preflight_report={"late_cpu_ready": True},
                )

    def test_execute_requires_root(self):
        with mock.patch.object(runner.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(ValueError, "requires root"):
                runner.run_phase("standard", execute=True)

    def test_execute_requires_ready_preflight(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with mock.patch.object(runner.os, "geteuid", return_value=0):
                with self.assertRaisesRegex(ValueError, "does not allow"):
                    runner.run_phase(
                        "standard", execute=True, output=root / "output",
                        preflight_report={"standard_ready": False, "blockers": ["missing headers"]},
                        lock_path=root / "lock", validate_host=False,
                    )

    def test_phase_gate_reports_phase_specific_blockers(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            report = {
                "late_cpu_ready": False,
                "blockers": ["standard-only issue"],
                "phase_blockers": {"late-cpu": ["late-cpu compiler missing"]},
            }
            with mock.patch.object(runner.os, "geteuid", return_value=0):
                with self.assertRaises(ValueError) as caught:
                    runner.run_phase(
                        "late-cpu", execute=True, allow_disruptive=True,
                        output=root / "output", preflight_report=report,
                        lock_path=root / "lock", validate_host=False,
                    )
            self.assertIn("late-cpu compiler missing", str(caught.exception))
            self.assertNotIn("standard-only issue", str(caught.exception))

    def test_i2c_target_parser_validates_and_rejects_bypasses(self):
        targets = runner.parse_i2c_targets("1:0x50:0x00,1:0x51:0xff", [1, 2])
        self.assertEqual(len(targets), 2)
        invalid = (
            "1:0x50:0x00\n2:0x51:0x00",
            "1:0x02:0x00",
            "1:0x78:0x00",
            "2:0x50:0x00",
            "1:0x50:0x00,1:0x50:0x00",
            "1:0x50:0x00,",
            "1:0x50:0x00, 1:0x51:0x00",
            "1:0x50:0x100",
        )
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    runner.parse_i2c_targets(raw, [1])

    def test_manifest_validation_and_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            manifest_path = root / "manifest.json"
            manifest = {
                "dut_id": "board-1",
                "recovery": "ready",
                "backend": "pmu_pseudo_nmi",
                "cpu": 1,
                "max_irqoff_ms": 1000,
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            loaded = runner.load_manifest(manifest_path, "board-1", "nmi-perf")
            self.assertEqual(loaded["cpu"], 1)
            with self.assertRaisesRegex(ValueError, "identity"):
                runner.load_manifest(manifest_path, "other-board", "nmi-perf")
            manifest["backend"] = "sdei"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "pmu_pseudo_nmi"):
                runner.load_manifest(manifest_path, "board-1", "nmi-perf")
            manifest["backend"] = "pmu_pseudo_nmi"
            manifest["max_irqoff_ms"] = 99
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "100..1000"):
                runner.load_manifest(manifest_path, "board-1", "nmi-perf")

    def test_evaluate_tests_distinguishes_all_result_classes(self):
        test_id = runner.LATE_CPU_TEST
        execution, _, _ = runner.evaluate_tests(test_id, progress_for([test_id]), 0)
        self.assertEqual(execution, "PASS")
        execution, _, _ = runner.evaluate_tests(
            test_id, progress_for([test_id], result="SKIPPED", completed=False), 0
        )
        self.assertEqual(execution, "INCONCLUSIVE")
        execution, _, _ = runner.evaluate_tests(
            test_id, progress_for([test_id], completed=False), 0
        )
        self.assertEqual(execution, "INCONCLUSIVE")
        execution, _, _ = runner.evaluate_tests(test_id, progress_for([test_id]), 1)
        self.assertEqual(execution, "FAIL")
        extra = [{"bad_test": {"Category": "arm64", "Result": "FAILED"}}]
        execution, _, _ = runner.evaluate_tests(
            test_id, progress_for([test_id], extra=extra), 0
        )
        self.assertEqual(execution, "FAIL")

    def test_i2c_gate_affects_only_standard(self):
        result = {
            "tests": [runner.LATE_CPU_TEST],
            "progress": progress_for([runner.LATE_CPU_TEST]),
            "runner_exit": 0,
        }
        execution, _ = runner.evaluate_phase("late-cpu", [result], include_i2c=False)
        self.assertEqual(execution, "PASS")
        standard_result = {
            "tests": [runner.NATIVE_STANDARD[0]],
            "progress": progress_for([runner.NATIVE_STANDARD[0]]),
            "runner_exit": 0,
        }
        execution, _ = runner.evaluate_phase("standard", [standard_result], include_i2c=False)
        self.assertEqual(execution, "INCONCLUSIVE")

    def test_changed_progress_requires_one_session(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            progress = root / "session/glt-test-suite/test_progress.json"
            progress.parent.mkdir(parents=True)
            progress.write_text(json.dumps(progress_for([runner.LATE_CPU_TEST])), encoding="utf-8")
            self.assertEqual(
                runner.changed_progress({}, root, 0, [runner.LATE_CPU_TEST])[0], progress
            )
            other = root / "other/glt-test-suite/test_progress.json"
            other.parent.mkdir(parents=True)
            other.write_text(json.dumps(progress_for([runner.LATE_CPU_TEST])), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                runner.changed_progress({}, root, 0, [runner.LATE_CPU_TEST])

    def test_run_phase_collects_artifacts_without_hardware_pass_claim(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            session = root / "session"
            output = root / "output"

            def fake_run(command, **_kwargs):
                progress = session / "glt-test-suite/test_progress.json"
                progress.parent.mkdir(parents=True, exist_ok=True)
                progress.write_text(
                    json.dumps(progress_for([runner.LATE_CPU_TEST])), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    mock.patch.object(runner.fcntl, "flock") as lock:
                code, report = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=output, session_root=session,
                    preflight_report={"late_cpu_ready": True, "i2c_ready": False},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            lock.assert_called_once()
            self.assertEqual(lock.call_args.args[1], runner.fcntl.LOCK_EX)
            self.assertEqual(code, 0)
            self.assertEqual(report["execution_status"], "PASS")
            self.assertTrue(report["hardware_execution_attempted"])
            self.assertFalse(report["hardware_verified"])
            self.assertTrue((output / "run-report.json").is_file())

    def test_failed_command_without_progress_still_writes_failure_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def fake_run(command, **_kwargs):
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="failed")

            with mock.patch.object(runner.os, "geteuid", return_value=0):
                code, report = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            self.assertEqual(report["execution_status"], "FAIL")
            self.assertEqual(report["coverage_status"], "UNKNOWN")

    def test_missing_i2c_is_inconclusive_and_not_executed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = []

            def fake_run(command, **_kwargs):
                calls.append(command)
                session = root / "session" / f"session-{len(calls)}" / "glt-test-suite"
                session.mkdir(parents=True)
                if len(calls) == 1:
                    progress = progress_for(runner.progress_test_ids(runner.NATIVE_STANDARD))
                else:
                    progress = progress_for([runner.EXTERNAL_STANDARD[0]])
                (session / "test_progress.json").write_text(
                    json.dumps(progress), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0):
                code, report = runner.run_phase(
                    "standard", execute=True, output=root / "output",
                    session_root=root / "session",
                    preflight_report={"standard_ready": True, "i2c_ready": False},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 4)
            self.assertEqual(report["execution_status"], "INCONCLUSIVE")
            self.assertEqual(len(calls), 2)
            self.assertNotIn(runner.I2C_EXTERNAL_TEST, calls[1])

    def test_timeout_terminates_process_group(self):
        start = time.monotonic()
        result = runner.run_process(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            timeout=0.05,
        )
        self.assertEqual(result.returncode, 124)
        self.assertLess(time.monotonic() - start, 10)

    def test_stale_or_mismatched_progress_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "session/glt-test-suite/test_progress.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(progress_for([runner.LATE_CPU_TEST])), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "current progress"):
                runner.changed_progress(
                    {}, root, time.time_ns() + 10_000_000_000,
                    [runner.LATE_CPU_TEST],
                )
            with self.assertRaisesRegex(RuntimeError, "current command test IDs"):
                runner.changed_progress(
                    {}, root, 0, [runner.NMI_PERF_TEST],
                )

    def valid_host_preflight(self, host_root):
        return {
            "schema_version": 1,
            "root": "/",
            "generated_at_ns": time.time_ns(),
            "product_serial": "board-1",
            "dut_id": "board-1",
            "dut_identity_source": "dmi_product_serial",
            "kernel_release": os.uname().release,
            "standard_ready": True,
            "late_cpu_ready": True,
            "nmi_perf_ready": True,
            "nmi_hardlockup_ready": True,
            "i2c_ready": True,
            "i2c_targets": [{"bus": 1, "address": 80, "register": 0}],
            "i2c_targets_hash": runner.i2c_targets_hash("1:0x50:0x00"),
        }

    def test_preflight_identity_freshness_and_i2c_hash_are_enforced(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "sys/class/dmi/id").mkdir(parents=True)
            (root / "sys/class/dmi/id/product_serial").write_text(
                "board-1\n", encoding="utf-8"
            )
            firmware = root / "sys/bus/i2c/devices/i2c-1/firmware_node"
            firmware.mkdir(parents=True)
            (firmware / "hid").write_text("NVDA2017:00\n", encoding="utf-8")
            report = self.valid_host_preflight(root)
            env = {"TEGRA410_I2C_READ_TARGETS": "1:0x50:0x00"}
            targets = runner.validate_preflight(report, root, env)
            self.assertEqual(targets[0]["address"], 80)

            stale = dict(report, generated_at_ns=time.time_ns() - 20 * 60 * 1_000_000_000)
            with self.assertRaisesRegex(ValueError, "stale"):
                runner.validate_preflight(stale, root, env)
            wrong_identity = dict(report, dut_id="other-board")
            with self.assertRaisesRegex(ValueError, "identity"):
                runner.validate_preflight(wrong_identity, root, env)
            wrong_source = dict(report, dut_identity_source="operator_file")
            with self.assertRaisesRegex(ValueError, "identity source"):
                runner.validate_preflight(wrong_source, root, env)
            wrong_raw_dmi = dict(report, product_serial="other-board")
            with self.assertRaisesRegex(ValueError, "raw DMI"):
                runner.validate_preflight(wrong_raw_dmi, root, env)
            wrong_root = dict(report, root="/tmp/fixture")
            with self.assertRaisesRegex(ValueError, "running DUT root"):
                runner.validate_preflight(wrong_root, root, env)
            wrong_release = dict(report, kernel_release="other-release")
            with self.assertRaisesRegex(ValueError, "kernel release"):
                runner.validate_preflight(wrong_release, root, env)
            changed = dict(report, i2c_targets_hash="0" * 64)
            with self.assertRaisesRegex(ValueError, "changed after preflight"):
                runner.validate_preflight(changed, root, env)

    def test_operator_dut_id_is_enforced_during_lock_time_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "sys/class/dmi/id").mkdir(parents=True)
            (root / "sys/class/dmi/id/product_serial").write_text("", encoding="utf-8")
            identity = root / "etc/greenlit/vera-dut-id"
            identity.parent.mkdir(parents=True)
            identity.write_text("vera-dut-001\n", encoding="utf-8")
            firmware = root / "sys/bus/i2c/devices/i2c-1/firmware_node"
            firmware.mkdir(parents=True)
            (firmware / "hid").write_text("NVDA2017:00\n", encoding="utf-8")
            report = dict(
                self.valid_host_preflight(root), product_serial="",
                dut_id="vera-dut-001", dut_identity_source="operator_file",
            )
            env = {"TEGRA410_I2C_READ_TARGETS": "1:0x50:0x00"}
            with mock.patch.object(runner, "validate_root_owned_identity_path"):
                self.assertEqual(
                    runner.validate_preflight(report, root, env)[0]["address"], 80
                )
                identity.write_text("vera-dut-002\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "effective DUT ID"):
                    runner.validate_preflight(report, root, env)
                identity.write_text("invalid id", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Operator-assigned DUT ID"):
                    runner.validate_preflight(report, root, env)

    def test_operator_identity_path_security_branches(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "sys/class/dmi/id").mkdir(parents=True)
            (root / "sys/class/dmi/id/product_serial").write_text("", encoding="utf-8")
            identity = root / "etc/greenlit/vera-dut-id"
            identity.parent.mkdir(parents=True)
            identity.write_text("vera-dut-001\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "not root-owned"):
                runner.resolve_dut_identity(root)
            for mode, message in (
                (stat.S_IFREG | 0o666, "group/world-writable"),
                (stat.S_IFLNK | 0o777, "symlink"),
            ):
                with self.subTest(mode=mode):
                    metadata = mock.Mock(st_uid=0, st_mode=mode)
                    with mock.patch.object(Path, "lstat", return_value=metadata):
                        with self.assertRaisesRegex(ValueError, message):
                            runner.validate_root_owned_identity_path(identity)

    def test_validation_runs_after_lock_and_stale_preflight_stops_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            events = []

            def fake_lock(_fd, _operation):
                events.append("lock")

            def fake_validate(_report, _root, _env):
                events.append("validate")
                return []

            def fake_run(command, **_kwargs):
                progress = root / "session/glt-test-suite/test_progress.json"
                progress.parent.mkdir(parents=True, exist_ok=True)
                progress.write_text(
                    json.dumps(progress_for([runner.LATE_CPU_TEST])), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    mock.patch.object(runner.fcntl, "flock", side_effect=fake_lock), \
                    mock.patch.object(runner, "validate_preflight", side_effect=fake_validate):
                code, _ = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True, "i2c_ready": False},
                    runner=fake_run, lock_path=root / "lock", validate_host=True,
                )
            self.assertEqual(code, 0)
            self.assertEqual(events[:2], ["lock", "validate"])

            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    mock.patch.object(runner, "validate_preflight", side_effect=ValueError("stale")):
                with self.assertRaisesRegex(ValueError, "stale"):
                    runner.run_phase(
                        "late-cpu", execute=True, allow_disruptive=True,
                        output=root / "output-stale", session_root=root / "session",
                        preflight_report={"late_cpu_ready": True},
                        runner=fake_run, lock_path=root / "lock", validate_host=True,
                    )

    def test_preflight_collector_also_runs_after_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            events = []

            def collect(**_kwargs):
                events.append("collect")
                return {"late_cpu_ready": True, "i2c_ready": False}

            def fake_run(command, **_kwargs):
                events.append("run")
                progress = root / "session/glt-test-suite/test_progress.json"
                progress.parent.mkdir(parents=True, exist_ok=True)
                progress.write_text(
                    json.dumps(progress_for([runner.LATE_CPU_TEST])), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    mock.patch.object(runner.fcntl, "flock", side_effect=lambda *_: events.append("lock")):
                code, _ = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                    preflight_collector=collect,
                )
            self.assertEqual(code, 0)
            self.assertEqual(events[:3], ["lock", "collect", "run"])

    def test_timeout_handles_lookup_errors_and_sigkill_timeout(self):
        process = mock.Mock()
        process.pid = 12345
        process.communicate.side_effect = [
            subprocess.TimeoutExpired("cmd", 0.01, output=b"partial", stderr=b"error"),
            subprocess.TimeoutExpired("cmd", 5, output=b"partial", stderr=b"error"),
            subprocess.TimeoutExpired("cmd", 5, output=b"partial", stderr=b"error"),
        ]
        process.wait.side_effect = subprocess.TimeoutExpired("cmd", 1)
        with mock.patch.object(runner.subprocess, "Popen", return_value=process), \
                mock.patch.object(runner.os, "killpg", side_effect=ProcessLookupError):
            result = runner.run_process(["cmd"], timeout=0.01)
        self.assertEqual(result.returncode, 124)
        self.assertEqual(result.stdout, "partial")
        self.assertEqual(result.stderr, "error")
        process.stdout.close.assert_called_once()
        process.stderr.close.assert_called_once()

    def test_sigterm_ignoring_child_is_killed(self):
        start = time.monotonic()
        result = runner.run_process(
            [sys.executable, "-c",
             "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"],
            timeout=0.05,
        )
        self.assertEqual(result.returncode, 124)
        self.assertLess(time.monotonic() - start, 10)

    def test_evaluation_failure_still_writes_failure_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def fake_run(command, **_kwargs):
                progress = root / "session/glt-test-suite/test_progress.json"
                progress.parent.mkdir(parents=True, exist_ok=True)
                progress.write_text(
                    json.dumps(progress_for([runner.LATE_CPU_TEST])), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    mock.patch.object(runner.greenlit_coverage, "load_contract",
                                      side_effect=ValueError("broken contract")):
                code, report = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            self.assertEqual(report["coverage_status"], "UNKNOWN")
            self.assertTrue((root / "output/run-report.json").is_file())

    def test_documented_commands_include_glt_and_exported_i2c_targets(self):
        root = Path(__file__).resolve().parents[2]
        readme = (root / "supplier/README.md").read_text(encoding="utf-8")
        env_example = (root / "supplier/manifests/i2c-targets.env.example").read_text(
            encoding="utf-8"
        )
        self.assertIn("export TEGRA410_I2C_READ_TARGETS", env_example)
        self.assertIn("--glt /opt/vera-supplier/venv/bin/glt-test-suite", readme)
        self.assertIn("重新生成 preflight", readme)

    def test_namespace_path_is_not_accepted_as_i2c_hid(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "sys/class/dmi/id").mkdir(parents=True)
            (root / "sys/class/dmi/id/product_serial").write_text(
                "board-1\n", encoding="utf-8"
            )
            firmware = root / "sys/bus/i2c/devices/i2c-1/firmware_node"
            firmware.mkdir(parents=True)
            (firmware / "path").write_text("\\_SB_.I2C0\n", encoding="utf-8")
            report = self.valid_host_preflight(root)
            with self.assertRaisesRegex(ValueError, "not a detected Tegra410 bus"):
                runner.validate_preflight(
                    report, root, {"TEGRA410_I2C_READ_TARGETS": "1:0x50:0x00"}
                )
            (firmware / "hid").write_text("NVDA2017\n", encoding="utf-8")
            self.assertEqual(runner.discover_i2c_buses(root), [1])

    def test_keyboard_interrupt_kills_group_and_returns_recovery_status(self):
        process = mock.Mock()
        process.pid = 23456
        process.communicate.side_effect = [
            KeyboardInterrupt(),
            ("partial stdout", "partial stderr"),
        ]
        with mock.patch.object(runner.subprocess, "Popen", return_value=process), \
                mock.patch.object(runner.os, "killpg") as killpg:
            result = runner.run_process(["cmd"], timeout=60)
        self.assertEqual(result.returncode, 130)
        self.assertEqual(result.stdout, "partial stdout")
        self.assertEqual(result.stderr, "partial stderr")
        killpg.assert_called_once_with(process.pid, runner.signal.SIGTERM)

    def test_missing_or_invalid_preflight_file_returns_runner_error(self):
        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / "missing.json"
            self.assertEqual(runner.main(["late-cpu", "--preflight", str(missing)]), 2)
            missing.write_text("not-json", encoding="utf-8")
            self.assertEqual(runner.main(["late-cpu", "--preflight", str(missing)]), 2)

    def test_second_interrupt_during_cleanup_still_kills_group(self):
        process = mock.Mock()
        process.pid = 34567
        process.communicate.side_effect = [
            KeyboardInterrupt(),
            KeyboardInterrupt(),
            subprocess.TimeoutExpired("cmd", 5, output=b"partial", stderr=b"error"),
        ]
        with mock.patch.object(runner.subprocess, "Popen", return_value=process), \
                mock.patch.object(runner.os, "killpg") as killpg:
            result = runner.run_process(["cmd"], timeout=60)
        self.assertEqual(result.returncode, 130)
        self.assertEqual(killpg.call_args_list[-1].args[1], runner.signal.SIGKILL)

    def test_recovery_error_preserves_original_timeout_and_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def fake_run(command, **_kwargs):
                return subprocess.CompletedProcess(command, 124, stdout="timeout", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    mock.patch.object(runner, "recovery_state", side_effect=OSError("sysfs failed")):
                code, report = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            command = report["commands"][0]
            self.assertEqual(command["runner_exit"], 124)
            self.assertTrue(command["recovery_required"])
            self.assertIn("sysfs failed", command["recovery_error"])
            self.assertTrue((root / "output/run-report.json").is_file())

    def test_main_binds_selected_environment_into_lock_time_preflight(self):
        with mock.patch.object(
                runner, "run_phase", return_value=(0, {"execution_status": "PASS"})
        ) as phase, mock.patch("sys.stdout", new_callable=io.StringIO):
            code = runner.main([
                "nmi-perf", "--execute", "--allow-disruptive",
                "--glt", "/opt/vera/bin/glt-test-suite",
                "--glt-python", "/opt/vera/bin/python3",
                "--ext-dir", "/opt/vera/external",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(phase.call_args.kwargs["glt"], "/opt/vera/bin/glt-test-suite")
        collector = phase.call_args.kwargs["preflight_collector"]
        self.assertEqual(collector.keywords["glt"], "/opt/vera/bin/glt-test-suite")
        self.assertEqual(collector.keywords["glt_python"], "/opt/vera/bin/python3")
        self.assertEqual(collector.keywords["ext_dir"], "/opt/vera/external")

    def test_direct_script_dry_run_entrypoint(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            ["python3", "supplier/run_vera_tests.py", "late-cpu"],
            cwd=root, check=False, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DRY_RUN", result.stdout)

    def test_non_object_preflight_json_returns_runner_error(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "preflight.json"
            path.write_text("[]", encoding="utf-8")
            self.assertEqual(runner.main(["late-cpu", "--preflight", str(path)]), 2)
            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    self.assertRaisesRegex(ValueError, "must be an object"):
                runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    preflight_report=[],
                )

    def test_timeout_and_progress_copy_failure_preserve_original_result(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def fake_run(command, **_kwargs):
                progress = root / "session/glt-test-suite/test_progress.json"
                progress.parent.mkdir(parents=True, exist_ok=True)
                progress.write_text(
                    json.dumps(progress_for([runner.LATE_CPU_TEST])), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 124, stdout="timeout", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    mock.patch.object(runner.shutil, "copyfile", side_effect=OSError("copy failed")):
                code, report = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            command = report["commands"][0]
            self.assertEqual(command["runner_exit"], 124)
            self.assertTrue(command["recovery_required"])
            self.assertTrue((root / "output/run-report.json").is_file())

    def test_timeout_and_stdout_write_failure_preserves_result(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def fake_run(command, **_kwargs):
                progress = root / "session/glt-test-suite/test_progress.json"
                progress.parent.mkdir(parents=True, exist_ok=True)
                progress.write_text(
                    json.dumps(progress_for([runner.LATE_CPU_TEST])), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 124, stdout="timeout", stderr="")

            original_write = Path.write_text

            def flaky_write(path, *args, **kwargs):
                if path.name == "command-0.stdout":
                    raise OSError("stdout write failed")
                return original_write(path, *args, **kwargs)

            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    mock.patch.object(Path, "write_text", autospec=True, side_effect=flaky_write):
                code, report = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            command = report["commands"][0]
            self.assertEqual(command["runner_exit"], 124)
            self.assertTrue(command["recovery_required"])
            self.assertTrue((root / "output/run-report.json").is_file())

    def test_failed_with_zero_exit_records_recovery_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def fake_run(command, **_kwargs):
                progress = progress_for([runner.LATE_CPU_TEST], result="FAILED")
                session = root / "session/glt-test-suite"
                session.mkdir(parents=True, exist_ok=True)
                (session / "test_progress.json").write_text(
                    json.dumps(progress), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0):
                code, report = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            command = report["commands"][0]
            self.assertEqual(command["runner_exit"], 0)
            self.assertTrue(command["recovery_required"])
            self.assertIn("cpu_online", command["recovery_state"])

    def test_failed_zero_exit_and_copy_failure_keeps_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def fake_run(command, **_kwargs):
                progress = progress_for([runner.LATE_CPU_TEST], result="FAILED")
                session = root / "session/glt-test-suite"
                session.mkdir(parents=True, exist_ok=True)
                (session / "test_progress.json").write_text(
                    json.dumps(progress), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0), \
                    mock.patch.object(runner.shutil, "copyfile", side_effect=OSError("copy failed")):
                code, report = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            command = report["commands"][0]
            self.assertEqual(command["runner_exit"], 0)
            self.assertTrue(command["recovery_required"])
            self.assertIn("cpu_online", command["recovery_state"])

    def test_second_missing_progress_preserves_first_results(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = []

            def fake_run(command, **_kwargs):
                calls.append(command)
                if len(calls) == 2:
                    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
                progress = progress_for(runner.progress_test_ids(runner.NATIVE_STANDARD))
                session = root / "session/session-1/glt-test-suite"
                session.mkdir(parents=True)
                (session / "test_progress.json").write_text(
                    json.dumps(progress), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0):
                code, report = runner.run_phase(
                    "standard", execute=True, output=root / "output",
                    session_root=root / "session",
                    preflight_report={"standard_ready": True, "i2c_ready": False},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            self.assertEqual(report["execution_status"], "FAIL")
            self.assertTrue(report["test_results"])
            self.assertTrue(report["coverage_evaluations"])

    def test_native_failed_stops_external_and_is_in_every_evaluation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = []

            def fake_run(command, **_kwargs):
                calls.append(command)
                progress = progress_for(runner.progress_test_ids(runner.NATIVE_STANDARD))
                first = runner.NATIVE_STANDARD[0].split(":", 1)[1]
                progress[1][first]["Result"] = "FAILED"
                session = root / "session/session-1/glt-test-suite"
                session.mkdir(parents=True)
                (session / "test_progress.json").write_text(
                    json.dumps(progress), encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0):
                code, report = runner.run_phase(
                    "standard", execute=True, output=root / "output",
                    session_root=root / "session",
                    preflight_report={"standard_ready": True, "i2c_ready": False},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            self.assertEqual(len(calls), 1)
            self.assertEqual(report["execution_status"], "FAIL")
            self.assertTrue(report["coverage_evaluations"])

    def test_missing_progress_writes_machine_readable_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def fake_run(command, **_kwargs):
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with mock.patch.object(runner.os, "geteuid", return_value=0):
                code, report = runner.run_phase(
                    "late-cpu", execute=True, allow_disruptive=True,
                    output=root / "output", session_root=root / "session",
                    preflight_report={"late_cpu_ready": True},
                    runner=fake_run, lock_path=root / "lock", validate_host=False,
                )
            self.assertEqual(code, 1)
            self.assertEqual(report["coverage_status"], "UNKNOWN")
            self.assertTrue((root / "output/run-report.json").is_file())


if __name__ == "__main__":
    unittest.main()
