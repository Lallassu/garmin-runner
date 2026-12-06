// The runner's speed and distance from the watch (or the keyboard), smoothed between 1 Hz updates.

const SPEED_TAU_S = 1.0;          // exponential smoothing time constant
const SPEED_FRESH_MS = 3000;      // older speed counts as standing still
const KEY_SPEED_STEP = 0.25;      // m/s per key press

export class Runner {
  constructor(feed) {
    this.feed = feed;
    this.distance = 0;
    this.speed = 0;               // smoothed m/s, what the playback rate uses
    this.keyboard = false;
    this.keySpeed = 0;
    this.keyPaused = false;
    this.finished = false;
  }

  /** "waiting", "running", "paused" or "finished". */
  state() {
    if (this.finished) return "finished";
    if (this.useKeyboard()) return this.keyPaused ? "paused" : "running";
    const act = this.feed.get("activity_state");
    if (!act || !act.active) return "waiting";
    return this.paused() ? "paused" : "running";
  }

  paused() {
    const timer = this.feed.get("timer");
    return Boolean(timer && timer.paused_since_ms != null);
  }

  useKeyboard() { return this.keyboard || !this.feed.online; }

  targetSpeed() {
    if (this.useKeyboard()) return this.keyPaused ? 0 : this.keySpeed;
    if (this.state() !== "running") return 0;
    const msg = this.feed.get("running_speed");
    if (!msg || this.feed.age(msg) > SPEED_FRESH_MS) return 0;
    return Math.max(0, msg.speed_mps || 0);
  }

  update(dt) {
    const k = 1 - Math.exp(-dt / SPEED_TAU_S);
    this.speed += (this.targetSpeed() - this.speed) * k;
    if (this.speed < 0.01) this.speed = 0;
    this.distance += this.speed * dt;
  }

  key(code) {
    if (code === "ArrowUp") this.keySpeed += KEY_SPEED_STEP;
    else if (code === "ArrowDown") this.keySpeed = Math.max(0, this.keySpeed - KEY_SPEED_STEP);
    else if (code === "Space") this.keyPaused = !this.keyPaused;
    else return false;
    return true;
  }
}
