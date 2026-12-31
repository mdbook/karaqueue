"""The scripts of the home, guest, host and screen pages, run in node with a small stand-in for the
browser and the server: what a phone keeps, shows and sends when taps, answers and connections go wrong."""
import json
import shutil
import subprocess

import pytest

from karaqueue.app import STATIC

# open(file, path, {store, serve, http}) runs kq.js and the page's own script. `serve(call)` answers its
# requests with [status, data, headers]. Two pages given the same `store` share a browser's storage.
BROWSER = """
const assert = require("assert/strict"), fs = require("fs"), vm = require("vm");
class El {
  constructor(tag) { Object.assign(this, { tagName: tag.toUpperCase(), nodeType: 1, children: [], attrs: {}, dataset: {}, on: {}, value: "", className: "", hidden: false, parent: null, text: "" });
    this.style = { setProperty() {} };
    const names = () => this.className.split(" ").filter(Boolean);
    this.classList = { contains: (c) => names().includes(c), add: (c) => this.classList.toggle(c, true), remove: (c) => this.classList.toggle(c, false),
      toggle: (c, on = !names().includes(c)) => { this.className = names().filter((x) => x !== c).concat(on ? c : []).join(" "); } }; }
  append(...kids) { for (const k of kids) { const el = k.nodeType ? k : { nodeType: 3, textContent: String(k) }; el.parent = this; this.children.push(el); } }
  replaceChildren(...kids) { this.children = []; this.text = ""; this.append(...kids); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this); }
  setAttribute(k, v) { this.attrs[k] = v; if (k === "class") this.className = v; else if (["href", "download", "disabled"].includes(k)) this[k] = v; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(type, fn) { if (fn) (this.on[type] ||= []).push(fn); }
  fire(type, extra) { return Promise.all([...(this.on[type] || []), this["on" + type]].filter(Boolean).map((fn) => fn({ target: this, preventDefault() {}, ...extra }))); }
  click() { this.clicked = true; clicks.push(this); return this.fire("click"); }
  showModal() { openDialog = this; }
  focus() {} select() {} getBoundingClientRect() { return {}; }
  get textContent() { return this.text || this.children.map((c) => c.textContent).join(""); }
  set textContent(v) { this.children = []; this.text = String(v); }
  all() { return this.children.filter((c) => c.nodeType === 1).flatMap((c) => [c, ...c.all()]); }
  labelled(text) { return this.all().find((e) => (e.attrs["aria-label"] || e.textContent) === text && e.tagName === "BUTTON"); }
  querySelectorAll(s) { return this.all().filter((e) => s[0] === "." ? e.classList.contains(s.slice(1)) : e.tagName === s.toUpperCase()); }
  querySelector(s) { return this.querySelectorAll(s)[0] || (/^[a-z.-]+$/.test(s) ? new El("i") : null); }
}
let clicks = [], openDialog = null;
const settle = async () => { for (let i = 0; i < 40; i++) await new Promise((r) => setImmediate(r)); };
function open(file, path, { store = {}, serve = () => [200, {}], http = false } = {}) {
  const url = new URL(path, http ? "http://192.168.1.10:8000" : "https://party.test"), html = fs.readFileSync(STATIC + "/" + file, "utf8");
  const ids = {}, heard = {}, calls = [], toasts = [], sockets = [], copies = [];
  for (const [tag, name, id] of html.matchAll(/<([a-z0-9]+)\\b[^>]*\\bid="([^"]+)"[^>]*>/g)) { ids[id] = new El(name); ids[id].hidden = /\\shidden[\\s>]/.test(tag); }
  const listen = (type, fn) => (heard[type] ||= []).push(fn);
  const document = { hidden: false, body: new El("body"), activeElement: null, fonts: { ready: Promise.resolve() }, getElementById: (id) => ids[id] || null,
    createElement: (tag) => new El(tag), createElementNS: (_, tag) => new El(tag), addEventListener: listen, querySelectorAll: () => [],
    querySelector: (s) => s === "dialog[open]" ? openDialog : /^#\\S+ \\S+$/.test(s) ? ids[s.slice(1).split(" ")[0]].querySelector(s.split(" ")[1]) : new El("i"),
    execCommand: () => { const box = openDialog || document.body, field = box.children.find((c) => c.tagName === "TEXTAREA"); if (field) copies.push(field.textContent); return !!field; } };
  const localStorage = { getItem: (k) => store[k] ?? null, setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, get length() { return Object.keys(store).length; }, key: (i) => Object.keys(store)[i] };
  class WebSocket { static OPEN = 1; constructor() { this.readyState = 1; sockets.push(this); } send() {} close() { this.readyState = 3; } }
  const fetch = async (path, o = {}) => {
    const call = { path, method: o.method || "GET", key: ((o.headers || {}).Authorization || "").slice(7), body: o.body && JSON.parse(o.body) };
    calls.push(call);
    const [status, data, headers = {}] = await serve(call);
    return { ok: status < 400, status, json: async () => data, blob: async () => ({}), headers: { get: (k) => headers[k.toLowerCase()] ?? null } };
  };
  class Observer { observe() {} }
  class PageURL extends URL { static createObjectURL() { return "blob:x"; } static revokeObjectURL() {} }
  const location = { pathname: url.pathname, search: url.search, hash: url.hash, host: url.host, origin: url.origin, protocol: url.protocol, href: url.href };
  const page = vm.createContext({ console, document, localStorage, location, fetch, WebSocket, crypto, Intl, URL: PageURL, URLSearchParams, navigator: http ? {} : { clipboard: { writeText: async (t) => copies.push(t) } },
    isSecureContext: !http, sessionStorage: localStorage, HTMLMediaElement: El, performance, setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, requestAnimationFrame() {}, addEventListener: listen, confirm: () => true,
    history: { state: null, replaceState() { location.hash = ""; }, pushState() {} }, matchMedia: () => ({ matches: true, addEventListener() {} }), IntersectionObserver: Observer, ResizeObserver: Observer, KQPhone: { receiver: () => ({}) }, CdgPlayer: () => ({}) });
  page.toasts = toasts;
  vm.runInContext("var window = globalThis;" + fs.readFileSync(STATIC + "/kq.js", "utf8") + ";flash = (m) => toasts.push(m);", page);
  vm.runInContext(html.split('<script src="/static/kq.js"></script>')[1].match(/<script>([\\s\\S]*?)<\\/script>/)[1], page);
  return { ids, store, calls, toasts, sockets, copies, document, location, run: (js) => vm.runInContext(js, page), hear: (type) => (heard[type] || []).forEach((fn) => fn({})),
    update: async () => { sockets.at(-1).onmessage({ data: '{"type":"update"}' }); await settle(); } };
}
// A room as the server tells it. people: [{ id, name, key, songs: [{ id, title, artist }] }], in singing order.
const song = (id, title) => ({ id, title, artist: "" });
const state = (people, more = {}) => ({ code: "ABC234", name: "Friday", options: { youtube: true, library: true }, paused: false, touched_at: 1, now_playing: null,
  up_next: people.length ? { singer: people[0].name } : null, rotation: people.map((p) => ({ id: p.id, name: p.name, queued: p.songs.length })), ...more });
const guestRoom = (people) => (call) => {
  const me = people.find((p) => p.key === call.key);
  if (call.path === "/api/config") return [200, {}];
  if (call.path === "/api/rooms/ABC234") return [200, state(people)];
  if (call.path === "/api/rooms/ABC234/me") return call.key === "HOST" ? [200, { role: "host" }] : me ? [200, { role: "singer", id: me.id, name: me.name, account: false, songs: me.songs.slice() }] : [401, {}];
  const gone = call.method === "DELETE" && /songs\\/(\\d+)$/.exec(call.path);
  if (gone) me.songs = me.songs.filter((s) => s.id !== Number(gone[1]));
  return [200, {}];
};
const robin = () => ({ id: 1, name: "Robin", key: "ROBIN", songs: [song(11, "One"), song(12, "Two"), song(13, "Three")] });
const joined = () => ({ "kq:ABC234": '{"role":"singer","token":"ROBIN"}' });
const room = "/r/ABC234";
"""


def browse(script):
    if not shutil.which("node"):
        pytest.skip("needs node")
    whole = "const STATIC = " + json.dumps(str(STATIC)) + ";" + BROWSER + "(async () => {" + script + """
})().then(() => process.exit(0), (e) => { console.error(e); process.exit(1); });"""
    done = subprocess.run(["node", "-"], input=whole, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr


def test_a_singer_who_opens_a_co_host_link_keeps_their_spot():
    browse("""
const store = joined(), serve = guestRoom([robin()]);
const tab = open("room.html", room, { store, serve });
await settle();
open("host.html", room + "/host#key=HOST", { store, serve: () => [500, {}] });
assert.deepEqual(JSON.parse(store["kq:ABC234"]), { role: "host", token: "HOST" });

// The guest page they had open, and one opened after it.
await tab.update();
const fresh = open("room.html", room, { store, serve });
await settle();
for (const page of [tab, fresh]) {
  assert.deepEqual(page.toasts, []);
  assert.equal(page.ids["join-card"].hidden, true);
  assert.equal(page.ids["my-song-count"].textContent, "3");
  assert.match(page.ids.whoami.textContent, /Robin.*Open the host page/);
}
// Without the host key it's a singer's phone again.
delete store["kq:ABC234"];
await tab.update();
assert.equal(tab.ids["join-card"].hidden, true);
assert.doesNotMatch(tab.ids.whoami.textContent, /host/);
""")


def test_the_owner_of_a_room_can_host_it_from_a_phone_that_sings_in_it():
    browse("""
const store = { ...joined(), "kq:account": '{"token":"STAFF","name":"Robin"}' }, inRoom = guestRoom([robin()]);
const home = open("index.html", "/", { store, serve: (call) =>
  call.path === "/api/admin/me/rooms" ? [200, { account: true, rooms: [{ code: "ABC234", name: "Friday" }] }]
    : call.path === "/api/admin/me/rooms/ABC234/host" ? [200, { host_token: "HOST" }] : inRoom(call) });
await settle();
const spots = () => home.run("rooms.joined.map((r) => r.spot.text).join()");
assert.equal(spots(), "3 songs queued");
await home.run("roomRow(rooms.hosting[0])").querySelector("a").fire("click");
assert.equal(home.location.href, room + "/host");
assert.equal(JSON.parse(store["kq:ABC234"]).token, "HOST");
assert.equal(JSON.parse(store["kq:ABC234:singer"]).token, "ROBIN");

// Back home the room is in both columns, and forgetting one side leaves the other.
await home.run("loadRooms()");
assert.equal(home.run("rooms.hosting.length"), 1);
assert.equal(spots(), "3 songs queued");
home.run("forget([rooms.joined[0].slot], '')");
assert.equal(home.run("rooms.hosting.length + '/' + rooms.joined.length"), "1/0");
assert.equal(store["kq:ABC234:singer"], undefined);
assert.equal(JSON.parse(store["kq:ABC234"]).role, "host");
""")


def test_the_home_page_finds_a_spot_tied_to_an_account_by_singer_not_by_name():
    browse("""
const kim = { id: 1, name: "Kim", key: "KIM", songs: [song(11, "One")] }, other = { id: 2, name: "Samantha", key: "OTHER", songs: [] };
const inRoom = guestRoom([kim, other]);
const home = open("index.html", "/", { store: { "kq:guest": '{"token":"GUEST","name":"Samantha"}' }, serve: (call) =>
  call.path === "/api/guests/me" ? [200, { name: "Samantha", rooms: [{ code: "ABC234", name: "Friday", singer_id: 1 }] }] : inRoom(call) });
await settle();
assert.equal(home.run("rooms.joined[0].spot.text"), "1 song queued");
""")


def test_a_page_that_was_away_catches_up_even_when_its_socket_still_looks_open():
    browse("""
const pages = { guest: ["room.html", room], host: ["host.html", room + "/host"] };
for (const [file, path] of Object.values(pages)) {
  const page = open(file, path, { store: joined(), serve: () => new Promise(() => {}) });
  page.run("let refetched = 0, time = 1e6; Date.now = () => time; live(() => { refetched++; })");
  const asked = () => page.run("refetched"), sockets = () => page.sockets.length;
  const see = (visible) => { page.document.hidden = !visible; page.hear("visibilitychange"); };
  const before = sockets(), first = page.sockets.at(-1);
  assert.equal(asked(), 1);
  // A quick look at another tab: ask again, on the same socket.
  see(false); page.run("time += 1000"); see(true);
  assert.deepEqual([asked(), sockets()], [2, before]);
  // A locked phone: a new socket too (the page's own live() gets one as well), and the old one's end changes nothing.
  see(false); page.run("time += 60000"); see(true);
  assert.equal(sockets(), before + 2);
  assert.deepEqual([first.readyState, first.onclose, first.onmessage], [3, null, null]);
  page.sockets.at(-1).onopen();
  assert.equal(asked(), 3);
  // Out of Wi-Fi with the page in view.
  page.hear("offline"); page.run("time += 60000"); page.hear("online");
  assert.equal(sockets(), before + 4);
  // Turned away for too many connections: wait it out, but not forever after.
  const last = page.sockets.at(-1);
  last.readyState = 3; last.onclose({ code: 4429 });
  see(false); page.run("time += 60000"); see(true);
  assert.equal(sockets(), before + 5); // only the page's own
  last.readyState = 1; last.onopen();
  see(false); page.run("time += 60000"); see(true);
  assert.equal(sockets(), before + 7);
}

// A screen keeps its socket when it was only out of view: losing it would cut its sound and phone mic.
const kq = open("room.html", room, { serve: () => new Promise(() => {}) });
kq.run("let refetched = 0, time = 1e6; Date.now = () => time; live(() => { refetched++; }, { steady: true })");
const mine = kq.sockets.at(-1);
kq.document.hidden = true; kq.hear("visibilitychange"); kq.run("time += 60000"); kq.document.hidden = false; kq.hear("visibilitychange");
assert.deepEqual([mine.readyState, kq.run("refetched")], [1, 2]);
kq.hear("offline"); kq.run("time += 60000"); kq.hear("online");
assert.equal(mine.readyState, 3);
""")


def test_buttons_on_the_guest_page_work_while_it_refreshes():
    browse("""
const people = [robin()], inRoom = guestRoom(people);
let hold = null, fail = false;
const page = open("room.html", room, { store: joined(), serve: async (call) => {
  if (call.path.endsWith("/me")) { await hold; if (fail) return [502, {}]; }
  return inRoom(call);
} });
await settle();
let go;
hold = new Promise((r) => { go = r; });
await page.update();
await page.ids.turn.querySelector(".lyrics-btn").fire("click");
assert.equal(page.ids.monitor.hidden, false);
await page.ids.mine.labelled("Move One down").click();
go();
await settle();
assert.equal(page.ids.monitor.hidden, false);
assert.deepEqual(page.calls.filter((c) => c.method === "PUT").map((c) => c.body.order), [[12, 11, 13]]);
assert.deepEqual(page.toasts, []);

// One failed answer says so once, and the buttons still work.
fail = true;
await page.update();
fail = false;
await page.ids.mine.labelled("Move One down").click();
assert.equal(page.toasts.length, 1);
assert.equal(page.calls.filter((c) => c.method === "PUT").length, 2);

// A key the server no longer knows still brings the join form back.
people.length = 0;
await page.update();
assert.equal(page.ids["join-card"].hidden, false);
""")


def test_a_double_tap_on_remove_takes_one_song():
    browse("""
const people = [robin()], inRoom = guestRoom(people);
let refuse = false;
const page = open("room.html", room, { store: joined(), serve: (call) => refuse && call.method === "DELETE" ? [500, {}] : inRoom(call) });
page.run("let time = 1e6; Date.now = () => time");
await settle();
const left = () => people[0].songs.map((s) => s.title).join(), first = () => page.ids.mine.querySelectorAll(".remove")[0];
// Both taps before the list redraws, and one more right after, when Two is under the finger.
await Promise.all([first().click(), first().click()]);
await settle();
await first().click();
await settle();
assert.equal(left(), "Two,Three");
assert.deepEqual(page.toasts, ["Removed One"]);
page.run("time += 600");
// One that didn't work can be tried again.
refuse = true;
await first().click();
refuse = false;
await first().click();
await settle();
assert.equal(left(), "Three");
""")


def test_a_saved_recording_is_named_after_its_song_and_keeps_its_file_type():
    browse("""
const inRoom = guestRoom([robin()]);
let header = "attachment; filename*=utf-8''KaraQueue%2012-ab12.mp4"; // how the server sends it
const page = open("room.html", room, { store: joined(), serve: (call) => call.path.endsWith("/file") ? [200, {}, { "content-disposition": header }] : inRoom(call) });
await settle();
const name = async (title) => { clicks = []; await page.run("download(" + JSON.stringify({ id: 1, title }) + ")"); return clicks[0].download; };
assert.equal(await name("Mr. Brightside"), "Mr. Brightside.mp4");
header = 'attachment; filename="take.webm"';
assert.equal(await name("AC/DC: Live?"), "AC DC  Live .webm");
""")


def test_copy_buttons_work_on_a_plain_http_address():
    browse("""
const link = (call) => /\\/link$/.test(call.path) ? [200, { link: "http://192.168.1.10:8000/made-up", minutes: 10, qr_svg: "" }] : null;
const inRoom = guestRoom([robin()]);
for (const http of [true, false]) {
  const page = open("room.html", room, { http, store: joined(), serve: (call) => link(call) || inRoom(call) });
  await settle();
  await page.ids["move-phone"].fire("click");
  await page.ids["move-box"].labelled("Copy link").click();
  assert.deepEqual(page.copies, ["http://192.168.1.10:8000/made-up"]);
  assert.match(page.toasts[0], /^Copied/);

  // On the host page both links sit in a dialog, and nothing behind an open dialog can be copied.
  const host = open("host.html", room + "/host", { http, serve: (call) => link(call) || new Promise(() => {}) });
  await host.run("signInPhone({ id: 1, name: 'Robin' })");
  await host.ids["move-body"].labelled("Copy link").click();
  await host.ids["copy-host"].fire("click");
  await host.ids["move-body"].labelled("Copy link").click();
  assert.deepEqual(host.copies, Array(2).fill("http://192.168.1.10:8000/made-up"));
  assert.deepEqual(host.toasts, ["Copied. Send it to Robin only.", "Host link copied"]);
  openDialog = null;

  const admin = open("admin.html", "/admin", { http, serve: () => new Promise(() => {}) });
  await admin.run("linkBox('http://192.168.1.10:8000/admin#invite=made-up')").labelled("Copy").click();
  await admin.run("tunnelStatus({ tunnel: { state: 'up', label: 'Tunnel', url: 'https://made-up.test', qr_svg: '' } })").labelled("Copy").click();
  assert.deepEqual(admin.toasts, ["Link copied", "Copied"]);
  assert.deepEqual(admin.copies, ["http://192.168.1.10:8000/admin#invite=made-up", "https://made-up.test"]);
}
""")


def test_a_late_answer_never_puts_the_song_before_back():
    browse("""
const people = [robin()], playing = (id, singer) => ({ now_playing: { id, singer, title: "Song " + id, artist: "" } });
const pages = [["screen.html", "/r/ABC234/screen", "/api/rooms/ABC234", (more) => state(people, more)],
  ["host.html", "/r/ABC234/host", "/api/rooms/ABC234/host", (more) => state(people, { singers: [], ...more })]];
for (const [file, path, asks, answer] of pages) {
  const waiting = [];
  const page = open(file, path, { serve: (call) => call.path === asks && call.method === "GET" ? new Promise((r) => waiting.push(r)) : new Promise(() => {}) });
  // Only the order of the answers matters here, not what gets drawn.
  page.run("let shows = []; for (const f of ['render', 'renderShow']) if (typeof globalThis[f] === 'function') globalThis[f] = () => { shows.push(state.now_playing.id); };"
    + "for (const f of ['syncVideo', 'syncRecording', 'showStuck', 'renderSingers', 'renderRules', 'renderSound', 'renderPhones', 'refreshPhones']) if (typeof globalThis[f] === 'function') globalThis[f] = async () => {};");
  const from = waiting.length;
  page.run("refresh(); refresh(); refresh()");
  waiting[from + 1]([200, answer(playing(2, "Bo"))]);
  await settle();
  waiting[from]([200, answer(playing(1, "Ann"))]);
  await settle();
  assert.equal(page.run("state.now_playing.id"), 2, file);
  waiting[from + 2]([200, answer(playing(3, "Cy"))]);
  await settle();
  assert.equal(page.run("shows.join()"), "2,3", file);
}
""")


def test_copying_from_an_open_dialog_in_a_real_browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as e:  # no browser installed here
            pytest.skip(f"Chromium isn't available: {e}")
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<dialog><button>Copy</button></dialog>"))
        page.goto("http://192.0.2.1/r/ABC234")  # plain http on the network, so there's no clipboard API
        page.add_script_tag(content=(STATIC / "kq.js").read_text())
        page.evaluate("""() => {
          window.copied = [];
          document.addEventListener("copy", () => copied.push(document.activeElement.value));
          document.querySelector("dialog").showModal();
          document.querySelector("button").onclick = () => copyText("made-up link").then(() => copied.push("ok"), (e) => copied.push(e.message));
        }""")
        page.click("button")
        page.wait_for_function("copied.length > 0")
        assert page.evaluate("[navigator.clipboard === undefined, ...copied]") == [True, "made-up link", "ok"]
        assert page.evaluate("document.activeElement.tagName") == "BUTTON"
        browser.close()
