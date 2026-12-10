#!/usr/bin/env python3
"""S2 multi-group resctrl concurrency: monitoring attribution and lifecycle.

This is the second layer of S2. The three-probe soak proves that independent
observation channels survive running concurrently; this script proves that
concurrent resctrl groups behave sanely while they come and go:

* groups can be created and removed repeatedly, with nothing left behind;
* a group running a memory workload shows a clearly higher L3 occupancy than
  an idle group in the same window (attribution, not a performance SLA);
* no new BUG/WARNING/timeout records appear in the kernel log.

It does NOT verify bandwidth/cache allocation guarantees, and it must not run
while another test is using resctrl. Groups and worker processes are always
cleaned up, including on failure.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from s1_soak import journal_cursor, new_kernel_errors

_GROUPS = ("s2_busy", "s2_idle")


def find_mon_domain(root):
    """Return the first mon_L3_* domain name, or None."""
    mon_data = Path(root) / "mon_data"
    if not mon_data.is_dir():
        return None
    domains = sorted(p.name for p in mon_data.iterdir()
                     if p.name.startswith("mon_L3_"))
    return domains[0] if domains else None


def occupancy_path(root, group, domain):
    return Path(root) / group / "mon_data" / domain / "llc_occupancy"


def read_occupancy(root, group, domain):
    with open(occupancy_path(root, group, domain), encoding="utf-8") as fh:
        return int(fh.read().strip())


def create_group(root, name):
    path = Path(root) / name
    path.mkdir()
    if not (path / "mon_data").is_dir():
        raise RuntimeError(f"{name}: no mon_data after creation; "
                           "monitoring may be unavailable for this group")


def remove_group(root, name):
    path = Path(root) / name
    if path.exists():
        path.rmdir()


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


def sample_window(root, domain, seconds, now=time.monotonic,
                  sleeper=time.sleep, interval=1.0):
    """Sample both groups once per interval; raises on any read error."""
    samples = {name: [] for name in _GROUPS}
    start = now()
    while now() - start < seconds:
        for name in _GROUPS:
            samples[name].append(read_occupancy(root, name, domain))
        sleeper(interval)
    return samples


def run_worker(mb):
    """Memory-traffic loop executed in a child process via --worker."""
    buf = bytearray(mb * 1024 * 1024)
    step = 64
    while True:
        for i in range(0, len(buf), step):
            buf[i] = (buf[i] + 1) & 0xFF


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="/sys/fs/resctrl")
    parser.add_argument("--seconds", type=float, default=60.0,
                        help="sampling window per round")
    parser.add_argument("--rounds", type=int, default=3,
                        help="create/sample/remove cycles (leak check)")
    parser.add_argument("--mb", type=int, default=64,
                        help="busy worker buffer size in MiB")
    parser.add_argument("--out", required=True, help="evidence directory")
    parser.add_argument("--worker", type=int, metavar="MB",
                        help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.worker is not None:
        run_worker(args.worker)
        return 0

    if not (Path(args.root) / "info").is_dir():
        print(f"FAIL: {args.root} is not a mounted resctrl filesystem; "
              "mount -t resctrl resctrl /sys/fs/resctrl first")
        return 2
    domain = find_mon_domain(args.root)
    if domain is None:
        print(f"FAIL: no mon_L3_* domain under {args.root}/mon_data")
        return 2

    cursor = journal_cursor()
    if cursor is None:
        print("FAIL: cannot obtain a journal cursor")
        return 2
    os.makedirs(args.out, exist_ok=True)

    results = {"rounds": [], "domain": domain}
    failed = False
    try:
        for round_no in range(1, args.rounds + 1):
            workers = []
            try:
                for name in _GROUPS:
                    create_group(args.root, name)
                busy = subprocess.Popen(
                    [sys.executable, os.path.abspath(__file__),
                     "--worker", str(args.mb)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                idle = subprocess.Popen(["sleep", str(args.seconds + 60)])
                workers = [busy, idle]
                for name, proc in zip(_GROUPS, workers):
                    with open(Path(args.root) / name / "tasks", "w",
                              encoding="utf-8") as fh:
                        fh.write(str(proc.pid))
                time.sleep(1)  # let the busy worker fault in its buffer
                samples = sample_window(args.root, domain, args.seconds)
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
