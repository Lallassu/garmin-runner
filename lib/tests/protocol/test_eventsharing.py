"""EventSharing (Smart field 30), read and written without a schema.

Every vector here was captured from a Forerunner 255. The field is missing
from the bundled .proto files, so these bytes are the only spec there is.
"""

import pytest

from garmin_ble.constants import AlertType
from garmin_ble.protocol import eventsharing as es

H = bytes.fromhex

SUBSCRIBE_22_23 = H("f2010a0a080a0208160a020817")
ACCEPTED_22_23 = H("f2011212100a060800120208160a06080012020817")
IDLE_STATE = H("f2010b1a090a0116ba3f0308ff01")
TREADMILL_STATE = H("f2010c1a0a0a0116ba3f0408011001")
SPEED_EMPTY_INPUTS = H("f2010c1a0a0a0117c23f0408001200")
SPEED_500 = H("f2010f1a0d0a0117c23f0708f40312020800")


class TestSubscribeRequest:
    def test_matches_the_capture(self):
        assert es.build_subscribe_request([22, 23]) == SUBSCRIBE_22_23

    def test_accepts_enum_members(self):
        types = [AlertType.ACTIVITY_STATE, AlertType.RUNNING_ALGORITHM_INPUT]
        assert es.build_subscribe_request(types) == SUBSCRIBE_22_23

    def test_round_trips_through_the_watch_side_parser(self):
        assert es.parse_subscribe_request(SUBSCRIBE_22_23) == [22, 23]

    def test_is_eventsharing(self):
        assert es.is_eventsharing(SUBSCRIBE_22_23)


class TestSubscribeResponse:
    def test_accepted(self):
        assert es.parse_subscribe_response(ACCEPTED_22_23, [22, 23]) == {22: 0, 23: 0}

    def test_refusals_carry_no_type_and_match_by_position(self):
        """The watch answers a refused type with just ``{1: 1}``."""
        proto = es.build_subscribe_response([(2, 1), (22, 0), (3, 1)])
        assert H("0a020801") in proto
        assert es.parse_subscribe_response(proto, [2, 22, 3]) == {2: 1, 22: 0, 3: 1}

    def test_echoed_type_wins_over_position(self):
        assert es.parse_subscribe_response(ACCEPTED_22_23, [23, 22]) == {22: 0, 23: 0}

    def test_builder_matches_the_capture(self):
        assert es.build_subscribe_response([(22, 0), (23, 0)]) == ACCEPTED_22_23

    def test_multi_byte_lengths(self):
        """A 1-40 sweep produced ``f201cb0112c801...``: lengths past one byte."""
        types = list(range(1, 41))
        proto = es.build_subscribe_response([(t, 1) for t in types])
        assert proto[2] & 0x80
        assert es.parse_subscribe_response(proto, types) == {t: 1 for t in types}

    def test_extra_entries_without_a_type_are_ignored(self):
        proto = es.build_subscribe_response([(22, 0), (5, 1)])
        assert es.parse_subscribe_response(proto, [22]) == {22: 0}

    def test_a_request_is_not_a_response(self):
        assert es.parse_subscribe_response(SUBSCRIBE_22_23, [22, 23]) is None

    def test_an_alert_is_not_a_response(self):
        assert es.parse_subscribe_response(IDLE_STATE, [22]) is None


class TestAlert:
    def test_activity_state(self):
        assert es.parse_alert(IDLE_STATE) == (22, 1015, H("08ff01"))

    def test_running_algorithm_input(self):
        assert es.parse_alert(SPEED_500) == (23, 1016, H("08f40312020800"))

    def test_fields_are_named(self):
        alert = es.parse_alert(TREADMILL_STATE)
        assert alert.alert_type == AlertType.ACTIVITY_STATE
        assert alert.field == 1015
        assert alert.body == H("08011001")

    def test_plain_varint_type_is_accepted_too(self):
        """The watch packs the type; a plain varint must read the same."""
        inner = es.field_varint(1, 23) + es.field_bytes(1016, H("0800"))
        proto = es.field_bytes(es.SMART_FIELD, es.field_bytes(3, inner))
        assert es.parse_alert(proto) == (23, 1016, H("0800"))

    def test_an_alert_without_a_body(self):
        proto = es.field_bytes(es.SMART_FIELD, es.field_bytes(3, es.field_varint(1, 5)))
        assert es.parse_alert(proto) == (5, None, b"")

    def test_builder_matches_the_capture(self):
        assert es.build_alert(22, H("08ff01")) == IDLE_STATE
        assert es.build_alert(23, H("08f40312020800")) == SPEED_500

    def test_a_response_is_not_an_alert(self):
        assert es.parse_alert(ACCEPTED_22_23) is None


class TestMalformed:
    @pytest.mark.parametrize(
        "proto",
        [b"", b"\xf2", H("f20105"), H("f2010b1a090a0116ba3f0308ff"), b"\xff" * 12],
    )
    def test_parsers_return_none(self, proto):
        assert es.parse_alert(proto) is None
        assert es.parse_subscribe_response(proto, [22]) is None
        assert es.parse_subscribe_request(proto) is None

    def test_other_smart_messages_are_not_eventsharing(self):
        assert not es.is_eventsharing(H("0a00"))
        assert not es.is_eventsharing(b"\xff")
        assert not es.is_eventsharing(b"")


class TestWire:
    @pytest.mark.parametrize("value", [0, 1, 127, 128, 300, 2**32, 2**63])
    def test_varint_round_trip(self, value):
        assert es.read_varint(es.varint(value), 0) == (value, len(es.varint(value)))

    def test_negative_varint_is_refused(self):
        with pytest.raises(ValueError):
            es.varint(-1)

    @pytest.mark.parametrize("value,wire", [(0, 0), (-1, 1), (1, 2), (-150, 299)])
    def test_zigzag(self, value, wire):
        assert es.zigzag(value) == wire
        assert es.unzigzag(wire) == value

    def test_packed_uint(self):
        assert es.get_uint(H("0a0116"), 1) == 22
        assert es.get_uint(H("0816"), 1) == 22
