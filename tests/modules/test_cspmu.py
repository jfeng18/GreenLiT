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

"""Unit tests for the directed NVIDIA CSPMU enhancement tests."""
# pylint: disable=protected-access,wrong-import-position

import sys
from contextlib import ExitStack
from pathlib import Path

from tests.test_base import GLTTestBase

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from common.glt_core import GLTTestFail, GLTTestSkip
from modules.arm64 import glt_test_cspmu as cspmu

PMU_A = "/sys/bus/event_source/devices/nvidia_pcie_pmu_0"
PMU_B = "/sys/bus/event_source/devices/nvidia_pcie_pmu_1"
TGT_A = "/sys/bus/event_source/devices/nvidia_pcie_tgt_pmu_0"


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

    def test_observer_reason_reports_missing_symbols(self):
        with self.mock.patch.object(cspmu.glt_utils, "is_cli_available",
                                    return_value=True), self.mock.patch(
                "builtins.open", self.mock.mock_open(read_data="T some_other_symbol\n")):
            reason = cspmu._unavailable_observer_reason([cspmu._SYM_RESET])
        self.assertIn(cspmu._SYM_RESET, reason)


class TestCspmuTests(GLTTestBase):
    """PASS/FAIL/SKIP semantics of the four directed tests."""

    def _devices(self, devices):
        return self.mock.patch.object(cspmu, "_devices", return_value=devices)

    def _vera(self):
        return self.mock.patch.object(cspmu, "NvDev")

    def _observer(self, log_text, format_text="config2:0-31"):
        """Mock the bpftrace observer while keeping format reads truthful."""
        stack = ExitStack()
        stack.enter_context(self.mock.patch.object(
            cspmu, "_start_observer", return_value=self.mock.Mock()))
        stack.enter_context(self.mock.patch.object(cspmu, "_stop_observer"))
        stack.enter_context(self.mock.patch.object(
            cspmu, "_read",
            side_effect=lambda path: format_text if path.endswith("/filter2")
            else log_text))
        return stack

    def _perf(self, returncode=0, output=""):
        return self.mock.patch.object(
            cspmu, "_run_perf", return_value=(returncode, output))

    def test_pmpidr_fallback_fails_on_zero_identifier(self):
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_identifier", return_value=0):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_pmpidr_identifier_fallback(None, self.mock_logger)

    def test_pmpidr_fallback_accepts_valid_identifier(self):
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_identifier", return_value=0x10300000):
            cspmu.test_cspmu_pmpidr_identifier_fallback(None, self.mock_logger)

    def test_pmpidr_fallback_skips_without_devices(self):
        with self._vera(), self._devices([]):
            with self.assertRaises(GLTTestSkip):
                cspmu.test_cspmu_pmpidr_identifier_fallback(None, self.mock_logger)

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

    def test_filter2_skips_when_observer_unavailable(self):
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value="no bpftrace"):
            with self.assertRaises(GLTTestSkip):
                cspmu.test_cspmu_filter2_abi(self.mock_sd, self.mock_logger)

    def test_filter2_skips_when_perf_missing(self):
        """A missing perf is an environment gap, not a kernel defect."""
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value=None
        ), self.mock.patch.object(cspmu.perf_utils, "resolve_perf_command",
                                  return_value=(None, "perf not installed")):
            with self.assertRaises(GLTTestSkip):
                cspmu.test_cspmu_filter2_abi(self.mock_sd, self.mock_logger)

    def test_filter2_rejects_wrong_format(self):
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value=None
        ), self.mock.patch.object(cspmu.perf_utils, "resolve_perf_command",
                                  return_value=("perf", None)
        ), self.mock.patch.object(cspmu.os.path, "isfile", return_value=True
        ), self.mock.patch("builtins.open",
                           self.mock.mock_open(read_data="config1:0-31\n")):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_filter2_abi(self.mock_sd, self.mock_logger)

    def test_filter2_fails_when_driver_callback_not_observed(self):
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value=None
        ), self.mock.patch.object(cspmu.perf_utils, "resolve_perf_command",
                                  return_value=("perf", None)
        ), self.mock.patch.object(cspmu.os.path, "isfile", return_value=True
        ), self.mock.patch.object(cspmu, "_names", return_value=["event"]
        ), self._observer("PROBE_LIVE\n"), self._perf():
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_filter2_abi(self.mock_sd, self.mock_logger)

    def test_filter2_passes_with_observed_callback_and_correct_argv(self):
        with self._vera(), self._devices([PMU_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value=None
        ), self.mock.patch.object(cspmu.perf_utils, "resolve_perf_command",
                                  return_value=("perf", None)
        ), self.mock.patch.object(cspmu.os.path, "isfile", return_value=True
        ), self.mock.patch.object(cspmu, "_names", return_value=["event"]
        ), self._observer("PROBE_LIVE\nFILTER2_RET 1\n"), self._perf() as perf:
            cspmu.test_cspmu_filter2_abi(self.mock_sd, self.mock_logger)
        self.assertIn("filter2=1", perf.call_args[0][1])

    def test_reset_skips_without_tgt_devices(self):
        with self._vera(), self._devices([]):
            with self.assertRaises(GLTTestSkip):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(self.mock_sd,
                                                           self.mock_logger)

    def test_reset_lifecycle_fails_on_cycle_error(self):
        with self._vera(), self._devices([TGT_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value=None
        ), self.mock.patch.object(cspmu.perf_utils, "resolve_perf_command",
                                  return_value=("perf", None)
        ), self.mock.patch.object(cspmu, "_names", return_value=["rd_bytes"]
        ), self.mock.patch.object(cspmu.glt_utils, "capture_kernel_log_checkpoint"
        ), self._observer("ALLOC 1 RESET 1\n"), self._perf(returncode=1, output="no slot"):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(self.mock_sd,
                                                           self.mock_logger)

    def test_reset_lifecycle_rejects_not_supported_output(self):
        """perf can print '<not supported>' and still exit 0."""
        with self._vera(), self._devices([TGT_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value=None
        ), self.mock.patch.object(cspmu.perf_utils, "resolve_perf_command",
                                  return_value=("perf", None)
        ), self.mock.patch.object(cspmu, "_names", return_value=["rd_bytes"]
        ), self.mock.patch.object(cspmu.glt_utils, "capture_kernel_log_checkpoint"
        ), self._observer("ALLOC 1 RESET 1\n"), self._perf(output="<not supported>"):
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(self.mock_sd,
                                                           self.mock_logger)

    def test_reset_lifecycle_detects_unbalanced_slots(self):
        with self._vera(), self._devices([TGT_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value=None
        ), self.mock.patch.object(cspmu.perf_utils, "resolve_perf_command",
                                  return_value=("perf", None)
        ), self.mock.patch.object(cspmu, "_names", return_value=["rd_bytes"]
        ), self.mock.patch.object(cspmu.glt_utils, "capture_kernel_log_checkpoint"
        ), self._observer("ALLOC 5 RESET 2\n"), self._perf():
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(self.mock_sd,
                                                           self.mock_logger)

    def test_reset_lifecycle_detects_driver_slot_errors(self):
        with self._vera(), self._devices([TGT_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value=None
        ), self.mock.patch.object(cspmu.perf_utils, "resolve_perf_command",
                                  return_value=("perf", None)
        ), self.mock.patch.object(cspmu, "_names", return_value=["rd_bytes"]
        ), self.mock.patch.object(cspmu.glt_utils, "capture_kernel_log_checkpoint"
        ), self.mock.patch.object(
            cspmu.glt_utils, "get_kernel_log",
            return_value="Unable to find a slot for address filtering"
        ), self._observer("ALLOC 4 RESET 4\n"), self._perf():
            with self.assertRaises(GLTTestFail):
                cspmu.test_cspmu_reset_ev_filter_lifecycle(self.mock_sd,
                                                           self.mock_logger)

    def test_reset_lifecycle_passes_on_clean_cycles(self):
        with self._vera(), self._devices([TGT_A]), self.mock.patch.object(
                cspmu, "_unavailable_observer_reason", return_value=None
        ), self.mock.patch.object(cspmu.perf_utils, "resolve_perf_command",
                                  return_value=("perf", None)
        ), self.mock.patch.object(cspmu, "_names", return_value=["rd_bytes"]
        ), self.mock.patch.object(cspmu.glt_utils, "capture_kernel_log_checkpoint"
        ), self.mock.patch.object(cspmu.glt_utils, "get_kernel_log", return_value=""
        ), self._observer("ALLOC 64 RESET 64\n"), self._perf() as perf:
            cspmu.test_cspmu_reset_ev_filter_lifecycle(self.mock_sd, self.mock_logger)
        self.assertEqual(perf.call_count, cspmu._RESET_CYCLES)
        self.assertIn("dst_addr_en=1", perf.call_args[0][1])
