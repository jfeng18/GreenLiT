# SPDX-License-Identifier: GPL-2.0
"""Offline ABI checks for tools/vera/perf_open_probe.py."""

import ctypes
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "perf_open_probe", Path(__file__).resolve().parents[1] / "perf_open_probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_arm64_syscall_numbers_match_native_uapi():
    assert probe.SYS_GETPID == 172
    assert probe.SYS_PERF_EVENT_OPEN == 241


def test_perf_event_attr_layout_is_64_bit_linux_abi():
    assert ctypes.sizeof(probe.PerfEventAttr) == 128
    assert probe.PerfEventAttr.config1.offset == 56
    assert probe.PerfEventAttr.config2.offset == 64
