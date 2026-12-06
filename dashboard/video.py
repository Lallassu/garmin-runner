"""Video packages: a running POV video downloaded with yt-dlp into videos/<id>/video.mp4.

Downloads run one at a time in a worker thread (planner.in_thread). Progress goes to build.json and notify.
"""

from __future__ import annotations

import contextlib
import datetime
import importlib.util
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Callable, List, Optional

log = logging.getLogger("video")

VERSION = 1
META_FILE = "video.json"
BUILD_FILE = "build.json"
VIDEO_FILE = "video.mp4"
THUMB_FILE = "thumb.jpg"
PACKAGE_FILES = {META_FILE, BUILD_FILE, VIDEO_FILE, THUMB_FILE}
WORK_DIR = ".download"
THUMB_TMP = ".thumb.tmp"
PLAYLIST_FILE = "playlist.json"
MAX_PLAYLIST = 100
STEM = "video"
INFO_FILE = f"{STEM}.info.json"
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

STATE_QUEUED = "queued"
STATE_BUILDING = "building"
STATE_DONE = "done"
STATE_FAILED = "failed"

URL_SCHEMES = ("http", "https")
MAX_URL_CHARS = 2000
MAX_HEIGHT = 1080
# H.264 + AAC plays everywhere. Other codecs only when a video has no such pair.
FORMAT = (f"bv*[height<={MAX_HEIGHT}][vcodec^=avc1]+ba[acodec^=mp4a]"
          f"/bv*[height<={MAX_HEIGHT}]+ba/b[height<={MAX_HEIGHT}]")
YTDLP = [sys.executable, "-m", "yt_dlp"]

PROGRESS_MARK = "@progress"
PROGRESS_TEMPLATE = (f"download:{PROGRESS_MARK} %(progress.downloaded_bytes)s %(progress.total_bytes)s"
                     " %(progress.total_bytes_estimate)s %(info.vcodec)s")
PROGRESS_FIELDS = 5
NO_CODEC = "none"
MERGE_PREFIXES = ("[Merger]", "[VideoRemuxer]")
ERROR_PREFIX = "ERROR:"
CANCELLED = "cancelled"

FFMPEG = "ffmpeg"
THUMB_AT = 0.1
THUMB_MIN_S = 1.0
THUMB_WIDTH = 320
THUMB_QUALITY = 5  # mjpeg qscale, 2 (best) to 31
THUMB_TIMEOUT_S = 60

STEP_VIDEO = "video"
STEP_AUDIO = "audio"
STEP_MERGE = "merge"
STEP_START = {STEP_VIDEO: 0.0, STEP_AUDIO: 0.85, STEP_MERGE: 0.95}
STEP_END = {STEP_VIDEO: 0.85, STEP_AUDIO: 0.95, STEP_MERGE: 1.0}
MIN_PROGRESS_STEP = 0.01

ProgressFn = Callable[[dict], None]


def installed() -> bool:
    return importlib.util.find_spec("yt_dlp") is not None


def new_id() -> str:
    return f"{datetime.date.today():%Y%m%d}-{secrets.token_hex(3)}"


def valid_id(package_id: str) -> bool:
    return bool(ID_RE.match(package_id or ""))


def write_json(path: Path, data) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def check_url(value) -> str:
    if not isinstance(value, str):
        raise ValueError("url: expected a string")
    url = value.strip()
    if len(url) > MAX_URL_CHARS or any(ch.isspace() or not ch.isprintable() for ch in url):
        raise ValueError("url: expected an http or https URL")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() not in URL_SCHEMES or not parts.hostname:
        raise ValueError("url: expected an http or https URL")
    return url


def thumb_at(duration) -> float:
    """About 10 % in, past the intro, but never past the middle of a short video."""
    if not isinstance(duration, (int, float)) or duration <= 0:
        return THUMB_MIN_S
    return min(max(duration * THUMB_AT, THUMB_MIN_S), duration / 2)


def stop(proc: subprocess.Popen) -> None:
    """Kill proc and its children (yt-dlp runs ffmpeg), all in proc's own session."""
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def stamp(text) -> float:
    """Seconds since the epoch of an ISO time, 0 when it is not one."""
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return 0.0


def number(text: str) -> Optional[float]:
    try:
        return float(text)
    except ValueError:
        return None  # yt-dlp prints NA for unknown sizes


class Progress:
    """Writes build.json and tells the caller after each change."""

    def __init__(self, package_id: str, out_dir: Path, notify: Optional[ProgressFn], source: dict) -> None:
        self.id = package_id
        self.out_dir = out_dir
        self.notify = notify
        self.source = source
        self.state = {"state": STATE_BUILDING, "step": STEP_VIDEO, "progress": 0.0, "error": None}
        self._set()

    def step(self, step: str, fraction: float = 0.0) -> None:
        start, end = STEP_START[step], STEP_END[step]
        progress = round(start + (end - start) * min(max(fraction, 0.0), 1.0), 3)
        if step == self.state["step"] and abs(progress - self.state["progress"]) < MIN_PROGRESS_STEP:
            return
        self._set(step=step, progress=progress)

    def line(self, text: str) -> None:
        """One progress line from PROGRESS_TEMPLATE."""
        fields = text.split()
        if len(fields) != PROGRESS_FIELDS:
            return
        _, done, total, estimate, vcodec = fields
        size, got = number(total) or number(estimate), number(done)
        self.step(STEP_AUDIO if vcodec == NO_CODEC else STEP_VIDEO, got / size if size and got else 0.0)

    def done(self) -> None:
        self._set(state=STATE_DONE, progress=1.0)

    def failed(self, error: str) -> None:
        self._set(state=STATE_FAILED, error=error)

    def _set(self, **changes) -> None:
        self.state.update(changes)
        try:
            write_json(self.out_dir / BUILD_FILE, {**self.state, **self.source})
        except OSError as exc:
            log.warning("Writing %s failed: %s", BUILD_FILE, exc)
        if self.notify:
            self.notify({"id": self.id, **self.state})


def meta_json(package_id: str, url: str, name: str, info: dict) -> dict:
    title = " ".join(str(info.get("title") or "").split())
    uploader = info.get("uploader")
    page = info.get("webpage_url") or url
    return {
        "version": VERSION,
        "id": package_id,
        "name": name or title or package_id,
        "created": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "title": title,
        "duration_s": info.get("duration"),
        "video": {"file": VIDEO_FILE, "width": info.get("width"), "height": info.get("height"),
                  "fps": info.get("fps")},
        "source": {"url": url, "page": page, "site": info.get("extractor_key"), "video_id": info.get("id"),
                   "uploader": uploader},
        "attribution": [f"Video: {title}" + (f" by {uploader}" if uploader else "") + f", {page}"],
    }


def enqueue(videos_dir: Path, package_id: str, url: str, name: str) -> None:
    """Make videos/<id>/ with a queued build.json, so the queue survives a hub restart."""
    if not valid_id(package_id):
        raise ValueError(f"bad package id: {package_id!r}")
    out_dir = videos_dir / package_id
    out_dir.mkdir(parents=True)
    queued = datetime.datetime.now().astimezone().isoformat(timespec="microseconds")
    write_json(out_dir / BUILD_FILE, {"state": STATE_QUEUED, "step": None, "progress": 0.0, "error": None,
                                      "url": url, "name": name, "queued": queued})


def queued(videos_dir: Path) -> List[tuple]:
    """(id, url, name) of every queued package, oldest first. A bad URL fails its package."""
    found = []
    for build_file in videos_dir.glob(f"*/{BUILD_FILE}"):
        status = read_json(build_file) or {}
        if not valid_id(build_file.parent.name) or status.get("state") != STATE_QUEUED:
            continue
        try:
            url, name = check_url(status.get("url")), status.get("name")
        except ValueError as exc:
            status.update(state=STATE_FAILED, error=str(exc))
            write_json(build_file, status)
            continue
        found.append((stamp(status.get("queued")), build_file.parent.name, url,
                      name if isinstance(name, str) else ""))
    return [entry[1:] for entry in sorted(found)]


def unthumbed(videos_dir: Path) -> List[tuple]:
    """(id, duration_s) of every finished package that has no thumbnail yet."""
    found = []
    for meta_file in videos_dir.glob(f"*/{META_FILE}"):
        pkg = meta_file.parent
        meta = finished(videos_dir, pkg.name) if valid_id(pkg.name) else None
        if meta is None or not (pkg / VIDEO_FILE).is_file() or (pkg / THUMB_FILE).exists():
            continue
        found.append((pkg.name, meta.get("duration_s")))
    return sorted(found)


def finished(videos_dir: Path, package_id: str) -> Optional[dict]:
    """video.json of a downloaded video, or None."""
    pkg = videos_dir / package_id
    meta = read_json(pkg / META_FILE)
    status = read_json(pkg / BUILD_FILE)
    state = status.get("state", STATE_DONE) if isinstance(status, dict) else STATE_DONE
    if not isinstance(meta, dict) or state != STATE_DONE:
        return None
    return meta


def load_playlist(videos_dir: Path) -> List[str]:
    """The saved playlist, without videos that are gone."""
    ids = (read_json(videos_dir / PLAYLIST_FILE) or {}).get("ids")
    if not isinstance(ids, list):
        return []
    return [pid for pid in ids[:MAX_PLAYLIST]
            if isinstance(pid, str) and valid_id(pid) and finished(videos_dir, pid) is not None]


def save_playlist(videos_dir: Path, ids: List[str]) -> None:
    videos_dir.mkdir(parents=True, exist_ok=True)
    write_json(videos_dir / PLAYLIST_FILE, {"version": VERSION, "ids": ids})


def package_file(videos_dir: Path, rel: str) -> Optional[Path]:
    """videos/<id>/<file> for an allowed file name, or None."""
    package_id, _, name = rel.partition("/")
    if not valid_id(package_id) or name not in PACKAGE_FILES:
        return None
    target = videos_dir / package_id / name
    return target if target.is_file() else None


def sweep(videos_dir: Path) -> None:
    """Clear what a download left when the hub stopped under it."""
    (videos_dir / THUMB_TMP).unlink(missing_ok=True)
    for work in videos_dir.glob(f"*/{WORK_DIR}"):
        shutil.rmtree(work, ignore_errors=True)
        status = read_json(work.parent / BUILD_FILE) or {}
        if status.get("state") == STATE_BUILDING:
            status.update(state=STATE_FAILED, error="interrupted")
            write_json(work.parent / BUILD_FILE, status)


def remove(videos_dir: Path, package_id: str) -> bool:
    if not valid_id(package_id):
        raise ValueError(f"bad package id: {package_id!r}")
    target = videos_dir / package_id
    if not target.is_dir():
        return False
    shutil.rmtree(target)
    return True


def list_packages(videos_dir: Path) -> List[dict]:
    """Every package dir with its name, duration, created and download state, newest first."""
    out = []
    if not videos_dir.is_dir():
        return out
    for entry in videos_dir.iterdir():
        if not entry.is_dir() or not valid_id(entry.name):
            continue
        try:
            out.append(_package_info(entry))
        except OSError:
            continue  # deleted while listing
    out.sort(key=lambda p: (p["created"] or "", p["id"]), reverse=True)
    return out


def _package_info(entry: Path) -> dict:
    meta = read_json(entry / META_FILE) or {}
    status = read_json(entry / BUILD_FILE) or {}
    build_file = entry / BUILD_FILE
    return {
        "id": entry.name,
        "name": meta.get("name") or status.get("name") or status.get("url") or entry.name,
        "duration_s": meta.get("duration_s"),
        "created": meta.get("created") or status.get("queued"),
        "state": status.get("state", STATE_DONE if meta else STATE_FAILED),
        "progress": status.get("progress"),
        "error": status.get("error"),
        "thumb": (entry / THUMB_FILE).is_file(),
        "updated": build_file.stat().st_mtime if build_file.exists() else entry.stat().st_mtime,
    }


class Downloader:
    """Runs yt-dlp and ffmpeg, one process at a time. cancel() and close() kill it, so it never outlives the hub."""

    def __init__(self, command: Optional[List[str]] = None) -> None:
        self.command = command or YTDLP
        # Guards the fields below: fetch runs in a worker thread, cancel and close on the event loop.
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._proc_id: Optional[str] = None
        self._cancelled: Optional[str] = None
        self._closed = False

    def fetch(self, package_id: str, url: str, name: str, videos_dir: Path, notify: Optional[ProgressFn]) -> dict:
        """Download into videos/<id>/ and return video.json. On failure only a failed build.json stays."""
        if not valid_id(package_id):
            raise ValueError(f"bad package id: {package_id!r}")
        out_dir = videos_dir / package_id
        work = out_dir / WORK_DIR
        work.mkdir(parents=True, exist_ok=True)
        progress = Progress(package_id, out_dir, notify, {"url": url, "name": name})
        try:
            info = self._run(package_id, url, work, progress)
            meta = meta_json(package_id, url, name, info)
            os.replace(work / VIDEO_FILE, out_dir / VIDEO_FILE)
            write_json(out_dir / META_FILE, meta)
            self.thumb(package_id, out_dir, meta["duration_s"])
            progress.done()
            return meta
        except Exception as exc:
            (out_dir / VIDEO_FILE).unlink(missing_ok=True)
            progress.failed(str(exc) or type(exc).__name__)
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def thumb(self, package_id: str, pkg_dir: Path, duration) -> bool:
        """Grab one frame of video.mp4 into thumb.jpg. A failure is logged, never raised."""
        tmp = pkg_dir.parent / THUMB_TMP  # outside the package, so a delete never races ffmpeg
        cmd = [FFMPEG, "-nostdin", "-v", "error", "-ss", f"{thumb_at(duration):.2f}", "-i", str(pkg_dir / VIDEO_FILE),
               "-an", "-frames:v", "1", "-vf", f"scale={THUMB_WIDTH}:-2", "-q:v", str(THUMB_QUALITY),
               "-f", "mjpeg", "-y", str(tmp)]
        try:
            proc = self._spawn(package_id, cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                _, err = proc.communicate(timeout=THUMB_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                stop(proc)
                proc.communicate()
                raise RuntimeError(f"ffmpeg took over {THUMB_TIMEOUT_S} s")
            finally:
                self._reap(package_id)

            lines = err.strip().splitlines()
            if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
                raise RuntimeError(lines[-1] if lines else f"ffmpeg exited with {proc.returncode} and no image")
            os.replace(tmp, pkg_dir / THUMB_FILE)
            return True
        except Exception as exc:
            log.warning("Thumbnail for %s failed: %s", package_id, exc)
            return False
        finally:
            tmp.unlink(missing_ok=True)

    def _run(self, package_id: str, url: str, work: Path, progress: Progress) -> dict:
        cmd = [*self.command, "--newline", "--no-playlist", "--playlist-items", "1",
               "-f", FORMAT, "--merge-output-format", "mp4", "--remux-video", "mp4", "--write-info-json",
               "--progress-template", PROGRESS_TEMPLATE, "-P", str(work), "-o", f"{STEM}.%(ext)s", "--", url]
        proc = self._spawn(package_id, cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env={**os.environ, "PYTHONUNBUFFERED": "1"})

        error = ""
        try:
            for line in proc.stdout:
                line = line.strip()
                if line.startswith(PROGRESS_MARK):
                    progress.line(line)
                elif line.startswith(MERGE_PREFIXES):
                    progress.step(STEP_MERGE)
                elif line.startswith(ERROR_PREFIX):
                    error = line[len(ERROR_PREFIX):].strip()
        except BaseException:
            stop(proc)
            raise
        finally:
            code = proc.wait()
            proc.stdout.close()
            cancelled = self._reap(package_id)

        if cancelled:
            raise RuntimeError(CANCELLED)
        if code != 0:
            raise RuntimeError(error or f"yt-dlp exited with {code}")
        if not (work / VIDEO_FILE).is_file():
            raise RuntimeError("yt-dlp made no mp4 file")
        return read_json(work / INFO_FILE) or {}

    def _spawn(self, package_id: str, cmd: List[str], **kwargs) -> subprocess.Popen:
        with self._lock:
            if self._closed:
                raise RuntimeError("the hub is stopping")
            if package_id == self._cancelled:
                raise RuntimeError(CANCELLED)
            # Own session, so stop() reaches the ffmpeg that yt-dlp starts.
            self._proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, text=True, errors="replace",
                                          start_new_session=True, **kwargs)
            self._proc_id = package_id
            return self._proc

    def _reap(self, package_id: str) -> bool:
        """Forget the finished process. True when package_id was cancelled."""
        with self._lock:
            self._proc = self._proc_id = None
            return package_id == self._cancelled

    def cancel(self, package_id: str) -> None:
        """Stop the download of package_id, now or as soon as it starts."""
        with self._lock:
            self._cancelled = package_id
            if self._proc is not None and self._proc_id == package_id:
                stop(self._proc)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._proc is not None:
                stop(self._proc)
