// Per-run numbers derived from the daily counters, graph histories and km splits.

const HISTORY_MS = 5 * 60 * 1000;
const SAMPLE_MS = 2000;
const M_PER_KM = 1000;
export const SERIES = ["speed", "hr", "hrv", "cad"];

export class RunStats {
  constructor(feed) {
    this.feed = feed;
    this.stepsBase = null;
    this.kcalBase = null;
    this.series = Object.fromEntries(SERIES.map((k) => [k, []]));   // [localMs, value]
    this.lastSample = 0;
    this.splits = [];         // ms per finished km
    this.zoneMs = [0, 0, 0, 0, 0, 0];   // running time per heart rate zone, index 0 below zone 1
    this.runMs = 0;           // time spent running, for the splits
    this.splitStart = 0;
    this.lastTick = null;
    this.wasActive = null;
    feed.on((msg) => this.receive(msg));
  }

  receive(msg) {
    if (msg.metric === "activity_state") this.activity(msg.active);
  }

  /** Samples the graphs, counts km splits and time per zone (null when no fresh heart rate). */
  tick(now, running, distance, values, zone) {
    if (this.lastTick != null && running) {
      this.runMs += now - this.lastTick;
      if (zone != null) this.zoneMs[zone] += now - this.lastTick;
    }
    this.lastTick = now;
    while (distance >= (this.splits.length + 1) * M_PER_KM) {
      this.splits.push(this.runMs - this.splitStart);
      this.splitStart = this.runMs;
    }
    if (!running || now - this.lastSample < SAMPLE_MS) return;
    this.lastSample = now;
    for (const k of SERIES) {
      const pts = this.series[k];
      if (values[k] != null) pts.push([now, values[k]]);
      while (pts.length && now - pts[0][0] > HISTORY_MS) pts.shift();
    }
  }

  /** Time in the km being run now. */
  splitMs() { return this.runMs - this.splitStart; }

  activity(active) {
    if (active && !this.wasActive) {
      this.stepsBase = this.value("steps", "count");
      this.kcalBase = this.value("calories", "active");
    }
    this.wasActive = Boolean(active);
  }

  value(metric, field) {
    const m = this.feed.get(metric);
    return m && m[field] != null ? m[field] : null;
  }

  runDelta(metric, field, baseKey) {
    const now = this.value(metric, field);
    if (now == null || !this.wasActive) return null;
    if (this[baseKey] == null || now < this[baseKey]) this[baseKey] = now;  // late join or midnight reset
    return now - this[baseKey];
  }

  steps() { return this.runDelta("steps", "count", "stepsBase"); }
  kcal() { return this.runDelta("calories", "active", "kcalBase"); }

  /** Elapsed run time in ms, pauses excluded, from the hub's timer message. */
  elapsedMs() {
    const t = this.feed.get("timer");
    if (!t || t.started_ms == null) return null;
    const end = t.ended_ms != null ? this.feed.localTime(t.ended_ms) : Date.now();
    let paused = t.paused_ms || 0;
    if (t.paused_since_ms != null) paused += Math.max(0, end - this.feed.localTime(t.paused_since_ms));
    return end - this.feed.localTime(t.started_ms) - paused;
  }
}
