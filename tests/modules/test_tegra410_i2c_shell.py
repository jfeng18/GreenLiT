"""Offline fake-tools tests for the Tegra410 external I2C script."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "external_tests/i2c/test_tegra410_i2c.sh"
)

FAKE_I2CDETECT = r'''#!/bin/bash
if [[ "$1" == "-l" ]]; then
    if [[ "${FAKE_I2CDETECT_LIST_FAIL:-0}" == "1" ]]; then
        echo "injected i2cdetect list failure" >&2
        exit 1
    fi
    if [[ "${FAKE_I2CDETECT_NO_BUS:-0}" == "1" ]]; then
        echo "i2c-7 i2c OTHER 7 I2C adapter"
    else
        echo "i2c-1 i2c NVDA2017:00 I2C adapter"
    fi
    exit 0
fi
if [[ "$1" == "-y" && "$2" == "-r" ]]; then
    if [[ "${FAKE_I2C_SCAN_FAIL:-0}" == "1" ]]; then
        echo "injected scan failure" >&2
        exit 1
    fi
    echo "     0  1  2  3  4  5  6  7  8  9  a  b  c  d  e  f"
    if [[ "${FAKE_I2C_EMPTY:-0}" != "1" ]]; then
        echo "00:          50              51                       "
    else
        echo "00: -- -- -- -- -- -- -- -- -- -- -- -- -- -- -- --"
    fi
    for row in 10 20 30 40 50 60 70; do
        echo "$row: -- -- -- -- -- -- -- -- -- -- -- -- -- -- -- --"
    done
    exit 0
fi
exit 2
'''

FAKE_I2CGET = r'''#!/bin/bash
printf '%s\n' "$*" >> "${FAKE_I2CGET_LOG}"
if [[ "${FAKE_I2CGET_ALL_FAIL:-0}" == "1" || ( -n "${FAKE_I2CGET_FAIL_ADDR:-}" && "$3" == "${FAKE_I2CGET_FAIL_ADDR}" ) ]]; then
    echo "injected read failure" >&2
    exit 1
fi
if [[ "${FAKE_I2CGET_EMPTY:-0}" == "1" ]]; then
    exit 0
fi
echo "0x5a"
'''

FAKE_JOURNALCTL = r'''#!/bin/bash
if [[ "${FAKE_JOURNAL_FAIL:-0}" == "1" ]]; then
    echo "injected journal failure" >&2
    exit 1
fi
printf '%s\n' "${FAKE_JOURNAL_LOG:-}"
'''

FAKE_LSMOD = r'''#!/bin/bash
echo "i2c_dev 16384 0"
if [[ "${FAKE_MISSING_TEGRA_DRIVER:-0}" != "1" ]]; then
    echo "i2c_tegra 16384 0"
fi
'''


class Tegra410I2cShellTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.sysfs = self.root / "sysfs"
        soc0 = self.sysfs / "devices/soc0"
        soc0.mkdir(parents=True)
        (soc0 / "soc_id").write_text("jep106:036b:0410\n", encoding="utf-8")
        firmware_node = (
            self.sysfs / "bus/i2c/devices/i2c-1/firmware_node"
        )
        firmware_node.mkdir(parents=True)
        (firmware_node / "hid").write_text(
            "\\_SB.NVDA2017:00\n", encoding="utf-8"
        )
        self.fake_bin = self.root / "bin"
        self.fake_bin.mkdir()
        for name, content in (
            ("i2cdetect", FAKE_I2CDETECT),
            ("i2cget", FAKE_I2CGET),
            ("journalctl", FAKE_JOURNALCTL),
            ("lsmod", FAKE_LSMOD),
            ("i2cdump", "#!/bin/bash\nexit 0\n"),
        ):
            path = self.fake_bin / name
            path.write_text(content, encoding="utf-8")
            path.chmod(0o755)
        self.safe_bin = self.root / "safe-bin"
        self.safe_bin.mkdir()
        for name in ("cat", "basename", "grep", "sed", "sort", "tail", "tr", "mktemp", "rm"):
            target = shutil.which(name)
            self.assertIsNotNone(target, name)
            (self.safe_bin / name).symlink_to(target)
        self.get_log = self.root / "i2cget.log"

    def run_suite(self, targets="1:0x50:0x00", args=(), extra_env=None):
        self.get_log.write_text("", encoding="utf-8")
        env = os.environ.copy()
        env.update({
            "PATH": f"{self.fake_bin}:{self.safe_bin}",
            "TEGRA410_I2C_SYSFS_ROOT": str(self.sysfs),
            "TEGRA410_I2C_READ_TARGETS": targets,
            "TEGRA410_I2C_BUSES": "1",
            "FAKE_I2CGET_LOG": str(self.get_log),
        })
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [
                "/bin/bash", "-c",
                'script=$1; shift; source "$script"; check_root() { :; }; main',
                "test-harness", str(SCRIPT), *args,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )

    def read_calls(self):
        return self.get_log.read_text(encoding="utf-8").splitlines()

    def test_allowlisted_read_passes_and_ignores_other_scanned_devices(self):
        result = self.run_suite()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Result: PASS", result.stdout)
        self.assertIn("Scan completed, 2 device(s) detected", result.stdout)
        self.assertNotIn("integer expression expected", result.stderr)
        self.assertEqual(self.read_calls(), ["-y 1 80 0"])

    def test_unscoped_scan_is_skipped(self):
        result = self.run_suite(targets="", extra_env={"TEGRA410_I2C_BUSES": ""})
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("requires --bus or TEGRA410_I2C_BUSES", result.stdout)
        self.assertNotIn("Scanning i2c-", result.stdout)
        self.assertEqual(self.read_calls(), [])

    def test_specific_bus_authorizes_scan(self):
        result = self.run_suite(args=("--bus", "1"), extra_env={"TEGRA410_I2C_BUSES": ""})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Scanning i2c-1", result.stdout)
        self.assertEqual(self.read_calls(), ["-y 1 80 0"])

    def test_allowed_buses_limit_active_scanning(self):
        second = self.sysfs / "bus/i2c/devices/i2c-2/firmware_node"
        second.mkdir(parents=True)
        (second / "hid").write_text("NVDA2017:01\n", encoding="utf-8")
        result = self.run_suite(extra_env={"TEGRA410_I2C_BUSES": "1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Scanning i2c-1", result.stdout)
        self.assertNotIn("Scanning i2c-2", result.stdout)
        self.assertEqual(self.read_calls(), ["-y 1 80 0"])

    def test_allowed_buses_reject_undetected_duplicate_and_invalid_input(self):
        for value in ("2", "1,1", "x", "1,"):
            with self.subTest(value=value):
                result = self.run_suite(extra_env={"TEGRA410_I2C_BUSES": value})
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.read_calls(), [])

    def test_no_targets_skips_without_reading_scanned_devices(self):
        result = self.run_suite(targets="")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("No explicit safe read targets", result.stdout)
        self.assertIn("inconclusive read coverage", result.stdout)
        self.assertEqual(self.read_calls(), [])

    def test_no_devices_does_not_create_functional_pass(self):
        result = self.run_suite(targets="", extra_env={"FAKE_I2C_EMPTY": "1"})
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("No I2C devices detected", result.stdout)
        self.assertNotIn("device(s) detected", result.stdout)
        self.assertEqual(self.read_calls(), [])

    def test_all_read_failures_are_inconclusive(self):
        result = self.run_suite(extra_env={"FAKE_I2CGET_ALL_FAIL": "1"})
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("0/1 allowlisted targets succeeded", result.stdout)

    def test_partial_read_coverage_is_inconclusive(self):
        result = self.run_suite(
            targets="1:0x50:0x00,1:0x51:0x10",
            extra_env={"FAKE_I2CGET_FAIL_ADDR": "81"},
        )
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("1/2 allowlisted targets succeeded", result.stdout)
        self.assertEqual(self.read_calls(), ["-y 1 80 0", "-y 1 81 16"])

    def test_read_failure_with_kernel_error_is_failure(self):
        cases = (
            ("all", "1:0x50:0x00", {"FAKE_I2CGET_ALL_FAIL": "1"}),
            ("partial", "1:0x50:0x00,1:0x51:0x10", {"FAKE_I2CGET_FAIL_ADDR": "81"}),
        )
        for name, targets, mode in cases:
            with self.subTest(mode=name):
                result = self.run_suite(
                    targets=targets,
                    extra_env={**mode, "FAKE_JOURNAL_LOG": "i2c read failed"},
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_read_failure_does_not_hide_timeout_on_the_same_log_line(self):
        result = self.run_suite(
            extra_env={
                "FAKE_I2CGET_ALL_FAIL": "1",
                "FAKE_JOURNAL_LOG": "i2c read failed: transfer timed out",
            },
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Critical I2C error", result.stdout)

    def test_timeout_still_fails_when_no_read_was_requested(self):
        result = self.run_suite(
            targets="",
            extra_env={"FAKE_JOURNAL_LOG": "tegra-i2c: transfer timed out"},
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.read_calls(), [])

    def test_read_failure_without_any_attempt_is_not_exempted(self):
        result = self.run_suite(
            targets="", extra_env={"FAKE_JOURNAL_LOG": "i2c read failed"}
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.read_calls(), [])

    def test_empty_successful_response_is_not_read_evidence(self):
        result = self.run_suite(extra_env={"FAKE_I2CGET_EMPTY": "1"})
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)

    def test_invalid_output_and_unrelated_read_errors_are_not_exempted(self):
        cases = (
            ("empty-output", {"FAKE_I2CGET_EMPTY": "1"}, "i2c read failed"),
            ("unrelated-source", {"FAKE_I2CGET_ALL_FAIL": "1"},
             "tegra-i2c NVDA2017:01: i2c read failed"),
        )
        for name, mode, log in cases:
            with self.subTest(mode=name):
                result = self.run_suite(
                    extra_env={**mode, "FAKE_JOURNAL_LOG": log}
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_invalid_target_syntax_and_ranges_fail_before_reads(self):
        targets = (
            "x:0x50:0x00",
            "1:50:0x00",
            "1:0x50",
            "1:0x02:0x00",
            "1:0x78:0x00",
            "1:0x50:0x100",
            "1:0x50:0x00,1:0x50:0x00",
            "2:0x50:0x00",
            "1:0x50:0x00,",
            "1:0x50:0x00\n2:0x51:0x00",
            "1:0x50:0x00, 1:0x51:0x00",
        )
        for target in targets:
            with self.subTest(target=target):
                result = self.run_suite(targets=target)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.read_calls(), [])

    def test_level_one_does_not_require_read_targets(self):
        result = self.run_suite(targets="", args=("--level", "1"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.read_calls(), [])

    def test_invalid_cli_inputs_fail_before_any_reads(self):
        cases = (
            ("--unknown",),
            ("--level", "x"),
            ("--level", "0"),
            ("--level", "4"),
            ("--level",),
            ("--bus",),
            ("--bus", "x"),
        )
        for args in cases:
            with self.subTest(args=args):
                result = self.run_suite(args=args)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(self.read_calls(), [])

    def test_scan_failure_fails(self):
        result = self.run_suite(extra_env={"FAKE_I2C_SCAN_FAIL": "1"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Bus scanning failed", result.stdout)

    def test_list_failure_fails(self):
        result = self.run_suite(extra_env={"FAKE_I2CDETECT_LIST_FAIL": "1"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("i2cdetect -l command failed", result.stdout)

    def test_successful_list_without_matching_bus_fails(self):
        firmware_path = self.sysfs / "bus/i2c/devices/i2c-1/firmware_node/hid"
        firmware_path.write_text("OTHER:00\n", encoding="utf-8")
        result = self.run_suite(extra_env={"FAKE_I2CDETECT_NO_BUS": "1"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("No Tegra410 I2C buses found", result.stdout)
        self.assertNotIn("Found 1 Tegra410", result.stdout)
        self.assertNotIn("Scanning i2c-", result.stdout)
        self.assertEqual(self.read_calls(), [])

    def test_namespace_path_is_not_an_i2c_hid(self):
        firmware = self.sysfs / "bus/i2c/devices/i2c-1/firmware_node"
        (firmware / "hid").unlink()
        (firmware / "path").write_text("\\_SB_.I2C0\n", encoding="utf-8")
        result = self.run_suite(extra_env={"FAKE_I2CDETECT_NO_BUS": "1"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("No Tegra410 I2C buses found", result.stdout)
        self.assertEqual(self.read_calls(), [])

    def test_missing_driver_fails(self):
        result = self.run_suite(extra_env={"FAKE_MISSING_TEGRA_DRIVER": "1"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("i2c_tegra driver not found", result.stdout)

    def test_journal_failure_cannot_produce_clean_log_pass(self):
        result = self.run_suite(extra_env={"FAKE_JOURNAL_FAIL": "1"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Cannot collect current-boot I2C kernel log", result.stdout)

    def test_current_boot_i2c_errors_fail(self):
        result = self.run_suite(extra_env={
            "FAKE_JOURNAL_LOG": "tegra-i2c NVDA2017:00: i2c transfer timed out",
        })
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Critical I2C error", result.stdout)

    def test_unexpected_dma_enablement_fails(self):
        result = self.run_suite(extra_env={
            "FAKE_JOURNAL_LOG": "tegra-i2c i2c dma initialized",
        })
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("DMA appears to be enabled", result.stdout)

    def test_negated_dma_enablement_is_not_a_positive_enablement(self):
        result = self.run_suite(extra_env={
            "FAKE_JOURNAL_LOG": (
                "i2c DMA not enabled\n"
                "i2c DMA initialization skipped"
            ),
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("DMA appears to be enabled", result.stdout)

    def test_mixed_dma_messages_cannot_report_disabled_pass(self):
        result = self.run_suite(extra_env={
            "FAKE_JOURNAL_LOG": (
                "tegra-i2c: i2c dma initialized\n"
                + "i2c dma support not available\n" * 6
            ),
        })
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("DMA appears to be enabled", result.stdout)

    def test_non_tegra_platform_skips_before_tools_or_reads(self):
        (self.sysfs / "devices/soc0/soc_id").write_text(
            "jep106:036b:0000\n", encoding="utf-8"
        )
        result = self.run_suite()
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(self.read_calls(), [])

    def test_missing_required_tool_fails(self):
        (self.fake_bin / "i2cget").unlink()
        result = self.run_suite()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Required tool not found: i2cget", result.stdout)
        self.assertEqual(self.read_calls(), [])


if __name__ == "__main__":
    unittest.main()
