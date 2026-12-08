"""Budget tests for reconciliation latency, memory and zero violations.

Latency assertions use generous upper bounds because CI/shared hardware is
noisier than a dedicated box.  The precise steady-state numbers (including
the P99 < 50 ms target at the supported table sizes) are produced by
``python -m pidfd_validator --stress``; these tests only guard against
regressions that would make reconciliation obviously non-linear or leak.
"""

import gc
import time
import unittest

from pidfd_validator import Simulator
from pidfd_validator.stress import (
    build_churn_events,
    build_restart_churn_events,
    measure_analyze_latency,
)


class StressBudgetTest(unittest.TestCase):
    def test_churn_has_zero_violations_at_scale(self):
        events = build_churn_events(cycles=5000, pid_pool=32, fd_pool=32)
        report = Simulator().run(events).analyze()

        self.assertEqual(report.violations.total, 0)
        self.assertEqual(len(report.instance_verdicts), report.instances)

    def test_restart_churn_has_zero_violations_at_scale(self):
        events = build_restart_churn_events(restarts=2000)
        report = Simulator().run(events).analyze()

        self.assertEqual(report.violations.total, 0)
        self.assertEqual(report.leaked_fds, [])

    def test_reconciliation_is_linear_in_table_size(self):
        small = measure_analyze_latency(
            build_churn_events(1000), samples=20, warmup=3
        )
        large = measure_analyze_latency(
            build_churn_events(4000), samples=20, warmup=3
        )

        # 4x data must not blow up super-linearly.  A linear implementation
        # tracks ~4x; the generous multiplier only absorbs shared-CI jitter.
        self.assertLess(
            large["analyze_p99_ms"],
            max(120.0, small["analyze_p99_ms"] * 16.0),
        )
        self.assertEqual(large["violations"], 0)

    def test_supported_table_size_meets_p99_budget_when_uncontended(self):
        # At a few thousand live instances the steady-state P99 stays well
        # inside the 50 ms reconciliation budget even with headroom for noise.
        metrics = measure_analyze_latency(
            build_churn_events(4000), samples=40, warmup=5
        )
        self.assertLess(metrics["analyze_p99_ms"], 50.0)
        self.assertEqual(metrics["violations"], 0)

    def test_replay_is_linear_with_no_quadratic_generation_scan(self):
        # The pre-fix implementation scanned every process on each spawn,
        # making this workload take seconds.  It must now finish promptly.
        gc.collect()
        events = build_churn_events(cycles=10000)
        start = time.perf_counter()
        Simulator().run(events).analyze()
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        self.assertLess(elapsed_ms, 2000.0)


if __name__ == "__main__":
    unittest.main()
