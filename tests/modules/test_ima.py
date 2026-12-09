"""Offline tests for IMA boot-aggregate selection and parsing."""

import unittest

from src.modules.system import glt_test_ima as ima


class IMAAggregateTest(unittest.TestCase):
    """Validate aggregate-name selection and measurement parsing."""

    def test_default_config(self):
        """Verify default and explicitly disabled late-sync use the default name."""
        self.assertEqual(ima.expected_aggregate_name({}), "boot_aggregate")
        self.assertEqual(ima.expected_aggregate_name({"CONFIG_IMA_INIT_LATE_SYNC": "n"}),
                         "boot_aggregate")

    def test_late_sync_config(self):
        """Verify late-sync selects the late aggregate name."""
        self.assertEqual(ima.expected_aggregate_name({"CONFIG_IMA_INIT_LATE_SYNC": "y"}),
                         "boot_aggregate_late")

    def test_late_sync_required(self):
        """Verify old or disabled configs cannot pass the late-sync gate."""
        self.assertFalse(ima.late_sync_required({}))
        self.assertFalse(ima.late_sync_required({"CONFIG_IMA_INIT_LATE_SYNC": "n"}))
        self.assertTrue(ima.late_sync_required({"CONFIG_IMA_INIT_LATE_SYNC": "y"}))

    def test_measurement_parsing(self):
        """Verify both supported aggregate names are parsed."""
        self.assertEqual(ima.aggregate_from_measurements(
            "0 abc ima-sig sha256:0000 boot_aggregate\n"), "boot_aggregate")
        self.assertEqual(ima.aggregate_from_measurements(
            "0 abc ima-sig sha256:0000 boot_aggregate_late\n"),
            "boot_aggregate_late")

    def test_missing_aggregate(self):
        """Verify missing measurements do not produce a false aggregate name."""
        self.assertIsNone(ima.aggregate_from_measurements("0 abc file\n"))
        self.assertIsNone(ima.aggregate_from_measurements(""))

    def test_trailing_space_is_accepted(self):
        """Verify the template's empty-signature trailing space is accepted."""
        self.assertEqual(ima.aggregate_from_measurements(
            "0 abc ima-sig sha256:0000 boot_aggregate \n"), "boot_aggregate")
        self.assertEqual(ima.aggregate_from_measurements(
            "0 abc ima-sig sha256:0000 boot_aggregate_late \n"),
            "boot_aggregate_late")


if __name__ == "__main__":
    unittest.main()
