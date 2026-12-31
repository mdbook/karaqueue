import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from karaqueue import app as app_module
from karaqueue.app import STATIC, client_address, create_app
from karaqueue.limits import LIMITS, Limiter
from karaqueue.store import Store


def test_limiter_counts_per_address_and_forgets_old_hits():
    limiter = Limiter()
    count, window = LIMITS["create"]
    for _ in range(count):
        assert limiter.take("create", "a", 1, now=100)
    assert not limiter.take("create", "a", 1, now=100)
    assert limiter.take("create", "b", 1, now=100)  # another address has its own
    assert limiter.take("create", "a", 1, now=100 + window)  # the old ones have aged out
    assert limiter.take("create", "a", 0, now=100 + window)  # 0 turns limits off
    limiter.prune(now=100 + 10 * window)
    assert not limiter.hits


def test_guessing_room_codes_gets_cut_off():
    app = create_app(Store())
    client = TestClient(app)
    app.state.settings.set("rate_limit", 0.2)  # 6 misses
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code = room["code"]
    for _ in range(10):  # a page retrying one typo counts once
        assert client.get("/api/rooms/NOPE0").status_code == 404
    for guess in range(1, 6):
        assert client.get(f"/api/rooms/nope{guess}").status_code == 404
    assert client.get(f"/api/rooms/{code}").status_code == 429  # even a right guess, now
    # Whoever is already signed in to the room carries on; a made-up token doesn't help.
    assert client.get(f"/api/rooms/{code}", headers={"Authorization": "Bearer " + room["host_token"]}).status_code == 200
    assert client.get(f"/api/rooms/{code}", headers={"Authorization": "Bearer made-up"}).status_code == 429
    assert client.get("/api/rooms/NOPE9", headers={"Authorization": "Bearer made-up"}).status_code == 429
    assert client.post(f"/api/rooms/{code}/singers", json={"name": "Alex"}).status_code == 429
    assert client.post("/api/rooms", json={"name": "Saturday"}).status_code == 200  # not a room lookup
    app.state.settings.set("rate_limit", 0)
    assert client.get(f"/api/rooms/{code}").status_code == 200


def use_up_guesses(app, client):
    app.state.settings.set("rate_limit", 0.2)  # 6 misses
    for guess in range(6):
        assert client.get(f"/api/rooms/NOPE{guess}").status_code == 404


def closed_with(client, code, *messages):
    with client.websocket_connect(f"/ws/{code}") as ws:
        for message in messages:
            ws.send_json(message)
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    return closed.value.code


@pytest.mark.parametrize("path", ["/api/guests", "/api/guests/login"])
def test_wrong_codes_in_guest_accounts_count_and_get_cut_off(path):
    app = create_app(Store())
    client = TestClient(app)
    app.state.settings.set("rate_limit", 0.2)  # 6 misses, and 6 new accounts
    room = client.post("/api/rooms", json={"name": "Friday", "guest_accounts": "room"}).json()

    def attempt(code, token=None):
        headers = {"Authorization": "Bearer " + token} if token else {}
        return client.post(path, headers=headers, json={"name": "Alex", "password": "made up one", "room": code}).status_code

    assert attempt("nope0") == attempt("NOPE0") == 404  # the same code again counts once
    for guess in range(1, 5):
        assert client.get(f"/api/rooms/NOPE{guess}").status_code == 404
    assert client.get(f"/api/rooms/{room['code']}").status_code == 200  # five so far
    assert attempt("NOPE5") == 404
    assert client.get(f"/api/rooms/{room['code']}").status_code == 429
    assert attempt(room["code"]) == attempt("NOPE6") == 429
    # Someone already in the room can still make an account or sign in to one (there's none yet).
    assert attempt(room["code"], room["host_token"]) == (200 if path == "/api/guests" else 401)


def test_past_the_limit_sockets_say_nothing_about_which_codes_are_real(monkeypatch):
    monkeypatch.setattr(app_module, "PROOF_SECONDS", 0.2)
    app = create_app(Store())
    client = TestClient(app)
    code = client.post("/api/rooms", json={"name": "Friday"}).json()["code"]
    elsewhere = client.post("/api/rooms", json={"name": "Saturday"}).json()["host_token"]
    use_up_guesses(app, client)
    hello = {"type": "hello", "display": {"id": "tv-1234abcd"}}
    for tried in (code, "NOPE8"):
        assert closed_with(client, tried) == 4429  # says nothing at all
        assert closed_with(client, tried, *[{"type": "auth", "token": "made-up"}] * 5) == 4429
        assert closed_with(client, tried, {"type": "auth", "token": elsewhere}) == 4429
        assert closed_with(client, tried, {**hello, "host": "made-up", "key": "made-up"}) == 4429
        assert closed_with(client, tried, {**hello, "host": "\ud800", "key": "\ud800"}) == 4429  # not even text
        assert closed_with(client, tried, {**hello, "display": "tv", "key": 7}) == 4429


def test_past_the_limit_the_rooms_own_phones_and_screens_keep_their_sockets():
    app = create_app(Store())
    client = TestClient(app)
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code, singer = room["code"], client.post(f"/api/rooms/{room['code']}/singers", json={"name": "Alex"}).json()["token"]
    key = app.state.hub.store.pair_screen(code, "tv-1234abcd")
    use_up_guesses(app, client)
    host_hello = {"type": "hello", "display": {"id": "tv-9999abcd"}, "host": room["host_token"]}
    key_hello = {"type": "hello", "display": {"id": "tv-1234abcd"}, "key": key}
    for messages in ([host_hello], [key_hello], [{"type": "auth", "token": "out of date"}, key_hello]):
        with client.websocket_connect(f"/ws/{code}") as ws:
            for message in messages:
                ws.send_json(message)
            assert ws.receive_json()["type"] == "welcome"
    with client.websocket_connect(f"/ws/{code}") as ws:
        ws.send_json({"type": "auth", "token": singer})
        ws.send_json({"type": "hello", "display": {"id": "tv-5555abcd"}})  # a screen still has to be let in
        assert ws.receive_json()["type"] == "waiting"


def test_past_the_limit_a_screen_the_host_let_in_still_loads_the_room():
    app = create_app(Store())
    client = TestClient(app)
    code = client.post("/api/rooms", json={"name": "Friday"}).json()["code"]
    other = client.post("/api/rooms", json={"name": "Saturday"}).json()["code"]
    screen = {"X-Screen": "tv-1234abcd", "X-Screen-Key": app.state.hub.store.pair_screen(code, "tv-1234abcd")}
    use_up_guesses(app, client)
    assert client.get(f"/api/rooms/{code}", headers=screen).status_code == 200  # the next song reaches the TV
    assert client.get(f"/api/rooms/{code}/join-info", headers=screen).status_code == 200
    # A wrong screen, a wrong key or another room answers the same as a room that doesn't exist.
    for tried, headers in ((code, {**screen, "X-Screen": "tv-9999abcd"}), (code, {**screen, "X-Screen-Key": "made-up"}),
                           (code, {"X-Screen": "tv-1234abcd"}), (other, screen), ("NOPE9", screen)):
        assert client.get(f"/api/rooms/{tried}", headers=headers).status_code == 429


def test_unknown_room_socket_is_told_so():
    client = TestClient(create_app(Store()))
    assert closed_with(client, "NOPE") == 4404  # so the page stops reconnecting


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_pages_sign_their_socket_in_before_anything_else():
    script = """
const assert = require("assert/strict");
const location = { pathname: "/r/ABCDEF", protocol: "http:", host: "party.test" };
const localStorage = { getItem: (k) => k === "kq:ABCDEF" ? '{"token":"made-up"}' : null };
const document = { querySelectorAll: () => [], addEventListener() {} }, addEventListener = () => {};
let ws, sent = [];
class WebSocket { constructor() { ws = this; } send(m) { sent.push(JSON.parse(m)); } }
""" + (STATIC / "kq.js").read_text() + """
live(() => {}, { onopen: (s) => s.send('{"type":"hello"}') });
ws.onopen();
assert.deepEqual(sent, [{ type: "auth", token: "made-up" }, { type: "hello" }]);
keySlot = "ABCDEF:singer"; // nobody signed in here
sent = [];
ws.onopen();
assert.deepEqual(sent, [{ type: "hello" }]);
"""
    subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)


def test_starting_rooms_is_capped():
    app = create_app(Store())
    client = TestClient(app)
    app.state.settings.set("rate_limit", 0.1)  # 2 rooms an hour
    assert client.post("/api/rooms", json={"name": "A"}).status_code == 200
    assert client.post("/api/rooms", json={"name": "B"}).status_code == 200
    assert client.post("/api/rooms", json={"name": "C"}).status_code == 429


def test_new_rooms_get_six_character_codes():
    client = TestClient(create_app(Store()))
    assert len(client.post("/api/rooms", json={"name": "Friday"}).json()["code"]) == 6


def test_one_ipv6_network_counts_as_one_address():
    assert client_address("2001:db8:1:2::5") == client_address("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert client_address("2001:db8:1:3::5") != client_address("2001:db8:1:2::5")
    assert client_address("::ffff:192.0.2.7") == client_address("192.0.2.7") == "192.0.2.7"
    assert client_address("testclient") == "testclient"
