"""Pure deterministic validator for pidfd and PID-reuse reaping.

This package never touches the operating system's process table.  It replays
caller-supplied events (spawn, exit, waitid, signal, restart and close) and
derives the unique process instance bound to each pidfd, plus the safe
recovery order for leaked or orphaned descriptors.
"""

from .events import (
    CloseFd,
    Event,
    Exit,
    Restart,
    SendSignal,
    Spawn,
    WaitidByPid,
    WaitidByPidfd,
)
from .model import (
    FdEntry,
    FdState,
    ProcessInstance,
    ProcessState,
    ReclaimableState,
)
from .report import (
    AnalysisReport,
    ErroneousReap,
    FdReport,
    MisdirectedSignal,
    RecoveryStep,
)
from .simulator import Simulator, analyze_events

__all__ = [
    "AnalysisReport",
    "CloseFd",
    "ErroneousReap",
    "Event",
    "Exit",
    "FdEntry",
    "FdReport",
    "FdState",
    "MisdirectedSignal",
    "ProcessInstance",
    "ProcessState",
    "ReclaimableState",
    "RecoveryStep",
    "Restart",
    "SendSignal",
    "Simulator",
    "Spawn",
    "WaitidByPid",
    "WaitidByPidfd",
    "analyze_events",
]

__version__ = "1.0.0"
