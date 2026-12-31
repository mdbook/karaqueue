import hashlib
import time

import pytest

from karaqueue.store import Error, Store


@pytest.fixture
def room():
    store = Store()
    created = store.create_room("Friday Night")
    return store, created["code"], created["host_token"]


def join(store, code, name):
    return store.join(code, name)["token"]


def now_singing(store, code):
    playing = store.state(code)["now_playing"]
    return playing and (playing["singer"], playing["title"])


def test_rotation_is_round_robin(room):
    store, code, host = room
    alex, sam = join(store, code, "Alex"), join(store, code, "Sam")
    store.add_song(code, alex, "Africa", "Toto")
    store.add_song(code, alex, "Hold the Line", "Toto")
    store.add_song(code, sam, "Dreams", "Fleetwood Mac")

    store.next(code, host)
    assert now_singing(store, code) == ("Alex", "Africa")
    assert store.state(code)["up_next"] == {"singer": "Sam"}
    store.next(code, host)
    assert now_singing(store, code) == ("Sam", "Dreams")
    store.next(code, host)
    assert now_singing(store, code) == ("Alex", "Hold the Line")
    store.next(code, host)
    assert now_singing(store, code) is None


def test_late_joiner_goes_to_back_of_rotation(room):
    store, code, host = room
    alex, sam = join(store, code, "Alex"), join(store, code, "Sam")
    store.add_song(code, alex, "A1", "x")
    store.add_song(code, alex, "A2", "x")
    store.add_song(code, sam, "S1", "x")
    store.next(code, host)  # Alex
    kim = join(store, code, "Kim")
    store.add_song(code, kim, "K1", "x")
    order = []
    for _ in range(3):
        store.next(code, host)
        order.append(now_singing(store, code)[0])
    assert order == ["Sam", "Kim", "Alex"]


def test_hidden_singers_are_skipped(room):
    store, code, host = room
    alex, sam = join(store, code, "Alex"), join(store, code, "Sam")
    store.add_song(code, alex, "A1", "x")
    store.add_song(code, sam, "S1", "x")
    alex_id = store.me(code, alex)["id"]
    store.set_hidden(code, host, alex_id, True)
    store.next(code, host)
    assert now_singing(store, code) == ("Sam", "S1")
    assert [s["name"] for s in store.state(code)["rotation"]] == ["Sam"]


def test_the_host_moves_singers_in_the_order_they_sing(room):
    store, code, host = room
    names = ["Alex", "Sam", "Kim", "Dee"]
    tokens = {n: join(store, code, n) for n in names}
    for name in names:
        for title in ("One", "Two"):
            store.add_song(code, tokens[name], title, "x")

    def listed():
        return [s["name"] for s in store.host_state(code, host)["singers"]]

    def move(name, to):
        ids = {s["name"]: s["id"] for s in store.host_state(code, host)["singers"]}
        order = [n for n in listed() if n != name]
        order.insert(to, name)
        store.reorder_rotation(code, host, [ids[n] for n in order])
        assert listed() == order
        assert store.state(code)["turn"] == ids[order[0]]

    def sing():
        store.next(code, host)
        return store.state(code)["now_playing"]["singer"]

    move("Kim", 0)  # before anyone sang
    assert sing() == "Kim" and listed() == ["Alex", "Sam", "Dee", "Kim"]
    assert sing() == "Alex" and listed() == ["Sam", "Dee", "Kim", "Alex"]
    move("Kim", 0)  # all the way to number 1 is next, not last
    assert store.state(code)["up_next"] == {"singer": "Kim"}
    move("Alex", 1)  # the one who's on, too
    assert listed() == ["Kim", "Alex", "Sam", "Dee"]
    assert store.state(code)["now_playing"]["singer"] == "Alex"
    assert [sing() for _ in range(5)] == ["Kim", "Alex", "Sam", "Dee", "Sam"]


def test_reorder_keeps_ids_left_out(room):
    store, code, host = room
    alex = join(store, code, "Alex")
    ids = [store.add_song(code, alex, t, "x")["id"] for t in ("one", "two", "three")]
    me = store.me(code, alex)
    store.reorder_songs(code, alex, me["id"], [ids[2], 9999, ids[2]])
    assert [s["title"] for s in store.me(code, alex)["songs"]] == ["three", "one", "two"]


def test_names_are_case_insensitive_and_trimmed(room):
    store, code, _ = room
    join(store, code, "  Alex  ")
    with pytest.raises(Error) as err:
        join(store, code, "ALEX")
    assert err.value.status == 409
    with pytest.raises(Error):
        join(store, code, "x" * 33)


def test_permissions(room):
    store, code, host = room
    alex, sam = join(store, code, "Alex"), join(store, code, "Sam")
    song = store.add_song(code, alex, "A1", "x")["id"]
    with pytest.raises(Error) as err:
        store.remove_song(code, sam, song)
    assert err.value.status == 403
    with pytest.raises(Error) as err:
        store.next(code, alex)
    assert err.value.status == 403
    with pytest.raises(Error) as err:
        store.add_song(code, "not-a-token", "A1", "x")
    assert err.value.status == 401
    other = store.create_room("Other")
    with pytest.raises(Error):
        store.next(other["code"], host)
    store.remove_song(code, host, song)


def test_pause_blocks_singers_not_host(room):
    store, code, host = room
    alex = join(store, code, "Alex")
    store.set_paused(code, host, True)
    with pytest.raises(Error) as err:
        store.add_song(code, alex, "A1", "x")
    assert err.value.status == 423
    store.add_song(code, host, "A1", "x", singer_id=store.me(code, alex)["id"])


def test_song_limit(room):
    store, code, _ = room
    store.songs_per_singer = 2
    alex = join(store, code, "Alex")
    store.add_song(code, alex, "1", "x")
    store.add_song(code, alex, "2", "x")
    with pytest.raises(Error):
        store.add_song(code, alex, "3", "x")


def test_removing_current_singer_clears_now_playing(room):
    store, code, host = room
    alex = join(store, code, "Alex")
    store.add_song(code, alex, "A1", "x")
    store.next(code, host)
    store.remove_singer(code, host, store.me(code, alex)["id"])
    assert store.state(code)["now_playing"] is None
    assert store.state(code)["rotation"] == []


def test_codes_are_case_insensitive(room):
    store, code, _ = room
    assert store.state(code.lower())["name"] == "Friday Night"


def test_recordings_belong_to_the_singer_and_the_host(room):
    store, code, host = room
    alex, sam = join(store, code, "Alex"), join(store, code, "Sam")
    song = store.add_song(code, alex, "Africa", "Toto")["id"]
    with pytest.raises(Error):
        store.add_recording(code, song, "a.webm", 10)  # still queued, nobody sang it yet
    store.next(code, host)
    rec = store.add_recording(code, song, "a.webm", 10)

    assert [r["title"] for r in store.recordings(code, alex)] == ["Africa"]
    assert store.recordings(code, sam) == []
    assert store.recordings(code, host)[0]["singer"] == "Alex"
    assert store.recording_file(code, alex, rec) == "a.webm"
    with pytest.raises(Error) as err:
        store.recording_file(code, sam, rec)
    assert err.value.status == 403
    assert store.remove_recording(code, host, rec) == "a.webm"
    assert store.recordings(code, host) == []


def age(store, code, days):
    store.db.execute("UPDATE rooms SET touched_at = ? WHERE code = ?", (time.time() - days * 86400, code))


def test_expire_drops_untouched_rooms(room):
    store, code, host = room
    alex = join(store, code, "Alex")
    store.add_song(code, alex, "Africa", "Toto")
    other = store.create_room("Saturday")["code"]
    kept = store.create_room("Sunday")["code"]

    assert store.expire(30) == []  # everything is newer than that
    age(store, code, 31)
    age(store, kept, 31)
    age(store, other, 29)
    assert store.expire(0) == store.expire(-1) == []  # cleanup off
    assert sorted(store.expire(30, keep={kept})) == [code]
    with pytest.raises(Error):
        store.state(code)
    assert store.db.execute("SELECT COUNT(*) FROM songs").fetchone()[0] == 0  # cascaded
    assert store.state(other)["code"] == other
    assert store.state(kept)["code"] == kept


def test_kept_rooms_go_by_their_own_days(room):
    store, code, host = room
    store.set_options(code, host, {"keep": True})
    never = store.create_room("Never")
    store.set_options(never["code"], never["host_token"], {"keep": True, "keep_days": 0})
    short = store.create_room("Short")
    store.set_options(short["code"], short["host_token"], {"keep": True, "keep_days": 2})
    for c in (code, never["code"], short["code"]):
        age(store, c, 89)
    assert store.expire(30) == [short["code"]]  # kept rooms default to 90 days, not the server's 30
    age(store, code, 91)
    age(store, never["code"], 3000)
    assert store.expire(30) == [code]
    assert store.expire(0) == []  # the server's cleanup off still keeps everything
    for bad in (-1, 3651, True, "5", None):
        with pytest.raises(Error):
            store.set_options(never["code"], never["host_token"], {"keep_days": bad})
    for bad in (0, 169, None):
        with pytest.raises(Error):
            store.set_options(never["code"], never["host_token"], {"new_night_hours": bad})
    n = never["code"]
    assert "keep" not in store.state(n)["options"]  # the host's business
    assert store.host_state(n, never["host_token"])["options"]["keep_days"] == 0


def test_new_night_clears_the_queue_not_the_people(room):
    store, code, host = room
    alex, sam = join(store, code, "Alex"), join(store, code, "Sam")
    store.add_song(code, alex, "Africa", "Toto")
    store.add_song(code, sam, "Hello", "Adele")
    store.add_song(code, sam, "Wonderwall", "Oasis")
    store.next(code, host)
    sung = store.state(code)["now_playing"]["id"]
    store.add_recording(code, sung, "a.webm", 10)
    with pytest.raises(Error):
        store.new_night(code, alex)
    store.new_night(code, host)
    state = store.state(code)
    assert state["now_playing"] is None and state["up_next"] is None and state["night_at"]
    assert [s["name"] for s in state["rotation"]] == ["Alex", "Sam"]
    assert len(store.recordings(code, host)) == 1  # the song that was on counts as sung
    assert store.me(code, alex)["songs"] == []


def test_a_quiet_kept_room_starts_a_new_night_by_itself(room):
    store, code, host = room
    alex = join(store, code, "Alex")
    store.add_song(code, alex, "Africa", "Toto")
    age(store, code, 1)
    assert not store.maybe_new_night(code)  # not kept
    store.set_options(code, host, {"keep": True, "new_night": False})
    age(store, code, 1)
    assert not store.maybe_new_night(code)  # kept, but new nights by itself are off
    store.set_options(code, host, {"new_night": True, "new_night_hours": 30})
    age(store, code, 1)
    assert not store.maybe_new_night(code)  # 24 hours quiet, wants 30
    store.set_options(code, host, {"new_night_hours": 12})
    age(store, code, 1)
    assert store.maybe_new_night(code)
    assert store.me(code, alex)["songs"] == []
    age(store, code, 1)
    assert not store.maybe_new_night(code)  # nothing left to clear
    assert not store.maybe_new_night("NOPE22")


def test_a_show_that_moves_along_by_itself_keeps_a_kept_room_in_use(room):
    store, code, host = room
    alex = join(store, code, "Alex")
    for title in ("Africa", "Rosanna", "Hold the Line"):
        store.add_song(code, alex, title, "Toto")
    store.set_options(code, host, {"keep": True})
    store.next(code, host)
    first = store.state(code)["now_playing"]["id"]
    touched = lambda: store._room(code)["touched_at"]
    age(store, code, 11 / 24)  # nearly the 12 hours that start a new night
    before = touched()
    store.song_ended(code, first)  # only the screen is talking to the server
    assert touched() > before + 10 * 3600
    assert not store.maybe_new_night(code)
    assert store.state(code)["now_playing"]["title"] == "Rosanna"
    assert len(store.me(code, alex)["songs"]) == 1
    # A late message about a song that's long over isn't the show moving on.
    age(store, code, 11 / 24)
    before = touched()
    store.song_ended(code, first)
    assert touched() == before


def test_a_songs_end_sent_the_next_evening_starts_a_new_night(room):
    store, code, host = room
    alex = join(store, code, "Alex")
    for title in ("Africa", "Rosanna"):
        store.add_song(code, alex, title, "Toto")
    store.set_options(code, host, {"keep": True})
    store.next(code, host)
    first = store.state(code)["now_playing"]["id"]
    age(store, code, 1)
    store.song_ended(code, first)  # the screen kept it while its connection was down
    assert store.state(code)["now_playing"] is None
    assert store.me(code, alex)["songs"] == []


def test_a_new_night_goes_in_the_order_people_turn_up(room):
    store, code, host = room
    alex, sam, kim = join(store, code, "Alex"), join(store, code, "Sam"), join(store, code, "Kim")
    store.new_night(code, host)
    store.add_song(code, kim, "Africa", "Toto")
    store.add_song(code, alex, "Hello", "Adele")
    store.add_song(code, kim, "Zombie", "The Cranberries")  # not their first tonight: stays put
    assert [s["name"] for s in store.state(code)["rotation"]] == ["Sam", "Kim", "Alex"]
    store.next(code, host)
    assert store.state(code)["now_playing"]["singer"] == "Kim"


def test_swapping_your_only_song_keeps_your_spot_in_a_new_night(room):
    store, code, host = room
    alex, sam, kim = join(store, code, "Alex"), join(store, code, "Sam"), join(store, code, "Kim")
    for _ in range(2):  # and again the week after
        store.new_night(code, host)
        store.add_song(code, alex, "Africa", "Toto")
        sams = store.add_song(code, sam, "Hello", "Adele")["id"]
        store.add_song(code, kim, "Zombie", "The Cranberries")
        store.next(code, host)
        for title in ("Dreams", "Rosanna"):
            store.remove_song(code, sam, sams)
            sams = store.add_song(code, sam, title, "x")["id"]
            assert store.state(code)["up_next"] == {"singer": "Sam"}
        assert [s["name"] for s in store.state(code)["rotation"]] == ["Alex", "Sam", "Kim"]


def test_a_song_id_is_never_given_out_twice(tmp_path):
    # Screens remember by id which songs they recorded, so a new song with an old id would lose its take.
    db = str(tmp_path / "kq.db")
    store = Store(db)
    made = store.create_room("Friday")
    code, host = made["code"], made["host_token"]
    alex, sam = join(store, code, "Alex"), join(store, code, "Sam")
    sung = store.add_song(code, sam, "Dreams", "Fleetwood Mac")["id"]
    store.next(code, host)
    store.next(code, host)
    store.remove_singer(code, host, store.me(code, sam)["id"])  # their songs go with them
    second = store.add_song(code, alex, "Africa", "Toto")["id"]
    assert second > sung
    assert [s["id"] for s in store.me(code, alex)["songs"]] == [second]
    store.remove_song(code, alex, second)
    store.db.close()
    store = Store(db)  # nor after a restart
    assert store.add_song(code, alex, "Rosanna", "Toto")["id"] > second


def test_rooms_with_their_own_guest_accounts(room):
    store, code, host = room
    crew = store.create_room("Crew", own_accounts=True)["code"]
    crew_id = store.account_room(crew)
    assert store.account_room(code) is None and store.account_room(None) is None and crew_id
    assert store.state(crew)["own_accounts"] and not store.state(code)["own_accounts"]
    shared = store.add_guest("Alex", "pw")
    mine = store.add_guest("Alex", "pw2", room_id=crew_id)  # same name, separate account
    with pytest.raises(Error):
        store.add_guest("alex", "pw3", room_id=crew_id)
    assert store.guest(name="ALEX")["id"] == shared
    assert store.guest(name="Alex", room_id=crew_id)["id"] == mine
    with pytest.raises(Error) as e:
        store.join(crew, "", guest=store.guest_session(store.start_guest_session(shared)))
    assert e.value.status == 403
    with pytest.raises(Error):
        store.join(code, "", guest=store.guest_session(store.start_guest_session(mine)))
    assert store.join(crew, "", guest=store.guest_session(store.start_guest_session(mine)))["name"] == "Alex"
    assert store.join(code, "", guest=store.guest_session(store.start_guest_session(shared)))["name"] == "Alex"
    assert {g["id"]: g["room"] for g in store.guests()} == {shared: None, mine: crew}
    store.delete_room(crew)
    assert store.guest(guest_id=mine) is None  # the room's accounts go with it


def test_next_only_moves_on_from_the_song_it_means(room):
    store, code, host = room
    alex, sam = join(store, code, "Alex"), join(store, code, "Sam")
    store.add_song(code, alex, "Africa", "Toto")
    store.add_song(code, sam, "Dreams", "Fleetwood Mac")
    store.next(code, host, after=0)  # nothing playing yet, so it starts
    africa = store.state(code)["now_playing"]["id"]
    store.next(code, host, after=0)  # a second tap: something is playing now, so nothing happens
    assert now_singing(store, code) == ("Alex", "Africa")
    store.next(code, host, after=africa)  # the screen says Africa ended
    store.next(code, host, after=africa)  # the host's tap crossed it: Sam keeps the mic
    assert now_singing(store, code) == ("Sam", "Dreams")


def test_removing_whoever_is_singing_passes_the_turn_on_not_back_to_the_top():
    store = Store()
    room = store.create_room("Party")
    code, host = room["code"], room["host_token"]
    ids = {}
    for name in "ABCD":
        joined = store.join(code, name)
        ids[name] = joined["singer_id"]
        store.add_song(code, joined["token"], name + " song", "x")
        store.add_song(code, joined["token"], name + " encore", "x")
    for _ in range(3):
        store.next(code, host)  # A, B, then C is singing
    assert store.state(code)["now_playing"]["singer"] == "C"
    store.remove_singer(code, host, ids["C"])
    store.next(code, host)
    assert store.state(code)["now_playing"]["singer"] == "D"


def test_the_artist_is_optional_but_the_title_is_not(room):
    store, code, host = room
    alex = join(store, code, "Alex")
    store.add_song(code, alex, "Happy Birthday", "  ")
    assert store.me(code, alex)["songs"][0]["artist"] == ""
    with pytest.raises(Error):
        store.add_song(code, alex, " ", "Toto")


# ---- C11: the same name typed a different way is the same name ----

def test_names_that_differ_only_in_accents_form_case_or_invisible_characters_are_one_singer(room):
    store, code, host = room
    assert store.join(code, "José")["name"] == "José"
    for twin in ("José", "JOSÉ", "josé", "  José  ", "Jos​é", "Ｊｏｓé"):
        with pytest.raises(Error) as err:
            store.join(code, twin)
        assert err.value.status == 409, twin
    assert store.join(code, "Jose")["name"] == "Jose"  # a different name, not a twin
    assert [s["name"] for s in store.state(code)["rotation"]] == ["José", "Jose"]


def test_non_ascii_case_counts_as_the_same_name(room):
    store, code, host = room
    store.join(code, "Élodie")
    with pytest.raises(Error):
        store.join(code, "élodie")  # SQLite's NOCASE alone only folds a-z


def test_staff_and_guest_accounts_fold_names_like_singers_do(room):
    store, code, host = room
    uid = store.add_user("Élodie", "host", "pw")
    for twin in ("élodie", "ÉLODIE", " Élodie "):
        with pytest.raises(Error) as err:
            store.add_user(twin, "host", "pw")
        assert err.value.status == 409, twin
    assert store.user(name="élodie")["id"] == uid  # signing in with other casing still finds it
    other = store.add_user("Zoë", "host", "pw")
    with pytest.raises(Error):
        store.update_user(other, name="élodie")
    store.update_user(uid, name="ÉLODIE")  # renaming to its own name in another case is fine
    gid = store.add_guest("Élodie", "pw")
    with pytest.raises(Error) as err:
        store.add_guest("élodie", "pw")
    assert err.value.status == 409
    assert store.guest(name="ÉLODIE")["id"] == gid


def test_a_joiner_survives_in_names_but_other_invisible_characters_do_not(room):
    store, code, host = room
    family = "👨‍👩‍👧"
    assert store.join(code, family)["name"] == family
    assert store.join(code, "Al​ex⁠")["name"] == "Alex"


def test_song_titles_are_stored_in_one_form(room):
    store, code, host = room
    alex = join(store, code, "Alex")
    song = store.add_song(code, alex, "Café​  Song", "Béyoncé")
    shown = store.me(code, alex)["songs"][0]
    assert (shown["title"], shown["artist"]) == ("Café Song", "Béyoncé")


# ---- C12: every screen has its own secret ----

def test_a_screens_key_only_opens_that_screen(room):
    store, code, host = room
    one, two = store.pair_screen(code, "tv-one"), store.pair_screen(code, "tv-two")
    assert one != two
    assert store.screen(code, "tv-one", one) is not None and store.screen(code, "tv-two", two) is not None
    assert store.screen(code, "tv-two", one) is None and store.screen(code, "tv-one", two) is None
    assert store.screen(code, "tv-three", one) is None
    other = store.create_room("Saturday")["code"]
    assert store.screen(other, "tv-one", one) is None  # nor does it open the same id in another room
    store.pair_screen(code, "tv-one")
    assert store.screen(code, "tv-one", one) is None  # pairing again replaces the old key


# ---- C4: downloads go in the order songs will be sung ----

def test_queued_videos_come_in_singing_order(room):
    store, code, host = room
    alex, sam = join(store, code, "Alex"), join(store, code, "Sam")
    ids = {"a1": "aaaaaaaaaa1", "a2": "aaaaaaaaaa2", "s1": "sssssssss11", "s2": "sssssssss12"}
    for who, tok in (("a", alex), ("s", sam)):
        for n in (1, 2):
            store.add_song(code, tok, f"{who}{n}", "x", video_id=ids[f"{who}{n}"])
    # Sam queued after Alex, but Alex's second song is not next: it is Sam's first.
    assert store.queued_videos(code) == [ids["a1"], ids["s1"], ids["a2"], ids["s2"]]
    store.next(code, host)  # Alex sings; Sam is up
    assert store.queued_videos(code) == [ids["s1"], ids["a2"], ids["s2"]]


# ---- #3335: rooms know which account started them ----

def test_an_account_finds_only_its_own_rooms_and_can_host_them_from_another_device():
    store = Store()
    sam = store.add_user("Sam", "host", "x")
    kit = store.add_user("Kit", "host", "x")
    mine = store.create_room("Friday", owner_id=sam)
    store.create_room("Kit's night", owner_id=kit)
    store.create_room("Nobody's")
    assert [r["code"] for r in store.owned_rooms(sam)] == [mine["code"]]
    assert store.owned_rooms(None) == []  # the admin password isn't an account
    sam_in, kit_in = store.start_staff_session(sam), store.start_staff_session(kit)
    with pytest.raises(Error) as no:
        store.owner_host_key(mine["code"], kit, kit_in)
    assert no.value.status == 404
    with pytest.raises(Error):
        store.owner_host_key(mine["code"], None, sam_in)
    with pytest.raises(Error) as no:  # the key has to come from the owner's own live sign-in
        store.owner_host_key(mine["code"], sam, kit_in)
    assert no.value.status == 401
    second = store.owner_host_key(mine["code"].lower(), sam, sam_in)
    assert store.is_host(mine["code"], second) and store.is_host(mine["code"], mine["host_token"])
    # Only the newest few extra keys are kept; the room's first key always works.
    for _ in range(5):
        store.owner_host_key(mine["code"], sam, sam_in)
    assert not store.is_host(mine["code"], second) and store.is_host(mine["code"], mine["host_token"])
    # Signing out takes that sign-in's keys with it, but not the room's first key.
    last = store.owner_host_key(mine["code"], sam, sam_in)
    store.end_staff_sessions(token=sam_in)
    assert not store.is_host(mine["code"], last) and store.is_host(mine["code"], mine["host_token"])
    # Deleting the account leaves its rooms running, with no owner.
    store.delete_user(sam)
    assert store.owned_rooms(sam) == [] and store.state(mine["code"])["name"] == "Friday"


def test_an_owner_key_stops_when_its_sign_in_runs_out_or_the_account_is_turned_off(monkeypatch):
    store = Store()
    sam = store.add_user("Sam", "host", "x")
    code = store.create_room("Friday", owner_id=sam)["code"]
    sign_in = store.start_staff_session(sam)
    key = store.owner_host_key(code, sam, sign_in)
    store.update_user(sam, disabled=1)  # even if nothing signed it out
    assert not store.is_host(code, key)
    store.update_user(sam, disabled=0)
    assert store.is_host(code, key)
    later = time.time() + 31 * 86400
    monkeypatch.setattr(time, "time", lambda: later)
    assert not store.is_host(code, key)


def test_resetting_host_links_ends_every_other_key_and_an_owner_key_stays_tied_to_its_sign_in():
    store = Store()
    sam = store.add_user("Sam", "host", "x")
    room = store.create_room("Friday", owner_id=sam)
    other = store.create_room("Saturday")
    code, first = room["code"], room["host_token"]
    laptop, phone = store.start_staff_session(sam), store.start_staff_session(sam)
    on_laptop, on_phone = store.owner_host_key(code, sam, laptop), store.owner_host_key(code, sam, phone)
    # From the device that started the room: its new key isn't tied to any sign-in, like the old one.
    second = store.reset_host(code.lower(), first)
    assert [store.is_host(code, k) for k in (first, on_laptop, on_phone, second)] == [False, False, False, True]
    assert store.is_host(other["code"], other["host_token"])  # other rooms are left alone
    with pytest.raises(Error) as no:
        store.reset_host(code, first)
    assert no.value.status == 401
    # From a device hosting through the account: the new key still goes when that sign-in does.
    on_phone = store.owner_host_key(code, sam, phone)
    third = store.reset_host(code, on_phone)
    assert [store.is_host(code, k) for k in (second, on_phone, third)] == [False, False, True]
    store.end_staff_sessions(token=phone)
    assert not store.is_host(code, third)
    assert store.is_host(code, store.owner_host_key(code, sam, laptop))  # the owner gets back in


def test_an_owner_key_stops_when_the_sign_in_provider_takes_host_access_away():
    store = Store()
    sam = store.oidc_user("https://login.example.com", "sam", "Sam", "host", "unused")
    room = store.create_room("Friday", owner_id=sam)
    key = store.owner_host_key(room["code"], sam, store.start_staff_session(sam))
    assert store.is_host(room["code"], key)
    with pytest.raises(Error) as no:
        store.oidc_user("https://login.example.com", "sam", "Sam", "none", "unused")
    assert no.value.status == 403
    assert not store.is_host(room["code"], key) and store.is_host(room["code"], room["host_token"])


def test_owner_keys_from_before_sign_ins_owned_them_are_dropped_on_upgrade(tmp_path):
    import sqlite3
    db = str(tmp_path / "kq.db")
    store = Store(db)
    room = store.create_room("Friday", owner_id=store.add_user("Sam", "host", "x"))
    store.db.close()
    old = sqlite3.connect(db)
    old.execute("DROP TABLE host_tokens")
    old.execute("CREATE TABLE host_tokens (token_hash TEXT PRIMARY KEY, "
                "room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE, created_at REAL NOT NULL)")
    old.execute("INSERT INTO host_tokens VALUES (?, 1, 1)", (hashlib.sha256(b"old key").hexdigest(),))
    old.commit()
    old.close()
    store = Store(db)
    assert store.db.execute("SELECT COUNT(*) FROM host_tokens").fetchone()[0] == 0
    assert not store.is_host(room["code"], "old key") and store.is_host(room["code"], room["host_token"])


def test_rooms_from_before_owners_upgrade_and_stay_valid(tmp_path):
    import sqlite3
    db = str(tmp_path / "kq.db")
    old = sqlite3.connect(db)
    old.execute("CREATE TABLE rooms (id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL, "
                "host_hash TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0, current_song_id INTEGER, "
                "last_singer_id INTEGER, created_at REAL NOT NULL, touched_at REAL)")
    old.execute("INSERT INTO rooms (code, name, host_hash, created_at) VALUES ('ABC234', 'Old party', 'x', 1)")
    old.commit()
    old.close()
    store = Store(db)
    assert store.state("ABC234")["name"] == "Old party" and store.state("ABC234")["touched_at"] == 1
    assert store.owned_rooms(store.add_user("Sam", "host", "x")) == []


def test_guest_accounts_from_before_room_accounts_upgrade(tmp_path):
    import sqlite3
    db = str(tmp_path / "kq.db")
    Store(db)
    old = sqlite3.connect(db)
    old.executescript("DROP INDEX guests_name; DROP TABLE guest_sessions; DROP TABLE guests; "
                      "CREATE TABLE guests (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, "
                      "password TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, seen_at REAL); "
                      "INSERT INTO guests (name, password, created_at) VALUES ('Alex', 'x', 1);")
    old.close()
    store = Store(db)
    assert store.guest(name="alex")["room_id"] is None
    crew = store.create_room("Crew", own_accounts=True)["code"]
    assert store.add_guest("Alex", "y", room_id=store.account_room(crew))  # the old UNIQUE is gone
    with pytest.raises(Error):
        store.add_guest("ALEX", "z")
    assert store.start_guest_session(store.guest(name="Alex")["id"])  # sessions still point at guests


def test_a_party_from_before_new_night_places_were_remembered_upgrades(tmp_path):
    import sqlite3
    db = str(tmp_path / "kq.db")
    store = Store(db)
    made = store.create_room("Friday")
    code, host = made["code"], made["host_token"]
    alex, sam, kim = join(store, code, "Alex"), join(store, code, "Sam"), join(store, code, "Kim")
    store.new_night(code, host)
    store.add_song(code, sam, "Hello", "Adele")
    last = store.add_song(code, kim, "Zombie", "The Cranberries")["id"]
    store.db.close()
    old = sqlite3.connect(db)  # as the version before left it, in the middle of a night
    columns = "id, room_id, name, token_hash, position, hidden, guest_id"
    old.executescript(
        "CREATE TABLE singers_old (id INTEGER PRIMARY KEY, room_id INTEGER NOT NULL REFERENCES rooms(id) ON DELETE CASCADE, "
        "name TEXT NOT NULL, token_hash TEXT NOT NULL, position INTEGER NOT NULL, hidden INTEGER NOT NULL DEFAULT 0, "
        "guest_id INTEGER REFERENCES guests(id) ON DELETE SET NULL, UNIQUE (room_id, name COLLATE NOCASE)); "
        f"INSERT INTO singers_old ({columns}) SELECT {columns} FROM singers; DROP TABLE singers; "
        "ALTER TABLE singers_old RENAME TO singers; DELETE FROM settings;")
    old.close()
    store = Store(db)
    order = lambda: [s["name"] for s in store.state(code)["rotation"]]
    assert order() == ["Alex", "Sam", "Kim"]
    dreams = store.add_song(code, sam, "Dreams", "Fleetwood Mac")["id"]
    assert dreams == last + 1
    assert order() == ["Alex", "Sam", "Kim"]  # already took their place tonight
    for song in store.me(code, sam)["songs"]:
        store.remove_song(code, sam, song["id"])
    store.add_song(code, sam, "Rosanna", "Toto")
    assert order() == ["Alex", "Sam", "Kim"]
    store.add_song(code, alex, "Africa", "Toto")
    assert order() == ["Sam", "Kim", "Alex"]  # their first tonight
    # Back on the older version for a while: it adds songs its own way, without noting the id.
    with store.db:
        theirs = store.db.execute("INSERT INTO songs (room_id, singer_id, title, artist, position, created_at) "
                                  "SELECT room_id, id, 'Hey', 'x', 9, 1 FROM singers WHERE name = 'Kim'").lastrowid
    store.db.close()
    assert Store(db).add_song(code, kim, "Linger", "The Cranberries")["id"] == theirs + 1
