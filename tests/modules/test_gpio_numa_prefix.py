"""Tests for Tegra410 GPIO NUMA-prefix validation across gpiod CLI versions."""

import subprocess
from unittest import mock

from common import glt_core as GLTCore
from src.modules.gpio import glt_test_gpio
from tests.test_base import GLTTestBase


class TestGpioNumaPrefix(GLTTestBase):
    def setUp(self):
        super().setUp()
        nvdev = mock.patch.object(glt_test_gpio, "NvDev").start()
        self.addCleanup(mock.patch.stopall)
        nvdev.return_value.is_cpu_type.return_value = True
        nvdev.get_cpu_socket_count.return_value = 2
        mock.patch.object(glt_test_gpio.glt_utils, "is_cli_available", return_value=True).start()
        self.logger = mock.Mock()

    def run_test(self, help_text, line_name="0-COMPUTE-PA.00"):
        calls = []

        def run_command(command, _message):
            calls.append(command)
            if command == ["gpiodetect"]:
                stdout = "gpiochip0 [tegra410-gpio-compute] (30 lines)\n"
            elif command == ["gpioinfo", "--help"]:
                stdout = help_text
            else:
                stdout = f'        line   0:       "{line_name}"       input\n'
            return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

        with mock.patch.object(
                glt_test_gpio.glt_utils, "run_command", side_effect=run_command
        ):
            glt_test_gpio.test_tegra410_gpio_numa_prefix(None, self.logger)
        return calls

    def test_libgpiod_v2_uses_explicit_chip_option(self):
        calls = self.run_test(
            "Usage: gpioinfo [OPTIONS] [line]...\n"
            "  -c, --chip <chip> restrict scope to a particular chip\n"
        )
        self.assertIn(["gpioinfo", "--chip", "gpiochip0"], calls)
        self.assertNotIn(["gpioinfo", "gpiochip0"], calls)

    def test_legacy_cli_keeps_positional_chip(self):
        calls = self.run_test("Usage: gpioinfo [OPTIONS] <chip>...\n")
        self.assertIn(["gpioinfo", "gpiochip0"], calls)
        self.assertNotIn(["gpioinfo", "--chip", "gpiochip0"], calls)

    def test_invalid_line_names_still_fail(self):
        with self.assertRaisesRegex(GLTCore.GLTTestFail, "don't follow"):
            self.run_test(
                "  -c, --chip <chip> restrict scope to a particular chip\n",
                line_name="unnamed-gpio",
            )


if __name__ == "__main__":
    import unittest
    unittest.main()
