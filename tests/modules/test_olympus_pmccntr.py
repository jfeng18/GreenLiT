"""Unit tests for NVIDIA Olympus PMCCNTR_EL0 coverage."""
# pylint: disable=duplicate-code,protected-access,too-many-public-methods

import errno
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.test_base import GLTTestBase

from common import glt_core as GLTCore
from src.modules.arm64 import glt_test_olympus_pmccntr as olympus_pmccntr


MODULE_PATH = "src.modules.arm64.glt_test_olympus_pmccntr"


class TestOlympusPmccntrHelpers(GLTTestBase):
    """Test Olympus PMCCNTR parsing, execution, and precondition helpers."""

    def _start_patch(self, target, **kwargs):
        """Start a patch that is automatically stopped after each test."""
        patcher = self.mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @staticmethod
    def _write_topology(root, control="notsupported", online="0-1", siblings=None):
        """Create a minimal CPU topology sysfs fixture."""
        sibling_values = siblings or {0: "0", 1: "1"}
        smt_dir = root / "smt"
        smt_dir.mkdir(parents=True)
        (smt_dir / "control").write_text(control, encoding="utf-8")
        (root / "online").write_text(online, encoding="utf-8")
        for cpu_id, value in sibling_values.items():
            topology_dir = root / f"cpu{cpu_id}" / "topology"
            topology_dir.mkdir(parents=True)
            (topology_dir / "thread_siblings_list").write_text(
                value, encoding="utf-8"
            )

    # --- Firmware and watchdog preconditions ---

    def test_firmware_single_thread_accepts_notsupported_singletons(self):
        """UEFI-disabled SMT with singleton sibling masks is eligible."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._write_topology(root)

            self.assertEqual(
                olympus_pmccntr._firmware_single_thread_reason(root), ""
            )

    def test_firmware_single_thread_rejects_empty_online_mask(self):
        """An empty online mask cannot establish singleton topology."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._write_topology(root, online="")

            with self.assertRaisesRegex(ValueError, "is empty"):
                olympus_pmccntr._firmware_single_thread_reason(root)

    def test_firmware_single_thread_skips_known_unsupported_states(self):
        """Known non-UEFI-disabled SMT states are unsupported, not failures."""
        expected_controls = {"forceoff", "notimplemented", "off", "on"}
        for control in sorted(expected_controls):
            with self.subTest(control=control), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                self._write_topology(root, control=control)

                reason = olympus_pmccntr._firmware_single_thread_reason(root)

            self.assertIn("SMT disabled in UEFI", reason)
            self.assertIn("nosmt", reason)

    def test_firmware_single_thread_rejects_exposed_siblings(self):
        """Non-singleton sibling topology makes the patch indistinguishable."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._write_topology(
                root,
                siblings={0: "0-1", 1: "0-1"},
            )

            reason = olympus_pmccntr._firmware_single_thread_reason(root)

        self.assertIn("exposes SMT siblings", reason)

    def test_firmware_single_thread_rejects_inconsistent_sibling_mask(self):
        """A sibling mask that omits its CPU is malformed topology."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._write_topology(
                root,
                siblings={0: "1", 1: "1"},
            )

            with self.assertRaisesRegex(ValueError, "does not include CPU 0"):
                olympus_pmccntr._firmware_single_thread_reason(root)

    def test_firmware_single_thread_rejects_invalid_online_data(self):
        """Missing or malformed online CPU data is an inspection failure."""
        for value in (None, "invalid"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                self._write_topology(root)
                online_path = root / "online"
                if value is None:
                    online_path.unlink()
                else:
                    online_path.write_text(value, encoding="utf-8")

                with self.assertRaisesRegex(ValueError, "Cannot validate online CPU"):
                    olympus_pmccntr._firmware_single_thread_reason(root)

    def test_firmware_single_thread_rejects_invalid_sibling_data(self):
        """Missing or malformed sibling data is an inspection failure."""
        for value in (None, "invalid"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                self._write_topology(root)
                siblings_path = root / "cpu0" / "topology" / "thread_siblings_list"
                if value is None:
                    siblings_path.unlink()
                else:
                    siblings_path.write_text(value, encoding="utf-8")

                with self.assertRaisesRegex(ValueError, "Cannot validate SMT topology"):
                    olympus_pmccntr._firmware_single_thread_reason(root)

    def test_firmware_single_thread_rejects_unknown_control_value(self):
        """An unknown SMT control value is an inspection failure."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._write_topology(root, control="unexpected")

            with self.assertRaisesRegex(ValueError, "Cannot interpret SMT control"):
                olympus_pmccntr._firmware_single_thread_reason(root)

    def test_firmware_single_thread_rejects_unreadable_control(self):
        """Missing SMT control data cannot produce a patch-presence result."""
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaisesRegex(ValueError, "unreadable"):
                olympus_pmccntr._firmware_single_thread_reason(temp_dir)

    # --- perf stat parsing and execution ---

    def test_parse_cycle_rows_preserves_repeated_counts(self):
        """Repeated cycle events remain ordered for every CPU."""
        stderr = (
            "CPU2,88974508,,cycles,1000419768,100.00,,\n"
            "CPU2,446913,,cpu_cycles:u,1000419768,100.00,,\n"
            "3,125901,,cycles,1000419768,100.00,,\n"
            "CPU3,125901,,cycles:k,1000419768,100.00,,\n"
            "CPU4,999,,cpu-cycles,1000419768,100.00,,\n"
            "CPU3,42,,instructions,1000419768,100.00,,\n"
        )

        self.assertEqual(
            olympus_pmccntr._parse_perf_stat_cycle_rows(stderr),
            {
                2: [88_974_508, 446_913],
                3: [125_901, 125_901],
                4: [999],
            },
        )

    def test_parse_cycle_rows_rejects_unavailable_count(self):
        """Unavailable grouped counters cannot be mistaken for zero."""
        stderr = "CPU0,<not counted>,,cycles,0,0.00,,\n"

        with self.assertRaisesRegex(ValueError, "unavailable"):
            olympus_pmccntr._parse_perf_stat_cycle_rows(stderr)

    def test_parse_cycle_rows_rejects_invalid_counts(self):
        """Malformed and negative cycle values fail closed."""
        cases = (
            ("CPU0,invalid,,cycles,0,0.00,,\n", "invalid cycle count"),
            ("CPU0,-1,,cycles,0,0.00,,\n", "negative cycle count"),
        )
        for stderr, message in cases:
            with self.subTest(stderr=stderr):
                with self.assertRaisesRegex(ValueError, message):
                    olympus_pmccntr._parse_perf_stat_cycle_rows(stderr)

    def test_parse_repeated_cycles_requires_rows(self):
        """Diagnostics without cycle rows make the probe invalid."""
        with self.assertRaisesRegex(ValueError, "No per-CPU cycle counts"):
            olympus_pmccntr._parse_perf_stat_repeated_cycles(
                "WARNING: no events\n"
            )

    def test_parse_repeated_cycles_requires_complete_pairs(self):
        """Every reported CPU must have two grouped cycle counts."""
        stderr = (
            "CPU0,125901,,cycles,1000419768,100.00,,\n"
            "CPU0,125901,,cycles,1000419768,100.00,,\n"
            "CPU1,125901,,cycles,1000419768,100.00,,\n"
        )

        with self.assertRaisesRegex(ValueError, "CPU 1 reported 1 cycle counts"):
            olympus_pmccntr._parse_perf_stat_repeated_cycles(stderr)

    def test_probe_uses_grouped_system_wide_cycle_events(self):
        """The probe compares simultaneous per-CPU cycle events."""
        stderr = (
            "CPU0,125901,,cycles,1000419768,100.00,,\n"
            "CPU0,125901,,cycles,1000419768,100.00,,\n"
        )
        mock_run = self._start_patch(f"{MODULE_PATH}.subprocess.run")
        mock_run.return_value = subprocess.CompletedProcess(
            args=["/perf"], returncode=0, stdout="", stderr=stderr
        )

        self.assertEqual(
            olympus_pmccntr._probe_olympus_pmccntr(
                self.mock_logger, "/perf"
            ),
            {0: [125_901, 125_901]},
        )
        mock_run.assert_called_once_with(
            [
                "/perf",
                "stat",
                "-x,",
                "-a",
                "-A",
                "-e",
                "{cycles,cycles}:e",
                "--",
                sys.executable,
                "-c",
                "import time; time.sleep(1)",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
            timeout=olympus_pmccntr.PROBE_TIMEOUT_SECONDS,
        )

    def test_probe_rejects_nonzero_status(self):
        """A failed perf command cannot be mistaken for counter results."""
        mock_run = self._start_patch(f"{MODULE_PATH}.subprocess.run")
        mock_run.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=["/perf"],
            stderr="permission denied",
        )

        with self.assertRaisesRegex(ValueError, "status 1"):
            olympus_pmccntr._probe_olympus_pmccntr(
                self.mock_logger, "/perf"
            )

    def test_probe_reports_timeout_and_execution_errors(self):
        """A hung or unexecutable perf command produces a bounded error."""
        mock_run = self._start_patch(f"{MODULE_PATH}.subprocess.run")
        errors = (
            (subprocess.TimeoutExpired(["/perf"], 10), "timed out"),
            (OSError("exec failed"), "Unable to execute"),
        )
        for error, message in errors:
            with self.subTest(error=error):
                mock_run.side_effect = error
                with self.assertRaisesRegex(ValueError, message):
                    olympus_pmccntr._probe_olympus_pmccntr(
                        self.mock_logger, "/perf"
                    )


class TestOlympusPmccntrRuntime(GLTTestBase):
    """Test the decorated Olympus PMCCNTR runtime result."""

    def setUp(self):
        """Set up a probe-eligible patched Vera system by default."""
        super().setUp()
        self.mock_nvdev = self._start_patch(f"{MODULE_PATH}.NvDev")
        self.mock_nvdev.return_value.is_cpu_type.return_value = True
        self.mock_topology_reason = self._start_patch(
            f"{MODULE_PATH}._firmware_single_thread_reason",
            return_value="",
        )
        self.mock_watchdog_reason = self._start_patch(
            f"{MODULE_PATH}.perf_utils.pmu_hardlockup_watchdog_reason",
            return_value="",
        )
        self.mock_resolve_perf = self._start_patch(
            f"{MODULE_PATH}.perf_utils.resolve_perf_command",
            return_value=("/perf", ""),
        )
        self.mock_probe = self._start_patch(
            f"{MODULE_PATH}._probe_olympus_pmccntr",
            return_value={0: [125_901, 125_901]},
        )

    def _start_patch(self, target, **kwargs):
        """Start a patch that is automatically stopped after each test."""
        patcher = self.mock.patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    # --- Decorated runtime test ---

    def test_runtime_skips_non_vera(self):
        """Non-Vera systems skip before checking runtime preconditions."""
        self.mock_nvdev.return_value.is_cpu_type.return_value = False

        with self.assertRaises(GLTCore.GLTTestSkip):
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        self.mock_topology_reason.assert_not_called()
        self.mock_probe.assert_not_called()

    def test_runtime_fails_when_firmware_topology_inspection_fails(self):
        """Unreadable topology is a test failure, not an unsupported skip."""
        self.mock_topology_reason.side_effect = ValueError(
            "Cannot inspect topology"
        )

        with self.assertRaisesRegex(GLTCore.GLTTestFail, "Cannot inspect"):
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        self.mock_watchdog_reason.assert_not_called()
        self.mock_probe.assert_not_called()

    def test_runtime_skips_without_firmware_single_thread_topology(self):
        """Exposed SMT skips before checking perf or counters."""
        self.mock_topology_reason.return_value = "SMT is exposed"

        with self.assertRaisesRegex(GLTCore.GLTTestSkip, "SMT is exposed"):
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        self.mock_watchdog_reason.assert_not_called()
        self.mock_probe.assert_not_called()

    def test_runtime_fails_when_watchdog_inspection_fails(self):
        """Unreadable watchdog state is a failure, not an unsupported skip."""
        self.mock_watchdog_reason.side_effect = ValueError(
            "Cannot inspect watchdog"
        )

        with self.assertRaisesRegex(GLTCore.GLTTestFail, "Cannot inspect"):
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        self.mock_resolve_perf.assert_not_called()
        self.mock_probe.assert_not_called()

    def test_runtime_skips_with_pmu_watchdog(self):
        """An active PMU watchdog skips before resolving perf."""
        self.mock_watchdog_reason.return_value = "watchdog occupies PMCCNTR"

        with self.assertRaisesRegex(GLTCore.GLTTestSkip, "occupies PMCCNTR"):
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        self.mock_resolve_perf.assert_not_called()
        self.mock_probe.assert_not_called()

    def test_runtime_fails_without_perf(self):
        """A probe-eligible Vera system still requires a usable perf."""
        self.mock_resolve_perf.return_value = (None, "no usable perf")

        with self.assertRaisesRegex(GLTCore.GLTTestFail, "no usable perf"):
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        self.mock_probe.assert_not_called()

    def test_runtime_fails_on_probe_error(self):
        """Probe and parser errors become framework failures."""
        self.mock_probe.side_effect = ValueError("missing grouped counters")

        with self.assertRaisesRegex(GLTCore.GLTTestFail, "missing grouped counters"):
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

    def test_runtime_skips_without_positive_idle_reference(self):
        """Busy and fully stopped CPUs cannot prove patch presence."""
        self.mock_probe.return_value = {
            0: [500_000_000, 490_000_000],
            1: [0, 0],
        }

        with self.assertRaisesRegex(GLTCore.GLTTestSkip, "No CPU"):
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

    def test_runtime_passes_matching_idle_counts(self):
        """Matching programmable cycle events pass on idle CPUs."""
        self.mock_probe.return_value = {
            0: [500_000_000, 490_000_000],
            1: [0, 0],
            2: [125_901, 125_901],
            3: [50_000_000, 49_000_000],
        }

        olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
            None, self.mock_logger
        )

        self.mock_logger.info.assert_called_once_with(
            "Olympus CPU_CYCLES counters matched on %d sufficiently idle CPUs",
            2,
        )

    def test_runtime_fails_divergent_idle_counts(self):
        """The known PMCCNTR-versus-CPU_CYCLES signature fails actionably."""
        self.mock_probe.return_value = {2: [88_974_508, 446_913]}

        with self.assertRaises(GLTCore.GLTTestFail) as context:
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        self.assertIn("first=88974508", str(context.exception))
        self.assertIn("second=446913", str(context.exception))
        self.assertIn(olympus_pmccntr.FIX_COMMIT, str(context.exception))

    def test_runtime_fails_pmccntr_signature_above_idle_limit(self):
        """A busy reference cannot hide a directional PMCCNTR signature."""
        self.mock_probe.return_value = {
            0: [2_000_000_000, 150_000_000],
            1: [125_901, 125_901],
        }

        with self.assertRaises(GLTCore.GLTTestFail) as context:
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        reason = str(context.exception)
        self.assertIn("CPU 0", reason)
        self.assertIn("first=2000000000", reason)
        self.assertIn("second=150000000", reason)
        self.assertIn(olympus_pmccntr.FIX_COMMIT, reason)

    def test_runtime_fails_positive_pmccntr_with_zero_reference(self):
        """A stopped programmable counter remains an actionable divergence."""
        self.mock_probe.return_value = {2: [88_974_508, 0]}

        with self.assertRaises(GLTCore.GLTTestFail) as context:
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        self.assertIn("first=88974508", str(context.exception))
        self.assertIn("second=0", str(context.exception))

    def test_runtime_prefers_pmccntr_signature_over_reverse_divergence(self):
        """An Olympus signature remains actionable alongside reverse noise."""
        self.mock_probe.return_value = {
            2: [88_974_508, 446_913],
            3: [0, 125_901],
        }

        with self.assertRaises(GLTCore.GLTTestFail) as context:
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        reason = str(context.exception)
        self.assertIn("CPU 2", reason)
        self.assertIn(olympus_pmccntr.FIX_COMMIT, reason)

    def test_runtime_warns_reverse_divergence_as_inconclusive(self):
        """Reverse divergence warns without blaming the Olympus regression."""
        self.mock_probe.return_value = {2: [0, 125_901]}

        with self.assertRaises(GLTCore.GLTTestWarn) as context:
            olympus_pmccntr.test_olympus_pmccntr_wfi_handling(
                None, self.mock_logger
            )

        reason = str(context.exception)
        self.assertIn("unexpected direction", reason)
        self.assertIn("inconclusive", reason)
        self.assertNotIn(olympus_pmccntr.FIX_COMMIT, reason)


class TestOlympusUserReadValidation(GLTTestBase):
    """Verify native observation parsing and patch-specific result decisions."""

    @staticmethod
    def _counter(prefix="", open_errno=0, index=1, width=32, delta=100):
        result = {f"{prefix}open_errno": open_errno}
        if not open_errno:
            result.update(
                {
                    f"{prefix}before_index": index,
                    f"{prefix}index": index,
                    f"{prefix}before_width": width,
                    f"{prefix}width": width,
                    f"{prefix}before_offset": 0,
                    f"{prefix}offset": 0,
                    f"{prefix}before_enabled": 100,
                    f"{prefix}enabled": 100,
                    f"{prefix}before_running": 100,
                    f"{prefix}running": 100,
                    f"{prefix}delta": delta,
                }
            )
        return result

    @staticmethod
    def _long_observation(probe_errno=0, target_errno=0):
        result = {"mode": "long64"}
        result.update(
            TestOlympusUserReadValidation._counter(
                "probe_", probe_errno, width=64, delta=200
            )
        )
        result.update(
            TestOlympusUserReadValidation._counter(
                "target_", target_errno, width=64, delta=300
            )
        )
        if not target_errno:
            result["target_pmccntr_sigill"] = True
        return result

    def test_el0_accepts_general_counter_and_pmccntr_sigill(self):
        observation = {"mode": "el0", "pmccntr_sigill": True}
        observation.update(self._counter())

        summary = olympus_pmccntr._validate_el0_direct_read(observation)

        self.assertIn("index=1 width=32 delta=100", summary)
        self.assertIn("SIGILL", summary)

    def test_el0_rejects_missing_patch_and_invalid_reads(self):
        cases = (
            ({"index": olympus_pmccntr.USER_READ_PMCCNTR_INDEX}, "PMCCNTR"),
            ({"width": 64}, "expected 32"),
            ({"delta": 0}, "did not advance"),
            ({"open_errno": errno.EACCES}, "EACCES"),
        )
        for changes, message in cases:
            with self.subTest(changes=changes):
                observation = {"pmccntr_sigill": True}
                observation.update(self._counter(**changes))
                with self.assertRaisesRegex(ValueError, message):
                    olympus_pmccntr._validate_el0_direct_read(observation)

        observation = self._counter()
        observation["pmccntr_sigill"] = False
        with self.assertRaisesRegex(ValueError, "remained readable"):
            olympus_pmccntr._validate_el0_direct_read(observation)

    def test_64bit_accepts_both_native_long_branches(self):
        native_summary = olympus_pmccntr._validate_64bit_user_read(
            self._long_observation()
        )
        self.assertIn("native-long 64-bit user-read passed", native_summary)

        no_native = self._long_observation(
            probe_errno=errno.EOPNOTSUPP,
            target_errno=errno.EOPNOTSUPP,
        )
        no_native_summary = olympus_pmccntr._validate_64bit_user_read(no_native)
        self.assertIn("both", no_native_summary)
        self.assertIn("EOPNOTSUPP", no_native_summary)

    def test_64bit_rejects_acceptance_without_native_long(self):
        observation = self._long_observation(
            probe_errno=errno.EOPNOTSUPP,
            target_errno=0,
        )

        with self.assertRaisesRegex(ValueError, olympus_pmccntr.FIX_COMMIT):
            olympus_pmccntr._validate_64bit_user_read(observation)

    def test_64bit_rejects_native_long_with_readable_pmccntr(self):
        observation = self._long_observation()
        observation["target_pmccntr_sigill"] = False

        with self.assertRaisesRegex(ValueError, olympus_pmccntr.FIX_COMMIT):
            olympus_pmccntr._validate_64bit_user_read(observation)

    def test_64bit_resource_contention_is_inconclusive(self):
        for probe_errno, target_errno in (
            (errno.EAGAIN, errno.EOPNOTSUPP),
            (0, errno.EBUSY),
        ):
            with self.subTest(probe=probe_errno, target=target_errno):
                with self.assertRaises(olympus_pmccntr.UserReadInconclusive):
                    olympus_pmccntr._validate_64bit_user_read(
                        self._long_observation(probe_errno, target_errno)
                    )

    def test_64bit_rejects_unexpected_errors(self):
        cases = (
            (errno.EINVAL, errno.EOPNOTSUPP, "native-long instructions probe"),
            (0, errno.EOPNOTSUPP, "target event open failed"),
            (errno.EOPNOTSUPP, errno.EINVAL, "unexpected EINVAL"),
        )
        for probe_errno, target_errno, message in cases:
            with self.subTest(probe=probe_errno, target=target_errno):
                with self.assertRaisesRegex(ValueError, message):
                    olympus_pmccntr._validate_64bit_user_read(
                        self._long_observation(probe_errno, target_errno)
                    )

    def test_64bit_rejects_invalid_probe_or_target_reads(self):
        for prefix in ("probe_", "target_"):
            with self.subTest(prefix=prefix):
                observation = self._long_observation()
                observation[f"{prefix}index"] = olympus_pmccntr.USER_READ_PMCCNTR_INDEX
                with self.assertRaisesRegex(ValueError, "PMCCNTR"):
                    olympus_pmccntr._validate_64bit_user_read(observation)

    def test_counter_rotation_is_inconclusive_but_any_pmccntr_fails(self):
        observation = {"pmccntr_sigill": True}
        observation.update(self._counter())
        observation["index"] = 2
        with self.assertRaises(olympus_pmccntr.UserReadInconclusive):
            olympus_pmccntr._validate_el0_direct_read(observation)

        observation = {"pmccntr_sigill": True}
        observation.update(self._counter(index=1))
        observation["before_index"] = olympus_pmccntr.USER_READ_PMCCNTR_INDEX
        with self.assertRaisesRegex(ValueError, "PMCCNTR"):
            olympus_pmccntr._validate_el0_direct_read(observation)

        observation = {"pmccntr_sigill": True}
        observation.update(self._counter())
        observation["running"] = 0
        with self.assertRaises(olympus_pmccntr.UserReadInconclusive):
            olympus_pmccntr._validate_el0_direct_read(observation)

    def test_observation_fields_reject_missing_boolean_and_negative_values(self):
        for value in (None, True, -1):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "field index is invalid"):
                    olympus_pmccntr._required_nonnegative_int({"index": value}, "index")


class TestOlympusUserReadProbe(GLTTestBase):
    """Verify native probe build, parsing, sysctl restoration, and cleanup."""

    def test_execute_builds_requested_mode_and_removes_binary(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            scheduler = self.mock.Mock(log_dir=temp_dir)
            probe_path = Path(temp_dir) / "olympus-pmccntr-el0.probe"
            observation = {"mode": "el0"}

            def complete_build(command, *_args, **_kwargs):
                probe_path.write_text("binary", encoding="ascii")
                probe_path.chmod(0o755)
                return subprocess.CompletedProcess(command, 0, stdout="built")

            with self.mock.patch.object(
                olympus_pmccntr, "USER_READ_PROBE_REQUIRED_FILES", ()
            ), self.mock.patch.object(
                olympus_pmccntr.glt_utils, "is_cli_available", return_value=True
            ), self.mock.patch.object(
                olympus_pmccntr.glt_utils, "run_command", side_effect=complete_build
            ) as mock_build, self.mock.patch.object(
                olympus_pmccntr.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    ["probe", "el0"],
                    0,
                    stdout=json.dumps(observation),
                    stderr="",
                ),
            ) as mock_run:
                result, reason = olympus_pmccntr._execute_user_read_probe(
                    scheduler, "el0", self.mock_logger
                )

            self.assertEqual(reason, "")
            self.assertEqual(json.loads(result.stdout), observation)
            self.assertFalse(probe_path.exists())
            self.assertEqual(
                mock_build.call_args.args[0],
                [
                    "make",
                    "-C",
                    str(olympus_pmccntr.USER_READ_PROBE_SOURCE_DIR),
                    f"OUTPUT={probe_path}",
                ],
            )
            self.assertEqual(mock_run.call_args.args[0], [str(probe_path), "el0"])
            self.assertEqual(
                mock_run.call_args.kwargs["timeout"],
                olympus_pmccntr.USER_READ_RUN_TIMEOUT_SECONDS,
            )

    def test_execute_reports_build_timeout_and_execution_failures(self):
        scheduler = self.mock.Mock(log_dir="/session")
        with self.mock.patch.object(
            olympus_pmccntr, "USER_READ_PROBE_REQUIRED_FILES", ()
        ), self.mock.patch.object(
            olympus_pmccntr.glt_utils, "is_cli_available", return_value=True
        ), self.mock.patch.object(
            olympus_pmccntr.glt_utils,
            "run_command",
            side_effect=RuntimeError("compiler failed"),
        ), self.mock.patch.object(olympus_pmccntr.Path, "unlink"):
            result, reason = olympus_pmccntr._execute_user_read_probe(
                scheduler, "el0", self.mock_logger
            )
        self.assertIsNone(result)
        self.assertIn("compiler failed", reason)

        with self.mock.patch.object(
            olympus_pmccntr, "USER_READ_PROBE_REQUIRED_FILES", ()
        ), self.mock.patch.object(
            olympus_pmccntr.glt_utils, "is_cli_available", return_value=True
        ), self.mock.patch.object(
            olympus_pmccntr.glt_utils,
            "run_command",
            return_value=subprocess.CompletedProcess(["make"], 0),
        ), self.mock.patch.object(
            olympus_pmccntr.Path, "is_file", return_value=True
        ), self.mock.patch.object(
            olympus_pmccntr.os, "access", return_value=True
        ), self.mock.patch.object(
            olympus_pmccntr.Path, "unlink"
        ), self.mock.patch.object(
            olympus_pmccntr.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["probe"], 20),
        ):
            result, reason = olympus_pmccntr._execute_user_read_probe(
                scheduler, "long64", self.mock_logger
            )
        self.assertIsNone(result)
        self.assertIn("timed out", reason)

    def test_parse_rejects_nonzero_malformed_and_wrong_mode_results(self):
        cases = (
            (subprocess.CompletedProcess(["probe"], 1, stdout="", stderr="bad"), "status 1"),
            (subprocess.CompletedProcess(["probe"], 0, stdout="not-json"), "invalid JSON"),
            (
                subprocess.CompletedProcess(["probe"], 0, stdout='{"mode":"long64"}'),
                "unexpected result",
            ),
        )
        for result, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    olympus_pmccntr._parse_user_read_probe_result(result, "el0")

    def test_parse_maps_unstable_counter_to_inconclusive(self):
        result = subprocess.CompletedProcess(
            ["probe"], 3, stdout="", stderr="resource busy"
        )

        with self.assertRaisesRegex(
            olympus_pmccntr.UserReadInconclusive, "resource busy"
        ):
            olympus_pmccntr._parse_user_read_probe_result(result, "el0")

    def test_native_source_preserves_seqlock_and_pmccntr_ordering_contracts(self):
        source = olympus_pmccntr.USER_READ_PROBE_SOURCE_DIR.joinpath(
            "olympus_pmccntr_probe.c"
        ).read_text(encoding="utf-8")
        read_self = source.split("static int read_self", 1)[1].split(
            "static int observe_event", 1
        )[0]
        lock_check = read_self.index("if (pc->lock == sequence)")
        for pattern in (
            "offset = pc->offset;",
            "enabled = pc->time_enabled;",
            "running = pc->time_running;",
        ):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, read_self[:lock_check])

        observe_event = source.split("static int observe_event", 1)[1]
        self.assertLess(
            observe_event.index("if (probe_pmccntr)"),
            observe_event.index("PERF_EVENT_IOC_DISABLE"),
        )
        self.assertIn(
            "observe_event(PERF_COUNT_HW_CPU_CYCLES, true, true, &target);",
            observe_event,
        )

    def test_run_enables_and_restores_perf_user_access(self):
        observation = {"mode": "el0"}
        result = subprocess.CompletedProcess(
            ["probe"], 0, stdout=json.dumps(observation), stderr=""
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            sysctl_path = Path(temp_dir) / "perf_user_access"
            sysctl_path.write_text("0", encoding="ascii")
            with self.mock.patch.object(
                olympus_pmccntr, "USER_READ_SYSCTL_PATH", sysctl_path
            ), self.mock.patch.object(
                olympus_pmccntr,
                "_execute_user_read_probe",
                return_value=(result, ""),
            ) as mock_execute:
                parsed = olympus_pmccntr._run_user_read_probe(
                    self.mock_sd, "el0", self.mock_logger
                )

            self.assertEqual(parsed, observation)
            self.assertEqual(sysctl_path.read_text(encoding="ascii"), "0")
            mock_execute.assert_called_once_with(self.mock_sd, "el0", self.mock_logger)

    def test_run_restores_sysctl_after_probe_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            sysctl_path = Path(temp_dir) / "perf_user_access"
            sysctl_path.write_text("0", encoding="ascii")
            with self.mock.patch.object(
                olympus_pmccntr, "USER_READ_SYSCTL_PATH", sysctl_path
            ), self.mock.patch.object(
                olympus_pmccntr,
                "_execute_user_read_probe",
                return_value=(None, "probe failed"),
            ):
                with self.assertRaisesRegex(ValueError, "probe failed"):
                    olympus_pmccntr._run_user_read_probe(
                        self.mock_sd, "el0", self.mock_logger
                    )

            self.assertEqual(sysctl_path.read_text(encoding="ascii"), "0")

    def test_run_reports_sysctl_restore_failure(self):
        result = subprocess.CompletedProcess(
            ["probe"], 0, stdout='{"mode":"el0"}', stderr=""
        )
        sysctl_path = self.mock.MagicMock(spec=Path)
        sysctl_path.read_text.return_value = "0\n"
        sysctl_path.write_text.side_effect = [1, OSError("read-only")]
        with self.mock.patch.object(
            olympus_pmccntr, "USER_READ_SYSCTL_PATH", sysctl_path
        ), self.mock.patch.object(
            olympus_pmccntr, "_execute_user_read_probe", return_value=(result, "")
        ):
            with self.assertRaisesRegex(ValueError, "restore.*read-only"):
                olympus_pmccntr._run_user_read_probe(
                    self.mock_sd, "el0", self.mock_logger
                )

    def test_run_reports_both_enable_and_restore_failures(self):
        sysctl_path = self.mock.MagicMock(spec=Path)
        sysctl_path.read_text.return_value = "0\n"
        sysctl_path.write_text.side_effect = [
            OSError("enable failed"),
            OSError("restore failed"),
        ]
        with self.mock.patch.object(
            olympus_pmccntr, "USER_READ_SYSCTL_PATH", sysctl_path
        ), self.mock.patch.object(
            olympus_pmccntr, "_execute_user_read_probe"
        ) as mock_execute:
            with self.assertRaisesRegex(ValueError, "enable failed.*restore failed"):
                olympus_pmccntr._run_user_read_probe(
                    self.mock_sd, "el0", self.mock_logger
                )
        mock_execute.assert_not_called()

    def test_run_rejects_unknown_sysctl_value_before_building(self):
        sysctl_path = self.mock.MagicMock(spec=Path)
        sysctl_path.read_text.return_value = "unexpected"
        with self.mock.patch.object(
            olympus_pmccntr, "USER_READ_SYSCTL_PATH", sysctl_path
        ), self.mock.patch.object(
            olympus_pmccntr, "_execute_user_read_probe"
        ) as mock_execute:
            with self.assertRaisesRegex(ValueError, "Unexpected"):
                olympus_pmccntr._run_user_read_probe(
                    self.mock_sd, "el0", self.mock_logger
                )
        mock_execute.assert_not_called()


class TestOlympusUserReadRuntime(GLTTestBase):
    """Verify decorated test gating and result mapping for both new cases."""

    def setUp(self):
        super().setUp()
        self.mock_sd.log_dir = "/session"
        self.mock_nvdev = self.mock.patch(f"{MODULE_PATH}.NvDev").start()
        self.addCleanup(self.mock_nvdev.stop)
        self.mock_nvdev.return_value.is_cpu_type.return_value = True
        self.mock_precondition = self.mock.patch(
            f"{MODULE_PATH}._runtime_precondition_reason", return_value=""
        ).start()
        self.addCleanup(self.mock_precondition.stop)

        el0 = {"mode": "el0", "pmccntr_sigill": True}
        el0.update(TestOlympusUserReadValidation._counter())
        long64 = TestOlympusUserReadValidation._long_observation()
        self.mock_run = self.mock.patch(
            f"{MODULE_PATH}._run_user_read_probe",
            side_effect=lambda _sd, mode, _logger: long64 if mode == "long64" else el0,
        ).start()
        self.addCleanup(self.mock_run.stop)

    def test_new_cases_have_standard_and_stress_plans(self):
        for test_case in (
            olympus_pmccntr.test_olympus_pmccntr_64bit_user_read,
            olympus_pmccntr.test_olympus_pmccntr_el0_direct_read,
        ):
            with self.subTest(test_case=test_case.__name__):
                self.assertEqual(set(test_case.plans), {"standard", "stress"})

    def test_new_cases_skip_non_vera_before_building(self):
        self.mock_nvdev.return_value.is_cpu_type.return_value = False
        for test_case in (
            olympus_pmccntr.test_olympus_pmccntr_64bit_user_read,
            olympus_pmccntr.test_olympus_pmccntr_el0_direct_read,
        ):
            with self.subTest(test_case=test_case.__name__):
                with self.assertRaises(GLTCore.GLTTestSkip):
                    test_case(self.mock_sd, self.mock_logger)
        self.mock_run.assert_not_called()

    def test_new_cases_skip_when_oracle_preconditions_are_unavailable(self):
        self.mock_precondition.return_value = "UEFI SMT is enabled"
        for test_case in (
            olympus_pmccntr.test_olympus_pmccntr_64bit_user_read,
            olympus_pmccntr.test_olympus_pmccntr_el0_direct_read,
        ):
            with self.subTest(test_case=test_case.__name__):
                with self.assertRaisesRegex(GLTCore.GLTTestSkip, "UEFI SMT"):
                    test_case(self.mock_sd, self.mock_logger)
        self.mock_run.assert_not_called()

    def test_new_cases_fail_on_probe_errors(self):
        self.mock_run.side_effect = ValueError("probe broken")
        for test_case in (
            olympus_pmccntr.test_olympus_pmccntr_64bit_user_read,
            olympus_pmccntr.test_olympus_pmccntr_el0_direct_read,
        ):
            with self.subTest(test_case=test_case.__name__):
                with self.assertRaisesRegex(GLTCore.GLTTestFail, "probe broken"):
                    test_case(self.mock_sd, self.mock_logger)

    def test_new_cases_map_unstable_observations_to_inconclusive(self):
        self.mock_run.side_effect = olympus_pmccntr.UserReadInconclusive(
            "counter rotated"
        )
        for test_case in (
            olympus_pmccntr.test_olympus_pmccntr_64bit_user_read,
            olympus_pmccntr.test_olympus_pmccntr_el0_direct_read,
        ):
            with self.subTest(test_case=test_case.__name__):
                with self.assertRaisesRegex(GLTCore.GLTTestSkip, "counter rotated"):
                    test_case(self.mock_sd, self.mock_logger)

    def test_new_cases_pass_with_valid_observations(self):
        olympus_pmccntr.test_olympus_pmccntr_64bit_user_read(
            self.mock_sd, self.mock_logger
        )
        olympus_pmccntr.test_olympus_pmccntr_el0_direct_read(
            self.mock_sd, self.mock_logger
        )

        self.assertEqual(
            [call.args[1] for call in self.mock_run.call_args_list],
            ["long64", "el0"],
        )


if __name__ == "__main__":
    GLTTestBase.unittest.main()
