import hashlib
import importlib.util
import io
import json
import os
import socket
import sys
import zipfile
from pathlib import Path

import pytest

from karaqueue import app as app_module
from karaqueue import desktop
from karaqueue.app import create_app
from karaqueue.store import Store


def test_the_data_folder_is_the_usual_one_on_each_system(tmp_path):
    home = tmp_path
    assert desktop.data_dir("win32", {"APPDATA": r"C:\Users\Sam\AppData\Roaming"}, home) == Path(r"C:\Users\Sam\AppData\Roaming") / "KaraQueue"
    assert desktop.data_dir("darwin", {}, home) == home / "Library" / "Application Support" / "KaraQueue"
    assert desktop.data_dir("linux", {}, home) == home / ".local" / "share" / "karaqueue"
    assert desktop.data_dir("linux", {"XDG_DATA_HOME": "/data"}, home) == Path("/data/karaqueue")


def test_config_env_fills_in_what_the_environment_leaves_out(tmp_path):
    config = tmp_path / "config.env"
    desktop.save_config(config, "KARAQUEUE_PORT", "9000")
    desktop.save_config(config, "KARAQUEUE_MEDIA_DIR", "/songs")
    desktop.save_config(config, "KARAQUEUE_PORT", "9100")  # replaces, doesn't repeat
    text = config.read_text()
    assert text.count("KARAQUEUE_PORT") == 1 and text.startswith("#")
    config.write_text(text + "# KARAQUEUE_HOST=1.2.3.4\nPATH=/evil\nnot a setting\n")
    env = {"KARAQUEUE_MEDIA_DIR": "/from/env"}
    desktop.load_config(config, env)
    assert env == {"KARAQUEUE_MEDIA_DIR": "/from/env", "KARAQUEUE_PORT": "9100"}
    desktop.load_config(tmp_path / "missing.env", env)  # no file is fine


def test_a_taken_port_moves_to_the_next_free_one():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        assert desktop.free_port(port, "127.0.0.1") != port
    assert desktop.free_port(port, "127.0.0.1") == port


def test_prepare_puts_everything_in_the_users_folders(tmp_path):
    home, env = tmp_path / "home", {"PATH": "/usr/bin"}
    data = desktop.prepare(env, home=home, data=home / "data")
    assert env["KARAQUEUE_DB"] == str(home / "data" / "karaqueue.db")
    assert env["KARAQUEUE_MEDIA_DIR"] == str(home / "Music" / "KaraQueue") and (home / "Music" / "KaraQueue").is_dir()
    assert env["KARAQUEUE_DOWNLOADS_DIR"] == str(data / "downloads")
    assert env["KARAQUEUE_ALLOWED_FOLDERS"].split(os.pathsep)[0] == str(home)
    assert env["PATH"] == "/usr/bin"  # not a built app, so nothing bundled goes first

    env = {"KARAQUEUE_MEDIA_DIR": str(tmp_path / "mine")}
    desktop.prepare(env, home=home, data=home / "data")
    assert env["KARAQUEUE_MEDIA_DIR"] == str(tmp_path / "mine")  # what the user set wins
    assert str(tmp_path / "mine") in env["KARAQUEUE_ALLOWED_FOLDERS"].split(os.pathsep)


class FakeServer:
    def __init__(self, app, port=8123):
        self.app, self.port = app, port
        self.local = f"http://127.0.0.1:{port}"


class FakeWindow:
    def __init__(self):
        self.loaded = []

    def load_url(self, url):
        self.loaded.append(url)


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "in_container", lambda: False)
    monkeypatch.setattr(app_module, "local_ip_for", lambda host: "192.168.1.20")
    store = Store()
    app = create_app(store)
    app.state.tunnel.changed = lambda: None
    result = desktop.Api(FakeServer(app), tmp_path, tmp_path / "karaqueue.log")
    result._window = FakeWindow()
    return result


def test_the_dashboard_shows_the_network_address_then_the_tunnel(api):
    status = api.status()
    assert status["guest"] == status["lan"] == "http://192.168.1.20:8123"
    assert status["qr_svg"].startswith("<svg") and status["local"] is False
    assert status["tunnel"]["state"] == "off" and status["tunnel_setting"] == "off"

    status = api.set_tunnel(True)
    assert status["tunnel_setting"] == "cloudflare"
    api._server.app.state.tunnel.state = {"state": "up", "url": "https://quiet-river-banana.trycloudflare.com"}
    assert api.status()["guest"] == "https://quiet-river-banana.trycloudflare.com"
    assert api.set_tunnel(False)["tunnel_setting"] == "off"


def test_turning_the_tunnel_on_keeps_the_kind_picked_on_the_admin_page(api):
    api._settings().set("tunnel", "tailscale")
    assert api.set_tunnel(True)["tunnel_setting"] == "tailscale"


def test_first_run_goes_to_the_setup_link_and_pages_stay_on_this_server(api):
    api._settings().setup_token = "a" * 32
    assert api.status()["setup"] is True
    api.go("/setup")
    api.go("/admin")
    api.go("https://elsewhere.example")
    assert api._window.loaded == ["http://127.0.0.1:8123/admin#setup=" + "a" * 32, "http://127.0.0.1:8123/admin"]


@pytest.mark.parametrize("starts,already,expected", [(True, None, None), (False, None, "1"), (True, "1", "1")])
def test_the_linux_sandbox_is_off_only_where_it_cant_start(starts, already, expected, tmp_path, monkeypatch):
    class Ready:
        local = "http://127.0.0.1:8123"
        start = stop = lambda self: None

    seen = []
    monkeypatch.setenv("KARAQUEUE_PORT", "8123")
    monkeypatch.setenv("QTWEBENGINE_DISABLE_SANDBOX", "")  # so whatever main() sets is undone after the test
    if already is None:
        monkeypatch.delenv("QTWEBENGINE_DISABLE_SANDBOX")
    else:
        monkeypatch.setenv("QTWEBENGINE_DISABLE_SANDBOX", already)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(desktop, "prepare", lambda: tmp_path)
    monkeypatch.setattr(desktop, "setup_logging", lambda folder: folder / "karaqueue.log")
    monkeypatch.setattr(desktop, "free_port", lambda port, host: port)
    monkeypatch.setattr(desktop, "Server", Ready)
    monkeypatch.setattr(desktop, "sandbox_starts", lambda: starts, raising=False)
    monkeypatch.setattr(desktop, "run_window", lambda *a: seen.append(os.environ.get("QTWEBENGINE_DISABLE_SANDBOX")))
    desktop.main()
    assert seen == [expected]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")
def test_the_sandbox_check_tries_it_for_real_and_never_for_root(monkeypatch):
    assert desktop.sandbox_starts() in (True, False)  # depends on the machine, but it always answers
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert desktop.sandbox_starts() is False


@pytest.fixture
def fetch(tmp_path, monkeypatch):
    """desktop-build/fetch_tools.py with a made-up internet: `fetch.wheels` and `fetch.asset` are what it serves."""
    path = Path(__file__).resolve().parents[1] / "desktop-build" / "fetch_tools.py"
    spec = importlib.util.spec_from_file_location("fetch_tools", path)
    tools = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tools)

    def wheel(member):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr(member, b"program")
        return out.getvalue()

    tools.wheels = {tools.FFMPEG: wheel("imageio_ffmpeg/binaries/ffmpeg-test"), tools.DENO: wheel("deno.data/scripts/deno")}
    tools.asset = b"cloudflared program"

    def pip_download(command, **kwargs):
        (Path(command[command.index("-d") + 1]) / "tool.whl").write_bytes(tools.wheels[command[-1]])

    def urlopen(url, timeout):
        if url.startswith("https://pypi.org/"):
            requirement = "==".join(url.split("/")[4:6])
            digest = hashlib.sha256(tools.wheels[requirement]).hexdigest()
            return io.BytesIO(json.dumps({"urls": [
                {"packagetype": "bdist_wheel", "digests": {"sha256": digest}},
                {"packagetype": "sdist", "digests": {"sha256": "0" * 64}}]}).encode())
        return io.BytesIO(tools.asset)

    monkeypatch.setattr(tools.subprocess, "run", pip_download)
    monkeypatch.setattr(tools.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tools, "cloudflared_asset", lambda: "cloudflared-linux-amd64")
    monkeypatch.setattr(tools, "OUT", tmp_path / "tools")
    monkeypatch.setattr(tools, "PINS", tmp_path / "tools.sha256", raising=False)
    return tools


def test_bundled_tools_are_used_when_they_match_their_pinned_hashes(fetch):
    fetch.pin()
    assert "0" * 64 not in fetch.PINS.read_text()  # only wheels: pip is told to take nothing else
    fetch.main()
    assert {p.stem: p.read_bytes() for p in fetch.OUT.iterdir()} == {
        "ffmpeg": b"program", "deno": b"program", "cloudflared": b"cloudflared program"}


@pytest.mark.parametrize("tool", ["ffmpeg", "deno", "cloudflared"])
def test_a_bundled_tool_that_changed_or_has_no_hash_stops_the_build(fetch, tool):
    names = {"ffmpeg": fetch.FFMPEG, "deno": fetch.DENO, "cloudflared": f"cloudflared=={fetch.CLOUDFLARED}/cloudflared-linux-amd64"}
    good = {names["ffmpeg"]: fetch.wheels[fetch.FFMPEG], names["deno"]: fetch.wheels[fetch.DENO], names["cloudflared"]: fetch.asset}
    pins = {name: hashlib.sha256(data).hexdigest() for name, data in good.items()}
    write = lambda pins: fetch.PINS.write_text("# made up\n" + "".join(f"{digest}  {name}\n" for name, digest in pins.items()))
    write({**pins, names[tool]: "0" * 64})
    with pytest.raises(SystemExit, match="doesn't match"):
        fetch.main()
    assert not [p for p in fetch.OUT.iterdir() if p.stem == tool]
    write({name: digest for name, digest in pins.items() if name != names[tool]})
    with pytest.raises(SystemExit, match="No SHA-256"):
        fetch.main()


def test_the_dashboard_page_points_at_the_server():
    page = desktop.dashboard_html("http://127.0.0.1:8123")
    assert 'href="http://127.0.0.1:8123/static/style.css"' in page and "{{base}}" not in page
