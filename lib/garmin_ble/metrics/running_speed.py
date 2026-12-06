"""Running speed, as the watch feeds it to a running-dynamics strap.

Alert type: ``RUNNING_ALGORITHM_INPUT`` (23), body in field 1016.

Wire format (protobuf alert body)::

    {1: horizontal_speed,              uint, 1/256 m/s
     2: {1: grade,                     sint32 (zigzag), 1/100 %
         2: gps_speed}}                uint, mm/s

Field 2 and both of its fields may be missing. Arrives about four times a
second during an activity; the value changes about once a second.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from ..constants import AlertType
from ..protocol import eventsharing as es
from .base import Reading, register_alert

_SPEED = 1
_INPUTS = 2
_GRADE = 1
_GPS_SPEED = 2

_SPEED_SCALE = 256
_GRADE_SCALE = 100
_GPS_SCALE = 1000

_KMH_PER_MPS = 3.6
_METERS_PER_KM = 1000
_SECONDS_PER_MINUTE = 60


@dataclass(frozen=True)
class RunningSpeed(Reading):
    """Horizontal speed in m/s, plus the GPS speed and grade when sent."""

    speed_mps: float
    gps_speed_mps: Optional[float] = None
    grade_pct: Optional[float] = None

    @property
    def kmh(self) -> float:
        return self.speed_mps * _KMH_PER_MPS

    @property
    def pace_s_per_km(self) -> Optional[float]:
        """Seconds per kilometre, or ``None`` when standing still."""
        if self.speed_mps <= 0:
            return None
        return _METERS_PER_KM / self.speed_mps

    def __str__(self) -> str:
        pace = self.pace_s_per_km
        if pace is None:
            return f"{self.kmh:.1f} km/h"
        minutes, seconds = divmod(round(pace), _SECONDS_PER_MINUTE)
        return f"{self.kmh:.1f} km/h ({minutes}:{seconds:02d} /km)"


def parse(data: bytes) -> Optional[RunningSpeed]:
    try:
        speed = es.get_uint(data, _SPEED) or 0
        inputs = es.get_bytes(data, _INPUTS) or b""
        grade = es.get_uint(inputs, _GRADE)
        gps = es.get_uint(inputs, _GPS_SPEED)
    except ValueError:
        return None
    return RunningSpeed(
        speed_mps=speed / _SPEED_SCALE,
        gps_speed_mps=None if gps is None else gps / _GPS_SCALE,
        grade_pct=None if grade is None else es.unzigzag(grade) / _GRADE_SCALE,
    )


def encode(reading: RunningSpeed) -> bytes:
    """Inverse of :func:`parse`, for the simulator and round-trip tests."""
    inputs = b""
    if reading.grade_pct is not None:
        inputs += es.field_varint(_GRADE, es.zigzag(round(reading.grade_pct * _GRADE_SCALE)))
    if reading.gps_speed_mps is not None:
        inputs += es.field_varint(_GPS_SPEED, round(reading.gps_speed_mps * _GPS_SCALE))

    body = es.field_varint(_SPEED, round(reading.speed_mps * _SPEED_SCALE))
    if inputs:
        body += es.field_bytes(_INPUTS, inputs)
    return body


RUNNING_SPEED = register_alert(
    "running_speed", AlertType.RUNNING_ALGORITHM_INPUT, RunningSpeed, parse, encode,
)
