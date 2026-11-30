// Pure helpers for the control plane UI.
//
// No DOM, no network and no imports: this module runs unchanged in the browser and under
// `node --test` (tests/app/test_phase6_ui.py copies it next to its test file and imports it).

/** Lead, campaign and message ids are 32-character lowercase hex strings. */
export function isId(value) {
  return typeof value === 'string' && /^[0-9a-f]{32}$/.test(value);
}

// ---------------------------------------------------------------------------------------------
// Server-sent events
//
// The UI reads GET /api/campaigns/{id}/events with fetch() streaming, because EventSource cannot
// send an Authorization header. This is the stream interpretation algorithm of the HTML standard:
// https://html.spec.whatwg.org/multipage/server-sent-events.html#event-stream-interpretation
// Lines end in CRLF, LF or CR (a CRLF split across two chunks counts once); a blank line
// dispatches the event; a line starting with a colon is a comment; "field: value" drops one
// leading space from the value; a data buffer that is empty at dispatch dispatches nothing; any
// incomplete event at the end of the stream is discarded.
// ---------------------------------------------------------------------------------------------

/**
 * Incremental SSE parser. Feed it decoded text with push(); it calls onEvent({type, data, id})
 * for each complete event and onComment(text) for each comment line (keepalives).
 */
export function createSSEParser({ onEvent = () => {}, onComment = () => {} } = {}) {
  let pending = '';
  let data = '';
  let eventType = '';
  let lastEventId = '';
  let retry = null;
  let afterCR = false;
  let atStart = true;

  function dispatch() {
    if (data === '') {
      eventType = '';
      return;
    }
    const payload = data.endsWith('\n') ? data.slice(0, -1) : data;
    const type = eventType || 'message';
    data = '';
    eventType = '';
    onEvent({ type, data: payload, id: lastEventId });
  }

  function field(name, value) {
    if (name === 'event') eventType = value;
    else if (name === 'data') data += `${value}\n`;
    else if (name === 'id') {
      if (!value.includes('\u0000')) lastEventId = value;
    } else if (name === 'retry') {
      if (/^[0-9]+$/.test(value)) retry = Number(value);
    }
  }

  function line(text) {
    if (text === '') {
      dispatch();
      return;
    }
    if (text.startsWith(':')) {
      onComment(text.slice(1).replace(/^ /, ''));
      return;
    }
    const colon = text.indexOf(':');
    if (colon === -1) {
      field(text, '');
      return;
    }
    let value = text.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);
    field(text.slice(0, colon), value);
  }

  function push(chunk) {
    let text = String(chunk ?? '');
    if (atStart && text) {
      if (text.charCodeAt(0) === 0xfeff) text = text.slice(1);
      atStart = false;
    }
    let start = 0;
    for (let i = 0; i < text.length; i += 1) {
      const code = text.charCodeAt(i);
      if (afterCR) {
        afterCR = false;
        if (code === 10) {
          start = i + 1;
          continue;
        }
      }
      if (code === 13 || code === 10) {
        line(pending + text.slice(start, i));
        pending = '';
        start = i + 1;
        afterCR = code === 13;
      }
    }
    pending += text.slice(start);
  }

  function end() {
    pending = '';
    data = '';
    eventType = '';
    afterCR = false;
  }

  return {
    push,
    end,
    get lastEventId() {
      return lastEventId;
    },
    get retry() {
      return retry;
    },
  };
}

/** Reconnect delay in ms for the given failed-attempt number: base * 2^attempt, capped. */
export function backoffDelay(attempt, { baseMs = 1000, maxMs = 30000 } = {}) {
  const n = Number.isFinite(attempt) && attempt > 0 ? Math.floor(attempt) : 0;
  return Math.min(maxMs, baseMs * 2 ** Math.min(n, 30));
}

// ---------------------------------------------------------------------------------------------
// URLs
// ---------------------------------------------------------------------------------------------

/**
 * The URL as an absolute http(s) href, or null. Only values that pass this check are ever put in
 * an href or src. Rejects other schemes (javascript:, data:, file: ...), credentials in the URL,
 * and relative or protocol-relative input unless a base is given.
 */
export function safeHttpUrl(value, base) {
  if (typeof value !== 'string') return null;
  const text = value.trim();
  if (!text || text.length > 4096) return null;
  let url;
  try {
    url = base === undefined ? new URL(text) : new URL(text, base);
  } catch {
    return null;
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
  if (url.username || url.password || !url.hostname) return null;
  return url.href;
}

/** True for localhost, *.localhost, 127.0.0.0/8 and ::1 (with or without brackets). */
export function isLoopbackHost(host) {
  const h = String(host ?? '').toLowerCase().replace(/\.$/, '');
  if (h === 'localhost' || h.endsWith('.localhost')) return true;
  if (h === '[::1]' || h === '::1') return true;
  return /^127(\.[0-9]{1,3}){3}$/.test(h);
}

/**
 * Normalize what an operator typed as the API address. Returns {url} (origin plus any path
 * prefix, no trailing slash) or {error}. A bare host gets http:// when it is loopback and
 * https:// otherwise.
 */
export function normalizeBaseUrl(input) {
  let text = String(input ?? '').trim();
  if (!text) return { error: 'Enter the API address, for example http://localhost:8000.' };
  if (!/^[a-z][a-z0-9+.-]*:/i.test(text) || /^[a-z0-9.-]+:[0-9]/i.test(text)) {
    const host = text.startsWith('[') ? text.slice(0, text.indexOf(']') + 1) : text.split(/[/:?#]/)[0];
    text = `${isLoopbackHost(host) ? 'http' : 'https'}://${text}`;
  }
  let url;
  try {
    url = new URL(text);
  } catch {
    return { error: 'That is not a valid address.' };
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    return { error: 'Use an http:// or https:// address.' };
  }
  if (url.username || url.password) {
    return { error: 'Do not put credentials in the address; use the API token field.' };
  }
  if (url.search || url.hash) return { error: 'Remove the query string or fragment from the address.' };
  if (!url.hostname) return { error: 'That is not a valid address.' };
  return { url: url.origin + url.pathname.replace(/\/+$/, '') };
}

/** True for private-network IP literals (RFC 1918, link-local) and .local names. */
export function isPrivateNetworkHost(host) {
  const h = String(host ?? '').toLowerCase().replace(/\.$/, '');
  if (h.endsWith('.local')) return true;
  const m = /^([0-9]{1,3})\.([0-9]{1,3})\.[0-9]{1,3}\.[0-9]{1,3}$/.exec(h);
  if (!m) return false;
  const [a, b] = [Number(m[1]), Number(m[2])];
  return a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) || (a === 169 && b === 254);
}

/**
 * Why a page at pageUrl cannot call the API at apiUrl because of mixed content, or null.
 * Browsers let https pages reach plain-http loopback addresses (and Chrome also private-network
 * IP literals and .local names, after a permission prompt), but no other plain-http host.
 */
export function mixedContentProblem(pageUrl, apiUrl) {
  let page;
  let api;
  try {
    page = new URL(pageUrl);
    api = new URL(apiUrl);
  } catch {
    return null;
  }
  if (page.protocol === 'https:' && api.protocol === 'http:' && !isLoopbackHost(api.hostname)
    && !isPrivateNetworkHost(api.hostname)) {
    return 'This page is served over HTTPS, so the browser blocks a plain http:// API on another computer. '
      + 'Use an https:// address (for example a tunnel) or open the UI from the API itself.';
  }
  return null;
}

/** "?a=1&b=x" from the non-empty values of params (arrays repeat the key); "" when none. */
export function buildQuery(params) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params ?? {})) {
    const values = Array.isArray(value) ? value : [value];
    for (const v of values) {
      if (v === undefined || v === null || v === '') continue;
      search.append(key, String(v));
    }
  }
  const text = search.toString();
  return text ? `?${text}` : '';
}

/**
 * Where the lead drawer frames a preview: the API's own copy at <api base>/preview/<slug>/.
 *
 * Not the lead's public preview_url: that address is built from PUBLIC_BASE_URL or
 * PREVIEW_BASE_URL (for example http://localhost:8000 while the UI is open on
 * http://127.0.0.1:8000, or a published Worker that sends frame-ancestors 'none'), and the
 * browser refuses to frame another origin. The API serves its copy with
 * frame-ancestors 'self' plus CORS_ORIGINS, which is exactly where this UI runs.
 * base is the connection's API base ('' for same origin); pageHref resolves the same-origin
 * case. Returns an absolute http(s) URL, or null.
 */
export function previewFrameUrl(base, slug, pageHref) {
  if (typeof slug !== 'string' || !slug.trim() || slug.length > 300) return null;
  const path = `/preview/${encodeURIComponent(slug.trim())}/`;
  const prefix = typeof base === 'string' ? base.trim().replace(/\/+$/, '') : '';
  const href = prefix ? safeHttpUrl(`${prefix}${path}`) : safeHttpUrl(path, pageHref);
  if (!href) return null;
  // "." and ".." are dot segments: the URL parser would resolve them away from /preview/.
  const url = new URL(href);
  if (!url.pathname.endsWith(path) || url.search || url.hash) return null;
  return href;
}

const NO_ANSWER = /no answer \((\d+) attempts?\)/i;

/**
 * Where a manual call task stands. The API keeps the number of unanswered attempts in the
 * task's error text ("no answer (2 attempts); call again") and moves scheduled_at to the
 * earliest time for the next try; touch is always 1 for call tasks.
 * Returns {attempt, noAnswers, retryAt} where attempt is the attempt the operator is about to
 * make and retryAt is the ISO time before which another try is too early (null when it can be
 * called now).
 */
export function callTaskStatus(task, now = Date.now()) {
  const match = NO_ANSWER.exec(typeof task?.error === 'string' ? task.error : '');
  const noAnswers = match ? Math.min(Number(match[1]), 9999) : 0;
  let retryAt = null;
  if (noAnswers > 0 && task?.status === 'QUEUED' && typeof task.scheduled_at === 'string') {
    const at = new Date(task.scheduled_at).getTime();
    if (Number.isFinite(at) && at > now) retryAt = task.scheduled_at;
  }
  return { attempt: noAnswers + 1, noAnswers, retryAt };
}

/** True when a call task's error is only the no-answer bookkeeping (shown as status instead). */
export function isNoAnswerNote(error) {
  return typeof error === 'string' && /^no answer \(\d+ attempts?\); call again$/i.test(error.trim());
}

/**
 * Label of the pitch option that approves queued email and SMS. The API approves every QUEUED
 * email/SMS message in scope (earlier runs and follow-ups too), not only the ones this run adds.
 */
export function pitchApproveLabel({ queued = 0, selectedLeads = 0 } = {}) {
  const leads = Number.isFinite(Number(selectedLeads)) ? Math.max(0, Math.floor(Number(selectedLeads))) : 0;
  if (leads > 0) {
    return `Approve every queued email and SMS message of the ${formatCount(leads)} selected `
      + `lead${leads === 1 ? '' : 's'}, including ones queued before this run`;
  }
  const n = Number.isFinite(Number(queued)) ? Math.max(0, Math.floor(Number(queued))) : 0;
  return `Approve every queued email and SMS message in this campaign (${formatCount(n)} queued now), `
    + 'plus the ones this run adds';
}

/** A tel: href for a listed phone number, or null when it does not look like one. */
export function telHref(phone) {
  if (typeof phone !== 'string') return null;
  const main = phone.split(/(?:ext|x|#)/i)[0];
  if (/[a-z]/i.test(main)) return null;
  const digits = main.replace(/[^0-9]/g, '');
  if (digits.length < 7 || digits.length > 15) return null;
  return `tel:${main.trim().startsWith('+') ? '+' : ''}${digits}`;
}

// ---------------------------------------------------------------------------------------------
// Exports and regions
// ---------------------------------------------------------------------------------------------

/** Lowercase ASCII words joined by hyphens, at most max characters. */
export function slugify(text, max = 60) {
  const ascii = String(text ?? '')
    .normalize('NFKD')
    .replace(/[̀-ͯ]/g, '')
    .toLowerCase()
    .replace(/&/g, ' and ')
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  if (ascii.length <= max) return ascii;
  const cut = ascii.slice(0, max);
  const lastDash = cut.lastIndexOf('-');
  return (lastDash > max / 2 ? cut.slice(0, lastDash) : cut).replace(/-+$/, '');
}

/** Download name for a campaign export, e.g. "austin-tx-plumber-leads-2026-11-30.csv". */
export function exportFilename(campaign, format, date = new Date()) {
  if (format !== 'csv' && format !== 'json') throw new Error(`unsupported export format: ${format}`);
  const stem = slugify(campaign?.name, 60)
    || (isId(campaign?.id) ? `campaign-${campaign.id.slice(0, 8)}` : 'campaign');
  const day = Number.isNaN(date.getTime()) ? 'undated' : date.toISOString().slice(0, 10);
  return `${stem}-leads-${day}.${format}`;
}

/**
 * Parse a literal bounding box "min_lon,min_lat,max_lon,max_lat".
 * Returns null when the text is not shaped like four numbers (a place name or postcode),
 * {error} when it is but the box is invalid, and {bbox} otherwise.
 */
export function parseBbox(text) {
  const parts = String(text ?? '').split(',').map((p) => p.trim());
  if (parts.length !== 4 || !parts.every((p) => /^[-+]?([0-9]+(\.[0-9]*)?|\.[0-9]+)$/.test(p))) return null;
  const [minLon, minLat, maxLon, maxLat] = parts.map(Number);
  if ([minLon, maxLon].some((v) => v < -180 || v > 180)) return { error: 'Longitudes must be between -180 and 180.' };
  if ([minLat, maxLat].some((v) => v < -90 || v > 90)) return { error: 'Latitudes must be between -90 and 90.' };
  if (minLon >= maxLon || minLat >= maxLat) {
    return { error: 'Use min_lon,min_lat,max_lon,max_lat with each minimum below its maximum.' };
  }
  return { bbox: [minLon, minLat, maxLon, maxLat] };
}

// ---------------------------------------------------------------------------------------------
// API errors
// ---------------------------------------------------------------------------------------------

const STATUS_TEXT = {
  0: 'Could not reach the API.',
  400: 'The API rejected the request.',
  401: 'The API needs a valid token.',
  403: 'The API refused access.',
  404: 'Not found.',
  409: 'The request conflicts with the current state.',
  422: 'Some input is invalid.',
  429: 'Too many requests; try again shortly.',
};

/** A short, human-readable message from a FastAPI error body ({detail}) or the HTTP status. */
export function errorMessage(status, body) {
  let message = '';
  if (body && typeof body === 'object') {
    const { detail } = body;
    if (typeof detail === 'string') message = detail;
    else if (Array.isArray(detail)) {
      message = detail.map((item) => {
        const loc = Array.isArray(item?.loc) ? item.loc.filter((p) => p !== 'body' && p !== 'query') : [];
        const msg = typeof item?.msg === 'string' ? item.msg : 'is invalid';
        return loc.length ? `${loc.join('.')}: ${msg}` : msg;
      }).join('; ');
    } else if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
      message = detail.message;
    } else if (typeof body.message === 'string') message = body.message;
  } else if (typeof body === 'string' && !/[<>]/.test(body)) {
    message = body.trim();
  }
  if (!message) message = STATUS_TEXT[status] ?? `The API failed (HTTP ${status}).`;
  return message.length > 400 ? `${message.slice(0, 399)}…` : message;
}

// ---------------------------------------------------------------------------------------------
// Labels and formatting
// ---------------------------------------------------------------------------------------------

export const LEAD_STATES = [
  'DISCOVERED', 'VERIFYING', 'ACTIVE_NO_SITE', 'PREVIEW_BUILT', 'ENRICHED', 'OUTREACH_QUEUED',
  'PITCHED', 'REPLIED', 'CLOSED', 'DISQUALIFIED',
];

export const TERMINAL_CAMPAIGN = ['COMPLETED', 'FAILED', 'CANCELLED'];

const LABELS = {
  ACTIVE_NO_SITE: 'Active & no site',
  OUTREACH_QUEUED: 'Outreach queued',
  PREVIEW_BUILT: 'Preview built',
  VERIFIED_SITE: 'Has a website',
  NO_SITE: 'No website',
  BROKEN_SITE: 'Broken website',
  PARKED: 'Parked domain',
  SOCIAL_ONLY: 'Social profile only',
  UNKNOWN: 'Not checked yet',
  SENT_DRY_RUN: 'Dry-run sent',
  HAS_WEBSITE: 'Has a website',
  CHAIN_OR_FRANCHISE: 'Chain or franchise',
  INACTIVE_SOURCE: 'Inactive in sources',
  PREVIEW_QA_FAILED: 'Preview QA failed',
  NO_WEBSITE_EVIDENCE: 'No website found',
  RETRY_TRANSIENT: 'Retrying (transient error)',
  google_places: 'Google Places',
  serper: 'Serper',
  brave: 'Brave Search',
  llm: 'LLM copywriter',
  hunter: 'Hunter',
  resend: 'Resend',
  smtp: 'SMTP',
  twilio: 'Twilio',
  stripe: 'Stripe',
  cloudflare: 'Cloudflare',
  overture: 'Overture Maps',
  osm: 'OpenStreetMap',
  google: 'Google Places',
  email: 'Email',
  sms: 'SMS',
  call: 'Call',
  dry_run: 'Dry run',
  live: 'Live',
};

/** "ACTIVE_NO_SITE" -> "Active & no site"; unknown codes become sentence case. */
export function humanize(code) {
  if (code === undefined || code === null || code === '') return '';
  const key = String(code);
  if (Object.prototype.hasOwnProperty.call(LABELS, key)) return LABELS[key];
  const words = key.replace(/[_-]+/g, ' ').trim().toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function isTerminalStatus(status) {
  return TERMINAL_CAMPAIGN.includes(status);
}

/** Integer with thousands separators, or an en dash for missing values. */
export function formatCount(value, locale) {
  const n = Number(value);
  if (value === null || value === undefined || !Number.isFinite(n)) return '–';
  return new Intl.NumberFormat(locale, { maximumFractionDigits: 0 }).format(n);
}

/** US dollars: "$0.00", "<$0.01" for tiny non-zero amounts, two decimals otherwise. */
export function formatUSD(value, locale = 'en-US') {
  const n = Number(value);
  if (value === null || value === undefined || !Number.isFinite(n)) return '–';
  if (n > 0 && n < 0.01) return '<$0.01';
  return new Intl.NumberFormat(locale, { style: 'currency', currency: 'USD', minimumFractionDigits: 2 }).format(n);
}

/** Whole-number percentage of part in whole (0 when whole is 0). */
export function percent(part, whole) {
  const p = Number(part);
  const w = Number(whole);
  if (!Number.isFinite(p) || !Number.isFinite(w) || w <= 0) return 0;
  return Math.max(0, Math.min(100, Math.round((p / w) * 100)));
}

/** Local date and time for an ISO-8601 timestamp, or an en dash. */
export function formatDateTime(iso, locale) {
  if (!iso) return '–';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '–';
  return d.toLocaleString(locale, { dateStyle: 'medium', timeStyle: 'short' });
}

/** "just now", "5 min ago", "3 h ago", "2 d ago" (or "in ..." for future times). */
export function relativeTime(iso, now = Date.now()) {
  if (!iso) return '';
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return '';
  const diff = Math.round((now - t) / 1000);
  const abs = Math.abs(diff);
  let text;
  if (abs < 45) return 'just now';
  if (abs < 3600) text = `${Math.round(abs / 60)} min`;
  else if (abs < 86400) text = `${Math.round(abs / 3600)} h`;
  else text = `${Math.round(abs / 86400)} d`;
  return diff >= 0 ? `${text} ago` : `in ${text}`;
}

/** A compact one-line rendering of a JSON detail object for timelines and evidence lists. */
export function compactDetail(detail, max = 240) {
  if (detail === null || detail === undefined) return '';
  let text;
  if (typeof detail === 'string') text = detail;
  else {
    try {
      text = Object.entries(detail)
        .map(([k, v]) => `${k}: ${typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v)}`)
        .join(' · ');
    } catch {
      text = '';
    }
  }
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

/** A string that changes whenever the visible numbers of a campaign snapshot change. */
export function campaignSignature(c) {
  if (!c || typeof c !== 'object') return '';
  return JSON.stringify([c.status, c.funnel, c.stages, c.messages, c.cost_usd, c.disqualified_by_reason, c.error]);
}
