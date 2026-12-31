import asyncio
from pathlib import Path
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from karaqueue import limits, phonemic
from karaqueue.app import create_app
from karaqueue.displays import Hub
from karaqueue.phonemic import same_network, signal
from karaqueue.store import Error, Store

SOUND = b"\x01\x02" * 480
STATIC = Path(__file__).resolve().parent.parent / "karaqueue" / "static"


class Socket:
    def __init__(self):
        self.messages, self.sound = [], []

    async def send_json(self, message):
        self.messages.append(message)

    async def send_bytes(self, data):
        self.sound.append(data)

    async def close(self, code=1000):
        pass

    def last(self, kind="mic"):
        return next((m for m in reversed(self.messages) if m["type"] == kind), None)


class Party:
    """A room with phone mics on, a screen, and Sam singing first, then Priya."""

    def __init__(self, **options):
        self.store = Store()
        room = self.store.create_room("Friday")
        self.code, self.host = room["code"], room["host_token"]
        self.store.set_options(self.code, self.host, {"phone_mic": True, **options})
        self.hub = Hub(self.store)
        self.mics = self.hub.phones
        self.tokens, self.ids = {}, {}
        for name in ("Sam", "Priya", "Dee"):
            singer = self.store.join(self.code, name)
            self.tokens[name], self.ids[name] = singer["token"], self.store.me(self.code, singer["token"])["id"]
            self.store.add_song(self.code, singer["token"], "Song", "Artist")

    async def screen(self, display_id="living-room"):
        ws = Socket()
        self.hub.connect(self.code, ws)
        await self.hub.receive(self.code, ws, {"type": "hello", "host": self.host, "display": {"id": display_id, "name": display_id}})
        return ws

    async def say(self, ws, kind, **message):
        await self.hub.receive(self.code, ws, {"type": kind, **message})

    async def phone(self, name, **message):
        ws = Socket()
        self.hub.connect(self.code, ws)
        await self.say(ws, "mic", token=self.tokens[name], **message)
        return ws

    async def live(self, name):
        ws = await self.phone(name)
        if ws.last()["state"] == "asking":
            await self.mics.answer(self.code, self.ids[name], True)
        assert ws.last()["state"] == "live"
        return ws

    async def next(self):
        self.store.next(self.code, self.host)
        await self.hub.notify(self.code)


def test_only_the_phone_the_host_let_on_can_send_sound():
    async def check():
        party = Party()
        screen = await party.screen()
        sam = await party.phone("Sam")
        assert sam.last()["state"] == "asking"
        assert party.mics.state(party.code)["asking"] == [
            {"singer": party.ids["Sam"], "name": "Sam", "note": "Up next"}]
        stranger = Socket()
        for ws in (sam, stranger, screen):  # still asking, never asked, and the screen itself
            await party.mics.sound(party.code, ws, SOUND)
            await party.say(ws, "mic-offer", n=1, sdp="v=0")
            for kind in ("mic-mute", "mic-away", "mic-stop"):
                await party.say(ws, kind, on=True)
        assert screen.sound == [] and screen.last("phone-offer") is None and screen.last("phone") is None

        await party.mics.answer(party.code, party.ids["Sam"], True)
        assert sam.last() == {"type": "mic", "state": "live", "link": 2, "muted": False, "screen": "living-room"}
        assert screen.last("phone") == {"type": "phone", "on": True, "muted": False}
        await party.mics.sound(party.code, sam, SOUND)
        await party.mics.sound(party.code, stranger, SOUND)
        await party.say(stranger, "mic-offer", n=9, sdp="v=0")
        await party.say(sam, "mic-offer", n=1, sdp="v=0", extra="dropped")
        assert screen.sound == [SOUND]
        assert [m for m in screen.messages if m["type"] == "phone-offer"] == [{"type": "phone-offer", "n": 1, "sdp": "v=0"}]
        for kind in ("mic-mute", "mic-away", "mic-stop"):
            await party.say(stranger, kind, on=True)
        assert party.mics.state(party.code)["live"] == {"singer": party.ids["Sam"], "name": "Sam", "muted": False, "signal": True}
        await party.say(stranger, "phone-answer", n=1, sdp="v=0")  # only its own screen may answer
        assert sam.last("phone-answer") is None
        await party.say(screen, "phone-answer", n=1, sdp="v=1")
        assert sam.last("phone-answer") == {"type": "phone-answer", "n": 1, "sdp": "v=1"}

        await party.mics.turn_off(party.code)
        assert sam.last()["state"] == "kicked" and screen.last("phone") == {"type": "phone", "on": False}
        await party.mics.sound(party.code, sam, SOUND)
        await party.say(sam, "mic-offer", n=2, sdp="v=0")
        assert len(screen.sound) == 1 and screen.last("phone-offer")["n"] == 1
        await party.say(sam, "mic", token=party.tokens["Sam"])
        assert sam.last()["state"] == "asking"  # off means the yes is gone too

    asyncio.run(check())


def test_no_token_wrong_token_or_not_your_turn_gets_nowhere():
    async def check():
        party = Party()
        await party.screen()
        for token in (None, "nope", 7, party.host):
            ws = Socket()
            await party.say(ws, "mic", token=token)
            assert ws.last()["state"] == "off"
        dee = await party.phone("Dee")
        assert dee.last()["state"] == "off" and "up next" in dee.last()["detail"]
        # A made-up host key doesn't skip the asking. The host's own phone does.
        sam = await party.phone("Sam", host="made-up")
        assert sam.last()["state"] == "asking"
        assert (await party.phone("Sam", host=party.host)).last()["state"] == "live"
        assert (await party.phone("Dee", host=party.host)).last()["state"] == "asking"  # never kicks anyone off by itself
        party.store.set_options(party.code, party.host, {"phone_mic_who": "anyone"})
        dee = await party.phone("Dee")
        assert dee.last()["state"] == "asking"

    asyncio.run(check())


def test_a_no_holds_for_a_moment_and_asking_is_capped():
    async def check():
        party = Party()
        sam = await party.phone("Sam")
        await party.mics.answer(party.code, party.ids["Sam"], False)
        assert sam.last()["state"] == "denied"
        await party.say(sam, "mic", token=party.tokens["Sam"])
        assert sam.last()["state"] == "denied" and party.mics.state(party.code)["asking"] == []
        party.mics.rooms[party.code]["denied"].clear()
        await party.hub.receive(party.code, sam, {"type": "mic", "token": party.tokens["Sam"]}, may_ask=lambda: False)
        assert sam.last()["state"] == "off" and party.mics.state(party.code)["asking"] == []
        with pytest.raises(Error):
            await party.mics.answer(party.code, party.ids["Sam"], True)  # nobody's asking

    asyncio.run(check())


def test_one_phone_per_room_and_a_swap():
    async def check():
        party = Party()
        screen = await party.screen()
        await party.next()  # Sam sings, Priya's next
        sam = await party.live("Sam")
        priya = await party.phone("Priya")
        assert priya.last()["state"] == "asking"
        await party.mics.sound(party.code, priya, SOUND)
        assert screen.sound == []
        await party.mics.answer(party.code, party.ids["Priya"], False)
        assert priya.last() == {"type": "mic", "state": "busy", "by": "Sam"}
        party.mics.rooms[party.code]["denied"].clear()
        await party.say(priya, "mic", token=party.tokens["Priya"])
        await party.mics.answer(party.code, party.ids["Priya"], True)
        assert sam.last()["state"] == "kicked" and priya.last()["state"] == "live"
        # The screen lets go of Sam's phone before it hears about Priya's, and Sam's yes went with the swap.
        assert [m["on"] for m in screen.messages if m["type"] == "phone"] == [True, False, True]
        assert not party.mics.allowed(party.code, party.ids["Sam"])
        await party.mics.sound(party.code, sam, SOUND)
        assert screen.sound == []
        assert screen.last("phone")["on"] is True

    asyncio.run(check())


def test_a_dropped_phone_keeps_its_place_and_comes_back_without_asking():
    async def check():
        party = Party()
        screen = await party.screen()
        sam = await party.live("Sam")
        await party.hub.disconnect(party.code, sam)
        assert party.mics.state(party.code)["live"]["signal"] is False
        back = await party.phone("Sam")
        assert back.last()["state"] == "live" and party.mics.state(party.code)["live"]["signal"] is True
        assert back.last()["link"] > sam.last()["link"]  # so it connects its sound again
        await party.mics.sound(party.code, sam, SOUND)  # the old socket is nobody now
        assert screen.sound == []
        other = await party.phone("Sam")  # the same singer on another phone takes over
        assert back.last()["state"] == "moved" and other.last()["state"] == "live"
        await party.say(other, "mic-away", on=True)
        assert party.mics.state(party.code)["live"]["signal"] is False
        await party.say(other, "mic-stop")
        assert party.mics.state(party.code)["live"] is None
        assert (await party.phone("Sam")).last()["state"] == "asking"  # stopping gives the yes back

    asyncio.run(check())


def test_the_mic_goes_off_when_their_own_song_ends_not_the_one_before():
    async def check():
        party = Party()
        screen = await party.screen()
        await party.next()  # Sam sings
        priya = await party.live("Priya")  # up next
        await party.next()  # Sam's song ends and Priya's starts: they keep it
        assert priya.last()["state"] == "live"
        assert party.mics.state(party.code)["live"]["name"] == "Priya"
        await party.next()  # skipping counts as the end too
        assert priya.last()["state"] == "wrapped" and party.mics.state(party.code)["live"] is None
        assert screen.last("phone") == {"type": "phone", "on": False}
        party.store.add_song(party.code, party.tokens["Priya"], "Again", "Artist")
        while party.store.state(party.code)["up_next"]["singer"] != "Priya":
            await party.next()
        assert (await party.phone("Priya")).last()["state"] == "live"  # one tap, no asking

    asyncio.run(check())


@pytest.mark.parametrize("switch", ["room", "server"])
def test_either_switch_drops_whoever_is_on_or_asking(switch):
    async def check():
        party = Party()
        screen = await party.screen()
        await party.next()
        sam, priya = await party.live("Sam"), await party.phone("Priya")
        if switch == "room":
            party.store.set_options(party.code, party.host, {"phone_mic": False})
        else:
            party.mics.enabled = lambda: False
        await party.hub.notify(party.code)
        for ws in (sam, priya):
            assert ws.last()["state"] == "off"
        assert screen.last("phone") == {"type": "phone", "on": False}
        await party.mics.sound(party.code, sam, SOUND)
        await party.say(sam, "mic", token=party.tokens["Sam"])
        assert sam.last()["state"] == "off" and screen.sound == []

    asyncio.run(check())


def test_removed_singers_ended_rooms_and_new_nights():
    async def check():
        party = Party()
        await party.screen()
        sam = await party.live("Sam")
        party.store.remove_singer(party.code, party.host, party.ids["Sam"])
        await party.hub.notify(party.code)
        assert sam.last()["state"] == "off" and party.mics.state(party.code)["live"] is None
        priya = await party.live("Priya")
        await party.say(priya, "mic-stop")
        party.mics.rooms[party.code]["allowed"].add(party.ids["Dee"])
        party.store.new_night(party.code, party.host)
        await party.hub.notify(party.code)
        assert party.mics.rooms[party.code]["allowed"] == set()
        party.store.delete_room(party.code)
        await party.hub.notify(party.code)
        assert party.mics.rooms == {}

    asyncio.run(check())


@pytest.mark.parametrize("gone", ["song removed", "skipped", "moved later"])
def test_the_mic_goes_off_when_their_turn_goes_away_before_it_came(gone):
    async def check():
        party = Party()
        await party.screen()
        await party.next()  # Sam sings, Priya is up next
        priya = await party.live("Priya")
        store, code, host, ids = party.store, party.code, party.host, party.ids
        if gone == "song removed":
            store.remove_song(code, party.tokens["Priya"], store.me(code, party.tokens["Priya"])["songs"][0]["id"])
        elif gone == "skipped":
            store.set_hidden(code, host, ids["Priya"], True)
        else:
            store.reorder_rotation(code, host, [ids["Dee"], ids["Priya"], ids["Sam"]])
        await party.hub.notify(code)
        assert party.mics.state(code)["live"] is None
        assert priya.last() == {"type": "mic", "state": "off", "detail": phonemic.NOT_NOW}
        # The host's yes stays: up next again, one tap is enough.
        if gone == "song removed":
            store.add_song(code, party.tokens["Priya"], "Another", "Artist")
        elif gone == "skipped":
            store.set_hidden(code, host, ids["Priya"], False)
        else:
            store.reorder_rotation(code, host, [ids["Priya"], ids["Dee"], ids["Sam"]])
        await party.hub.notify(code)
        assert (await party.phone("Priya")).last()["state"] == "live"

    asyncio.run(check())


@pytest.mark.parametrize("why", ["anyone", "host", "new night"])
def test_a_mic_that_needs_no_turn_stays_on_without_one(why):
    async def check():
        party = Party(**({"phone_mic_who": "anyone"} if why == "anyone" else {}))
        await party.screen()
        await party.next()
        phone = await (party.phone("Priya", host=party.host) if why == "host" else party.live("Priya"))
        if why == "new night":
            party.store.new_night(party.code, party.host)
        else:
            party.store.set_hidden(party.code, party.host, party.ids["Priya"], True)
        await party.hub.notify(party.code)
        await party.hub.notify(party.code)
        assert phone.last()["state"] == "live" and party.mics.state(party.code)["live"]

    asyncio.run(check())


def test_the_sound_follows_the_rooms_sound_screen():
    async def check():
        party = Party()
        sam = await party.live("Sam")
        assert sam.last()["screen"] == ""  # no screen yet
        first = await party.screen("first-screen")
        assert sam.last()["screen"] == "first-screen" and first.last("phone")["on"] is True
        second = await party.screen("second-screen")
        assert second.last("phone") is None
        link = sam.last()["link"]
        party.store.set_options(party.code, party.host, {"sound": "second-screen"})
        await party.hub.send_sound(party.code)
        assert sam.last()["screen"] == "second-screen" and sam.last()["link"] > link
        assert first.last("phone")["on"] is False and second.last("phone")["on"] is True
        await party.mics.sound(party.code, sam, SOUND)
        assert first.sound == [] and second.sound == [SOUND]
        await party.hub.disconnect(party.code, second)
        assert sam.last()["screen"] == "first-screen"

    asyncio.run(check())


def test_mute_stops_the_sound_and_both_sides_can_do_it():
    async def check():
        party = Party()
        screen = await party.screen()
        sam = await party.live("Sam")
        await party.mics.mute(party.code, True)
        assert sam.last()["muted"] is True and screen.last("phone")["muted"] is True
        await party.mics.sound(party.code, sam, SOUND)
        assert screen.sound == []
        await party.say(sam, "mic-mute", on=False)
        await party.mics.sound(party.code, sam, SOUND)
        assert screen.last("phone")["muted"] is False and screen.sound == [SOUND]

    asyncio.run(check())


def test_sound_and_messages_have_limits(monkeypatch):
    async def check():
        now = [1000.0]
        monkeypatch.setattr(phonemic.time, "monotonic", lambda: now[0])
        party = Party()
        screen = await party.screen()
        sam = await party.live("Sam")
        for bad in (b"", b"\x01", b"\x00" * (phonemic.MAX_FRAME + 2)):
            await party.mics.sound(party.code, sam, bad)
        assert screen.sound == []
        for _ in range(1000):  # ten seconds of sound in no time
            await party.mics.sound(party.code, sam, SOUND)
        assert sum(map(len, screen.sound)) <= phonemic.SOUND_RATE[1]
        screen.sound.clear()
        for _ in range(500):  # real time, 10 ms each, all gets through
            now[0] += 0.01
            await party.mics.sound(party.code, sam, SOUND)
        assert len(screen.sound) == 500
        for n in range(500):
            await party.say(sam, "mic-ping", n=n)
        assert sum(m["type"] == "phone-ping" for m in screen.messages) <= phonemic.SIGNAL_RATE[1]
        before = len(sam.messages)
        now[0] += 60
        for n in range(500):
            await party.say(screen, "phone-pong", n=n, ms=1)
        assert len(sam.messages) - before <= phonemic.SIGNAL_RATE[1]
        now[0] += 60
        screen.sound.clear()
        for _ in range(5000):  # tiny frames count for more than their size
            await party.mics.sound(party.code, sam, b"\x01\x02")
        assert len(screen.sound) <= phonemic.SOUND_RATE[1] / phonemic.MIN_COST
        before = len(screen.messages)
        for n in range(200):  # flipping mute can't make the whole room refetch hundreds of times
            await party.say(sam, "mic-mute", on=n % 2 == 0)
        assert len(screen.messages) - before <= 2 * phonemic.CONTROL_RATE[1]
        # Past the limit it ends up muted, and the phone knows.
        assert party.mics.state(party.code)["live"]["muted"] is True and sam.last()["muted"] is True

    asyncio.run(check())


def test_signals_keep_only_what_belongs():
    assert signal({"type": "mic-offer", "n": 1, "sdp": "x" * 9001}) is None
    assert signal({"type": "mic-offer", "n": True, "sdp": "x"}) is None
    assert signal({"type": "mic-offer", "sdp": "x"}) is None
    assert signal({"type": "mic-ice", "n": 1, "c": "x"}) is None
    assert signal({"type": "mic-ice", "n": 1, "c": {"candidate": "c", "sdpMid": "0", "sdpMLineIndex": 0, "x": 1}}) == {
        "n": 1, "c": {"candidate": "c", "sdpMid": "0", "sdpMLineIndex": 0}}
    assert signal({"type": "mic-rate", "n": 1, "rate": 1}) is None
    assert signal({"type": "mic-anything", "n": 1}) is None


def test_same_network():
    assert same_network("203.0.113.5", "203.0.113.5") is True
    assert same_network("192.168.1.4", "192.168.7.9") is True
    assert same_network("203.0.113.5", "198.51.100.7") is not None
    assert same_network("8.8.8.8", "192.168.1.4") is False
    assert same_network("8.8.8.8", "1.1.1.1") is False
    assert same_network("2606:4700::/64", "2606:4700::/64") is True
    assert same_network("2606:4700::/64", "8.8.8.8") is None
    assert same_network("testclient", "8.8.8.8") is None
    assert same_network("8.8.8.8", "") is None


def test_over_real_sockets(monkeypatch):
    monkeypatch.setenv("KARAQUEUE_ADMIN_PASSWORD", "correct horse")
    app = create_app(Store())
    with TestClient(app) as client:
        room = client.post("/api/rooms", json={"name": "Friday"}).json()
        code, host = room["code"], {"Authorization": "Bearer " + room["host_token"]}
        base = f"/api/rooms/{code}"
        sam = client.post(base + "/singers", json={"name": "Sam"}).json()
        mine = {"Authorization": "Bearer " + sam["token"]}
        sam["id"] = client.get(base + "/me", headers=mine).json()["id"]
        client.post(base + "/songs", json={"title": "Song"}, headers=mine)
        state = client.get(base).json()
        assert state["phone_mics"] is True and state["options"]["phone_mic"] is False  # off until the host turns it on

        def until(ws, kind, **has):
            for _ in range(40):
                message = ws.receive_json()
                if message["type"] == kind and has.items() <= message.items():
                    return message
            raise AssertionError((kind, has))

        with client.websocket_connect(f"/ws/{code}") as screen, client.websocket_connect(f"/ws/{code}") as phone:
            screen.send_json({"type": "hello", "host": room["host_token"], "display": {"id": "living-room", "name": "TV"}})
            until(screen, "welcome")
            phone.send_json({"type": "mic", "token": sam["token"]})
            assert until(phone, "mic")["state"] == "off"
            client.put(base + "/options", json={"phone_mic": True}, headers=host)
            phone.send_bytes(SOUND)  # not let on: goes nowhere, and the socket stays up
            phone.send_json({"type": "mic", "token": sam["token"]})
            until(phone, "mic", state="asking")
            assert client.get(base + "/phone-mic", headers=mine).status_code == 403
            assert client.post(base + "/phone-mic", json={"singer": sam["id"], "allow": True}, headers=mine).status_code == 403
            assert client.put(base + "/phone-mic/muted", json={"value": True}, headers=mine).status_code == 403
            assert client.delete(base + "/phone-mic", headers=mine).status_code == 403
            assert client.post(base + "/phone-mic", json={"singer": sam["id"], "allow": True}, headers=host).status_code == 200
            until(phone, "mic", state="live")
            until(screen, "phone", on=True)
            phone.send_bytes(SOUND)
            for _ in range(40):
                event = screen.receive()
                if event.get("bytes"):
                    break
            assert event["bytes"] == SOUND
            token = client.post("/api/admin/login", json={"password": "correct horse"}).json()["token"]
            saved = client.put("/api/admin/settings/phone_mics", json={"value": "off"}, headers={"Authorization": "Bearer " + token})
            assert saved.status_code == 200
            live = client.get(base + "/phone-mic", headers=host).json()["live"]
            assert live is None  # checked first: waiting for a message that never comes would hang
            assert "server" in until(phone, "mic", state="off")["detail"]
            until(screen, "phone", on=False)
            assert client.get(base).json()["phone_mics"] is False


def test_a_server_restart_forgets_the_phone_and_it_asks_again_still_muted():
    async def check():
        party = Party()
        await party.live("Sam")
        party.hub = Hub(party.store)  # everything about phones lives in memory
        party.mics = party.hub.phones
        screen = await party.screen()
        for more in ({}, {"host": party.host}):  # not even the host's own phone goes on without a tap
            sam = await party.phone("Sam", back=True, muted=True, **more)
            assert sam.last()["state"] == "asking"
        assert screen.last("welcome") and screen.last("phone") is None
        await party.mics.answer(party.code, party.ids["Sam"], True)
        assert sam.last()["muted"] is True and screen.last("phone") == {"type": "phone", "on": True, "muted": True}

    asyncio.run(check())


@pytest.mark.parametrize("who", ["turn", "anyone"])
def test_a_phone_that_was_away_when_its_song_ended_stays_off(who):
    async def check():
        party = Party(phone_mic_who=who)
        await party.screen()
        party.store.add_song(party.code, party.tokens["Sam"], "Again", "Artist")
        await party.next()  # Sam sings
        sam = await party.live("Sam")
        await party.hub.disconnect(party.code, sam)  # locked
        await party.next()
        if who == "turn":
            while party.store.state(party.code)["up_next"]["singer"] != "Sam":
                await party.next()
        for more in ({}, {"host": party.host}):
            sam = await party.phone("Sam", back=True, **more)  # unlocked: nobody tapped anything
            assert sam.last()["state"] == "wrapped" and party.mics.state(party.code)["live"] is None
        assert (await party.phone("Sam")).last()["state"] == "live"  # a tap still gets them on

    asyncio.run(check())


def test_a_mute_made_out_of_touch_sticks_and_never_lifts_the_hosts():
    async def check():
        party = Party()
        screen = await party.screen()
        sam = await party.live("Sam")
        await party.hub.disconnect(party.code, sam)
        sam = await party.phone("Sam", back=True, muted=True)
        assert sam.last()["muted"] is True and screen.last("phone")["muted"] is True
        await party.mics.sound(party.code, sam, SOUND)
        assert screen.sound == []
        sam = await party.phone("Sam", back=True, muted=False)
        assert sam.last()["muted"] is True

    asyncio.run(check())


def test_repeating_the_ask_doesnt_make_the_room_refetch():
    async def check():
        party = Party()
        screen = await party.screen()
        count = lambda: sum(m["type"] == "phones" for m in screen.messages)
        sam = await party.phone("Sam")
        again = Socket()
        for _ in range(2):  # while asking, then while live
            before = count()
            for _ in range(200):
                await party.say(sam, "mic", token=party.tokens["Sam"])
            assert count() == before
            for _ in range(200):  # two phones taking it from each other
                await party.say(again, "mic", token=party.tokens["Sam"])
                await party.say(sam, "mic", token=party.tokens["Sam"])
            assert count() - before <= 2 * phonemic.CONTROL_RATE[1]
            if party.mics.state(party.code)["asking"]:
                await party.mics.answer(party.code, party.ids["Sam"], True)
                party.mics.rooms[party.code]["live"]["joins"] = phonemic.Allowance(phonemic.CONTROL_RATE)
                await party.say(sam, "mic", token=party.tokens["Sam"])  # so it's this one that's on

    asyncio.run(check())


def test_an_ask_goes_away_once_their_turn_is_over():
    async def check():
        party = Party()
        asks = lambda: [(p["name"], p["note"]) for p in party.mics.state(party.code)["asking"]]
        await party.phone("Dee", host=party.host)  # straight on, so there's a mic to swap
        sam = await party.phone("Sam")
        await party.next()
        assert asks() == [("Sam", "Up now")]
        await party.next()
        assert asks() == [] and sam.last()["state"] == "off"
        with pytest.raises(Error):
            await party.mics.answer(party.code, party.ids["Sam"], True)

    asyncio.run(check())


def test_slow_sockets_dont_trip_over_each_other():
    async def check():
        party = Party(phone_mic_who="anyone")
        first, second = await party.screen("first-screen"), await party.screen("second-screen")
        send, gate, held = party.mics.send, asyncio.Event(), {"type": "phone", "on": False}

        async def slow(ws, message):
            if all(message.get(k) == v for k, v in held.items()):
                await gate.wait()
            await send(ws, message)

        sam = await party.live("Sam")
        party.mics.send = slow
        party.store.set_options(party.code, party.host, {"sound": "second-screen"})
        moving = asyncio.ensure_future(party.mics.check(party.code))
        await asyncio.sleep(0)
        off = asyncio.ensure_future(party.mics.turn_off(party.code))  # while the first screen is still being told
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(moving, off)
        assert second.last("phone") == {"type": "phone", "on": False} and sam.last()["state"] == "kicked"

        # The switch goes off while two removed singers are still being told.
        await party.live("Sam")
        await party.phone("Priya")
        gate, held = asyncio.Event(), {"state": "off"}
        for name in ("Sam", "Priya"):
            party.store.remove_singer(party.code, party.host, party.ids[name])
        removing = asyncio.ensure_future(party.mics.check(party.code))
        await asyncio.sleep(0)
        party.store.set_options(party.code, party.host, {"phone_mic": False})
        switching = asyncio.ensure_future(party.mics.check(party.code))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(removing, switching)
        assert party.mics.rooms == {}

    asyncio.run(check())


def test_asking_is_capped_per_address(monkeypatch):
    app = create_app(Store())
    with TestClient(app) as client:
        room = client.post("/api/rooms", json={"name": "Friday"}).json()
        base = f"/api/rooms/{room['code']}"
        token = client.post(base + "/singers", json={"name": "Sam"}).json()["token"]
        client.put(base + "/options", json={"phone_mic": True, "phone_mic_who": "anyone"},
                   headers={"Authorization": "Bearer " + room["host_token"]})
        monkeypatch.setitem(limits.LIMITS, "mic", (3, 600))
        with client.websocket_connect(f"/ws/{room['code']}") as phone:
            states = []
            for _ in range(4):
                phone.send_json({"type": "mic", "token": token})
                while True:
                    message = phone.receive_json()
                    if message["type"] == "mic":
                        break
                states.append(message["state"])
                phone.send_json({"type": "mic-cancel"})
            assert states == ["asking"] * 3 + ["off"]


def test_a_flood_of_messages_leaves_room_for_everyone_else():
    store = Store()
    code, app, turns = store.create_room("Friday")["code"], create_app(store), [0]

    async def check():
        queued = [{"type": "websocket.connect"}] + [{"type": "websocket.receive", "text": '{"type": "mic-stop"}'}] * 300

        async def receive():  # everything is already waiting, so this never has to
            return queued.pop(0) if queued else {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            pass

        async def everyone_else():
            while True:
                turns[0] += 1
                await asyncio.sleep(0)

        other = asyncio.ensure_future(everyone_else())
        await app({"type": "websocket", "path": f"/ws/{code}", "raw_path": b"", "root_path": "", "scheme": "ws", "query_string": b"",
                   "headers": [], "client": ("192.0.2.1", 1), "server": ("testserver", 80), "subprotocols": [], "state": {}}, receive, send)
        other.cancel()
        assert not queued and turns[0] >= 300, turns

    asyncio.run(check())


@pytest.mark.parametrize("second_is", ["live", "asking", "out of touch"])
def test_unlocking_the_first_phone_leaves_the_second_one_its_place(second_is):
    async def check():
        party = Party()
        await party.screen()
        first = await party.phone("Sam", phone="one")
        if second_is != "asking":
            await party.mics.answer(party.code, party.ids["Sam"], True)
        await party.hub.disconnect(party.code, first)  # locked
        second = await party.phone("Sam", phone="two")  # a tap on the other phone
        place = "asking" if second_is == "asking" else "live"
        assert second.last()["state"] == place
        if second_is == "out of touch":
            await party.hub.disconnect(party.code, second)
        first = await party.phone("Sam", phone="one", back=True)  # unlocked: nobody tapped anything
        assert first.last()["state"] == "moved" and second.last()["state"] != "moved"
        # Its own reconnect still replaces the socket it had, and a tap still takes over.
        again = await party.phone("Sam", phone="two", back=True)
        assert again.last()["state"] == place
        first = await party.phone("Sam", phone="one")
        assert first.last()["state"] == place and again.last()["state"] == "moved"

    asyncio.run(check())


def run_node(script, *args):
    done = subprocess.run(["node", "-e", script, str(STATIC), *args], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr


# The mic, phone and recording code out of screen.html, with stand-in Web Audio and a server that keeps
# one take per song. `log` is what happens to the recording.
SCREEN = """
const assert = require("assert/strict"), fs = require("fs");
const [dir, which] = process.argv.slice(1), page = fs.readFileSync(dir + "/screen.html", "utf8");
const part = page.slice(page.indexOf("  const canMic ="), page.indexOf("  // ---- Two players behind"));
const param = () => ({ value: 1, setTargetAtTime(v) { this.value = v; } });
const node = (more) => ({ connect: (to) => to, disconnect() {}, start() {}, ...more });
const mixers = [], log = [], saved = new Set();
class AudioContext {
  constructor() { this.sampleRate = 8000; this.currentTime = 0; this.state = "running"; this.destination = node(); this.gains = []; mixers.push(this); }
  createGain() { const g = node({ gain: param() }); this.gains.push(g.gain); return g; }
  createDelay() { return node({ delayTime: param() }); }
  createConvolver() { return node(); }
  createBufferSource() { return node(); }
  createStereoPanner() { return node({ pan: param() }); }
  createAnalyser() { return node(); }
  createChannelSplitter(n) { return node({ numberOfOutputs: n }); }
  createDynamicsCompressor() { return node({ threshold: param(), ratio: param(), attack: param() }); }
  createMediaStreamDestination() { return node({ stream: {} }); }
  createMediaStreamSource() { return node(); }
  createBuffer(c, n) { const d = [new Float32Array(n), new Float32Array(n)]; return { getChannelData: (i) => d[i] }; }
  resume() {}
  close() { this.state = "closed"; }
}
class MediaRecorder {
  static isTypeSupported() { return true; }
  constructor() { this.state = "inactive"; }
  start() { this.state = "recording"; log.push("start"); }
  stop() { this.state = "inactive"; log.push("stop"); this.ondataavailable({ data: { size: 9 } }); setImmediate(() => this.onstop()); }
}
const fetch = async (url) => {
  const song = url.match(/song=(\\d+)/)[1], ok = !saved.has(song);
  saved.add(song);
  log.push((ok ? "saved " : "lost ") + song);
  return { ok, status: ok ? 200 : 409, json: async () => ({ detail: "This screen already saved that song" }) };
};
let answer, now = 1e6; // answer: the browser's question about the screen's own mic
const track = { stop() {}, getSettings: () => ({ channelCount: 1 }) }, stream = { getTracks: () => [track], getAudioTracks: () => [track] };
const navigator = { mediaDevices: { getUserMedia: () => new Promise((yes, no) => { answer = (ok) => ok ? yes(stream) : no(new Error("no")); }) } };
const window = { AudioContext, MediaRecorder };
new Function("window", fs.readFileSync(dir + "/kq-voice.js", "utf8"))(window);
let plug, elsewhere = false;
const KQPhone = { receiver: ({ changed }) => { plug = changed; return { drop() {}, ready: true, n: 1, source: async () => node() }; } };
const display = { muted: false, mic: false, mic_volume: 80, reverb: 25, echo: 0, voice: "normal", mics: [], phone_volume: 80, phone_pan: 0, record: true, sink: "" };
const env = { window, navigator, AudioContext, MediaRecorder, KQVoice: window.KQVoice, KQPhone, display, fetch, code: "ROOM22", displayId: "tv",
  interacted: true, deck: null, file: {}, video: {}, following: () => elsewhere, report() {}, reportOutputs() {}, send() {}, routeCtx() {}, flash() {},
  roomHeaders: () => ({}), setInterval() {}, setTimeout: () => 0, clearTimeout() {}, Date: { now: () => now } };
const screen = new Function(...Object.keys(env), "let state = { now_playing: { id: 7 } };" + part + `
  uploadKey = "key";
  return { applyMic, onPhone, get mic() { return mic; }, get state() { return micState; },
    song(id) { state = { now_playing: id && { id } }; syncRecording(); },
    finished() { doneSong = rec.song; stopRecording(true); } };`)(...Object.values(env));
const settle = async () => { for (let i = 0; i < 9; i++) await new Promise((r) => setImmediate(r)); };
const phone = async (on) => { screen.onPhone({ on }); if (on) plug(); await settle(); now += 60000; };
const run = (fn) => fn().then(() => process.exit(0), (e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
@pytest.mark.parametrize("ends", ["next song", "video over", "nothing on", "record off", "sound moves", "own mic refused"])
def test_a_phone_swapped_or_turned_off_mid_song_keeps_the_recording_in_one_piece(ends):
    run_node(SCREEN + """
run(async () => {
  if (which === "own mic refused") { display.mic = true; screen.applyMic(); await settle(); answer(false); await settle(); }
  await phone(true);
  if (which === "own mic refused") { answer(false); await settle(); }
  assert.deepEqual(log, ["start"]);
  screen.onPhone({ on: false }); // a swap: off, then on
  assert.deepEqual(log, ["start"]);
  assert.equal(screen.mic.phone, null); // the first one's sound is gone at once
  await phone(true);
  assert.ok(screen.mic.phone);
  await phone(false);
  if (which === "own mic refused") { answer(false); await settle(); }
  assert.deepEqual(log, ["start"]);
  if (which === "next song") screen.song(8);
  else if (which === "video over") screen.finished();
  else if (which === "record off") { display.record = false; screen.applyMic(); }
  else if (which === "sound moves") { elsewhere = true; screen.applyMic(); }
  else screen.song(null);
  await settle();
  if (which === "own mic refused") { answer(false); await settle(); }
  assert.deepEqual(log, which === "record off" ? ["start", "stop"] : ["start", "stop", "saved 7"]);
  assert.equal(screen.mic, null); // no phone, no mic of its own: it lets go
  assert.ok(mixers.every((m) => m.state === "closed"));
  // The next song with a phone is a take of its own.
  Object.assign(display, { record: true, mic: false });
  elsewhere = false;
  screen.song(9);
  await phone(true);
  screen.song(10); // the phone stays on into the next one
  await settle();
  assert.deepEqual(log.slice(-4), ["start", "stop", "start", "saved 9"]);
  assert.ok(screen.mic.phone);
});
""", ends)


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_turning_off_the_screens_own_mic_or_a_phone_leaves_the_take_in_one_piece():
    run_node(SCREEN + """
run(async () => {
  display.mic = true;
  screen.applyMic(); await settle(); answer(true); await settle();
  await phone(true); await phone(false); await phone(true); await phone(false);
  assert.deepEqual(log, ["start"]);
  assert.equal(screen.state, "on");
  for (let i = 0; i < 2; i++) {
    display.mic = false;
    screen.applyMic(); await settle();
    assert.equal(screen.state, "off");
    assert.equal(screen.mic.streams.size, 0); // the mic itself is let go, only the take goes on
    display.mic = true;
    screen.applyMic(); await settle(); answer(true); await settle();
    assert.equal(screen.state, "on");
  }
  display.mic = false;
  screen.applyMic(); await settle();
  assert.deepEqual(log, ["start"]);
  screen.song(8); await settle();
  assert.deepEqual(log, ["start", "stop", "saved 7"]);
  assert.equal(screen.mic, null);
});
""")


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_a_phone_sounds_right_while_the_screens_own_mic_waits_for_an_answer():
    run_node(SCREEN + """
run(async () => {
  display.record = false;
  const set = () => mixers.at(-1).gains.map((g) => g.value), level = () => set().at(-1);
  await phone(true);
  const good = set();
  await phone(false);
  assert.equal(screen.mic, null);
  display.mic = true;
  screen.applyMic(); await settle();
  assert.equal(screen.state, "waiting");
  await phone(true);
  assert.deepEqual(set(), good); // the echo fades, as it does without the question
  display.mic_volume = display.phone_volume = 0; // the host's sliders work meanwhile
  screen.applyMic(); await settle();
  assert.notDeepEqual(set().slice(0, -1), good.slice(0, -1));
  assert.equal(level(), 0);
  answer(true); await settle();
  assert.equal(screen.state, "on");
});
""")


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_waiting_for_the_host_leaves_people_where_they_are_after_a_reconnect():
    # The real sender against a server that answers "asking" to every new connection, and the page around it.
    run_node("""
const assert = require("assert/strict"), fs = require("fs"), dir = process.argv[1], html = fs.readFileSync(dir + "/room.html", "utf8");
const cut = (from, to) => { const a = html.indexOf(from), b = html.indexOf(to, a); assert.ok(a > 0 && b > a, from); return html.slice(a, b); };
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r)); };
let now = 1e6;
const seen = {}, joins = [], node = () => ({ connect() {}, disconnect() {} });
const document = { hidden: false, addEventListener: (k, f) => { seen[k] = f; }, removeEventListener() {},
  body: { classList: { add() {}, remove() {} } }, querySelector: () => ({}) };
class AudioContext {
  constructor() { this.state = "running"; this.audioWorklet = { addModule: async () => {} }; }
  async resume() {}
  async close() {}
  createMediaStreamSource() { return node(); }
}
class WebSocket {
  constructor() { this.readyState = 1; setImmediate(() => this.onopen && this.onopen()); }
  send(text) {
    if (JSON.parse(text).type !== "mic") return;
    joins.push(JSON.parse(text));
    setImmediate(() => this.onmessage && this.onmessage({ data: '{"type":"mic","state":"asking"}' }));
  }
  close() {}
}
const track = { readyState: "live", muted: false, stop() {} }, stream = { getTracks: () => [track], getAudioTracks: () => [track] };
const window = { AudioContext }, env = { window, document, WebSocket, AudioContext, AnalyserNode: function () { return node(); },
  navigator: { mediaDevices: { getUserMedia: async () => stream } },
  crypto: require("crypto").webcrypto, location: { protocol: "http:", host: "x" }, addEventListener() {}, removeEventListener() {}, setInterval() {}, clearInterval() {},
  setTimeout: () => 0, clearTimeout() {}, Date: { now: () => now } };
new Function(...Object.keys(env), fs.readFileSync(dir + "/kq-phone.js", "utf8"))(...Object.values(env));
const els = {}, $ = (id) => els[id] = els[id] || { hidden: true, focus() {}, querySelector: () => null };
const room = new Function("document", "history", "$", `
  const mic = { on: null, page: "opening", live: null, viewed: false, asked: true }, renderMic = () => {}, flash = () => {}, navigator = {}, hosting = false;`
  + cut("  function heardMic(", "  function stopMic(asking)") + cut("  function openMicView()", '  addEventListener("popstate"')
  + "return { mic, heardMic, openMicView, closeMicView };")(document, { state: null, pushState() {} }, $);
const start = async () => {
  room.mic.on = window.KQPhone.sender({ code: "ROOM22", token: "t", on: { state: room.heardMic, link() {}, trouble() {}, late() {} } });
  await room.mic.on.open(); await settle();
};
const away = async (ms) => {
  document.hidden = true; seen.visibilitychange(); now += ms;
  document.hidden = false; seen.visibilitychange(); await settle();
};
(async () => {
  await start();
  assert.equal(room.mic.viewed, true); // the first answer shows the page
  room.closeMicView();
  await away(3000);
  assert.equal(joins.length, 2);
  assert.equal(room.mic.viewed, false); // back at the queue, and it stays there
  room.heardMic({ state: "live" });
  room.heardMic({ state: "asking" }); // the server started over and lost their place: that they should see
  assert.equal(room.mic.viewed, true);
  // The server can tell a reconnect from a tap, and this phone from their other one.
  assert.deepEqual(joins.map((j) => j.back), [false, true]);
  assert.ok(joins[0].phone && joins[0].phone === joins[1].phone);
  await start();
  assert.equal(joins[2].back, false);
  assert.notEqual(joins[2].phone, joins[0].phone);
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
""")
