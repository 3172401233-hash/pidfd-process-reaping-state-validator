"""Internal process and file-descriptor state models."""

import dataclasses
import enum
from typing import Optional, Tuple


class ProcessState(enum.Enum):
    """Lifecycle state of one unique process instance."""

    RUNNING = "running"
    ZOMBIE = "zombie"
    REAPED = "reaped"


class FdState(enum.Enum):
    """Lifecycle state of one pidfd number/record."""

    OPEN = "open"
    CLOSED = "closed"


class ReclaimableState(enum.Enum):
    """Final per-pidfd classification used by the analysis report."""

    LIVE = "live"
    RECLAIMABLE = "reclaimable"
    ORPHANED = "orphaned"
    LEAKED = "leaked"
    RECLAIMED = "reclaimed"


@dataclasses.dataclass
class ProcessInstance:
    """A unique process instance identified by ``(pid, start_time)``."""

    pid: int
    start_time: int
    generation: int
    state: ProcessState = ProcessState.RUNNING
    exit_status: Optional[int] = None
    exit_signal: Optional[int] = None
    exited_at: Optional[int] = None
    reaped_at: Optional[int] = None

    @property
    def key(self) -> Tuple[int, int]:
        return self.pid, self.start_time

    def label(self) -> str:
        return "pid={} start_time={} generation={}".format(
            self.pid, self.start_time, self.generation
        )


@dataclasses.dataclass
class FdEntry:
    """One pidfd record bound to a concrete process instance.

    ``record_id`` distinguishes repeated uses of the same numeric fd after it
    has been closed.  ``pidfd`` remains the descriptor number seen in events.
    """

    pidfd: int
    process_key: Tuple[int, int]
    record_id: int = 0
    state: FdState = FdState.OPEN
    reaped: bool = False
    opened_at: int = 0
    closed_at: Optional[int] = None
