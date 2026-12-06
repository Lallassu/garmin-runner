#!/usr/bin/env python3
"""Log everything a Garmin watch sends over BLE while an activity runs.

Probes unknown MLR service codes, dumps GATT, streams known metrics and logs
every GFDI message, so a run can be searched for speed, pace, distance,
cadence and GPS data afterwards.
"""

import argparse
import asyncio
import functools
import json
import logging
import signal
import sys
import threading
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List

from garmin_ble import (
    Direction,
    FrameKind,
    GarminMessage,
    GarminService,
    Metric,
    ServiceUnavailable,
    Watch,
)
from garmin_ble import events as ev
from garmin_ble.constants import RequestType
from garmin_ble.logging import configure
from garmin_ble.metrics import ACCELEROMETER, service_label
from garmin_ble.protocol import gfdi, mlr

import eventsharing as es

START = b"\x01"
REFUSAL_LEN = 13
STOP = b"\x00"
NEVER_PROBE = {int(GarminService.GFDI), int(GarminService.REGISTRATION)}
KNOWN_CODES = {int(s) for s in GarminService} - NEVER_PROBE
MAX_SERVICE_CODE = 0x7FFF  # packed as a signed int16 in REGISTER_ML_REQ
PROTOBUF_TYPES = {int(GarminMessage.PROTOBUF_REQUEST), int(GarminMessage.PROTOBUF_RESPONSE)}
QUIET_METRICS = {ACCELEROMETER.name}
GATT_TIMEOUT = 5.0
CONSOLE_WIDTH = 160
DEFAULT_MARK = "mark"
ES_REQUEST_ID = 0x0E50
ES_FIRST_COUNTER = 0x0100
ES_FIRST_SEQUENCE = 1
ES_SETTLE = 3.0
HINT = "Type a note + Enter to mark (e.g. 'run started', 'lap', 'stopped'). Ctrl+C to quit."


def sig_uuid(short: int) -> str:
    return f"0000{short:04x}-0000-1000-8000-00805f9b34fb"


SIG_NOTIFY = {
    sig_uuid(0x180D): "heart_rate",
    sig_uuid(0x1814): "running_speed_cadence",
    sig_uuid(0x1816): "cycling_speed_cadence",
    sig_uuid(0x1819): "location_navigation",
    sig_uuid(0x1826): "fitness_machine",
}


class Log:
    def __init__(self, path: Path):
        self.path = path
        self.fh = path.open("w", encoding="utf-8")
        self.counts: Dict[str, Counter] = defaultdict(Counter)

    def emit(self, kind: str, msg: str, echo: bool = True, **fields) -> None:
        now = datetime.now().astimezone()
        entry = {"t": now.isoformat(timespec="milliseconds"), "mono": time.monotonic(), "kind": kind, **fields}
        self.fh.write(json.dumps(entry, default=str) + "\n")
        self.fh.flush()
        if echo:
            line = f"{now:%H:%M:%S}.{now.microsecond // 1000:03d} {kind:<6} {msg}".replace("\n", " ")
            print(line.encode("ascii", "replace").decode("ascii")[:CONSOLE_WIDTH], flush=True)

    def close(self) -> None:
        self.fh.close()


@dataclass
class State:
    accepted: Dict[int, int] = field(default_factory=dict)  # code -> handle
    status: Dict[int, int] = field(default_factory=dict)  # code -> last REGISTER_ML_RESP status
    tasks: List[asyncio.Task] = field(default_factory=list)


# Hooks installed on the class so they also see the handshake.


def hook_gfdi(log: Log) -> None:
    original = Watch._on_gfdi_message

    def wrapper(self, message):
        try:
            log_gfdi(log, message)
        except Exception as exc:
            log.emit("error", f"gfdi log failed: {exc}", error=repr(exc))

        # The library would ACK a compact frame with a plain 5000 RESPONSE; Garmin expects a compact ACK.
        if es.is_compact(message.type):
            if message.type & es.KIND_MASK != es.COMPACT_ACK:
                self._schedule(self._reflex_gfdi(es.compact_ack(message.type)))
            return
        original(self, message)

    Watch._on_gfdi_message = wrapper


def hook_record(path: Path) -> None:
    original = Watch._connect
    started = False

    async def connect(self):
        nonlocal started
        if not started:
            started = True
            self.record(path)
        await original(self)

    Watch._connect = connect


def log_gfdi(log: Log, message) -> None:
    fields = {"type": message.type, "name": message.name, "len": len(message.payload), "hex": message.payload.hex()}
    if message.type in PROTOBUF_TYPES:
        frame = gfdi.parse_protobuf_frame(message)
        if frame is not None:
            fields.update(
                request_id=frame.request_id,
                offset=frame.data_offset,
                total=frame.total_length,
                proto_hex=frame.proto_bytes.hex(),
            )
    proto = fields.get("proto_hex")
    if es.is_compact(message.type):
        parts = es.compact_parts(message.type, message.payload)
        proto = parts.pop("proto").hex()
        fields.update(name=f"compact_{parts['kind']:#04x}", **parts)

    summary = message.payload.hex()
    if proto:
        tree = es.decode(bytes.fromhex(proto))
        if tree is not None:
            fields["decoded"] = es.render(tree)
            summary = fields["decoded"]

    log.counts["gfdi"][fields["name"]] += 1
    log.emit("gfdi", f"{fields['name']} len={len(message.payload)} {summary}", **fields)


def log_info(log: Log, info) -> None:
    fields = asdict(info) if is_dataclass(info) else {"info": str(info)}
    log.emit("info", f"device {info}", **fields)


# Frames, events, stdin


def is_refusal(raw: bytes) -> bool:
    # The FR255 drops the handle byte when it refuses, so mlr.decode_packet sees it as too short.
    return len(raw) == REFUSAL_LEN and raw[0] == mlr.CONTROL_HANDLE and raw[1] == RequestType.REGISTER_ML_RESP


def frame_handler(watch: Watch, log: Log, state: State):
    def handler(frame) -> None:
        if frame.direction is not Direction.RX:
            return
        if frame.kind is FrameKind.CONTROL:
            log.counts["control"][frame.raw[1] if len(frame.raw) > 1 else None] += 1
            log.emit("control", f"h={frame.handle} {frame.raw.hex()}", handle=frame.handle, hex=frame.raw.hex())
            reply = mlr.decode_packet(frame.raw)
            if isinstance(reply, mlr.RegisterMlResponse):
                state.status[reply.service] = reply.status
            elif is_refusal(frame.raw):
                state.status[int.from_bytes(frame.raw[10:12], "little")] = frame.raw[12]
            return

        code = watch._service_for_handle(frame.handle)
        if frame.kind is not FrameKind.UNKNOWN and code not in state.accepted:
            return

        body = frame.raw[1:]
        log.counts["frame"][code] += 1
        log.emit(
            "frame",
            f"code={code} h=0x{frame.handle:02x} len={len(body)} {body.hex()}",
            code=code, handle=frame.handle, len=len(body), hex=body.hex(),
        )

    return handler


async def watch_events(watch: Watch, log: Log, state: State, args) -> None:
    async for event in watch.events():
        fields = {"event": type(event).__name__}
        if isinstance(event, ev.ProtobufReceived) and event.message is not None:
            fields["message"] = str(event.message)
        log.emit("event", str(event), **fields)

        if isinstance(event, ev.DeviceIdentified):
            log_info(log, event.info)
        elif isinstance(event, ev.Reconnected):
            state.tasks.append(asyncio.create_task(restore(watch, log, state, args)))


def read_stdin(loop: asyncio.AbstractEventLoop, log: Log) -> None:
    def pump() -> None:
        for line in sys.stdin:
            note = line.strip() or DEFAULT_MARK
            try:
                loop.call_soon_threadsafe(functools.partial(log.emit, "marker", note, text=note))
            except RuntimeError:
                return

    threading.Thread(target=pump, daemon=True).start()


# Steps


async def gatt(watch: Watch, log: Log) -> None:
    transport = watch._transport
    client = getattr(transport, "_client", None)
    if client is None:
        log.emit("gatt", "no BLE client (simulated), skipped")
        return

    skip = {str(transport._rx_char).lower(), str(transport._tx_char).lower()}
    try:
        for service in client.services:
            log.emit("gatt", f"service {service.uuid} {service.description}", uuid=service.uuid, what="service")
            for char in service.characteristics:
                await gatt_char(client, service, char, skip, log)
    except Exception as exc:
        log.emit("error", f"gatt dump failed: {exc}", error=repr(exc))


async def gatt_char(client, service, char, skip, log: Log) -> None:
    props = list(char.properties)
    uuid = char.uuid.lower()
    log.emit("gatt", f"  char {uuid} h={char.handle} {','.join(props)}", uuid=uuid, service=service.uuid, handle=char.handle, props=props, what="char")
    if uuid in skip:
        log.emit("gatt", f"  char {uuid} used by GFDI transport, not touched", uuid=uuid, what="skip")
        return

    if "read" in props:
        try:
            value = await asyncio.wait_for(client.read_gatt_char(char), GATT_TIMEOUT)
            log.emit("gatt", f"  read {uuid} {bytes(value).hex()}", uuid=uuid, hex=bytes(value).hex(), what="read")
        except Exception as exc:
            log.emit("error", f"read {uuid} failed: {exc}", uuid=uuid, error=repr(exc))

    sig = SIG_NOTIFY.get(service.uuid.lower())
    if sig and ("notify" in props or "indicate" in props):
        def on_notify(_sender, data: bytearray, uuid=uuid) -> None:
            log.counts["gatt"][uuid] += 1
            log.emit("gatt", f"notify {sig} {uuid} {bytes(data).hex()}", uuid=uuid, sig=sig, hex=bytes(data).hex(), what="notify")

        try:
            await client.start_notify(char, on_notify)
            log.emit("gatt", f"  subscribed {uuid}", uuid=uuid, what="subscribed")
        except Exception as exc:
            log.emit("error", f"start_notify {uuid} failed: {exc}", uuid=uuid, error=repr(exc))


async def known(watch: Watch, log: Log, state: State) -> None:
    ok = []
    for metric in Metric.ALL_TELEMETRY:
        try:
            await watch.subscribe(metric)
            ok.append(metric)
            log.emit("metric", f"{metric.name} subscribed", metric=metric.name, result="subscribed")
        except ServiceUnavailable as exc:
            log.emit("metric", f"{metric.name} unavailable: {exc.reason}", metric=metric.name, result="unavailable")
        except Exception as exc:
            log.emit("error", f"subscribe {metric.name} failed: {exc}", metric=metric.name, error=repr(exc))
    if ok:
        state.tasks.append(asyncio.create_task(readings(watch, log, ok)))


async def readings(watch: Watch, log: Log, wanted: List[Metric]) -> None:
    async for reading in watch.stream_all(*wanted):
        name = reading.metric.name
        log.emit("metric", f"{name}: {reading}", echo=name not in QUIET_METRICS, metric=name, value=str(reading), repr=repr(reading))


async def probe_one(watch: Watch, code: int, log: Log, state: State, start: bool) -> None:
    if code in watch._handles:
        log.emit("probe", f"code={code} already registered", code=code, result="already")
        return

    state.status.pop(code, None)
    try:
        ok = await watch._register_service(code)
        handle = watch._handles.get(code)
        if ok and handle is not None:
            state.accepted[code] = handle
            if start:
                await watch._write(START, FrameKind.CONTROL, handle=handle)
    except Exception as exc:
        log.emit("error", f"probe code={code} failed: {exc}", code=code, error=repr(exc))
        return

    status = state.status.get(code)
    result = "accepted" if code in state.accepted else ("refused" if status is not None else "timeout")
    handle = state.accepted.get(code)
    where = f" handle=0x{handle:02x}" if handle is not None else ""
    log.emit("probe", f"code={code} {result}{where} status={status}", code=code, result=result, handle=handle, status=status)


async def probe(watch: Watch, codes: List[int], log: Log, state: State, start: bool) -> None:
    log.emit("probe", f"probing {len(codes)} codes {codes[0] if codes else '-'}..{codes[-1] if codes else '-'}", codes=codes)
    for code in codes:
        await probe_one(watch, code, log, state, start)
    print_accepted(log, state)


async def eventsharing(watch: Watch, log: Log, args) -> None:
    proto = es.subscribe_request(args.es_types)
    log.emit("es", f"subscribe types={args.es_types} proto={proto.hex()}", types=args.es_types, proto=proto.hex())

    if args.es in ("standard", "both"):
        frame = gfdi.GfdiMessageBuilder.build_protobuf_request(ES_REQUEST_ID, 0, len(proto), proto)
        log.emit("es", f"sent PROTOBUF_REQUEST id={ES_REQUEST_ID:#06x}", mode="standard")
        await watch._send_gfdi(frame)
        await asyncio.sleep(ES_SETTLE)

    if args.es in ("compact", "both"):
        frame = es.compact_frame(es.COMPACT_REQUEST, ES_FIRST_SEQUENCE, ES_FIRST_COUNTER, proto)
        log.emit("es", f"sent compact seq={ES_FIRST_SEQUENCE} counter={ES_FIRST_COUNTER:#06x}", mode="compact")
        await watch._send_gfdi(frame)


async def restore(watch: Watch, log: Log, state: State, args) -> None:
    if not args.no_gatt:
        await gatt(watch, log)
    for code in list(state.accepted):
        await probe_one(watch, code, log, state, not args.no_start)


async def setup(watch: Watch, log: Log, state: State, args) -> None:
    if not args.no_gatt:
        await gatt(watch, log)
    if not args.no_known:
        await known(watch, log, state)
    if args.es:
        await eventsharing(watch, log, args)
    if not args.no_probe:
        await probe(watch, args.probe_range, log, state, not args.no_start)


async def stop_probed(watch: Watch, log: Log, state: State) -> None:
    for code in state.accepted:
        handle = watch._handles.get(code)
        if handle is None or not watch.is_connected:
            continue
        try:
            await watch._write(STOP, FrameKind.CONTROL, handle=handle)
        except Exception as exc:
            log.emit("error", f"stop code={code} failed: {exc}", code=code, error=repr(exc))


# Output


def print_accepted(log: Log, state: State) -> None:
    print(f"\n{'code':>5} {'handle':>6} {'frames':>7}  label")
    for code, handle in sorted(state.accepted.items()):
        print(f"{code:>5} 0x{handle:04x} {log.counts['frame'][code]:>7}  {service_label(code)}")
    if not state.accepted:
        print("  (no codes accepted)")
    print()


def summary(log: Log, state: State) -> None:
    print("\n== accepted codes ==")
    print_accepted(log, state)
    for name in ("frame", "gfdi", "gatt"):
        counts = log.counts[name]
        print(f"== {name} counts ==")
        for key, count in sorted(counts.items(), key=lambda kv: -kv[1]):
            print(f"  {key}: {count}")
        if not counts:
            print("  (none)")
    log.emit("info", "summary", echo=False, accepted=state.accepted, counts={k: dict(v) for k, v in log.counts.items()})


# Main


def code_range(spec: str) -> List[int]:
    lo, _, hi = spec.partition("-")
    try:
        first, last = int(lo), int(hi or lo)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected N or N-M, got {spec!r}") from None
    if not 0 <= first <= last <= MAX_SERVICE_CODE:
        raise argparse.ArgumentTypeError(f"range must be within 0-{MAX_SERVICE_CODE}")
    return list(range(first, last + 1))


def type_list(spec: str) -> List[int]:
    out: List[int] = []
    for part in spec.split(","):
        out.extend(code_range(part.strip()))
    return out


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = p.add_mutually_exclusive_group()
    target.add_argument("--address", help="BLE address of the watch")
    target.add_argument("--name", help="glob on the advert name, e.g. 'Forerunner*'")
    target.add_argument("--simulate", action="store_true", help="use Watch.simulated()")
    p.add_argument("--probe-range", type=code_range, default=code_range("2-63"), help="service codes, default 2-63")
    p.add_argument("--include-known", action="store_true", help="also probe known GarminService codes")
    p.add_argument("--out", type=Path, default=Path("tools/probe/logs"), help="log directory")
    p.add_argument("--no-gatt", action="store_true", help="skip the GATT dump")
    p.add_argument("--no-known", action="store_true", help="do not subscribe to known metrics")
    p.add_argument("--no-probe", action="store_true", help="do not probe unknown service codes")
    p.add_argument("--no-start", action="store_true", help="register probed codes but do not start them")
    p.add_argument("--es", choices=("standard", "compact", "both"), help="send an EventSharing subscribe request")
    p.add_argument("--es-types", type=type_list, default=type_list("22,23"), help="alert types, e.g. 22,23 or 1-40")
    p.add_argument("--debug", action="store_true", help="library and bleak debug logs on stderr")
    args = p.parse_args()

    skip = NEVER_PROBE if args.include_known else NEVER_PROBE | KNOWN_CODES
    args.probe_range = [c for c in args.probe_range if c not in skip]
    return args


def open_session(args):
    if args.simulate:
        return Watch.simulated()
    if args.address:
        return Watch.at(args.address)
    if args.name:
        return Watch.named(args.name)
    return Watch.discover()


async def run(args) -> None:
    args.out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log = Log(args.out / f"{stamp}.jsonl")
    capture = args.out / f"{stamp}.gble"
    state = State()
    hook_gfdi(log)
    hook_record(capture)

    loop = asyncio.get_running_loop()
    print(f"log: {log.path}\ncapture: {capture}\n{HINT}\n")
    read_stdin(loop, log)
    log.emit("info", f"connecting to {args.address or args.name or 'first Garmin found'}...")

    try:
        async with open_session(args) as watch:
            log_info(log, watch.info)
            watch.on_frame(frame_handler(watch, log, state))

            stop = asyncio.Event()
            loop.add_signal_handler(signal.SIGINT, stop.set)
            state.tasks.append(asyncio.create_task(watch_events(watch, log, state, args)))
            state.tasks.append(asyncio.create_task(setup(watch, log, state, args)))

            await stop.wait()
            loop.remove_signal_handler(signal.SIGINT)
            for task in state.tasks:
                task.cancel()
            await asyncio.gather(*state.tasks, return_exceptions=True)
            await stop_probed(watch, log, state)
    except Exception as exc:
        log.emit("error", f"session failed: {exc}", error=repr(exc))
    finally:
        summary(log, state)
        log.close()


def main() -> None:
    args = parse_args()
    if args.debug:
        configure(level=logging.DEBUG)
        logging.getLogger("bleak").setLevel(logging.DEBUG)
        logging.getLogger("bleak").addHandler(logging.StreamHandler())
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
