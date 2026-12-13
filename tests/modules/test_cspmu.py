# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for the conservative NVIDIA CSPMU checks."""
# pylint: disable=protected-access,wrong-import-position

import os
import sys
from pathlib import Path

from tests.test_base import GLTTestBase

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from common.glt_core import GLTTestFail, GLTTestSkip
from modules.arm64 import glt_test_cspmu as cspmu

PMU_A = "/sys/bus/event_source/devices/nvidia_pcie_pmu_0"
PMU_B = "/sys/bus/event_source/devices/nvidia_pcie_pmu_1"


class TestCspmuHelpers(GLTTestBase):
    """Hardware-independent behaviour of the CSPMU test helpers."""

    def test_masked_id_keeps_only_product_variant_revision(self):
        value = 0x10300000 | (0x2 << 16) | (0x3 << 12) | 0x0fff
        self.assertEqual(cspmu._masked_id(value),
                         0x10300000 | (0x2 << 16) | (0x3 << 12))
        self.assertIsNone(cspmu._masked_id(None))

    def test_identifier_accepts_prefixed_and_unprefixed_hex(self):
        """The driver uses "%x", so an unprefixed value is the normal case."""
        for text, expected in (("10300000\n", 0x10300000),
                               ("0x10300000\n", 0x10300000),
                               ("0\n", 0), ("garbage\n", None), ("", None),
                               ("0x\n", None)):
            with self.subTest(text=text), self.mock.patch(
                    "builtins.open", self.mock.mock_open(read_data=text)):
                self.assertEqual(cspmu._identifier(PMU_A), expected)

    def test_identifier_missing_file_is_none(self):
        with self.mock.patch("builtins.open", side_effect=OSError("absent")):
            self.assertIsNone(cspmu._identifier(PMU_A))

    def test_devices_excludes_other_nvidia_pmu_drivers(self):
        """Only the CSPMU driver's name prefixes are selected.

        Observed on Vera A1Z: cmem_latency / nvdlink / nvlink_c2c PMUs belong to
        other drivers and carry an ACPI string (NVDA2021...) in `identifier`.
        Including them would make a healthy system FAIL.
        """
        base = "/sys/bus/event_source/devices/"
        paths = [base + name for name in (
            "nvidia_cmem_latency_pmu_0", "nvidia_nvdlink_pmu_0",
            "nvidia_nvlink_c2c_pmu_0", "nvidia_pcie_pmu_0_rc_0",
            "nvidia_pcie_tgt_pmu_0_rc_0", "nvidia_ucf_pmu_0")]
        with self.mock.patch.object(cspmu.glob, "glob", return_value=paths):
            selected = [os.path.basename(p) for p in cspmu._devices()]
        self.assertEqual(selected, ["nvidia_pcie_pmu_0_rc_0",
                                    "nvidia_pcie_tgt_pmu_0_rc_0",
                                    "nvidia_ucf_pmu_0"])


class TestCspmuTests(GLTTestBase):
    """PASS/FAIL/SKIP semantics of the conservative checks."""

    def _devices(self, devices):
        return self.mock.patch.object(cspmu, "_devices", return_value=devices)

    def _vera(self):
        return self.mock.patch.object(cspmu, "NvDev")

    def test_identifier_abi_fails_on_zero_identifier(self):
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_identifier", return_value=0):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_identifier_abi(None, self.mock_logger)

    def test_identifier_abi_accepts_valid_identifier(self):
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_identifier", return_value=0x10300000):
            cspmu.test_cspmu_identifier_abi(None, self.mock_logger)

    def test_identifier_abi_skips_without_devices(self):
        with self._vera(), self._devices([]):
            with self.assertRaises(GLTTestSkip):
                cspmu.test_cspmu_identifier_abi(None, self.mock_logger)

    def test_revision_matching_detects_template_mismatch(self):
        with self._vera(), self._devices([PMU_A, PMU_B]), self.mock.patch.object(
                cspmu, "_identifier", return_value=0x10300000), self.mock.patch.object(
                    cspmu, "_names",
                    side_effect=lambda d, kind: ["a"] if d == PMU_A else ["b"]):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_revision_template_matching(None, self.mock_logger)

    def test_revision_matching_accepts_identical_templates(self):
        with self._vera(), self._devices([PMU_A, PMU_B]), self.mock.patch.object(
                cspmu, "_identifier", return_value=0x10300000), self.mock.patch.object(
                    cspmu, "_names", return_value=["a"]):
            cspmu.test_cspmu_revision_template_matching(None, self.mock_logger)

    def test_revision_matching_skips_without_a_comparable_pair(self):
        """A single instance per key must not become a vacuous PASS."""
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_identifier", return_value=0x10300000), self.mock.patch.object(
                    cspmu, "_names", return_value=["a"]):
            with self.assertRaises(GLTTestSkip):
                cspmu.test_cspmu_revision_template_matching(None, self.mock_logger)


class TestCspmuObservationalHelpers(GLTTestBase):
    """Layout of the raw perf_event_open buffer and CPU selection."""

    def _pmu_dir(self, tmp, type_value="42", cpumask="3"):
        tmp = Path(tmp)
        (tmp / "type").write_text(type_value + "\n")
        (tmp / "cpumask").write_text(cpumask + "\n")
        return str(tmp)

    def test_perf_event_open_buffer_layout(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            pmu = self._pmu_dir(tmp)
            syscall_fn = self.mock.Mock(return_value=7)
            fd = cspmu._perf_event_open(pmu, 0x800, 0x100000000, 0x15,
                                        syscall_fn=syscall_fn)
        self.assertEqual(fd, 7)
        nr, buf, pid, cpu, group, flags = syscall_fn.call_args[0]
        self.assertEqual((nr, pid, group, flags), (241, -1, -1, 0))
        self.assertEqual(cpu, 3)
        self.assertEqual(int.from_bytes(buf[0:4], "little"), 42)
        self.assertEqual(int.from_bytes(buf[4:8], "little"), 256)
        self.assertEqual(int.from_bytes(buf[8:16], "little"), 0x800)
        self.assertEqual(int.from_bytes(buf[56:64], "little"), 0x100000000)
        self.assertEqual(int.from_bytes(buf[64:72], "little"), 0x15)

    def test_first_cpu_parses_masks(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            pmu = self._pmu_dir(tmp, cpumask="0-3")
            self.assertEqual(cspmu._first_cpu(pmu), 0)
            (Path(pmu) / "cpumask").write_text("88\n")
            self.assertEqual(cspmu._first_cpu(pmu), 88)
            (Path(pmu) / "cpumask").unlink()
            self.assertEqual(cspmu._first_cpu(pmu), 0)


class TestCspmuObservationalTests(GLTTestBase):
    """PASS/FAIL/SKIP semantics of the kprobe-based cases."""

    def _common(self, trace):
        import contextlib
        stack = contextlib.ExitStack()
        stack.enter_context(self.mock.patch.object(cspmu, "_observability_skip",
                                                   return_value=None))
        stack.enter_context(self.mock.patch.object(cspmu, "_perf_event_open",
                                                   return_value=7))
        if isinstance(trace, list):
            stack.enter_context(self.mock.patch.object(cspmu, "_trace_read",
                                                       side_effect=trace))
        else:
            stack.enter_context(self.mock.patch.object(cspmu, "_trace_read",
                                                       return_value=trace))
        for name in ("_kprobe_write", "_kprobe_remove", "_trace_clear"):
            stack.enter_context(self.mock.patch.object(cspmu, name))
        stack.enter_context(self.mock.patch.object(cspmu.os, "close"))
        return stack

    def test_filter2_passes_on_matching_retval(self):
        with self.mock.patch.object(cspmu, "_rc_devices", return_value=[PMU_A]), \
                self._common("cspmu_f2: (nv_cspmu_event_filter2) arg1=0x15"):
            cspmu.test_cspmu_filter2_abi(None, self.mock_logger)

    def test_filter2_checks_every_rc(self):
        trace = "cspmu_f2: (nv_cspmu_event_filter2) arg1=0x15"
        with self.mock.patch.object(cspmu, "_rc_devices", return_value=[PMU_A, PMU_B]), \
                self._common([trace, trace]):
            cspmu.test_cspmu_filter2_abi(None, self.mock_logger)
            self.assertEqual(cspmu._perf_event_open.call_count, 2)
            self.assertEqual(cspmu._trace_clear.call_count, 2)

    def test_filter2_reports_failure_on_later_rc(self):
        good = "cspmu_f2: (nv_cspmu_event_filter2) arg1=0x15"
        bad = "cspmu_f2: (nv_cspmu_event_filter2) arg1=0x0"
        with self.mock.patch.object(cspmu, "_rc_devices", return_value=[PMU_A, PMU_B]), \
                self._common([good, bad]):
            with self.assertRaises(GLTTestFail) as raised:
                cspmu.test_cspmu_filter2_abi(None, self.mock_logger)
            self.assertIn(os.path.basename(PMU_B), str(raised.exception))
            self.assertEqual(cspmu._perf_event_open.call_count, 2)

    def test_filter2_fails_when_probe_never_fires(self):
        with self.mock.patch.object(cspmu, "_rc_devices", return_value=[PMU_A]), \
                self._common("unrelated line"):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_filter2_abi(None, self.mock_logger)

    def test_filter2_fails_on_value_mismatch(self):
        with self.mock.patch.object(cspmu, "_rc_devices", return_value=[PMU_A]), \
                self._common("cspmu_f2: (nv_cspmu_event_filter2) arg1=0x0"):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_filter2_abi(None, self.mock_logger)

    def test_filter2_fails_on_open_error(self):
        with self.mock.patch.object(cspmu, "_rc_devices", return_value=[PMU_A]), \
                self.mock.patch.object(cspmu, "_observability_skip", return_value=None), \
                self.mock.patch.object(cspmu, "_perf_event_open", return_value=-22), \
                self.mock.patch.object(cspmu, "_kprobe_write"), \
                self.mock.patch.object(cspmu, "_kprobe_remove"), \
                self.mock.patch.object(cspmu, "_trace_clear"):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_filter2_abi(None, self.mock_logger)

    def test_filter2_skips_without_devices(self):
        with self.mock.patch.object(cspmu, "_rc_devices", return_value=[]):
            with self.assertRaises(GLTTestSkip):
                cspmu.test_cspmu_filter2_abi(None, self.mock_logger)

    def test_filter2_skips_when_not_observable(self):
        with self.mock.patch.object(cspmu, "_rc_devices", return_value=[PMU_A]), \
                self.mock.patch.object(cspmu, "_observability_skip",
                                       return_value="kprobe_events is not writable"):
            with self.assertRaises(GLTTestSkip):
                cspmu.test_cspmu_filter2_abi(None, self.mock_logger)

    def _reset_trace(self, n_set, n_rst):
        return ("cspmu_set: (set)\n" * n_set +
                "cspmu_rst: (reset)\n" * n_rst)

    def test_reset_passes_on_paired_configure_release(self):
        with self.mock.patch.object(cspmu, "_tgt_devices", return_value=[PMU_A]), \
                self._common(self._reset_trace(1, 1)):
            cspmu.test_cspmu_reset_ev_filter_lifecycle(None, self.mock_logger)

    def test_reset_checks_every_tgt(self):
        with self.mock.patch.object(cspmu, "_tgt_devices", return_value=[PMU_A, PMU_B]), \
                self._common([self._reset_trace(1, 1), self._reset_trace(1, 1)]):
            cspmu.test_cspmu_reset_ev_filter_lifecycle(None, self.mock_logger)
            self.assertEqual(cspmu._perf_event_open.call_count, 2)
            self.assertEqual(cspmu._trace_clear.call_count, 2)

    def test_reset_rejects_unpaired_counts_on_later_tgt(self):
        with self.mock.patch.object(cspmu, "_tgt_devices", return_value=[PMU_A, PMU_B]), \
                self._common([self._reset_trace(1, 1), self._reset_trace(2, 1)]):
            with self.assertRaises(GLTTestFail) as raised:
                cspmu.test_cspmu_reset_ev_filter_lifecycle(None, self.mock_logger)
            self.assertIn(os.path.basename(PMU_B), str(raised.exception))
            self.assertEqual(cspmu._perf_event_open.call_count, 2)

    def test_reset_fails_when_release_is_missing(self):
        with self.mock.patch.object(cspmu, "_tgt_devices", return_value=[PMU_A]), \
                self._common(self._reset_trace(1, 0)):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(None, self.mock_logger)

    def test_reset_fails_when_paths_not_exercised(self):
        with self.mock.patch.object(cspmu, "_tgt_devices", return_value=[PMU_A]), \
                self._common(self._reset_trace(0, 0)):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(None, self.mock_logger)

    def test_reset_second_setup_failure_cleans_first_probe(self):
        with self.mock.patch.object(cspmu, "_tgt_devices", return_value=[PMU_A]), \
                self._common(""):
            cspmu._kprobe_write.side_effect = [None, OSError("enable failed")]
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(None, self.mock_logger)
            cspmu._kprobe_remove.assert_called_once_with("cspmu_set")

    def test_reset_cleanup_continues_after_first_remove_error(self):
        with self.mock.patch.object(cspmu, "_tgt_devices", return_value=[PMU_A]), \
                self._common(self._reset_trace(1, 1)):
            cspmu._kprobe_remove.side_effect = [OSError("busy"), None]
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(None, self.mock_logger)
            self.assertEqual(cspmu._kprobe_remove.call_args_list,
                             [self.mock.call("cspmu_rst"), self.mock.call("cspmu_set")])

    def test_kprobe_write_rolls_back_registration_when_enable_fails(self):
        opener = self.mock.mock_open()
        opener.return_value.write.side_effect = [None, OSError("enable failed"), None]
        with self.mock.patch("builtins.open", opener):
            with self.assertRaises(OSError):
                cspmu._kprobe_write("p:cspmu_test example_symbol")
        self.assertEqual(opener.return_value.write.call_args_list[-1].args[0],
                         "-:cspmu_test\n")

    def test_reset_skips_without_devices(self):
        with self.mock.patch.object(cspmu, "_tgt_devices", return_value=[]):
            with self.assertRaises(GLTTestSkip):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(None, self.mock_logger)
