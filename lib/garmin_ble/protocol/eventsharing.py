"""EventSharing: subscribing to and decoding the alerts a watch pushes.

EventSharing is ``Smart`` field 30. It is missing from ``gdi_smart_proto.proto``,
so ``Smart.ParseFromString`` drops it as an unknown field. This module works on
the raw protobuf bytes instead, with a minimal schema-less reader and writer::

    Smart{30: EventSharing}
    EventSharing{1: SubscribeRequest{1: [{1: type}]}}                  host to watch, 5043
    EventSharing{2: SubscribeResponse{1: [{1: status, 2: {1: type}}]}}  watch to host, 5044
    EventSharing{3: Alert{1: type, 1000+: body}}                        watch to host, 5043

A refused entry in a response carries no type, so statuses are matched to the
request by position. An alert sends its type packed (length-delimited), so
both forms are read. There is no known unsubscribe message.

Wire facts from protocol.md in openrd-ble-running-dynamics (MIT, Sam Dumont,
https://codeberg.org/samdumont/openrd-ble-running-dynamics), checked against a
Forerunner 255.
"""

from __future__ import annotations

from typing import Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Tuple, Union

from ..constants import AlertType

#: ``Smart`` field that carries EventSharing.
SMART_FIELD = 30

# EventSharing fields.
SUBSCRIBE_REQUEST = 1
SUBSCRIBE_RESPONSE = 2
ALERT = 3

#: The repeated entry of a subscribe request and of its response.
ENTRY = 1
#: The type in a request entry, in an alert, and in an echoed type.
TYPE = 1
RESULT_STATUS = 1
RESULT_TYPE = 2

#: Alert bodies are carried in extension fields from this number up.
BODY_FIELD_MIN = 1000

STATUS_OK = 0
#: What the watch answers for a type it does not offer.
STATUS_REFUSED = 1

#: Body field of each known alert type.
BODY_FIELDS: Dict[int, int] = {
    AlertType.ACTIVITY_TIMER: 1012,
    AlertType.HEART_RATE_MEASUREMENT: 1013,
    AlertType.RUNNING_MEASUREMENT: 1014,
    AlertType.ACTIVITY_STATE: 1015,
    AlertType.RUNNING_ALGORITHM_INPUT: 1016,
}

WIRE_VARINT, WIRE_I64, WIRE_LEN, WIRE_I32 = 0, 1, 2, 5
_FIXED_SIZES = {WIRE_I64: 8, WIRE_I32: 4}
_KEY_SHIFT = 3
_WIRE_MASK = 0x07
_VARINT_MORE = 0x80
_VARINT_BITS = 0x7F
_VARINT_SHIFT = 7
_MAX_VARINT_LEN = 10

#: A field value: an int for varints, the raw bytes for every other wire type.
Value = Union[int, bytes]


class Alert(NamedTuple):
    """One decoded alert. ``field`` is ``None`` when the alert has no body."""

    alert_type: int
    field: Optional[int]
    body: bytes


# Writer


def varint(value: int) -> bytes:
    if value < 0:
        raise ValueError(f"varint must not be negative, got {value}")
    out = bytearray()
    while value > _VARINT_BITS:
        out.append(value & _VARINT_BITS | _VARINT_MORE)
        value >>= _VARINT_SHIFT
    out.append(value)
    return bytes(out)


def field_varint(number: int, value: int) -> bytes:
    return varint(number << _KEY_SHIFT | WIRE_VARINT) + varint(value)


def field_bytes(number: int, body: bytes) -> bytes:
    return varint(number << _KEY_SHIFT | WIRE_LEN) + varint(len(body)) + body


def zigzag(value: int) -> int:
    """Map a signed ``sint`` value to its unsigned wire form."""
    return value * 2 if value >= 0 else -value * 2 - 1


def unzigzag(value: int) -> int:
    return (value >> 1) ^ -(value & 1)


# Reader


def read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    """Read one varint at *pos*; return it and the position after it."""
    value = 0
    for index in range(_MAX_VARINT_LEN):
        if pos >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        value |= (byte & _VARINT_BITS) << (index * _VARINT_SHIFT)
        if not byte & _VARINT_MORE:
            return value, pos
    raise ValueError("varint too long")


def fields(buf: bytes) -> Iterator[Tuple[int, int, Value]]:
    """Yield ``(number, wire_type, value)`` for each top-level field.

    Raises ``ValueError`` on malformed input.
    """
    pos = 0
    while pos < len(buf):
        key, pos = read_varint(buf, pos)
        number, wire = key >> _KEY_SHIFT, key & _WIRE_MASK
        if number == 0:
            raise ValueError("field number 0")

        if wire == WIRE_VARINT:
            value, pos = read_varint(buf, pos)
            yield number, wire, value
            continue

        if wire == WIRE_LEN:
            size, pos = read_varint(buf, pos)
        elif wire in _FIXED_SIZES:
            size = _FIXED_SIZES[wire]
        else:
            raise ValueError(f"unsupported wire type {wire}")
        end = pos + size
        if end > len(buf):
            raise ValueError("truncated field")
        yield number, wire, buf[pos:end]
        pos = end


def _find(buf: bytes, number: int) -> Optional[Tuple[int, Value]]:
    for found, wire, value in fields(buf):
        if found == number:
            return wire, value
    return None


def get_bytes(buf: bytes, number: int) -> Optional[bytes]:
    """The first length-delimited field *number*, or ``None``."""
    hit = _find(buf, number)
    if hit is None or hit[0] != WIRE_LEN:
        return None
    return hit[1]  # type: ignore[return-value]


def get_uint(buf: bytes, number: int) -> Optional[int]:
    """The first field *number* as an unsigned int, plain or packed."""
    hit = _find(buf, number)
    if hit is None:
        return None
    wire, value = hit
    if wire == WIRE_VARINT:
        return value  # type: ignore[return-value]
    if wire == WIRE_LEN and value:
        return read_varint(value, 0)[0]  # type: ignore[arg-type]
    return None


def _wrap(kind: int, body: bytes) -> bytes:
    return field_bytes(SMART_FIELD, field_bytes(kind, body))


def _section(proto: bytes, kind: int) -> Optional[bytes]:
    shared = get_bytes(proto, SMART_FIELD)
    return None if shared is None else get_bytes(shared, kind)


def _entries(buf: bytes) -> List[bytes]:
    return [
        value  # type: ignore[misc]
        for number, wire, value in fields(buf)
        if number == ENTRY and wire == WIRE_LEN
    ]


# Host side


def is_eventsharing(proto: bytes) -> bool:
    """Whether a ``Smart`` protobuf carries EventSharing."""
    try:
        return get_bytes(proto, SMART_FIELD) is not None
    except ValueError:
        return False


def build_subscribe_request(types: Iterable[int]) -> bytes:
    """``Smart`` bytes asking the watch to push *types*. Send as PROTOBUF_REQUEST."""
    entries = b"".join(field_bytes(ENTRY, field_varint(TYPE, int(t))) for t in types)
    return _wrap(SUBSCRIBE_REQUEST, entries)


def parse_subscribe_response(proto: bytes, requested: Sequence[int]) -> Optional[Dict[int, int]]:
    """Map each type to its status (0 = accepted), or ``None`` if *proto* is no response.

    An entry that echoes no type belongs to the request type at its position.
    """
    try:
        response = _section(proto, SUBSCRIBE_RESPONSE)
        if response is None:
            return None
        statuses: Dict[int, int] = {}
        for index, entry in enumerate(_entries(response)):
            echoed = get_bytes(entry, RESULT_TYPE)
            alert_type = None if echoed is None else get_uint(echoed, TYPE)
            if alert_type is None:
                if index >= len(requested):
                    continue
                alert_type = int(requested[index])
            status = get_uint(entry, RESULT_STATUS)
            statuses[alert_type] = STATUS_OK if status is None else status
        return statuses
    except ValueError:
        return None


def parse_alert(proto: bytes) -> Optional[Alert]:
    """Decode an alert push, or ``None`` if *proto* is not one.

    The body is the first field numbered :data:`BODY_FIELD_MIN` or higher.
    """
    try:
        alert = _section(proto, ALERT)
        if alert is None:
            return None
        alert_type = get_uint(alert, TYPE)
        if alert_type is None:
            return None
        for number, _wire, value in fields(alert):
            if number >= BODY_FIELD_MIN:
                body = value if isinstance(value, bytes) else varint(value)
                return Alert(alert_type, number, body)
        return Alert(alert_type, None, b"")
    except ValueError:
        return None


# Watch side (used by the simulator and by tests)


def parse_subscribe_request(proto: bytes) -> Optional[List[int]]:
    """The types a subscribe request asks for, or ``None`` if it is not one."""
    try:
        request = _section(proto, SUBSCRIBE_REQUEST)
        if request is None:
            return None
        types = (get_uint(entry, TYPE) for entry in _entries(request))
        return [t for t in types if t is not None]
    except ValueError:
        return None


def build_subscribe_response(results: Sequence[Tuple[int, int]]) -> bytes:
    """Answer ``(type, status)`` pairs. Like the watch, a refusal echoes no type."""
    entries = b""
    for alert_type, status in results:
        entry = field_varint(RESULT_STATUS, status)
        if status == STATUS_OK:
            entry += field_bytes(RESULT_TYPE, field_varint(TYPE, alert_type))
        entries += field_bytes(ENTRY, entry)
    return _wrap(SUBSCRIBE_RESPONSE, entries)


def build_alert(alert_type: int, body: bytes, field: Optional[int] = None) -> bytes:
    """An alert the way the watch sends it: type packed, body in *field*.

    *field* defaults to the known body field of *alert_type*.
    """
    number = BODY_FIELDS[alert_type] if field is None else field
    packed_type = field_bytes(TYPE, varint(alert_type))
    return _wrap(ALERT, packed_type + field_bytes(number, body))


__all__ = [
    "SMART_FIELD",
    "STATUS_OK",
    "STATUS_REFUSED",
    "BODY_FIELDS",
    "Alert",
    "varint",
    "field_varint",
    "field_bytes",
    "zigzag",
    "unzigzag",
    "read_varint",
    "fields",
    "get_bytes",
    "get_uint",
    "is_eventsharing",
    "build_subscribe_request",
    "parse_subscribe_response",
    "parse_alert",
    "parse_subscribe_request",
    "build_subscribe_response",
    "build_alert",
]
