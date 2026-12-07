"""Offline tests for the read-only supplier preflight."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from supplier import preflight

VALID_CONFIG = """
CONFIG_ARM64_PSEUDO_NMI=y
CONFIG_ARM_SDE_INTERFACE=y
CONFIG_SDEI_WATCHDOG=y
CONFIG_HARDLOCKUP_DETECTOR=y
CONFIG_HARDLOCKUP_DETECTOR_PERF=y
CONFIG_ARM_SDEI_NMI=y
CONFIG_MEMCPY_KUNIT_TEST=m
"""
PSEUDO_LOG = (
    "Pseudo-NMIs enabled using forced ICC_PMR_EL1 synchronisation\n"
    "NMI watchdog: Enabled. Permanently consumes one hw-PMU counter.\n"
)


class SupplierPreflightTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.write("boot/config-test", VALID_CONFIG)
        self.write("proc/cmdline", "irqchip.gicv3_pseudo_nmi=1 disable_sdei_nmi_watchdog\n")
        self.write("proc/cpuinfo", "CPU implementer : 0x4e\nCPU part : 0x010\n")
        self.write("proc/sys/kernel/nmi_watchdog", "0\n")
        self.write("proc/sys/kernel/hardlockup_panic", "0\n")
        self.write("proc/sys/kernel/watchdog_thresh", "10\n")
        self.write("sys/class/dmi/id/product_serial", "board-1\n")
        self.write("sys/devices/system/cpu/present", "0-2\n")
        self.write("sys/devices/system/cpu/online", "0,2\n")
        self.write("sys/devices/system/cpu/cpu1/online", "0\n")
        self.write(
            "sys/devices/system/cpu/cpu1/regs/identification/midr_el1",
            "0x4e000100\n",
        )
        self.write("sys/bus/i2c/devices/i2c-1/firmware_node/hid", "NVDA2017:00\n")
        (self.root / "lib/modules/test/build").mkdir(parents=True)
        (self.root / "usr/share/greenlit/confs.d").mkdir(parents=True)
        self.write_manifest("vera-nmi-perf.json", "pmu_pseudo_nmi", 1000)
        self.write_manifest("vera-nmi-watchdog.json", "pmu_pseudo_nmi", 25000)

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def write_manifest(self, name, backend, maximum, dut_id="board-1"):
        self.write(
            f"etc/greenlit/{name}",
            json.dumps({
                "dut_id": dut_id,
                "recovery": "ready",
                "backend": backend,
                "cpu": 2,
                "max_irqoff_ms": maximum,
            }),
        )

    def collect(self, **changes):
        env = changes.pop("env", {"TEGRA410_I2C_READ_TARGETS": "1:0x50:0x00"})
        return preflight.collect_preflight(
            self.root, kernel_release="test",
            kernel_log=changes.pop("kernel_log", PSEUDO_LOG),
            command_checker=changes.pop("command_checker", lambda _name: "/fake/tool"),
            glt_checker=changes.pop(
                "glt_checker", lambda **_kwargs: {"ready": True, "error": ""}
            ),
            env=env, **changes,
        )

    def test_ready_for_standard_late_cpu_perf_and_i2c(self):
        report = self.collect()
        self.assertTrue(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertTrue(report["nmi_perf_ready"])
        self.assertTrue(report["i2c_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])
        self.assertFalse(report["hardware_verified"])

    def test_preflight_records_root_timestamp_and_i2c_authorization(self):
        report = self.collect()
        self.assertEqual(report["root"], str(self.root))
        self.assertGreater(report["generated_at_ns"], 0)
        self.assertEqual(report["dut_id"], "board-1")
        self.assertEqual(report["dut_identity_source"], "dmi_product_serial")
        self.assertEqual(report["product_serial"], "board-1")
        self.assertEqual(report["i2c_targets"][0]["address"], 80)
        self.assertEqual(
            report["i2c_targets_hash"],
            preflight.run_vera_tests.i2c_targets_hash("1:0x50:0x00"),
        )

    def test_panic_blocks_only_nmi_not_standard_or_late_cpu(self):
        self.write("proc/sys/kernel/hardlockup_panic", "1\n")
        report = self.collect()
        self.assertTrue(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])

    def test_nonpositive_watchdog_threshold_blocks_only_nmi(self):
        self.write("proc/sys/kernel/watchdog_thresh", "0\n")
        report = self.collect()
        self.assertTrue(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])

    def test_missing_nmi_sysctls_only_block_nmi(self):
        (self.root / "proc/sys/kernel/watchdog_thresh").unlink()
        report = self.collect()
        self.assertTrue(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])

    def test_glt_probe_uses_selected_venv_python(self):
        calls = []

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            return subprocess.CompletedProcess(
                command, 0, stdout=json.dumps({
                    "python_version": [3, 11, 0],
                    "modules": {"greenlit": "", "modules": "", "packaging": "", "yaml": ""},
                    "missing_payloads": [],
                }), stderr="",
            )

        report = preflight.probe_glt_environment(
            glt="/opt/vera/bin/glt-test-suite",
            command_checker=lambda name: name,
            runner=runner,
        )
        self.assertTrue(report["ready"])
        self.assertEqual(report["python"], "/opt/vera/bin/python")
        self.assertEqual(calls[0][0][:2], ["/opt/vera/bin/python", "-c"])

    def test_glt_probe_rejects_missing_python_dependency(self):
        completed = subprocess.CompletedProcess(
            ["python"], 0, stdout=json.dumps({
                "python_version": [3, 11, 0],
                "modules": {
                    "greenlit": "", "modules": "",
                    "packaging": "", "yaml": "No module named yaml",
                },
                "missing_payloads": [],
            }), stderr="",
        )
        report = preflight.probe_glt_environment(
            command_checker=lambda name: name,
            runner=lambda *_args, **_kwargs: completed,
        )
        self.assertFalse(report["ready"])
        self.assertIn("yaml", report["error"])
        self.assertIn("yaml", report["module_errors"])

    def test_glt_probe_rejects_old_python_and_invalid_output(self):
        cases = (
            (json.dumps({
                "python_version": [3, 9, 0],
                "modules": {"greenlit": "", "modules": "", "packaging": "", "yaml": ""},
                    "missing_payloads": [],
            }), "Python 3.10"),
            ("not-json", "invalid JSON"),
        )
        for stdout, message in cases:
            with self.subTest(message=message):
                completed = subprocess.CompletedProcess(
                    ["python"], 0, stdout=stdout, stderr="",
                )
                report = preflight.probe_glt_environment(
                    command_checker=lambda name: name,
                    runner=lambda *_args, **_kwargs: completed,
                )
                self.assertFalse(report["ready"])
                self.assertIn(message, report["error"])

    def test_glt_probe_rejects_missing_native_payload(self):
        completed = subprocess.CompletedProcess(
            ["python"], 0, stdout=json.dumps({
                "python_version": [3, 11, 0],
                "modules": {
                    "greenlit": "", "modules": "", "packaging": "", "yaml": "",
                },
                "missing_payloads": ["arm64/bbml2_capability/Makefile"],
            }), stderr="",
        )
        report = preflight.probe_glt_environment(
            command_checker=lambda name: name,
            runner=lambda *_args, **_kwargs: completed,
        )
        self.assertFalse(report["ready"])
        self.assertIn("bbml2_capability/Makefile", report["error"])

    def test_glt_probe_requires_executable(self):
        report = preflight.probe_glt_environment(command_checker=lambda _name: None)
        self.assertFalse(report["ready"])
        self.assertIn("executable is missing", report["error"])

    def test_root_probe_rejects_unsafe_venv_before_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            glt = root / "bin/glt-test-suite"
            python = root / "bin/python"
            glt.parent.mkdir()
            glt.write_text("", encoding="utf-8")
            python.write_text("", encoding="utf-8")
            glt.chmod(0o755)
            python.chmod(0o755)
            runner = unittest.mock.Mock()
            with unittest.mock.patch.object(preflight.os, "geteuid", return_value=0):
                report = preflight.probe_glt_environment(
                    glt=str(glt), glt_python=str(python),
                    command_checker=lambda name: name, runner=runner,
                )
            self.assertFalse(report["ready"])
            self.assertIn("Root execution path", report["error"])
            runner.assert_not_called()

    def test_unready_glt_environment_blocks_every_phase(self):
        report = self.collect(
            glt_checker=lambda **_kwargs: {"ready": False, "error": "missing yaml"}
        )
        self.assertFalse(report["standard_ready"])
        self.assertFalse(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])
        self.assertIn("missing yaml", " ".join(report["blockers"]))

    def test_direct_script_preflight_entrypoint(self):
        self.write("boot.log", PSEUDO_LOG)
        self.write("bin/glt-test-suite", "#!/bin/sh\nexit 0\n")
        self.write(
            "bin/python",
            "#!/bin/sh\nprintf '%s\\n' "
            "'{\"python_version\":[3,11,0],\"modules\":"
            "{\"greenlit\":\"\",\"modules\":\"\",\"packaging\":\"\",\"yaml\":\"\"},"
            "\"missing_payloads\":[]}'\n",
        )
        (self.root / "bin/glt-test-suite").chmod(0o755)
        (self.root / "bin/python").chmod(0o755)
        commands = set(
            preflight.STANDARD_COMMANDS + preflight.I2C_COMMANDS
            + ("modprobe", "gpioinfo", "udevadm", "ipmitool")
        )
        commands.update(preflight.BUILD_TOOLS)
        for name in commands:
            self.write(f"bin/{name}", "#!/bin/sh\nexit 0\n")
            (self.root / "bin" / name).chmod(0o755)
        env = dict(os.environ)
        env["PATH"] = str(self.root / "bin")
        result = subprocess.run(
            [sys.executable, "supplier/preflight.py", "--root", str(self.root),
             "--kernel-release", "test", "--log", str(self.root / "boot.log"),
             "--glt", str(self.root / "bin/glt-test-suite"),
             "--glt-python", str(self.root / "bin/python")],
            cwd=Path(__file__).resolve().parents[2], check=False,
            capture_output=True, text=True, timeout=10, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["standard_ready"])
        self.assertTrue(report["glt_environment"]["ready"])

    def test_missing_product_serial_blocks_standard_and_late_cpu(self):
        (self.root / "sys/class/dmi/id/product_serial").unlink()
        self.write("etc/greenlit/vera-dut-id", "vera-dut-001")
        report = self.collect()
        self.assertFalse(report["standard_ready"])
        self.assertFalse(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])
        self.assertIn("DMI product_serial is absent", " ".join(report["blockers"]))

    def test_operator_dut_id_fallback_keeps_dmi_value_separate(self):
        self.write("sys/class/dmi/id/product_serial", "")
        self.write("etc/greenlit/vera-dut-id", "vera-dut-001\n")
        self.write_manifest("vera-nmi-perf.json", "pmu_pseudo_nmi", 1000, "vera-dut-001")
        self.write_manifest("vera-nmi-watchdog.json", "pmu_pseudo_nmi", 25000, "vera-dut-001")
        with unittest.mock.patch.object(
                preflight.run_vera_tests, "validate_root_owned_identity_path"):
            report = self.collect()
        self.assertTrue(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertTrue(report["nmi_perf_ready"])
        self.assertEqual(report["product_serial"], "")
        self.assertEqual(report["dut_id"], "vera-dut-001")
        self.assertEqual(report["dut_identity_source"], "operator_file")

    def test_operator_dut_id_syntax_is_strict(self):
        self.write("sys/class/dmi/id/product_serial", "")
        for dut_id in ("", " bad", "-bad", ".bad", "bad id", "bad/id", "a" * 129):
            with self.subTest(dut_id=dut_id):
                self.write("etc/greenlit/vera-dut-id", dut_id)
                with unittest.mock.patch.object(
                        preflight.run_vera_tests, "validate_root_owned_identity_path"):
                    report = self.collect()
                self.assertFalse(report["standard_ready"])
                blockers = " ".join(report["blockers"])
                self.assertIn("Operator-assigned DUT ID", blockers)
                self.assertNotIn("is absent", blockers)

    def test_operator_dut_id_manifest_mismatch_blocks_nmi_only(self):
        self.write("sys/class/dmi/id/product_serial", "")
        self.write("etc/greenlit/vera-dut-id", "vera-dut-001")
        with unittest.mock.patch.object(
                preflight.run_vera_tests, "validate_root_owned_identity_path"):
            report = self.collect()
        self.assertTrue(report["standard_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertIn("effective DUT ID", report["nmi_perf_reason"])

    def test_dmi_product_serial_takes_precedence_over_operator_id(self):
        self.write("etc/greenlit/vera-dut-id", "vera-dut-001")
        report = self.collect()
        self.assertEqual(report["dut_id"], "board-1")
        self.assertEqual(report["dut_identity_source"], "dmi_product_serial")

    def test_unreadable_product_serial_is_a_blocker(self):
        original_read = Path.read_text

        def deny_serial(path, *args, **kwargs):
            if path.name == "product_serial":
                raise PermissionError("permission denied")
            return original_read(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "read_text", autospec=True, side_effect=deny_serial):
            report = self.collect()
        self.assertFalse(report["standard_ready"])
        self.assertIn("Cannot read DMI product_serial", report["blockers"][0])

    def test_missing_headers_blocks_every_phase(self):
        (self.root / "lib/modules/test/build").rmdir()
        report = self.collect()
        self.assertFalse(report["standard_ready"])
        self.assertFalse(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])

    def test_missing_core_command_blocks_every_phase(self):
        missing = preflight.CORE_COMMANDS[0]
        report = self.collect(
            command_checker=lambda name: None if name == missing else "/fake/tool"
        )
        self.assertFalse(report["standard_ready"])
        self.assertFalse(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])
        self.assertIn(missing, report["missing_commands"])
        self.assertIn(missing, " ".join(report["blockers"]))

    def test_missing_runtime_config_blocks_every_phase(self):
        (self.root / "usr/share/greenlit/confs.d").rmdir()
        report = self.collect()
        self.assertFalse(report["standard_ready"])
        self.assertFalse(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])
        self.assertIn("confs.d", " ".join(report["blockers"]))

    def test_secure_boot_requires_signing_environment(self):
        variable = self.root / (
            "sys/firmware/efi/efivars/"
            "SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
        )
        variable.parent.mkdir(parents=True)
        variable.write_bytes(b"\x00\x00\x00\x00\x01")
        checker = lambda name: None if name == "sign-file" else "/fake/tool"
        report = self.collect(command_checker=checker)
        self.assertFalse(report["standard_ready"])
        self.assertFalse(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertIn("MOK.priv", " ".join(report["blockers"]))
        self.assertIn("sign-file", " ".join(report["blockers"]))
        self.write("var/lib/shim-signed/mok/MOK.priv", "test-key")
        self.write("var/lib/shim-signed/mok/MOK.der", "test-cert")
        self.write("usr/local/bin/sign-file", "#!/bin/sh\nexit 0\n")
        (self.root / "usr/local/bin/sign-file").chmod(0o755)
        report = self.collect(command_checker=checker)
        self.assertTrue(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertTrue(report["nmi_perf_ready"])

    def test_standard_only_command_does_not_block_other_phases(self):
        report = self.collect(
            command_checker=lambda name: None if name == "stress-ng" else "/fake/tool"
        )
        self.assertFalse(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertTrue(report["nmi_perf_ready"])
        self.assertIn("stress-ng", " ".join(report["phase_blockers"]["standard"]))
        self.assertFalse(report["phase_blockers"]["nmi-perf"])

    def test_clang_only_does_not_satisfy_default_gnu_build(self):
        report = self.collect(
            command_checker=lambda name: None if name in ("gcc", "ld") else "/fake/tool"
        )
        self.assertFalse(report["standard_ready"])
        self.assertFalse(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertIn("gcc", report["missing_commands"])
        self.assertIn("ld", report["missing_commands"])

    def test_modprobe_is_required_only_for_modular_memcpy_kunit(self):
        checker = lambda name: None if name == "modprobe" else "/fake/tool"
        report = self.collect(command_checker=checker)
        self.assertFalse(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.write(
            "boot/config-test",
            VALID_CONFIG.replace("CONFIG_MEMCPY_KUNIT_TEST=m", "CONFIG_MEMCPY_KUNIT_TEST=y"),
        )
        report = self.collect(command_checker=checker)
        self.assertTrue(report["standard_ready"])

    def test_ipmi_topology_tool_is_required_when_ipmi_device_exists(self):
        self.write("dev/ipmi0", "")
        report = self.collect(
            command_checker=lambda name: None if name == "udevadm" else "/fake/tool"
        )
        self.assertFalse(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertIn("udevadm", report["missing_commands"])
        self.assertNotIn("ipmitool", report["missing_commands"])

    def test_ipmitool_absence_does_not_block_non_tegra_ipmi_skip(self):
        self.write("dev/ipmi0", "")
        report = self.collect(
            command_checker=lambda name: None if name == "ipmitool" else "/fake/tool"
        )
        self.assertTrue(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertIn("ipmitool", " ".join(report["warnings"]))

    def test_missing_external_pmu_blocks_standard_only(self):
        report = self.collect(ext_dir=str(self.root / "missing-external"))
        self.assertFalse(report["standard_ready"])
        self.assertTrue(report["late_cpu_ready"])
        self.assertTrue(report["nmi_perf_ready"])
        self.assertFalse(report["external_tests"]["pmu_ready"])
        self.assertFalse(report["i2c_ready"])

    def test_external_tests_require_execute_bit(self):
        for relative in preflight.EXTERNAL_TEST_FILES.values():
            self.write(f"external/{relative}", "#!/bin/sh\nexit 0\n")
            (self.root / "external" / relative).chmod(0o644)
        report = preflight.probe_external_tests(self.root / "external")
        self.assertFalse(report["pmu_ready"])
        self.assertFalse(report["i2c_ready"])
        (self.root / "external/pmu/test_tegra410_pmu.sh").chmod(0o755)
        report = preflight.probe_external_tests(self.root / "external")
        self.assertTrue(report["pmu_ready"])
        self.assertFalse(report["i2c_ready"])

    def test_generic_x86_cpu_is_reported_as_not_vera(self):
        self.write("proc/cpuinfo", "vendor_id : GenuineIntel\nmodel name : AMD EPYC\n")
        with unittest.mock.patch.object(preflight.platform, "machine", return_value="x86_64"):
            report = self.collect()
        self.assertFalse(report["standard_ready"])
        self.assertEqual(report["nmi_backend"]["status"], "NOT_VERA")
        self.assertIn("x86_64", " ".join(report["blockers"]))
        self.assertIn("not NVIDIA Olympus", " ".join(report["blockers"]))

    def test_non_olympus_cpu_is_rejected(self):
        self.write("proc/cpuinfo", "CPU implementer : 0x41\nCPU part : 0x010\n")
        report = self.collect()
        self.assertFalse(report["standard_ready"])
        self.assertIn("not NVIDIA Olympus", report["blockers"][0])

    def test_no_offline_olympus_cpu_skips_late_cpu_only(self):
        self.write("sys/devices/system/cpu/cpu1/online", "1\n")
        self.write("sys/devices/system/cpu/online", "0-2\n")
        report = self.collect()
        self.assertTrue(report["standard_ready"])
        self.assertFalse(report["late_cpu_ready"])

    def test_empty_i2c_targets_do_not_block_other_standard_tests(self):
        report = self.collect(env={"TEGRA410_I2C_READ_TARGETS": ""})
        self.assertTrue(report["standard_ready"])
        self.assertFalse(report["i2c_ready"])

    def test_missing_i2c_commands_are_conditional_and_diagnosed(self):
        report = self.collect(
            command_checker=lambda name: None if name == "i2cget" else "/fake/tool"
        )
        self.assertTrue(report["standard_ready"])
        self.assertFalse(report["i2c_ready"])
        self.assertEqual(report["missing_i2c_commands"], ["i2cget"])
        self.assertIn("i2cget", report["i2c_reason"])

    def test_perf_requires_watchdog_zero(self):
        self.write("proc/sys/kernel/nmi_watchdog", "1\n")
        report = self.collect()
        self.assertFalse(report["nmi_perf_ready"])
        self.assertTrue(report["nmi_hardlockup_ready"])

    def test_perf_does_not_require_pmu_watchdog_enablement(self):
        report = self.collect(
            kernel_log="Pseudo-NMIs enabled using forced ICC_PMR_EL1 synchronisation\n"
        )
        self.assertTrue(report["nmi_perf_ready"])

    def test_sdei_hardlockup_backend(self):
        self.write("proc/cmdline", "irqchip.gicv3_pseudo_nmi=1\n")
        self.write("proc/sys/kernel/nmi_watchdog", "1\n")
        self.write_manifest("vera-nmi-watchdog.json", "sdei", 25000)
        report = self.collect(
            kernel_log="SDEI Watchdog registered successfully\n"
        )
        self.assertTrue(report["nmi_hardlockup_ready"])

    def test_hardlockup_duration_limit_blocks(self):
        self.write("proc/sys/kernel/nmi_watchdog", "1\n")
        self.write_manifest("vera-nmi-watchdog.json", "pmu_pseudo_nmi", 1000)
        report = self.collect()
        self.assertFalse(report["nmi_hardlockup_ready"])

    def test_manifest_identity_mismatch_blocks_nmi(self):
        self.write("sys/class/dmi/id/product_serial", "other-board\n")
        report = self.collect()
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])

    def test_missing_config_returns_blockers_without_execution(self):
        (self.root / "boot/config-test").unlink()
        report = self.collect()
        self.assertFalse(report["standard_ready"])
        self.assertTrue(report["blockers"])

    def test_cpu_mask_rejects_empty_and_reversed_ranges(self):
        for value in ("", "0,,1", "3-2"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    preflight.parse_cpu_mask(value)


if __name__ == "__main__":
    unittest.main()
