"""EventSharing alerts through a connected watch: subscribe, route, discover."""

import asyncio

import pytest

from garmin_ble import Watch, events, metrics
from garmin_ble.constants import GarminService
from garmin_ble.errors import ServiceUnavailable
from garmin_ble.protocol import cobs, gfdi, mlr

IDLE_STATE = bytes.fromhex("f2010b1a090a0116ba3f0308ff01")
# Type 20 is accepted by an FR255 but has no metric; body field 1019 is a guess.
UNKNOWN_ALERT = bytes.fromhex("f2010b1a090a0114da3f0308ff01")


class TestSubscription:
    async def test_running_speed_streams(self, watch):
        reading = await watch.read(metrics.RUNNING_SPEED, timeout=3)
        assert isinstance(reading, metrics.RunningSpeed)
        assert reading.speed_mps > 0

    async def test_activity_state_streams(self, watch):
        state = await watch.read(metrics.ACTIVITY_STATE, timeout=3)
        assert state.active

    async def test_subscribing_lists_the_metric(self, watch):
        await watch.subscribe(metrics.ACTIVITY_STATE, metrics.RUNNING_SPEED)
        assert set(watch.subscriptions) == {metrics.ACTIVITY_STATE, metrics.RUNNING_SPEED}

    async def test_no_mlr_service_is_registered(self, watch):
        """Alerts ride on GFDI; nothing new needs a handle."""
        before = dict(watch._handles)
        await watch.subscribe(metrics.RUNNING_SPEED)
        assert watch._handles == before

    async def test_a_refused_type_raises(self, limited_watch):
        """The watch answers with a non-zero status, not with silence."""
        limited_watch._capabilities = None  # let the request reach the simulator
        with pytest.raises(ServiceUnavailable, match="refused"):
            await limited_watch.subscribe(metrics.ACTIVITY_STATE)
        assert metrics.ACTIVITY_STATE not in limited_watch.subscriptions
        assert not limited_watch._alert_routes

    async def test_an_unsupported_model_raises_before_asking(self, limited_watch):
        with pytest.raises(ServiceUnavailable) as exc:
            await limited_watch.subscribe(metrics.RUNNING_SPEED)
        assert "Venu 3" in exc.value.reason

    async def test_an_unanswered_subscription_raises(self, watch):
        watch.ALERT_SUBSCRIBE_TIMEOUT = 0.3
        watch._transport._answer_eventsharing = lambda frame: None
        with pytest.raises(ServiceUnavailable, match="no response"):
            await watch.subscribe(metrics.RUNNING_SPEED)
        assert not watch._pending
        assert not watch._alert_routes

    async def test_alerts_never_resolve_a_pending_request(self, watch):
        """Alerts are requests with the watch's own ids, which can match ours."""
        await watch.subscribe(metrics.RUNNING_SPEED)
        watch._transport._next_request_id = 499
        future = asyncio.get_event_loop().create_future()
        watch._pending[500] = future
        try:
            await asyncio.sleep(0.3)
            assert not future.done()
            assert watch.latest(metrics.RUNNING_SPEED) is not None
        finally:
            watch._pending.pop(500, None)
            future.cancel()


class TestRouting:
    async def test_a_captured_alert_is_published(self, watch):
        await watch.subscribe(metrics.ACTIVITY_STATE)
        watch._transport.silence()
        await asyncio.sleep(0.1)

        await _deliver_alert(watch, IDLE_STATE)
        assert watch.latest(metrics.ACTIVITY_STATE) == metrics.ActivityState(sport=255)

    async def test_an_alert_without_a_metric_becomes_an_event(self, watch):
        seen = await _events_while(watch, _deliver_alert(watch, UNKNOWN_ALERT))
        alerts = [e for e in seen if isinstance(e, events.EventSharingAlert)]
        assert alerts == [events.EventSharingAlert(alert_type=20, field=1019, payload_hex="08ff01")]

    async def test_an_unsubscribed_known_alert_is_dropped(self, watch):
        seen = await _events_while(watch, _deliver_alert(watch, IDLE_STATE))
        assert not [e for e in seen if isinstance(e, events.EventSharingAlert)]
        assert watch.latest(metrics.ACTIVITY_STATE) is None

    async def test_unsubscribing_stops_publishing(self, watch):
        """No unsubscribe message is known, so the watch keeps sending."""
        await watch.subscribe(metrics.RUNNING_SPEED)
        await watch.unsubscribe(metrics.RUNNING_SPEED)
        watch._latest.clear()

        seen = await _events_while(watch, asyncio.sleep(0.3))
        assert watch.latest(metrics.RUNNING_SPEED) is None
        assert not any(isinstance(e, events.EventSharingAlert) and e.alert_type == 23 for e in seen)


class TestDiscovery:
    async def test_statuses_per_type(self, watch):
        assert await watch.subscribe_alerts(22, 7) == {22: 0, 7: 1}

    async def test_duplicates_are_asked_once(self, watch):
        assert await watch.subscribe_alerts(23, 23) == {23: 0}

    async def test_nothing_asked_sends_nothing(self, watch):
        assert await watch.subscribe_alerts() == {}
        assert watch.diagnostics.requests_sent == 0

    async def test_raw_alerts_arrive_as_events(self, watch):
        seen = await _events_while(watch, _subscribe_and_wait(watch, 22))
        alerts = [e for e in seen if isinstance(e, events.EventSharingAlert)]
        assert alerts and alerts[0].alert_type == 22 and alerts[0].field == 1015


class TestReconnect:
    async def test_alert_subscriptions_are_restored(self):
        session = Watch.simulated(reconnect="exponential")
        watch = await session.open()
        try:
            await watch.subscribe(metrics.RUNNING_SPEED)
            watch._transport.simulate_drop()
            await asyncio.sleep(3.0)

            assert metrics.RUNNING_SPEED in watch.subscriptions
            assert await watch.read(metrics.RUNNING_SPEED, timeout=3)
        finally:
            await session.aclose()


async def _subscribe_and_wait(watch, alert_type):
    await watch.subscribe_alerts(alert_type)
    await asyncio.sleep(0.3)


async def _events_while(watch, action):
    """Run *action* and return the events published meanwhile."""
    seen = []

    async def pump():
        async for event in watch.events():
            seen.append(event)

    task = asyncio.create_task(pump())
    await asyncio.sleep(0)  # let the consumer subscribe before anything fires
    try:
        await action
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
    return seen


async def _deliver_alert(watch, proto):
    """Feed an alert to the watch as if the device had pushed it."""
    frame = gfdi.GfdiMessageBuilder.build_protobuf_request(
        request_id=245, data_offset=0, total_length=len(proto), proto_bytes=proto
    )
    handle = watch._handles[int(GarminService.GFDI)]
    await watch._on_packet(mlr.encode_rx(handle, cobs.CobsCoDec.encode(frame)))
