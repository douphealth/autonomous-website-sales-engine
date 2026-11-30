// First-run welcome: three steps, each saved as soon as it is done, all skippable.
// (1) business details (settings), (2) regions and kinds of business (autopilot plan),
// (3) turn on autopilot in dry run.

import { byId, clear, getPref, h, setPref, toast, withBusy } from './dom.js';
import { fieldErrors } from './helpers.js';
import { ChipInput, pickedProfessions, renderProfessionPicker } from './widgets.js';

const BUSINESS_FIELDS = [
  ['wl-business', 'OPERATOR_BUSINESS_NAME'],
  ['wl-sender', 'OPERATOR_SENDER_NAME'],
  ['wl-address', 'OPERATOR_POSTAL_ADDRESS'],
  ['wl-email', 'OPERATOR_REPLY_EMAIL'],
];

export class WelcomeFlow {
  constructor(app, { onDone }) {
    this.app = app;
    this.onDone = onDone;
    this.step = 1;
    this.regions = new ChipInput('wl');
    byId('welcome-1').addEventListener('submit', (e) => {
      e.preventDefault();
      this.saveBusiness();
    });
    byId('welcome-2').addEventListener('submit', (e) => {
      e.preventDefault();
      this.savePlan();
    });
    byId('welcome-3-go').addEventListener('click', (e) => this.enable(e.currentTarget));
    byId('welcome-skip').addEventListener('click', () => this.finish(false));
    for (const button of document.querySelectorAll('[data-welcome-next]')) {
      button.addEventListener('click', () => this.go(Number(button.dataset.welcomeNext)));
    }
  }

  /** First run: no campaigns, setup not finished, autopilot not on, and not skipped before. */
  shouldShow() {
    const { app } = this;
    if (getPref('welcomeDone')) return false;
    if (!app.campaignsLoaded || app.campaigns.length) return false;
    if (app.autopilot && app.autopilot.enabled) return false;
    return !app.setup || Number(app.setup.score) < 100;
  }

  get visible() {
    return !byId('welcome').hidden;
  }

  open() {
    byId('welcome').hidden = false;
    for (const [id, key] of BUSINESS_FIELDS) {
      const el = byId(id);
      if (!el.value) el.value = this.app.settingValue(key) || '';
    }
    const ap = this.app.autopilot || {};
    this.regions.set(ap.regions || []);
    renderProfessionPicker(byId('wl-professions'), this.app.professions, ap.professions || []);
    this.go(this.step, false);
  }

  close() {
    byId('welcome').hidden = true;
  }

  go(step, focus = true) {
    this.step = Math.max(1, Math.min(3, step));
    for (const n of [1, 2, 3]) byId(`welcome-${n}`).hidden = n !== this.step;
    for (const item of byId('welcome-steps').children) {
      const n = Number(item.dataset.step);
      item.classList.toggle('is-current', n === this.step);
      item.classList.toggle('is-done', n < this.step);
      if (n === this.step) item.setAttribute('aria-current', 'step');
      else item.removeAttribute('aria-current');
    }
    if (focus) byId(`welcome-${this.step}-title`).focus();
  }

  fieldError(id, message) {
    const el = byId(`${id}-error`);
    el.textContent = message || '';
    el.hidden = !message;
    if (message) byId(id).setAttribute('aria-invalid', 'true');
    else byId(id).removeAttribute('aria-invalid');
  }

  async saveBusiness() {
    const values = {};
    for (const [id, key] of BUSINESS_FIELDS) {
      this.fieldError(id, '');
      const value = byId(id).value.trim();
      if (value && value !== (this.app.settingValue(key) || '')) values[key] = value;
    }
    const email = byId('wl-email').value.trim();
    if (email && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      this.fieldError('wl-email', 'Enter an email address, for example hello@example.com.');
      byId('wl-email').focus();
      return;
    }
    const box = byId('welcome-1-error');
    box.hidden = true;
    if (!Object.keys(values).length) {
      this.go(2);
      return;
    }
    await withBusy(byId('welcome-1-save'), async () => {
      try {
        const data = await this.app.api.updateSettings(values);
        await this.app.settingsChanged(data);
        toast('Business details saved.', 'ok', 3000);
        this.go(2);
      } catch (err) {
        const errors = fieldErrors(err.body);
        let placed = false;
        for (const [id, key] of BUSINESS_FIELDS) {
          if (errors.has(key)) {
            this.fieldError(id, errors.get(key));
            placed = true;
          }
        }
        if (!placed) {
          clear(box).append(h('p', { text: err.status === 404
            ? 'Your engine is older than this dashboard and cannot save settings yet. Skip this step, or update the engine.'
            : err.message || 'The details could not be saved.' }));
          box.hidden = false;
        }
      }
    });
  }

  async savePlan() {
    const box = byId('welcome-2-error');
    box.hidden = true;
    byId('wl-professions-error').hidden = true;
    if (byId('wl-region-input').value.trim() && !this.regions.add(byId('wl-region-input').value)) return;
    const regions = [...this.regions.values];
    const professions = pickedProfessions(byId('wl-professions'));
    if (!regions.length) {
      this.regions.setError('Add at least one region, for example your own city.');
      byId('wl-region-input').focus();
      return;
    }
    if (!professions.length) {
      const err = byId('wl-professions-error');
      err.textContent = 'Pick at least one kind of business.';
      err.hidden = false;
      const first = byId('wl-professions').querySelector('input');
      if (first) first.focus();
      return;
    }
    await withBusy(byId('welcome-2-save'), async () => {
      try {
        this.app.autopilot = await this.app.api.updateAutopilot({ regions, professions });
        this.app.renderChrome();
        toast('Plan saved.', 'ok', 3000);
        this.go(3);
      } catch (err) {
        clear(box).append(h('p', { text: err.status === 404
          ? 'Your engine is older than this dashboard and has no autopilot yet. You can still start campaigns by hand from Campaigns.'
          : err.message || 'The plan could not be saved.' }));
        box.hidden = false;
      }
    });
  }

  async enable(button) {
    const box = byId('welcome-3-error');
    box.hidden = true;
    await withBusy(button, async () => {
      try {
        this.app.autopilot = await this.app.api.updateAutopilot({ enabled: true });
        this.app.renderChrome();
        toast('Autopilot is on, in dry run. The first campaign starts within a minute or two.', 'ok', 8000);
        this.finish(true);
      } catch (err) {
        clear(box).append(h('p', { text: err.message || 'Autopilot could not be turned on.' }));
        box.hidden = false;
      }
    });
  }

  finish(completed) {
    setPref('welcomeDone', completed ? 'done' : 'skipped');
    this.close();
    if (this.onDone) this.onDone();
  }
}
