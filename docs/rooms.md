# Rooms, the rotation and hosting

## Rooms

A room is one party. The host starts it from the home page (Host a night), gives it a name, and gets a short code like `K7QM2X`. One server can run as many rooms as you want at once, and each has its own guests, songs, screens and rules. A room nobody has touched in `KARAQUEUE_ROOM_DAYS` days (30 by default) gets deleted, unless a phone or screen still has it open.

Guests join by scanning the QR code on the big screen or the host page, or by going to the server and typing the code. They pick a name and they're in. No account, no app.

Starting a room also asks how **guest accounts** work in it. Shared with the server (the default) means a guest's account works in every room here. Just this room means accounts made in it only work there, separate from everyone else on the server, which suits a weekly crew. Names only have to be unique inside the room, and an account from elsewhere on the server can't sign in to it. It can't change later, and deleting the room deletes its own accounts too.

## Keeping a room for every week

A crew that meets every week can keep one room instead of making a new one each time. In Room settings, turn on **Keep this room**: same code, link and QR code every week, and guests stay signed in between nights. A kept room is deleted after 90 days nobody uses it, or whatever you set under Delete it after, or Never. If the server's `KARAQUEUE_ROOM_DAYS` is 0 (rooms never expire), kept rooms never expire either.

A new night clears everyone's queued songs and the turn, and starts the rotation again from the top. The singers, their accounts and the recordings stay. **New night by itself** (on by default) does it the next time anyone opens or uses the room after it's been quiet for 12 hours, or the hours you pick. Turn it off and last night's queue stays until you press **Start a new night now**. Either way, each singer's first song of the new night puts them at the back of the line, so the rotation goes in the order people turn up tonight, not last week's.

## How the rotation works

KaraQueue keeps a list of singers in order, and each singer keeps their own list of songs. When a song ends (or the host presses Next song), the next singer after whoever just sang gets their turn, and they sing the first song on their own list.

That gives you a few nice properties without anyone having to referee:

- **Everyone sings once before anyone sings twice.** Queuing ten songs doesn't get you ten turns in a row, it just means you're never out of ideas.
- **Late arrivals join at the back of the line.** Someone who shows up at midnight waits their turn like everyone else.
- **An empty list skips you, not the party.** Singers with nothing queued are passed over until they add something, and keep their spot.
- **You control your own setlist.** Guests reorder or remove their songs from their phone any time before they come up.

Guests see where they are on their phone ("You're 5th in line") and the big screen shows who's up next.

When you're up next or singing, Show lyrics on my phone turns your phone into a singer's monitor. Up next, it waits for your song. Once your song starts, it shows the song's video (the lyrics are in it), muted and kept in step with the big screen, and the screen stays on while it's open (browsers allow that over https). Turn the phone sideways for bigger words. It closes by itself when your song ends. A song with no video has no lyrics to show, so it says so. It follows the screen with the song's video, so with no screen playing video it plays on its own and says it's looking for the TV.

![A guest's phone: their place in line, who's singing, and who's coming up](screenshots/phone-queue.png)

## What the host can do

The host page (`/r/<code>/host`) is the control booth:

- **The queue.** Next song, pause requests (guests can still look, they just can't add), and the whole rotation, in the order they sing from here. Move singers earlier or later, skip someone for now (they keep their spot and songs, and come back when you put them back in), or remove them, their songs and their recordings.
- **Add a song for someone.** Search the library or YouTube for a guest and add it to their list, or add a guest by hand for someone without a phone. The host isn't held to the song limit.
- **Screens & sound.** Every TV, what it shows, where the sound comes from, the mic and recording. Also where you let singers [use their phone as the mic](screens.md#singing-into-a-phone). See [Screens](screens.md).
- **Room settings.** How many songs each guest can queue, whether guests can use YouTube, the song library, or both, and a pause between songs (0 to 60 seconds): when a song ends, the screens count down "Name is up in 5" before the next song starts. Pressing Next skips the countdown. Restart, Play or a jump back during it plays the same song on instead.
- **Recordings.** Everyone's takes, when recording is on.
- **Delete this room.** At the bottom of Room settings. It asks first, then ends the night for everyone: the queue, singers and recordings go, and the code stops working. Guest accounts aren't touched, unless the room has its own.
- **Invite co-host.** Shows a QR code (and a copy link) that signs another device in as host, for when you want to run the room from your phone as well, or sing too. Anyone who scans it is a host, so only show it to people you trust.
- **Reset host links.** In Room settings, for when a co-host link got around. This device gets a new host key, and everyone else who hosts the room is signed out, your own other devices too. Old co-host links stop working. Screens opened from another host's browser have to ask to join again; ones let in by their code stay. If the room is on your account, you can always get back in from the home page.

Next song asks first if someone is still mid-song, so a stray tap doesn't cut off a singer.

## Getting back in

Phones die, browsers get cleared, people switch to a friend's phone. A guest can get their spot and songs back a few ways:

- **From another phone they're signed in on:** Use another phone, at the bottom of their page, shows a QR code that signs the new phone in as them.
- **From the host:** the menu next to each singer has Sign in their phone, which shows the same kind of code. It works once, for 10 minutes.
- **With a guest account:** guests can make one from the join page with just a name and a password (no email). It works in every room on the server (or only in that room, if its host made it that way), so signing in and pressing Join as (their name) puts them right back on their spot. A guest who joined first can tie their spot to an account later, from the bottom of their page. If the account already had a spot in the room, the two become one, with the songs of both.

One singer can be signed in on 5 phones at once. A sixth signs the oldest out.

## Your rooms on the home page

The home page has a Your rooms section under the big headline, with two columns: Hosting and Joined. Each room shows its code, who's singing (or when it was last used), and in rooms you joined, your place in line. Live rooms come first. Tap a room to go straight back to the host page or your spot. Each column shows 4 rooms, with Show more for the rest. When you have none yet, the section says so and explains what will show up there.

Where the list comes from is written at the top of each column:

- **On this browser:** every room this browser started or joined keeps its key in the browser, and the list is made from those. Nothing is sent anywhere to build it. Forget takes a room off the list and drops its key from this browser, which signs this browser out of it.
- **On your account:** signed in as a host (or with [SSO](admin.md#sign-in-with-oidc)), Hosting lists the rooms your account started, on any phone or computer. Opening one from a device that didn't start it gives that device its own host key, which lasts only as long as you're signed in there. Signing out on that device stops it hosting the room. So does anything else that ends the sign-in: signing out everywhere, a new password, or an admin turning off or deleting your account. Sign in again and open the room to host it from there once more. The device that started the room keeps its own key, signed in or not, until someone resets the host links. Signed in with a guest account, Joined lists the rooms that account is in. Other accounts never see your rooms.

A room that's been deleted, because nobody touched it for `KARAQUEUE_ROOM_DAYS` days or its host or an admin deleted it, moves into a closed rooms group at the bottom of the column. Forget closed rooms clears them out. Rooms started before your server had this, or with the built-in admin password, aren't on any account; they still show from the browser that started them.
