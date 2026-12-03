#!/usr/bin/env python3

import argparse
import json
import os
import platform
import re
import shutil
import sys
import time
import zlib
from pathlib import Path

try:
    from . import nmi_preflight, run_vera_tests
except ImportError:
    import nmi_preflight
    import run_vera_tests

CORE_COMMANDS = ("make", "insmod", "rmmod", "modprobe", "perf", "journalctl", "taskset")
I2C_COMMANDS = ("i2cdetect", "i2cget", "i2cdump")


def read_text(root, relative):
    return (Path(root) / relative).read_text(encoding="utf-8")


def read_config(root, release):
    compressed = Path(root) / "proc/config.gz"
    try:
        with compressed.open("rb") as config_file:
            return zlib.decompress(config_file.read(), 16 + zlib.MAX_WBITS).decode()
    except OSError:
        return read_text(root, f"boot/config-{release}")


def read_int(root, relative):
    return int(read_text(root, relative).strip(), 0)


def find_late_cpu(root):
    present = parse_cpu_mask(read_text(root, "sys/devices/system/cpu/present"))
    for cpu_id in sorted(present):
        online_path = Path(root) / f"sys/devices/system/cpu/cpu{cpu_id}/online"
        if not online_path.is_file() or online_path.read_text(encoding="utf-8").strip() != "0":
            continue
        midr = read_int(root, f"sys/devices/system/cpu/cpu{cpu_id}/regs/identification/midr_el1")
        if (midr >> 24) & 0xff == 0x4e and (midr >> 4) & 0xfff == 0x010:
            return cpu_id
    return None


def parse_cpu_mask(text):
    cpus = set()
    for part in text.strip().split(","):
        if not part:
            raise ValueError("Invalid empty CPU mask entry")
        if "-" in part:
            start, end = (int(value, 10) for value in part.split("-", 1))
            if end < start:
                raise ValueError("Reversed CPU mask range")
            cpus.update(range(start, end + 1))
        else:
            cpus.add(int(part, 10))
    if not cpus:
        raise ValueError("CPU mask is empty")
    return cpus


def collect_preflight(root="/", kernel_release=None, kernel_log=None,
                      command_checker=shutil.which, env=None):
    root = Path(root)
    release = kernel_release or platform.release()
    env = os.environ if env is None else env
    blockers = []
    warnings = []
    try:
        config_text = read_config(root, release)
        cmdline = read_text(root, "proc/cmdline")
        cpuinfo = read_text(root, "proc/cpuinfo")
        if kernel_log is None:
            kernel_log = nmi_preflight.read_boot_log()
        backend = nmi_preflight.evaluate_preflight(config_text, cmdline, cpuinfo, kernel_log)
    except (OSError, ValueError) as err:
        return {
            "schema_version": 1,
            "standard_ready": False,
            "late_cpu_ready": False,
            "nmi_perf_ready": False,
            "nmi_hardlockup_ready": False,
            "hardware_verified": False,
            "blockers": [str(err)],
            "warnings": warnings,
        }

    if backend["status"] == "NOT_VERA":
        return {
            "schema_version": 1,
            "standard_ready": False,
            "late_cpu_ready": False,
            "nmi_perf_ready": False,
            "nmi_hardlockup_ready": False,
            "i2c_ready": False,
            "hardware_verified": False,
            "blockers": ["CPU identity is not NVIDIA Olympus"],
            "warnings": warnings,
            "nmi_backend": backend,
        }
    headers = root / f"lib/modules/{release}/build"
    if not headers.is_dir():
        blockers.append(f"Matching kernel headers are missing: {headers}")
    missing_commands = [name for name in CORE_COMMANDS if not command_checker(name)]
    if missing_commands:
        blockers.append("Missing required commands: " + ", ".join(missing_commands))
    missing_i2c = [name for name in I2C_COMMANDS if not command_checker(name)]
    if missing_i2c:
        warnings.append("External I2C will be skipped: " + ", ".join(missing_i2c))

    standard_ready = not blockers
    try:
        late_cpu = find_late_cpu(root)
    except (OSError, ValueError) as err:
        late_cpu = None
        warnings.append(f"Late-CPU preflight is unavailable: {err}")
    late_cpu_ready = standard_ready and late_cpu is not None
    if late_cpu is None:
        warnings.append("No initially offline Olympus CPU for late-CPU validation")

    watchdog = ""
    hardlockup_panic = ""
    watchdog_thresh = 0
    nmi_error = ""
    try:
        watchdog = read_text(root, "proc/sys/kernel/nmi_watchdog").strip()
        hardlockup_panic = read_text(root, "proc/sys/kernel/hardlockup_panic").strip()
        watchdog_thresh = int(read_text(root, "proc/sys/kernel/watchdog_thresh").strip())
    except (OSError, ValueError) as err:
        nmi_error = f"Cannot read NMI sysctls: {err}"
    serial_path = root / "sys/class/dmi/id/product_serial"
    try:
        serial = serial_path.read_text(encoding="utf-8").strip()
    except OSError as err:
        blockers.append(f"Cannot read DMI product_serial: {err}")
        serial = ""
    if not serial:
        blockers.append("DMI product_serial is missing or empty")
    standard_ready = not blockers
    late_cpu_ready = standard_ready and late_cpu is not None

    nmi_perf_ready = False
    nmi_perf_reason = nmi_error
    perf_manifest = root / "etc/greenlit/vera-nmi-perf.json"
    try:
        manifest = run_vera_tests.load_manifest(
            perf_manifest, serial_path, "nmi-perf"
        )
        pseudo = backend["backends"]["pmu_pseudo_nmi"]
        if nmi_error:
            pass
        elif hardlockup_panic != "0":
            nmi_perf_reason = "NMI scenarios require hardlockup_panic=0"
        elif watchdog_thresh <= 0:
            nmi_perf_reason = "watchdog_thresh must be positive"
        elif watchdog != "0":
            nmi_perf_reason = "NMI perf requires nmi_watchdog=0"
        elif not (pseudo["configured"] and pseudo["cmdline_enabled"] and pseudo["gic_observed"]):
            nmi_perf_reason = "GIC pseudo-NMI config/cmdline/boot evidence is incomplete"
        elif manifest["cpu"] not in parse_cpu_mask(read_text(root, "sys/devices/system/cpu/online")):
            nmi_perf_reason = "NMI perf target CPU is offline"
        else:
            nmi_perf_ready = True
    except (OSError, ValueError) as err:
        nmi_perf_reason = str(err)

    nmi_hardlockup_ready = False
    nmi_hardlockup_reason = nmi_error
    hardlockup_manifest = root / "etc/greenlit/vera-nmi-watchdog.json"
    try:
        manifest = run_vera_tests.load_manifest(
            hardlockup_manifest, serial_path, "nmi-hardlockup"
        )
        if nmi_error:
            pass
        elif hardlockup_panic != "0":
            nmi_hardlockup_reason = "NMI scenarios require hardlockup_panic=0"
        elif watchdog_thresh <= 0:
            nmi_hardlockup_reason = "watchdog_thresh must be positive"
        elif watchdog != "1":
            nmi_hardlockup_reason = "NMI hardlockup requires nmi_watchdog=1"
        elif (2 * watchdog_thresh + 2) * 1000 > manifest["max_irqoff_ms"]:
            raise ValueError("Required IRQ-off duration exceeds manifest limit")
        elif backend["hardlockup_selection"] == "unconfirmed":
            nmi_hardlockup_reason = "No confirmed hardlockup backend"
        elif manifest["backend"] == "sdei" and backend["hardlockup_selection"] != "sdei_preferred":
            nmi_hardlockup_reason = "Manifest selects SDEI but active backend differs"
        elif manifest["backend"] == "pmu_pseudo_nmi" and backend["hardlockup_selection"] != "pmu_pseudo_nmi":
            nmi_hardlockup_reason = "Manifest selects pseudo-NMI but active backend differs"
        elif manifest["cpu"] not in parse_cpu_mask(read_text(root, "sys/devices/system/cpu/online")):
            nmi_hardlockup_reason = "NMI hardlockup target CPU is offline"
        else:
            nmi_hardlockup_ready = True
    except (OSError, ValueError) as err:
        nmi_hardlockup_reason = str(err)

    i2c_ready = False
    i2c_reason = ""
    targets = []
    try:
        targets = run_vera_tests.parse_i2c_targets(
            env.get("TEGRA410_I2C_READ_TARGETS", ""), run_vera_tests.discover_i2c_buses(root)
        )
        i2c_ready = bool(targets) and not missing_i2c
        if not targets:
            i2c_reason = "TEGRA410_I2C_READ_TARGETS is empty"
    except (OSError, ValueError) as err:
        i2c_reason = str(err)

    nmi_perf_ready = nmi_perf_ready and standard_ready and not nmi_error
    nmi_hardlockup_ready = nmi_hardlockup_ready and standard_ready and not nmi_error
    if not nmi_perf_ready:
        warnings.append("NMI perf not ready: " + nmi_perf_reason)
    if not nmi_hardlockup_ready:
        warnings.append("NMI hardlockup not ready: " + nmi_hardlockup_reason)
    if not i2c_ready:
        warnings.append("External I2C not ready: " + i2c_reason)

    return {
        "schema_version": 1,
        "root": str(root),
        "generated_at_ns": time.time_ns(),
        "i2c_targets": targets,
        "i2c_targets_hash": run_vera_tests.i2c_targets_hash(
            env.get("TEGRA410_I2C_READ_TARGETS", "")
        ),
        "standard_ready": standard_ready,
        "late_cpu_ready": late_cpu_ready,
        "nmi_perf_ready": nmi_perf_ready,
        "nmi_hardlockup_ready": nmi_hardlockup_ready,
        "i2c_ready": i2c_ready,
        "hardware_verified": False,
        "blockers": blockers,
        "warnings": warnings,
        "kernel_release": release,
        "headers": str(headers),
        "late_cpu": late_cpu,
        "nmi_backend": backend,
        "nmi_perf_reason": nmi_perf_reason,
        "nmi_hardlockup_reason": nmi_hardlockup_reason,
        "i2c_reason": i2c_reason,
        "product_serial": serial,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Vera supplier preflight")
    parser.add_argument("--root", default="/", help="DUT root or a fixture root")
    parser.add_argument("--kernel-release")
    parser.add_argument("--log", help="Use a saved boot log instead of journalctl")
    parser.add_argument("--output", help="Write preflight JSON to this path")
    args = parser.parse_args(argv)
    kernel_log = Path(args.log).read_text(encoding="utf-8") if args.log else None
    report = collect_preflight(
        root=args.root, kernel_release=args.kernel_release, kernel_log=kernel_log
    )
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if report["standard_ready"] else 2


if __name__ == "__main__":
    sys.exit(main())
