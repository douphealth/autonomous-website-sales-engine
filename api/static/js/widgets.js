// Reusable dashboard pieces: KPI cards, the region chip input, the profession picker and the
// settings form used by Setup, the welcome flow and the full settings list.

import { ApiError } from './api.js';
import { sparkline } from './charts.js';
import { append, byId, clear, confirmChoice, confirmDialog, h, icon, toast } from './dom.js';
import {
  approvalNotice, checkRegion, fieldErrors, friendlyBlockers, humanize, knownLiveBlockers, randomSecret, settingValue,
  truthy,
} from './helpers.js';

// ---------------------------------------------------------------------------------------------
// KPI card
// ---------------------------------------------------------------------------------------------

/**
 * A KPI card: {label, iconName, value (text), delta: {direction, text, title}, spark: [numbers],
 * tone: "money" | "spend" | "", index (animation order)}.
 */
export function kpiCard({ label, iconName, value, delta = null, spark = null, tone = '', index = 0, title = null }) {
  const arrow = delta && delta.direction === 'up' ? 'trend-up' : delta && delta.direction === 'down' ? 'trend-down' : null;
  return h('article', { class: ['kpi', tone && `kpi--${tone}`], vars: { '--i': index }, title },
    h('p', { class: 'kpi__label' }, h('span', { class: 'kpi__icon', 'aria-hidden': 'true' }, icon(iconName)), label),
    h('p', { class: 'kpi__value', text: value }),
    h('div', { class: 'kpi__foot' },
      delta ? h('span', { class: `kpi__delta kpi__delta--${delta.direction}`, title: delta.title || null },
        arrow ? icon(arrow) : null, delta.text) : h('span'),
      spark ? sparkline(spark) : null));
}

// ---------------------------------------------------------------------------------------------
// Regions: chips with add/remove and example suggestions
// ---------------------------------------------------------------------------------------------

const REGION_EXAMPLES = ['Austin, TX', 'Travis County, TX', '78701', 'Denver, CO', 'Maricopa County, AZ'];

export class ChipInput {
  /** prefix: element ids "<prefix>-regions", "-region-input", "-region-add", "-region-input-error", "-region-examples". */
  constructor(prefix, { onChange = null } = {}) {
    this.list = byId(`${prefix}-regions`);
    this.input = byId(`${prefix}-region-input`);
    this.addButton = byId(`${prefix}-region-add`);
    this.error = byId(`${prefix}-region-input-error`);
    this.examples = byId(`${prefix}-region-examples`);
    this.values = [];
    this.onChange = onChange;
    this.addButton.addEventListener('click', () => this.add(this.input.value));
    this.input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        this.add(this.input.value);
      } else if (e.key === 'Backspace' && !this.input.value && this.values.length) {
        this.remove(this.values.length - 1);
      }
    });
    this.input.addEventListener('input', () => this.setError(''));
  }

  set(values) {
    this.values = (Array.isArray(values) ? values : []).filter((v) => typeof v === 'string' && v.trim()).map((v) => v.trim());
    this.render();
  }

  setError(message) {
    this.error.textContent = message || '';
    this.error.hidden = !message;
    if (message) this.input.setAttribute('aria-invalid', 'true');
    else this.input.removeAttribute('aria-invalid');
  }

  add(text) {
    // Several at once: "Austin, TX; Dallas, TX" (a semicolon or a line break separates regions).
    const parts = String(text || '').split(/[;\n]/).map((p) => p.trim()).filter(Boolean);
    if (!parts.length) {
      this.setError('Type a city, county or ZIP code first.');
      return false;
    }
    for (const part of parts) {
      const checked = checkRegion(part, this.values);
      if (checked.error) {
        this.setError(checked.error);
        return false;
      }
      this.values.push(checked.value);
    }
    this.input.value = '';
    this.setError('');
    this.render();
    if (this.onChange) this.onChange(this.values);
    return true;
  }

  remove(index) {
    const [gone] = this.values.splice(index, 1);
    this.render();
    if (this.onChange) this.onChange(this.values);
    this.input.focus();
    if (gone) toast(`Removed ${gone} from the plan. Save to keep the change.`, 'info', 3000);
  }

  render() {
    clear(this.list);
    this.values.forEach((value, i) => {
      this.list.append(h('li', { class: 'chip-tag' }, icon('pin'), h('span', { class: 'chip-tag__text', text: value, title: value }),
        h('button', { class: 'chip-tag__remove', type: 'button', 'aria-label': `Remove ${value}`, onclick: () => this.remove(i) }, icon('x'))));
    });
    const left = REGION_EXAMPLES.filter((ex) => !this.values.some((v) => v.toLowerCase() === ex.toLowerCase())).slice(0, 3);
    clear(this.examples);
    if (left.length && this.values.length < 3) {
      append(this.examples, h('span', { text: 'Try:' }), left.map((ex) => h('button', {
        class: 'suggestion', type: 'button', onclick: () => this.add(ex),
      }, ex)));
    }
  }
}

// ---------------------------------------------------------------------------------------------
// Professions: a grid of checkbox cards
// ---------------------------------------------------------------------------------------------

export function renderProfessionPicker(host, professions, selected = [], { name = 'profession', onChange = null } = {}) {
  const chosen = new Set(Array.isArray(selected) ? selected : []);
  clear(host);
  const list = (Array.isArray(professions) ? professions : []).filter((p) => p && typeof p.key === 'string')
    .slice().sort((a, b) => String(a.label || a.key).localeCompare(String(b.label || b.key)));
  if (!list.length) {
    host.append(h('p', { class: 'muted', text: 'The kinds of business appear once the engine answers.' }));
    return;
  }
  for (const p of list) {
    host.append(h('label', { class: 'check-card' },
      h('input', { type: 'checkbox', name, value: p.key, checked: chosen.has(p.key), onchange: onChange }),
      h('span', { text: p.label || humanize(p.key) })));
  }
}

export function pickedProfessions(host) {
  return [...host.querySelectorAll('input[type="checkbox"]:checked')].map((el) => el.value);
}

// ---------------------------------------------------------------------------------------------
// Settings
// ---------------------------------------------------------------------------------------------

// Where a value comes from. Built-in defaults get no badge: it would only add noise.
const SOURCE_TEXT = { dashboard: 'Set here', environment: 'From settings file' };
// Secrets the owner invents rather than copies from a provider.
const SELF_MADE_SECRETS = new Set(['REPLY_WEBHOOK_SECRET']);
const NEED_TEXT = {
  live: 'Needed to go live', email: 'Needed to send email', payments: 'Needed to get paid',
  better_leads: 'Better leads', alerts: 'Alerts',
};

/**
 * Save settings from the dashboard. values: {KEY: value | null}. Turning DRY_RUN off asks first
 * and names what live means; when Setup already says live is not ready (and nothing else in the
 * save could change that), it does not ask and resolves {notReady: true, blockers} at once.
 * Resolves {ok, data, errors (Map), blockers, cancelled?, notReady?}; never throws.
 */
export async function saveSettings(app, values) {
  if (values.DRY_RUN === false) {
    if (typeof app.refreshSetup === 'function') await app.refreshSetup();
    const known = knownLiveBlockers(values, app.setup);
    if (known.length) {
      toast('Live sending is not ready yet: the steps still missing are listed with the setting.', 'info', 6000);
      return { ok: false, notReady: true, errors: new Map(), blockers: known };
    }
    const ok = await confirmLive(app);
    if (!ok) return { ok: false, cancelled: true, errors: new Map(), blockers: [] };
  }
  try {
    const data = await app.api.updateSettings(values);
    await app.settingsChanged(data);
    return { ok: true, data, errors: new Map(), blockers: [] };
  } catch (err) {
    const body = err instanceof ApiError ? err.body : null;
    const blockers = body && Array.isArray(body.blockers) ? body.blockers.map(String) : [];
    const errors = err instanceof ApiError && err.status === 422 ? fieldErrors(body) : new Map();
    if (blockers.length) {
      toast('Live sending is not ready yet: the steps still missing are listed with the setting.', 'danger', 6000);
    } else if (!errors.size) {
      toast(err.message || 'The settings could not be saved.', 'danger');
    }
    return { ok: false, errors, blockers, error: err };
  }
}

/** REQUIRE_APPROVAL as true/false, or null when the dashboard does not know it. */
function approvalRequired(app) {
  const value = app.settingValue ? app.settingValue('REQUIRE_APPROVAL') : null;
  if (value !== null && value !== undefined) return truthy(value);
  const fromConfig = app.config ? app.config.require_approval : null;
  return typeof fromConfig === 'boolean' ? fromConfig : null;
}

/**
 * The go-live confirmation: what live sending means, in plain words, including whether anyone
 * reviews the emails. When autopilot approves its own pitches, the dialog says so and offers to
 * turn that off (ticked by default); keeping it on needs a second, explicit confirmation.
 * Resolves true when the owner confirmed (and any change they chose was saved).
 */
export async function confirmLive(app) {
  const cap = app.settingValue ? app.settingValue('DAILY_SEND_CAP') : null;
  const approval = approvalNotice({ requireApproval: approvalRequired(app), autopilot: app.autopilot });
  const choice = await confirmChoice({
    title: 'Go live and send real emails?',
    body: [
      'From now on, approved pitches are really emailed to businesses, with your name, business and postal address in the footer.',
      'Sent emails cannot be recalled. You can switch back to dry run at any time.',
    ],
    details: [
      `At most ${cap ? `${cap} emails` : 'your daily limit of emails'} a day, on weekdays during business hours only.`,
      'Anyone who unsubscribed, opted out or is on your suppression list is never contacted.',
      approval.text,
    ],
    option: approval.offerTurnOff
      ? { label: 'Turn off automatic approval for autopilot, so every batch waits for my review', checked: true } : null,
    confirmLabel: 'Go live',
    tone: 'danger',
  });
  if (!choice.ok) return false;
  if (!approval.offerTurnOff) return true;
  if (choice.option) {
    try {
      app.autopilot = await app.api.updateAutopilot({ auto_approve: false });
      if (typeof app.renderChrome === 'function') app.renderChrome();
      toast('Automatic approval is off: every autopilot batch now waits for your review.', 'ok', 5000);
      return true;
    } catch (err) {
      toast(`Automatic approval could not be turned off, so you are still in dry run. ${err.message || ''}`.trim(), 'danger', 8000);
      return false;
    }
  }
  return confirmDialog({
    title: 'Send autopilot’s emails without reviewing them?',
    body: [
      'Autopilot approves the pitches it writes, so they are emailed to businesses without you reading them first.',
      'The send window, daily limit, opt-outs and suppression list still apply. You can turn automatic approval off on the Autopilot page at any time.',
    ],
    confirmLabel: 'Go live without review',
    tone: 'danger',
  });
}

/**
 * Why live sending is still off: the blockers in plain words, each with a "Show me" button when
 * onStep(stepKey) is given. Returns null when there is nothing to list.
 */
export function blockerNotice(blockers, { onStep = null, title = 'Still in practice mode. Before you can go live:' } = {}) {
  if (!Array.isArray(blockers) || !blockers.length) return null;
  const list = friendlyBlockers(blockers, { dropDryRun: true });
  const items = list.length ? list : [{ text: 'Finish the steps in Setup first.', step: null, original: '' }];
  return h('div', { class: 'alert alert--warn', role: 'alert' }, icon('alert'), h('div', null,
    h('p', { class: 'alert__title', text: title }),
    h('ul', { class: 'bullets golive__todo' }, items.map((b) => h('li', { title: b.original || null },
      h('span', { text: b.text }),
      onStep && b.step && b.step !== 'go_live'
        ? h('button', { class: 'btn btn--ghost btn--sm', type: 'button', onclick: () => onStep(b.step) }, 'Show me')
        : null)))));
}

/** The paid lookup providers whose keys are saved: "Brave", "Serper", "Google Places". */
export function paidSearchKeys(app) {
  const idx = app.settingsIdx instanceof Map ? app.settingsIdx : new Map();
  return [['BRAVE_API_KEY', 'Brave'], ['SERPER_API_KEY', 'Serper'], ['GOOGLE_PLACES_API_KEY', 'Google Places']]
    .filter(([key]) => idx.get(key) && idx.get(key).configured === true).map(([, name]) => name);
}

/**
 * A form for some settings fields (objects from GET /api/settings). onSaved(data) runs after a
 * successful save; onStep(stepKey) opens a Setup step from the go-live blockers. Returns {el, focus()}.
 */
export function settingsForm(app, fields, { idPrefix, submitLabel = 'Save', onSaved = null, onStep = null, compact = false } = {}) {
  const controls = [];
  const form = h('form', { class: 'form', novalidate: true });
  const grid = h('div', { class: compact ? 'form' : 'field-grid' });
  for (const field of fields) {
    if (!field || typeof field.key !== 'string') continue;
    const control = settingControl(app, field, `${idPrefix}-${field.key.toLowerCase().replace(/_/g, '-')}`, onSaved);
    controls.push(control);
    grid.append(control.el);
  }
  const notice = h('div', { class: 'form-notice' });
  const status = h('span', { class: 'save-status', role: 'status' });
  const submit = h('button', { class: 'btn btn--primary', type: 'submit' }, icon('check'), submitLabel);
  form.append(grid, notice, h('div', { class: 'form-actions' }, submit, status));
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    status.textContent = '';
    status.className = 'save-status';
    clear(notice);
    const values = {};
    let invalid = null;
    for (const c of controls) {
      c.setError('');
      const result = c.read();
      if (result.error) {
        c.setError(result.error);
        invalid = invalid || c;
      } else if (result.changed) {
        values[c.field.key] = result.value;
      }
    }
    if (invalid) {
      invalid.focus();
      return;
    }
    if (!Object.keys(values).length) {
      status.textContent = 'Nothing changed';
      return;
    }
    submit.disabled = true;
    submit.setAttribute('aria-busy', 'true');
    const result = await saveSettings(app, values);
    submit.disabled = false;
    submit.removeAttribute('aria-busy');
    if (result.ok) {
      status.replaceChildren(icon('check'), 'Saved');
      toast('Saved. The engine uses the new settings right away.', 'ok', 3500);
      if (onSaved) onSaved(result.data);
      return;
    }
    // Practice mode was not switched off (cancelled, not ready, or refused): show the switch as it
    // really is, so the form never claims live and a later save never sends DRY_RUN=false again.
    if (result.cancelled || result.notReady || result.blockers.length) {
      for (const c of controls) {
        if (c.field.key === 'DRY_RUN') c.reset();
      }
    }
    status.className = 'save-status save-status--bad';
    if (result.cancelled) {
      status.textContent = 'Not saved: still in practice mode';
      return;
    }
    for (const c of controls) {
      if (result.errors.has(c.field.key)) c.setError(result.errors.get(c.field.key));
    }
    const first = controls.find((c) => result.errors.has(c.field.key));
    if (first) first.focus();
    append(notice, blockerNotice(result.blockers, { onStep }));
    status.textContent = result.blockers.length ? 'Not saved: still in practice mode' : 'Not saved';
  });
  return { el: form, focus: () => (controls[0] ? controls[0].focus() : null), controls };
}

/** One setting: label, source, the input (secret inputs never show the saved value), errors. */
export function settingControl(app, field, id, onSaved = null) {
  const type = field.type || 'text';
  const errorId = `${id}-error`;
  const helpId = `${id}-help`;
  const error = h('p', { id: errorId, class: 'field-error', hidden: true });
  const described = [field.help ? helpId : null, errorId].filter(Boolean).join(' ');
  let input;
  if (type === 'bool') {
    input = h('input', { id, type: 'checkbox', checked: truthy(field.value), 'aria-describedby': described });
  } else if (type === 'select') {
    input = h('select', { id, 'aria-describedby': described },
      (Array.isArray(field.options) ? field.options : []).map((o) => h('option', { value: String(o.value), text: o.label || String(o.value) })));
    if (field.value !== null && field.value !== undefined) input.value = String(field.value);
  } else if (type === 'textarea') {
    input = h('textarea', { id, rows: '2', maxlength: '2000', placeholder: field.placeholder || null, 'aria-describedby': described });
    input.value = field.value === null || field.value === undefined ? '' : String(field.value);
  } else {
    const htmlType = type === 'secret' ? 'password' : type === 'email' ? 'email' : type === 'url' ? 'url' : type === 'number' ? 'number' : 'text';
    input = h('input', {
      id, type: htmlType, autocomplete: type === 'secret' ? 'new-password' : 'off', spellcheck: 'false', maxlength: '2000',
      inputmode: type === 'number' ? 'decimal' : type === 'url' ? 'url' : type === 'email' ? 'email' : null,
      placeholder: type === 'secret' && field.configured ? 'Saved (hidden). Type to replace.' : (field.placeholder || null),
      'aria-describedby': described,
    });
    if (type !== 'secret') input.value = field.value === null || field.value === undefined ? '' : String(field.value);
  }
  const source = field.source && SOURCE_TEXT[field.source]
    ? h('span', { class: `setting__source setting__source--${field.source}`, text: SOURCE_TEXT[field.source] }) : null;
  const saved = type === 'secret' && field.configured ? h('span', { class: 'setting__saved' }, icon('check'), 'Saved') : null;
  const needs = (Array.isArray(field.required_for) ? field.required_for : []).map((r) => NEED_TEXT[r]).filter(Boolean);
  const label = h('label', { for: id, class: 'setting__label' }, field.label || humanize(field.key), saved, source);
  const canClear = field.source === 'dashboard';
  const clearButton = canClear ? h('button', {
    class: 'btn btn--ghost btn--sm', type: 'button', 'aria-label': `Clear ${field.label || field.key}`,
    onclick: async (e) => {
      const ok = await confirmDialog({
        title: `Clear ${field.label || field.key}?`,
        body: field.source === 'dashboard' && type === 'secret'
          ? 'The saved value is deleted from the engine. If the settings file has a value, that one is used again.'
          : 'The value set here is removed. The settings file value or the default applies again.',
        confirmLabel: 'Clear', tone: 'danger',
      });
      if (!ok) return;
      const button = e.currentTarget;
      button.disabled = true;
      const result = await saveSettings(app, { [field.key]: null });
      button.disabled = false;
      if (result.ok) {
        toast(`${field.label || field.key} cleared.`, 'ok', 3000);
        if (onSaved) onSaved(result.data);
      }
    },
  }, icon('trash'), 'Clear') : null;
  // Secrets the owner makes up (not ones a provider hands out) get a Generate button: a random
  // value goes into the password box and is sent once on Save. It is never shown or stored here.
  const generateButton = type === 'secret' && SELF_MADE_SECRETS.has(field.key) ? h('button', {
    class: 'btn btn--ghost btn--sm', type: 'button', 'aria-label': `Generate a new ${field.label || field.key}`,
    onclick: () => {
      input.value = randomSecret();
      control.setError('');
      toast('A new random secret is ready. Press Save to keep it.', 'ok', 4000);
    },
  }, icon('refresh'), 'Generate') : null;
  const body = type === 'bool'
    ? h('div', { class: 'setting setting--bool' }, input, label,
      field.help ? h('p', { id: helpId, class: 'help', text: field.help }) : null, error)
    : h('div', { class: 'setting' }, label,
      h('div', { class: 'setting__row' }, input, generateButton, clearButton),
      field.help ? h('p', { id: helpId, class: 'help', text: field.help }) : null,
      needs.length ? h('p', { class: 'setting__need', text: needs.join(' · ') }) : null,
      error);
  if (type === 'textarea') body.classList.add('field--wide');
  const control = {
    field,
    el: body,
    focus: () => input.focus(),
    /** Back to the value the engine has (secrets: empty, the saved one stays). */
    reset() {
      if (type === 'bool') input.checked = truthy(field.value);
      else if (type === 'select') {
        if (field.value !== null && field.value !== undefined) input.value = String(field.value);
      } else input.value = type === 'secret' || field.value === null || field.value === undefined ? '' : String(field.value);
      control.setError('');
    },
    setError(message) {
      error.textContent = message || '';
      error.hidden = !message;
      if (message) input.setAttribute('aria-invalid', 'true');
      else input.removeAttribute('aria-invalid');
    },
    read() {
      const raw = type === 'bool' ? input.checked : input.value;
      const result = settingValue(field, raw);
      if (result.error) return result;
      if (result.skip) return { changed: false };
      const before = type === 'bool' ? truthy(field.value) : field.value;
      const empty = before === null || before === undefined || before === '';
      const same = type === 'secret' ? false
        : type === 'number' ? (result.value === null ? empty : !empty && Number(before) === result.value)
          : type === 'bool' ? before === result.value
            : (before === null || before === undefined ? '' : String(before)) === (result.value === null ? '' : String(result.value));
      return { changed: !same, value: result.value };
    },
  };
  if (type === 'secret') input.addEventListener('input', () => control.setError(''));
  return control;
}
