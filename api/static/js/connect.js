// Connecting the dashboard to the engine.
//
// Boot order: a connect link (#/connect?engine=...&code=...) or plain #/connect shows the connect
// screen and never connects by itself; otherwise (1) a deployment preset in config.json, (2) the
// engine serving this page itself (same origin: no form at all when it needs no key), (3) a
// connection this browser remembers, (4) the connect screen.
//
// The connect screen asks for the engine address (unless it is already known) and ONE credential:
// a pairing code, which is traded for this browser's own revocable device key (POST /api/pair),
// or an access key for owners who have one. No key is ever shown on the page.
//
// A link can name any engine, so the engine a link names is trusted only as far as needed: a link
// never replaces the engine this dashboard already knows (its preset, or this page's own origin),
// and an engine that came from a link only ever gets the code that came with the link. Any other
// code, or an access key, needs the owner to press Change and enter the address themselves.

import {
  ApiClient, clearConnection, loadConnection, loadLastEngine, loadRuntimeConfig, saveConnection, saveLastEngine,
} from './api.js';
import { announce, append, byId, clear, copyButton, h, icon, toast, withBusy } from './dom.js';
import {
  classifyCredential, describeProbe, deviceNameFromUserAgent, isOldEngine, mixedContentProblem, normalizeBaseUrl,
  pagesProject, pairingError, parseConnectLink, permanentAddress, presetApiUrl, sslipSuggestion,
} from './helpers.js';

const NEEDS_CREDENTIAL = ['needs_key', 'wrong_key', 'loopback_only'];
const CODE_WARNING = 'Only continue if you created this code yourself.';
const TOKEN_HELP = '8 letters and numbers. A code works once and expires soon: 15 minutes unless it was made for longer.';
const OLD_TOKEN_HELP = 'This engine is older than pairing codes: paste its access key here, or update the engine first.';
const INTRO_CODE = 'Enter a pairing code to connect this browser.';
const INTRO_OLD = 'Your engine needs an update before it takes pairing codes. Until then, use its access key.';
const INTRO_ADDRESS = 'Enter your engine’s address and a pairing code. This browser then stays connected.';

function showOnly(id) {
  for (const name of ['boot', 'connect', 'app']) byId(name).hidden = name !== id;
}

/** The name this browser gets in the engine's device list, e.g. "Chrome on Windows". */
export function thisDeviceName() {
  const nav = globalThis.navigator || {};
  return deviceNameFromUserAgent(nav.userAgent, { maxTouchPoints: nav.maxTouchPoints });
}

function hostLabel(base) {
  if (!base) return globalThis.location.host;
  try {
    return new URL(base).host;
  } catch {
    return String(base);
  }
}

/** The full address of an engine (scheme, host and port), as a warning about it should name it. */
function originLabel(base) {
  if (!base) return globalThis.location.origin;
  try {
    return new URL(base).origin;
  } catch {
    return String(base);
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
    this.sameOrigin = false;
    // The engine address when it is known (preset, same origin '' or a link): then only the
    // credential is asked for. null: the address field is shown.
    this.fixedBase = null;
    // An engine named by a link (and the code it came with): it only ever gets that code.
    this.linkEngine = '';
    this.linkCode = '';
    // The screen came from a link that carried a code: its warning stays up while that is so.
    this.linkWarn = false;
    // This browser already has a working connection to the link's engine: {client, probe, remember}.
    this.already = null;
    this.shown = {};
    this.revealed = false;
    this.wire();
  }

  wire() {
    byId('connect-form').addEventListener('submit', (e) => {
      e.preventDefault();
      this.attempt();
    });
    byId('connect-change').addEventListener('click', () => this.editAddress());
    byId('connect-cancel').addEventListener('click', () => {
      // Leave #/connect: the normal boot connects as before (or shows this screen without the link).
      history.replaceState(null, '', `${location.pathname}${location.search}`);
      this.boot();
    });
    byId('connect-again').addEventListener('click', () => {
      // Use the code after all: back to the link's question, which Connect then answers.
      this.show({ ...this.shown, already: null });
      byId('connect-submit').focus();
    });
    byId('connect-token-show').addEventListener('click', () => {
      this.revealed = !this.revealed;
      this.syncMask();
      byId('connect-token').focus();
    });
    byId('connect-token').addEventListener('input', () => {
      this.fieldError('connect-token', '');
      this.syncMask();
    });
    byId('connect-base').addEventListener('input', () => {
      this.fieldError('connect-base', '');
      this.renderSuggestion();
    });
    byId('connect-base-use').addEventListener('click', () => {
      const url = sslipSuggestion(byId('connect-base').value);
      if (url) byId('connect-base').value = url;
      this.fieldError('connect-base', '');
      this.renderSuggestion();
      byId('connect-token').focus();
    });
  }

  /** Find the engine and connect, or show the right screen. */
  async boot() {
    showOnly('boot');
    // A connect link is read first and the code leaves the address bar (and history) at once.
    const hash = globalThis.location.hash;
    const link = parseConnectLink(hash);
    if (link) history.replaceState(null, '', `${location.pathname}${location.search}${link.clean}`);
    this.runtime = await loadRuntimeConfig();
    // The fragment (with a connect link's code) goes along; browsers never send it to a server.
    const home = permanentAddress(globalThis.location.origin, this.runtime.production);
    if (home) return globalThis.location.replace(`${home}/${hash}`);
    if (link) return this.showLink(link);
    const saved = loadConnection();

    if (this.runtime.apiUrl) {
      const base = this.runtime.apiUrl;
      const token = saved && saved.base === base ? saved.token : '';
      const client = new ApiClient({ base, token }, this.hooks);
      const probe = await client.probe();
      if (probe.kind === 'ok') return this.connected(client, probe, saved ? saved.remember : true);
      this.sameOrigin = false;
      // An engine older than pairing codes says so at once, before a code is typed.
      return this.show({ base, fixed: true, probe: token || probe.kind !== 'needs_key' || isOldEngine(probe) ? probe : null });
    }

    // Same origin: the engine serves this page.
    const local = new ApiClient({ token: saved && !saved.base ? saved.token : '' }, this.hooks);
    const here = await local.probe();
    if (here.kind === 'ok') {
      this.sameOrigin = true;
      return this.connected(local, here, saved ? saved.remember : true);
    }
    const down = here.gateway || (here.kind === 'unreachable' && saved && !saved.base);
    if (NEEDS_CREDENTIAL.includes(here.kind) || down) {
      this.sameOrigin = true;
      const tell = down || local.token || here.kind === 'loopback_only' || isOldEngine(here);
      return this.show({ base: '', fixed: true, probe: tell ? here : null });
    }

    if (saved && saved.base) {
      const client = new ApiClient(saved, this.hooks);
      const probe = await client.probe();
      if (probe.kind === 'ok') return this.connected(client, probe, saved.remember);
      return this.show({ base: saved.base, fixed: NEEDS_CREDENTIAL.includes(probe.kind), probe });
    }
    return this.show({});
  }

  /**
   * A connect link fills in the form and asks; it never connects by itself. The engine this
   * dashboard already knows (its preset, or this page when it is an engine) always wins over the
   * one a link names; a link's engine is used only when the dashboard knows none, only together
   * with the link's own code, and the question then names it in full.
   */
  async showLink(link) {
    let known = this.runtime.apiUrl || null;
    if (known === null) {
      const here = await new ApiClient({}).probe();
      const own = loadConnection();
      const down = here.gateway || (here.kind === 'unreachable' && own && !own.base);
      if (down || (here.kind !== 'not_engine' && here.kind !== 'unreachable')) known = '';
    }
    this.sameOrigin = known === '';
    const knownOrigin = known === null ? '' : originLabel(known);
    const named = link.engine && link.engine !== knownOrigin ? link.engine : '';
    if (known !== null && (named || link.badEngine)) {
      // Never point a dashboard that knows its engine somewhere else: the link (and its code) is ignored.
      const what = named ? `a different engine (${originLabel(named)})` : 'an engine address that cannot be used';
      return this.show({
        base: known, fixed: true, cancel: true,
        notice: {
          title: 'This link was ignored',
          message: `This link names ${what}, not this dashboard’s engine (${hostLabel(known)}), so it was ignored. `
            + 'If you really meant another engine, use Change and type its address.',
        },
      });
    }
    if (named && !link.code) {
      // Nothing makes a link with an engine but no code: the engine is not used, the owner types it.
      return this.show({
        cancel: true,
        notice: {
          title: 'This link was not used',
          message: `This link named an engine (${originLabel(named)}) but no pairing code, so it was not used. `
            + 'Enter your engine’s address and a pairing code.',
        },
      });
    }
    if (link.badEngine) {
      return this.show({
        code: link.code, warn: Boolean(link.code), cancel: true,
        probe: { kind: 'invalid_address', detail: 'The engine address in that link cannot be used. Enter your engine’s address instead.' },
      });
    }
    if (!named) {
      // The engine this dashboard knows (or, when it knows none, the address the owner types).
      const fixed = known !== null;
      const base = fixed ? known : '';
      return this.show({
        base, fixed, code: link.code, invite: Boolean(link.code) && fixed, warn: Boolean(link.code), cancel: true,
        already: fixed && link.code ? await this.workingConnection(base) : null,
      });
    }
    // The link's engine: the only one this dashboard has to go on. Say exactly where the code goes.
    const saved = loadConnection();
    const usual = (saved && saved.base) || loadLastEngine();
    const where = originLabel(named);
    const differs = usual && usual !== named
      ? `This link points to ${where}, not the engine this browser used before (${originLabel(usual)}). ` : '';
    return this.show({
      base: named, fixed: true, code: link.code, invite: true, cancel: true, linkEngine: named,
      warnText: `${differs}Only continue if ${where} is your own engine and you made this code on it.`,
      already: await this.workingConnection(named),
    });
  }

  /** The saved connection to exactly this engine, when it still works: {client, probe, remember}, or null. */
  async workingConnection(base) {
    const saved = loadConnection();
    if (!saved || !saved.token || saved.base !== base) return null;
    // No hooks: a refused key here must not sign anything out.
    const probe = await new ApiClient({ base, token: saved.token }).probe();
    if (probe.kind !== 'ok') return null;
    return { client: new ApiClient({ base, token: saved.token }, this.hooks), probe, remember: saved.remember };
  }

  /** Back to the connect screen after the engine refused the key (401/403 on a later request). */
  authFailed(message, status, base) {
    this.sameOrigin = !base;
    this.show({
      base: base || '', fixed: true,
      probe: { kind: status === 403 ? 'loopback_only' : 'wrong_key', base, detail: message, pageOrigin: globalThis.location.origin },
    });
  }

  async connected(client, probe, remember) {
    saveConnection({ base: client.base, token: client.token }, remember);
    if (client.base) saveLastEngine(client.base);
    await this.onConnected(client, { sameOrigin: !client.base, probe });
  }

  /**
   * The connect screen. fixed: the engine address is known (base, '' for this page's origin) and
   * only the credential is asked for. invite: opened from a connect link carrying a code (asks
   * "Connect this browser to <host>?"). warn: the screen came from a link with a code, so the
   * warning (warnText, or "Only continue if you created this code yourself.") shows. linkEngine:
   * the engine came from the link, so it only gets the link's code. notice: {title, message} to
   * show when there is no probe result. already: a working saved connection to this engine, offered
   * first. cancel: opened at #/connect, so "Not now" offers the way back to the normal start.
   */
  show({
    base = '', fixed = false, probe = null, code = '', invite = false, warn = false, warnText = '', cancel = false,
    notice = null, linkEngine = '', already = null,
  } = {}) {
    this.shown = { base, fixed, probe, code, invite, warn, warnText, cancel, notice, linkEngine };
    showOnly('connect');
    document.title = 'Connect · Sales Engine';
    byId('connect-cancel').hidden = !cancel;
    this.fixedBase = fixed ? base : null;
    this.linkEngine = fixed && linkEngine ? linkEngine : '';
    this.linkCode = this.linkEngine ? code : '';
    this.already = already;
    const host = fixed ? hostLabel(base) : '';
    const old = isOldEngine(probe);
    const saved = loadConnection();
    // The connection this browser remembers is still good, only the engine is down or refuses this page for now:
    // Connect tries it again. (A temporary Pages address is sent to the permanent one instead.)
    const retry = Boolean(saved && (saved.base || '') === base && probe
      && (['unreachable', 'server_error'].includes(probe.kind)
        || (probe.kind === 'cors' && !pagesProject(globalThis.location.origin))));
    byId('connect-title').textContent = already ? `This browser is already connected to ${host}`
      : invite ? `Connect this browser to ${host}?` : 'Connect to your engine';
    byId('connect-intro').textContent = already
      ? 'Open the dashboard now: the code in this link stays unused, so it still works on the device it was made for.'
      : invite ? 'Your pairing code is filled in below. Press Connect to finish.'
        : retry ? 'This browser has a saved connection to this engine. '
          // A server whose engine is just restarting answers without the engine's own headers: it looks like a refusal.
          + (probe.kind === 'cors' ? 'If it worked before, the engine is probably restarting: wait a minute, then press Connect; '
            : 'Once the problem below is fixed, press Connect; ') + 'no new code is needed.'
        : old ? INTRO_OLD : fixed ? INTRO_CODE : INTRO_ADDRESS;
    this.linkWarn = Boolean(invite || warn);
    byId('connect-invite').hidden = !this.linkWarn || Boolean(already);
    byId('connect-invite-text').textContent = warnText || CODE_WARNING;
    byId('connect-submit-label').textContent = already ? 'Open the dashboard' : 'Connect';
    byId('connect-again').hidden = !already;
    byId('connect-token-help').textContent = old ? OLD_TOKEN_HELP : TOKEN_HELP;
    byId('connect-engine').hidden = !fixed;
    byId('connect-engine-host').textContent = host;
    byId('connect-base-field').hidden = fixed;
    byId('connect-base').value = fixed ? '' : base || loadLastEngine() || (saved && saved.base) || '';
    byId('connect-remember').checked = saved ? saved.remember : true;
    byId('connect-token').value = code || '';
    this.revealed = false;
    this.syncMask();
    this.fieldError('connect-base', '');
    this.fieldError('connect-token', '');
    this.renderSuggestion();
    this.renderResult(probe ? describeProbe({ pageOrigin: globalThis.location.origin, ...probe })
      : notice ? { ok: false, kind: 'notice', title: notice.title, message: notice.message } : null);
    // Focus the first thing to fill in; with an invite, the question itself (read before Connect).
    if (invite || already) byId('connect-title').focus();
    else if (!fixed && !byId('connect-base').value) byId('connect-base').focus();
    else byId('connect-token').focus();
  }

  /**
   * "Change": show the address field again, prefilled with the engine that was shown. An engine
   * that came from a link is never prefilled: reaching it with anything but its code takes a
   * deliberately typed address.
   */
  editAddress() {
    const shown = this.linkEngine ? '' : this.fixedBase || (this.fixedBase === '' ? globalThis.location.origin : '');
    const saved = loadConnection();
    this.fixedBase = null;
    this.linkEngine = '';
    this.linkCode = '';
    this.already = null;
    this.sameOrigin = false;
    byId('connect-engine').hidden = true;
    // The link's code may still be in the field: its warning stays while it is.
    byId('connect-invite').hidden = !this.linkWarn;
    byId('connect-again').hidden = true;
    byId('connect-submit-label').textContent = 'Connect';
    byId('connect-base-field').hidden = false;
    byId('connect-title').textContent = 'Connect to your engine';
    byId('connect-intro').textContent = INTRO_ADDRESS;
    byId('connect-base').value = shown || loadLastEngine() || (saved && saved.base) || '';
    this.renderSuggestion();
    this.renderResult(null);
    byId('connect-base').focus();
  }

  /** The credential field is masked whenever it holds an access key; Show reveals it on request. */
  syncMask() {
    const input = byId('connect-token');
    const isKey = classifyCredential(input.value).kind === 'key';
    if (!isKey) this.revealed = false;
    const toggle = byId('connect-token-show');
    toggle.hidden = !isKey;
    input.type = isKey && !this.revealed ? 'password' : 'text';
    toggle.setAttribute('aria-pressed', String(this.revealed));
    toggle.textContent = this.revealed ? 'Hide' : 'Show';
  }

  /** A bare server IP gets a one-click switch to its https sslip.io address. */
  renderSuggestion() {
    const url = this.fixedBase === null ? sslipSuggestion(byId('connect-base').value) : '';
    byId('connect-base-suggest').hidden = !url;
    byId('connect-base-use').textContent = url ? `Use ${url}` : '';
  }

  fieldError(id, message) {
    const el = byId(`${id}-error`);
    el.textContent = message || '';
    el.hidden = !message;
    if (message) byId(id).setAttribute('aria-invalid', 'true');
    else byId(id).removeAttribute('aria-invalid');
  }

  /**
   * Show an error under a field and move the focus to focusId (the field itself by default). When
   * the focus does not move (Enter pressed in the field) or lands elsewhere, the error is also read
   * out through the live announcer, which a field error on its own never is.
   */
  fail(id, message, focusId = id) {
    this.renderResult(null);
    this.fieldError(id, message);
    const target = byId(focusId);
    const already = document.activeElement === target;
    target.focus();
    if (already || focusId !== id) {
      // The same text twice in a row would not be read again: vary it invisibly.
      const live = document.getElementById('live-announcer');
      announce(live && live.textContent === message ? `${message} ` : message, true);
    }
  }

  /**
   * The engine address the form describes: {base} ('' = this page's origin), {mixed}, {link} (a
   * pasted connect link, to ask about first) or {error, focus}.
   */
  formBase() {
    if (this.fixedBase !== null) return { base: this.fixedBase };
    const field = byId('connect-base');
    const parsed = normalizeBaseUrl(field.value);
    if (parsed.error) return { error: parsed.error.replace('the API address', 'your engine’s address'), focus: 'connect-base' };
    let url = parsed.url;
    if (parsed.link) {
      if (parsed.link.badEngine) {
        return { error: 'That link names an engine this dashboard cannot use. Enter your engine’s address instead.', focus: 'connect-base' };
      }
      // A pasted connect link with a code: ask about it like an opened one.
      if (parsed.link.code) return { link: { ...parsed.link, engine: parsed.link.engine || url } };
      if (parsed.link.engine) url = parsed.link.engine;
    }
    // Show what will be contacted: a copied address bar loses its #/page part, a bare host gets https://.
    field.value = url;
    if (sslipSuggestion(url)) {
      this.renderSuggestion();
      return { error: 'Use your server’s secure address: press the button below.', focus: 'connect-base-use' };
    }
    if (mixedContentProblem(globalThis.location.href, url)) return { mixed: url };
    return { base: url === globalThis.location.origin ? '' : url };
  }

  /** The engine a pasted connect link was made for, when it is not the one this form is about to use. */
  pastedLinkEngine(credential) {
    const link = credential.link;
    if (!link) return '';
    const named = link.engine || (link.origin && link.origin !== globalThis.location.origin ? link.origin : '');
    if (!named) return '';
    let current = '';
    if (this.fixedBase !== null) current = originLabel(this.fixedBase);
    else {
      const parsed = normalizeBaseUrl(byId('connect-base').value);
      current = parsed.url ? originLabel(parsed.url) : '';
    }
    return named === current ? '' : named;
  }

  /** Connect: check the engine, trade a pairing code for this browser's own key when needed, connect. */
  async attempt() {
    if (this.already) {
      // Already connected here: open the dashboard without spending the link's code.
      const { client, probe, remember } = this.already;
      this.already = null;
      await this.connected(client, probe, remember);
      return;
    }
    this.fieldError('connect-base', '');
    this.fieldError('connect-token', '');
    const credential = classifyCredential(byId('connect-token').value);
    if (credential.kind === 'invalid') {
      this.fail('connect-token', credential.error);
      return;
    }
    const pastedEngine = credential.kind === 'code' ? this.pastedLinkEngine(credential) : '';
    if (pastedEngine) {
      // A pasted link made for another engine: asked about like an opened link, never just used.
      await this.showLink({ engine: pastedEngine, code: credential.value, badEngine: false, clean: '#/connect' });
      return;
    }
    const where = this.formBase();
    if (where.link) {
      await this.showLink(where.link);
      return;
    }
    if (where.mixed) {
      this.renderResult(describeProbe({ kind: 'mixed_content', base: where.mixed }));
      byId('connect-base').focus();
      return;
    }
    if (where.error) {
      this.fail('connect-base', where.error, where.focus);
      return;
    }
    const { base } = where;
    if (this.linkEngine && base === this.linkEngine && (credential.kind !== 'code' || credential.value !== this.linkCode)) {
      // A link's engine gets the link's code and nothing else: a key or another code could be phished.
      this.fail('connect-token', `${originLabel(base)} came from a link, so it only gets the code that came with it. `
        + 'To use another code or an access key, press Change and type your engine’s address yourself.');
      return;
    }
    const remember = byId('connect-remember').checked;
    const previous = loadConnection();
    await withBusy(byId('connect-submit'), async () => {
      this.renderResult({ ok: false, kind: 'pending', title: 'Connecting…', message: 'Contacting your engine.' });
      // Nothing typed: the connection this browser already has to this engine, if any.
      const own = credential.kind === 'empty' && previous && (previous.base || '') === base ? previous.token : '';
      const key = credential.kind === 'key' ? credential.value : own;
      const probe = await new ApiClient({ base, token: key }).probe();
      if (probe.kind === 'ok') {
        // An engine that needs no key from this browser (its own computer, no access key set): the code is not used.
        if (credential.kind === 'code') toast('Connected. This engine is open to this computer, so the code was not needed.', 'ok', 8000);
        await this.finish(base, key, probe, remember, previous);
        return;
      }
      if (credential.kind === 'code' && (probe.kind === 'needs_key' || probe.kind === 'loopback_only')) {
        await this.pairWith(base, credential.value, probe, remember, previous);
        return;
      }
      if (probe.kind === 'needs_key' || probe.kind === 'loopback_only' || (probe.kind === 'wrong_key' && own)) {
        this.renderResult(describeProbe(probe));
        byId('connect-intro').textContent = isOldEngine(probe) ? INTRO_OLD : INTRO_CODE;
        this.fieldError('connect-token', isOldEngine(probe)
          ? 'Paste your engine’s access key here, or update the engine to use pairing codes.'
          : 'Enter a pairing code to connect this browser.');
        byId('connect-token').focus();
        return;
      }
      if (probe.kind === 'wrong_key') {
        this.fail('connect-token', isOldEngine(probe)
          ? 'That access key was not accepted. Check it: it is the API_TOKEN line in the engine’s .env file.'
          : 'That access key was not accepted. Check it, or use a pairing code instead. If you pasted what '
            + 'sales-engine pair printed, enter just the 8-character code.');
        return;
      }
      this.renderResult(describeProbe(probe), credential.kind === 'code' ? credential.value : '', base);
      if (this.fixedBase === null && ['unreachable', 'not_engine', 'invalid_address'].includes(probe.kind)) {
        byId('connect-base').focus();
      }
    });
  }

  async pairWith(base, code, probe, remember, previous) {
    if (!probe.health || probe.health.pairing !== true) {
      this.fail('connect-token', pairingError({ reason: 'too_old' }).message);
      return;
    }
    let paired;
    try {
      paired = await new ApiClient({ base }).pair(code, thisDeviceName());
    } catch (err) {
      const status = err && typeof err.status === 'number' ? err.status : -1;
      const reason = err && err.body && typeof err.body === 'object' ? err.body.reason : '';
      if (status === 0) this.renderResult(describeProbe({ kind: 'unreachable', base, pageOrigin: globalThis.location.origin }));
      else if (status === 403 && !reason) this.renderResult(describeProbe({ kind: 'cors', base, pageOrigin: globalThis.location.origin }), code, base);
      else this.fail('connect-token', pairingError(err).message);
      return;
    }
    const token = paired && typeof paired.token === 'string' ? paired.token : '';
    const check = token ? await new ApiClient({ base, token }).probe() : { kind: 'unknown', base };
    if (check.kind !== 'ok') {
      this.renderResult(describeProbe(check));
      return;
    }
    toast('This browser is connected. You can revoke it any time under System › Devices.', 'ok', 8000);
    await this.finish(base, token, check, remember, previous);
  }

  /**
   * Connect with the new key. A device key this browser had for the same engine before is revoked
   * first (best effort), so re-pairing never leaves a forgotten key that still works.
   */
  async finish(base, token, probe, remember, previous = null) {
    byId('connect-token').value = '';
    this.syncMask();
    await this.revokeReplaced(previous, base, token);
    await this.connected(new ApiClient({ base, token }, this.hooks), probe, remember);
  }

  async revokeReplaced(previous, base, token) {
    // Only ever to the engine the old key belongs to, and only a device key (the main key cannot be revoked).
    const old = previous && typeof previous.token === 'string' ? previous.token : '';
    if (!old.startsWith('wsed_') || old === token || previous.base !== base) return;
    try {
      const client = new ApiClient({ base, token: old }); // no hooks: a refused old key signs nothing out
      const list = await client.devices();
      const mine = (list && Array.isArray(list.devices) ? list.devices : []).find((d) => d.current);
      if (mine) await client.revokeDevice(mine.id, { quiet: true });
    } catch {
      // Already revoked, or the engine is busy: nothing more to do.
    }
  }

  /**
   * The result of a connection attempt. code (a pairing code not used yet) rides along on the
   * button that opens another dashboard, so the owner does not have to type it again. base is the engine
   * the code is for: named in the link unless the button opens that engine's own dashboard.
   */
  renderResult(info, code = '', base = '') {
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
    const engine = presetApiUrl(base);
    const forEngine = engine && `${engine}/` !== info.open ? `engine=${encodeURIComponent(engine)}&` : '';
    const open = info.open
      ? h('a', {
        class: 'btn btn--primary btn--sm probe__open',
        href: code ? `${info.open}#/connect?${forEngine}code=${code}` : info.open,
      },
        h('span', { text: 'Open your dashboard' }), icon('arrow-right'))
      : null;
    append(box,
      h('p', { class: 'probe__title' }, pending ? icon('refresh') : icon(info.ok ? 'check-circle' : 'alert'), info.title),
      h('p', { class: 'probe__text', text: info.message }),
      fix,
      open,
      info.hint ? h('p', { class: 'probe__text probe__hint', text: info.hint }) : null);
  }

  /** Forget the saved connection and show the connect screen (the engine address stays prefilled). */
  disconnect() {
    clearConnection();
    this.boot();
  }
}
