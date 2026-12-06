# activity_probe

Debug script that logs everything a Garmin watch sends over BLE while you run.
Goal: find out if the Forerunner 255 exposes live speed, pace, distance,
cadence or GPS, so it can be added to `garmin_ble` later.

After connecting it logs device info, dumps GATT (reads readable chars,
subscribes to SIG HR, RSC, CSC, Location/Navigation and Fitness Machine),
subscribes to all known metrics, and probes MLR service codes 2-63 (skips
GFDI, REGISTRATION and known codes). Accepted codes are started and their raw
frames logged. Every GFDI message, library event and typed marker is logged.

## Setup (on the host)

    python -m venv .venv && .venv/bin/pip install -e ./lib

Unpair the watch from the phone first, or turn off Bluetooth on the phone.
The watch accepts only one BLE client.

## Run

    .venv/bin/python tools/probe/activity_probe.py                     # discover
    .venv/bin/python tools/probe/activity_probe.py --name 'Forerunner*'
    .venv/bin/python tools/probe/activity_probe.py --address AA:BB:CC:DD:EE:FF
    .venv/bin/python tools/probe/activity_probe.py --simulate          # dry run

Other flags: `--probe-range 2-127`, `--include-known`, `--out DIR`,
`--no-gatt`, `--no-known`. Ctrl+C stops and prints a summary.

## Suggested test session

1. Connect and stay idle for 1 minute. Wait for the probe table to print.
2. Type `idle done` + Enter.
3. Go outdoors, start a run with GPS. Type `run started` when the timer starts.
4. Type `lap` at each lap press.
5. Stop and save the run on the watch. Type `stopped`.
6. Wait 1 minute (activity sync may show up as GFDI traffic), then Ctrl+C.

## Output

`tools/probe/logs/<timestamp>.jsonl` is the probe log, one JSON object per line.
`tools/probe/logs/<timestamp>.gble` is the library capture, replay it with
`Watch.replay(path)`.

## EventSharing test

Subscribe to the watch's EventSharing alerts (Smart field 30). Types 22
(activity state) and 23 (running algorithm input, has speed) are what a
watch sends to an HRM 600. Format from openrd-ble-running-dynamics.

    .venv/bin/python tools/probe/activity_probe.py --address <ADDR> \
      --no-gatt --no-probe --no-known --es both

`--es-types 1-40` asks for a range; the subscribe response lists a status
per type, so it shows which types the watch supports.
