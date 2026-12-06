"""Activity timer events: start, pause, resume.

Alert type: ``ACTIVITY_TIMER`` (19), body in field 1012.

Wire format (protobuf alert body)::

    {2: {1: event_type}}

The values match FIT ``event_type``: 0 start (also resume), 1 stop (pause),
9 stop_disable_all. A Forerunner 255 sends 1 on pause and 0 on resume, each
with an ``ACTIVITY_STATE``. Starting an activity sends 0 and then 9, after a
larger alert with only field 1, the activity setup::

    {1: {1: {...}  2: {...}  4: {1: zone_kind  2: [packed bounds]}  4: {...}  7: ...}}

Zone kind 0 holds heart rate: the low bound of zones 1 to 5, then max HR
(for example 100, 120, 140, 160, 180, 200). Kind 1 looks like running
power in watts, padded with 65535. Fields 1 and 2 are not decoded (field 1 holds
two doubles, possibly a position). What lap or stop send is not known yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

from ..constants import AlertType
from ..protocol import eventsharing as es
from .base import Reading, register_alert

_STATE = 2
_EVENT_TYPE = 1
_SETUP = 1
_ZONES = 4
_ZONE_KIND = 1
_ZONE_BOUNDS = 2
ZONE_HR = 0

#: FIT ``event_type`` values seen from a Forerunner 255.
EVENT_START = 0
EVENT_STOP = 1
EVENT_STOP_ALL = 4
EVENT_STOP_DISABLE_ALL = 9

_NAMES = {EVENT_START: "start", EVENT_STOP: "stop", EVENT_STOP_ALL: "stop all",
          EVENT_STOP_DISABLE_ALL: "stop disable all"}


@dataclass(frozen=True)
class ActivityTimer(Reading):
    """One timer event, as a FIT ``event_type`` value, or the setup sent at activity start."""

    event_type: Optional[int]
    #: From the setup: low bounds of heart rate zones 1 to 5, then max HR.
    hr_zones: Tuple[int, ...] = ()

    @property
    def paused(self) -> Optional[bool]:
        """True after a stop, False after a start, None for events that change neither."""
        if self.event_type == EVENT_START:
            return False
        if self.event_type in (EVENT_STOP, EVENT_STOP_ALL):
            return True
        return None

    def __str__(self) -> str:
        if self.event_type is None:
            return f"activity setup, hr zones {list(self.hr_zones)}"
        return "timer " + _NAMES.get(self.event_type, f"event {self.event_type}")


def _hr_zones(setup: bytes) -> Tuple[int, ...]:
    for number, _wire, entry in es.fields(setup):
        if number != _ZONES or not isinstance(entry, bytes) or (es.get_uint(entry, _ZONE_KIND) or 0) != ZONE_HR:
            continue
        packed, bounds, pos = es.get_bytes(entry, _ZONE_BOUNDS) or b"", [], 0
        while pos < len(packed):
            value, pos = es.read_varint(packed, pos)
            bounds.append(value)
        return tuple(bounds)
    return ()


def parse(data: bytes) -> Optional[ActivityTimer]:
    try:
        state = es.get_bytes(data, _STATE)
        if state is None:
            setup = es.get_bytes(data, _SETUP)
            zones = _hr_zones(setup) if setup else ()
            return ActivityTimer(event_type=None, hr_zones=zones) if zones else None
        # Protobuf may leave out a zero, so a missing value means start.
        event_type = es.get_uint(state, _EVENT_TYPE) or EVENT_START
    except ValueError:
        return None
    return ActivityTimer(event_type=event_type)


def encode(reading: ActivityTimer) -> bytes:
    """Inverse of :func:`parse`, for the simulator and round-trip tests."""
    return es.field_bytes(_STATE, es.field_varint(_EVENT_TYPE, reading.event_type))


ACTIVITY_TIMER = register_alert(
    "activity_timer", AlertType.ACTIVITY_TIMER, ActivityTimer, parse, encode,
)
