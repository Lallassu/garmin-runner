# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
This project is pre-1.0: the public API may still change between minor
versions, and breaking changes are called out explicitly.

## [Unreleased]

### Added

- **Live running data from EventSharing alerts.** Three new metrics,
  `metrics.ACTIVITY_STATE` (`ActivityState`: FIT sport and sub-sport, `active`),
  `metrics.ACTIVITY_TIMER` (`ActivityTimer`: FIT event type of start, pause and
  resume, with `paused`) and `metrics.RUNNING_SPEED` (`RunningSpeed`: speed, GPS speed, grade, `kmh`,
  `pace_s_per_km`). They are pushed as `Smart` field 30 alerts rather than on an
  MLR service, and are listed in `Metric.ALL_ACTIVITY`, not
  `Metric.ALL_TELEMETRY`, because they can stay silent when no activity runs.
  Subscriptions are restored after a reconnect like any other metric. A
  Forerunner 255 answers only the first subscribe request of a link, so the
  first alert metric subscribes every known alert type in one request.
- **`Watch.subscribe_alerts(*types)`** asks for raw alert types and returns each
  status. Alerts of a type that has no metric arrive as the new
  `EventSharingAlert` event, so undecoded types can be explored. Because of the
  one-request limit above, call it before subscribing to any alert metric.
- `AlertType` enum, `metrics.by_alert()`, and `examples/running_live.py`.
- The simulator answers EventSharing subscriptions and pushes both alerts
  (`fenix7` profile).
- **Heart rate zones.** The activity setup alert sent at activity start (type 19
  with only field 1) parses into `ActivityTimer(event_type=None, hr_zones=...)`:
  the low bounds of zones 1 to 5, then max HR.
- Every EventSharing alert is logged at debug level with its raw bytes.

### Changed

- A name pattern without glob characters (`Watch.named("forerunner")`) matches
  any part of the advert name, case and extra spaces ignored. Globs work as
  before.
- `Watch.subscribe_alerts` also delivers known alert types as
  `EventSharingAlert` events when nothing subscribed to their metric.

### Fixed

- A `REGISTER_ML` refusal without a handle byte, as a Forerunner 255 sends it,
  is decoded as a refusal. It was logged as an undecodable packet and the
  subscription waited 5 seconds for a timeout.
- A subscription released while the link was down is no longer restarted by the
  reconnect.

### Known gaps

- No EventSharing unsubscribe message is known. Unsubscribing stops publishing,
  but the watch keeps sending until the link drops. Those alerts are dropped.

## [0.3.2] - 2026-08-01

A sweep for the same class of defect as `Watch.capabilities` in 0.3.1:
surfaces that look informative but cannot be.

### Changed

- **`Battery.status` is `Optional[str]` and defaults to `None`.** It previously
  reported `"ok"` when the watch omitted the field, which claimed a healthy
  reading where there was no information at all.

- **`reconnect=` is validated.** Any value other than `"exponential"`,
  `"fixed"`, or `"off"` now raises `ValueError`. Previously anything that was
  not `"off"` silently meant `"exponential"`, so `reconnect="none"` reconnected.

- **`Watch.replay()` accepts `loop=`**, which restarts a capture when it runs
  out. The underlying support existed but no caller could reach it.

### Removed

- **The `Connected` event.** It was emitted during connection setup, before any
  consumer of `watch.events()` could exist, so it could never be observed. A
  session returning a `Watch` at all is the signal that the link is up.

- **Unused API:** `Checklist.from_flags()`, `Watch.send()`,
  `SimulatedTransport.resume()`, and `Metric.description`. None had any reader
  in the library, tests, examples, or README.

### Fixed

- The API tour example no longer performs a live BLE scan when run in its
  default simulated mode, which took 30 seconds and behaved differently
  depending on what was in the room. It also writes its capture to a temp path
  rather than the working directory.

## [0.3.1] - 2026-08-01

### Removed

- **`Watch.capabilities`.** It looked like device introspection but returned
  every metric unconditionally over BLE, because the GFDI protocol has no
  capability query. Answering "everything" when the truth is "I cannot know"
  invited callers to trust it and then fail at `subscribe()` anyway.

  There is no reliable way to probe for support either. A watch that lacks a
  sensor may accept the service registration and never send data, so
  subscribing is the only real test. Migrate by handling the refusal where it
  happens:

  ```python
  # before
  if metrics.SPO2 in watch.capabilities:
      await watch.subscribe(metrics.SPO2)

  # after
  try:
      await watch.subscribe(metrics.SPO2)
  except ServiceUnavailable as exc:
      print(f"not available: {exc.reason}")
  ```

- **Python 3.9 support.** 3.9 reached end of life in October 2025. The minimum
  is now 3.10.

### Added

- **`MetricUnavailable` event.** `stream_all()` skips metrics the watch declines
  so that one refusal cannot end the whole stream, but it used to swallow them
  into a log line, leaving callers unable to learn what they were not
  receiving. It now emits an event instead:

  ```python
  async for event in watch.events():
      if isinstance(event, events.MetricUnavailable):
          print(f"{event.metric.name} declined: {event.reason}")
  ```

A declined metric therefore surfaces three ways, each at the moment of refusal:
`ServiceUnavailable` from `subscribe()`, `MetricUnavailable` from
`stream_all()`, and `Missing(supported=False)` from `collect()`.

## [0.3.0] - 2026-08-01

Replaced `GarminClient` with the `Watch` API.

### Added

- **`Watch`**, an async context manager that owns the whole session: connecting,
  the GFDI handshake, the keep-alive heartbeat, reconnection, and teardown.
- **Typed metrics.** Readings are frozen dataclasses with named fields.
  Subscribing to a metric registers and starts its service, so the service
  code, the event name, and the parser can no longer disagree.
- **An exception hierarchy.** `WatchNotFound` carries the devices the scan did
  see, `HandshakeError` names the stage it stopped at, and `ServiceUnavailable`
  is raised when the watch declines a registration.
- **Awaitable protobuf requests**, correlated by request id so several can be in
  flight. The `Smart` envelope is derived from the compiled descriptors, making
  53 service message types routable with no per-service code.
- **A transport layer** with three backends: real BLE, an in-process simulator
  that speaks the protocol, and replay of recorded captures. Examples and tests
  run with no hardware.
- **Frame tracing and diagnostics.** `watch.record(path)` writes a capture that
  `Watch.replay(path)` reads back.
- **`DEVICE_INFORMATION` parsing**, so model, firmware, and the watch's own max
  packet size are known rather than guessed.

### Fixed

- Service registration is confirmed against the watch's `REGISTER_ML_RESP`
  rather than assumed after a fixed sleep, so a refused registration no longer
  looks identical to a successful one.
- Concurrent subscribes to one metric issued two `REGISTER_ML_REQ`s; the second
  clobbered the first's waiter, so the first timed out on a service the watch
  had accepted.
- The subscription reference count was read-modify-written across an `await`,
  so two subscribers could leave it at one and the first release would stop a
  stream the second still wanted.
- MLR handles of `0x80` and above set the flag bit and decoded back as a
  different handle, silently misrouting packets.
- `async def` telemetry handlers were dropped as un-awaited coroutines and
  never ran.

### Removed

- `GarminClient`, `GarminClientBase`, and `ProtobufHandler`. `cobs`, `crc`, and
  `gfdi` moved under `garmin_ble.protocol`.

[0.3.2]: https://github.com/gwerneckp/garmin-ble/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/gwerneckp/garmin-ble/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/gwerneckp/garmin-ble/compare/v0.2.3...v0.3.0
