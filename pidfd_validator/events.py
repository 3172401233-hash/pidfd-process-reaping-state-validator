"""Input event definitions for the pidfd state validator.

All events are frozen data objects.  The simulator advances a logical clock
once per event; event ordering, rather than wall-clock timestamps, determines
the race outcome.
"""

import dataclasses
from typing import List, Optional, Union


@dataclasses.dataclass(frozen=True)
class Event:
    """Base class for every replayable simulator event."""


@dataclasses.dataclass(frozen=True)
class Spawn(Event):
    """A child was created and its parent holds ``pidfd``.

    ``(pid, start_time)`` identifies one concrete process instance.  A bare
    pid can be used again after the previous instance has been reaped.
    """

    pidfd: int
    pid: int
    start_time: int


@dataclasses.dataclass(frozen=True)
class Exit(Event):
    """The exact process instance exited and is now a zombie.

    Exactly one of ``exit_status`` and ``exit_signal`` is normally populated.
    """

    pid: int
    start_time: int
    exit_status: Optional[int] = None
    exit_signal: Optional[int] = None


@dataclasses.dataclass(frozen=True)
class WaitidByPid(Event):
    """Legacy ``waitid(P_PID, pid, ...)`` path addressed by a bare PID.

    ``intended_start_time`` is the start time of the instance the caller
    believes it is reaping.  ``None`` represents legacy code that recorded no
    identity token at all.
    """

    pid: int
    intended_start_time: Optional[int] = None


@dataclasses.dataclass(frozen=True)
class WaitidByPidfd(Event):
    """Safe ``waitid`` path addressed through an open pidfd.

    The optional ``pid``/``start_time`` identity token lets a caller state
    which instance it expects the descriptor to identify.  When the open
    descriptor has been rebound to another instance, the mismatch is reported
    as a wrong-process binding instead of silently reaping the new owner.
    """

    pidfd: int
    pid: Optional[int] = None
    start_time: Optional[int] = None


@dataclasses.dataclass(frozen=True)
class SendSignal(Event):
    """A signal sent through a bare PID (for example ``kill(pid, sig)``)."""

    pid: int
    sig: int
    intended_start_time: Optional[int] = None


@dataclasses.dataclass(frozen=True)
class Restart(Event):
    """A supervisor restarted a service.

    The old pidfd is closed and a new process instance is represented by
    ``new_pidfd``.  ``new_pid`` may equal the old numeric PID only after the
    old instance has been reaped.
    """

    old_pidfd: int
    new_pidfd: int
    new_pid: int
    new_start_time: int


@dataclasses.dataclass(frozen=True)
class CloseFd(Event):
    """The parent closed a pidfd number.

    Optional identity fields make a close verifiable: if the descriptor has
    been rebound to a different instance, a stale close must not tear down
    the new owner's handle.
    """

    pidfd: int
    pid: Optional[int] = None
    start_time: Optional[int] = None


EventSequence = List[Event]
EventInput = Union[Event, List[Event], tuple]
