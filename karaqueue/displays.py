"""Live sockets per room, and the screens (displays) connected to each room.

A screen only counts once the host has let it in: it says hello with the host's token (the
host page's own sound screen, or a screen opened on the host's device), or with the key the
host gave it the first time. Anything else waits, showing a code, until the host lets it in.
Waiting screens get no commands, can't steer the other screens and can't save recordings.

Connected displays live in memory. A screen keeps its own settings in its browser and sends
them again when it reconnects; what the host decides (its key, whether it records) is saved.
"""
from __future__ import annotations

import asyncio
import re
import secrets
import time
from typing import Callable, Dict, Optional, Set

from fastapi import WebSocket

from .phonemic import PhoneMics
from .store import Error, NoRoom, Store

LAYOUTS = ("split", "video", "queue", "splash", "confidence")
ACTIONS = ("play", "pause", "restart", "seek", "identify", "fullscreen", "speakers")
# Can the screen pick its speakers: no (browser or plain http), not yet (needs a tap), yes.
AUDIO = ("unsupported", "locked", "ready")
STATES = ("idle", "playing", "paused", "buffering", "ended", "error")
MICS = ("unsupported", "off", "waiting", "on", "blocked")
VOICES = ("normal", "chipmunk")
KEY_RANGE = 12  # semitones the song can be moved up or down
DEFAULTS = {"name": "Screen", "layout": "split", "volume": 100, "muted": False, "sink": "",
            "mic": False, "mic_volume": 80, "reverb": 25, "echo": 0, "key": 0, "voice": "normal", "mics": [],
            "phone_volume": 60, "phone_pan": 0, "record": False}
MAX_DISPLAYS = 12
MAX_WAITING = 12  # screens waiting for the host at once, per room
WAIT_SECONDS = 600  # a screen the host hasn't answered by then gives up its place and asks again
CODE_DIGITS = 6  # in the code a waiting screen shows
MAX_SOCKETS = 300  # ponytail: per room; a big party is well under this. Per address caps live in app.py.
MAX_OUTPUTS = 20
MAX_MICS = 4  # microphones one screen mixes at once
MAX_CHANNELS = 8  # inputs on one audio interface a mic can come from
MAX_BOOST = 30  # dB a quiet mic can be turned up past its plain level; kq-voice.js has the same
SEND_TIMEOUT = 5  # seconds a socket gets to take a message before it's dropped
MAX_TEXT = 200
_ID = re.compile(r"^[A-Za-z0-9-]{8,40}$")


def _name(value, length: int = 32, blank: str = "Screen") -> str:
    value = " ".join(str(value or "").split())[:length]
    return value or blank


def settings(raw: dict, current: Optional[dict] = None) -> dict:
    """Validate display settings, filling gaps from `current` (or the defaults)."""
    out = dict(current or DEFAULTS)
    if raw.get("name") is not None:
        out["name"] = _name(raw["name"])
    if raw.get("layout") is not None:
        if raw["layout"] not in LAYOUTS:
            raise Error("Unknown layout. Pick one of: " + ", ".join(LAYOUTS))
        out["layout"] = raw["layout"]
    for key, label in (("volume", "Volume"), ("mic_volume", "Mic volume"), ("reverb", "Reverb"), ("echo", "Echo"),
                       ("phone_volume", "Phone mic level")):
        if raw.get(key) is not None:
            try:
                out[key] = max(0, min(100, int(raw[key])))
            except (TypeError, ValueError):
                raise Error(label + " must be a number from 0 to 100")
    if raw.get("key") is not None:
        try:
            out["key"] = max(-KEY_RANGE, min(KEY_RANGE, int(raw["key"])))
        except (TypeError, ValueError):
            raise Error(f"Key must be a whole number from -{KEY_RANGE} to {KEY_RANGE}")
    if raw.get("phone_pan") is not None:
        try:
            out["phone_pan"] = max(-100, min(100, int(raw["phone_pan"])))
        except (TypeError, ValueError):
            raise Error("Phone mic balance must be a number from -100 to 100")
    for key in ("muted", "mic", "record"):
        if raw.get(key) is not None:
            out[key] = bool(raw[key])
    if raw.get("voice") is not None:
        if raw["voice"] not in VOICES:
            raise Error("Unknown voice. Pick one of: " + ", ".join(VOICES))
        out["voice"] = raw["voice"]
    if raw.get("sink") is not None:
        # An audio output id the screen reported; "" means the device default.
        if not isinstance(raw["sink"], str) or len(raw["sink"]) > MAX_TEXT:
            raise Error("Speaker must be one of the outputs the screen reported")
        out["sink"] = raw["sink"]
    if raw.get("mics") is not None:
        out["mics"] = _mics(raw["mics"])
    return out


def _mics(raw) -> list:
    """The mic strips a screen mixes: which device and channel, and each one's level, boost and balance."""
    if not isinstance(raw, list) or len(raw) > MAX_MICS:
        raise Error(f"A screen mixes up to {MAX_MICS} microphones")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            raise Error("Each microphone needs a device, channel, volume and balance")
        try:
            mic = {"id": item.get("id", ""), "ch": int(item.get("ch", 0)),
                   "volume": max(0, min(100, int(item.get("volume", 100)))),
                   "boost": max(0, min(MAX_BOOST, int(item.get("boost", 0)))),
                   "pan": max(-100, min(100, int(item.get("pan", 0))))}
        except (TypeError, ValueError):
            raise Error("A microphone's channel, volume, boost and balance must be numbers")
        if not isinstance(mic["id"], str) or len(mic["id"]) > MAX_TEXT:
            raise Error("Microphone must be one of the devices the screen reported")
        if not 0 <= mic["ch"] <= MAX_CHANNELS:
            raise Error(f"A microphone's channel is 0 (all) to {MAX_CHANNELS}")
        out.append(mic)
    return out


def outputs(raw, name: str = "Speaker") -> list:
    """Validate the audio devices (speakers or mics) a screen says it has. Blank labels get a readable name."""
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw[:MAX_OUTPUTS]:
        if not isinstance(item, dict):
            continue
        output_id, label = item.get("id"), item.get("label", "")
        if not isinstance(output_id, str) or not isinstance(label, str) or len(output_id) > MAX_TEXT:
            continue
        label = " ".join(label.split())[:MAX_TEXT] or f"{name} {len(out) + 1}"
        device = {"id": output_id, "label": label}
        channels = item.get("channels")
        if isinstance(channels, int) and 1 <= channels <= MAX_CHANNELS:
            device["channels"] = channels  # how many inputs a mic device has, once the screen has opened it
        out.append(device)
    return out


class Hub:
    def __init__(self, store: Store):
        self.store = store
        self.rooms: Dict[str, Set[WebSocket]] = {}
        # room code -> display id -> {"ws", "settings", "status", ...}
        self.displays: Dict[str, Dict[str, dict]] = {}
        # room code -> waiting id -> {"ws", "display", "name", "code", "info"}, oldest first
        self.waiting: Dict[str, Dict[str, dict]] = {}
        # room code -> (display id, song id) -> (claim, saved yet), so each screen saves a song once
        self.uploaded: Dict[str, Dict[tuple, tuple]] = {}
        # room code -> host sockets showing mic meters. Screens send levels only while there's one.
        self.watchers: Dict[str, Set[WebSocket]] = {}
        self.monitors: Dict[str, Set[WebSocket]] = {}  # singers' phones showing the lyrics, by room
        # room code -> (when, the leader's last clock), so a screen that opens mid-song starts where the show is
        self.clocks: Dict[str, tuple] = {}
        self.phones = PhoneMics(store, self, _try_send)

    async def send(self, code: str, message: dict) -> None:
        # All at once, so one slow phone doesn't hold up everyone else's update.
        sockets = self.rooms.get(code.upper(), set())
        targets = list(sockets)
        sent = await asyncio.gather(*(_try_send(ws, message) for ws in targets))
        for ws, ok in zip(targets, sent):
            if not ok:
                sockets.discard(ws)

    async def notify(self, code: str) -> None:
        await self.phones.check(code)
        await self.send(code, {"type": "update"})

    def connect(self, code: str, ws: WebSocket) -> bool:
        sockets = self.rooms.setdefault(code.upper(), set())
        if len(sockets) >= MAX_SOCKETS:
            return False
        sockets.add(ws)
        return True

    async def disconnect(self, code: str, ws: WebSocket) -> None:
        code = code.upper()
        self.rooms.get(code, set()).discard(ws)
        if ws in self.watchers.get(code, set()):
            await self._watch(code, ws, False)
        self.monitors.get(code, set()).discard(ws)
        await self.phones.disconnect(code, ws)
        room = self.displays.get(code, {})
        leader = self.leader(code)
        for display_id, display in list(room.items()):
            if display["ws"] is ws:
                del room[display_id]
                await self.send(code, {"type": "displays"})
        if leader != self.leader(code):
            await self.send_sound(code)
        if self._unwait(code, ws):
            await self.send(code, {"type": "waiting"})
        await self.phones.check(code)

    def _unwait(self, code: str, ws: WebSocket) -> bool:
        waiting = self.waiting.get(code, {})
        gone = [wid for wid, w in waiting.items() if w["ws"] is ws]
        for wid in gone:
            del waiting[wid]
        return bool(gone)

    async def _expire(self, code: str) -> None:
        waiting = self.waiting.get(code, {})
        old = [wid for wid, w in waiting.items() if w["since"] <= time.monotonic() - WAIT_SECONDS]
        for wid in old:
            await _try_send(waiting.pop(wid)["ws"], {"type": "error", "waiting": True, "retry": True,
                                                     "detail": "The host didn't answer in time."})

    async def _hello(self, code: str, ws: WebSocket, message: dict, address: str,
                     may_wait: Callable[[], bool], per_address: int) -> None:
        info = message.get("display") or {}
        if not isinstance(info, dict):
            return
        display_id = str(info.get("id", ""))
        if not _ID.match(display_id):
            return
        is_host = self.store.is_host(code, message.get("host") if isinstance(message.get("host"), str) else None)
        key = message.get("key") if isinstance(message.get("key"), str) else None
        paired = self.store.screen(code, display_id, key) is not None
        if is_host or paired:
            await self._admit(code, ws, display_id, info, by_host=not paired)
            return
        # Not let in yet: wait, showing a code the host matches up before letting it in. A screen
        # saying hello again keeps its place and its code. A new one never pushes out a screen
        # that's already waiting: when there's no room, or this address already has screens
        # waiting or keeps asking, the new one is refused. Nobody holds a place forever, though.
        await self._expire(code)
        waiting = self.waiting.setdefault(code, {})
        old = next((w for w in waiting.values() if w["ws"] is ws), None)
        if old:
            old.update(display=display_id, name=_name(info.get("name")), info=info)
        else:
            mine = sum(1 for w in waiting.values() if w["address"] == address)
            if len(waiting) >= MAX_WAITING or mine >= per_address or not may_wait():
                await _try_send(ws, {"type": "error", "waiting": True, "retry": True,
                                     "detail": "Too many screens are asking to join right now."})
                return
            old = {"ws": ws, "display": display_id, "name": _name(info.get("name")),
                   "code": f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}", "info": info, "address": address,
                   "since": time.monotonic()}
            waiting[secrets.token_hex(8)] = old
        await ws.send_json({"type": "waiting", "code": old["code"]})
        await self.send(code, {"type": "waiting"})

    async def _admit(self, code: str, ws: WebSocket, display_id: str, info: dict, key: Optional[str] = None,
                     by_host: bool = False) -> None:
        room = self.displays.setdefault(code, {})
        leader = self.leader(code)
        if display_id not in room and len(room) >= MAX_DISPLAYS:
            await ws.send_json({"type": "error", "detail": "This room has too many screens connected."})
            return
        self._unwait(code, ws)
        # Whether it records is the host's call, never the screen's.
        raw = {k: v for k, v in info.items() if k != "record"}
        try:
            saved = settings(raw)
        except Error:
            saved = settings({"name": raw.get("name")})
        saved["record"] = self.store.screen_record(code, display_id)
        old = room.get(display_id)
        if old and old["ws"] is not ws:
            await _try_send(old["ws"], {"type": "error", "detail": "This screen opened somewhere else."})
        # The upload key lets this screen save recordings, and only while the host has
        # recording switched on for it. It goes to this socket only.
        upload = secrets.token_urlsafe(24)
        # A "panel" is the host page itself playing the sound, with no picture of its own.
        room[display_id] = {"ws": ws, "settings": saved, "status": {"state": "idle", "mic_state": "unsupported", "recording": False, "reason": ""},
                            "audio": "unsupported", "picker": False, "outputs": [], "inputs": [], "upload": upload, "panel": info.get("panel") is True,
                            "by_host": by_host}  # in on the host's key alone, so a new host key ends it
        welcome = {"type": "welcome", "upload": upload, "settings": saved,
                   "sound": self.store.sound(code), "leader": self.leader(code),
                   "meters": bool(self.watchers.get(code)), "clock": self._clock(code)}
        if key:
            welcome["key"] = key  # the screen keeps it, to come back without asking again
        await ws.send_json(welcome)
        if leader != self.leader(code):
            await self.send_sound(code, skip=ws)
        await self.send(code, {"type": "displays"})
        await self.phones.check(code)

    def waiting_list(self, code: str) -> list:
        since = time.monotonic() - WAIT_SECONDS
        return [{"id": wid, "name": w["name"], "code": w["code"]}
                for wid, w in self.waiting.get(code.upper(), {}).items() if w["since"] > since]

    async def let_in(self, code: str, wait_id: str, allow: bool) -> None:
        """The host lets a waiting screen in, or turns it away."""
        code = code.upper()
        w = self.waiting.get(code, {}).pop(wait_id, None)
        if w is None:
            raise Error("That screen isn't waiting anymore", 404)
        if allow:
            await self._admit(code, w["ws"], w["display"], w["info"], key=self.store.pair_screen(code, w["display"]))
        else:
            await _try_send(w["ws"], {"type": "error", "waiting": True, "detail": "The host didn't let this screen in."})
        await self.send(code, {"type": "waiting"})

    async def forget(self, code: str, display_id: str) -> None:
        """The host removes a screen: its key stops working and it has to ask again."""
        code = code.upper()
        self.store.forget_screen(code, display_id)
        leader = self.leader(code)
        display = self.displays.get(code, {}).pop(display_id, None)
        if display:
            await _try_send(display["ws"], {"type": "removed"})
        await self.send(code, {"type": "displays"})
        if leader != self.leader(code):
            await self.send_sound(code)
        await self.phones.check(code)

    async def sign_out_hosts(self, code: str) -> None:
        """The host key changed: nothing let in with the old one stays. Mic levels stop until a host
        page asks again, and screens opened from a host's browser say hello again. Screens let in by
        their code have a key of their own, so they stay."""
        code = code.upper()
        for ws in list(self.watchers.get(code, ())):
            await self._watch(code, ws, False)
        leader, room = self.leader(code), self.displays.get(code, {})
        gone = [room.pop(display_id) for display_id, d in list(room.items()) if d["by_host"]]
        for display in gone:
            await _try_send(display["ws"], {"type": "hello-again"})
        if gone:
            await self.send(code, {"type": "displays"})
            await self.phones.check(code)
        if leader != self.leader(code):
            await self.send_sound(code)

    def leader(self, code: str) -> str:
        # Prefer the sound screen; otherwise the first admitted screen with a video layout.
        # Queue and join-only screens have no player clock to follow.
        room = self.displays.get(code.upper(), {})
        eligible = [i for i, d in room.items() if d["settings"]["layout"] in ("split", "video", "confidence")]
        if not eligible:
            return ""
        try:
            sound = self.store.sound(code)
        except NoRoom:
            return ""  # the admin can remove a room while its screens are still connected
        return sound if sound in eligible else next(iter(eligible), "")

    def _clock(self, code: str) -> Optional[dict]:
        """Where the show is, for a screen that just opened. The leader says so every second. If it
        stopped, so did the song, unless another screen took over and says so itself."""
        at, clock = self.clocks.get(code, (0, None))
        if clock and clock["state"] == "playing":
            clock = {**clock, "time": round(clock["time"] + min(time.monotonic() - at, 2), 1)}
        return clock

    async def _watch(self, code: str, ws: WebSocket, on: bool) -> None:
        """Start or stop sending mic levels to a host socket. Screens hear when the first host starts
        watching and the last one stops, so nobody streams levels to an empty room."""
        watchers = self.watchers.setdefault(code, set())
        before = bool(watchers)
        (watchers.add if on else watchers.discard)(ws)
        if before != bool(watchers):
            for display in list(self.displays.get(code, {}).values()):
                await _try_send(display["ws"], {"type": "meters", "on": bool(watchers)})

    async def send_sound(self, code: str, skip: Optional[WebSocket] = None) -> None:
        sound = self.store.sound(code)
        leader = self.leader(code)
        for display in list(self.displays.get(code.upper(), {}).values()):
            if display["ws"] is not skip:
                await _try_send(display["ws"], {"type": "sound", "display": sound, "leader": leader})
        await self.phones.check(code)

    async def receive(self, code: str, ws: WebSocket, message: dict, address: str = "",
                      may_wait: Callable[[], bool] = lambda: True, per_address: int = 4,
                      may_ask: Callable[[], bool] = lambda: True) -> None:
        """Handle a message a screen sent about itself, or a phone about being the mic. Anything
        malformed is ignored. `address` is where it came from, `may_wait` says whether that address
        may ask to join again (`may_ask`: ask for the phone mic), and `per_address` is how many
        screens from one address can wait at once."""
        code = code.upper()
        kind = message.get("type")
        room = self.displays.setdefault(code, {})
        if isinstance(kind, str) and (kind == "mic" or kind.startswith(("mic-", "phone-"))):
            await self.phones.receive(code, ws, message, may_ask)
        elif kind == "hello":
            await self._hello(code, ws, message, address, may_wait, per_address)
        elif kind == "outputs":
            for display in room.values():
                if display["ws"] is ws:
                    audio = message.get("audio")
                    display["audio"] = audio if audio in AUDIO else "unsupported"
                    display["picker"] = message.get("picker") is True  # Firefox: one speaker per pick, so offer to pick again
                    display["outputs"] = outputs(message.get("outputs"))
                    display["inputs"] = outputs(message.get("inputs"), "Microphone")
                    await self.send(code, {"type": "displays"})
        elif kind == "status":
            for display in room.values():
                if display["ws"] is ws:
                    state, mic = message.get("state"), message.get("mic")
                    display["status"] = {
                        "state": state if state in STATES else "idle",
                        "mic_state": mic if mic in MICS else "unsupported",
                        "recording": message.get("recording") is True,
                        "time": _seconds(message.get("time")),
                        "duration": _seconds(message.get("duration")),
                        # Why the song won't play, as the screen put it, for the host's panel.
                        "reason": _name(message.get("reason"), MAX_TEXT, "") if state == "error" else "",
                    }
                    await self.send(code, {"type": "displays"})
        elif kind == "watch":
            # A host page asking for live mic levels. Only the host gets them.
            host = message.get("host") if isinstance(message.get("host"), str) else None
            on = message.get("on") is not False
            if not on or await asyncio.to_thread(self.store.is_host, code, host):
                await self._watch(code, ws, on)
        elif kind == "monitor":
            # A singer's phone showing the song's video, muted, in step with the screens. Anyone
            # signed in to the room may follow the clock; it says no more than the room page does.
            token = message.get("token") if isinstance(message.get("token"), str) else None
            try:
                await asyncio.to_thread(self.store.auth, code, token)
            except Error:  # not signed in, or the room just ended
                return
            self.monitors.setdefault(code, set()).add(ws)
        elif kind == "levels":
            # A screen's mics, about ten times a second: [average, peak] dB per mic, or null for one
            # that isn't open. Passed straight to the watching hosts, never stored.
            sender = next((i for i, d in room.items() if d["ws"] is ws), None)
            levels = _levels(message.get("levels"))
            if sender is None or levels is None:
                return
            out = {"type": "levels", "display": sender, "levels": levels}
            phone = _levels([message.get("phone")])
            if phone and phone[0]:
                out["phone"] = phone[0]
            for watcher in list(self.watchers.get(code, ())):
                if not await _try_send(watcher, out):
                    self.watchers.get(code, set()).discard(watcher)
        elif kind == "ended":
            # A screen opened from the host's browser moves the show along itself; one the host
            # let in by its code says so here. The song id makes two screens finishing the same
            # song move on once, and a late message do nothing.
            song = message.get("song")
            if any(d["ws"] is ws for d in room.values()) and isinstance(song, int) and not isinstance(song, bool):
                await asyncio.to_thread(self.store.song_ended, code, song)
                await self.notify(code)
        elif kind == "clock":
            # One screen says where it is in the song; all the others follow its clock,
            # whether or not they play sound. Only screens hear it, and it doesn't
            # count as a status change, so the host page isn't asked to refetch every second.
            sender = next((i for i, d in room.items() if d["ws"] is ws), None)
            song = message.get("song")
            if sender is None or not (song is None or (isinstance(song, int) and not isinstance(song, bool))):
                return
            try:
                sound = self.store.sound(code)
            except NoRoom:
                return
            if sender != self.leader(code) and sender != sound:
                return  # the sound screen also reports liveness, even without a video layout
            state = message.get("state")
            clock = {"type": "clock", "display": sender, "song": song,
                     "state": state if state in STATES else "idle", "time": _seconds(message.get("time"))}
            for display_id, display in list(room.items()):
                if display_id != sender:
                    await _try_send(display["ws"], clock)
            if sender == self.leader(code):
                if song is not None and clock["state"] in ("playing", "paused") and clock["time"] is not None:
                    self.clocks[code] = (time.monotonic(), clock)
                for monitor in list(self.monitors.get(code, ())):
                    if not await _try_send(monitor, clock):
                        self.monitors.get(code, set()).discard(monitor)

    def claim_upload(self, code: str, display_id: str, upload: str, song: int) -> str:
        """Check a screen may save a recording of `song`, and hold that spot: each screen saves
        each song once. Returns the claim that `finish_upload` marks saved and `release_upload`
        gives back. A screen trying again takes over from its own unfinished upload: when the
        connection drops, the server can go on waiting for the rest of the first one."""
        display = self.displays.get(code.upper(), {}).get(display_id)
        if not (display and upload and display["settings"]["record"]
                and secrets.compare_digest(display["upload"], upload)):
            raise Error("This screen isn't recording", 403)
        uploads = self.uploaded.setdefault(code.upper(), {})
        if uploads.get((display_id, song), ("", False))[1]:
            raise Error("This screen already saved that song", 409)
        claim = secrets.token_hex(8)
        uploads[(display_id, song)] = (claim, False)
        return claim

    def check_upload(self, code: str, display_id: str, song: int, claim: str) -> None:
        """Stop an upload whose spot a newer one took over."""
        if self.uploaded.get(code.upper(), {}).get((display_id, song), ("", False))[0] != claim:
            raise Error("This screen sent that song again", 409)

    def finish_upload(self, code: str, display_id: str, song: int, claim: str) -> None:
        self.check_upload(code, display_id, song, claim)
        self.uploaded[code.upper()][(display_id, song)] = (claim, True)

    def release_upload(self, code: str, display_id: str, song: int, claim: str) -> None:
        uploads = self.uploaded.get(code.upper(), {})
        if uploads.get((display_id, song), ("", False))[0] == claim:
            del uploads[(display_id, song)]

    def list(self, code: str) -> list:
        return [_public(display_id, d) for display_id, d in self.displays.get(code.upper(), {}).items()]

    async def command(self, code: str, display_id: str, changes: dict, action: Optional[str], at: Optional[float] = None) -> dict:
        display = self.displays.get(code.upper(), {}).get(display_id)
        if display is None:
            raise Error("That screen isn't connected anymore", 404)
        if action is not None and action not in ACTIONS:
            raise Error("Unknown action. Pick one of: " + ", ".join(ACTIONS))
        if action == "seek" and (at is None or not 0 <= at < 86400):
            raise Error("Seek needs a time in seconds")
        leader = self.leader(code)
        display["settings"] = settings(changes, display["settings"])
        if changes.get("record") is not None:
            self.store.screen_record(code, display_id, display["settings"]["record"])
        await display["ws"].send_json({"type": "command", "settings": display["settings"], "action": action, "time": at})
        if action in ("restart", "seek"):
            self.clocks.pop(code.upper(), None)  # the leader says where it is now in a moment
        # It's one show: transport controls on any tile move every player, including the leader.
        # Other settings (volume, mic, layout, ...) still belong to just that screen.
        if action in ("play", "pause", "restart", "seek"):
            for other in list(self.displays.get(code.upper(), {}).values()):
                if other is not display:
                    await _try_send(other["ws"], {"type": "command", "action": action, "time": at})
        if leader != self.leader(code):
            await self.send_sound(code)
        await self.send(code, {"type": "displays"})
        return _public(display_id, display)


def _public(display_id: str, display: dict) -> dict:
    return {"id": display_id, **display["settings"], **display["status"],
            "audio": display["audio"], "picker": display["picker"], "outputs": display["outputs"], "inputs": display["inputs"], "panel": display["panel"]}


async def _try_send(ws: WebSocket, message: dict) -> bool:
    """Send, or hang up on a socket that's gone or has stopped reading, so it can't stall the room."""
    try:
        await asyncio.wait_for(ws.send_json(message), SEND_TIMEOUT)
        return True
    except Exception:
        try:
            await asyncio.wait_for(ws.close(), 1)
        except Exception:
            pass
        return False


def _levels(raw) -> Optional[list]:
    """A screen's mic levels: up to MAX_MICS entries, each [average, peak] in -60 to 12 dB, or None."""
    if not isinstance(raw, list) or len(raw) > MAX_MICS:
        return None
    out = []
    for item in raw:
        if item is None:
            out.append(None)
        elif (isinstance(item, list) and len(item) == 2
              and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in item)):
            out.append([max(-60, min(12, round(v))) for v in item])
        else:
            return None
    return out


def _seconds(value) -> Optional[float]:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return round(value, 1) if 0 <= value < 86400 else None
