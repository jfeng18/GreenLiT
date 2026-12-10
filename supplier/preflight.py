#!/usr/bin/env python3

import argparse
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
import zlib
from pathlib import Path

try:
    from . import nmi_preflight, run_vera_tests
except ImportError:
    import nmi_preflight
    import run_vera_tests

DEFAULT_GLT = "/opt/vera-supplier/venv/bin/glt-test-suite"
DEFAULT_EXT_DIR = str(Path(__file__).resolve().parent.parent / "external_tests")
COMMON_COMMANDS = (
    "make", "uname", "insmod", "rmmod", "journalctl", "grep", "sh", "bash",
)
CORE_COMMANDS = COMMON_COMMANDS
STANDARD_COMMANDS = COMMON_COMMANDS + (
    "perf", "taskset", "dd", "stress-ng", "gpiodetect", "lscpu", "lspci",
    "cat", "basename", "find", "wc", "awk", "sleep", "head",
)
PHASE_COMMANDS = {
    "standard": STANDARD_COMMANDS,
    "late-cpu": COMMON_COMMANDS,
    "nmi-perf": COMMON_COMMANDS,
    "nmi-hardlockup": COMMON_COMMANDS,
}
BUILD_TOOLS = ("gcc", "ld")
I2C_COMMANDS = (
    "i2cdetect", "i2cget", "i2cdump", "cat", "basename", "sed", "sort",
    "grep", "tail", "lsmod",
)
EXTERNAL_TEST_FILES = {
    "pmu": "pmu/test_tegra410_pmu.sh",
    "i2c": "i2c/test_tegra410_i2c.sh",
}
GLT_PYTHON_MODULES = ("greenlit", "modules", "packaging", "yaml")
PYTHON_PROBE = """
import importlib
import json
from pathlib import Path
import sys
result = {
    "python_version": list(sys.version_info[:3]),
    "modules": {},
    "missing_payloads": [],
}
for name in ("greenlit", "modules", "packaging", "yaml"):
    try:
        importlib.import_module(name)
        result["modules"][name] = ""
    except Exception as error:
        result["modules"][name] = str(error)
if not result["modules"]["modules"]:
    module_root = Path(sys.modules["modules"].__file__).parent
    payloads = (
        "acpi/tegra_smccc_chipid_probe/Makefile",
        "acpi/tegra_smccc_chipid_probe/tegra_smccc_chipid_probe.c",
        "arm64/bbml2_capability/Makefile",
        "arm64/bbml2_capability/bbml2_capability_probe.c",
        "arm64/olympus_pmccntr_probe/Makefile",
        "arm64/olympus_pmccntr_probe/olympus_pmccntr_probe.c",
        "arm64/vera_nmi_perf_probe/Makefile",
        "arm64/vera_nmi_perf_probe/vera_nmi_perf_probe.c",
        "arm64/vera_nmi_watchdog/Makefile",
        "arm64/vera_nmi_watchdog/vera_nmi_watchdog.c",
        "cpu/cppc_cpc_read_probe/Makefile",
        "cpu/cppc_cpc_read_probe/cppc_cpc_read_probe.c",
        "mm/mthp_contpte/Makefile",
        "mm/mthp_contpte/mthp_contpte_probe.c",
    )
    result["missing_payloads"] = [
        name for name in payloads if not (module_root / name).is_file()
    ]
print(json.dumps(result))
"""


def validate_root_owned_path(path):
    if os.geteuid() != 0:
        return
    candidate = Path(path)
    try:
        resolved = candidate.resolve(strict=True)
        for current_path in (candidate, resolved):
            current = current_path
            while True:
                metadata = current.lstat()
                if metadata.st_uid != 0:
                    raise ValueError(f"Root execution path has a non-root-owned component: {current}")
                if not stat.S_ISLNK(metadata.st_mode) and metadata.st_mode & 0o022:
                    raise ValueError(f"Root execution path is group/world-writable: {current}")
                if current.parent == current:
                    break
                current = current.parent
    except OSError as err:
        raise ValueError(f"Cannot validate root execution path {candidate}: {err}") from err


def probe_glt_environment(glt=DEFAULT_GLT, glt_python=None,
                          command_checker=shutil.which, runner=subprocess.run):
    result = {
        "ready": False,
        "glt": glt,
        "glt_resolved": "",
        "python": "",
        "python_version": [],
        "module_errors": {},
        "missing_payloads": [],
        "error": "",
    }
    resolved_glt = command_checker(glt)
    if not resolved_glt:
        result["error"] = f"GreenLiT executable is missing or not executable: {glt}"
        return result
    result["glt_resolved"] = resolved_glt
    try:
        python = glt_python or str(Path(resolved_glt).resolve().parent / "python")
    except OSError as err:
        result["error"] = f"Cannot resolve GreenLiT executable: {err}"
        return result
    resolved_python = command_checker(python)
    if not resolved_python:
        result["error"] = f"GreenLiT venv Python is missing or not executable: {python}"
        return result
    result["python"] = resolved_python
    try:
        validate_root_owned_path(resolved_glt)
        validate_root_owned_path(resolved_python)
    except ValueError as err:
        result["error"] = str(err)
        return result
    try:
        completed = runner(
            [resolved_python, "-c", PYTHON_PROBE],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as err:
        result["error"] = f"Cannot inspect GreenLiT Python dependencies: {err}"
        return result
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip()[-500:]
        result["error"] = f"GreenLiT Python probe failed: {detail or completed.returncode}"
        return result
    try:
        payload = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError) as err:
        result["error"] = f"GreenLiT Python probe returned invalid JSON: {err}"
        return result
    if not isinstance(payload, dict) or not isinstance(payload.get("modules"), dict):
        result["error"] = "GreenLiT Python probe returned an invalid result"
        return result
    modules = payload["modules"]
    if set(modules) != set(GLT_PYTHON_MODULES) or not all(
            isinstance(error, str) for error in modules.values()):
        result["error"] = "GreenLiT Python probe returned invalid module results"
        return result
    version = payload.get("python_version")
    if (not isinstance(version, list) or len(version) != 3
            or not all(isinstance(value, int) and not isinstance(value, bool) for value in version)):
        result["error"] = "GreenLiT Python probe returned an invalid Python version"
        return result
    missing_payloads = payload.get("missing_payloads")
    if (not isinstance(missing_payloads, list)
            or not all(isinstance(name, str) and name for name in missing_payloads)):
        result["error"] = "GreenLiT Python probe returned invalid payload results"
        return result
    result["python_version"] = version
    result["module_errors"] = {name: error for name, error in modules.items() if error}
    result["missing_payloads"] = missing_payloads
    if version < [3, 10]:
        result["error"] = "GreenLiT requires Python 3.10 or newer in its venv"
    elif result["module_errors"]:
        result["error"] = "GreenLiT Python dependencies are not importable: " + ", ".join(
            sorted(result["module_errors"])
        )
    elif missing_payloads:
        result["error"] = "GreenLiT packaged native probes are missing: " + ", ".join(
            missing_payloads
        )
    else:
        result["ready"] = True
    return result


def probe_external_tests(ext_dir=DEFAULT_EXT_DIR):
    root = Path(ext_dir)
    result = {"root": str(root), "errors": {}}
    for name, relative in EXTERNAL_TEST_FILES.items():
        path = root / relative
        if not path.is_file():
            result["errors"][name] = f"External test is missing: {path}"
        elif not os.access(path, os.X_OK):
            result["errors"][name] = f"External test is not executable: {path}"
    result["pmu_ready"] = "pmu" not in result["errors"]
    result["i2c_ready"] = "i2c" not in result["errors"]
    return result


def probe_secure_boot(root, release, command_checker=shutil.which):
    root = Path(root)
    result = {"state": "not_observed", "errors": []}
    variable = root / (
        "sys/firmware/efi/efivars/"
        "SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
    )
    try:
        data = variable.read_bytes()
    except FileNotFoundError:
        return result
    except OSError as err:
        result["errors"].append(f"Cannot read Secure Boot EFI variable: {err}")
        return result
    if len(data) < 5:
        result["errors"].append("Secure Boot EFI variable is truncated")
        return result
    if not data[4] & 1:
        result["state"] = "disabled"
        return result

    result["state"] = "enabled"
    for name in ("MOK.priv", "MOK.der"):
        path = root / f"var/lib/shim-signed/mok/{name}"
        if not path.is_file():
            result["errors"].append(f"Secure Boot module-signing file is missing: {path}")
    candidates = [
        root / "usr/local/bin/sign-file",
        root / f"usr/src/kernels/{release}/scripts/sign-file",
        root / f"usr/src/linux-headers-{release}/scripts/sign-file",
        root / "usr/lib/linux-kbuild/scripts/sign-file",
    ]
    sign_file = command_checker("sign-file")
    if not sign_file and not any(
            path.is_file() and os.access(path, os.X_OK) for path in candidates):
        result["errors"].append("Secure Boot is enabled but sign-file is not executable")
    return result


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
                      command_checker=shutil.which, env=None, glt=DEFAULT_GLT,
                      glt_python=None, ext_dir=DEFAULT_EXT_DIR,
                      glt_checker=probe_glt_environment):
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
            "blockers": [
                "CPU identity is not NVIDIA Olympus "
                f"(host architecture: {platform.machine() or 'unknown'})"
            ],
            "warnings": warnings,
            "nmi_backend": backend,
        }
    common_blockers = []
    standard_blockers = []
    headers = root / f"lib/modules/{release}/build"
    if not headers.is_dir():
        common_blockers.append(f"Matching kernel headers are missing: {headers}")
    config_dir = root / "usr/share/greenlit/confs.d"
    if not config_dir.is_dir():
        common_blockers.append(f"GreenLiT runtime config directory is missing: {config_dir}")
    secure_boot = probe_secure_boot(root, release, command_checker)
    common_blockers.extend(secure_boot["errors"])

    def missing_for(commands):
        missing = [name for name in commands if not command_checker(name)]
        missing.extend(name for name in BUILD_TOOLS if not command_checker(name))
        return missing

    phase_missing_commands = {
        phase: missing_for(commands) for phase, commands in PHASE_COMMANDS.items()
    }
    config = nmi_preflight.parse_config(config_text)
    if config.get("CONFIG_MEMCPY_KUNIT_TEST") == "m":
        if not command_checker("modprobe"):
            phase_missing_commands["standard"].append("modprobe")
    if (root / "dev/ipmi0").exists():
        if not command_checker("udevadm"):
            phase_missing_commands["standard"].append("udevadm")
        if not command_checker("ipmitool"):
            warnings.append(
                "If /dev/ipmi0 is connected through Tegra I2C, its runtime test requires ipmitool"
            )
    common_missing = sorted(set(phase_missing_commands["late-cpu"]))
    standard_only_missing = [
        name for name in phase_missing_commands["standard"] if name not in common_missing
    ]
    if standard_only_missing:
        standard_blockers.append(
            "Missing standard commands: " + ", ".join(standard_only_missing)
        )
    if common_missing:
        common_blockers.append("Missing common commands: " + ", ".join(common_missing))

    glt_environment = glt_checker(
        glt=glt, glt_python=glt_python, command_checker=command_checker
    )
    if not glt_environment.get("ready"):
        common_blockers.append(
            "GreenLiT userspace environment is not ready: "
            + glt_environment.get("error", "unknown environment error")
        )
    external_tests = probe_external_tests(ext_dir)
    if not external_tests["pmu_ready"]:
        standard_blockers.append(external_tests["errors"]["pmu"])
    missing_i2c = [name for name in I2C_COMMANDS if not command_checker(name)]
    if missing_i2c:
        warnings.append("External I2C will be skipped: " + ", ".join(missing_i2c))
    if not command_checker("gpioinfo"):
        warnings.append("Multi-socket GPIO NUMA-prefix validation requires gpioinfo")

    try:
        late_cpu = find_late_cpu(root)
    except (OSError, ValueError) as err:
        late_cpu = None
        warnings.append(f"Late-CPU preflight is unavailable: {err}")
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
    serial = ""
    dut_id = ""
    dut_identity_source = "invalid"
    try:
        dut_id, dut_identity_source, serial = run_vera_tests.resolve_dut_identity(root)
    except ValueError as err:
        common_blockers.append(str(err))
    if not dut_id and dut_identity_source == "missing":
        common_blockers.append(
            "DUT identity is missing: DMI product_serial is empty and "
            f"{root / 'etc/greenlit/vera-dut-id'} is absent"
        )
    phase_blockers = {
        phase: common_blockers + (
            standard_blockers if phase == "standard" else []
        )
        for phase in PHASE_COMMANDS
    }
    blockers = phase_blockers["standard"]
    standard_ready = not blockers
    late_cpu_ready = not phase_blockers["late-cpu"] and late_cpu is not None

    nmi_perf_ready = False
    nmi_perf_reason = nmi_error
    perf_manifest = root / "etc/greenlit/vera-nmi-perf.json"
    try:
        manifest = run_vera_tests.load_manifest(perf_manifest, dut_id, "nmi-perf")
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
            hardlockup_manifest, dut_id, "nmi-hardlockup"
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
        i2c_ready = (
            bool(targets) and not missing_i2c and external_tests["i2c_ready"]
        )
        if not targets:
            i2c_reason = "TEGRA410_I2C_READ_TARGETS is empty"
        elif missing_i2c:
            i2c_reason = "Missing I2C commands: " + ", ".join(missing_i2c)
        elif not external_tests["i2c_ready"]:
            i2c_reason = external_tests["errors"]["i2c"]
    except (OSError, ValueError) as err:
        i2c_reason = str(err)

    if phase_blockers["nmi-perf"]:
        nmi_perf_reason = "; ".join(filter(None, (
            nmi_perf_reason, "Environment blockers: " + "; ".join(phase_blockers["nmi-perf"]),
        )))
    if phase_blockers["nmi-hardlockup"]:
        nmi_hardlockup_reason = "; ".join(filter(None, (
            nmi_hardlockup_reason,
            "Environment blockers: " + "; ".join(phase_blockers["nmi-hardlockup"]),
        )))
    nmi_perf_ready = nmi_perf_ready and not phase_blockers["nmi-perf"] and not nmi_error
    nmi_hardlockup_ready = (
        nmi_hardlockup_ready and not phase_blockers["nmi-hardlockup"] and not nmi_error
    )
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
        "phase_blockers": phase_blockers,
        "warnings": warnings,
        "kernel_release": release,
        "headers": str(headers),
        "config_dir": str(config_dir),
        "missing_commands": phase_missing_commands["standard"],
        "phase_missing_commands": phase_missing_commands,
        "missing_i2c_commands": missing_i2c,
        "glt_environment": glt_environment,
        "external_tests": external_tests,
        "secure_boot": secure_boot,
        "late_cpu": late_cpu,
        "nmi_backend": backend,
        "nmi_perf_reason": nmi_perf_reason,
        "nmi_hardlockup_reason": nmi_hardlockup_reason,
        "i2c_reason": i2c_reason,
        "product_serial": serial,
        "dut_id": dut_id,
        "dut_identity_source": dut_identity_source,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Vera supplier preflight")
    parser.add_argument("--root", default="/", help="DUT root or a fixture root")
    parser.add_argument("--kernel-release")
    parser.add_argument("--glt", default=DEFAULT_GLT)
    parser.add_argument("--glt-python", help="Python from the GLT venv; defaults beside --glt")
    parser.add_argument("--ext-dir", default=DEFAULT_EXT_DIR)
    parser.add_argument("--log", help="Use a saved boot log instead of journalctl")
    parser.add_argument("--output", help="Write preflight JSON to this path")
    args = parser.parse_args(argv)
    kernel_log = Path(args.log).read_text(encoding="utf-8") if args.log else None
    report = collect_preflight(
        root=args.root, kernel_release=args.kernel_release, kernel_log=kernel_log,
        glt=args.glt, glt_python=args.glt_python, ext_dir=args.ext_dir,
    )
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if report["standard_ready"] else 2


if __name__ == "__main__":
    sys.exit(main())
