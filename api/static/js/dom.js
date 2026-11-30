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
  NO_SITE: 'ok', SOCIAL_ONLY: 'ok', BROKEN_SITE: 'warn', PARKED: 'warn', UNRESOLVED: 'neutral',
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

export function toast(message, tone = 'info', timeoutMs = 6000) {
  const host = document.getElementById('toasts');
  if (!host) return;
  const close = h('button', { class: 'toast__close', type: 'button', 'aria-label': 'Dismiss notification' },
    icon('x'));
  const node = h('div', { class: `toast toast--${tone}`, role: tone === 'danger' ? 'alert' : 'status' },
    icon(tone === 'danger' ? 'alert' : tone === 'ok' ? 'check' : 'info'), h('p', { text: message }), close);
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
 * Ask for confirmation in the shared modal dialog. Resolves true only when the confirm button is
 * pressed (Escape, Cancel or closing the dialog resolve false).
 */
export function confirmDialog({ title, body, confirmLabel = 'Confirm', tone = 'primary', details = [] }) {
  const dialog = byId('confirm-dialog');
  byId('cd-title').textContent = title;
  const bodyEl = clear(byId('cd-body'));
  append(bodyEl, ...(Array.isArray(body) ? body : [body]).map((p) => h('p', { text: p })));
  if (details.length) bodyEl.append(h('ul', { class: 'bullets' }, details.map((d) => h('li', { text: d }))));
  const ok = byId('cd-confirm');
  ok.textContent = confirmLabel;
  ok.className = `btn btn--${tone}`;
  dialog.returnValue = '';
  return new Promise((resolve) => {
    const onClose = () => {
      if (dialog.open) return; // a late close event from an earlier dialog
      dialog.removeEventListener('close', onClose);
      resolve(dialog.returnValue === 'confirm');
    };
    dialog.addEventListener('close', onClose);
    dialog.showModal();
    byId('cd-cancel').focus();
  });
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
