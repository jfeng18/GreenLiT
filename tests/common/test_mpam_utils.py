"""Offline tests for MPAM ACPI parsing and duplicate-ID checks."""

import struct
import unittest

from src.common import mpam_utils
from src.common.mpam_utils import ACPI_HEADER, MSC_NODE


def make_node(identifier, base, size=0x1000, reserved=0, **options):
    """Build one MSC node, optionally followed by resource-node bytes."""
    extra = options.get("extra", b"")
    values = [MSC_NODE.size + len(extra), 0, reserved, identifier, base, size]
    values += [0] * 9 + [0, 0, 0]
    values[-1] = options.get("num_resource_nodes", 0)
    return MSC_NODE.pack(*values) + extra


def make_memory_resource_node():
    """Build a valid memory locator resource node."""
    return struct.pack("<IBHBQII", 0, 0, 0, 1, 0, 0, 0)


def make_table(identifiers, checksum_fix=True):
    """Build a synthetic MPAM table with a valid optional checksum."""
    body = b"".join(
        make_node(identifier, 0x10000000000 + index * 0x1000)
        for index, identifier in enumerate(identifiers)
    )
    table = bytearray(ACPI_HEADER.pack(
        b"MPAM", ACPI_HEADER.size + len(body), 1, 0,
        b"TEST  ", b"MPAMTEST", 1, b"PYTH", 1,
    ) + body)
    if checksum_fix:
        table[9] = (-sum(table)) & 0xFF
    return bytes(table)


class MPAMUtilsTest(unittest.TestCase):
    """Validate table parsing and duplicate-ID behavior."""

    def test_normal_table(self):
        """Verify unique identifiers produce sequential platform IDs."""
        nodes = mpam_utils.parse_mpam_table(make_table([7, 8, 9]))
        self.assertEqual([node["identifier"] for node in nodes], [7, 8, 9])
        self.assertEqual(mpam_utils.duplicate_identifiers(nodes), [])
        self.assertEqual(mpam_utils.expected_platform_names(nodes),
                         ["mpam_msc.0", "mpam_msc.1", "mpam_msc.2"])
        self.assertEqual(mpam_utils.duplicate_fix_mismatch(
            nodes, ["mpam_msc.0", "mpam_msc.1", "mpam_msc.2"]), "")

    def test_duplicate_table(self):
        """Verify duplicates are detected and missing IDs are reported."""
        nodes = mpam_utils.parse_mpam_table(make_table([7, 7, 9]))
        self.assertEqual(mpam_utils.duplicate_identifiers(nodes), [7])
        self.assertEqual(mpam_utils.duplicate_fix_mismatch(
            nodes, ["mpam_msc.7", "mpam_msc.9"]),
            "missing=['mpam_msc.0', 'mpam_msc.1', 'mpam_msc.2']; "
            "unexpected=['mpam_msc.7', 'mpam_msc.9']")

    def test_reserved_and_disabled_nodes_are_ignored(self):
        """Verify reserved and zero-size nodes do not consume IDs."""
        reserved = make_node(5, 0x10000000000, reserved=1)
        disabled = make_node(6, 0x10000001000, size=0)
        body = reserved + disabled + make_node(7, 0x10000002000)
        table = bytearray(ACPI_HEADER.pack(
            b"MPAM", ACPI_HEADER.size + len(body), 1, 0,
            b"TEST  ", b"MPAMTEST", 1, b"PYTH", 1,
        ) + body)
        table[9] = (-sum(table)) & 0xFF
        nodes = mpam_utils.parse_mpam_table(bytes(table))
        self.assertEqual([node["identifier"] for node in nodes], [7])
        self.assertEqual(mpam_utils.expected_platform_names(nodes), ["mpam_msc.0"])

    def test_variable_length_node_with_resource_data(self):
        """Verify resource bytes after a valid MSC do not break parsing."""
        first = make_node(7, 0x10000000000,
                          extra=make_memory_resource_node(), num_resource_nodes=1)
        body = first + make_node(9, 0x10000002000)
        table = bytearray(ACPI_HEADER.pack(
            b"MPAM", ACPI_HEADER.size + len(body), 1, 0,
            b"TEST  ", b"MPAMTEST", 1, b"PYTH", 1,
        ) + body)
        table[9] = (-sum(table)) & 0xFF
        nodes = mpam_utils.parse_mpam_table(bytes(table))
        self.assertEqual([node["identifier"] for node in nodes], [7, 9])
        self.assertEqual(mpam_utils.expected_platform_names(nodes),
                         ["mpam_msc.0", "mpam_msc.1"])

    def test_invalid_signature(self):
        """Verify a bad ACPI signature is rejected."""
        table = bytearray(make_table([7]))
        table[0] = ord("X")
        with self.assertRaisesRegex(ValueError, "signature"):
            mpam_utils.parse_mpam_table(bytes(table))

    def test_invalid_checksum(self):
        """Verify a bad table checksum is rejected."""
        table = bytearray(make_table([7], checksum_fix=False))
        with self.assertRaisesRegex(ValueError, "checksum"):
            mpam_utils.parse_mpam_table(bytes(table))

    def test_truncated_node(self):
        """Verify a truncated MSC node is rejected."""
        table = make_table([7])[:-1]
        with self.assertRaisesRegex(ValueError, "length|overlaps"):
            mpam_utils.parse_mpam_table(table)

    def test_unexpected_and_missing_ids(self):
        """Verify both unexpected and missing platform IDs are reported."""
        nodes = mpam_utils.parse_mpam_table(make_table([7, 7, 9]))
        mismatch = mpam_utils.duplicate_fix_mismatch(nodes, ["mpam_msc.0", "mpam_msc.9"])
        self.assertIn("missing=['mpam_msc.1', 'mpam_msc.2']", mismatch)
        self.assertIn("unexpected=['mpam_msc.9']", mismatch)


if __name__ == "__main__":
    unittest.main()
