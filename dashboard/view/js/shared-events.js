// EventSource-like client for the hub's /events. Every tab shares one stream through a
// shared worker (see events-worker.js); without SharedWorker it falls back to its own.

class SharedEvents {
  constructor(url = "/events") {
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    this.readyState = EventSource.CONNECTING;
    if (typeof SharedWorker === "undefined") {
      this.direct = new EventSource(url);
      this.direct.onopen = () => this.dispatch({ type: "open" });
      this.direct.onerror = () => this.dispatch({ type: "error" });
      this.direct.onmessage = (e) => this.dispatch({ type: "message", data: e.data });
      return;
    }
    this.port = new SharedWorker("/view/js/events-worker.js", { name: "hub-events" }).port;
    this.port.onmessage = (e) => this.dispatch(e.data);
    this.port.start();
    addEventListener("pagehide", () => this.close());
  }

  dispatch(msg) {
    if (msg.type === "open") {
      this.readyState = EventSource.OPEN;
      if (this.onopen) this.onopen();
    } else if (msg.type === "error") {
      // Reconnecting is the worker's job, so a tab never sees the stream closed for good.
      this.readyState = EventSource.CONNECTING;
      if (this.onerror) this.onerror();
    } else if (msg.type === "message" && this.onmessage) {
      this.onmessage({ data: msg.data });
    }
  }

  close() {
    this.readyState = EventSource.CLOSED;
    if (this.direct) this.direct.close();
    if (this.port) { this.port.postMessage("bye"); this.port.close(); }
  }
}
