import os
import stat
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from karaqueue.app import create_app
from karaqueue.downloads import QUEUE, Downloads, Saver, file_stem, find_ytdlp, search
from karaqueue.settings import Settings
from karaqueue.store import Error, Store

# Stands in for yt-dlp: "downloads" by writing the file named after -o, and answers searches.
FAKE = """#!{python}
import json, os, sys, time
args = sys.argv[1:]
# Tests hold a download "in flight" by making this file, and let it finish by deleting it.
while os.path.exists(os.environ.get("FAKE_HOLD", "/nonexistent")):
    time.sleep(0.05)
if os.environ.get("FAKE_LOG"):
    open(os.environ["FAKE_LOG"], "a").write(" ".join(args[-1:]) + "\\n")
if "-J" in args:
    print(json.dumps({{"entries": [
        {{"id": "dQw4w9WgXcQ", "title": "Africa (Karaoke)", "channel": "Sing King",
          "thumbnails": [{{"url": "https://i.ytimg.com/x.jpg"}}]}},
        {{"id": "not-an-id", "title": "junk"}}]}}))
elif os.environ.get("FAKE_FAIL"):
    sys.exit("ERROR: could not write /secret/server/path/file")
else:
    out = args[args.index("-o") + 1].replace("%(ext)s", "mp4").replace("%%", "%")
    data = b"v" * int(os.environ["FAKE_SIZE"]) if os.environ.get("FAKE_SIZE") else b"video"
    # Like yt-dlp: a video over --max-filesize is skipped, not an error.
    if ("--max-filesize" not in args or os.environ.get("FAKE_IGNORE_MAX")
            or len(data) <= int(args[args.index("--max-filesize") + 1])):
        open(out, "wb").write(data)
"""


def fake_ytdlp(tmp_path):
    path = tmp_path / "yt-dlp"
    path.write_text(FAKE.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def wait_for(check, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def test_youtube_songs_are_downloaded_and_played_from_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("KARAQUEUE_YTDLP", fake_ytdlp(tmp_path))
    client = TestClient(create_app(Store()))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code, host = room["code"], {"Authorization": "Bearer " + room["host_token"]}

    assert client.get("/api/config").json()["youtube_search"] is True  # no API key needed
    hits = client.get(f"/api/rooms/{code}/search?q=africa", headers=host).json()
    assert [h["video_id"] for h in hits] == ["dQw4w9WgXcQ"]

    alex = client.post(f"/api/rooms/{code}/singers", json={"name": "Alex"}).json()["token"]
    assert client.post(f"/api/rooms/{code}/songs", headers={"Authorization": "Bearer " + alex},
                       json={"title": "Africa", "artist": "Toto",
                             "video": "https://youtu.be/dQw4w9WgXcQ"}).status_code == 200
    assert wait_for(lambda: (tmp_path / "dl" / "dQw4w9WgXcQ.mp4").exists())
    client.post(f"/api/rooms/{code}/next", headers=host)
    playing = client.get(f"/api/rooms/{code}").json()["now_playing"]
    assert playing["file"].startswith("/downloads/dQw4w9WgXcQ?room=" + code + "&until=")
    assert client.get(playing["file"]).content == b"video"
    assert client.get("/downloads/dQw4w9WgXcQ").status_code == 403
    assert client.get(client.app.state.song_link("downloads", "../yt-dlp", code)).status_code == 404


def test_finds_ytdlp_next_to_its_own_python_when_it_isnt_on_the_path(tmp_path, monkeypatch):
    beside = fake_ytdlp(tmp_path)  # like .venv/bin/yt-dlp, with the environment not activated
    on_path = tmp_path / "on-path"
    on_path.mkdir()
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    monkeypatch.setenv("PATH", str(on_path))
    monkeypatch.delenv("KARAQUEUE_YTDLP", raising=False)
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    assert find_ytdlp("yt-dlp") == beside
    assert find_ytdlp("my-yt-dlp") == "my-yt-dlp"  # a command someone chose is used as it is
    client = TestClient(create_app(Store()))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    hits = client.get(f"/api/rooms/{room['code']}/search?q=africa",
                      headers={"Authorization": "Bearer " + room["host_token"]}).json()
    assert [h["video_id"] for h in hits] == ["dQw4w9WgXcQ"]

    fake_ytdlp(on_path)
    assert find_ytdlp("yt-dlp") == "yt-dlp"  # the PATH comes first


def test_a_failed_search_says_why_in_the_log(caplog):
    with pytest.raises(Error, match="Search isn't working"):
        search("no-such-yt-dlp", "africa")
    assert "no-such-yt-dlp" in caplog.text


def test_screen_waits_for_the_file_and_never_gets_the_embed_while_downloading(tmp_path, monkeypatch):
    hold = tmp_path / "hold"
    hold.touch()
    monkeypatch.setenv("FAKE_HOLD", str(hold))
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("KARAQUEUE_YTDLP", fake_ytdlp(tmp_path))
    store = Store()
    client = TestClient(create_app(store))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code, host = room["code"], {"Authorization": "Bearer " + room["host_token"]}
    alex = client.post(f"/api/rooms/{code}/singers", json={"name": "Alex"}).json()
    # Queued straight into the store, as if downloads were off back then: the room's state still fetches it.
    store.add_song(code, room["host_token"], "Africa", "Toto", alex["singer_id"], "dQw4w9WgXcQ")
    store.add_song(code, room["host_token"], "Rosanna", "Toto", alex["singer_id"], "aaaaaaaaaaa")
    client.post(f"/api/rooms/{code}/next", headers=host)

    playing = client.get(f"/api/rooms/{code}").json()["now_playing"]
    assert playing["download"] == "pending" and "file" not in playing
    hold.unlink()
    assert wait_for(lambda: "file" in client.get(f"/api/rooms/{code}").json()["now_playing"])
    assert wait_for(lambda: (tmp_path / "dl" / "aaaaaaaaaaa.mp4").exists())  # the next one came along too


def test_searches_are_remembered_and_new_downloads_are_capped_per_room(tmp_path, monkeypatch):
    calls = tmp_path / "calls"
    monkeypatch.setenv("FAKE_LOG", str(calls))
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("KARAQUEUE_YTDLP", fake_ytdlp(tmp_path))
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_PER_HOUR", "2")
    client = TestClient(create_app(Store()))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code, host = room["code"], {"Authorization": "Bearer " + room["host_token"]}

    first = client.get(f"/api/rooms/{code}/search?q=Africa", headers=host).json()
    assert client.get(f"/api/rooms/{code}/search?q=%20africa%20", headers=host).json() == first
    assert calls.read_text().count("ytsearch") == 1

    me = client.post(f"/api/rooms/{code}/singers", json={"name": "Alex"}).json()
    add = lambda video: client.post(f"/api/rooms/{code}/songs", headers=host, json={
        "title": "Africa", "artist": "Toto", "video": video, "singer_id": me["singer_id"]}).status_code
    assert add("dQw4w9WgXcQ") == 200 and add("aaaaaaaaaaa") == 200
    assert add("bbbbbbbbbbb") == 200  # past the cap it still goes in the queue...
    assert wait_for(lambda: (tmp_path / "dl" / "dQw4w9WgXcQ.mp4").exists())
    assert wait_for(lambda: (tmp_path / "dl" / "aaaaaaaaaaa.mp4").exists())
    assert "bbbbbbbbbbb" not in calls.read_text()  # ...but doesn't download yet
    assert add("dQw4w9WgXcQ") == 200  # already on the server, so it doesn't count
    other = client.post("/api/rooms", json={"name": "Saturday"}).json()
    sam = client.post(f"/api/rooms/{other['code']}/singers", json={"name": "Sam"}).json()
    assert client.post(f"/api/rooms/{other['code']}/songs", headers={"Authorization": "Bearer " + sam["token"]},
                       json={"title": "x", "artist": "y", "video": "bbbbbbbbbbb"}).status_code == 200


def test_a_failed_download_tells_the_screen(tmp_path, monkeypatch):
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("KARAQUEUE_YTDLP", "/bin/false")
    client = TestClient(create_app(Store()))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code, host = room["code"], {"Authorization": "Bearer " + room["host_token"]}
    client.post(f"/api/rooms/{code}/singers", json={"name": "Alex"})
    client.post(f"/api/rooms/{code}/songs", headers=host,
                json={"title": "Africa", "artist": "Toto", "video": "dQw4w9WgXcQ", "singer_id": 1})
    client.post(f"/api/rooms/{code}/next", headers=host)
    assert wait_for(lambda: client.get(f"/api/rooms/{code}").json()["now_playing"]["download"] == "failed")


def test_downloads_start_in_priority_order_and_a_waiting_song_can_move_up(tmp_path, monkeypatch):
    hold, calls = tmp_path / "hold", tmp_path / "calls"
    hold.write_text("")
    monkeypatch.setenv("FAKE_HOLD", str(hold))
    monkeypatch.setenv("FAKE_LOG", str(calls))
    downloads = Downloads(str(tmp_path / "dl"), command=fake_ytdlp(tmp_path), workers=1)
    downloads.fetch("aaaaaaaaaaa", 5)  # starts at once and holds the only worker
    assert wait_for(lambda: calls.exists() or downloads.rank == {})
    for video, priority in (("bbbbbbbbbbb", 3), ("ccccccccccc", 2), ("ddddddddddd", 4)):
        downloads.fetch(video, priority)
    downloads.fetch("ddddddddddd", 1)  # the singer ahead of it left: it is up next now
    hold.unlink()
    assert wait_for(lambda: len(list((tmp_path / "dl").glob("*.mp4"))) == 4)
    order = [line.rsplit("=", 1)[-1] for line in calls.read_text().split()]
    assert order == ["aaaaaaaaaaa", "ddddddddddd", "ccccccccccc", "bbbbbbbbbbb"]
    downloads.close()


def test_songs_added_through_the_api_download_in_singing_order_not_arrival_order(tmp_path, monkeypatch):
    hold, calls = tmp_path / "hold", tmp_path / "calls"
    hold.write_text("")
    monkeypatch.setenv("FAKE_HOLD", str(hold))
    monkeypatch.setenv("FAKE_LOG", str(calls))
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("KARAQUEUE_YTDLP", fake_ytdlp(tmp_path))
    monkeypatch.setattr("karaqueue.app.Downloads", lambda *a: Downloads(*a, workers=1))
    client = TestClient(create_app(Store()))
    code = client.post("/api/rooms", json={"name": "Friday"}).json()["code"]
    tokens = [client.post(f"/api/rooms/{code}/singers", json={"name": f"Singer {n}"}).json()["token"]
              for n in range(1, 7)]
    videos = {n: chr(96 + n) * 11 for n in range(1, 7)}

    def add(n):
        r = client.post(f"/api/rooms/{code}/songs", headers={"Authorization": "Bearer " + tokens[n - 1]},
                        json={"title": f"Song {n}", "artist": "x", "video": videos[n]})
        assert r.status_code == 200

    add(1)  # holds the only worker
    for n in (6, 4, 2):  # arrives 6th, 4th, 2nd singer: each lands at its true place, the rest slide back
        add(n)
    hold.unlink()
    assert wait_for(lambda: len(list((tmp_path / "dl").glob("*.mp4"))) == 4)
    order = [line.rsplit("=", 1)[-1] for line in calls.read_text().split()]
    assert order == [videos[n] for n in (1, 2, 4, 6)]


def test_cache_drops_the_least_recently_played(tmp_path):
    downloads = Downloads(str(tmp_path), max_bytes=10)
    for i, name in enumerate(["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"]):
        path = tmp_path / (name + ".mp4")
        path.write_bytes(b"12345")
        path.touch()
        time.sleep(0.01)
    downloads.touch(tmp_path / "aaaaaaaaaaa.mp4")  # played just now
    downloads._trim()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["aaaaaaaaaaa.mp4", "ccccccccccc.mp4"]


def test_queueing_a_downloaded_song_keeps_it_from_being_trimmed_before_its_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("KARAQUEUE_YTDLP", "/bin/false")
    made = []
    monkeypatch.setattr("karaqueue.app.Downloads", lambda *a: made.append(Downloads(*a)) or made[-1])
    client = TestClient(create_app(Store()))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code, host = room["code"], {"Authorization": "Bearer " + room["host_token"]}
    singer = client.post(f"/api/rooms/{code}/singers", json={"name": "Alex"}).json()["singer_id"]
    client.get("/api/config")  # sets up the downloads folder
    for video, age in (("queuedsong1", 900), ("nobodywants", 500)):
        path = tmp_path / "dl" / (video + ".mp4")
        path.write_bytes(b"12345")
        os.utime(path, (time.time() - age, time.time() - age))
    assert client.post(f"/api/rooms/{code}/songs", headers=host, json={
        "title": "Africa", "artist": "Toto", "video": "queuedsong1", "singer_id": singer}).status_code == 200
    (tmp_path / "dl" / "newdownload.mp4").write_bytes(b"12345")
    made[-1].max_bytes = 10
    made[-1]._trim()
    assert sorted(p.name for p in (tmp_path / "dl").glob("*.mp4")) == ["newdownload.mp4", "queuedsong1.mp4"]


def test_songs_saved_from_youtube_join_the_library_for_good(tmp_path, monkeypatch):
    songs = tmp_path / "songs"
    songs.mkdir()
    monkeypatch.setenv("KARAQUEUE_MEDIA_DIR", str(songs))
    monkeypatch.setenv("KARAQUEUE_YTDLP", fake_ytdlp(tmp_path))
    monkeypatch.setenv("KARAQUEUE_ADMIN_PASSWORD", "correct horse")
    client = TestClient(create_app(Store()))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code, host = room["code"], {"Authorization": "Bearer " + room["host_token"]}
    admin = {"Authorization": "Bearer " + client.post("/api/admin/login", json={"password": "correct horse"}).json()["token"]}
    # No downloads folder, but yt-dlp and a library: search and saving both work.
    assert client.get("/api/config").json()["saving"] is True
    assert client.get("/api/admin/youtube?q=africa", headers=admin).json()[0]["video_id"] == "dQw4w9WgXcQ"

    # A host saves one: it lands in a YouTube folder in the library, named so the library reads it right.
    job = client.post(f"/api/rooms/{code}/saves", headers=host,
                      json={"video": "https://youtu.be/dQw4w9WgXcQ", "title": "Africa", "artist": "To/to"}).json()
    assert job["state"] in ("waiting", "saving", "saved")
    saved = songs / "YouTube" / "To to - Africa [dQw4w9WgXcQ].mp4"
    assert wait_for(lambda: saved.exists())
    assert wait_for(lambda: client.get(f"/api/rooms/{code}/saves", headers=host).json()[0]["state"] == "saved")
    hits = client.get(f"/api/rooms/{code}/library?q=africa", headers=host).json()
    assert hits == [{"id": "YouTube/To to - Africa [dQw4w9WgXcQ].mp4", "title": "Africa", "artist": "To to"}]
    assert not list((songs / "YouTube" / ".saving").iterdir())  # nothing half-done left behind
    # Saving it again is a no-op, and the admin sees every room's saves.
    assert client.post("/api/admin/saves", headers=admin, json={"video": "dQw4w9WgXcQ", "title": "Africa"}).json()["state"] == "saved"
    assert [j["video_id"] for j in client.get("/api/admin/saves", headers=admin).json()] == ["dQw4w9WgXcQ"]

    # Guests can't save, links have to be YouTube, songs need a title.
    alex = {"Authorization": "Bearer " + client.post(f"/api/rooms/{code}/singers", json={"name": "Alex"}).json()["token"]}
    assert client.post(f"/api/rooms/{code}/saves", headers=alex, json={"video": "dQw4w9WgXcQ", "title": "x"}).status_code == 403
    assert client.post("/api/admin/saves", headers=admin, json={"video": "https://example.com/x", "title": "x"}).status_code == 400
    assert client.post("/api/admin/saves", headers=admin, json={"video": "aaaaaaaaaaa", "title": "  "}).status_code == 400
    assert client.post("/api/admin/saves", headers=host, json={"video": "aaaaaaaaaaa", "title": "x"}).status_code == 401

    # Admins only: hosts are turned away, the admin page still saves.
    assert client.put("/api/admin/settings/who_saves", headers=admin, json={"value": "admins"}).status_code == 200
    assert client.get("/api/config").json()["saving"] is False
    assert client.post(f"/api/rooms/{code}/saves", headers=host, json={"video": "aaaaaaaaaaa", "title": "x"}).status_code == 403


def test_saving_isnt_offered_when_the_folder_is_read_only(tmp_path, monkeypatch):
    songs = tmp_path / "songs"
    songs.mkdir()
    monkeypatch.setenv("KARAQUEUE_MEDIA_DIR", str(songs))
    monkeypatch.setenv("KARAQUEUE_YTDLP", fake_ytdlp(tmp_path))
    monkeypatch.setenv("KARAQUEUE_ADMIN_PASSWORD", "correct horse")
    monkeypatch.setenv("KARAQUEUE_ALLOWED_FOLDERS", str(tmp_path))
    # Like a :ro mount. Not chmod, which doesn't stop root, and CI runs the tests as root.
    access = os.access
    monkeypatch.setattr(os, "access", lambda path, mode, **kw: not (mode & os.W_OK and str(path).startswith(str(songs)))
                        and access(path, mode, **kw))
    client = TestClient(create_app(Store()))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code, host = room["code"], {"Authorization": "Bearer " + room["host_token"]}
    admin = {"Authorization": "Bearer " + client.post("/api/admin/login", json={"password": "correct horse"}).json()["token"]}
    config = client.get("/api/config").json()
    assert config["saving"] is False and config["youtube_search"] is True  # search only needs yt-dlp
    assert client.get("/api/admin/library", headers=admin).json()["saving"] is False
    res = client.post(f"/api/rooms/{code}/saves", headers=host, json={"video": "dQw4w9WgXcQ", "title": "Africa"})
    assert res.status_code == 409 and "read-only" in res.json()["detail"]
    assert not (songs / "YouTube").exists()

    # A folder of its own that can be written to turns it on.
    assert client.put("/api/admin/settings/save_dir", headers=admin, json={"value": str(tmp_path / "saved")}).status_code == 200
    assert client.get("/api/config").json()["saving"] is True
    assert client.get("/api/admin/library", headers=admin).json()["saving"] is True


def test_a_separate_save_folder_is_part_of_the_library(tmp_path, monkeypatch):
    monkeypatch.setenv("KARAQUEUE_SAVE_DIR", str(tmp_path / "saved"))
    monkeypatch.setenv("KARAQUEUE_YTDLP", fake_ytdlp(tmp_path))
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("KARAQUEUE_SAVES_PER_HOUR", "1")
    log = tmp_path / "calls"
    monkeypatch.setenv("FAKE_LOG", str(log))
    client = TestClient(create_app(Store()))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code, host = room["code"], {"Authorization": "Bearer " + room["host_token"]}
    # Already in the downloads folder: copied over, not downloaded again.
    (tmp_path / "dl").mkdir()
    (tmp_path / "dl" / "dQw4w9WgXcQ.mp4").write_bytes(b"cached")
    client.post(f"/api/rooms/{code}/saves", headers=host, json={"video": "dQw4w9WgXcQ", "title": "Africa (Karaoke)"})
    saved = tmp_path / "saved" / "Africa (Karaoke) [dQw4w9WgXcQ].mp4"
    assert wait_for(lambda: saved.exists())
    assert saved.read_bytes() == b"cached" and not log.exists()
    assert client.get("/api/config").json()["library"] is True
    assert client.get(f"/api/rooms/{code}/library?q=africa", headers=host).json()[0]["title"] == "Africa"
    # Saves have their own, smaller count per room an hour.
    assert client.post(f"/api/rooms/{code}/saves", headers=host, json={"video": "aaaaaaaaaaa", "title": "x"}).status_code == 429


def test_hostile_titles_make_safe_short_names():
    for title in ("..", "../../etc/passwd", "a/b\\c", "‮evil.exe", "   "):
        stem = file_stem("dQw4w9WgXcQ", title, "..")
        assert "/" not in stem and "\\" not in stem and "‮" not in stem and not stem.startswith(".")
    long = file_stem("dQw4w9WgXcQ", "日本語のとても長い曲名" * 20, "歌手" * 50)
    assert len((long + ".webm").encode()) <= 255 and long.endswith(" [dQw4w9WgXcQ]")
    long.encode().decode()  # cut on a character boundary


def test_a_title_naming_another_video_doesnt_count_as_that_video_saved(tmp_path):
    (tmp_path / "x [AAAAAAAAAAA]. y [BBBBBBBBBBB].mp4").write_bytes(b"v")
    assert Saver.saved(tmp_path, "AAAAAAAAAAA") is None
    assert Saver.saved(tmp_path, "BBBBBBBBBBB").name == "x [AAAAAAAAAAA]. y [BBBBBBBBBBB].mp4"


def save_and_wait(saver, folder, video="dQw4w9WgXcQ"):
    saver.save(folder, video, "Africa")
    assert wait_for(lambda: saver.jobs[video]["state"] in ("saved", "failed"))
    return saver.jobs[video]


def test_saves_stop_at_the_size_cap_the_disk_floor_and_a_full_queue(tmp_path, monkeypatch):
    folder = tmp_path / "100% songs"  # a % in the folder can't confuse yt-dlp's -o template
    folder.mkdir()
    ytdlp = fake_ytdlp(tmp_path)
    assert save_and_wait(Saver(ytdlp), folder)["state"] == "saved"
    assert (folder / "Africa [dQw4w9WgXcQ].mp4").exists()

    monkeypatch.setenv("FAKE_SIZE", str(2 * 1024 ** 2))
    job = save_and_wait(Saver(ytdlp, max_bytes=1024 ** 2), folder, "aaaaaaaaaaa")
    assert job["state"] == "failed" and "under 1 MB" in job["error"]
    # Checked again after the download, in case yt-dlp let a big one through anyway.
    monkeypatch.setenv("FAKE_IGNORE_MAX", "1")
    job = save_and_wait(Saver(ytdlp, max_bytes=1024 ** 2), folder, "aaaaaaaaaab")
    assert job["state"] == "failed" and "bigger than 1 MB" in job["error"]
    # And a copy already in the downloads folder is checked before it's copied.
    big = tmp_path / "big.mp4"
    big.write_bytes(b"v" * 2 * 1024 ** 2)
    saver = Saver(ytdlp, max_bytes=1024 ** 2)
    saver.save(folder, "aaaaaaaaaac", "Africa", cached=big)
    assert wait_for(lambda: saver.jobs["aaaaaaaaaac"]["state"] == "failed")
    assert "bigger than 1 MB" in saver.jobs["aaaaaaaaaac"]["error"]
    monkeypatch.delenv("FAKE_SIZE")
    monkeypatch.delenv("FAKE_IGNORE_MAX")
    job = save_and_wait(Saver(ytdlp, keep_free=10 ** 18), folder, "bbbbbbbbbbb")
    assert job["state"] == "failed" and "disk is nearly full" in job["error"]
    # The download itself can fill the disk: plenty of room before, too little after.
    free = iter([10 ** 12, 0])
    with monkeypatch.context() as m:
        m.setattr("karaqueue.downloads.shutil.disk_usage", lambda path: SimpleNamespace(free=next(free, 0)))
        job = save_and_wait(Saver(ytdlp), folder, "bbbbbbbbbbc")
    assert job["state"] == "failed" and "disk is nearly full" in job["error"]
    assert not list(folder.glob("*bbbbbbbbbbc*"))

    # A failed download leaves nothing half-done, and doesn't tell a host the server's paths.
    monkeypatch.setenv("FAKE_FAIL", "1")
    job = save_and_wait(Saver(ytdlp), folder, "ccccccccccc")
    assert job["state"] == "failed" and "/secret" not in job["error"]
    monkeypatch.delenv("FAKE_FAIL")
    assert list((folder / ".saving").iterdir()) == []

    hold = tmp_path / "hold"
    hold.touch()
    monkeypatch.setenv("FAKE_HOLD", str(hold))
    saver = Saver(ytdlp)
    try:
        ids = [f"q{n:010d}" for n in range(QUEUE + 1)]
        saver.save(folder, ids[0], "x")
        # Until the first one starts saving it still counts as waiting, so let it start first.
        assert wait_for(lambda: saver.jobs[ids[0]]["state"] == "saving")
        for video in ids[1:]:
            saver.save(folder, video, "x")
        with pytest.raises(Error) as caught:
            saver.save(folder, "zzzzzzzzzzz", "x")
        assert caught.value.status == 429
        assert saver.save(folder, ids[5], "x")["state"] == "waiting"  # one already waiting is fine
    finally:
        hold.unlink()


def test_save_folders_must_be_one_full_allowed_path(tmp_path, monkeypatch):
    monkeypatch.setenv("KARAQUEUE_ALLOWED_FOLDERS", str(tmp_path))
    cfg = Settings(Store())
    for bad, status in ((":" + str(tmp_path), 400), (str(tmp_path) + ":" + str(tmp_path), 400), (":", 400),
                        ("relative/dir", 400), ("/etc", 403)):
        for key in ("save_dir", "downloads_dir", "recordings_dir"):
            with pytest.raises(Error) as caught:
                cfg.set(key, bad)
            assert caught.value.status == status, (key, bad)
    cfg.set("save_dir", " " + str(tmp_path / "saved") + " ")
    assert cfg.get("save_dir") == str(tmp_path / "saved") and (tmp_path / "saved").is_dir()


def test_a_full_queue_doesnt_use_up_a_rooms_saves_and_saves_never_show_another_room(tmp_path, monkeypatch):
    songs = tmp_path / "songs"
    songs.mkdir()
    monkeypatch.setenv("KARAQUEUE_MEDIA_DIR", str(songs))
    monkeypatch.setenv("KARAQUEUE_YTDLP", fake_ytdlp(tmp_path))
    monkeypatch.setenv("KARAQUEUE_ADMIN_PASSWORD", "correct horse")
    monkeypatch.setenv("KARAQUEUE_SAVES_PER_HOUR", "1")
    hold = tmp_path / "hold"
    hold.touch()
    monkeypatch.setenv("FAKE_HOLD", str(hold))
    client = TestClient(create_app(Store()))
    admin = {"Authorization": "Bearer " + client.post("/api/admin/login", json={"password": "correct horse"}).json()["token"]}
    rooms = [client.post("/api/rooms", json={"name": n}).json() for n in ("One", "Two")]
    (one, one_host), (two, two_host) = [(r["code"], {"Authorization": "Bearer " + r["host_token"]}) for r in rooms]
    try:
        # Room one starts a save; room two asking for the same video doesn't learn room one's code.
        assert client.post(f"/api/rooms/{one}/saves", headers=one_host, json={"video": "dQw4w9WgXcQ", "title": "x"}).status_code == 200
        same = client.post(f"/api/rooms/{two}/saves", headers=two_host, json={"video": "dQw4w9WgXcQ", "title": "x"}).json()
        assert "room" not in same and one not in str(same)
        assert wait_for(lambda: client.get("/api/admin/saves", headers=admin).json()[0]["state"] == "saving")
        # Admins aren't held to the hourly limit: they fill the queue.
        for n in range(QUEUE):
            assert client.post("/api/admin/saves", headers=admin, json={"video": f"q{n:010d}", "title": "x"}).status_code == 200
        # A full queue turns room two away without using its one save this hour.
        assert client.post(f"/api/rooms/{two}/saves", headers=two_host, json={"video": "aaaaaaaaaaa", "title": "x"}).status_code == 429
    finally:
        hold.unlink()
    assert wait_for(lambda: all(j["state"] == "saved" for j in client.get("/api/admin/saves", headers=admin).json()), 30)
    assert client.post(f"/api/rooms/{two}/saves", headers=two_host, json={"video": "aaaaaaaaaaa", "title": "x"}).status_code == 200
    assert client.post(f"/api/rooms/{two}/saves", headers=two_host, json={"video": "bbbbbbbbbbb", "title": "x"}).status_code == 429
    # A title with a lone surrogate (hand-made JSON) saves instead of crashing.
    res = client.post("/api/admin/saves", headers={**admin, "Content-Type": "application/json"},
                      content='{"video": "ccccccccccc", "title": "Afr\\ud800ica"}')
    assert res.status_code == 200 and res.json()["title"] == "Africa"


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are a POSIX thing")
def test_a_stuck_download_ends_with_its_helpers_and_leftovers_get_swept(tmp_path):
    import os
    import subprocess

    from karaqueue.downloads import HALF_DONE, run, sweep
    pid_file = tmp_path / "child.pid"
    # Like yt-dlp waiting on the ffmpeg it started to merge video and sound.
    script = f"sleep 30 & echo $! > {pid_file}; wait"
    with pytest.raises(subprocess.TimeoutExpired):
        run(["sh", "-c", script], timeout=1)
    child = int(pid_file.read_text())

    def gone():
        try:
            return "Z" in open(f"/proc/{child}/stat").read().split()[2]
        except (FileNotFoundError, ProcessLookupError):  # reaped, maybe between open and read
            return True
    assert wait_for(gone)

    old, new = time.time() - 7200, time.time()
    for name, when in (("abcdefghijk.mp4.part", old), ("abcdefghijk.f137.mp4", old), ("bcdefghijkl.mp4.part", new),
                       ("cdefghijklm.mp4", old)):
        (tmp_path / name).write_bytes(b"x")
        os.utime(tmp_path / name, (when, when))
    sweep(tmp_path, HALF_DONE)
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix != ".pid") == ["bcdefghijkl.mp4.part", "cdefghijklm.mp4"]


def _rank_client(tmp_path, monkeypatch):
    hold = tmp_path / "hold"
    hold.write_text("")
    monkeypatch.setenv("FAKE_HOLD", str(hold))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "calls"))
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("KARAQUEUE_YTDLP", fake_ytdlp(tmp_path))
    made = []
    monkeypatch.setattr("karaqueue.app.Downloads", lambda *a: made.append(Downloads(*a, workers=1)) or made[-1])
    client = TestClient(create_app(Store()))
    room = client.post("/api/rooms", json={"name": "Friday"}).json()
    code = room["code"]
    client.host = {"Authorization": "Bearer " + room["host_token"]}

    def add(video, n):
        tok = client.post(f"/api/rooms/{code}/singers", json={"name": f"Singer {n}"}).json()["token"]
        r = client.post(f"/api/rooms/{code}/songs", headers={"Authorization": "Bearer " + tok},
                        json={"title": f"Song {n}", "artist": "x", "video": video})
        assert r.status_code == 200
    return client, code, hold, add, made


def test_a_video_queued_twice_downloads_at_its_first_place(tmp_path, monkeypatch):
    client, code, hold, add, made = _rank_client(tmp_path, monkeypatch)
    a, b, c, d = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd"
    add(a, 1)  # holds the only worker
    add(d, 2)
    add(b, 3)  # repeated video: 3rd place and again 6th
    add(c, 4)
    add(c, 5)
    add(d, 6)
    for _ in range(3):  # polls must not flip priorities
        client.get(f"/api/rooms/{code}")
    hold.unlink()
    assert wait_for(lambda: len(list((tmp_path / "dl").glob("*.mp4"))) == 4)
    order = [line.rsplit("=", 1)[-1] for line in (tmp_path / "calls").read_text().split()]
    assert order == [a, d, b, c]


def test_the_playing_video_keeps_priority_zero_and_polls_do_not_grow_the_heap(tmp_path, monkeypatch):
    client, code, hold, add, made = _rank_client(tmp_path, monkeypatch)
    z, x, y = "zzzzzzzzzzz", "xxxxxxxxxxx", "yyyyyyyyyyy"
    add(z, 1)  # starts at once and holds the only worker
    add(x, 2)
    add(y, 3)
    add(x, 4)  # the video that is about to play, queued again later
    dl = made[0]
    assert dl.rank[x] == 2 and dl.rank[y] == 3  # z is queued first and already started
    client.post(f"/api/rooms/{code}/next", headers=client.host)  # z is on now
    assert client.get(f"/api/rooms/{code}").json()["now_playing"]["video_id"] == z
    assert dl.rank[x] == 1 and dl.rank[y] == 2  # x's later place (3rd) doesn't win
    client.post(f"/api/rooms/{code}/next", headers=client.host)  # x is on now, and queued again 2nd
    client.get(f"/api/rooms/{code}")
    assert dl.rank.get(x, 0) == 0  # never pushed back by its later place
    size = len(dl.waiting)
    for _ in range(5):
        client.get(f"/api/rooms/{code}")
    assert len(dl.waiting) == size  # polls change nothing
    assert dl.rank.get(x, 0) == 0
    hold.unlink()


# A yt-dlp that starts a file, then does what FAKE_THEN says. It never honors --max-filesize, like
# the real one when YouTube doesn't say how big a video is.
MESSY = """#!{python}
import os, sys, time
args = sys.argv[1:]
then = os.environ["FAKE_THEN"]
if then == "live" and "!is_live" in args:
    sys.exit(0)  # skipped without a word, like yt-dlp
out = args[args.index("-o") + 1].replace("%%", "%")
part = open(out.replace("%(ext)s", "f137.mp4.part"), "wb")
part.write(b"v" * 1000)
part.flush()
open(os.environ["FAKE_STARTED"], "w").close()
if then == "fail":
    sys.exit("ERROR: gave up")
if then == "merge":  # the halves and the merged file are all there for a moment
    for name in ("f251.webm", "temp.mp4", "mp4"):
        open(out.replace("%(ext)s", name), "wb").write(b"v" * 600)
    time.sleep(1)
    sys.exit(0)
if then == "big":  # comes out whole, before anyone looks
    open(out.replace("%(ext)s", "mp4"), "wb").write(b"v" * 5000)
    sys.exit(0)
end = time.time() + 30
while time.time() < end:  # "grow", "live" and "stall"
    if then != "stall":
        part.write(b"v" * 1000)
        part.flush()
    time.sleep(0.02)
"""


def messy(tmp_path, monkeypatch, then, **limits):
    """A downloader using MESSY, its folder, and the file that shows up once yt-dlp is under way."""
    path = tmp_path / "messy-yt-dlp"
    path.write_text(MESSY.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FAKE_THEN", then)
    monkeypatch.setenv("FAKE_STARTED", str(tmp_path / "started"))
    monkeypatch.setattr("karaqueue.downloads.LOOK_EVERY", 0.05, raising=False)
    folder = tmp_path / "100% dl"  # a % in the folder can't confuse yt-dlp's -o template
    return Downloads(str(folder), command=str(path), **limits), folder, tmp_path / "started"


def left_in(folder):
    return sorted(p.name for p in folder.rglob("*") if p.is_file())


def fetch_and_fail(downloads, folder, video="dQw4w9WgXcQ"):
    downloads.fetch(video)
    assert wait_for(lambda: downloads.status(video) != "pending", 10)
    assert downloads.status(video) == "failed"
    assert left_in(folder) == []


@pytest.mark.parametrize("then", ["grow", "big"])
def test_an_oversized_download_is_stopped_and_deleted(tmp_path, monkeypatch, caplog, then):
    downloads, folder, started = messy(tmp_path, monkeypatch, then, song_bytes=3000)
    fetch_and_fail(downloads, folder)
    assert started.exists() and "it's bigger than" in caplog.text


def test_the_size_cap_counts_a_song_once_while_its_halves_merge(tmp_path, monkeypatch):
    # 1600 bytes of halves, plus the merged copy: 2800 on disk, but not a 2800 byte song.
    downloads, folder, _ = messy(tmp_path, monkeypatch, "merge", song_bytes=2000)
    downloads.fetch("dQw4w9WgXcQ")
    assert wait_for(lambda: downloads.status("dQw4w9WgXcQ") != "pending", 10)
    assert downloads.status("dQw4w9WgXcQ") == "ready" and left_in(folder) == ["dQw4w9WgXcQ.mp4"]


def test_a_failed_download_leaves_nothing_behind(tmp_path, monkeypatch):
    downloads, folder, started = messy(tmp_path, monkeypatch, "fail")
    folder.joinpath("aaaaaaaaaaa.mp4").write_bytes(b"another song")
    downloads.fetch("dQw4w9WgXcQ")
    assert wait_for(lambda: downloads.status("dQw4w9WgXcQ") == "failed")
    assert started.exists() and left_in(folder) == ["aaaaaaaaaaa.mp4"]


def test_a_download_that_times_out_leaves_nothing_behind(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("karaqueue.downloads.GIVE_UP", 1)
    downloads, folder, started = messy(tmp_path, monkeypatch, "stall")
    fetch_and_fail(downloads, folder)
    assert started.exists() and "timed out after 1 seconds" in caplog.text


def test_live_streams_are_not_downloaded(tmp_path, monkeypatch):
    downloads, folder, started = messy(tmp_path, monkeypatch, "live")
    fetch_and_fail(downloads, folder)
    assert not started.exists()


def test_downloads_leave_the_disk_its_last_gigabyte(tmp_path, monkeypatch, caplog):
    free = {"before": 0, "after": 0}
    started = tmp_path / "started"
    monkeypatch.setattr("karaqueue.downloads.shutil.disk_usage",
                        lambda path: SimpleNamespace(free=free["after" if started.exists() else "before"]))
    downloads, folder, _ = messy(tmp_path, monkeypatch, "big")
    free["before"] = 1024 ** 3 - 1
    fetch_and_fail(downloads, folder)
    assert not started.exists() and "disk is nearly full" in caplog.text  # never even started
    # Room before, too little once it's down.
    caplog.clear()
    free["before"] = 1024 ** 3
    fetch_and_fail(downloads, folder, "aaaaaaaaaaa")
    assert started.exists() and "disk is nearly full" in caplog.text
    # And one that fills the disk while it runs is stopped, not left to finish.
    started.unlink()
    caplog.clear()
    monkeypatch.setenv("FAKE_THEN", "stall")
    fetch_and_fail(downloads, folder, "bbbbbbbbbbb")
    assert started.exists() and "disk is nearly full" in caplog.text


def test_clearing_downloads_removes_idle_leftovers_but_not_a_running_download(tmp_path, monkeypatch):
    first, folder, started = messy(tmp_path, monkeypatch, "stall")
    first.fetch("dQw4w9WgXcQ")
    assert wait_for(started.exists)
    # A settings change replaced the downloader while that song was still coming down.
    downloads = Downloads(str(folder))
    stopped = folder / ".downloading" / "aaaaaaaaaaa-0badcafe"
    stopped.mkdir(parents=True)
    (stopped / "aaaaaaaaaaa.mp4.part").write_bytes(b"12345")
    # Older versions left these right in the folder.
    for name in ("bbbbbbbbbbb.mp4.part", "bbbbbbbbbbb.f251-1.webm", "bbbbbbbbbbb.temp.mp4",
                 "bbbbbbbbbbb.f137.mp4.part-Frag3", "bbbbbbbbbbb.f137.mp4.ytdl", "ccccccccccc.mp4", "notes.txt"):
        (folder / name).write_bytes(b"12345")
    assert downloads.usage()["bytes"] == 1000 + 7 * 5  # leftovers count, someone else's notes don't
    downloads.clear()
    assert left_in(folder) == ["dQw4w9WgXcQ.f137.mp4.part", "notes.txt"]
    assert not stopped.exists()
    first.close()


def test_the_biggest_download_is_a_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("KARAQUEUE_DOWNLOADS_SONG_MB", "7")
    made = []
    monkeypatch.setattr("karaqueue.app.Downloads", lambda *a: made.append(Downloads(*a)) or made[-1])
    TestClient(create_app(Store())).get("/api/config")
    assert made[0].song_bytes == 7 * 1024 ** 2 and made[0].keep_free == 1024 ** 3
    # A song bigger than the whole folder would only be trimmed and fetched again, over and over.
    assert Downloads(str(tmp_path / "small"), max_bytes=1000).song_bytes == 1000
