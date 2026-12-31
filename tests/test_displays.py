import asyncio
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from karaqueue.app import STATIC
from karaqueue.displays import Hub
from karaqueue.store import Error, Store


class Socket:
    def __init__(self):
        self.messages = []

    async def send_json(self, message):
        self.messages.append(message)


def room():
    store = Store()
    created = store.create_room("Friday")
    return Hub(store), created["code"], created["host_token"]


async def admit(hub, code, host, display_id, **settings):
    ws = Socket()
    hub.connect(code, ws)
    await hub.receive(code, ws, {"type": "hello", "host": host,
                               "display": {"id": display_id, **settings}})
    return ws


def test_two_screens_follow_one_clock_by_default_without_changing_sound():
    async def check():
        hub, code, host = room()
        first = await admit(hub, code, host, "first-screen")
        second = await admit(hub, code, host, "second-screen", mic=True)
        for ws in (first, second):
            welcome = ws.messages[0]
            assert welcome["sound"] == "" and welcome["leader"] == "first-screen"
            assert welcome["settings"]["muted"] is False
        assert second.messages[0]["settings"]["mic"] is True
        first.messages.clear()
        second.messages.clear()
        clock = {"type": "clock", "song": 7, "state": "playing", "time": 42.5}
        await hub.receive(code, second, clock)  # followers cannot steer the room's clock
        await hub.receive(code, Socket(), clock)  # nor can an unadmitted screen or phone
        assert first.messages == second.messages == []
        await hub.receive(code, first, clock)
        assert first.messages == []
        assert second.messages == [{**clock, "display": "first-screen"}]

    asyncio.run(check())


def test_resetting_host_links_drops_what_the_old_key_let_in_and_keeps_paired_screens():
    async def check():
        hub, code, host = room()
        tv = await admit(hub, code, None, "tv-screen")
        await hub.let_in(code, hub.waiting_list(code)[0]["id"], True)
        cohost = await admit(hub, code, host, "cohost-screen")
        page = Socket()
        hub.connect(code, page)
        await hub.receive(code, page, {"type": "watch", "host": host, "on": True})
        fresh = hub.store.reset_host(code, host)
        cohost.messages.clear()
        await hub.sign_out_hosts(code)
        assert [d["id"] for d in hub.list(code)] == ["tv-screen"]
        assert {"type": "hello-again"} in cohost.messages and {"type": "hello-again"} not in tv.messages
        assert not hub.watchers[code] and {"type": "meters", "on": False} in tv.messages
        # The old key asks to join like any stranger; the browser with the new key comes straight back.
        hello = {"type": "hello", "display": {"id": "cohost-screen"}}
        await hub.receive(code, cohost, {**hello, "host": host})
        assert len(hub.waiting_list(code)) == 1 and len(hub.list(code)) == 1
        await hub.receive(code, cohost, {**hello, "host": fresh})
        assert hub.waiting_list(code) == [] and len(hub.list(code)) == 2

    asyncio.run(check())


@pytest.mark.parametrize("leave", ["disconnect", "forget", "queue"])
def test_leader_fails_over_when_it_leaves_or_has_no_video(leave):
    async def check():
        hub, code, host = room()
        queue = await admit(hub, code, host, "queue-screen", layout="splash")
        first = await admit(hub, code, host, "first-screen")
        second = await admit(hub, code, host, "second-screen", layout="confidence")
        assert hub.leader(code) == "first-screen"
        assert any(m.get("leader") == "first-screen" for m in queue.messages)
        second.messages.clear()
        if leave == "disconnect":
            await hub.disconnect(code, first)
        elif leave == "forget":
            await hub.forget(code, "first-screen")
        else:
            await hub.command(code, "first-screen", {"layout": "queue"}, None)
        assert hub.leader(code) == "second-screen"
        assert {"type": "sound", "display": "", "leader": "second-screen"} in second.messages
        second.messages.clear()
        await hub.receive(code, first, {"type": "clock", "song": 7, "time": 2})
        assert second.messages == []
        await hub.receive(code, second, {"type": "clock", "song": 7, "state": "playing", "time": 50})
        assert queue.messages[-1] == {"type": "clock", "display": "second-screen", "song": 7,
                                      "state": "playing", "time": 50}

    asyncio.run(check())


def test_sound_from_takes_the_clock_and_falls_back_without_changing_the_sound_choice():
    async def check():
        hub, code, host = room()
        first = await admit(hub, code, host, "first-screen")
        panel = await admit(hub, code, host, "panel-screen", panel=True, layout="video")
        hub.store.set_options(code, host, {"sound": "panel-screen"})
        await hub.send_sound(code)
        assert first.messages[-1] == {"type": "sound", "display": "panel-screen", "leader": "panel-screen"}
        await hub.receive(code, panel, {"type": "clock", "song": 7, "state": "paused", "time": 12})
        assert first.messages[-1] == {"type": "clock", "display": "panel-screen", "song": 7,
                                      "state": "paused", "time": 12}
        await hub.disconnect(code, panel)
        assert first.messages[-1] == {"type": "sound", "display": "panel-screen", "leader": "first-screen"}
        assert hub.store.sound(code) == "panel-screen"
        # Reconnecting the chosen sound screen takes the clock back; clearing the choice
        # returns it to the oldest connected video screen, without changing any settings.
        await admit(hub, code, host, "panel-screen", panel=True, layout="video")
        assert hub.leader(code) == "panel-screen"
        hub.store.set_options(code, host, {"sound": ""})
        await hub.send_sound(code)
        assert first.messages[-1] == {"type": "sound", "display": "", "leader": "first-screen"}

    asyncio.run(check())


@pytest.mark.parametrize("layout", ["queue", "splash"])
def test_sound_from_without_video_relays_heartbeats_without_taking_the_clock(layout):
    async def check():
        hub, code, host = room()
        sound = await admit(hub, code, host, "sound-screen", layout=layout)
        first = await admit(hub, code, host, "first-screen")
        second = await admit(hub, code, host, "second-screen")
        hub.store.set_options(code, host, {"sound": "sound-screen"})
        await hub.send_sound(code)
        assert hub.leader(code) == "first-screen"
        assert first.messages[-1] == {"type": "sound", "display": "sound-screen", "leader": "first-screen"}
        for ws in (sound, first, second):
            ws.messages.clear()
        heartbeat = {"type": "clock", "song": None, "state": "idle", "time": None}
        await hub.receive(code, second, {**heartbeat, "display": "sound-screen"})
        await hub.receive(code, Socket(), {**heartbeat, "display": "sound-screen"})
        assert first.messages == []  # only the admitted sound socket can keep it alive
        for _ in range(10):
            await hub.receive(code, sound, heartbeat)
        expected = [{**heartbeat, "display": "sound-screen"}] * 10
        assert first.messages == second.messages == expected
        assert sound.messages == []
        assert hub.leader(code) == "first-screen"
        await hub.disconnect(code, sound)
        first.messages.clear()
        await hub.receive(code, sound, heartbeat)
        assert first.messages == []  # a departed source no longer keeps followers quiet
        assert hub.store.sound(code) == "sound-screen"
        hub.store.delete_room(code)
        await hub.receive(code, first, heartbeat)  # late clocks after room removal are harmless

    asyncio.run(check())


def test_disconnecting_after_the_room_is_removed_still_forgets_the_screen():
    async def check():
        hub, code, host = room()
        first = await admit(hub, code, host, "first-screen")
        await admit(hub, code, host, "second-screen")
        hub.store.delete_room(code)
        await hub.disconnect(code, first)
        assert "first-screen" not in hub.displays[code]

    asyncio.run(check())


@pytest.mark.parametrize("action", ["seek", "play", "pause", "restart"])
def test_transport_on_a_follower_moves_every_screen_but_settings_stay_local(action):
    async def check():
        hub, code, host = room()
        first = await admit(hub, code, host, "first-screen")
        second = await admit(hub, code, host, "second-screen")
        first.messages.clear()
        second.messages.clear()
        if action == "seek":
            with pytest.raises(Error):
                await hub.command(code, "second-screen", {}, action)
            assert first.messages == second.messages == []
        await hub.command(code, "second-screen", {"volume": 25}, action, 42.5)
        assert first.messages[0] == {"type": "command", "action": action, "time": 42.5}
        assert second.messages[0]["action"] == action and second.messages[0]["time"] == 42.5
        assert second.messages[0]["settings"]["volume"] == 25
        assert hub.list(code)[0]["volume"] == 100

    asyncio.run(check())


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_screen_reuses_clock_sync_without_muting_default_followers():
    # Exercise the actual page functions with a fake deck and clock, without a browser or YouTube.
    page = (STATIC / "screen.html").read_text()
    sync = page[page.index("  const SILENT_AFTER_MS"):page.index("  function deckFor")]
    welcome = page[page.index("  function onWelcome"):page.index("  function applySettings")]
    audio = page[page.index("  function applyAudio"):page.index("  // ---- One clock")]
    command = page[page.index("  function onCommand"):page.index("  // ---- Which speakers")]
    script = """
const assert = require("assert/strict");
let now = 10000, pos = 1, status = "playing", muted = null, mics = 0, micActive = true, clocks = [];
const performance = { now: () => now }, setInterval = () => {};
let displayId = "second-screen", hasVideo = true, monitor = false;
const display = { volume: 80, muted: false, mic: true };
const state = { now_playing: { id: 7 } }, loadedSong = 7, interacted = true;
const body = { classList: { contains: () => hasVideo } }, youtube = {}, player = null;
const applyKey = () => {}, applyMic = () => { mics++; micActive = display.mic && !following(); };
const send = (msg) => clocks.push(msg);
const deck = { time: () => pos, state: () => status, seek: (t) => { pos = t; },
  play: () => { status = "playing"; }, pause: () => { status = "paused"; },
  audio: (volume, quiet) => { assert.equal(volume, 80); muted = quiet; } };
let uploadKey;
const localStorage = { setItem() {} }, screenKey = "test", showPairing = () => {}, syncRecording = () => {};
const applySettings = () => {}, moveOn = async () => {}, retryUploads = () => {};
let welcomed = false;
const report = () => {}, reportOutputs = () => {}, stopCountdown = () => {};
""" + sync + welcome + audio + command + """
onWelcome({ sound: "", leader: "first-screen" });
applyAudio();
assert.equal(muted, false);
onClock({ display: "first-screen", song: 7, state: "playing", time: 40 });
assert.equal(pos, 40.1); // the existing drift correction also works with local sound
assert.equal(muted, false);
onClock({ display: "intruder", song: 7, state: "playing", time: 90 });
assert.equal(pos, 40.1);
now += 4000;
onClock({ display: "first-screen", song: 7, state: "paused", time: 45 });
assert.equal(status, "paused");
assert.equal(pos, 45); // paused screens catch up too
onCommand({ action: "seek", time: 80 });
assert.equal(pos, 80);
onClock({ display: "first-screen", song: 7, state: "paused", time: 45 });
assert.equal(pos, 80); // a clock already in flight must not undo a shared jump
onSound({ display: "first-screen", leader: "first-screen" });
assert.equal(muted, true);
assert.ok(mics > 0);
now += 5000;
onClock({ display: "first-screen", song: 7, state: "paused", time: 45 });
now += 5000;
checkFollowing();
assert.equal(muted, true); // the selected sound screen's clock keeps followers quiet
onSound({ display: "first-screen", leader: "second-screen" }); // sound screen leaves
sendClock();
assert.equal(clocks.length, 1); // this screen now leads the same clock path
now += 2000;
checkFollowing();
assert.equal(muted, false); // sound resumes after the existing six-second grace period
onSound({ display: "", leader: "second-screen" });
assert.equal(muted, false);

// A sound source without video sends idle clocks even though another screen leads playback.
onSound({ display: "sound-screen", leader: "first-screen" });
displayId = "sound-screen";
hasVideo = false;
clocks = [];
sendClock();
assert.deepEqual(clocks, [{ type: "clock", song: 7, state: "idle", time: null }]);
const heartbeat = { ...clocks[0], display: "sound-screen" };
displayId = "second-screen";
hasVideo = true;
const beforeHeartbeat = { pos, status };

// Both the playback leader and its followers stay muted past the grace period.
for (const leader of ["first-screen", "second-screen"]) {
  onSound({ display: "sound-screen", leader });
  for (let i = 0; i < 4; i++) {
    now += 5000;
    onClock(heartbeat);
    onClock({ display: "sound-screen", song: 7, state: "playing", time: 120 });
    checkFollowing();
    assert.equal(muted, true);
    assert.equal(micActive, false);
    assert.deepEqual({ pos, status }, beforeHeartbeat); // sound heartbeats never steer playback
  }
  // Only sound-source liveness counts: other clocks cannot prevent failover when it leaves.
  now += 6001;
  onClock({ display: leader, song: null, state: "idle", time: null });
  checkFollowing();
  assert.equal(muted, false);
  assert.equal(micActive, true);
}
"""
    subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_a_screen_says_when_a_songs_file_is_gone_and_starts_it_once_its_back():
    page = (STATIC / "screen.html").read_text()
    card = page[page.index("  let playError = null;"):page.index("  // 101 and 150")]
    sync = page[page.index("  function deckFor"):page.index("  setInterval(() => { if (playing()) report()")]
    script = """
const assert = require("assert/strict");
const VIDEO_LAYOUTS = ["split", "video", "confidence"], display = { layout: "video" };
const classes = new Set(), body = { dataset: {}, classList: {
  contains: (c) => classes.has(c), toggle: (c, on) => { if (on) classes.add(c); else classes.delete(c); } } };
const card = { hidden: true, textContent: "" }, $ = () => card, applyAudio = () => {}, send = (msg) => { said = msg; };
let state = null, deck = null, loadedSong = null, pausedByLayout = false, syncs = 0, said = null, player = null;
let mic = null, micState = "off", rec = null, playerRetry = null;
const sendClock = () => {}, showTime = () => null, catchUp = () => {};
let calls = [], doing = "idle";
const youtube = {}, file = { kind: "file", prepare: async () => {}, state: () => doing, time: () => 0, duration: () => 1,
  load: (np) => { calls.push("load " + np.file); doing = "playing"; }, play: () => { calls.push("play"); doing = "playing"; },
  pause: () => { calls.push("pause"); doing = "paused"; }, stop: () => { calls.push("stop"); doing = "idle"; } };
""" + card + sync + """
const update = async (np, layout = "video") => { display.layout = layout; state = { now_playing: np }; showStuck(); calls = []; await syncVideo(); };
const here = { id: 1, media: "a.mp4", file: "/media/a.mp4" }, lost = { id: 1, media: "a.mp4", missing: true };
(async () => {
  // Gone before its turn: the TV and the host's panel both say so. A screen without a video has nothing to say.
  await update(lost, "queue");
  assert.equal(card.hidden, true);
  await update(lost);
  assert.equal(card.hidden, false);
  assert.match(card.textContent, /can't find this song's file/);
  assert.equal(said.state, "error");
  assert.match(said.reason, /can't find this song's file/);
  // The drive comes back, so the song starts after all.
  await update(here);
  assert.equal(card.hidden, true);
  assert.deepEqual(calls, ["load /media/a.mp4"]);
  // Gone while it plays: left alone, also after a look at the queue.
  await update(lost);
  assert.deepEqual([calls, doing, card.hidden], [[], "playing", true]);
  await update(lost, "queue");
  await update(lost);
  assert.deepEqual([calls, doing, card.hidden], [["play"], "playing", true]);
  // The player gave up on it: when the file is back it starts over instead of sitting there.
  cantPlay();
  await update(lost);
  assert.match(card.textContent, /can't find this song's file/);
  await update(here);
  assert.deepEqual([calls, card.hidden], [["load /media/a.mp4"], true]);
  // The show moves on to a song that's fine.
  await update({ id: 2, media: "b.mp4", missing: true });
  assert.equal(card.hidden, false);
  await update({ id: 3, media: "c.mp4", file: "/media/c.mp4" });
  assert.deepEqual([calls, card.hidden], [["load /media/c.mp4"], true]);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_open_pages_pick_up_a_new_join_address():
    screen, host = (STATIC / "screen.html").read_text(), (STATIC / "host.html").read_text()
    tv = screen[screen.index("  // The room was ended or never existed"):screen.index("  // ---- The tap-to-start overlay")]
    panel = host[host.index("  let castRequest = null"):host.index("  async function loadConfig()")] \
        + host[host.index('  $("copy-guest").onclick'):host.index("  loadConfig();\n  // Live mic meters")]
    script = """
const assert = require("assert/strict");
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r)); };
let home = "http://192.168.1.5:8000", down = false, asked = 0, timers = [], tries = 0;
const info = () => ({ home, link: home + "/r/ROOM22", local: home.includes("localhost"), qr_svg: "QR for " + home });
const setInterval = (fn, ms) => timers.push([fn, ms]);
const later = async () => { for (const [fn, ms] of timers) { assert.ok(ms <= 60000); fn(); } await settle(); };
const elements = {}, $ = (id) => elements[id] = elements[id] || { hidden: true, textContent: "" };
const code = "ROOM22", base = "/rooms/ROOM22", flash = () => {}, act = (fn) => fn, copyText = async (text) => { copied = text; };
let copied = null;

async function onTheTv() {
  const roomHeaders = () => ({}), fetch = async () => { asked++; if (down) throw new Error("offline"); return { ok: true, json: async () => info() }; };
  $("join-scan").textContent = "Scan to add a song";
""" + tv + """
  await settle();
  assert.equal($("qr").innerHTML, "QR for http://192.168.1.5:8000");
  down = true; // the server restarts
  await later();
  assert.equal($("join-url").textContent, "192.168.1.5:8000");
  down = false;
  home = "http://localhost:8000";
  await later();
  assert.match($("join-scan").textContent, /open at localhost/);
  home = "https://quiet-river.trycloudflare.com"; // the tunnel is up
  await later();
  assert.equal($("qr").innerHTML, "QR for https://quiet-river.trycloudflare.com");
  assert.equal($("join-url").textContent, "quiet-river.trycloudflare.com");
  assert.equal($("join-scan").textContent, "Scan to add a song");
  $("gone").hidden = false; // the room ended: nothing left to ask
  asked = 0;
  await later();
  assert.equal(asked, 0);
}

async function onTheHostPage() {
  timers = [];
  home = "http://192.168.1.5:8000";
  const api = async () => info(), requests = [], monitors = [];
  let guestUrl = "", screenUrl = "";
  class PresentationRequest {
    constructor([url]) { if (!url.startsWith("https:")) throw new Error("SecurityError"); requests.push(url); }
    async getAvailability() { return { value: true }; }
  }
  const window = { PresentationRequest, isSecureContext: true, getScreenDetails() {},
    screen: { isExtended: false, addEventListener: (_, fn) => monitors.push(fn) } };
  const document = { querySelectorAll: () => [] };
  $("cast").hidden = true;
""" + panel + """
  await settle();
  assert.equal($("cast").hidden, true); // no casting to a plain http address
  home = "https://quiet-river.trycloudflare.com";
  await later();
  await later();
  assert.equal($("invite-qr").innerHTML, "QR for https://quiet-river.trycloudflare.com");
  assert.equal(screenUrl, "https://quiet-river.trycloudflare.com/r/ROOM22/screen");
  await $("copy-guest").onclick();
  assert.equal(copied, "https://quiet-river.trycloudflare.com/r/ROOM22");
  assert.deepEqual(requests, ["https://quiet-river.trycloudflare.com/r/ROOM22/screen"]); // once per address
  assert.equal($("cast").hidden, false);
  assert.equal(monitors.length, 1);
}
onTheTv().then(onTheHostPage).then(() => process.exit(0), (e) => { console.error(e); process.exit(1); });
"""
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_a_screen_whose_connection_drops_sends_the_songs_end_and_its_recording_again():
    page = (STATIC / "screen.html").read_text()
    uploads = page[page.index("  // Keeps trying until"):page.index("  // Record the song that's on")]
    ending = page[page.index("  let endedSong = null;"):page.index("  // The host's pause between songs")]
    welcome = page[page.index("  function onWelcome"):page.index("  function applySettings")]
    refresh = page[page.index("  const refresh = act("):page.index("  // The room was ended or never existed")]
    script = """
const assert = require("assert/strict");
const code = "ROOM22", displayId = "tv-1234abcd", recType = "audio/webm;codecs=opus", monitor = false;
const display = { record: true }, localStorage = { setItem() {} }, screenKey = "test";
let uploadKey = "old-key", meters = false, rec = null, doneSong = null, loadedSong = 7, gettingTimer = null, asks = 0, shown = 0;
let state = { now_playing: { id: 7 } }, server = { now_playing: { id: 7 } }, removed = false;
let online = true, me = null, sent = [], posts = [], refusal = null, answers = [], puts = [], flashes = [];
const ticks = [], setInterval = (fn) => ticks.push(fn);
const waits = [], setTimeout = (fn, ms) => waits.push(ms); // no wait ever runs out by itself here
const settle = () => new Promise((r) => setImmediate(r));
const act = (fn) => async (...args) => { try { await fn(...args); } catch (e) { flashes.push(e.message); } };
const flash = (text) => flashes.push(text), keys = { get: () => me }, roomHeaders = () => ({});
const send = (msg) => { if (online) sent.push(msg); };
const api = async (method, path, body) => {
  if (method === "GET") return server;
  const status = online ? refusal : 0;
  if (status !== null) throw Object.assign(new Error("no"), { status });
  posts.push(body.after);
};
const fetch = async (url, options) => {
  puts.push(options.headers["X-Upload"]);
  const status = answers.shift();
  if (status === "hang") return new Promise((_, no) => options.signal.addEventListener("abort", () => no(new Error("aborted"))));
  if (!status) throw new Error("offline");
  return { ok: status === 200, status, json: async () => ({ detail: "refused " + status }) };
};
let welcomed = false;
const report = () => {}, reportOutputs = () => {}, hear = () => {}, catchUp = () => {};
const breather = async () => {}, stopRecording = () => {}, showPairing = () => {}, onSound = () => {}, syncRecording = () => {};
const render = () => {}, showStuck = () => {}, syncVideo = async () => {}, roomGone = () => {}, clearTimeout = () => {};
""" + uploads + ending + welcome + refresh + """
(async () => {
  // A screen the host let in: the end goes out on the welcome, and again until the show moves on.
  online = false;
  await finished();
  assert.deepEqual(sent, []);
  online = true;
  onWelcome({ upload: "new-key" });
  assert.deepEqual(sent, [{ type: "ended", song: 7 }]);
  await refresh(); // still on: that one could have been lost too
  ticks.forEach((tick) => tick());
  assert.equal(sent.length, 2);
  server = { now_playing: { id: 8 } };
  await refresh();
  ticks.forEach((tick) => tick());
  assert.equal(sent.length, 2);

  // A screen in the host's own browser does the same over the API.
  me = { role: "host", token: "first" };
  loadedSong = 8;
  online = false;
  await finished();
  online = true;
  onWelcome({ upload: "new-key" });
  await settle();
  assert.deepEqual(posts, [8]);
  onWelcome({ upload: "new-key" });
  await settle();
  assert.deepEqual(posts, [8]);
  // Its host key is refused (the host links were reset): it says so as a screen, which counts once the
  // host has let it in, and leaves the dead key alone. A new host key works again.
  refusal = 403; sent = [];
  await finished();
  refusal = null;
  ticks.forEach((tick) => tick());
  await settle();
  assert.deepEqual(posts, [8]);
  assert.deepEqual(sent, [{ type: "ended", song: 8 }, { type: "ended", song: 8 }]);
  me = { role: "host", token: "second" };
  ticks.forEach((tick) => tick());
  await settle();
  assert.deepEqual(posts, [8, 8]);

  // A recording: offline, then the old key, then a server error, then saved with the new key.
  const take = () => ({ song: 7, chunks: ["sound"] });
  const run = async (list) => {
    answers = list; puts = []; flashes = []; uploadKey = "old-key";
    const done = upload(take());
    await settle();
    for (let i = 1; i < list.length; i++) { onWelcome({ upload: "key-" + i }); await settle(); }
    await done;
    assert.equal(unsaved.size, 0);
    assert.equal(answers.length, 0);
    return flashes;
  };
  assert.deepEqual(await run([0, 403, 502, 200]), ["Couldn't save that recording yet. Trying again…"]);
  assert.deepEqual(puts, ["old-key", "key-1", "key-2", "key-3"]);
  // One stuck in the dead connection is dropped and sent again.
  waits.length = 0;
  answers = ["hang", 200];
  const stuck = upload(take());
  await settle();
  onWelcome({ upload: "new-key" });
  await settle();
  assert.equal(answers.length, 1);
  onWelcome({ upload: "new-key" });
  await stuck;
  // The first try was saved and only the answer got lost: nothing to complain about.
  assert.equal((await run([0, 409])).length, 1);
  // Refusals that won't change stop it right away.
  for (const no of [404, 409, 413, 507]) assert.deepEqual(await run([no]), ["refused " + no]);
  display.record = false;
  assert.deepEqual(await run([403]), ["refused 403"]);
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr


def test_a_screen_sending_a_recording_again_takes_over_from_its_unfinished_upload():
    async def check():
        hub, code, host = room()
        hub.store.screen_record(code, "tv-screen", True)
        screen = await admit(hub, code, host, "tv-screen")
        key = screen.messages[0]["upload"]
        first = hub.claim_upload(code, "tv-screen", key, 7)
        second = hub.claim_upload(code, "tv-screen", key, 7)  # the first is stuck in a dead connection
        with pytest.raises(Error):
            hub.finish_upload(code, "tv-screen", 7, first)
        hub.release_upload(code, "tv-screen", 7, first)  # giving up late doesn't free the second's spot
        hub.finish_upload(code, "tv-screen", 7, second)
        hub.release_upload(code, "tv-screen", 7, first)
        with pytest.raises(Error) as err:
            hub.claim_upload(code, "tv-screen", key, 7)
        assert err.value.status == 409
    asyncio.run(check())


def test_mic_levels_go_only_to_watching_hosts_and_screens_send_them_only_while_watched():
    async def check():
        hub, code, host = room()
        screen = await admit(hub, code, host, "tv-screen", mic=True)
        assert screen.messages[0]["meters"] is False
        guest, stranger, watcher = Socket(), Socket(), Socket()
        for ws in (guest, stranger, watcher):
            hub.connect(code, ws)

        # A wrong host key doesn't get levels, and doesn't wake the screens.
        await hub.receive(code, stranger, {"type": "watch", "host": "not-the-key"})
        assert not any(m["type"] == "meters" for m in screen.messages)
        await hub.receive(code, watcher, {"type": "watch", "host": host})
        assert screen.messages[-1] == {"type": "meters", "on": True}
        assert (await admit(hub, code, host, "second-screen")).messages[0]["meters"] is True

        await hub.receive(code, screen, {"type": "levels", "levels": [[-20, -6], None, [-90, 40.4]]})
        assert watcher.messages[-1] == {"type": "levels", "display": "tv-screen", "levels": [[-20, -6], None, [-60, 12]]}
        for ws in (guest, stranger):
            assert not any(m["type"] == "levels" for m in ws.messages)

        # Junk, and levels from a socket that isn't a screen, go nowhere.
        before = len(watcher.messages)
        for bad in ([[-20]], [[-20, "loud"]], [[True, -6]], [[-20, -6]] * 5, "loud"):
            await hub.receive(code, screen, {"type": "levels", "levels": bad})
        await hub.receive(code, guest, {"type": "levels", "levels": [[-20, -6]]})
        assert len(watcher.messages) == before

        # The last host leaving (or looking away) tells the screens to stop.
        await hub.receive(code, watcher, {"type": "watch", "host": host, "on": False})
        assert screen.messages[-1] == {"type": "meters", "on": False}
        await hub.receive(code, watcher, {"type": "watch", "host": host})
        await hub.disconnect(code, watcher)
        assert screen.messages[-1] == {"type": "meters", "on": False}
    asyncio.run(check())


def test_a_singers_phone_follows_the_leading_screens_clock_for_its_lyrics_view():
    async def check():
        hub, code, host = room()
        leader = await admit(hub, code, host, "tv-screen")
        follower = await admit(hub, code, host, "second-screen")
        singer = hub.store.join(code, "Maya", None, False)["token"]
        phone, stranger = Socket(), Socket()
        for ws in (phone, stranger):
            hub.connect(code, ws)
        await hub.receive(code, stranger, {"type": "monitor", "token": "not-a-key"})
        await hub.receive(code, stranger, {"type": "monitor"})
        await hub.receive(code, phone, {"type": "monitor", "token": singer})

        clock = {"type": "clock", "song": 3, "state": "playing", "time": 12.0}
        await hub.receive(code, follower, clock)  # only the leader's clock counts
        assert phone.messages == []
        await hub.receive(code, leader, clock)
        assert phone.messages == [{**clock, "display": "tv-screen"}]
        assert stranger.messages == []

        # The phone can't steer anything, and is forgotten when it goes.
        await hub.receive(code, phone, clock)
        assert follower.messages[-1] == {**clock, "display": "tv-screen"}
        await hub.disconnect(code, phone)
        await hub.receive(code, leader, clock)
        assert len(phone.messages) == 1
    asyncio.run(check())


def test_a_screen_that_opens_mid_song_hears_where_the_show_is():
    async def check():
        hub, code, host = room()
        tv = await admit(hub, code, host, "tv-screen")
        assert tv.messages[0]["clock"] is None
        clock = {"type": "clock", "song": 1, "state": "playing", "time": 100.0}
        await hub.receive(code, tv, clock)
        # A screen still loading, or done with the song, says nothing about where the show is.
        await hub.receive(code, tv, {**clock, "state": "buffering", "time": 0})
        await hub.receive(code, tv, {**clock, "song": None, "state": "idle", "time": None})

        # The host picks This page: it leads as soon as it's in, so it's told before it plays anything.
        hub.store.set_options(code, host, {"sound": "panel-screen"})
        panel = await admit(hub, code, host, "panel-screen", panel=True, layout="video")
        welcome = panel.messages[0]
        assert welcome["leader"] == "panel-screen" and welcome["clock"]["song"] == 1
        assert 100 <= welcome["clock"]["time"] < 102

        # The song stops when its only screen goes, so what's gone by since doesn't count.
        at, last = hub.clocks[code]
        hub.clocks[code] = (at - 600, last)
        assert (await admit(hub, code, host, "tv-screen")).messages[0]["clock"]["time"] == 102
        await hub.receive(code, panel, {**clock, "state": "paused", "time": 110})
        at, last = hub.clocks[code]
        hub.clocks[code] = (at - 600, last)
        assert (await admit(hub, code, host, "tv-screen")).messages[0]["clock"]["time"] == 110

        # After a jump the old spot is wrong, until the leader says where it is now.
        await hub.command(code, "tv-screen", {}, "restart")
        assert (await admit(hub, code, host, "tv-screen")).messages[0]["clock"] is None

    asyncio.run(check())


def on_a_page(script):
    """Run a check in node against the whole screen page (see screen_page.js)."""
    script = """
const assert = require("assert/strict");
const { open, room, song, video } = require(process.argv[1]);
(async () => {
""" + script + """
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    done = subprocess.run(["node", "-e", script, str(Path(__file__).with_name("screen_page.js"))],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs node")


@needs_node
def test_a_page_that_loads_a_song_mid_show_starts_where_the_show_is():
    on_a_page("""
  const clock = (time, more) => ({ type: "clock", display: "tv-1234abcd", song: 1, state: "playing", time, ...more });
  const near = (page, spot) => assert.ok(Math.abs(page.video.currentTime - spot) < 1, page.video.currentTime + " is not about " + spot);

  // The host picks This page mid-song: it leads from its first second, and the TV follows it.
  const panel = open({ room: room(song(1)), search: "?panel=abcdef0123456789abcdef01" });
  await panel.connect({ clock: clock(100) });
  const tv = open({ room: room(song(1)) });
  await tv.connect({ clock: clock(100) });
  await tv.hear({ type: "sound", display: "panel", leader: "panel" });
  for (let i = 0; i < 5; i++) {
    panel.sent.length = 0;
    await panel.wait(1);
    await tv.wait(1);
    for (const msg of panel.sent.filter((m) => m.type === "clock")) await tv.hear({ ...msg, display: "panel" });
  }
  near(panel, 105);
  near(tv, 105);

  // The connection drops and comes back: the page kept playing, so the server's last clock is old.
  await tv.connect({ clock: clock(100) });
  near(tv, 105);

  // In YouTube's own player it starts there too. A clock for another song says nothing.
  const tube = open({ room: room(video(1)), youtube: () => true });
  await tube.connect({ clock: clock(100) });
  await tube.wait(1);
  assert.deepEqual(tube.youtube.calls, ["load video-1 at 100"]);
  const next = open({ room: room(song(2)) });
  await next.connect({ clock: clock(100) });
  near(next, 0);

  // A screen that showed the queue for a while, and gets its video back.
  const queue = open({ room: room(song(1)) });
  await queue.connect({});
  await queue.wait(10);
  await queue.hear({ type: "command", settings: { layout: "queue" } });
  await queue.hear({ type: "sound", display: "", leader: "tv-1234abcd" });
  await queue.wait(50);
  await queue.hear(clock(60));
  await queue.hear({ type: "command", settings: { layout: "video" } });
  near(queue, 60);
""")


@needs_node
def test_the_countdown_names_who_is_next_and_stops_when_the_host_plays_the_song_on():
    on_a_page("""
  const ended = (page) => page.sent.filter((m) => m.type === "ended").length;
  const label = (page) => page.$("gap").hidden ? "" : page.$("gap").textContent;
  const start = async (up) => {
    const page = open({ room: room(song(1), { options: { gap: 10 }, up_next: up }), length: 30 });
    await page.connect({});
    await page.wait(31.5);
    return page;
  };
  for (const [action, spot] of [["restart", 0], ["play", 0], ["seek", 5]]) {
    const page = await start({ singer: "Bea" });
    assert.equal(label(page), "Bea is up in 9", action);
    await page.hear({ type: "command", action, time: spot });
    assert.equal(label(page), "", action);
    await page.wait(12);
    assert.equal(ended(page), 0, action); // the song plays on past the old countdown
    assert.equal(Math.round(page.video.currentTime), spot + 12, action);
    // Its second end counts down from the start again, once.
    await page.wait(30 - 12 - spot + 0.5);
    assert.equal(label(page), "Bea is up in 10", action);
    await page.wait(9);
    assert.equal(label(page), "Bea is up in 1", action);
    assert.equal(ended(page), 0, action);
    await page.wait(1);
    assert.equal(ended(page), 1, action);
    assert.equal(label(page), "", action);
  }

  // The host skips Bea, then nobody's next, then someone adds a song after all.
  const page = await start({ singer: "Bea" });
  for (const [up, text] of [[{ singer: "Kim" }, "Kim is up in 8"], [null, ""], [{ singer: "Sam" }, "Sam is up in 6"]]) {
    page.room.up_next = up;
    await page.hear({ type: "update" });
    await page.wait(1);
    assert.equal(label(page), text);
  }
  // Next during the countdown still goes straight on.
  page.room = room(song(2), { options: { gap: 10 } });
  await page.hear({ type: "update" });
  await page.wait(5);
  assert.equal(label(page), "");
  assert.equal(ended(page), 0);
  assert.deepEqual(page.video.loads, ["/media/1?sig=x", "/media/2?sig=x"]);
""")


@needs_node
def test_a_song_in_youtubes_player_stays_there_when_its_download_is_tried_again():
    on_a_page("""
  const page = open({ room: room(video(1, { download: "failed" })), youtube: () => true });
  await page.connect({});
  await page.wait(60);
  for (const more of [{ download: "pending" }, { download: "failed" }, { file: "/downloads/video-1?sig=x" }]) {
    page.room = room(video(1, more));
    await page.hear({ type: "update" });
    await page.wait(4);
  }
  assert.deepEqual(page.youtube.calls, ["load video-1 at 0"]);
  assert.deepEqual(page.video.loads, []);

  // YouTube won't play this one here: the file is used as soon as it's there, and the card goes.
  page.room = room(video(2));
  await page.hear({ type: "update" });
  page.run("youtubeError({ data: 150 })");
  await page.wait(1);
  assert.equal(page.$("stuck").hidden, false);
  page.room = room(video(2, { file: "/downloads/video-2?sig=x" }));
  await page.hear({ type: "update" });
  assert.deepEqual(page.video.loads, ["/downloads/video-2?sig=x"]);
  assert.equal(page.$("stuck").hidden, true);
""")


@needs_node
@pytest.mark.parametrize("trouble", ["", "half"])  # YouTube is out of reach, or only its player is
def test_a_screen_that_cannot_reach_youtube_says_so_and_keeps_trying(trouble):
    on_a_page("""
  let reach = "%s";
  const page = open({ room: room(video(1)), youtube: () => reach });
  await page.connect({});
  await page.wait(40);
  assert.match(page.$("stuck").textContent, /YouTube can't be reached/);
  assert.equal(page.$("stuck").hidden, false);
  assert.match(page.sent.filter((m) => m.type === "status").pop().reason, /can't reach YouTube/);
  assert.equal(page.run("loadedSong"), null);
  reach = "yes";
  await page.wait(45); // by itself, with nobody touching anything
  assert.deepEqual(page.youtube.calls, ["load video-1 at 0"]);
  assert.equal(page.$("stuck").hidden, true);
""" % trouble)


@needs_node
def test_a_screen_let_in_by_its_code_then_says_which_speakers_and_mics_it_has():
    on_a_page("""
  const devices = [{ kind: "audiooutput", deviceId: "bar", label: "Soundbar" }, { kind: "audioinput", deviceId: "usb", label: "USB mic" }];
  const page = open({ room: room(null), win: {
    AudioContext: class {}, HTMLMediaElement: { prototype: { setSinkId() {} } },
    navigator: { mediaDevices: { addEventListener() {}, getUserMedia() {}, enumerateDevices: async () => devices } } } });
  await page.connect();
  await page.hear({ type: "waiting", code: "123456" });
  page.sent.length = 0; // the server dropped what it said so far
  await page.hear({ type: "welcome", key: "secret", settings: {}, sound: "", leader: "" });
  const said = (type) => page.sent.find((m) => m.type === type);
  assert.equal(said("status").mic, "off");
  assert.equal(said("outputs").audio, "ready");
  assert.equal(said("outputs").outputs[0].label, "Soundbar");
  assert.equal(said("outputs").inputs[0].label, "USB mic");
""")


@needs_node
def test_a_screen_the_host_removes_stops_in_their_own_browser_and_asks_again_elsewhere():
    on_a_page("""
  const page = open({ room: room(song(1)) }), tv = open({ room: room(song(1)) });
  page.run('keys.set(code, { role: "host", token: "HOST" })');
  for (const one of [page, tv]) { await one.connect({}); await one.wait(5); one.sent.length = 0; }
  await page.hear({ type: "removed" });
  await page.wait(120);
  assert.equal(page.$("gone").hidden, false);
  assert.equal(page.video.paused, true);
  assert.deepEqual([page.sent, page.sockets], [[], 1]); // it doesn't let itself back in
  await tv.hear({ type: "removed" });
  assert.equal(tv.sent.filter((m) => m.type === "hello").length, 1);
""")


@needs_node
def test_the_queue_starts_with_whose_turn_it_is():
    on_a_page("""
  const page = open({ room: room(null) });
  await page.connect({});
  const names = (s) => page.run("(s) => orderRows(s)")(s).map((li) => li.name);
  page.run('h = (tag, attrs, ...kids) => tag === "li" ? { name: kids[0].text } : { text: kids[0] }');
  const rotation = ["Ann", "Bo", "Cy"].map((name, i) => ({ id: i + 1, name, queued: 1 }));
  assert.deepEqual([...names({ rotation, turn: 2, now_playing: { singer: "Ann" }, up_next: { singer: "Bo" } })], ["Bo", "Cy", "Ann"]);
  assert.deepEqual([...names({ rotation, turn: 3, now_playing: { singer: "Ann" }, up_next: { singer: "Cy" } })], ["Cy", "Ann", "Bo"]);
""")


@needs_node
def test_lyrics_that_did_not_arrive_are_asked_for_again():
    on_a_page("""
  let lyrics = "down", tries = 0;
  const answer = (url) => url.includes("part=cdg") ? (tries++, lyrics) : null;
  const page = open({ room: room(song(1, { cdg: true })), audioOnly: true, answer });
  page.video.failing = 1; // the music had the same trouble, and gets another try after ten seconds
  await page.connect({});
  await page.wait(5);
  assert.equal(page.words, false);
  lyrics = { body: {} };
  await page.wait(10);
  assert.equal(page.words, true);
  assert.equal(page.$("stuck").hidden, true);

  // A clear no gets the card at once. The last song's lyrics failing late don't touch the next song.
  lyrics = "down";
  page.room = room(song(2, { cdg: true }));
  await page.hear({ type: "update" });
  lyrics = { body: {} };
  page.room = room(song(3));
  await page.hear({ type: "update" });
  await page.wait(90);
  assert.equal(page.words, false);
  assert.equal(page.$("stuck").hidden, true);
  lyrics = { status: 404, body: {} };
  tries = 0;
  page.room = room(song(4, { cdg: true }));
  await page.hear({ type: "update" });
  assert.equal(page.$("stuck").hidden, false);
  await page.wait(30);
  assert.equal(tries, 1);
""")


def test_the_names_show_over_lyrics_drawn_from_a_cdg_file():
    # An audio-only song shows its names on a card instead, but the lyrics take that card's place.
    rules = re.findall(r"([^{}]+)\{([^{}]*)\}", (STATIC / "screen.css").read_text())
    hiding = [selector.strip() for selectors, body in rules if re.search("display: none|visibility: hidden", body)
              for selector in selectors.split(",") if re.search(r"\.audio-only.*#(now|next)$", selector.strip())]
    assert len(hiding) == 3 and all(":not(.cdg)" in selector for selector in hiding)
