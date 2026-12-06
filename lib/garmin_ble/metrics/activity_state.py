"""Activity state: which sport the watch is recording, if any.

Alert type: ``ACTIVITY_STATE`` (22), body in field 1015.

Wire format (protobuf alert body)::

    {1: sport, 2: sub_sport}

Both are FIT enum values. ``sport`` is 255 when no activity runs, and
``sub_sport`` is left out when it is 0 (generic). The watch pushes this when
the state changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from ..constants import AlertType
from ..protocol import eventsharing as es
from .base import Reading, register_alert

#: ``sport`` value when no activity is being recorded.
NO_ACTIVITY = 255
SPORT_RUNNING = 1
SUB_SPORT_GENERIC = 0
SUB_SPORT_TREADMILL = 1

_SPORT = 1
_SUB_SPORT = 2

# A few FIT names for display; anything else prints as its number.
_SPORTS = {0: "generic", 1: "running", 2: "cycling", 5: "swimming", 11: "walking"}
_SUB_SPORTS = {1: "treadmill", 2: "street", 3: "trail", 4: "track"}


@dataclass(frozen=True)
class ActivityState(Reading):
    """The sport being recorded, as FIT ``sport`` and ``sub_sport`` values."""

    sport: int
    sub_sport: int = SUB_SPORT_GENERIC

    @property
    def active(self) -> bool:
        return self.sport != NO_ACTIVITY

    def __str__(self) -> str:
        if not self.active:
            return "no activity"
        sport = _SPORTS.get(self.sport, f"sport {self.sport}")
        if self.sub_sport == SUB_SPORT_GENERIC:
            return sport
        sub = _SUB_SPORTS.get(self.sub_sport, f"sub-sport {self.sub_sport}")
        return f"{sport} ({sub})"


def parse(data: bytes) -> Optional[ActivityState]:
    try:
        sport = es.get_uint(data, _SPORT)
        sub_sport = es.get_uint(data, _SUB_SPORT)
    except ValueError:
        return None
    if sport is None:
        return None
    return ActivityState(sport=sport, sub_sport=sub_sport or SUB_SPORT_GENERIC)


def encode(reading: ActivityState) -> bytes:
    """Inverse of :func:`parse`, for the simulator and round-trip tests."""
    body = es.field_varint(_SPORT, reading.sport)
    if reading.sub_sport != SUB_SPORT_GENERIC:
        body += es.field_varint(_SUB_SPORT, reading.sub_sport)
    return body


ACTIVITY_STATE = register_alert(
    "activity_state", AlertType.ACTIVITY_STATE, ActivityState, parse, encode,
)
