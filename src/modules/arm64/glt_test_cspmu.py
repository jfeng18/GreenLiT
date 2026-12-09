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

"""Directed tests for the NVIDIA CSPMU enhancement series, with kernel observation.

The four behaviours covered here previously had no directed runtime evidence.
Two of them are only meaningful if the kernel path is actually observed, so this
module uses bpftrace kprobes instead of inferring success from perf's exit code:

* ``filter2`` -- a kretprobe on ``nv_cspmu_event_filter2`` proves the driver read
  ``attr.config2``; perf's own parser accepting or rejecting a field says nothing
  about the kernel and is never used as evidence here.
* ``reset_ev_filter`` -- kprobes on ``pcie_tgt_pmu_config_addr_filter`` and
  ``pcie_tgt_pmu_reset_ev_filter`` show address-filter slots being allocated and
  released. Repeated start/stop cycles must keep the two counts balanced, and the
  kernel log must stay free of the driver's slot errors.

The other two use sysfs directly: the ``identifier`` attribute (composed from
PMPIDR0-4 when the PMIIDR register reads zero) and the event/format template that
the identifier selects. Both are consistency checks, not absolute correctness
proofs; see the per-test docstrings for what they cannot show.

Whenever observation is impossible (no bpftrace, symbols absent from kallsyms, no
kernel log), the tests SKIP with the reason instead of passing vacuously.
"""

import glob
import os
import re
import signal
import subprocess
import time

from common import glt_core as GLTCore
from common import glt_utils
from common import perf_utils
from common.nv_device import NvDev

_EVENT_SOURCE_GLOB = "/sys/bus/event_source/devices/nvidia_*_pmu*"
_TGT_GLOB = "/sys/bus/event_source/devices/nvidia_pcie_tgt_pmu*"
# The driver prints the identifier with "%x", i.e. without a 0x prefix.
_IDENTIFIER_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]+$")
_RESET_CYCLES = 64
_PERF_TIMEOUT_SEC = 30
_OBSERVER_LIVE_TIMEOUT = 20
_PMIIDR_REVISION_SHIFT = 12
_PMIIDR_VARIANT_SHIFT = 16
_PMIIDR_PRODUCT_MASK = 0xfff00000

_SYM_FILTER2 = "nv_cspmu_event_filter2"
_SYM_ALLOC = "pcie_tgt_pmu_config_addr_filter"
_SYM_RESET = "pcie_tgt_pmu_reset_ev_filter"

# The two slot-lifecycle messages the TGT driver can emit on this path.
_SLOT_ERRORS = (
    "Unable to find the address filter slot",
    "Unable to find a slot for address filtering",
)


def _devices(pattern=_EVENT_SOURCE_GLOB):
    return sorted(glob.glob(pattern))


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


def _skip_reason_no_device(pattern=_EVENT_SOURCE_GLOB):
    if not NvDev().is_cpu_type("vera"):
        return "not a Vera CPU; NVIDIA CSPMU enhancements are not applicable"
    if not _devices(pattern):
        return "no matching nvidia_*_pmu event sources registered; CSPMU not probed"
    return None


def _unavailable_observer_reason(needed_symbols):
    """Why a kprobe observer cannot run, or None when it can."""
    if not glt_utils.is_cli_available("bpftrace"):
        return "bpftrace unavailable; cannot observe the kernel path"
    try:
        with open("/proc/kallsyms", "r", encoding="ascii") as fh:
            symbols = fh.read()
    except OSError as exc:
        return f"cannot read /proc/kallsyms ({exc}); cannot verify kprobe targets"
    missing = [sym for sym in needed_symbols if sym not in symbols]
    if missing:
        return ("kprobe targets missing from /proc/kallsyms (possibly inlined): "
                + ", ".join(missing))
    return None


def _start_observer(program, log_path):
    """Start bpftrace, returning once its BEGIN marker proves it is live."""
    proc = subprocess.Popen(
        ["bpftrace", "-e", program],
        stdout=open(log_path, "w", encoding="utf-8"),  # noqa: SIM115 (kept open)
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.monotonic() + _OBSERVER_LIVE_TIMEOUT
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("bpftrace exited before becoming live")
        try:
            if "PROBE_LIVE" in _read(log_path):
                return proc
        except OSError:
            pass
        time.sleep(0.2)
    proc.send_signal(signal.SIGINT)
    raise RuntimeError("bpftrace did not report PROBE_LIVE in time")


def _stop_observer(proc):
    """SIGINT so bpftrace prints its END block, then wait for it to exit."""
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _observer_program(symbol_lines):
    """A bpftrace program with a liveness marker and the requested probes."""
    return "BEGIN { printf(\"PROBE_LIVE\\n\"); }\n" + "\n".join(symbol_lines)


def _run_perf(perf_cmd, spec):
    """Run one short perf stat, returning (returncode, combined output)."""
    proc = subprocess.run(
        [perf_cmd, "stat", "-e", spec, "--", "true"],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=_PERF_TIMEOUT_SEC, check=False)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
def test_cspmu_pmpidr_identifier_fallback(_, logger):
    """Every CSPMU instance must expose a non-zero, parseable identifier.

    This validates the identifier ABI, not the fallback itself: userspace sees
    the composed value and cannot tell whether the raw PMIIDR register was zero,
    so proving the PMPIDR fallback was taken needs a probe on a device whose
    PMIIDR register is known to be zero.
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


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
def test_cspmu_filter2_abi(sd, logger):
    """filter2 must exist as config2:0-31 AND be exercised by the driver.

    The kretprobe on nv_cspmu_event_filter2 is the evidence: perf accepting a
    field only proves perf parsed it, which is explicitly not treated as proof.
    """
    reason = _skip_reason_no_device()
    if reason:
        GLTCore.GLTTestResult.skip(reason)
    reason = _unavailable_observer_reason([_SYM_FILTER2])
    if reason:
        GLTCore.GLTTestResult.skip(reason)
    perf_cmd, perf_reason = perf_utils.resolve_perf_command()
    if perf_cmd is None:
        GLTCore.GLTTestResult.skip(f"perf unavailable (environment gap): {perf_reason}")
    capable = [d for d in _devices()
               if os.path.isfile(os.path.join(d, "format", "filter2"))]
    if not capable:
        GLTCore.GLTTestResult.skip("no instance exposes format/filter2 on this kernel")
    for dev in capable:
        text = _read(os.path.join(dev, "format", "filter2"))
        logger.info("%s format/filter2=%s", os.path.basename(dev), text)
        if text != "config2:0-31":
            GLTCore.GLTTestResult.fail(
                f"{os.path.basename(dev)}: filter2 format is {text!r}, expected "
                "'config2:0-31'")

    dev = capable[0]
    name = os.path.basename(dev)
    events = _names(dev, "events")
    if not events:
        GLTCore.GLTTestResult.skip(f"{name}: no events exported to drive filter2")
    log_path = os.path.join(sd.log_dir, "cspmu_filter2_observe.log")
    proc = None
    try:
        proc = _start_observer(
            _observer_program([
                f"kretprobe:{_SYM_FILTER2} "
                "{ printf(\"FILTER2_RET %u\\n\", retval); }",
            ]), log_path)
        rc, output = _run_perf(perf_cmd, f"{name}/{events[0]},filter2=1/")
        if rc != 0:
            GLTCore.GLTTestResult.fail(f"{name}: perf run with filter2=1 failed: "
                                       + " ".join(output.splitlines()))
        if "<not supported>" in output or "<not counted>" in output:
            GLTCore.GLTTestResult.fail(
                f"{name}: event was not counted even though perf exited 0")
    except RuntimeError as exc:
        GLTCore.GLTTestResult.skip(f"observer could not run (environment gap): {exc}")
    except subprocess.TimeoutExpired:
        GLTCore.GLTTestResult.fail(f"{name}: perf stalled for {_PERF_TIMEOUT_SEC}s")
    finally:
        if proc is not None:
            _stop_observer(proc)
    observed = _read(log_path)
    if "FILTER2_RET" not in observed:
        GLTCore.GLTTestResult.fail(
            f"{name}: nv_cspmu_event_filter2 was never called, so the driver did "
            f"not read config2 (see {log_path})")
    logger.info("%s: driver filter2 callback observed: %s", name,
                " ".join(l for l in observed.splitlines() if "FILTER2_RET" in l))


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("stress")
def test_cspmu_reset_ev_filter_lifecycle(sd, logger):
    """Address-filter slots must be allocated and released in balance.

    Drives a TGT address-filtered event through repeated start/stop cycles while
    kprobes count config_addr_filter (allocate) and reset_ev_filter (release).
    Balanced counts plus a clean kernel log are the evidence; perf printing
    '<not supported>' or '<not counted>' is a failure even when it exits 0.
    """
    reason = _skip_reason_no_device(_TGT_GLOB)
    if reason:
        GLTCore.GLTTestResult.skip(reason)
    reason = _unavailable_observer_reason([_SYM_ALLOC, _SYM_RESET])
    if reason:
        GLTCore.GLTTestResult.skip(reason)
    perf_cmd, perf_reason = perf_utils.resolve_perf_command()
    if perf_cmd is None:
        GLTCore.GLTTestResult.skip(f"perf unavailable (environment gap): {perf_reason}")
    target = _devices(_TGT_GLOB)[0]
    name = os.path.basename(target)
    events = _names(target, "events")
    if not events:
        GLTCore.GLTTestResult.skip(f"{name}: no events exported")
    try:
        checkpoint = glt_utils.capture_kernel_log_checkpoint()
    except RuntimeError as exc:
        GLTCore.GLTTestResult.skip(f"cannot checkpoint the kernel log: {exc}")

    spec = (f"{name}/{events[0]},dst_addr_en=1,dst_addr_base=0x100000,"
            "dst_addr_mask=0xfffff/")
    log_path = os.path.join(sd.log_dir, "cspmu_reset_observe.log")
    proc = None
    try:
        proc = _start_observer(_observer_program([
            f"kprobe:{_SYM_ALLOC} {{ @alloc = count(); }}",
            f"kprobe:{_SYM_RESET} {{ @reset = count(); }}",
            "END { printf(\"ALLOC %d RESET %d\\n\", @alloc, @reset); }",
        ]), log_path)
        for cycle in range(_RESET_CYCLES):
            rc, output = _run_perf(perf_cmd, spec)
            if rc != 0:
                GLTCore.GLTTestResult.fail(
                    f"{name}: cycle {cycle} failed: " + " ".join(output.splitlines()))
            if "<not supported>" in output or "<not counted>" in output:
                GLTCore.GLTTestResult.fail(
                    f"{name}: cycle {cycle} was not counted despite exit 0")
    except RuntimeError as exc:
        GLTCore.GLTTestResult.skip(f"observer could not run (environment gap): {exc}")
    except subprocess.TimeoutExpired:
        GLTCore.GLTTestResult.fail(f"{name}: perf stalled for {_PERF_TIMEOUT_SEC}s")
    finally:
        if proc is not None:
            _stop_observer(proc)

    observed = _read(log_path)
    match = re.search(r"ALLOC (\d+) RESET (\d+)", observed)
    if not match:
        GLTCore.GLTTestResult.fail(
            f"{name}: observer produced no alloc/reset counts (see {log_path})")
    allocated, released = int(match.group(1)), int(match.group(2))
    logger.info("%s: %d cycles, addr-filter alloc=%d reset=%d",
                name, _RESET_CYCLES, allocated, released)
    if allocated == 0:
        GLTCore.GLTTestResult.fail(
            f"{name}: no address-filter slot was ever allocated, so the "
            "address-filter path was not exercised")
    if not 0 <= allocated - released <= 1:
        GLTCore.GLTTestResult.fail(
            f"{name}: address-filter slots are not balanced "
            f"(alloc={allocated}, reset={released}); possible leak or double free")

    new_log = glt_utils.get_kernel_log(checkpoint)
    errors = [line for line in new_log.splitlines()
              if any(marker in line for marker in _SLOT_ERRORS)]
    if errors:
        GLTCore.GLTTestResult.fail(
            f"{name}: driver reported slot errors during the cycles: {errors[0]}")
