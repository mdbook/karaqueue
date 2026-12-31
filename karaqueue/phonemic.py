"""Phones as microphones: who may be the room's phone mic, and getting their sound to the screen.

A singer asks from their phone and the host says yes. The sound goes straight from the phone to the
screen the room's sound comes from (WebRTC, set up through here), or through this server when the two
can't reach each other. One phone at a time per room.

Everything here lives in memory. The host's yes lasts until the host turns the phone off or the singer
stops, so a locked phone, a reload or a dropped connection gets back on without asking again.
"""
# ponytail: a server restart forgets who was let in, so they ask once more. Save it if that ever bites.
from __future__ import annotations

import asyncio
import ipaddress
import time
from typing import Callable, Dict, Optional, Tuple

from .store import Error, NoRoom, Store

MAX_FRAME = 4096  # bytes of sound in one message; 10 ms is about a thousand
SOUND_RATE = (400_000, 100_000)  # bytes a second one phone can send, and how many at once
SIGNAL_RATE = (20, 80)  # messages a second for setting up the connection, and how many at once
CONTROL_RATE = (2, 12)  # muting and changing phones, which the whole room hears about
MIN_COST = 400  # bytes a frame counts as at least, so tiny ones can't come by the thousands
ASK_AGAIN = 20  # seconds after a no that asking again is answered with the same no
MAX_SDP = 9000
OFF = "Phone mics are off in this room."
SERVER_OFF = "Phone mics are turned off on this server."
NOT_YET = "You can use your phone as the mic when you're up next."
NOT_NOW = "You're not up next anymore, so your mic is off. When you are, you're back on with one tap."


class Allowance:
    """So many a second, with a few saved up."""

    def __init__(self, rate: Tuple[int, int]):
        self.rate, self.most = rate
        self.left, self.at = float(self.most), time.monotonic()

    def take(self, count: int = 1) -> bool:
        now = time.monotonic()
        self.left = min(self.most, self.left + (now - self.at) * self.rate)
        self.at = now
        if count > self.left:
            return False
        self.left -= count
        return True


def same_network(one: str, two: str) -> Optional[bool]:
    """Whether two addresses look like the same home network: the same public address, or both
    private. None when there's no telling, like a phone on IPv6 and a TV on IPv4."""
    try:
        a, b = (ipaddress.ip_network(value, strict=False).network_address for value in (one, two))
    except ValueError:
        return None
    if a == b or (a.is_private and b.is_private):
        return True
    return None if a.version != b.version and not (a.is_private or b.is_private) else False


def _number(value, low: int, high: int) -> Optional[int]:
    ok = isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
    return value if ok else None


def _text(value, most: int) -> Optional[str]:
    return value if isinstance(value, str) and len(value) <= most else None


def signal(message: dict) -> Optional[dict]:
    """What a phone and a screen may say to each other, with anything else left out. None if it's malformed."""
    kind = str(message.get("type", "")).partition("-")[2]
    n = _number(message.get("n"), 0, 10 ** 9)
    if n is None:
        return None
    if kind in ("offer", "answer"):
        sdp = _text(message.get("sdp"), MAX_SDP)
        return {"n": n, "sdp": sdp} if sdp else None
    if kind == "ice":
        c = message.get("c")
        if not isinstance(c, dict) or _text(c.get("candidate"), 1000) is None:
            return None
        return {"n": n, "c": {"candidate": c["candidate"], "sdpMid": _text(c.get("sdpMid"), 100),
                              "sdpMLineIndex": _number(c.get("sdpMLineIndex"), 0, 20)}}
    if kind == "rate":
        rate = _number(message.get("rate"), 8000, 192000)
        return {"n": n, "rate": rate} if rate else None
    if kind == "ping":
        return {"n": n}
    if kind == "pong":  # how late the screen's own part is, in milliseconds, and the way there if it knows
        return {"n": n, "ms": _number(message.get("ms"), 0, 10000), "net": _number(message.get("net"), 0, 10000)}
    if kind == "on":
        return {"n": n, "on": message.get("on") is True}
    return None


class PhoneMics:
    def __init__(self, store: Store, hub, send: Callable):
        self.store, self.hub, self.send = store, hub, send
        self.enabled: Callable[[], bool] = lambda: True  # the server-wide switch; app.py sets it
        # room code -> {"allowed": singer ids, "asking": {singer id: phone}, "live": phone or None, ...}
        self.rooms: Dict[str, dict] = {}

    # -- what the host sees and does ---------------------------------------------

    def state(self, code: str) -> dict:
        room = self.rooms.get(code.upper())
        live = room["live"] if room else None
        return {"live": live and {"singer": live["singer"], "name": live["name"], "muted": live["muted"],
                                  "signal": live["ws"] is not None and not live["away"]},
                "asking": [{"singer": p["singer"], "name": p["name"], "note": p["note"]}
                           for p in room["asking"].values()] if room else [],
                "screen": self.screen_for(code)}

    def allowed(self, code: str, singer: int) -> bool:
        """Whether the host already said yes to this singer, so getting back on is one tap."""
        return singer in self.rooms.get(code.upper(), {}).get("allowed", ())

    async def answer(self, code: str, singer: int, allow: bool) -> None:
        """The host's yes or no. A yes while another phone is the mic swaps them."""
        code = code.upper()
        room = self.rooms.get(code)
        phone = room["asking"].pop(singer, None) if room else None
        if phone is None:
            raise Error("They aren't asking anymore", 404)
        if allow:
            await self._go_live(code, phone)
            return
        room["allowed"].discard(singer)
        room["denied"][singer] = time.monotonic()
        live = room["live"]
        await self._tell(phone, "busy" if live else "denied", by=live["name"] if live else "")
        await self._changed(code)

    async def mute(self, code: str, on: bool) -> None:
        code = code.upper()
        live = self._live(code)
        if live is None:
            raise Error("No phone is the mic right now", 404)
        live["muted"] = on
        await self._tell(live, "live")
        await self._tell_screen(live)
        await self._changed(code)

    async def turn_off(self, code: str) -> None:
        code = code.upper()
        live = self._live(code)
        if live is None:
            raise Error("No phone is the mic right now", 404)
        self.rooms[code]["allowed"].discard(live["singer"])
        await self._end(code, "kicked")

    # -- keeping it true ----------------------------------------------------------

    async def check(self, code: str) -> None:
        """Called whenever a room or its screens change. This is the one place that takes the mic away
        by itself: phone mics switched off, the singer gone, or their song over or no longer coming up. Then it makes sure the
        sound goes to the right screen."""
        code = code.upper()
        room = self.rooms.get(code)
        if room is None:
            return
        try:
            now = self.store.phone_mic_state(code)
        except NoRoom:
            now = None
        if now is None or not now["on"] or not self.enabled():
            del self.rooms[code]
            why = SERVER_OFF if not self.enabled() else OFF
            for phone in [*room["asking"].values(), *([room["live"]] if room["live"] else [])]:
                await self._tell(phone, "off", detail=why)
            await self._leave_screen(room["live"])
            await self._changed(code)
            return
        if room["night"] != now["night"]:  # last night's yes doesn't carry over
            room["night"] = now["night"]
            room["allowed"] = {room["live"]["singer"]} if room["live"] else set()
            if room["live"]:
                room["live"]["stays"] = True  # the queue starts empty, so there's no turn to have lost
        room["allowed"] &= now["singers"]
        for singer in [s for s in room["asking"] if s not in now["singers"]]:
            await self._tell(room["asking"].pop(singer, None), "off", detail="The host took you off the list.")
            await self._changed(code)
        for phone in list(room["asking"].values()):  # their turn came, or it's over and a yes would be too late
            note = now["spots"].get(phone["singer"], "")
            if not (note or now["anyone"] or phone["is_host"]):
                room["asking"].pop(phone["singer"], None)
                await self._tell(phone, "off", detail=NOT_YET)
            elif phone["note"] == (note or "Not up yet"):
                continue
            phone["note"] = note or "Not up yet"
            await self._changed(code)
        live = room["live"]
        if live and live["singer"] not in now["singers"]:
            await self._end(code, "off", detail="The host took you off the list.")
        elif live and live["song"] and live["song"] != now["song"]:
            await self._end(code, "wrapped")  # the host's yes stays, so their next turn is one tap
        elif live and now["singer"] == live["singer"]:
            live["song"] = now["song"]
        elif live and not (live["song"] or live["singer"] in now["spots"] or now["anyone"] or live["is_host"] or live["stays"]):
            await self._end(code, "off", detail=NOT_NOW)  # their turn went away before it came; the yes stays
        await self._aim(code)

    async def disconnect(self, code: str, ws) -> None:
        room = self.rooms.get(code.upper())
        if room is None:
            return
        live = room["live"]
        if live and live["ws"] is ws:
            live["ws"] = None  # it keeps its place; the host sees "No signal"
            await self._changed(code)
        for singer in [s for s, p in room["asking"].items() if p["ws"] is ws]:
            room["asking"].pop(singer, None)  # may be gone by now: answered meanwhile
            await self._changed(code)

    # -- what phones and screens send ----------------------------------------------

    async def receive(self, code: str, ws, message: dict, may_ask: Callable[[], bool]) -> None:
        code, kind = code.upper(), message.get("type")
        if kind == "mic":
            await self._join(code, ws, message, may_ask)
            return
        room = self.rooms.get(code)
        if room is None:
            return
        live = room["live"]
        if kind == "mic-cancel":
            for singer in [s for s, p in room["asking"].items() if p["ws"] is ws]:
                room["asking"].pop(singer, None)  # may be gone by now: answered meanwhile
                await self._changed(code)
        elif live is None:
            return
        elif kind.startswith("phone-"):  # from the screen, back to the phone
            if live["screen_ws"] is ws and live["ws"] and live["signals"].take():
                out = signal(message)
                if out:
                    await self.send(live["ws"], {**out, "type": kind})
        elif live["ws"] is not ws:
            return  # only the phone that's on the mic gets any further
        elif kind == "mic-stop":
            room["allowed"].discard(live["singer"])
            await self._end(code, "stopped")
        elif kind in ("mic-mute", "mic-away"):
            on = message.get("on") is True
            key = "muted" if kind == "mic-mute" else "away"
            if live[key] == on:
                return
            if not live["controls"].take():
                if key == "muted":  # the page hears how it really is, and too many taps end up muted
                    live["muted"] = True
                    await self._tell(live, "live")
                return
            live[key] = on
            if key == "muted":
                await self._tell_screen(live)
            await self._changed(code)
        elif live["screen_ws"] and live["signals"].take():
            out = signal(message)
            if out:
                await self.send(live["screen_ws"], {**out, "type": "phone-" + kind[4:]})

    async def sound(self, code: str, ws, data: bytes) -> None:
        """Sound on its way through the server. Only from the phone the host let on, only to its screen."""
        live = self._live(code.upper())
        if live is None or live["ws"] is not ws or live["muted"] or live["screen_ws"] is None:
            return
        if not 0 < len(data) <= MAX_FRAME or len(data) % 2 or not live["sound"].take(max(len(data), MIN_COST)):
            return
        try:
            await asyncio.wait_for(live["screen_ws"].send_bytes(data), 1)
        except Exception:
            pass  # late sound is worse than missing sound; the screen's socket cleans up after itself

    async def _join(self, code: str, ws, message: dict, may_ask: Callable[[], bool]) -> None:
        """A phone asks for the mic, or its connection is back after a lock or a drop (`back`). Nobody
        tapped anything then, so `back` only keeps a place it still has. It never takes a new one, or the
        one the same singer took over from another phone meanwhile."""
        phone = {"ws": ws, "phone": _text(message.get("phone"), 100)}
        if not self.enabled():
            return await self._tell(phone, "off", detail=SERVER_OFF)
        try:
            who = self.store.phone_singer(code, _text(message.get("token"), 200))
        except Error as e:
            return await self._tell(phone, "off", detail=str(e))
        room = self.rooms.setdefault(code, {"allowed": set(), "asking": {}, "denied": {}, "live": None,
                                            "night": who["night"]})
        singer, live, host = who["id"], room["live"], _text(message.get("host"), 200)
        back, muted = message.get("back") is True, message.get("muted") is True
        holder = live if live and live["singer"] == singer else room["asking"].get(singer)
        if back and holder and holder["phone"] and phone["phone"] and holder["phone"] != phone["phone"]:
            return await self._tell(phone, "moved")
        if live and live["singer"] == singer:
            old = live["ws"]
            if old is ws or not live["joins"].take():
                return
            live.update(ws=ws, phone=phone["phone"], away=False, link=live["link"] + 1)
            if muted and not live["muted"]:  # muted while it was out of touch. It never lifts the host's mute.
                live["muted"] = True
                await self._tell_screen(live)
            if old:
                await self._tell({"ws": old}, "moved")
            await self._tell(live, "live")
            await self._changed(code)
            return
        if back and singer in room["allowed"]:
            return await self._tell(phone, "wrapped")  # their song ended while they were gone
        is_host, note = bool(host) and self.store.is_host(code, host), who["spots"].get(singer, "")
        if not (note or who["anyone"] or is_host):
            return await self._tell(phone, "off", detail=NOT_YET)
        phone.update(singer=singer, name=who["name"], note=note or "Not up yet", is_host=is_host, muted=muted,
                     joins=Allowance(CONTROL_RATE))
        if live is None and not back and (is_host or singer in room["allowed"]):
            return await self._go_live(code, phone)
        if time.monotonic() - room["denied"].get(singer, -ASK_AGAIN) < ASK_AGAIN:
            return await self._tell(phone, "busy" if live else "denied", by=live["name"] if live else "")
        old = room["asking"].get(singer)
        if old is None and not may_ask():
            return await self._tell(phone, "off", detail="That's a lot of asking from here. Try again in a few minutes.")
        if old:
            if old["ws"] is ws or not old["joins"].take():
                return
            phone["joins"] = old["joins"]
        room["asking"][singer] = phone
        if old:
            await self._tell(old, "moved")
        await self._tell(phone, "asking")
        await self._changed(code)

    async def _go_live(self, code: str, phone: dict) -> None:
        room = self.rooms[code]
        old = room["live"]
        if old:  # a swap: the one before asks again if they want it back
            room["allowed"].discard(old["singer"])
        room["asking"].pop(phone["singer"], None)
        room["allowed"].add(phone["singer"])
        room["live"] = {**phone, "away": False, "song": None, "stays": False, "screen": None, "screen_ws": None,
                        "link": 1, "sound": Allowance(SOUND_RATE), "signals": Allowance(SIGNAL_RATE),
                        "controls": Allowance(CONTROL_RATE)}
        if old:
            await self._tell(old, "kicked")
            await self._leave_screen(old)
        await self.check(code)  # finds its screen, and notices if their song is already on
        await self._tell(self._live(code), "live")
        await self._changed(code)

    async def _end(self, code: str, why: str, **more) -> None:
        live = self._live(code)
        if live is None:  # something else got here first
            return
        self.rooms[code]["live"] = None
        await self._leave_screen(live)
        await self._tell(live, why, **more)
        await self._changed(code, name=live["name"], why=why)

    # -- the screen it plays on ----------------------------------------------------

    def screen_for(self, code: str) -> str:
        """The screen a phone's sound goes to: where the room's sound comes from, or the one leading the show."""
        screens = self.hub.displays.get(code.upper(), {})
        sound = self.store.sound(code)
        return sound if sound in screens else self.hub.leader(code) or next(iter(screens), "")

    async def _aim(self, code: str) -> None:
        live = self._live(code)
        if live is None:
            return
        screen = self.screen_for(code)
        display = self.hub.displays.get(code, {}).get(screen)
        ws = display["ws"] if display else None
        if live["screen_ws"] is ws:
            return
        before = dict(live)
        live.update(screen=screen, screen_ws=ws, link=live["link"] + 1)
        await self._leave_screen(before)
        if self._live(code) is not live or live["screen_ws"] is not ws:
            return  # turned off or moved on meanwhile
        await self._tell_screen(live)
        await self._tell(live, "live")

    async def _tell_screen(self, live: dict) -> None:
        if live["screen_ws"]:
            await self.send(live["screen_ws"], {"type": "phone", "on": True, "muted": live["muted"]})

    async def _leave_screen(self, live: Optional[dict]) -> None:
        if live and live["screen_ws"]:
            await self.send(live["screen_ws"], {"type": "phone", "on": False})

    # -- small things ---------------------------------------------------------------

    def _live(self, code: str) -> Optional[dict]:
        room = self.rooms.get(code)
        return room["live"] if room else None

    async def _tell(self, phone: Optional[dict], state: str, **more) -> None:
        if not phone or phone["ws"] is None:
            return
        if state == "live":
            # A new link number means a new phone, socket or screen: the phone connects again.
            screen = self.hub.displays.get(self._code(phone), {}).get(phone["screen"])
            more = {"link": phone["link"], "muted": phone["muted"], "screen": screen["settings"]["name"] if screen else ""}
        await self.send(phone["ws"], {"type": "mic", "state": state, **more})

    def _code(self, phone: dict) -> str:
        return next((code for code, room in self.rooms.items() if room["live"] is phone), "")

    async def _changed(self, code: str, **note) -> None:
        """Host pages fetch who's asking and who's on again."""
        await self.hub.send(code, {"type": "phones", **note})
