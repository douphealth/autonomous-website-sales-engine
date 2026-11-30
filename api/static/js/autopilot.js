// Autopilot page: the big on/off switch, a plain-language status, today's numbers, the plan
// editor, Run now, the queue of region x profession pairs and the history timeline.

import { byId, clear, emptyBlock, errorState, h, icon, skeleton, switchControl, setSwitch, timeAgo, toast, withBusy } from './dom.js';
import {
  SUGGESTED_PAID_BUDGET_USD, fieldErrors, formatCount, formatDateTime, formatUSD, humanize, paidKeyBudgetHint, plural,
  relativeTime,
} from './helpers.js';
import { ChipInput, paidSearchKeys, pickedProfessions, renderProfessionPicker } from './widgets.js';

const STATE_TEXT = {
  off: 'Autopilot is off', idle: 'Autopilot is on', running: 'Autopilot is running', waiting: 'Autopilot is waiting',
  blocked: 'Autopilot needs you',
};
const HISTORY_TONE = {
  started: 'accent', completed: 'good', failed: 'bad', pitched: 'good', blocked: 'warn', budget: 'warn', paused: '', resumed: 'accent',
};
const NUMBER_FIELDS = [
  ['ap-max-leads', 'max_leads_per_campaign', 1, 10000],
  ['ap-daily', 'daily_new_campaigns', 1, 20],
  ['ap-refresh', 'refresh_days', 1, 180],
];

export class AutopilotView {
  constructor(app) {
    this.app = app;
    this.dirty = false;
    this.regions = new ChipInput('ap', { onChange: () => this.markDirty() });
    this.switch = switchControl({
      checked: false, label: 'Autopilot', size: 'lg', describedBy: 'ap-message',
      onChange: (next) => this.toggle(next),
    });
    byId('ap-switch-host').append(this.switch);
    byId('ap-form').addEventListener('submit', (e) => {
      e.preventDefault();
      this.save();
    });
    byId('ap-form').addEventListener('input', () => this.markDirty());
    byId('ap-form').addEventListener('change', () => this.markDirty());
    byId('ap-approve').addEventListener('change', () => this.renderApproveWarning());
    byId('ap-budget').addEventListener('input', () => this.renderBudgetHint());
    byId('ap-run').addEventListener('click', (e) => this.runNow(e.currentTarget));
  }

  heading() {
    return byId('ap-title');
  }

  markDirty() {
    this.dirty = true;
    byId('ap-save-status').textContent = 'Unsaved changes';
    byId('ap-save-status').className = 'save-status save-status--bad';
  }

  async show() {
    if (this.app.autopilot) this.render(this.app.autopilot, true);
    else {
      clear(byId('ap-queue')).append(skeleton('rows', 3));
      clear(byId('ap-history')).append(skeleton('rows', 3));
    }
    await this.load(true);
  }

  poll() {
    this.load(false);
  }

  async load(withPlan) {
    const errorHost = clear(byId('ap-error'));
    try {
      const data = await this.app.api.autopilot();
      this.app.autopilot = data;
      this.app.renderChrome();
      this.render(data, withPlan && !this.dirty);
    } catch (err) {
      if (!this.app.autopilot) {
        errorHost.append(errorState(err, () => this.load(true), { what: 'autopilot' }));
        clear(byId('ap-queue'));
        clear(byId('ap-history'));
      }
    }
  }

  render(data, withPlan) {
    const status = data.status || {};
    const state = typeof status.state === 'string' ? status.state : data.enabled ? 'idle' : 'off';
    setSwitch(this.switch, data.enabled);
    const stateEl = clear(byId('ap-state'));
    stateEl.append(STATE_TEXT[state] || 'Autopilot',
      h('span', { class: `pill pill--${state === 'running' || state === 'idle' ? 'ok' : state === 'blocked' ? 'warn' : 'neutral'}`, text: this.app.live ? 'Live' : 'Dry run' }));
    byId('ap-message').textContent = status.message
      || (data.enabled ? 'Autopilot runs your plan on its own.' : 'Turn it on to search your regions and build previews on a schedule.');
    const next = clear(byId('ap-next'));
    if (data.enabled && status.next_run_at) next.append(icon('clock'), 'Next run ', timeAgo(status.next_run_at, relativeTime(status.next_run_at), formatDateTime(status.next_run_at)));
    else if (status.last_run_at) next.append(icon('clock'), 'Last run ', timeAgo(status.last_run_at, relativeTime(status.last_run_at), formatDateTime(status.last_run_at)));
    byId('ap-run').disabled = !data.enabled;
    byId('ap-run').title = data.enabled ? 'Start the next due campaigns now' : 'Turn autopilot on first';

    const today = status.today || {};
    clear(byId('ap-today')).append(
      tile('Campaigns started', formatCount(today.campaigns_started || 0)),
      tile('Businesses found', formatCount(today.leads_found || 0)),
      tile('Previews built', formatCount(today.previews_built || 0)),
      tile('Emails sent', formatCount(today.messages_sent || 0)),
      tile('Practice emails', formatCount(today.messages_sent_dry_run || 0)),
      tile('Spent today', formatUSD(today.cost_usd || 0)));

    if (withPlan) this.renderPlan(data);
    this.renderQueue(Array.isArray(data.queue) ? data.queue : [], data);
    this.renderHistory(Array.isArray(data.history) ? data.history : []);
  }

  renderPlan(data) {
    this.regions.set(data.regions || []);
    renderProfessionPicker(byId('ap-professions'), this.app.professions, data.professions || [], { onChange: () => this.markDirty() });
    byId('ap-max-leads').value = String(data.max_leads_per_campaign ?? 60);
    byId('ap-daily').value = String(data.daily_new_campaigns ?? 3);
    byId('ap-running').value = String(data.max_running ?? 1);
    byId('ap-refresh').value = String(data.refresh_days ?? 30);
    byId('ap-budget').value = String(data.paid_budget_usd_per_day ?? 0);
    byId('ap-pitch').checked = data.pitch_after_complete !== false;
    byId('ap-approve').checked = Boolean(data.auto_approve);
    this.renderApproveWarning();
    this.renderBudgetHint();
    this.dirty = false;
    byId('ap-save-status').textContent = '';
    this.clearErrors();
  }

  renderApproveWarning() {
    byId('ap-approve-warning').hidden = !byId('ap-approve').checked;
  }

  /** A saved Brave, Serper or Google key does nothing for autopilot while the budget is $0: say so. */
  renderBudgetHint() {
    const host = clear(byId('ap-budget-hint'));
    const text = paidKeyBudgetHint(paidSearchKeys(this.app), byId('ap-budget').value);
    host.hidden = !text;
    if (!text) return;
    host.append(icon('info'), h('p', { text }), h('button', {
      class: 'btn btn--sm', type: 'button',
      onclick: () => {
        byId('ap-budget').value = String(SUGGESTED_PAID_BUDGET_USD);
        this.markDirty();
        this.renderBudgetHint();
        byId('ap-budget').focus();
        toast(`Budget set to $${SUGGESTED_PAID_BUDGET_USD} a day. Press Save plan to keep it.`, 'info', 4000);
      },
    }, `Use $${SUGGESTED_PAID_BUDGET_USD} a day`));
  }

  clearErrors() {
    for (const id of ['ap-max-leads', 'ap-daily', 'ap-running', 'ap-refresh', 'ap-budget']) this.fieldError(id, '');
    this.regions.setError('');
    byId('ap-professions-error').hidden = true;
    byId('ap-form-error').hidden = true;
  }

  fieldError(id, message) {
    const el = byId(`${id}-error`);
    el.textContent = message || '';
    el.hidden = !message;
    if (message) byId(id).setAttribute('aria-invalid', 'true');
    else byId(id).removeAttribute('aria-invalid');
  }

  /** The plan from the form, or null after showing what to fix. */
  readPlan() {
    this.clearErrors();
    if (byId('ap-region-input').value.trim() && !this.regions.add(byId('ap-region-input').value)) return null;
    const plan = {
      regions: [...this.regions.values],
      professions: pickedProfessions(byId('ap-professions')),
      max_running: Number(byId('ap-running').value) || 1,
      pitch_after_complete: byId('ap-pitch').checked,
      auto_approve: byId('ap-approve').checked,
    };
    let first = null;
    for (const [id, key, min, max] of NUMBER_FIELDS) {
      const n = Number(byId(id).value);
      if (!Number.isInteger(n) || n < min || n > max) {
        this.fieldError(id, `Use a whole number from ${formatCount(min)} to ${formatCount(max)}.`);
        first = first || id;
      } else plan[key] = n;
    }
    const budget = Number(byId('ap-budget').value || 0);
    if (!Number.isFinite(budget) || budget < 0) {
      this.fieldError('ap-budget', 'Use 0 or more.');
      first = first || 'ap-budget';
    } else plan.paid_budget_usd_per_day = Math.round(budget * 100) / 100;
    if (first) {
      byId(first).focus();
      return null;
    }
    return plan;
  }

  async save() {
    const plan = this.readPlan();
    if (!plan) return;
    if (plan.auto_approve && !(this.app.autopilot && this.app.autopilot.auto_approve) && this.app.live) {
      toast('Automatic approval is on while live sending is on: emails go out without your review.', 'info', 8000);
    }
    await withBusy(byId('ap-save'), async () => {
      try {
        const data = await this.app.api.updateAutopilot(plan);
        this.app.autopilot = data;
        this.dirty = false;
        this.render(data, true);
        this.app.renderChrome();
        const status = byId('ap-save-status');
        status.className = 'save-status';
        status.replaceChildren(icon('check'), 'Plan saved');
        toast(data.enabled ? 'Plan saved. Autopilot uses it from the next run.' : 'Plan saved. Turn autopilot on to start.', 'ok');
      } catch (err) {
        this.showErrors(err);
      }
    });
  }

  showErrors(err) {
    const errors = fieldErrors(err && err.body, 'body');
    const map = {
      regions: () => this.regions.setError(errors.get('regions')),
      professions: () => {
        const el = byId('ap-professions-error');
        el.textContent = errors.get('professions');
        el.hidden = false;
      },
      max_leads_per_campaign: () => this.fieldError('ap-max-leads', errors.get('max_leads_per_campaign')),
      daily_new_campaigns: () => this.fieldError('ap-daily', errors.get('daily_new_campaigns')),
      max_running: () => this.fieldError('ap-running', errors.get('max_running')),
      refresh_days: () => this.fieldError('ap-refresh', errors.get('refresh_days')),
      paid_budget_usd_per_day: () => this.fieldError('ap-budget', errors.get('paid_budget_usd_per_day')),
    };
    let placed = false;
    for (const [key, apply] of Object.entries(map)) {
      if (errors.has(key)) {
        apply();
        placed = true;
      }
    }
    if (!placed) {
      const box = clear(byId('ap-form-error'));
      box.append(icon('alert'), h('p', { text: err && err.message ? err.message : 'The plan could not be saved.' }));
      box.hidden = false;
    }
    const status = byId('ap-save-status');
    status.className = 'save-status save-status--bad';
    status.textContent = 'Not saved';
  }

  async toggle(next) {
    const ap = this.app.autopilot || {};
    if (next && (!(ap.regions || []).length || !(ap.professions || []).length) && !this.dirty) {
      toast('Add at least one region and one kind of business to the plan, then save it.', 'info');
      byId('ap-region-input').focus();
      return false;
    }
    try {
      const patch = { enabled: next };
      if (next && this.dirty) {
        const plan = this.readPlan();
        if (!plan) return false;
        Object.assign(patch, plan);
      }
      const data = await this.app.api.updateAutopilot(patch);
      this.app.autopilot = data;
      this.app.renderChrome();
      this.render(data, next && this.dirty);
      if (next && this.dirty) this.dirty = false;
      toast(next ? 'Autopilot is on. It starts the first due campaign within a minute or two.' : 'Autopilot is paused. Running campaigns finish what they started.', 'ok', 5000);
      return true;
    } catch (err) {
      this.showErrors(err);
      toast(err.message || 'Autopilot could not be changed.', 'danger');
      return false;
    }
  }

  async runNow(button) {
    await withBusy(button, async () => {
      try {
        const r = await this.app.api.runAutopilot();
        const started = Array.isArray(r && r.started) ? r.started : [];
        toast(r && r.message ? String(r.message) : started.length ? `Started ${plural(started.length, 'campaign')}.` : 'Nothing is due right now.', started.length ? 'ok' : 'info', 6000);
        await Promise.allSettled([this.load(false), this.app.loadCampaigns()]);
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  renderQueue(queue, data) {
    const host = clear(byId('ap-queue'));
    if (!queue.length) {
      host.append(emptyBlock({
        iconName: 'calendar', title: 'Nothing planned yet',
        text: (data.regions || []).length && (data.professions || []).length
          ? 'The queue fills in when autopilot next checks your plan.'
          : 'Add regions and kinds of business above; every combination becomes a campaign here.',
      }));
      return;
    }
    const rows = queue.slice(0, 50).map((q) => {
      const due = q.next_due_at ? new Date(q.next_due_at).getTime() : null;
      const dueText = !q.last_run_at ? 'Next up' : due && due <= Date.now() ? 'Due now' : q.next_due_at ? relativeTime(q.next_due_at) : '–';
      return h('tr', null,
        h('th', { scope: 'row', 'data-label': 'Region', text: q.region || '–' }),
        h('td', { 'data-label': 'Business', text: q.profession_label || this.app.professionLabel(q.profession) }),
        h('td', { 'data-label': 'Last run' }, q.last_run_at ? timeAgo(q.last_run_at, relativeTime(q.last_run_at), formatDateTime(q.last_run_at)) : 'Never'),
        h('td', { 'data-label': 'Next' }, h('span', { title: q.next_due_at ? formatDateTime(q.next_due_at) : null, text: dueText })),
        h('td', { 'data-label': 'Last result' }, q.last_campaign_id
          ? h('a', { href: `#/campaigns/${q.last_campaign_id}` }, q.last_status ? humanize(q.last_status) : 'Open')
          : h('span', { class: 'muted', text: q.last_status ? humanize(q.last_status) : '–' })));
    });
    host.append(h('div', { class: 'table-wrap table-wrap--flat' }, h('table', { class: 'table table--plain table--stack' },
      h('caption', { class: 'sr-only', text: 'Autopilot queue' }),
      h('thead', null, h('tr', null, ['Region', 'Business', 'Last run', 'Next', 'Last result'].map((t) => h('th', { scope: 'col', text: t })))),
      h('tbody', null, rows))));
    if (queue.length > 50) host.append(h('p', { class: 'help', text: `And ${formatCount(queue.length - 50)} more.` }));
  }

  renderHistory(history) {
    const host = clear(byId('ap-history'));
    if (!history.length) {
      host.append(h('p', { class: 'muted', text: 'What autopilot does appears here: campaigns started and finished, pitches written, and anything that held it back.' }));
      return;
    }
    host.append(h('ol', { class: 'timeline' }, history.slice(0, 50).map((item) => h('li', { class: 'timeline__item' },
      h('span', { class: ['timeline__dot', HISTORY_TONE[item.kind] && `timeline__dot--${HISTORY_TONE[item.kind]}`], 'aria-hidden': 'true' }),
      h('div', { class: 'timeline__body' },
        h('p', { class: 'timeline__title', text: item.message || humanize(item.kind) }),
        h('p', { class: 'timeline__meta' }, h('span', { text: humanize(item.kind) }), '·',
          timeAgo(item.at, relativeTime(item.at), formatDateTime(item.at)),
          item.campaign_id ? h('a', { href: `#/campaigns/${item.campaign_id}` }, 'Open campaign') : null))))));
  }
}

function tile(label, value) {
  return h('div', null, h('dt', { text: label }), h('dd', { text: value }));
}
