"""Tests for effective Vera DUT identity resolution."""

import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.common import vera_dut_identity


class VeraDutIdentityTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.dmi = self.root / "product_serial"
        self.operator = self.root / "operator-id"

    def resolve(self, enforce=False):
        return vera_dut_identity.resolve_dut_identity(
            self.dmi, self.operator, enforce
        )

    def test_dmi_serial_has_priority(self):
        self.dmi.write_text("board-1\n", encoding="utf-8")
        self.operator.write_text("operator-1\n", encoding="utf-8")
        self.assertEqual(self.resolve(), ("board-1", "dmi_product_serial", "board-1"))

    def test_missing_dmi_does_not_fall_back(self):
        self.operator.write_text("operator-1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "DMI product_serial is absent"):
            self.resolve()

    def test_operator_identity_and_strict_line_endings(self):
        self.dmi.write_text("", encoding="utf-8")
        for content, expected in (
            ("operator-1", "operator-1"),
            ("operator-1\n", "operator-1"),
            ("operator-1\r\n", "operator-1"),
            ("a" * 128, "a" * 128),
        ):
            with self.subTest(content=content):
                self.operator.write_text(content, encoding="utf-8")
                self.assertEqual(
                    self.resolve(),
                    (expected, "operator_file", ""),
                )

    def test_operator_identity_rejects_invalid_values(self):
        self.dmi.write_text("", encoding="utf-8")
        for content in ("", " operator-1", "-operator", "operator 1", "a/b", "a" * 129):
            with self.subTest(content=content):
                self.operator.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Operator DUT ID"):
                    self.resolve()

    def test_missing_operator_identity_is_reported(self):
        self.dmi.write_text("", encoding="utf-8")
        self.assertEqual(self.resolve(), ("", "missing", ""))

    def test_symlink_and_non_regular_identity_are_rejected_before_read(self):
        self.dmi.write_text("", encoding="utf-8")
        target = self.root / "target"
        target.write_text("operator-1\n", encoding="utf-8")
        self.operator.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            self.resolve()
        self.operator.unlink()
        self.operator.mkdir()
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            self.resolve()

    def test_root_ownership_and_permissions_are_enforced(self):
        self.dmi.write_text("", encoding="utf-8")
        self.operator.write_text("operator-1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not root-owned"):
            self.resolve(enforce=True)

    def test_permission_and_symlink_metadata_branches(self):
        for mode, message in (
            (stat.S_IFREG | 0o666, "group/world-writable"),
            (stat.S_IFLNK | 0o777, "symlink"),
        ):
            with self.subTest(mode=mode):
                metadata = mock.Mock(st_uid=0, st_mode=mode)
                with mock.patch.object(Path, "lstat", return_value=metadata):
                    with self.assertRaisesRegex(ValueError, message):
                        vera_dut_identity.validate_operator_identity_path(self.operator)


if __name__ == "__main__":
    unittest.main()
