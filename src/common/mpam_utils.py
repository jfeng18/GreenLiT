# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Small MPAM ACPI-table and platform-ID helpers."""

import struct
from collections import Counter

ACPI_HEADER = struct.Struct("<4sIBB6s8sI4sI")
MSC_NODE = struct.Struct("<HBBIQ" + "I" * 10 + "QII")


def parse_mpam_table(data):
    """Return valid MSC nodes using the kernel's reserved/disabled rules."""
    if len(data) < ACPI_HEADER.size:
        raise ValueError("MPAM table is shorter than the ACPI header")

    signature, length, _, _, _, _, _, _, _ = ACPI_HEADER.unpack_from(data)
    if signature != b"MPAM":
        raise ValueError("invalid MPAM signature")
    if length != len(data):
        raise ValueError("MPAM table length does not match its header")
    if sum(data) & 0xFF:
        raise ValueError("MPAM table checksum is not zero")

    nodes = []
    offset = ACPI_HEADER.size
    while offset < len(data):
        if offset + MSC_NODE.size > len(data):
            raise ValueError("MSC entry overlaps the end of the MPAM table")
        values = MSC_NODE.unpack_from(data, offset)
        node_length = values[0]
        if node_length < MSC_NODE.size:
            raise ValueError(f"unsupported MSC node length {node_length}")
        if offset + node_length > len(data):
            raise ValueError("MSC entry overlaps the end of the MPAM table")
        offset += node_length
        if values[2] or values[8] or values[12]:
            continue
        if not values[5]:
            continue
        nodes.append({
            "identifier": values[3],
            "interface_type": values[1],
            "base_address": values[4],
            "mmio_size": values[5],
        })
    return nodes


def duplicate_identifiers(nodes):
    """Return sorted firmware identifiers that occur more than once."""
    counts = Counter(node["identifier"] for node in nodes)
    return sorted(identifier for identifier, count in counts.items() if count > 1)


def expected_platform_names(nodes):
    """Return platform names assigned by the monotonically increasing ID repair."""
    return [f"mpam_msc.{index}" for index in range(len(nodes))]


def duplicate_fix_mismatch(nodes, actual_names):
    """Return a mismatch description, or an empty string when IDs are complete."""
    expected = set(expected_platform_names(nodes))
    actual = set(actual_names)
    if actual == expected:
        return ""
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    details = []
    if missing:
        details.append(f"missing={missing}")
    if unexpected:
        details.append(f"unexpected={unexpected}")
    return "; ".join(details)
