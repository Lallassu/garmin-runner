"""EventSharing (Smart field 30) helpers: subscribe requests, compact frames, decoding.

Wire facts from protocol.md in openrd-ble-running-dynamics (MIT, Sam Dumont):
https://codeberg.org/samdumont/openrd-ble-running-dynamics
"""

import struct
from typing import List, Optional

from garmin_ble.protocol.gfdi import GfdiMessageBuilder

SMART_EVENTSHARING = 30
ES_SUBSCRIBE_REQUEST = 1
ES_SUBSCRIBE_RESPONSE = 2
ES_ALERT = 3

COMPACT_FLAG = 0x8000
COMPACT_ACK = 0x00
COMPACT_REQUEST = 0x39
COMPACT_RESPONSE = 0x3A
SEQUENCE_SHIFT = 8
SEQUENCE_MASK = 0x7F
KIND_MASK = 0xFF
RESPONSE_TYPE = 5000  # a compact ACK body names the acked frame as 5000 + kind
COUNTER_LEN = 2

WIRE_VARINT, WIRE_I64, WIRE_LEN, WIRE_I32 = 0, 1, 2, 5
MAX_DEPTH = 6

ALERT_NAMES = {
    20: "HEART_RATE_MEASUREMENT",
    21: "RUNNING_MEASUREMENT",
    22: "ACTIVITY_STATE",
    23: "RUNNING_ALGORITHM_INPUT",
}


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field_varint(number: int, value: int) -> bytes:
    return _varint(number << 3 | WIRE_VARINT) + _varint(value)


def _field_len(number: int, body: bytes) -> bytes:
    return _varint(number << 3 | WIRE_LEN) + _varint(len(body)) + body


def subscribe_request(alert_types: List[int]) -> bytes:
    """Smart{30: {1: [{1: type}, ...]}}, e.g. 22,23 -> f2010a0a080a0208160a020817."""
    alerts = b"".join(_field_len(1, _field_varint(1, t)) for t in alert_types)
    return _field_len(SMART_EVENTSHARING, _field_len(ES_SUBSCRIBE_REQUEST, alerts))


def is_compact(message_type: int) -> bool:
    return bool(message_type & COMPACT_FLAG)


def compact_frame(kind: int, sequence: int, counter: int, proto: bytes) -> bytes:
    message_type = COMPACT_FLAG | (sequence & SEQUENCE_MASK) << SEQUENCE_SHIFT | kind
    return GfdiMessageBuilder.build_message(message_type, struct.pack("<H", counter) + proto)


def compact_ack(message_type: int) -> bytes:
    """ACK echoing the sequence, e.g. ack for 0x8132 -> type 0x8100, body ba1300."""
    sequence = (message_type >> SEQUENCE_SHIFT) & SEQUENCE_MASK
    kind = message_type & KIND_MASK
    ack_type = COMPACT_FLAG | sequence << SEQUENCE_SHIFT | COMPACT_ACK
    return GfdiMessageBuilder.build_message(ack_type, struct.pack("<H", RESPONSE_TYPE + kind) + b"\x00")


def compact_parts(message_type: int, payload: bytes) -> dict:
    counter = struct.unpack_from("<H", payload)[0] if len(payload) >= COUNTER_LEN else None
    return {
        "kind": message_type & KIND_MASK,
        "sequence": (message_type >> SEQUENCE_SHIFT) & SEQUENCE_MASK,
        "counter": counter,
        "proto": payload[COUNTER_LEN:],
    }


def _read_varint(buf: bytes, pos: int) -> "tuple[int, int]":
    value = shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, pos


def decode(buf: bytes, depth: int = 0) -> Optional[list]:
    """Schema-less protobuf parse: [(field, value)], nested where it parses. None if not protobuf."""
    out, pos = [], 0
    try:
        while pos < len(buf):
            key, pos = _read_varint(buf, pos)
            number, wire = key >> 3, key & 0x7
            if number == 0:
                return None
            if wire == WIRE_VARINT:
                value, pos = _read_varint(buf, pos)
            elif wire == WIRE_I64:
                value, pos = buf[pos:pos + 8].hex(), pos + 8
            elif wire == WIRE_I32:
                value, pos = struct.unpack_from("<i", buf, pos)[0], pos + 4
            elif wire == WIRE_LEN:
                size, pos = _read_varint(buf, pos)
                raw = buf[pos:pos + size]
                if len(raw) != size:
                    return None
                pos += size
                nested = decode(raw, depth + 1) if depth < MAX_DEPTH and raw else None
                value = nested if nested else raw.hex()
            else:
                return None
            out.append((number, value))
    except (ValueError, struct.error):
        return None
    return out


def render(tree) -> str:
    if not isinstance(tree, list):
        return str(tree)
    return "{" + " ".join(f"{n}:{render(v)}" for n, v in tree) + "}"
