import asyncio
import shutil
import subprocess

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
let state = { now_playing: { id: 7 } }, server = { now_playing: { id: 7 } };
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
