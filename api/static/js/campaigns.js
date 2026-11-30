// Campaigns page: every campaign as a card with its progress, a status filter, and the form to
// start one by hand.

import { ApiError } from './api.js';
import { byId, clear, emptyBlock, errorState, h, icon, pill, skeleton, toast, withBusy } from './dom.js';
import { formatCount, formatUSD, humanize, isTerminalStatus, parseBbox, percent, relativeTime } from './helpers.js';

function isAutopilot(c) {
  const limits = c && c.limits && typeof c.limits === 'object' ? c.limits : {};
  // The engine marks campaigns it started with limits._autopilot (wse/app/autopilot.py MARKER).
  return Boolean(limits._autopilot || limits.autopilot);
}

export class CampaignsView {
  constructor(app) {
    this.app = app;
    this.filter = '';
    this.error = null;
    byId('campaigns-new').addEventListener('click', () => this.toggleForm());
    byId('nc-cancel').addEventListener('click', () => this.toggleForm(false));
    byId('new-campaign').addEventListener('submit', (e) => this.create(e));
    byId('nc-region').addEventListener('input', () => this.fieldError('nc-region', ''));
    byId('nc-profession').addEventListener('change', () => this.fieldError('nc-profession', ''));
    byId('campaigns-refresh').addEventListener('click', (e) => withBusy(e.currentTarget, () => this.load()));
    for (const button of byId('campaigns-filter').querySelectorAll('button')) {
      button.addEventListener('click', () => {
        this.filter = button.dataset.filter || '';
        for (const b of byId('campaigns-filter').querySelectorAll('button')) b.setAttribute('aria-pressed', String(b === button));
        this.render();
      });
    }
  }

  heading() {
    return byId('campaigns-title');
  }

  async show() {
    this.renderForm();
    if (!this.app.campaignsLoaded) clear(byId('campaign-list')).append(h('li', null, skeleton('cards', 3)));
    else this.render();
    await this.load();
  }

  poll() {
    this.load(true);
  }

  async load(quiet = false) {
    try {
      const data = await this.app.api.campaigns();
      this.app.campaigns = data && Array.isArray(data.items) ? data.items : [];
      this.app.campaignsLoaded = true;
      this.error = null;
    } catch (err) {
      if (!quiet) this.error = err;
    }
    this.render();
  }

  toggleForm(open = byId('new-campaign-card').hidden) {
    byId('new-campaign-card').hidden = !open;
    byId('campaigns-new').setAttribute('aria-expanded', String(open));
    if (open) {
      this.renderForm();
      byId('nc-region').focus();
    } else {
      byId('campaigns-new').focus();
    }
  }

  renderForm() {
    const select = byId('nc-profession');
    const current = select.value;
    clear(select);
    select.append(h('option', { value: '', text: 'Choose a kind of business' }));
    for (const p of this.app.professions) {
      if (!p || typeof p.key !== 'string') continue;
      select.append(h('option', { value: p.key, text: p.label || humanize(p.key) }));
    }
    if (current) select.value = current;
    const dry = byId('nc-dry');
    const liveReady = Boolean(this.app.config.live_ready);
    dry.disabled = !liveReady;
    if (!liveReady) dry.checked = true;
    byId('nc-dry-help').textContent = liveReady
      ? 'Nothing is sent to any business: pitches are written and logged only. Untick to allow live outreach for this campaign; each live run still asks for confirmation.'
      : 'Nothing is sent to any business: pitches are written and logged only. Live sending unlocks when setup is finished.';
  }

  matches(c) {
    if (!this.filter) return true;
    if (this.filter === 'active') return !isTerminalStatus(c.status);
    if (this.filter === 'problem') return c.status === 'FAILED' || Boolean(c.error);
    return c.status === this.filter;
  }

  render() {
    const list = clear(byId('campaign-list'));
    if (this.error && !this.app.campaignsLoaded) {
      list.append(h('li', null, errorState(this.error, () => this.load(), { what: 'your campaigns' })));
      return;
    }
    const items = this.app.campaigns.filter((c) => this.matches(c));
    if (!this.app.campaigns.length) {
      list.append(h('li', null, emptyBlock({
        iconName: 'target', tone: 'accent', title: 'No campaigns yet',
        text: 'Turn on autopilot to start campaigns for you, or start one by hand.',
        actions: [h('a', { class: 'btn btn--primary btn--sm', href: '#/autopilot' }, icon('bolt'), 'Set up autopilot'),
          h('button', { class: 'btn btn--sm', type: 'button', onclick: () => this.toggleForm(true) }, icon('plus'), 'Start one by hand')],
      })));
      return;
    }
    if (!items.length) {
      list.append(h('li', null, emptyBlock({ iconName: 'funnel', title: 'No campaigns match this filter.' })));
      return;
    }
    for (const c of items) list.append(h('li', null, this.card(c)));
  }

  card(c) {
    const s = c.stages || {};
    const m = c.messages || {};
    const base = Number(s.discovered) || 0;
    const when = c.finished_at ? `Finished ${relativeTime(c.finished_at)}` : c.started_at ? `Started ${relativeTime(c.started_at)}`
      : c.created_at ? `Created ${relativeTime(c.created_at)}` : '';
    const stat = (label, value) => h('div', null, h('dt', { text: label }), h('dd', { text: formatCount(Number(value) || 0) }));
    return h('a', { class: 'campaign-card', href: `#/campaigns/${c.id}` },
      h('div', { class: 'campaign-card__top' },
        h('span', { class: 'campaign-card__name', text: c.name || 'Campaign' }), pill(c.status)),
      h('p', { class: 'campaign-card__meta' },
        h('span', null, icon('briefcase'), c.profession_label || humanize(c.profession)),
        h('span', null, icon('pin'), c.region_label || c.region_query || '')),
      h('dl', { class: 'campaign-card__stats' },
        stat('Found', s.discovered), stat('No site', s.active_no_site), stat('Previews', s.preview_built), stat('Pitched', s.pitched)),
      h('span', { class: 'campaign-card__bar', 'aria-hidden': 'true' },
        h('span', { class: 'campaign-card__fill', vars: { '--pct': `${percent(s.preview_built, base)}%` } })),
      h('p', { class: 'campaign-card__foot' },
        h('span', null, isAutopilot(c) ? h('span', { class: 'tag' }, icon('bolt'), 'Autopilot') : null, isAutopilot(c) ? ' ' : '', when),
        h('span', { text: [Number(m.queued) ? `${formatCount(m.queued)} to approve` : '', c.dry_run ? 'Dry run' : 'Live allowed', formatUSD(c.cost_usd || 0)].filter(Boolean).join(' · ') })),
      c.error ? h('p', { class: 'message__error' }, icon('alert'), c.error) : null);
  }

  fieldError(id, message) {
    const input = byId(id);
    const el = byId(`${id}-error`);
    el.textContent = message || '';
    el.hidden = !message;
    if (message) input.setAttribute('aria-invalid', 'true');
    else input.removeAttribute('aria-invalid');
  }

  async create(event) {
    event.preventDefault();
    const region = byId('nc-region').value.trim();
    const profession = byId('nc-profession').value;
    const maxText = byId('nc-max').value.trim();
    const name = byId('nc-name').value.trim();
    const general = byId('nc-error');
    general.hidden = true;
    this.fieldError('nc-region', '');
    this.fieldError('nc-profession', '');
    this.fieldError('nc-max', '');

    let invalid = null;
    const bbox = parseBbox(region);
    if (!region) invalid = ['nc-region', 'Enter a city, county, ZIP code or bounding box.'];
    else if (bbox && bbox.error) invalid = ['nc-region', bbox.error];
    if (invalid) this.fieldError(...invalid);
    if (!profession) {
      this.fieldError('nc-profession', 'Choose a kind of business.');
      invalid = invalid || ['nc-profession'];
    }
    let maxLeads = null;
    if (maxText) {
      maxLeads = Number(maxText);
      if (!Number.isInteger(maxLeads) || maxLeads < 1) {
        this.fieldError('nc-max', 'Use a whole number of at least 1.');
        invalid = invalid || ['nc-max'];
      }
    }
    if (invalid) {
      byId(invalid[0]).focus();
      return;
    }

    const body = { region, profession, dry_run: byId('nc-dry').checked };
    if (name) body.name = name;
    if (maxLeads) body.limits = { max_leads: maxLeads };
    await withBusy(byId('nc-submit'), async () => {
      try {
        const campaign = await this.app.api.createCampaign(body);
        this.app.upsertCampaign(campaign, true);
        byId('nc-region').value = '';
        byId('nc-name').value = '';
        byId('new-campaign-card').hidden = true;
        byId('campaigns-new').setAttribute('aria-expanded', 'false');
        toast(`Campaign started: ${campaign.name}.`, 'ok');
        this.app.navigate(`#/campaigns/${campaign.id}`);
      } catch (err) {
        const detail = err instanceof ApiError && err.body ? err.body.detail : null;
        let placed = false;
        if (Array.isArray(detail)) {
          for (const item of detail) {
            const loc = Array.isArray(item && item.loc) ? item.loc.map(String) : [];
            const msg = item && typeof item.msg === 'string' ? item.msg : 'is invalid';
            if (loc.includes('region')) { this.fieldError('nc-region', msg); placed = true; }
            if (loc.includes('profession')) { this.fieldError('nc-profession', msg); placed = true; }
            if (loc.includes('max_leads')) { this.fieldError('nc-max', msg); placed = true; }
          }
        } else if (err.status === 422 && typeof detail === 'string') {
          const lower = detail.toLowerCase();
          if (lower.includes('profession')) { this.fieldError('nc-profession', detail); placed = true; }
          else if (lower.includes('region') || lower.includes('bbox')) { this.fieldError('nc-region', detail); placed = true; }
        }
        if (!placed) {
          clear(general).append(icon('alert'), h('p', { text: err.message || 'The campaign could not be started.' }));
          general.hidden = false;
        }
      }
    });
  }
}
