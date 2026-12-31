"""HTTP API, WebSocket push and the static pages."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import weakref
from pathlib import Path
from typing import List, Optional, Union
from urllib.parse import quote, unquote, urlsplit

import segno
from anyio import from_thread
from fastapi import Depends, FastAPI, Header, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import youtube
from .displays import Hub
from .downloads import Downloads, Saver, find_ytdlp, readable
from .downloads import search as ytdlp_search
from .guards import Logins, Protect
from .limits import SOCKETS, Limiter
from .media import Library, lookup, naming_rule
from .oidc import COOKIE as OIDC_COOKIE, SESSION_COOKIE as OIDC_SESSION_COOKIE, SECONDS as OIDC_SECONDS, OIDC
from .phonemic import same_network
from .public import PublicAccess, default_gateway, in_container, listen_port, local_ip_for
from .tunnel import Tunnel
from .settings import PUBLIC_ACCESS, RULES_KEY, TUNNEL, SECRET, Settings, _scrypt, env_name, hash_password, password_matches
from .store import CLAIM_SECONDS, Error, NoRoom, Store

log = logging.getLogger("karaqueue")
STATIC = Path(__file__).parent / "static"
AUDIO_TYPES = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a"}
TOO_MANY_CODES = "Too many wrong room codes from here. Try again in a few minutes."
PROOF_SECONDS = 5  # past the wrong code limit, how long a socket gets to show it belongs in the room
FREE_DISK_FLOOR = 1024 ** 3 # ponytail: recordings never take the disk's last gigabyte; make it a setting if anyone asks


class RoomIn(BaseModel):
    name: str
    guest_accounts: str = "shared"  # or "room": accounts made in it only work there. Can't change later.


class JoinIn(BaseModel):
    name: str = ""
    guest: Optional[str] = None  # a guest account's session, to join under it or find their old spot


class GuestIn(BaseModel):
    name: str
    password: str
    room: Optional[str] = None  # the room it's for; one with its own accounts keeps the account to itself


class GuestChange(BaseModel):
    disabled: Optional[bool] = None
    password: Optional[str] = None


class ClaimIn(BaseModel):
    claim: str


class SongIn(BaseModel):
    title: str
    artist: str = ""  # optional: plenty of people only know the song's name
    singer_id: Optional[int] = None
    video: Optional[str] = None
    media: Optional[str] = None


class OrderIn(BaseModel):
    order: List[int]


class FlagIn(BaseModel):
    value: bool


class NextIn(BaseModel):
    # The song the caller thinks is playing. If it already moved on, nothing happens,
    # so two screens finishing the same video can't skip a singer.
    after: Optional[int] = None


class DisplayIn(BaseModel):
    name: Optional[str] = None
    layout: Optional[str] = None
    volume: Optional[int] = None
    muted: Optional[bool] = None
    sink: Optional[str] = None
    mic: Optional[bool] = None
    mic_volume: Optional[int] = None
    key: Optional[int] = None
    reverb: Optional[int] = None
    echo: Optional[int] = None
    voice: Optional[str] = None
    mics: Optional[list] = None
    phone_volume: Optional[int] = None
    phone_pan: Optional[int] = None
    record: Optional[bool] = None
    action: Optional[str] = None
    time: Optional[float] = None  # with action "seek": where to jump to, in seconds


class OptionsIn(BaseModel):
    songs_per_singer: Optional[int] = None
    youtube: Optional[bool] = None
    library: Optional[bool] = None
    sound: Optional[str] = None
    gap: Optional[int] = None
    keep: Optional[bool] = None
    keep_days: Optional[int] = None
    new_night: Optional[bool] = None
    new_night_hours: Optional[int] = None
    phone_mic: Optional[bool] = None
    phone_mic_who: Optional[str] = None


class PhoneIn(BaseModel):
    singer: int
    allow: bool


class SaveIn(BaseModel):
    video: str  # a YouTube link or id
    title: str
    artist: Optional[str] = ""


class SongFix(BaseModel):
    id: str
    title: Optional[str] = None  # None puts back what the file name says
    artist: Optional[str] = None


class SongsFix(BaseModel):
    ids: List[str] = Field(max_length=1000)
    action: str  # "artist" sets one artist on them all, "swap" trades title and artist, "undo" drops fixes
    artist: str = ""


class RuleIn(BaseModel):
    folder: str
    pattern: str = Field("", max_length=200)  # empty: go back to guessing from the file name


class ValueIn(BaseModel):
    value: Union[bool, int, float, str]


class PasswordIn(BaseModel):
    password: str
    setup: Optional[str] = None
    name: Optional[str] = None  # an account; no name means the built-in admin password


class InviteIn(BaseModel):
    role: Optional[str] = None  # a link to make a new account with this role,
    user: Optional[int] = None  # or to pick a new password for this account


class LinkIn(BaseModel):
    link: str = Field(max_length=200)


class AcceptIn(LinkIn):
    password: str
    name: str = ""  # for a new account


class UserIn(BaseModel):
    name: str
    role: str
    password: str


class UserChange(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    disabled: Optional[bool] = None
    password: Optional[str] = None


def quiet_unlink(path: Path) -> None:
    """Delete a leftover file without letting a stuck one hide the real error it's cleaning up after."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Couldn't delete %s: %s", path, exc)


def writable(folder: Path) -> bool:
    """Whether the server can put files in a folder, or make it if it isn't there yet. A read-only
    mount (compose.yaml mounts the songs that way) says no, even to root."""
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    return folder.is_dir() and os.access(folder, os.W_OK | os.X_OK)


def make_seekable(path: Path) -> None:
    """Browsers record webm without a length or seek index, so players can't skip around in it.
    Copying it through ffmpeg (no re-encoding) writes both. Without ffmpeg, or if it fails,
    the recording is kept as it came."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return
    fixed = path.with_name(path.stem + ".fixed" + path.suffix)
    try:
        result = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(path), "-c", "copy", str(fixed)],
                                capture_output=True, timeout=120)
        if result.returncode == 0 and fixed.stat().st_size > 0:
            os.replace(fixed, path)
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        quiet_unlink(fixed)


def device(user_agent: str) -> str:
    """A short name for where someone signed in, like "Safari on iPhone", so admins can tell sessions apart."""
    ua = user_agent or ""
    system = next((name for key, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                                          ("CrOS", "ChromeOS"), ("Mac OS X", "Mac"), ("Windows", "Windows"),
                                          ("Linux", "Linux")) if key in ua), "")
    browser = next((name for key, name in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"),
                                           ("FxiOS/", "Firefox"), ("CriOS/", "Chrome"), ("Chrome/", "Chrome"),
                                           ("Safari/", "Safari")) if key in ua), "")
    return " on ".join(filter(None, (browser, system))) or "Unknown browser"


def client_address(host: str) -> str:
    """Who a request counts as for the limits. One IPv6 home or phone usually gets a whole /64,
    so that's what counts as one address."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def is_local(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    return host == "localhost" or host.endswith(".localhost") or host == "::1" or host.startswith("127.")


def home_for_guests(tunnel_url: Optional[str], public_url: str, opened_at: str) -> str:
    """The address guests' phones should use: a tunnel that's up, else the public address the
    operator pinned (behind a reverse proxy the request URL can be wrong), else the address the
    page was opened at. Opened at localhost, that's this machine's address on the network instead."""
    home = tunnel_url or public_url or opened_at.rstrip("/")
    if is_local(home) and not in_container():  # in a container that's the container's own address
        lan = local_ip_for(default_gateway() or "192.0.2.1")
        if lan:
            port = urlsplit(home).port
            home = f"http://{lan}" + (f":{port}" if port else "")
    return home


def create_app(store: Optional[Store] = None) -> FastAPI:
    setup_file = None
    if store is None:
        db = os.environ.get("KARAQUEUE_DB", "karaqueue.db")
        store = Store(path=db)
        setup_file = Path(db).resolve().parent / "admin-setup-link.txt"
    cfg = Settings(store, setup_file=setup_file)
    oidc = OIDC(cfg.get)
    # Dynamic DNS and the router port forward, in a thread that runs while the server does.
    # The store keeps any forward still on the router, so one left by a crash comes off next start.
    public = PublicAccess(cfg.get, listen_port(), store)
    tunnel = Tunnel(cfg.get)  # a cloudflared or tailscale child process, while the server runs

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        public.start()
        tunnel.start()
        try:
            yield
        finally:
            await asyncio.to_thread(tunnel.stop)
            await asyncio.to_thread(public.stop)  # takes the port forward off the router

    app = FastAPI(title="KaraQueue", lifespan=lifespan)
    app.add_middleware(Protect, static=STATIC)
    app.state.settings = cfg
    app.state.public = public
    app.state.tunnel = tunnel
    hub = Hub(store)
    hub.phones.enabled = lambda: cfg.get("phone_mics") == "on"
    app.state.hub = hub  # tests wait on it for sockets to finish closing
    app.state.open_sockets = 0  # sockets whose handler hasn't finished hub.disconnect yet

    # Settings can change while the server runs, so everything reads them when it needs them.
    # The library and downloader are rebuilt when a setting they were made from changes.
    built: dict = {}

    def cached(name: str, args: tuple, make):
        old = built.get(name)
        if old and old[0] == args:
            return old[1]
        if old and hasattr(old[1], "close"):
            old[1].close()
        elif old and hasattr(old[1], "pool"):
            old[1].pool.shutdown(wait=False)
        built[name] = (args, make(*args) if args[0] else None)
        return built[name][1]

    def library() -> Optional[Library]:
        roots = [f for f in cfg.get("media_dir").split(os.pathsep) if f]
        save = cfg.get("save_dir")
        # The saved-songs folder is part of the library, unless it's already inside a library folder.
        if save and not any(Path(save).resolve().is_relative_to(Path(r).resolve()) for r in roots):
            roots.append(save)
        return cached("library", (os.pathsep.join(roots),), lambda roots: Library(
            roots, edits=store.library_edits(), rules=store.load_settings().get(RULES_KEY, {}),
            save_edits=store.save_library_edits))

    def save_folder() -> Optional[Path]:
        if cfg.get("save_dir"):
            return Path(cfg.get("save_dir"))
        lib = library()
        return lib.root / "YouTube" if lib else None

    def ytdlp() -> str:
        return find_ytdlp(cfg.get("ytdlp"))

    def saver() -> Optional[Saver]:
        """Saving YouTube songs into the library, if there's a folder for them and yt-dlp is installed."""
        if save_folder() is None or not shutil.which(ytdlp()):
            return None
        return cached("saver", (ytdlp(), cfg.get("ytdlp_format"), FREE_DISK_FLOOR,
                                cfg.get("save_max_mb") * 1024 ** 2), Saver)

    def can_save() -> bool:
        """Whether to offer Save songs. Apart from saver(), since search works with a read-only library too."""
        return saver() is not None and writable(save_folder())

    def downloads() -> Optional[Downloads]:
        return cached("downloads", (cfg.get("downloads_dir"), ytdlp(), cfg.get("ytdlp_format"),
                                    int(cfg.get("downloads_max_gb") * 1024 ** 3),
                                    cfg.get("downloads_song_mb") * 1024 ** 2, FREE_DISK_FLOOR), Downloads)

    def recordings_dir() -> Optional[Path]:
        return Path(cfg.get("recordings_dir")) if cfg.get("recordings_dir") else None

    def sync_store() -> None:
        for key in ("name_limit", "songs_per_singer", "code_length", "singers_per_room"):
            setattr(store, key, cfg.get(key))

    def sweep() -> None:
        # ponytail: runs at startup and whenever a room is made, not on a timer. A server
        # nobody makes rooms on isn't growing, so that's enough.
        busy = {code for code, sockets in hub.rooms.items() if sockets}
        for code in store.expire(cfg.get("room_days"), keep=busy):
            if recordings_dir() is not None:
                shutil.rmtree(recordings_dir() / code, ignore_errors=True)

    sync_store()
    sweep()
    library()  # converts name fixes from older versions while the folders are still the ones they were made with
    for key in cfg.ignored():
        log.warning("Ignoring %s saved on the admin page (%s). Set %s in the environment instead.",
                    key, "hidden" if key in SECRET else cfg.saved[key], env_name(key))
    if cfg.setup_token:
        # Never the link itself: logs get shipped and read by more people than the server's owner.
        where = f"is in {setup_file} on the server" if setup_file and setup_file.exists() else "couldn't be saved"
        log.warning("No admin password yet. The one-time setup link %s. Or set KARAQUEUE_ADMIN_PASSWORD.", where)

    def guest_may(code: str, tok: Optional[str], what: str) -> None:
        # Searching is for members only, so the server isn't an open search proxy, and only
        # for what the room allows.
        role, _ = store.auth(code, tok)
        if role != "host" and not store.state(code)["options"][what]:
            raise Error("The host has turned that off in this room", 403)

    @app.exception_handler(Error)
    async def store_error(request: Request, exc: Error):
        if isinstance(exc, NoRoom):
            request.state.wrong_code = exc.tried  # counted by rate_limits below
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    # Per-address limits. Behind a reverse proxy, KARAQUEUE_TRUSTED_PROXIES has to name it, or
    # every guest looks like the proxy and they all share one set of limits.
    limiter = Limiter()
    app.state.limiter = limiter
    sockets_from: dict = {}  # address -> open sockets

    def address(conn) -> str:
        return client_address(conn.client.host if conn.client else "")

    def signed_in(code: str, tok: Optional[str]) -> bool:
        try:
            store.auth(code, tok)
            return True
        except (Error, UnicodeError):  # a token that isn't even text is just a wrong one
            return False

    def let_in(code: str, display_id: str, key: str) -> bool:
        """Whether this is a screen the host let in to the room."""
        try:
            return store.screen(code, display_id, key) is not None
        except (Error, UnicodeError):
            return False

    def account_room(room: Optional[str], request: Request, tok: Optional[str]) -> Optional[int]:
        """Where a guest account lives. The room code is in the body here, out of rate_limits'
        sight, so the wrong code limit is checked in this one place instead."""
        if room and limiter.full("miss", address(request), cfg.get("rate_limit")) and not signed_in(room, tok):
            raise Error(TOO_MANY_CODES, 429)
        return store.account_room(room)

    logins = Logins()
    # Guests sign in on a party's shared wifi, so their wrong passwords have their own, roomier
    # counts: a few typos at the venue never lock the admin out, or every other guest. Ten wrong
    # tries lock a name only for the phone making them, so a prankster can't lock someone else out.
    guest_logins = Logins(per_address=100, per_name=50, per_pair=10)

    def too_many(detail: str) -> JSONResponse:
        return JSONResponse({"detail": detail}, status_code=429)

    @app.middleware("http")
    async def rate_limits(request: Request, call_next):
        scale, who, method = cfg.get("rate_limit"), address(request), request.method
        parts = request.url.path.strip("/").split("/")
        in_room = parts[:2] == ["api", "rooms"] and len(parts) > 2
        # Past the cap, only people already signed in to the room and the screens its host let in get
        # through, so a party sharing one address isn't locked out by a few guests' typos (each wrong
        # code counts once).
        if in_room and limiter.full("miss", who, scale):
            sent = request.headers
            if not (await asyncio.to_thread(signed_in, parts[2], token(sent.get("authorization", "")))
                    or await asyncio.to_thread(let_in, parts[2], sent.get("x-screen", ""), sent.get("x-screen-key", ""))):
                return too_many(TOO_MANY_CODES)
        bucket = ("create" if method == "POST" and parts == ["api", "rooms"] else
                  "join" if method == "POST" and in_room and parts[3:] == ["singers"] else
                  "account" if method == "POST" and parts == ["api", "guests"] else
                  "link" if method == "GET" and parts == ["auth", "oidc", "start"] and oidc.enabled() else
                  "link" if method == "POST" and in_room and parts[3:4] == ["singers"] and parts[5:] == ["link"] else
                  "search" if method == "GET" and in_room and parts[3:] == ["search"] else None)
        if bucket and not limiter.take(bucket, who, scale):
            slow_down = "That's a lot of requests from here. Try again in a few minutes."
            return sso_failed(request.query_params.get("target"), slow_down) if parts[0] == "auth" else too_many(slow_down)
        response = await call_next(request)
        wrong_code = getattr(request.state, "wrong_code", None)
        if wrong_code is not None:
            limiter.add("miss", who, item=wrong_code)
        return response

    def token(authorization: str = Header("")) -> Optional[str]:
        scheme, _, value = authorization.partition(" ")
        return value if scheme.lower() == "bearer" and value else None

    # Store calls are blocking SQLite work, so endpoints that only touch the store are
    # plain `def` (FastAPI runs them in a thread). Ones that also notify sockets are async.

    @app.post("/api/rooms")
    def create_room(body: RoomIn, tok: Optional[str] = Depends(token)):
        # Signed in, the room is tied to the account, so its owner finds it again from any device.
        who = cfg.require(tok, role="host") if cfg.get("new_rooms") == "accounts" else cfg.whoami(tok)
        if body.guest_accounts not in ("shared", "room"):
            raise Error("Guest accounts must be shared or room")
        sweep()
        return store.create_room(body.name, owner_id=who["id"] if who else None, own_accounts=body.guest_accounts == "room")

    @app.get("/api/config")
    def config():
        return {"youtube_search": bool(cfg.get("youtube_api_key") or downloads() or saver()), "library": library() is not None,
                "recordings": recordings_dir() is not None, "downloads": downloads() is not None,
                "saving": cfg.get("who_saves") == "hosts" and can_save(),
                "accounts_only": cfg.get("new_rooms") == "accounts", "room_days": cfg.get("room_days"), **oidc.public()}

    # Every search runs yt-dlp or spends API quota, and party guests search the same songs, so
    # answers are kept a while. ponytail: two searches at once for the whole server, and the
    # 500 newest answers in memory. Enough for a few parties; make them settings if it isn't.
    searching = threading.BoundedSemaphore(2)
    answers: dict = {}  # (where, query) -> (when, hits)
    answers_lock = threading.Lock()

    def remembered_search(where: str, q: str, run) -> list:
        key = (where, " ".join(q.lower().split())[:100])
        with answers_lock:
            if key in answers and time.time() - answers[key][0] < 900:
                return answers[key][1]
        if not searching.acquire(timeout=5):
            raise Error("Search is busy. Try again in a moment.", 503)
        try:
            hits = run(q)
        finally:
            searching.release()
        with answers_lock:
            answers[key] = (time.time(), hits)
            while len(answers) > 500:
                answers.pop(next(iter(answers)))
        return hits

    def search_youtube(q: str) -> list:
        if cfg.get("youtube_api_key"):
            return remembered_search("api", q, lambda q: youtube.search(cfg.get("youtube_api_key"), q))
        if downloads() or saver():
            return remembered_search("yt-dlp", q, lambda q: ytdlp_search(ytdlp(), q))
        raise Error("Search isn't set up on this server. Paste a YouTube link instead.", 404)

    @app.get("/api/rooms/{code}/search")
    def search(code: str, q: str = "", tok: Optional[str] = Depends(token)):
        guest_may(code, tok, "youtube")
        return search_youtube(q)

    @app.get("/api/rooms/{code}/library")
    def search_library(code: str, q: str = "", tok: Optional[str] = Depends(token)):
        guest_may(code, tok, "library")
        if library() is None:
            raise Error("This server doesn't have a song library set up.", 404)
        return library().search(q)

    # Video tags can't send a bearer token, so the room's state hands screens a signed link to
    # the song that's playing. A link names its room and runs out, so knowing a room code
    # doesn't open the whole library, and an old link stops working. Links last 6 to 7 hours,
    # in whole hours so the state doesn't change on every fetch: well past the end of any song,
    # even one the host pauses for a while, since the screen keeps reading from the same link.
    def sign(kind: str, name: str, room: str, until: int) -> str:
        message = f"{kind}\n{name}\n{room}\n{until}".encode()
        return hmac.new(cfg.link_key, message, hashlib.sha256).hexdigest()[:32]

    def song_link(kind: str, name: str, room: str) -> str:
        until = (int(time.time()) // 3600 + 7) * 3600
        return f"/{kind}/{quote(name)}?room={room}&until={until}&sig={sign(kind, name, room, until)}"

    app.state.song_link = song_link

    def check_link(kind: str, name: str, room: str, until: int, sig: str) -> None:
        if until < time.time() or not hmac.compare_digest(sig, sign(kind, name, room, until)):
            raise Error("This link has run out. Reload the screen to get a new one.", 403)
        store.state(room)  # a deleted room's links die with it

    def in_parts(data: bytes, kind: str, wanted: str) -> Response:
        """Bytes from memory, or the one range of them a browser asks for. Without ranges a browser
        can't jump in a song: every jump lands back at the start."""
        size, headers = len(data), {"Accept-Ranges": "bytes"}
        asked = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", wanted.strip())
        if not asked or not any(asked.groups()):
            return Response(data, media_type=kind, headers=headers)
        first, last = asked.groups()
        start = int(first) if first else max(0, size - int(last))  # "-500" is the last 500 bytes
        end = min(int(last), size - 1) if first and last else size - 1
        if start > end:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return Response(data[start:end + 1], 206, media_type=kind, headers=headers)

    # Old video formats get converted while they play, a whole CPU core or more each.
    # A stream leaves this set as soon as its response ends, however it ends.
    converting = weakref.WeakSet()
    converting_lock = threading.Lock()

    class Conversion(StreamingResponse):
        # Starlette only drops a sync iterator when the screen goes away, so without this
        # ffmpeg would run on, holding its slot, until a full garbage collection.
        def __init__(self, stream):
            super().__init__(stream, media_type="video/mp4")
            self.stream = stream

        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                self.stream.close()  # stops ffmpeg
                with converting_lock:
                    converting.discard(self.stream)

    @app.get("/media/{rel:path}")
    def media_file(rel: str, room: str = "", until: int = 0, sig: str = "", part: str = "audio",
                   wanted: str = Header("", alias="Range")):
        # Only files the library listed are served. `part=cdg` is the lyrics half of an MP3+CDG song.
        check_link("media", rel, room, until, sig)
        lib = library()
        entry = lib.get(rel) if lib else None
        if entry is None:
            raise Error("File not found", 404)
        if entry["kind"] == "zip":
            data, kind = lib.zip_member(rel, part)
            return in_parts(data, kind, wanted)
        if entry["kind"] == "convert":
            with converting_lock:
                if len(converting) >= cfg.get("conversions"):
                    raise Error("The server is busy converting other videos. Try again in a minute.", 503)
                stream = lib.convert(rel)
                converting.add(stream)
            return Conversion(stream)
        path = lib.cdg_path(rel) if part == "cdg" else lib.path(rel)
        if path is None:
            raise Error("File not found", 404)
        return FileResponse(path)

    @app.get("/downloads/{video_id}")
    def downloaded_file(video_id: str, room: str = "", until: int = 0, sig: str = ""):
        check_link("downloads", video_id, room, until, sig)
        dl = downloads()
        path = dl.ready(video_id) if dl else None
        if path is None:
            raise Error("File not found", 404)
        dl.touch(path)
        return FileResponse(path)

    # Each room can only make the server fetch so many new videos an hour, so one room can't
    # churn the downloads folder or get the server's address banned by YouTube. Songs past that
    # still go in the queue; they download later, or play from YouTube's player when their turn comes.
    # ponytail: kept in memory, so a restart starts every room's hour over.
    fetches: dict = {}  # (limit, room code) -> when it started each new download or save this past hour
    fetches_lock = threading.Lock()

    def one_more(room: str, always: bool = False, limit: str = "downloads_per_hour") -> bool:
        """Count a new download (or save, with limit "saves_per_hour") for the room, if it has any
        left this hour (or `always`)."""
        now, key = time.time(), (limit, room)
        with fetches_lock:
            for gone in [k for k, times in fetches.items() if not times or now - times[-1] >= 3600]:
                del fetches[gone]
            recent = [t for t in fetches.get(key, []) if now - t < 3600]
            if not always and len(recent) >= cfg.get(limit):
                fetches[key] = recent
                return False
            fetches[key] = recent + [now]
        return True

    def fetch(room: str, video: Optional[str], playing: bool = False, order: int = 1) -> None:
        """`order` is how soon the song plays: 1 is up next. The one that's on always goes first."""
        dl = downloads()
        if not dl or not video:
            return
        status = dl.status(video)
        if status == "pending":
            dl.fetch(video, 0 if playing else order)  # a waiting song moves to its new place
            return
        if status is not None:
            return  # already here or just failed
        # The song that's on always comes down: that's one per song sung.
        if one_more(room, always=playing):
            dl.fetch(video, 0 if playing else order)

    def rerank(room: str, playing: Optional[str] = None) -> None:
        """Put every waiting song at its true place in the singing order, so a song added late
        (or one that pushed the others back) downloads when its turn is near, not on arrival.
        A video queued more than once goes at its first (best) place; the playing one keeps 0."""
        seen = {playing}
        order = 0
        for queued in store.queued_videos(room):
            order += 1
            if queued in seen:
                continue
            seen.add(queued)
            fetch(room.upper(), queued, order=order)

    def new_night_check(code: str) -> None:
        """A kept room's first visit after a quiet spell starts a new night; open pages refetch.
        A page can stay open all week, so the first visit can be a tap: every route that ends in
        changed(), which marks the room as used, has this as a dependency to run first.
        Called from plain `def`s, which run in a worker thread."""
        if store.maybe_new_night(code):
            from_thread.run(hub.notify, code.upper())

    @app.get("/api/rooms/{code}")
    def room_state(code: str):
        new_night_check(code)
        state = store.state(code)
        state["phone_mics"] = hub.phones.enabled()  # the server's switch, which wins over the room's
        np = state["now_playing"]
        dl, lib = downloads(), library()
        # With downloads on, YouTube songs only ever play from disk, like library songs: lots of
        # karaoke videos refuse to play embedded. Fetching here too catches songs queued before
        # downloads were turned on, or before a restart. Already-fetched ones are a quick no-op.
        if dl and np and np.get("video_id") and not np.get("media"):
            fetch(state["code"], np["video_id"], playing=True)
            rerank(state["code"], playing=np["video_id"])
            status = dl.status(np["video_id"])
            if status == "ready":
                np["file"] = song_link("downloads", np["video_id"], state["code"])
            else:
                np["download"] = status or "pending"  # "failed": the screen tries YouTube's player
        media = np.get("media") if np else None
        entry = lib.get(media) if lib and media else None
        if media and not entry:
            np["missing"] = True  # deleted, or its drive dropped out: the screen says so
        if entry:
            np["file"] = song_link("media", np["media"], state["code"])
            if entry["kind"] in ("cdg", "zip"):
                np["cdg"] = True  # the screen draws the lyrics itself
        return state

    def guest_home(request: Request) -> str:
        return home_for_guests(tunnel.url(), cfg.get("public_url"), str(request.base_url))

    @app.get("/api/rooms/{code}/join-info")
    def join_info(code: str, request: Request):
        room = store.state(code)["code"]
        home = guest_home(request)
        link = f"{home}/r/{room}"
        # Opened at localhost with no other address to use, the QR code points guests' phones at
        # themselves. The pages say so.
        return {"home": home, "link": link, "local": is_local(home),
                "qr_svg": segno.make(link).svg_inline(border=2, omitsize=True)}

    @app.get("/api/rooms/{code}/host")
    def host_state(code: str, tok: Optional[str] = Depends(token)):
        new_night_check(code)
        return {**store.host_state(code, tok), "phone_mics": hub.phones.enabled()}

    @app.get("/api/rooms/{code}/me")
    def me(code: str, request: Request, tok: Optional[str] = Depends(token)):
        mine = store.me(code, tok)
        if mine["role"] == "host":
            return mine
        # Whether this phone looks to be on the same network as the screen it would sing through.
        display = hub.displays.get(code.upper(), {}).get(hub.phones.screen_for(code))
        there = getattr(display["ws"].state, "address", "") if display else ""
        return {**mine, "phone_mic": hub.phones.allowed(code, mine["id"]), "same_network": same_network(address(request), there)}

    async def changed(code: str, result=None):
        store.touch(code)
        await hub.notify(code)
        return result if result is not None else {"ok": True}

    @app.post("/api/rooms/{code}/singers", dependencies=[Depends(new_night_check)])
    async def join(code: str, body: JoinIn, tok: Optional[str] = Depends(token)):
        # The host adding someone by hand signs in as the room's host; a guest doesn't.
        by_host = store.is_host(code, tok)
        guest = None
        if body.guest and not by_host:
            guest = store.guest_session(body.guest)
            if guest is None:
                raise Error("You've been signed out of your account. Sign in again.", 401)
        joined = store.join(code, body.name, guest, by_host, token=tok)
        if by_host:
            joined.pop("token")  # the host shows them a "this is me" code to sign their phone in
        return await changed(code, joined)

    @app.post("/api/rooms/{code}/singers/{singer_id}/link")
    def singer_link(code: str, singer_id: int, request: Request, tok: Optional[str] = Depends(token)):
        """The host, or the singer themselves, gets a one-time link to sign another phone in as them.
        The code rides after the #, so it never reaches a proxy's logs."""
        claim = store.claim_link(code, tok, singer_id)
        home = guest_home(request)
        link = f"{home}/r/{code.upper()}#claim={claim}"
        return {"claim": claim, "link": link, "minutes": CLAIM_SECONDS // 60,
                "qr_svg": segno.make(link).svg_inline(border=2, omitsize=True)}

    @app.post("/api/rooms/{code}/host/link")
    def host_link(code: str, request: Request, tok: Optional[str] = Depends(token)):
        """A link (and QR code) that signs another device in as host, built on the address guests' phones
        use, so it works from a phone even when the host page is open at localhost."""
        store.require_host(code, tok)
        link = f"{guest_home(request)}/r/{code.upper()}/host#key={tok}"
        return {"link": link, "qr_svg": segno.make(link).svg_inline(border=2, omitsize=True)}

    @app.post("/api/rooms/{code}/host/reset", dependencies=[Depends(new_night_check)])
    async def reset_host(code: str, tok: Optional[str] = Depends(token)):
        """A new host key for this device; every other host, and every host link, is signed out."""
        fresh = store.reset_host(code, tok)
        await hub.sign_out_hosts(code)
        return await changed(code, {"host_token": fresh})

    @app.post("/api/rooms/{code}/claim")
    def claim(code: str, body: ClaimIn):
        return store.claim(code, body.claim)

    # Guest accounts: optional. Signed in, a guest gets back to their spot in any room from any phone.
    # ponytail: name and password only, no email, so a forgotten password means an admin resets it.

    @app.post("/api/guests")
    def guest_sign_up(body: GuestIn, request: Request, tok: Optional[str] = Depends(token)):
        room_id = account_room(body.room, request, tok)
        guest_id = store.add_guest(body.name, hash_password(body.password), room_id=room_id)
        tok = store.start_guest_session(guest_id, device(request.headers.get("user-agent", "")))
        return {"token": tok, **store.guest_session_info(guest_id)}

    @app.post("/api/guests/login")
    def guest_sign_in(body: GuestIn, request: Request, tok: Optional[str] = Depends(token)):
        here, name = address(request), " ".join(body.name.split()).lower()
        keys = [("address", here), ("name", name), ("pair", (here, name))]
        guest_logins.check(keys, scale=cfg.get("rate_limit"))
        guest = store.guest(name=body.name, room_id=account_room(body.room, request, tok))
        if guest is None:
            _scrypt(body.password, bytes(16))  # as slow as a real check, so timing can't tell which names exist
        if guest is None or not password_matches(body.password, guest["password"]):
            guest_logins.failed(keys)
            raise Error("Wrong name or password", 401)
        if guest["disabled"]:
            raise Error("This account is turned off", 403)
        guest_logins.passed(*keys[1:])
        tok = store.start_guest_session(guest["id"], device(request.headers.get("user-agent", "")))
        return {"token": tok, **store.guest_session_info(guest["id"])}

    @app.get("/api/guests/me")
    def guest_me(tok: Optional[str] = Depends(token)):
        guest = store.guest_session(tok)
        if guest is None:
            raise Error("Not signed in", 401)
        return store.guest_session_info(guest["id"])

    @app.delete("/api/guests/me")
    def guest_sign_out(tok: Optional[str] = Depends(token)):
        store.end_guest_session(tok)
        return {"ok": True}

    @app.post("/api/rooms/{code}/songs", dependencies=[Depends(new_night_check)])
    async def add_song(code: str, body: SongIn, tok: Optional[str] = Depends(token)):
        # The library lookup can rescan its folders and the fetch checks the downloads folder,
        # either of which can be a slow network share: off the event loop.
        def add():
            if body.media and (library() is None or library().get(body.media) is None):
                raise Error("That song isn't in the library anymore", 400)
            video = youtube.video_id(body.video)
            song = store.add_song(code, tok, body.title, body.artist, body.singer_id, video, body.media or None)
            dl = downloads()
            here = dl.ready(video) if dl else None
            if here:
                dl.touch(here)  # so a full downloads folder doesn't drop it before its turn
            rerank(code, playing=((store.state(code)["now_playing"] or {}).get("video_id")))
            return song
        return await changed(code, await asyncio.to_thread(add))

    @app.delete("/api/rooms/{code}/songs/{song_id}", dependencies=[Depends(new_night_check)])
    async def remove_song(code: str, song_id: int, tok: Optional[str] = Depends(token)):
        store.remove_song(code, tok, song_id)
        return await changed(code)

    @app.put("/api/rooms/{code}/singers/{singer_id}/songs", dependencies=[Depends(new_night_check)])
    async def reorder_songs(code: str, singer_id: int, body: OrderIn, tok: Optional[str] = Depends(token)):
        store.reorder_songs(code, tok, singer_id, body.order)
        return await changed(code)

    @app.put("/api/rooms/{code}/rotation", dependencies=[Depends(new_night_check)])
    async def reorder_rotation(code: str, body: OrderIn, tok: Optional[str] = Depends(token)):
        store.reorder_rotation(code, tok, body.order)
        return await changed(code)

    @app.put("/api/rooms/{code}/singers/{singer_id}/hidden", dependencies=[Depends(new_night_check)])
    async def hide(code: str, singer_id: int, body: FlagIn, tok: Optional[str] = Depends(token)):
        store.set_hidden(code, tok, singer_id, body.value)
        return await changed(code)

    @app.delete("/api/rooms/{code}/singers/{singer_id}", dependencies=[Depends(new_night_check)])
    async def remove_singer(code: str, singer_id: int, tok: Optional[str] = Depends(token)):
        for name in store.remove_singer(code, tok, singer_id):
            drop_recording(name)
        return await changed(code)

    @app.put("/api/rooms/{code}/paused", dependencies=[Depends(new_night_check)])
    async def pause(code: str, body: FlagIn, tok: Optional[str] = Depends(token)):
        store.set_paused(code, tok, body.value)
        return await changed(code)

    @app.put("/api/rooms/{code}/options")
    async def room_options(code: str, body: OptionsIn, tok: Optional[str] = Depends(token)):
        changes = body.model_dump(exclude_unset=True)
        store.set_options(code, tok, changes)
        # Not when this is the host deciding about new nights: that shouldn't clear the queue there and then.
        if not {"keep", "new_night", "new_night_hours"} & set(changes):
            store.maybe_new_night(code)  # changed() tells open pages
        if "sound" in changes:
            await hub.send_sound(code)
        return await changed(code)

    async def delete_room(code: str) -> None:
        room = store.delete_room(code)
        if recordings_dir() is not None:
            shutil.rmtree(recordings_dir() / room, ignore_errors=True)
        await hub.notify(room)  # open pages refetch, find the room gone and say so

    @app.delete("/api/rooms/{code}")
    async def host_delete_room(code: str, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        await delete_room(code)
        return {"ok": True}

    @app.post("/api/rooms/{code}/new-night")
    async def new_night(code: str, tok: Optional[str] = Depends(token)):
        store.new_night(code, tok)
        return await changed(code)

    @app.post("/api/rooms/{code}/next", dependencies=[Depends(new_night_check)])
    async def next_song(code: str, body: Optional[NextIn] = None, tok: Optional[str] = Depends(token)):
        store.next(code, tok, after=body.after if body else None)
        return await changed(code)

    @app.get("/api/rooms/{code}/displays")
    def displays(code: str, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        return hub.list(code)

    @app.patch("/api/rooms/{code}/displays/{display_id}")
    async def control_display(code: str, display_id: str, body: DisplayIn, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        return await hub.command(code, display_id, body.model_dump(exclude={"action", "time"}), body.action, body.time)

    @app.delete("/api/rooms/{code}/displays/{display_id}")
    async def forget_display(code: str, display_id: str, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        await hub.forget(code, display_id)
        return {"ok": True}

    # Screens that opened the room but aren't let in yet. Each shows a code the host matches.
    @app.get("/api/rooms/{code}/waiting")
    def waiting_displays(code: str, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        return hub.waiting_list(code)

    @app.post("/api/rooms/{code}/waiting/{wait_id}")
    async def let_display_in(code: str, wait_id: str, body: FlagIn, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        await hub.let_in(code, wait_id, body.value)
        return {"ok": True}

    # Phones as mics: who's asking, who's on. The phone itself does its part over its socket.
    @app.get("/api/rooms/{code}/phone-mic")
    def phone_mic(code: str, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        return hub.phones.state(code)

    @app.post("/api/rooms/{code}/phone-mic")
    async def answer_phone(code: str, body: PhoneIn, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        await hub.phones.answer(code, body.singer, body.allow)
        return {"ok": True}

    @app.put("/api/rooms/{code}/phone-mic/muted")
    async def mute_phone(code: str, body: FlagIn, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        await hub.phones.mute(code, body.value)
        return {"ok": True}

    @app.delete("/api/rooms/{code}/phone-mic")
    async def turn_off_phone(code: str, tok: Optional[str] = Depends(token)):
        store.require_host(code, tok)
        await hub.phones.turn_off(code)
        return {"ok": True}

    # Recordings: a screen with recording switched on uploads each performance when the song
    # ends, using the upload key it got over its socket. Singers fetch their own afterwards.
    def recordings_on() -> Path:
        if recordings_dir() is None:
            raise Error("Recording isn't set up on this server.", 404)
        return recordings_dir()

    @app.post("/api/rooms/{code}/recordings", dependencies=[Depends(new_night_check)])
    async def upload_recording(code: str, request: Request, display: str, song: int,
                               x_upload: str = Header("")):
        folder = recordings_on()
        kind = request.headers.get("content-type", "").split(";")[0].strip()
        ext = AUDIO_TYPES.get(kind)
        if ext is None:
            raise Error("Recordings must be audio/webm, audio/ogg or audio/mp4", 415)
        store.recordable_song(code, song)
        room = store.state(code)["code"]
        # How much this one may take: the most for one take, what's left of the room's share and
        # the server's, and never the last of the disk.
        mb = 1024 * 1024
        room_left = cfg.get("recordings_room_mb") * mb - store.recordings_bytes(room)
        server_left = int(cfg.get("recordings_max_gb") * 1024 * mb) - store.recordings_bytes()
        folder.mkdir(parents=True, exist_ok=True)
        disk_left = shutil.disk_usage(folder).free - FREE_DISK_FLOOR
        limits = [(cfg.get("recording_max_mb") * mb, "That recording is too big for this server"),
                  (room_left, "This room's recordings are full. The host can delete some to make room."),
                  (server_left, "The server's recordings are full."),
                  (disk_left, "The server is almost out of space.")]
        limit, too_big = min(limits, key=lambda item: item[0])
        if limit <= 0:
            raise Error(too_big, 507)
        claim = hub.claim_upload(code, display, x_upload, song)
        (folder / room).mkdir(parents=True, exist_ok=True)
        name = f"{room}/{song}-{secrets.token_hex(6)}{ext}"
        size = 0
        try:
            with open(folder / name, "wb") as out:
                async for chunk in request.stream():
                    hub.check_upload(code, display, song, claim)
                    size += len(chunk)
                    if size > limit:
                        raise Error(too_big, 413)
                    out.write(chunk)
            if size == 0:
                raise Error("The recording was empty")
            if ext == ".webm":
                await asyncio.to_thread(make_seekable, folder / name)
                size = (folder / name).stat().st_size
            hub.finish_upload(code, display, song, claim)
            recording = store.add_recording(code, song, name, size)
        except BaseException:
            quiet_unlink(folder / name)
            hub.release_upload(code, display, song, claim)
            raise
        return await changed(code, {"id": recording})

    @app.get("/api/rooms/{code}/recordings")
    def list_recordings(code: str, tok: Optional[str] = Depends(token)):
        recordings_on()
        return store.recordings(code, tok)

    @app.get("/api/rooms/{code}/recordings/{recording_id}/file")
    def recording_file(code: str, recording_id: int, tok: Optional[str] = Depends(token)):
        folder = recordings_on()
        name = store.recording_file(code, tok, recording_id)
        return FileResponse(folder / name, filename="KaraQueue " + Path(name).name)

    @app.delete("/api/rooms/{code}/recordings/{recording_id}", dependencies=[Depends(new_night_check)])
    async def remove_recording(code: str, recording_id: int, tok: Optional[str] = Depends(token)):
        recordings_on()
        drop_recording(store.remove_recording(code, tok, recording_id))
        return await changed(code)

    def drop_recording(name: str) -> None:
        """Delete a recording's file. Names come from the database (the server made them up), and
        anything that would land outside the recordings folder is left alone."""
        folder = recordings_dir()
        if folder is None:
            return
        path = folder / name
        # One stuck file shouldn't fail the request or keep the rest. Before Python 3.13 a
        # symlink loop makes resolve() raise RuntimeError, not OSError.
        try:
            path = path.resolve()
            if path.is_relative_to(folder.resolve()) and path != folder.resolve():
                path.unlink(missing_ok=True)
        except (OSError, RuntimeError) as exc:
            log.warning("Couldn't delete recording %s: %s", path, exc)

    # -- the admin page: settings for the whole server ---------------------------

    def sso_failed(target: Optional[str], reason: str) -> RedirectResponse:
        """Signing in with SSO is a page load, not an API call, so a failure goes back to the page it
        started from. That page asks /auth/oidc/session how it went and shows the reason."""
        response = RedirectResponse(("/admin" if target == "admin" else "/") + "#oidc=1", status_code=303)
        # The "!" tells it from a session token, which never has one.
        response.set_cookie(OIDC_SESSION_COOKIE, "!" + quote(reason, safe=""), max_age=60, httponly=True,
                            samesite="strict", path="/auth/oidc")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/auth/oidc/start", include_in_schema=False)
    def oidc_start(request: Request, target: str = "home"):
        if not oidc.enabled():
            raise Error("SSO isn't enabled on this server", 404)
        if target not in ("home", "admin"):
            raise Error("Choose the home or admin page", 400)
        home = cfg.get("public_url") or str(request.base_url).rstrip("/")
        uri = home + "/auth/oidc/callback"
        try:
            location, browser = oidc.start(uri, target)
        except Error as exc:
            return sso_failed(target, str(exc))
        response = RedirectResponse(location, status_code=303)
        response.set_cookie(OIDC_COOKIE, browser, max_age=OIDC_SECONDS, httponly=True,
                            secure=uri.startswith("https://"), samesite="lax", path="/auth/oidc")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/auth/oidc/callback", include_in_schema=False)
    def oidc_callback(request: Request, state: str = "", code: str = "", error: str = ""):
        if not oidc.enabled():
            raise Error("SSO isn't enabled on this server", 404)
        target = oidc.target(state)
        try:
            issuer, subject, name, role = oidc.finish(state, request.cookies.get(OIDC_COOKIE, ""), code, error)
            user_id = store.oidc_user(issuer, subject, name, role, hash_password(secrets.token_urlsafe(32)))
        except Error as exc:
            return sso_failed(target, str(exc))
        tok = store.start_staff_session(user_id, device(request.headers.get("user-agent", "")))
        # A short-lived, browser-bound handoff, not a token in a URL. The page moves it into the
        # same local storage used by password sign-in. A made-up fragment can't sign anyone in.
        response = RedirectResponse(("/admin" if target == "admin" else "/") + "#oidc=1", status_code=303)
        response.delete_cookie(OIDC_COOKIE, path="/auth/oidc")
        response.set_cookie(OIDC_SESSION_COOKIE, tok, max_age=60, httponly=True, samesite="strict",
                            secure=(cfg.get("public_url") or str(request.base_url)).startswith("https://"),
                            path="/auth/oidc")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.post("/auth/oidc/session", include_in_schema=False)
    def oidc_session(request: Request):
        if not oidc.enabled():
            raise Error("SSO isn't enabled on this server", 404)
        # A custom header forbids cross-site forms and fetches (there is no CORS grant).
        if request.headers.get("X-KaraQueue-OIDC") != "1":
            raise Error("Start signing in again", 403)
        tok = request.cookies.get(OIDC_SESSION_COOKIE, "")
        if tok.startswith("!"):  # from sso_failed
            response = JSONResponse({"detail": unquote(tok[1:])}, status_code=401)
        else:
            who = cfg.require(tok, role="host")
            response = JSONResponse({"token": tok, **who})
        response.headers["Cache-Control"] = "no-store"
        response.delete_cookie(OIDC_SESSION_COOKIE, path="/auth/oidc")
        return response

    def admin(tok: Optional[str] = Depends(token)) -> dict:
        return cfg.require(tok)

    @app.get("/api/admin/status")
    def admin_status():
        return {"setup": cfg.setup_token is not None, "password_env": cfg.password_from_env(), **oidc.public()}

    @app.post("/api/admin/login")
    def admin_login(body: PasswordIn, request: Request):
        """Admins sign in here for the admin page, and hosts to start rooms when that needs an account."""
        if oidc.only():
            raise Error("Use SSO to sign in on this server", 403)
        keys = [("address", address(request)),
                ("name", (body.name or "").strip().lower())]
        # The admin password (no name) locked by wrong tries from elsewhere still lets in an address
        # with none of its own, so strangers on the internet can't keep the admin locked out. Named
        # accounts keep their lock, or guessers would get one try per fresh address past the limit.
        logins.check(keys, spare_clean=not keys[1][1])
        if body.setup is not None:
            # First run: the one-time link from admin-setup-link.txt lets you pick a password.
            if not cfg.setup_token or not secrets.compare_digest(body.setup, cfg.setup_token):
                raise Error("That setup link has already been used or is out of date", 403)
            cfg.set_password(body.password)
            body.name = None
        tok = cfg.log_in(body.name, body.password, device(request.headers.get("user-agent", "")))
        if tok is None:
            logins.failed(keys)
            raise Error("Wrong name or password" if body.name else "Wrong password", 401)
        logins.passed(keys[1])
        return {"token": tok, **cfg.whoami(tok)}

    @app.post("/api/admin/logout")
    def admin_logout(tok: Optional[str] = Depends(token)):
        if tok:
            store.end_staff_sessions(token=tok)
        return {"ok": True}

    # Links an admin sends someone: to make an account (no password passed around), or to pick a
    # new one for a forgotten password. Each works once, and only for a while.

    # The link's secret rides in the body, never the URL, so access logs never hold a usable invite.

    @app.post("/api/invites/look")
    def invite_info(body: LinkIn):
        found = store.invite(body.link)
        if found is None:
            raise Error("That link has already been used or is out of date. Ask an admin for a new one.", 404)
        return {"role": found["role"], "name": found["name"]}

    @app.post("/api/invites/accept")
    def accept_invite(body: AcceptIn, request: Request):
        if oidc.only():
            raise Error("Use SSO to sign in on this server", 403)
        tok = cfg.accept_invite(body.link, body.password, body.name, device(request.headers.get("user-agent", "")))
        return {"token": tok, **cfg.whoami(tok)}

    @app.get("/api/admin/me")
    def admin_me(tok: Optional[str] = Depends(token)):
        return cfg.require(tok, role="host")

    @app.get("/api/admin/me/rooms")
    def my_rooms(tok: Optional[str] = Depends(token)):
        """The rooms the signed-in account started, for the home page. `account` is false for the
        built-in admin password, which isn't an account and so owns no rooms."""
        who = cfg.require(tok, role="host")
        return {"account": who["id"] is not None, "rooms": store.owned_rooms(who["id"])}

    @app.post("/api/admin/me/rooms/{code}/host")
    def my_room_host_key(code: str, tok: Optional[str] = Depends(token)):
        """A host key for one of your own rooms, for a device that didn't start it."""
        who = cfg.require(tok, role="host")
        return {"code": code.upper(), "host_token": store.owner_host_key(code, who["id"], tok)}

    def admin_state() -> dict:
        open_rooms = {c: len(s) for c, s in hub.rooms.items()}
        rooms = [{**r, "open": open_rooms.get(r["code"], 0), "screens": len(hub.displays.get(r["code"], {}))}
                 for r in store.rooms_overview()]
        lib, dl = library(), downloads()
        return {"settings": cfg.describe(), "startup": cfg.startup(), "rooms": rooms,
                "password_env": cfg.password_from_env(), "users": store.users(), "guests": store.guests(),
                "sessions": store.sessions(), "invites": store.invites(),
                "library": lib.counts() if lib else None,
                "downloads": dl.usage() if dl else None, "public": public.status(), "tunnel": tunnel.status()}

    @app.get("/api/admin")
    def admin_get(who: dict = Depends(admin)):
        return {**admin_state(), "me": who}

    @app.post("/api/admin/users", dependencies=[Depends(admin)])
    def admin_add_user(body: UserIn):
        cfg.add_user(body.name, body.role, body.password)
        return admin_state()

    @app.patch("/api/admin/users/{user_id}")
    def admin_change_user(user_id: int, body: UserChange, who: dict = Depends(admin)):
        cfg.update_user(who, user_id, body.name, body.role, body.disabled, body.password)
        return admin_state()

    @app.delete("/api/admin/users/{user_id}")
    def admin_delete_user(user_id: int, who: dict = Depends(admin)):
        cfg.delete_user(who, user_id)
        return admin_state()

    @app.post("/api/admin/invites")
    def admin_invite(body: InviteIn, request: Request, who: dict = Depends(admin)):
        """A link for someone else's phone, so like a co-host link it's built on the address guests use."""
        if (body.role is None) == (body.user is None):
            raise Error("Pick a role for a new account, or an account for a new password")
        if body.role is not None and body.role not in ("admin", "host"):
            raise Error("Role must be admin or host")
        invite = store.add_invite(who["name"], who["id"], body.role, body.user)
        return {"link": f"{guest_home(request)}/admin#invite={invite}", "invite": store.invite(invite)["id"], **admin_state()}

    @app.delete("/api/admin/invites/{invite_id}", dependencies=[Depends(admin)])
    def admin_cancel_invite(invite_id: str):
        store.cancel_invite(invite_id)
        return admin_state()

    @app.delete("/api/admin/sessions/{kind}/{session_id}", dependencies=[Depends(admin)])
    def admin_sign_out(kind: str, session_id: str):
        """Sign out one phone or computer."""
        if kind == "guest":
            store.end_guest_session(session=session_id)
        elif kind == "staff":
            store.end_staff_sessions(session=session_id)
        else:
            raise Error("No such kind of sign-in", 404)
        return admin_state()

    @app.delete("/api/admin/users/{user_id}/sessions")
    def admin_sign_out_user(user_id: int, who: dict = Depends(admin)):
        """Sign an account out everywhere (but not the admin doing it, on this device)."""
        store.end_staff_sessions(user_id, keep=who["session"] if who["id"] == user_id else None)
        return admin_state()

    @app.delete("/api/admin/guests/{guest_id}/sessions", dependencies=[Depends(admin)])
    def admin_sign_out_guest(guest_id: int):
        store.end_guest_sessions(guest_id)
        return admin_state()

    @app.get("/api/admin/guests", dependencies=[Depends(admin)])
    def admin_guests():
        return store.guests()

    @app.patch("/api/admin/guests/{guest_id}", dependencies=[Depends(admin)])
    def admin_change_guest(guest_id: int, body: GuestChange):
        fields = {}
        if body.disabled is not None:
            fields["disabled"] = int(body.disabled)
        if body.password is not None:
            fields["password"] = hash_password(body.password)
        store.update_guest(guest_id, **fields)
        return admin_state()

    @app.delete("/api/admin/guests/{guest_id}", dependencies=[Depends(admin)])
    def admin_delete_guest(guest_id: int):
        store.delete_guest(guest_id)
        return admin_state()

    @app.put("/api/admin/settings/{key}", dependencies=[Depends(admin)])
    def admin_set(key: str, body: ValueIn):
        cfg.set(key, body.value)
        sync_store()
        public_changed(key)
        return admin_state()

    @app.delete("/api/admin/settings/{key}", dependencies=[Depends(admin)])
    def admin_reset(key: str):
        cfg.reset(key)
        sync_store()
        public_changed(key)
        return admin_state()

    def public_changed(key: str) -> None:
        # Checked here and now, so the admin page shows how it went as soon as the setting's saved.
        # A failure lands in the status shown, not in a 500 for a setting that was saved fine.
        if key in PUBLIC_ACCESS:
            public.look()
            public.poke()  # and the thread works out its next look from the new settings
        if key in TUNNEL:
            tunnel.changed()
        if key == "phone_mics":
            from_thread.run(tell_every_room)

    async def tell_every_room() -> None:
        # Turned off, whoever is singing into a phone goes off now, and open pages drop the button.
        for code in list(hub.rooms):
            await hub.notify(code)

    @app.post("/api/admin/public/check", dependencies=[Depends(admin)])
    def admin_public_check():
        """Look up the address, send it to the provider and open the port again, right now."""
        public.look(force=True)
        return admin_state()

    @app.put("/api/admin/password")
    def admin_password(body: PasswordIn, who: dict = Depends(admin)):
        cfg.set_password(body.password, who)
        return {"ok": True}

    @app.delete("/api/admin/rooms/{code}", dependencies=[Depends(admin)])
    async def admin_delete_room(code: str):
        await delete_room(code)
        return admin_state()

    @app.post("/api/admin/library/rescan", dependencies=[Depends(admin)])
    def admin_rescan():
        if library() is None:
            raise Error("The song library is off", 404)
        library().counts(rescan=True)
        return admin_state()

    @app.delete("/api/admin/downloads", dependencies=[Depends(admin)])
    def admin_clear_downloads():
        if downloads() is None:
            raise Error("Downloading is off", 404)
        downloads().clear()
        return admin_state()

    # ---- The Library tab: folders, every song, downloaded songs, and disk space ----

    def folder_size(path: Optional[Path]) -> int:
        if path is None or not path.is_dir():
            return 0
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())

    def library_state() -> dict:
        lib, dl, rec = library(), downloads(), recordings_dir()
        # The saved-songs folder joins the library by its own setting, so Remove here can't take it out.
        chosen = {str(Path(f).resolve()) for f in cfg.get("media_dir").split(os.pathsep) if f}
        places = [{"label": f["key"], "kind": "library", "path": f["path"], "bytes": f["bytes"], "songs": f["songs"],
                   "exists": f["exists"], "rule": f["rule"], "saved": f["path"] not in chosen}
                  for f in (lib.folder_stats() if lib else [])]
        if dl:
            usage = dl.usage()
            places.append({"label": "Downloaded songs", "kind": "downloads", "path": str(dl.folder),
                           "bytes": usage["bytes"], "songs": usage["files"], "max_bytes": usage["max_bytes"], "exists": True})
        if rec:
            places.append({"label": "Recordings", "kind": "recordings", "path": str(rec), "bytes": folder_size(rec),
                           "exists": rec.is_dir()})
        # Free space once per disk, however many of the folders above share it.
        disks = {}
        for place in places:
            try:
                device = os.stat(place["path"]).st_dev
                usage = shutil.disk_usage(place["path"])
            except OSError:
                continue
            disk = disks.setdefault(device, {"paths": [], "free": usage.free, "total": usage.total})
            disk["paths"].append(place["label"])
        return {"places": places, "disks": list(disks.values()), "library": lib is not None, "downloads": dl is not None,
                "saving": can_save(), "lookup": cfg.get("song_lookup") != "off", "save_folder": str(save_folder()) if save_folder() else None,
                "search": bool(cfg.get("youtube_api_key") or dl or saver())}

    @app.get("/api/admin/library", dependencies=[Depends(admin)])
    def admin_library():
        return library_state()

    def set_folders(folders: list) -> None:
        cfg.set("media_dir", os.pathsep.join(folders))  # none left: the library is off

    @app.post("/api/admin/library/folders", dependencies=[Depends(admin)])
    def admin_add_folder(body: ValueIn):
        folder = str(body.value or "").strip()
        if not folder or os.pathsep in folder:
            raise Error("Type the full path of one folder on the server")
        current = [f for f in cfg.get("media_dir").split(os.pathsep) if f]
        set_folders(current + [folder])
        return library_state()

    @app.delete("/api/admin/library/folders", dependencies=[Depends(admin)])
    def admin_remove_folder(path: str):
        current = [f for f in cfg.get("media_dir").split(os.pathsep) if f]
        lib = library()
        keep = [f for f in current if f != path and (lib is None or str(Path(f).resolve()) != path)]
        if len(keep) == len(current):
            raise Error("That folder isn't in the library", 404)
        set_folders(keep)  # only stops using it: nothing on disk is touched
        return library_state()

    def the_library() -> Library:
        if library() is None:
            raise Error("The song library is off", 404)
        return library()

    @app.get("/api/admin/library/songs", dependencies=[Depends(admin)])
    def admin_library_songs(q: str = "", offset: int = 0):
        return the_library().songs(q[:200], max(0, offset))

    @app.patch("/api/admin/library/songs", dependencies=[Depends(admin)])
    def admin_fix_song(body: SongFix):
        lib = the_library()
        title = None if body.title is None else " ".join(body.title.split())[:200]
        if title == "":
            raise Error("A song needs a title")
        artist, entry = " ".join((body.artist or "").split())[:200], lib.get(body.id)
        if entry is None:
            raise Error("That song isn't in the library anymore", 404)
        store.save_library_edit(entry["file"], title, artist)  # saved first, so a fix shown is a fix kept
        try:
            entry = lib.rename(entry["id"], title, artist)
        except KeyError:  # deleted a moment ago
            raise Error("That song isn't in the library anymore", 404)
        return {"id": entry["id"], "title": entry["title"], "artist": entry["artist"], "edited": title is not None}

    @app.post("/api/admin/library/songs/fix", dependencies=[Depends(admin)])
    def admin_fix_songs(body: SongsFix):
        """One fix for many songs at once: everything by one artist, titles and artists the wrong way
        round, or back to what the file names say."""
        lib = the_library()
        artist = " ".join(body.artist.split())[:200]
        if body.action not in ("artist", "swap", "undo"):
            raise Error("Pick set artist, swap or undo")
        if body.action == "artist" and not artist:
            raise Error("Type the artist to set")
        plan = []
        for song in dict.fromkeys(body.ids):
            entry = lib.get(song)
            if entry is None:
                continue
            title, new_artist = entry["title"], artist
            if body.action == "swap":
                title, new_artist = entry["artist"], entry["title"]
                if not title:
                    continue  # nothing to swap in as the title
            if body.action == "undo":
                title = None
            plan.append((entry, title, new_artist))
        # Saved first, so fixes shown are fixes kept.
        store.save_library_edits([(entry["file"], title, artist) for entry, title, artist in plan])
        fixed = []
        for song, title, artist in [(entry["id"], title, artist) for entry, title, artist in plan]:
            try:
                entry = lib.rename(song, title, artist)
            except KeyError:
                continue  # deleted a moment ago
            fixed.append({"id": entry["id"], "title": entry["title"], "artist": entry["artist"], "edited": title is not None})
        return {"songs": fixed}

    @app.get("/api/admin/library/lookup", dependencies=[Depends(admin)])
    def admin_lookup(title: str, artist: str = ""):
        if cfg.get("song_lookup") == "off":
            raise Error("Song lookup is turned off in Settings", 404)
        return {"matches": lookup(title, artist)}

    def library_folder(path: str) -> str:
        lib = the_library()
        if path not in [str(f["root"]) for f in lib.folders]:
            raise Error("That folder isn't in the library", 404)
        return path

    @app.post("/api/admin/library/rules/preview", dependencies=[Depends(admin)])
    def admin_preview_rule(body: RuleIn):
        try:
            return the_library().preview(library_folder(body.folder), body.pattern)
        except ValueError as e:
            raise Error(str(e))

    @app.put("/api/admin/library/rules", dependencies=[Depends(admin)])
    def admin_save_rule(body: RuleIn):
        """A folder's naming rule. Songs an admin fixed by hand keep their fix."""
        folder, pattern = library_folder(body.folder), " ".join(body.pattern.split())
        rules = store.load_settings().get(RULES_KEY, {})
        rules = {p: r for p, r in rules.items() if str(Path(p).resolve()) != folder}
        if pattern:
            try:
                naming_rule(pattern)
            except ValueError as e:
                raise Error(str(e))
            rules[folder] = pattern
        store.save_setting(RULES_KEY, rules or None)
        the_library().set_rules(rules)
        return library_state()

    @app.delete("/api/admin/library/songs", dependencies=[Depends(admin)])
    def admin_delete_song(id: str):
        try:
            file = the_library().delete(id)
        except OSError:
            raise Error("The server can't delete that file. Is the folder read-only?", 409)
        if file is None:
            raise Error("That song isn't in the library anymore", 404)
        store.save_library_edit(file, None)
        return {"ok": True}

    @app.get("/api/admin/downloads", dependencies=[Depends(admin)])
    def admin_list_downloads():
        if downloads() is None:
            raise Error("Downloading is off", 404)
        files = downloads().songs()
        names = store.video_names([f["video_id"] for f in files])
        return [{**f, **names.get(f["video_id"], {"title": "", "artist": ""})} for f in files]

    @app.delete("/api/admin/downloads/{video_id}", dependencies=[Depends(admin)])
    def admin_delete_download(video_id: str):
        if downloads() is None or not downloads().delete(video_id):
            raise Error("That song isn't downloaded", 404)
        return {"ok": True}

    # ---- Saving YouTube songs into the library for good ----

    def start_save(body: SaveIn, room: Optional[str] = None) -> dict:
        save = saver()
        if save is None:
            raise Error("Saving songs needs a library folder and yt-dlp on the server", 404)
        video = youtube.video_id(body.video)
        if not video:
            raise Error("That isn't a YouTube link")
        if not readable(body.title):  # before it can use up one of the room's saves
            raise Error("Give the song a title")
        folder = save_folder()
        if not writable(folder):  # a page from before the folder went read-only can still ask
            raise Error("The folder for saved songs is read-only. An admin can pick another one in Settings.", 409)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            log.exception("Can't save into %s", folder)
            raise Error("The folder for saved songs isn't usable. The server log says why.", 500)
        # Only a new save counts against the room's hour: not one that's saved, or on its way.
        on_its_way = (save.jobs.get(video) or {}).get("state") in ("waiting", "saving")
        if room and not on_its_way and not save.saved(folder, video):
            save.check_room()  # a full queue turns it away without using up one of the room's saves
            if not one_more(room, limit="saves_per_hour"):
                raise Error("This room has saved a lot this hour. Try again later.", 429)
        dl = downloads()

        def done() -> None:
            lib = library()
            if lib:
                lib.scanned = 0.0  # the next search looks again and finds it
        return save.save(folder, video, body.title[:200], (body.artist or "")[:200], room=room,
                         cached=dl.ready(video) if dl else None, done=done)

    def host_saves(code: str, tok: Optional[str]) -> None:
        store.require_host(code, tok)
        if cfg.get("who_saves") != "hosts":
            raise Error("Only admins can save songs on this server", 403)

    @app.post("/api/rooms/{code}/saves")
    def room_save(code: str, body: SaveIn, tok: Optional[str] = Depends(token)):
        host_saves(code, tok)
        return start_save(body, room=code.upper())

    @app.get("/api/rooms/{code}/saves")
    def room_saves(code: str, tok: Optional[str] = Depends(token)):
        host_saves(code, tok)
        return saver().list(code.upper()) if saver() else []

    @app.get("/api/admin/youtube", dependencies=[Depends(admin)])
    def admin_search(q: str = ""):
        return search_youtube(q)

    @app.post("/api/admin/saves", dependencies=[Depends(admin)])
    def admin_save(body: SaveIn):
        return start_save(body)

    @app.get("/api/admin/saves", dependencies=[Depends(admin)])
    def admin_saves():
        return saver().list() if saver() else []

    async def read(ws: WebSocket) -> Optional[dict]:
        """The next message, or None when it's too long or isn't a JSON object. A phone's sound (the
        only thing sent as bytes) goes straight on to its screen."""
        await asyncio.sleep(0)  # with messages queued up, receive() never gives the other rooms a turn
        event = await ws.receive()
        if event["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(event.get("code") or 1000)
        if event.get("bytes") is not None:
            await hub.phones.sound(ws.path_params["code"], ws, event["bytes"])
            return None
        text = event.get("text") or ""
        if len(text) > 10000:
            return None
        try:
            message = json.loads(text)
        except ValueError:
            return None
        return message if isinstance(message, dict) else None

    def belongs(code: str, message: dict) -> bool:
        """Whether a socket's message shows it's signed in to the room, or is a screen the host let in."""
        if any(isinstance(tok, str) and signed_in(code, tok) for tok in (message.get("token"), message.get("host"))):
            return True
        display, key = message.get("display"), message.get("key")
        return isinstance(display, dict) and isinstance(key, str) and let_in(code, str(display.get("id", "")), key)

    async def proof(ws: WebSocket, code: str) -> Optional[dict]:
        """The first message showing the socket belongs in the room, or None. A room that doesn't
        exist takes the same path and the same time, so the answer never says which codes are real."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + PROOF_SECONDS
        for _ in range(5):  # the page's sign-in, then a screen's hello; a few to spare
            try:
                message = await asyncio.wait_for(read(ws), deadline - loop.time())
            except asyncio.TimeoutError:
                return None
            if message and await asyncio.to_thread(belongs, code, message):
                return message
        return None

    @app.websocket("/ws/{code}")
    async def socket(ws: WebSocket, code: str):
        # The server pushes "something changed" and clients refetch what they're allowed to see.
        # A client can say back only five things: who it's signed in as (read only past the wrong code
        # limit), a screen describing itself, the host asking for mic levels, a singer's phone asking to
        # follow the song's clock for its lyrics view, or a phone being the mic (phonemic.py).
        # Accepting before closing lets the page see why (closing first reaches it as 1006).
        scale, who = cfg.get("rate_limit"), address(ws)
        ws.state.address = who
        await ws.accept()
        if scale > 0 and sockets_from.get(who, 0) >= max(1, round(SOCKETS * scale)):
            await ws.close(code=4429)
            return
        sockets_from[who] = sockets_from.get(who, 0) + 1
        try:
            message = None
            # Past the limit, right and wrong codes get the same answer, or guessing could carry on
            # here. The room's own phones and screens say who they are and keep their sockets.
            if limiter.full("miss", who, scale):
                message = await proof(ws, code)
                if message is None:
                    await ws.close(code=4429)
                    return
            try:
                store.state(code)
            except NoRoom as e:
                limiter.add("miss", who, item=e.tried)
                await ws.close(code=4404)
                return
            if not hub.connect(code, ws):
                await ws.close(code=1013)  # "try again later": the room has too many open connections
                return
            app.state.open_sockets += 1
            try:
                while True:
                    if message:
                        await hub.receive(code, ws, message, who, lambda: limiter.take("pair", who, scale),
                                          cfg.get("screens_per_address"), lambda: limiter.take("mic", who, scale))
                    message = await read(ws)
            finally:
                # Run the goodbye broadcast as its own task: a client dropping mid-broadcast cancels this
                # handler, and must not leave the room half told. The count falls only once it is done.
                leaving = asyncio.ensure_future(hub.disconnect(code, ws))
                leaving.add_done_callback(lambda _t: setattr(app.state, "open_sockets", app.state.open_sockets - 1))
                await asyncio.shield(leaving)
        except WebSocketDisconnect:
            pass
        finally:
            sockets_from[who] -= 1
            if not sockets_from[who]:
                del sockets_from[who]

    @app.get("/")
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/admin")
    def admin_page():
        return FileResponse(STATIC / "admin.html")

    @app.get("/r/{code}")
    def singer_page(code: str):
        return FileResponse(STATIC / "room.html")

    @app.get("/r/{code}/host")
    def host_page(code: str):
        return FileResponse(STATIC / "host.html")

    @app.get("/r/{code}/screen")
    def screen_page(code: str):
        return FileResponse(STATIC / "screen.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def server_options(env=os.environ) -> dict:
    """How uvicorn runs the app, for the `karaqueue` command and the desktop app."""
    # Client addresses come from X-Forwarded-For only when the request came from one of these
    # (comma-separated addresses or networks, or * for any). The rate limits depend on it.
    # Clients only ever send the server short JSON over the socket, or a phone's sound in small pieces.
    return dict(ws_max_size=16 * 1024, host=env.get("KARAQUEUE_HOST", "0.0.0.0"),
                port=int(env.get("KARAQUEUE_PORT", "8000")), proxy_headers=True,
                forwarded_allow_ips=env.get("KARAQUEUE_TRUSTED_PROXIES") or "127.0.0.1",
                # A TV mid-song holds a stream open; don't let that stall a restart.
                timeout_graceful_shutdown=5)


def main() -> None:
    import uvicorn

    uvicorn.run("karaqueue.app:create_app", factory=True, **server_options())
