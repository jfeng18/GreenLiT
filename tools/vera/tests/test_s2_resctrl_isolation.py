# SPDX-License-Identifier: GPL-2.0
"""Unit tests for tools/vera/s2_resctrl_isolation.py (offline, no target)."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "s2_resctrl_isolation",
    Path(__file__).resolve().parents[1] / "s2_resctrl_isolation.py")
s2 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s2)


def make_group(root, name, domain="mon_L3_01", value="0"):
    path = Path(root) / name / "mon_data" / domain
    path.mkdir(parents=True)
    (path / "llc_occupancy").write_text(value + "\n")


def test_find_mon_domain(tmp_path):
    assert s2.find_mon_domain(tmp_path) is None
    (tmp_path / "mon_data").mkdir()
    assert s2.find_mon_domain(tmp_path) is None
    (tmp_path / "mon_data" / "mon_L3_02").mkdir()
    (tmp_path / "mon_data" / "mon_L3_01").mkdir()
    assert s2.find_mon_domain(tmp_path) == "mon_L3_01"


def test_read_occupancy(tmp_path):
    make_group(tmp_path, "s2_busy", value="4096")
    assert s2.read_occupancy(tmp_path, "s2_busy", "mon_L3_01") == 4096


def test_attribution_verdict():
    assert s2.attribution_verdict([10, 40], [0, 2])[0]
    assert not s2.attribution_verdict([0, 0], [0, 0])[0]
    assert not s2.attribution_verdict([5, 5], [5, 9])[0]
    assert not s2.attribution_verdict([], [])[0]


def test_create_group_requires_mon_data(tmp_path):
    with pytest.raises(RuntimeError):
        s2.create_group(tmp_path, "s2_busy")


def test_remove_group(tmp_path):
    s2.remove_group(tmp_path, "absent")  # must not raise
    # A real resctrl group is removed with rmdir; its pseudo-files are
    # virtual, so the test uses an empty directory.
    (tmp_path / "s2_busy").mkdir()
    s2.remove_group(tmp_path, "s2_busy")
    assert not (tmp_path / "s2_busy").exists()


def test_sample_window_collects_both_groups(tmp_path):
    make_group(tmp_path, "s2_busy", value="100")
    make_group(tmp_path, "s2_idle", value="2")
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    def sleep(seconds):
        clock["t"] += seconds

    samples = s2.sample_window(tmp_path, "mon_L3_01", 3.0,
                               now=now, sleeper=sleep)
    assert samples["s2_busy"] == [100, 100, 100]
    assert samples["s2_idle"] == [2, 2, 2]


def test_sample_window_propagates_read_errors(tmp_path):
    make_group(tmp_path, "s2_busy", value="100")
    clock = {"t": 0.0}
    with pytest.raises(OSError):
        s2.sample_window(tmp_path, "mon_L3_01", 3.0,
                         now=lambda: clock["t"],
                         sleeper=lambda s: clock.update(t=clock["t"] + s))
