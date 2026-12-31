<p align="center">
  <img src="karaqueue/static/KaraQueue-Icon.png" alt="KaraQueue logo" width="112">
</p>

<h1 align="center">KaraQueue</h1>

<p align="center">
  <b>A karaoke queue for parties.</b><br>
  Phones join with a QR code, the TV shows who's up, and everyone sings once before anyone sings twice.
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#desktop-app">Desktop app</a> ·
  <a href="#what-a-night-looks-like">Features</a> ·
  <a href="docs/install.md">Install guide</a> ·
  <a href="docs/configuration.md">Configuration</a> ·
  <a href="#docs">Docs</a>
</p>

<p align="center">
  <a href="https://github.com/mdbook/karaqueue/actions/workflows/test.yml"><img src="https://github.com/mdbook/karaqueue/actions/workflows/test.yml/badge.svg" alt="Tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--or--later-blue" alt="License: GPL-3.0-or-later"></a>
  <img src="https://img.shields.io/badge/python-3.9%2B-blue" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/docker-compose-2496ED" alt="Runs with Docker Compose">
</p>

![The big screen: the video, who's singing, who's next, and a QR code to join](docs/screenshots/tv-split.png)

No app to install, no accounts needed for guests, no karaoke-machine subscription. It runs on your own server, plays your own song library (or YouTube), and when the Wi-Fi drops for a moment, phones and screens reconnect on their own.

## Quick start

Just want it on your laptop for tonight? Grab the [desktop app](#desktop-app) instead: no Docker, no terminal. For a server that stays on, use Docker:

You need [Docker with the Compose v2 plugin](https://docs.docker.com/compose/install/) and [Git](https://git-scm.com/downloads). Docker includes ffmpeg for conversions and yt-dlp for YouTube downloads. The Compose setup builds from source, so allow a few minutes for the first start. There's no public image yet, so you need to clone the repo.

1. Get the files:

   ```bash
   git clone https://github.com/mdbook/karaqueue
   cd karaqueue
   cp .env.example .env
   mkdir songs
   ```

2. Open `.env` in a text editor. Uncomment or add this line, replacing the example with your own password (at least 8 characters):

   ```dotenv
   KARAQUEUE_ADMIN_PASSWORD=replace-with-your-own-password
   ```

3. Start it:

   ```bash
   docker compose up -d
   ```

4. Open [localhost:8000](http://localhost:8000), choose **Host a night**, leave the name empty and sign in with your admin password. Start a room, then open its screen link on the TV. The TV shows a code: let it in under **Screens & sound** on the host page. From another device, use this computer's network address instead of `localhost`, such as `http://192.168.1.10:8000`.

## Desktop app

KaraQueue also comes as an app for Windows, macOS (Apple silicon) and Linux, in a window of its own, with YouTube support and a one-click public tunnel built in.

1. Download it from the [latest release](https://github.com/mdbook/karaqueue/releases/latest): `KaraQueue-Setup-windows-x64.exe`, `KaraQueue-macos-arm64.dmg` or `KaraQueue-linux-x64.tar.gz`.
2. Open it. It isn't signed yet, so the first time you have to say it's fine. On Windows, click **More info**, then **Run anyway**. On a Mac, try to open it once, then click **Open Anyway** in System Settings under Privacy & Security (on macOS 14 or older, right-click it and choose **Open**).
3. Click **Pick a password** on the dashboard, then **Host a night**. Turn on **Public tunnel** to let guests join from anywhere, with a QR code that follows it.

The [desktop app guide](docs/desktop.md) covers each system, where your data lives, and building it yourself.

## Configuration

Put karaoke files in `songs`, or leave it empty to start with YouTube. Compose keeps the database, downloads and recordings in the `karaqueue-data` volume. Settings go in `.env`; after changing it, run `docker compose up -d` again. Most settings can also be changed at [/admin](http://localhost:8000/admin) without restarting. See the [configuration reference](docs/configuration.md) for every setting and [installation guide](docs/install.md) for backups and updates.

Prefer Python? You need Python 3.9+ (3.11+ for YouTube downloads), ffmpeg for conversions, and yt-dlp with a JavaScript runtime for YouTube downloads. Follow the [Python setup](docs/install.md#python).

For guests outside your network, use https and set `KARAQUEUE_PUBLIC_URL`, see [Behind a reverse proxy](docs/install.md#behind-a-reverse-proxy). For a free dynamic DNS name or router port forwarding, see [Public access](docs/public-access.md).

## What a night looks like

**Guests scan and sing.** They pick a name, search for a song, and they're in line. Their phone shows where they are ("You're 5th in line"), what they've queued, and when they're up. They can reorder or drop their own songs any time.

<p>
  <img src="docs/screenshots/phone-join.png" alt="Joining a room from a phone: just a name" width="250">
  <img src="docs/screenshots/phone-search.png" alt="Searching the song library from a phone" width="250">
  <img src="docs/screenshots/phone-queue.png" alt="A guest's place in line" width="250">
</p>

**The host runs the booth.** Next song, pause requests, move singers around, skip someone who stepped out, add a song for the friend whose phone died. Bring in a co-host with one link so you get to sing too.

![The host page: who's singing, the rotation, and the join code](docs/screenshots/host-queue.png)

**Any browser is a screen.** A smart TV, a laptop on a projector, an old tablet at the bar. Each one can show the video, the line-up, a giant join code, or a singer monitor, and the host controls them all from one panel: layout, volume, which speakers, up to four mics with their own levels, live meters, boost and balance, reverb, echo, a chipmunk voice, and recording. Cast to a Chromecast or throw one onto a second monitor straight from the panel.

**Short a mic? Use a phone.** Switch it on for your room and whoever's up can sing into their own phone. You say yes, their voice comes out of the TV with your reverb and echo, and it turns itself off when the song ends. A wired mic is still quicker, so keep it as the main one. See [Singing into a phone](docs/screens.md#singing-into-a-phone).

![The Queue layout on a TV](docs/screenshots/tv-queue.png)

**Your songs, or YouTube's.** Point it at a folder of karaoke files (MP4, MP3+CDG, even old AVIs) and guests search it from their phone. Songs play from your server, so there are no ads and no buffering. Turn on yt-dlp and every YouTube request is downloaded before its turn comes up, and the keepers can be saved into the library for good.

**Hop back in.** The home page lists your rooms: the ones you're hosting and the ones you joined, with who's singing and your place in line. Sign in as a host, or use a guest account, and they follow you to any phone. See [Your rooms](docs/rooms.md#your-rooms-on-the-home-page).

**Pick a look.** Sunset, Midnight or Daylight, on any page. Each phone and TV keeps its own.

**An admin page for the boring stuff.** Every setting, live, with no restart. Rooms, library folders and naming fixes, disk space, and inviting hosts and admins by link.

## Docs

- [Installing and running](docs/install.md): Docker, Python, the first run, reverse proxies, backups
- [The desktop app](docs/desktop.md): KaraQueue as an app for Windows, macOS and Linux
- [Configuration](docs/configuration.md): every setting, in one table
- [Public access](docs/public-access.md): putting a home server on the internet with free dynamic DNS, router port forwarding, or a tunnel
- [Rooms, the rotation and hosting](docs/rooms.md): how turns work, what the host can do, getting back in on a new phone
- [Your songs](docs/library.md): the song library, fixing names, YouTube downloads and saving songs
- [Screens, sound and recordings](docs/screens.md): layouts, speakers, casting, the mic and recordings
- [Admin and accounts](docs/admin.md): the admin page, hosts and admins, guest accounts, how sign-in works
- [How it's built](docs/architecture.md): a map of the code

## Contributing

Bug reports, ideas and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) has the setup (it's a `pip install` and `pytest`), and [SECURITY.md](SECURITY.md) says how to report a security problem privately.

### Weekly container build

Every Monday, the existing GitLab schedule takes the newest yt-dlp and resolves the other
Python dependencies for Python 3.12 on Linux, hashes the wheels it downloads, and
installs them with `pip --require-hashes`. CI sets `SOAK_CUTOFF` so that everything but
yt-dlp has been out for a while first; `python ci/lock.py resolve` without it takes the
newest of everything. Every other build uses the committed
`requirements.lock`. The app itself installs without dependency resolution or build
isolation, using the setuptools version from the lock. The lock doesn't cover the
Python base image or Debian's ffmpeg packages.

To refresh the committed lock, run a scheduled pipeline, review the `requirements.lock`
it saves as an artifact, and commit it. A lock with a missing or malformed hash fails
the build. CI never pushes to git and needs no credential that can write to the repo.

Every CI image build imports the installed tools, prints their versions, and fetches
metadata (no media) for yt-dlp's small public test video, with a 60-second timeout. If
any of that fails, no image gets pushed. This network check hasn't been run locally;
the first pipeline is its first real test. Local Docker builds only run the offline
import and version checks unless you pass `--build-arg EXTRACTOR_SMOKE=1`. CI turns
off build caching so an old passing check can't be reused.

The resolved lock is kept as a job artifact that never expires, as
`/app/requirements.lock` in the image, and in full in the
`me.mdbook.karaqueue.requirements` image label. Scheduled images are tagged `latest`,
the UTC date as `YYYY-MM-DD`, the short commit SHA, and the branch. Other builds keep
their branch and SHA tags, plus `latest` on the default branch. Building again on the
same day or commit overwrites those tags; date tags from earlier days stay around for
rollback, and CI never deletes tags. Every push uses only this project's
`CI_REGISTRY_*` credentials and `CI_REGISTRY_IMAGE`.

Whoever runs the GitLab project needs to set a masked `FLEET_ALERT_WEBHOOK` variable
to an Apprise notification endpoint that accepts a JSON `body`, and keep dated and SHA
tags out of any registry cleanup policy. A failed scheduled build POSTs the repo and
pipeline URL there; with no endpoint set, it logs that it skipped the alert. The
previous CI didn't use a broader token, so there's nothing to replace in this file,
but any unused old deploy or cross-project credentials should come out of the project
variables. Keep the schedule on the default branch, and check in CI that registry
access, outbound PyPI and YouTube access, the first network check and alert delivery
all work.

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).

The Bricolage Grotesque font in `karaqueue/static/fonts/` is by the Bricolage Grotesque Project Authors, under the SIL Open Font License, see [OFL.txt](karaqueue/static/fonts/OFL.txt). The screenshots use made-up guests and a generated test video.
