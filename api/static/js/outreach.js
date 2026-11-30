// Outreach: the campaign's pitch panel and approval queue, the message log and the manual call
// list (used both inside one campaign and on the Outreach page across all campaigns).

import { ApiError } from './api.js';
import {
  callTaskStatus, emailKindLabel, formatCount, formatDateTime, friendlyBlockers, humanize, isId, isNoAnswerNote, pitchApproveLabel,
  relativeTime, telHref, welcomeApprovalNote,
} from './helpers.js';
import { append, byId, clear, confirmDialog, emptyState, errorState, h, icon, pill, skeleton, toast, withBusy } from './dom.js';

const MESSAGES_PAGE = 25;
const CALLS_PAGE = 20;
const APPROVE_CHUNK = 500;
const DELIVERY_UNKNOWN = 'delivery unknown';

function num(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
}

const CHANNEL_ICON = { email: 'mail', sms: 'send', call: 'phone' };

function channelTag(channel) {
  return h('span', { class: 'channel' }, icon(CHANNEL_ICON[channel] || 'mail'), humanize(channel));
}

function isDeliveryUnknown(message) {
  return message.status === 'FAILED' && typeof message.error === 'string'
    && message.error.toLowerCase().startsWith(DELIVERY_UNKNOWN);
}

function pagerState(prefix, total, offset, limit, count, noun) {
  const from = total ? offset + 1 : 0;
  const to = Math.min(offset + count, total);
  byId(`${prefix}-summary`).textContent = total
    ? `Showing ${formatCount(from)}–${formatCount(to)} of ${formatCount(total)} ${noun}` : '';
  byId(`${prefix}-prev`).disabled = offset <= 0;
  byId(`${prefix}-next`).disabled = offset + limit >= total;
}

/** Approve message ids in chunks; resolves the number approved (0 after an error, which is shown). */
export async function approveIds(api, ids) {
  let approved = 0;
  try {
    for (let i = 0; i < ids.length; i += APPROVE_CHUNK) {
      const r = await api.approve(ids.slice(i, i + APPROVE_CHUNK));
      approved += num(r && r.approved);
    }
    toast(`Approved ${formatCount(approved)} message${approved === 1 ? '' : 's'}.`, 'ok');
  } catch (err) {
    toast(err.message, 'danger');
  }
  return approved;
}

/** Settle a "delivery unknown" send as delivered or not, after a confirmation. Resolves true when recorded. */
export async function resolveDelivery(api, messageId, outcome, button) {
  const delivered = outcome === 'delivered';
  const ok = await confirmDialog({
    title: delivered ? 'Mark as delivered?' : 'Mark as not delivered?',
    body: 'The email provider did not confirm this send. Check the provider’s logs before recording the outcome.',
    confirmLabel: delivered ? 'Mark delivered' : 'Mark not delivered',
  });
  if (!ok) return false;
  return withBusy(button, async () => {
    try {
      await api.resolve(messageId, outcome);
      toast('Delivery outcome recorded.', 'ok');
      return true;
    } catch (err) {
      toast(err.message, 'danger');
      return false;
    }
  });
}

// ---------------------------------------------------------------------------------------------
// Message log: a filtered, paginated list of messages with approve and resolve actions
// ---------------------------------------------------------------------------------------------

export class MessageLog {
  /**
   * @param {object} app
   * @param {{prefix: string, fetch: (query: object, signal: AbortSignal) => Promise<object>,
   *          onChange?: () => void, showCampaign?: boolean, emptyText?: string}} options
   */
  constructor(app, { prefix, fetch, onChange = null, showCampaign = false, emptyText = '' }) {
    this.app = app;
    this.prefix = prefix;
    this.fetchPage = fetch;
    this.onChange = onChange;
    this.showCampaign = showCampaign;
    this.emptyText = emptyText || 'Run a pitch to generate outreach for leads with a preview and a contact.';
    this.query = { status: '', channel: '', limit: MESSAGES_PAGE, offset: 0 };
    this.messages = { total: 0, items: [] };
    this.selected = new Set();
    this.ctrl = null;
    this.loaded = false;
    byId(`${prefix}-prev`).addEventListener('click', () => this.page(-1));
    byId(`${prefix}-next`).addEventListener('click', () => this.page(1));
    byId(`${prefix}-selection-clear`).addEventListener('click', () => {
      this.selected.clear();
      this.render();
    });
    byId(`${prefix}-approve-selected`).addEventListener('click', (e) => this.approveSelected(e.currentTarget));
  }

  get api() {
    return this.app.api;
  }

  reset() {
    if (this.ctrl) this.ctrl.abort();
    this.query = { ...this.query, offset: 0 };
    this.messages = { total: 0, items: [] };
    this.selected.clear();
    this.loaded = false;
    clear(byId(`${this.prefix}-list`));
  }

  setQuery(patch) {
    this.query = { ...this.query, ...patch, offset: 0 };
    this.selected.clear();
    this.load();
  }

  page(direction) {
    const offset = Math.max(0, this.query.offset + direction * this.query.limit);
    if (direction > 0 && offset >= this.messages.total) return;
    this.query = { ...this.query, offset };
    this.load();
  }

  async load({ quiet = false } = {}) {
    if (this.ctrl) this.ctrl.abort();
    const ctrl = new AbortController();
    this.ctrl = ctrl;
    const list = byId(`${this.prefix}-list`);
    list.setAttribute('aria-busy', 'true');
    if (!this.loaded && !quiet) clear(list).append(skeleton('rows', 4));
    try {
      const data = await this.fetchPage(this.query, ctrl.signal);
      if (ctrl.signal.aborted) return;
      this.messages = data && Array.isArray(data.items) ? data : { total: 0, items: [] };
      this.loaded = true;
      this.render();
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (quiet && this.loaded) return;
      clear(list).append(errorState(err, () => this.load(), { what: 'the message list' }));
    } finally {
      if (this.ctrl === ctrl) {
        this.ctrl = null;
        list.removeAttribute('aria-busy');
      }
    }
  }

  render() {
    const list = clear(byId(`${this.prefix}-list`));
    const { items, total } = this.messages;
    if (!items.length) {
      list.append(emptyState(this.query.status || this.query.channel || this.query.campaign_id ? 'No messages match these filters.'
        : 'No messages yet.', this.emptyText));
    }
    for (const m of items) list.append(this.messageCard(m));
    pagerState(this.prefix, total, this.query.offset, this.query.limit, items.length, 'messages');
    const n = this.selected.size;
    byId(`${this.prefix}-selection`).hidden = n === 0;
    byId(`${this.prefix}-selection-text`).textContent = `${formatCount(n)} message${n === 1 ? '' : 's'} selected`;
  }

  messageCard(m) {
    const approvable = m.status === 'QUEUED' && m.channel !== 'call';
    const actions = [];
    if (approvable) {
      actions.push(h('label', { class: 'check check--sm' }, h('input', {
        type: 'checkbox',
        checked: this.selected.has(m.id),
        'aria-label': `Select message to ${m.lead_name || 'lead'}`,
        onchange: (e) => {
          if (e.target.checked) this.selected.add(m.id);
          else this.selected.delete(m.id);
          this.render();
        },
      }), h('span', { text: 'Select' })));
      actions.push(h('button', { class: 'btn btn--sm', type: 'button', onclick: (e) => this.approve([m.id], e.currentTarget) },
        icon('check'), 'Approve'));
    }
    if (isDeliveryUnknown(m)) {
      actions.push(h('button', { class: 'btn btn--sm', type: 'button', onclick: (e) => this.resolve(m, 'delivered', e.currentTarget) },
        'Mark delivered'));
      actions.push(h('button', { class: 'btn btn--sm btn--ghost', type: 'button', onclick: (e) => this.resolve(m, 'not_delivered', e.currentTarget) },
        'Mark not delivered'));
    }
    const call = m.channel === 'call';
    const calls = call ? callTaskStatus(m) : null;
    const when = m.sent_at ? `${call ? 'Called' : 'Sent'} ${relativeTime(m.sent_at)}`
      : calls && calls.retryAt ? `Call again after ${formatDateTime(calls.retryAt)}`
        : m.scheduled_at ? `${call ? 'Due' : 'Scheduled'} ${formatDateTime(m.scheduled_at)}`
          : `Created ${relativeTime(m.created_at)}`;
    // The after-sale welcome email goes to a paying customer: never label it like a cold pitch.
    const kind = call ? null : emailKindLabel(m);
    const meta = call
      ? (m.status === 'QUEUED' ? `Attempt ${formatCount(calls.attempt)}` : 'Manual call')
      : kind.text;
    const campaignLink = this.showCampaign && isId(m.campaign_id)
      ? h('a', { class: 'message__campaign', href: `#/campaigns/${m.campaign_id}` }, m.campaign_name || 'Campaign') : null;
    return h('article', { class: ['message', kind && kind.customer && 'message--customer'] },
      h('header', { class: 'message__head' },
        channelTag(m.channel),
        h('button', { class: 'linklike message__lead', type: 'button', onclick: () => this.app.openLead(m.lead_id) },
          m.lead_name || 'Lead'),
        kind && kind.customer ? h('span', { class: 'pill pill--ok-strong', text: 'New customer' }) : null,
        pill(m.status, m.status === 'QUEUED' && !call ? 'Waiting for approval' : undefined),
        m.dry_run ? h('span', { class: 'pill pill--neutral', text: 'Dry run' }) : null,
        h('span', { class: 'message__meta muted', title: m.variant ? `Version: ${m.variant}` : null }, meta)),
      campaignLink,
      h('p', { class: 'message__to' }, h('span', { class: 'muted', text: 'To ' }), m.to_address || '–',
        h('span', { class: 'muted', title: formatDateTime(m.sent_at || m.scheduled_at || m.created_at) }, ` · ${when}`),
        m.provider ? h('span', { class: 'muted', text: ` · via ${m.provider}` }) : null),
      m.subject ? h('p', { class: 'message__subject', text: m.subject }) : null,
      h('details', { class: 'message__body' }, h('summary', { text: m.channel === 'call' ? 'Call script' : 'Message text' }),
        h('pre', { class: 'prose-pre', text: m.body || '' })),
      m.error ? h('p', { class: 'message__error' }, icon('alert'), m.error) : null,
      actions.length ? h('div', { class: 'message__actions' }, actions) : null);
  }

  async approveSelected(button) {
    const ids = [...this.selected];
    if (!ids.length) return;
    await this.approve(ids, button);
    this.selected.clear();
  }

  async approve(ids, button) {
    await withBusy(button, () => approveIds(this.api, ids));
    this.changed();
  }

  async resolve(message, outcome, button) {
    const done = await resolveDelivery(this.api, message.id, outcome, button);
    if (done) this.changed();
  }

  changed() {
    if (this.onChange) this.onChange();
    else this.load({ quiet: true });
    this.app.refreshAttention();
  }
}

// ---------------------------------------------------------------------------------------------
// Pitch panel (one campaign)
// ---------------------------------------------------------------------------------------------

export class OutreachPanel {
  constructor(app, view) {
    this.app = app;
    this.view = view;
    this.campaign = null;
    this.log = new MessageLog(app, {
      prefix: 'messages',
      fetch: (query, signal) => this.api.messages(this.campaign.id, query, signal),
      onChange: () => this.view.refresh(),
    });
    this.wire();
  }

  get api() {
    return this.app.api;
  }

  wire() {
    byId('pitch-form').addEventListener('submit', (e) => {
      e.preventDefault();
      this.runPitch();
    });
    byId('pitch-live').addEventListener('change', (e) => {
      if (e.target.checked) this.confirmLive();
    });
    byId('pitch-dry').addEventListener('change', () => this.renderMode());
    for (const radio of document.querySelectorAll('input[name="pitch-scope"]')) {
      radio.addEventListener('change', () => this.renderMode());
    }
    byId('pitch-approve').addEventListener('change', () => this.renderMode());
    byId('approve-queued').addEventListener('click', (e) => this.approveAllQueued(e.currentTarget));
    byId('messages-status').addEventListener('change', (e) => this.log.setQuery({ status: e.target.value }));
    byId('messages-channel').addEventListener('change', (e) => this.log.setQuery({ channel: e.target.value }));
    byId('messages-filters').addEventListener('submit', (e) => e.preventDefault());
  }

  reset() {
    this.campaign = null;
    this.log.reset();
    byId('pitch-dry').checked = true;
    byId('pitch-approve').checked = false;
    const all = document.querySelector('input[name="pitch-scope"][value="all"]');
    if (all) all.checked = true;
    clear(byId('pitch-result'));
    this.renderMode();
  }

  load() {
    if (this.campaign) this.log.load({ quiet: this.log.loaded });
  }

  get mode() {
    return byId('pitch-live').checked ? 'live' : 'dry_run';
  }

  get scopeSelected() {
    const el = byId('pitch-scope-selected');
    return el.checked && !el.disabled;
  }

  setCampaign(campaign) {
    this.campaign = campaign;
    const m = campaign.messages || {};
    const queued = num(m.queued);
    const approved = num(m.approved);
    const summary = clear(byId('approval-summary'));
    summary.append(h('strong', { text: formatCount(queued) }), ' waiting for approval · ',
      h('strong', { text: formatCount(approved) }), ' approved and waiting to send');
    this.renderMode();
  }

  setSelection(count) {
    const radio = byId('pitch-scope-selected');
    radio.disabled = count === 0;
    if (count === 0 && radio.checked) {
      radio.checked = false;
      document.querySelector('input[name="pitch-scope"][value="all"]').checked = true;
    }
    byId('pitch-scope-selected-label').textContent = count
      ? `Only the ${formatCount(count)} selected lead${count === 1 ? '' : 's'}`
      : 'Only selected leads (select leads in the Leads tab)';
    this.renderMode();
  }

  useSelection() {
    const radio = byId('pitch-scope-selected');
    if (!radio.disabled) radio.checked = true;
    this.renderMode();
    byId('pitch-title').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  /** Upper bound of real messages a live run could send now. */
  liveEstimate(approve = byId('pitch-approve').checked) {
    const c = this.campaign || {};
    const m = c.messages || {};
    const funnel = c.funnel || {};
    const ready = this.scopeSelected ? this.view.selected.size : num(funnel.enriched);
    return num(m.approved) + (approve ? num(m.queued) + ready : 0);
  }

  renderMode() {
    const config = this.app.config || {};
    const liveReady = Boolean(config.live_ready);
    const live = byId('pitch-live');
    live.disabled = !liveReady;
    if (!liveReady && live.checked) byId('pitch-dry').checked = true;
    const blockers = Array.isArray(config.live_blockers) ? config.live_blockers : [];
    byId('pitch-blockers').hidden = liveReady;
    const list = clear(byId('pitch-blockers-list'));
    const plain = friendlyBlockers(blockers);
    for (const b of plain.length ? plain : [{ text: 'Live sending is turned off (dry run is on).', original: '' }]) {
      list.append(h('li', { text: b.text, title: b.original || null }));
    }
    const isLive = this.mode === 'live';
    byId('pitch-mode-help').textContent = isLive
      ? 'Live: approved messages are really sent, within the send window and daily caps, with your business details and an unsubscribe link.'
      : 'Dry run: messages are written and logged, nothing is sent and no provider is contacted.';
    const requireApproval = config.require_approval !== false;
    const queued = num(((this.campaign || {}).messages || {}).queued);
    byId('pitch-approve-label').textContent = pitchApproveLabel({
      queued, selectedLeads: this.scopeSelected ? this.view.selected.size : 0,
    });
    byId('pitch-approve-help').textContent = requireApproval
      ? 'Without this, new messages wait in the approval queue for your review. With it, messages queued '
        + 'earlier (previous runs and follow-ups) are approved as well, so review them in Messages first.'
      : 'Approval is turned off, so every queued email and SMS message in scope is approved by each run.';
    const run = byId('pitch-run');
    run.classList.toggle('btn--danger', isLive);
    run.classList.toggle('btn--primary', !isLive);
    byId('pitch-run-label').textContent = isLive ? 'Run live pitch' : 'Run dry-run pitch';
    byId('pitch-form').classList.toggle('is-live', isLive);
  }

  async confirmLive() {
    const n = this.liveEstimate();
    const ok = await confirmDialog({
      title: 'Switch to live outreach?',
      body: [
        `Live mode sends real messages to businesses. Right now up to ${formatCount(n)} message${n === 1 ? '' : 's'} could be sent by a pitch run.`,
        'Sends still respect suppression, the send window, the daily caps and per-batch approval.',
      ],
      confirmLabel: 'Use live mode',
      tone: 'danger',
    });
    if (!ok) byId('pitch-dry').checked = true;
    this.renderMode();
  }

  async runPitch() {
    if (!this.campaign) return;
    const mode = this.mode;
    const approve = byId('pitch-approve').checked;
    const body = { mode, approve };
    if (this.scopeSelected) body.lead_ids = [...this.view.selected.keys()];
    if (mode === 'live') {
      const n = this.liveEstimate(approve);
      const ok = await confirmDialog({
        title: `Send up to ${formatCount(n)} real message${n === 1 ? '' : 's'}?`,
        body: [
          `This live run ${approve ? 'approves every queued email and SMS message (including ones queued earlier) and ' : ''}sends outreach for ${body.lead_ids ? `${formatCount(body.lead_ids.length)} selected leads` : 'every eligible lead'} in “${this.campaign.name}”.`,
          'Messages that are not approved stay queued. Sent messages cannot be recalled.',
        ],
        confirmLabel: `Send ${formatCount(n)} live`,
        tone: 'danger',
      });
      if (!ok) return;
    }
    const resultEl = clear(byId('pitch-result'));
    await withBusy(byId('pitch-run'), async () => {
      try {
        const result = await this.api.pitch(this.campaign.id, body);
        this.renderResult(result);
        toast(mode === 'live' ? 'Live pitch run finished.' : 'Dry-run pitch finished.', 'ok');
      } catch (err) {
        const blockers = err instanceof ApiError && err.body && Array.isArray(err.body.blockers) ? err.body.blockers : [];
        resultEl.append(h('div', { class: 'alert alert--danger', role: 'alert' }, icon('alert'),
          h('div', null, h('p', { class: 'alert__title', text: err.message || 'The pitch run failed.' }),
            blockers.length ? h('ul', { class: 'bullets' }, friendlyBlockers(blockers).map((b) => h('li', { text: b.text, title: b.original }))) : null)));
      }
    });
    this.view.refresh();
    this.app.refreshAttention();
  }

  renderResult(r) {
    const el = clear(byId('pitch-result'));
    if (!r || typeof r !== 'object') return;
    const tiles = [
      ['Queued', r.queued], ['Approved', r.approved], ['Sent', r.sent], ['Dry-run sent', r.sent_dry_run],
      ['Call tasks', r.call_tasks],
    ];
    const held = Object.entries(r.held || {}).filter(([, n]) => num(n) > 0).sort((a, b) => num(b[1]) - num(a[1]));
    append(el, h('p', { class: 'result__title' }, icon('check'),
      r.mode === 'live' ? 'Live pitch run complete' : 'Dry-run pitch complete (nothing was sent)'),
    h('dl', { class: 'tiles tiles--compact' }, tiles.map(([label, value]) => h('div', { class: `tile${num(value) ? '' : ' tile--zero'}` },
      h('dt', { text: label }), h('dd', { text: formatCount(num(value)) })))),
    held.length ? h('div', { class: 'held' }, h('p', { class: 'held__title', text: 'Held back' }),
      h('ul', { class: 'held__list' }, held.map(([reason, n]) => h('li', { title: reason },
        h('span', { text: humanize(reason) }), h('strong', { text: formatCount(n) }))))) : null);
  }

  // ----- approvals -----------------------------------------------------------------------------

  /** The campaign's queued email and SMS messages: {ids, welcome (how many are welcome emails to customers)}. */
  async queuedBatch() {
    const ids = [];
    const welcome = [];
    for (let offset = 0, pages = 0; pages < 50; pages += 1) {
      const data = await this.api.messages(this.campaign.id, { status: 'QUEUED', limit: 200, offset });
      const items = data && Array.isArray(data.items) ? data.items : [];
      for (const m of items) {
        if (m.channel === 'call') continue;
        ids.push(m.id);
        if (m.variant === 'welcome') welcome.push(m.id);
      }
      offset += items.length;
      if (!items.length || offset >= num(data.total)) break;
    }
    return { ids, welcome: welcome.length };
  }

  async approveAllQueued(button) {
    if (!this.campaign) return;
    let batch;
    try {
      batch = await withBusy(button, () => this.queuedBatch());
    } catch (err) {
      toast(err.message, 'danger');
      return;
    }
    const ids = batch ? batch.ids : [];
    if (!ids.length) {
      toast('There are no queued email or SMS messages to approve.', 'info');
      return;
    }
    const ok = await confirmDialog({
      title: `Approve ${formatCount(ids.length)} queued message${ids.length === 1 ? '' : 's'}?`,
      body: [this.app.config && this.app.config.live_ready
        ? 'Approved messages are sent by the next live pitch run or scheduled send.'
        : 'While dry run is on, approved messages are only logged, never sent.', welcomeApprovalNote(batch.welcome)].filter(Boolean),
      confirmLabel: 'Approve',
    });
    if (!ok) return;
    await this.log.approve(ids, button);
  }
}

// ---------------------------------------------------------------------------------------------
// Call list
// ---------------------------------------------------------------------------------------------

const OUTCOMES = [
  ['reached', 'Reached', 'btn'],
  ['interested', 'Interested', 'btn btn--ok'],
  ['not_interested', 'Not interested', 'btn'],
  ['no_answer', 'No answer', 'btn btn--ghost'],
  ['do_not_contact', 'Do not contact', 'btn btn--danger-ghost'],
];

export class CallList {
  /**
   * @param {object} app
   * @param {{prefix?: string, fetch?: (query: object, signal: AbortSignal) => Promise<object>,
   *          onChange?: () => void, showCampaign?: boolean}} options  Without fetch, the list
   *   shows the call tasks of the campaign set with setCampaign() (the campaign view).
   */
  constructor(app, view, { prefix = 'calls', fetch = null, onChange = null, showCampaign = false } = {}) {
    this.app = app;
    this.view = view;
    this.prefix = prefix;
    this.fetchPage = fetch;
    this.onChange = onChange;
    this.showCampaign = showCampaign;
    this.campaign = null;
    this.active = Boolean(fetch);
    this.offset = 0;
    this.data = { total: 0, items: [] };
    this.ctrl = null;
    this.loaded = false;
    byId(`${prefix}-show-done`).addEventListener('change', () => {
      this.offset = 0;
      this.load();
    });
    byId(`${prefix}-refresh`).addEventListener('click', () => this.load());
    byId(`${prefix}-prev`).addEventListener('click', () => this.page(-1));
    byId(`${prefix}-next`).addEventListener('click', () => this.page(1));
  }

  get api() {
    return this.app.api;
  }

  reset() {
    if (this.ctrl) this.ctrl.abort();
    this.campaign = null;
    this.offset = 0;
    this.loaded = false;
    this.data = { total: 0, items: [] };
    clear(byId(`${this.prefix}-list`));
  }

  setCampaign(campaign) {
    this.campaign = campaign;
  }

  page(direction) {
    const offset = Math.max(0, this.offset + direction * CALLS_PAGE);
    if (direction > 0 && offset >= this.data.total) return;
    this.offset = offset;
    this.load();
  }

  async load({ quiet = false, extra = {} } = {}) {
    if (!this.campaign && !this.active) return;
    if (this.ctrl) this.ctrl.abort();
    const ctrl = new AbortController();
    this.ctrl = ctrl;
    this.extra = { ...(this.extra || {}), ...extra };
    const showDone = byId(`${this.prefix}-show-done`).checked;
    const query = { ...this.extra, channel: 'call', status: showDone ? '' : 'QUEUED', limit: CALLS_PAGE, offset: this.offset };
    const list = byId(`${this.prefix}-list`);
    list.setAttribute('aria-busy', 'true');
    if (!this.loaded && !quiet) clear(list).append(skeleton('rows', 3));
    try {
      const data = this.fetchPage ? await this.fetchPage(query, ctrl.signal)
        : await this.api.messages(this.campaign.id, query, ctrl.signal);
      if (ctrl.signal.aborted) return;
      this.data = data && Array.isArray(data.items) ? data : { total: 0, items: [] };
      this.loaded = true;
      this.render();
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (quiet && this.loaded) return;
      clear(list).append(errorState(err, () => this.load(), { what: 'the call list' }));
    } finally {
      if (this.ctrl === ctrl) {
        this.ctrl = null;
        list.removeAttribute('aria-busy');
      }
    }
  }

  render() {
    const list = clear(byId(`${this.prefix}-list`));
    const { items, total } = this.data;
    if (!items.length) {
      list.append(emptyState(byId(`${this.prefix}-show-done`).checked ? 'No call tasks here.' : 'No calls to make right now.',
        'The pipeline adds a call task as soon as a lead with a preview and a phone number, but no usable email, is enriched.'));
    }
    for (const task of items) list.append(this.card(task));
    pagerState(this.prefix, total, this.offset, CALLS_PAGE, items.length, 'call tasks');
  }

  card(task) {
    const open = task.status === 'QUEUED';
    // A task from a dry-run pitch is a rehearsal: its script may carry operator placeholders and the API refuses
    // its outcomes. It is shown so the operator can read the script, but it offers no dial link or outcome buttons.
    const rehearsal = open && Boolean(task.dry_run);
    const href = rehearsal ? null : telHref(task.to_address);
    const noteId = `${this.prefix}-note-${task.id}`;
    const note = h('textarea', { id: noteId, class: 'input', rows: '2', maxlength: '1000',
      placeholder: 'What happened on the call (optional)' });
    const buttons = OUTCOMES.map(([outcome, label, cls]) => h('button', {
      class: `${cls} btn--sm`,
      type: 'button',
      onclick: (e) => this.record(task, outcome, note.value.trim(), e.currentTarget),
    }, label));
    // touch is always 1 for call tasks: the API counts unanswered attempts in the error text and
    // moves scheduled_at to the earliest time for the next try.
    const status = callTaskStatus(task);
    const tries = `${formatCount(status.noAnswers)} unanswered attempt${status.noAnswers === 1 ? '' : 's'}`;
    const progress = !open || !status.noAnswers ? null : status.retryAt
      ? h('p', { class: 'call__retry' }, icon('clock'), `${tries}. Call again after `,
        h('time', { datetime: status.retryAt, text: formatDateTime(status.retryAt) }),
        h('span', { class: 'muted', text: ` (${relativeTime(status.retryAt)})` }))
      : h('p', { class: 'call__retry call__retry--due' }, icon('clock'), `${tries}. Ready for another try now.`);
    const error = task.error && !(open && isNoAnswerNote(task.error)) ? task.error : null;
    const campaign = this.showCampaign && isId(task.campaign_id)
      ? h('a', { class: 'message__campaign', href: `#/campaigns/${task.campaign_id}` }, task.campaign_name || 'Campaign') : null;
    return h('article', { class: `call${open ? '' : ' call--done'}` },
      h('header', { class: 'call__head' },
        h('button', { class: 'linklike call__name', type: 'button', onclick: () => this.app.openLead(task.lead_id) },
          task.lead_name || 'Lead'),
        pill(task.status, open ? (status.retryAt ? 'Call later' : 'To call') : humanize(task.status)),
        open ? h('span', { class: 'muted', text: `Attempt ${formatCount(status.attempt)}` }) : null),
      campaign,
      href
        ? h('a', { class: 'call__phone', href }, icon('phone'), h('span', { text: task.to_address }))
        : h('p', { class: 'call__phone call__phone--plain' }, icon('phone'), h('span', { text: task.to_address || 'No phone' })),
      progress,
      h('div', { class: 'call__script' }, h('p', { class: 'call__label', text: 'Script' }),
        h('p', { class: 'prose-pre', text: task.body || '' })),
      error ? h('p', { class: 'message__error' }, icon('alert'), error) : null,
      rehearsal ? h('p', { class: 'call__retry' }, icon('alert'),
        'Dry run: do not call. Run a live pitch to turn this into a workable call with your business details.') : null,
      open && !rehearsal ? h('div', { class: 'call__note field' }, h('label', { for: noteId, text: 'Note' }), note) : null,
      open && !rehearsal ? h('div', { class: 'call__outcomes', role: 'group', 'aria-label': `Outcome for ${task.lead_name || 'this call'}` }, buttons) : null);
  }

  async record(task, outcome, note, button) {
    if (outcome === 'do_not_contact') {
      const ok = await confirmDialog({
        title: 'Record “do not contact”?',
        body: 'The phone number is added to the suppression list and the lead is disqualified as opted out. This cannot be undone from the dashboard.',
        confirmLabel: 'Do not contact',
        tone: 'danger',
      });
      if (!ok) return;
    }
    await withBusy(button, async () => {
      try {
        await this.api.callOutcome(task.id, outcome, note);
        toast(`Recorded: ${humanize(outcome)}.`, 'ok');
      } catch (err) {
        // A refused outcome (409) lists what blocks it, e.g. a missing operator identity: say what to fix.
        const blockers = err instanceof ApiError && err.body && Array.isArray(err.body.blockers)
          ? err.body.blockers.filter((b) => typeof b === 'string' && b) : [];
        toast(blockers.length ? `${err.message}: ${friendlyBlockers(blockers).map((b) => b.text).join(' ')}` : err.message, 'danger');
      }
    });
    if (this.onChange) this.onChange();
    else if (this.view) this.view.refresh();
    this.app.refreshAttention();
  }
}

// ---------------------------------------------------------------------------------------------
// Outreach page: messages and calls across all campaigns
// ---------------------------------------------------------------------------------------------

export class OutreachPage {
  constructor(app) {
    this.app = app;
    this.tab = 'messages';
    this.log = new MessageLog(app, {
      prefix: 'om',
      showCampaign: true,
      fetch: (query, signal) => this.app.api.allMessages(query, signal),
      emptyText: 'Messages appear here once autopilot or a pitch writes them.',
    });
    this.calls = new CallList(app, null, {
      prefix: 'ocalls',
      showCampaign: true,
      fetch: (query, signal) => this.app.api.allMessages(query, signal),
      onChange: () => this.calls.load({ quiet: true }),
    });
    this.log.onChange = () => this.log.load({ quiet: true });
    byId('om-status').addEventListener('change', (e) => this.log.setQuery({ status: e.target.value }));
    byId('om-channel').addEventListener('change', (e) => this.log.setQuery({ channel: e.target.value }));
    byId('om-campaign').addEventListener('change', (e) => this.log.setQuery({ campaign_id: e.target.value }));
    byId('om-filters').addEventListener('submit', (e) => e.preventDefault());
    byId('ocalls-campaign').addEventListener('change', (e) => {
      this.calls.offset = 0;
      this.calls.load({ extra: { campaign_id: e.target.value } });
    });
    const tabs = ['messages', 'calls'];
    for (const name of tabs) {
      const tab = byId(`otab-${name}`);
      tab.addEventListener('click', () => this.app.navigate(name === 'calls' ? '#/outreach/calls' : '#/outreach'));
      tab.addEventListener('keydown', (e) => {
        if (!['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(e.key)) return;
        e.preventDefault();
        const next = name === 'messages' ? 'calls' : 'messages';
        this.app.navigate(next === 'calls' ? '#/outreach/calls' : '#/outreach');
        byId(`otab-${next}`).focus();
      });
    }
  }

  fillCampaigns(select) {
    const current = select.value;
    clear(select).append(h('option', { value: '', text: 'All campaigns' }));
    for (const c of this.app.campaigns) select.append(h('option', { value: c.id, text: c.name || 'Campaign' }));
    select.value = this.app.campaigns.some((c) => c.id === current) ? current : '';
  }

  async show(route) {
    this.tab = route && route.tab === 'calls' ? 'calls' : 'messages';
    for (const name of ['messages', 'calls']) {
      const active = name === this.tab;
      const tab = byId(`otab-${name}`);
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
      byId(`opanel-${name}`).hidden = !active;
    }
    this.fillCampaigns(byId('om-campaign'));
    this.fillCampaigns(byId('ocalls-campaign'));
    const filter = this.app.pendingFilter;
    this.app.pendingFilter = null;
    if (this.tab === 'messages') {
      if (filter) {
        byId('om-status').value = filter.status || '';
        byId('om-channel').value = filter.channel || '';
        byId('om-campaign').value = filter.campaign_id || '';
        this.log.query = { ...this.log.query, status: filter.status || '', channel: filter.channel || '', campaign_id: filter.campaign_id || '', offset: 0 };
      }
      await this.log.load();
    } else {
      if (filter && filter.campaign_id) byId('ocalls-campaign').value = filter.campaign_id;
      await this.calls.load({ extra: { campaign_id: byId('ocalls-campaign').value } });
    }
    this.renderCounts();
  }

  renderCounts() {
    byId('otab-messages-count').textContent = this.log.loaded && this.log.messages.total ? formatCount(this.log.messages.total) : '';
    byId('otab-calls-count').textContent = this.calls.loaded && this.calls.data.total ? formatCount(this.calls.data.total) : '';
  }

  poll() {
    if (this.tab === 'messages') this.log.load({ quiet: true });
    else this.calls.load({ quiet: true });
  }

  hide() {
    if (this.log.ctrl) this.log.ctrl.abort();
    if (this.calls.ctrl) this.calls.ctrl.abort();
  }
}
