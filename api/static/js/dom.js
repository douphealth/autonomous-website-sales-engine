// DOM building blocks. API data only ever reaches the page as text nodes (textContent) or as
// attribute values set one by one; links and sources pass safeLink() first. No HTML strings are
// parsed anywhere in the UI, so the page works under a strict Content-Security-Policy.

import { humanize, safeHttpUrl } from './helpers.js';

const BLOCKED_ATTRIBUTES = new Set(['style', 'srcdoc', 'formaction', 'action', 'xlink:href']);

/**
 * The value when it may go into an href or src: an absolute http(s) URL, an in-app hash route,
 * or a tel: link made by telHref(). Anything else (javascript:, data:, relative paths) is null.
 */
export function safeLink(value) {
  if (typeof value !== 'string') return null;
  if (/^#\/[A-Za-z0-9/_-]*$/.test(value)) return value;
  if (/^tel:\+?[0-9]{3,15}$/.test(value)) return value;
  return safeHttpUrl(value);
}

/** Append children: nodes as they are, strings and numbers as text, arrays flattened. */
export function append(parent, ...children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false || child === true) continue;
    parent.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return parent;
}

/**
 * Create an element. props: class, text, dataset, vars (CSS custom properties), on<Event>
 * handlers, href/src (checked with safeLink) and plain attributes (true -> empty attribute).
 */
export function h(tag, props = null, ...children) {
  const el = document.createElement(tag);
  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === 'class') el.className = Array.isArray(value) ? value.filter(Boolean).join(' ') : value;
      else if (key === 'text') el.textContent = String(value);
      else if (key === 'dataset') Object.assign(el.dataset, value);
      else if (key === 'vars') {
        for (const [name, v] of Object.entries(value)) el.style.setProperty(name, String(v));
      } else if (key.startsWith('on')) {
        if (typeof value === 'function') el.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (key === 'href' || key === 'src') {
        const safe = safeLink(value);
        if (safe) el.setAttribute(key, safe);
      } else if (!BLOCKED_ATTRIBUTES.has(key.toLowerCase())) {
        el.setAttribute(key, value === true ? '' : String(value));
      }
    }
  }
  return append(el, children);
}

export function clear(el) {
  el.replaceChildren();
  return el;
}

export function byId(id) {
  const el = document.getElementById(id);
  if (!el) throw new Error(`missing #${id}`);
  return el;
}

/** An SVG icon cloned from the sprite in index.html. */
export function icon(name, extraClass = '') {
  const tpl = document.getElementById('tpl-icon');
  const svg = tpl.content.firstElementChild.cloneNode(true);
  svg.querySelector('use').setAttribute('href', `#i-${name}`);
  if (extraClass) svg.classList.add(extraClass);
  return svg;
}

/** An external link that opens in a new tab without a referrer or opener; text if unsafe. */
export function extLink(url, text, className = 'link') {
  const safe = safeHttpUrl(url);
  if (!safe) return h('span', { class: 'muted', text: text || url || '' });
  return h('a', { class: className, href: safe, target: '_blank', rel: 'noopener noreferrer',
    referrerpolicy: 'no-referrer' }, text || safe, icon('external', 'icon--inline'));
}

const TONES = {
  // campaign status
  CREATED: 'neutral', RUNNING: 'info', COMPLETED: 'ok', FAILED: 'danger', CANCELLED: 'muted',
  // lead state
  DISCOVERED: 'neutral', VERIFYING: 'info', ACTIVE_NO_SITE: 'accent', PREVIEW_BUILT: 'accent',
  ENRICHED: 'accent', OUTREACH_QUEUED: 'warn', PITCHED: 'ok', REPLIED: 'ok', CLOSED: 'ok-strong',
  DISQUALIFIED: 'muted',
  // website status
  NO_SITE: 'ok', POOR_SITE: 'ok', SOCIAL_ONLY: 'ok', BROKEN_SITE: 'warn', PARKED: 'warn', UNRESOLVED: 'neutral',
  UNKNOWN: 'neutral', VERIFIED_SITE: 'muted',
  // message status
  QUEUED: 'warn', APPROVED: 'info', SENT_DRY_RUN: 'neutral', SENT: 'ok', BLOCKED: 'danger',
};

export function toneFor(code) {
  return TONES[code] || 'neutral';
}

/** A status pill with a human label; the raw code stays available as a tooltip. */
export function pill(code, label = humanize(code), tone = toneFor(code)) {
  return h('span', { class: `pill pill--${tone}`, title: code && label !== code ? String(code) : null }, label);
}

/** A <dl> from [term, value] pairs; empty values are skipped. */
export function kvList(pairs, className = 'kv') {
  const dl = h('dl', { class: className });
  for (const [term, value] of pairs) {
    if (value === null || value === undefined || value === '') continue;
    dl.append(h('div', { class: 'kv__row' }, h('dt', { text: term }), h('dd', null, value)));
  }
  return dl;
}

/** A horizontal meter 0-100 for scores (decorative bar plus the number as text). */
export function scoreBar(value, label) {
  const n = Number(value);
  if (value === null || value === undefined || !Number.isFinite(n)) {
    return h('span', { class: 'score score--empty', title: `${label}: not scored` }, '–');
  }
  const tone = n >= 70 ? 'high' : n >= 40 ? 'mid' : 'low';
  return h('span', { class: `score score--${tone}`, title: `${label}: ${n} of 100` },
    h('span', { class: 'score__num', text: String(Math.round(n)) }),
    h('span', { class: 'score__bar', 'aria-hidden': 'true' },
      h('span', { class: 'score__fill', vars: { '--pct': `${Math.max(0, Math.min(100, n))}%` } })));
}

export function emptyState(title, text, ...extra) {
  return h('div', { class: 'empty-inline' }, h('p', { class: 'empty-inline__title', text: title }),
    text ? h('p', { class: 'muted', text }) : null, ...extra);
}

// ---------------------------------------------------------------------------------------------
// Toasts, announcements and the confirmation dialog
// ---------------------------------------------------------------------------------------------

/** action: {label, run} adds one button (Undo). */
export function toast(message, tone = 'info', timeoutMs = 6000, action = null) {
  const host = document.getElementById('toasts');
  if (!host) return;
  const close = h('button', { class: 'toast__close', type: 'button', 'aria-label': 'Dismiss notification' },
    icon('x'));
  const node = h('div', { class: `toast toast--${tone}`, role: tone === 'danger' ? 'alert' : 'status' },
    icon(tone === 'danger' ? 'alert' : tone === 'ok' ? 'check' : 'info'), h('p', { text: message }),
    action ? h('button', { class: 'btn btn--sm toast__action', type: 'button', onclick: () => { node.remove(); action.run(); } }, action.label) : null,
    close);
  const remove = () => node.remove();
  close.addEventListener('click', remove);
  host.append(node);
  while (host.children.length > 4) host.firstElementChild.remove();
  if (timeoutMs) setTimeout(remove, timeoutMs);
}

let lastAnnouncement = 0;
/** Polite screen-reader announcement, at most one every few seconds unless forced. */
export function announce(text, force = false) {
  const el = document.getElementById('live-announcer');
  if (!el) return;
  const now = Date.now();
  if (!force && now - lastAnnouncement < 5000) return;
  lastAnnouncement = now;
  el.textContent = text;
}

/**
 * Ask for confirmation in the shared modal dialog, optionally with one checkbox (option: {label,
 * checked}). Resolves {ok, option}: ok is true only when the confirm button is pressed (Escape,
 * Cancel or closing the dialog give false); option is whether the checkbox was ticked.
 */
export function confirmChoice({ title, body, confirmLabel = 'Confirm', tone = 'primary', details = [], option = null }) {
  const dialog = byId('confirm-dialog');
  byId('cd-title').textContent = title;
  const bodyEl = clear(byId('cd-body'));
  append(bodyEl, ...(Array.isArray(body) ? body : [body]).map((p) => h('p', { text: p })));
  if (details.length) bodyEl.append(h('ul', { class: 'bullets' }, details.map((d) => h('li', { text: d }))));
  const box = option ? h('input', { type: 'checkbox', checked: Boolean(option.checked) }) : null;
  if (box) bodyEl.append(h('label', { class: 'check modal__option' }, box, h('span', { text: option.label })));
  const ok = byId('cd-confirm');
  ok.textContent = confirmLabel;
  ok.className = `btn btn--${tone}`;
  dialog.returnValue = '';
  return new Promise((resolve) => {
    const onClose = () => {
      if (dialog.open) return; // a late close event from an earlier dialog
      dialog.removeEventListener('close', onClose);
      resolve({ ok: dialog.returnValue === 'confirm', option: box ? box.checked : false });
    };
    dialog.addEventListener('close', onClose);
    dialog.showModal();
    byId('cd-cancel').focus();
  });
}

/** confirmChoice without a checkbox: resolves true only when the confirm button is pressed. */
export async function confirmDialog(options) {
  const { ok } = await confirmChoice({ ...options, option: null });
  return ok;
}

/** Run an async action with the button disabled and marked busy. */
export async function withBusy(button, action) {
  if (!button || button.disabled) return undefined;
  button.disabled = true;
  button.setAttribute('aria-busy', 'true');
  try {
    return await action();
  } finally {
    button.disabled = false;
    button.removeAttribute('aria-busy');
  }
}

// ---------------------------------------------------------------------------------------------
// SVG, loading and error states, small controls
// ---------------------------------------------------------------------------------------------

const SVG_NS = 'http://www.w3.org/2000/svg';
const SVG_BLOCKED = new Set(['style', 'href', 'xlink:href', 'onload', 'onclick']);

/** Create an SVG element with attributes (no style, no links, no handlers) and children. */
export function svg(tag, attrs = null, ...children) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') el.setAttribute('class', Array.isArray(value) ? value.filter(Boolean).join(' ') : value);
    else if (key === 'text') el.textContent = String(value);
    else if (!SVG_BLOCKED.has(key.toLowerCase()) && !key.toLowerCase().startsWith('on')) el.setAttribute(key, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

/** Placeholder blocks shown while a section loads (kind: "cards", "rows", "block"). */
export function skeleton(kind = 'block', count = 3) {
  const wrap = h('div', { class: `skeleton skeleton--${kind}`, 'aria-hidden': 'true' });
  for (let i = 0; i < count; i += 1) wrap.append(h('span'));
  return h('div', { role: 'status', class: 'skeleton-wrap' }, h('span', { class: 'sr-only', text: 'Loading…' }), wrap);
}

/**
 * A friendly error panel for a section that could not load: what happened, what to do, and a
 * Try again button. A 404 means the engine is older than the dashboard.
 */
export function errorState(err, retry, { what = 'this section' } = {}) {
  const status = err && typeof err.status === 'number' ? err.status : -1;
  let title;
  let text;
  if (status === 404) {
    title = `Your engine does not have ${what} yet`;
    text = 'This dashboard is newer than the engine it is connected to. Update the engine and restart it, then try again.';
  } else if (status === 0) {
    title = 'Can’t reach your engine right now';
    text = 'It may be stopped, restarting, or this device is offline. The dashboard keeps trying; you can also try again now.';
  } else if (status >= 500) {
    title = 'Your engine had a problem';
    text = 'It answered with an error. Try again in a moment; if it keeps happening, restart the engine.';
  } else {
    title = `Couldn’t load ${what}`;
    text = (err && err.message) || 'Something went wrong.';
  }
  const button = retry ? h('button', { class: 'btn btn--sm', type: 'button', onclick: retry }, icon('refresh'), 'Try again') : null;
  return h('div', { class: 'state state--error', role: 'alert' },
    h('span', { class: 'state__icon', 'aria-hidden': 'true' }, icon('alert')),
    h('div', { class: 'state__body' }, h('p', { class: 'state__title', text: title }), h('p', { class: 'state__text', text }),
      button ? h('div', { class: 'state__actions' }, button) : null));
}

/** A friendly empty state with an icon, a title, a sentence and optional actions. */
export function emptyBlock({ iconName = 'check', title, text = '', tone = 'neutral', actions = [] }) {
  return h('div', { class: `state state--empty state--${tone}` },
    h('span', { class: 'state__icon', 'aria-hidden': 'true' }, icon(iconName)),
    h('div', { class: 'state__body' }, h('p', { class: 'state__title', text: title }), text ? h('p', { class: 'state__text', text }) : null,
      actions.length ? h('div', { class: 'state__actions' }, actions) : null));
}

/**
 * An on/off switch (a button with role=switch). onChange(next) may return a promise; the switch
 * shows the new state at once and goes back if the promise rejects or resolves false.
 */
export function switchControl({ checked = false, label, describedBy = null, onChange, size = '' }) {
  const button = h('button', {
    class: ['switch', size && `switch--${size}`], type: 'button', role: 'switch', 'aria-checked': String(Boolean(checked)),
    'aria-label': label, 'aria-describedby': describedBy,
  }, h('span', { class: 'switch__thumb', 'aria-hidden': 'true' }));
  button.addEventListener('click', async () => {
    const next = button.getAttribute('aria-checked') !== 'true';
    button.setAttribute('aria-checked', String(next));
    button.disabled = true;
    try {
      const ok = onChange ? await onChange(next) : true;
      if (ok === false) button.setAttribute('aria-checked', String(!next));
    } catch {
      button.setAttribute('aria-checked', String(!next));
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

/** Set a switch made by switchControl without firing it. */
export function setSwitch(button, checked) {
  if (button) button.setAttribute('aria-checked', String(Boolean(checked)));
}

/** A button that copies text to the clipboard and says so. */
export function copyButton(getText, label = 'Copy') {
  const text = h('span', { text: label });
  const button = h('button', { class: 'btn btn--sm btn--ghost copy-btn', type: 'button' }, icon('copy'), text);
  button.addEventListener('click', async () => {
    const value = typeof getText === 'function' ? getText() : String(getText);
    let ok = false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(value);
        ok = true;
      }
    } catch {
      ok = false;
    }
    text.textContent = ok ? 'Copied' : 'Select and copy';
    announce(ok ? 'Copied to the clipboard.' : 'Copying is blocked here: select the text and copy it.', true);
    setTimeout(() => { text.textContent = label; }, 2000);
  });
  return button;
}

/** A <time> showing "5 min ago" with the full date as a tooltip. */
export function timeAgo(iso, relative, full) {
  return h('time', { datetime: iso || null, title: full || null, text: relative || '' });
}

// ---------------------------------------------------------------------------------------------
// Per-browser preferences (theme, last visit, dismissed tips). Best effort: storage may be blocked.
// ---------------------------------------------------------------------------------------------

const PREFS_KEY = 'wse.controlPlane.prefs';

export function getPref(name, fallback = null) {
  try {
    const raw = globalThis.localStorage ? globalThis.localStorage.getItem(PREFS_KEY) : null;
    const prefs = raw ? JSON.parse(raw) : {};
    return prefs && Object.prototype.hasOwnProperty.call(prefs, name) ? prefs[name] : fallback;
  } catch {
    return fallback;
  }
}

export function setPref(name, value) {
  try {
    const raw = globalThis.localStorage ? globalThis.localStorage.getItem(PREFS_KEY) : null;
    const prefs = raw ? JSON.parse(raw) : {};
    const next = prefs && typeof prefs === 'object' ? prefs : {};
    if (value === null || value === undefined) delete next[name];
    else next[name] = value;
    globalThis.localStorage.setItem(PREFS_KEY, JSON.stringify(next));
  } catch {
    // private mode or blocked storage: the preference lasts for this page only
  }
}
