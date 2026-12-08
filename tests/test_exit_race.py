"""Race tests for waitid, Exit, PID reuse and Restart interleavings."""

import unittest

from pidfd_validator import (
    CloseFd,
    ReclaimableState,
    Restart,
    Exit,
    Simulator,
    Spawn,
    WaitidByPid,
    WaitidByPidfd,
)


class ExitRaceTest(unittest.TestCase):
    def test_waitid_before_exit_blocks_then_pidfd_reaps(self):
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            WaitidByPid(pid=100, intended_start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=7),
            WaitidByPidfd(pidfd=3),
            CloseFd(pidfd=3),
        ])
        report = sim.analyze()

        self.assertEqual(report.erroneous_reaps, [])
        self.assertEqual(report.errors, [])
        proc = sim.processes[(100, 1000)]
        self.assertEqual(proc.exit_status, 7)
        self.assertEqual(proc.state.value, "reaped")
        self.assertEqual(
            report.fd_reports[0].reclaimable, ReclaimableState.RECLAIMED
        )

    def test_retry_waitid_races_with_pid_reuse(self):
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPid(pid=100, intended_start_time=1000),
            Spawn(pidfd=4, pid=100, start_time=2000),
            WaitidByPid(pid=100, intended_start_time=1000),
        ])
        report = sim.analyze()

        self.assertEqual(len(report.erroneous_reaps), 1)
        bad = report.erroneous_reaps[0]
        self.assertEqual(bad.kind, "would_block_on_reused_pid")
        self.assertEqual(bad.actual_start_time, 2000)
        self.assertEqual(sim.processes[(100, 2000)].state.value, "running")

        states = {item.pidfd: item.reclaimable for item in report.fd_reports}
        self.assertEqual(states[3], ReclaimableState.LEAKED)
        self.assertEqual(states[4], ReclaimableState.LIVE)

    def test_stale_waitid_reaps_reused_zombie_in_exit_race(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            Spawn(pidfd=4, pid=100, start_time=2000),
            Exit(pid=100, start_time=2000, exit_status=3),
            WaitidByPid(pid=100, intended_start_time=1000),
        ]).analyze()

        self.assertEqual(len(report.erroneous_reaps), 1)
        bad = report.erroneous_reaps[0]
        self.assertEqual(bad.kind, "reaped_wrong_process")
        self.assertEqual(bad.actual_start_time, 2000)
        self.assertEqual(bad.actual_generation, 1)
        self.assertEqual(report.fd_reports[1].exit_status, 3)
        self.assertEqual(report.leaked_fds, [3, 4])

    def test_stale_blocking_wait_then_reused_process_exits_safely(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            CloseFd(pidfd=3),
            Spawn(pidfd=4, pid=100, start_time=2000),
            WaitidByPid(pid=100, intended_start_time=1000),
            Exit(pid=100, start_time=2000, exit_status=9),
            WaitidByPidfd(pidfd=4),
            CloseFd(pidfd=4),
        ]).analyze()

        self.assertEqual(len(report.erroneous_reaps), 1)
        self.assertEqual(
            report.erroneous_reaps[0].kind, "would_block_on_reused_pid"
        )
        self.assertEqual(report.errors, [])
        states = {item.pidfd: item.reclaimable for item in report.fd_reports}
        self.assertEqual(states[3], ReclaimableState.RECLAIMED)
        self.assertEqual(states[4], ReclaimableState.RECLAIMED)

    def test_double_exit_and_exit_after_reap_are_errors(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            Exit(pid=100, start_time=1000, exit_status=0),
        ]).analyze()

        self.assertTrue(any("already exited" in error for error in report.errors))
        self.assertTrue(any("already reaped" in error for error in report.errors))

    def test_waitid_by_closed_pidfd_is_ebadf(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            CloseFd(pidfd=3),
            WaitidByPidfd(pidfd=3),
        ]).analyze()

        self.assertTrue(any("EBADF" in error for error in report.errors))
        self.assertEqual(report.fd_reports[0].reclaimable,
                         ReclaimableState.ORPHANED)

    def test_restart_event_reuses_pid_only_after_reap(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3),
            Restart(old_pidfd=3, new_pidfd=4, new_pid=100,
                    new_start_time=2000),
            Exit(pid=100, start_time=2000, exit_status=0),
            WaitidByPidfd(pidfd=4),
            CloseFd(pidfd=4),
        ]).analyze()

        self.assertEqual(report.errors, [])
        generations = {item.pidfd: item.generation for item in report.fd_reports}
        self.assertEqual(generations, {3: 0, 4: 1})
        states = {item.pidfd: item.reclaimable for item in report.fd_reports}
        self.assertEqual(states[3], ReclaimableState.RECLAIMED)
        self.assertEqual(states[4], ReclaimableState.RECLAIMED)

    def test_restart_before_reap_orphans_old_zombie(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            Restart(old_pidfd=3, new_pidfd=4, new_pid=200,
                    new_start_time=2000),
        ]).analyze()

        self.assertEqual(report.orphaned_pids, [100])
        self.assertEqual(report.fd_reports[0].reclaimable,
                         ReclaimableState.ORPHANED)
        self.assertEqual(report.fd_reports[1].reclaimable,
                         ReclaimableState.LIVE)
        self.assertEqual(report.recovery_order[-1].action, "await_init")

    def test_unknown_event_type_is_rejected(self):
        simulator = Simulator()
        with self.assertRaises(TypeError):
            simulator.apply(object())


if __name__ == "__main__":
    unittest.main()
