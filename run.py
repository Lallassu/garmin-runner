#!/usr/bin/env python3
"""Start the hub (dashboard/server.py) and open the video run view in the browser.

  .venv/bin/python run.py [--name forerunner] [--video ID_OR_NAME | --playlist] [--mode speed|normal|activity]

Ctrl+C stops the hub.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parent
SERVER = REPO_ROOT / "dashboard" / "server.py"
VIDEOS_DIR = REPO_ROOT / "videos"
META_FILE = "video.json"
MODES = ("speed", "normal", "activity")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
ANY_ADDRESSES = ("0.0.0.0", "::", "")

HUB_START_TIMEOUT_S = 20.0
HUB_POLL_S = 0.3
STOP_TIMEOUT_S = 10.0
REQUEST_TIMEOUT_S = 5.0
HTTP_OK = 200

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    watch = parser.add_mutually_exclusive_group()
    watch.add_argument("--address", help="connect to this BLE address")
    watch.add_argument("--name", help="connect to the first watch whose name contains this (any case; a glob also works)")
    watch.add_argument("--simulate", action="store_true", help="use the in-process simulated watch")
    pick = parser.add_mutually_exclusive_group()
    pick.add_argument("--video", help="select this video from videos/ at start (id or name)")
    pick.add_argument("--playlist", action="store_true", help="run the playlist saved in the planner")
    parser.add_argument("--mode", choices=MODES, default=MODES[0],
                        help="playback: speed follows your speed, normal plays at 1x while you run (default speed)")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"hub listen address (default {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"hub port (default {DEFAULT_PORT})")
    parser.add_argument("--videos-dir", type=Path, default=VIDEOS_DIR, help=f"video packages (default {VIDEOS_DIR})")
    parser.add_argument("--no-browser", action="store_true", help="do not open the run view")
    parser.add_argument("--debug", action="store_true", help="hub writes raw watch alerts to logs/debug-<time>.log")
    return parser.parse_args()


def say(text: str) -> None:
    print(f"[run] {text}", flush=True)


def package_names(videos_dir: Path) -> List[tuple]:
    """(id, name) of every downloaded video."""
    found = []
    for meta in sorted(videos_dir.glob(f"*/{META_FILE}")):
        try:
            found.append((meta.parent.name, json.loads(meta.read_text()).get("name", "")))
        except (OSError, ValueError):
            continue
    return found


def resolve_video_id(videos_dir: Path, wanted: str) -> str:
    """Accept a package id or a video name (case-insensitive) and return the id."""
    if (videos_dir / wanted / META_FILE).is_file():
        return wanted
    packages = package_names(videos_dir)
    matches = [pid for pid, name in packages if name.lower() == wanted.lower()]
    if len(matches) == 1:
        return matches[0]
    listing = ", ".join(f"{name or '?'} ({pid})" for pid, name in packages) or "none"
    if matches:
        raise SystemExit(f"[run] several videos are named {wanted!r}: {', '.join(matches)}; use the id")
    raise SystemExit(f"[run] no video with id or name {wanted!r}. Videos: {listing}")


def start(name: str, cmd: List[str], env: Optional[dict] = None) -> subprocess.Popen:
    # Own session: Ctrl+C reaches only this script, which then stops the children in order.
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                            bufsize=1, start_new_session=True, env=env)
    threading.Thread(target=forward, args=(name, proc), daemon=True).start()
    return proc


def forward(name: str, proc: subprocess.Popen) -> None:
    for line in proc.stdout:
        print(f"[{name}] {line.rstrip()}", flush=True)


def stop(name: str, proc: Optional[subprocess.Popen]) -> None:
    if proc is None or proc.poll() is not None:
        return
    say(f"stopping {name}")
    proc.send_signal(signal.SIGINT)
    try:
        proc.wait(STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        say(f"{name} did not stop in {STOP_TIMEOUT_S:.0f} s, killing it")
        proc.kill()
        proc.wait()


def local_host(host: str) -> str:
    return DEFAULT_HOST if host in ANY_ADDRESSES else host


def wait_for_hub(hub: subprocess.Popen, host: str, port: int) -> bool:
    deadline = time.monotonic() + HUB_START_TIMEOUT_S
    while time.monotonic() < deadline:
        if hub.poll() is not None:
            return False
        conn = http.client.HTTPConnection(host, port, timeout=REQUEST_TIMEOUT_S)
        try:
            conn.request("GET", "/events")
            if conn.getresponse().status == HTTP_OK:
                return True
        except OSError:
            pass
        finally:
            conn.close()
        time.sleep(HUB_POLL_S)
    return False


def select(host: str, port: int, path: str, body: dict, what: str) -> None:
    """Tell the hub, so the planner shows the selection and the feed carries it."""
    request = urllib.request.Request(f"http://{host}:{port}{path}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S):
            pass
    except (urllib.error.URLError, OSError) as exc:
        say(f"could not select {what} on the hub: {exc}")


def hub_command(args: argparse.Namespace) -> List[str]:
    cmd = [sys.executable, str(SERVER), "--host", args.host, "--port", str(args.port),
           "--videos-dir", str(args.videos_dir)]
    if args.address:
        cmd += ["--address", args.address]
    elif args.name:
        cmd += ["--name", args.name]
    elif args.simulate:
        cmd.append("--simulate")
    if args.debug:
        cmd.append("--debug")
    return cmd


def main() -> int:
    args = parse_args()
    if args.video:
        args.video = resolve_video_id(args.videos_dir, args.video)

    host = local_host(args.host)
    hub = None
    try:
        hub = start("hub", hub_command(args), env={**os.environ, "PYTHONUNBUFFERED": "1"})
        if not wait_for_hub(hub, host, args.port):
            say("the hub did not start, see its output above")
            return 1
        if args.video:
            select(host, args.port, "/api/video/select", {"id": args.video, "mode": args.mode}, args.video)
        elif args.playlist:
            select(host, args.port, "/api/playlist/select", {"mode": args.mode}, "the playlist")
        shown = "<this computer's IP>" if args.host in ANY_ADDRESSES else args.host
        say(f"run view: http://{shown}:{args.port}/view   planner: http://{shown}:{args.port}/plan   "
            f"dashboard: http://{shown}:{args.port}/")
        if not args.no_browser:
            webbrowser.open(f"http://{host}:{args.port}/view?mode={args.mode}")
        say("Ctrl+C stops the hub.")
        hub.wait()
        return hub.returncode or 0
    except KeyboardInterrupt:
        say("Ctrl+C")
        return 0
    finally:
        stop("hub", hub)


if __name__ == "__main__":
    sys.exit(main())
