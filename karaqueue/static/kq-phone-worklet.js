// The two ends of a phone's sound when it goes through the server (kq-phone.js), on the audio thread.

// The phone: small packets of 16-bit sound, 10 ms each.
registerProcessor("kq-packer", class extends AudioWorkletProcessor {
  constructor() { super(); this.size = Math.round(sampleRate / 100); this.buf = new Int16Array(this.size); this.n = 0; }
  process([input]) {
    const x = input[0];
    if (x) for (let i = 0; i < x.length; i++) {
      this.buf[this.n++] = Math.max(-1, Math.min(1, x[i])) * 32767;
      if (this.n === this.size) { this.port.postMessage(this.buf.slice().buffer); this.n = 0; }
    }
    return true;
  }
});

// The screen: a short queue. It starts once 20 ms are waiting, plays silence when it runs dry, never holds
// more than 60 ms, and skips whatever part of the wait went unused for half a second. Late is worse than lossy.
registerProcessor("kq-player", class extends AudioWorkletProcessor {
  constructor() {
    super();
    this.cushion = sampleRate * 0.02;
    this.q = []; this.have = 0; this.pos = 0; this.playing = false; this.sum = 0; this.count = 0; this.low = Infinity;
    this.port.onmessage = ({ data }) => {
      const step = data.rate / sampleRate, src = new Int16Array(data.pcm), out = new Float32Array(Math.floor(src.length / step));
      for (let i = 0; i < out.length; i++) {
        const p = i * step, k = p | 0, f = p - k;
        out[i] = (src[k] * (1 - f) + (src[k + 1] ?? src[k]) * f) / 32768;
      }
      if (!out.length) return;
      this.q.push(out); this.have += out.length;
      while (this.have > sampleRate * 0.06) this.drop();
    };
  }
  drop() { this.have -= this.q[0].length - this.pos; this.q.shift(); this.pos = 0; }
  skip(n) {
    while (n > 0 && this.q.length) {
      const k = Math.min(n, this.q[0].length - this.pos);
      this.pos += k; this.have -= k; n -= k;
      if (this.pos === this.q[0].length) { this.q.shift(); this.pos = 0; }
    }
  }
  process(_, [output]) {
    const out = output[0];
    if (!this.playing && this.have >= this.cushion) this.playing = true;
    if (this.playing) for (let i = 0; i < out.length; i++) {
      if (!this.q.length) { this.playing = false; break; }
      out[i] = this.q[0][this.pos++]; this.have--;
      if (this.pos === this.q[0].length) { this.q.shift(); this.pos = 0; }
    }
    this.sum += this.have; this.low = Math.min(this.low, this.have);
    if (++this.count === 200) {
      this.port.postMessage(this.sum / this.count / sampleRate * 1000); // how long sound waits here, in ms
      if (this.low > this.cushion * 0.6) this.skip(Math.round(this.low - this.cushion * 0.4));
      this.sum = this.count = 0; this.low = Infinity;
    }
    return true;
  }
});
