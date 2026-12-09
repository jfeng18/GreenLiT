# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Observe the running kernel's IMA boot-aggregate name."""

import platform

from common import glt_core as GLTCore
from scripts import check_kernel_config

MEASUREMENTS = "/sys/kernel/security/ima/ascii_runtime_measurements"
DEFAULT_AGGREGATE = "boot_aggregate"
LATE_AGGREGATE = "boot_aggregate_late"


def late_sync_required(kconfig):
    """Return whether the late-sync-specific validation can run."""
    return kconfig.get("CONFIG_IMA_INIT_LATE_SYNC") == "y"


def expected_aggregate_name(kconfig):
    """Return the aggregate name selected by the exact-release config."""
    if late_sync_required(kconfig):
        return LATE_AGGREGATE
    return DEFAULT_AGGREGATE


def aggregate_from_measurements(text):
    """Find either supported aggregate name in IMA measurement text."""
    for line in text.splitlines():
        line = line.rstrip()
        if line.endswith(" " + LATE_AGGREGATE):
            return LATE_AGGREGATE
        if line.endswith(" " + DEFAULT_AGGREGATE):
            return DEFAULT_AGGREGATE
    return None


@GLTCore.GLTTestAttr()
@GLTCore.GLTPlan("standard")
def test_ima_late_sync_boot_aggregate(_, logger):
    """Validate the late-sync aggregate only when the feature is enabled.

    An old kernel without IMA_INIT_LATE_SYNC, or a kernel with it disabled,
    is a prerequisite skip, not a validation pass. This validates the current
    boot only and does not prove TPM/PCR behavior.
    """
    config_path = "/boot/config-" + platform.uname().release
    try:
        kconfig = check_kernel_config.parse_kconfig(config_path)
    except OSError as error:
        GLTCore.GLTTestResult.skip(
            f"Cannot read exact-release config {config_path}: {error}"
        )

    if not late_sync_required(kconfig):
        GLTCore.GLTTestResult.skip(
            "IMA_INIT_LATE_SYNC is unavailable or disabled; "
            "late-sync validation is not applicable."
        )

    expected = expected_aggregate_name(kconfig)
    try:
        with open(MEASUREMENTS, encoding="utf-8") as measurements:
            observed = aggregate_from_measurements(measurements.read())
    except OSError as error:
        GLTCore.GLTTestResult.skip(
            f"Cannot observe IMA measurements at {MEASUREMENTS}: {error}"
        )

    if observed is None:
        GLTCore.GLTTestResult.fail(
            f"No boot aggregate entry was found; expected {expected}."
        )
    if observed != expected:
        GLTCore.GLTTestResult.fail(
            f"IMA aggregate mismatch: expected {expected}, observed {observed}. "
            "Check the running kernel and IMA_INIT_LATE_SYNC configuration."
        )

    logger.info("Observed expected IMA aggregate name: %s", observed)
