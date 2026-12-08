"""Immutable-style analysis output dataclasses."""

import dataclasses
from functools import cached_property
from typing import List, Optional

from .model import FdState, ReclaimableState, ReclaimVerdict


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
    stale: bool = False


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
class WrongProcessBinding:
    """A pidfd number was reused while a stale handle event was still in flight.

    The event carried the descriptor number that used to identify one
    instance but now identifies a different, freshly opened one.  Acting on
    it would bind the old pidfd's lifecycle to the new process.
    """

    at: int
    event: str
    pidfd: int
    stale_record_id: int
    stale_pid: int
    stale_start_time: int
    current_record_id: int
    current_pid: int
    current_start_time: int


@dataclasses.dataclass
class InstanceVerdict:
    """The one reclaim verdict recorded for a unique process instance."""

    pid: int
    start_time: int
    generation: int
    verdict: ReclaimVerdict
    reclaim_via: Optional[str]
    reaped_at: Optional[int] = None
    _record_entries: Optional[list] = dataclasses.field(
        default=None, repr=False, compare=False
    )

    @cached_property
    def fd_record_ids(self) -> List[int]:
        """Record ids bound to the instance, projected lazily on access."""
        entries = self._record_entries or []
        return [entry.record_id for entry in entries]


@dataclasses.dataclass
class ViolationSummary:
    """Counts of the failures the supervisor must keep at zero."""

    wrong_process_bindings: int = 0
    erroneous_reaps: int = 0
    fd_leaks: int = 0

    @property
    def total(self) -> int:
        return (
            self.wrong_process_bindings
            + self.erroneous_reaps
            + self.fd_leaks
        )

    def to_dict(self):
        return {
            "wrong_process_bindings": self.wrong_process_bindings,
            "erroneous_reaps": self.erroneous_reaps,
            "fd_leaks": self.fd_leaks,
            "total": self.total,
        }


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
    wrong_process_bindings: List[WrongProcessBinding] = dataclasses.field(
        default_factory=list
    )
    leaked_fds: List[int] = dataclasses.field(default_factory=list)
    orphaned_pids: List[int] = dataclasses.field(default_factory=list)
    errors: List[str] = dataclasses.field(default_factory=list)
    recovery_order: List[RecoveryStep] = dataclasses.field(default_factory=list)
    instance_verdicts: List[InstanceVerdict] = dataclasses.field(
        default_factory=list
    )
    violations: ViolationSummary = dataclasses.field(
        default_factory=ViolationSummary
    )
    instances: int = 0
    events_replayed: int = 0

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
                    "stale": item.stale,
                    "exit_status": item.exit_status,
                    "exit_signal": item.exit_signal,
                    "exited_at": item.exited_at,
                    "reaped_at": item.reaped_at,
                }
                for item in self.fd_reports
            ],
            "erroneous_reaps": [dataclasses.asdict(item) for item in self.erroneous_reaps],
            "wrong_process_bindings": [
                dataclasses.asdict(item) for item in self.wrong_process_bindings
            ],
            "misdirected_signals": [
                dataclasses.asdict(item) for item in self.misdirected_signals
            ],
            "leaked_fds": list(self.leaked_fds),
            "orphaned_pids": list(self.orphaned_pids),
            "errors": list(self.errors),
            "instances": self.instances,
            "events_replayed": self.events_replayed,
            "violations": self.violations.to_dict(),
            "instance_verdicts": [
                {
                    "pid": item.pid,
                    "start_time": item.start_time,
                    "generation": item.generation,
                    "verdict": enum_value(item.verdict),
                    "reclaim_via": item.reclaim_via,
                    "reaped_at": item.reaped_at,
                    "fd_record_ids": list(item.fd_record_ids),
                }
                for item in self.instance_verdicts
            ],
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
