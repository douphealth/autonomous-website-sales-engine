// Campaign view: header, funnel stepper, live feed, stats cards, leads table and exports.

import { ApiError } from './api.js';
import {
  LEAD_STATES, backoffDelay, campaignSignature, exportFilename, formatCount, formatDateTime, formatUSD,
  humanize, isTerminalStatus, percent, relativeTime, telHref,
} from './helpers.js';
import { plain } from './texts.js';
import {
  announce, byId, clear, confirmDialog, emptyState, extLink, h, icon, pill, scoreBar, toast, withBusy,
} from './dom.js';
import { CallList, OutreachPanel } from './outreach.js';

const POLL_MS = 3000;
const STALL_MS = 45000;
const LEADS_REFRESH_MS = 4000;
// On a phone every business is a card: 20 of them are enough for one page.
const PAGE_SIZE = globalThis.matchMedia && globalThis.matchMedia('(max-width: 760px)').matches ? 20 : 50;

const FUNNEL = [
  { key: 'discovered', label: 'Discovered', cumulative: true },
  { key: 'active_no_site', label: 'Worth pitching', cumulative: true },
  { key: 'preview_built', label: 'Preview built', cumulative: true },
  { key: 'pitched', label: 'Pitched', cumulative: true },
  { key: 'replied', label: 'Replied', cumulative: false },
  { key: 'closed', label: 'Closed', cumulative: false },
];

const NOW_ROWS = [
  ['DISCOVERED', 'discovered'], ['VERIFYING', 'verifying'], ['ACTIVE_NO_SITE', 'active_no_site'],
  ['PREVIEW_BUILT', 'preview_built'], ['ENRICHED', 'enriched'], ['OUTREACH_QUEUED', 'outreach_queued'],
  ['PITCHED', 'pitched'], ['REPLIED', 'replied'], ['CLOSED', 'closed'], ['DISQUALIFIED', 'disqualified'],
];

function num(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
}

// ---------------------------------------------------------------------------------------------
// Live feed: the SSE stream read with fetch(), reconnecting with backoff, polling meanwhile.
// ---------------------------------------------------------------------------------------------

export class LiveFeed {
  constructor(api, id, { onSnapshot, onState }) {
    this.api = api;
    this.id = id;
    this.onSnapshot = onSnapshot;
    this.onState = onState;
    this.attempt = 0;
    this.stopped = true;
    this.streaming = false;
    this.unreachable = false;
    this.last = null;
    this.ctrl = null;
    this.pollTimer = null;
    this.retryTimer = null;
    this.stallTimer = null;
  }

  start() {
    this.stopped = false;
    this.connect();
  }

  stop() {
    this.stopped = true;
    if (this.ctrl) this.ctrl.abort();
    clearTimeout(this.retryTimer);
    clearTimeout(this.stallTimer);
    this.stopPolling();
  }

  receive(campaign) {
    if (this.stopped) return;
    this.last = campaign;
    this.onSnapshot(campaign);
  }

  armStallTimer(ctrl) {
    clearTimeout(this.stallTimer);
    this.stallTimer = setTimeout(() => ctrl.abort(), STALL_MS);
  }

  async connect() {
    if (this.stopped || this.streaming) return;
    clearTimeout(this.retryTimer);
    const ctrl = new AbortController();
    this.ctrl = ctrl;
    this.streaming = true;
    this.onState(this.pollTimer ? 'polling' : 'connecting');
    this.armStallTimer(ctrl);
    try {
      await this.api.stream(this.id, {
        signal: ctrl.signal,
        onActivity: () => this.armStallTimer(ctrl),
        onSnapshot: (campaign) => {
          this.attempt = 0;
          this.stopPolling();
          this.onState('live');
          this.receive(campaign);
        },
      });
      if (this.stopped) return;
      if (this.last && isTerminalStatus(this.last.status)) {
        this.stop();
        this.onState('final');
        return;
      }
    } catch (err) {
      if (this.stopped) return;
      if (err instanceof ApiError && (err.isAuth || err.status === 404)) {
        this.stop();
        this.onState(err.isAuth ? 'offline' : 'gone');
        return;
      }
      this.unreachable = err instanceof ApiError && err.status === 0;
    } finally {
      clearTimeout(this.stallTimer);
      this.streaming = false;
    }
    if (this.stopped) return;
    this.startPolling();
    this.onState('polling');
    const delay = backoffDelay(this.attempt) * (0.75 + Math.random() * 0.5);
    this.attempt += 1;
    this.retryTimer = setTimeout(() => this.connect(), delay);
  }

  startPolling() {
    if (this.pollTimer) return;
    const tick = async () => {
      if (document.hidden) return;  // nobody is looking: no request until the tab is visible again
      try {
        const campaign = await this.api.campaign(this.id, { limit: 1 });
        if (campaign && typeof campaign === 'object') {
          delete campaign.leads;
          this.receive(campaign);
          if (isTerminalStatus(campaign.status)) {
            this.stop();
            this.onState('final');
          } else if (!this.streaming && this.unreachable) {
            // The API is reachable again: retry the stream now instead of waiting out the backoff.
            this.unreachable = false;
            this.attempt = 0;
            this.connect();
          }
        }
      } catch (err) {
        if (err instanceof ApiError && (err.isAuth || err.status === 404)) {
          this.stop();
          this.onState(err.isAuth ? 'offline' : 'gone');
        }
      }
    };
    this.pollTimer = setInterval(tick, POLL_MS);
    tick();
  }

  stopPolling() {
    clearInterval(this.pollTimer);
    this.pollTimer = null;
  }
}

// ---------------------------------------------------------------------------------------------
// Campaign view
// ---------------------------------------------------------------------------------------------

export class CampaignView {
  /**
   * @param {object} app  {api, config, openLead(id), onCampaign(campaign)}
   */
  constructor(app) {
    this.app = app;
    this.id = null;
    this.campaign = null;
    this.signature = '';
    this.feed = null;
    this.query = { state: '', q: '', sort: 'commercial_score', limit: PAGE_SIZE, offset: 0 };
    this.leads = { total: 0, items: [] };
    this.selected = new Map();
    this.leadsCtrl = null;
    this.leadsTimer = null;
    this.lastLeadsLoad = 0;
    this.tab = 'leads';
    this.outreach = new OutreachPanel(app, this);
    this.calls = new CallList(app, this);
    this.wire();
  }

  get api() {
    return this.app.api;
  }

  wire() {
    const stateSelect = byId('leads-state');
    for (const s of LEAD_STATES) stateSelect.append(h('option', { value: s, text: humanize(s) }));

    let searchTimer = null;
    byId('leads-q').addEventListener('input', (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => this.setQuery({ q: e.target.value.trim() }), 300);
    });
    byId('leads-filters').addEventListener('submit', (e) => {
      e.preventDefault();
      this.setQuery({ q: byId('leads-q').value.trim() });
    });
    stateSelect.addEventListener('change', (e) => this.setQuery({ state: e.target.value }));
    byId('leads-sort').addEventListener('change', (e) => this.setQuery({ sort: e.target.value }));
    byId('leads-prev').addEventListener('click', () => this.page(-1));
    byId('leads-next').addEventListener('click', () => this.page(1));
    byId('leads-select-all').addEventListener('change', (e) => this.selectPage(e.target.checked));
    byId('leads-selection-clear').addEventListener('click', () => this.clearSelection());
    byId('leads-selection-pitch').addEventListener('click', () => {
      this.selectTab('outreach', true);
      this.outreach.useSelection();
    });
    byId('leads-body').addEventListener('click', (e) => {
      if (e.target.closest('a, button, input, label')) return;
      const row = e.target.closest('tr[data-lead-id]');
      if (row) this.app.openLead(row.dataset.leadId);
    });

    byId('cv-cancel').addEventListener('click', (e) => this.cancel(e.currentTarget));
    byId('cv-resume').addEventListener('click', (e) => this.resume(e.currentTarget));
    byId('cv-export-csv').addEventListener('click', (e) => this.exportAs('csv', e.currentTarget));
    byId('cv-export-json').addEventListener('click', (e) => this.exportAs('json', e.currentTarget));

    const tabs = ['leads', 'outreach', 'calls'];
    for (const name of tabs) {
      const tab = byId(`tab-${name}`);
      tab.addEventListener('click', () => this.selectTab(name, false));
      tab.addEventListener('keydown', (e) => {
        const i = tabs.indexOf(name);
        let next = null;
        if (e.key === 'ArrowRight') next = tabs[(i + 1) % tabs.length];
        else if (e.key === 'ArrowLeft') next = tabs[(i - 1 + tabs.length) % tabs.length];
        else if (e.key === 'Home') next = tabs[0];
        else if (e.key === 'End') next = tabs[tabs.length - 1];
        if (next) {
          e.preventDefault();
          this.selectTab(next, true);
        }
      });
    }
  }

  // ----- lifecycle -----------------------------------------------------------------------------

  async open(id) {
    if (this.id === id && this.campaign) return;
    this.close();
    this.id = id;
    this.campaign = null;
    this.signature = '';
    this.selected.clear();
    this.query = { ...this.query, state: '', q: '', offset: 0 };
    byId('leads-q').value = '';
    byId('leads-state').value = '';
    byId('leads-sort').value = this.query.sort;
    this.outreach.reset();
    this.calls.reset();
    byId('cv-title').textContent = 'Loading campaign…';
    clear(byId('leads-body'));
    this.renderSelection();
    try {
      const data = await this.api.campaign(id, this.leadsQuery());
      if (this.id !== id) return;
      const { leads, ...campaign } = data;
      this.leads = leads && Array.isArray(leads.items) ? leads : { total: 0, items: [] };
      this.lastLeadsLoad = Date.now();
      this.applyCampaign(campaign);
      this.renderLeads();
      byId('cv-title').focus({ preventScroll: false });
    } catch (err) {
      if (this.id !== id) return;
      byId('cv-title').textContent = 'Campaign unavailable';
      toast(err.message || 'Could not load the campaign.', 'danger');
      return;
    }
    this.selectTab(this.tab, false);
    this.feed = new LiveFeed(this.api, id, {
      onSnapshot: (c) => this.applyCampaign(c),
      onState: (s) => this.renderFeed(s),
    });
    this.feed.start();
  }

  close() {
    if (this.feed) this.feed.stop();
    this.feed = null;
    if (this.leadsCtrl) this.leadsCtrl.abort();
    clearTimeout(this.leadsTimer);
    this.id = null;
    this.campaign = null;
    this.outreach.reset();
    this.calls.reset();
  }

  /** Reload the campaign and whatever tab is open, e.g. after a pitch run or an action. */
  async refresh() {
    if (!this.id) return;
    try {
      const data = await this.api.campaign(this.id, { limit: 1 });
      delete data.leads;
      this.applyCampaign(data, true);
    } catch (err) {
      toast(err.message, 'danger');
    }
    this.loadLeads();
    if (this.tab === 'outreach') this.outreach.load();
    if (this.tab === 'calls') this.calls.load();
    if (this.feed && this.feed.stopped && this.campaign && !isTerminalStatus(this.campaign.status)) {
      this.feed.start();
    }
  }

  applyCampaign(campaign, force = false) {
    if (!campaign || campaign.id !== this.id) return;
    const previous = this.campaign;
    this.campaign = campaign;
    const signature = campaignSignature(campaign);
    const changed = signature !== this.signature;
    this.signature = signature;
    this.renderHeader();
    if (changed || force) {
      this.renderFunnel();
      this.renderStats();
      this.outreach.setCampaign(campaign);
      this.calls.setCampaign(campaign);
      this.app.onCampaign(campaign);
      if (previous) this.scheduleLeadsRefresh();
      const s = campaign.stages || {};
      announce(`${campaign.name}: ${humanize(campaign.status)}. Discovered ${num(s.discovered)}, `
        + `active and no site ${num(s.active_no_site)}, previews built ${num(s.preview_built)}, `
        + `pitched ${num(s.pitched)}.`, previous && previous.status !== campaign.status);
    }
  }

  // ----- header, funnel, stats -----------------------------------------------------------------

  renderHeader() {
    const c = this.campaign;
    byId('cv-title').textContent = c.name || 'Campaign';
    byId('cv-profession').textContent = c.profession_label || humanize(c.profession);
    byId('cv-region').textContent = c.region_label || c.region_query || '';
    clear(byId('cv-status')).append(pill(c.status));
    clear(byId('cv-dry')).append(c.dry_run
      ? h('span', { class: 'pill pill--neutral', title: 'Pitches from this campaign default to dry run' }, 'Dry run')
      : h('span', { class: 'pill pill--warn', title: 'This campaign may send live outreach' }, 'Live allowed'));
    const times = [];
    if (c.finished_at) times.push(`Finished ${relativeTime(c.finished_at)}`);
    else if (c.started_at) times.push(`Started ${relativeTime(c.started_at)}`);
    else if (c.created_at) times.push(`Created ${relativeTime(c.created_at)}`);
    const timesEl = byId('cv-times');
    timesEl.textContent = times.join(' · ');
    timesEl.title = [
      c.created_at && `Created ${formatDateTime(c.created_at)}`,
      c.started_at && `Started ${formatDateTime(c.started_at)}`,
      c.finished_at && `Finished ${formatDateTime(c.finished_at)}`,
    ].filter(Boolean).join('\n');
    // A finished campaign can still be cancelled: that stops its approved messages and its call list.
    byId('cv-cancel').hidden = !['CREATED', 'RUNNING', 'COMPLETED', 'FAILED'].includes(c.status);
    byId('cv-resume').hidden = !['FAILED', 'CANCELLED'].includes(c.status);
    const error = byId('cv-error');
    error.hidden = !c.error;
    clear(error);
    if (c.error) error.append(icon('alert'), h('div', null, h('p', { class: 'alert__title', text: 'The campaign stopped with an error' }), h('p', { text: c.error })));
  }

  renderFeed(state) {
    const el = clear(byId('cv-feed'));
    const labels = {
      connecting: ['Connecting…', 'pending'],
      live: ['Live', 'live'],
      polling: ['Reconnecting · refreshing every 3 s', 'pending'],
      final: ['Up to date', 'idle'],
      offline: ['Not connected', 'off'],
      gone: ['Campaign no longer exists', 'off'],
    };
    const [text, tone] = labels[state] || labels.final;
    el.className = `feed feed--${tone}`;
    el.append(h('span', { class: 'feed__dot', 'aria-hidden': 'true' }), h('span', { text }));
  }

  renderFunnel() {
    const c = this.campaign;
    const stages = c.stages || {};
    const funnel = c.funnel || {};
    const base = num(stages.discovered);
    const values = FUNNEL.map((step) => num(step.cumulative ? stages[step.key] : funnel[step.key]));
    let furthest = -1;
    values.forEach((v, i) => { if (v > 0) furthest = i; });
    const running = c.status === 'RUNNING' || c.status === 'CREATED';
    const notes = {
      discovered: `${formatCount(num(funnel.discovered) + num(funnel.verifying))} awaiting verification`,
      active_no_site: `${formatCount(funnel.active_no_site)} waiting for a preview`,
      preview_built: `${formatCount(num(funnel.preview_built) + num(funnel.enriched) + num(funnel.outreach_queued))} ready to pitch`,
      pitched: `${formatCount(funnel.pitched)} awaiting a reply`,
      replied: 'in conversation now',
      closed: 'won',
    };
    const list = clear(byId('cv-funnel'));
    FUNNEL.forEach((step, i) => {
      const value = values[i];
      const pct = i === 0 ? (value > 0 ? 100 : 0) : percent(value, base);
      const classes = ['funnel__step'];
      if (value > 0) classes.push('funnel__step--done');
      if (running && i === Math.max(furthest, 0)) classes.push('funnel__step--active');
      list.append(h('li', { class: classes },
        h('span', { class: 'funnel__index', 'aria-hidden': 'true', text: String(i + 1) }),
        h('span', { class: 'funnel__label', text: step.label }),
        h('span', { class: 'funnel__value', text: formatCount(value) }),
        h('span', { class: 'funnel__bar', 'aria-hidden': 'true' },
          h('span', { class: 'funnel__fill', vars: { '--pct': `${pct}%` } })),
        h('span', { class: 'funnel__note' }, i > 0 && base ? `${pct}% · ` : '', notes[step.key])));
    });
  }

  renderStats() {
    const c = this.campaign;
    const funnel = c.funnel || {};

    const nowList = h('ul', { class: 'state-list' });
    for (const [state, key] of NOW_ROWS) {
      const count = num(funnel[key]);
      nowList.append(h('li', null, h('button', {
        class: `state-list__item${count ? '' : ' state-list__item--zero'}`,
        type: 'button',
        title: `Show ${humanize(state).toLowerCase()} leads`,
        onclick: () => this.filterState(state),
      }, h('span', { class: `dot dot--${state.toLowerCase()}`, 'aria-hidden': 'true' }),
      h('span', { class: 'state-list__label', text: humanize(state) }),
      h('span', { class: 'state-list__count', text: formatCount(count) }))));
    }
    clear(byId('cv-now')).append(nowList);

    const reasons = Object.entries(c.disqualified_by_reason || {}).filter(([, n]) => num(n) > 0)
      .sort((a, b) => num(b[1]) - num(a[1]));
    const total = reasons.reduce((sum, [, n]) => sum + num(n), 0);
    byId('cv-dq-total').textContent = total ? formatCount(total) : '';
    const dq = clear(byId('cv-dq'));
    if (!reasons.length) dq.append(h('p', { class: 'muted', text: 'No leads disqualified yet.' }));
    else {
      const max = num(reasons[0][1]);
      const bars = h('ul', { class: 'bars' });
      for (const [reason, n] of reasons) {
        bars.append(h('li', { class: 'bars__row', title: reason },
          h('span', { class: 'bars__label', text: humanize(reason) }),
          h('span', { class: 'bars__value', text: formatCount(n) }),
          h('span', { class: 'bars__track', 'aria-hidden': 'true' },
            h('span', { class: 'bars__fill', vars: { '--pct': `${percent(n, max)}%` } }))));
      }
      dq.append(bars);
    }

    const sources = clear(byId('cv-sources'));
    const entries = Object.entries(c.sources || {});
    if (!entries.length) {
      sources.append(h('p', { class: 'muted', text: c.sources ? 'No sources ran.' : 'Source results appear when discovery finishes.' }));
    } else {
      const tone = { ok: 'ok', partial: 'warn', error: 'danger', disabled: 'muted', excluded: 'muted' };
      const table = h('table', { class: 'mini-table' },
        h('caption', { class: 'sr-only', text: 'Discovery sources' }),
        h('thead', null, h('tr', null, h('th', { scope: 'col', text: 'Source' }), h('th', { scope: 'col', text: 'Status' }),
          h('th', { scope: 'col', class: 'num', text: 'Found' }), h('th', { scope: 'col', class: 'num', text: 'Requests' }),
          h('th', { scope: 'col', class: 'num', text: 'Cost' }))));
      const body = h('tbody');
      for (const [name, s] of entries) {
        const info = s && typeof s === 'object' ? s : {};
        body.append(h('tr', null, h('th', { scope: 'row', text: humanize(name) }),
          h('td', null, pill(info.status, humanize(info.status || 'unknown'), tone[info.status] || 'neutral')),
          h('td', { class: 'num', text: formatCount(info.found) }),
          h('td', { class: 'num', text: formatCount(info.requests) }),
          h('td', { class: 'num', text: formatUSD(info.cost_usd) })));
      }
      table.append(body);
      sources.append(h('div', { class: 'mini-table-wrap' }, table));
    }

    const m = c.messages || {};
    const tiles = [
      ['Queued', m.queued], ['Approved', m.approved], ['Dry-run sent', m.sent_dry_run], ['Sent', m.sent],
      ['Failed', m.failed], ['Blocked', m.blocked], ['Call tasks', m.call_tasks],
    ];
    const grid = h('dl', { class: 'tiles' });
    for (const [label, value] of tiles) {
      grid.append(h('div', { class: `tile${num(value) ? '' : ' tile--zero'}` }, h('dt', { text: label }),
        h('dd', { text: formatCount(num(value)) })));
    }
    clear(byId('cv-messages')).append(grid,
      h('p', { class: 'spend' }, h('span', { class: 'spend__label', text: 'Provider spend' }),
        h('span', { class: 'spend__value', text: formatUSD(num(c.cost_usd)) })));

    byId('tab-calls-count').textContent = num(m.call_tasks) ? formatCount(m.call_tasks) : '';
    const pending = num(m.queued) + num(m.approved);
    byId('tab-outreach-count').textContent = pending ? formatCount(pending) : '';
  }

  // ----- tabs ----------------------------------------------------------------------------------

  selectTab(name, focus) {
    this.tab = name;
    for (const other of ['leads', 'outreach', 'calls']) {
      const tab = byId(`tab-${other}`);
      const active = other === name;
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      byId(`panel-${other}`).hidden = !active;
    }
    if (focus) byId(`tab-${name}`).focus();
    if (!this.id) return;
    if (name === 'outreach') this.outreach.load();
    if (name === 'calls') this.calls.load();
  }

  filterState(state) {
    byId('leads-state').value = state;
    this.selectTab('leads', false);
    this.setQuery({ state });
    byId('panel-leads').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  // ----- leads ---------------------------------------------------------------------------------

  leadsQuery() {
    const { state, q, sort, limit, offset } = this.query;
    return { state, q, sort, limit, offset };
  }

  setQuery(patch) {
    this.query = { ...this.query, ...patch, offset: 'offset' in patch ? patch.offset : 0 };
    this.loadLeads();
  }

  page(direction) {
    const offset = Math.max(0, this.query.offset + direction * this.query.limit);
    if (offset >= this.leads.total && direction > 0) return;
    this.setQuery({ offset });
    byId('panel-leads').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  scheduleLeadsRefresh() {
    if (this.leadsTimer) return;
    const wait = Math.max(0, LEADS_REFRESH_MS - (Date.now() - this.lastLeadsLoad));
    this.leadsTimer = setTimeout(() => {
      this.leadsTimer = null;
      this.loadLeads();
      if (this.tab === 'outreach') this.outreach.load();
      if (this.tab === 'calls') this.calls.load();
    }, wait);
  }

  async loadLeads() {
    if (!this.id) return;
    if (this.leadsCtrl) this.leadsCtrl.abort();
    const ctrl = new AbortController();
    this.leadsCtrl = ctrl;
    const table = byId('leads-body').closest('table');
    table.setAttribute('aria-busy', 'true');
    this.lastLeadsLoad = Date.now();
    try {
      const data = await this.api.leads(this.id, this.leadsQuery(), ctrl.signal);
      if (ctrl.signal.aborted) return;
      this.leads = data && Array.isArray(data.items) ? data : { total: 0, items: [] };
      this.renderLeads();
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      toast(err.message || 'Could not load leads.', 'danger');
    } finally {
      if (this.leadsCtrl === ctrl) {
        this.leadsCtrl = null;
        table.removeAttribute('aria-busy');
      }
    }
  }

  renderLeads() {
    const body = clear(byId('leads-body'));
    const { items, total } = this.leads;
    const { offset, limit } = this.query;
    byId('tab-leads-count').textContent = total ? formatCount(total) : '';
    if (!items.length) {
      const filtered = this.query.state || this.query.q;
      const running = this.campaign && !isTerminalStatus(this.campaign.status);
      const text = filtered ? 'No leads match these filters.'
        : running ? 'Leads appear here as discovery finds them.' : 'This campaign has no leads.';
      body.append(h('tr', { class: 'table__empty' }, h('td', { colspan: '8' }, emptyState(text, ''))));
    }
    for (const lead of items) {
      const checkbox = h('input', {
        type: 'checkbox',
        'aria-label': `Select ${lead.name}`,
        checked: this.selected.has(lead.id),
        onchange: (e) => this.toggleSelect(lead, e.target.checked),
      });
      const phone = lead.phone ? (telHref(lead.phone)
        ? h('a', { class: 'link link--plain', href: telHref(lead.phone), text: lead.phone }) : lead.phone) : '–';
      const place = [lead.city, lead.region].filter(Boolean).join(', ');
      body.append(h('tr', { dataset: { leadId: lead.id }, class: this.selected.has(lead.id) ? 'is-selected' : null },
        h('td', { class: 'col-select' }, checkbox),
        h('td', { class: 'col-name', 'data-label': 'Business' },
          h('button', { class: 'linklike', type: 'button', onclick: () => this.app.openLead(lead.id) }, lead.name),
          (place || lead.reason_code)
            ? h('span', { class: 'cell-sub', text: [place, lead.reason_code ? plain(humanize(lead.reason_code)) : ''].filter(Boolean).join(' · ') })
            : null),
        h('td', { 'data-label': 'Phone' }, phone),
        h('td', { class: 'col-extra', 'data-label': 'Website', title: lead.listed_website || null }, pill(lead.website_status)),
        h('td', { class: 'num col-extra', 'data-label': 'Confidence' }, scoreBar(lead.confidence_score, 'Confidence')),
        h('td', { class: 'num col-extra', 'data-label': 'Commercial' }, scoreBar(lead.commercial_score, 'Commercial score')),
        h('td', { 'data-label': 'Stage' }, pill(lead.state)),
        h('td', { 'data-label': 'Preview' }, lead.preview_url ? extLink(lead.preview_url, 'Open') : h('span', { class: 'muted', text: '–' }))));
    }
    const from = total ? offset + 1 : 0;
    const to = Math.min(offset + items.length, total);
    byId('leads-summary').textContent = total
      ? `Showing ${formatCount(from)}–${formatCount(to)} of ${formatCount(total)} leads` : '';
    byId('leads-prev').disabled = offset <= 0;
    byId('leads-next').disabled = offset + limit >= total;
    this.syncSelectAll();
  }

  // ----- selection -----------------------------------------------------------------------------

  toggleSelect(lead, on) {
    if (on) this.selected.set(lead.id, lead.name);
    else this.selected.delete(lead.id);
    const row = byId('leads-body').querySelector(`tr[data-lead-id="${lead.id}"]`);
    if (row) row.classList.toggle('is-selected', on);
    this.renderSelection();
  }

  selectPage(on) {
    for (const lead of this.leads.items) {
      if (on) this.selected.set(lead.id, lead.name);
      else this.selected.delete(lead.id);
    }
    this.renderLeads();
    this.renderSelection();
  }

  clearSelection() {
    this.selected.clear();
    this.renderLeads();
    this.renderSelection();
  }

  syncSelectAll() {
    const all = byId('leads-select-all');
    const items = this.leads.items;
    const picked = items.filter((l) => this.selected.has(l.id)).length;
    all.checked = items.length > 0 && picked === items.length;
    all.indeterminate = picked > 0 && picked < items.length;
    all.disabled = items.length === 0;
  }

  renderSelection() {
    const n = this.selected.size;
    byId('leads-selection').hidden = n === 0;
    byId('leads-selection-text').textContent = `${formatCount(n)} lead${n === 1 ? '' : 's'} selected`;
    this.syncSelectAll();
    this.outreach.setSelection(n);
  }

  // ----- actions -------------------------------------------------------------------------------

  async cancel(button) {
    const ok = await confirmDialog({
      title: 'Cancel this campaign?',
      body: 'Discovery, verification and preview building stop, and so does this campaign’s outreach: approved messages are not sent and call outcomes are refused. Leads found so far are kept, and you can resume later.',
      confirmLabel: 'Cancel campaign',
      tone: 'danger',
    });
    if (!ok) return;
    const result = await withBusy(button, async () => {
      try {
        return await this.api.cancel(this.id);
      } catch (err) {
        toast(err.message, 'danger');
        return null;
      }
    });
    if (result) {
      this.applyCampaign(result, true);
      toast('Campaign cancelled.', 'ok');
    }
  }

  async resume(button) {
    const result = await withBusy(button, async () => {
      try {
        return await this.api.resume(this.id);
      } catch (err) {
        toast(err.message, 'danger');
        return null;
      }
    });
    if (result) {
      this.applyCampaign(result, true);
      toast('Campaign resumed.', 'ok');
      if (this.feed) this.feed.stop();
      this.feed = new LiveFeed(this.api, this.id, {
        onSnapshot: (c) => this.applyCampaign(c),
        onState: (s) => this.renderFeed(s),
      });
      this.feed.start();
    }
  }

  async exportAs(format, button) {
    const campaign = this.campaign;
    if (!campaign) return;
    await withBusy(button, async () => {
      try {
        const blob = await this.api.exportBlob(campaign.id, format);
        downloadBlob(blob, exportFilename(campaign, format));
        toast(`Exported ${format.toUpperCase()}.`, 'ok', 3000);
      } catch (err) {
        toast(err.message || 'Export failed.', 'danger');
      }
    });
  }
}

/**
 * Save a Blob under a file name. The object URL is created here from data already downloaded,
 * so it is the one href in the UI that is not an http(s) URL.
 */
export function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.rel = 'noopener';
  a.hidden = true;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}
