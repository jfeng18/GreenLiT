#!/usr/bin/env python3
"""S2 multi-group resctrl concurrency: monitoring attribution and lifecycle.

Proves that concurrent resctrl groups behave sanely while they come and go:

* groups can be created and removed repeatedly, with nothing left behind;
* a group running a memory workload shows a clearly higher L3 occupancy than
  an idle group in the same window (attribution, not a performance SLA);
* no new BUG/WARNING/timeout records appear in the kernel log.

Method verified on the Vera DUT (2026-12-10, diag-group-occupancy.txt):
the busy group gets an explicit L3 schemata write (the current values are
written back unchanged), the workload is numactl-bound to the first NUMA node
with CPUs and runs stress-ng --vm-keep, and occupancy is sampled once per
second, summed over all mon_L3_* domains. Without these, readings can stay at
zero even though the workload is running.

This does NOT verify bandwidth/cache allocation guarantees, and it must not
run while another test is using resctrl. Groups and workers are always
cleaned up, including on failure.
"""

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from s1_soak import journal_cursor, new_kernel_errors

_GROUPS = ("s2_busy", "s2_idle")


def first_cpu_node(node_glob="/sys/devices/system/node/node*/cpulist"):
    """First NUMA node that actually owns CPUs (same choice as GreenLiT)."""
    for path in sorted(glob.glob(node_glob)):
        try:
            with open(path, encoding="utf-8") as fh:
                if fh.read().strip():
                    return int(path.split("node")[-1].split("/")[0])
        except OSError:
            continue
    return None


def l3_schemata_line(root, group):
    """Return the L3 line of a group's schemata; lines may be indented."""
    with open(Path(root) / group / "schemata", encoding="utf-8") as fh:
        for line in fh.read().splitlines():
            if line.strip().startswith("L3:"):
                return line.strip()
    return None


def echo_l3_schemata(root, group):
    """Write the current L3 schemata values back unchanged.

    An explicit write is part of the verified method for observing non-zero
    group occupancy on Vera; writing the existing values changes nothing
    about the allocation itself.
    """
    line = l3_schemata_line(root, group)
    if line is None:
        raise RuntimeError(f"{group}: no L3 line in schemata")
    with open(Path(root) / group / "schemata", "w", encoding="utf-8") as fh:
        fh.write(line + "\n")
    if l3_schemata_line(root, group) != line:
        raise RuntimeError(f"{group}: schemata readback differs")


def create_group(root, name):
    path = Path(root) / name
    path.mkdir()
    if not (path / "mon_data").is_dir():
        raise RuntimeError(f"{name}: no mon_data after creation")


def remove_group(root, name):
    path = Path(root) / name
    if path.exists():
        path.rmdir()


def read_occupancy_sum(root, group):
    """Sum llc_occupancy over all mon_L3_* domains of the group."""
    files = glob.glob(str(Path(root) / group / "mon_data"
                           / "mon_L3_*" / "llc_occupancy"))
    if not files:
        raise RuntimeError(f"{group}: no llc_occupancy files")
    total = 0
    for path in files:
        with open(path, encoding="utf-8") as fh:
            total += int(fh.read().strip())
    return total


def attribution_verdict(busy_samples, idle_samples):
    """(ok, detail): busy group must out-occupy the idle group."""
    if not busy_samples or not idle_samples:
        return False, "no occupancy samples collected"
    busy_peak, idle_peak = max(busy_samples), max(idle_samples)
    if busy_peak <= 0:
        return False, f"busy group occupancy stayed at {busy_peak}"
    if busy_peak <= idle_peak:
        return False, (f"attribution broken: busy peak {busy_peak} <= "
                       f"idle peak {idle_peak}")
    return True, f"busy peak {busy_peak} > idle peak {idle_peak}"


def sample_window(root, seconds, now=time.monotonic, sleeper=time.sleep,
                  interval=1.0):
    """Sample both groups once per interval; raises on any read error."""
    samples = {name: [] for name in _GROUPS}
    start = now()
    while now() - start < seconds:
        for name in _GROUPS:
            samples[name].append(read_occupancy_sum(root, name))
        sleeper(interval)
    return samples


def busy_command(root, name, node, seconds):
    """numactl-bound stress-ng that joins its group before exec'ing."""
    tasks = Path(root) / name / "tasks"
    return ["numactl", f"--cpunodebind={node}", f"--membind={node}",
            "sh", "-c",
            f"echo $$ > {tasks}; exec stress-ng --vm 4 --vm-bytes 256M "
            f"--vm-keep --timeout {int(seconds) + 30}s"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="/sys/fs/resctrl")
    parser.add_argument("--seconds", type=float, default=60.0,
                        help="sampling window per round")
    parser.add_argument("--rounds", type=int, default=3,
                        help="create/sample/remove cycles (leak check)")
    parser.add_argument("--out", required=True, help="evidence directory")
    args = parser.parse_args(argv)

    for cli in ("numactl", "stress-ng"):
        if shutil.which(cli) is None:
            print(f"FAIL: '{cli}' CLI not available")
            return 2
    if not (Path(args.root) / "info").is_dir():
        print(f"FAIL: {args.root} is not a mounted resctrl filesystem; "
              "mount -t resctrl resctrl /sys/fs/resctrl first")
        return 2
    node = first_cpu_node()
    if node is None:
        print("FAIL: no NUMA node with CPUs found")
        return 2

    cursor = journal_cursor()
    if cursor is None:
        print("FAIL: cannot obtain a journal cursor")
        return 2
    os.makedirs(args.out, exist_ok=True)

    results = {"rounds": [], "node": node}
    failed = False
    try:
        for round_no in range(1, args.rounds + 1):
            workers = []
            try:
                for name in _GROUPS:
                    create_group(args.root, name)
                    echo_l3_schemata(args.root, name)
                workers.append(subprocess.Popen(
                    busy_command(args.root, "s2_busy", node, args.seconds),
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                idle = subprocess.Popen(["sleep", str(args.seconds + 60)])
                workers.append(idle)
                with open(Path(args.root) / "s2_idle" / "tasks", "w",
                          encoding="utf-8") as fh:
                    fh.write(str(idle.pid))
                samples = sample_window(args.root, args.seconds)
            finally:
                for proc in workers:
                    proc.terminate()
                for proc in workers:
                    proc.wait()
                for name in _GROUPS:
                    remove_group(args.root, name)

            ok, detail = attribution_verdict(samples["s2_busy"],
                                             samples["s2_idle"])
            leftover = [name for name in _GROUPS
                        if (Path(args.root) / name).exists()]
            if leftover:
                ok, detail = False, f"leftover groups: {leftover}"
            results["rounds"].append({
                "round": round_no,
                "busy_peak": max(samples["s2_busy"], default=0),
                "idle_peak": max(samples["s2_idle"], default=0),
                "samples": len(samples["s2_busy"]),
                "ok": ok, "detail": detail,
            })
            print(f"round {round_no}: {'ok' if ok else 'FAIL'}: {detail}")
            if not ok:
                failed = True
                break
    except (OSError, RuntimeError) as exc:
        print(f"FAIL: {exc}")
        return 1

    errors = new_kernel_errors(cursor)
    if errors is None:
        print("FAIL: cannot read the kernel log for the window")
        return 2
    with open(os.path.join(args.out, "kernel-new.log"), "w",
              encoding="utf-8") as fh:
        fh.write("\n".join(errors))
    with open(os.path.join(args.out, "summary.json"), "w",
              encoding="utf-8") as fh:
        json.dump(results, fh, indent=2)
    if errors:
        print(f"FAIL: {len(errors)} new kernel error line(s)")
        return 1
    if failed:
        return 1
    print(f"PASS: {args.rounds} round(s), attribution held, groups cleaned, "
          f"no new kernel errors; evidence in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
