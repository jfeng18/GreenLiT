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

"""Conservative NVIDIA CSPMU checks that need no kernel instrumentation.

Only the parts of the CSPMU enhancement series that can be validated from
userspace without guessing hardware behaviour live here:

* the ``identifier`` ABI -- every probed CSPMU instance must expose a non-zero,
  parseable identifier. The driver composes it from PMPIDR0-4 when the PMIIDR
  register reads zero, and exposes it through this attribute;
* revision/variant template consistency -- instances sharing the masked
  identifier (product/variant/revision) must expose the same event and format
  sets, and at least two instances are required before any comparison is made.

What this module deliberately does NOT claim: that the PMPIDR fallback path was
taken (userspace cannot see the raw PMIIDR register), that filter2 is programmed
into PMEVFILT2R, or that reset_ev_filter releases address-filter slots. Those
need kernel observation, and are deferred until they can be developed against a
live target instead of against the patch text.
"""

import glob
import os
import re

from common import glt_core as GLTCore
from common.nv_device import NvDev

_EVENT_SOURCE_GLOB = "/sys/bus/event_source/devices/*"
# Only these prefixes are created by the NVIDIA CSPMU driver
# (drivers/perf/arm_cspmu/nvidia_cspmu.c: nvidia_pcie_pmu_%u,
# nvidia_pcie_pmu_%u_rc_%u, nvidia_pcie_tgt_pmu_%u_rc_%u, nvidia_ucf_pmu_%u).
# Other nvidia_*_pmu devices belong to different drivers and expose an ACPI
# string such as NVDA2021 in `identifier` instead of a PMIIDR value.
_CSPMU_PREFIXES = ("nvidia_pcie_pmu", "nvidia_pcie_tgt_pmu", "nvidia_ucf_pmu")
# The driver prints the identifier with "%x", i.e. without a 0x prefix.
_IDENTIFIER_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]+$")
_PMIIDR_REVISION_SHIFT = 12
_PMIIDR_VARIANT_SHIFT = 16
_PMIIDR_PRODUCT_MASK = 0xfff00000


def _devices():
    """Only devices created by the CSPMU driver, never other NVIDIA PMUs."""
    return sorted(path for path in glob.glob(_EVENT_SOURCE_GLOB)
                  if os.path.basename(path).startswith(_CSPMU_PREFIXES))


def _read(path):
    with open(path, "r", encoding="ascii") as fh:
        return fh.read().strip()


def _identifier(path):
    """PMIIDR of an event source, or None when absent/unparseable."""
    try:
        text = _read(os.path.join(path, "identifier"))
    except OSError:
        return None
    if not _IDENTIFIER_RE.match(text):
        return None
    return int(text, 16)


def _masked_id(pmiidr):
    """Product/variant/revision key used by the NVIDIA match table."""
    if pmiidr is None:
        return None
    return pmiidr & (_PMIIDR_PRODUCT_MASK
                     | (0xf << _PMIIDR_VARIANT_SHIFT)
                     | (0xf << _PMIIDR_REVISION_SHIFT))


def _names(path, kind):
    return sorted(os.path.basename(p)
                  for p in glob.glob(os.path.join(path, kind, "*")))


def _skip_reason_no_device():
    if not NvDev().is_cpu_type("vera"):
        return "not a Vera CPU; NVIDIA CSPMU enhancements are not applicable"
    if not _devices():
        return "no CSPMU event sources (nvidia_pcie_pmu/pcie_tgt_pmu/ucf_pmu) " \
               "registered; CSPMU not probed"
    return None


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
def test_cspmu_identifier_abi(_, logger):
    """Every CSPMU instance must expose a non-zero, parseable identifier.

    This validates the identifier ABI, not the fallback itself: userspace sees
    the composed value and cannot tell whether the raw PMIIDR register was zero,
    so proving the PMPIDR fallback was taken needs a device whose PMIIDR register
    is known to be zero, observed at probe time.
    """
    reason = _skip_reason_no_device()
    if reason:
        GLTCore.GLTTestResult.skip(reason)
    bad = []
    for dev in _devices():
        name = os.path.basename(dev)
        value = _identifier(dev)
        logger.info("%s identifier=%s", name,
                    hex(value) if value is not None else "unavailable")
        if not value:
            bad.append(name)
    if bad:
        GLTCore.GLTTestResult.fail(
            "CSPMU identifier missing or zero, so neither PMIIDR nor the PMPIDR "
            "fallback produced a usable value: " + ", ".join(bad))


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
def test_cspmu_revision_template_matching(_, logger):
    """Instances sharing a product/variant/revision key must share a template.

    This is a consistency check across instances, not an absolute template
    correctness proof: it needs at least two instances with the same key, and
    SKIPs when no such pair exists rather than passing without comparing.
    """
    reason = _skip_reason_no_device()
    if reason:
        GLTCore.GLTTestResult.skip(reason)
    groups = {}
    for dev in _devices():
        key = _masked_id(_identifier(dev))
        if key is None:
            continue
        groups.setdefault(key, []).append(
            (os.path.basename(dev), _names(dev, "events"), _names(dev, "format")))
    comparable = {key: members for key, members in groups.items() if len(members) > 1}
    if not comparable:
        GLTCore.GLTTestResult.skip(
            "no revision/variant key has more than one instance; cannot "
            "cross-check template selection")
    mismatched = []
    for key, members in comparable.items():
        reference = members[0]
        logger.info("key %#x: %d instances, %d events, %d formats",
                    key, len(members), len(reference[1]), len(reference[2]))
        for name, events, formats in members[1:]:
            if (events, formats) != (reference[1], reference[2]):
                mismatched.append(f"{name} vs {reference[0]} (key {key:#x})")
    if mismatched:
        GLTCore.GLTTestResult.fail(
            "instances with identical product/variant/revision expose different "
            "templates: " + "; ".join(mismatched))
