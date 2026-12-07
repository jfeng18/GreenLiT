#!/usr/bin/env python3

import argparse
import json
import platform
import re
import subprocess
import sys
from pathlib import Path

JOURNAL_TIMEOUT_SECONDS = 30
KERNEL_WHITESPACE = " \t\n\r\v\f"


class PreflightError(ValueError):
    pass


def parse_config(config_text):
    return {
        match.group(1): match.group(2).strip()
        for match in re.finditer(r"^(CONFIG_\w+)=(.*)$", config_text, re.MULTILINE)
    }


def parse_cpu_identity(cpuinfo_text):
    implementer_match = re.search(
        r"^CPU implementer\s*:\s*(\S+)", cpuinfo_text, re.MULTILINE
    )
    part_match = re.search(r"^CPU part\s*:\s*(\S+)", cpuinfo_text, re.MULTILINE)
    if implementer_match is None or part_match is None:
        generic = re.search(r"^(model name|vendor_id)\s*:\s*(\S+)", cpuinfo_text, re.MULTILINE)
        if implementer_match is None and part_match is None and generic:
            return {"implementer": "", "part": "", "vera_olympus": False}
        raise PreflightError("Cannot identify CPU implementer and part from cpuinfo")
    implementer = implementer_match.group(1).lower()
    part = part_match.group(1).lower()
    return {
        "implementer": implementer,
        "part": part,
        "vera_olympus": implementer == "0x4e" and part == "0x010",
    }


def cmdline_options(cmdline):
    options = []
    position = 0
    while position < len(cmdline):
        while position < len(cmdline) and cmdline[position] in KERNEL_WHITESPACE:
            position += 1
        if position >= len(cmdline):
            break

        quoted = cmdline[position] == '"'
        in_quote = quoted
        if quoted:
            position += 1
        start = position
        equals = None
        while position < len(cmdline):
            char = cmdline[position]
            if char in KERNEL_WHITESPACE and not in_quote:
                break
            if equals is None and char == "=":
                equals = position
            if char == '"':
                in_quote = not in_quote
            position += 1
        end = position

        if equals is None:
            name = cmdline[start:end]
            value = None
        else:
            name = cmdline[start:equals]
            value_start = equals + 1
            value_end = end
            if value_start < len(cmdline) and cmdline[value_start] == '"':
                value_start += 1
                if end > start and cmdline[end - 1] == '"':
                    value_end -= 1
            value = cmdline[value_start:value_end]
            if quoted and value.endswith('"'):
                value = value[:-1]
        if quoted and value is None and name.endswith('"'):
            name = name[:-1]

        if value is None and name == "--":
            break
        options.append((name.replace("-", "_"), value))
        if position < len(cmdline):
            position += 1
    return options


def has_any_cmdline_option(options, name):
    return any(option_name.startswith(name) for option_name, _ in options)


def pseudo_nmi_cmdline_enabled(options):
    enabled = False
    for name, value in options:
        if name != "irqchip.gicv3_pseudo_nmi" or not value:
            continue
        normalized = value.lower()
        if normalized[0] in ("y", "t", "1"):
            enabled = True
        elif normalized[0] in ("n", "f", "0"):
            enabled = False
        elif normalized[0] == "o" and len(normalized) > 1:
            if normalized[1] == "n":
                enabled = True
            elif normalized[1] == "f":
                enabled = False
    return enabled


def evaluate_preflight(config_text, cmdline, cpuinfo_text, kernel_log):
    identity = parse_cpu_identity(cpuinfo_text)
    if not identity["vera_olympus"]:
        return {
            "schema_version": 1,
            "status": "NOT_VERA",
            "platform": identity,
            "backends": {},
            "hardlockup_selection": "unconfirmed",
            "hardlockup_configured_preference": "none",
            "runtime_validation_required": [],
        }

    config = parse_config(config_text)
    options = cmdline_options(cmdline)
    sdei_configured = all(
        config.get(name) == "y"
        for name in (
            "CONFIG_ARM_SDE_INTERFACE",
            "CONFIG_SDEI_WATCHDOG",
            "CONFIG_HARDLOCKUP_DETECTOR",
        )
    )
    sdei_disabled = has_any_cmdline_option(options, "disable_sdei_nmi_watchdog")
    sdei_observed = "SDEI Watchdog registered successfully" in kernel_log
    sdei_candidate = sdei_configured and not sdei_disabled
    sdei_blockers = []
    if not sdei_configured:
        sdei_blockers.append("Required SDEI watchdog kernel configuration is incomplete")
    if sdei_disabled:
        sdei_blockers.append("disable_sdei_nmi_watchdog is set")
    if sdei_candidate and not sdei_observed:
        sdei_blockers.append("SDEI watchdog registration was not observed in the supplied boot log")

    pseudo_configured = config.get("CONFIG_ARM64_PSEUDO_NMI") == "y"
    pseudo_cmdline = pseudo_nmi_cmdline_enabled(options)
    pseudo_gic_observed = "Pseudo-NMIs enabled using " in kernel_log
    perf_enabled_text = "NMI watchdog: Enabled. Permanently consumes one hw-PMU counter."
    perf_disabled_text = "Perf NMI watchdog permanently disabled"
    perf_enabled_position = kernel_log.rfind(perf_enabled_text)
    perf_disabled_position = kernel_log.rfind(perf_disabled_text)
    if perf_enabled_position < 0 and perf_disabled_position < 0:
        perf_watchdog_state = "not_observed"
    elif perf_enabled_position > perf_disabled_position:
        perf_watchdog_state = "enabled"
    else:
        perf_watchdog_state = "disabled"
    perf_watchdog_observed = perf_watchdog_state == "enabled"
    perf_watchdog_disabled = perf_watchdog_state == "disabled"
    pseudo_candidate = pseudo_configured and pseudo_cmdline and not perf_watchdog_disabled
    pseudo_hardlockup_configured = all(
        config.get(name) == "y"
        for name in ("CONFIG_HARDLOCKUP_DETECTOR", "CONFIG_HARDLOCKUP_DETECTOR_PERF")
    )
    pseudo_blockers = []
    if not pseudo_configured:
        pseudo_blockers.append("CONFIG_ARM64_PSEUDO_NMI=y is missing")
    if not pseudo_cmdline:
        pseudo_blockers.append("irqchip.gicv3_pseudo_nmi=1 is missing")
    if perf_watchdog_disabled:
        pseudo_blockers.append("Perf NMI watchdog reported itself permanently disabled")
    if pseudo_candidate and not pseudo_gic_observed:
        pseudo_blockers.append("GIC pseudo-NMI enablement was not observed in the supplied boot log")
    if pseudo_candidate and not perf_watchdog_observed:
        pseudo_blockers.append("PMU NMI watchdog enablement was not observed in the supplied boot log")

    candidates = []
    if sdei_candidate:
        candidates.append("sdei_hardlockup")
    if pseudo_candidate:
        candidates.append("pmu_pseudo_nmi")

    if sdei_candidate:
        configured_preference = "sdei_preferred"
    elif pseudo_candidate and pseudo_hardlockup_configured:
        configured_preference = "pmu_pseudo_nmi"
    else:
        configured_preference = "none"

    if sdei_candidate:
        selection = "sdei_preferred" if sdei_observed else "unconfirmed"
    elif (
        pseudo_candidate
        and pseudo_gic_observed
        and perf_watchdog_observed
        and pseudo_hardlockup_configured
    ):
        selection = "pmu_pseudo_nmi"
    else:
        selection = "unconfirmed"

    runtime_required = [
        "Confirm the actual backend and firmware/IRQ routing on the target Vera DUT",
        "Run bounded IRQ-off hardlockup validation on an isolated recoverable DUT",
    ]
    if pseudo_candidate:
        runtime_required.append(
            "Validate PMU overflow CPU and callchain samples during bounded IRQ-off"
        )
    runtime_required.append("NMI functional coverage remains NOT_RUN")

    return {
        "schema_version": 1,
        "status": "NEEDS_RUNTIME_VALIDATION" if candidates else "NO_CANDIDATE",
        "platform": identity,
        "backends": {
            "sdei_hardlockup": {
                "configured": sdei_configured,
                "registration_observed": sdei_observed,
                "candidate": sdei_candidate,
                "blockers": sdei_blockers,
            },
            "pmu_pseudo_nmi": {
                "configured": pseudo_configured and pseudo_cmdline,
                "cmdline_enabled": pseudo_cmdline,
                "gic_observed": pseudo_gic_observed,
                "hardlockup_observed": perf_watchdog_observed,
                "hardlockup_state": perf_watchdog_state,
                "hardlockup_configured": pseudo_hardlockup_configured,
                "candidate": pseudo_candidate,
                "blockers": pseudo_blockers,
            },
            "sdei_cross_cpu": {
                "configured": config.get("CONFIG_ARM_SDEI_NMI") == "y",
                "watchdog_backend": False,
            },
        },
        "hardlockup_selection": selection,
        "hardlockup_configured_preference": configured_preference,
        "runtime_validation_required": runtime_required,
    }


def read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as err:
        raise PreflightError(f"Cannot read {path}: {err}") from err


def read_boot_log():
    command = ["journalctl", "-k", "-b", "--no-pager"]
    try:
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=JOURNAL_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as err:
        raise PreflightError("journalctl timed out while reading the current boot log") from err
    except subprocess.CalledProcessError as err:
        detail = (err.stderr or "").strip()[-300:]
        raise PreflightError(f"journalctl failed: {detail or err.returncode}") from err
    except OSError as err:
        raise PreflightError(f"Cannot execute journalctl: {err}") from err
    return result.stdout


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Vera NMI backend preflight")
    parser.add_argument("--config", default=f"/boot/config-{platform.release()}")
    parser.add_argument("--cmdline", default="/proc/cmdline")
    parser.add_argument("--cpuinfo", default="/proc/cpuinfo")
    log_group = parser.add_mutually_exclusive_group()
    log_group.add_argument("--log", help="Read a saved kernel log instead of running journalctl")
    log_group.add_argument("--skip-log", action="store_true", help="Use configuration evidence only")
    args = parser.parse_args(argv)

    try:
        kernel_log = ""
        if args.log is not None:
            kernel_log = read_text(args.log)
        elif not args.skip_log:
            kernel_log = read_boot_log()
        report = evaluate_preflight(
            read_text(args.config),
            read_text(args.cmdline),
            read_text(args.cpuinfo),
            kernel_log,
        )
    except PreflightError as err:
        print(f"NMI preflight error: {err}", file=sys.stderr)
        return 2

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
