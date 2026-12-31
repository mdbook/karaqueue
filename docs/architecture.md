# How it's built

KaraQueue is deliberately small: one Python process, one SQLite file, and plain HTML and JavaScript pages with no build step. You can read the whole thing in an afternoon.

## The pieces

| File | What it does |
| --- | --- |
| `karaqueue/app.py` | The FastAPI app: the HTTP API, the `/ws/<code>` WebSocket, the pages, and `main()` for the `karaqueue` command. |
| `karaqueue/store.py` | Rooms, singers, songs, the rotation, accounts and sign-ins, all in SQLite. The rules about who can do what live here. |
| `karaqueue/displays.py` | Live sockets per room, and the screens: pairing, layouts, sound and the commands the host sends them. |
| `karaqueue/phonemic.py` | Phones as mics: who asked, who the host let on, and introducing that phone to the screen. Carries the sound itself only when the two can't reach each other. In memory only. |
| `karaqueue/settings.py` | Every server setting, where its value comes from (admin page, environment, default), and its limits. |
| `karaqueue/media.py` | The song library: scanning folders, reading names, naming rules, MP3+CDG pairs, converting old formats with ffmpeg, MusicBrainz lookups. |
| `karaqueue/downloads.py` | yt-dlp: the downloads cache, search without an API key, and saving songs into the library. |
| `karaqueue/youtube.py` | Pulling a video id out of whatever people paste, and YouTube Data API search. |
| `karaqueue/public.py` | Public access: dynamic DNS updates (DuckDNS, No-IP, Dynu, FreeDNS, any update URL), router port forwarding (UPnP, NAT-PMP, PCP) and spotting carrier-grade NAT, in a background thread. Standard library only. |
| `karaqueue/tunnel.py` | Tunnels: runs cloudflared (a quick or named tunnel) or `tailscale funnel` as a child process, reads the public https address it prints, restarts it if it stops. Join links use that address while the tunnel is up. |
| `karaqueue/desktop.py`, `karaqueue/desktop.html` | The desktop app: runs the server in a thread with per-user folders and a free port, and shows a pywebview window with a dashboard (guest address and QR code, tunnel switch) and the usual pages. `desktop-build/` builds it with PyInstaller. |
| `karaqueue/limits.py` | Per-address rate limits. |
| `karaqueue/guards.py` | Security headers, request size caps and slowing down password guessing. |
| `karaqueue/static/` | The pages: `index.html` (home), `room.html` (guests), `host.html`, `screen.html` (TVs), `admin.html`, plus shared `kq.js`, the CD+G renderer `kq-cdg.js`, the singer voice chain `kq-voice.js` (mics, reverb, echo, chipmunk), phones as mics `kq-phone.js` and its worklet and the styles. |

## How a song gets sung

1. A guest's phone `POST`s a song to `/api/rooms/<code>/songs` with their singer key.
2. The store adds it to the end of that singer's list and the app tells every socket in the room that something changed.
3. Every phone, host page and screen fetches the new state and redraws. There's no client-side state worth losing, so a reload is always safe.
4. When the song on the screen ends, the screen tells the server, which picks the first song of the next singer in the rotation. With several screens in a room, the server makes sure the show only moves on once.
5. Library songs and downloaded YouTube songs play from a signed link that works for one room and runs out after a few hours, so knowing a room code doesn't open up the whole library.

## How a phone becomes the mic

1. The phone opens a second WebSocket to the room and asks with its singer key. The host's page shows the ask, and a yes puts that phone in the room's one mic slot.
2. The phone and the screen swap WebRTC offers through that socket, then the sound goes straight from one to the other (Opus, 10 ms packets, no STUN or TURN server). If they aren't connected in 3 seconds, the phone sends small uncompressed pieces over the socket instead and the server passes them on.
3. The server only passes on messages and sound from the phone in the slot, and only to the screen it plays on, with a cap on size and rate. Anything else is dropped.
4. On the screen it's one more strip in the `kq-voice.js` mix. The screen asks for the smallest output buffer the computer can do, and reopens its sound when the delay creeps up.

## Keys and trust

Nobody needs a password to sing. Starting a room gives the host's browser a host key, and joining gives a guest a singer key. Keys are random and the server only keeps a hash of each. Screens have to be let in by the host once, by a code they show, before they can be controlled or save recordings. Admin, host and guest account passwords are salted scrypt hashes. The details are in [Admin and accounts](admin.md#how-sign-in-works), and how to report a problem is in [SECURITY.md](../SECURITY.md).

## Tests

`tests/test_store.py` covers the rotation and permission rules, `tests/test_api.py` the web API and sockets, and the rest one module each. A few of them run a page's own script in node, on the small stand-in browser in `tests/pagebox.js`. `tests/browser_smoke.py` drives every page in Chromium against a throwaway server, and `tests/readme_screenshots.py` takes the pictures in these docs the same way. `tests/phone_mic_smoke.py` runs a host, a screen and singers' phones with Chrome's fake microphone and listens to what comes out of the screen. See [CONTRIBUTING.md](../CONTRIBUTING.md).
