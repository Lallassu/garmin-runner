#!/usr/bin/env python3
"""Live web dashboard for everything a Garmin watch streams over BLE.

Serves index.html on / and a Server-Sent Events feed on /events.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import contextlib
import dataclasses
import json
import logging
import math
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from garmin_ble import GarminBleError, Metric, ServiceUnavailable, Watch, WatchSession, events, metrics

import planner as video_planner
import video

log = logging.getLogger("dashboard")

INDEX_PATH = Path(__file__).resolve().with_name("index.html")
VIEW_DIR = Path(__file__).resolve().with_name("view")
DEBUG_DIR = Path(__file__).resolve().parent.parent / "logs"
DEBUG_LOGGERS = ("dashboard", "garmin_ble")
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
VIEW_PREFIX = "/view/"
VIDEOS_PREFIX = "/videos/"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".json": "application/json", ".mp4": "video/mp4", ".jpg": "image/jpeg",
}
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080

MAX_HEADER_BYTES = 16 * 1024
MAX_BODY_BYTES = 16 * 1024
BODY_TIMEOUT_S = 10.0
HEADER_TIMEOUT_S = 10.0
DRAIN_TIMEOUT_S = 30.0
SHUTDOWN_TIMEOUT_S = 2.0
CLIENT_QUEUE_SIZE = 256
SSE_KEEPALIVE_S = 15.0
SSE_RETRY_MS = 3000
FILE_CHUNK_BYTES = 256 * 1024
RANGE_RE = re.compile(r"([0-9]*)-([0-9]*)")

ACCEL_MIN_INTERVAL_S = 0.2
DISTANCE_MAX_DT_S = 5.0
MOVING_MIN_MPS = 0.5  # below this the runner counts as standing
CADENCE_WINDOW_S = 10.0
CADENCE_MIN_SPAN_S = 3.0
SECONDS_PER_MINUTE = 60
MAX_CADENCE_SPM = 260  # above this the step counter jumped (sync), not a real cadence
CONNECT_RETRY_S = 10.0
LINK_CHECK_S = 5.0
# The library's own reconnect loop gives up after 10 attempts, about 10 minutes.
LINK_DOWN_LIMIT_S = 15 * 60.0

HTTP_OK = 200
HTTP_PARTIAL_CONTENT = 206
HTTP_BAD_REQUEST = 400
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409
HTTP_PAYLOAD_TOO_LARGE = 413
HTTP_RANGE_NOT_SATISFIABLE = 416
HTTP_INTERNAL_ERROR = 500
HTTP_REASONS = {
    HTTP_OK: "OK",
    HTTP_PARTIAL_CONTENT: "Partial Content",
    HTTP_BAD_REQUEST: "Bad Request",
    HTTP_NOT_FOUND: "Not Found",
    HTTP_CONFLICT: "Conflict",
    HTTP_PAYLOAD_TOO_LARGE: "Payload Too Large",
    HTTP_RANGE_NOT_SATISFIABLE: "Range Not Satisfiable",
    HTTP_INTERNAL_ERROR: "Internal Server Error",
}

SSE_KEEPALIVE = b": keepalive\n\n"

STATE_CONNECTING = "connecting"
STATE_CONNECTED = "connected"
STATE_DISCONNECTED = "disconnected"
STATE_ERROR = "error"

SUB_PENDING = "pending"
SUB_OK = "ok"

# Being added to the library; absent on older versions.
ACTIVITY_STATE = getattr(metrics, "ACTIVITY_STATE", None)
RUNNING_SPEED = getattr(metrics, "RUNNING_SPEED", None)
ACTIVITY_TIMER = getattr(metrics, "ACTIVITY_TIMER", None)

FIELDS: Dict[Metric, tuple] = {
    metrics.HEART_RATE: ("bpm", "resting_bpm"),
    metrics.STEPS: ("count", "goal"),
    metrics.HRV: ("rr_ms",),
    metrics.SPO2: ("percent",),
    metrics.RESPIRATION: ("breaths_per_min",),
    metrics.CALORIES: ("total", "active"),
    metrics.INTENSITY: ("moderate", "vigorous"),
    metrics.STRESS: ("level",),
    metrics.BODY_BATTERY: ("level",),
}

# The page keys on these names, so they must not follow library renames.
WIRE_NAMES: Dict[Metric, str] = {}

if ACTIVITY_STATE is not None:
    FIELDS[ACTIVITY_STATE] = ("sport", "sub_sport", "active")
    WIRE_NAMES[ACTIVITY_STATE] = "activity_state"
if RUNNING_SPEED is not None:
    FIELDS[RUNNING_SPEED] = ("speed_mps", "gps_speed_mps", "grade_pct", "kmh", "pace_s_per_km")
    WIRE_NAMES[RUNNING_SPEED] = "running_speed"
if ACTIVITY_TIMER is not None:
    FIELDS[ACTIVITY_TIMER] = ("event_type", "paused")
    WIRE_NAMES[ACTIVITY_TIMER] = "activity_timer"


def now_ms() -> int:
    return int(time.time() * 1000)


def wire_name(metric: Metric) -> str:
    return WIRE_NAMES.get(metric, metric.name)


def json_safe(value):
    """Keep JSON scalars, drop anything else (protobufs, metric objects)."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return round(value, 3) if math.isfinite(value) else None
    return None


def encode_sse(message: dict) -> bytes:
    return b"data: " + json.dumps(message, separators=(",", ":")).encode() + b"\n\n"


def wanted_metrics() -> List[Metric]:
    """Every telemetry and activity metric the installed library knows, in order."""
    wanted = list(Metric.ALL_TELEMETRY) + list(getattr(Metric, "ALL_ACTIVITY", ()))
    wanted += [m for m in (ACTIVITY_STATE, RUNNING_SPEED) if m is not None]
    return list(dict.fromkeys(wanted))


class Hub:
    """Latest message per key plus fan-out to SSE clients.

    Everything runs on one event loop, so no locking is needed.
    """

    def __init__(self) -> None:
        self._latest: Dict[str, bytes] = {}
        self._clients: Set[asyncio.Queue] = set()

    def publish(self, message: dict) -> None:
        data = encode_sse(message)
        self._latest[message["metric"]] = data
        for queue in self._clients:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(data)

    def connect(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=CLIENT_QUEUE_SIZE)
        queue.put_nowait(encode_sse({"metric": "clock", "t": now_ms(), "server_ms": now_ms()}))
        for data in self._latest.values():
            queue.put_nowait(data)
        self._clients.add(queue)
        return queue

    def disconnect(self, queue: asyncio.Queue) -> None:
        self._clients.discard(queue)

    def forget(self, key: str) -> None:
        """Leave this key out of the snapshot for new clients."""
        self._latest.pop(key, None)


class Status:
    """Connection state, device info and per-metric subscribe results."""

    def __init__(self, hub: Hub, source: str) -> None:
        self._hub = hub
        self.source = source
        self.state = STATE_CONNECTING
        self.detail = ""
        self.device: Optional[dict] = None
        self.subscriptions: Dict[str, str] = {}

    def update(self, **changes) -> None:
        for key, value in changes.items():
            setattr(self, key, value)
        self.publish()

    def set_subscription(self, metric: Metric, result: str) -> None:
        self.subscriptions[wire_name(metric)] = result
        self.publish()

    def publish(self) -> None:
        self._hub.publish({
            "metric": "status",
            "t": now_ms(),
            "state": self.state,
            "detail": self.detail,
            "source": self.source,
            "device": self.device,
            "subscriptions": dict(self.subscriptions),
        })


class Distance:
    """Estimated distance and moving time from integrating speed over arrival time."""

    def __init__(self) -> None:
        self.meters = 0.0
        self.moving_s = 0.0
        self._last: Optional[tuple] = None

    def reset(self) -> None:
        self.meters = 0.0
        self.moving_s = 0.0
        self._last = None

    def add(self, at_s: float, speed_mps: float, count: bool = True) -> None:
        if self._last is not None and count:
            last_s, last_speed = self._last
            dt = min(max(at_s - last_s, 0.0), DISTANCE_MAX_DT_S)
            self.meters += (last_speed + speed_mps) / 2 * dt
            if min(last_speed, speed_mps) >= MOVING_MIN_MPS:
                self.moving_s += dt
        self._last = (at_s, speed_mps)


class Cadence:
    """Steps per minute from the daily step count over a short sliding window."""

    def __init__(self) -> None:
        self._points: "collections.deque[tuple]" = collections.deque()

    def add(self, at_s: float, count: int) -> Optional[float]:
        if self._points and count < self._points[-1][1]:
            self._points.clear()  # the daily count reset at midnight
        self._points.append((at_s, count))
        while self._points and at_s - self._points[0][0] > CADENCE_WINDOW_S:
            self._points.popleft()

        first_s, first_count = self._points[0]
        span = at_s - first_s
        if span < CADENCE_MIN_SPAN_S:
            return None
        spm = (count - first_count) / span * SECONDS_PER_MINUTE
        return round(spm) if spm <= MAX_CADENCE_SPM else None


class Bridge:
    """Turns readings into dashboard messages. Lives across watch sessions."""

    def __init__(self, hub: Hub) -> None:
        self._hub = hub
        self._distance = Distance()
        self._cadence = Cadence()
        self._active: Optional[bool] = None
        self._timer = self._new_timer(None, False)
        self._last_accel = 0.0

    def handle(self, reading) -> None:
        metric = reading.metric
        message = {"metric": wire_name(metric), "t": int(reading.at.timestamp() * 1000)}

        if metric == metrics.ACCELEROMETER:
            fields = self._accel(reading)
            if fields is None:
                return
        else:
            fields = self._fields(metric, reading)

        if metric == ACTIVITY_STATE:
            self._track_activity(fields.get("active"), message["t"])
        elif metric == ACTIVITY_TIMER and reading.hr_zones:
            # The setup sent at activity start, not a timer event.
            self._hub.publish({"metric": "hr_zones", "t": message["t"], "bounds": list(reading.hr_zones)})
            return
        elif metric == ACTIVITY_TIMER:
            self._track_pause(fields.get("paused"), message["t"])
        elif metric == RUNNING_SPEED:
            fields["distance_est_m"] = self._track_distance(reading, fields.get("speed_mps"))
            fields["moving_s"] = round(self._distance.moving_s)

        message.update(fields)
        self._hub.publish(message)
        if metric in (ACTIVITY_STATE, ACTIVITY_TIMER):
            self._hub.publish({"metric": "timer", "t": message["t"], **self._timer})

        if metric == metrics.STEPS and isinstance(fields.get("count"), int):
            spm = self._cadence.add(reading.at.timestamp(), fields["count"])
            if spm is not None:
                self._hub.publish({"metric": "cadence", "t": message["t"], "spm": spm})

    def _fields(self, metric: Metric, reading) -> dict:
        names = FIELDS.get(metric)
        if names is None and dataclasses.is_dataclass(reading):
            names = tuple(f.name for f in dataclasses.fields(reading))
        return {name: json_safe(getattr(reading, name, None)) for name in names or ()}

    def _accel(self, packet) -> Optional[dict]:
        now = time.monotonic()
        if not packet.samples or now - self._last_accel < ACCEL_MIN_INTERVAL_S:
            return None
        self._last_accel = now
        return {"g": json_safe(packet.samples[-1].magnitude_g)}

    @staticmethod
    def _new_timer(started_ms: Optional[int], joined: bool) -> dict:
        return {"started_ms": started_ms, "ended_ms": None, "joined": joined,
                "paused_ms": 0, "paused_since_ms": None}

    def _track_pause(self, paused, at_ms: int) -> None:
        if paused is None:
            return  # a timer event that is neither start nor stop
        timer = self._timer
        if paused and timer["paused_since_ms"] is None:
            timer["paused_since_ms"] = at_ms
        elif not paused and timer["paused_since_ms"] is not None:
            timer["paused_ms"] += at_ms - timer["paused_since_ms"]
            timer["paused_since_ms"] = None

    def _track_activity(self, active, at_ms: int) -> None:
        if active is None:
            return
        if active and not self._active:
            if self._active is False:
                self._distance.reset()
            # Seen first while already active: we only know when the dashboard joined.
            self._timer = self._new_timer(at_ms, self._active is None)
        elif not active and self._active:
            self._timer["ended_ms"] = at_ms
        self._active = bool(active)

    def _track_distance(self, reading, speed) -> float:
        if isinstance(speed, (int, float)) and math.isfinite(speed):
            paused = self._timer["paused_since_ms"] is not None
            self._distance.add(reading.at.timestamp(), max(float(speed), 0.0), count=not paused)
        return round(self._distance.meters, 1)


def event_message(event: events.WatchEvent) -> dict:
    message = {
        "metric": "event",
        "t": int(event.at.timestamp() * 1000),
        "kind": type(event).__name__,
        "text": str(event),
    }
    fields = dataclasses.fields(event) if dataclasses.is_dataclass(event) else ()
    for field in fields:
        if field.name == "at" or field.name in message:
            continue
        value = json_safe(getattr(event, field.name))
        if value is not None:
            message[field.name] = value
    return message


def device_info(watch: Watch) -> dict:
    info = watch.info
    return {
        "name": info.name,
        "address": info.address,
        "model": info.model,
        "firmware": info.firmware,
        "mtu": info.mtu,
    }


# Watch side


async def pump_events(watch: Watch, hub: Hub, status: Status) -> None:
    async for event in watch.events():
        if isinstance(event, events.Disconnected):
            status.update(state=STATE_DISCONNECTED, detail=str(event))
        elif isinstance(event, events.Reconnected):
            status.update(state=STATE_CONNECTED, detail=str(event))
        elif isinstance(event, events.DeviceIdentified):
            status.update(device=device_info(watch))
        elif isinstance(event, events.MetricUnavailable) and event.metric is not None:
            status.set_subscription(event.metric, event.reason)
        hub.publish(event_message(event))


async def subscribe_all(watch: Watch, status: Status) -> List[Metric]:
    wanted = wanted_metrics()
    for metric in wanted:
        status.subscriptions[wire_name(metric)] = SUB_PENDING
    status.publish()

    subscribed = []
    for metric in wanted:
        try:
            await watch.subscribe(metric)
        except ServiceUnavailable as exc:
            status.set_subscription(metric, exc.reason)
            continue
        except GarminBleError as exc:
            status.set_subscription(metric, str(exc))
            continue
        except Exception as exc:  # one broken metric must not end the session
            log.exception("Subscribing %s failed", metric.name)
            status.set_subscription(metric, f"{type(exc).__name__}: {exc}")
            continue
        subscribed.append(metric)
        status.set_subscription(metric, SUB_OK)
    return subscribed


async def pump_readings(watch: Watch, subscribed: List[Metric], bridge: Bridge) -> None:
    # Some metrics are sent once at service start, before our stream exists.
    # No await between this seed and stream_all's queue subscription, so none is lost.
    for metric in subscribed:
        reading = watch.latest(metric)
        if reading is not None:
            bridge.handle(reading)
    async for reading in watch.stream_all(*subscribed):
        bridge.handle(reading)


async def watch_link(watch: Watch) -> None:
    """Return once the link has been down longer than the library keeps retrying."""
    down_since: Optional[float] = None
    while True:
        await asyncio.sleep(LINK_CHECK_S)
        if watch.is_connected:
            down_since = None
            continue
        now = time.monotonic()
        down_since = down_since or now
        if now - down_since > LINK_DOWN_LIMIT_S:
            log.warning("Link down for %.0f s, starting a new session", now - down_since)
            return


async def serve_watch(watch: Watch, hub: Hub, status: Status, bridge: Bridge) -> None:
    status.update(state=STATE_CONNECTED, detail="", device=device_info(watch))
    # Events are not replayed, so listen before subscribing.
    tasks = [
        asyncio.ensure_future(pump_events(watch, hub, status)),
        asyncio.ensure_future(watch_link(watch)),
    ]
    try:
        subscribed = await subscribe_all(watch, status)
        if subscribed:
            tasks.append(asyncio.ensure_future(pump_readings(watch, subscribed, bridge)))
        else:
            status.update(detail="the watch accepted no metric")
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run_watch(
    make_session: Callable[[], WatchSession], hub: Hub, status: Status, bridge: Bridge
) -> None:
    """Keep a watch session open, starting a new one when it fails or ends."""
    while True:
        status.update(state=STATE_CONNECTING, detail="")
        try:
            async with make_session() as watch:
                log.info("Connected to %s", watch.info)
                await serve_watch(watch, hub, status, bridge)
            detail = "session ended"
        except GarminBleError as exc:
            detail = str(exc)
            log.warning("Watch session failed: %s", exc)
        except Exception as exc:  # bleak raises its own types; never crash the dashboard
            detail = f"{type(exc).__name__}: {exc}"
            log.exception("Watch session failed")
        status.update(state=STATE_ERROR, detail=f"{detail} - retrying in {CONNECT_RETRY_S:.0f} s")
        await asyncio.sleep(CONNECT_RETRY_S)


def session_factory(args: argparse.Namespace) -> "tuple[Callable[[], WatchSession], str]":
    if args.simulate:
        return Watch.simulated, "simulated watch"
    if args.address:
        return (lambda: Watch.at(args.address)), f"address {args.address}"
    if args.name:
        return (lambda: Watch.named(args.name)), f"name {args.name}"
    return Watch.discover, "discovery scan"


# HTTP side


def response_head(status: int, content_type: str, length: Optional[int] = None,
                  headers: Sequence[str] = ()) -> bytes:
    lines = [
        f"HTTP/1.1 {status} {HTTP_REASONS[status]}",
        f"Content-Type: {content_type}",
        "Cache-Control: no-store",
        *headers,
    ]
    if length is None:
        lines.append("Connection: keep-alive")
    else:
        lines += [f"Content-Length: {length}", "Connection: close"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


async def send_body(writer: asyncio.StreamWriter, status: int, content_type: str, body: bytes,
                    headers: Sequence[str] = ()) -> None:
    writer.write(response_head(status, content_type, len(body), headers) + body)
    await writer.drain()


async def send_text(writer: asyncio.StreamWriter, status: int) -> None:
    await send_body(writer, status, "text/plain; charset=utf-8", HTTP_REASONS[status].encode() + b"\n")


async def send_json(writer: asyncio.StreamWriter, status: int, data) -> None:
    await send_body(writer, status, "application/json", json.dumps(data, separators=(",", ":")).encode())


async def stream_events(writer: asyncio.StreamWriter, hub: Hub) -> None:
    writer.write(response_head(HTTP_OK, "text/event-stream") + f"retry: {SSE_RETRY_MS}\n\n".encode())
    queue = hub.connect()
    try:
        while True:
            try:
                data = await asyncio.wait_for(queue.get(), SSE_KEEPALIVE_S)
            except asyncio.TimeoutError:
                data = SSE_KEEPALIVE
            writer.write(data)
            # A client that stops reading would otherwise hold this task forever.
            await asyncio.wait_for(writer.drain(), DRAIN_TIMEOUT_S)
    finally:
        hub.disconnect(queue)


def static_file(root: Path, rel: str) -> Optional[Path]:
    """A regular file under root, or None: never follows the path outside root."""
    try:
        target = (root / urllib.parse.unquote(rel)).resolve()
    except (OSError, ValueError):
        return None
    if root.resolve() not in target.parents or not target.is_file():
        return None
    if target.suffix not in CONTENT_TYPES:
        return None
    return target


def byte_range(value: Optional[bytes], size: int) -> Optional[Tuple[int, int]]:
    """(first, last) byte of a Range header, None for the whole file. ValueError when it cannot be served."""
    if value is None:
        return None
    unit, _, spec = value.decode("latin-1").partition("=")
    if unit.strip().lower() != "bytes":
        return None  # RFC 9110: ignore range units we do not know
    match = RANGE_RE.fullmatch(spec.strip())
    if match is None or match.groups() == ("", ""):
        raise ValueError("only one bytes range is supported")
    first_text, last_text = match.groups()
    if first_text:
        first = int(first_text)
        last = min(int(last_text), size - 1) if last_text else size - 1
    else:
        suffix = int(last_text)  # the last N bytes
        first, last = max(size - suffix, 0), (size - 1 if suffix else -1)
    if first >= size or last < first:
        raise ValueError("range outside the file")
    return first, last


async def send_file(writer: asyncio.StreamWriter, target: Optional[Path], head: bytes) -> None:
    if target is None:
        await send_text(writer, HTTP_NOT_FOUND)
        return
    content_type = CONTENT_TYPES[target.suffix]
    with target.open("rb") as file:
        size = os.fstat(file.fileno()).st_size
        try:
            span = byte_range(header(head, b"range"), size)
        except ValueError:
            reason = HTTP_REASONS[HTTP_RANGE_NOT_SATISFIABLE].encode() + b"\n"
            await send_body(writer, HTTP_RANGE_NOT_SATISFIABLE, "text/plain; charset=utf-8", reason,
                            [f"Content-Range: bytes */{size}"])
            return

        headers = ["Accept-Ranges: bytes"]
        if span is None:
            status, (first, last) = HTTP_OK, (0, size - 1)
        else:
            status, (first, last) = HTTP_PARTIAL_CONTENT, span
            headers.append(f"Content-Range: bytes {first}-{last}/{size}")
        writer.write(response_head(status, content_type, last - first + 1, headers))

        file.seek(first)
        left = last - first + 1
        while left > 0:
            chunk = file.read(min(FILE_CHUNK_BYTES, left))
            if not chunk:
                break  # the file shrank, Connection: close ends the short body
            writer.write(chunk)
            left -= len(chunk)
            await asyncio.wait_for(writer.drain(), DRAIN_TIMEOUT_S)
        await writer.drain()


def parse_request_line(head: bytes) -> "tuple[str, str]":
    parts = head.split(b"\r\n", 1)[0].decode("latin-1").split()
    if len(parts) != 3:
        raise ValueError("malformed request line")
    method, target, _version = parts
    return method, target.partition("?")[0]


def header(head: bytes, name: bytes) -> Optional[bytes]:
    """The value of the first header called name (lower case), or None."""
    for line in head.split(b"\r\n")[1:]:
        key, _, value = line.partition(b":")
        if key.strip().lower() == name:
            return value.strip()
    return None


class BodyTooLarge(ValueError):
    pass


async def read_json_body(reader: asyncio.StreamReader, head: bytes) -> Optional[dict]:
    length = int(header(head, b"content-length") or 0)
    if length < 0 or length > MAX_BODY_BYTES:
        raise BodyTooLarge(f"body over {MAX_BODY_BYTES} bytes")
    if length == 0:
        return None
    data = json.loads(await asyncio.wait_for(reader.readexactly(length), BODY_TIMEOUT_S))
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    return data


async def serve_api(reader, writer, head: bytes, method: str, path: str,
                    planner: video_planner.Planner) -> None:
    try:
        body = await read_json_body(reader, head)
    except BodyTooLarge as exc:
        await send_json(writer, HTTP_PAYLOAD_TOO_LARGE, {"error": str(exc)})
        return
    except ValueError as exc:
        await send_json(writer, HTTP_BAD_REQUEST, {"error": f"bad body: {exc}"})
        return
    try:
        status, answer = await planner.handle(method, path, body)
    except Exception as exc:
        log.exception("API %s %s failed", method, path)
        status, answer = HTTP_INTERNAL_ERROR, {"error": f"{type(exc).__name__}: {exc}"}
    await send_json(writer, status, answer)


async def handle_http(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    hub: Hub,
    planner: video_planner.Planner,
    handlers: Set[asyncio.Task],
) -> None:
    task = asyncio.current_task()
    handlers.add(task)
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT_S)
        try:
            method, path = parse_request_line(head)
        except ValueError:
            await send_text(writer, HTTP_BAD_REQUEST)
            return
        if method == "GET" and path == "/":
            await send_body(writer, HTTP_OK, "text/html; charset=utf-8", INDEX_PATH.read_bytes())
        elif method == "GET" and path == "/events":
            await stream_events(writer, hub)
        elif method == "GET" and path in ("/view", "/view/"):
            await send_file(writer, static_file(VIEW_DIR, "index.html"), head)
        elif method == "GET" and path.startswith(VIEW_PREFIX):
            await send_file(writer, static_file(VIEW_DIR, path[len(VIEW_PREFIX):]), head)
        elif method == "GET" and path.startswith(VIDEOS_PREFIX):
            await send_file(writer, video.package_file(planner.videos_dir, path[len(VIDEOS_PREFIX):]), head)
        elif method == "GET" and path == "/plan":
            await send_body(writer, HTTP_OK, "text/html; charset=utf-8", video_planner.PLAN_PATH.read_bytes())
        elif path.startswith("/api/"):
            await serve_api(reader, writer, head, method, path, planner)
        else:
            await send_text(writer, HTTP_NOT_FOUND)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError):
        pass
    except Exception:
        log.exception("HTTP handler failed")
    finally:
        handlers.discard(task)
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def close_http(server: asyncio.AbstractServer, handlers: Set[asyncio.Task]) -> None:
    server.close()
    # Newer Pythons wait for open connections, and SSE streams never end on their own.
    for task in list(handlers):
        task.cancel()
    await asyncio.gather(*handlers, return_exceptions=True)
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(server.wait_closed(), SHUTDOWN_TIMEOUT_S)


async def main(args: argparse.Namespace) -> None:
    make_session, source = session_factory(args)
    hub = Hub()
    status = Status(hub, source)
    bridge = Bridge(hub)
    planner = video_planner.Planner(hub.publish, hub.forget, args.videos_dir)
    planner.start()
    handlers: Set[asyncio.Task] = set()

    server = await asyncio.start_server(
        lambda r, w: handle_http(r, w, hub, planner, handlers), args.host, args.port, limit=MAX_HEADER_BYTES
    )
    log.info("Dashboard on http://%s:%d (watch via %s)", args.host, args.port, source)
    log.info("Video planner on http://%s:%d/plan (videos in %s)", args.host, args.port, args.videos_dir)
    try:
        await run_watch(make_session, hub, status, bridge)
    finally:
        planner.close()
        await close_http(server, handlers)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--address", help="connect to this BLE address")
    target.add_argument("--name", help="connect to the first watch whose name contains this (any case; a glob also works)")
    target.add_argument("--simulate", action="store_true", help="use the in-process simulated watch")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"listen address (default {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"listen port (default {DEFAULT_PORT})")
    parser.add_argument("--videos-dir", type=Path, default=video_planner.DEFAULT_VIDEOS_DIR,
                        help=f"video packages (default {video_planner.DEFAULT_VIDEOS_DIR})")
    parser.add_argument("--debug", action="store_true",
                        help=f"also log raw watch alerts and debug lines to {DEBUG_DIR}/debug-<time>.log")
    return parser.parse_args()


def debug_log() -> Path:
    """Debug lines from the hub and the watch library into a new file; the console stays at INFO."""
    DEBUG_DIR.mkdir(exist_ok=True)
    path = DEBUG_DIR / time.strftime("debug-%Y%m%d-%H%M%S.log")
    handler = logging.FileHandler(path)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    logging.getLogger().handlers[0].setLevel(logging.INFO)
    for name in DEBUG_LOGGERS:
        logging.getLogger(name).setLevel(logging.DEBUG)
        logging.getLogger(name).addHandler(handler)
    return path


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    cli = parse_args()
    if cli.debug:
        log.info("Debug log: %s", debug_log())
    try:
        asyncio.run(main(cli))
    except KeyboardInterrupt:
        log.info("Stopped")
    except OSError as exc:
        log.error("%s", exc)
