"""Download the programs the desktop app carries, for the system this runs on, into
desktop-build/build/tools: ffmpeg (from the imageio-ffmpeg wheel), deno (from the deno wheel,
for yt-dlp's YouTube support) and cloudflared (from Cloudflare's releases). yt-dlp itself is
built into the app as a second program, see karaqueue.spec.

Versions are pinned here, and the SHA-256 of every download in tools.sha256. One that doesn't
match, or has no hash there, stops the build. To bump a version, change it here, run
python desktop-build/fetch_tools.py --pin, and review and commit tools.sha256.

Run: python desktop-build/fetch_tools.py
"""
from __future__ import annotations

import hashlib
import io
import json
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

DENO = "deno==2.9.8"
FFMPEG = "imageio-ffmpeg==0.8.1"
CLOUDFLARED = "2026.10.7"
CLOUDFLARED_ASSETS = ("cloudflared-windows-amd64.exe", "cloudflared-darwin-arm64.tgz", "cloudflared-darwin-amd64.tgz",
                      "cloudflared-linux-arm64", "cloudflared-linux-amd64")
PINS = Path(__file__).parent / "tools.sha256"
OUT = Path(__file__).parent / "build" / "tools"
EXE = ".exe" if sys.platform.startswith("win") else ""


def cloudflared_asset() -> str:
    arm = platform.machine().lower() in ("arm64", "aarch64")
    if sys.platform.startswith("win"):
        return "cloudflared-windows-amd64.exe"
    if sys.platform == "darwin":
        return f"cloudflared-darwin-{'arm64' if arm else 'amd64'}.tgz"
    return f"cloudflared-linux-{'arm64' if arm else 'amd64'}"


def cloudflared_pin(asset: str) -> str:
    return f"cloudflared=={CLOUDFLARED}/{asset}"


def pinned(name: str) -> set:
    """The hashes a download may have. A wheel has one for each system it's built for."""
    lines = [line.split() for line in PINS.read_text(encoding="utf-8").splitlines() if not line.startswith("#")]
    found = {line[0] for line in lines if line[1:] == [name]}
    if not found:
        raise SystemExit(f"No SHA-256 for {name} in {PINS.name}. Run fetch_tools.py --pin, then review and commit it.")
    return found


def checked(name: str, data: bytes) -> bytes:
    digest = hashlib.sha256(data).hexdigest()
    if digest not in pinned(name):
        raise SystemExit(f"{name} doesn't match its SHA-256 in {PINS.name} (got {digest}). Not using it.")
    return data


def get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as reply:
        return reply.read()


def get_cloudflared(asset: str) -> bytes:
    return get(f"https://github.com/cloudflare/cloudflared/releases/download/{CLOUDFLARED}/{asset}")


def wheel_member(requirement: str, pick) -> bytes:
    """One file out of the wheel pip picks for this system."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([sys.executable, "-m", "pip", "download", "-q", "--no-deps", "--only-binary", ":all:",
                        "-d", tmp, requirement], check=True)
        wheel = checked(requirement, next(Path(tmp).glob("*.whl")).read_bytes())
        with zipfile.ZipFile(io.BytesIO(wheel)) as z:
            name = next(n for n in z.namelist() if pick(n))
            return z.read(name)


def save(name: str, data: bytes) -> None:
    path = OUT / (name + EXE)
    path.write_bytes(data)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(f"{path.name}: {len(data) // 1024 // 1024} MB")


def pin() -> None:
    """Write tools.sha256 for the versions above, for every system at once."""
    lines = ["# SHA-256 of what fetch_tools.py downloads. Written by fetch_tools.py --pin; review before committing."]
    for requirement in (FFMPEG, DENO):
        name, version = requirement.split("==")
        files = json.loads(get(f"https://pypi.org/pypi/{name}/{version}/json"))["urls"]
        lines += sorted(f"{f['digests']['sha256']}  {requirement}" for f in files if f["packagetype"] == "bdist_wheel")
    for asset in CLOUDFLARED_ASSETS:
        lines.append(f"{hashlib.sha256(get_cloudflared(asset)).hexdigest()}  {cloudflared_pin(asset)}")
    PINS.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    asset = cloudflared_asset()
    for name in (FFMPEG, DENO, cloudflared_pin(asset)):
        pinned(name)  # before downloading anything
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    save("ffmpeg", wheel_member(FFMPEG, lambda n: "/binaries/ffmpeg-" in n))
    save("deno", wheel_member(DENO, lambda n: ".data/scripts/deno" in n))
    data = checked(cloudflared_pin(asset), get_cloudflared(asset))
    if asset.endswith(".tgz"):
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            data = tar.extractfile("cloudflared").read()
    save("cloudflared", data)


if __name__ == "__main__":
    if sys.argv[1:] == ["--pin"]:
        pin()
    elif sys.argv[1:]:
        raise SystemExit("usage: python desktop-build/fetch_tools.py [--pin]")
    else:
        main()
