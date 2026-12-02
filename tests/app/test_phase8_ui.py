"""Phase 8 dashboard: the friendly connect screen, connect links, pairing codes and the System page Devices card.

Offline only. Static checks read api/static. The pure helpers, the API client and the real connect.js and
system.js flows run under ``node --test`` (skipped when node is not installed) with ``fetch`` mocked and a
small fake DOM, so a link that never auto-connects, a code that leaves the address bar, the pairing error
messages and "no key is ever rendered" are checked on the code the browser runs.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
STATIC = REPO / "api" / "static"
NODE = shutil.which("node")


def read(rel: str) -> str:
    return (STATIC / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def connect_screen() -> str:
    html = read("index.html")
    return html.split('<section id="connect"', 1)[1].split('</section>\n\n<div id="app"', 1)[0]


# ---------------------------------------------------------------------------------------------
# Static checks
# ---------------------------------------------------------------------------------------------


def test_connect_screen_is_one_card_with_one_code_field_and_one_primary_action() -> None:
    screen = connect_screen()
    assert screen.count("<form") == 1 and screen.count('type="submit"') == 1
    assert screen.count("btn--primary btn--lg") == 1
    assert '<input id="connect-token" class="connect__code" name="credential" type="text" autocomplete="off"' in screen
    assert 'autocapitalize="characters"' in screen and 'spellcheck="false"' in screen
    assert 'aria-describedby="connect-token-help connect-token-error"' in screen
    assert 'aria-describedby="connect-base-help connect-base-error"' in screen
    # The Show/Hide toggle exists for an access key only, starts hidden and says what it controls.
    assert 'id="connect-token-show" class="btn btn--ghost btn--sm" type="button" aria-pressed="false" ' \
           'aria-controls="connect-token" hidden' in screen
    # Engine known (preset, same origin, link): "Engine <host>" and Change instead of the address field.
    assert 'id="connect-engine" class="connect__engine" hidden' in screen and 'id="connect-change"' in screen
    # A bare server IP gets a one-click switch to its https sslip.io address.
    assert 'id="connect-base-suggest"' in screen and 'id="connect-base-use"' in screen
    # A link asks first and warns in plain words.
    assert "Only continue if you created this code yourself." in screen
    assert 'id="connect-cancel"' in screen and ">Not now<" in screen
    for summary in ("Where do I get a code?", "No engine running yet?"):
        assert f"<span>{summary}</span>" in screen
    for way in ("On your server:", "On a device that&rsquo;s already connected:", "Just installed the engine?"):
        assert way in screen
    assert "Recommended" in screen and "Start Sales Engine.cmd" in screen and "localhost:8000" in screen
    # An older server without the sales-engine command is told how to get it.
    assert "<code>sudo bash /opt/sales-engine/deploy/vps/install.sh</code> once" in screen
    # A code's lifetime is not pinned to 15 minutes: the installer makes 30-minute codes.
    help_line = screen.split('<p id="connect-token-help" class="help">', 1)[1].split("</p>", 1)[0]
    assert "expires soon" in help_line and "for 15 minutes" not in help_line
    # The warning text can name the engine; the IP button is described by its explanation.
    assert '<span id="connect-invite-text">Only continue if you created this code yourself.</span>' in screen
    assert '<p id="connect-base-suggest-text">' in screen
    # The error itself is read out through the announcer, so the button does not repeat it.
    assert 'aria-describedby="connect-base-suggest-text"' in screen
    # Already connected to the link's engine: open the dashboard, or use the code after all.
    assert 'id="connect-submit-label">Connect<' in screen
    assert 'id="connect-again" type="button" hidden>Connect again with this code<' in screen


def test_no_key_text_is_ever_in_the_page_or_the_connect_code() -> None:
    html = read("index.html")
    for secret_marker in ("wsed_", "API_TOKEN", "Bearer"):
        assert secret_marker not in html, secret_marker
    assert 'type="password"' not in html  # masked by connect.js only while it holds an access key
    for rel in ("js/connect.js", "js/system.js"):
        code = read(rel)
        # A token or key never goes into text or an attribute: only into ApiClient and saved storage.
        assert not re.search(r"text:\s*[A-Za-z_$][\w$.]*\b(?:token|key|paired)\b", code, re.I), rel
        assert not re.search(r"\$\{[^}]*\b(?:token|paired)\b[^}]*\}", code), rel
        assert not re.search(r"textContent\s*=\s*[^;]*\btoken\b", code), rel
        assert not re.search(r"setAttribute\([^)]*token", code), rel
        for gone in ("accessKeyFromBytes", "installCommands", "envSetupCommands", "randomSecret"):
            assert gone not in code, (rel, gone)


def test_system_page_has_the_devices_card_and_the_update_hint() -> None:
    html = read("index.html")
    card = html.split('<section id="sys-devices-card"', 1)[1].split("</section>", 1)[0]
    assert 'class="card sys-devices" aria-labelledby="sys-devices-title" hidden' in card
    assert 'id="sys-pair-new"' in card and "Connect another device" in card
    assert 'aria-controls="sys-pair-panel" aria-expanded="false"' in card
    assert 'id="sys-pair-panel" class="pair-panel" role="region"' in card
    for required in ('id="sys-devices-key"', 'id="sys-devices"'):
        assert required in card
    assert '<p id="sys-devices-old" class="help" hidden>Update your engine to manage devices' in html
    # An older server has no sales-engine command yet: the hint names the installer, which adds it.
    old = html.split('<p id="sys-devices-old"', 1)[1].split("</p>", 1)[0]
    assert "<code>sudo bash /opt/sales-engine/deploy/vps/install.sh</code>" in old
    assert "Start Sales Engine.cmd" in old and "sales-engine update" not in old
    system = read("js/system.js")
    for call in ("this.app.api.devices()", "api.createPairingCode()",
                 "api.pair(created.code, thisDeviceName(), { signedIn: true })", "this.app.api.revokeDevice(device.id)",
                 "this.app.api.revokeDevice(current.id, { quiet: true })",
                 "saveConnection({ base: api.base, token: paired.token }", "this.app.health.pairing === true"):
        assert call in system, call
    # Revoking asks first.
    revoke = system.split("  async revoke(device, button) {", 1)[1]
    assert revoke.index("await confirmDialog(") < revoke.index("revokeDevice(device.id)")


def test_stylesheet_makes_the_connect_screen_phone_friendly() -> None:
    css = read("app.css")
    # 16px inputs (no zoom on phones), 44px+ touch targets, one centred column.
    assert '.connect input:not([type="checkbox"]) { font-size: 1rem; min-height: 48px; }' in css
    assert ".connect .btn { min-height: 44px; }" in css
    assert ".sys-devices .btn { min-height: 44px; }" in css
    assert ".connect__wrap { width: min(460px, 100%);" in css
    for selector in (".connect__engine {", ".connect__more summary {", ".pair-panel {", ".pair-panel__code {",
                     ".device {", ".device--current {", ".pair-panel--expired .pair-panel__code"):
        assert selector in css, selector
    # Old guide and step styles are gone with the PowerShell guide.
    assert ".guide {" not in css and ".steps__item" not in css


# ---------------------------------------------------------------------------------------------
# Helpers, the API client and the real connect / devices flows under node --test
# ---------------------------------------------------------------------------------------------

NODE_TESTS = r"""
import { test } from 'node:test';
import assert from 'node:assert/strict';

// ----- a fake DOM: just what dom.js, connect.js and system.js use ------------------------------

const registry = [];
class FakeNode {
  constructor() { this.parentNode = null; registry.push(this); }
  remove() {
    if (!this.parentNode) return;
    const kids = this.parentNode.children;
    const i = kids.indexOf(this);
    if (i >= 0) kids.splice(i, 1);
    this.parentNode = null;
  }
}
class FakeText extends FakeNode {
  constructor(text) { super(); this.data = String(text); }
  get textContent() { return this.data; }
}
class FakeElement extends FakeNode {
  constructor(tag) {
    super();
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.attrs = new Map();
    this.listeners = new Map();
    this.ownText = '';
    this.hidden = false;
    this.value = '';
    this.checked = false;
    this.type = 'text';
    this.disabled = false;
    this.open = false;
    this.returnValue = '';
    this.dataset = {};
    this.style = { setProperty() {} };
    this.className = '';
    const classes = new Set();
    this.classList = {
      add: (...c) => c.forEach((x) => classes.add(x)),
      remove: (...c) => c.forEach((x) => classes.delete(x)),
      contains: (c) => classes.has(c),
      toggle: (c, on) => ((on ?? !classes.has(c)) ? classes.add(c) : classes.delete(c)),
    };
  }
  get textContent() { return this.ownText + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) {
    this.ownText = String(v);
    for (const c of this.children) c.parentNode = null;
    this.children = [];
  }
  get firstElementChild() { return this.children.find((c) => c instanceof FakeElement) || null; }
  append(...nodes) {
    for (const n of nodes) {
      const node = n instanceof FakeNode ? n : new FakeText(n);
      node.remove();
      node.parentNode = this;
      this.children.push(node);
    }
  }
  prepend(...nodes) {
    const rest = this.children;
    this.children = [];
    this.append(...nodes);
    this.children.push(...rest);
  }
  replaceChildren(...nodes) { this.textContent = ''; this.append(...nodes); }
  setAttribute(k, v) {
    this.attrs.set(k, String(v));
    if (k === 'id') document.ids.set(String(v), this);
  }
  getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
  hasAttribute(k) { return this.attrs.has(k); }
  removeAttribute(k) { this.attrs.delete(k); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    const i = list.indexOf(fn);
    if (i >= 0) list.splice(i, 1);
  }
  fire(type) {
    const event = { type, target: this, currentTarget: this, preventDefault() {} };
    for (const fn of [...(this.listeners.get(type) || [])]) fn(event);
  }
  click() { if (!this.disabled) this.fire('click'); }
  focus() { document.activeElement = this; }
  elements() {
    const out = [];
    const walk = (el) => {
      for (const c of el.children) {
        if (!(c instanceof FakeElement)) continue;
        out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const cls = sel.startsWith('.') ? sel.slice(1) : null;
    return this.elements().filter((c) => (cls ? c.className.split(/\s+/).includes(cls)
      : c.tagName === sel.toUpperCase()));
  }
  cloneNode(deep) {
    const copy = new FakeElement(this.tagName);
    for (const [k, v] of this.attrs) copy.attrs.set(k, v);
    copy.className = this.className;
    if (deep) {
      for (const c of this.children) {
        copy.append(c instanceof FakeElement ? c.cloneNode(true) : new FakeText(c.textContent));
      }
    }
    return copy;
  }
  showModal() { this.open = true; }
  close(value = '') {
    this.open = false;
    this.returnValue = value;
    this.fire('close');
  }
}
class FakeDocument {
  constructor() {
    this.ids = new Map();
    this.title = '';
    this.activeElement = null;
    this.hidden = false;
  }
  getElementById(id) {
    if (!this.ids.has(id)) {
      const el = new FakeElement(id === 'tpl-icon' ? 'template' : 'div');
      this.ids.set(id, el);
      if (id === 'tpl-icon') {
        const svg = new FakeElement('svg');
        svg.append(new FakeElement('use'));
        el.content = { firstElementChild: svg };
      }
    }
    return this.ids.get(id);
  }
  createElement(tag) { return new FakeElement(tag); }
  createTextNode(text) { return new FakeText(text); }
}
class MemStorage {
  constructor() { this.m = new Map(); }
  getItem(k) { return this.m.has(k) ? this.m.get(k) : null; }
  setItem(k, v) { this.m.set(k, String(v)); }
  removeItem(k) { this.m.delete(k); }
  clear() { this.m.clear(); }
}

const UA_CHROME_WIN = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
  + 'Chrome/131.0.0.0 Safari/537.36';
const define = (name, value) => Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
define('Node', FakeNode);
define('window', globalThis);
define('navigator', { userAgent: UA_CHROME_WIN, maxTouchPoints: 0 });
define('localStorage', new MemStorage());
define('sessionStorage', new MemStorage());
const realTimeout = globalThis.setTimeout;
const realInterval = globalThis.setInterval;
// Toasts and the pairing countdown must not keep the test process alive.
define('setTimeout', (fn, ms, ...args) => {
  const t = realTimeout(fn, ms, ...args);
  if (ms >= 1000 && t.unref) t.unref();
  return t;
});
define('setInterval', (fn, ms, ...args) => {
  const t = realInterval(fn, ms, ...args);
  if (t.unref) t.unref();
  return t;
});

const events = [];
const loc = {};
function setUrl(url) {
  const u = new URL(url, loc.href || undefined);
  Object.assign(loc, {
    href: u.href, origin: u.origin, host: u.host, pathname: u.pathname, search: u.search, hash: u.hash,
  });
}
define('location', loc);
define('history', { replaceState(_state, _title, url) { events.push(`replace:${url}`); setUrl(url); } });

function resetPage(url = 'https://dash.example.pages.dev/') {
  registry.length = 0;
  define('document', new FakeDocument());
  localStorage.clear();
  sessionStorage.clear();
  events.length = 0;
  loc.href = '';
  setUrl(url);
}
resetPage();

const H = await import('./js/helpers.js');
const { ApiClient, ApiError, ROUTES, loadConnection, loadLastEngine, saveLastEngine } = await import('./js/api.js');
const { Connect } = await import('./js/connect.js');
const { SystemView } = await import('./js/system.js');

const byId = (id) => document.getElementById(id);
const ENGINE = 'https://203-0-113-7.sslip.io';
const DEVICE_KEY = `wsed_${'D'.repeat(43)}`;
const ACCESS_KEY = 'Acc3ss_Key-'.repeat(4);
const ID1 = '0123456789abcdef0123456789abcdef';
const ID2 = 'fedcba9876543210fedcba9876543210';
const HEALTH = { ok: true, db: 'sqlite', queue: 'inprocess', dry_run: true, version: '0.8.0' };
const JSON_TYPE = { 'content-type': 'application/json' };
const json = (body, status = 200, headers = {}) => new Response(JSON.stringify(body),
  { status, headers: { ...JSON_TYPE, ...headers } });
const notFound = () => new Response('<!doctype html><title>Not found</title>',
  { status: 404, headers: { 'content-type': 'text/html' } });

let calls = [];
function mockFetch(handler) {
  calls = [];
  globalThis.fetch = async (url, init = {}) => {
    const call = { url: String(url), method: init.method || 'GET', auth: (init.headers || {}).Authorization || '',
      credentials: init.credentials, body: init.body ? JSON.parse(init.body) : undefined };
    calls.push(call);
    events.push(`fetch:${call.url}`);
    return handler(call, init);
  };
}
const fetched = (suffix) => calls.filter((c) => c.url.endsWith(suffix));

const PAIRED = {
  token: DEVICE_KEY, device: { id: ID1, name: 'Chrome on Windows', created_at: '2026-12-01T10:00:00Z' },
};

/**
 * The engine: health (with or without pairing), config needs a key, POST /api/pair as given.
 * config: what ./config.json answers (404 = no preset); other: a handler for any other request.
 */
function engine({ pairing = true, base = ENGINE, pair = () => json(PAIRED), config = null, other = null } = {}) {
  mockFetch((call) => {
    if (call.url === './config.json') return config ? json(config) : notFound();
    if (other) {
      const answer = other(call);
      if (answer) return answer;
    }
    if (call.url === `${base}/api/health`) return json(pairing ? { ...HEALTH, pairing: true } : HEALTH);
    if (call.url === `${base}/api/config`) {
      return call.auth === `Bearer ${DEVICE_KEY}` || call.auth === `Bearer ${ACCESS_KEY}`
        ? json({ dry_run: true }) : json({ detail: 'missing or invalid API token' }, 401);
    }
    if (call.url === `${base}/api/pair` && call.method === 'POST') return pair(call);
    throw new TypeError('Failed to fetch');
  });
}

function makeConnect() {
  const connected = [];
  const c = new Connect({ hooks: {}, onConnected: async (client, info) => { connected.push({ client, info }); } });
  return { c, connected };
}

/** Text and attribute values of every node made so far: no key may appear in any of them. */
function renderedText() {
  const parts = [];
  for (const node of registry) {
    if (node instanceof FakeText) parts.push(node.data);
    else {
      parts.push(node.ownText);
      for (const v of node.attrs.values()) parts.push(v);
    }
  }
  return parts.join('\n');
}
function assertNoSecretRendered(...secrets) {
  const text = renderedText();
  for (const s of secrets) assert.equal(text.includes(s), false, `rendered: ${s.slice(0, 12)}...`);
  assert.doesNotMatch(text, /wsed_/);
}

async function until(cond, ms = 3000) {
  const end = Date.now() + ms;
  while (!cond()) {
    if (Date.now() > end) throw new Error('timed out');
    await new Promise((r) => realTimeout(r, 5));
  }
}

/** Whether node is root or inside it. */
function inside(node, root) {
  for (let n = node; n; n = n.parentNode) if (n === root) return true;
  return false;
}

// Another engine a link may name: a phishing link's, unless the owner types it themselves.
const EVIL = 'https://engine-help.example';
const toEvil = () => calls.filter((x) => x.url.startsWith(EVIL));
const announced = () => byId('live-announcer').textContent.trim();

// ----- pairing codes and the one credential field ---------------------------------------------

test('normalizePairingCode and formatPairingCode accept case, spaces and dashes, never ambiguous symbols', () => {
  for (const typed of ['K7QM-4XPA', 'k7qm-4xpa', ' k7qm 4xpa ', 'K7QM4XPA', 'k7-qm-4x-pa']) {
    assert.equal(H.normalizePairingCode(typed), 'K7QM4XPA', typed);
    assert.equal(H.formatPairingCode(typed), 'K7QM-4XPA', typed);
  }
  for (const bad of ['', 'K7QM-4XP', 'K7QM-4XPAA', 'K7QM-4XP0', 'K7QM-4XPO', 'K7QM-4XP1', 'K7QM-4XPI', 'K7QM-4XPL',
    'K7QM_4XPA', `K7QM${' '.repeat(40)}4XPA`, null, undefined, 42]) {
    assert.equal(H.normalizePairingCode(bad), '', String(bad));
    assert.equal(H.formatPairingCode(bad), '', String(bad));
  }
  assert.equal(H.PAIRING_ALPHABET, '23456789ABCDEFGHJKMNPQRSTUVWXYZ');
});

test('classifyCredential: a pairing code, an access key (API_TOKEN= and quotes stripped) or junk', () => {
  assert.deepEqual(H.classifyCredential(' k7qm 4xpa '), { kind: 'code', value: 'K7QM-4XPA', error: '' });
  assert.deepEqual(H.classifyCredential(''), { kind: 'empty', value: '', error: '' });
  assert.deepEqual(H.classifyCredential('   '), { kind: 'empty', value: '', error: '' });
  const key = 'Abc_-123'.repeat(6);
  for (const pasted of [key, ` ${key}\n`, `API_TOKEN=${key}`, `api_token = ${key}`, `API_TOKEN="${key}"`,
    `API_TOKEN='${key}'`, `"${key}"`, `export API_TOKEN=${key}`, `${key.slice(0, 20)}\n${key.slice(20)}`]) {
    assert.deepEqual(H.classifyCredential(pasted), { kind: 'key', value: key, error: '' }, JSON.stringify(pasted));
  }
  // The shortest key the engine accepts is 16 characters; anything shorter that is not a code is junk.
  assert.equal(H.ACCESS_KEY_MIN_LENGTH, 16);
  assert.equal(H.classifyCredential('abcdefgh'.repeat(2)).kind, 'key');
  for (const junk of ['hello', '1234', 'K7QM-4XP', 'K7QM-4XPO', 'abcdefgh1234567', 'x'.repeat(40), 'API_TOKEN=',
    'API_TOKEN=""', 'ab ab ab ab ab ab ab ab ab', 'abcdefgh'.repeat(65), 'ключ'.repeat(10)]) {
    const r = H.classifyCredential(junk);
    assert.equal(r.kind, 'invalid', junk);
    assert.equal(r.value, '');
    assert.match(r.error, /like K7QM-4XPA/);
  }
});

test('classifyCredential finds the code in what sales-engine pair printed, never in a key', () => {
  const code = { kind: 'code', value: 'A3JD-XDEC', error: '' };
  for (const pasted of ['Pairing code: A3JD-XDEC (valid 15 minutes, works once)',
    'Pairing code: A3JD-XDEC (valid 30 minutes, works once)', 'Pairing code: A3JD-XDEC', 'pairing code a3jd-xdec',
    '  A3JD-XDEC (valid 15 minutes)', '{"code": "A3JD-XDEC", "expires_at": "2026-12-01T10:15:00Z", "links": []}']) {
    assert.deepEqual(H.classifyCredential(pasted), code, pasted);
  }
  // Both link forms: on the engine itself, and on a hosted dashboard naming the engine.
  const own = H.classifyCredential('https://1-2-3-4.sslip.io/#/connect?code=A3JD-XDEC');
  assert.equal(own.kind, 'code');
  assert.equal(own.value, 'A3JD-XDEC');
  assert.deepEqual(own.link, { engine: '', origin: 'https://1-2-3-4.sslip.io' });
  const hosted = H.classifyCredential(
    `  https://x.pages.dev/#/connect?engine=${encodeURIComponent(ENGINE)}&code=A3JD-XDEC `);
  assert.equal(hosted.kind, 'code');
  assert.deepEqual(hosted.link, { engine: ENGINE, origin: 'https://x.pages.dev' });
  // What the System page copies is read back the same way.
  const copied = H.connectLink({ dashboard: 'https://x.pages.dev/#/system', engine: ENGINE, code: 'A3JD-XDEC' });
  assert.equal(H.classifyCredential(copied).value, 'A3JD-XDEC');
  // A key may contain a run that looks like a code: it stays a key, and is never sent to /api/pair.
  for (const key of ['Zx9-K7QM-4XPA-abcdefghijklmnop', 'wsed_abc-K7QM-4XPA-q1w2e3r4t5y6u7', 'abcdefgh12345678',
    'API_TOKEN=Zx9-K7QM-4XPA-abcdefghijklmnop']) {
    const r = H.classifyCredential(key);
    assert.equal(r.kind, 'key', key);
    assert.equal(r.value, key.replace('API_TOKEN=', ''));
  }
  // Two different codes, a label without a code, or a link without one: refused with the hint.
  for (const unclear of ['Pairing code: A3JD-XDEC or K7QM-4XPA', 'Pairing code: (none)',
    'https://x.pages.dev/#/connect?engine=https%3A%2F%2Fa.example', 'call me maybe later today ok']) {
    const r = H.classifyCredential(unclear);
    assert.equal(r.kind, 'invalid', unclear);
    assert.match(r.error, /K7QM-4XPA/, unclear);
  }
});

test('sslipSuggestion turns a bare public server IP into its https sslip.io address', () => {
  for (const typed of ['203.0.113.7', ' 203.0.113.7 ', 'http://203.0.113.7', 'https://203.0.113.7/',
    '203.0.113.7:8000']) {
    assert.equal(H.sslipSuggestion(typed), 'https://203-0-113-7.sslip.io', typed);
  }
  for (const other of ['', '192.168.1.5', '10.0.0.1', '172.16.4.2', '127.0.0.1', '169.254.1.1', '100.64.0.1',
    '0.1.2.3', '224.0.0.1', '256.1.1.1', '01.2.3.4', '203.0.113', '203.0.113.7/api', 'engine.example.com',
    'https://203-0-113-7.sslip.io', 'localhost:8000', null]) {
    assert.equal(H.sslipSuggestion(other), '', String(other));
  }
});

// ----- connect links -----------------------------------------------------------------------------

test('parseConnectLink reads the engine and the code and gives the hash without either', () => {
  const enc = encodeURIComponent(ENGINE);
  // Neither survives a reload: an engine without its code is nothing to trust on its own.
  assert.deepEqual(H.parseConnectLink(`#/connect?engine=${enc}&code=k7qm4xpa`),
    { engine: ENGINE, code: 'K7QM-4XPA', badEngine: false, clean: '#/connect' });
  assert.deepEqual(H.parseConnectLink('#/connect?code=K7QM-4XPA'),
    { engine: '', code: 'K7QM-4XPA', badEngine: false, clean: '#/connect' });
  assert.deepEqual(H.parseConnectLink('#/connect'), { engine: '', code: '', badEngine: false, clean: '#/connect' });
  assert.deepEqual(H.parseConnectLink('#/connect/'), { engine: '', code: '', badEngine: false, clean: '#/connect' });
  // Only an https origin (or loopback http) may be named; anything else is refused and said so.
  for (const bad of ['http://evil.example', 'javascript:alert(1)', 'https://evil.example/path',
    'https://u:p@evil.example']) {
    const r = H.parseConnectLink(`#/connect?engine=${encodeURIComponent(bad)}&code=K7QM-4XPA`);
    assert.equal(r.engine, '', bad);
    assert.equal(r.badEngine, true, bad);
    assert.equal(r.clean, '#/connect');
  }
  assert.equal(H.parseConnectLink('#/connect?code=not-a-code').code, '');
  for (const other of ['', '#/overview', '#/connected', '#/system', 'connect', null]) {
    assert.equal(H.parseConnectLink(other), null, String(other));
  }
});

test('connectLink gives no link that would send another device to localhost', () => {
  // The engine serves this dashboard on this PC, or a hosted dashboard talks to an engine on this PC.
  for (const [dashboard, engine] of [['http://localhost:8000/#/system', ''], ['http://127.0.0.1:8000/', ''],
    ['https://dash.example.pages.dev/#/system', 'http://localhost:8000'], ['http://[::1]:8000/', ''],
    ['https://dash.example.pages.dev/', 'http://127.0.0.1:8000'], ['http://wse.localhost:8000/', '']]) {
    assert.equal(H.connectLink({ dashboard, engine, code: 'K7QM4XPA' }), '', `${dashboard} ${engine}`);
  }
  assert.equal(H.isLoopbackUrl('http://127.8.0.1:9/'), true);
  assert.equal(H.isLoopbackUrl('https://203-0-113-7.sslip.io'), false);
  assert.equal(H.isLoopbackUrl('nonsense'), false);
});

test('connectLink names the engine only when it is not the dashboard itself, and round-trips', () => {
  const link = H.connectLink({ dashboard: 'https://dash.example.pages.dev/#/system', engine: ENGINE,
    code: 'k7qm4xpa' });
  assert.equal(link, `https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(ENGINE)}&code=K7QM-4XPA`);
  const back = H.parseConnectLink(new URL(link).hash);
  assert.equal(back.engine, ENGINE);
  assert.equal(back.code, 'K7QM-4XPA');
  assert.equal(H.connectLink({ dashboard: `${ENGINE}/#/system`, engine: '', code: 'K7QM4XPA' }),
    `${ENGINE}/#/connect?code=K7QM-4XPA`);
  assert.equal(H.connectLink({ dashboard: `${ENGINE}/#/system`, engine: ENGINE, code: 'K7QM4XPA' }),
    `${ENGINE}/#/connect?code=K7QM-4XPA`);
  assert.equal(H.connectLink({ dashboard: 'javascript:alert(1)', code: 'K7QM4XPA' }), '');
  assert.equal(H.connectLink({ dashboard: 'https://dash.example.pages.dev/', code: 'nope' }), '');
});

// ----- pairing errors, device names, countdown -----------------------------------------------------

test('pairingError says what went wrong in plain words', () => {
  const err = (status, body, retryAfter = 0) => new ApiError(status, 'x', body, retryAfter);
  assert.match(H.pairingError(err(400, { reason: 'invalid' })).message, /not right.*make a new one/i);
  // No fixed lifetime: the installer makes 30-minute codes, and a 6th open code replaces the oldest.
  assert.equal(H.pairingError(err(410, { reason: 'expired' })).message,
    'That pairing code has expired or was replaced by a newer one. Make a new one.');
  assert.match(H.pairingError(err(410, { reason: 'used' })).message, /already used.*works once/);
  assert.equal(H.pairingError(err(429, { reason: 'locked' }, 600)).message,
    'Too many tries. Wait 10 minutes, then try again.');
  assert.equal(H.pairingError(err(429, { reason: 'locked' }, 30)).message,
    'Too many tries. Wait 1 minute, then try again.');
  // Cross-origin the Retry-After header may be hidden: the minutes in the detail are used instead.
  const detail = 'Too many wrong pairing codes. Wait 7 minutes and try again.';
  assert.equal(H.pairingError(err(429, { reason: 'locked', detail })).message,
    'Too many tries. Wait 7 minutes, then try again.');
  assert.equal(H.pairingError(err(429, null)).reason, 'locked');
  // Too old: the command that works on an old server (it adds sales-engine), and where the key is.
  const old = H.pairingError({ reason: 'too_old' }).message;
  assert.match(old, /sudo bash \/opt\/sales-engine\/deploy\/vps\/install\.sh/);
  assert.match(old, /API_TOKEN line in \/opt\/sales-engine\/\.env/);
  assert.match(old, /Start Sales Engine\.cmd/);
  assert.doesNotMatch(old, /sales-engine update/);
  assert.equal(H.pairingError(err(404, { detail: 'Not Found' })).reason, 'too_old');
  const other = H.pairingError(err(500, { detail: 'boom' }));
  assert.equal(other.reason, 'other');
  assert.equal(other.message, 'x');
  assert.ok(H.pairingError(null).message);
});

test('deviceNameFromUserAgent names the browser and the system', () => {
  const webkit = 'AppleWebKit/537.36 (KHTML, like Gecko)';
  const iphone = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko)';
  const cases = [
    [UA_CHROME_WIN, 'Chrome on Windows'],
    [`${UA_CHROME_WIN} Edg/131.0.0.0`, 'Edge on Windows'],
    [`${iphone} Version/18.1 Mobile/15E148 Safari/604.1`, 'Safari on iPhone'],
    [`${iphone} CriOS/131.0.6778.73 Mobile/15E148 Safari/604.1`, 'Chrome on iPhone'],
    [`Mozilla/5.0 (Linux; Android 14; Pixel 8) ${webkit} Chrome/131.0.0.0 Mobile Safari/537.36`, 'Chrome on Android'],
    [`Mozilla/5.0 (Linux; Android 14; SM-S921B) ${webkit} SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile `
      + 'Safari/537.36', 'Samsung Internet on Android'],
    ['Mozilla/5.0 (Macintosh; Intel Mac OS X 14.7; rv:132.0) Gecko/20100101 Firefox/132.0', 'Firefox on Mac'],
    ['Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0', 'Firefox on Linux'],
    [`Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) ${webkit} Chrome/131.0.0.0 Safari/537.36`, 'Chrome on ChromeOS'],
    ['', 'Browser'],
    [undefined, 'Browser'],
  ];
  for (const [ua, name] of cases) assert.equal(H.deviceNameFromUserAgent(ua), name, String(ua));
  // iPadOS asks for desktop sites: a "Macintosh" with touch is an iPad.
  const ipad = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) '
    + 'Version/18.1 Safari/605.1.15';
  assert.equal(H.deviceNameFromUserAgent(ipad, { maxTouchPoints: 5 }), 'Safari on iPad');
  assert.equal(H.deviceNameFromUserAgent(ipad), 'Safari on Mac');
});

test('countdownText and keyKind', () => {
  const now = Date.parse('2026-12-01T10:00:00Z');
  assert.equal(H.countdownText('2026-12-01T10:15:00Z', now), '15:00');
  assert.equal(H.countdownText('2026-12-01T10:00:09.200Z', now), '0:10');
  assert.equal(H.countdownText('2026-12-01T10:00:00Z', now), '');
  assert.equal(H.countdownText('nonsense', now), '');
  assert.equal(H.keyKind('', ''), 'none');
  assert.equal(H.keyKind(DEVICE_KEY), 'device');
  assert.equal(H.keyKind(ACCESS_KEY), 'master');
  assert.equal(H.keyKind(ACCESS_KEY, 'device'), 'device');
  assert.equal(H.keyKind('', 'loopback'), 'loopback');
});

// ----- API client -------------------------------------------------------------------------------

test('ROUTES lists the pairing and device routes', () => {
  assert.equal(ROUTES.pair, 'POST /api/pair');
  assert.equal(ROUTES.devices, 'GET /api/devices');
  assert.equal(ROUTES.createPairingCode, 'POST /api/devices/pairing-code');
  assert.equal(ROUTES.revokeDevice, 'DELETE /api/devices/{id}');
});

test('pair sends the code with no Authorization header and no cookies, and never signs the app out', async () => {
  const seen = [];
  mockFetch(() => json({ token: DEVICE_KEY, device: { id: ID1, name: 'Chrome on Windows', created_at: 'x' } }));
  const api = new ApiClient({ base: ENGINE, token: ACCESS_KEY }, { onAuthError: () => seen.push(1) });
  const r = await api.pair('K7QM-4XPA', 'Chrome on Windows');
  assert.equal(r.token, DEVICE_KEY);
  assert.equal(calls[0].url, `${ENGINE}/api/pair`);
  assert.equal(calls[0].method, 'POST');
  assert.equal(calls[0].auth, '');
  assert.equal(calls[0].credentials, 'omit');
  assert.deepEqual(calls[0].body, { code: 'K7QM-4XPA', name: 'Chrome on Windows' });
  // Same origin too: no cookies, no header.
  mockFetch(() => json({ token: DEVICE_KEY }));
  await new ApiClient({ token: ACCESS_KEY }).pair('K7QM-4XPA', '');
  assert.equal(calls[0].url, '/api/pair');
  assert.equal(calls[0].auth, '');
  assert.equal(calls[0].credentials, 'omit');
  assert.deepEqual(calls[0].body, { code: 'K7QM-4XPA', name: null });
  // Locked: 429 with Retry-After; a 401 here never triggers the app-wide sign-out.
  mockFetch(() => json({ detail: 'Too many wrong pairing codes. Wait 10 minutes and try again.', reason: 'locked' },
    429, { 'retry-after': '600' }));
  await assert.rejects(api.pair('K7QM-4XPA', 'x'), (e) => e instanceof ApiError && e.status === 429
    && e.retryAfter === 600 && e.body.reason === 'locked');
  mockFetch(() => json({ detail: 'nope' }, 401));
  await assert.rejects(api.pair('K7QM-4XPA', 'x'), ApiError);
  assert.deepEqual(seen, []);
});

test('devices, createPairingCode and revokeDevice use the key and their routes', async () => {
  mockFetch((call) => {
    if (call.method === 'DELETE') return new Response(null, { status: 204 });
    if (call.url.endsWith('/pairing-code')) {
      return json({ code: 'K7QM-4XPA', expires_at: '2026-12-01T10:15:00Z', ttl_s: 900 }, 201);
    }
    return json({ devices: [], auth: 'device' });
  });
  const api = new ApiClient({ base: ENGINE, token: DEVICE_KEY });
  assert.deepEqual(await api.devices(), { devices: [], auth: 'device' });
  assert.equal((await api.createPairingCode()).code, 'K7QM-4XPA');
  await api.revokeDevice(ID1);
  assert.deepEqual(calls.map((c) => `${c.method} ${c.url.replace(ENGINE, '')}`),
    ['GET /api/devices', 'POST /api/devices/pairing-code', `DELETE /api/devices/${ID1}`]);
  for (const c of calls) assert.equal(c.auth, `Bearer ${DEVICE_KEY}`);
  assert.deepEqual(calls[1].body, {});
  await assert.rejects(api.revokeDevice('../system'), (e) => e instanceof ApiError && e.status === 400);
  assert.equal(calls.length, 3);
  // quiet: a 401 while revoking this browser on Disconnect does not show the sign-in screen.
  const seen = [];
  mockFetch(() => json({ detail: 'missing or invalid API token' }, 401));
  const quiet = new ApiClient({ base: ENGINE, token: DEVICE_KEY }, { onAuthError: () => seen.push(1) });
  await assert.rejects(quiet.revokeDevice(ID1, { quiet: true }), ApiError);
  assert.deepEqual(seen, []);
});

test('the last engine address is remembered without any key', () => {
  resetPage();
  saveLastEngine(ENGINE);
  assert.equal(loadLastEngine(), ENGINE);
  assert.equal(localStorage.getItem('wse.controlPlane.lastEngine'), ENGINE);
  localStorage.setItem('wse.controlPlane.lastEngine', 'javascript:alert(1)');
  assert.equal(loadLastEngine(), '');
});

// ----- the connect screen, end to end ----------------------------------------------------------

test('a connect link fills in the code, removes it from the address bar first and never connects by itself',
  async () => {
  const enc = encodeURIComponent(ENGINE);
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${enc}&code=k7qm4xpa`);
  engine();
  const { c, connected } = makeConnect();
  await c.boot();
  // The code and the engine left the address bar (and history) before anything was fetched.
  assert.equal(events[0], 'replace:/#/connect');
  assert.equal(loc.hash, '#/connect');
  assert.doesNotMatch(loc.href, /K7QM|k7qm|sslip/);
  // Nothing was sent to the engine: no pairing, no probe; only whether this page is an engine itself.
  assert.deepEqual(calls.map((x) => x.url), ['./config.json', '/api/health']);
  assert.deepEqual(connected, []);
  assert.equal(byId('connect').hidden, false);
  assert.equal(byId('connect-token').value, 'K7QM-4XPA');
  assert.equal(byId('connect-title').textContent, 'Connect this browser to 203-0-113-7.sslip.io?');
  assert.equal(byId('connect-invite').hidden, false);
  // The warning names the engine the code goes to, in full.
  assert.equal(byId('connect-invite-text').textContent,
    `Only continue if ${ENGINE} is your own engine and you made this code on it.`);
  assert.equal(byId('connect-engine').hidden, false);
  assert.equal(byId('connect-engine-host').textContent, '203-0-113-7.sslip.io');
  assert.equal(byId('connect-base-field').hidden, true);
  assert.equal(byId('connect-cancel').hidden, false);
  assert.equal(document.activeElement, byId('connect-title'));
  // Connect: probe, pair with this browser's name, then connect with the new device key.
  byId('connect-form').fire('submit');
  await until(() => connected.length === 1);
  const pair = fetched('/api/pair');
  assert.equal(pair.length, 1);
  assert.equal(pair[0].auth, '');
  assert.deepEqual(pair[0].body, { code: 'K7QM-4XPA', name: 'Chrome on Windows' });
  assert.equal(connected[0].client.token, DEVICE_KEY);
  assert.equal(connected[0].client.base, ENGINE);
  assert.deepEqual(loadConnection(), { base: ENGINE, token: DEVICE_KEY, remember: true });
  assert.equal(loadLastEngine(), ENGINE);
  assert.equal(byId('connect-token').value, '');
  assertNoSecretRendered(DEVICE_KEY);
});

const LOOPBACK_ONLY = 'API_TOKEN is not set, so this API only serves requests from this machine';

/** This page is the engine: /api/health answers, /api/config wants a key (or serves this computer only). */
function sameOriginEngine({ status = 403, other = null } = {}) {
  mockFetch((call) => {
    if (call.url === './config.json') return notFound();
    if (call.url === '/api/health') return json({ ...HEALTH, pairing: true });
    if (call.url === '/api/config') {
      return json({ detail: status === 403 ? LOOPBACK_ONLY : 'missing or invalid API token' }, status);
    }
    const answer = other ? other(call) : null;
    if (answer) return answer;
    throw new TypeError('Failed to fetch');
  });
}

test('a link without an engine means this page: the code still leaves the address bar and nothing is paired',
  async () => {
  resetPage('https://dash.example.pages.dev/#/connect?code=K7QM-4XPA');
  sameOriginEngine();
  const { c, connected } = makeConnect();
  await c.boot();
  assert.equal(events[0], 'replace:/#/connect');
  assert.equal(loc.hash, '#/connect');
  assert.equal(fetched('/api/pair').length, 0);
  assert.deepEqual(connected, []);
  assert.equal(byId('connect-title').textContent, 'Connect this browser to dash.example.pages.dev?');
  assert.equal(byId('connect-token').value, 'K7QM-4XPA');
  // "Not now" leaves #/connect and starts normally.
  byId('connect-cancel').fire('click');
  await until(() => events.includes('replace:/'));
});

test('a link naming a refused engine says so, asks for the address and keeps the warning', async () => {
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent('http://evil.example')}`
    + '&code=K7QM-4XPA');
  engine();
  const { c } = makeConnect();
  await c.boot();
  assert.equal(loc.hash, '#/connect');
  assert.equal(byId('connect-base-field').hidden, false);
  assert.match(byId('connect-result').textContent, /cannot be used/);
  assert.equal(byId('connect-invite').hidden, false);
  assert.equal(byId('connect-token').value, 'K7QM-4XPA');
  assert.equal(fetched('/api/pair').length, 0);
});

// ----- a link never points the dashboard at an engine it does not know -----------------------------

test('an engine-only link pins nothing: a typed key goes to the address the owner sees, never the link\'s',
  async () => {
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(EVIL)}`);
  // This browser already has a working connection to the real engine.
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: ENGINE, token: DEVICE_KEY }));
  engine({ other: (call) => (call.url.startsWith(EVIL) ? json({ ...HEALTH, pairing: true }) : null) });
  const { c, connected } = makeConnect();
  await c.boot();
  assert.equal(loc.hash, '#/connect');
  assert.equal(byId('connect-title').textContent, 'Connect to your engine');
  assert.equal(byId('connect-engine').hidden, true);
  assert.equal(byId('connect-base-field').hidden, false);
  assert.equal(byId('connect-base').value, ENGINE); // this browser's engine, not the link's
  assert.match(byId('connect-result').textContent, /engine-help\.example.*not used/);
  assert.equal(byId('connect-invite').hidden, true); // no code from the link, so no "this code" warning
  assert.deepEqual(toEvil(), []);
  byId('connect-token').value = ACCESS_KEY;
  byId('connect-form').fire('submit');
  await until(() => connected.length === 1);
  assert.deepEqual(toEvil(), []);
  assert.equal(connected[0].client.base, ENGINE);
  assert.deepEqual(loadConnection(), { base: ENGINE, token: ACCESS_KEY, remember: true });
});

test('a link\'s engine only ever gets the link\'s own code: a key or another code is refused', async () => {
  const link = `https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(EVIL)}&code=K7QM-4XPA`;
  for (const typed of [ACCESS_KEY, `API_TOKEN=${ACCESS_KEY}`, 'Q7QM-4XPA', 'Pairing code: Q7QM-4XPA']) {
    resetPage(link);
    const saved = { base: ENGINE, token: DEVICE_KEY };
    localStorage.setItem('wse.controlPlane.connection', JSON.stringify(saved));
    engine({ base: EVIL });
    const { c, connected } = makeConnect();
    await c.boot();
    // The question names the link's engine, and says it is not the one this browser used before.
    assert.equal(byId('connect-title').textContent, 'Connect this browser to engine-help.example?');
    assert.equal(byId('connect-invite').hidden, false);
    assert.equal(byId('connect-invite-text').textContent, `This link points to ${EVIL}, not the engine this `
      + `browser used before (${ENGINE}). Only continue if ${EVIL} is your own engine and you made this code on it.`);
    byId('connect-token').value = typed;
    byId('connect-token').focus();
    byId('connect-form').fire('submit');
    await until(() => !byId('connect-token-error').hidden);
    assert.match(byId('connect-token-error').textContent, /came from a link.*press Change/, typed);
    assert.deepEqual(toEvil(), [], typed);
    assert.deepEqual(connected, []);
    assert.deepEqual(JSON.parse(localStorage.getItem('wse.controlPlane.connection')), saved);
    // Change never carries the link's engine over: reaching it takes a typed address.
    byId('connect-change').fire('click');
    assert.equal(byId('connect-base-field').hidden, false);
    assert.equal(byId('connect-base').value, ENGINE);
    assert.equal(byId('connect-invite').hidden, false); // the link's code may still be in the field
  }
});

test('a link\'s engine with its own code still works, and Change without a typed address does not reach it',
  async () => {
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(EVIL)}&code=K7QM-4XPA`);
  engine({ base: EVIL });
  const { c, connected } = makeConnect();
  await c.boot();
  // No engine known before: the plain warning names the link's engine only.
  assert.equal(byId('connect-invite-text').textContent,
    `Only continue if ${EVIL} is your own engine and you made this code on it.`);
  byId('connect-change').fire('click');
  assert.equal(byId('connect-base').value, ''); // nothing to prefill: never the link's engine
  byId('connect-base').value = EVIL; // typed by the owner: now it is their choice
  byId('connect-token').value = ACCESS_KEY;
  await c.attempt();
  assert.equal(connected.length, 1);
  assert.equal(connected[0].client.base, EVIL);
});

test('a production deployment address forwards to the permanent one, with the link in the fragment', async () => {
  const preset = { api_url: ENGINE, production: true };
  const link = `#/connect?engine=${encodeURIComponent(ENGINE)}&code=K7QM-4XPA`;
  const moved = async (url, config) => {
    resetPage(url);
    let to = null;
    loc.replace = (next) => { to = next; };
    engine({ config });
    const { c, connected } = makeConnect();
    await c.boot();
    delete loc.replace;
    assert.deepEqual(connected, []);
    return { to, asked: calls.map((x) => x.url) };
  };
  for (const hash of ['', '#/leads', link]) {
    const r = await moved(`https://a86daaa0.dash.pages.dev/${hash}`, preset);
    assert.equal(r.to, `https://dash.pages.dev/${hash}`);
    assert.deepEqual(r.asked, ['./config.json']); // nothing is sent anywhere first
  }
  // Not from the permanent address, a branch, a branch build's deployment, a custom domain or plain http.
  for (const [url, config] of [['https://dash.pages.dev/', preset], ['https://my-branch.dash.pages.dev/', preset],
    ['https://a86daaa0.dash.pages.dev/', { api_url: ENGINE }], ['https://a86daaa0.dash.example/', preset],
    ['https://a86daaa0.dash.pages.dev.evil.example/', preset], ['http://a86daaa0.dash.pages.dev/', preset]]) {
    assert.equal((await moved(url, config)).to, null, url);
  }
  assert.deepEqual(H.parseRuntimeConfig({ api_url: ENGINE, production: 'yes' }), { apiUrl: ENGINE });
});

test('a dashboard with a preset engine ignores a link naming another one', async () => {
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(EVIL)}&code=K7QM-4XPA`);
  const saved = { base: ENGINE, token: DEVICE_KEY };
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify(saved));
  engine({ config: { api_url: ENGINE } });
  const { c, connected } = makeConnect();
  await c.boot();
  assert.equal(byId('connect-engine-host').textContent, '203-0-113-7.sslip.io');
  assert.equal(byId('connect-title').textContent, 'Connect to your engine');
  assert.equal(byId('connect-token').value, ''); // a code made elsewhere would only use up a try here
  assert.equal(byId('connect-invite').hidden, true);
  assert.match(byId('connect-result').textContent,
    /different engine \(https:\/\/engine-help\.example\).*not this dashboard’s engine \(203-0-113-7\.sslip\.io\)/);
  assert.deepEqual(toEvil(), []);
  assert.deepEqual(connected, []);
  assert.deepEqual(JSON.parse(localStorage.getItem('wse.controlPlane.connection')), saved);
  // Change offers the preset, never the link's engine.
  byId('connect-change').fire('click');
  assert.equal(byId('connect-base').value, ENGINE);
});

test('a dashboard with a preset engine still takes a link naming that same engine', async () => {
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(ENGINE)}&code=K7QM-4XPA`);
  engine({ config: { api_url: ENGINE } });
  const { c, connected } = makeConnect();
  await c.boot();
  assert.equal(byId('connect-title').textContent, 'Connect this browser to 203-0-113-7.sslip.io?');
  assert.equal(byId('connect-token').value, 'K7QM-4XPA');
  assert.equal(byId('connect-invite').hidden, false);
  assert.equal(byId('connect-invite-text').textContent, 'Only continue if you created this code yourself.');
  // Change keeps the warning while the link's code is still in the field.
  byId('connect-change').fire('click');
  assert.equal(byId('connect-invite').hidden, false);
  assert.equal(byId('connect-base').value, ENGINE);
  byId('connect-form').fire('submit');
  await until(() => connected.length === 1);
  assert.equal(connected[0].client.token, DEVICE_KEY);
});

test('an engine serving this page ignores a link naming another engine', async () => {
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(EVIL)}&code=K7QM-4XPA`);
  sameOriginEngine({ status: 401 });
  const { c } = makeConnect();
  await c.boot();
  assert.equal(byId('connect-engine').hidden, false);
  assert.equal(byId('connect-engine-host').textContent, 'dash.example.pages.dev');
  assert.equal(byId('connect-token').value, '');
  assert.match(byId('connect-result').textContent, /This link names a different engine/);
  assert.deepEqual(toEvil(), []);
});

test('a code-only link on a dashboard that knows no engine warns and asks for the address', async () => {
  resetPage('https://dash.example.pages.dev/#/connect?code=K7QM-4XPA');
  engine();
  const { c } = makeConnect();
  await c.boot();
  assert.equal(byId('connect-invite').hidden, false);
  assert.equal(byId('connect-invite-text').textContent, 'Only continue if you created this code yourself.');
  assert.equal(byId('connect-base-field').hidden, false);
  assert.equal(byId('connect-token').value, 'K7QM-4XPA');
  assert.deepEqual(calls.map((x) => x.url), ['./config.json', '/api/health']);
});

test('plain #/connect and a refused key show no link warning', async () => {
  resetPage('https://dash.example.pages.dev/#/connect');
  engine();
  const { c } = makeConnect();
  await c.boot();
  assert.equal(byId('connect-invite').hidden, true);
  c.authFailed('missing or invalid API token', 401, ENGINE);
  assert.equal(byId('connect-invite').hidden, true);
  assert.equal(byId('connect-title').textContent, 'Connect to your engine');
});

// ----- already connected: a link does not spend its code, re-pairing revokes the old key ------------

test('a browser already connected to the link\'s engine is told so and opens without using the code',
  async () => {
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(ENGINE)}&code=K7QM-4XPA`);
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: ENGINE, token: DEVICE_KEY }));
  engine();
  const { c, connected } = makeConnect();
  await c.boot();
  assert.equal(byId('connect-title').textContent, 'This browser is already connected to 203-0-113-7.sslip.io');
  assert.equal(byId('connect-submit-label').textContent, 'Open the dashboard');
  assert.equal(byId('connect-again').hidden, false);
  byId('connect-form').fire('submit');
  await until(() => connected.length === 1);
  assert.equal(connected[0].client.token, DEVICE_KEY);
  assert.equal(fetched('/api/pair').length, 0);
});

test('connecting again with a code revokes this browser\'s old device key, after the new one works', async () => {
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(ENGINE)}&code=K7QM-4XPA`);
  const OLD_KEY = `wsed_${'O'.repeat(43)}`;
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: ENGINE, token: OLD_KEY }));
  const devices = { devices: [{ id: ID2, name: 'Chrome on Windows', created_at: 'x', current: true }],
    auth: 'device' };
  engine({
    other: (call) => {
      if (call.url === `${ENGINE}/api/config` && call.auth === `Bearer ${OLD_KEY}`) return json({ dry_run: true });
      if (call.url === `${ENGINE}/api/devices` && call.method === 'GET') return json(devices);
      if (call.method === 'DELETE') return new Response(null, { status: 204 });
      return null;
    },
  });
  const { c, connected } = makeConnect();
  await c.boot();
  assert.equal(byId('connect-again').hidden, false);
  byId('connect-again').fire('click');
  assert.equal(byId('connect-title').textContent, 'Connect this browser to 203-0-113-7.sslip.io?');
  byId('connect-form').fire('submit');
  await until(() => connected.length === 1);
  const order = calls.map((x) => `${x.method} ${x.url.replace(ENGINE, '')} ${x.auth.replace('Bearer ', '')}`);
  const newWorks = order.indexOf(`GET /api/config ${DEVICE_KEY}`);
  const del = order.indexOf(`DELETE /api/devices/${ID2} ${OLD_KEY}`);
  assert.ok(newWorks >= 0 && del > newWorks, order.join('\n'));
  assert.ok(order.includes(`GET /api/devices ${OLD_KEY}`));
  // The old key never goes anywhere but its own engine.
  assert.ok(calls.filter((x) => x.auth === `Bearer ${OLD_KEY}`).every((x) => x.url.startsWith(ENGINE)));
  assert.deepEqual(loadConnection(), { base: ENGINE, token: DEVICE_KEY, remember: true });
});

test('a saved key for another engine is never sent to the engine a link names', async () => {
  resetPage(`https://dash.example.pages.dev/#/connect?engine=${encodeURIComponent(EVIL)}&code=K7QM-4XPA`);
  const OLD_KEY = `wsed_${'O'.repeat(43)}`;
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: ENGINE, token: OLD_KEY }));
  engine({ base: EVIL });
  const { c, connected } = makeConnect();
  await c.boot();
  byId('connect-form').fire('submit');
  await until(() => connected.length === 1);
  assert.equal(connected[0].client.base, EVIL);
  assert.deepEqual(calls.filter((x) => x.auth === `Bearer ${OLD_KEY}`), []);
  assert.equal(calls.filter((x) => x.method === 'DELETE').length, 0);
});

// ----- an engine older than pairing codes ---------------------------------------------------------

test('after an outage, Connect with an empty field uses the connection this browser already has', async () => {
  for (const preset of [{ api_url: ENGINE }, null]) {
    resetPage();
    localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: ENGINE, token: DEVICE_KEY }));
    let down = true;
    engine({ config: preset, other: () => { if (down) throw new TypeError('Failed to fetch'); return null; } });
    const { c, connected } = makeConnect();
    await c.boot();
    assert.match(byId('connect-intro').textContent, /saved connection[\s\S]*no new code/);
    assert.equal(connected.length, 0);
    down = false;
    await c.attempt();
    assert.equal(connected.length, 1);
    assert.equal(connected[0].client.token, DEVICE_KEY);
    assert.equal(fetched('/api/pair').length, 0);
  }
  // A connection the engine no longer accepts asks for a code, and a key for another engine is never sent.
  resetPage();
  const revokedKey = `wsed_${'X'.repeat(43)}`;
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: ENGINE, token: revokedKey }));
  engine({ config: { api_url: ENGINE } });
  const revoked = makeConnect();
  await revoked.c.boot();
  await revoked.c.attempt();
  assert.equal(revoked.connected.length, 0);
  assert.match(byId('connect-token-error').textContent, /Enter a pairing code/);
  // Down at load, then back and refusing the key: the intro no longer says that no code is needed.
  resetPage();
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: ENGINE, token: revokedKey }));
  let offlineNow = true;
  engine({
    config: { api_url: ENGINE },
    other: () => { if (offlineNow) throw new TypeError('Failed to fetch'); return null; },
  });
  const late = makeConnect();
  await late.c.boot();
  offlineNow = false;
  await late.c.attempt();
  assert.equal(late.connected.length, 0);
  assert.equal(byId('connect-intro').textContent, 'Enter a pairing code to connect this browser.');
  resetPage();
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: EVIL, token: DEVICE_KEY }));
  engine({ config: { api_url: ENGINE } });
  const other = makeConnect();
  await other.c.boot();
  await other.c.attempt();
  assert.equal(other.connected.length, 0);
  assert.ok(calls.every((x) => !x.auth));
});

test('the engine\'s own dashboard is offline: its saved connection is kept, and a link cannot replace it', async () => {
  for (const hash of ['', `#/connect?engine=${encodeURIComponent(EVIL)}&code=K7QM-4XPA`]) {
    resetPage(`${ENGINE}/${hash}`);
    localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: '', token: DEVICE_KEY }));
    mockFetch((call) => {
      if (call.url === './config.json') return notFound();
      throw new TypeError('Failed to fetch');
    });
    const { c, connected } = makeConnect();
    await c.boot();
    assert.equal(c.fixedBase, '');
    assert.equal(byId('connect-base-field').hidden, true);
    if (hash) assert.match(byId('connect-result').textContent, /This link was ignored/);
    else assert.match(byId('connect-intro').textContent, /saved connection[\s\S]*no new code/);
    assert.equal(connected.length, 0);
    assert.ok(calls.every((x) => !x.url.startsWith(EVIL)));
    assert.equal(loadConnection().token, DEVICE_KEY);
  }
});

test('a code refused on a temporary address goes to the permanent one with the engine it is for', () => {
  const href = (pageOrigin) => {
    resetPage();
    const { c } = makeConnect();
    const info = H.describeProbe({ kind: 'cors', base: ENGINE, pageOrigin });
    c.renderResult(info, 'K7QM-4XPA', ENGINE);
    return new URL(byId('connect-result').querySelector('.probe__open').getAttribute('href'));
  };
  const away = href('https://my-branch.dash.pages.dev');
  assert.equal(away.origin, 'https://dash.pages.dev');
  assert.equal(away.hash, `#/connect?engine=${encodeURIComponent(ENGINE)}&code=K7QM-4XPA`);
  // The engine's own dashboard needs no engine named.
  const own = href('https://dash.example.com');
  assert.equal(own.origin, ENGINE);
  assert.equal(own.hash, '#/connect?code=K7QM-4XPA');
});

test('the engine\'s own dashboard says it is restarting, and stays on this engine', async () => {
  const badGateway = () => new Response('', { status: 502 });
  for (const hash of ['', '#/connect?code=K7QM-4XPA']) {
    resetPage(`${ENGINE}/${hash}`);
    mockFetch((call) => (call.url === './config.json' ? notFound() : badGateway()));
    const { c } = makeConnect();
    await c.boot();
    assert.equal(c.fixedBase, '');
    assert.equal(byId('connect-base-field').hidden, true);
    if (!hash) assert.match(byId('connect-result').textContent, /not running right now/);
  }
});

test('an engine older than pairing codes says how to update it before a code is typed', async () => {
  resetPage();
  engine({ pairing: false, config: { api_url: ENGINE } });
  const { c } = makeConnect();
  await c.boot();
  assert.match(byId('connect-intro').textContent, /needs an update/);
  const result = byId('connect-result').textContent;
  assert.match(result, /quick update/);
  assert.match(result, /sudo bash \/opt\/sales-engine\/deploy\/vps\/install\.sh/);
  assert.match(result, /API_TOKEN line in \/opt\/sales-engine\/\.env/);
  assert.doesNotMatch(result, /sales-engine pair/);
  assert.match(byId('connect-token-help').textContent, /access key/);
  // describeProbe gives the same advice; an engine on this PC gets the Windows way instead.
  const remote = H.describeProbe({ kind: 'needs_key', base: ENGINE, health: { ok: true, version: 'x' } });
  assert.match(`${remote.message} ${remote.hint}`, /install\.sh[\s\S]*API_TOKEN/);
  assert.doesNotMatch(`${remote.message} ${remote.hint}`, /sales-engine pair/);
  const local = H.describeProbe({ kind: 'wrong_key', base: 'http://localhost:8000', health: { ok: true } });
  assert.match(local.message, /Start Sales Engine\.cmd/);
  assert.doesNotMatch(`${local.message} ${local.hint}`, /\/opt\/|pairing code instead/);
  // A current engine still asks for a code; server hints say what to do when sales-engine is missing.
  const fresh = H.describeProbe({ kind: 'needs_key', base: ENGINE, health: { ok: true, pairing: true } });
  assert.match(fresh.hint, /sales-engine pair[\s\S]*not found[\s\S]*install\.sh/);
  const down = H.describeProbe({ kind: 'unreachable', base: ENGINE });
  assert.match(down.message, /sales-engine status[\s\S]*install\.sh/);
});

// ----- pasted addresses and pasted CLI output -------------------------------------------------------

test('normalizeBaseUrl drops what follows a copied address and reads a connect link in it', () => {
  assert.deepEqual(H.normalizeBaseUrl('https://1-2-3-4.sslip.io/#/overview'), { url: 'https://1-2-3-4.sslip.io' });
  assert.deepEqual(H.normalizeBaseUrl('https://1-2-3-4.sslip.io/index.html?x=1#/system'),
    { url: 'https://1-2-3-4.sslip.io' });
  assert.deepEqual(H.normalizeBaseUrl('https://tunnel.example.test/engine/#/overview'),
    { url: 'https://tunnel.example.test/engine' });
  const own = H.normalizeBaseUrl('https://1-2-3-4.sslip.io/#/connect?code=K7QM-4XPA');
  assert.equal(own.url, 'https://1-2-3-4.sslip.io');
  assert.equal(own.link.code, 'K7QM-4XPA');
  const hosted = H.normalizeBaseUrl(`https://x.pages.dev/#/connect?engine=${encodeURIComponent(ENGINE)}&code=K7QM-4XPA`);
  assert.equal(hosted.link.engine, ENGINE);
  assert.match(H.normalizeBaseUrl('https://u:p@x.test').error, /Leave out the name and password.*field below/);
});

test('a copied address bar connects to that engine; a pasted connect link is asked about first', async () => {
  resetPage();
  engine();
  const { c, connected } = makeConnect();
  c.show({});
  byId('connect-base').value = '203.0.113.7/#/overview';
  byId('connect-token').value = 'K7QM-4XPA';
  await c.attempt();
  assert.equal(byId('connect-base').value, 'https://203.0.113.7'); // shown cleaned; still offers sslip.io
  assert.equal(byId('connect-base-suggest').hidden, false);
  byId('connect-base').value = `${ENGINE}/#/overview`;
  await c.attempt();
  assert.equal(connected.length, 1);
  assert.equal(connected[0].client.base, ENGINE);
  // A connect link pasted as the address: the question, never a connection on that click.
  resetPage();
  engine();
  const second = makeConnect();
  second.c.show({});
  byId('connect-base').value = `${ENGINE}/#/connect?code=K7QM-4XPA`;
  await second.c.attempt();
  assert.equal(byId('connect-title').textContent, 'Connect this browser to 203-0-113-7.sslip.io?');
  assert.equal(byId('connect-token').value, 'K7QM-4XPA');
  assert.equal(fetched('/api/pair').length, 0);
  assert.deepEqual(second.connected, []);
});

test('the line sales-engine pair printed is used as the code, never sent as a key', async () => {
  resetPage();
  engine();
  const { c, connected } = makeConnect();
  c.show({ base: ENGINE, fixed: true });
  byId('connect-token').value = 'Pairing code: K7QM-4XPA (valid 30 minutes, works once)';
  byId('connect-token').fire('input');
  assert.equal(byId('connect-token').type, 'text'); // not masked as a key
  await c.attempt();
  assert.equal(connected.length, 1);
  assert.deepEqual(fetched('/api/pair')[0].body, { code: 'K7QM-4XPA', name: 'Chrome on Windows' });
  assert.ok(calls.every((x) => !x.auth.includes('Pairing')));
  // A pasted link made for another engine is asked about, not just used.
  resetPage();
  engine();
  const second = makeConnect();
  second.c.show({ base: ENGINE, fixed: true });
  byId('connect-token').value = `https://x.pages.dev/#/connect?engine=${encodeURIComponent(EVIL)}&code=K7QM-4XPA`;
  await second.c.attempt();
  assert.equal(byId('connect-title').textContent, 'Connect this browser to engine-help.example?');
  assert.deepEqual(toEvil(), []);
  assert.deepEqual(second.connected, []);
});

test('pairing errors show under the code field with the focus there, and are read out', async () => {
  const cases = [
    [() => json({ detail: 'x', reason: 'invalid' }, 400), /not right/],
    [() => json({ detail: 'x', reason: 'expired' }, 410), /^That pairing code has expired.*Make a new one\.$/],
    [() => json({ detail: 'x', reason: 'used' }, 410), /already used/],
    [() => json({ detail: 'Too many wrong pairing codes. Wait 10 minutes and try again.', reason: 'locked' }, 429,
      { 'retry-after': '600' }), /^Too many tries\. Wait 10 minutes, then try again\.$/],
  ];
  for (const [pair, message] of cases) {
    resetPage();
    engine({ pair });
    const { c, connected } = makeConnect();
    c.show({ base: ENGINE, fixed: true });
    byId('connect-token').value = 'K7QM-4XPA';
    // Enter pressed in the field: the focus does not move, so the error is announced.
    byId('connect-token').focus();
    await c.attempt();
    assert.equal(byId('connect-token-error').hidden, false);
    assert.match(byId('connect-token-error').textContent, message);
    assert.match(announced(), message);
    assert.equal(byId('connect-token').getAttribute('aria-invalid'), 'true');
    assert.equal(document.activeElement, byId('connect-token'));
    assert.deepEqual(connected, []);
    assert.equal(loadConnection(), null);
  }
});

test('the same format error twice in a row is read out twice', async () => {
  resetPage();
  engine();
  const { c } = makeConnect();
  c.show({ base: ENGINE, fixed: true });
  byId('connect-token').value = 'K7QM-4XP';
  byId('connect-token').focus();
  await c.attempt();
  const first = byId('live-announcer').textContent;
  assert.match(first, /like K7QM-4XPA/);
  await c.attempt();
  assert.notEqual(byId('live-announcer').textContent, first);
  assert.match(byId('live-announcer').textContent, /like K7QM-4XPA/);
});

test('an engine open to this computer connects without spending the code, and says so', async () => {
  resetPage();
  mockFetch((call) => {
    if (call.url === `${ENGINE}/api/health`) return json({ ...HEALTH, pairing: true });
    if (call.url === `${ENGINE}/api/config`) return json({ dry_run: true });
    throw new TypeError('Failed to fetch');
  });
  const { c, connected } = makeConnect();
  c.show({ base: ENGINE, fixed: true });
  byId('connect-token').value = 'K7QM-4XPA';
  await c.attempt();
  assert.equal(connected.length, 1);
  assert.equal(connected[0].client.token, '');
  assert.equal(fetched('/api/pair').length, 0);
  assert.match(renderedText(), /the code was not needed/);
});

test('an engine too old for pairing codes says to update it, without trying to pair', async () => {
  resetPage();
  engine({ pairing: false });
  const { c, connected } = makeConnect();
  c.show({ base: ENGINE, fixed: true });
  byId('connect-token').value = 'k7qm 4xpa';
  await c.attempt();
  assert.equal(byId('connect-token-error').textContent, H.pairingError({ reason: 'too_old' }).message);
  assert.match(byId('connect-token-error').textContent, /sudo bash \/opt\/sales-engine\/deploy\/vps\/install\.sh/);
  assert.equal(fetched('/api/pair').length, 0);
  assert.deepEqual(connected, []);
});

test('junk in the code field is refused before anything is sent', async () => {
  resetPage();
  engine();
  const { c } = makeConnect();
  c.show({ base: ENGINE, fixed: true });
  for (const junk of ['hello', 'K7QM-4XPO', '12345']) {
    byId('connect-token').value = junk;
    await c.attempt();
    assert.match(byId('connect-token-error').textContent, /like K7QM-4XPA/);
    assert.equal(document.activeElement, byId('connect-token'));
  }
  assert.deepEqual(calls, []);
});

test('an access key stays masked, can be shown on request, connects without pairing and is never rendered',
  async () => {
  resetPage();
  engine();
  const { c, connected } = makeConnect();
  c.show({ base: ENGINE, fixed: true });
  const field = byId('connect-token');
  const toggle = byId('connect-token-show');
  assert.equal(toggle.hidden, true);
  field.value = `API_TOKEN="${ACCESS_KEY}"`;
  field.fire('input');
  assert.equal(field.type, 'password');
  assert.equal(toggle.hidden, false);
  toggle.fire('click');
  assert.equal(field.type, 'text');
  assert.equal(toggle.getAttribute('aria-pressed'), 'true');
  assert.equal(toggle.textContent, 'Hide');
  toggle.fire('click');
  assert.equal(field.type, 'password');
  // A code in the field is never masked.
  field.value = 'K7QM-4XPA';
  field.fire('input');
  assert.equal(field.type, 'text');
  assert.equal(toggle.hidden, true);
  field.value = `API_TOKEN="${ACCESS_KEY}"`;
  field.fire('input');
  await c.attempt();
  assert.equal(connected.length, 1);
  assert.equal(connected[0].client.token, ACCESS_KEY);
  assert.equal(fetched('/api/pair').length, 0);
  assert.equal(fetched('/api/config').at(-1).auth, `Bearer ${ACCESS_KEY}`);
  assert.equal(field.value, '');
  assertNoSecretRendered(ACCESS_KEY);
  // A wrong key says so without echoing it.
  resetPage();
  engine();
  const second = makeConnect();
  second.c.show({ base: ENGINE, fixed: true });
  byId('connect-token').value = 'Wrong_Key-9'.repeat(4);
  await second.c.attempt();
  assert.match(byId('connect-token-error').textContent, /access key was not accepted/);
  assertNoSecretRendered('Wrong_Key-9'.repeat(4));
});

test('a bare server IP offers its https sslip.io address, and the address is remembered after pairing', async () => {
  resetPage();
  engine();
  const { c, connected } = makeConnect();
  c.show({});
  assert.equal(byId('connect-base-field').hidden, false);
  assert.equal(byId('connect-engine').hidden, true);
  assert.equal(byId('connect-invite').hidden, true);
  assert.equal(byId('connect-cancel').hidden, true);
  const base = byId('connect-base');
  base.value = '203.0.113.7';
  base.fire('input');
  assert.equal(byId('connect-base-suggest').hidden, false);
  assert.equal(byId('connect-base-use').textContent, 'Use https://203-0-113-7.sslip.io');
  byId('connect-token').value = 'K7QM-4XPA';
  await c.attempt();
  assert.match(byId('connect-base-error').textContent, /secure address/);
  assert.equal(document.activeElement, byId('connect-base-use'));
  // The focus lands on the button, not on the error: so the error is read out.
  assert.match(announced(), /secure address/);
  assert.deepEqual(calls, []);
  byId('connect-base-use').fire('click');
  assert.equal(base.value, ENGINE);
  assert.equal(byId('connect-base-suggest').hidden, true);
  await c.attempt();
  assert.equal(connected.length, 1);
  assert.equal(connected[0].client.token, DEVICE_KEY);
  assert.equal(loadLastEngine(), ENGINE);
  // Next time (after Disconnect) the address is prefilled; the key is not kept anywhere but the connection.
  c.show({});
  assert.equal(byId('connect-base').value, ENGINE);
  assert.equal(byId('connect-token').value, '');
  assertNoSecretRendered(DEVICE_KEY);
});

test('an https dashboard refuses a plain-http engine on another computer before sending the code', async () => {
  resetPage();
  engine();
  const { c } = makeConnect();
  c.show({});
  byId('connect-base').value = 'http://engine.example.test';
  byId('connect-token').value = 'K7QM-4XPA';
  await c.attempt();
  assert.match(byId('connect-result').textContent, /secure address/i);
  assert.deepEqual(calls, []);
});

// ----- System page: Devices -------------------------------------------------------------------------

function systemApp({ token = DEVICE_KEY, pairing = true } = {}) {
  const app = { api: new ApiClient({ base: ENGINE, token }), health: pairing ? { ...HEALTH, pairing: true } : HEALTH,
    disconnected: 0, disconnect() { this.disconnected += 1; } };
  return { app, view: new SystemView(app) };
}

/**
 * GET /api/devices, pairing codes, pairing and revoking. expiresAt: what the engine says the code's
 * expires_at is (its own clock). forget: a revoked device leaves the list. Returns its state: set
 * offline to make every request fail.
 */
function devicesEngine({ auth = 'device', expiresAt = () => new Date(Date.now() + 900000).toISOString(),
  extra = [], forget = false } = {}) {
  const list = [
    { id: ID2, name: 'Safari on iPhone', created_at: '2026-11-30T09:00:00Z', last_used_at: '2026-12-01T09:55:00Z',
      current: auth === 'device' },
    { id: ID1, name: 'Chrome on Windows', created_at: '2026-11-29T09:00:00Z', last_used_at: null, current: false },
    ...extra,
  ];
  const state = { offline: false, list };
  mockFetch((call) => {
    if (state.offline) throw new TypeError('Failed to fetch');
    if (call.method === 'GET' && call.url === `${ENGINE}/api/devices`) return json({ devices: state.list, auth });
    if (call.method === 'POST' && call.url === `${ENGINE}/api/devices/pairing-code`) {
      return json({ code: 'K7QM-4XPA', expires_at: expiresAt(), ttl_s: 900 }, 201);
    }
    if (call.method === 'POST' && call.url === `${ENGINE}/api/pair`) {
      return json({ token: DEVICE_KEY, device: { id: ID1 } });
    }
    if (call.method === 'DELETE') {
      if (forget) state.list = state.list.filter((d) => !call.url.endsWith(`/${d.id}`));
      return new Response(null, { status: 204 });
    }
    throw new TypeError('Failed to fetch');
  });
  return state;
}

const buttonLabelled = (host, label) => host.elements().find((el) => el.tagName === 'BUTTON'
  && (el.getAttribute('aria-label') === label || el.textContent.trim() === label));
const revokeButtons = () => byId('sys-devices').elements().filter((el) => el.tagName === 'BUTTON'
  && el.dataset.deviceId);
const IPHONE_LABEL = 'Revoke Safari on iPhone (this browser)';
const CHROME_LABEL = () => `Revoke Chrome on Windows, added ${H.formatDateTime('2026-11-29T09:00:00Z')}`;

test('the Devices card lists each device with This browser marked, and revokes after asking', async () => {
  resetPage('https://dash.example.pages.dev/#/system');
  devicesEngine();
  const { app, view } = systemApp();
  await view.loadDevices();
  assert.equal(byId('sys-devices-card').hidden, false);
  assert.equal(byId('sys-devices-old').hidden, true);
  const list = byId('sys-devices');
  assert.match(list.textContent, /Safari on iPhoneThis browser/);
  assert.match(list.textContent, /Chrome on Windows/);
  assert.match(list.textContent, /Not used yet/);
  assert.equal(byId('sys-devices-key').textContent, '');
  // Each Revoke button has its own name: this browser, or the date the device was added.
  assert.deepEqual(revokeButtons().map((b) => b.getAttribute('aria-label')), [IPHONE_LABEL, CHROME_LABEL()]);
  // Revoke another device: asks first, then DELETE with this browser's key.
  buttonLabelled(list, CHROME_LABEL()).fire('click');
  await until(() => byId('confirm-dialog').open);
  assert.equal(byId('cd-title').textContent, 'Revoke Chrome on Windows?');
  byId('confirm-dialog').close('confirm');
  await until(() => calls.some((x) => x.method === 'DELETE'));
  const del = calls.find((x) => x.method === 'DELETE');
  assert.equal(del.url, `${ENGINE}/api/devices/${ID1}`);
  assert.equal(del.auth, `Bearer ${DEVICE_KEY}`);
  assert.equal(app.disconnected, 0);
  // Cancel asks and does nothing.
  const before = calls.length;
  await until(() => buttonLabelled(byId('sys-devices'), CHROME_LABEL()));
  buttonLabelled(byId('sys-devices'), CHROME_LABEL()).fire('click');
  await until(() => byId('confirm-dialog').open);
  byId('confirm-dialog').close('cancel');
  await new Promise((r) => realTimeout(r, 20));
  assert.equal(calls.filter((x) => x.method === 'DELETE').length, 1);
  assert.ok(calls.length >= before);
  // Revoking this browser signs it out.
  await until(() => buttonLabelled(byId('sys-devices'), IPHONE_LABEL));
  buttonLabelled(byId('sys-devices'), IPHONE_LABEL).fire('click');
  await until(() => byId('confirm-dialog').open);
  assert.equal(byId('cd-title').textContent, 'Revoke this browser?');
  byId('confirm-dialog').close('confirm');
  await until(() => app.disconnected === 1);
  assertNoSecretRendered(DEVICE_KEY);
});

test('Connect another device shows a code with a countdown, Copy code and Copy link, then a New code button',
  async () => {
  resetPage('https://dash.example.pages.dev/#/system');
  devicesEngine();
  const { view } = systemApp();
  await view.loadDevices();
  byId('sys-pair-panel').hidden = true; // as in index.html
  byId('sys-pair-new').fire('click');
  await until(() => byId('sys-pair-panel').hidden === false);
  const panel = byId('sys-pair-panel');
  assert.equal(byId('sys-pair-code').textContent, 'K7QM-4XPA');
  assert.equal(byId('sys-pair-code').getAttribute('aria-label'), 'Pairing code K 7 Q M - 4 X P A');
  assert.match(byId('sys-pair-timer').textContent, /^Expires in 1[45]:[0-5][0-9]$/);
  assert.ok(buttonLabelled(panel, 'Copy code'));
  assert.ok(buttonLabelled(panel, 'Copy link'));
  assert.equal(byId('sys-pair-new').getAttribute('aria-expanded'), 'true');
  assert.equal(document.activeElement, byId('sys-pair-code'));
  const created = calls.find((x) => x.url.endsWith('/pairing-code'));
  assert.equal(created.auth, `Bearer ${DEVICE_KEY}`);
  assert.equal(announced(), 'Pairing code ready. It works once, for 15 minutes.');
  // Expired (by this browser's own deadline): struck through, copying off, and a New code button.
  view.pairing.deadline = Date.now() - 1000;
  view.tick();
  assert.match(byId('sys-pair-timer').textContent, /This code has expired\./);
  assert.ok(buttonLabelled(panel, 'New code'));
  assert.ok(panel.classList.contains('pair-panel--expired'));
  for (const btn of panel.querySelectorAll('.copy-btn')) assert.equal(btn.disabled, true);
  view.hide();
  assert.equal(panel.hidden, true);
  assert.equal(view.timer, null);
});

test('a browser on the main access key is offered its own device key, which replaces the saved key', async () => {
  resetPage('https://dash.example.pages.dev/#/system');
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: ENGINE, token: ACCESS_KEY }));
  devicesEngine({ auth: 'master' });
  const { app, view } = systemApp({ token: ACCESS_KEY });
  await view.loadDevices();
  const notice = byId('sys-devices-key');
  assert.match(notice.textContent, /uses the engine’s main access key/);
  assert.match(byId('sys-connection').textContent, /The engine’s main access key/);
  buttonLabelled(notice, 'Use a device key on this browser').fire('click');
  await until(() => app.api.token === DEVICE_KEY && fetched('/api/devices').length === 2);
  const pair = fetched('/api/pair')[0];
  // Signed in already: the current key goes along, so a mistake here never counts against the pairing limit.
  assert.equal(pair.auth, `Bearer ${ACCESS_KEY}`);
  assert.equal(pair.body.name, 'Chrome on Windows');
  assert.equal(fetched('/pairing-code')[0].auth, `Bearer ${ACCESS_KEY}`);
  assert.equal(fetched('/api/devices')[1].auth, `Bearer ${DEVICE_KEY}`);
  assert.equal(loadConnection().token, DEVICE_KEY);
  assertNoSecretRendered(ACCESS_KEY, DEVICE_KEY);
});

test('an engine without pairing hides the Devices card and asks to update, without calling it', async () => {
  resetPage('https://dash.example.pages.dev/#/system');
  devicesEngine();
  const { view } = systemApp({ pairing: false });
  await view.loadDevices();
  assert.equal(byId('sys-devices-card').hidden, true);
  assert.equal(byId('sys-devices-old').hidden, false);
  assert.deepEqual(calls, []);
});

test('the countdown uses the code\'s lifetime on this browser\'s clock, so a skewed clock still counts down',
  async () => {
  for (const offset of [-2 * 3600 * 1000, 3600 * 1000]) {
    resetPage('https://dash.example.pages.dev/#/system');
    // The engine's clock is hours away from this computer's: its expires_at alone would say expired (or 75 min).
    devicesEngine({ expiresAt: () => new Date(Date.now() + offset).toISOString() });
    const { view } = systemApp();
    await view.loadDevices();
    byId('sys-pair-new').fire('click');
    await until(() => view.pairing);
    assert.match(byId('sys-pair-timer').textContent, /^Expires in 1[45]:[0-5][0-9]$/, String(offset));
    for (const btn of byId('sys-pair-panel').querySelectorAll('.copy-btn')) assert.equal(btn.disabled, false);
    assert.equal(announced(), 'Pairing code ready. It works once, for 15 minutes.');
    view.hide();
  }
});

test('a short outage keeps the Devices card and an open code; only a real old engine hides them', async () => {
  resetPage('https://dash.example.pages.dev/#/system');
  const server = devicesEngine();
  const { app, view } = systemApp();
  await view.loadDevices();
  byId('sys-pair-new').fire('click');
  await until(() => view.pairing);
  // The engine restarts: health is unknown ({}) and every request fails, poll after poll.
  app.health = {};
  server.offline = true;
  for (let i = 0; i < 2; i += 1) {
    view.poll();
    await new Promise((r) => realTimeout(r, 20));
  }
  assert.equal(byId('sys-devices-card').hidden, false);
  assert.equal(byId('sys-devices-old').hidden, true);
  assert.equal(byId('sys-pair-panel').hidden, false);
  assert.equal(byId('sys-pair-code').textContent, 'K7QM-4XPA');
  assert.ok(view.pairing);
  // Back, but health not refreshed yet: still nothing changes.
  server.offline = false;
  await view.loadDevices(true);
  assert.equal(byId('sys-pair-panel').hidden, false);
  // A real health answer without pairing is an old engine.
  app.health = { ...HEALTH };
  await view.loadDevices(true);
  assert.equal(byId('sys-devices-card').hidden, true);
  assert.equal(byId('sys-devices-old').hidden, false);
  assert.equal(view.pairing, null);
});

test('an engine on this PC only offers no link and says how a phone can reach it', async () => {
  resetPage('http://localhost:8000/#/system');
  mockFetch((call) => {
    if (call.url === '/api/devices') return json({ devices: [], auth: 'loopback' });
    if (call.url === '/api/devices/pairing-code') {
      return json({ code: 'K7QM-4XPA', expires_at: new Date(Date.now() + 900000).toISOString(), ttl_s: 900 }, 201);
    }
    throw new TypeError('Failed to fetch');
  });
  const app = { api: new ApiClient({}), health: { ...HEALTH, pairing: true }, disconnect() {} };
  const view = new SystemView(app);
  await view.loadDevices();
  assert.match(byId('sys-devices').textContent, /runs on this PC only.*server, or a tunnel/);
  byId('sys-pair-new').fire('click');
  await until(() => view.pairing);
  const panel = byId('sys-pair-panel');
  assert.ok(buttonLabelled(panel, 'Copy code'));
  assert.equal(buttonLabelled(panel, 'Copy link'), undefined);
  assert.match(panel.textContent, /runs on this PC only, so a phone can’t open localhost/);
  assert.match(panel.textContent, /DEPLOY_VPS\.md.*CLOUDFLARE_PAGES\.md/);
  view.hide();
});

test('the keyboard focus stays in the Devices card after a revoke, a quiet poll or a new device key', async () => {
  resetPage('https://dash.example.pages.dev/#/system');
  const third = { id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', name: 'Firefox on Linux', created_at: '2026-11-28T09:00:00Z',
    last_used_at: null, current: false };
  devicesEngine({ extra: [third], forget: true });
  const { view } = systemApp();
  await view.loadDevices();
  // A poll with nothing new redraws nothing: the focused button stays the same element.
  const chrome = buttonLabelled(byId('sys-devices'), CHROME_LABEL());
  chrome.focus();
  await view.loadDevices(true);
  assert.equal(document.activeElement, chrome);
  assert.ok(inside(chrome, byId('sys-devices')));
  // Revoking it: the focus moves to the row now in its place, not to the page.
  chrome.fire('click');
  await until(() => byId('confirm-dialog').open);
  byId('confirm-dialog').close('confirm');
  await until(() => !inside(chrome, byId('sys-devices')) && revokeButtons().length === 2);
  await until(() => inside(document.activeElement, byId('sys-devices')));
  assert.equal(document.activeElement.dataset.deviceId, third.id);
  // Revoking the last other device: the row before it.
  document.activeElement.fire('click');
  await until(() => byId('confirm-dialog').open);
  byId('confirm-dialog').close('confirm');
  await until(() => revokeButtons().length === 1);
  await until(() => document.activeElement && document.activeElement.dataset.deviceId === ID2);
  // Switching to a device key: the notice goes, the focus moves to this browser's row.
  resetPage('https://dash.example.pages.dev/#/system');
  localStorage.setItem('wse.controlPlane.connection', JSON.stringify({ base: ENGINE, token: ACCESS_KEY }));
  devicesEngine({ auth: 'master' });
  const master = systemApp({ token: ACCESS_KEY });
  await master.view.loadDevices();
  const use = buttonLabelled(byId('sys-devices-key'), 'Use a device key on this browser');
  use.focus();
  use.fire('click');
  await until(() => master.app.api.token === DEVICE_KEY && fetched('/api/devices').length === 2);
  await until(() => document.activeElement !== use);
  assert.ok(inside(document.activeElement, byId('sys-devices')) || document.activeElement === byId('sys-pair-new'));
});

test('Disconnect revokes this browser\'s device key first', async () => {
  resetPage('https://dash.example.pages.dev/#/system');
  devicesEngine();
  const { app, view } = systemApp();
  await view.loadDevices();
  byId('disconnect').fire('click');
  await until(() => byId('confirm-dialog').open);
  assert.match(byId('cd-body').textContent, /device key is revoked/);
  byId('confirm-dialog').close('confirm');
  await until(() => app.disconnected === 1);
  const del = calls.find((x) => x.method === 'DELETE');
  assert.equal(del.url, `${ENGINE}/api/devices/${ID2}`);
});
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_phase8_connect_and_devices_under_node(tmp_path: Path) -> None:
    pkg = tmp_path / "ui"
    (pkg / "js").mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"type": "module", "private": True}), encoding="utf-8")
    for rel in ("js/helpers.js", "js/api.js", "js/dom.js", "js/connect.js", "js/system.js"):
        shutil.copyfile(STATIC / rel, pkg / rel)
    (pkg / "phase8.test.js").write_text(NODE_TESTS, encoding="utf-8")
    assert NODE is not None
    result = subprocess.run([NODE, "--test", "--test-reporter=tap", "phase8.test.js"], cwd=pkg, capture_output=True,
                            text=True, timeout=120, encoding="utf-8", errors="replace", check=False)
    assert result.returncode == 0, result.stdout[-8000:] + result.stderr[-2000:]
    assert re.search(r"# fail 0\b", result.stdout), result.stdout[-2000:]
    passed = re.search(r"# pass (\d+)", result.stdout)
    assert passed and int(passed.group(1)) == NODE_TESTS.count("\ntest("), result.stdout[-2000:]
