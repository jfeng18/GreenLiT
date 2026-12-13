#!/usr/bin/env python3
"""Issue a perf_event_open() for an uncore PMU with every flag cleared.

The point is to bypass perf(1) entirely: on the Vera DUT the CSPMU driver rejects
uncore events with EINVAL and logs "Can't support per-task counters", and no
perf CLI variant (--no-inherit, no workload) avoided it. A raw syscall with
inherit=0 / task=0 / pid=-1 tells us whether the KERNEL rejects a clean uncore
event, or whether perf's own defaults were producing that flag.

Read-only with respect to the system configuration: it only creates and reads a
perf counter, nothing is written to sysfs/procfs and no modules are touched.
"""

import argparse
import ctypes
import os

SYS_GETPID = 172  # arm64
SYS_PERF_EVENT_OPEN = 241  # arm64


class PerfEventAttr(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("config", ctypes.c_uint64),
        ("sample_period", ctypes.c_uint64),
        ("sample_type", ctypes.c_uint64),
        ("read_format", ctypes.c_uint64),
        ("flags", ctypes.c_uint64),
        ("wakeup_events", ctypes.c_uint32),
        ("bp_type", ctypes.c_uint32),
        ("config1", ctypes.c_uint64),
        ("config2", ctypes.c_uint64),
        ("branch_sample_type", ctypes.c_uint64),
        ("sample_regs_user", ctypes.c_uint64),
        ("sample_stack_user", ctypes.c_uint32),
        ("clockid", ctypes.c_int32),
        ("sample_regs_intr", ctypes.c_uint64),
        ("aux_watermark", ctypes.c_uint32),
        ("sample_max_stack", ctypes.c_uint16),
        ("__reserved_2", ctypes.c_uint16),
        ("aux_sample_size", ctypes.c_uint32),
        ("__reserved_3", ctypes.c_uint32),
        ("sig_data", ctypes.c_uint64),
    ]


def read(path):
    with open(path, "r", encoding="ascii") as fh:
        return fh.read().strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("pmu", help="event-source name, e.g. nvidia_pcie_pmu_0_rc_0")
    parser.add_argument("event", help="event name from that PMU's events/ directory")
    parser.add_argument("--cpu", type=int, default=0)
    args = parser.parse_args()

    base = f"/sys/bus/event_source/devices/{args.pmu}"
    pmu_type = int(read(f"{base}/type"))
    spec = read(f"{base}/events/{args.event}")
    code = None
    for field in spec.replace(",", " ").split():
        if field.startswith("event="):
            code = int(field.split("=", 1)[1], 0)
    if code is None:
        raise SystemExit(f"cannot parse an event code out of {spec!r}")

    attr = PerfEventAttr()
    attr.type = pmu_type
    attr.size = ctypes.sizeof(PerfEventAttr)
    attr.config = code
    # flags stay 0: not disabled, no inherit, no task, no exclude_guest.
    print(f"pmu={args.pmu} type={pmu_type} event={args.event} code={code:#x} "
          f"cpu={args.cpu} flags=0 pid=-1", flush=True)

    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    # Self-check first: a known syscall must return the right value, otherwise
    # the probe's failure says something about the wrapper, not the kernel.
    if libc.syscall(ctypes.c_long(SYS_GETPID)) != os.getpid():
        raise SystemExit("the syscall wrapper is broken; its result is meaningless")
    fd = libc.syscall(ctypes.c_long(SYS_PERF_EVENT_OPEN), ctypes.byref(attr),
                      ctypes.c_long(-1), ctypes.c_long(args.cpu),
                      ctypes.c_long(-1), ctypes.c_long(0))
    if fd < 0:
        err = ctypes.get_errno()
        print(f"perf_event_open FAILED: errno={err} ({os.strerror(err)})")
        return 1
    print(f"perf_event_open OK: fd={fd}")
    data = os.read(fd, 24)
    value = int.from_bytes(data[:8], "little")
    print(f"counter read OK: value={value}")
    os.close(fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
