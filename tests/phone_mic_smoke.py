"""Phones as mics in real browsers: a host, a screen and singers' phones with Chrome's fake
microphone (it beeps), against a disposable local server.

    python tests/phone_mic_smoke.py --screenshots /tmp/karaqueue-phone
"""

import argparse
import json
from pathlib import Path
import tempfile
from urllib.request import Request, urlopen

from playwright.sync_api import expect, sync_playwright

FAKE_MIC = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
# What comes out of the phone's strip in the screen's own mixer, in dB, or -99 with no strip.
LEVEL = "() => mic && mic.phone ? (mic.phone.level() || [-99, -99])[1] : -99"
HEARD = "() => mic && mic.phone && mic.ctx.state === 'running' && (mic.phone.level() || [-99, -99])[1] > -40"
# A page that can be locked, and whose microphone can be taken or answered late.
LOCKABLE = """window.away = false;
    Object.defineProperty(document, 'hidden', { get: () => window.away });
    window.lock = (is) => { window.away = is; document.dispatchEvent(new Event('visibilitychange')); };
    const open = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    window.mics = [];
    navigator.mediaDevices.getUserMedia = async (want) => {
        if (window.held) await window.held;
        if (window.taken) throw new DOMException('busy', 'NotReadableError');
        window.stream = await open(want);
        window.mics.push(window.stream.getAudioTracks()[0]);
        return window.stream;
    };"""
ROUTE = "() => mic.on && (mic.on.direct ? 'direct' : 'server')"


class Party:
    def __init__(self, browser, base, output, errors):
        self.browser, self.base, self.out, self.errors = browser, base, output, errors
        room = self.api("POST", "/rooms", {"name": "Friday Night Singers"})
        self.code, self.host_token = room["code"], room["host_token"]
        self.room = "/rooms/" + self.code
        self.tokens = {}
        for name in ("Sam", "Jordan", "Dee"):
            self.tokens[name] = self.api("POST", self.room + "/singers", {"name": name})["token"]
            for title in ("Dancing Queen", "Valerie"):
                self.api("POST", self.room + "/songs", {"title": title, "artist": "ABBA"}, self.tokens[name])

    def api(self, method, path, body=None, token=None):
        headers = {"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})}
        data = json.dumps(body).encode() if body is not None else None
        with urlopen(Request(self.base + "/api" + path, data, headers, method=method), timeout=10) as res:
            return json.loads(res.read())

    def asks(self):
        return self.api("GET", self.room + "/phone-mic", token=self.host_token)

    def page(self, path, keys=None, init="", width=390, height=800, permissions=("microphone",)):
        context = self.browser.new_context(viewport={"width": width, "height": height}, reduced_motion="reduce",
                                           permissions=list(permissions))
        for slot, saved in (keys or {}).items():
            context.add_init_script("localStorage.getItem(%s) || localStorage.setItem(%s, %s)" % (
                json.dumps(slot), json.dumps(slot), json.dumps(json.dumps(saved))))
        if init:
            context.add_init_script(init)
        page = context.new_page()
        page.set_default_timeout(10000)
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("console", lambda m: "Content Security Policy" in m.text and self.errors.append(m.text))
        page.goto(self.base + path)
        return page

    def phone(self, name, **more):
        return self.page("/r/" + self.code, {"kq:" + self.code: {"role": "singer", "token": self.tokens[name]}}, **more)

    def host(self):
        return self.page("/r/" + self.code + "/host#screens", {"kq:" + self.code: {"role": "host", "token": self.host_token}},
                         width=1440, height=900)

    def screen(self, mic=False, **more):
        # No microphone of its own by default: the phone has to work on a screen that never opens one.
        page = self.page("/r/" + self.code + "/screen", {"kq:" + self.code: {"role": "host", "token": self.host_token}},
                         width=1280, height=720, permissions=("microphone",) if mic else (), **more)
        page.mouse.click(600, 300)  # browsers keep a page quiet until someone touches it
        return page

    def shot(self, page, name):
        page.screenshot(path=str(self.out / ("phone-mic-" + name + ".png")))


def fits(page):
    """The live mic's page never scrolls."""
    box = page.evaluate("() => { const b = document.getElementById('mic-body'); return [b.scrollHeight, b.clientHeight, b.scrollWidth, b.clientWidth]; }")
    assert box[0] <= box[1] + 1 and box[2] <= box[3] + 1, box


def ask(phone):
    phone.locator("#mic-start").click()
    phone.get_by_role("button", name="Turn on my mic").click()


def first_song(party):
    """The switch, asking, the host's yes, looking around, level, mute and lyrics."""
    host, screen, sam = party.host(), party.screen(), party.phone("Sam")
    expect(sam.locator("#turn h2")).to_contain_text("up next")
    expect(sam.locator("#mic-card")).to_be_hidden()  # off until the host turns it on
    switch = host.get_by_role("switch", name="Let singers use their phone as a mic")
    expect(switch).to_have_attribute("aria-checked", "false")
    party.shot(host, "host-off")
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "true")
    dee = party.phone("Dee")
    expect(dee.locator("#mic-start")).to_be_disabled()  # third in line
    party.shot(dee, "phone-not-yet")

    expect(sam.locator("#mic-start")).to_be_enabled()
    party.shot(sam, "phone-room")
    sam.locator("#mic-start").click()
    party.shot(sam, "phone-explain")
    fits(sam)
    sam.get_by_role("button", name="Turn on my mic").click()
    expect(sam.get_by_text("Asking the host")).to_be_visible()
    sam.wait_for_function("() => document.querySelectorAll('#mic-body .meter .on').length > 2")
    party.shot(sam, "phone-waiting")
    assert screen.evaluate(LEVEL) == -99  # nothing before the yes
    toast = host.locator("#phone-toasts .toast")
    expect(toast).to_contain_text("Sam wants to use their phone as the mic")
    expect(host.locator("#phones-asking")).to_contain_text("Up next")
    party.shot(host, "host-asking")
    sam.go_back()  # the phone's own Back button: still asking
    expect(sam.locator("#mic-bar")).to_contain_text("Asking the host")
    toast.get_by_role("button", name="Allow").click()
    expect(sam.locator("#flash")).to_contain_text("The host said yes")
    screen.wait_for_function(HEARD)
    party.shot(sam, "phone-bar")
    sam.locator("#mic-bar .open").click()
    expect(sam.locator("#mic-body .pill")).to_contain_text("Live on")
    assert sam.evaluate(ROUTE) == "direct"
    fits(sam)
    party.shot(sam, "phone-live")
    strip = host.locator(".phone-strip")
    expect(strip).to_contain_text("Sam's phone")
    expect(host.locator("#phone-chip")).to_contain_text("Sam's phone live")
    host.wait_for_function("() => parseFloat(document.querySelector('.phone-strip .mic-meter').style.getPropertyValue('--level')) > 5")
    party.shot(host, "host-live")
    strip.screenshot(path=str(party.out / "phone-mic-host-strip.png"))

    # The phone's level on the mixer, and mute from either side.
    strip.get_by_label("Phone mic level").fill("0")
    screen.wait_for_function("() => display.phone_volume === 0")
    strip.get_by_label("Phone mic level").fill("80")
    sam.get_by_role("button", name="Tap to mute").click()
    expect(host.locator("#phone-chip")).to_contain_text("muted")
    party.shot(sam, "phone-muted")
    screen.wait_for_function("() => phone.muted")
    strip.get_by_role("button", name="Unmute").click()
    expect(sam.get_by_role("button", name="Tap to mute")).to_be_visible()

    host.set_viewport_size({"width": 390, "height": 844})
    assert host.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
    party.shot(host, "host-small")
    host.set_viewport_size({"width": 1440, "height": 900})

    # Lyrics on the same page, before and during the song.
    sam.get_by_role("button", name="Show lyrics", exact=True).click()
    expect(sam.locator(".lyr-pic")).to_contain_text("Lyrics will appear here")
    party.api("POST", party.room + "/next", token=party.host_token)
    expect(sam.locator(".lyr-pic iframe")).to_be_visible()
    fits(sam)
    party.shot(sam, "phone-lyrics")
    sam.set_viewport_size({"width": 320, "height": 568})
    fits(sam)
    sam.get_by_role("button", name="Hide lyrics").click()
    fits(sam)
    party.shot(sam, "phone-live-small")
    sam.set_viewport_size({"width": 390, "height": 800})


def comings_and_goings(party):
    """A reload, a screen that restarts, a second phone, the song ending and the switch going off."""
    party.api("PUT", party.room + "/options", {"phone_mic": True}, party.host_token)
    host, screen, sam, dee = party.host(), party.screen(), party.phone("Sam"), party.phone("Dee")
    toast = host.locator("#phone-toasts .toast")
    ask(sam)
    toast.get_by_role("button", name="Allow").click()
    screen.wait_for_function(HEARD)
    party.api("POST", party.room + "/next", token=party.host_token)

    # A reload stops the mic; the host's yes is still good, so it's one tap to get back.
    sam.reload()
    expect(host.locator("#phone-chip")).to_contain_text("No signal")
    party.shot(host, "host-no-signal")
    expect(sam.locator("#mic-start")).to_have_text("Get back on the mic")
    sam.locator("#mic-start").click()
    expect(sam.locator("#mic-body .pill")).to_contain_text("Live on")
    screen.wait_for_function(HEARD)
    assert party.asks()["asking"] == []

    # The screen reloads: the phone finds it again by itself.
    screen.reload()
    screen.mouse.click(600, 300)
    screen.wait_for_function(HEARD)
    expect(sam.locator("#mic-body .pill")).to_contain_text("Live on")

    # Jordan's up next and asks too: the host can swap.
    jordan = party.phone("Jordan")
    ask(jordan)
    expect(toast).to_contain_text("Jordan wants the phone mic too")
    party.shot(host, "host-swap")
    toast.get_by_role("button", name="Not now").click()
    expect(jordan.locator("#mic-body")).to_contain_text("Sam's phone is the mic.")
    party.shot(jordan, "phone-busy")
    assert screen.evaluate("() => !!mic.phone")

    # Sam's song ends, so their mic goes off by itself.
    party.api("POST", party.room + "/next", token=party.host_token)
    expect(sam.locator("#mic-body")).to_contain_text("That's a wrap. Nice one, Sam!")
    party.shot(sam, "phone-wrapped")
    expect(host.locator("#phone-chip")).to_be_hidden()
    screen.wait_for_function("() => !mic")
    assert sam.evaluate("() => !mic.on")

    # The host's switch, then the admin-only part is covered by test_phonemic.py.
    jordan.get_by_text("Back to the room").click()
    jordan.wait_for_timeout(300)
    party.api("PUT", party.room + "/options", {"phone_mic_who": "anyone"}, party.host_token)
    expect(dee.locator("#mic-start")).to_be_enabled()
    ask(dee)
    toast.get_by_role("button", name="Allow").click()
    expect(dee.locator("#mic-body .pill")).to_contain_text("Live on")
    host.get_by_role("switch", name="Let singers use their phone as a mic").click()
    expect(dee.locator("#mic-body")).to_contain_text("The phone mic is off.")
    party.shot(dee, "phone-off")
    expect(dee.locator("#mic-card")).to_be_hidden()
    screen.wait_for_function("() => !mic")


def through_the_server(party):
    """The phone and the screen can't reach each other, so the sound goes through the server."""
    party.api("PUT", party.room + "/options", {"phone_mic": True}, party.host_token)
    screen, host = party.screen(init="delete window.RTCPeerConnection"), party.host()
    sam = party.phone("Sam")
    ask(sam)
    host.locator("#phone-toasts").get_by_role("button", name="Allow").click()
    screen.wait_for_function(HEARD)
    assert sam.evaluate(ROUTE) == "server"
    expect(sam.locator("#mic-body .pill")).to_contain_text("Live on")

    # The network drops and comes back without anyone touching anything.
    sam.context.set_offline(True)
    sam.evaluate("() => dispatchEvent(new Event('online'))")
    expect(sam.locator(".oops")).to_contain_text("Connection dropped")
    party.shot(sam, "phone-dropped")
    sam.context.set_offline(False)
    expect(sam.locator("#mic-body .pill")).to_contain_text("Live on")
    screen.wait_for_function(HEARD)

    # The host turns it off: asking starts over.
    host.locator("#phone-chip").get_by_role("button", name="Turn off").click()
    expect(sam.locator("#mic-body")).to_contain_text("Your phone is off the mic.")
    party.shot(sam, "phone-kicked")
    sam.get_by_role("button", name="Ask again").click()
    host.locator("#phone-toasts").get_by_role("button", name="Deny").click()
    expect(sam.locator("#mic-body")).to_contain_text("Not this time.")


def interruptions(party):
    """A locked phone, a mic another app took, and a screen that starts its sound over. No taps, no asking."""
    party.api("PUT", party.room + "/options", {"phone_mic": True}, party.host_token)
    screen, host = party.screen(), party.host()
    sam = party.phone("Sam", init=LOCKABLE)
    ask(sam)
    host.locator("#phone-toasts").get_by_role("button", name="Allow").click()
    screen.wait_for_function(HEARD)
    pill = sam.locator("#mic-body .pill")

    lose = "() => { const t = window.stream.getAudioTracks()[0]; t.stop(); t.dispatchEvent(new Event('ended')); }"
    sam.evaluate(lose)  # taken for a moment: it opens the mic again by itself
    screen.wait_for_timeout(1500)
    screen.wait_for_function(HEARD)
    expect(pill).to_contain_text("Live on")

    sam.evaluate("() => { window.taken = true; }")  # a call: it can't have the mic back yet
    sam.evaluate(lose)
    expect(sam.locator(".oops")).to_contain_text("Your mic is paused")
    expect(host.locator("#phone-chip")).to_contain_text("No signal")
    party.shot(sam, "phone-paused")
    sam.get_by_role("button", name="Tap to get back on").click()
    expect(sam.locator(".oops")).to_contain_text("Another app has your mic")
    sam.evaluate("() => { window.taken = false; }")
    sam.get_by_role("button", name="Try again").click()
    expect(pill).to_contain_text("Live on")
    screen.wait_for_function(HEARD)
    expect(host.locator("#phone-chip")).to_contain_text("live")

    link = sam.evaluate("() => mic.live.link")
    sam.evaluate("() => lock(true)")
    sam.evaluate(lose)
    sam.wait_for_timeout(2200)
    sam.evaluate("() => lock(false)")
    sam.wait_for_function("(before) => mic.live.link > before", arg=link)
    expect(pill).to_contain_text("Live on")
    screen.wait_for_function(HEARD)

    screen.evaluate("() => { window.old = mic; reopenMixer(); }")  # what a creeping sound output triggers
    screen.wait_for_function("() => mic !== window.old")
    screen.wait_for_function(HEARD)
    assert party.asks()["asking"] == []


def recorded(party):
    """Next to a wired mic, into a recording, and off again without taking the wired mic along."""
    party.api("PUT", party.room + "/options", {"phone_mic": True}, party.host_token)
    screen, host, sam = party.screen(mic=True), party.host(), party.phone("Sam")
    expect(host.locator(".tv-tile")).to_have_count(1)
    display = party.asks()["screen"]
    party.api("PATCH", party.room + "/displays/" + display, {"mic": True, "record": True}, party.host_token)
    screen.wait_for_function("() => micState === 'on'")
    ask(sam)
    host.locator("#phone-toasts").get_by_role("button", name="Allow").click()
    screen.wait_for_function(HEARD)
    screen.wait_for_function("() => mic.strips.length === 1 && mic.strips[0].level()[1] > -60")
    party.api("POST", party.room + "/next", token=party.host_token)
    screen.wait_for_function("() => !!rec")
    screen.wait_for_timeout(5500)  # shorter takes are thrown away
    party.api("POST", party.room + "/next", token=party.host_token)
    screen.wait_for_function("() => mic && !mic.phone && mic.wired")
    for _ in range(40):
        takes = party.api("GET", party.room + "/recordings", token=party.host_token)
        if takes:
            break
        screen.wait_for_timeout(100)
    assert len(takes) == 1 and takes[0]["size"] > 5000, takes


def out_of_touch(party):
    """The phone keeps singing straight to the screen while the server can't hear it. Then a restart."""
    party.api("PUT", party.room + "/options", {"phone_mic": True, "phone_mic_who": "anyone"}, party.host_token)
    screen, host, sam = party.screen(), party.host(), party.phone("Sam", init=LOCKABLE)
    allow = host.locator("#phone-toasts").get_by_role("button", name="Allow")
    party.api("POST", party.room + "/next", token=party.host_token)
    ask(sam)
    allow.click()
    screen.wait_for_function(HEARD)
    pill, cut = sam.locator("#mic-body .pill"), "() => dispatchEvent(new Event('online'))"

    # Muted while cut off: still muted once it's back.
    sam.context.set_offline(True)
    sam.evaluate(cut)
    assert sam.evaluate(ROUTE) == "direct"
    sam.get_by_role("button", name="Tap to mute").click()
    sam.context.set_offline(False)
    expect(host.locator("#phone-chip")).to_contain_text("muted")
    screen.wait_for_function("() => phone.muted && mic.phone")
    expect(pill).to_contain_text("Muted")
    sam.get_by_role("button", name="Tap to unmute").click()
    screen.wait_for_function(HEARD)

    # A restart: nobody is on until the host says so again, on the phone, the screen and the host page alike.
    screen.context.set_offline(True)  # the phone goes quiet even before the screen is back in touch
    party.restart()
    expect(sam.locator("#mic-body")).to_contain_text("Asking the host", timeout=20000)
    assert not sam.evaluate("() => mic.on.direct")
    screen.wait_for_function("() => (mic.phone && mic.phone.level() || [-99, -99])[1] <= -60")
    screen.context.set_offline(False)
    screen.wait_for_function("() => !mic || !mic.phone", timeout=20000)
    expect(host.locator("#phone-chip")).to_be_hidden()
    screen.wait_for_timeout(2500)
    assert screen.evaluate("() => !mic")  # let go of altogether
    allow.click()
    screen.wait_for_function(HEARD)

    # A page that won't hang up is cut off by the screen all the same, once that's back in touch.
    screen.evaluate("() => { sock.onmessage = null; }")  # misses the "phone off"
    sam.evaluate("() => { RTCPeerConnection.prototype.close = () => {}; MediaStreamTrack.prototype.stop = () => {}; }")
    host.locator("#phone-chip").get_by_role("button", name="Turn off").click()
    expect(sam.locator("#mic-body")).to_contain_text("Your phone is off the mic.")
    screen.evaluate("() => sock.close()")
    screen.wait_for_function("() => !mic || !mic.phone")


def locked_at_the_end(party):
    """The song ends while the phone is locked: unlocking doesn't put the mic back on."""
    party.api("PUT", party.room + "/options", {"phone_mic": True, "phone_mic_who": "anyone"}, party.host_token)
    screen, host, sam = party.screen(), party.host(), party.phone("Sam", init=LOCKABLE)
    allow = host.locator("#phone-toasts").get_by_role("button", name="Allow")
    party.api("POST", party.room + "/next", token=party.host_token)
    ask(sam)
    allow.click()
    screen.wait_for_function(HEARD)
    sam.evaluate("() => lock(true)")
    sam.context.set_offline(True)
    sam.evaluate("() => dispatchEvent(new Event('online'))")
    expect(host.locator("#phone-chip")).to_contain_text("No signal")
    party.api("POST", party.room + "/next", token=party.host_token)
    screen.wait_for_function("() => !mic")
    sam.wait_for_timeout(2100)
    sam.context.set_offline(False)
    sam.evaluate("() => lock(false)")
    expect(sam.locator("#mic-body")).to_contain_text("That's a wrap.")
    sam.wait_for_timeout(500)
    assert party.asks()["live"] is None and screen.evaluate("() => !mic")
    sam.get_by_text("Back to the queue").click()

    # Next time it's one tap. The browser answers late, after another try, and nothing stays open behind it.
    sam.locator("#mic-start").click()
    screen.wait_for_function(HEARD)
    sam.evaluate("() => { window.held = new Promise((r) => { window.answer = r; }); }")
    sam.evaluate("() => { const t = window.stream.getAudioTracks()[0]; t.stop(); t.dispatchEvent(new Event('ended')); }")
    expect(sam.locator(".oops")).to_be_visible(timeout=10000)  # gave up waiting
    sam.get_by_role("button", name="Tap to get back on").click()
    sam.wait_for_timeout(1500)
    sam.evaluate("() => { window.held = null; answer(); }")
    sam.wait_for_function("() => window.mics.length >= 3 && window.mics.filter((t) => t.readyState === 'live').length === 1")
    screen.wait_for_function(HEARD)
    sam.evaluate("() => { window.before = window.mics.length; window.held = new Promise((r) => { window.answer = r; }); }")
    sam.evaluate("() => { const t = window.stream.getAudioTracks()[0]; t.stop(); t.dispatchEvent(new Event('ended')); }")
    sam.wait_for_timeout(1500)  # it's asking again when the host turns it off
    host.locator("#phone-chip").get_by_role("button", name="Turn off").click()
    expect(sam.locator("#mic-body")).to_contain_text("Your phone is off the mic.")
    sam.evaluate("() => { window.held = null; answer(); }")
    sam.wait_for_function("() => window.mics.length > window.before")
    sam.wait_for_timeout(200)
    assert sam.evaluate("() => window.mics.every((t) => t.readyState === 'ended')")


def blocked(party):
    """The browser says no to the microphone."""
    party.api("PUT", party.room + "/options", {"phone_mic": True}, party.host_token)
    sam = party.phone("Sam", init="navigator.mediaDevices.getUserMedia = () => Promise.reject(new DOMException('no', 'NotAllowedError'))")
    ask(sam)
    expect(sam.locator("#mic-body")).to_contain_text("The mic is blocked.")
    party.shot(sam, "phone-blocked")
    assert party.asks()["asking"] == []


def run_phone_checks(base_url, output, only=None, restart=None):
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=FAKE_MIC)
        for check in (first_song, comings_and_goings, through_the_server, interruptions, recorded, out_of_touch, locked_at_the_end, blocked):
            if only and check.__name__ != only:
                continue
            party = Party(browser, base_url, output, errors)
            party.restart = restart
            check(party)
            print("ok", check.__name__, flush=True)
        browser.close()
    assert not errors, errors


if __name__ == "__main__":
    from browser_smoke import preview_server

    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path, default=Path("/tmp/karaqueue-phone"))
    parser.add_argument("--only", help="run one check by name")
    args = parser.parse_args()
    args.screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="karaqueue-takes-") as takes:
        with preview_server(KARAQUEUE_RECORDINGS_DIR=takes) as url:
            run_phone_checks(url, args.screenshots, args.only, preview_server.restart)
