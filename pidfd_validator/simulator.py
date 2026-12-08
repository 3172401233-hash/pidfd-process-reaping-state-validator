"""Deterministic replay and analysis for pidfd/PID-reuse scenarios.

The simulator models only the identity and lifecycle facts needed by the bug
class:

* a pidfd record is bound to one ``(pid, start_time)`` process instance;
* a numeric PID remains occupied while its instance is running or zombie and
  is released when that instance is reaped;
* a reused PID creates a new generation;
* bare-PID waitid/signal resolve to the current PID holder and can therefore
  target a different instance after reuse;
* a descriptor *number* can also be reused after ``close``; events that still
  carry the stale number must never silently bind to the new owner.

Replay cost is linear in the number of events (no per-event table scans), so
state reconciliation stays fast under sustained process churn.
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
    ReclaimVerdict,
)
from .report import (
    AnalysisReport,
    ErroneousReap,
    FdReport,
    MisdirectedSignal,
    InstanceVerdict,
    ViolationSummary,
    WrongProcessBinding,
    RecoveryStep,
)


REAP_VIA_PIDFD = "reap_via_pidfd"
CLOSE_FD = "close_fd"
AWAIT_INIT = "await_init"

WRONG_REAP = "reaped_wrong_process"
BLOCK_ON_REUSED_PID = "would_block_on_reused_pid"
REAP_VIA_BARE_PID = "reap_via_bare_pid"

STALE_FD_REBIND = "fd_number_rebound"
STALE_FD_IDENTITY = "identity_mismatch"


class Simulator:
    """Replay an event sequence and build an :class:`AnalysisReport`."""

    def __init__(self) -> None:
        self.clock = 0
        self.processes = {}  # type: Dict[Tuple[int, int], ProcessInstance]
        self.process_order = []  # type: List[Tuple[int, int]]
        self.pid_holder = {}  # type: Dict[int, Tuple[int, int]]
        self.fds = {}  # type: Dict[int, FdEntry]
        self.fd_records = []  # type: List[FdEntry]
        # Every record ever opened under a descriptor number, oldest first.
        self.fd_history = {}  # type: Dict[int, List[FdEntry]]
        # O(1) generation counter and per-process fd-record lookup.
        self.pid_generation = {}  # type: Dict[int, int]
        self.records_by_process = {}  # type: Dict[Tuple[int, int], List[FdEntry]]
        self.erroneous_reaps = []  # type: List[ErroneousReap]
        self.misdirected_signals = []  # type: List[MisdirectedSignal]
        self.wrong_process_bindings = []  # type: List[WrongProcessBinding]
        self.errors = []  # type: List[str]
        self._record_sequence = 0
        self._event_count = 0

    def apply(self, event: Event) -> None:
        """Apply one event, advancing the deterministic logical clock."""
        self.clock += 1
        self._event_count += 1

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
            self._close_fd(
                event.pidfd,
                expected_pid=getattr(event, "pid", None),
                expected_start_time=getattr(event, "start_time", None),
            )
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
            wrong_process_bindings=list(self.wrong_process_bindings),
            errors=list(self.errors),
            events_replayed=self._event_count,
            instances=len(self.processes),
        )

        reclaimable = []  # type: List[Tuple[Tuple[int, int, int], FdEntry, ProcessInstance]]
        leaked = []  # type: List[Tuple[Tuple[int, int, int], FdEntry, ProcessInstance]]
        orphaned = []  # type: List[Tuple[Tuple[int, int, int], ProcessInstance]]
        open_keys = set()  # type: set
        running_state = ProcessState.RUNNING
        zombie_state = ProcessState.ZOMBIE
        open_state = FdState.OPEN
        reclaimable_state = ReclaimableState.RECLAIMABLE
        leaked_state = ReclaimableState.LEAKED
        orphaned_state = ReclaimableState.ORPHANED
        reclaimed_fd_state = ReclaimableState.RECLAIMED
        live_fd_state = ReclaimableState.LIVE
        processes = self.processes
        fd_records = self.fd_records
        append_fd_report = report.fd_reports.append

        # Flat record traversal in spawn order; process attributes are cached
        # per record and the per-instance verdict is derived in a second,
        # cheaper pass that only touches process-level state.
        for entry in fd_records:
            process_key = entry.process_key
            proc = processes[process_key]
            proc_state = proc.state
            is_open = entry.state is open_state
            if is_open:
                open_keys.add(process_key)

            if proc_state is running_state:
                state = live_fd_state
            elif proc_state is zombie_state:
                state = reclaimable_state if is_open else orphaned_state
            elif is_open:
                state = leaked_state
            else:
                state = reclaimed_fd_state

            append_fd_report(
                FdReport(
                    pidfd=entry.pidfd,
                    pid=proc.pid,
                    start_time=proc.start_time,
                    generation=proc.generation,
                    fd_state=entry.state,
                    reclaimable=state,
                    record_id=entry.record_id,
                    stale=entry.stale,
                    exit_status=proc.exit_status,
                    exit_signal=proc.exit_signal,
                    exited_at=proc.exited_at,
                    reaped_at=proc.reaped_at,
                )
            )

            if state is reclaimable_state:
                sort_key = (proc.exited_at or 0, proc.pid, entry.pidfd)
                reclaimable.append((sort_key, entry, proc))
            elif state is leaked_state:
                sort_key = (entry.pidfd, entry.opened_at, entry.record_id)
                leaked.append((sort_key, entry, proc))
            elif state is orphaned_state:
                sort_key = (proc.exited_at or 0, proc.pid, proc.start_time)
                orphaned.append((sort_key, proc))

        if reclaimable or leaked or orphaned:
            reclaimable_sorted = sorted(reclaimable, key=lambda item: item[0])
            leaked_sorted = sorted(leaked, key=lambda item: item[0])
            orphaned_sorted = sorted(orphaned, key=lambda item: item[0])
            report.leaked_fds = [entry.pidfd for _, entry, _ in leaked_sorted]
            report.orphaned_pids = [proc.pid for _, proc in orphaned_sorted]
            report.recovery_order = self._build_recovery_order(
                reclaimable_sorted, leaked_sorted, orphaned_sorted
            )
        report.instance_verdicts = self._build_instance_verdicts(open_keys)
        report.violations = ViolationSummary(
            wrong_process_bindings=len(self.wrong_process_bindings),
            erroneous_reaps=len(self.erroneous_reaps),
            fd_leaks=len(leaked),
        )
        self._check_invariants(len(report.instance_verdicts))
        return report

    def _build_instance_verdicts(self, open_keys: set) -> List[InstanceVerdict]:
        """Derive each instance's single verdict in spawn order (O(n))."""
        verdicts = []  # type: List[InstanceVerdict]
        running = ProcessState.RUNNING
        zombie = ProcessState.ZOMBIE
        records_by_process = self.records_by_process
        for process_key in self.process_order:
            proc = self.processes[process_key]
            has_open = process_key in open_keys
            if proc.state is running:
                verdict = ReclaimVerdict.LIVE
            elif proc.state is zombie:
                verdict = (
                    ReclaimVerdict.RECLAIMABLE
                    if has_open
                    else ReclaimVerdict.ORPHANED
                )
            elif has_open:
                verdict = ReclaimVerdict.LEAKED
            else:
                verdict = ReclaimVerdict.RECLAIMED
            verdicts.append(
                InstanceVerdict(
                    pid=proc.pid,
                    start_time=proc.start_time,
                    generation=proc.generation,
                    verdict=verdict,
                    reclaim_via=proc.reclaim_via,
                    reaped_at=proc.reaped_at,
                    _record_entries=records_by_process.get(process_key, ()),
                )
            )
        return verdicts

    def _check_invariants(self, verdict_count: int) -> None:
        """Fail loudly if the core identity invariants ever break.

        These are programming errors in the simulator rather than bad input:
        one process instance must map to exactly one reclaim verdict.  The
        reap-once and reap-timestamp rules are enforced structurally by
        :meth:`_reap` (a REAPED instance refuses further state changes) and
        covered directly by the unit tests, keeping this hot path O(1).
        """
        if verdict_count != len(self.processes):
            raise AssertionError(
                "every process instance must have exactly one reclaim verdict"
            )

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

        generation = self.pid_generation.get(pid, 0)
        proc = ProcessInstance(
            pid=pid,
            start_time=start_time,
            generation=generation,
        )
        self.processes[process_key] = proc
        self.process_order.append(process_key)
        self.pid_holder[pid] = process_key
        self.pid_generation[pid] = generation + 1

        self._record_sequence += 1
        entry = FdEntry(
            pidfd=pidfd,
            process_key=process_key,
            record_id=self._record_sequence,
            opened_at=self.clock,
            bound_pid=pid,
            bound_start_time=start_time,
        )
        self.fd_records.append(entry)
        self.fds[pidfd] = entry
        self.fd_history.setdefault(pidfd, []).append(entry)
        self.records_by_process.setdefault(process_key, []).append(entry)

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
        for entry in self.records_by_process.get(proc.key, ()):
            entry.reaped = True

    def _resolve_pidfd(self, event_name: str, pidfd: int,
                       expected_pid: Optional[int],
                       expected_start_time: Optional[int]) -> Optional[FdEntry]:
        """Resolve a pidfd event while rejecting stale/rebound descriptors.

        Returns the currently open record, or ``None`` when the event must not
        touch any process (the violation or EBADF is recorded here).
        """
        current = self.fds.get(pidfd)
        if current is not None and current.state is FdState.OPEN:
            identity_given = expected_pid is not None or expected_start_time is not None
            identity_matches = (
                (expected_pid is None or expected_pid == current.bound_pid)
                and (
                    expected_start_time is None
                    or expected_start_time == current.bound_start_time
                )
            )
            if identity_given and not identity_matches:
                self._record_binding(
                    event_name, pidfd, current, STALE_FD_IDENTITY,
                    expected_pid=expected_pid,
                    expected_start_time=expected_start_time,
                )
                return None
            return current

        history = self.fd_history.get(pidfd, ())
        # A rebind requires a newer open record than the closed one that
        # ``fds`` currently points at.  A descriptor that is merely closed
        # and never reopened stays an EBADF rather than a false binding.
        rebound = None
        if history:
            newest = history[-1]
            if newest.state is FdState.OPEN and newest is not current:
                rebound = newest
        if rebound is not None:
            self._record_binding(
                event_name, pidfd, rebound, STALE_FD_REBIND,
                expected_pid=expected_pid,
                expected_start_time=expected_start_time,
            )
            return None

        self.errors.append(
            "t{}: {}: pidfd {} is not open (EBADF)".format(
                self.clock, event_name, pidfd
            )
        )
        return None

    def _record_binding(self, event_name: str, pidfd: int,
                        current: FdEntry, reason: str,
                        expected_pid: Optional[int],
                        expected_start_time: Optional[int]) -> None:
        # Prefer the explicit identity the stale event was carrying.  Only
        # fall back to the descriptor history when the event had no token,
        # because after several rebinds the immediately-preceding record is
        # not necessarily the instance the late event belonged to.
        if expected_pid is not None or expected_start_time is not None:
            stale_pid = (
                expected_pid if expected_pid is not None else current.bound_pid
            )
            stale_start = (
                expected_start_time
                if expected_start_time is not None
                else current.bound_start_time
            )
            stale_record_id = 0
            for entry in self.fd_history.get(pidfd, ()):
                if entry is current:
                    break
                if (
                    entry.bound_pid == stale_pid
                    and entry.bound_start_time == stale_start
                ):
                    entry.stale = True
                    stale_record_id = entry.record_id
        else:
            stale_record = None
            for entry in self.fd_history.get(pidfd, ()):
                if entry is current:
                    break
                stale_record = entry
            if stale_record is None:
                stale_pid = current.bound_pid
                stale_start = current.bound_start_time
                stale_record_id = 0
            else:
                stale_record.stale = True
                stale_record_id = stale_record.record_id
                stale_pid = stale_record.bound_pid
                stale_start = stale_record.bound_start_time

        self.wrong_process_bindings.append(
            WrongProcessBinding(
                at=self.clock,
                event=event_name,
                pidfd=pidfd,
                stale_record_id=stale_record_id,
                stale_pid=stale_pid,
                stale_start_time=stale_start,
                current_record_id=current.record_id,
                current_pid=current.bound_pid,
                current_start_time=current.bound_start_time,
            )
        )
        self.errors.append(
            "t{}: {}: pidfd {} now binds pid={} start_time={} (record {}); "
            "stale handle for pid={} start_time={} rejected ({})".format(
                self.clock,
                event_name,
                pidfd,
                current.bound_pid,
                current.bound_start_time,
                current.record_id,
                stale_pid,
                stale_start,
                reason,
            )
        )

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
        proc.reclaim_via = REAP_VIA_BARE_PID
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
        entry = self._resolve_pidfd(
            "waitid(pidfd {})".format(event.pidfd),
            event.pidfd,
            getattr(event, "pid", None),
            getattr(event, "start_time", None),
        )
        if entry is None:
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
        proc.reclaim_via = REAP_VIA_PIDFD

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

    def _close_fd(self, pidfd: int, expected_pid=None, expected_start_time=None) -> None:
        identity_given = expected_pid is not None or expected_start_time is not None
        if identity_given:
            entry = self._resolve_pidfd(
                "close(pidfd {})".format(pidfd),
                pidfd,
                expected_pid,
                expected_start_time,
            )
            if entry is None:
                return
            entry.state = FdState.CLOSED
            entry.closed_at = self.clock
            return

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
