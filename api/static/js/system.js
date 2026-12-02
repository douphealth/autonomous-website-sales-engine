// System page: engine health, scheduler, backups (Back up now), recent problems, a test alert,
// this browser's connection (address, which key it uses, Disconnect) and Devices: every browser
// paired with its own key, revocable one by one, plus pairing codes for another device.

import { loadConnection, saveConnection } from './api.js';
import { announce, byId, clear, copyButton, confirmDialog, errorState, h, icon, kvList, skeleton, timeAgo, toast, withBusy } from './dom.js';
import {
  connectLink, countdownText, deviceNameFromUserAgent, formatCount, formatDateTime, humanize, isLoopbackUrl, keyKind,
  presetApiUrl, relativeTime,
} from './helpers.js';

function bytes(n) {
  const v = Number(n);
  if (!Number.isFinite(v) || v < 0) return '–';
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  if (v < 1024 ** 3) return `${(v / 1024 / 1024).toFixed(1)} MB`;
  return `${(v / 1024 ** 3).toFixed(2)} GB`;
}

function duration(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const d = Math.floor(s / 86400);
  const hr = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d) return `${d} d ${hr} h`;
  if (hr) return `${hr} h ${m} min`;
  return `${m} min`;
}

function when(iso) {
  return iso ? timeAgo(iso, relativeTime(iso), formatDateTime(iso)) : 'Never';
}


const DB_NAMES = { sqlite: 'SQLite', postgresql: 'PostgreSQL', postgres: 'PostgreSQL' };

function thisDeviceName() {
  const nav = globalThis.navigator || {};
  return deviceNameFromUserAgent(nav.userAgent, { maxTouchPoints: nav.maxTouchPoints });
}

function deviceIcon(name) {
  return /iPhone|Android|iPad/.test(String(name)) ? 'phone' : 'monitor';
}

/** Whether node is root or inside it. */
function within(node, root) {
  for (let n = node; n; n = n.parentNode) if (n === root) return true;
  return false;
}

/**
 * Whether another device would be sent to localhost to reach this engine (the API address, or this
 * dashboard when the engine serves it): then no link or address can work from a phone.
 */
function engineOnThisPcOnly(api) {
  const target = (api && api.base ? presetApiUrl(api.base) || api.base : '') || globalThis.location.origin;
  return isLoopbackUrl(target);
}

export class SystemView {
  constructor(app) {
    this.app = app;
    this.data = null;
    // GET /api/devices: {devices, auth}; null until loaded.
    this.devices = null;
    // The code shown in the panel: {code, deadline}. deadline is this browser's own clock (Date.now()
    // when the code was asked for, plus its lifetime), so a computer whose clock is off still counts
    // down the time the engine gives it.
    this.pairing = null;
    this.timer = null;
    // Where the focus goes after the next redraw of the list: {id, index} of a Revoke button.
    this.focusAfter = null;
    byId('sys-refresh').addEventListener('click', (e) => withBusy(e.currentTarget, () => this.load()));
    byId('sys-backup-now').addEventListener('click', (e) => this.backup(e.currentTarget));
    byId('sys-test-alert').addEventListener('click', (e) => this.testAlert(e.currentTarget));
    byId('disconnect').addEventListener('click', () => this.disconnect());
    byId('sys-pair-new').addEventListener('click', (e) => this.newCode(e.currentTarget));
  }

  heading() {
    return byId('sys-title');
  }

  async show() {
    this.renderConnection();
    if (!this.data) {
      for (const id of ['sys-health', 'sys-backups', 'sys-errors']) clear(byId(id)).append(skeleton('rows', 3));
    }
    await Promise.all([this.load(), this.loadDevices()]);
  }

  hide() {
    this.closePanel();
  }

  poll() {
    this.load(true);
    this.loadDevices(true);
  }

  /**
   * Whether the engine offers pairing codes and device keys: true or false from a real health
   * answer, null while that is unknown (not loaded yet, or the engine is briefly unreachable, when
   * app.health is {}). Unknown is never taken for an old engine.
   */
  get pairingState() {
    const hl = this.app.health || {};
    if (!('version' in hl) && !('ok' in hl)) return null;
    return this.app.health.pairing === true;
  }

  get canPair() {
    return this.pairingState === true;
  }

  async load(quiet = false) {
    const errorHost = clear(byId('sys-error'));
    try {
      this.data = await this.app.api.system();
      this.render();
    } catch (err) {
      if (quiet && this.data) return;
      errorHost.append(errorState(err, () => this.load(), { what: 'system details' }));
      this.renderFallback();
    }
    this.renderConnection();
  }

  /** Without GET /api/system (an older engine) the health check still says something useful. */
  renderFallback() {
    const hl = this.app.health || {};
    clear(byId('sys-health')).append(kvList([
      ['Status', hl.ok ? h('span', { class: 'ok-text', text: 'Online' }) : h('span', { class: 'bad-text', text: 'Not answering' })],
      ['Version', hl.version || null],
      ['Database', hl.db ? humanize(hl.db) : null],
      ['Mode', this.app.live ? 'Live sending' : 'Dry run'],
    ]));
    clear(byId('sys-backups')).append(h('p', { class: 'muted', text: 'Backups need a newer engine.' }));
    clear(byId('sys-errors')).append(h('p', { class: 'muted', text: 'No details available.' }));
  }

  render() {
    const d = this.data || {};
    const db = d.db || {};
    const scheduler = d.scheduler || {};
    clear(byId('sys-health')).append(kvList([
      ['Status', this.app.health && this.app.health.ok === false
        ? h('span', { class: 'bad-text', text: 'Database not answering' }) : h('span', { class: 'ok-text', text: 'Online' })],
      ['Running for', d.uptime_s !== undefined ? duration(d.uptime_s) : null],
      ['Started', d.started_at ? when(d.started_at) : null],
      ['Version', d.version || null],
      ['Mode', d.dry_run === false ? 'Live sending' : 'Dry run (nothing is sent)'],
      ['Database', [db.kind ? (DB_NAMES[String(db.kind).toLowerCase()] || humanize(db.kind)) : '', db.size_bytes !== null && db.size_bytes !== undefined ? bytes(db.size_bytes) : ''].filter(Boolean).join(' · ') || null],
      ['Jobs run', d.queue === 'arq' ? 'In a separate worker (Redis)' : d.queue === 'inprocess' ? 'Inside the engine' : null],
      ['Scheduler', h('span', null, scheduler.ok === false ? h('span', { class: 'bad-text', text: 'Stalled · ' }) : h('span', { class: 'ok-text', text: 'Ticking · ' }),
        'last check ', when(scheduler.last_tick_at))],
      ['Autopilot', d.autopilot_state ? humanize(d.autopilot_state) : null],
    ]));

    const b = d.backups || {};
    const backups = clear(byId('sys-backups'));
    if (b.enabled === false) {
      backups.append(h('p', { class: 'muted', text: b.note || 'Automatic backups cover the built-in SQLite database. With PostgreSQL, use your database host’s backups.' }));
      byId('sys-backup-now').disabled = true;
    } else {
      byId('sys-backup-now').disabled = false;
      backups.append(kvList([
        ['Automatic', 'Daily, newest 14 kept'],
        ['Last backup', when(b.last_at)],
        ['Last file', b.last_file || null],
        ['Backups kept', formatCount(b.count || 0)],
      ]));
      if (b.last_error) backups.append(h('p', { class: 'message__error' }, icon('alert'), String(b.last_error)));
      if (b.note) backups.append(h('p', { class: 'help', text: String(b.note) }));
    }

    const errors = Array.isArray(d.recent_errors) ? d.recent_errors : [];
    const host = clear(byId('sys-errors'));
    if (!errors.length) {
      host.append(h('p', { class: 'ok-text' }, icon('check-circle'), ' No problems recorded recently.'));
    } else {
      host.append(h('ul', { class: 'error-list' }, errors.slice(0, 20).map((e) => h('li', null, icon('alert'),
        h('span', null, h('span', { class: 'error-list__where', text: humanize(e.where) || 'Engine' }), ' ', e.message || ''),
        h('span', { class: 'error-list__meta' }, when(e.at))))));
    }
  }

  renderConnection() {
    const api = this.app.api;
    if (!api) return;
    const saved = loadConnection();
    const remote = Boolean(api.base);
    const kind = keyKind(api.token, this.devices ? this.devices.auth : '');
    const kept = saved && saved.remember ? 'remembered on this device' : 'kept until this tab closes';
    const keyText = {
      device: `Its own device key, ${kept}`,
      master: `The engine’s main access key, ${kept}`,
      loopback: 'None needed: this is the engine’s own computer',
      none: 'None needed here',
    }[kind];
    clear(byId('sys-connection')).append(kvList([
      ['Engine address', remote ? api.label : `This address (${globalThis.location.host})`],
      ['Key', keyText],
      ['Updates', 'Every 15 seconds while this tab is open'],
    ]));
    byId('disconnect').hidden = !remote && !api.token;
  }

  // -------------------------------------------------------------------------------------------
  // Devices
  // -------------------------------------------------------------------------------------------

  async loadDevices(quiet = false) {
    const state = this.pairingState;
    // Unknown (an outage, or health not loaded yet): leave the card, the notice and an open code as they are.
    if (state === null) return;
    const card = byId('sys-devices-card');
    const old = !state;
    card.hidden = old;
    byId('sys-devices-old').hidden = !old;
    if (old) {
      this.devices = null;
      this.closePanel();
      return;
    }
    const host = byId('sys-devices');
    if (!this.devices && !quiet) clear(host).append(skeleton('rows', 2));
    let fresh;
    try {
      fresh = await this.app.api.devices();
    } catch (err) {
      this.focusAfter = null;
      if (quiet && this.devices) return;
      clear(host).append(errorState(err, () => this.loadDevices(), { what: 'devices' }));
      return;
    }
    // A poll that finds nothing new redraws nothing, so it never takes the focus from a button.
    const same = quiet && this.devices && JSON.stringify(fresh) === JSON.stringify(this.devices);
    this.devices = fresh;
    if (same && !this.focusAfter) return;
    this.renderDevices();
    this.renderConnection();
  }

  renderDevices() {
    const data = this.devices || {};
    const list = Array.isArray(data.devices) ? data.devices : [];
    const host = byId('sys-devices');
    const keyHost = byId('sys-devices-key');
    // Keep the keyboard focus in the card across the redraw (or where an action asked for it).
    const active = document.activeElement;
    const ids = [...host.querySelectorAll('button')].map((b) => b.dataset && b.dataset.deviceId).filter(Boolean);
    const activeId = active && active.dataset ? active.dataset.deviceId : '';
    const target = this.focusAfter
      || (active && (within(active, host) || within(active, keyHost)) ? { id: activeId || '', index: ids.indexOf(activeId) } : null);
    this.focusAfter = null;
    clear(host);
    if (!list.length) {
      host.append(h('p', {
        class: 'muted devices__empty',
        text: engineOnThisPcOnly(this.app.api)
          ? 'No devices are paired yet. This engine runs on this PC only: to add a phone or another computer, first '
            + 'make the engine reachable from it (a server, or a tunnel), then use Connect another device.'
          : 'No devices are paired yet. Choose Connect another device to add a phone or computer.',
      }));
    } else {
      host.append(h('ul', { class: 'devices', 'aria-label': 'Paired devices' }, list.map((d) => this.deviceRow(d))));
    }
    this.renderKeyNotice();
    if (target) this.restoreFocus(target, list);
  }

  /** Focus the same device's Revoke button, else the one now at its place (or before it), else Connect another device. */
  restoreFocus({ id, index, current = false }, list) {
    const buttons = [...byId('sys-devices').querySelectorAll('button')].filter((b) => b.dataset && b.dataset.deviceId);
    const notice = !id && index < 0 && !current ? byId('sys-devices-key').querySelectorAll('button')[0] : null;
    const pick = notice || buttons.find((b) => b.dataset.deviceId === id)
      || (current ? buttons.find((b) => list.some((d) => d.current && d.id === b.dataset.deviceId)) : null)
      || (index >= 0 ? buttons[Math.min(index, buttons.length - 1)] : null)
      || byId('sys-pair-new');
    pick.focus();
  }

  deviceRow(d) {
    const name = String(d.name || 'Browser');
    const meta = [
      h('span', null, 'Added ', when(d.created_at)),
      h('span', { class: 'sep', 'aria-hidden': 'true', text: '·' }),
      h('span', null, d.last_used_at ? h('span', null, 'Last used ', when(d.last_used_at)) : 'Not used yet'),
    ];
    // Unique per row: two "Chrome on Windows" are told apart by this browser and the date added.
    const label = d.current ? `Revoke ${name} (this browser)` : `Revoke ${name}, added ${formatDateTime(d.created_at)}`;
    const revoke = h('button', {
      class: 'btn btn--sm btn--danger-ghost', type: 'button', 'aria-label': label, dataset: { deviceId: String(d.id) },
    }, icon('x'), h('span', { text: 'Revoke' }));
    revoke.addEventListener('click', () => this.revoke(d, revoke));
    return h('li', { class: `device${d.current ? ' device--current' : ''}` },
      h('span', { class: 'device__icon', 'aria-hidden': 'true' }, icon(deviceIcon(name))),
      h('div', { class: 'device__text' },
        h('p', { class: 'device__name' }, h('span', { text: name }), d.current ? h('span', { class: 'pill pill--accent', text: 'This browser' }) : null),
        h('p', { class: 'device__meta' }, meta)),
      revoke);
  }

  /** Connected with the main access key: offer this browser its own revocable key instead. */
  renderKeyNotice() {
    const host = clear(byId('sys-devices-key'));
    if (!this.devices || this.devices.auth !== 'master') return;
    const button = h('button', { class: 'btn btn--sm btn--primary', type: 'button', id: 'sys-devices-key-use' }, icon('key'), h('span', { text: 'Use a device key on this browser' }));
    button.addEventListener('click', () => this.switchToDeviceKey(button));
    host.append(h('div', { class: 'alert alert--info devices__notice' }, icon('info'), h('div', { class: 'devices__notice-body' },
      h('p', { class: 'alert__title', text: 'This browser uses the engine’s main access key' }),
      h('p', { text: 'Give it its own device key instead: you can then revoke this browser alone, without changing the key on the server.' }),
      button)));
  }

  async switchToDeviceKey(button) {
    await withBusy(button, async () => {
      const api = this.app.api;
      try {
        const created = await api.createPairingCode();
        const paired = await api.pair(created.code, thisDeviceName(), { signedIn: true });
        if (!paired || typeof paired.token !== 'string' || !paired.token) throw new Error('The engine did not return a device key.');
        const saved = loadConnection();
        api.token = paired.token;
        saveConnection({ base: api.base, token: paired.token }, saved ? saved.remember : true);
        toast('This browser now has its own device key. You can revoke it any time below.', 'ok', 7000);
      } catch (err) {
        toast(err.message || 'This browser could not get its own key. Try again.', 'danger');
        return;
      }
      // The notice (and its button) goes away: the focus moves to this browser's row.
      this.focusAfter = { id: '', index: -1, current: true };
      await this.loadDevices();
    });
  }

  async revoke(device, button) {
    const name = String(device.name || 'this device');
    const ok = await confirmDialog({
      title: device.current ? 'Revoke this browser?' : `Revoke ${name}?`,
      body: device.current
        ? 'This browser is signed out at once. To use it again, connect it with a new pairing code.'
        : `${name} is signed out at once. To use it again, connect it with a new pairing code. Your other devices keep working.`,
      confirmLabel: 'Revoke',
      tone: 'danger',
    });
    if (!ok) return;
    await withBusy(button, async () => {
      try {
        await this.app.api.revokeDevice(device.id);
      } catch (err) {
        if (err.status !== 404) {
          toast(err.message || 'The device could not be revoked.', 'danger');
          return;
        }
      }
      if (device.current) {
        toast('This browser was revoked and signed out.', 'ok');
        this.app.disconnect();
        return;
      }
      toast(`${name} was revoked.`, 'ok');
      // Its row goes away: the focus moves to the row now in its place (or the one before it).
      const rows = this.devices && Array.isArray(this.devices.devices) ? this.devices.devices : [];
      this.focusAfter = { id: String(device.id), index: rows.findIndex((d) => d.id === device.id) };
      await this.loadDevices(true);
    });
  }

  // A pairing code for another device: large type, a live countdown, Copy code and Copy link.

  async newCode(button) {
    await withBusy(button, async () => {
      // Counted from before the request: the countdown here can never outlast the engine's own.
      const asked = Date.now();
      let minutes;
      try {
        const created = await this.app.api.createPairingCode();
        const ttl = Number(created.ttl_s);
        const deadline = Number.isFinite(ttl) && ttl > 0 ? asked + ttl * 1000 : Date.parse(created.expires_at);
        minutes = Math.max(1, Math.round((Number.isFinite(ttl) && ttl > 0 ? ttl : (deadline - asked) / 1000) / 60));
        this.pairing = { code: String(created.code || ''), deadline };
      } catch (err) {
        toast(err.message || 'A pairing code could not be made. Try again.', 'danger');
        return;
      }
      this.renderPanel();
      announce(`Pairing code ready. It works once, for ${Number.isFinite(minutes) ? minutes : 15} minutes.`, true);
      document.getElementById('sys-pair-code')?.focus();
    });
  }

  renderPanel() {
    const panel = byId('sys-pair-panel');
    const p = this.pairing;
    if (!p) return;
    const api = this.app.api;
    // An engine that runs on this PC only: a link would send the other device to its own localhost.
    const local = engineOnThisPcOnly(api);
    const link = local ? '' : connectLink({ dashboard: globalThis.location.href, engine: api.base, code: p.code });
    const close = h('button', { class: 'btn btn--icon btn--ghost pair-panel__close', type: 'button', 'aria-label': 'Close the pairing code' }, icon('x'));
    close.addEventListener('click', () => this.closePanel(true));
    clear(panel).append(
      close,
      h('p', { class: 'pair-panel__label', text: 'Pairing code' }),
      h('p', { id: 'sys-pair-code', class: 'pair-panel__code', tabindex: '-1', 'aria-label': `Pairing code ${p.code.split('').join(' ')}`, text: p.code }),
      h('p', { id: 'sys-pair-timer', class: 'pair-panel__timer' }),
      h('div', { class: 'pair-panel__actions' }, copyButton(p.code, 'Copy code'), link ? copyButton(link, 'Copy link') : null),
      h('p', {
        class: 'pair-panel__help',
        text: local
          ? 'This engine runs on this PC only, so a phone can’t open localhost. To add a phone, first give the engine '
            + 'an address it can reach: a server (see docs/DEPLOY_VPS.md) or a Cloudflare tunnel (see '
            + 'docs/CLOUDFLARE_PAGES.md). Open that address on the phone and enter this code. It works once.'
          : 'On the other device, open this dashboard and enter the code, or open the link. It works once.',
      }));
    panel.classList.remove('pair-panel--expired');
    panel.hidden = false;
    byId('sys-pair-new').setAttribute('aria-expanded', 'true');
    this.tick();
    clearInterval(this.timer);
    this.timer = setInterval(() => this.tick(), 1000);
  }

  tick() {
    const p = this.pairing;
    const timer = document.getElementById('sys-pair-timer');
    if (!p || !timer) return;
    const left = countdownText(p.deadline);
    if (left) {
      timer.replaceChildren(icon('clock'), h('span', null, 'Expires in ', h('strong', { text: left })));
      return;
    }
    clearInterval(this.timer);
    this.timer = null;
    const panel = byId('sys-pair-panel');
    panel.classList.add('pair-panel--expired');
    const again = h('button', { class: 'btn btn--sm btn--primary', type: 'button' }, icon('refresh'), h('span', { text: 'New code' }));
    again.addEventListener('click', () => this.newCode(again));
    timer.replaceChildren(h('span', { text: 'This code has expired. ' }), again);
    for (const btn of panel.querySelectorAll('.copy-btn')) btn.disabled = true;
    announce('The pairing code has expired.', true);
  }

  closePanel(focus = false) {
    clearInterval(this.timer);
    this.timer = null;
    this.pairing = null;
    const panel = document.getElementById('sys-pair-panel');
    if (!panel) return;
    clear(panel).hidden = true;
    byId('sys-pair-new').setAttribute('aria-expanded', 'false');
    if (focus) byId('sys-pair-new').focus();
  }

  async backup(button) {
    await withBusy(button, async () => {
      try {
        const r = await this.app.api.backup();
        if (r && r.ok) toast(`Backup saved: ${r.file || 'backup file'} (${bytes(r.size_bytes)}).`, 'ok', 6000);
        else toast('The backup did not run. See Recent problems.', 'danger');
        await this.load(true);
      } catch (err) {
        toast(err.message || 'The backup failed.', 'danger');
      }
    });
  }

  async testAlert(button) {
    const host = clear(byId('sys-alert-result'));
    await withBusy(button, async () => {
      try {
        const r = await this.app.api.testAlert();
        if (r && r.sent) {
          host.append(h('p', { class: 'alert alert--ok' }, icon('check-circle'), 'Test alert sent. Check your phone or chat app.'));
        } else {
          host.append(h('div', { class: 'alert alert--warn' }, icon('alert'), h('div', null,
            h('p', { class: 'alert__title', text: 'The test alert was not delivered' }),
            h('p', { text: r && r.error ? String(r.error) : 'Set an alert address in Setup (an ntfy.sh topic address works) and try again.' }))));
        }
      } catch (err) {
        host.append(errorState(err, null, { what: 'alerts' }));
      }
    });
  }

  /** Forget the connection; a device key is also revoked, so a copy of it left behind is useless. */
  async disconnect() {
    const current = this.devices && Array.isArray(this.devices.devices) ? this.devices.devices.find((d) => d.current) : null;
    const ok = await confirmDialog({
      title: 'Disconnect this browser?',
      body: current
        ? 'This browser forgets your engine and its device key is revoked. The engine keeps running; connect again any time with a new pairing code.'
        : 'This browser forgets your engine’s address and key. The engine keeps running; you can connect again any time.',
      confirmLabel: 'Disconnect',
      tone: 'danger',
    });
    if (!ok) return;
    if (current) {
      try {
        await this.app.api.revokeDevice(current.id, { quiet: true });
      } catch {
        // Already revoked or unreachable: the key is forgotten here either way.
      }
    }
    this.app.disconnect();
  }
}
