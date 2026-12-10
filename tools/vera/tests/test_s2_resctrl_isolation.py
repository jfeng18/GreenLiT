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


def make_group(root, name, domains=("mon_L3_01", "mon_L3_02"), value="0"):
    for domain in domains:
        path = Path(root) / name / "mon_data" / domain
        path.mkdir(parents=True)
        (path / "llc_occupancy").write_text(value + "\n")


def test_first_cpu_node(tmp_path):
    for node, cpus in ((0, ""), (1, "88-175"), (2, "")):
        path = tmp_path / f"node{node}"
        path.mkdir()
        (path / "cpulist").write_text(cpus + "\n")
    assert s2.first_cpu_node(str(tmp_path / "node*" / "cpulist")) == 1
    assert s2.first_cpu_node(str(tmp_path / "missing*" / "cpulist")) is None


def test_l3_schemata_line_tolerates_indent(tmp_path):
    group = tmp_path / "s2_busy"
    group.mkdir()
    # Real resctrl schemata lines are indented; '^L3:' anchoring misses them.
    (group / "schemata").write_text("    L3:1=ffff;2=ffff\n    MB:0=100\n")
    assert s2.l3_schemata_line(tmp_path, "s2_busy") == "L3:1=ffff;2=ffff"
    (group / "schemata").write_text("    MB:0=100\n")
    assert s2.l3_schemata_line(tmp_path, "s2_busy") is None


def test_echo_l3_schemata_writes_back_unchanged(tmp_path):
    group = tmp_path / "s2_busy"
    group.mkdir()
    (group / "schemata").write_text("    L3:1=ffff;2=ffff\n")
    s2.echo_l3_schemata(tmp_path, "s2_busy")
    assert (group / "schemata").read_text() == "L3:1=ffff;2=ffff\n"
    (group / "schemata").write_text("    MB:0=100\n")
    with pytest.raises(RuntimeError):
        s2.echo_l3_schemata(tmp_path, "s2_busy")


def test_read_occupancy_sum_all_domains(tmp_path):
    make_group(tmp_path, "s2_busy", value="100")
    assert s2.read_occupancy_sum(tmp_path, "s2_busy") == 200
    with pytest.raises(RuntimeError):
        s2.read_occupancy_sum(tmp_path, "absent")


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

    samples = s2.sample_window(tmp_path, 3.0, now=now, sleeper=sleep)
    assert samples["s2_busy"] == [200, 200, 200]
    assert samples["s2_idle"] == [4, 4, 4]


def test_sample_window_propagates_read_errors(tmp_path):
    make_group(tmp_path, "s2_busy", value="100")
    clock = {"t": 0.0}
    with pytest.raises(RuntimeError):
        s2.sample_window(tmp_path, 3.0, now=lambda: clock["t"],
                         sleeper=lambda s: clock.update(t=clock["t"] + s))


def test_busy_command_matches_verified_method():
    cmd = s2.busy_command("/sys/fs/resctrl", "s2_busy", 0, 60.0)
    assert cmd[:3] == ["numactl", "--cpunodebind=0", "--membind=0"]
    shell = cmd[-1]
    assert "echo $$ > /sys/fs/resctrl/s2_busy/tasks" in shell
    assert "--vm-keep" in shell and "--timeout 90s" in shell
