// A phone as the room's microphone: the phone's end (sender, used by room.html) and the screen's end
// (receiver, used by screen.html). The sound goes straight across with WebRTC, or in small uncompressed
// pieces over the room's socket when the two can't reach each other. Being on time beats sounding
// perfect everywhere in here. phonemic.py decides who may be on, and carries the messages.
(function () {
  const WORKLET = "/static/kq-phone-worklet.js";
  const DIRECT_MS = 3000; // how long to try the direct way before going through the server
  const PHONE_MS = 60; // roughly what the phone's own microphone adds, which nothing here can measure
  const LATE_MS = 200; // when singers get told their voice is running late
  const pause = (ms) => new Promise((r) => setTimeout(r, ms));

  // Ask Opus for 10 ms packets, mono, no error correction: each of those trades quality for delay.
  function lowDelay(sdp) {
    const pt = (sdp.match(/a=rtpmap:(\d+) opus\/48000/i) || [])[1];
    if (!pt) return sdp;
    const fmtp = `a=fmtp:${pt} minptime=10;stereo=0;useinbandfec=0;usedtx=0;maxaveragebitrate=64000`;
    const line = new RegExp(`a=fmtp:${pt} .*`);
    sdp = line.test(sdp) ? sdp.replace(line, fmtp) : sdp.replace(new RegExp(`(a=rtpmap:${pt} .*)`), `$1\r\n${fmtp}`);
    return sdp.replace(/a=(max)?ptime:.*\r\n/g, "").replace(fmtp, `${fmtp}\r\na=ptime:10`);
  }

  // Network addresses can arrive before the description they belong to, so hold them until it's set.
  function iceInbox(pc) {
    const held = [];
    let ready = false;
    const add = (c) => pc.addIceCandidate(c).catch(() => {});
    return { add: (c) => ready ? add(c) : held.push(c), open: () => { ready = true; held.splice(0).forEach(add); } };
  }

  // ---- The phone. ----
  // on.state(msg): what the server says (asking, live, denied, busy, off, wrapped, kicked, moved, stopped).
  // on.link(live): whether the screen is playing it. on.trouble(kind): "", tap, taken, blocked, wifi or screen.
  // on.late(ms, network): the voice is running late, or 0 when it's fine again.
  function sender({ code, token, host, on }) {
    let ctx, stream, src, analyser, packer, sock, redialTimer, wait = 500, done = false;
    let pc, ice, n = 0, giveUp, link = 0, live = null, muted = false, kind = "", awaySince = 0, away = false;
    let pings = new Map(), pinged = 0, lates = 0, late = false, answered = false, opening = 0;
    // Tells this phone from another one the same singer is signed in on.
    const phone = Array.from(crypto.getRandomValues(new Uint8Array(8)), (b) => b.toString(16).padStart(2, "0")).join("");

    const send = (msg) => { if (sock && sock.readyState === 1) sock.send(JSON.stringify(msg)); };
    const track = () => stream && stream.getAudioTracks()[0];
    const micOk = () => { const t = track(); return !!t && t.readyState === "live" && !t.muted; };
    const trouble = (k) => { if (k !== kind) { kind = k; on.trouble(k); } };
    const setAway = (is) => { if (is !== away) { away = is; send({ type: "mic-away", on: is }); } };

    async function openMic() {
      if (stream) stream.getTracks().forEach((t) => t.stop());
      const mine = ++opening;
      const fresh = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false, channelCount: 1 } });
      // The answer can take a while, so the mic may be off again or a newer try on its way.
      if (done || mine !== opening) { fresh.getTracks().forEach((t) => t.stop()); return; }
      stream = fresh;
      if (src) src.disconnect();
      src = ctx.createMediaStreamSource(stream);
      src.connect(analyser);
      if (packer) src.connect(packer);
      applyMute();
      const t = track();
      if (pc && pc.getSenders()[0]) await pc.getSenders()[0].replaceTrack(t);
      // A call, Siri or another app took the mic, or gave it back.
      t.onended = t.onmute = t.onunmute = () => { if (t === track()) recover(); };
    }
    const applyMute = () => { if (track()) track().enabled = !muted; };

    // Call this from a tap: browsers open the microphone and start sound only then.
    async function open() {
      if (!navigator.mediaDevices || !window.AudioContext) throw Object.assign(new Error("No microphone here"), { name: "Unsupported" });
      ctx = new AudioContext({ latencyHint: "interactive" });
      ctx.resume();
      analyser = new AnalyserNode(ctx, { fftSize: 1024 });
      try {
        await Promise.all([ctx.audioWorklet.addModule(WORKLET), openMic()]);
      } catch (e) { close(); throw e; }
      if (done) return;
      ctx.onstatechange = () => { if (ctx.state !== "running") recover(); };
      document.addEventListener("visibilitychange", seen);
      addEventListener("pageshow", shown);
      addEventListener("online", redial);
      pinger = setInterval(ping, 3000);
      dial();
    }
    let pinger = null;

    function dial() {
      clearTimeout(redialTimer);
      const ws = sock = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws/" + code);
      ws.onopen = () => { away = false; ws.send(JSON.stringify({ type: "mic", token, host, phone, back: answered, muted })); };
      ws.onmessage = (e) => {
        let msg;
        try { msg = JSON.parse(e.data); } catch (_) { return; }
        if (msg.type === "mic") heard(msg);
        else if (msg.type === "phone-answer" && msg.n === n && pc) {
          pc.setRemoteDescription({ type: "answer", sdp: lowDelay(msg.sdp) }).then(() => ice.open(), () => connect("server"));
        } else if (msg.type === "phone-ice" && msg.n === n && ice) ice.add(msg.c);
        else if (msg.type === "phone-on" && msg.n === n) on.link(msg.on);
        else if (msg.type === "phone-pong") ponged(msg);
      };
      ws.onclose = (e) => {
        if (done || ws !== sock) return;
        if (e.code === 4404) return finish({ state: "off", detail: "This room has ended." });
        // The sound may well carry on without the server, so only say something's wrong when it doesn't.
        if (!(pc && pc.connectionState === "connected")) { on.link(false); if (live) trouble("wifi"); }
        if (e.code === 4429 || e.code === 1013) wait = 10000;
        redialTimer = setTimeout(dial, wait);
        wait = Math.min(wait * 2, 5000);
      };
    }
    // After a lock the socket can look open and be long gone. Let go of it quietly and dial again.
    function redial() {
      if (done || !sock) return;
      sock.onclose = sock.onmessage = sock.onopen = null;
      sock.close();
      wait = 500;
      dial();
    }

    function heard(msg) {
      if (msg.state !== "live" && msg.state !== "asking") return finish(msg);
      wait = 500;
      answered = true; // from here on it's reconnecting, not somebody tapping
      const was = live;
      live = msg.state === "live" ? msg : null;
      if (live) {
        muted = !!msg.muted;
        applyMute();
        if (msg.link !== link || !was) {
          link = msg.link;
          if (msg.screen) { connect(); trouble(""); recover(); } else { hangUp(); on.link(false); trouble("screen"); }
        }
      } else {
        if (was) { hangUp(); on.link(false); } // the server started over and lost its place
        trouble("");
      }
      on.state(msg);
    }

    function hangUp() {
      n++;
      clearTimeout(giveUp);
      if (pc) { pc.onconnectionstatechange = null; pc.close(); }
      pc = ice = null;
      if (packer) { try { src.disconnect(packer); } catch (_) {} packer.port.onmessage = null; packer = null; }
    }

    async function connect(way) {
      hangUp();
      on.link(false);
      const mine = n;
      if (way === "server" || !window.RTCPeerConnection) {
        send({ type: "mic-rate", n: mine, rate: Math.round(ctx.sampleRate) });
        packer = new AudioWorkletNode(ctx, "kq-packer", { numberOfOutputs: 0 });
        packer.port.onmessage = ({ data }) => { if (!muted && sock.readyState === 1 && sock.bufferedAmount < 8000) sock.send(data); };
        src.connect(packer);
        return;
      }
      const me = pc = new RTCPeerConnection();
      ice = iceInbox(me);
      const byServer = () => { if (me === pc) connect("server"); };
      giveUp = setTimeout(byServer, DIRECT_MS);
      me.onicecandidate = (e) => { if (e.candidate && me === pc) send({ type: "mic-ice", n: mine, c: e.candidate.toJSON() }); };
      me.onconnectionstatechange = () => {
        if (me !== pc) return;
        if (me.connectionState === "connected") { clearTimeout(giveUp); if (kind === "wifi") trouble(""); }
        if (me.connectionState === "failed") byServer();
        if (me.connectionState === "disconnected") setTimeout(() => { if (me === pc && me.connectionState === "disconnected") connect(); }, 2000);
      };
      try {
        me.addTrack(track(), stream);
        await me.setLocalDescription(await me.createOffer());
        send({ type: "mic-offer", n: mine, sdp: me.localDescription.sdp });
      } catch (_) { byServer(); }
    }

    // Every few seconds, how late the voice is: there and back over the network, plus the screen's own part.
    function ping() {
      if (!live || document.hidden) return;
      if (pings.size > 5) pings.clear();
      pings.set(++pinged, performance.now());
      send({ type: "mic-ping", n: pinged });
    }
    function ponged(msg) {
      const at = pings.get(msg.n);
      pings.delete(msg.n);
      if (at === undefined || msg.ms == null) return;
      const net = msg.net == null ? (performance.now() - at) / 2 : msg.net;
      const total = PHONE_MS + msg.ms + net;
      lates = total > LATE_MS ? Math.min(2, lates + 1) : Math.max(0, lates - 1);
      if (lates === 2) { late = true; on.late(total, net > 40); }
      else if (!lates && late) { late = false; on.late(0); }
    }

    // ---- Getting back on after a lock, a call or another app. Tries by itself first, and only asks
    // for a tap when the browser won't do it without one. ----
    let mending = false, again = false;
    async function recover(tapped) {
      if (done || document.hidden || !ctx) return;
      if (mending) { again = true; return; }
      mending = true;
      try {
        if (ctx.state !== "running") await Promise.race([ctx.resume(), pause(1000)]).catch(() => {});
        for (let i = 0; !micOk() && i < 5; i++) await pause(200); // it often comes back on its own
        let blocked = "";
        if (!micOk()) await Promise.race([openMic(), pause(4000)]).catch((e) => { blocked = e.name; });
        if (done || document.hidden) return;
        const ok = micOk() && ctx.state === "running";
        if (ok) { if (["tap", "taken", "blocked"].includes(kind)) trouble(""); }
        else trouble(blocked === "NotAllowedError" && tapped ? "blocked" : !micOk() && tapped ? "taken" : "tap");
        setAway(!ok);
      } finally { mending = false; if (again) { again = false; recover(); } }
    }
    function seen() {
      if (document.hidden) { awaySince = Date.now(); return; }
      if (awaySince && Date.now() - awaySince > 2000) redial(); // a fresh socket sets up a fresh connection
      awaySince = 0;
      recover();
    }
    const shown = (e) => { if (e.persisted) { awaySince = 1; seen(); } };

    function close() {
      done = true;
      clearTimeout(redialTimer);
      clearInterval(pinger);
      hangUp();
      document.removeEventListener("visibilitychange", seen);
      removeEventListener("pageshow", shown);
      removeEventListener("online", redial);
      if (stream) stream.getTracks().forEach((t) => { t.onended = t.onmute = t.onunmute = null; t.stop(); });
      if (ctx) { ctx.onstatechange = null; ctx.close().catch(() => {}); }
      if (sock) { sock.onclose = sock.onmessage = sock.onopen = null; sock.close(); }
    }
    function finish(msg) { if (!done) { close(); on.state(msg); } }

    return {
      open,
      get analyser() { return analyser; },
      get muted() { return muted; },
      get direct() { return !!pc && pc.connectionState === "connected"; },
      mute(to) { muted = to; applyMute(); send({ type: "mic-mute", on: to }); },
      retry() { if (ctx) ctx.resume(); return recover(true); },
      cancel() { send({ type: "mic-cancel" }); close(); },
      stop() { send({ type: "mic-stop" }); close(); },
    };
  }

  // ---- The screen. ----
  // changed() runs when there's new sound to plug in: source(ctx) then makes the Web Audio node for it.
  // The screen can swap its AudioContext and ask for the source again.
  function receiver({ send, changed, outputMs }) {
    let pc, ice, n = -1, sink, stream, rate = 0, player, buffered = 0, statTimer, net = null, last = {};
    const loaded = new WeakMap(); // AudioContext -> its worklet loading

    function drop() {
      clearInterval(statTimer);
      if (pc) pc.close();
      if (sink) sink.srcObject = null;
      pc = ice = sink = stream = player = null;
      rate = buffered = 0; net = null; last = {};
    }

    async function answer(msg) {
      drop();
      n = msg.n;
      changed();
      if (!window.RTCPeerConnection) return; // the phone gives up waiting and goes through the server
      const me = pc = new RTCPeerConnection();
      ice = iceInbox(me);
      me.onicecandidate = (e) => { if (e.candidate && me === pc) send({ type: "phone-ice", n: msg.n, c: e.candidate.toJSON() }); };
      me.ontrack = ({ receiver, track }) => {
        if (me !== pc) return;
        // Keep as little sound waiting as the browser allows.
        if ("jitterBufferTarget" in receiver) receiver.jitterBufferTarget = 0;
        if ("playoutDelayHint" in receiver) receiver.playoutDelayHint = 0;
        stream = new MediaStream([track]);
        sink = new Audio(); // Chrome gives Web Audio nothing from a call unless an element plays it too
        sink.muted = true;
        sink.srcObject = stream;
        sink.play().catch(() => {});
      };
      me.onconnectionstatechange = () => { if (me === pc && me.connectionState === "connected") changed(); };
      try {
        await me.setRemoteDescription({ type: "offer", sdp: msg.sdp });
        ice && me === pc && ice.open();
        await me.setLocalDescription(await me.createAnswer());
        if (me !== pc) return;
        send({ type: "phone-answer", n: msg.n, sdp: me.localDescription.sdp });
        statTimer = setInterval(() => stats(me).catch(() => {}), 1000);
      } catch (_) { if (me === pc) drop(); }
    }

    async function stats(me) {
      for (const s of (await me.getStats()).values()) {
        if (s.type === "candidate-pair" && s.nominated && s.currentRoundTripTime != null) net = s.currentRoundTripTime * 500;
        if (s.type === "inbound-rtp" && s.jitterBufferEmittedCount) {
          const made = s.jitterBufferEmittedCount - (last.count || 0);
          if (made > 0) buffered = (s.jitterBufferDelay - (last.delay || 0)) / made * 1000;
          last = { count: s.jitterBufferEmittedCount, delay: s.jitterBufferDelay };
        }
      }
    }

    // The node to plug into `ctx`, or null while nothing's coming in.
    async function source(ctx) {
      if (stream) return ctx.createMediaStreamSource(stream);
      if (!rate) return null;
      if (!loaded.has(ctx)) loaded.set(ctx, ctx.audioWorklet.addModule(WORKLET));
      await loaded.get(ctx);
      if (!rate) return null;
      const mine = player = new AudioWorkletNode(ctx, "kq-player", { numberOfInputs: 0, outputChannelCount: [1] });
      mine.port.onmessage = (e) => { if (mine === player) buffered = e.data; };
      return mine;
    }

    return {
      drop, source,
      get n() { return n; },
      get ready() { return !!stream || !!rate; },
      sound(pcm) { if (player && rate) player.port.postMessage({ rate, pcm }, [pcm]); },
      hear(msg) {
        if (msg.type === "phone-offer") answer(msg);
        else if (msg.type === "phone-ice") { if (msg.n === n && ice) ice.add(msg.c); }
        else if (msg.type === "phone-rate") { drop(); n = msg.n; rate = msg.rate; changed(); }
        else if (msg.type === "phone-ping") {
          send({ type: "phone-pong", n: msg.n, ms: Math.round(outputMs() + buffered), net: net === null ? null : Math.round(net) });
        }
      },
    };
  }

  window.KQPhone = { sender, receiver, lowDelay };
})();
