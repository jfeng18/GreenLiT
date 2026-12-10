#!/usr/bin/env python3
"""S1 single-function soak: repeated PMU counting with drift and log checks.

Not "it did not crash". A soak only passes when all of these hold:

* every iteration of the chosen perf event is counted (no error, and no
  '<not supported>' / '<not counted>' in the output);
* the kernel log gains no new BUG/WARNING/timeout records between the start and
  end journal cursors;
* one final single-point run behaves exactly like the first one.

Kernel logs are read through journalctl cursors. Nothing here writes to
sysfs/procfs, loads modules, changes configuration or reboots the target.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time

_PERF_TIMEOUT = 30
_LOG_MARKERS = ("BUG:", "WARNING:", "CMD_SYNC timeout", "hard LOCKUP",
                "soft lockup", "I2C transfer timed out")


def _run(cmd, timeout=_PERF_TIMEOUT):
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, check=False)


def journal_cursor(runner=_run):
    """Return the current journal cursor, or None when unavailable."""
    try:
        proc = runner(["journalctl", "--no-pager", "-b0", "-k", "-n1",
                       "-o", "json", "--show-cursor"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        try:
            cursor = json.loads(line).get("__CURSOR")
        except json.JSONDecodeError:
            continue
        if cursor:
            return cursor
    return None


def new_kernel_errors(cursor, runner=_run):
    """Return new kernel log lines containing a known error marker."""
    if cursor is None:
        return None
    proc = runner(["journalctl", "--no-pager", "-b0", "-k",
                   f"--after-cursor={cursor}", "-o", "cat"])
    if proc.returncode != 0:
        return None
    return [line for line in proc.stdout.splitlines()
            if any(marker in line for marker in _LOG_MARKERS)]


def one_count(perf_cmd, event, runner=_run):
    """Return (ok, detail) for one short perf stat of the event.

    System-wide (-a) is required: uncore PMUs only count on the CPUs they are
    affiliated with, and a workload pinned elsewhere would never be counted.
    """
    try:
        proc = runner([perf_cmd, "stat", "-x", ",", "-a", "-e", event,
                       "--", "true"])
    except subprocess.TimeoutExpired:
        return False, f"perf stalled for {_PERF_TIMEOUT}s"
    except OSError as exc:
        return False, str(exc)
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        return False, " ".join(output.splitlines())
    if "<not supported>" in output or "<not counted>" in output:
        return False, "event was not counted"
    return True, "counted"


def one_cmd(cmd, runner=_run):
    """Return (ok, detail) for one iteration of an arbitrary probe command.

    Used for non-perf probes (resctrl reads, SPE capture, ...). The pass rule is
    the same as for perf: exit 0 and no "not supported/not counted" output.
    """
    try:
        proc = runner(cmd)
    except subprocess.TimeoutExpired:
        return False, f"probe stalled for {_PERF_TIMEOUT}s"
    except OSError as exc:
        return False, str(exc)
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        return False, " ".join(output.splitlines())
    if "<not supported>" in output or "<not counted>" in output:
        return False, "probe reported not supported/not counted"
    return True, "ok"


def run_soak(duration_sec, probe, runner=_run, now=time.monotonic,
             sleeper=time.sleep, max_iterations=None):
    """Soak the probe callable, returning a stats dict with a verdict."""
    stats = {"iterations": 0, "failed": 0, "first_failure": None}
    start = now()
    while True:
        if max_iterations is not None and stats["iterations"] >= max_iterations:
            break
        if now() - start >= duration_sec:
            break
        ok, detail = probe()
        stats["iterations"] += 1
        if not ok:
            stats["failed"] += 1
            if stats["first_failure"] is None:
                stats["first_failure"] = f"iteration {stats['iterations']}: {detail}"
            # A failure on the very first iteration means the setup is wrong
            # (bad path, unmounted resctrl, unsupported event). Stop immediately
            # instead of burning the whole time budget on a broken probe.
            if stats["iterations"] == 1:
                stats["aborted_on_first_iteration"] = True
                break
        sleeper(0)
    stats["elapsed_sec"] = now() - start
    return stats


def run_many(probes, duration_sec, max_iterations=None):
    """Run several probes concurrently in one shared observation window.

    Returns {name: stats}. A single journal cursor is taken by the caller around
    the whole window, so kernel errors are attributed to the combination, not to
    whichever probe happened to fail first.
    """
    results = {}
    threads = []

    def worker(name, probe):
        results[name] = run_soak(duration_sec, probe, max_iterations=max_iterations)

    for name, probe in probes.items():
        thread = threading.Thread(target=worker, args=(name, probe), daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join()
    return results


def run_multi(args):
    """Soak several probes in one window and write an evidence bundle."""
    probes = {}
    for item in args.probe:
        name, _, cmd = item.partition("=")
        if not name or not cmd:
            raise SystemExit(f"--probe expects NAME=CMD, got {item!r}")
        probes[name] = (lambda cmd=cmd: one_cmd(shlex.split(cmd)))
    if not probes:
        raise SystemExit("no probes given")

    out = args.out or f"soak-{time.strftime('%Y%m%d-%H%M%S')}"
    os.makedirs(out, exist_ok=True)

    cursor = journal_cursor()
    if cursor is None:
        print("FAIL: cannot obtain a journal cursor; cannot observe the kernel log")
        return 2

    results = run_many(probes, args.minutes * 60, args.max_iterations)
    errors = new_kernel_errors(cursor)

    failed = False
    for name, stats in results.items():
        ok, detail = probes[name]()
        print(f"{name}: iterations={stats['iterations']} failed={stats['failed']} "
              f"post_control={'ok' if ok else detail}")
        if stats["failed"] or not ok:
            failed = True

    if errors is None:
        print("FAIL: cannot read the kernel log for the soak window")
        return 2
    with open(os.path.join(out, "kernel-new.log"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(errors))
    with open(os.path.join(out, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=2)
    if errors:
        print(f"FAIL: {len(errors)} new kernel error line(s); see {out}/kernel-new.log")
        return 1
    if failed:
        return 1
    print(f"PASS: all probes stable; evidence in {out}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event",
                        help="perf event spec, e.g. nvidia_pcie_pmu_0_rc_0/cycles/")
    parser.add_argument("--cmd",
                        help="arbitrary probe command to run repeatedly instead")
    parser.add_argument("--minutes", type=float, default=30.0)
    parser.add_argument("--perf", default="perf")
    parser.add_argument("--max-iterations", type=int)
    parser.add_argument("--probe", action="append", default=[],
                        help="NAME=CMD to soak concurrently with other probes")
    parser.add_argument("--out", help="directory for the evidence bundle")
    args = parser.parse_args(argv)

    if args.probe:
        return run_multi(args)

    if bool(args.event) == bool(args.cmd):
        parser.error("give exactly one of --event or --cmd")
    if args.cmd:
        probe_cmd = shlex.split(args.cmd)
        probe = lambda: one_cmd(probe_cmd)
    else:
        probe = lambda: one_count(args.perf, args.event)

    cursor = journal_cursor()
    if cursor is None:
        print("FAIL: cannot obtain a journal cursor; cannot observe the kernel log")
        return 2

    print(f"soaking {args.event or args.cmd} for {args.minutes} minute(s)")
    stats = run_soak(args.minutes * 60, probe, max_iterations=args.max_iterations)
    print(f"iterations={stats['iterations']} failed={stats['failed']} "
          f"elapsed={stats['elapsed_sec']:.1f}s")

    errors = new_kernel_errors(cursor)
    if errors is None:
        print("FAIL: cannot read the kernel log for the soak window")
        return 2
    if errors:
        print(f"FAIL: {len(errors)} new kernel error line(s), first: {errors[0]}")
        return 1
    if stats["failed"]:
        print(f"FAIL: {stats['first_failure']}")
        return 1

    # A soak that ends in a different state than it started is not a pass.
    ok, detail = probe()
    if not ok:
        print(f"FAIL: the post-soak single-point run differs: {detail}")
        return 1
    print("PASS: counting stayed stable and no new kernel errors appeared")
    return 0


if __name__ == "__main__":
    sys.exit(main())
