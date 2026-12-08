"""Load replay events from JSON arrays, wrapper objects, or JSONL files."""

import json
from typing import Any, Dict, List, Mapping, Optional, Union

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


EventObject = Mapping[str, Any]
EventSource = Union[str, bytes, EventObject, List[Any], tuple]

_EVENT_CLASSES = {
    "Spawn": Spawn,
    "spawn": Spawn,
    "pidfd_spawn": Spawn,
    "create_process": Spawn,
    "Exit": Exit,
    "exit": Exit,
    "process_exit": Exit,
    "WaitidByPid": WaitidByPid,
    "waitid_by_pid": WaitidByPid,
    "waitid_pid": WaitidByPid,
    "WaitidByPidfd": WaitidByPidfd,
    "waitid_by_pidfd": WaitidByPidfd,
    "waitid_pidfd": WaitidByPidfd,
    "SendSignal": SendSignal,
    "send_signal": SendSignal,
    "signal": SendSignal,
    "Restart": Restart,
    "restart": Restart,
    "CloseFd": CloseFd,
    "close_fd": CloseFd,
    "close_pidfd": CloseFd,
}

_TYPE_KEYS = ("type", "event", "kind")


def _first_mapping_value(data, names, required=False, label=None):
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    if required:
        raise ValueError(
            "missing required field {} for {}".format(
                names[0], label or "event"
            )
        )
    return None


def _resolve_event_class(type_name, data):
    if type_name in _EVENT_CLASSES:
        return _EVENT_CLASSES[type_name]

    normalized = type_name.replace("-", "_")
    if normalized in _EVENT_CLASSES:
        return _EVENT_CLASSES[normalized]

    if normalized == "waitid":
        if "pidfd" in data or "fd" in data:
            return WaitidByPidfd
        return WaitidByPid

    raise ValueError("unsupported event type: {!r}".format(type_name))


def event_from_dict(data, index=None):
    """Convert one JSON-compatible event mapping into an event object."""
    if not isinstance(data, Mapping):
        raise ValueError("event must be an object at index {}".format(index))

    type_name = _first_mapping_value(data, _TYPE_KEYS, required=True, label="type")
    if not isinstance(type_name, str):
        raise ValueError("event type must be a string at index {}".format(index))

    event_class = _resolve_event_class(type_name, data)
    position = " (event #{})".format(index) if index is not None else ""

    try:
        if event_class is Spawn:
            return Spawn(
                pidfd=_first_mapping_value(data, ("pidfd", "fd"), required=True),
                pid=_first_mapping_value(data, ("pid",), required=True),
                start_time=_first_mapping_value(
                    data, ("start_time", "start"), required=True
                ),
            )

        if event_class is Exit:
            return Exit(
                pid=_first_mapping_value(data, ("pid",), required=True),
                start_time=_first_mapping_value(
                    data, ("start_time", "start"), required=True
                ),
                exit_status=_first_mapping_value(
                    data, ("exit_status", "status")
                ),
                exit_signal=_first_mapping_value(
                    data, ("exit_signal", "exit_signal_number", "signal")
                ),
            )

        if event_class is WaitidByPid:
            return WaitidByPid(
                pid=_first_mapping_value(data, ("pid",), required=True),
                intended_start_time=_first_mapping_value(
                    data,
                    (
                        "intended_start_time",
                        "intended_start",
                        "old_start_time",
                        "start_time",
                        "start",
                    ),
                ),
            )

        if event_class is WaitidByPidfd:
            return WaitidByPidfd(
                pidfd=_first_mapping_value(data, ("pidfd", "fd"), required=True),
                pid=_first_mapping_value(data, ("expected_pid", "pid")),
                start_time=_first_mapping_value(
                    data,
                    (
                        "expected_start_time",
                        "expected_start",
                        "intended_start_time",
                        "intended_start",
                        "start_time",
                        "start",
                    ),
                ),
            )

        if event_class is SendSignal:
            return SendSignal(
                pid=_first_mapping_value(data, ("pid",), required=True),
                sig=_first_mapping_value(
                    data, ("sig", "signal", "signum"), required=True
                ),
                intended_start_time=_first_mapping_value(
                    data,
                    (
                        "intended_start_time",
                        "intended_start",
                        "old_start_time",
                        "start_time",
                        "start",
                    ),
                ),
            )

        if event_class is Restart:
            return Restart(
                old_pidfd=_first_mapping_value(
                    data, ("old_pidfd", "old_fd"), required=True
                ),
                new_pidfd=_first_mapping_value(
                    data, ("new_pidfd", "new_fd"), required=True
                ),
                new_pid=_first_mapping_value(data, ("new_pid", "pid"), required=True),
                new_start_time=_first_mapping_value(
                    data, ("new_start_time", "new_start"), required=True
                ),
            )

        if event_class is CloseFd:
            return CloseFd(
                pidfd=_first_mapping_value(data, ("pidfd", "fd"), required=True),
                pid=_first_mapping_value(data, ("expected_pid", "pid")),
                start_time=_first_mapping_value(
                    data,
                    (
                        "expected_start_time",
                        "expected_start",
                        "intended_start_time",
                        "intended_start",
                        "start_time",
                        "start",
                    ),
                ),
            )
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "invalid {} event{}: {}".format(type_name, position, exc)
        ) from exc

    raise ValueError("unsupported event class: {!r}".format(event_class))


def events_from_data(payload):
    """Convert a JSON array, ``{"events": [...]}`` object, or single event."""
    if isinstance(payload, Event):
        return [payload]

    if isinstance(payload, Mapping):
        if "events" in payload:
            sequence = payload["events"]
        elif "sequence" in payload:
            sequence = payload["sequence"]
        else:
            return [event_from_dict(payload)]
    elif isinstance(payload, (list, tuple)):
        sequence = payload
    else:
        raise ValueError("event payload must be a list, object, or event")

    if not isinstance(sequence, (list, tuple)):
        raise ValueError("event sequence must be a JSON array")

    events = []
    for index, item in enumerate(sequence, start=1):
        if isinstance(item, Event):
            events.append(item)
        else:
            events.append(event_from_dict(item, index=index))
    return events


def events_from_text(text):
    """Parse JSON text or JSONL text into event objects."""
    if not isinstance(text, str):
        raise TypeError("event text must be a string")

    stripped = text.strip()
    if not stripped:
        return []

    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError as first_error:
        events = []
        for line_number, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    "invalid JSONL on line {}: {}".format(line_number, exc.msg)
                ) from exc
            if isinstance(item, Mapping) and any(
                key in item for key in ("events", "sequence")
            ):
                events.extend(events_from_data(item))
            else:
                events.append(event_from_dict(item, index=line_number))
        if not events and first_error.msg:
            raise ValueError("invalid JSON event input: {}".format(first_error.msg))
        return events

    return events_from_data(payload)


def load_events(path):
    """Load and parse events from a UTF-8 JSON or JSONL file path."""
    with open(str(path), "r", encoding="utf-8") as handle:
        return events_from_text(handle.read())
