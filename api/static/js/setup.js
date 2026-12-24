// Setup page: one service at a time (js/services.js) and, below it, a progress ring, the checklist (each step expands to why, how and its own settings),
// the guarded go-live switch, and every dashboard-editable setting grouped below.

import { append, byId, clear, errorState, extLink, h, icon, skeleton, switchControl, toast } from './dom.js';
import { friendlyBlockers, knownLiveBlockers, paidKeyBudgetHint, settingsIndex, splitSteps } from './helpers.js';
import { progressRing } from './charts.js';
import { Services } from './services.js';
import { blockerNotice, confirmLive, paidSearchKeys, saveSettings, settingsForm } from './widgets.js';

const STATUS = {
  done: ['Done', 'ok', 'check'],
  todo: ['To do', 'neutral', 'chevron-right'],
  optional: ['Optional', 'muted', 'plus'],
  warning: ['Check this', 'warn', 'alert'],
};

export class SetupView {
  constructor(app) {
    this.app = app;
    this.expanded = new Set();
    this.openGroups = new Set();
    this.initialized = false;
    this.services = new Services(app, this);
  }

  heading() {
    return byId('setup-title');
  }

  async show() {
    if (!this.app.setup) {
      clear(byId('setup-list')).append(skeleton('rows', 6));
      clear(byId('settings-groups')).append(skeleton('rows', 4));
    } else {
      this.render();
    }
    await this.load();
  }

  async load() {
    const [setup, settings] = await Promise.allSettled([this.app.api.setup(), this.app.api.settings()]);
    const errorHost = clear(byId('setup-error'));
    if (setup.status === 'fulfilled') this.app.setup = setup.value;
    if (settings.status === 'fulfilled' && settings.value && Array.isArray(settings.value.groups)) {
      this.app.settings = settings.value;
      this.app.settingsIdx = settingsIndex(settings.value);
    }
    if (setup.status === 'rejected' && !this.app.setup) {
      errorHost.append(errorState(setup.reason, () => this.load(), { what: 'the setup checklist' }));
    }
    this.settingsError = settings.status === 'rejected' ? settings.reason : null;
    this.app.renderChrome();
    this.render();
  }

  /** After a save: saveSettings() already refreshed the configuration; fetch the checklist and settings again. */
  async reload() {
    await this.load();
  }

  render() {
    const s = this.app.setup;
    if (s) {
      const items = (Array.isArray(s.items) ? s.items : []).map((item) => this.adjust(item));
      if (!this.initialized) {
        const first = items.find((i) => i.status === 'todo' || i.status === 'warning');
        if (first) this.expanded.add(first.key);
        this.initialized = true;
      }
      clear(byId('setup-ring')).append(progressRing(s.score));
      const done = Number(s.done) || 0;
      const total = Number(s.total) || items.length;
      byId('setup-headline').textContent = Number(s.score) >= 100 ? 'Everything is set up' : `${done} of ${total} steps done`;
      byId('setup-sub').textContent = s.live_ready
        ? 'You can go live whenever you are ready.'
        : this.app.live ? 'Live sending is on.' : 'You are in dry run: practise safely while you finish the steps below.';
      const list = clear(byId('setup-list'));
      for (const item of items) list.append(this.item(item, s));
      this.services.render();
    }
    this.renderSettings();
  }

  fieldsFor(keys) {
    return (Array.isArray(keys) ? keys : []).map((k) => this.app.settingsIdx.get(k)).filter(Boolean);
  }

  /**
   * A saved Brave or Serper key marks "Improve lead quality" done, but autopilot campaigns use it
   * only within autopilot's paid search budget, and the default budget is $0. Flag that here.
   */
  adjust(item) {
    if (!item || item.key !== 'better_leads' || item.status !== 'done') return item;
    const ap = this.app.autopilot;
    if (!ap || !ap.enabled) return item;
    const note = paidKeyBudgetHint(paidSearchKeys(this.app).filter((name) => name !== 'Google Places'), ap.paid_budget_usd_per_day);
    return note ? { ...item, status: 'warning', note } : item;
  }

  item(item, setup) {
    const [label, tone, iconName] = STATUS[item.status] || STATUS.todo;
    const open = this.expanded.has(item.key);
    const bodyId = `setup-body-${item.key}`;
    const headId = `setup-head-${item.key}`;
    const head = h('button', {
      class: 'setup-item__head', type: 'button', id: headId, 'aria-expanded': String(open), 'aria-controls': open ? bodyId : null,
      onclick: () => {
        if (this.expanded.has(item.key)) this.expanded.delete(item.key);
        else this.expanded.add(item.key);
        this.render();
        const again = document.getElementById(headId);
        if (again) again.focus();
      },
    },
    h('span', { class: 'setup-item__status', 'aria-hidden': 'true' }, icon(iconName)),
    h('span', null, h('span', { class: 'setup-item__title', text: item.title || item.key }),
      item.why ? h('span', { class: 'setup-item__why', text: item.why }) : null),
    h('span', { class: `pill pill--${tone}`, text: label }),
    h('span', { class: 'setup-item__chev', 'aria-hidden': 'true' }, icon('chevron-down')));
    const li = h('li', { class: ['setup-item', `setup-item--${item.status}`] }, head);
    if (!open) return li;

    const body = h('div', { class: 'setup-item__body', id: bodyId });
    if (item.note) {
      body.append(h('div', { class: 'alert alert--warn' }, icon('alert'), h('div', null,
        h('p', { text: item.note }),
        h('p', null, h('a', { class: 'btn btn--sm', href: '#/autopilot' }, icon('bolt'), 'Set the budget on the Autopilot page')))));
    }
    // The go-live card lists its blockers itself, so its long "First: ..." text would repeat them.
    const repeat = item.key === 'go_live' && !this.app.live && Array.isArray(setup.live_blockers) && setup.live_blockers.length;
    const steps = repeat ? [] : splitSteps(item.how);
    if (steps.length > 1) body.append(h('ol', { class: 'setup-item__how' }, steps.map((t) => h('li', { text: t }))));
    else if (steps.length) body.append(h('p', { class: 'muted', text: steps[0] }));

    if (item.key === 'go_live') body.append(this.goLive(setup));
    else if (item.key === 'autopilot') {
      body.append(h('div', { class: 'form-actions' }, h('a', { class: 'btn btn--primary', href: '#/autopilot' }, icon('bolt'), 'Open autopilot')));
    } else {
      const fields = this.fieldsFor(item.settings);
      if (fields.length) {
        body.append(settingsForm(this.app, fields, {
          idPrefix: `setup-${item.key}`, submitLabel: 'Save', compact: fields.length < 2,
          onSaved: () => this.reload(), onStep: (step) => this.openStep(step),
        }).el);
      } else if ((item.settings || []).length && this.settingsError) {
        body.append(errorState(this.settingsError, () => this.load(), { what: 'settings' }));
      }
    }
    if (item.link) body.append(h('p', { class: 'help' }, extLink(item.link, 'Read the official guide')));
    li.append(body);
    return li;
  }

  goLive(setup) {
    const live = this.app.live;
    const blockers = friendlyBlockers(setup.live_blockers, { dropDryRun: true });
    const wrap = h('div', { class: 'golive' });
    if (!live && blockers.length) {
      append(wrap, blockerNotice(setup.live_blockers, { onStep: (step) => this.openStep(step), title: 'Before you can go live' }));
    }
    const sw = switchControl({
      checked: live, label: 'Live sending', size: 'lg',
      onChange: async (next) => {
        if (next) {
          // Not ready: say what is missing instead of asking "Go live?" and then being refused.
          await this.app.refreshSetup();
          const missing = friendlyBlockers(knownLiveBlockers({ DRY_RUN: false }, this.app.setup), { dropDryRun: true });
          if (missing.length) {
            toast(`Not yet: ${missing.map((b) => b.text).join(' ')}`, 'info', 10000);
            return false;
          }
          const ok = await confirmLive(this.app);
          if (!ok) return false;
          try {
            const data = await this.app.api.updateSettings({ DRY_RUN: false });
            await this.app.settingsChanged(data);
            toast('You are live. Approved pitches are now emailed to businesses.', 'ok', 8000);
            await this.load();
            return true;
          } catch (err) {
            const list = friendlyBlockers(err && err.body && err.body.blockers, { dropDryRun: true });
            toast(list.length ? `Not yet: ${list.map((b) => b.text).join(' ')}` : err.message, 'danger', 10000);
            await this.load();
            return false;
          }
        }
        const result = await saveSettings(this.app, { DRY_RUN: true });
        if (result.ok) {
          toast('Back in dry run. Nothing is sent until you go live again.', 'ok');
          await this.load();
        }
        return result.ok;
      },
    });
    wrap.append(h('div', { class: 'golive__switch' }, sw,
      h('div', { class: 'golive__label' },
        h('strong', { text: live ? 'Live sending is on' : 'Practice mode (dry run) is on' }),
        h('span', { class: 'help', text: live
          ? 'Approved pitches are emailed to businesses within your send window and daily limit.'
          : setup.live_ready ? 'Everything is ready. Switch on to start sending real emails.'
            : 'Finish the steps above to unlock live sending.' }))));
    return wrap;
  }

  /** Expand one checklist step or settings group ("group:<key>") and bring it into view. */
  openStep(key) {
    let head;
    byId('setup-more').open = true;
    if (key.startsWith('group:')) {
      const group = key.slice('group:'.length);
      this.openGroups.add(group);
      this.renderSettings();
      head = document.getElementById(`settings-head-${group}`);
    } else {
      this.expanded.add(key);
      this.render();
      head = document.getElementById(`setup-head-${key}`);
    }
    if (!head) return;
    head.scrollIntoView({ block: 'start', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
    head.focus({ preventScroll: true });
  }

  renderSettings() {
    const host = clear(byId('settings-groups'));
    const data = this.app.settings;
    if (!data) {
      host.append(this.settingsError ? errorState(this.settingsError, () => this.load(), { what: 'dashboard settings' })
        : skeleton('rows', 3));
      return;
    }
    const enc = data.encryption || {};
    if (enc.ready === false) {
      host.append(h('div', { class: 'alert alert--warn' }, icon('alert'),
        h('p', { text: 'Keys and passwords cannot be stored securely yet, so the engine refuses them here. Restart the engine; if this stays, set SECRET_KEY in its settings file.' })));
    }
    for (const group of Array.isArray(data.groups) ? data.groups : []) {
      const open = this.openGroups.has(group.key);
      const bodyId = `settings-body-${group.key}`;
      const card = h('section', { class: 'card settings-group', 'aria-labelledby': `settings-head-${group.key}` });
      card.append(h('button', {
        class: 'settings-group__head', type: 'button', id: `settings-head-${group.key}`, 'aria-expanded': String(open), 'aria-controls': open ? bodyId : null,
        onclick: () => {
          if (this.openGroups.has(group.key)) this.openGroups.delete(group.key);
          else this.openGroups.add(group.key);
          this.renderSettings();
          const again = document.getElementById(`settings-head-${group.key}`);
          if (again) again.focus();
        },
      }, h('span', null, h('span', { class: 'settings-group__title', text: group.title || group.key }),
        group.description ? h('span', { class: 'settings-group__desc', text: group.description }) : null),
      icon('chevron-down')));
      if (open) {
        const fields = Array.isArray(group.fields) ? group.fields : [];
        card.append(h('div', { class: 'settings-group__body', id: bodyId },
          settingsForm(this.app, fields, {
            idPrefix: `set-${group.key}`, submitLabel: `Save ${String(group.title || 'settings').toLowerCase()}`,
            onSaved: () => this.reload(), onStep: (step) => this.openStep(step),
          }).el));
      }
      host.append(card);
    }
    if (enc.ready) {
      host.append(h('p', { class: 'help', text: enc.key_source === 'env'
        ? 'Saved keys are encrypted with SECRET_KEY from the engine settings.'
        : 'Saved keys are encrypted with a key file kept next to the engine database. Back up that file together with the database.' }));
    }
  }
}
