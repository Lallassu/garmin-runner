// The run overlay: plain DOM, updated a few times per second.

const M_PER_KM = 1000;
const MPS_TO_KMH = 3.6;
const BAR_FILL = "rgba(255,255,255,0.14)";
const BAR_DONE = "rgba(57,135,229,0.55)";
const MODES = ["full", "compact", "off"];
const WATCH_CONNECTED = "connected";
const SPLITS_SHOWN = 8;
const MIN_ESTIMATE_MPS = 0.5;   // slower than this, the km being run gets no estimate

// Graph colours: heart rate by the watch's zones (sent at activity start; until then
// shares of max HR, ?hrmax= sets it), cadence by common running guidance, speed
// against the run's own average.
const HR_MAX_DEFAULT = 190;
const HR_SHARES = [0.5, 0.6, 0.7, 0.8, 0.9];
const ZONE_COLOURS = ["#7aa7d6", "#4cc38a", "#e8c547", "#f0a31a", "#e5484d"];
const BELOW_ZONES = "#9a9c98";
const CAD_ZONES = [[150, "#e5484d"], [165, "#f0a31a"], [175, "#e8c547"], [Infinity, "#4cc38a"]];
const SPEED_ZONES = [[0.92, "#7aa7d6"], [1.04, "#4cc38a"], [1.12, "#f0a31a"], [Infinity, "#e5484d"]];
const HRV_COLOUR = "#b48ef0";
const GRAPHS = { speed: "spark-speed", hr: "spark-hr", hrv: "spark-hrv", cad: "spark-cad" };
const MIN_SPANS = { speed: 1, hr: 10, hrv: 40, cad: 10 };

const $ = (id) => document.getElementById(id);

export class Hud {
  constructor(feed, runner, stats) {
    this.feed = feed;
    this.runner = runner;
    this.stats = stats;
    this.video = null;
    this.mode = 0;
    this.noticeUntil = 0;
    this.hrMax = Number(new URLSearchParams(location.search).get("hrmax")) || HR_MAX_DEFAULT;
  }

  setVideo(video, attribution) {
    this.video = video;
    $("attrib").textContent = (attribution || []).join("  |  ");
  }

  cycleMode() {
    this.mode = (this.mode + 1) % MODES.length;
    document.body.classList.toggle("compact", MODES[this.mode] === "compact");
    document.body.classList.toggle("hud-off", MODES[this.mode] === "off");
  }

  /** Show or hide the key list; no argument toggles. */
  help(show = $("help").classList.contains("hidden")) {
    $("help").classList.toggle("hidden", !show);
  }

  notice(text, ms = 2500) {
    $("notice").textContent = text;
    $("notice").classList.remove("hidden");
    this.noticeUntil = performance.now() + ms;
  }

  loading(text, fraction) {
    const el = $("loading");
    if (text == null) { el.classList.add("hidden"); return; }
    el.classList.remove("hidden");
    $("loading-text").textContent = text;
    $("loading-fill").style.width = `${Math.round(fraction * 100)}%`;
  }

  update() {
    const f = this.feed;
    const speed = f.get("running_speed");
    const shownSpeed = this.runner.useKeyboard() ? this.runner.speed : (speed ? speed.speed_mps : null);
    setText("v-speed", shownSpeed == null ? "--" : (shownSpeed * MPS_TO_KMH).toFixed(1), f.stale("running_speed") && !this.runner.useKeyboard());
    setText("v-pace", pace(shownSpeed));

    const elapsed = this.stats.elapsedMs();
    setText("v-time", elapsed == null ? "--:--" : clock(elapsed));
    setText("v-moving", speed && speed.moving_s != null ? clock(speed.moving_s * 1000) : "--:--");
    setText("v-dist", (this.runner.distance / M_PER_KM).toFixed(2));

    const hr = f.get("heart_rate");
    setText("v-hr", hr ? String(hr.bpm) : "--", f.stale("heart_rate"));
    const hrv = f.get("hrv");
    setText("v-hrv", hrv ? String(hrv.rr_ms) : "--", f.stale("hrv"));

    const cad = f.get("cadence");
    const spm = cad && !f.stale("cadence") ? cad.spm : null;
    setText("v-cad", spm == null ? "--" : String(spm));
    setText("v-stride", spm && shownSpeed ? (shownSpeed * 60 / spm).toFixed(2) : "--");

    const steps = this.stats.steps();
    setText("v-steps", steps == null ? "--" : steps.toLocaleString("en-US"));
    const kcal = this.stats.kcal();
    setText("v-kcal", kcal == null ? "--" : String(kcal));

    const values = { speed: shownSpeed, hr: hr && !f.stale("heart_rate") ? hr.bpm : null,
      hrv: hrv && !f.stale("hrv") ? hrv.rr_ms : null, cad: spm };
    const zone = hr ? this.hrZone(hr.bpm) : 0;
    this.stats.tick(performance.now(), this.runner.state() === "running", this.runner.distance, values,
      values.hr != null ? zone : null);
    setText("v-zone", zone ? `Z${zone}` : (hr ? "<Z1" : ""));
    $("v-zone").style.color = zone ? ZONE_COLOURS[zone - 1] : "";
    $("v-hr").style.color = zone ? ZONE_COLOURS[zone - 1] : "";

    this.badge(this.runner.state());
    // Only shown when something needs attention.
    const watch = f.get("status");
    const problem = this.runner.keyboard ? "Keyboard mode"
      : !f.online ? "No connection to the hub"
      : watch && watch.state !== WATCH_CONNECTED ? "Watch not connected" : "";
    setText("feed", problem);
    $("feed").classList.toggle("hidden", !problem);
    if (this.noticeUntil && performance.now() > this.noticeUntil) {
      $("notice").classList.add("hidden");
      this.noticeUntil = 0;
    }
    for (const k of Object.keys(GRAPHS)) this.graph(k);
    this.drawSplits();
    this.drawZones(zone);
    this.drawPosition();
  }

  badge(state) {
    const el = $("badge");
    const text = { waiting: "Waiting for activity", paused: "PAUSED", finished: "Finished" }[state];
    el.classList.toggle("hidden", !text);
    el.classList.toggle("paused", state === "paused");
    if (text) el.textContent = text;
  }

  /** A history line, each piece coloured by its value. */
  graph(key) {
    const canvas = $(GRAPHS[key]);
    const ctx = fitCanvas(canvas);
    const pts = this.stats.series[key];
    if (pts.length < 2) return;
    const w = canvas.width, h = canvas.height;
    const t0 = pts[0][0], t1 = pts[pts.length - 1][0];
    let lo = Infinity, hi = -Infinity, sum = 0;
    for (const [, v] of pts) { lo = Math.min(lo, v); hi = Math.max(hi, v); sum += v; }
    const span = Math.max(MIN_SPANS[key], hi - lo);
    const colour = this.colourer(key, sum / pts.length);
    const at = ([t, v]) => [(t - t0) / Math.max(1, t1 - t0) * w, h - (v - lo) / span * (h - 4) - 2];
    ctx.lineWidth = 2 * devicePixelRatio;
    ctx.lineCap = "round";
    for (let i = 1; i < pts.length; i++) {
      ctx.strokeStyle = colour(pts[i][1]);
      ctx.beginPath();
      ctx.moveTo(...at(pts[i - 1]));
      ctx.lineTo(...at(pts[i]));
      ctx.stroke();
    }
  }

  /** Running time in each heart rate zone, the current one marked. */
  drawZones(current) {
    const ms = this.stats.zoneMs;
    const el = $("zones");
    el.classList.toggle("hidden", !ms.some((v) => v > 0));
    const longest = Math.max(...ms.slice(1), 1);
    let html = "";
    for (let z = ZONE_COLOURS.length; z >= 1; z--) {
      html += `<div class="split${z === current ? " cur" : ""}"><span class="km" style="color:${ZONE_COLOURS[z - 1]}">Z${z}</span><span class="bar">`
        + `<i style="width:${Math.round(ms[z] / longest * 100)}%;background:${ZONE_COLOURS[z - 1]}"></i></span>`
        + `<span class="t">${clock(ms[z])}</span></div>`;
    }
    if (el.innerHTML !== html) el.innerHTML = html;
  }

  /** 1 to 5, 0 below zone 1. */
  hrZone(bpm) {
    const sent = this.feed.get("hr_zones");
    const lows = sent && sent.bounds.length > HR_SHARES.length ? sent.bounds.slice(0, HR_SHARES.length)
      : HR_SHARES.map((s) => s * this.hrMax);
    return lows.filter((low) => bpm >= low).length;
  }

  colourer(key, mean) {
    if (key === "hr") return (v) => { const z = this.hrZone(v); return z ? ZONE_COLOURS[z - 1] : BELOW_ZONES; };
    if (key === "cad") return (v) => zoneColour(CAD_ZONES, v);
    if (key === "speed") return (v) => zoneColour(SPEED_ZONES, v / (mean || 1));
    return () => HRV_COLOUR;
  }

  /** Time per km, the latest at the bottom; the km being run shows its estimated time. */
  drawSplits() {
    const all = this.stats.splits;
    const el = $("splits");
    const state = this.runner.state();
    el.classList.toggle("hidden", this.runner.distance <= 0 && state !== "running" && state !== "paused");
    const first = Math.max(0, all.length - SPLITS_SHOWN);
    const shown = all.slice(first);
    const left = (all.length + 1) * M_PER_KM - this.runner.distance;
    const speed = this.runner.speed;
    const estimate = speed >= MIN_ESTIMATE_MPS ? this.stats.splitMs() + left / speed * 1000 : null;
    const mean = all.length ? all.reduce((a, b) => a + b, 0) / all.length : estimate;
    const longest = Math.max(...shown, estimate || 0, 1);
    const row = (km, ms, cls, text) => `<div class="split${cls}"><span class="km">${km}</span><span class="bar">`
      + (ms ? `<i style="width:${Math.round(ms / longest * 100)}%;background:${zoneColour(SPEED_ZONES, mean / ms)}"></i>` : "")
      + `</span><span class="t">${text}</span></div>`;
    let html = shown.map((ms, i) => row(first + i + 1, ms, "", clock(ms))).join("");
    html += row(all.length + 1, estimate, " now", estimate ? `~${clock(estimate)}` : "--:--");
    if (el.innerHTML !== html) el.innerHTML = html;
  }

  drawPosition() {
    const v = this.video;
    if (!v) return;
    const canvas = $("position");
    const ctx = fitCanvas(canvas);
    const w = canvas.width, h = canvas.height;
    const doneX = v.duration > 0 ? v.currentTime / v.duration * w : 0;
    ctx.fillStyle = BAR_FILL;
    ctx.fillRect(0, 0, w, h);
    ctx.fillStyle = BAR_DONE;
    ctx.fillRect(0, 0, doneX, h);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(doneX - devicePixelRatio, 0, 2 * devicePixelRatio, h);
  }
}

function zoneColour(zones, v) {
  return zones.find(([top]) => v < top)[1];
}

function fitCanvas(canvas) {
  const w = Math.round(canvas.clientWidth * devicePixelRatio);
  const h = Math.round(canvas.clientHeight * devicePixelRatio);
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, w, h);
  return ctx;
}

function setText(id, text, stale = false) {
  const el = $(id);
  if (el.textContent !== text) el.textContent = text;
  el.classList.toggle("stale", stale);
}

function pace(mps) {
  if (!mps || mps < 0.3) return "--:--";
  return clock(M_PER_KM / mps * 1000);
}

function clock(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, sec = s % 60;
  const mmss = `${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
  return h ? `${h}:${mmss}` : mmss;
}
