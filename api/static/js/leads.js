// Leads page: every lead across all campaigns, with search, filters, sorting and pages. A row
// opens the lead drawer (preview, evidence, messages).

import { byId, clear, emptyState, errorState, extLink, h, pill, scoreBar } from './dom.js';
import { LEAD_STATES, formatCount, humanize, isId, telHref } from './helpers.js';

const PAGE_SIZE = 50;

/** "Dentist · Exampleville, OH · No website": kind of business, place and what the website check found. */
function subLine(lead, place, app) {
  const kind = lead.profession_label || (lead.profession ? app.professionLabel(lead.profession) : '');
  const parts = [kind, place, lead.website_status ? humanize(lead.website_status) : ''];
  if (lead.reason_code) parts.push(humanize(lead.reason_code));
  return [...new Set(parts.filter(Boolean))].join(' · ');
}

export class LeadsView {
  constructor(app) {
    this.app = app;
    this.query = { q: '', state: '', profession: '', campaign_id: '', sort: 'commercial_score', limit: PAGE_SIZE, offset: 0 };
    this.data = { total: 0, items: [] };
    this.ctrl = null;
    this.loaded = false;
    const state = byId('al-state');
    for (const s of LEAD_STATES) state.append(h('option', { value: s, text: humanize(s) }));
    let timer = null;
    byId('al-q').addEventListener('input', (e) => {
      clearTimeout(timer);
      timer = setTimeout(() => this.set({ q: e.target.value.trim() }), 300);
    });
    byId('al-filters').addEventListener('submit', (e) => {
      e.preventDefault();
      this.set({ q: byId('al-q').value.trim() });
    });
    state.addEventListener('change', (e) => this.set({ state: e.target.value }));
    byId('al-profession').addEventListener('change', (e) => this.set({ profession: e.target.value }));
    byId('al-campaign').addEventListener('change', (e) => this.set({ campaign_id: e.target.value }));
    byId('al-sort').addEventListener('change', (e) => this.set({ sort: e.target.value }));
    byId('al-prev').addEventListener('click', () => this.page(-1));
    byId('al-next').addEventListener('click', () => this.page(1));
    byId('al-body').addEventListener('click', (e) => {
      if (e.target.closest('a, button, input, label')) return;
      const row = e.target.closest('tr[data-lead-id]');
      if (row) this.app.openLead(row.dataset.leadId);
    });
  }

  heading() {
    return byId('al-title');
  }

  fillSelects() {
    const prof = byId('al-profession');
    const pv = prof.value;
    clear(prof).append(h('option', { value: '', text: 'All kinds' }));
    for (const p of this.app.professions) prof.append(h('option', { value: p.key, text: p.label || humanize(p.key) }));
    prof.value = pv;
    const camp = byId('al-campaign');
    const cv = camp.value;
    clear(camp).append(h('option', { value: '', text: 'All campaigns' }));
    for (const c of this.app.campaigns) camp.append(h('option', { value: c.id, text: c.name || 'Campaign' }));
    camp.value = this.app.campaigns.some((c) => c.id === cv) ? cv : '';
  }

  async show() {
    this.fillSelects();
    await this.load();
  }

  poll() {
    if (!this.app.leadDialog || !this.app.leadDialog.isOpen) this.load(true);
  }

  set(patch) {
    this.query = { ...this.query, ...patch, offset: 0 };
    this.load();
  }

  page(direction) {
    const offset = Math.max(0, this.query.offset + direction * this.query.limit);
    if (direction > 0 && offset >= this.data.total) return;
    this.query = { ...this.query, offset };
    this.load();
    byId('al-title').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  async load(quiet = false) {
    if (this.ctrl) this.ctrl.abort();
    const ctrl = new AbortController();
    this.ctrl = ctrl;
    const table = byId('al-body').closest('table');
    table.setAttribute('aria-busy', 'true');
    if (!this.loaded && !quiet) {
      clear(byId('al-body')).append(h('tr', { class: 'table__empty' }, h('td', { colspan: '9' }, h('div', { class: 'skeleton skeleton--rows', 'aria-hidden': 'true' }, h('span'), h('span'), h('span')))));
    }
    const errorHost = clear(byId('al-error'));
    try {
      const data = await this.app.api.allLeads(this.query, ctrl.signal);
      if (ctrl.signal.aborted) return;
      this.data = data && Array.isArray(data.items) ? data : { total: 0, items: [] };
      this.loaded = true;
      this.render();
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (quiet && this.loaded) return;
      clear(byId('al-body'));
      errorHost.append(errorState(err, () => this.load(), { what: 'the lead list' }));
    } finally {
      if (this.ctrl === ctrl) {
        this.ctrl = null;
        table.removeAttribute('aria-busy');
      }
    }
  }

  render() {
    const body = clear(byId('al-body'));
    const { items, total } = this.data;
    const { offset, limit } = this.query;
    if (!items.length) {
      const filtered = this.query.q || this.query.state || this.query.profession || this.query.campaign_id;
      body.append(h('tr', { class: 'table__empty' }, h('td', { colspan: '7' }, emptyState(
        filtered ? 'No leads match these filters.' : 'No leads yet.',
        filtered ? 'Try fewer filters or a shorter search.' : 'Leads appear here as soon as a campaign finds businesses. Turn on autopilot or start a campaign.'))));
    }
    for (const lead of items) {
      const phone = lead.phone ? (telHref(lead.phone)
        ? h('a', { class: 'link link--plain', href: telHref(lead.phone), text: lead.phone }) : lead.phone) : '–';
      const place = [lead.city, lead.region].filter(Boolean).join(', ');
      const campaign = isId(lead.campaign_id)
        ? h('a', { href: `#/campaigns/${lead.campaign_id}`, class: 'link--plain' }, lead.campaign_name || 'Campaign') : '–';
      body.append(h('tr', { dataset: { leadId: lead.id } },
        h('td', { class: 'col-name', 'data-label': 'Business' },
          h('button', { class: 'linklike', type: 'button', onclick: () => this.app.openLead(lead.id) }, lead.name),
          h('span', { class: 'cell-sub', title: lead.listed_website || null, text: subLine(lead, place, this.app) })),
        h('td', { class: 'col-campaign', 'data-label': 'Campaign' }, campaign),
        h('td', { 'data-label': 'Phone' }, phone),
        h('td', { class: 'num', 'data-label': 'Confidence' }, scoreBar(lead.confidence_score, 'Confidence')),
        h('td', { class: 'num', 'data-label': 'Commercial' }, scoreBar(lead.commercial_score, 'Commercial score')),
        h('td', { 'data-label': 'Stage' }, pill(lead.state)),
        h('td', { 'data-label': 'Preview' }, lead.preview_url ? extLink(lead.preview_url, 'Open') : h('span', { class: 'muted', text: '–' }))));
    }
    const from = total ? offset + 1 : 0;
    const to = Math.min(offset + items.length, total);
    byId('al-summary').textContent = total ? `Showing ${formatCount(from)}–${formatCount(to)} of ${formatCount(total)} leads` : '';
    byId('al-prev').disabled = offset <= 0;
    byId('al-next').disabled = offset + limit >= total;
  }

  hide() {
    if (this.ctrl) this.ctrl.abort();
  }
}
