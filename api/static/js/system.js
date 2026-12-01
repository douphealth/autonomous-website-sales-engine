// System page: engine health, scheduler, backups (Back up now), recent problems, a test alert and
// this browser's connection (address, whether the key is remembered, Disconnect).

import { loadConnection } from './api.js';
import { byId, clear, confirmDialog, errorState, h, icon, kvList, skeleton, timeAgo, toast, withBusy } from './dom.js';
import { formatCount, formatDateTime, humanize, relativeTime } from './helpers.js';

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
export class SystemView {
  constructor(app) {
    this.app = app;
    this.data = null;
    byId('sys-refresh').addEventListener('click', (e) => withBusy(e.currentTarget, () => this.load()));
    byId('sys-backup-now').addEventListener('click', (e) => this.backup(e.currentTarget));
    byId('sys-test-alert').addEventListener('click', (e) => this.testAlert(e.currentTarget));
    byId('disconnect').addEventListener('click', () => this.disconnect());
  }

  heading() {
    return byId('sys-title');
  }

  async show() {
    this.renderConnection();
    if (!this.data) {
      for (const id of ['sys-health', 'sys-backups', 'sys-errors']) clear(byId(id)).append(skeleton('rows', 3));
    }
    await this.load();
  }

  poll() {
    this.load(true);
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
    clear(byId('sys-connection')).append(kvList([
      ['Engine address', remote ? api.label : `This address (${globalThis.location.host})`],
      ['Access key', api.token ? (saved && saved.remember ? 'Remembered on this device' : 'Kept until this tab closes') : 'Not needed here'],
      ['Updates', 'Every 15 seconds while this tab is open'],
    ]));
    byId('disconnect').hidden = !remote && !api.token;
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

  async disconnect() {
    const ok = await confirmDialog({
      title: 'Disconnect this browser?',
      body: 'The dashboard forgets the engine address and access key on this device. The engine keeps running; you can connect again any time.',
      confirmLabel: 'Disconnect',
      tone: 'danger',
    });
    if (ok) this.app.disconnect();
  }
}
