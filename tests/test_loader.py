"""Tests for JSON/JSONL event loading and CLI input handling."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pidfd_validator import (
    ReclaimableState,
    WaitidByPidfd,
    analyze_events,
    event_from_dict,
    events_from_data,
    events_from_text,
    load_events,
)
from pidfd_validator.cli import main


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SCENARIO = ROOT / "examples" / "pid_reuse_scenario.json"


class EventLoaderTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.tmp = Path(self.temporary_directory.name)

    def write_json(self, name, payload):
        path = self.tmp / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_load_json_array_with_every_event_kind(self):
        path = self.write_json("events.json", [
            {"type": "spawn", "pidfd": 3, "pid": 100, "start_time": 1000},
            {"type": "exit", "pid": 100, "start_time": 1000, "exit_status": 0},
            {"type": "waitid_by_pidfd", "pidfd": 3},
            {
                "type": "restart",
                "old_pidfd": 3,
                "new_pidfd": 4,
                "new_pid": 100,
                "new_start_time": 2000,
            },
            {
                "type": "send_signal",
                "pid": 100,
                "sig": 9,
                "intended_start_time": 1000,
            },
            {
                "type": "exit",
                "pid": 100,
                "start_time": 2000,
                "exit_signal": 9,
            },
            {
                "type": "waitid_by_pid",
                "pid": 100,
                "intended_start_time": 1000,
            },
            {"type": "close_fd", "pidfd": 4},
        ])

        events = load_events(path)
        self.assertEqual(
            [type(event).__name__ for event in events],
            [
                "Spawn",
                "Exit",
                "WaitidByPidfd",
                "Restart",
                "SendSignal",
                "Exit",
                "WaitidByPid",
                "CloseFd",
            ],
        )

        report = analyze_events(events)
        self.assertEqual(report.errors, [])
        self.assertEqual(len(report.erroneous_reaps), 1)
        wrong = report.erroneous_reaps[0]
        self.assertEqual(wrong.kind, "reaped_wrong_process")
        self.assertEqual(wrong.actual_start_time, 2000)
        self.assertEqual(len(report.misdirected_signals), 1)
        self.assertEqual(report.misdirected_signals[0].sig, 9)
        self.assertEqual(
            {item.pidfd: item.reclaimable for item in report.fd_reports},
            {
                3: ReclaimableState.RECLAIMED,
                4: ReclaimableState.RECLAIMED,
            },
        )

    def test_json_wrapper_and_field_aliases(self):
        payload = {
            "events": [
                {"event": "Spawn", "fd": 7, "pid": 42, "start": 9},
                {"kind": "exit", "pid": 42, "start_time": 9, "status": 0},
                {"type": "waitid", "pidfd": 7},
                {"type": "close_pidfd", "fd": 7},
            ]
        }

        events = events_from_data(payload)
        self.assertIsInstance(events[2], WaitidByPidfd)
        self.assertEqual(events[0].start_time, 9)

        report = analyze_events(events)
        self.assertEqual(report.errors, [])
        self.assertEqual(
            report.fd_reports[0].reclaimable, ReclaimableState.RECLAIMED
        )

    def test_load_jsonl_with_blank_and_comment_lines(self):
        path = self.tmp / "events.jsonl"
        path.write_text(
            "# leading comment\n"
            '{"type": "spawn", "pidfd": 8, "pid": 500, "start_time": 1}\n'
            "\n"
            '{"type": "exit", "pid": 500, "start_time": 1, "exit_status": 0}\n'
            "# trailing comment\n",
            encoding="utf-8",
        )

        report = analyze_events(load_events(path))
        self.assertEqual(report.errors, [])
        self.assertEqual(
            report.fd_reports[0].reclaimable, ReclaimableState.RECLAIMABLE
        )
        self.assertEqual(report.recovery_order[0].action, "reap_via_pidfd")

    def test_invalid_inputs_raise_value_error(self):
        path = self.write_json("bad-type.json", [{"type": "unknown_event"}])
        with self.assertRaises(ValueError):
            load_events(path)

        with self.assertRaises(ValueError):
            event_from_dict({"type": "spawn", "pidfd": 1})

        with self.assertRaises(ValueError):
            events_from_text("not-json\n{also bad}")

    def test_cli_reads_example_json_file(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = main(["--input", str(EXAMPLE_SCENARIO), "--json"])

        self.assertEqual(result, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(len(payload["erroneous_reaps"]), 1)
        self.assertEqual(
            payload["erroneous_reaps"][0]["actual_start_time"], 2000
        )
        self.assertEqual(payload["leaked_fds"], [3, 4])
        self.assertEqual(payload["orphaned_pids"], [200])
        self.assertEqual(
            [(step["action"], step["pidfd"]) for step in payload["recovery_order"]],
            [
                ("reap_via_pidfd", 6),
                ("close_fd", 6),
                ("close_fd", 3),
                ("close_fd", 4),
                ("await_init", None),
            ],
        )

    def test_cli_reads_events_from_stdin(self):
        stdin_text = json.dumps([
            {"type": "spawn", "pidfd": 1, "pid": 1, "start_time": 1}
        ])
        output = io.StringIO()
        with patch("sys.stdin", new=io.StringIO(stdin_text)):
            with contextlib.redirect_stdout(output):
                result = main(["--input", "-", "--json"])

        self.assertEqual(result, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["fd_reports"][0]["reclaimable"], "live")

    def test_pidfd_identity_fields_are_loaded(self):
        event = event_from_dict({
            "type": "waitid_by_pidfd",
            "pidfd": 5,
            "expected_pid": 100,
            "expected_start_time": 1000,
        })
        self.assertEqual(event.pidfd, 5)
        self.assertEqual(event.pid, 100)
        self.assertEqual(event.start_time, 1000)

    def test_close_identity_fields_are_loaded(self):
        event = event_from_dict({
            "type": "close_fd",
            "fd": 5,
            "pid": 100,
            "start": 1000,
        })
        self.assertEqual(event.pidfd, 5)
        self.assertEqual(event.pid, 100)
        self.assertEqual(event.start_time, 1000)

    def test_rebound_pidfd_with_identity_is_reported_in_json(self):
        path = self.tmp / "rebound.jsonl"
        path.write_text(
            "\n".join(
                [
                    '{"type": "spawn", "pidfd": 3, "pid": 100, "start_time": 1000}',
                    '{"type": "close_fd", "pidfd": 3}',
                    '{"type": "spawn", "pidfd": 3, "pid": 200, "start_time": 2000}',
                    '{"type": "waitid_by_pidfd", "pidfd": 3,'
                    ' "expected_pid": 100, "expected_start_time": 1000}',
                ]
            ),
            encoding="utf-8",
        )

        report = analyze_events(load_events(path))
        self.assertEqual(len(report.wrong_process_bindings), 1)
        payload = report.to_dict()
        self.assertEqual(
            payload["violations"]["wrong_process_bindings"], 1
        )
        self.assertEqual(
            payload["wrong_process_bindings"][0]["current_pid"], 200
        )


if __name__ == "__main__":
    unittest.main()
