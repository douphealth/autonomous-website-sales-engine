// Connecting the dashboard to the engine.
//
// Boot order: (1) a deployment preset in config.json (then only the access key is asked for),
// (2) the engine serving this page itself (same origin: no form at all when it needs no key),
// (3) a connection this browser remembers, (4) otherwise the "not connected yet" screen, which
// explains in plain words what is missing, with copyable start commands and a connection test
// that says exactly what failed.

import { ApiClient, clearConnection, loadConnection, loadRuntimeConfig, saveConnection } from './api.js';
import { append, byId, clear, copyButton, h, icon, withBusy } from './dom.js';
import { accessKeyFromBytes, describeProbe, installCommands, mixedContentProblem, normalizeBaseUrl } from './helpers.js';

const LOCAL_ENGINE = 'http://localhost:8000';
// Two separate steps: winget's installer adds cloudflared to PATH for windows opened afterwards
// only, so running the tunnel in the window that installed it fails with "not recognized".
const TUNNEL_INSTALL = 'winget install --id Cloudflare.cloudflared';
const TUNNEL_START = `cloudflared tunnel --url ${LOCAL_ENGINE}`;

function showOnly(id) {
  for (const name of ['boot', 'connect', 'app']) byId(name).hidden = name !== id;
}

function newAccessKey() {
  try {
    return accessKeyFromBytes(globalThis.crypto.getRandomValues(new Uint8Array(43)));
  } catch {
    return '';
  }
}

export class Connect {
  /**
   * @param {{onConnected: (client: ApiClient, info: {sameOrigin: boolean, probe: object}) => Promise<void>,
   *          hooks: object}} options
   */
  constructor({ onConnected, hooks }) {
    this.onConnected = onConnected;
    this.hooks = hooks;
    this.runtime = { apiUrl: '' };
    this.mode = 'setup';
    this.sameOrigin = false;
    this.generatedKey = newAccessKey();
    this.wire();
  }

  wire() {
    byId('connect-form').addEventListener('submit', (e) => {
      e.preventDefault();
      this.attempt(true);
    });
    byId('connect-test').addEventListener('click', () => this.attempt(false));
    byId('connect-change').addEventListener('click', () => {
      this.runtime = { apiUrl: '' };
      this.sameOrigin = false;
      this.show({ mode: 'setup' });
    });
    const show = byId('connect-token-show');
    show.addEventListener('click', () => {
      const input = byId('connect-token');
      const visible = input.type === 'text';
      input.type = visible ? 'password' : 'text';
      show.setAttribute('aria-pressed', String(!visible));
      show.textContent = visible ? 'Show' : 'Hide';
    });
    byId('connect-base').addEventListener('input', () => this.fieldError(''));
  }

  /** Find the engine and connect, or show the right screen. */
  async boot() {
    showOnly('boot');
    this.runtime = await loadRuntimeConfig();
    const saved = loadConnection();

    if (this.runtime.apiUrl) {
      const base = this.runtime.apiUrl;
      const token = saved && saved.base === base ? saved.token : '';
      const client = new ApiClient({ base, token }, this.hooks);
      const probe = await client.probe();
      if (probe.kind === 'ok') return this.connected(client, probe, saved ? saved.remember : true);
      this.sameOrigin = false;
      return this.show({ mode: probe.kind === 'needs_key' || probe.kind === 'wrong_key' ? 'key' : 'setup', base, probe: token || probe.kind !== 'needs_key' ? probe : null });
    }

    // Same origin: the engine serves this page.
    const local = new ApiClient({ token: saved && !saved.base ? saved.token : '' }, this.hooks);
    const here = await local.probe();
    if (here.kind === 'ok') {
      this.sameOrigin = true;
      return this.connected(local, here, saved ? saved.remember : true);
    }
    if (['needs_key', 'wrong_key', 'loopback_only'].includes(here.kind)) {
      this.sameOrigin = true;
      return this.show({ mode: 'key', base: '', probe: local.token || here.kind === 'loopback_only' ? here : null });
    }

    if (saved && saved.base) {
      const client = new ApiClient(saved, this.hooks);
      const probe = await client.probe();
      if (probe.kind === 'ok') return this.connected(client, probe, saved.remember);
      return this.show({ mode: probe.kind === 'needs_key' || probe.kind === 'wrong_key' ? 'key' : 'setup', base: saved.base, probe });
    }
    return this.show({ mode: 'setup' });
  }

  /** Back to the connect screen after the engine refused the key (401/403 on a later request). */
  authFailed(message, status, base) {
    this.sameOrigin = !base;
    this.show({ mode: 'key', base: base || '', probe: { kind: status === 403 ? 'loopback_only' : 'wrong_key', base, detail: message } });
  }

  async connected(client, probe, remember) {
    saveConnection({ base: client.base, token: client.token }, remember);
    await this.onConnected(client, { sameOrigin: !client.base, probe });
  }

  /** The connect screen: mode "key" asks only for the access key; "setup" explains everything. */
  show({ mode = 'setup', base = '', probe = null } = {}) {
    this.mode = mode;
    showOnly('connect');
    document.title = 'Connect · Sales Engine';
    const saved = loadConnection();
    const preset = Boolean(this.runtime.apiUrl) || this.sameOrigin;
    const keyOnly = mode === 'key';
    const where = base ? hostOf(base) : globalThis.location.host;

    byId('connect-title').textContent = keyOnly ? 'Enter your access key' : 'Your engine isn’t connected yet';
    byId('connect-intro').textContent = keyOnly
      ? `Your engine at ${where} is running and protected with an access key. Enter it once; this device can remember it.`
      : 'This dashboard is the remote control for your Sales Engine, the program that finds local businesses '
        + 'without a website and builds them one. The engine runs on your own computer or server, and this page '
        + 'needs to know where. If it is not running yet, follow the steps to start it.';
    byId('connect-base-field').hidden = keyOnly;
    byId('connect-guide').hidden = keyOnly;
    byId('connect-wrap').classList.toggle('connect__wrap--single', keyOnly);
    byId('connect-token-help').textContent = keyOnly
      ? 'The API_TOKEN line in the engine settings file (.env), the part after the = sign.'
      : 'The API_TOKEN value from your engine settings. Leave it empty only when the engine runs on this computer without a key.';
    byId('connect-change').hidden = !(keyOnly && preset && !this.sameOrigin) && !(keyOnly && saved && saved.base);
    const baseInput = byId('connect-base');
    baseInput.value = base || (saved && saved.base) || (preset ? '' : LOCAL_ENGINE);
    byId('connect-remember').checked = saved ? saved.remember : true;
    byId('connect-token').value = '';
    byId('connect-test').hidden = keyOnly;
    this.keyBase = base || '';
    this.fieldError('');
    clear(byId('connect-message')).hidden = true;
    this.renderGuide();
    this.renderResult(probe ? describeProbe(probe) : null);
    (keyOnly ? byId('connect-token') : byId('connect-title')).focus();
  }

  renderGuide() {
    const origin = globalThis.location.origin;
    const key = this.generatedKey || 'paste-a-long-random-key-here';
    // Saves API_TOKEN and adds this dashboard to CORS_ORIGINS, keeping the addresses already allowed.
    const install = installCommands({ pageOrigin: origin, key });
    const start = '.\\.venv\\Scripts\\python.exe -m uvicorn api.main:app --host 127.0.0.1 --port 8000';
    byId('cmd-install').textContent = install;
    byId('cmd-start').textContent = start;
    byId('cmd-tunnel-install').textContent = TUNNEL_INSTALL;
    byId('cmd-tunnel').textContent = TUNNEL_START;
    const installCopy = copyButton(() => {
      const token = byId('connect-token');
      if (!token.value && this.generatedKey) token.value = this.generatedKey;
      if (!byId('connect-base').value) byId('connect-base').value = LOCAL_ENGINE;
      return install;
    }, 'Copy commands');
    clear(byId('cmd-install-bar')).append(installCopy);
    clear(byId('cmd-start-bar')).append(copyButton(start, 'Copy command'));
    clear(byId('cmd-tunnel-install-bar')).append(copyButton(TUNNEL_INSTALL, 'Copy command'));
    clear(byId('cmd-tunnel-bar')).append(copyButton(TUNNEL_START, 'Copy command'));
  }

  fieldError(message) {
    const el = byId('connect-base-error');
    el.textContent = message || '';
    el.hidden = !message;
    if (message) byId('connect-base').setAttribute('aria-invalid', 'true');
    else byId('connect-base').removeAttribute('aria-invalid');
  }

  /** The connection the form describes: {client} or {error}. */
  formClient() {
    const keyOnly = this.mode === 'key';
    let base = '';
    if (keyOnly) {
      base = this.sameOrigin ? '' : (this.keyBase || this.runtime.apiUrl || (loadConnection() || {}).base || '');
    } else {
      const parsed = normalizeBaseUrl(byId('connect-base').value);
      if (parsed.error) return { error: parsed.error };
      const problem = mixedContentProblem(globalThis.location.href, parsed.url);
      if (problem) return { error: problem, kind: 'mixed_content', base: parsed.url };
      base = parsed.url === globalThis.location.origin ? '' : parsed.url;
    }
    const token = byId('connect-token').value.trim();
    return { client: new ApiClient({ base, token }, this.hooks) };
  }

  /** Test (connect=false) or connect (connect=true) with what the form says. */
  async attempt(connect) {
    const button = connect ? byId('connect-submit') : byId('connect-test');
    this.fieldError('');
    const made = this.formClient();
    if (made.error) {
      if (made.kind === 'mixed_content') this.renderResult(describeProbe({ kind: 'mixed_content', base: made.base }));
      else {
        this.fieldError(made.error);
        byId('connect-base').focus();
      }
      return;
    }
    await withBusy(button, async () => {
      this.renderResult({ ok: false, kind: 'pending', title: 'Checking…', message: 'Contacting your engine.', fix: '' });
      const probe = await made.client.probe();
      const info = describeProbe(probe);
      if (probe.kind === 'ok' && connect) {
        byId('connect-token').value = '';
        await this.connected(made.client, probe, byId('connect-remember').checked);
        return;
      }
      this.renderResult(info, probe.kind === 'ok' ? 'Looks good. Press Connect to open your dashboard.' : '');
      if (probe.kind === 'needs_key' || probe.kind === 'wrong_key') byId('connect-token').focus();
    });
  }

  renderResult(info, extra = '') {
    const box = clear(byId('connect-result'));
    if (!info) {
      box.className = 'probe';
      return;
    }
    const pending = info.kind === 'pending';
    box.className = `probe${pending ? '' : info.ok ? ' probe--ok' : ' probe--bad'}`;
    // A short value (an address, a setting line) shows inline; a command gets a copyable block.
    const fix = !info.fix ? null : info.fix.length > 80 || info.fix.includes('\n')
      ? h('div', { class: 'cmd' }, h('pre', { class: 'cmd__text', text: info.fix }),
        h('div', { class: 'cmd__bar' }, copyButton(info.fix, 'Copy command')))
      : h('div', { class: 'probe__fix' }, h('code', { text: info.fix }), copyButton(info.fix, 'Copy'));
    append(box,
      h('p', { class: 'probe__title' }, pending ? icon('refresh') : icon(info.ok ? 'check-circle' : 'alert'), info.title),
      h('p', { class: 'probe__text', text: info.message }),
      fix,
      info.hint ? h('p', { class: 'probe__text probe__hint', text: info.hint }) : null,
      extra ? h('p', { class: 'probe__text', text: extra }) : null);
  }

  /** Forget the saved connection and show the connect screen. */
  disconnect() {
    clearConnection();
    this.generatedKey = newAccessKey();
    this.boot();
  }
}

function hostOf(base) {
  try {
    return new URL(base).host;
  } catch {
    return String(base);
  }
}
