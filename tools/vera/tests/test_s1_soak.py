# SPDX-License-Identifier: GPL-2.0
"""Unit tests for tools/vera/s1_soak.py (offline, no target access)."""

import importlib.util
import subprocess
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "s1_soak", Path(__file__).resolve().parents[1] / "s1_soak.py")
soak = importlib.util.module_from_spec(spec)
spec.loader.exec_module(soak)


def completed(stdout="", returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr="")


def test_one_count_ok():
    runner = mock.Mock(return_value=completed("10,,"))
    ok, _ = soak.one_count("perf", "pmu/cycles/", runner)
    assert ok
    # Uncore PMUs only count on their affiliated CPUs, so -a is mandatory.
    assert "-a" in runner.call_args[0][0]


def test_one_count_rejects_error_and_not_counted():
    assert not soak.one_count("perf", "e", mock.Mock(
        return_value=completed("bad", returncode=1)))[0]
    assert not soak.one_count("perf", "e", mock.Mock(
        return_value=completed("<not supported>")))[0]
    assert not soak.one_count("perf", "e", mock.Mock(
        return_value=completed("<not counted>")))[0]


def test_one_count_timeout_is_failure():
    runner = mock.Mock(side_effect=subprocess.TimeoutExpired("perf", 30))
    ok, detail = soak.one_count("perf", "e", runner)
    assert not ok and "stalled" in detail


def test_journal_cursor_unavailable():
    assert soak.journal_cursor(runner=mock.Mock(
        return_value=completed("", returncode=1))) is None
    assert soak.journal_cursor(runner=mock.Mock(
        side_effect=OSError("absent"))) is None


def test_new_kernel_errors_detects_markers():
    runner = mock.Mock(return_value=completed(
        "normal line\nkernel: BUG: something\n"))
    errors = soak.new_kernel_errors("cursor", runner)
    assert len(errors) == 1 and "BUG:" in errors[0]
    assert soak.new_kernel_errors(None, runner) is None


def test_run_soak_counts_iterations_and_failures():
    runner = mock.Mock(return_value=completed("1,,"))
    probe = lambda: soak.one_count("perf", "e", runner)
    stats = soak.run_soak(3600, probe, max_iterations=5, sleeper=lambda s: None)
    assert stats["iterations"] == 5 and stats["failed"] == 0


def test_run_soak_aborts_when_first_iteration_fails():
    """A wrong path or an unmounted filesystem must not burn the whole budget."""
    runner = mock.Mock(return_value=completed("<not counted>"))
    probe = lambda: soak.one_count("perf", "e", runner)
    stats = soak.run_soak(3600, probe, max_iterations=3, sleeper=lambda s: None)
    assert stats["iterations"] == 1
    assert stats["failed"] == 1
    assert stats["aborted_on_first_iteration"]


def test_run_soak_continues_after_later_failures():
    calls = {"n": 0}

    def probe():
        calls["n"] += 1
        return (calls["n"] == 1, "later failure")

    stats = soak.run_soak(3600, probe, max_iterations=4, sleeper=lambda s: None)
    assert stats["iterations"] == 4
    assert stats["failed"] == 3


def test_main_pass_path(monkeypatch):
    monkeypatch.setattr(soak, "journal_cursor", lambda: "cursor")
    monkeypatch.setattr(soak, "run_soak",
                        lambda *a, **k: {"iterations": 4, "failed": 0,
                                         "first_failure": None, "elapsed_sec": 1.0})
    monkeypatch.setattr(soak, "new_kernel_errors", lambda c: [])
    monkeypatch.setattr(soak, "one_count", lambda *a: (True, "counted"))
    assert soak.main(["--event", "pmu/cycles/"]) == 0


def test_main_fails_on_new_kernel_errors(monkeypatch):
    monkeypatch.setattr(soak, "journal_cursor", lambda: "cursor")
    monkeypatch.setattr(soak, "run_soak",
                        lambda *a, **k: {"iterations": 4, "failed": 0,
                                         "first_failure": None, "elapsed_sec": 1.0})
    monkeypatch.setattr(soak, "new_kernel_errors",
                        lambda c: ["kernel: BUG: x"])
    assert soak.main(["--event", "e"]) == 1


def test_main_fails_when_post_soak_run_differs(monkeypatch):
    monkeypatch.setattr(soak, "journal_cursor", lambda: "cursor")
    monkeypatch.setattr(soak, "run_soak",
                        lambda *a, **k: {"iterations": 4, "failed": 0,
                                         "first_failure": None, "elapsed_sec": 1.0})
    monkeypatch.setattr(soak, "new_kernel_errors", lambda c: [])
    monkeypatch.setattr(soak, "one_count", lambda *a: (False, "not counted"))
    assert soak.main(["--event", "e"]) == 1


def test_main_fails_without_journal_cursor(monkeypatch):
    monkeypatch.setattr(soak, "journal_cursor", lambda: None)
    assert soak.main(["--event", "e"]) == 2


def test_run_many_collects_each_probe():
    probes = {"a": lambda: (True, ""), "b": lambda: (True, "")}
    results = soak.run_many(probes, 3600, max_iterations=2)
    assert set(results) == {"a", "b"}
    assert all(s["iterations"] == 2 and s["failed"] == 0 for s in results.values())


def test_run_multi_writes_evidence_and_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(soak, "journal_cursor", lambda: "cursor")
    monkeypatch.setattr(soak, "new_kernel_errors", lambda c: [])
    monkeypatch.setattr(soak, "one_cmd", lambda cmd: (True, ""))
    args = mock.Mock(probe=["a=true", "b=true"], minutes=0.001,
                     out=str(tmp_path), max_iterations=2)
    assert soak.run_multi(args) == 0
    assert (tmp_path / "summary.json").exists()
    assert (tmp_path / "kernel-new.log").exists()


def test_run_multi_fails_on_new_kernel_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(soak, "journal_cursor", lambda: "cursor")
    monkeypatch.setattr(soak, "new_kernel_errors", lambda c: ["BUG: x"])
    monkeypatch.setattr(soak, "one_cmd", lambda cmd: (True, ""))
    args = mock.Mock(probe=["a=true"], minutes=0.001, out=str(tmp_path),
                     max_iterations=1)
    assert soak.run_multi(args) == 1
