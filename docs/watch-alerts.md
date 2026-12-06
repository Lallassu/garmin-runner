# What the watch sends

Besides the MLR telemetry services the library already had, the watch pushes
EventSharing alerts (`Smart` field 30) once subscribed:

| Type | Metric | Content |
|---|---|---|
| 19 | `ACTIVITY_TIMER` | FIT event type: 0 start/resume, 1 pause, 9 at start; at start also the activity setup with the heart rate zones |
| 22 | `ACTIVITY_STATE` | FIT sport and sub-sport, 255 = no activity |
| 23 | `RUNNING_SPEED` | speed in 1/256 m/s, GPS speed, grade |

The watch answers only the first subscribe request on a link. Accepted but
not decoded yet: 1, 4, 5, 6, 20, 21, 24. Distance and cadence are computed in
the dashboard from speed and the step count. `run.py --debug` logs every raw
alert to `logs/`.
