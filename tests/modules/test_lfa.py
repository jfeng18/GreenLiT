"""Offline tests for read-only Arm LFA availability and state validation."""

import shutil
import tempfile
import unittest
from pathlib import Path

from tests.test_base import GLTTestBase
from common import glt_core as GLTCore
from src.modules.acpi import glt_test_lfa as lfa

UUID = "12345678-1234-4321-8234-123456789abc"


class TestLfaAvailability(GLTTestBase):
    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.component = self.root / UUID
        self.component.mkdir()
        self.write_state()
        self._start_patch("src.modules.acpi.glt_test_lfa.LFA_SYSFS_PATH", str(self.root))
        self.mock_nv = self._start_patch(
            "src.modules.acpi.glt_test_lfa.nvdev.is_cpu_type", return_value=True
        )
        self.mock_config = self._start_patch(
            "src.modules.acpi.glt_test_lfa.check_kernel_config.parse_kconfig",
            return_value={"CONFIG_ARM_LFA": "y"},
        )
        self._start_patch(
            "src.modules.acpi.glt_test_lfa.glt_utils.check_kernel_log",
            return_value=True,
        )

    def _start_patch(self, target, new=None, **kwargs):
        if new is not None:
            kwargs["new"] = new
        patcher = self.mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def write_state(self, capable="1", pending="0", version=""):
        (self.component / "activation_capable").write_text(
            capable + "\n", encoding="utf-8"
        )
        (self.component / "activation_pending").write_text(
            pending + "\n", encoding="utf-8"
        )
        (self.component / "pending_version").write_text(
            version, encoding="utf-8"
        )
        for control in ("activate", "cancel"):
            (self.component / control).write_text("sentinel", encoding="utf-8")

    def run_test(self):
        lfa.test_lfa_availability(None, self.mock_logger)

    def assert_controls_untouched(self):
        for control in ("activate", "cancel"):
            self.assertEqual(
                (self.component / control).read_text(encoding="utf-8"),
                "sentinel",
            )

    def test_valid_states_pass_without_touching_controls(self):
        cases = (
            ("not-pending", "1", "0", ""),
            ("pending-with-version", "1", "1", "1.2\n"),
            ("pending-version-unknown", "1", "1", ""),
            ("not-activation-capable", "0", "0", ""),
            ("sysfs-whitespace", " 1\n", "0\n", ""),
        )
        for name, capable, pending, version in cases:
            with self.subTest(state=name):
                self.write_state(capable, pending, version)
                self.run_test()
                self.assert_controls_untouched()

    def test_pending_transition_is_rechecked_once(self):
        pending_reads = iter(("0\n", "1\n"))

        def fake_read(path, encoding=None):
            if path.name == "activation_pending":
                return next(pending_reads)
            if path.name == "activation_capable":
                return "1\n"
            if path.name == "pending_version":
                return "1.2\n"
            raise AssertionError(path.name)

        with self.mock.patch.object(
            lfa.Path, "read_text", autospec=True, side_effect=fake_read
        ):
            state = lfa.read_lfa_component_state(self.component)
        self.assertEqual(state["activation_pending"], 1)
        self.assertEqual(state["pending_version"], "1.2")
        with self.assertRaises(StopIteration):
            next(pending_reads)

    def test_invalid_boolean_values_fail(self):
        for name in lfa.LFA_BOOLEAN_ATTRS:
            for value in ("true", "2", "", "x", "-1"):
                with self.subTest(attribute=name, value=value):
                    self.write_state()
                    (self.component / name).write_text(value, encoding="utf-8")
                    with self.assertRaises(GLTCore.GLTTestFail):
                        self.run_test()
                    self.assert_controls_untouched()

    def test_invalid_pending_versions_fail(self):
        versions = (
            "1", "1.2.3", "a.b", "01.2", "1.02", "-1.2", "1.-2", "1. 2",
            "\n", " \n", " 1.2\n", "1.2 \n", "1.2\n\n", "0.0", "0.0\n",
        )
        for version in versions:
            with self.subTest(version=version):
                self.write_state(pending="1", version=version)
                with self.assertRaises(GLTCore.GLTTestFail):
                    self.run_test()
                self.assert_controls_untouched()

    def test_version_without_pending_update_fails(self):
        self.write_state(pending="0", version="1.2\n")
        with self.assertRaisesRegex(GLTCore.GLTTestFail, "activation_pending remains 0"):
            self.run_test()
        self.assert_controls_untouched()

    def test_state_read_error_fails(self):
        with self.mock.patch.object(
            lfa.Path, "read_text", side_effect=OSError("injected read error")
        ):
            with self.assertRaisesRegex(GLTCore.GLTTestFail, "injected read error"):
                self.run_test()

    def test_missing_state_attribute_fails(self):
        (self.component / "pending_version").unlink()
        with self.assertRaisesRegex(GLTCore.GLTTestFail, "pending_version"):
            self.run_test()

    def test_no_components_fails(self):
        shutil.rmtree(self.component)
        with self.assertRaisesRegex(GLTCore.GLTTestFail, "No LFA component"):
            self.run_test()

    def test_missing_lfa_sysfs_skips(self):
        self._start_patch(
            "src.modules.acpi.glt_test_lfa.LFA_SYSFS_PATH",
            str(self.root / "missing"),
        )
        with self.assertRaises(GLTCore.GLTTestSkip):
            self.run_test()

    def test_sysfs_stat_error_fails_instead_of_skipping(self):
        with self.mock.patch.object(
            lfa.os, "stat", side_effect=OSError("injected stat failure")
        ):
            with self.assertRaisesRegex(GLTCore.GLTTestFail, "injected stat failure"):
                self.run_test()

    def test_non_vera_skips_before_config_or_state(self):
        self.mock_nv.return_value = False
        with self.assertRaises(GLTCore.GLTTestSkip):
            self.run_test()
        self.mock_config.assert_not_called()

    def test_missing_kernel_config_fails(self):
        self.mock_config.return_value = {}
        with self.assertRaisesRegex(GLTCore.GLTTestFail, "CONFIG_ARM_LFA"):
            self.run_test()

    def test_rotated_kernel_log_does_not_change_state_validation(self):
        self._start_patch(
            "src.modules.acpi.glt_test_lfa.glt_utils.check_kernel_log",
            return_value=False,
        )
        self.run_test()
        self.assert_controls_untouched()


if __name__ == "__main__":
    unittest.main()
