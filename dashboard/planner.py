"""Video planner API for the hub: download, list, select and delete video packages, and the playlist.

Downloads wait in a FIFO queue and run one at a time in daemon threads. Every hub call happens on the event loop.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import video

log = logging.getLogger("planner")

PLAN_PATH = Path(__file__).resolve().with_name("plan.html")
DEFAULT_VIDEOS_DIR = Path(__file__).resolve().parents[1] / "videos"

HTTP_OK = 200
HTTP_BAD_REQUEST = 400
HTTP_NOT_FOUND = 404
HTTP_INTERNAL_ERROR = 500

MAX_NAME_CHARS = 80
STALE_BUILD_S = 600

MODE_SPEED = "speed"
MODE_NORMAL = "normal"
MODE_ACTIVITY = "activity"
MODES = (MODE_SPEED, MODE_NORMAL, MODE_ACTIVITY)

MSG_VIDEO_SELECTED = "video_selected"
MSG_BUILD_PROGRESS = "build_progress"


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def now_ms() -> int:
    return int(time.time() * 1000)


def video_name(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ApiError(HTTP_BAD_REQUEST, "name: expected a string")
    name = "".join(ch for ch in value if ch.isprintable()).strip()
    if len(name) > MAX_NAME_CHARS:
        raise ApiError(HTTP_BAD_REQUEST, f"name: at most {MAX_NAME_CHARS} characters")
    return name


def play_mode(value) -> str:
    if value is None:
        return MODE_SPEED
    if not isinstance(value, str) or value not in MODES:
        raise ApiError(HTTP_BAD_REQUEST, f"mode: {' or '.join(MODES)}")
    return value


def package_id(value) -> str:
    if not isinstance(value, str) or not video.valid_id(value):
        raise ApiError(HTTP_BAD_REQUEST, "id: letters, digits, - and _ only")
    return value


def playlist_ids(value) -> List[str]:
    if not isinstance(value, list) or len(value) > video.MAX_PLAYLIST:
        raise ApiError(HTTP_BAD_REQUEST, f"ids: a list of at most {video.MAX_PLAYLIST} video ids")
    return [package_id(pid) for pid in value]


async def in_thread(fn: Callable, *args):
    """Run fn in a daemon thread, so a slow download never holds up shutdown."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def settle(result, error) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def run() -> None:
        try:
            result, error = fn(*args), None
        except Exception as exc:
            result, error = None, exc
        # The hub may have stopped while the thread worked; its late answer is dropped.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(settle, result, error)

    threading.Thread(target=run, daemon=True).start()
    return await future


class Planner:
    def __init__(self, publish: Callable[[dict], None], forget: Callable[[str], None], videos_dir: Path) -> None:
        self._publish = publish
        self._forget = forget
        self.videos_dir = videos_dir
        # Only touched on the event loop, so they need no lock.
        self.building: Optional[str] = None
        self.queue: "collections.OrderedDict[str, Tuple[str, str]]" = collections.OrderedDict()
        self.selected: Optional[str] = None
        self.selected_playlist: Optional[List[str]] = None
        self.mode = MODE_SPEED
        self.playlist = video.load_playlist(videos_dir)
        self._fetch: Optional[asyncio.Future] = None
        self._worker: Optional[asyncio.Future] = None
        self._wake = asyncio.Event()
        self.videos = video.Downloader()
        video.sweep(videos_dir)

    def start(self) -> None:
        """Re-queue the downloads the last run left queued and start the worker. Call on the event loop."""
        for pid, url, name in video.queued(self.videos_dir):
            self.queue[pid] = (url, name)
        self._worker = asyncio.ensure_future(self._work())

    async def handle(self, method: str, path: str, body: Optional[Dict]):
        """(status, JSON-able answer) for one /api request."""
        try:
            return HTTP_OK, await self._dispatch(method, path, body or {})
        except ApiError as exc:
            return exc.status, {"error": str(exc)}
        except ValueError as exc:
            return HTTP_BAD_REQUEST, {"error": str(exc)}

    async def _dispatch(self, method: str, path: str, body: Dict):
        if method == "POST" and path == "/api/video/download":
            return self.start_download(video.check_url(body.get("url")), video_name(body.get("name")))
        if method == "GET" and path == "/api/videos":
            return self.list()
        if method == "POST" and path == "/api/video/select":
            return self.select(package_id(body.get("id")), play_mode(body.get("mode")))
        if method == "PUT" and path == "/api/playlist":
            return self.set_playlist(playlist_ids(body.get("ids")))
        if method == "POST" and path == "/api/playlist/select":
            return self.select_playlist(play_mode(body.get("mode")))
        prefix = "/api/video/"
        if method == "DELETE" and path.startswith(prefix):
            return await self.delete(package_id(path[len(prefix):]))
        raise ApiError(HTTP_NOT_FOUND, "no such endpoint")

    def start_download(self, url: str, name: str) -> Dict:
        if not video.installed():
            raise ApiError(HTTP_INTERNAL_ERROR, "yt-dlp is not installed: .venv/bin/pip install yt-dlp")
        pid = video.new_id()
        video.enqueue(self.videos_dir, pid, url, name)
        self.queue[pid] = (url, name)
        self._wake.set()
        return {"id": pid}

    def _notifier(self) -> Callable[[dict], None]:
        loop = asyncio.get_running_loop()

        def notify(update: dict) -> None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._publish, {"metric": MSG_BUILD_PROGRESS, "t": now_ms(), **update})

        return notify

    async def _work(self) -> None:
        for pid, duration in video.unthumbed(self.videos_dir):
            await in_thread(self.videos.thumb, pid, self.videos_dir / pid, duration)
        while True:
            if not self.queue:
                self._wake.clear()
                await self._wake.wait()
                continue
            pid, (url, name) = self.queue.popitem(last=False)
            await self._download(pid, url, name)

    async def _download(self, pid: str, url: str, name: str) -> None:
        started = time.monotonic()
        self.building = pid
        self._fetch = asyncio.ensure_future(
            in_thread(self.videos.fetch, pid, url, name, self.videos_dir, self._notifier()))
        try:
            await self._fetch
            log.info("Downloaded %s in %.0f s", pid, time.monotonic() - started)
        except Exception as exc:
            log.warning("Download %s failed: %s", pid, exc)
        finally:
            self.building = self._fetch = None

    def close(self) -> None:
        """Stop the running download and the worker when the hub shuts down. Queued downloads stay queued."""
        self.videos.close()
        if self._worker is not None:
            self._worker.cancel()

    def list(self) -> Dict:
        packages = video.list_packages(self.videos_dir)
        positions = {pid: n for n, pid in enumerate(self.queue, 1)}
        for pkg in packages:
            pkg["position"] = positions.get(pkg["id"])
            stale = time.time() - (pkg.pop("updated") or 0) > STALE_BUILD_S
            if pkg["state"] == video.STATE_BUILDING and pkg["id"] != self.building and stale:
                pkg["state"], pkg["error"] = video.STATE_FAILED, "interrupted"
        return {"videos": packages, "selected": self.selected, "selected_playlist": self.selected_playlist,
                "mode": self.mode, "building": self.building, "playlist": self.playlist}

    def _finished(self, pid: str) -> dict:
        meta = video.finished(self.videos_dir, pid)
        if meta is None:
            raise ApiError(HTTP_NOT_FOUND, f"no finished video {pid}")
        return meta

    def select(self, pid: str, mode: str) -> Dict:
        meta = self._finished(pid)
        self._publish({"metric": MSG_VIDEO_SELECTED, "t": now_ms(), "id": pid, "mode": mode})
        self.selected, self.selected_playlist, self.mode = pid, None, mode
        return {"id": pid, "name": meta.get("name", pid), "mode": mode}

    def set_playlist(self, ids: List[str]) -> Dict:
        for pid in set(ids):
            self._finished(pid)
        self._save_playlist(ids)
        return {"playlist": ids}

    def _save_playlist(self, ids: List[str]) -> None:
        video.save_playlist(self.videos_dir, ids)
        self.playlist = ids

    def select_playlist(self, mode: str) -> Dict:
        """Select the whole playlist: the run view plays it in order."""
        if not self.playlist:
            raise ApiError(HTTP_NOT_FOUND, "the playlist is empty")
        ids = list(self.playlist)
        for pid in set(ids):
            self._finished(pid)
        self._publish({"metric": MSG_VIDEO_SELECTED, "t": now_ms(), "id": ids[0], "mode": mode, "playlist": ids})
        self.selected, self.selected_playlist, self.mode = ids[0], ids, mode
        return {"id": ids[0], "playlist": ids, "mode": mode}

    async def delete(self, pid: str) -> Dict:
        """Delete a package. A queued one leaves the queue, a running download is cancelled first."""
        if self.queue.pop(pid, None) is not None:
            video.remove(self.videos_dir, pid)
            return {"deleted": pid}
        if pid == self.building:
            self.videos.cancel(pid)
            with contextlib.suppress(Exception):
                await asyncio.shield(self._fetch)
        if not video.remove(self.videos_dir, pid):
            raise ApiError(HTTP_NOT_FOUND, f"no video {pid}")
        if pid in self.playlist:
            self._save_playlist([other for other in self.playlist if other != pid])
        if pid == self.selected or pid in (self.selected_playlist or ()):
            self.selected = self.selected_playlist = None
            self._forget(MSG_VIDEO_SELECTED)
        return {"deleted": pid}
