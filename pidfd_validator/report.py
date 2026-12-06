"""Immutable-style analysis output dataclasses."""

import dataclasses
from typing import List, Optional

from .model import FdState, ReclaimableState


@dataclasses.dataclass
class FdReport:
    """The unique process and reclaimability classification for one fd."""

    pidfd: int
    pid: int
    start_time: int
    generation: int
    fd_state: FdState
    reclaimable: ReclaimableState
    record_id: int = 0
    exit_status: Optional[int] = None
    exit_signal: Optional[int] = None
    exited_at: Optional[int] = None
    reaped_at: Optional[int] = None


@dataclasses.dataclass
class ErroneousReap:
    """A bare-PID waitid that targeted the wrong instance or could block."""

    at: int
    pid: int
    intended_start_time: Optional[int]
    actual_pid: int
    actual_start_time: int
    actual_generation: int
    kind: str


@dataclasses.dataclass
class MisdirectedSignal:
    """A signal sent through a reused PID to an unintended instance."""

    at: int
    pid: int
    sig: int
    intended_start_time: Optional[int]
    actual_start_time: int
    actual_generation: int


@dataclasses.dataclass
class RecoveryStep:
    """One deterministic action in the recommended recovery sequence."""

    order: int
    action: str
    pidfd: Optional[int]
    pid: int
    start_time: int
    reason: str
    generation: int = 0


@dataclasses.dataclass
class AnalysisReport:
    fd_reports: List[FdReport] = dataclasses.field(default_factory=list)
    erroneous_reaps: List[ErroneousReap] = dataclasses.field(default_factory=list)
    misdirected_signals: List[MisdirectedSignal] = dataclasses.field(
        default_factory=list
    )
    leaked_fds: List[int] = dataclasses.field(default_factory=list)
    orphaned_pids: List[int] = dataclasses.field(default_factory=list)
    errors: List[str] = dataclasses.field(default_factory=list)
    recovery_order: List[RecoveryStep] = dataclasses.field(default_factory=list)

    def to_dict(self):
        """Return a JSON-friendly representation for CLI/tooling use."""

        def enum_value(value):
            return value.value if hasattr(value, "value") else value

        return {
            "fd_reports": [
                {
                    "pidfd": item.pidfd,
                    "record_id": item.record_id,
                    "pid": item.pid,
                    "start_time": item.start_time,
                    "generation": item.generation,
                    "fd_state": enum_value(item.fd_state),
                    "reclaimable": enum_value(item.reclaimable),
                    "exit_status": item.exit_status,
                    "exit_signal": item.exit_signal,
                    "exited_at": item.exited_at,
                    "reaped_at": item.reaped_at,
                }
                for item in self.fd_reports
            ],
            "erroneous_reaps": [dataclasses.asdict(item) for item in self.erroneous_reaps],
            "misdirected_signals": [
                dataclasses.asdict(item) for item in self.misdirected_signals
            ],
            "leaked_fds": list(self.leaked_fds),
            "orphaned_pids": list(self.orphaned_pids),
            "errors": list(self.errors),
            "recovery_order": [
                {
                    "order": step.order,
                    "action": step.action,
                    "pidfd": step.pidfd,
                    "pid": step.pid,
                    "start_time": step.start_time,
                    "generation": step.generation,
                    "reason": step.reason,
                }
                for step in self.recovery_order
            ],
        }
