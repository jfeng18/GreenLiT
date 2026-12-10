# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Test NVIDIA Olympus PMCCNTR_EL0 handling."""

import errno
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from common import glt_core as GLTCore
from common import glt_utils
from common import perf_utils
from common.cpu_topology import parse_cpu_mask
from common.nv_device import NvDev


CPU_SYSFS_ROOT = Path("/sys/devices/system/cpu")

FIX_COMMIT = "49f2413f9b55"
FIX_SUBJECT = "perf/arm_pmu: Skip PMCCNTR_EL0 on NVIDIA Olympus"

IDLE_CYCLE_MAX = 100_000_000
MAX_DELTA_RATIO = 0.10
PROBE_SECONDS = 1
PROBE_TIMEOUT_SECONDS = 10

USER_READ_BUILD_TIMEOUT_SECONDS = 60
USER_READ_RUN_TIMEOUT_SECONDS = 20
USER_READ_GENERAL_INDEX_MAX = 31
USER_READ_PMCCNTR_INDEX = 32
USER_READ_SYSCTL_PATH = Path("/proc/sys/kernel/perf_user_access")
USER_READ_PROBE_SOURCE_DIR = Path(__file__).resolve().parent / "olympus_pmccntr_probe"
USER_READ_PROBE_REQUIRED_FILES = (
    USER_READ_PROBE_SOURCE_DIR / "Makefile",
    USER_READ_PROBE_SOURCE_DIR / "olympus_pmccntr_probe.c",
)


class UserReadInconclusive(Exception):
    """The native probe could not hold a stable hardware observation."""


def _singleton_topology_reason(cpu_sysfs_root):
    """Return why online CPU sibling topology is unsupported, else empty."""
    cpu_sysfs_root = Path(cpu_sysfs_root)
    online_path = cpu_sysfs_root / "online"
    try:
        online_cpus = parse_cpu_mask(online_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise ValueError(
            f"Cannot validate online CPU topology from {online_path}: {err}"
        ) from err

    if not online_cpus:
        raise ValueError(
            f"Cannot validate SMT topology because {online_path} is empty."
        )

    for cpu_id in sorted(online_cpus):
        siblings_path = (
            cpu_sysfs_root
            / f"cpu{cpu_id}"
            / "topology"
            / "thread_siblings_list"
        )
        try:
            siblings = parse_cpu_mask(
                siblings_path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as err:
            raise ValueError(
                f"Cannot validate SMT topology from {siblings_path}: {err}"
            ) from err

        if cpu_id not in siblings:
            raise ValueError(
                f"Cannot validate SMT topology because {siblings_path} "
                f"does not include CPU {cpu_id}: {sorted(siblings)}."
            )

        if siblings != {cpu_id}:
            return (
                f"CPU {cpu_id} exposes SMT siblings {sorted(siblings)} in "
                f"{siblings_path}; this test requires singleton firmware "
                "topology."
            )

    return ""


def _firmware_single_thread_reason(cpu_sysfs_root=CPU_SYSFS_ROOT):
    """Return why firmware-disabled SMT topology is unsupported, else empty.

    The generic ARM PMU SMT workaround checks firmware topology even when a
    sibling is offline. Requiring the kernel's ``notsupported`` state prevents
    ``nosmt`` from masking a missing Olympus-specific fix.
    """
    cpu_sysfs_root = Path(cpu_sysfs_root)
    smt_control_path = cpu_sysfs_root / "smt" / "control"
    try:
        smt_control = smt_control_path.read_text(encoding="utf-8").strip()
    except OSError as err:
        raise ValueError(
            "Cannot confirm that SMT is disabled in firmware because "
            f"{smt_control_path} is unreadable: {err}"
        ) from err

    if smt_control == "notsupported":
        return _singleton_topology_reason(cpu_sysfs_root)

    # off/forceoff disable threads in Linux but preserve firmware SMT topology;
    # notimplemented cannot establish that firmware exposed singleton cores.
    if smt_control in {"forceoff", "notimplemented", "off", "on"}:
        return (
            "This test requires SMT disabled in UEFI so Linux reports "
            f"'{smt_control_path}=notsupported'; current value is "
            f"{smt_control!r}. The nosmt kernel parameter or offline SMT "
            "siblings are not sufficient because the generic SMT "
            "workaround already avoids PMCCNTR_EL0."
        )

    raise ValueError(
        f"Cannot interpret SMT control value {smt_control!r} from "
        f"{smt_control_path}."
    )


def _runtime_precondition_reason():
    """Return the first unsupported runtime precondition reason, else empty."""
    topology_reason = _firmware_single_thread_reason()
    if topology_reason:
        return topology_reason
    return perf_utils.pmu_hardlockup_watchdog_reason()


def _parse_perf_stat_cycle_rows(stderr):
    """Return ordered cycle counts for each CPU from perf stat CSV output."""
    counts = {}

    for line in stderr.splitlines():
        parts = [part.strip() for part in line.strip().split(",")]
        if len(parts) < 4:
            continue

        cpu_match = re.fullmatch(r"(?:CPU)?(?P<cpu>[0-9]+)", parts[0])
        if cpu_match is None:
            continue
        event_name = parts[3].split(":", 1)[0]
        if event_name not in {"cycles", "cpu-cycles", "cpu_cycles"}:
            continue

        cpu_id = int(cpu_match.group("cpu"))
        count_field = parts[1]
        if count_field in {"<not counted>", "<not supported>"}:
            raise ValueError(
                f"CPU {cpu_id} cycle counter is unavailable: {count_field}"
            )

        try:
            count = int(count_field)
        except ValueError as err:
            raise ValueError(
                f"CPU {cpu_id} has an invalid cycle count {count_field!r}"
            ) from err
        if count < 0:
            raise ValueError(f"CPU {cpu_id} has a negative cycle count: {count}")

        counts.setdefault(cpu_id, []).append(count)

    return counts


def _parse_perf_stat_repeated_cycles(stderr, expected_count=2):
    """Parse exactly ``expected_count`` ordered cycle counts for every CPU."""
    counts = _parse_perf_stat_cycle_rows(stderr)
    stderr_tail = stderr.strip()[-600:] or "<empty>"

    if not counts:
        raise ValueError(
            "No per-CPU cycle counts found in perf stat output; "
            f"stderr tail: {stderr_tail}"
        )

    for cpu_id, cpu_counts in sorted(counts.items()):
        if len(cpu_counts) != expected_count:
            raise ValueError(
                f"CPU {cpu_id} reported {len(cpu_counts)} cycle counts; "
                f"expected {expected_count}; stderr tail: {stderr_tail}"
            )

    return counts


def _probe_olympus_pmccntr(logger, perf_cmd):
    """Measure two grouped system-wide CPU_CYCLES events for one second."""
    command = [
        perf_cmd,
        "stat",
        "-x,",
        "-a",
        "-A",
        "-e",
        "{cycles,cycles}:e",
        "--",
        sys.executable,
        "-c",
        f"import time; time.sleep({PROBE_SECONDS})",
    ]

    try:
        result = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as err:
        raise ValueError(
            f"perf stat timed out after {PROBE_TIMEOUT_SECONDS} seconds"
        ) from err
    except subprocess.CalledProcessError as err:
        stderr = err.stderr or ""
        logger.debug(
            "Olympus PMCCNTR perf stat returncode=%d stderr=%s",
            err.returncode,
            stderr.strip()[-1200:],
        )
        raise ValueError(
            f"perf stat exited with status {err.returncode}; "
            f"stderr tail: {stderr.strip()[-600:] or '<empty>'}"
        ) from err
    except OSError as err:
        raise ValueError(f"Unable to execute perf stat: {err}") from err

    stderr = result.stderr or ""
    logger.debug(
        "Olympus PMCCNTR perf stat returncode=%d stderr=%s",
        result.returncode,
        stderr.strip()[-1200:],
    )

    return _parse_perf_stat_repeated_cycles(stderr)


def _execute_user_read_probe(sd, mode, logger):
    """Build, execute, and remove one Olympus direct-read probe mode."""
    probe_path = Path(sd.log_dir) / f"olympus-pmccntr-{mode}.probe"
    result = None
    failure_reason = ""

    if mode not in {"el0", "long64"}:
        return None, f"Unknown Olympus PMCCNTR probe mode: {mode}"
    if not glt_utils.is_cli_available("make"):
        return None, "Please install 'make' to build the Olympus PMCCNTR probe"
    missing_files = [
        str(path) for path in USER_READ_PROBE_REQUIRED_FILES if not path.is_file()
    ]
    if missing_files:
        return None, "Olympus PMCCNTR probe source is missing: " + ", ".join(
            missing_files
        )

    try:
        probe_path.unlink(missing_ok=True)
        try:
            build_result = glt_utils.run_command(
                [
                    "make",
                    "-C",
                    str(USER_READ_PROBE_SOURCE_DIR),
                    f"OUTPUT={probe_path}",
                ],
                "Olympus PMCCNTR probe build failed",
                timeout=USER_READ_BUILD_TIMEOUT_SECONDS,
            )
        except RuntimeError as error:
            failure_reason = str(error)
        else:
            if build_result.stdout:
                logger.debug(
                    "Olympus PMCCNTR probe build output:\n%s",
                    build_result.stdout.rstrip(),
                )
        if not failure_reason and (
            not probe_path.is_file() or not os.access(probe_path, os.X_OK)
        ):
            failure_reason = f"Olympus PMCCNTR probe build did not create {probe_path}"
        if not failure_reason:
            result = subprocess.run(
                [str(probe_path), mode],
                check=False,
                capture_output=True,
                text=True,
                timeout=USER_READ_RUN_TIMEOUT_SECONDS,
            )
            if result.stdout:
                logger.debug(
                    "Olympus PMCCNTR %s stdout:\n%s", mode, result.stdout.rstrip()
                )
            if result.stderr:
                logger.debug(
                    "Olympus PMCCNTR %s stderr:\n%s", mode, result.stderr.rstrip()
                )
    except subprocess.TimeoutExpired as error:
        failure_reason = (
            f"Olympus PMCCNTR {mode} operation timed out after {error.timeout} seconds"
        )
    except OSError as error:
        failure_reason = f"Unable to execute Olympus PMCCNTR {mode} operation: {error}"

    try:
        probe_path.unlink(missing_ok=True)
    except OSError as error:
        cleanup_reason = f"Unable to remove Olympus PMCCNTR probe {probe_path}: {error}"
        failure_reason = (
            f"{failure_reason}; additionally, {cleanup_reason}"
            if failure_reason
            else cleanup_reason
        )
    return result, failure_reason


def _parse_user_read_probe_result(result, mode):
    """Parse one native probe result without treating observations as verdicts."""
    if result is None:
        raise ValueError("Olympus PMCCNTR probe did not execute")
    if result.returncode == 3:
        raise UserReadInconclusive(
            f"Olympus PMCCNTR {mode} probe could not obtain a stable counter: "
            f"{(result.stderr or '').strip()[-600:] or '<empty>'}"
        )
    if result.returncode:
        raise ValueError(
            f"Olympus PMCCNTR {mode} probe exited with status {result.returncode}; "
            f"stderr tail: {(result.stderr or '').strip()[-600:] or '<empty>'}"
        )
    try:
        observation = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError(
            f"Olympus PMCCNTR {mode} probe returned invalid JSON: {error}"
        ) from error
    if not isinstance(observation, dict) or observation.get("mode") != mode:
        raise ValueError(
            f"Olympus PMCCNTR probe returned an unexpected result for {mode}: "
            f"{observation!r}"
        )
    return observation


def _run_user_read_probe(sd, mode, logger):
    """Run a probe with perf_user_access enabled and restore its original value."""
    try:
        original_access = USER_READ_SYSCTL_PATH.read_text(encoding="ascii").strip()
    except OSError as error:
        raise ValueError(f"Cannot read {USER_READ_SYSCTL_PATH}: {error}") from error
    if original_access not in {"0", "1"}:
        raise ValueError(
            f"Unexpected {USER_READ_SYSCTL_PATH} value: {original_access!r}"
        )

    result = None
    failure_reason = ""
    primary_error = None
    try:
        if original_access == "0":
            USER_READ_SYSCTL_PATH.write_text("1", encoding="ascii")
        result, failure_reason = _execute_user_read_probe(sd, mode, logger)
    except OSError as error:
        primary_error = error
    finally:
        if original_access == "0":
            try:
                USER_READ_SYSCTL_PATH.write_text("0", encoding="ascii")
            except OSError as error:
                cleanup_reason = (
                    f"Unable to restore {USER_READ_SYSCTL_PATH} to 0: {error}"
                )
                failure_reason = (
                    f"{failure_reason}; additionally, {cleanup_reason}"
                    if failure_reason
                    else cleanup_reason
                )
    if primary_error is not None:
        if failure_reason:
            raise ValueError(
                f"{primary_error}; additionally, {failure_reason}"
            ) from primary_error
        raise primary_error
    if failure_reason:
        raise ValueError(failure_reason)
    return _parse_user_read_probe_result(result, mode)


def _required_int(observation, key):
    """Read a bounded-schema signed integer from the native observation."""
    value = observation.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"Olympus PMCCNTR probe field {key} is invalid: {value!r}")
    return value


def _required_nonnegative_int(observation, key):
    """Read a bounded-schema nonnegative integer from the native observation."""
    value = _required_int(observation, key)
    if value < 0:
        raise ValueError(f"Olympus PMCCNTR probe field {key} is invalid: {value!r}")
    return value


def _validate_counter_observation(observation, prefix, expected_width):
    """Validate one stable direct-read observation and return its summary."""
    label = prefix.rstrip("_") or "cycles"
    open_errno = _required_nonnegative_int(observation, f"{prefix}open_errno")
    if open_errno in {errno.EAGAIN, errno.EBUSY}:
        raise UserReadInconclusive(
            f"Olympus {label} event could not obtain a counter: "
            f"{errno.errorcode[open_errno]}"
        )
    if open_errno:
        raise ValueError(
            f"Olympus {label} event open failed with "
            f"{errno.errorcode.get(open_errno, open_errno)}"
        )

    before_index = _required_nonnegative_int(observation, f"{prefix}before_index")
    index = _required_nonnegative_int(observation, f"{prefix}index")
    for sampled_index in (before_index, index):
        if sampled_index == USER_READ_PMCCNTR_INDEX:
            raise ValueError(
                f"Olympus {label} event used PMCCNTR index {sampled_index}; "
                f"expected a programmable counter. Check {FIX_COMMIT}"
            )
        if not 1 <= sampled_index <= USER_READ_GENERAL_INDEX_MAX:
            raise ValueError(
                f"Olympus {label} event used invalid counter index {sampled_index}"
            )

    before_width = _required_nonnegative_int(observation, f"{prefix}before_width")
    width = _required_nonnegative_int(observation, f"{prefix}width")
    before_offset = _required_int(observation, f"{prefix}before_offset")
    offset = _required_int(observation, f"{prefix}offset")
    if before_index != index or before_width != width or before_offset != offset:
        raise UserReadInconclusive(
            f"Olympus {label} event changed counter metadata during the sample: "
            f"index {before_index}->{index}, width {before_width}->{width}, "
            f"offset {before_offset}->{offset}"
        )

    before_enabled = _required_nonnegative_int(observation, f"{prefix}before_enabled")
    enabled = _required_nonnegative_int(observation, f"{prefix}enabled")
    before_running = _required_nonnegative_int(observation, f"{prefix}before_running")
    running = _required_nonnegative_int(observation, f"{prefix}running")
    if not before_running or not running:
        raise UserReadInconclusive(f"Olympus {label} event was not continuously running")
    if before_running > before_enabled or running > enabled:
        raise ValueError(f"Olympus {label} event reported time_running > time_enabled")

    delta = _required_nonnegative_int(observation, f"{prefix}delta")
    if width != expected_width:
        raise ValueError(
            f"Olympus {label} direct-read width is {width}, expected {expected_width}"
        )
    if not delta:
        raise ValueError(f"Olympus {label} direct-read counter did not advance")
    return f"index={index} width={width} delta={delta}"


def _validate_el0_direct_read(observation):
    """Validate programmable-counter access and simultaneous PMCCNTR rejection."""
    if observation.get("pmccntr_sigill") is False:
        raise ValueError(
            "PMCCNTR_EL0 remained readable while a programmable counter had EL0 "
            f"access; the Olympus CR restriction is missing. Check {FIX_COMMIT}"
        )
    counter_summary = _validate_counter_observation(observation, "", 32)
    if observation.get("pmccntr_sigill") is not True:
        raise ValueError("Olympus PMCCNTR probe omitted the PMCCNTR_EL0 rejection check")
    return (
        "Olympus programmable-counter EL0 direct-read passed "
        f"({counter_summary}); PMCCNTR_EL0 raised SIGILL"
    )


def _validate_64bit_user_read(observation):
    """Validate cycles against the independent native-long instructions probe."""
    probe_errno = _required_nonnegative_int(observation, "probe_open_errno")
    if probe_errno in {errno.EAGAIN, errno.EBUSY}:
        raise UserReadInconclusive("Olympus native-long instructions probe is busy")
    if probe_errno not in {0, errno.EOPNOTSUPP}:
        raise ValueError(
            "Olympus native-long instructions probe failed with "
            f"{errno.errorcode.get(probe_errno, probe_errno)}"
        )
    if not probe_errno:
        if observation.get("target_pmccntr_sigill") is False:
            raise ValueError(
                "Olympus 64-bit cycles used a programmable counter but PMCCNTR_EL0 "
                f"remained readable. Check {FIX_COMMIT}"
            )
        probe_summary = _validate_counter_observation(observation, "probe_", 64)
        target_summary = _validate_counter_observation(observation, "target_", 64)
        if observation.get("target_pmccntr_sigill") is not True:
            raise ValueError("Olympus 64-bit cycles omitted the PMCCNTR rejection check")
        return (
            "Olympus native-long 64-bit user-read passed: instructions "
            f"{probe_summary}; cycles {target_summary}; PMCCNTR_EL0 raised SIGILL"
        )

    target_errno = _required_nonnegative_int(observation, "target_open_errno")
    if target_errno in {errno.EAGAIN, errno.EBUSY}:
        raise UserReadInconclusive("Olympus 64-bit cycles event is busy")
    if target_errno != errno.EOPNOTSUPP:
        if target_errno:
            raise ValueError(
                "Olympus 64-bit cycles user-read failed with unexpected "
                f"{errno.errorcode.get(target_errno, target_errno)}"
            )
        raise ValueError(
            "Olympus 64-bit cycles user-read was accepted although the independent "
            f"instructions probe reported no native-long counter. Check {FIX_COMMIT}"
        )
    return (
        "Olympus has no runtime native-long user-read capability; both the "
        "instructions probe and 64-bit cycles correctly returned EOPNOTSUPP"
    )


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
@GLTCore.GLTPlan("stress")
def test_olympus_pmccntr_64bit_user_read(sd, logger):
    """Verify Olympus 64-bit user reads match native-long capability.

    PATCH: 49f2413f9b55 perf/arm_pmu: Skip PMCCNTR_EL0 on NVIDIA Olympus
    PATCH: https://lore.kernel.org/all/20260608234135.1856911-1-bwicaksono@nvidia.com/
    """
    if not NvDev().is_cpu_type("vera"):
        GLTCore.GLTTestResult.skip("This is not a Vera CPU; test is Vera-specific.")
    try:
        precondition_reason = _runtime_precondition_reason()
    except ValueError as err:
        GLTCore.GLTTestResult.fail(str(err))
    if precondition_reason:
        GLTCore.GLTTestResult.skip(precondition_reason)

    try:
        observation = _run_user_read_probe(sd, "long64", logger)
        summary = _validate_64bit_user_read(observation)
    except UserReadInconclusive as err:
        GLTCore.GLTTestResult.skip(f"Olympus 64-bit user-read is inconclusive: {err}")
    except (OSError, ValueError) as err:
        GLTCore.GLTTestResult.fail(
            f"Olympus 64-bit user-read validation failed: {err}"
        )
    logger.info("%s", summary)


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
@GLTCore.GLTPlan("stress")
def test_olympus_pmccntr_el0_direct_read(_, logger):
    """Verify programmable-counter EL0 reads while PMCCNTR remains disabled.

    PATCH: 49f2413f9b55 perf/arm_pmu: Skip PMCCNTR_EL0 on NVIDIA Olympus
    PATCH: https://lore.kernel.org/all/20260608234135.1856911-1-bwicaksono@nvidia.com/
    """
    if not NvDev().is_cpu_type("vera"):
        GLTCore.GLTTestResult.skip("This is not a Vera CPU; test is Vera-specific.")
    try:
        precondition_reason = _runtime_precondition_reason()
    except ValueError as err:
        GLTCore.GLTTestResult.fail(str(err))
    if precondition_reason:
        GLTCore.GLTTestResult.skip(precondition_reason)

    try:
        observation = _run_user_read_probe(_, "el0", logger)
        summary = _validate_el0_direct_read(observation)
    except UserReadInconclusive as err:
        GLTCore.GLTTestResult.skip(f"Olympus EL0 direct-read is inconclusive: {err}")
    except (OSError, ValueError) as err:
        GLTCore.GLTTestResult.fail(f"Olympus EL0 direct-read validation failed: {err}")
    logger.info("%s", summary)


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
@GLTCore.GLTPlan("stress")
def test_olympus_pmccntr_wfi_handling(_, logger):
    """Verify Olympus CPU_CYCLES events do not use PMCCNTR_EL0 in WFI/WFE.

    PATCH: 49f2413f9b55 perf/arm_pmu: Skip PMCCNTR_EL0 on NVIDIA Olympus
    PATCH: https://lore.kernel.org/all/20260608234135.1856911-1-bwicaksono@nvidia.com/
    """
    if not NvDev().is_cpu_type("vera"):
        GLTCore.GLTTestResult.skip(
            "This is not a Vera CPU; the Olympus PMCCNTR test is Vera-specific."
        )

    try:
        precondition_reason = _runtime_precondition_reason()
    except ValueError as err:
        GLTCore.GLTTestResult.fail(str(err))
    if precondition_reason:
        GLTCore.GLTTestResult.skip(precondition_reason)

    perf_cmd, perf_reason = perf_utils.resolve_perf_command()
    if perf_cmd is None:
        GLTCore.GLTTestResult.fail(perf_reason)

    try:
        cycle_counts = _probe_olympus_pmccntr(logger, perf_cmd)
    except ValueError as err:
        GLTCore.GLTTestResult.fail(f"Olympus PMCCNTR_EL0 probe failed: {err}")

    cycle_results = []
    for cpu_id, (first_cycles, second_cycles) in sorted(cycle_counts.items()):
        maximum_cycles = max(first_cycles, second_cycles)
        relative_delta = (
            abs(first_cycles - second_cycles) / maximum_cycles
            if maximum_cycles else 0.0
        )
        logger.debug(
            "Olympus PMCCNTR probe: cpu=%d first=%d second=%d delta=%.4f",
            cpu_id,
            first_cycles,
            second_cycles,
            relative_delta,
        )

        if first_cycles == 0 and second_cycles == 0:
            continue
        cycle_results.append(
            (cpu_id, first_cycles, second_cycles, relative_delta)
        )

    pmccntr_divergent = [
        result for result in cycle_results
        if result[1] > result[2] and result[3] > MAX_DELTA_RATIO
    ]
    if pmccntr_divergent:
        cpu_id, first_cycles, second_cycles, relative_delta = max(
            pmccntr_divergent, key=lambda result: result[3]
        )
        GLTCore.GLTTestResult.fail(
            f"CPU {cpu_id} grouped CPU_CYCLES counts showed the Olympus "
            f"PMCCNTR signature: first={first_cycles}, "
            f"second={second_cycles}, relative delta={relative_delta:.4f}, "
            f"maximum={MAX_DELTA_RATIO}. PMCCNTR_EL0 may have been used for "
            "the first event while the PE was in WFI/WFE; consider checking "
            f"whether the kernel is missing {FIX_COMMIT} ({FIX_SUBJECT})."
        )

    idle_results = [
        result for result in cycle_results if result[2] <= IDLE_CYCLE_MAX
    ]
    if not idle_results:
        GLTCore.GLTTestResult.skip(
            "No CPU had a positive programmable CPU_CYCLES count at or below "
            f"{IDLE_CYCLE_MAX}; cannot confirm Olympus PMCCNTR_EL0 behavior "
            "while a PE enters WFI/WFE."
        )

    reverse_divergent = [
        result for result in idle_results
        if result[1] < result[2] and result[3] > MAX_DELTA_RATIO
    ]
    if reverse_divergent:
        cpu_id, first_cycles, second_cycles, relative_delta = max(
            reverse_divergent, key=lambda result: result[3]
        )
        GLTCore.GLTTestResult.warn(
            f"CPU {cpu_id} grouped CPU_CYCLES counts diverged in the "
            f"unexpected direction: first={first_cycles}, "
            f"second={second_cycles}, relative delta={relative_delta:.4f}, "
            f"maximum={MAX_DELTA_RATIO}. The first event did not exceed the "
            "programmable-counter reference, so the Olympus PMCCNTR_EL0 "
            "regression state is inconclusive."
        )

    logger.info(
        "Olympus CPU_CYCLES counters matched on %d sufficiently idle CPUs",
        len(idle_results),
    )
