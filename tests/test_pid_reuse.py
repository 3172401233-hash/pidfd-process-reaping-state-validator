"""Tests for PID reuse, stale waitid, leaked fds and orphaned zombies."""

import unittest

from pidfd_validator import (
    CloseFd,
    Exit,
    ReclaimableState,
    SendSignal,
    Simulator,
    Spawn,
    WaitidByPid,
    WaitidByPidfd,
    analyze_events,
)


class PidReuseTest(unittest.TestCase):
    def test_stale_waitid_reaps_wrong_process_after_reuse(self):
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPid(pid=100, intended_start_time=1000),
            Spawn(pidfd=4, pid=100, start_time=2000),
            Exit(pid=100, start_time=2000, exit_status=1),
            WaitidByPid(pid=100, intended_start_time=1000),
        ])
        report = sim.analyze()

        self.assertEqual(len(report.erroneous_reaps), 1)
        bad = report.erroneous_reaps[0]
        self.assertEqual(bad.kind, "reaped_wrong_process")
        self.assertEqual(bad.pid, 100)
        self.assertEqual(bad.intended_start_time, 1000)
        self.assertEqual(bad.actual_start_time, 2000)
        self.assertEqual(bad.actual_generation, 1)

        states = {item.pidfd: item.reclaimable for item in report.fd_reports}
        self.assertEqual(states[3], ReclaimableState.LEAKED)
        self.assertEqual(states[4], ReclaimableState.LEAKED)
        self.assertEqual(report.leaked_fds, [3, 4])

    def test_pidfd_path_is_immune_to_pid_reuse(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            Spawn(pidfd=4, pid=100, start_time=2000),
            Exit(pid=100, start_time=2000, exit_status=0),
            WaitidByPidfd(pidfd=4),
            CloseFd(pidfd=3),
            CloseFd(pidfd=4),
        ])

        self.assertEqual(report.erroneous_reaps, [])
        self.assertEqual(report.misdirected_signals, [])
        self.assertEqual(report.errors, [])
        states = {item.pidfd: item.reclaimable for item in report.fd_reports}
        self.assertEqual(
            states,
            {
                3: ReclaimableState.RECLAIMED,
                4: ReclaimableState.RECLAIMED,
            },
        )
        self.assertEqual(report.leaked_fds, [])
        self.assertEqual(report.orphaned_pids, [])

    def test_leaked_fd_after_exit_and_bare_pid_reap_without_close(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Spawn(pidfd=4, pid=200, start_time=1100),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            CloseFd(pidfd=3),
            Exit(pid=200, start_time=1100, exit_status=2),
            WaitidByPid(pid=200, intended_start_time=1100),
        ])

        self.assertEqual(report.leaked_fds, [4])
        states = {item.pidfd: item.reclaimable for item in report.fd_reports}
        self.assertEqual(states[3], ReclaimableState.RECLAIMED)
        self.assertEqual(states[4], ReclaimableState.LEAKED)
        self.assertIn(
            ("close_fd", 4),
            [(step.action, step.pidfd) for step in report.recovery_order],
        )
        close_step = next(
            step for step in report.recovery_order if step.pidfd == 4
        )
        self.assertEqual(close_step.action, "close_fd")
        self.assertEqual(close_step.pid, 200)

    def test_open_fd_on_zombie_is_reclaimable_via_pidfd(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
        ])

        self.assertEqual(
            report.fd_reports[0].reclaimable, ReclaimableState.RECLAIMABLE
        )
        first = report.recovery_order[0]
        self.assertEqual(first.action, "reap_via_pidfd")
        self.assertEqual(first.pidfd, 3)
        self.assertEqual(first.start_time, 1000)
        self.assertEqual(first.order, 1)
        self.assertEqual(report.recovery_order[1].action, "close_fd")

    def test_closed_fd_before_reap_creates_orphan(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_signal=9),
            CloseFd(pidfd=3),
        ])

        self.assertEqual(report.orphaned_pids, [100])
        fd_report = report.fd_reports[0]
        self.assertEqual(fd_report.reclaimable, ReclaimableState.ORPHANED)
        self.assertEqual(fd_report.exit_signal, 9)
        self.assertEqual(report.recovery_order[-1].action, "await_init")
        self.assertIsNone(report.recovery_order[-1].pidfd)

    def test_orphan_can_still_be_reaped_by_bare_pid(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            CloseFd(pidfd=3),
            WaitidByPid(pid=100, intended_start_time=1000),
        ])

        self.assertEqual(report.orphaned_pids, [])
        self.assertEqual(
            report.fd_reports[0].reclaimable, ReclaimableState.RECLAIMED
        )
        self.assertEqual(report.recovery_order, [])

    def test_invalid_reuse_while_zombie_still_holds_pid(self):
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            Spawn(pidfd=4, pid=100, start_time=2000),
        ])
        report = sim.analyze()

        self.assertTrue(any("invalid reuse" in error for error in report.errors))
        self.assertEqual([item.pidfd for item in report.fd_reports], [3])

    def test_duplicate_process_identity_after_reap_is_rejected(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            Spawn(pidfd=4, pid=100, start_time=1000),
        ])

        self.assertTrue(
            any("duplicate process identity" in error for error in report.errors)
        )
        self.assertEqual([item.pidfd for item in report.fd_reports], [3])

    def test_signal_to_reused_pid_is_misdirected(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            Spawn(pidfd=4, pid=100, start_time=2000),
            SendSignal(pid=100, sig=9, intended_start_time=1000),
        ])

        self.assertEqual(len(report.misdirected_signals), 1)
        misdirected = report.misdirected_signals[0]
        self.assertEqual(misdirected.sig, 9)
        self.assertEqual(misdirected.intended_start_time, 1000)
        self.assertEqual(misdirected.actual_start_time, 2000)
        self.assertEqual(misdirected.actual_generation, 1)

    def test_signal_without_start_token_after_reuse_is_ambiguous(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            Spawn(pidfd=4, pid=100, start_time=2000),
            SendSignal(pid=100, sig=15),
        ])

        self.assertEqual(len(report.misdirected_signals), 1)
        self.assertIsNone(report.misdirected_signals[0].intended_start_time)

    def test_waitid_after_reap_before_reuse_reports_echild(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            WaitidByPid(pid=100, intended_start_time=1000),
        ])

        self.assertTrue(
            any("ESRCH" in error or "ECHILD" in error for error in report.errors)
        )

    def test_recovery_order_reap_close_leak_then_orphan(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Spawn(pidfd=4, pid=200, start_time=1100),
            Spawn(pidfd=5, pid=300, start_time=1200),
            Exit(pid=100, start_time=1000, exit_status=0),
            Exit(pid=200, start_time=1100, exit_status=0),
            Exit(pid=300, start_time=1200, exit_status=0),
            WaitidByPid(pid=200, intended_start_time=1100),
            CloseFd(pidfd=5),
        ])

        actions = [(step.action, step.pidfd) for step in report.recovery_order]
        self.assertEqual(actions, [
            ("reap_via_pidfd", 3),
            ("close_fd", 3),
            ("close_fd", 4),
            ("await_init", None),
        ])
        self.assertEqual(
            [step.order for step in report.recovery_order], [1, 2, 3, 4]
        )
        self.assertEqual(report.orphaned_pids, [300])
        self.assertEqual(report.leaked_fds, [4])

    def test_recovery_sorts_reclaimable_zombies_by_exit_time(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Spawn(pidfd=4, pid=200, start_time=1100),
            Exit(pid=200, start_time=1100, exit_status=0),
            Exit(pid=100, start_time=1000, exit_status=0),
        ])

        reap_steps = [
            step for step in report.recovery_order
            if step.action == "reap_via_pidfd"
        ]
        self.assertEqual([step.pidfd for step in reap_steps], [4, 3])

    def test_same_numeric_fd_can_be_reused_after_close(self):
        report = analyze_events([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            CloseFd(pidfd=3),
            Spawn(pidfd=3, pid=200, start_time=2000),
            Exit(pid=200, start_time=2000, exit_status=0),
        ])

        self.assertEqual(len(report.fd_reports), 2)
        self.assertEqual([item.pid for item in report.fd_reports], [100, 200])
        self.assertEqual(
            [item.reclaimable for item in report.fd_reports],
            [ReclaimableState.RECLAIMED, ReclaimableState.RECLAIMABLE],
        )
        self.assertEqual(report.leaked_fds, [])
        self.assertEqual(report.recovery_order[0].pidfd, 3)


if __name__ == "__main__":
    unittest.main()
