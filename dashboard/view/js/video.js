// Video run view: a downloaded POV video that plays while you run, with the HUD on top.
// Mode "speed": the playback rate follows your speed. Mode "normal": 1x while you run.
import { Feed } from "./feed.js";
import { Runner } from "./runner.js";
import { RunStats } from "./stats.js";
import { Hud } from "./hud.js";
import { Keys } from "./keys.js";

const MPS_TO_KMH = 3.6;
const REF_KMH = 10;               // the video plays at 1x when the runner runs this fast
const REF_STEP_KMH = 0.5;
const MIN_REF_KMH = 2;
const MAX_REF_KMH = 30;
const MIN_RATE = 0.0625;          // Chrome rejects slower playback
const MAX_RATE = 4;               // Chrome mutes the sound above 4x
const RATE_STEP = 0.01;           // smaller changes are not worth a playbackRate update
const HUD_INTERVAL_MS = 250;
const MAX_DT_S = 0.1;
const REF_STORE = "videoRefKmh:";
const PICK_HINT = "Pick a video in the planner (/plan) and press Run";
const MOVING_MIN_MPS = 0.5;       // slower counts as standing still in normal mode
const MODE_SPEED = "speed";
const MODE_NORMAL = "normal";
const MODE_ACTIVITY = "activity";
const MODES = [MODE_SPEED, MODE_NORMAL, MODE_ACTIVITY];
const MODE_LABELS = { [MODE_SPEED]: "follows your speed", [MODE_NORMAL]: "plays at normal speed while you run",
  [MODE_ACTIVITY]: "plays at normal speed while the activity runs" };

const params = new URLSearchParams(location.search);
const pinned = params.get("video");

const status = { state: "starting", error: null, id: null };
window.__sim = status;

const feed = new Feed();
const runner = new Runner(feed);
runner.keyboard = params.has("keyboard");
const stats = new RunStats(feed);
const hud = new Hud(feed, runner, stats);
const keys = new Keys(feed, runner, hud);

const video = document.createElement("video");
video.preload = "auto";
video.playsInline = true;
video.preservesPitch = true;
document.getElementById("scene").appendChild(video);

let refKmh = REF_KMH;
let mode = playMode(params.get("mode"));
let selection = null;             // the last video_selected seen on the feed
let queued = false;
let playing = null;               // selectionKey() of what this view plays
let playlist = null;              // video ids when playing a playlist
let track = 0;                    // index in playlist
let loads = 0;                    // only the newest load() may set the video

addEventListener("error", (e) => fail(e.message));
addEventListener("unhandledrejection", (e) => fail(String(e.reason && e.reason.stack || e.reason)));
video.addEventListener("error", () => fail(`could not play the video: ${video.error ? video.error.message || video.error.code : "unknown"}`));
video.addEventListener("canplay", () => {
  if (status.state !== "loading" && status.state !== "switching") return;
  hud.loading(null);
  status.state = "ready";
  status.readyMs = Math.round(performance.now() - status.t0);
});
video.addEventListener("ended", () => {
  if (playlist && track < playlist.length - 1) skip(1); else runner.finished = true;
});

function fail(message) {
  status.state = "error";
  status.error = message;
  hud.loading(`Error: ${message}`, 0);
  console.error(message);
}

function playMode(value) {
  return MODES.includes(value) ? value : MODE_SPEED;
}

function setMode(value) {
  if (playMode(value) === mode) return;
  mode = playMode(value);
  hud.notice(`Video ${MODE_LABELS[mode]}`);
}

/** selectedMode comes with a hub selection and wins over ?mode=. A step ("Next", "Back") keeps the run on screen. */
async function load(id, selectedMode, step) {
  const token = ++loads;
  if (selectedMode) mode = playMode(selectedMode);
  status.id = id;
  status.state = step ? "switching" : "loading";
  status.track = playlist ? track : null;
  status.t0 = performance.now();
  if (!step) hud.loading("Loading video", 0.1);
  try {
    const res = await fetch(`/videos/${encodeURIComponent(id)}/video.json`);
    if (!res.ok) throw new Error(`video.json: HTTP ${res.status}`);
    const meta = await res.json();
    if (token !== loads) return;
    const name = meta.name || id;
    refKmh = savedRef(id);
    hud.setVideo(video, meta.attribution);
    showTrack(name);
    hud.notice(step ? `${step}: ${name} (${track + 1}/${playlist.length})` : `${name}: video ${MODE_LABELS[mode]}`);
    video.src = `/videos/${encodeURIComponent(id)}/video.mp4`;
  } catch (err) {
    if (token === loads) fail(`could not load video ${id}: ${err.message}`);
  }
}

function selectionKey(sel) {
  return sel.playlist && sel.playlist.length ? `playlist:${sel.playlist.join(",")}` : `video:${sel.id}`;
}

function choose(sel) {
  playing = selectionKey(sel);
  playlist = sel.playlist && sel.playlist.length ? sel.playlist : null;
  track = 0;
  status.playlist = playlist;
  load(playlist ? playlist[0] : sel.id, sel.mode);
}

/** N and B: the next or previous video of the playlist, nothing at the ends. */
function skip(delta) {
  const next = track + delta;
  if (!playlist || next < 0 || next >= playlist.length) return;
  track = next;
  runner.finished = false;
  load(playlist[track], null, delta > 0 ? "Next" : "Back");
}

function showTrack(name) {
  const el = document.getElementById("track");
  el.textContent = playlist ? `${track + 1}/${playlist.length}  ${name}` : "";
  el.classList.toggle("hidden", !playlist);
}

function savedRef(id) {
  const kmh = Number(localStorage.getItem(REF_STORE + id));
  return kmh >= MIN_REF_KMH && kmh <= MAX_REF_KMH ? kmh : REF_KMH;
}

function setRef(kmh) {
  if (mode !== MODE_SPEED) { hud.notice("[ and ] set the reference speed in follow-speed mode (P)"); return; }
  refKmh = Math.min(MAX_REF_KMH, Math.max(MIN_REF_KMH, Math.round(kmh / REF_STEP_KMH) * REF_STEP_KMH));
  localStorage.setItem(REF_STORE + status.id, String(refKmh));
  hud.notice(`Video at normal speed when you run ${refKmh.toFixed(1)} km/h`);
}

feed.on((msg) => {
  if (msg.metric !== "video_selected" || pinned) return;
  const changed = !selection || selectionKey(msg) !== selectionKey(selection) || msg.mode !== selection.mode;
  selection = msg;
  if (!changed) return;  // a feed reconnect repeats it
  if (selectionKey(msg) === playing) { setMode(msg.mode); return; }
  if (!status.id) { choose(msg); return; }
  queued = true;
  if (runner.state() === "running") hud.notice("New video queued: loads when you pause or finish");
});

function play() {
  video.play().catch((err) => {
    if (err.name !== "NotAllowedError" || video.muted) return;  // AbortError: a pause came first
    // No user gesture yet: browsers only autoplay muted video.
    video.muted = true;
    hud.notice("The browser blocked the sound: press M to turn it on", 5000);
    video.play().catch((e) => console.warn(e));
  });
}

/** Paused pauses the video; standing still too, except in activity mode. */
function steer() {
  if (status.state !== "ready" || runner.finished) return;
  const fixed = mode !== MODE_SPEED;
  const rate = fixed ? 1 : runner.speed * MPS_TO_KMH / refKmh;
  const moving = mode === MODE_ACTIVITY || (fixed ? runner.speed >= MOVING_MIN_MPS : rate >= MIN_RATE);
  if (runner.state() !== "running" || !moving) {
    if (!video.paused) video.pause();
    return;
  }
  const target = Math.min(rate, MAX_RATE);
  if (Math.abs(video.playbackRate - target) >= RATE_STEP) video.playbackRate = target;
  if (video.paused) play();
}

// A click on the progress bar jumps there; the run goes on from the new spot.
document.getElementById("progress").addEventListener("click", (e) => {
  if (status.state !== "ready" || !(video.duration > 0)) return;
  const box = e.currentTarget.getBoundingClientRect();
  video.currentTime = Math.min(Math.max((e.clientX - box.left) / box.width, 0), 1) * video.duration;
  runner.finished = false;
});

addEventListener("keydown", (e) => {
  if (keys.handle(e)) return;
  if (e.code === "KeyM") { video.muted = !video.muted; hud.notice(video.muted ? "Sound off" : "Sound on"); }
  else if (e.code === "KeyP") setMode(MODES[(MODES.indexOf(mode) + 1) % MODES.length]);
  else if (e.key === "[" || e.code === "BracketLeft") setRef(refKmh - REF_STEP_KMH);
  else if (e.key === "]" || e.code === "BracketRight") setRef(refKmh + REF_STEP_KMH);
  else if (e.code === "KeyN") skip(1);
  else if (e.code === "KeyB") skip(-1);
});

let last = performance.now(), lastHud = 0;
function frame(now) {
  requestAnimationFrame(frame);
  const dt = Math.min(Math.max((now - last) / 1000, 0), MAX_DT_S);
  last = now;
  if (status.state === "ready" || status.state === "switching") runner.update(dt);
  if (queued && runner.state() !== "running") { queued = false; location.reload(); }
  steer();
  if (now - lastHud > HUD_INTERVAL_MS) {
    lastHud = now;
    status.video = { time: video.currentTime, duration: video.duration, rate: video.playbackRate, paused: video.paused, refKmh, mode };
    hud.update();
  }
}

/** Load ?video=ID or the selected video; the feed loads one selected later. */
async function start() {
  if (pinned) { load(pinned); return; }
  let listed = {};
  try {
    const res = await fetch("/api/videos");
    if (res.ok) listed = await res.json();
  } catch (err) {
    console.warn(err);
  }
  if (status.id) return;  // the feed's snapshot came first
  if (listed.selected) choose({ id: listed.selected, mode: listed.mode, playlist: listed.selected_playlist });
  else hud.loading(PICK_HINT, 0);
}

requestAnimationFrame(frame);
start();
