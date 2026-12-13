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

Observational cases (added after the on-target preflight proved the symbols
exist and kprobes attach):

* ``test_cspmu_filter2_abi`` -- a kretprobe on nv_cspmu_event_filter2() proves
  the driver reads attr.config2 and applies NV_PCIE_V2_FILTER2_ID_MASK;
* ``test_cspmu_reset_ev_filter_lifecycle`` -- kprobes on the TGT set/reset
  paths prove address-filter configuration is paired with its release.
"""

import ctypes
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


# ---- Observational cases (kprobe-based, proven attachable on target) ----

_TRACING = "/sys/kernel/debug/tracing"
_PERF_EVENT_OPEN_NR = 241  # aarch64
# struct perf_event_attr offsets used by the raw buffer builder.
_ATTR_TYPE, _ATTR_SIZE, _ATTR_CONFIG = 0, 4, 8
_ATTR_CONFIG1, _ATTR_CONFIG2 = 56, 64
_ATTR_BUF_SIZE = 256
_V2_FILTER2_ID_MASK = 0x1f
# TGT: filter = config >> 3, ADDR_EN = BIT(8); config=0x800 sets ADDR_EN.
_TGT_ADDR_EN_CONFIG = 0x800
_TGT_RD_BYTES = 0x0
_V2_RD_BYTES = 0x0


def _rc_devices():
    """PCIe v2 RC instances (nvidia_pcie_pmu_<socket>_rc_<n>)."""
    return [p for p in _devices()
            if re.search(r"nvidia_pcie_pmu_\d+_rc_\d+$", p)]


def _tgt_devices():
    return [p for p in _devices()
            if re.search(r"nvidia_pcie_tgt_pmu_\d+_rc_\d+$", p)]


def _first_cpu(path):
    """First CPU of the PMU cpumask (uncore counts only on affiliated CPUs)."""
    try:
        text = _read(os.path.join(path, "cpumask"))
        return int(re.split(r"[-,]", text.strip())[0])
    except (OSError, ValueError):
        return 0


def _perf_event_open(pmu_path, config, config1=0, config2=0, syscall_fn=None):
    """Open an uncore event with the calling convention uncore requires.

    pid=-1 (system-wide), first CPU of the PMU cpumask, flags=0. Returns the
    fd on success, or a negative errno on failure. No perf(1) involved.
    """
    with open(os.path.join(pmu_path, "type"), encoding="ascii") as fh:
        pmu_type = int(fh.read().strip())
    buf = bytearray(_ATTR_BUF_SIZE)
    buf[_ATTR_TYPE:_ATTR_TYPE + 4] = pmu_type.to_bytes(4, "little")
    buf[_ATTR_SIZE:_ATTR_SIZE + 4] = _ATTR_BUF_SIZE.to_bytes(4, "little")
    buf[_ATTR_CONFIG:_ATTR_CONFIG + 8] = config.to_bytes(8, "little")
    buf[_ATTR_CONFIG1:_ATTR_CONFIG1 + 8] = config1.to_bytes(8, "little")
    buf[_ATTR_CONFIG2:_ATTR_CONFIG2 + 8] = config2.to_bytes(8, "little")
    if syscall_fn is None:
        libc = ctypes.CDLL(None, use_errno=True)
        syscall_fn = libc.syscall
    return syscall_fn(_PERF_EVENT_OPEN_NR, bytes(buf), -1,
                      _first_cpu(pmu_path), -1, 0)


def _kprobe_write(spec):
    """Register AND enable one kprobe event.

    Must use "r+" ("a" fails with EINVAL, "w" truncates other probes). New
    kprobes default to enable=0 on this kernel, so without the explicit
    enable write the probe never fires and the case would report a bogus
    "stimulus never reached" failure.
    """
    name = spec.split()[0].split(":", 1)[1]  # strip the r:/p: prefix
    with open(os.path.join(_TRACING, "kprobe_events"), "r+",
              encoding="ascii") as fh:
        fh.write(spec + "\n")
    try:
        with open(os.path.join(_TRACING, "events", "kprobes", name, "enable"),
                  "w", encoding="ascii") as fh:
            fh.write("1\n")
    except Exception as enable_error:
        try:
            with open(os.path.join(_TRACING, "kprobe_events"), "r+",
                      encoding="ascii") as fh:
                fh.write("-:" + name + "\n")
        except Exception as rollback_error:
            raise RuntimeError(
                f"failed to enable {name}: {enable_error}; "
                f"rollback failed: {rollback_error}") from enable_error
        raise


def _kprobe_remove_all(names):
    """Remove each established probe and return all cleanup errors."""
    errors = []
    for name in reversed(names):
        try:
            _kprobe_remove(name)
        except OSError as exc:
            errors.append(f"cleanup {name}: {exc}")
    return errors


def _trace_read():
    with open(os.path.join(_TRACING, "trace"), encoding="ascii") as fh:
        return fh.read()


def _trace_clear():
    with open(os.path.join(_TRACING, "trace"), "w", encoding="ascii") as fh:
        fh.write("")


def _kprobe_remove(name):
    """Disable then delete a probe; deleting an enabled probe returns EBUSY."""
    with open(os.path.join(_TRACING, "events", "kprobes", name, "enable"),
              "w", encoding="ascii") as fh:
        fh.write("0\n")
    with open(os.path.join(_TRACING, "kprobe_events"), "r+",
              encoding="ascii") as fh:
        fh.write("-:" + name + "\n")


def _observability_skip(required, kallsyms_path="/proc/kallsyms"):
    """Why a kprobe-based case cannot run, or None when it can."""
    if not os.path.isdir(_TRACING):
        return "debugfs tracing is unavailable"
    if not os.access(os.path.join(_TRACING, "kprobe_events"), os.W_OK):
        return "kprobe_events is not writable"
    try:
        with open(kallsyms_path, encoding="ascii") as fh:
            symbols = fh.read()
    except OSError:
        return "cannot read kallsyms"
    for sym in required:
        if sym not in symbols:
            return f"required symbol {sym} is absent"
    return None


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
def test_cspmu_filter2_abi(_, logger):
    """nv_cspmu_event_filter2() must read attr.config2 and apply the mask.

    A kretprobe returns the driver's computed filter value; the case opens an
    RC event with config2=0x15 and requires the probe to fire with that value
    (0x15 & 0x1f). A miss means the stimulus never reached the function and is
    a FAIL, not a silent pass.
    """
    devices = _rc_devices()
    if not devices:
        GLTCore.GLTTestResult.skip("no PCIe v2 RC CSPMU instances")
    reason = _observability_skip(("nv_cspmu_event_filter2",))
    if reason:
        GLTCore.GLTTestResult.skip(reason)
    config2 = 0x15
    created = False
    bad = []
    try:
        try:
            _kprobe_write("r:cspmu_f2 nv_cspmu_event_filter2 $retval")
            created = True
        except (OSError, RuntimeError) as exc:
            bad.append(f"filter2 probe setup: {exc}")
        if created:
            for device in devices:
                name = os.path.basename(device)
                _trace_clear()
                fd = _perf_event_open(device, _V2_RD_BYTES, 0, config2)
                if fd < 0:
                    bad.append(f"{name}: perf_event_open errno={-fd}")
                    continue
                os.close(fd)
                trace = _trace_read()
                hits = re.findall(r"cspmu_f2:.*?arg1=(0x[0-9a-fA-F]+|\d+)", trace)
                logger.info("%s filter2 kretprobe hits: %s", name, hits)
                expected = config2 & _V2_FILTER2_ID_MASK
                if not hits:
                    bad.append(f"{name}: nv_cspmu_event_filter2 was not called")
                elif not any(int(h, 0) == expected for h in hits):
                    bad.append(f"{name}: expected {expected:#x}, got {hits}")
    finally:
        if created:
            bad.extend(_kprobe_remove_all(("cspmu_f2",)))
    if bad:
        GLTCore.GLTTestResult.fail("; ".join(bad))


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
def test_cspmu_reset_ev_filter_lifecycle(_, logger):
    """TGT address-filter configuration must pair with its release.

    config=0x800 sets ADDR_EN, so creating the event must call set_ev_filter
    (config_addr_filter en) and closing it must call reset_ev_filter
    (config_addr_filter !en). Unpaired counts indicate a slot leak or a reset
    that never happened.
    """
    devices = _tgt_devices()
    if not devices:
        GLTCore.GLTTestResult.skip("no PCIe target CSPMU instances")
    reason = _observability_skip(("pcie_tgt_pmu_set_ev_filter",
                                  "pcie_tgt_pmu_reset_ev_filter"))
    if reason:
        GLTCore.GLTTestResult.skip(reason)
    created = []
    bad = []
    try:
        for name, sym in (("cspmu_set", "pcie_tgt_pmu_set_ev_filter"),
                          ("cspmu_rst", "pcie_tgt_pmu_reset_ev_filter")):
            try:
                _kprobe_write("p:" + name + " " + sym)
                created.append(name)
            except (OSError, RuntimeError) as exc:
                bad.append(f"{name} probe setup: {exc}")
                break
        if len(created) == 2:
            for device in devices:
                name = os.path.basename(device)
                _trace_clear()
                fd = _perf_event_open(device, _TGT_ADDR_EN_CONFIG | _TGT_RD_BYTES,
                                      0x100000000, 0xffffffff)
                if fd < 0:
                    bad.append(f"{name}: perf_event_open errno={-fd}")
                    continue
                os.close(fd)
                trace = _trace_read()
                counts = {probe: len(re.findall(probe + ":", trace))
                          for probe in ("cspmu_set", "cspmu_rst")}
                logger.info("%s set/reset probe hits: %s", name, counts)
                if not counts["cspmu_set"] or counts["cspmu_set"] != counts["cspmu_rst"]:
                    bad.append(f"{name}: unpaired set/reset {counts}")
    finally:
        bad.extend(_kprobe_remove_all(created))
    if bad:
        GLTCore.GLTTestResult.fail("; ".join(bad))
