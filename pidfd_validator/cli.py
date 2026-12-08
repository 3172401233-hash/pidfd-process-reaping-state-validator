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
from .loader import events_from_text, load_events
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

    lines.append("== wrong process bindings ==")
    if not report.wrong_process_bindings:
        lines.append("  (none)")
    for binding in report.wrong_process_bindings:
        lines.append(
            "  t{at}: {event}: pidfd={pidfd} stale pid={spid} start={sstart} "
            "-> current pid={cpid} start={cstart}".format(
                at=binding.at,
                event=binding.event,
                pidfd=binding.pidfd,
                spid=binding.stale_pid,
                sstart=binding.stale_start_time,
                cpid=binding.current_pid,
                cstart=binding.current_start_time,
            )
        )

    lines.append("== leaked fds == {}".format(report.leaked_fds))
    lines.append("== orphaned pids == {}".format(report.orphaned_pids))

    lines.append(
        "== violations == bindings={b} erroneous_reaps={r} fd_leaks={l} "
        "total={t} (instances={i})".format(
            b=report.violations.wrong_process_bindings,
            r=report.violations.erroneous_reaps,
            l=report.violations.fd_leaks,
            t=report.violations.total,
            i=report.instances,
        )
    )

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
        "--stress",
        action="store_true",
        help="run the sustained churn/restart stress and latency suite",
    )
    parser.add_argument(
        "--cycles",
        type=int,
        default=20_000,
        help="churn cycles for --stress (default: 20000)",
    )
    parser.add_argument(
        "--restarts",
        type=int,
        default=5_000,
        help="supervisor restarts for --stress (default: 5000)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the analysis report as JSON instead of human text",
    )
    parser.add_argument(
        "--input",
        "-i",
        help="read events from a JSON/JSONL file; use '-' for standard input",
    )
    args = parser.parse_args(argv)

    if args.stress:
        from .stress import format_stress_report, run_stress_suite

        result = run_stress_suite(
            cycles=args.cycles, restarts=args.restarts
        )
        if args.json:
            json.dump(result, sys.stdout, indent=2, sort_keys=True)
            sys.stdout.write("\n")
        else:
            print(format_stress_report(result))
        return 0

    if args.input:
        if args.input == "-":
            events = events_from_text(sys.stdin.read())
        else:
            events = load_events(args.input)
        report = Simulator().run(events).analyze()
    else:
        report = Simulator().run(build_demo_events()).analyze()

    if args.json:
        json.dump(report.to_dict(), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        print(format_report(report))
    return 0
