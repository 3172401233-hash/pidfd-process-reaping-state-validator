"""Deterministic replay and analysis for pidfd/PID-reuse scenarios.

The simulator models only the identity and lifecycle facts needed by the bug
class:

* a pidfd record is bound to one ``(pid, start_time)`` process instance;
* a numeric PID remains occupied while its instance is running or zombie and
  is released when that instance is reaped;
* a reused PID creates a new generation;
* bare-PID waitid/signal resolve to the current PID holder and can therefore
  target a different instance after reuse.
"""

from typing import Dict, Iterable, List, Optional, Tuple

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


REAP_VIA_PIDFD = "reap_via_pidfd"
CLOSE_FD = "close_fd"
AWAIT_INIT = "await_init"

WRONG_REAP = "reaped_wrong_process"
BLOCK_ON_REUSED_PID = "would_block_on_reused_pid"


class Simulator:
    """Replay an event sequence and build an :class:`AnalysisReport`."""

    def __init__(self) -> None:
        self.clock = 0
        self.processes = {}  # type: Dict[Tuple[int, int], ProcessInstance]
        self.pid_holder = {}  # type: Dict[int, Tuple[int, int]]
        self.fds = {}  # type: Dict[int, FdEntry]
        self.fd_records = []  # type: List[FdEntry]
        self.erroneous_reaps = []  # type: List[ErroneousReap]
        self.misdirected_signals = []  # type: List[MisdirectedSignal]
        self.errors = []  # type: List[str]
        self._record_sequence = 0

    def apply(self, event: Event) -> None:
        """Apply one event, advancing the deterministic logical clock."""
        self.clock += 1

        if isinstance(event, Spawn):
            self._spawn(event.pidfd, event.pid, event.start_time)
        elif isinstance(event, Exit):
            self._exit(event)
        elif isinstance(event, WaitidByPid):
            self._waitid_by_pid(event)
        elif isinstance(event, WaitidByPidfd):
            self._waitid_by_pidfd(event)
        elif isinstance(event, SendSignal):
            self._signal(event)
        elif isinstance(event, Restart):
            self._close_fd(event.old_pidfd)
            self._spawn(event.new_pidfd, event.new_pid, event.new_start_time)
        elif isinstance(event, CloseFd):
            self._close_fd(event.pidfd)
        else:
            raise TypeError("unsupported event type: {!r}".format(type(event)))

    def run(self, events: Iterable[Event]) -> "Simulator":
        """Replay all events in sequence and return this simulator."""
        for event in events:
            self.apply(event)
        return self

    def analyze(self) -> AnalysisReport:
        """Classify every fd record and derive errors and recovery steps."""
        report = AnalysisReport(
            erroneous_reaps=list(self.erroneous_reaps),
            misdirected_signals=list(self.misdirected_signals),
            errors=list(self.errors),
        )

        reclaimable = []  # type: List[Tuple[Tuple[int, int, int], FdEntry, ProcessInstance]]
        leaked = []  # type: List[Tuple[Tuple[int, int, int], FdEntry, ProcessInstance]]
        orphaned = []  # type: List[Tuple[Tuple[int, int, int], ProcessInstance]]

        ordered_records = sorted(
            self.fd_records,
            key=lambda entry: (entry.pidfd, entry.opened_at, entry.record_id),
        )
        for entry in ordered_records:
            proc = self.processes[entry.process_key]
            state = self._classify(entry, proc)
            report.fd_reports.append(
                FdReport(
                    pidfd=entry.pidfd,
                    pid=proc.pid,
                    start_time=proc.start_time,
                    generation=proc.generation,
                    fd_state=entry.state,
                    reclaimable=state,
                    record_id=entry.record_id,
                    exit_status=proc.exit_status,
                    exit_signal=proc.exit_signal,
                    exited_at=proc.exited_at,
                    reaped_at=proc.reaped_at,
                )
            )

            if state is ReclaimableState.RECLAIMABLE:
                sort_key = (proc.exited_at or 0, proc.pid, entry.pidfd)
                reclaimable.append((sort_key, entry, proc))
            elif state is ReclaimableState.LEAKED:
                sort_key = (entry.pidfd, entry.opened_at, entry.record_id)
                leaked.append((sort_key, entry, proc))
            elif state is ReclaimableState.ORPHANED:
                sort_key = (proc.exited_at or 0, proc.pid, proc.start_time)
                orphaned.append((sort_key, proc))

        report.leaked_fds = [entry.pidfd for _, entry, _ in sorted(leaked, key=lambda item: item[0])]
        report.orphaned_pids = [proc.pid for _, proc in sorted(orphaned, key=lambda item: item[0])]
        report.recovery_order = self._build_recovery_order(
            sorted(reclaimable, key=lambda item: item[0]),
            sorted(leaked, key=lambda item: item[0]),
            sorted(orphaned, key=lambda item: item[0]),
        )
        return report

    @staticmethod
    def _classify(entry: FdEntry, proc: ProcessInstance) -> ReclaimableState:
        if proc.state is ProcessState.RUNNING:
            return ReclaimableState.LIVE
        if proc.state is ProcessState.ZOMBIE:
            if entry.state is FdState.OPEN:
                return ReclaimableState.RECLAIMABLE
            return ReclaimableState.ORPHANED
        if entry.state is FdState.OPEN:
            return ReclaimableState.LEAKED
        return ReclaimableState.RECLAIMED

    @staticmethod
    def _build_recovery_order(
        reclaimable: List[Tuple[Tuple[int, int, int], FdEntry, ProcessInstance]],
        leaked: List[Tuple[Tuple[int, int, int], FdEntry, ProcessInstance]],
        orphaned: List[Tuple[Tuple[int, int, int], ProcessInstance]],
    ) -> List[RecoveryStep]:
        steps = []  # type: List[RecoveryStep]

        def add(action: str, pidfd: Optional[int], proc: ProcessInstance, reason: str) -> None:
            steps.append(
                RecoveryStep(
                    order=len(steps) + 1,
                    action=action,
                    pidfd=pidfd,
                    pid=proc.pid,
                    start_time=proc.start_time,
                    generation=proc.generation,
                    reason=reason,
                )
            )

        # A pidfd pins the exact instance, so reap oldest zombies first and
        # close each descriptor only after its status has been collected.
        for _, entry, proc in reclaimable:
            add(
                REAP_VIA_PIDFD,
                entry.pidfd,
                proc,
                "zombie with an open pidfd; pidfd identifies the exact instance",
            )
            add(
                CLOSE_FD,
                entry.pidfd,
                proc,
                "pidfd is no longer needed after the successful waitid",
            )

        # These processes are already reaped, but their pidfd records remain open.
        for _, entry, proc in leaked:
            add(
                CLOSE_FD,
                entry.pidfd,
                proc,
                "process is already reaped; the open pidfd is a descriptor leak",
            )

        # Closing the tracking fd before reap removes the safe handle.  In the
        # modeled supervisor/init environment the zombie is handled by init.
        for _, proc in orphaned:
            add(
                AWAIT_INIT,
                None,
                proc,
                "pidfd was closed before reap; zombie is untracked and awaits init/subreaper",
            )

        return steps

    def _spawn(self, pidfd: int, pid: int, start_time: int) -> None:
        current_fd = self.fds.get(pidfd)
        if current_fd is not None and current_fd.state is FdState.OPEN:
            self.errors.append(
                "t{}: spawn: pidfd {} is already open".format(self.clock, pidfd)
            )
            return

        holder_key = self.pid_holder.get(pid)
        if holder_key is not None:
            holder = self.processes[holder_key]
            self.errors.append(
                "t{}: spawn: pid {} still held by {} (invalid reuse; "
                "wait until the zombie is reaped)".format(
                    self.clock, pid, holder.label()
                )
            )
            return

        process_key = (pid, start_time)
        if process_key in self.processes:
            previous = self.processes[process_key]
            self.errors.append(
                "t{}: spawn: duplicate process identity {}".format(
                    self.clock, previous.label()
                )
            )
            return

        generation = sum(1 for proc in self.processes.values() if proc.pid == pid)
        proc = ProcessInstance(
            pid=pid,
            start_time=start_time,
            generation=generation,
        )
        self.processes[process_key] = proc
        self.pid_holder[pid] = process_key

        self._record_sequence += 1
        entry = FdEntry(
            pidfd=pidfd,
            process_key=process_key,
            record_id=self._record_sequence,
            opened_at=self.clock,
        )
        self.fd_records.append(entry)
        self.fds[pidfd] = entry

    def _exit(self, event: Exit) -> None:
        proc = self.processes.get((event.pid, event.start_time))
        if proc is None:
            self.errors.append(
                "t{}: exit: unknown process instance pid={} start_time={}".format(
                    self.clock, event.pid, event.start_time
                )
            )
            return
        if proc.state is ProcessState.REAPED:
            self.errors.append(
                "t{}: exit: {} was already reaped".format(self.clock, proc.label())
            )
            return
        if proc.state is ProcessState.ZOMBIE:
            self.errors.append(
                "t{}: exit: {} already exited".format(self.clock, proc.label())
            )
            return

        proc.state = ProcessState.ZOMBIE
        proc.exit_status = event.exit_status
        proc.exit_signal = event.exit_signal
        proc.exited_at = self.clock

    def _reap(self, proc: ProcessInstance) -> None:
        proc.state = ProcessState.REAPED
        proc.reaped_at = self.clock
        if self.pid_holder.get(proc.pid) == proc.key:
            del self.pid_holder[proc.pid]
        for entry in self.fd_records:
            if entry.process_key == proc.key:
                entry.reaped = True

    @staticmethod
    def _identity_mismatch(
        intended_start_time: Optional[int], proc: ProcessInstance
    ) -> bool:
        if intended_start_time is None:
            # A bare PID without a start-time token cannot prove which
            # generation was intended.  After any reuse, flag the ambiguity.
            return proc.generation > 0
        return intended_start_time != proc.start_time

    def _waitid_by_pid(self, event: WaitidByPid) -> None:
        process_key = self.pid_holder.get(event.pid)
        if process_key is None:
            self.errors.append(
                "t{}: waitid(P_PID, {}): no current child holder (ESRCH/ECHILD); "
                "the PID was never spawned in this replay or its instance was "
                "already reaped".format(self.clock, event.pid)
            )
            return

        proc = self.processes[process_key]
        mismatch = self._identity_mismatch(event.intended_start_time, proc)

        if proc.state is ProcessState.RUNNING:
            if mismatch:
                self.erroneous_reaps.append(
                    ErroneousReap(
                        at=self.clock,
                        pid=event.pid,
                        intended_start_time=event.intended_start_time,
                        actual_pid=proc.pid,
                        actual_start_time=proc.start_time,
                        actual_generation=proc.generation,
                        kind=BLOCK_ON_REUSED_PID,
                    )
                )
            return

        # A zombie is available to waitid; the bare PID resolves to the
        # current holder, so this reap consumes the wrong generation when
        # the caller's start-time token is stale.
        self._reap(proc)
        if mismatch:
            self.erroneous_reaps.append(
                ErroneousReap(
                    at=self.clock,
                    pid=event.pid,
                    intended_start_time=event.intended_start_time,
                    actual_pid=proc.pid,
                    actual_start_time=proc.start_time,
                    actual_generation=proc.generation,
                    kind=WRONG_REAP,
                )
            )

    def _waitid_by_pidfd(self, event: WaitidByPidfd) -> None:
        entry = self.fds.get(event.pidfd)
        if entry is None or entry.state is FdState.CLOSED:
            self.errors.append(
                "t{}: waitid(pidfd {}): descriptor is not open (EBADF)".format(
                    self.clock, event.pidfd
                )
            )
            return

        proc = self.processes[entry.process_key]
        if proc.state is ProcessState.RUNNING:
            # A blocking wait would wait for Exit; the event itself changes no
            # state in this deterministic replay.
            return
        if proc.state is ProcessState.REAPED:
            self.errors.append(
                "t{}: waitid(pidfd {}): {} already reaped (ECHILD)".format(
                    self.clock, event.pidfd, proc.label()
                )
            )
            return

        self._reap(proc)

    def _signal(self, event: SendSignal) -> None:
        process_key = self.pid_holder.get(event.pid)
        if process_key is None:
            self.errors.append(
                "t{}: kill(pid={}, sig={}): no current PID holder (ESRCH)".format(
                    self.clock, event.pid, event.sig
                )
            )
            return

        proc = self.processes[process_key]
        if self._identity_mismatch(event.intended_start_time, proc):
            self.misdirected_signals.append(
                MisdirectedSignal(
                    at=self.clock,
                    pid=event.pid,
                    sig=event.sig,
                    intended_start_time=event.intended_start_time,
                    actual_start_time=proc.start_time,
                    actual_generation=proc.generation,
                )
            )

    def _close_fd(self, pidfd: int) -> None:
        entry = self.fds.get(pidfd)
        if entry is None or entry.state is FdState.CLOSED:
            self.errors.append(
                "t{}: close(pidfd {}): descriptor is not open (EBADF)".format(
                    self.clock, pidfd
                )
            )
            return
        entry.state = FdState.CLOSED
        entry.closed_at = self.clock


def analyze_events(events: Iterable[Event]) -> AnalysisReport:
    """Convenience entry point: replay ``events`` and return its report."""
    return Simulator().run(events).analyze()
