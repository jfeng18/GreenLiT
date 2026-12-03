"""Offline tests for BBML2 late-CPU capability validation."""
# pylint: disable=protected-access

import tempfile
import unittest
from pathlib import Path

from tests.test_base import GLTTestBase
from common import glt_core as GLTCore
from src.modules.arm64 import glt_test_bbml2_late_cpu as late_cpu

MODULE_PATH = "src.modules.arm64.glt_test_bbml2_late_cpu"
OLYMPUS_MIDR = 0x4E000100


def write_cpu(root, cpu_id, online, midr=OLYMPUS_MIDR):
    cpu = root / f"cpu{cpu_id}"
    cpu.mkdir(parents=True, exist_ok=True)
    (cpu / "online").write_text(f"{online}\n", encoding="utf-8")
    midr_dir = cpu / "regs" / "identification"
    midr_dir.mkdir(parents=True, exist_ok=True)
    (midr_dir / "midr_el1").write_text(hex(midr) + "\n", encoding="utf-8")


class TestLateCpu(GLTTestBase):
    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        (self.root / "present").write_text("0-2\n", encoding="utf-8")
        write_cpu(self.root, 0, 1)
        write_cpu(self.root, 1, 0)
        write_cpu(self.root, 2, 0, 0x41000000)
        self.mock_probe = self._start_patch(
            f"{MODULE_PATH}.bbml2._run_bbml2_probe", return_value=("pass", "ok")
        )

    def _start_patch(self, target, **kwargs):
        patcher = self.mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_late_online_reprobes_and_restores_offline(self):
        selected = late_cpu._select_late_cpu(self.root)
        self.assertEqual(selected[0], 1)
        online_states = []

        def probe(*_args, **kwargs):
            self.assertEqual(kwargs["cpu_root"], self.root)
            online_states.append(
                (self.root / "cpu1" / "online").read_text(encoding="utf-8").strip()
            )
            return "pass", "ok"

        self.mock_probe.side_effect = probe
        outcome, _ = late_cpu._run_late_cpu_probe(self.mock_logger, cpu_root=self.root)
        self.assertEqual(outcome, "pass")
        self.assertEqual(online_states, ["0", "1"])
        self.assertEqual((self.root / "cpu1" / "online").read_text(encoding="utf-8").strip(), "0")

    def test_no_suitable_cpu_skips_before_probe(self):
        for cpu_id in (1, 2):
            (self.root / f"cpu{cpu_id}" / "online").write_text("1\n", encoding="utf-8")
        outcome, _ = late_cpu._run_late_cpu_probe(self.mock_logger, cpu_root=self.root)
        self.assertEqual(outcome, "skip")
        self.mock_probe.assert_not_called()

    def test_non_olympus_offline_cpu_is_not_selected(self):
        (self.root / "cpu1" / "online").write_text("1\n", encoding="utf-8")
        self.assertIsNone(late_cpu._select_late_cpu(self.root))

    def test_first_probe_failure_prevents_hotplug(self):
        self.mock_probe.return_value = ("fail", "missing capability")
        outcome, _ = late_cpu._run_late_cpu_probe(self.mock_logger, cpu_root=self.root)
        self.assertEqual(outcome, "fail")
        self.assertEqual((self.root / "cpu1" / "online").read_text(encoding="utf-8").strip(), "0")
        self.mock_probe.assert_called_once()

    def test_second_probe_skip_is_a_late_online_failure(self):
        self.mock_probe.side_effect = [("pass", "ok"), ("skip", "late unsupported")]
        outcome, reason = late_cpu._run_late_cpu_probe(self.mock_logger, cpu_root=self.root)
        self.assertEqual(outcome, "fail")
        self.assertIn("Late-online capability validation failed", reason)
        self.assertEqual((self.root / "cpu1" / "online").read_text(encoding="utf-8").strip(), "0")

    def test_second_probe_failure_still_restores_offline(self):
        self.mock_probe.side_effect = [("pass", "ok"), ("fail", "late failure")]
        outcome, reason = late_cpu._run_late_cpu_probe(self.mock_logger, cpu_root=self.root)
        self.assertEqual(outcome, "fail")
        self.assertIn("late failure", reason)
        self.assertEqual((self.root / "cpu1" / "online").read_text(encoding="utf-8").strip(), "0")

    def test_online_failure_fails_without_second_probe(self):
        self._start_patch(f"{MODULE_PATH}._set_cpu_online", side_effect=OSError("write failed"))
        outcome, _ = late_cpu._run_late_cpu_probe(self.mock_logger, cpu_root=self.root)
        self.assertEqual(outcome, "fail")
        self.mock_probe.assert_called_once()

    def test_restore_failure_overrides_pass(self):
        self._start_patch(
            f"{MODULE_PATH}._set_cpu_online",
            side_effect=[None, TimeoutError("restore timeout")],
        )
        outcome, reason = late_cpu._run_late_cpu_probe(self.mock_logger, cpu_root=self.root)
        self.assertEqual(outcome, "fail")
        self.assertIn("manual recovery", reason)
        self.assertEqual(self.mock_probe.call_count, 2)

    def test_second_skip_and_restore_failure_cannot_skip(self):
        self.mock_probe.side_effect = [("pass", "ok"), ("skip", "late unsupported")]
        self._start_patch(
            f"{MODULE_PATH}._set_cpu_online",
            side_effect=[None, TimeoutError("restore timeout")],
        )
        outcome, reason = late_cpu._run_late_cpu_probe(self.mock_logger, cpu_root=self.root)
        self.assertEqual(outcome, "fail")
        self.assertIn("restore timeout", reason)

    def test_non_vera_skips_before_probe(self):
        mock_nv_dev = self._start_patch(f"{MODULE_PATH}.NvDev")
        mock_nv_dev.return_value.is_cpu_type.return_value = False
        self.mock_native_run = self._start_patch(f"{MODULE_PATH}._run_late_cpu_probe")
        with self.assertRaises(GLTCore.GLTTestSkip):
            late_cpu.test_vera_bbml2_late_cpu_online(None, self.mock_logger)
        self.mock_native_run.assert_not_called()

    def test_native_result_mapping(self):
        self._start_patch(f"{MODULE_PATH}.NvDev").return_value.is_cpu_type.return_value = True
        self.mock_native_run = self._start_patch(
            f"{MODULE_PATH}._run_late_cpu_probe", return_value=("pass", "ok")
        )
        for outcome, exception in (("fail", GLTCore.GLTTestFail), ("skip", GLTCore.GLTTestSkip)):
            with self.subTest(outcome=outcome):
                self.mock_native_run.return_value = (outcome, "reason")
                with self.assertRaises(exception):
                    late_cpu.test_vera_bbml2_late_cpu_online(None, self.mock_logger)


if __name__ == "__main__":
    unittest.main()
