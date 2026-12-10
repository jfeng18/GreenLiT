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
