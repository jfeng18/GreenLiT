# SPDX-License-Identifier: GPL-2.0
"""Unit tests for tools/vera/test_env_preflight.py (read-only, offline)."""

import importlib.util
import subprocess
from pathlib import Path
from unittest import mock

import pytest

spec = importlib.util.spec_from_file_location(
    "test_env_preflight",
    Path(__file__).resolve().parents[1] / "test_env_preflight.py")
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)

OK, WARN, FAIL = preflight.OK, preflight.WARN, preflight.FAIL


def completed(stdout="", returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr="")


def test_kernel_release_match_and_mismatch():
    assert preflight.check_kernel_release("x", uname="x").status == OK
    assert preflight.check_kernel_release("x", uname="y").status == FAIL
    assert preflight.check_kernel_release(None, uname="y").status == OK


def test_perf_ok_when_vendor_event_present():
    runner = mock.Mock(side_effect=[completed("perf version x\n"),
                                    completed("... l1d_prf_accuracy ...")])
    assert preflight.check_perf(runner=runner).status == OK


def test_perf_fails_when_vendor_event_missing():
    runner = mock.Mock(side_effect=[completed("perf version x\n"),
                                    completed("unrelated")])
    result = preflight.check_perf(runner=runner)
    assert result.status == FAIL
    assert "vendor events" in result.detail


def test_perf_fails_on_exec_error():
    runner = mock.Mock(side_effect=OSError("no perf"))
    assert preflight.check_perf(runner=runner).status == FAIL


def test_greenlit_detects_wrong_copy():
    which = mock.Mock(return_value="/usr/bin/glt-test-suite")
    runner = mock.Mock(return_value=completed("arm64:test_other"))
    result = preflight.check_greenlit(["arm64:test_cspmu_identifier_abi"],
                                      runner=runner, which=which)
    assert result.status == FAIL
    assert "different GreenLiT copy" in result.detail


def test_greenlit_ok_and_missing_binary():
    which = mock.Mock(return_value="/usr/bin/glt-test-suite")
    runner = mock.Mock(return_value=completed("arm64:test_cspmu_identifier_abi"))
    assert preflight.check_greenlit(["arm64:test_cspmu_identifier_abi"],
                                    runner=runner, which=which).status == OK
    assert preflight.check_greenlit(["x"], which=mock.Mock(return_value=None)).status == FAIL


def test_kconfig_match_mismatch_and_unreadable():
    text = "CONFIG_A=y\n# CONFIG_B is not set\n"
    assert preflight.check_kconfig({"CONFIG_A": "y"}, release="r",
                                   reader=lambda p: text).status == OK
    assert preflight.check_kconfig({"CONFIG_B": "y"}, release="r",
                                   reader=lambda p: text).status == WARN

    def missing(path):
        raise OSError("absent")
    assert preflight.check_kconfig({"CONFIG_A": "y"}, release="r", reader=missing).status == FAIL


def test_leftover_modules():
    assert preflight.check_leftover_modules(["vfio"],
                                            reader=lambda p: "").status == OK
    result = preflight.check_leftover_modules(["vfio_pci"],
                                              reader=lambda p: "vfio_pci 1 0\n")
    assert result.status == WARN


def test_cmdline_baseline_and_drift():
    reader = lambda p: "ro quiet irqchip.gicv3_pseudo_nmi=1"
    assert preflight.check_cmdline(["quiet"], [], reader=reader).status == OK
    assert preflight.check_cmdline(["quiet"], ["hpmmiosize"], reader=reader).status == OK
    drift = lambda p: "ro pci=hpmmiosize=12M"
    assert preflight.check_cmdline([], ["hpmmiosize"], reader=drift).status == WARN


def test_resctrl_mount_check():
    mounted = "resctrl /sys/fs/resctrl resctrl rw 0 0\n"
    assert preflight.check_resctrl_mounted(reader=lambda p: mounted).status == OK
    assert preflight.check_resctrl_mounted(reader=lambda p: "").status == WARN


def test_main_fails_when_any_check_fails(monkeypatch):
    monkeypatch.setattr(preflight, "check_kernel_release",
                        lambda expect: preflight.Result("k", FAIL, "bad"))
    assert preflight.main([]) == 1


def test_main_ok_when_all_pass(monkeypatch):
    for name in ("check_kernel_release", "check_perf", "check_kconfig",
                 "check_leftover_modules", "check_cmdline"):
        monkeypatch.setattr(preflight, name, lambda *a, **k: preflight.Result("x", OK, ""))
    monkeypatch.setattr(preflight, "check_greenlit",
                        lambda *a, **k: preflight.Result("g", OK, ""))
    assert preflight.main([]) == 0
