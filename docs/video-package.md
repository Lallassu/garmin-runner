# Video package format, version 1

The planner saves a running POV video (`POST /api/video/download`, downloaded
with yt-dlp) as a package in `videos/<id>/` at the repo root (ignored by
git). The run view plays it. The id is `YYYYMMDD-xxxxxx` (date and 6 hex
digits). JSON files are UTF-8. Readers ignore fields they do not know, so
new optional fields keep the version.

## Files

| File | What |
|---|---|
| `video.json` | metadata, written when the download is done |
| `video.mp4` | the video |
| `build.json` | download state, written when queued and kept after |
| `thumb.jpg` | thumbnail, 320 px wide, optional |

### video.json

```json
{
  "version": 1,
  "id": "20261205-e473ca",
  "name": "Zushi run",
  "created": "2026-12-05T22:00:36+01:00",
  "title": "Trail of 1 hour running footage",
  "duration_s": 237,
  "video": {"file": "video.mp4", "width": 1920, "height": 1080, "fps": 29.97},
  "source": {"url": "https://www.youtube.com/watch?v=xykmh5pwk1E",
             "page": "https://www.youtube.com/watch?v=xykmh5pwk1E",
             "site": "Youtube", "video_id": "xykmh5pwk1E", "uploader": "Mitch Rock Running"},
  "attribution": ["Video: Trail of 1 hour running footage by Mitch Rock Running, https://www.youtube.com/watch?v=xykmh5pwk1E"]
}
```

`name` is the name given in the planner, or the title. `duration_s`,
`video` and `source` come from the site and can be null. The run view shows
`attribution` at the bottom of the screen. Packages made before the rename
from `routes/` also have `"kind": "video"`; readers ignore it.

### video.mp4

At most 1080p, H.264 + AAC when the site has it, otherwise the best other
codecs merged into mp4. The hub serves it with HTTP Range support, so the
player can seek.

### build.json

```json
{"state": "done", "step": "merge", "progress": 1.0, "error": null,
 "url": "https://www.youtube.com/watch?v=xykmh5pwk1E", "name": "Zushi run",
 "queued": "2026-12-05T22:00:30.512345+01:00"}
```

`state` is `"queued"`, `"building"`, `"done"` or `"failed"`. A new download
starts as `"queued"` (step null) and waits in a FIFO queue, ordered by
the `queued` time. The hub downloads one at a time. At hub start, packages
still `"queued"` go back in the queue in that order. `url` and `name` are
what the planner was given (`name` can be empty). The steps are `video`,
`audio` and `merge`. `error` holds the last yt-dlp `ERROR:` line,
`"interrupted"` or `"cancelled"`. The download runs in
`videos/<id>/.download/`, which is removed when it fails, and at hub start
when the hub stopped during a download. A failed package then holds only
`build.json`. Deleting a queued package removes it from the queue. Deleting
the running one kills yt-dlp and its ffmpeg, then removes the package.

### thumb.jpg

One JPEG frame about 10 % into the video (at least 1 s in, at most half of
a short video), 320 px wide. The hub makes it after a download, and at
start for finished packages without one. A failed thumbnail is logged and
does not fail the download. The planner shows a blank box then.

## Playlist

The planner's playlist is `videos/playlist.json`, next to the packages:

```json
{"version": 1, "ids": ["20261205-e473ca", "20261205-535a76", "20261205-e473ca"]}
```

`ids` are package ids in play order, at most 100. An id can repeat. At hub
start, ids of packages that are gone or not finished are dropped. Deleting
a package removes it from the list.

## Live feed messages

While a download runs, the hub publishes on the SSE stream:

```json
{"metric": "build_progress", "t": 1796471765439, "id": "20261205-a1b2c3",
 "state": "building", "step": "video", "progress": 0.42, "error": null}
```

When a video is selected in the planner (Run or Select), the hub publishes:

```json
{"metric": "video_selected", "t": 1796471765439, "id": "20261205-a1b2c3", "mode": "speed"}
```

`mode` is `"speed"` (the playback rate follows the runner's speed) or
`"normal"` (1x while the runner runs) or `"activity"` (1x while the watch
activity runs, paused or stopped otherwise, whatever the speed). A run view without `?video=` loads
that video in that mode. New SSE clients get the latest `video_selected` in
their snapshot.

When the playlist is selected (Run playlist), the message also has the ids
and `id` is the first of them:

```json
{"metric": "video_selected", "t": 1796471765439, "id": "20261205-e473ca", "mode": "speed",
 "playlist": ["20261205-e473ca", "20261205-535a76", "20261205-e473ca"]}
```

The run view then plays the videos in order and goes on to the next one
when a video ends, without resetting the run.
