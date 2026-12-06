// Live data from the hub's Server-Sent Events stream (/events).

const STALE_MS = 15000;

export class Feed {
  constructor(url = "/events") {
    this.latest = {};        // metric -> last message
    this.offset = 0;         // local clock minus hub clock, ms
    this.online = false;
    this.listeners = [];
    this.source = new SharedEvents(url);   // a global from shared-events.js
    this.source.onopen = () => { this.online = true; };
    this.source.onerror = () => { this.online = false; };
    this.source.onmessage = (e) => this.receive(e.data);
  }

  receive(text) {
    let msg;
    try { msg = JSON.parse(text); } catch { return; }
    if (msg.metric === "clock") {
      this.offset = Date.now() - msg.server_ms;
      return;
    }
    this.online = true;
    this.latest[msg.metric] = msg;
    for (const fn of this.listeners) fn(msg);
  }

  on(fn) { this.listeners.push(fn); }

  get(metric) { return this.latest[metric]; }

  /** Age of a message in ms, on the local clock. */
  age(msg) { return msg ? Date.now() - (msg.t + this.offset) : Infinity; }

  stale(metric) { return this.age(this.latest[metric]) > STALE_MS; }

  localTime(hubMs) { return hubMs + this.offset; }
}
