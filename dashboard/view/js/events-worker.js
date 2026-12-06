// One /events stream shared by every hub tab: browsers allow only 6 connections per
// host, and each tab holding its own stream left none for the video.

const RETRY_MS = 3000;

const ports = new Set();
const latest = new Map();    // metric -> raw message, replayed to new tabs like the hub's snapshot
let source = null;
let open = false;
let offset = null;           // local clock minus hub clock, ms

function send(msg) {
  for (const port of ports) port.postMessage(msg);
}

function remember(data) {
  let msg;
  try { msg = JSON.parse(data); } catch { return; }
  if (!msg || typeof msg.metric !== "string") return;
  if (msg.metric === "clock") offset = Date.now() - msg.server_ms;
  else latest.set(msg.metric, data);
}

function connect() {
  source = new EventSource("/events");
  source.onopen = () => {
    open = true;
    send({ type: "open" });
  };
  source.onmessage = (e) => {
    remember(e.data);
    send({ type: "message", data: e.data });
  };
  source.onerror = () => {
    open = false;
    send({ type: "error" });
    // The browser gives up on some failures (e.g. an HTTP error); retry ourselves then.
    if (source.readyState === EventSource.CLOSED) setTimeout(connect, RETRY_MS);
  };
}

/** A new tab gets the state so far: open or not, the hub clock, the latest of each metric. */
function welcome(port) {
  if (open) port.postMessage({ type: "open" });
  if (offset != null) {
    const now = Date.now();
    port.postMessage({ type: "message", data: JSON.stringify({ metric: "clock", t: now - offset, server_ms: now - offset }) });
  }
  for (const data of latest.values()) port.postMessage({ type: "message", data });
}

onconnect = (e) => {
  const port = e.ports[0];
  ports.add(port);
  port.onmessage = (m) => { if (m.data === "bye") ports.delete(port); };
  port.start();
  if (!source) connect();
  else welcome(port);
};
