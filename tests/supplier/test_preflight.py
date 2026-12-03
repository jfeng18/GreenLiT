"""Offline tests for the read-only supplier preflight."""

import json
import subprocess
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
        self.write_manifest("vera-nmi-perf.json", "pmu_pseudo_nmi", 1000)
        self.write_manifest("vera-nmi-watchdog.json", "pmu_pseudo_nmi", 25000)

    def write(self, relative, content):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def write_manifest(self, name, backend, maximum):
        self.write(
            f"etc/greenlit/{name}",
            json.dumps({
                "dut_id": "board-1",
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

    def test_direct_script_preflight_entrypoint(self):
        self.write("boot.log", PSEUDO_LOG)
        result = subprocess.run(
            ["python3", "supplier/preflight.py", "--root", str(self.root),
             "--kernel-release", "test", "--log", str(self.root / "boot.log")],
            cwd=Path(__file__).resolve().parents[2], check=False,
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["standard_ready"])

    def test_missing_product_serial_blocks_standard_and_late_cpu(self):
        (self.root / "sys/class/dmi/id/product_serial").unlink()
        report = self.collect()
        self.assertFalse(report["standard_ready"])
        self.assertFalse(report["late_cpu_ready"])
        self.assertFalse(report["nmi_perf_ready"])
        self.assertFalse(report["nmi_hardlockup_ready"])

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
