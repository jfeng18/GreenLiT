#!/usr/bin/env python3

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from functools import partial
from pathlib import Path

try:
    from . import greenlit_coverage
except ImportError:
    import greenlit_coverage

NATIVE_STANDARD = (
    "acpi:test_lfa_availability",
    "acpi:test_no_legacy_tegra_sku_log_on_acpi",
    "acpi:test_tegra_smccc_chip_id",
    "arm64:test_arm64_erratum_4118414",
    "arm64:test_arm_spe_pmu",
    "arm64:test_brbe_branch_stack",
    "arm64:test_copy_mc_memcpy_kunit",
    "arm64:test_nvidia_olympus_1027_erratum",
    "arm64:test_nvidia_perf_events",
    "arm64:test_olympus_pmccntr_64bit_user_read",
    "arm64:test_olympus_pmccntr_el0_direct_read",
    "arm64:test_olympus_pmccntr_wfi_handling",
    "arm64:test_perf_arm_spe_olympus_data_source",
    "arm64:test_pmccntr_smt_handling",
    "arm64:test_tegra410_l1_prefetcher_metric_groups",
    "arm64:test_tegra410_txreq_limit_event",
    "arm64:test_vera_bbml2_capability",
    "arm64:test_vera_spectre_mitigation",
    "cpu:test_cppc_boost_frequency_qos",
    "cpu:test_cppc_perf_controls",
    "cpu:test_cpu_frequency_under_stress",
    "cpu:test_cpu_scaling_frequency",
    "cpu:test_vera_cppc_cpc_read_error_propagation",
    "cpu:test_vera_cppc_sysfs_helpers",
    "cpu:test_vera_lscpu_model_name",
    "gpio:test_tegra410_gpio_device",
    "gpio:test_tegra410_gpio_name_collision",
    "gpio:test_tegra410_gpio_numa_prefix",
    "i2c:test_tegra410_i2c_device",
    "i2c:test_tegra_i2c_acpi_runtime_pm_irq_safe",
    "i2c:test_tegra_i2c_dma_pio_fallback",
    "mm:test_vera_mthp_contpte_consumer",
    "pci:test_cxl_cache_ats_always_on",
)
EXTERNAL_STANDARD = (
    "external:pmu_test_tegra410_pmu_sh",
    "external:i2c_test_tegra410_i2c_sh",
)
LATE_CPU_TEST = "arm64:test_vera_bbml2_late_cpu_online"
NMI_PERF_TEST = "arm64:test_vera_nmi_perf_sampling"
NMI_HARDLOCKUP_TEST = "arm64:test_vera_nmi_hardlockup"
UNTRACKED_DISRUPTIVE = (
    "arm64:test_brbe_nvhe_host_isolation",
    "cpu:test_cppc_online_cpu_coverage",
    "iommu:test_nested_ste_hitless_update",
    "iommu:test_sva_invalidate_range_size",
)
PHASES = ("standard", "late-cpu", "nmi-perf", "nmi-hardlockup")
I2C_EXTERNAL_TEST = "external:i2c_test_tegra410_i2c_sh"
PREFLIGHT_MAX_AGE_NS = 15 * 60 * 1_000_000_000
AUTO_REQUIRED_TESTS = {
    "arm64:test_nvidia_perf_events": ("hwtracing:test_perf_coresight",),
}


def progress_test_ids(test_ids):
    expected = list(test_ids)
    for test_id in test_ids:
        for required in AUTO_REQUIRED_TESTS.get(test_id, ()):
            if required not in expected:
                expected.append(required)
    return expected


def test_args(test_ids):
    return [arg for test_id in test_ids for arg in ("--test-case", test_id)]


def build_commands(phase, glt="glt-test-suite", ext_dir="/usr/share/greenlit/executing_dir"):
    if phase == "standard":
        return [
            {"command": [glt, "--standard", *test_args(NATIVE_STANDARD)],
             "tests": list(NATIVE_STANDARD),
             "progress_tests": progress_test_ids(NATIVE_STANDARD)},
            {"command": [glt, "--ext_executable", "--ext-dir", ext_dir,
                         *test_args(EXTERNAL_STANDARD)],
             "tests": list(EXTERNAL_STANDARD),
             "progress_tests": progress_test_ids(EXTERNAL_STANDARD)},
        ]
    if phase == "late-cpu":
        return [{"command": [glt, "--disruptive", *test_args([LATE_CPU_TEST])],
                 "tests": [LATE_CPU_TEST],
                 "progress_tests": progress_test_ids([LATE_CPU_TEST])}]
    if phase == "nmi-perf":
        return [{"command": [glt, "--disruptive", *test_args([NMI_PERF_TEST])],
                 "tests": [NMI_PERF_TEST],
                 "progress_tests": progress_test_ids([NMI_PERF_TEST])}]
    if phase == "nmi-hardlockup":
        return [{"command": [glt, "--disruptive", *test_args([NMI_HARDLOCKUP_TEST])],
                 "tests": [NMI_HARDLOCKUP_TEST],
                 "progress_tests": progress_test_ids([NMI_HARDLOCKUP_TEST])}]
    raise ValueError(f"Unknown phase: {phase}")


def parse_i2c_targets(raw, detected_buses):
    if not raw:
        return []
    if re.search(r"\s", raw):
        raise ValueError("I2C targets must be single-line comma-separated entries")
    if raw.startswith(",") or raw.endswith(",") or ",," in raw:
        raise ValueError("I2C target list contains an empty entry")
    targets = []
    seen = set()
    for entry in raw.split(","):
        match = re.fullmatch(
            r"([0-9]{1,6}):(0[xX][0-9a-fA-F]{1,2}):(0[xX][0-9a-fA-F]{1,2})",
            entry,
        )
        if not match:
            raise ValueError(f"Invalid I2C target: {entry}")
        bus = int(match.group(1), 10)
        address = int(match.group(2), 16)
        register = int(match.group(3), 16)
        if not 0x03 <= address <= 0x77:
            raise ValueError(f"I2C target address is outside 0x03..0x77: {entry}")
        if bus not in detected_buses:
            raise ValueError(f"I2C target bus is not a detected Tegra410 bus: {bus}")
        key = (bus, address, register)
        if key in seen:
            raise ValueError(f"Duplicate I2C target: {entry}")
        seen.add(key)
        targets.append({"bus": bus, "address": address, "register": register})
    return targets


def discover_i2c_buses(root):
    buses = set()
    for path in sorted(Path(root).glob("sys/bus/i2c/devices/i2c-*")):
        firmware = path / "firmware_node"
        for attribute in ("hid", "modalias"):
            identifier = firmware / attribute
            if identifier.is_file() and "NVDA2017" in identifier.read_text(encoding="utf-8"):
                buses.add(int(path.name.removeprefix("i2c-"), 10))
                break
    return sorted(buses)


def i2c_targets_hash(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_root_owned_identity_path(path):
    current = Path(path)
    while True:
        metadata = current.lstat()
        if metadata.st_uid != 0:
            raise ValueError(f"Operator-assigned DUT ID path is not root-owned: {current}")
        if stat.S_ISLNK(metadata.st_mode):
            raise ValueError(f"Operator-assigned DUT ID path contains a symlink: {current}")
        if metadata.st_mode & 0o022:
            raise ValueError(
                f"Operator-assigned DUT ID path is group/world-writable: {current}"
            )
        if current.parent == current:
            break
        current = current.parent


def read_regular_identity_file(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Operator-assigned DUT ID is not a regular file: {path}")
        return stream.read()


def resolve_dut_identity(root):
    root = Path(root)
    serial_path = root / "sys/class/dmi/id/product_serial"
    try:
        serial = serial_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as err:
        raise ValueError(
            "DMI product_serial is absent; refusing to fall back because sysfs may be unavailable"
        ) from err
    except OSError as err:
        raise ValueError(f"Cannot read DMI product_serial: {err}") from err
    if serial:
        return serial, "dmi_product_serial", serial

    identity_path = root / "etc/greenlit/vera-dut-id"
    if identity_path.parent.is_dir():
        validate_root_owned_identity_path(identity_path.parent)
    try:
        metadata = identity_path.lstat()
    except FileNotFoundError:
        return "", "missing", serial
    except OSError as err:
        raise ValueError(f"Cannot validate operator-assigned DUT ID: {err}") from err
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"Operator-assigned DUT ID is not a regular file: {identity_path}")
    validate_root_owned_identity_path(identity_path)
    try:
        dut_id = read_regular_identity_file(identity_path)
    except OSError as err:
        raise ValueError(f"Cannot read operator-assigned DUT ID: {err}") from err
    if dut_id.endswith("\n"):
        dut_id = dut_id[:-1]
    if dut_id.endswith("\r"):
        dut_id = dut_id[:-1]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", dut_id):
        raise ValueError(
            "Operator-assigned DUT ID must be 1..128 characters of letters, digits, "
            "'.', '_' or '-', starting with a letter or digit"
        )
    return dut_id, "operator_file", serial


def load_manifest(path, expected_dut_id, kind):
    try:
        manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise ValueError(f"Cannot load manifest {path}: {err}") from err
    if not isinstance(manifest, dict):
        raise ValueError("Manifest must be an object")
    dut_id = manifest.get("dut_id")
    if not isinstance(dut_id, str) or not dut_id.strip():
        raise ValueError("Manifest requires a non-empty dut_id")
    if not expected_dut_id or expected_dut_id != dut_id.strip():
        raise ValueError("Manifest DUT identity does not match the effective DUT ID")
    if manifest.get("recovery") != "ready":
        raise ValueError("Manifest requires recovery=ready")
    backend = manifest.get("backend")
    if kind == "nmi-perf" and backend != "pmu_pseudo_nmi":
        raise ValueError("NMI perf requires backend=pmu_pseudo_nmi")
    if kind == "nmi-hardlockup" and backend not in ("sdei", "pmu_pseudo_nmi"):
        raise ValueError("NMI hardlockup backend must be sdei or pmu_pseudo_nmi")
    cpu = manifest.get("cpu")
    if not isinstance(cpu, int) or isinstance(cpu, bool) or cpu < 0:
        raise ValueError("Manifest cpu must be a non-negative integer")
    maximum = manifest.get("max_irqoff_ms")
    if not isinstance(maximum, int) or isinstance(maximum, bool):
        raise ValueError("Manifest requires integer max_irqoff_ms")
    upper = 1000 if kind == "nmi-perf" else 25000
    lower = 100 if kind == "nmi-perf" else 1
    if not lower <= maximum <= upper:
        raise ValueError(f"max_irqoff_ms must be in {lower}..{upper}")
    return manifest


def evaluate_tests(test_ids, progress, runner_exit):
    if isinstance(test_ids, str):
        test_ids = [test_ids]
    entries = greenlit_coverage.parse_progress(progress)
    reports = [greenlit_coverage._test_report(test_id, entries) for test_id in test_ids]
    failed_tests = sorted(
        test_id for test_id, info in entries.items()
        if info.get("Result") in greenlit_coverage.FAILED_RESULTS
    )
    if runner_exit != 0 or failed_tests or any(item["status"] == "FAILED" for item in reports):
        execution = "FAIL"
    elif any(item["status"] != "PASS" for item in reports):
        execution = "INCONCLUSIVE"
    else:
        execution = "PASS"
    return execution, reports, failed_tests


def evaluate_phase(phase, command_results, include_i2c=True):
    valid_results = [result for result in command_results if result["progress"] is not None]
    if not valid_results:
        return "FAIL", {
            "schema_version": 1,
            "phase": phase,
            "execution_status": "FAIL",
            "coverage_status": "UNKNOWN",
            "test_results": [],
            "commands": command_results,
            "untracked_disruptive": list(UNTRACKED_DISRUPTIVE),
        }

    contract = greenlit_coverage.load_contract()
    test_reports = []
    coverage_evaluations = []
    for result in valid_results:
        execution, reports, failed_tests = evaluate_tests(
            result.get("progress_tests", result["tests"]),
            result["progress"], result["runner_exit"]
        )
        result["execution"] = execution
        result["test_results"] = reports
        result["failed_tests"] = failed_tests
        test_reports.extend(reports)
        coverage_evaluations.append(greenlit_coverage.evaluate(
            contract, result["progress"], result["runner_exit"]
        ))

    statuses = {result["execution"] for result in valid_results}
    incomplete_i2c = phase == "standard" and not include_i2c
    incomplete_progress = len(valid_results) != len(command_results)
    if incomplete_progress or "FAIL" in statuses:
        execution = "FAIL"
    elif "INCONCLUSIVE" in statuses or incomplete_i2c:
        execution = "INCONCLUSIVE"
    else:
        execution = "PASS"
    coverage_status = "UNKNOWN" if incomplete_progress else (
        "FAIL" if any(item["status"] == "FAIL" for item in coverage_evaluations) else "PASS"
    )
    return execution, {
        "schema_version": 1,
        "phase": phase,
        "execution_status": execution,
        "coverage_status": coverage_status,
        "test_results": test_reports,
        "commands": command_results,
        "coverage_evaluations": coverage_evaluations,
        "untracked_disruptive": list(UNTRACKED_DISRUPTIVE),
    }


def progress_snapshot(session_root):
    root = Path(session_root)
    if not root.is_dir():
        return {}
    return {
        path: path.stat().st_mtime_ns
        for path in root.glob("**/test_progress.json")
    }


def changed_progress(before, session_root, started_ns, expected_ids):
    after = progress_snapshot(session_root)
    changed = [
        path for path, mtime in after.items()
        if before.get(path) != mtime and mtime >= started_ns - 2_000_000_000
    ]
    expected = set(expected_ids)
    validated = []
    for path in changed:
        try:
            progress = json.loads(path.read_text(encoding="utf-8"))
            entries = greenlit_coverage.parse_progress(progress)
        except (OSError, ValueError, json.JSONDecodeError) as err:
            raise RuntimeError(f"Cannot validate progress {path}: {err}") from err
        actual = set(entries)
        if actual != expected:
            raise RuntimeError(
                f"Progress {path} does not match the current command test IDs: "
                f"expected {sorted(expected)}, got {sorted(actual)}"
            )
        validated.append((path, progress))
    if len(validated) != 1:
        raise RuntimeError(
            f"Expected exactly one current progress for this command, got {len(validated)}"
        )
    return validated[0]


def command_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def kill_process_group(process, sig):
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def collect_after_kill(process):
    try:
        stdout, stderr = process.communicate(timeout=5)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as err:
        stdout = command_text(getattr(err, "output", ""))
        stderr = command_text(getattr(err, "stderr", ""))
        process.stdout.close() if process.stdout else None
        process.stderr.close() if process.stderr else None
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
    return stdout, stderr


def run_process(command, timeout, env=None):
    def raise_interrupt(_signum, _frame):
        raise KeyboardInterrupt

    previous_handler = signal.signal(signal.SIGTERM, raise_interrupt)
    process = subprocess.Popen(
        command, start_new_session=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env,
    )
    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except KeyboardInterrupt:
            kill_process_group(process, signal.SIGTERM)
            try:
                stdout, stderr = process.communicate(timeout=5)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                kill_process_group(process, signal.SIGKILL)
                stdout, stderr = collect_after_kill(process)
            return subprocess.CompletedProcess(command, 130, stdout, stderr)
        except subprocess.TimeoutExpired:
            kill_process_group(process, signal.SIGTERM)
            try:
                stdout, stderr = process.communicate(timeout=5)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                kill_process_group(process, signal.SIGKILL)
                stdout, stderr = collect_after_kill(process)
            return subprocess.CompletedProcess(command, 124, stdout, stderr)
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        signal.signal(signal.SIGTERM, previous_handler)


def ensure_recovery_state(result, host_root):
    if "recovery_state" in result:
        return
    try:
        result["recovery_state"] = recovery_state(host_root)
    except (OSError, RuntimeError) as err:
        result["recovery_error"] = str(err)


def mark_recovery(result, host_root):
    result["recovery_required"] = True
    ensure_recovery_state(result, host_root)


def recovery_state(root):
    root = Path(root)
    state = {"modules": {}, "cpu_online": {}}
    for name in (
        "vera_nmi_watchdog", "vera_nmi_perf_probe", "bbml2_capability_probe",
        "mthp_contpte_probe",
    ):
        state["modules"][name] = (root / f"sys/module/{name}").exists()
    for path in root.glob("sys/devices/system/cpu/cpu[0-9]*/online"):
        try:
            state["cpu_online"][path.parent.name] = path.read_text(encoding="utf-8").strip()
        except OSError as err:
            state["cpu_online"][path.parent.name] = f"ERROR: {err}"
    return state


def validate_preflight(report, host_root, env):
    if report.get("schema_version") != 1 or report.get("root") != "/":
        raise ValueError("Preflight was not generated for the running DUT root")
    for field in ("standard_ready", "late_cpu_ready", "nmi_perf_ready", "nmi_hardlockup_ready", "i2c_ready"):
        if not isinstance(report.get(field), bool):
            raise ValueError(f"Preflight field must be boolean: {field}")
    dut_id, identity_source, serial = resolve_dut_identity(host_root)
    if not dut_id or report.get("dut_id") != dut_id:
        raise ValueError("Preflight DUT identity is stale or does not match the effective DUT ID")
    if report.get("product_serial") != serial:
        raise ValueError("Preflight raw DMI identity is stale")
    if report.get("dut_identity_source") != identity_source:
        raise ValueError("Preflight DUT identity source changed after preflight")
    if report.get("kernel_release") != os.uname().release:
        raise ValueError("Preflight kernel release is stale")
    generated = report.get("generated_at_ns")
    if not isinstance(generated, int) or isinstance(generated, bool):
        raise ValueError("Preflight generated_at_ns must be an integer")
    age = time.time_ns() - generated
    if age < 0 or age > PREFLIGHT_MAX_AGE_NS:
        raise ValueError("Preflight is stale or generated in the future")
    raw = env.get("TEGRA410_I2C_READ_TARGETS", "")
    targets = parse_i2c_targets(raw, discover_i2c_buses(host_root))
    if report["i2c_ready"]:
        if not targets or report.get("i2c_targets_hash") != i2c_targets_hash(raw):
            raise ValueError("I2C read targets changed after preflight")
    return targets


def run_phase(phase, execute=False, allow_disruptive=False, output=None,
              glt="glt-test-suite", ext_dir="/usr/share/greenlit/executing_dir",
              session_root="/var/cache/greenlit", timeout=3600,
              preflight_report=None, runner=run_process, lock_path="/var/lock/vera-supplier-tests.lock",
              validate_host=True, host_root="/", env=None, preflight_collector=None):
    commands = build_commands(phase, glt, ext_dir)
    if not execute:
        return 0, {
            "schema_version": 1,
            "phase": phase,
            "execution_status": "DRY_RUN",
            "commands": [item["command"] for item in commands],
            "hardware_verified": False,
        }
    if os.geteuid() != 0:
        raise ValueError("Real execution requires root; dry-run is available without root")
    if phase != "standard" and not allow_disruptive:
        raise ValueError(f"{phase} requires --allow-disruptive")
    if preflight_report is None:
        raise ValueError("Real execution requires a preflight report")
    if not isinstance(preflight_report, dict):
        raise ValueError("Preflight JSON must be an object")
    if output is None:
        raise ValueError("--output is required for real execution")

    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        if preflight_collector is not None:
            preflight_report = preflight_collector(root=host_root, env=env)
        ready_field = {
            "standard": "standard_ready",
            "late-cpu": "late_cpu_ready",
            "nmi-perf": "nmi_perf_ready",
            "nmi-hardlockup": "nmi_hardlockup_ready",
        }[phase]
        if preflight_report.get(ready_field) is not True:
            phase_blockers = preflight_report.get("phase_blockers", {})
            if not isinstance(phase_blockers, dict):
                phase_blockers = {}
            blockers = phase_blockers.get(phase, preflight_report.get("blockers", []))
            raise ValueError(f"Preflight does not allow {phase}: {blockers}")
        env = dict(os.environ if env is None else env)
        include_i2c = preflight_report.get("i2c_ready") is True
        if validate_host:
            targets = validate_preflight(preflight_report, host_root, env)
        else:
            targets = preflight_report.get("i2c_targets", [])
        if include_i2c and targets:
            env["TEGRA410_I2C_READ_TARGETS"] = env.get("TEGRA410_I2C_READ_TARGETS", "")
            env["TEGRA410_I2C_BUSES"] = ",".join(
                str(bus) for bus in sorted({item["bus"] for item in targets})
            )
        if phase == "standard" and not include_i2c:
            commands[1] = {
                "command": [glt, "--ext_executable", "--ext-dir", ext_dir,
                            *test_args([EXTERNAL_STANDARD[0]])],
                "tests": [EXTERNAL_STANDARD[0]],
                "progress_tests": progress_test_ids([EXTERNAL_STANDARD[0]]),
            }
        output = Path(output)
        output.mkdir(parents=True, exist_ok=False)
        (output / "preflight.json").write_text(
            json.dumps(preflight_report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        command_results = []
        current_result = None
        try:
            for index, spec in enumerate(commands):
                current_result = None
                before = progress_snapshot(session_root)
                started_ns = time.time_ns()
                completed = runner(spec["command"], timeout=timeout, env=env)
                result = {
                    "command": spec["command"],
                    "tests": spec["tests"],
                    "progress_tests": spec["progress_tests"],
                    "runner_exit": completed.returncode,
                    "progress_path": None,
                    "progress": None,
                }
                current_result = result
                command_results.append(result)
                ensure_recovery_state(result, host_root)
                if completed.returncode != 0:
                    mark_recovery(result, host_root)
                (output / f"command-{index}.stdout").write_text(
                    completed.stdout or "", encoding="utf-8"
                )
                (output / f"command-{index}.stderr").write_text(
                    completed.stderr or "", encoding="utf-8"
                )
                try:
                    progress_path, progress = changed_progress(
                        before, session_root, started_ns, spec["progress_tests"]
                    )
                except (RuntimeError, OSError, ValueError, json.JSONDecodeError) as err:
                    result["error"] = str(err)
                    if completed.returncode != 0:
                        mark_recovery(result, host_root)
                    break
                progress_copy = output / f"command-{index}-progress.json"
                shutil.copyfile(progress_path, progress_copy)
                result["progress_path"] = str(progress_copy)
                result["progress"] = progress
                result["execution"] = evaluate_tests(
                    spec["progress_tests"], progress, completed.returncode
                )[0]
                if result["execution"] == "FAIL":
                    mark_recovery(result, host_root)
                    break
        except (RuntimeError, OSError, ValueError, json.JSONDecodeError) as err:
            if current_result is not None:
                current_result["error"] = str(err)
            else:
                command_results.append({
                    "command": [],
                    "tests": [],
                    "runner_exit": 2,
                    "progress_path": None,
                    "progress": None,
                    "error": str(err),
                })

        for result in command_results:
            if result.get("error") or result.get("execution") == "FAIL" or result["runner_exit"] != 0:
                result["recovery_required"] = True
                ensure_recovery_state(result, host_root)

        try:
            execution, report = evaluate_phase(phase, command_results, include_i2c)
        except (RuntimeError, OSError, ValueError, json.JSONDecodeError) as err:
            execution = "FAIL"
            report = {
                "schema_version": 1,
                "phase": phase,
                "execution_status": execution,
                "coverage_status": "UNKNOWN",
                "test_results": [],
                "commands": command_results,
                "error": str(err),
                "untracked_disruptive": list(UNTRACKED_DISRUPTIVE),
            }
        for result in command_results:
            result.pop("progress", None)
        report["hardware_execution_attempted"] = True
        report["hardware_verified"] = False
        (output / "run-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return (0 if execution == "PASS" else 4 if execution == "INCONCLUSIVE" else 1), report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Vera supplier phased test runner")
    parser.add_argument("phase", choices=PHASES)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--allow-disruptive", action="store_true")
    parser.add_argument("--output")
    parser.add_argument("--glt", default="glt-test-suite")
    parser.add_argument("--glt-python")
    parser.add_argument("--ext-dir", default="/usr/share/greenlit/executing_dir")
    parser.add_argument("--session-root", default="/var/cache/greenlit")
    parser.add_argument("--lock", default="/var/lock/vera-supplier-tests.lock")
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--preflight", help="Preflight JSON from preflight.py")
    args = parser.parse_args(argv)

    preflight_report = None
    try:
        if args.preflight:
            preflight_report = json.loads(Path(args.preflight).read_text(encoding="utf-8"))
            if not isinstance(preflight_report, dict):
                raise ValueError("Preflight JSON must be an object")
        preflight_collector = None
        if args.execute:
            try:
                from . import preflight as supplier_preflight
            except ImportError:
                import preflight as supplier_preflight
            preflight_collector = partial(
                supplier_preflight.collect_preflight,
                glt=args.glt, glt_python=args.glt_python, ext_dir=args.ext_dir,
            )
        returncode, report = run_phase(
            args.phase, execute=args.execute,
            allow_disruptive=args.allow_disruptive,
            output=args.output, glt=args.glt, ext_dir=args.ext_dir,
            session_root=args.session_root, timeout=args.timeout,
            preflight_report=preflight_report, lock_path=args.lock,
            preflight_collector=preflight_collector,
        )
    except (OSError, ValueError, RuntimeError, ImportError, json.JSONDecodeError) as err:
        print(f"Runner error: {err}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return returncode


if __name__ == "__main__":
    sys.exit(main())
