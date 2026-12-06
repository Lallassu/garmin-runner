// Run view keys: HUD, fullscreen, back to the planner and running on the keyboard.

const PLAN_URL = "/plan";
const POINTER_IDLE_MS = 2500;    // the Videos button shows while the mouse moves

const RUN_KEYS = new Set(["ArrowUp", "ArrowDown", "Space"]);

export class Keys {
  constructor(feed, runner, hud) {
    this.runner = runner;
    this.hud = hud;
    let idle = 0;
    addEventListener("mousemove", () => {
      document.body.classList.add("pointer");
      clearTimeout(idle);
      idle = setTimeout(() => document.body.classList.remove("pointer"), POINTER_IDLE_MS);
    });
    this.auto = false;            // the arrow keys took over because no activity was going
    feed.on((msg) => {
      if (msg.metric !== "activity_state" || !msg.active || !this.auto) return;
      runner.keyboard = false;
      this.auto = false;
      hud.notice("Activity started: the watch drives the speed");
    });
  }

  /** True when the key was used. */
  handle(e) {
    const { runner, hud } = this;
    if (!runner.useKeyboard() && RUN_KEYS.has(e.code) && runner.state() !== "running") {
      runner.keyboard = true;
      this.auto = true;
      hud.notice("Keyboard mode: Up/Down speed, Space pause. Starting an activity on the watch takes over.", 5000);
    }
    if (runner.useKeyboard() && runner.key(e.code)) { e.preventDefault(); return true; }
    if (e.code === "KeyH" || e.key === "?") hud.help();
    else if (e.code === "Escape") hud.help(false);
    else if (e.code === "KeyO") hud.cycleMode();
    else if (e.code === "KeyK") { runner.keyboard = !runner.keyboard; hud.notice(runner.keyboard ? "Keyboard mode: arrows and space" : "Watch mode"); }
    else if (e.code === "KeyL") location.href = PLAN_URL;
    else if (e.code === "KeyF") {
      if (document.fullscreenElement) document.exitFullscreen(); else document.documentElement.requestFullscreen();
    } else return false;
    return true;
  }
}
