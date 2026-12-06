# Garmin live dashboard

A small web page that shows everything a Garmin watch streams through `garmin_ble`:
speed, pace, estimated distance and activity state for a run, plus heart rate,
HRV, stress, SpO2, respiration, steps, calories, intensity minutes, body battery
and the accelerometer. `server.py` uses only the standard library and
`garmin_ble`. It serves `index.html` and pushes live data with Server-Sent Events.

## Run

From the repository root:

```sh
.venv/bin/python dashboard/server.py --address <ADDR>
```

Then open http://127.0.0.1:8080.

Other options:

- `--name 'Forerunner*'` connects to the first watch whose name matches. With no
  `--address`, `--name` or `--simulate`, the server scans for any Garmin watch.
- `--simulate` uses the in-process simulated watch, so you can try the page
  without hardware.
- `--host 0.0.0.0` lets you open the page from a phone on the same Wi-Fi, at
  `http://<this computer's IP>:8080`. This exposes the dashboard to everyone on
  the LAN. There is no login.
- `--port` changes the port (default 8080).
- `--videos-dir DIR` is where videos are downloaded and listed (default
  `videos/` at the repository root).

The phone must not be connected to the watch over Bluetooth (turn off Bluetooth
on the phone or close Garmin Connect). The watch talks to one host at a time.

Ctrl+C stops the server and disconnects from the watch.

Distance is an estimate: the server integrates the watch's speed over time. It
resets when an activity starts.

## Video planner

http://127.0.0.1:8080/plan (also linked from the dashboard header). Paste a
YouTube running POV URL, add a name if you want one and press Download. The
hub downloads it with yt-dlp (`.venv/bin/pip install yt-dlp`, needs ffmpeg).
Downloads wait in a queue and run one at a time, in order. Queued downloads
are listed with their place in line and Remove. Delete (Cancel) on the
running download stops it and the queue moves on. Queued downloads survive
a hub restart. Downloaded videos are listed with a thumbnail, Run, Select
and Delete. Failed or interrupted downloads are listed with their error and
Delete. The playback mode next to the list (follow my speed, normal speed while I run, or normal speed while the activity runs)
goes with Run and Select. Select tells an open run view to load the video.
+ Playlist adds a video to the playlist (saved in `videos/playlist.json`).
Run playlist selects the whole playlist: the run view plays it in order.
The planner works with no watch connected. Downloading is subject to
YouTube's terms of service.

Packages go to `videos/` at the repository root (ignored by git), or to
`--videos-dir DIR`. The format is in `docs/video-package.md`.

Endpoints (JSON in and out, request bodies at most 16 KiB):

| Method and path | Body | Answer |
|---|---|---|
| `GET /plan` | | the planner page |
| `POST /api/video/download` | `{"url", "name"}` | `{"id"}`. Adds the download to the queue (state `queued`). 500 when yt-dlp is missing |
| `GET /api/videos` | | `{"videos": [{"id", "name", "duration_s", "created", "state", "progress", "error", "thumb", "position"}], "selected", "selected_playlist", "mode", "building", "playlist"}`. `position` is the place in the queue (1 is next), else null. `thumb` tells if `thumb.jpg` exists |
| `POST /api/video/select` | `{"id", "mode"}` | `{"id", "name", "mode"}`, and a `video_selected` message on `/events`. `mode` is `speed` (default), `normal` or `activity` |
| `PUT /api/playlist` | `{"ids"}` | `{"playlist"}`. Replaces the playlist: at most 100 ids of downloaded videos, repeats allowed. 404 for an id that is not a downloaded video |
| `POST /api/playlist/select` | `{"mode"}` | `{"id", "playlist", "mode"}`, and a `video_selected` message with `playlist`. 404 when the playlist is empty |
| `DELETE /api/video/<id>` | | `{"deleted"}`. A queued video leaves the queue. The running download is stopped first. The video leaves the playlist, and a selection that holds it is cleared |
| `GET /videos/<id>/<file>` | | `video.json`, `build.json`, `thumb.jpg` or `video.mp4` (with Range support) |

Errors answer `{"error": "..."}` with 400 (bad input), 404, 413 (body too
large) or 500.

Messages on `/events` from the planner:

- `build_progress`: `{"id", "step", "progress", "state", "error"}` while a
  download runs. `state` is `building`, `done` or `failed` (error
  `cancelled` when it was deleted while running).
- `video_selected`: `{"id", "mode"}`, plus `"playlist": [ids]` when a
  playlist was selected (`id` is its first video). New clients get the
  latest one in the snapshot. Deleting the selected video (or one in the
  selected playlist) removes it from the snapshot.

Check the planner API offline: `python3 dashboard/test_planner.py`.
