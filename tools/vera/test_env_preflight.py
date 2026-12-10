#!/usr/bin/env python3
"""Read-only preflight for the Vera test environment.

Motivation: twice in this round an environment problem looked like a kernel
defect -- a second GreenLiT copy in a venv did not contain newly added tests,
and a distribution perf package replaced the one carrying the Tegra410 vendor
events. This tool separates "the environment is not what we think it is" from
"the kernel is broken", before any test is run.

Everything here is read-only: no installs, no writes to sysfs/procfs, no module
loading, no config or cmdline changes, no reboots, no test execution beyond
`--list`/`--version` queries of the installed tooling.

Exit status is non-zero if any check FAILs. WARN means the run is usable but the
deviation must be recorded alongside the results.
"""

import argparse
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass

OK, WARN, FAIL = "OK", "WARN", "FAIL"


@dataclass
class Result:
    name: str
    status: str
    detail: str


def _run(cmd, timeout=30):
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, check=False)


def check_kernel_release(expect=None, uname=None):
    release = uname or platform.uname().release
    if expect and release != expect:
        return Result("kernel_release", FAIL,
                      f"expected {expect}, but running {release}")
    return Result("kernel_release", OK, release)


def check_perf(required_event="l1d_prf_accuracy", runner=_run):
    """The perf package must carry the platform's vendor events."""
    try:
        version = runner(["perf", "--version"])
        listing = runner(["perf", "list"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Result("perf_vendor_events", FAIL, f"perf unusable: {exc}")
    if version.returncode != 0 or listing.returncode != 0:
        return Result("perf_vendor_events", FAIL, "perf returned an error")
    if required_event not in listing.stdout:
        return Result(
            "perf_vendor_events", FAIL,
            f"{required_event} is absent from perf list; the installed perf lacks "
            "the platform vendor events (wrong perf package)")
    return Result("perf_vendor_events", OK, version.stdout.strip())


def check_greenlit(required_tests, runner=_run, which=shutil.which):
    """The binary being run must actually contain the tests we mean to run."""
    if not required_tests:
        return Result("greenlit_tests", WARN, "no required test IDs given")
    path = which("glt-test-suite")
    if not path:
        return Result("greenlit_tests", FAIL, "glt-test-suite not found in PATH")
    try:
        listing = runner([path, "--list", "--standard"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Result("greenlit_tests", FAIL, f"cannot list tests: {exc}")
    missing = [t for t in required_tests if t not in listing.stdout]
    if missing:
        return Result("greenlit_tests", FAIL,
                      f"{path} does not provide {', '.join(missing)}; "
                      "a different GreenLiT copy is installed")
    return Result("greenlit_tests", OK, f"{path} provides all required tests")


def check_kconfig(required, release=None, reader=None):
    """Report the value of each named CONFIG; mismatches are WARN."""
    release = release or platform.uname().release
    reader = reader or _read_file
    try:
        text = reader(f"/boot/config-{release}")
    except OSError as exc:
        return Result("kconfig", FAIL, f"cannot read the running config: {exc}")
    mismatched = []
    for name, expected in required.items():
        value = _config_value(text, name)
        if expected is not None and value != expected:
            mismatched.append(f"{name}={value} (expected {expected})")
    if mismatched:
        return Result("kconfig", WARN, "; ".join(mismatched))
    return Result("kconfig", OK, f"{len(required)} config(s) as expected")


def _config_value(text, name):
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == f"# {name} is not set":
            return "n"
        if stripped.startswith(f"{name}="):
            return stripped.split("=", 1)[1]
    return None


def _read_file(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def check_leftover_modules(denylist, reader=None):
    reader = reader or _read_file
    try:
        text = reader("/proc/modules")
    except OSError as exc:
        return Result("leftover_modules", FAIL, f"cannot read /proc/modules: {exc}")
    present = sorted({line.split()[0] for line in text.splitlines()} & set(denylist))
    if present:
        return Result("leftover_modules", WARN,
                      "modules still loaded from earlier work: " + ", ".join(present))
    return Result("leftover_modules", OK, "no leftover test modules")


def check_cmdline(must_contain, flag_if_present, reader=None):
    reader = reader or _read_file
    try:
        cmdline = reader("/proc/cmdline")
    except OSError as exc:
        return Result("cmdline", FAIL, f"cannot read /proc/cmdline: {exc}")
    problems = []
    for token in must_contain:
        if token not in cmdline:
            problems.append(f"missing {token}")
    for token in flag_if_present:
        if token in cmdline:
            problems.append(f"non-baseline parameter present: {token}")
    if problems:
        return Result("cmdline", WARN, "; ".join(problems))
    return Result("cmdline", OK, "command line matches the expected baseline")


def check_resctrl_mounted(reader=None):
    """MPAM tests need resctrl mounted; an empty /sys/fs/resctrl is not a defect."""
    reader = reader or _read_file
    try:
        mounts = reader("/proc/mounts")
    except OSError as exc:
        return Result("resctrl_mount", FAIL, f"cannot read /proc/mounts: {exc}")
    mounted = any(len(line.split()) > 1 and line.split()[1] == "/sys/fs/resctrl"
                  for line in mounts.splitlines())
    if mounted:
        return Result("resctrl_mount", OK, "resctrl is mounted")
    return Result("resctrl_mount", WARN,
                  "resctrl is not mounted; MPAM tests would fail or skip. "
                  "Mount with: mount -t resctrl resctrl /sys/fs/resctrl")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-kernel")
    parser.add_argument("--require-test", action="append", default=[],
                        help="test ID that must exist in glt-test-suite --list")
    parser.add_argument("--config", action="append", default=[],
                        help="CONFIG_NAME=expected-value to verify")
    parser.add_argument("--cmdline-require", action="append", default=[])
    parser.add_argument("--cmdline-flag", action="append", default=[],
                        help="parameter that marks a non-baseline command line")
    args = parser.parse_args(argv)

    configs = {}
    for item in args.config:
        name, _, value = item.partition("=")
        configs[name] = value or None

    results = [
        check_kernel_release(args.expect_kernel),
        check_perf(),
        check_greenlit(args.require_test),
        check_kconfig(configs),
        check_leftover_modules(["vfio_pci", "vfio", "iommufd",
                                "vera_pci_bar_assign", "vera_nmi_watchdog"]),
        check_cmdline(args.cmdline_require, args.cmdline_flag),
        check_resctrl_mounted(),
    ]
    for result in results:
        print(f"{result.status:4} {result.name}: {result.detail}")
    failed = [r for r in results if r.status == FAIL]
    if failed:
        print(f"\nEnvironment is NOT trustworthy: {len(failed)} check(s) failed.")
        return 1
    if any(r.status == WARN for r in results):
        print("\nUsable, but record the WARN deviations alongside the results.")
    else:
        print("\nEnvironment looks consistent with the expected test baseline.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
