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

"""Validate BBML2 capability across a late Olympus CPU online operation."""

import time
from pathlib import Path

from common import glt_core as GLTCore
from common import glt_utils
from common.cpu_topology import parse_cpu_mask
from common.nv_device import NvDev
from modules.arm64 import glt_test_bbml2 as bbml2

CPU_SYSFS_ROOT = Path("/sys/devices/system/cpu")
CPU_ONLINE_TIMEOUT_SECONDS = 5
CPU_ONLINE_POLL_SECONDS = 0.05


def _is_olympus_midr(midr):
    return (midr >> 24) & 0xff == 0x4e and (midr >> 4) & 0xfff == 0x010


def _select_late_cpu(cpu_root=CPU_SYSFS_ROOT):
    cpu_root = Path(cpu_root)
    present = parse_cpu_mask((cpu_root / "present").read_text(encoding="utf-8"))
    for cpu_id in sorted(present):
        online_path = cpu_root / f"cpu{cpu_id}" / "online"
        if not online_path.is_file():
            continue
        if online_path.read_text(encoding="utf-8").strip() != "0":
            continue
        midr_path = cpu_root / f"cpu{cpu_id}" / "regs" / "identification" / "midr_el1"
        midr = int(midr_path.read_text(encoding="utf-8").strip(), 0)
        if _is_olympus_midr(midr):
            return cpu_id, online_path
    return None


def _set_cpu_online(online_path, value):
    if value not in (0, 1):
        raise ValueError(f"Invalid online value {value}")
    online_path = Path(online_path)
    online_path.write_text(str(value), encoding="utf-8")
    deadline = time.monotonic() + CPU_ONLINE_TIMEOUT_SECONDS
    while True:
        current = online_path.read_text(encoding="utf-8").strip()
        if current == str(value):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"CPU state at {online_path} did not become {value} after "
                f"{CPU_ONLINE_TIMEOUT_SECONDS} seconds (current={current!r})"
            )
        time.sleep(CPU_ONLINE_POLL_SECONDS)


def _run_late_cpu_probe(logger, cpu_root=CPU_SYSFS_ROOT, **probe_kwargs):
    selected = _select_late_cpu(cpu_root)
    if selected is None:
        return (
            "skip",
            "No initially offline Olympus CPU is available for late-online validation",
        )
    cpu_id, online_path = selected

    first_outcome, first_reason = bbml2._run_bbml2_probe(
        logger, cpu_root=cpu_root, **probe_kwargs
    )
    if first_outcome != "pass":
        return first_outcome, first_reason

    restore_required = False
    outcome = "pass"
    reason = ""
    try:
        restore_required = True
        _set_cpu_online(online_path, 1)
        outcome, reason = bbml2._run_bbml2_probe(
            logger, cpu_root=cpu_root, **probe_kwargs
        )
        if outcome != "pass":
            reason = f"Late-online capability validation failed: {reason}"
            outcome = "fail"
    except (OSError, TimeoutError) as err:
        outcome = "fail"
        reason = f"Late-online CPU {cpu_id} did not become usable: {err}"
    finally:
        if restore_required:
            try:
                _set_cpu_online(online_path, 0)
            except (OSError, TimeoutError) as err:
                restore_reason = (
                    f"Failed to restore CPU {cpu_id} offline; manual recovery is required: {err}"
                )
                if outcome == "pass":
                    outcome = "fail"
                    reason = restore_reason
                else:
                    reason = f"{reason}; {restore_reason}"
    return outcome, reason


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("disruptive")
@GLTCore.GLTPlan("stress")
def test_vera_bbml2_late_cpu_online(_, logger):
    """Check BBML2 noabort capability before and after late Olympus CPU online."""
    if not NvDev().is_cpu_type("vera"):
        GLTCore.GLTTestResult.skip("BBML2 late-CPU validation is Vera-specific")
    outcome, reason = _run_late_cpu_probe(logger)
    if outcome == "fail":
        GLTCore.GLTTestResult.fail(reason)
    if outcome == "skip":
        GLTCore.GLTTestResult.skip(reason)
    logger.info("%s", reason)
