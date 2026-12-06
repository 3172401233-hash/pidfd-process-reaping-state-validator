"""Tests for the command-line demo and JSON report serialization."""

import contextlib
import io
import json
import unittest

from pidfd_validator.cli import format_report, main
from pidfd_validator import analyze_events
from pidfd_validator.events import Spawn, Exit


class CliTest(unittest.TestCase):
    def test_human_demo_contains_key_sections(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = main([])
        text = output.getvalue()

        self.assertEqual(result, 0)
        self.assertIn("== fd states ==", text)
        self.assertIn("== erroneous reaps ==", text)
        self.assertIn("reaped_wrong_process", text)
        self.assertIn("== leaked fds ==", text)
        self.assertIn("== recovery order ==", text)
        self.assertIn("reap_via_pidfd", text)

    def test_json_demo_is_serializable(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = main(["--json"])

        self.assertEqual(result, 0)
        payload = json.loads(output.getvalue())
        self.assertIn("fd_reports", payload)
        self.assertIn("erroneous_reaps", payload)
        self.assertIn("recovery_order", payload)
        self.assertGreaterEqual(len(payload["fd_reports"]), 4)

    def test_format_report_accepts_minimal_report(self):
        report = analyze_events([
            Spawn(pidfd=7, pid=42, start_time=9),
            Exit(pid=42, start_time=9, exit_status=0),
        ])
        text = format_report(report)
        self.assertIn("pidfd=7", text)
        self.assertIn("reclaimable", text)


if __name__ == "__main__":
    unittest.main()
