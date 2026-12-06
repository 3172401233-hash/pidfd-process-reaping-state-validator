"""Command-line demo and JSON reporting for the state validator."""

import argparse
import json
import sys
from typing import Optional, Sequence

from .events import (
    CloseFd,
    Exit,
    SendSignal,
    Spawn,
    WaitidByPid,
    WaitidByPidfd,
)
from .simulator import Simulator


def build_demo_events():
    """Build the compact bug-report scenario used by ``python -m``."""
    return [
        Spawn(pidfd=3, pid=100, start_time=1000),
        Exit(pid=100, start_time=1000, exit_status=0),
        WaitidByPidfd(pidfd=3),
        Spawn(pidfd=4, pid=100, start_time=2000),
        SendSignal(pid=100, sig=0, intended_start_time=1000),
        Exit(pid=100, start_time=2000, exit_status=1),
        WaitidByPid(pid=100, intended_start_time=1000),
        Spawn(pidfd=5, pid=200, start_time=3000),
        Exit(pid=200, start_time=3000, exit_status=0),
        Spawn(pidfd=6, pid=300, start_time=4000),
        Exit(pid=300, start_time=4000, exit_status=0),
        CloseFd(pidfd=6),
    ]


def format_report(report) -> str:
    lines = ["== fd states =="]
    for fd in report.fd_reports:
        lines.append(
            "  pidfd={pidfd} record={record_id} pid={pid} start={start} "
            "gen={generation} fd={fd_state} -> {reclaimable}".format(
                pidfd=fd.pidfd,
                record_id=fd.record_id,
                pid=fd.pid,
                start=fd.start_time,
                generation=fd.generation,
                fd_state=fd.fd_state.value,
                reclaimable=fd.reclaimable.value,
            )
        )

    lines.append("== erroneous reaps ==")
    if not report.erroneous_reaps:
        lines.append("  (none)")
    for bad in report.erroneous_reaps:
        lines.append(
            "  t{at}: {kind}: pid={pid} intended_start={intended} "
            "actual_start={actual} gen={gen}".format(
                at=bad.at,
                kind=bad.kind,
                pid=bad.pid,
                intended=bad.intended_start_time,
                actual=bad.actual_start_time,
                gen=bad.actual_generation,
            )
        )

    lines.append("== misdirected signals ==")
    if not report.misdirected_signals:
        lines.append("  (none)")
    for signal in report.misdirected_signals:
        lines.append(
            "  t{at}: sig={sig} pid={pid} intended_start={intended} "
            "actual_start={actual} gen={gen}".format(
                at=signal.at,
                sig=signal.sig,
                pid=signal.pid,
                intended=signal.intended_start_time,
                actual=signal.actual_start_time,
                gen=signal.actual_generation,
            )
        )

    lines.append("== leaked fds == {}".format(report.leaked_fds))
    lines.append("== orphaned pids == {}".format(report.orphaned_pids))

    lines.append("== errors ==")
    if not report.errors:
        lines.append("  (none)")
    for error in report.errors:
        lines.append("  {}".format(error))

    lines.append("== recovery order ==")
    if not report.recovery_order:
        lines.append("  (no recovery action required)")
    for step in report.recovery_order:
        lines.append(
            "  {order}. {action} pidfd={pidfd} pid={pid} start={start} "
            "gen={gen} ({reason})".format(
                order=step.order,
                action=step.action,
                pidfd=step.pidfd,
                pid=step.pid,
                start=step.start_time,
                gen=step.generation,
                reason=step.reason,
            )
        )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay the pidfd/PID-reuse state validator demo."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the analysis report as JSON instead of human text",
    )
    args = parser.parse_args(argv)

    report = Simulator().run(build_demo_events()).analyze()
    if args.json:
        json.dump(report.to_dict(), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        print(format_report(report))
    return 0
