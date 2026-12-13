"""Offline tests for the external TPM script's PCR and safety gates."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "external_tests/tpm/test_config_tcg_tis_spi.sh"
)

FAKE_GETCAP = r'''#!/bin/bash
if [[ "$1" != "pcrs" ]]; then
    exit 2
fi
case "${FAKE_PCRS:-sha384-empty}" in
    sha384-active)
        printf 'selected-pcrs:\n  - sha256: [ 0, 1 ]\n  - sha384: [ 0, 1 ]\n'
        ;;
    sha384-empty)
        printf 'selected-pcrs:\n  - sha256: [ 0, 1, 2 ]\n  - sha384: [ ]\n'
        ;;
    none)
        printf 'selected-pcrs:\n  - sha256: [ ]\n  - sha384: [ ]\n'
        ;;
esac
'''


class TcgTisSpiShellTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        fake_bin = Path(self.temp_dir.name) / "bin"
        fake_bin.mkdir()
        getcap = fake_bin / "tpm2_getcap"
        getcap.write_text(FAKE_GETCAP, encoding="utf-8")
        getcap.chmod(0o755)
        self.fake_bin = fake_bin

    def run_script(self, body, extra_env=None):
        env = os.environ.copy()
        env["PATH"] = f"{self.fake_bin}:/usr/bin:/bin"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["/bin/bash", "-c", body, "test-harness", str(SCRIPT)],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )

    def test_allocated_sha384_bank_is_selected(self):
        result = self.run_script(
            'source "$1"; detect_hash_algorithm; echo "HASH_ALG=$HASH_ALG"',
            {"FAKE_PCRS": "sha384-active"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("HASH_ALG=sha384", result.stdout)

    def test_empty_sha384_bank_falls_back_to_allocated_sha256(self):
        result = self.run_script(
            'source "$1"; detect_hash_algorithm; echo "HASH_ALG=$HASH_ALG"',
            {"FAKE_PCRS": "sha384-empty"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("HASH_ALG=sha256", result.stdout)

    def test_no_allocated_bank_fails(self):
        result = self.run_script(
            'source "$1"; detect_hash_algorithm', {"FAKE_PCRS": "none"}
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("no allocated SHA256 or SHA384 PCR bank", result.stdout)

    def test_destructive_body_is_skipped_by_default(self):
        result = self.run_script('''
source "$1"
check_nvidia_platform() { :; }
check_tpm_config() { :; }
check_tpm_devices() { :; }
check_tpm_tools() { :; }
detect_hash_algorithm() { HASH_ALG=sha256; }
test_tpm_access() { :; }
run_qspi_tpm_tests() { echo DESTRUCTIVE_CALLED; }
cleanup_on_exit() { :; }
main
''')
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("require TEGRA410_TPM_ALLOW_DESTRUCTIVE=1", result.stdout)
        self.assertNotIn("DESTRUCTIVE_CALLED", result.stdout)

    def test_destructive_body_requires_explicit_opt_in(self):
        result = self.run_script('''
source "$1"
check_nvidia_platform() { :; }
check_tpm_config() { :; }
check_tpm_devices() { :; }
check_tpm_tools() { :; }
detect_hash_algorithm() { HASH_ALG=sha256; }
test_tpm_access() { :; }
run_qspi_tpm_tests() { echo DESTRUCTIVE_CALLED; }
cleanup_on_exit() { :; }
main
''', {"TEGRA410_TPM_ALLOW_DESTRUCTIVE": "1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DESTRUCTIVE_CALLED", result.stdout)


if __name__ == "__main__":
    unittest.main()
