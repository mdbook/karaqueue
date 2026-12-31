# Screens, sound and recordings

Any browser can be a screen: a smart TV, a laptop plugged into a projector, an old tablet on the bar. Open `/r/<code>/screen` on it and tap once to turn on sound. The first time, it shows a six-digit code and asks to join: the host lets it in under Screens, by that code, and from then on it comes straight back, even after a restart. Screens opened from the host's own browser (Launch a screen, the other monitor, Chromecast) join by themselves. Until it's let in, a screen can't be controlled, can't steer the other screens and can't save recordings, so knowing the room code isn't enough to take over the TV. Remove a screen from the panel and it has to ask again. One in the host's own browser stops until its page is reloaded. A screen asking to join never pushes out one that's already waiting: past a dozen waiting, or four from one address (`KARAQUEUE_SCREENS_PER_ADDRESS`), new ones are refused and try again a minute later. Add `?name=Living room` to the address to name it up front, or rename it from the panel.

Each screen can show one of these:

| Layout | What it's for |
| --- | --- |
| Split | The video, who's singing, the singer order and the join code. A good default. |
| Video | Just the video, with a small note of who's singing and who's next. |
| Queue | No video. Who's singing and the singer order, big enough to read across the room. |
| Join screen | A giant QR code and room code, for the start of the night. |
| Singer monitor | The video as big as it gets, plus who's up next. Point it at the singer. |

Screens remember their name and settings, so a TV that reloads or loses Wi-Fi comes back the way you left it. In the middle of a song, it picks up where the show is. Browsers only allow fullscreen and sound after someone touches the screen once, so the first tap on a new screen does both.

Screens move on to the next song by themselves when a video ends, whether they were opened from the host's browser or let in by their code. With several screens in a room, the show still moves on only once. If the connection is down when a song ends, the screen says so as soon as it is back.

![The Queue layout: who's singing, the order, and the join code](screenshots/tv-queue.png)

![The Join screen layout, a giant QR code for the start of the night](screenshots/tv-join.png)

## Speakers, second monitors and casting

![Screens & sound in the host panel: sound from, playback, layout, volume, speakers and mic for each screen](screenshots/host-screens.png)

- **Keeping in step.** All screens with video keep the song in step by default. They follow the first video screen let in that's still connected, or the Sound from screen if it has video. If that screen leaves, another takes over. Queue and Join screen layouts have no video, so there's nothing to sync there. Picking one under Sound from still keeps the other screens and their mics quiet while it stays connected.
- **Sound from.** By default every screen still plays its own sound. Under Sound from in Screens & sound, the host can pick one screen, or This page, to be the only one with sound. The music, the mic and recording all happen there, and every other screen plays muted, still in step. This page means the computer running the host panel: handy when the speakers and the mic are plugged into the laptop and the TV is across the room on a Chromecast. Switch any time, even mid-song. If the screen with the sound closes, the others start playing their own sound again after a few seconds and stay in step with each other.
- **Speakers.** Each screen in the host panel gets a speaker picker, so the laptop on the projector can play through the soundbar instead of its own tinny speakers. The first time, press List speakers and tap the screen: browsers only show a page its speakers after it's been allowed the microphone. Nothing gets recorded. This works for songs from your own library; YouTube songs always play through the default speakers, since the page can't reroute YouTube's player.
- **Progress and jumping.** A thin bar along the bottom of each screen shows how far into the song it is. In the host panel, each screen has a slider under Playback: drag any one to jump all screens to that spot. Play, pause and restart work across screens too. It's one show.
- **Second monitor.** If the host's computer has two monitors, Open on the other monitor puts a screen right on the second one. Press F there to fill it.
- **Chromecast.** When the host's browser can see a Chromecast or other cast display, a Cast a screen button shows up. The cast page is just another screen and appears in the list like any TV.

Speakers work in Chrome, Edge and Firefox. On Firefox the screen shows its own speaker picker and you choose one speaker at a time (Add speakers adds another). Second monitor and Cast need Chrome or Edge. All of these need the page opened over https or on `localhost`. Over plain http on your network the buttons stay hidden and screens use their default speakers. Putting KaraQueue behind a reverse proxy with a certificate (Caddy does this in a couple of lines) turns them on everywhere; see [Behind a reverse proxy](install.md#behind-a-reverse-proxy).

## Mic and recordings

- **Mic.** Plug a USB mic or an audio interface into the computer running a screen, then switch Mic on for that screen in the host panel. The singer comes out of the screen's speakers. Browsers only hand a page the mic over https or on `localhost`, same as the speaker picker. Until the browser opens it, the host panel says it's waiting: allow the mic if the screen asks, and if the screen is a tab or window in the background, click into it once, since some browsers hold the mic until then.
- **Up to four mics.** Under Microphones, add a mic for each singer on stage. Each one picks a device and which of its inputs to use, and gets its own level and left to right balance (double-click the balance to center it). A Scarlett 2i2 is one device with two inputs, so add it twice and pick Input 1 and Input 2. USB mics each show up as their own device. Add none and the default microphone plays in the middle. Once a screen has the mic on, the list shows every microphone it can see.
- **Mic meters and boost.** Each mic gets a live meter under its level, so you can see it working before anyone sings. The tick is the latest peak, and the meter turns red with Too loud when the peaks hit the top. A quiet mic can take up to +30 dB of Boost (double-click Boost to turn it off). Past +20 dB the panel reminds you that it can squeal, so keep that mic behind the speakers. The meters show while the host page is open in front of you, and the screen stops sending levels when nobody's looking.
- **Reverb, echo and voice.** Pick a reverb (dry, a room, a hall or a stadium) and an echo (off, slap or big). Voice has a Chipmunk setting that raises everything about the voice by eight semitones in real time, formants included, so it sounds like Alvin and the Chipmunks and not just a higher singer. These apply to everyone on that screen's mics, and they are in the recordings too.
- **Song key.** Under Song key, move the playing song up or down by up to an octave (12 semitones), for a singer whose range sits above or below the original. It works for library songs and for YouTube songs that have downloaded. A YouTube song still playing from YouTube's own player can't change key (the host panel says so). The setting stays until you set it back to Original key, and recordings keep the song in its original key.
- **Recordings.** Set `KARAQUEUE_RECORDINGS_DIR` and a Record switch shows up next to each screen's mic. While it's on, the screen records every performance (the voice with its effects, plus the music for songs from your library) and saves it to the server when the song ends or the host moves on. Each singer finds their takes under Your recordings on their phone and can save or delete them; the host sees everyone's. YouTube songs record the voice only, since the page can't hear YouTube's player. Takes under five seconds are skipped. Only the host turns recording on, each screen saves each song once, and only the song that just played. Switching the mic off and on mid-song keeps it one recording, silent in between, and a song started over after its recording was saved isn't recorded again. If the connection drops, keep the screen open: it tries again until the take is saved, for up to 15 minutes after the song ended. A room stops saving at `KARAQUEUE_RECORDINGS_ROOM_MB`, the whole server at `KARAQUEUE_RECORDINGS_MAX_GB`, and recordings never take the disk's last gigabyte. If the server has ffmpeg (the Docker image does), it tidies each take as it arrives so you can skip around in it.

## Singing into a phone

A singer can use their own phone as the mic, with nothing to install. It's off until you turn it on. A wired mic is still the better one: a phone runs a split second late, around 0.1 to 0.2 seconds, and hears the speakers more.

1. The host opens **Screens & sound** and switches on **Let singers use their phone as a mic**. That's for this room only.
2. Whoever is up now or next gets a **Use my phone as a mic** button on their room page. Under **Who can ask**, the host can open it to anyone in the room.
3. The host gets a card with **Allow** and **Deny**. The host's own phone skips this.
4. The singer's voice comes out of the screen the sound comes from, with that screen's reverb, echo and voice, and it ends up in recordings too. If the phone goes off or the host swaps phones mid-song, the recording carries on to the end of the song.

Good to know:

- **One phone at a time.** When a second singer asks, the host can swap them in.
- **It turns itself off when the song ends,** or when the singer is no longer up next. The host's yes stays good, so the next turn is one tap. The yes ends when the host turns the phone off, the singer stops, another singer's phone takes over, a new night starts, or the server restarts. A phone that's on when a new night starts stays on.
- **The host stays in charge.** The live phone sits at the top of the host page on every tab, with mute and off. In the screen's settings it has its own meter, level and balance.
- **Looking around is fine.** Going back to the queue keeps the mic on, with a small bar to mute it. **Show lyrics** puts the words on the same page.
- **Locked phone, a call, or a dropped connection?** It gets back on by itself where the browser allows it, or with one tap. Nobody has to ask again.
- **Same Wi-Fi works best.** The sound goes straight from the phone to the screen. When they can't reach each other it goes through the server, which is slower, and the phone says so if the voice runs late. Bluetooth speakers add a delay of their own. To find each other, the phone and that one screen see each other's network addresses. Other guests don't.
- **It needs https.** Browsers only hand a page the mic over https or on `localhost`. See [Behind a reverse proxy](install.md#behind-a-reverse-proxy).

To turn phone mics off for every room, set `KARAQUEUE_PHONE_MICS=off` or use **Phones as microphones** on the admin page. That wins over the rooms, and anyone singing into a phone goes off right away.
