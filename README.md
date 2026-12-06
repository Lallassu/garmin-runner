# garmin-runner

Treadmill runs with a Garmin watch and a YouTube running video. The watch
streams live data over Bluetooth, the video plays at your running speed, and
a HUD shows pace, heart rate, zones, km splits and more. No phone and no
Garmin Connect during the run. Tested on a Forerunner 255 Music on Linux.

| Run view | Planner | Dashboard |
|---|---|---|
| ![Run view](screenshots/screen1.png) | ![Planner](screenshots/screen2.png) | ![Dashboard](screenshots/screen3.png) |

<sub>Video in the screenshots: [Virtual Running Video for Treadmill with Music - Scottish Beach Run](https://www.youtube.com/watch?v=Hnh-jk36hSY)
by [Virtual Scenic Running](https://www.youtube.com/channel/UCcq5AXbhRM3EYi9hQL0S7QQ),
[CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).</sub>

## Features

- Live speed, pace, distance, time, heart rate, HRV, cadence, steps and calories from the watch
- Video playback that follows your speed, plays at 1x while you run, or follows the activity's start and pause
- Graphs coloured by heart rate zone (zones read from the watch), km splits with an estimate for the current km, time in each zone
- Video planner: download YouTube videos for offline use (with a queue), thumbnails, playlists
- Keyboard mode to run without a watch

## Install

Needs Python 3.10+, BlueZ, ffmpeg and a browser that plays H.264.

```
python -m venv .venv
.venv/bin/pip install -e ./lib yt-dlp
```

## Use

1. Turn off Bluetooth on the phone: the watch serves one client at a time.
2. Start the hub and the run view:

```
.venv/bin/python run.py --name forerunner
```
Start using a --name matching the bluetooth device, but it can also be started with --address <device-address> instead, to not scan for the device.

3. Open http://127.0.0.1:8080/plan, paste a YouTube URL and press Download.
4. Press Run on the video, put the window on the TV and press F.
5. Start a run on the watch. The video plays as you run.

| Option | What |
|---|---|
| `--name TEXT` | watch whose Bluetooth name contains TEXT, any case. Without it: the first Garmin found |
| `--address ADDR` | watch at this Bluetooth address (skips the scan) |
| `--simulate` | simulated watch, to try it without one |
| `--video ID_OR_NAME` | start with this video |
| `--playlist` | start with the playlist from the planner |
| `--mode speed\|normal\|activity` | playback mode (default `speed`) |
| `--host`, `--port` | hub address (default 127.0.0.1:8080; `--host 0.0.0.0` for the phone on the LAN) |
| `--videos-dir DIR` | where videos are kept (default `videos/`) |
| `--no-browser` | do not open the run view |
| `--debug` | log raw watch messages to `logs/` |

Pages: `/` live dashboard, `/plan` videos and playlist, `/view` run view.

### Playback modes

| Mode | Video |
|---|---|
| `speed` | rate = your speed / 10 km/h (`[` `]` change the 10), pauses when you stop |
| `normal` | 1x while you run, pauses when you stop |
| `activity` | 1x while the watch activity runs, pauses when you pause it |

### Run view keys

| Key | What |
|---|---|
| H, ? | help |
| O | overlay full, compact, off |
| F | fullscreen |
| L | back to the video list |
| P | next playback mode |
| [ ] | slower / faster video (speed mode) |
| M | sound on/off |
| N, B | next / previous video in the playlist |
| Up, Down, Space | without a watch activity: speed, pause (K toggles keyboard mode) |
| click the bar | jump in the video |

`?hrmax=185` sets max HR until the watch sends its zones at activity start.

## How the watch data was found

Garmin does not document live activity data over Bluetooth. The protocol
library in `lib/` (a fork of [garmin-ble](https://github.com/gwerneckp/garmin-ble))
had heart rate, steps and other telemetry, but no running data. We captured
the Bluetooth traffic between the watch and Garmin Connect (Android HCI snoop
logs, then `tools/probe/`) and added:

- EventSharing alerts (`Smart` field 30): subscribe once per link, then the watch pushes them
- activity state (type 22), timer events start, pause and resume (type 19), running speed and grade (type 23)
- the activity setup sent at start, which carries the heart rate zones set on the watch
- raw alert discovery and `--debug` logging, to decode the types still unknown

Details: [lib/README.md](lib/README.md) and [docs/watch-alerts.md](docs/watch-alerts.md).

## Project

| Path | What |
|---|---|
| `run.py` | starts the hub and opens the run view |
| `dashboard/` | the hub (`server.py`), planner and run view. API: `dashboard/README.md` |
| `lib/` | fork of [garmin-ble](https://github.com/gwerneckp/garmin-ble) with live activity data |
| `tools/probe/` | protocol probe for reverse engineering |
| `docs/` | video package format, watch messages |

Tests: `.venv/bin/pip install -e './lib[dev]'`, then `.venv/bin/pytest lib/tests -q` and `python3 dashboard/test_planner.py`.

## Notes

- Downloading from YouTube is subject to YouTube's terms. Only download videos you are allowed to.
- Not affiliated with or endorsed by Garmin. Garmin and Forerunner are trademarks of Garmin Ltd.

## License

AGPL-3.0, see [LICENSE](LICENSE). `lib/` is a fork of
[garmin-ble](https://github.com/gwerneckp/garmin-ble) (AGPL-3.0).
