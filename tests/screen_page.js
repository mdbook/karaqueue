// Runs the whole script of screen.html (with kq.js) in node, for tests/test_displays.py. The page is
// real; the document, the socket, the server, the clock, <video> and YouTube's player are stand-ins.
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm");
const STATIC = path.join(__dirname, "../karaqueue/static");
const read = (name) => fs.readFileSync(path.join(STATIC, name), "utf8");
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r)); };

// Options: `room` is what the server says about the room (change it, then hear({ type: "update" })).
// `answer(url)` can answer other requests: { status, body }, or "down" for no answer. `length` is the
// song's in seconds, `audioOnly` a file without a picture, `youtube()` whether YouTube can be reached
// ("half": its script loads, its player never comes up), `search` the query string, `win` more globals.
function open(options) {
  let now = 100000, ids = 0, ws = null;
  const timers = new Map(), sent = [], asked = [], length = options.length || 200;
  const timer = (fn, ms, every) => { timers.set(++ids, { fn, at: now + (ms || 0), every: every ? ms : 0 }); return ids; };

  const element = (tag) => {
    const classes = new Set(), listeners = {}, attrs = {};
    const el = {
      tag, attrs, nodeType: 1, dataset: {}, style: {}, hidden: false, textContent: "", clientWidth: 0,
      firstElementChild: tag === "span" ? null : element("span"),
      classList: {
        add: (...names) => names.forEach((n) => classes.add(n)),
        remove: (...names) => names.forEach((n) => classes.delete(n)),
        contains: (n) => classes.has(n),
        toggle: (n, on = !classes.has(n)) => { if (on) classes.add(n); else classes.delete(n); return on; },
      },
      addEventListener: (type, fn) => (listeners[type] = listeners[type] || []).push(fn),
      emit: (type) => (listeners[type] || []).forEach((fn) => fn({})),
      setAttribute: (k, v) => { attrs[k] = String(v); },
      getAttribute: (k) => k in attrs ? attrs[k] : null,
      removeAttribute: (k) => { delete attrs[k]; },
      append() {}, replaceChildren() {}, remove() {}, replaceWith: (other) => { byId[other.attrs.id] = other; },
    };
    return el;
  };
  const byId = {}, $ = (id) => byId[id] = byId[id] || element("div");

  // A file plays in fake time. As in a browser, a spot set before it has loaded is where it starts, and
  // it's paused once it has ended.
  const video = byId.file = element("video");
  let base = 0, since = 0, paused = true, over = false;
  const position = () => Math.min(length, paused ? base : base + (now - since) / 1000);
  Object.assign(video, {
    readyState: 4, videoWidth: options.audioOnly ? 0 : 640, seeks: [], loads: [], failing: 0, setSinkId: async () => {}, load() {},
    play: async () => {
      if (over) { base = 0; over = false; }
      if (paused) { since = now; paused = false; video.emit("play"); video.emit("playing"); }
    },
    pause: () => { if (!paused) { base = position(); paused = true; video.emit("pause"); } },
  });
  Object.defineProperties(video, {
    currentTime: { get: position, set: (t) => { base = Math.min(t, length); since = now; over = base >= length; video.seeks.push(+t.toFixed(1)); } },
    paused: { get: () => paused }, ended: { get: () => over }, duration: { get: () => length },
    currentSrc: { get: () => video.attrs.src || "" },
    src: { set: (src) => {
      video.attrs.src = src; base = 0; since = now; paused = true; over = false; video.loads.push(src);
      setImmediate(() => video.emit(video.failing-- > 0 ? "error" : "loadedmetadata"));
    } },
  });

  const youtube = { calls: [], state: -1, since: 0 };
  const YT = { PlayerState: { ENDED: 0 }, Player: class {
    constructor(_, config) { if (options.youtube() !== "half") setImmediate(() => config.events.onReady()); youtube.events = config.events; }
    loadVideoById(id, at) { youtube.calls.push("load " + id + " at " + Math.round(at)); youtube.state = 1; youtube.since = now - at * 1000; }
    playVideo() { youtube.calls.push("play"); youtube.state = 1; }
    pauseVideo() { youtube.calls.push("pause"); youtube.state = 2; }
    stopVideo() { youtube.calls.push("stop"); youtube.state = -1; }
    seekTo(t) { youtube.calls.push("seek " + Math.round(t)); youtube.since = now - t * 1000; }
    getPlayerState() { return youtube.state; }
    getCurrentTime() { return (now - youtube.since) / 1000; }
    getDuration() { return length; }
    setVolume() {} mute() {} unMute() {}
  } };
  const head = element("head");
  head.append = (script) => timer(() => {
    if (!options.youtube()) return script.emit("error");
    win.YT = YT;
    win.onYouTubeIframeAPIReady();
  }, 300);

  const storage = () => {
    const kept = new Map();
    return { getItem: (k) => kept.has(k) ? kept.get(k) : null, setItem: (k, v) => kept.set(k, String(v)), removeItem: (k) => kept.delete(k) };
  };
  const body = element("body"), page = { sent, asked, video, youtube, $, body, words: false, room: options.room };
  const win = {
    console, URL, URLSearchParams, crypto: globalThis.crypto, localStorage: storage(), sessionStorage: storage(),
    location: { pathname: "/r/ROOM22/screen", search: options.search || "", protocol: "http:", host: "kq.test", hash: "" },
    document: { body, head, documentElement: element("html"), hidden: false, getElementById: $, createElement: element,
      addEventListener() {}, querySelectorAll: () => [], fonts: { ready: Promise.resolve() } },
    navigator: {}, HTMLMediaElement: { prototype: {} }, addEventListener() {}, requestAnimationFrame() {},
    performance: { now: () => now },
    setTimeout: (fn, ms) => timer(fn, ms), setInterval: (fn, ms) => timer(fn, ms, true),
    clearTimeout: (id) => timers.delete(id), clearInterval: (id) => timers.delete(id),
    WebSocket: class { constructor() { ws = this; page.sockets = (page.sockets || 0) + 1; } close() { this.readyState = 3; } send(text) { sent.push(JSON.parse(text)); } },
    fetch: async (url) => {
      asked.push(url);
      const res = options.answer && options.answer(url) || (url === "/api/rooms/ROOM22" ? { body: page.room } : { status: 404, body: {} });
      if (res === "down") throw new Error("offline");
      const status = res.status || 200;
      return { ok: status < 400, status, json: async () => structuredClone(res.body), arrayBuffer: async () => new ArrayBuffer(24) };
    },
    CdgPlayer: () => ({ sync() {}, clear() { page.words = false; }, load() { page.words = true; } }),
    KQVoice: {}, KQPhone: { receiver: () => ({ drop() {}, hear() {}, sound() {} }) },
    ...options.win,
  };
  win.window = win;
  vm.createContext(win);
  vm.runInContext(read("kq.js"), win);
  const html = read("screen.html");
  vm.runInContext(html.slice(html.indexOf("<script>\n") + 9, html.lastIndexOf("</script>")), win);

  return Object.assign(page, {
    run: (code) => vm.runInContext(code, win),
    hear: async (msg) => { ws.onmessage({ data: JSON.stringify(msg) }); await settle(); },
    // The socket opens. Without `welcome` the screen still waits for the host.
    connect: async (welcome) => {
      ws.readyState = 1;
      ws.onopen();
      await settle();
      if (welcome) await page.hear({ type: "welcome", upload: "key", settings: {}, sound: "", leader: page.run("displayId"), ...welcome });
    },
    // Let this many seconds pass.
    wait: async (seconds) => {
      for (const end = now + seconds * 1000; ;) {
        const [id, next] = [...timers].filter(([, t]) => t.at <= end).sort((a, b) => a[1].at - b[1].at)[0] || [];
        if (!next) { now = end; break; }
        now = Math.max(now, next.at);
        if (next.every) next.at += next.every; else timers.delete(id);
        next.fn();
        await settle();
        if (!paused && position() >= length) { base = length; paused = over = true; video.emit("pause"); video.emit("ended"); await settle(); }
      }
      await settle();
    },
  });
}

const room = (nowPlaying, more) => ({ code: "ROOM22", name: "Friday", rotation: [], options: { gap: 0 }, up_next: null, now_playing: nowPlaying, ...more });
const song = (id, more) => ({ id, singer: "Ana", title: "Song " + id, artist: "", file: "/media/" + id + "?sig=x", media: id + ".mp4", ...more });
const video = (id, more) => ({ id, singer: "Ana", title: "Song " + id, artist: "", video_id: "video-" + id, ...more });

module.exports = { open, room, song, video };
