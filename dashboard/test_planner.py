#!/usr/bin/env python3
"""Checks for the video planner API, offline. Run: python3 dashboard/test_planner.py"""

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import planner as P

WAIT_S = 30.0
VIDEO_URL = "https://www.youtube.com/watch?v=abcdefghijk"
VIDEO_BYTES = b"fake mp4"
ERROR = "[youtube] abcdefghijk: This video is unavailable"

CLIP_S = 3

# Stands in for yt-dlp: argv[1] is "ok", "fail" or "slow", argv[2] a control dir, the rest the real yt-dlp arguments.
# Every run appends its URL to <ctl>/order. "slow" starts a child and waits for <ctl>/go.
FAKE_YTDLP = '''
import json, subprocess, sys, time
from pathlib import Path
mode, ctl, args = sys.argv[1], Path(sys.argv[2]), sys.argv[3:]
work = Path(args[args.index("-P") + 1])
assert args[-2] == "--", args
with (ctl / "order").open("a") as order:
    order.write(args[-1] + "\\n")
if mode == "slow":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (ctl / "child").write_text(str(child.pid))
    while not (ctl / "go").exists():
        time.sleep(0.02)
    child.kill()
(work / "video.info.json").write_text(json.dumps({"title": "Morning  run", "duration": 61.5, "uploader": "Me",
                                                  "webpage_url": args[-1], "id": "abcdefghijk"}))
(work / "video.f137.mp4.part").write_bytes(b"partial")
print("@progress 50 100 NA avc1.640028", flush=True)
if mode == "fail":
    print("ERROR: [youtube] abcdefghijk: This video is unavailable", flush=True)
    sys.exit(1)
print("@progress 100 NA 100 avc1.640028")
print("@progress 5 10 NA none")
print("[Merger] Merging formats into video.mp4")
(work / "video.f137.mp4.part").unlink()
(work / "video.mp4").write_bytes(b"fake mp4")
'''


class PlannerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.videos = Path(tmp.name)
        self.published = []
        self.forgotten = []
        ctl = tempfile.TemporaryDirectory()
        self.addCleanup(ctl.cleanup)
        self.ctl = Path(ctl.name)
        self.planner = P.Planner(self.published.append, self.forgotten.append, self.videos)

    async def asyncSetUp(self):
        self.planner.start()

    async def asyncTearDown(self):
        await self.stop_planner()

    async def stop_planner(self):
        self.planner.close()
        await asyncio.gather(self.planner._worker, return_exceptions=True)

    async def call(self, method, path, body=None):
        return await self.planner.handle(method, path, body)

    async def wait_for(self, done):
        async def poll():
            while not done():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(poll(), WAIT_S)

    async def wait_download(self):
        await self.wait_for(lambda: self.planner.building is None and not self.planner.queue)

    def order(self):
        order = self.ctl / "order"
        return order.read_text().splitlines() if order.exists() else []

    async def download(self, url=VIDEO_URL):
        status, answer = await self.call("POST", "/api/video/download", {"url": url})
        self.assertEqual(status, P.HTTP_OK, answer)
        return answer["id"]

    def fake_ytdlp(self, mode):
        script = self.ctl / "fake_ytdlp.py"
        script.write_text(FAKE_YTDLP)
        self.planner.videos.command = [sys.executable, str(script), mode, str(self.ctl)]
        patcher = mock.patch.object(P.video, "installed", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_validation(self):
        self.fake_ytdlp("ok")
        bad = [
            ("POST", "/api/video/download", {"url": VIDEO_URL, "name": "x" * 81}),
            ("POST", "/api/video/download", {"url": VIDEO_URL, "name": 5}),
            ("POST", "/api/video/select", {"id": "../etc"}),
            ("POST", "/api/video/select", {}),
            ("POST", "/api/video/select", {"id": "20261205-abcdef", "mode": "fast"}),
            ("POST", "/api/video/select", {"id": "20261205-abcdef", "mode": ["speed"]}),
            ("DELETE", "/api/video/..%2F..", None),
            ("DELETE", "/api/video/a/b", None),
        ]
        for method, path, body in bad:
            status, answer = await self.call(method, path, body)
            self.assertEqual(status, P.HTTP_BAD_REQUEST, (path, body, answer))
            self.assertIn("error", answer)
        for method, path in [("GET", "/api/nope"), ("GET", "/api/routes"), ("GET", "/api/video/download")]:
            status, _ = await self.call(method, path)
            self.assertEqual(status, P.HTTP_NOT_FOUND, path)
        self.assertEqual(list(self.videos.iterdir()), [], "nothing invalid starts a download")

    async def test_url_validation(self):
        self.fake_ytdlp("ok")
        bad = [None, 5, "", "ftp://example.com/v", "file:///etc/passwd", "-o /tmp/x", "https://", "https://a b",
               "https://example.com/" + "x" * 2000, "javascript:alert(1)"]
        for url in bad:
            status, answer = await self.call("POST", "/api/video/download", {"url": url})
            self.assertEqual(status, P.HTTP_BAD_REQUEST, (url, answer))
        self.assertEqual(list(self.videos.iterdir()), [], "nothing invalid starts a download")

    async def test_missing_ytdlp(self):
        with mock.patch.object(P.video, "installed", return_value=False):
            status, answer = await self.call("POST", "/api/video/download", {"url": VIDEO_URL})
        self.assertEqual(status, P.HTTP_INTERNAL_ERROR)
        self.assertIn("yt-dlp", answer["error"])
        self.assertIsNone(self.planner.building)
        self.assertEqual(list(self.videos.iterdir()), [], "nothing is queued")

    async def test_download_select_delete(self):
        self.fake_ytdlp("ok")
        pid = await self.download()
        await self.wait_download()

        pkg = self.videos / pid
        self.assertEqual(sorted(p.name for p in pkg.iterdir()), ["build.json", "video.json", "video.mp4"],
                         "a thumbnail ffmpeg cannot make never fails the download")
        self.assertEqual((pkg / "video.mp4").read_bytes(), VIDEO_BYTES)
        meta = json.loads((pkg / "video.json").read_text())
        self.assertEqual((meta["name"], meta["title"], meta["duration_s"]), ("Morning run", "Morning run", 61.5))
        self.assertEqual(meta["source"]["url"], VIDEO_URL)

        progress = [m for m in self.published if m["metric"] == P.MSG_BUILD_PROGRESS]
        self.assertTrue(all(m["id"] == pid for m in progress))
        self.assertEqual(set(progress[-1]), {"metric", "t", "id", "step", "progress", "state", "error"})
        steps = [m["step"] for m in progress if m["state"] == "building"]
        self.assertEqual(steps, ["video", "video", "video", "audio", "merge"])
        self.assertEqual((progress[-1]["state"], progress[-1]["progress"]), ("done", 1.0))

        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual([(v["id"], v["name"], v["duration_s"], v["state"]) for v in listed["videos"]],
                         [(pid, "Morning run", 61.5, "done")])
        self.assertIsNone(listed["building"])

        status, answer = await self.call("POST", "/api/video/select", {"id": pid})
        self.assertEqual((status, answer), (P.HTTP_OK, {"id": pid, "name": "Morning run", "mode": "speed"}))
        status, answer = await self.call("POST", "/api/video/select", {"id": pid, "mode": "normal"})
        self.assertEqual((status, answer["mode"]), (P.HTTP_OK, "normal"))
        selected = self.published[-1]
        self.assertEqual(set(selected), {"metric", "t", "id", "mode"})
        self.assertEqual((selected["metric"], selected["id"], selected["mode"]), (P.MSG_VIDEO_SELECTED, pid, "normal"))
        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual((listed["selected"], listed["mode"]), (pid, "normal"))
        status, answer = await self.call("POST", "/api/video/select", {"id": pid, "mode": "activity"})
        self.assertEqual((status, answer["mode"], self.published[-1]["mode"]), (P.HTTP_OK, "activity", "activity"))

        status, _ = await self.call("DELETE", f"/api/video/{pid}")
        self.assertEqual(status, P.HTTP_OK)
        self.assertFalse(pkg.exists())
        self.assertEqual(self.forgotten, [P.MSG_VIDEO_SELECTED])
        status, _ = await self.call("POST", "/api/video/select", {"id": pid})
        self.assertEqual(status, P.HTTP_NOT_FOUND)
        status, _ = await self.call("DELETE", f"/api/video/{pid}")
        self.assertEqual(status, P.HTTP_NOT_FOUND)

    async def test_failed_download_leaves_only_the_error(self):
        self.fake_ytdlp("fail")
        pid = await self.download()
        await self.wait_download()
        pkg = self.videos / pid
        self.assertEqual([p.name for p in pkg.iterdir()], ["build.json"], "partial files are removed")
        self.assertEqual((self.published[-1]["state"], self.published[-1]["error"]), ("failed", ERROR))

        status, _ = await self.call("POST", "/api/video/select", {"id": pid})
        self.assertEqual(status, P.HTTP_NOT_FOUND, "a failed download cannot be selected")
        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual([(v["id"], v["name"], v["state"], v["error"]) for v in listed["videos"]],
                         [(pid, VIDEO_URL, "failed", ERROR)])
        status, _ = await self.call("DELETE", f"/api/video/{pid}")
        self.assertEqual(status, P.HTTP_OK, "a failed download can be deleted")

    async def test_sweep_clears_an_interrupted_download(self):
        pkg = self.videos / "20261205-abcdef"
        (pkg / P.video.WORK_DIR).mkdir(parents=True)
        (pkg / "build.json").write_text(json.dumps({"state": "building", "progress": 0.3}))
        P.video.sweep(self.videos)
        self.assertEqual([p.name for p in pkg.iterdir()], ["build.json"])
        self.assertEqual(json.loads((pkg / "build.json").read_text())["state"], "failed")

        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual([(v["state"], v["error"]) for v in listed["videos"]], [("failed", "interrupted")])


    async def test_queue_runs_in_order(self):
        self.fake_ytdlp("slow")
        urls = [f"{VIDEO_URL}&n={n}" for n in range(3)]
        pids = [await self.download(url) for url in urls]
        await self.wait_for(lambda: self.order())

        status, listed = await self.call("GET", "/api/videos")
        rows = {v["id"]: (v["name"], v["state"], v["position"]) for v in listed["videos"]}
        self.assertEqual(listed["building"], pids[0])
        self.assertEqual(rows[pids[0]], (urls[0], "building", None))
        self.assertEqual([rows[pid] for pid in pids[1:]], [(urls[1], "queued", 1), (urls[2], "queued", 2)])
        build = json.loads((self.videos / pids[1] / "build.json").read_text())
        self.assertEqual((build["state"], build["url"], build["name"]), ("queued", urls[1], ""))

        (self.ctl / "go").touch()
        await self.wait_download()
        self.assertEqual(self.order(), urls)
        started = [m["id"] for m in self.published if m["metric"] == P.MSG_BUILD_PROGRESS and m["state"] == "building"]
        self.assertEqual(sorted(set(started), key=started.index), pids)
        self.assertEqual(started, sorted(started, key=pids.index), "one download at a time")
        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual({v["state"] for v in listed["videos"]}, {"done"})

    async def test_delete_queued_and_cancel_running(self):
        self.fake_ytdlp("slow")
        urls = [f"{VIDEO_URL}&n={n}" for n in range(3)]
        first, second, third = [await self.download(url) for url in urls]
        await self.wait_for(lambda: (self.ctl / "child").exists())
        child = int((self.ctl / "child").read_text())

        status, answer = await self.call("DELETE", f"/api/video/{second}")
        self.assertEqual((status, answer), (P.HTTP_OK, {"deleted": second}))
        self.assertFalse((self.videos / second).exists())
        self.assertEqual(list(self.planner.queue), [third])

        status, answer = await self.call("DELETE", f"/api/video/{first}")
        self.assertEqual((status, answer), (P.HTTP_OK, {"deleted": first}))
        self.assertFalse((self.videos / first).exists(), "a cancelled download leaves nothing")
        await self.wait_for(lambda: not alive(child))
        cancelled = [m for m in self.published if m["id"] == first][-1]
        self.assertEqual((cancelled["state"], cancelled["error"]), ("failed", "cancelled"))

        await self.wait_for(lambda: len(self.order()) == 2)
        (self.ctl / "go").touch()
        await self.wait_download()
        self.assertEqual(self.order(), [urls[0], urls[2]], "the queue moves on")
        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual([(v["id"], v["state"]) for v in listed["videos"]], [(third, "done")])

    async def test_requeue_on_start(self):
        await self.stop_planner()
        older, newer, bad = "20261205-bbbbbb", "20261205-aaaaaa", "20261205-cccccc"
        for pid, url, queued in [(newer, f"{VIDEO_URL}&n=2", "2026-12-05T10:00:02.000000+00:00"),
                                 (older, f"{VIDEO_URL}&n=1", "2026-12-05T10:00:01.000000+00:00"),
                                 (bad, "file:///etc/passwd", "2026-12-05T10:00:00.000000+00:00")]:
            (self.videos / pid).mkdir()
            (self.videos / pid / "build.json").write_text(json.dumps(
                {"state": "queued", "url": url, "name": pid[-1], "queued": queued}))

        self.planner = P.Planner(self.published.append, self.forgotten.append, self.videos)
        self.fake_ytdlp("ok")
        self.planner.start()
        await self.wait_download()
        self.assertEqual(self.order(), [f"{VIDEO_URL}&n=1", f"{VIDEO_URL}&n=2"])
        status, listed = await self.call("GET", "/api/videos")
        states = {v["id"]: (v["name"], v["state"]) for v in listed["videos"]}
        self.assertEqual(states, {older: ("b", "done"), newer: ("a", "done"), bad: ("c", "failed")})

    def test_package_file(self):
        pkg = self.videos / "20261205-abcdef"
        pkg.mkdir()
        for name in ["video.json", "build.json", "video.mp4", "thumb.jpg", "secret.txt"]:
            (pkg / name).write_bytes(b"x")
        for name in ["video.json", "build.json", "video.mp4", "thumb.jpg"]:
            self.assertEqual(P.video.package_file(self.videos, f"{pkg.name}/{name}"), pkg / name)
        for rel in ["20261205-abcdef/secret.txt", "20261205-abcdef/../20261205-abcdef/thumb.jpg", "../thumb.jpg",
                    "20261205-abcdef/.download/thumb.jpg", "20261205-abcdef/thumb.png", "20261205-abcdef",
                    "20261205-abcdef/", "..%2F20261205-abcdef/thumb.jpg", "20261205-000000/thumb.jpg"]:
            self.assertIsNone(P.video.package_file(self.videos, rel), rel)

    def test_thumb_at(self):
        cases = [(None, 1.0), (0, 1.0), (3600, 360.0), (60, 6.0), (5, 1.0), (1, 0.5)]
        self.assertEqual([P.video.thumb_at(d) for d, _ in cases], [at for _, at in cases])

    @unittest.skipUnless(shutil.which(P.video.FFMPEG), "needs ffmpeg")
    async def test_thumbnail_for_existing_video(self):
        await self.stop_planner()
        pkg = self.videos / "20261205-abcdef"
        pkg.mkdir()
        await asyncio.to_thread(subprocess.run, [P.video.FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                                f"testsrc=duration={CLIP_S}:size=640x360", "-pix_fmt", "yuv420p",
                                str(pkg / "video.mp4")], check=True)
        (pkg / "video.json").write_text(json.dumps({"name": "Clip", "duration_s": CLIP_S}))

        self.planner = P.Planner(self.published.append, self.forgotten.append, self.videos)
        self.planner.start()
        await self.wait_for(lambda: (pkg / "thumb.jpg").exists())
        self.assertEqual((pkg / "thumb.jpg").read_bytes()[:2], b"\xff\xd8", "a JPEG")
        self.assertFalse((self.videos / P.video.THUMB_TMP).exists())
        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual([v["thumb"] for v in listed["videos"]], [True])

    def finished_video(self, pid, name):
        pkg = self.videos / pid
        pkg.mkdir()
        (pkg / "video.json").write_text(json.dumps({"name": name, "duration_s": 60}))
        (pkg / "build.json").write_text(json.dumps({"state": "done"}))

    async def test_playlist(self):
        a, b, c = "20261205-aaaaaa", "20261205-bbbbbb", "20261205-cccccc"
        for pid in (a, b, c):
            self.finished_video(pid, pid[-1])
        status, _ = await self.call("POST", "/api/playlist/select", {})
        self.assertEqual(status, P.HTTP_NOT_FOUND, "an empty playlist cannot run")

        bad = [{}, {"ids": "x"}, {"ids": [5]}, {"ids": ["../x"]}, {"ids": [a] * 101}]
        for body in bad:
            status, _ = await self.call("PUT", "/api/playlist", body)
            self.assertEqual(status, P.HTTP_BAD_REQUEST, body)
        status, _ = await self.call("PUT", "/api/playlist", {"ids": [a, "20261205-000000"]})
        self.assertEqual(status, P.HTTP_NOT_FOUND, "only downloaded videos")

        status, answer = await self.call("PUT", "/api/playlist", {"ids": [b, a, b, c]})
        self.assertEqual((status, answer), (P.HTTP_OK, {"playlist": [b, a, b, c]}), "a video can come twice")
        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual((listed["playlist"], listed["selected_playlist"]), ([b, a, b, c], None))
        saved = P.Planner(self.published.append, self.forgotten.append, self.videos).playlist
        self.assertEqual(saved, [b, a, b, c], "the playlist survives a restart")

        status, answer = await self.call("POST", "/api/playlist/select", {"mode": "activity"})
        self.assertEqual((status, answer), (P.HTTP_OK, {"id": b, "playlist": [b, a, b, c], "mode": "activity"}))
        selected = self.published[-1]
        self.assertEqual((selected["metric"], selected["id"], selected["mode"], selected["playlist"]),
                         (P.MSG_VIDEO_SELECTED, b, "activity", [b, a, b, c]))
        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual((listed["selected"], listed["selected_playlist"]), (b, [b, a, b, c]))

        status, _ = await self.call("DELETE", f"/api/video/{b}")
        self.assertEqual(status, P.HTTP_OK)
        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual((listed["playlist"], listed["selected"], listed["selected_playlist"]), ([a, c], None, None))
        self.assertEqual(self.forgotten, [P.MSG_VIDEO_SELECTED], "a selection with a deleted video goes")
        self.assertEqual(json.loads((self.videos / "playlist.json").read_text())["ids"], [a, c])

        status, _ = await self.call("POST", "/api/video/select", {"id": a})
        status, listed = await self.call("GET", "/api/videos")
        self.assertEqual((listed["selected"], listed["selected_playlist"]), (a, None), "one video ends the playlist")
        self.assertNotIn("playlist", self.published[-1])

        (self.videos / c / "video.json").unlink()
        saved = P.Planner(self.published.append, self.forgotten.append, self.videos).playlist
        self.assertEqual(saved, [a], "videos that are gone leave the saved playlist")


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] not in "ZX"
    except FileNotFoundError:
        return False


if __name__ == "__main__":
    unittest.main()
