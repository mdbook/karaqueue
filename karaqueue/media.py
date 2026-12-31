"""A folder of karaoke songs on the server's own disk, so the party works with no internet.

Three kinds of song live here:
- files a browser plays as they are (mp4, webm, mp3...),
- MP3+CDG pairs, the classic karaoke disc format, loose or zipped, drawn on the screen by kq-cdg.js,
- older video files (avi, mpg, wmv...) that ffmpeg converts on the fly, if it's installed.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Iterator, Optional

from .store import Error

PLAYABLE = {".mp4", ".m4v", ".webm", ".mov", ".mkv", ".ogv", ".mp3", ".m4a", ".ogg", ".wav", ".flac"}
CDG_AUDIO = (".mp3", ".m4a", ".ogg", ".wav", ".flac")
CONVERT = {".avi", ".mpg", ".mpeg", ".wmv", ".flv", ".vob", ".ts", ".3gp", ".divx", ".asf", ".m2ts"}
AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".wav": "audio/wav",
               ".flac": "audio/flac"}
# "(Karaoke Version)", "[Karaoke]", "(With Lyrics)" and friends add nothing to a title.
NOISE = re.compile(r"\s*[\(\[][^\)\]]*(karaoke|lyrics|instrumental|version|hd)[^\)\]]*[\)\]]", re.I)
# Disc codes from karaoke libraries, like "SC8123-05", "SF001-01" or "SC8123". A short number needs its
# track number, since U2, UB40 and Blink 182 are bands.
DISC = re.compile(r"^[A-Z]{1,5}(\s?\d\w*-\d[\w-]*|\d{3}[\w-]*)$", re.I)
# The " [dQw4w9WgXcQ]" yt-dlp and saved YouTube songs end with.
VIDEO_TAG = re.compile(r"\s*\[[A-Za-z0-9_-]{11}\]$")
# What nobody types the same way twice: phones put in curly apostrophes, file names mostly have straight ones.
APOSTROPHES = dict.fromkeys(map(ord, "'\u2019\u2018\u02bc`\u00b4"))
# How Python spells a byte in a file name that isn't UTF-8, from the days before it.
OLD_BYTE = re.compile("[\udc80-\udcff]")


def folded(text: str) -> str:
    """Text the way a search compares it: no apostrophes, accents or capitals. File names copied from
    a Mac can spell é as an e with a loose accent after it, which looks the same and isn't."""
    text = unicodedata.normalize("NFKD", text.translate(APOSTROPHES)).casefold()
    return text if text.isascii() else "".join(c for c in text if not unicodedata.combining(c))


def plain(path: str) -> str:
    """A path that can go in a reply or the database, and still tells every file apart. Only names
    that aren't UTF-8 change."""
    return path.encode(errors="backslashreplace").decode()


def shown(name: str) -> str:
    """A file name for people to read. One that isn't UTF-8 most likely comes from an old Windows PC."""
    name = OLD_BYTE.sub(lambda m: bytes([ord(m[0]) & 0xFF]).decode("cp1252", "replace"), name)
    return name.encode(errors="replace").decode()


def parse(name: str) -> tuple:
    """Guess (title, artist) from a file name like "Artist - Title (Karaoke).mp4"."""
    stem = NOISE.sub("", VIDEO_TAG.sub("", Path(name).stem).replace("_", " ")).strip()
    parts = [p.strip() for p in re.split(r"\s+-\s+", stem) if p.strip()]
    if len(parts) > 2 and DISC.match(parts[0]):
        parts = parts[1:]
    if len(parts) >= 2:
        return " - ".join(parts[1:]), parts[0]
    return stem, ""


# Naming rules: a pattern like "{artist} - {title}" or "{artist}/{title}" that reads a folder's
# file names. {skip} matches a part to leave out, like a disc code or a track number.
RULE_PART = re.compile(r"\{(\w+)\}")


def naming_rule(pattern: str) -> list:
    """A pattern -> one (start, [(part, text after it)...], last part, end) per "/"-separated piece,
    read against the end of a song's path inside its folder, without the extension. Spaces match any
    run of spaces. Each part runs up to the first place the text after it shows up, so a name is read
    in one pass however many parts a pattern has (a regex of lazy parts backtracks badly on misses)."""
    pattern = " ".join(pattern.split()).strip("/ ")
    names = RULE_PART.findall(pattern)
    for name in names:
        if name not in ("artist", "title", "skip"):
            raise ValueError(f"There's no {{{name}}}. Use {{artist}}, {{title}} and {{skip}}.")
    if names.count("title") != 1 or names.count("artist") > 1:
        raise ValueError("A pattern needs {title} once, and {artist} at most once")
    find = lambda text, end="": re.compile(re.escape(text) + end, re.I)
    pieces = []
    for piece in pattern.split("/"):
        texts, parts = RULE_PART.split(piece.strip())[::2], RULE_PART.findall(piece)
        if "" in texts[1:-1]:
            raise ValueError("Put something between two parts, like {artist} - {title}")
        if not parts:
            pieces.append((find(texts[0], r"\Z"), [], None, None))
            continue
        middle = list(zip(parts[:-1], map(find, texts[1:-1])))
        pieces.append((find(texts[0]), middle, parts[-1], find(texts[-1], r"\Z")))
    return pieces


def read_piece(piece: tuple, text: str) -> Optional[dict]:
    """The parts one piece of a naming rule reads from one folder or file name, or None."""
    start, middle, last, end = piece
    found = start.match(text)
    if not found or last is None:
        return {} if found else None
    out, pos = {}, found.end()
    for name, after in middle:
        found = after.search(text, pos + 1)
        if not found:
            return None
        out[name], pos = text[pos:found.start()], found.end()
    found = end.search(text, pos + 1)
    if not found:
        return None
    out[last] = text[pos:found.start()]
    return out if all(v.strip() for v in out.values()) else None


def by_rule(rule: list, rel: str) -> Optional[tuple]:
    """(title, artist) a naming rule reads from a song's path, or None if it doesn't fit."""
    folder, _, name = rel.rpartition("/")
    stem = NOISE.sub("", VIDEO_TAG.sub("", Path(name).stem).replace("_", " ")).strip()
    names = [" ".join(n.split()) for n in (folder.split("/") if folder else []) + [stem]]
    if len(names) < len(rule):
        return None
    found = {}
    for piece, text in zip(rule, names[-len(rule):]):
        got = read_piece(piece, text)
        if got is None:
            return None
        found.update(got)
    return " ".join(found["title"].split()), " ".join(found.get("artist", "").split())


MUSICBRAINZ = "https://musicbrainz.org/ws/2/recording"
USER_AGENT = "KaraQueue/2 (https://github.com/mdbook/karaqueue)"  # MusicBrainz asks every app to name itself
_asked = [0.0]
_asking = threading.Lock()


def lookup(title: str, artist: str = "", limit: int = 8) -> list:
    """Real titles and artists from MusicBrainz that match what a song is called now."""
    title, artist = " ".join(title.split())[:120], " ".join(artist.split())[:120]
    if not title:
        raise Error("Type a title to look up")
    quote = lambda s: '"' + s.replace("\\", " ").replace('"', " ") + '"'
    query = f"recording:{quote(title)}" + (f" AND artist:{quote(artist)}" if artist else "")
    url = MUSICBRAINZ + "?" + urllib.parse.urlencode({"query": query, "fmt": "json", "limit": 25})
    with _asking:  # MusicBrainz allows about one request a second from each server
        time.sleep(max(0.0, _asked[0] + 1 - time.monotonic()))
        _asked[0] = time.monotonic()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=8) as res:
                data = json.load(res)
        except Exception:
            raise Error("MusicBrainz isn't answering right now", 502)
    if not isinstance(data, dict):
        raise Error("MusicBrainz sent back something odd", 502)
    seen, out = set(), []
    for rec in data.get("recordings", []):
        name = "".join(c.get("name", "") + c.get("joinphrase", "") for c in rec.get("artist-credit", [])).strip()
        key = (rec.get("title", "").lower(), name.lower())
        if not rec.get("title") or key in seen:
            continue
        seen.add(key)
        year = min((r.get("date", "")[:4] for r in rec.get("releases", []) if r.get("date")), default="")
        out.append({"title": rec["title"], "artist": name, "year": year})
        if len(out) == limit:
            break
    return out


def zip_pair(path: Path) -> Optional[tuple]:
    """(audio member, cdg member) if this zip is an MP3+CDG pair, else None."""
    try:
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
    except (zipfile.BadZipFile, OSError):
        return None
    cdg = next((n for n in names if n.lower().endswith(".cdg")), None)
    audio = next((n for n in names if n.lower().endswith(CDG_AUDIO)), None)
    return (audio, cdg) if cdg and audio else None


def folder_keys(paths: list) -> list:
    """A short, readable name per folder for song ids: its own name, numbered if two match."""
    keys = []
    for path in paths:
        base = re.sub(r"[^\w.-]+", "-", Path(path).name).strip("-") or "library"
        key, n = base, 2
        while key in keys:
            key, n = f"{base}-{n}", n + 1
        keys.append(key)
    return keys


def file_there(path: Path) -> bool:
    """is_file(), but a file we can't get at (no permission, a network drive that dropped) isn't
    there, where is_file() raises for some of those."""
    try:
        return path.is_file()
    except OSError:
        return False


PATIENCE = 0.5  # seconds a request waits for a new look at the folders before it goes by the last one


class Library:
    """One or more folders of songs. With one folder a song's id is its path inside it; with
    several it's "<folder name>/<path>", and an old bare path still finds its song."""
    # ponytail: looks through every folder again at most once a minute, and searches in memory.
    # Fine for tens of thousands of files; add a proper index if libraries get bigger.
    def __init__(self, roots: str, rescan_after: float = 60, ffmpeg: Optional[str] = "ffmpeg",
                 edits: Optional[dict] = None, rules: Optional[dict] = None,
                 save_edits: Optional[Callable[[list], None]] = None):
        paths = [p for p in roots.split(os.pathsep) if p.strip()]
        self.folders = [{"key": key, "root": Path(p).resolve()} for key, p in zip(folder_keys(paths), paths)]
        self.root = self.folders[0]["root"]
        self.rescan_after = rescan_after
        self.ffmpeg = shutil.which(ffmpeg) if ffmpeg else None
        # A song's file -> (title, artist) an admin fixed. Not by song id: ids change when a second
        # folder is added or removed, and the fixes would come loose.
        self.edits = dict(edits or {})
        self.save_edits = save_edits  # keeps converted fixes: takes (song, title, artist), title None to forget
        self._convert_edits()
        self.rules: dict = {}  # folder path -> naming rule pattern
        self.set_rules(rules or {})
        self.entries: dict = {}
        self.by_rel: dict = {}
        self.zips: dict = {}  # zip file -> (its size and time, what zip_pair said), so only new ones get opened
        self.scanned = 0.0
        self.lock = threading.Lock()  # held while looking through the folders, and to change what's listed

    def _convert_edits(self) -> None:
        """Move fixes saved by song id, as older versions did, to the song's file. An id is read the
        way ids work with the folders there are now, then the way they work with one folder or
        several, for fixes that came loose before. One whose file isn't there (a drive that's
        unplugged, a folder that was removed) waits for the next try."""
        old = [song for song in self.edits if not os.path.isabs(song)]
        if not old:
            return
        whole = lambda song: [f["root"] / song for f in self.folders]
        keyed = lambda song: [f["root"] / song[len(f["key"]) + 1:] for f in self.folders
                              if song.startswith(f["key"] + "/")]
        changes = []
        # Every fix that reads right today goes first, so one that came loose can't replace it.
        for places in ((keyed, whole) if len(self.folders) > 1 else (whole, keyed)):
            for song in old:
                path = next((str(p) for p in places(song) if file_there(p)), None) if song in self.edits else None
                if path is None:
                    continue
                fix = self.edits.pop(song)
                changes.append((song, None, None))
                if path not in self.edits:
                    self.edits[path] = fix
                    changes.append((path, *fix))
        if changes and self.save_edits:
            self.save_edits(changes)

    def set_rules(self, rules: dict) -> None:
        """Naming rules by folder path. Bad patterns are left out, so a typo can't empty the library."""
        compiled = {}
        for path, pattern in rules.items():
            try:
                compiled[str(Path(path).resolve())] = (pattern, naming_rule(pattern))
            except ValueError:
                continue
        self.rules = compiled
        self.scanned = 0.0

    def guess(self, root: Path, rel: str) -> tuple:
        """(title, artist) for a file, from its folder's naming rule or else from its name."""
        rule = self.rules.get(str(root))
        rel = shown(rel)
        return (rule and by_rule(rule[1], rel)) or parse(rel.rpartition("/")[2])

    def _scan(self) -> None:
        """Have a list that's at most about a minute old. Only the first look, or one somebody asked for
        (`scanned` back at 0), is always waited for. A later one can take a while on a network drive, and
        the song that's on can't wait for that: the last list does until the new one is there."""
        if not self.scanned:
            with self.lock:
                if not self.scanned:
                    self._look()
        elif self._old() and not self.lock.locked():
            look = threading.Thread(target=self._look_again, name="library", daemon=True)
            look.start()
            look.join(PATIENCE)

    def _old(self) -> bool:
        return time.monotonic() - self.scanned >= self.rescan_after

    def _look_again(self) -> None:
        with self.lock:
            if self._old():
                self._look()

    def _look(self) -> None:
        """Go through the folders and list what's there. Called with the lock held."""
        asked = self.scanned
        self._convert_edits()
        entries, by_rel, zips = {}, {}, {}
        several = len(self.folders) > 1
        for folder in self.folders:
            root, prefix = folder["root"], folder["key"] + "/" if several else ""
            for here, dirs, files in os.walk(root):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                here = Path(here)
                cdgs = {Path(n).stem.lower(): n for n in files if n.lower().endswith(".cdg")}
                for name in files:
                    suffix = Path(name).suffix.lower()
                    if name.startswith("."):
                        continue
                    entry = None
                    if suffix in PLAYABLE:
                        entry = {"kind": "file"}
                        cdg = cdgs.get(Path(name).stem.lower()) if suffix in CDG_AUDIO else None
                        if cdg:
                            entry = {"kind": "cdg", "cdg": here / cdg}
                    elif suffix in CONVERT and self.ffmpeg:
                        entry = {"kind": "convert"}
                    elif suffix == ".zip":
                        pair = self._zip_pair(here / name, zips)
                        if pair:
                            entry = {"kind": "zip", "audio": pair[0], "cdg": pair[1]}
                    if entry is None:
                        continue
                    rel = (here / name).relative_to(root).as_posix()
                    try:
                        size = (here / name).stat().st_size + (entry["cdg"].stat().st_size if entry["kind"] == "cdg" else 0)
                    except OSError:
                        continue
                    file = plain(str(here / name))
                    title, artist = self.edits.get(file) or self.guess(root, rel)
                    rel = plain(rel)
                    entries[prefix + rel] = self._findable({
                        "id": prefix + rel, "title": title, "artist": artist, "folder": folder["key"], "root": root,
                        "path": here / name, "file": file, "bytes": size, **entry})
                    by_rel.setdefault(rel, prefix + rel)
        self.entries, self.by_rel, self.zips = entries, by_rel, zips
        if self.scanned == asked:  # not if another look was asked for meanwhile
            self.scanned = time.monotonic()

    def _zip_pair(self, path: Path, zips: dict) -> Optional[tuple]:
        """zip_pair(), without opening a zip that hasn't changed since the last look: on a network drive
        that takes longer than everything else together."""
        try:
            now = path.stat()
        except OSError:
            return None
        mark = (now.st_size, now.st_mtime_ns)
        old = self.zips.get(path)
        pair = old[1] if old and old[0] == mark else zip_pair(path)
        if pair:  # one that couldn't be read gets another try next time
            zips[path] = (mark, pair)
        return pair

    @staticmethod
    def _findable(entry: dict) -> dict:
        """The entry, with the text searches look through."""
        entry["text"] = folded(entry["title"] + " " + entry["artist"] + " " + entry["id"])
        return entry

    def search(self, query: str, limit: int = 25) -> list:
        self._scan()
        words = folded(query).split()
        if not words:
            return []
        hits = [e for e in self.entries.values() if all(w in e["text"] for w in words)]
        hits.sort(key=lambda e: (e["artist"].lower(), e["title"].lower()))
        return [{"id": e["id"], "title": e["title"], "artist": e["artist"]} for e in hits[:limit]]

    # -- for the admin page --------------------------------------------------------

    def songs(self, query: str = "", offset: int = 0, limit: int = 100) -> dict:
        """Every song matching `query` (all of them when it's empty), a page at a time."""
        self._scan()
        words = folded(query).split()
        hits = [e for e in self.entries.values() if all(w in e["text"] + " " + e["kind"] for w in words)]
        hits.sort(key=lambda e: (e["artist"].lower(), e["title"].lower(), e["id"]))
        return {"total": len(hits), "songs": [
            {"id": e["id"], "title": e["title"], "artist": e["artist"], "kind": e["kind"], "folder": e["folder"],
             "bytes": e["bytes"], "edited": e["file"] in self.edits} for e in hits[offset:offset + limit]]}

    def folder_stats(self) -> list:
        self._scan()
        out = []
        for folder in self.folders:
            mine = [e for e in self.entries.values() if e["root"] == folder["root"]]
            rule = self.rules.get(str(folder["root"]))
            out.append({"key": folder["key"], "path": str(folder["root"]), "exists": folder["root"].is_dir(),
                        "songs": len(mine), "bytes": sum(e["bytes"] for e in mine), "rule": rule[0] if rule else ""})
        return out

    def preview(self, path: str, pattern: str, limit: int = 12) -> dict:
        """What a naming rule would call a folder's songs: how many it fits, and a few examples."""
        rule = naming_rule(pattern)
        self._scan()
        mine = sorted((e for e in self.entries.values() if str(e["root"]) == path), key=lambda e: e["id"])
        fits, examples, misses = 0, [], []
        for entry in mine:
            rel = shown(entry["path"].relative_to(entry["root"]).as_posix())
            found = by_rule(rule, rel)
            if found is None:
                misses.append(rel)
                continue
            fits += 1
            if len(examples) < limit:
                examples.append({"file": rel, "title": found[0], "artist": found[1], "edited": entry["file"] in self.edits})
        # A file the rule doesn't fit keeps the name KaraQueue guesses from it.
        return {"songs": len(mine), "fits": fits, "examples": examples, "misses": misses[:5]}

    def rename(self, song: str, title: Optional[str], artist: str = "") -> dict:
        """Fix a song's title and artist (title None goes back to what the file name says)."""
        self._scan()
        with self.lock:  # a look that's under way would put the old name back
            entry = self._find(song)
            if entry is None:
                raise KeyError(song)
            if title is None:
                self.edits.pop(entry["file"], None)
                title, artist = self.guess(entry["root"], entry["path"].relative_to(entry["root"]).as_posix())
            else:
                self.edits[entry["file"]] = (title, artist)
            entry["title"], entry["artist"] = title, artist
            return self._findable(entry)

    def delete(self, song: str) -> Optional[str]:
        """Delete a song's file (and its lyrics file). Returns what its fix was saved under, or None if unknown."""
        entry = self.get(song)
        if entry is None:
            return None
        entry["path"].unlink(missing_ok=True)
        if entry["kind"] == "cdg":
            entry["cdg"].unlink(missing_ok=True)
        with self.lock:
            self.entries.pop(entry["id"], None)
            self.edits.pop(entry["file"], None)
        return entry["file"]

    def counts(self, rescan: bool = False) -> dict:
        """How many songs of each kind the library has, for the admin page."""
        if rescan:
            self.scanned = 0.0
        self._scan()
        counts: dict = {}
        for entry in self.entries.values():
            counts[entry["kind"]] = counts.get(entry["kind"], 0) + 1
        return counts

    def get(self, rel: Optional[str]) -> Optional[dict]:
        if not rel:
            return None
        self._scan()
        return self._find(rel)

    def _find(self, rel: str) -> Optional[dict]:
        found = self.entries.get(rel) or self.entries.get(self.by_rel.get(rel, ""))
        if found is None and len(self.folders) == 1:
            # Queued while there was another folder too, so it still has this one's name in front.
            found = self.entries.get(rel.removeprefix(self.folders[0]["key"] + "/"))
        return found

    @staticmethod
    def _inside(root: Path, path: Path) -> Optional[Path]:
        path = path.resolve()
        return path if root in path.parents and path.is_file() else None

    def path(self, rel: str) -> Optional[Path]:
        """The file on disk, but only for something we listed ourselves."""
        entry = self.get(rel)
        return self._inside(entry["root"], entry["path"]) if entry else None

    def cdg_path(self, rel: str) -> Optional[Path]:
        entry = self.get(rel)
        return self._inside(entry["root"], entry["cdg"]) if entry and entry["kind"] == "cdg" else None

    def zip_member(self, rel: str, part: str) -> Optional[tuple]:
        """(bytes, media type) of the audio or the graphics inside a zipped MP3+CDG."""
        entry = self.get(rel)
        path = self.path(rel)
        if not entry or entry["kind"] != "zip" or path is None:
            return None
        member = entry["cdg"] if part == "cdg" else entry["audio"]
        # ponytail: reads the member into memory, a few MB per song. Fine for a party.
        with zipfile.ZipFile(path) as z:
            data = z.read(member)
        kind = "application/octet-stream" if part == "cdg" else \
            AUDIO_TYPES.get(Path(member).suffix.lower(), "audio/mpeg")
        return data, kind

    def _h264(self) -> list:
        # Distro ffmpeg builds often leave out libx264 for licensing reasons but ship OpenH264.
        if not hasattr(self, "_encoder"):
            out = subprocess.run([self.ffmpeg, "-hide_banner", "-encoders"],
                                 capture_output=True, text=True).stdout
            self._encoder = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"] if " libx264 " in out \
                else ["-c:v", "libopenh264", "-b:v", "4M"]
        return self._encoder

    def convert(self, rel: str) -> Iterator[bytes]:
        """Stream an old video format as fragmented MP4 that any browser plays."""
        path = self.path(rel)
        proc = subprocess.Popen(
            [self.ffmpeg, "-loglevel", "error", "-i", str(path), *self._h264(), "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "160k", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
             "-f", "mp4", "pipe:1"],
            stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            while True:
                chunk = proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            proc.kill()
            proc.wait()
