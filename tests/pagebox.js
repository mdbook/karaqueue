// Runs one of the pages, its whole script, in node on a small stand-in for the browser. Just enough of
// the DOM for what the pages do. The `page_script` fixture in conftest.py uses it.
const assert = require("node:assert/strict"), fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const STATIC = path.join(__dirname, "..", "karaqueue", "static");
const VOID = new Set(["meta", "link", "input", "br", "img", "hr", "path", "circle", "rect"]);
const settle = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)); };

// open("admin.html", "http://party.test/admin", { storage, serve }): `serve(call)` answers each fetch with
// [status, body], and `storage` is the browser's localStorage as a plain object.
async function open(file, url, { storage = {}, serve }) {
  const sent = [], flashes = [], timers = [];
  let doc;
  class Node {
    constructor(tag) {
      Object.assign(this, { tagName: tag.toUpperCase(), nodeType: 1, childNodes: [], parentNode: null, on: {}, attrs: {}, dataset: {},
        style: { setProperty() {} }, value: "", hidden: false, disabled: false, open: false, text: "" });
      const names = () => new Set((this.attrs.class || "").split(" ").filter(Boolean));
      const put = (set) => { this.attrs.class = [...set].join(" "); };
      this.classList = { add: (c) => put(names().add(c)), remove: (c) => { const n = names(); n.delete(c); put(n); }, contains: (c) => names().has(c),
        toggle: (c, on = !names().has(c)) => on ? this.classList.add(c) : this.classList.remove(c) };
    }
    get id() { return this.attrs.id || ""; }
    get type() { return this.attrs.type || (this.tagName === "BUTTON" ? "submit" : ""); }
    get className() { return this.attrs.class || ""; }
    set className(v) { this.attrs.class = v; }
    get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
    get isConnected() { return doc.documentElement.contains(this); }
    setAttribute(k, v) {
      this.attrs[k] = String(v);
      if (k === "value") this.value = String(v);
      if (["hidden", "disabled", "open"].includes(k)) this[k] = true;
      if (k.startsWith("data-")) this.dataset[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = String(v);
    }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(type, f) { (this.on[type] = this.on[type] || []).push(f); }
    put(nodes, at) {
      nodes = nodes.map((n) => n && n.nodeType ? n : Object.assign(new Node("#text"), { nodeType: 3, text: String(n) }));
      nodes.forEach((n) => { n.remove(); n.parentNode = this; });
      this.childNodes.splice(at, 0, ...nodes);
    }
    append(...nodes) { this.put(nodes, this.childNodes.length); }
    before(...nodes) { this.parentNode.put(nodes, this.parentNode.childNodes.indexOf(this)); }
    after(...nodes) { this.parentNode.put(nodes, this.parentNode.childNodes.indexOf(this) + 1); }
    replaceWith(...nodes) { if (this.parentNode) { this.before(...nodes); this.remove(); } }
    replaceChildren(...nodes) { [...this.childNodes].forEach((n) => n.remove()); this.append(...nodes); }
    remove() {
      if (!this.parentNode) return;
      if (this.contains(doc.activeElement)) doc.activeElement = doc.body;  // taken out of the page: focus is gone
      this.parentNode.childNodes = this.parentNode.childNodes.filter((n) => n !== this);
      this.parentNode = null;
    }
    contains(other) { for (let n = other; n; n = n.parentNode) if (n === this) return true; return false; }
    get textContent() { return this.childNodes.length ? this.childNodes.map((n) => n.textContent).join("") : this.text; }
    set textContent(v) { this.replaceChildren(); this.text = String(v); if (this.id === "flash" && v) flashes.push(String(v)); }
    set innerHTML(v) { this.replaceChildren(); }
    all() { return this.children.flatMap((c) => [c, ...c.all()]); }
    // tag, #id, .class, [attr] and [attr=value], also inside each other
    matches(selector) {
      const parts = selector.trim().split(/\s+/), last = parts.pop();
      const ok = (last.match(/^\w+|#[\w-]+|\.[\w-]+|\[[^\]]+\]/g) || []).every((p) => {
        if (p[0] === "#") return this.id === p.slice(1);
        if (p[0] === ".") return this.classList.contains(p.slice(1));
        if (p[0] !== "[") return this.tagName === p.toUpperCase();
        const [k, v] = p.slice(1, -1).split("=");
        return v === undefined ? k in this.attrs : (k === "type" ? this.type : this.attrs[k]) === v.replace(/"/g, "");
      });
      return ok && (!parts.length || !!(this.parentNode && this.parentNode.closest(parts.join(" "))));
    }
    closest(selector) { for (let n = this; n; n = n.parentNode) if (n.matches(selector)) return n; return null; }
    querySelectorAll(selector) { const any = selector.split(","); return this.all().filter((n) => any.some((s) => n.matches(s))); }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    focus() { doc.activeElement = this; }
    blur() { doc.activeElement = doc.body; }
    select() {}
    getBoundingClientRect() { return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
    // What a person does.
    async fire(type) {
      const e = { type, target: this, currentTarget: this, preventDefault() {}, stopPropagation() {} };
      await Promise.all([this["on" + type], ...(this.on[type] || [])].filter(Boolean).map((f) => f.call(this, e)));
    }
    async click() { if (!this.disabled) await this.fire("click"); }
    async submit() { if (!this.querySelector("button[type=submit]").disabled) await this.fire("submit"); }
  }

  const html = fs.readFileSync(path.join(STATIC, file), "utf8");
  doc = { hidden: false, title: "", documentElement: new Node("html"), createElement: (t) => new Node(t), createElementNS: (_, t) => new Node(t),
    addEventListener() {}, querySelector: (s) => doc.documentElement.querySelector(s), querySelectorAll: (s) => doc.documentElement.querySelectorAll(s),
    getElementById: (id) => doc.documentElement.all().find((n) => n.id === id) || null };
  let at = doc.documentElement;
  const markup = html.replace(/<!--[^]*?-->/g, "").replace(/<(script|style)\b[^]*?<\/\1>/g, "");
  for (const [, close, tag, attrs, self, text] of markup.matchAll(/<(\/?)(\w+)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*(\/?)>|([^<]+)/g)) {
    if (text) { if (text.trim()) at.append(text); continue; }
    if (tag === "html") continue;
    if (close) { at = at.closest(tag).parentNode; continue; }
    const el = new Node(tag);
    for (const [, k, v] of attrs.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) el.setAttribute(k, v === undefined ? "" : v);
    at.append(el);
    if (!self && !VOID.has(tag)) at = el;
  }
  doc.body = doc.activeElement = doc.querySelector("body");

  const u = new URL(url), went = [];
  const win = { document: doc, console, URL, URLSearchParams, Intl, crypto: globalThis.crypto, navigator: {}, isSecureContext: false, innerWidth: 1000, innerHeight: 800,
    location: { origin: u.origin, host: u.host, protocol: u.protocol, pathname: u.pathname, search: u.search, hash: u.hash, set href(v) { went.push(v); } },
    localStorage: { getItem: (k) => k in storage ? storage[k] : null, setItem: (k, v) => { storage[k] = String(v); }, removeItem: (k) => { delete storage[k]; } },
    history: { replaceState() {} }, confirm: () => true, scrollTo() {}, addEventListener() {}, setInterval: () => 0, clearInterval() {},
    requestAnimationFrame: () => 0, matchMedia: () => ({ matches: false, addEventListener() {} }), IntersectionObserver: class { observe() {} },
    WebSocket: class { send() {} },
    setTimeout: (run, ms) => timers.push({ run, ms }), clearTimeout: (i) => { if (timers[i - 1]) timers[i - 1].run = null; },
    fetch: async (at, o = {}) => {
      const call = { method: o.method || "GET", path: at, key: ((o.headers || {}).Authorization || "").replace("Bearer ", ""), body: o.body && JSON.parse(o.body) };
      sent.push(call);
      const [status, body] = await serve(call);
      return { ok: status < 400, status, json: async () => JSON.parse(JSON.stringify(body)) };
    } };
  win.window = win;
  vm.createContext(win);
  for (const [, src, inline] of html.matchAll(/<script(?: src="\/static\/([\w.-]+)")?>([^]*?)<\/script>/g)) {
    vm.runInContext(src ? fs.readFileSync(path.join(STATIC, src), "utf8") : inline, win);
  }
  await settle();
  // Let the waits of `ms` that are still on run out.
  const wait = async (ms) => { for (const t of timers.filter((t) => t.ms === ms)) { const run = t.run; t.run = null; if (run) await run(); } await settle(); };
  return { $: doc.getElementById, doc, sent, flashes, went, storage, wait, run: (code) => vm.runInContext(code, win),
    button: (text) => doc.documentElement.all().filter((n) => n.tagName === "BUTTON" && n.textContent === text) };
}

module.exports = { open, settle, assert };
