// Leads page: every lead across all campaigns, with search, filters and sorting, as one long list.
// A row opens the lead drawer (preview, evidence, messages).
//
// Filters answer at once: from the leads this page knows already. When it does not know all of them,
// the engine's answer completes the list a moment later. Coming back to the page finds it as it was.

import { byId, clear, emptyState, errorState, extLink, h, pill, scoreBar } from './dom.js';
import { LEAD_STATES, formatCount, humanize, isId, telHref } from './helpers.js';
import { plain, t } from './texts.js';
import { LongTable } from './vlist.js';

const FIRST_PAGE = 100;
const PAGE_SIZE = 500;
const EMPTY = { q: '', state: '', profession: '', campaign_id: '', sort: 'commercial_score' };

/** What the website check found, in plain words. "No website" only after a completed web search. */
export function siteWords(lead) {
  if (!lead.website_status) return '';
  if (lead.website_status === 'NO_SITE') return lead.absence_check === 'web_search' ? t('No website') : t('No website found so far');
  return plain(humanize(lead.website_status));
}

// Reasons that only repeat what the website words or the stage next to them say already.
const TOLD = ['NO_WEBSITE_EVIDENCE', 'HAS_WEBSITE', 'WEBSITE_BROKEN', 'WEBSITE_PARKED', 'WEBSITE_OUTDATED', 'SOCIAL_ONLY', 'DISCOVERED', 'LIVENESS_OK',
  'PREVIEW_OK', 'CONTACT_FOUND', 'QUEUED', 'SENT', 'SENT_DRY_RUN'];

/** "Dentist · Exampleville, OH" and "No website found so far": trade and place, then what the website check found. */
function subLine(lead, place, app) {
  const kind = lead.profession_label || (lead.profession ? app.professionLabel(lead.profession) : '');
  const found = [siteWords(lead)];
  if (lead.reason_code && !(lead.website_status && TOLD.includes(lead.reason_code))) found.push(plain(humanize(lead.reason_code)));
  return [[kind, place], found].map((parts) => [...new Set(parts.filter(Boolean))].join(' · ')).filter(Boolean);
}

// The same rules as the engine's list (wse/app/insights.py leads_page and _lead_order).
const falling = (key) => (a, b) => (b[key] ?? -1) - (a[key] ?? -1);
const byText = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
const ORDER = {
  commercial_score: [falling('commercial_score'), falling('confidence_score')],
  confidence_score: [falling('confidence_score'), falling('commercial_score')],
  updated_at: [(a, b) => byText(String(b.updated_at || ''), String(a.updated_at || ''))],
  name: [(a, b) => byText(String(a.name || '').toLowerCase(), String(b.name || '').toLowerCase())],
};

/** The known leads that match a query, in its order. */
export function pick(leads, { q, state, profession, campaign_id, sort }) {
  const text = q.toLowerCase();
  const rules = [...(ORDER[sort] || ORDER.commercial_score), (a, b) => byText(String(a.id), String(b.id))];
  return leads.filter((l) => (!state || l.state === state) && (!profession || l.profession === profession)
    && (!campaign_id || l.campaign_id === campaign_id)
    && (!text || [l.name, l.city, l.slug, l.phone, l.email, l.postcode].some((v) => v && String(v).toLowerCase().includes(text))))
    .sort((a, b) => { for (const rule of rules) { const d = rule(a, b); if (d) return d; } return 0; });
}

export class LeadsView {
  constructor(app) {
    this.app = app;
    this.query = { ...EMPTY, limit: FIRST_PAGE, offset: 0 };
    this.known = new Map(); // every lead seen on this page, by id
    this.all = null; // how many leads there are without filters, once all of them are known
    this.rows = [];
    this.total = 0;
    this.ctrl = null;
    this.loaded = false;
    this.list = new LongTable(byId('al-body'), { columns: 7, row: (lead) => this.row(lead), onNeed: () => this.more() });
    const state = byId('al-state');
    for (const s of LEAD_STATES) state.append(h('option', { value: s, text: humanize(s) }));
    let timer = null;
    byId('al-q').addEventListener('input', (e) => {
      const q = e.target.value.trim();
      this.query = { ...this.query, q, offset: 0 };
      this.preview();
      clearTimeout(timer);
      if (this.all === null) timer = setTimeout(() => this.load(), 300);
    });
    byId('al-filters').addEventListener('submit', (e) => {
      e.preventDefault();
      clearTimeout(timer);
      this.set({ q: byId('al-q').value.trim() });
    });
    state.addEventListener('change', (e) => this.set({ state: e.target.value }));
    byId('al-profession').addEventListener('change', (e) => this.set({ profession: e.target.value }));
    byId('al-campaign').addEventListener('change', (e) => this.set({ campaign_id: e.target.value }));
    byId('al-sort').addEventListener('change', (e) => this.set({ sort: e.target.value }));
    byId('al-open-filters').addEventListener('click', (e) => {
      const open = byId('al-filters').classList.toggle('filters--open');
      e.currentTarget.setAttribute('aria-expanded', String(open));
    });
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
    this.list.activate(true);
    if (this.loaded) {
      this.render(); // as it was left; what changed since comes in quietly
      await this.poll();
    } else await this.load();
  }

  hide() {
    this.list.activate(false);
    if (this.ctrl) this.ctrl.abort();
  }

  /** Ask only for what changed: the leads touched last. The list is asked for again only when that is not enough. */
  async poll() {
    if (this.app.leadDialog && this.app.leadDialog.isOpen) return;
    if (!this.loaded) {
      await this.load(true);
      return;
    }
    if (this.ctrl) return;
    let data;
    try {
      data = await this.app.api.allLeads({ sort: 'updated_at', limit: 50 });
    } catch {
      return; // the list stays; the banner tells when the engine is gone
    }
    const items = data && Array.isArray(data.items) ? data.items : [];
    const changed = items.filter((l) => !this.known.has(l.id) || this.known.get(l.id).updated_at !== l.updated_at);
    const total = Number(data && data.total) || 0;
    if (!changed.length && (this.all === null || total === this.all)) return;
    for (const lead of changed) this.known.set(lead.id, lead);
    if (this.all !== null && changed.length < items.length && this.known.size === total) {
      this.all = total;
      this.preview();
    } else await this.load(true);
  }

  set(patch) {
    this.query = { ...this.query, ...patch, offset: 0 };
    this.toTop();
    this.preview();
    if (this.all === null) this.load();
  }

  /** After a filter changes, start the new list at its top (never while typing further down is not the case). */
  toTop() {
    const top = byId('al-filters').getBoundingClientRect().top;
    if (top < 0) window.scrollBy(0, top - 70);
  }

  filtered() {
    return Boolean(this.query.q || this.query.state || this.query.profession || this.query.campaign_id);
  }

  /** The answer from the leads known already; final when all are known. */
  preview() {
    if (!this.loaded) return;
    this.rows = pick([...this.known.values()], this.query);
    this.total = this.rows.length;
    this.partial = this.all === null;
    this.render();
  }

  /** Whether the whole list may be fetched ahead (2,000 leads are about 100 KB packed): not when data is to be saved. */
  roomy() {
    const line = globalThis.navigator.connection;
    return !line || !(line.saveData || /2g/.test(line.effectiveType || ''));
  }

  async load(quiet = false) {
    if (this.ctrl) this.ctrl.abort();
    const ctrl = new AbortController();
    this.ctrl = ctrl;
    const table = byId('al-body').closest('table');
    if (!this.loaded) {
      table.setAttribute('aria-busy', 'true');
      if (!quiet) clear(byId('al-body')).append(h('tr', { class: 'table__empty' }, h('td', { colspan: '7' }, h('div', { class: 'skeleton skeleton--rows', 'aria-hidden': 'true' }, h('span'), h('span'), h('span')))));
    }
    const errorHost = clear(byId('al-error'));
    let rows = [];
    try {
      for (let total = 1; rows.length < total;) {
        this.query = { ...this.query, offset: rows.length, limit: rows.length ? (this.app.has('leads_2000') ? 2000 : PAGE_SIZE) : FIRST_PAGE };
        const data = await this.app.api.allLeads(this.query, ctrl.signal);
        if (ctrl.signal.aborted) return;
        const items = data && Array.isArray(data.items) ? data.items : [];
        const have = new Set(rows.map((l) => l.id));
        rows = [...rows, ...items.filter((l) => l && isId(l.id) && !have.has(l.id))];
        total = items.length ? Number(data.total) || rows.length : rows.length;
        for (const lead of items) this.known.set(lead.id, lead);
        if (!this.filtered()) {
          this.all = null;
          if (rows.length >= total) {
            this.all = total;
            this.known = new Map(rows.map((l) => [l.id, l])); // leads that are gone go here too
          }
        }
        Object.assign(this, { rows, total, partial: false, loaded: true });
        table.removeAttribute('aria-busy');
        this.render();
        if (rows.length < total && !this.roomy() && rows.length >= this.needed()) await new Promise((go) => { this.go = go; });
        if (ctrl.signal.aborted) return;
      }
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (this.loaded) {
        if (!quiet && !this.app.offline) errorHost.append(errorState(err, () => this.load(), { what: t('the rest of the list') }));
        return;
      }
      clear(byId('al-body'));
      errorHost.append(errorState(err, () => this.load(), { what: 'the lead list' }));
    } finally {
      if (this.ctrl === ctrl) {
        this.ctrl = null;
        this.go = null;
        table.removeAttribute('aria-busy');
      }
    }
  }

  /** How many rows the present scroll position needs. */
  needed() {
    return this.need || 0;
  }

  /** The list is scrolled to rows that are not here yet. */
  more() {
    this.need = this.rows.length + 1;
    if (this.go) {
      this.go();
      this.go = null;
    } else if (!this.ctrl && this.rows.length < this.total) this.load(true);
  }

  row(lead) {
    const place = [lead.city, lead.region].filter(Boolean).join(', ');
    const phone = lead.phone ? (telHref(lead.phone) && !lead.dry_run
      ? h('a', { class: 'link link--plain', href: telHref(lead.phone), text: lead.phone }) : lead.phone) : '–';
    const campaign = isId(lead.campaign_id)
      ? h('a', { href: `#/campaigns/${lead.campaign_id}`, class: 'link--plain' }, lead.campaign_name || t('Search')) : '–';
    return h('tr', { dataset: { leadId: lead.id, raw: '' } },
      h('td', { class: 'col-name' },
        h('button', { class: 'linklike', type: 'button', onclick: () => this.app.openLead(lead.id) }, lead.name),
        h('span', { class: 'cell-sub', title: lead.listed_website || null }, subLine(lead, place, this.app).map((text) => h('span', { class: 'cell-sub__part', text })))),
      h('td', { class: 'col-campaign' }, campaign),
      h('td', { class: 'col-phone' }, phone),
      h('td', { class: 'num col-score' }, scoreBar(lead.confidence_score, t('How sure'))),
      h('td', { class: 'num col-score' }, scoreBar(lead.commercial_score, t('Sales potential'))),
      h('td', { class: 'col-stage' }, pill(lead.state, plain(humanize(lead.state)))),
      h('td', { class: 'col-preview' }, lead.preview_url ? extLink(lead.preview_url, t('Open')) : h('span', { class: 'muted', text: '–' })));
  }

  render() {
    const body = byId('al-body');
    const { rows, total } = this;
    if (!rows.length) {
      const looking = this.partial;
      clear(body).append(h('tr', { class: 'table__empty' }, h('td', { colspan: '7' }, looking ? h('p', { class: 'muted', text: t('Looking…') }) : emptyState(
        this.filtered() ? 'No leads match these filters.' : 'No leads yet.',
        this.filtered() ? 'Try fewer filters or a shorter search.' : t('Leads appear here as soon as a search finds businesses.'),
        h('p', null, this.filtered() ? h('button', { class: 'btn btn--sm', type: 'button', onclick: () => this.reset() }, t('Show all leads'))
          : h('a', { class: 'btn btn--sm btn--primary', href: '#/today' }, t('Start a search')))))));
      this.list.nodes.clear();
    } else this.list.set(rows, total);
    const say = !total ? '' : this.partial ? t('{n} found so far, still looking…', { n: formatCount(total) })
      : this.filtered() && this.all !== null ? t('{n} of {all} leads', { n: formatCount(total), all: formatCount(this.all) })
        : total === 1 ? t('1 lead') : t('{n} leads', { n: formatCount(total) });
    const summary = byId('al-summary');
    if (summary.textContent !== say) summary.textContent = say;
    const used = [this.query.state, this.query.profession, this.query.campaign_id].filter(Boolean).length;
    byId('al-filters-used').textContent = used ? String(used) : '';
  }

  reset() {
    for (const id of ['al-q', 'al-state', 'al-profession', 'al-campaign']) byId(id).value = '';
    this.set({ q: '', state: '', profession: '', campaign_id: '' });
    byId('al-q').focus();
  }
}
