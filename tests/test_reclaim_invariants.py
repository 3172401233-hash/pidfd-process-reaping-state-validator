"""Invariant tests for the supervisor's zero-tolerance failure modes.

These tests pin the three outcomes that must stay at zero under sustained
process churn and repeated supervisor restarts:

* wrong process binding (a stale pidfd number resolving to a new process);
* wrong reap (one instance consuming another instance's exit status);
* fd leaks (an exited/reaped child whose handle is never released).

They also assert that recovery never relies on killing a live process and
that every process instance receives exactly one reclaim verdict.
"""

import unittest

from pidfd_validator import (
    CloseFd,
    Exit,
    ReclaimVerdict,
    ReclaimableState,
    Restart,
    SendSignal,
    Simulator,
    Spawn,
    WaitidByPid,
    WaitidByPidfd,
)
from pidfd_validator.stress import (
    build_churn_events,
    build_restart_churn_events,
)


class WrongProcessBindingTest(unittest.TestCase):
    def test_stale_waitid_after_fd_number_rebind_is_rejected(self):
        # The descriptor number is closed while A is a zombie, then reopened
        # for B.  A late waitid carrying A's identity must not reap B.
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            CloseFd(pidfd=3),
            Spawn(pidfd=3, pid=200, start_time=2000),
            Exit(pid=200, start_time=2000, exit_status=1),
            WaitidByPidfd(pidfd=3, pid=100, start_time=1000),
        ])
        report = sim.analyze()

        self.assertEqual(len(report.wrong_process_bindings), 1)
        binding = report.wrong_process_bindings[0]
        self.assertEqual(binding.stale_pid, 100)
        self.assertEqual(binding.stale_start_time, 1000)
        self.assertEqual(binding.current_pid, 200)
        self.assertEqual(binding.current_start_time, 2000)
        # B must remain untouched: no wrong reap, still a live zombie owner.
        self.assertEqual(sim.processes[(200, 2000)].state.value, "zombie")
        self.assertEqual(sim.processes[(100, 1000)].state.value, "zombie")
        self.assertEqual(report.erroneous_reaps, [])

    def test_stale_close_after_rebind_does_not_touch_new_owner(self):
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            CloseFd(pidfd=3),
            Spawn(pidfd=3, pid=200, start_time=2000),
            CloseFd(pidfd=3, pid=100, start_time=1000),
        ])
        report = sim.analyze()

        self.assertEqual(len(report.wrong_process_bindings), 1)
        # B's own descriptor stays open because the stale close was rejected.
        b_entry = sim.fd_records[1]
        self.assertEqual(b_entry.bound_pid, 200)
        self.assertEqual(b_entry.state.value, "open")

    def test_correct_identity_path_is_immune_to_fd_reuse(self):
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3, pid=100, start_time=1000),
            CloseFd(pidfd=3, pid=100, start_time=1000),
            Spawn(pidfd=3, pid=200, start_time=2000),
            Exit(pid=200, start_time=2000, exit_status=1),
            WaitidByPidfd(pidfd=3, pid=200, start_time=2000),
            CloseFd(pidfd=3, pid=200, start_time=2000),
        ])
        report = sim.analyze()

        self.assertEqual(report.wrong_process_bindings, [])
        self.assertEqual(report.erroneous_reaps, [])
        self.assertEqual(report.errors, [])
        self.assertEqual(report.violations.total, 0)

    def test_closed_but_never_reopened_fd_stays_ebadf(self):
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            CloseFd(pidfd=3),
            WaitidByPidfd(pidfd=3, pid=100, start_time=1000),
        ])
        report = sim.analyze()

        self.assertEqual(report.wrong_process_bindings, [])
        self.assertTrue(any("EBADF" in error for error in report.errors))

    def test_repeated_fd_rebind_attributes_each_stale_event_correctly(self):
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            CloseFd(pidfd=3),
            Spawn(pidfd=3, pid=200, start_time=2000),
            CloseFd(pidfd=3),
            Spawn(pidfd=3, pid=300, start_time=3000),
            WaitidByPidfd(pidfd=3, pid=100, start_time=1000),
            WaitidByPidfd(pidfd=3, pid=200, start_time=2000),
            WaitidByPidfd(pidfd=3, pid=300, start_time=3000),
        ])
        report = sim.analyze()

        self.assertEqual(len(report.wrong_process_bindings), 2)
        stale_pids = [b.stale_pid for b in report.wrong_process_bindings]
        self.assertEqual(stale_pids, [100, 200])
        self.assertTrue(
            all(b.current_pid == 300 for b in report.wrong_process_bindings)
        )
        # The current owner C is never touched by the rejected stale events.
        self.assertEqual(sim.processes[(300, 3000)].state.value, "running")


class SingleReclaimVerdictTest(unittest.TestCase):
    def test_every_instance_has_exactly_one_verdict(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3, pid=100, start_time=1000),
            Spawn(pidfd=4, pid=100, start_time=2000),
            Exit(pid=100, start_time=2000, exit_status=1),
            WaitidByPidfd(pidfd=4, pid=100, start_time=2000),
            CloseFd(pidfd=4, pid=100, start_time=2000),
        ]).analyze()

        keys = {(v.pid, v.start_time) for v in report.instance_verdicts}
        self.assertEqual(len(keys), 2)
        self.assertEqual(len(report.instance_verdicts), 2)
        verdicts = {
            (v.pid, v.start_time): v.verdict for v in report.instance_verdicts
        }
        # A's handle was reaped but not closed -> leaked; B fully reclaimed.
        self.assertEqual(
            verdicts[(100, 1000)], ReclaimVerdict.LEAKED
        )
        self.assertEqual(
            verdicts[(100, 2000)], ReclaimVerdict.RECLAIMED
        )

    def test_reap_once_holds_even_under_duplicate_waitid(self):
        sim = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3, pid=100, start_time=1000),
            WaitidByPidfd(pidfd=3, pid=100, start_time=1000),
        ])
        report = sim.analyze()
        proc = sim.processes[(100, 1000)]
        self.assertEqual(proc.state.value, "reaped")
        self.assertIsNotNone(proc.reaped_at)
        reaped_records = [r for r in sim.fd_records if r.reaped]
        self.assertEqual(len(reaped_records), 1)
        self.assertTrue(any("already reaped" in e for e in report.errors))


class FdLeakTest(unittest.TestCase):
    def test_unclosed_handle_of_reaped_child_is_counted_as_leak(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3, pid=100, start_time=1000),
        ]).analyze()

        self.assertEqual(report.violations.fd_leaks, 1)
        self.assertEqual(report.leaked_fds, [3])

    def test_clean_reap_and_close_has_zero_leaks(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
            WaitidByPidfd(pidfd=3, pid=100, start_time=1000),
            CloseFd(pidfd=3, pid=100, start_time=1000),
        ]).analyze()

        self.assertEqual(report.violations.fd_leaks, 0)
        self.assertEqual(report.leaked_fds, [])


class RecoveryWithoutKillingTest(unittest.TestCase):
    def test_recovery_steps_never_signal_or_kill_live_processes(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Spawn(pidfd=4, pid=200, start_time=1100),
            Exit(pid=200, start_time=1100, exit_status=0),
            WaitidByPidfd(pidfd=4, pid=200, start_time=1100),
        ]).analyze()

        for step in report.recovery_order:
            self.assertNotIn(step.action, ("kill", "signal", "terminate"))
        # The still-running service is not part of the recovery plan.
        recovered_pids = {step.pid for step in report.recovery_order}
        self.assertNotIn(100, recovered_pids)

    def test_recovery_uses_pidfd_waitid_then_close_only(self):
        report = Simulator().run([
            Spawn(pidfd=3, pid=100, start_time=1000),
            Exit(pid=100, start_time=1000, exit_status=0),
        ]).analyze()

        actions = [step.action for step in report.recovery_order]
        self.assertEqual(actions, ["reap_via_pidfd", "close_fd"])


class ChurnInvariantTest(unittest.TestCase):
    def test_sustained_churn_has_zero_binding_reap_or_leak_violations(self):
        events = build_churn_events(cycles=3000, pid_pool=32, fd_pool=32)
        report = Simulator().run(events).analyze()

        self.assertEqual(report.violations.total, 0)
        self.assertEqual(report.wrong_process_bindings, [])
        self.assertEqual(report.erroneous_reaps, [])
        self.assertEqual(report.leaked_fds, [])
        # One verdict per instance, all fully reclaimed on the clean path.
        self.assertEqual(len(report.instance_verdicts), report.instances)
        self.assertTrue(
            all(
                v.verdict in (ReclaimVerdict.RECLAIMED, ReclaimVerdict.LIVE)
                for v in report.instance_verdicts
            )
        )

    def test_repeated_restarts_reuse_pid_and_fd_without_violations(self):
        events = build_restart_churn_events(restarts=2000)
        report = Simulator().run(events).analyze()

        self.assertEqual(report.violations.total, 0)
        self.assertEqual(report.wrong_process_bindings, [])
        self.assertEqual(report.leaked_fds, [])
        generations = {v.generation for v in report.instance_verdicts}
        self.assertGreater(max(generations), 1)

    def test_restart_event_chain_keeps_single_verdict_per_generation(self):
        report = Simulator().run([
            Spawn(pidfd=7, pid=4242, start_time=9001),
            Exit(pid=4242, start_time=9001, exit_status=0),
            WaitidByPidfd(pidfd=7, pid=4242, start_time=9001),
            Restart(old_pidfd=7, new_pidfd=8, new_pid=4242,
                    new_start_time=9002),
        ]).analyze()

        self.assertEqual(report.errors, [])
        self.assertEqual(len(report.instance_verdicts), 2)


if __name__ == "__main__":
    unittest.main()
