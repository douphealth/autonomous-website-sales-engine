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

/** True when url is an http(s) address on this computer (see isLoopbackHost). */
export function isLoopbackUrl(url) {
  try {
    return isLoopbackHost(new URL(String(url ?? '')).hostname);
  } catch {
    return false;
  }
}

/**
 * Normalize what an operator typed or pasted as the API address. Returns {url} (origin plus any
 * path prefix, no trailing slash) or {error}. A bare host gets http:// when it is loopback and
 * https:// otherwise. What follows the address in a copied address bar (#/overview, a ?query, a
 * trailing /index.html) is dropped; when that was a connect link, {url, link} also carries what
 * parseConnectLink read from it, so the caller can ask before using its code.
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
    return { error: 'Leave out the name and password: put your pairing code or access key in the field below.' };
  }
  if (!url.hostname) return { error: 'That is not a valid address.' };
  const out = { url: url.origin + url.pathname.replace(/\/index\.html$/i, '').replace(/\/+$/, '') };
  const link = url.hash ? parseConnectLink(url.hash) : null;
  if (link && (link.code || link.engine || link.badEngine)) out.link = link;
  return out;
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
  ACTIVE_NO_SITE: 'Worth pitching',
  OUTREACH_QUEUED: 'Outreach queued',
  PREVIEW_BUILT: 'Preview built',
  VERIFIED_SITE: 'Has a website',
  NO_SITE: 'No website',
  POOR_SITE: 'Outdated website',
  WEBSITE_OUTDATED: 'Outdated website',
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

/** "ACTIVE_NO_SITE" -> "Worth pitching"; unknown codes become sentence case. */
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

// ---------------------------------------------------------------------------------------------
// Runtime configuration (config.json) and connecting to the engine
// ---------------------------------------------------------------------------------------------

/**
 * The engine address a deployment may preset in config.json: an https:// origin, or a plain-http
 * loopback origin for testing. Anything else (paths, credentials, other schemes, plain http to
 * another host) is ignored, so a bad config.json can only fall back to asking the owner.
 */
export function presetApiUrl(value) {
  if (typeof value !== 'string') return '';
  const text = value.trim();
  if (!text || text.length > 300) return '';
  let url;
  try {
    url = new URL(text);
  } catch {
    return '';
  }
  if (url.username || url.password || url.search || url.hash || !url.hostname) return '';
  if (url.pathname !== '/' && url.pathname !== '') return '';
  if (url.protocol === 'https:') return url.origin;
  if (url.protocol === 'http:' && isLoopbackHost(url.hostname)) return url.origin;
  return '';
}

/** {apiUrl, production?} from the parsed body of config.json (any shape; unknown keys are ignored). */
export function parseRuntimeConfig(body) {
  const b = body && typeof body === 'object' && !Array.isArray(body) ? body : {};
  return { apiUrl: presetApiUrl(b.api_url), ...(b.production === true ? { production: true } : {}) };
}

/**
 * The permanent address of a Cloudflare Pages project when pageOrigin is the one-off address of one
 * of its production deployments (https://a1b2c3d4.<project>.pages.dev), else ''. Browsers keep a
 * saved connection per address, so on a one-off address it would be lost with the next deployment.
 */
export function permanentAddress(pageOrigin, production) {
  const m = production === true ? /^https:\/\/[0-9a-f]{8}\.([a-z0-9-]+\.pages\.dev)$/.exec(String(pageOrigin ?? '')) : null;
  return m ? `https://${m[1]}` : '';
}

/** The permanent address of the Cloudflare Pages project a deployment or branch address belongs to, or ''. */
export function pagesProject(origin) {
  const m = /^https:\/\/[a-z0-9-]+\.([a-z0-9-]+\.pages\.dev)$/.exec(origin);
  return m ? `https://${m[1]}` : '';
}

/** The http(s) origin of a page address, or '' (used in the engine's CORS_ORIGINS setting). */
export function pageOriginOf(pageOrigin) {
  try {
    const url = new URL(String(pageOrigin ?? ''));
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.origin : '';
  } catch {
    return '';
  }
}

/** The exact CORS_ORIGINS line the engine needs so a dashboard at pageOrigin may call it. */
export function corsOriginsLine(pageOrigin) {
  const origin = pageOriginOf(pageOrigin);
  return origin ? `CORS_ORIGINS=${origin}` : 'CORS_ORIGINS=';
}

// PowerShell that edits the engine settings file (.env) in the current folder. The engine reads the
// LAST line for a key, so appending "CORS_ORIGINS=<this dashboard>" would silently drop every
// address already allowed. These commands instead read the CORS_ORIGINS line in effect (the last
// one), add this dashboard's origin to the addresses it lists, and write the file back with one
// line per key (UTF-8 through .NET, so Windows PowerShell 5.1 and PowerShell 7 behave the same).
// A missing .env is created empty first, so the command works in a folder that has none yet.
const PS_READ_ENV = String.raw`if (-not (Test-Path .env)) { New-Item -ItemType File .env | Out-Null }; $f = (Resolve-Path .env).Path; $lines = @([IO.File]::ReadAllLines($f))`;

function psMergeCors(origin) {
  return String.raw`$cors = @(@($lines | Where-Object { $_ -match '^\s*(export\s+)?CORS_ORIGINS\s*=' } | Select-Object -Last 1 | ForEach-Object { (($_ -split '=', 2)[1] -replace '\s+#.*$', '' -replace '[\x22\x27]', '') -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ }) + '${origin}' | Select-Object -Unique)`;
}

function psWriteEnv(keys, extraLines) {
  const pattern = `^\\s*(export\\s+)?(${keys.join('|')})\\s*=`;
  const added = extraLines.map((line) => ` + ${line}`).join('');
  return `[IO.File]::WriteAllLines($f, [string[]](@($lines | Where-Object { $_ -notmatch '${pattern}' })${added}))`;
}

const PS_CORS_LINE = "('CORS_ORIGINS=' + ($cors -join ','))";

/**
 * The PowerShell lines that save a new access key and add this dashboard to CORS_ORIGINS in .env,
 * keeping the addresses already allowed. key must be URL-safe (accessKeyFromBytes).
 */
export function envSetupCommands({ pageOrigin, key } = {}) {
  const origin = pageOriginOf(pageOrigin);
  const safeKey = /^[A-Za-z0-9_-]+$/.test(String(key ?? '')) ? String(key) : '';
  const keys = [safeKey ? 'API_TOKEN' : null, origin ? 'CORS_ORIGINS' : null].filter(Boolean);
  if (!keys.length) return [];
  const extra = [safeKey ? `'API_TOKEN=${safeKey}'` : null, origin ? PS_CORS_LINE : null].filter(Boolean);
  return [PS_READ_ENV, origin ? psMergeCors(origin) : null, psWriteEnv(keys, extra)].filter(Boolean);
}

/** One PowerShell line that adds pageOrigin to CORS_ORIGINS in .env (keeping the others), or ''. */
export function corsFixCommand(pageOrigin) {
  const origin = pageOriginOf(pageOrigin);
  return origin ? envSetupCommands({ pageOrigin: origin }).join('; ') : '';
}

/**
 * Whether the engine a probe talked to runs on this computer or the local network (a Windows PC
 * with the start script) rather than on a server: the advice differs (keep its window open, start
 * it again with Start Sales Engine.cmd) from a server's (sales-engine status, restart). Unknown
 * counts as local.
 */
function isLocalEngine(p) {
  const host = hostnameOf(p.base || p.pageOrigin);
  return !host || isLoopbackHost(host) || isPrivateNetworkHost(host);
}

function hostnameOf(value) {
  try {
    return new URL(String(value ?? '')).hostname;
  } catch {
    return '';
  }
}

// Servers set up before the sales-engine command existed get it (and the engine update) from the
// installer, which updates itself first. The old installer stops unless it runs as root.
export const UPDATE_COMMAND = 'sudo bash /opt/sales-engine/deploy/vps/install.sh';
const MISSING_COMMAND = ` If that command is not found, run ${UPDATE_COMMAND} once first.`;

/** An engine whose health check answered without "pairing" is older than pairing codes. */
export function isOldEngine(probe) {
  const health = probe && typeof probe === 'object' ? probe.health : null;
  return Boolean(health && typeof health === 'object' && health.pairing !== true);
}

function updateAdvice(local) {
  return local
    ? 'Update it: download the latest ZIP of the Sales Engine and start it with Start Sales Engine.cmd.'
    : `Update it: on the server run ${UPDATE_COMMAND} (it also adds the sales-engine command).`;
}

function keyAdvice(local) {
  return local
    ? 'Until then, paste its access key: the API_TOKEN line in the .env file in the engine folder.'
    : 'Until then, paste its access key: the API_TOKEN line in /opt/sales-engine/.env on the server '
      + '(sudo grep ^API_TOKEN= /opt/sales-engine/.env shows it).';
}

/**
 * What a connection attempt found, in plain words. probe is what api.js#probeConnection saw:
 * {kind, status?, hadKey?, base?, pageOrigin?, detail?, health?}. Returns {ok, kind, title, message,
 * fix, hint, open} where fix is an optional short exact value or command to copy, and open is the
 * address of the dashboard the engine serves itself, when using that one is the quickest way out.
 * An engine older than pairing codes (health without "pairing") gets update advice instead of
 * being asked for a code it cannot take.
 */
export function describeProbe(probe) {
  const p = probe && typeof probe === 'object' ? probe : {};
  const pageHost = p.base ? '' : hostnameOf(p.pageOrigin) && new URL(p.pageOrigin).host;
  const where = p.base ? hostOf(p.base) : pageHost || 'this computer';
  const local = isLocalEngine(p);
  const old = isOldEngine(p);
  const out = (kind, title, message, fix = '', hint = '', open = '') => ({ ok: kind === 'ok', kind, title, message, fix, hint, open });
  const getCode = `To get a code, ${local ? 'run .venv\\Scripts\\python.exe -m wse.app.cli pair in the engine folder on a '
    + 'Windows PC (on a server: sales-engine pair)' : 'run sales-engine pair on the server'}, or open System and choose Connect another `
    + `device on a device that is already connected.${local ? '' : MISSING_COMMAND}`;
  switch (p.kind) {
    case 'ok':
      return out('ok', 'Connected', `Your engine at ${where} answered and accepted this browser.`);
    case 'mixed_content':
      return out('mixed_content', 'Use the secure address',
        'This dashboard is on a secure (https) address, so your browser blocks plain http:// addresses on other '
        + 'computers. Use your engine’s https:// address instead.');
    case 'invalid_address':
      return out('invalid_address', 'Check the address', p.detail || 'That is not a valid address.');
    case 'unreachable':
      if (p.gateway) {
        return out('unreachable', 'Your engine is not running right now',
          `Something answered at ${where}, but not your engine. It may be starting or updating: wait a minute, then `
          + 'press Connect again. If it stays like this, check the address and '
          + (local ? 'start the engine again.' : 'start the engine again: on a Windows PC, open Start Sales '
            + `Engine.cmd; on a server, run sales-engine restart.${MISSING_COMMAND}`));
      }
      return local
        ? out('unreachable', 'Your engine did not answer',
          `Nothing answered at ${where}. Make sure the engine is running (keep its window open), that the address `
          + 'and port are right, and, if your browser asks to allow access to devices on your local network, '
          + 'choose Allow.')
        : out('unreachable', 'Your engine did not answer',
          `Nothing answered at ${where}. Check the address and that the server is on. On the server, `
          + `sales-engine status shows whether the engine is running.${MISSING_COMMAND}`);
    case 'cors': {
      // Adding to CORS_ORIGINS, never replacing it: other dashboards the owner already allowed keep working.
      const origin = pageOriginOf(p.pageOrigin);
      const title = 'Your engine is running but does not allow this dashboard yet';
      const home = pagesProject(origin);
      if (home) {
        return out('cors', 'Use your dashboard’s permanent address',
          `This page (${origin}) is a temporary address of your dashboard, and your engine at ${where} does not accept `
          + `it. Your dashboard’s permanent address is ${home}.`, '',
          local ? '' : 'If the permanent address connects and this one still does not, your engine is out of date. '
            + updateAdvice(false),
          `${home}/`);
      }
      if (!local) {
        const engine = safeHttpUrl(p.base) ? `${new URL(p.base).origin}/` : '';
        return out('cors', title,
          `The engine at ${where} answered, but this dashboard${origin ? ` (${origin})` : ''} is not in its `
          + 'CORS_ORIGINS setting. The quickest way in: use the dashboard your engine serves itself.', '',
          `To use this dashboard instead, add ${origin || 'its address'} to the CORS_ORIGINS line in the engine’s `
          + 'settings file (.env) on the server, separated from any address already there by a comma, then run '
          + `sales-engine restart.${MISSING_COMMAND}`, engine);
      }
      if (!origin) {
        return out('cors', title,
          `The engine at ${where} answered, but it does not list this dashboard's address in CORS_ORIGINS `
          + '(the engine settings file, .env). Add the address of this page there and restart the engine.');
      }
      // An engine on this PC: its own dashboard needs no code unless API_TOKEN is set. The Windows start script can
      // allow an https dashboard by itself (it refuses plain-http origins).
      const engineUrl = safeHttpUrl(p.base) ? new URL(p.base) : null;
      const onThisPc = Boolean(engineUrl && isLoopbackHost(engineUrl.hostname));
      const open = onThisPc ? `${engineUrl.origin}/` : '';
      const envHint = `add ${origin} to the end of the CORS_ORIGINS line in the engine’s settings file (.env), `
        + 'separated from any address already there by a comma, then restart the engine. If there is no such '
        + `line, add ${corsOriginsLine(origin)}`;
      if (onThisPc && origin.startsWith('https:')) {
        return out('cors', title,
          `The engine at ${where} answered, but it does not allow this dashboard (${origin}) yet. To allow it: `
          + 'close the engine’s window, open a Command Prompt in the engine folder (in File Explorer, type cmd in '
          + 'the address bar and press Enter), run this command, then press Connect here again. No code is needed '
          + 'on this PC unless you set an access key (API_TOKEN).',
          `"Start Sales Engine.cmd" -AllowDashboard ${origin}`,
          `Quicker: open your engine’s own dashboard with the button above. Started the engine another way? Then ${envHint}`, open);
      }
      return out('cors', title,
        `The engine at ${where} answered, but this dashboard's address (${origin}) is not in its CORS_ORIGINS `
        + `setting yet.${onThisPc ? ' The quickest way in: open your engine’s own dashboard on this PC.' : ''}`,
        '', `To use this dashboard instead, ${envHint}`, open);
    }
    case 'not_engine':
      return out('not_engine', 'That is not a Sales Engine',
        `Something answered at ${where}, but it is not the Sales Engine. Check the address and the port.`);
    case 'needs_key':
      if (old) {
        return out('needs_key', 'Your engine needs a quick update',
          `Your engine at ${where} is running, but it is older than pairing codes. ${updateAdvice(local)}`, '',
          keyAdvice(local));
      }
      return out('needs_key', 'Enter a pairing code',
        `Your engine at ${where} is running and protected. Enter a pairing code to connect this browser.`, '', getCode);
    case 'wrong_key':
      if (old) {
        return out('wrong_key', 'That key was not accepted',
          'Your engine refused the key this browser used: it was mistyped or changed. Paste the current access '
          + `key. This engine is older than pairing codes. ${updateAdvice(local)}`, '', keyAdvice(local));
      }
      return out('wrong_key', 'That key was not accepted',
        'Your engine refused the key this browser used: it was mistyped, changed or revoked. Enter a new pairing '
        + 'code instead.', '', getCode);
    case 'loopback_only':
      if (old) {
        return out('loopback_only', 'Your engine only answers its own computer',
          'Your engine only accepts the computer it runs on, and it is older than pairing codes, so this device '
          + 'cannot be paired yet. On that computer, open http://localhost:8000 to use it there. To pair other '
          + 'devices, update the engine first: download the latest ZIP of the Sales Engine and start it with '
          + 'Start Sales Engine.cmd.');
      }
      return out('loopback_only', 'Your engine only answers its own computer',
        'Until this browser is paired, your engine only accepts the computer it runs on. On that computer, open '
        + 'http://localhost:8000, go to System and choose Connect another device, then enter the code here.');
    case 'server_error':
      return out('server_error', 'Your engine had a problem',
        `The engine answered with an error${p.status ? ` (HTTP ${p.status})` : ''}. `
        + (local ? 'Restart it, and check its window for a message.'
          : `On the server, sales-engine restart restarts it and sales-engine logs shows what happened.${MISSING_COMMAND}`));
    default:
      return out('unknown', 'Could not connect', p.detail || 'Something went wrong while connecting.');
  }
}

function hostOf(base) {
  try {
    return new URL(base).host;
  } catch {
    return String(base);
  }
}

// ---------------------------------------------------------------------------------------------
// Pairing: a short single-use code turns into this browser's own revocable device key
// ---------------------------------------------------------------------------------------------

/** The symbols a pairing code uses: no 0/O, 1/I/L, so a code read aloud or off a phone is unambiguous. */
export const PAIRING_ALPHABET = '23456789ABCDEFGHJKMNPQRSTUVWXYZ';
const PAIRING_RE = new RegExp(`^[${PAIRING_ALPHABET}]{8}$`);

/** "k7qm 4xpa" -> "K7QM4XPA" when it is a well-formed pairing code, else "". */
export function normalizePairingCode(text) {
  const raw = String(text ?? '');
  if (raw.length > 32) return '';
  const code = raw.toUpperCase().replace(/[\s-]+/g, '');
  return PAIRING_RE.test(code) ? code : '';
}

/** A pairing code as shown to people: "K7QM-4XPA" (or "" when it is not one). */
export function formatPairingCode(text) {
  const code = normalizePairingCode(text);
  return code ? `${code.slice(0, 4)}-${code.slice(4)}` : '';
}

/**
 * What the owner typed in the one "Pairing code or access key" field. Returns {kind, value, error}:
 * kind "code" (value "XXXX-XXXX"), "key" (an access key, value with a pasted "API_TOKEN=" prefix,
 * quotes and line breaks removed), "empty", or "invalid" with a plain error. A key is at least
 * ACCESS_KEY_MIN_LENGTH characters: the shortest API_TOKEN the engine accepts, and twice a code.
 *
 * What `sales-engine pair` prints may be pasted whole: the "Pairing code: K7QM-4XPA (valid ...)"
 * line, one of its connect links or its --json output all give the code. A code pasted as part of
 * a connect link also carries link: {engine, origin} (the link's engine= value and the address it
 * opens), so the caller can check which engine it was made for before sending it anywhere. A code is
 * only looked for in text that cannot be a key (a link, a "Pairing code" label, spaces, JSON): a key
 * may itself contain a run like "-K7QM-4XPA-".
 */
export const ACCESS_KEY_MIN_LENGTH = 16;

const CODE_DASHED = new RegExp(`^[${PAIRING_ALPHABET}]{4}-[${PAIRING_ALPHABET}]{4}$`, 'i');
const CODE_PLAIN = new RegExp(`^[${PAIRING_ALPHABET}]{8}$`); // as printed: upper case, so no English word matches
const CODE_LABEL = /^pairing\s*code\b\s*:?/i;
const PASTE_HINT = 'Paste just the code, like K7QM-4XPA.';

function codeFromLink(raw) {
  const token = raw.split(/\s+/).find((t) => t.includes('#/connect')) || '';
  const url = token.replace(/^[^A-Za-z#]+/, '').replace(/["'),;\]}>]+$/, '');
  const link = parseConnectLink(url.slice(url.indexOf('#')));
  if (!link || !link.code) return { kind: 'invalid', value: '', error: `That link has no pairing code in it. ${PASTE_HINT}` };
  if (link.badEngine) {
    return { kind: 'invalid', value: '', error: `That link names an engine this dashboard cannot use. ${PASTE_HINT}` };
  }
  const opens = safeHttpUrl(url.slice(0, url.indexOf('#')));
  return { kind: 'code', value: link.code, error: '', link: { engine: link.engine, origin: opens ? presetApiUrl(new URL(opens).origin) : '' } };
}

function codeFromWords(raw) {
  const words = raw.replace(CODE_LABEL, ' ').split(/[\s()"',;:{}[\]]+/);
  const codes = new Set(words.filter((w) => CODE_DASHED.test(w) || CODE_PLAIN.test(w)).map(formatPairingCode));
  return codes.size === 1 ? [...codes][0] : codes.size ? null : '';
}

export function classifyCredential(text) {
  const raw = String(text ?? '').trim();
  if (!raw) return { kind: 'empty', value: '', error: '' };
  const invalid = (error) => ({ kind: 'invalid', value: '', error });
  if (raw.length > 4096) return invalid(`That is too long for a code or a key. ${PASTE_HINT}`);
  const code = formatPairingCode(raw);
  if (code) return { kind: 'code', value: code, error: '' };
  if (raw.includes('#/connect')) return codeFromLink(raw);
  const labelled = CODE_LABEL.test(raw);
  if (labelled || /[ \t]/.test(raw) || raw.startsWith('{')) {
    const found = codeFromWords(raw);
    if (found) return { kind: 'code', value: found, error: '' };
    if (labelled || found === null) return invalid(`That holds ${found === null ? 'more than one code' : 'no code'}. ${PASTE_HINT}`);
  }
  let key = raw.replace(/^(?:export\s+)?API_TOKEN\s*=\s*/i, '').trim();
  const quoted = /^(['"])(.*)\1$/s.exec(key);
  if (quoted) key = quoted[2];
  // A key wrapped across lines is joined again; a space inside it means it is not one key.
  key = key.replace(/[ \t]*[\r\n]+[ \t]*/g, '');
  // The engine refuses keys shorter than 16 characters or with fewer than 8 different ones.
  if (key.length >= ACCESS_KEY_MIN_LENGTH && key.length <= 512 && /^[\x21-\x7e]+$/.test(key) && new Set(key).size >= 8) {
    return { kind: 'key', value: key, error: '' };
  }
  return invalid('That doesn’t look like a pairing code. A code has 8 letters and numbers, like K7QM-4XPA.');
}

function isPublicIpv4(host) {
  const m = /^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$/.exec(host);
  if (!m) return false;
  const parts = m.slice(1).map(Number);
  if (parts.some((n) => n > 255) || m.slice(1).some((p) => p.length > 1 && p.startsWith('0'))) return false;
  const [a, b] = parts;
  if (a === 0 || a >= 224 || isLoopbackHost(host) || isPrivateNetworkHost(host)) return false;
  return !(a === 100 && b >= 64 && b <= 127); // shared address space (carrier-grade NAT)
}

/**
 * A bare public IPv4 address (with or without http(s)://, a port or a trailing slash) is almost
 * always the server the installer set up: it serves the engine over https at a-b-c-d.sslip.io.
 * Returns that address, or "".
 */
export function sslipSuggestion(input) {
  const m = /^(?:https?:\/\/)?([0-9.]+)(?::[0-9]{1,5})?\/?$/i.exec(String(input ?? '').trim());
  if (!m || !isPublicIpv4(m[1])) return '';
  return `https://${m[1].replace(/\./g, '-')}.sslip.io`;
}

/**
 * A connect link: "#/connect?engine=<urlencoded engine origin>&code=XXXX-XXXX". Returns null when
 * hash is not the connect route, else {engine, code, badEngine, clean}: engine is a usable engine
 * origin ("" when omitted or not allowed: then the preset or this origin is meant), code the
 * formatted pairing code or "", badEngine whether an engine was named but refused, and clean the
 * hash to leave in the address bar: just "#/connect", so neither the code nor the engine survives
 * a reload (an engine named without its code is not something to trust on its own).
 */
export function parseConnectLink(hash) {
  const text = String(hash ?? '');
  const m = /^#\/connect\/?(?:\?(.*))?$/.exec(text);
  if (!m) return null;
  let params;
  try {
    params = new URLSearchParams(m[1] || '');
  } catch {
    params = new URLSearchParams();
  }
  const rawEngine = params.get('engine') || '';
  const engine = rawEngine ? presetApiUrl(rawEngine) : '';
  const code = formatPairingCode(params.get('code') || '');
  return {
    engine,
    code,
    badEngine: Boolean(rawEngine) && !engine,
    clean: '#/connect',
  };
}

/**
 * The link another device opens to connect: this dashboard, plus the engine when it is elsewhere.
 * "" when the link would send the other device to localhost (an engine that runs on this PC only):
 * on a phone, localhost is the phone itself.
 */
export function connectLink({ dashboard, engine = '', code }) {
  const page = safeHttpUrl(String(dashboard ?? ''));
  const formatted = formatPairingCode(code);
  if (!page || !formatted) return '';
  const url = new URL(page);
  const engineOrigin = engine ? presetApiUrl(engine) : '';
  if (isLoopbackUrl(engineOrigin || url.origin)) return '';
  const query = engineOrigin && engineOrigin !== url.origin ? `engine=${encodeURIComponent(engineOrigin)}&` : '';
  return `${url.origin}${url.pathname}#/connect?${query}code=${formatted}`;
}

/** "Chrome on Windows", "Safari on iPhone": the name a paired device gets, from its user agent. */
export function deviceNameFromUserAgent(ua, { maxTouchPoints = 0 } = {}) {
  const s = String(ua ?? '');
  const browsers = [
    [/EdgiOS|EdgA|Edg\//, 'Edge'], [/OPR\/|Opera|OPiOS/, 'Opera'], [/SamsungBrowser/, 'Samsung Internet'],
    [/Firefox|FxiOS/, 'Firefox'], [/CriOS|Chrome|Chromium/, 'Chrome'], [/Safari/, 'Safari'],
  ];
  const systems = [
    [/iPhone|iPod/, 'iPhone'], [/iPad/, 'iPad'], [/Android/, 'Android'], [/Windows/, 'Windows'], [/CrOS/, 'ChromeOS'],
    [/Macintosh|Mac OS X/, Number(maxTouchPoints) > 1 ? 'iPad' : 'Mac'], [/Linux|X11/, 'Linux'],
  ];
  const browser = (browsers.find(([re]) => re.test(s)) || [])[1] || '';
  const system = (systems.find(([re]) => re.test(s)) || [])[1] || '';
  if (browser && system) return `${browser} on ${system}`;
  return browser || system || 'Browser';
}

/**
 * What a failed POST /api/pair means, in plain words: {reason, message}. err is the ApiError
 * (status, body {detail, reason}, retryAfter seconds). reason "too_old" is for an engine whose
 * health check does not offer pairing at all.
 */
export function pairingError(err) {
  const e = err && typeof err === 'object' ? err : {};
  const body = e.body && typeof e.body === 'object' ? e.body : {};
  const reason = e.reason || body.reason || (e.status === 429 ? 'locked' : e.status === 404 ? 'too_old' : '');
  switch (reason) {
    case 'invalid':
      return { reason, message: 'That pairing code is not right. Check it, or make a new one.' };
    case 'expired':
      return { reason, message: 'That pairing code has expired or was replaced by a newer one. Make a new one.' };
    case 'used':
      return { reason, message: 'That pairing code was already used: each code works once. Make a new one.' };
    case 'locked': {
      const seconds = Number(e.retryAfter);
      const fromDetail = /(\d+)\s*minute/.exec(String(body.detail || ''));
      const minutes = Number.isFinite(seconds) && seconds > 0 ? Math.ceil(seconds / 60) : fromDetail ? Number(fromDetail[1]) : 15;
      return { reason, message: `Too many tries. Wait ${minutes} minute${minutes === 1 ? '' : 's'}, then try again.` };
    }
    case 'too_old':
      return {
        reason,
        message: `This engine is older than pairing codes. Update it: on the server run ${UPDATE_COMMAND} (on a `
          + 'Windows PC: download the latest ZIP and start it with Start Sales Engine.cmd). Or paste its access key: '
          + 'the API_TOKEN line in /opt/sales-engine/.env on the server, or in .env in the engine folder.',
      };
    default:
      return { reason: 'other', message: (e.message && String(e.message)) || 'The pairing code could not be used. Try again.' };
  }
}

/** "14:05" for the time left until expiresAt, or "" once it has passed. */
export function countdownText(expiresAt, now = Date.now()) {
  const end = new Date(expiresAt).getTime();
  if (!Number.isFinite(end)) return '';
  const left = Math.ceil((end - now) / 1000);
  if (left <= 0) return '';
  return `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
}

/** How a request was let in (GET /api/devices "auth") or, before that is known, what the saved key looks like. */
export function keyKind(token, auth = '') {
  if (auth === 'master' || auth === 'device' || auth === 'loopback') return auth;
  const t = String(token ?? '');
  if (!t) return 'none';
  return t.startsWith('wsed_') ? 'device' : 'master';
}

// ---------------------------------------------------------------------------------------------
// Hash routes: #/overview, #/campaigns/<id>, #/outreach/calls, ... with an optional /lead/<id>
// ---------------------------------------------------------------------------------------------

export const PAGES = ['today', 'overview', 'inbox', 'autopilot', 'campaigns', 'leads', 'outreach', 'revenue', 'setup',
  'self-test', 'system'];

/**
 * Parse a location hash. Returns {page, id, tab, lead, canonical} where id is a campaign id (only
 * for campaigns), tab is a sub-view ("calls" for outreach), lead is a lead id to open in the
 * drawer, and canonical is the hash to show (old "#/c/<id>/l/<id>" links are rewritten).
 */
export function parseRoute(hash) {
  const raw = String(hash ?? '').replace(/^#/, '');
  const parts = raw.split('/').filter(Boolean);
  let lead = null;
  const leadAt = parts.indexOf('lead');
  if (leadAt >= 0) {
    lead = isId(parts[leadAt + 1]) ? parts[leadAt + 1] : null;
    parts.splice(leadAt);
  }
  let page = parts[0] || 'overview';
  let id = null;
  let tab = null;
  if (page === 'c') {
    // Phase 6 links: #/c/<campaign>[/l/<lead>]
    page = 'campaigns';
    id = isId(parts[1]) ? parts[1] : null;
    if (parts[2] === 'l' && isId(parts[3])) lead = parts[3];
  } else if (page === 'campaigns') {
    id = isId(parts[1]) ? parts[1] : null;
  } else if (page === 'outreach') {
    tab = parts[1] === 'calls' ? 'calls' : null;
  }
  if (!PAGES.includes(page)) page = 'overview';
  return { page, id, tab, lead, canonical: routeHash({ page, id, tab, lead }) };
}

/** The hash for a route object (the inverse of parseRoute). */
export function routeHash({ page = 'overview', id = null, tab = null, lead = null } = {}) {
  let hash = `#/${PAGES.includes(page) ? page : 'overview'}`;
  if (page === 'campaigns' && isId(id)) hash += `/${id}`;
  if (page === 'outreach' && tab === 'calls') hash += '/calls';
  if (isId(lead)) hash += `/lead/${lead}`;
  return hash;
}

// ---------------------------------------------------------------------------------------------
// Numbers for the overview: money, deltas, windows
// ---------------------------------------------------------------------------------------------

/** Money from integer cents: "$1,250.00" (currency code from the API; USD when unknown). */
export function formatMoney(cents, currency = 'USD', locale = 'en-US') {
  const n = Number(cents);
  if (cents === null || cents === undefined || !Number.isFinite(n)) return '–';
  const code = typeof currency === 'string' && /^[A-Za-z]{3}$/.test(currency) ? currency.toUpperCase() : 'USD';
  try {
    return new Intl.NumberFormat(locale, { style: 'currency', currency: code }).format(n / 100);
  } catch {
    return `${(n / 100).toFixed(2)} ${code}`;
  }
}

/** Short numbers for tiles: 950, 1.2k, 34k, 1.5M. */
export function compactNumber(value) {
  const n = Number(value);
  if (value === null || value === undefined || !Number.isFinite(n)) return '–';
  const abs = Math.abs(n);
  if (abs < 1000) return String(Math.round(n));
  if (abs < 10000) return `${(n / 1000).toFixed(1).replace(/\.0$/, '')}k`;
  if (abs < 1e6) return `${Math.round(n / 1000)}k`;
  return `${(n / 1e6).toFixed(1).replace(/\.0$/, '')}M`;
}

/**
 * Sums of series[key] over the last `size` entries and the `size` entries before them
 * (series oldest first). Missing or non-numeric values count as 0.
 */
export function windowSums(series, key, size = 7) {
  const list = Array.isArray(series) ? series : [];
  const values = list.map((row) => {
    const n = Number(row && row[key]);
    return Number.isFinite(n) ? n : 0;
  });
  const n = Math.max(1, Math.floor(Number(size) || 7));
  const current = values.slice(-n).reduce((a, b) => a + b, 0);
  const previous = values.slice(-2 * n, -n).reduce((a, b) => a + b, 0);
  return { current, previous };
}

/**
 * How current compares with previous: {direction: "up" | "down" | "flat", pct (whole percent or
 * null when previous is 0), diff}.
 */
export function delta(current, previous) {
  const c = Number(current) || 0;
  const p = Number(previous) || 0;
  const diff = c - p;
  const direction = diff > 0 ? 'up' : diff < 0 ? 'down' : 'flat';
  const pct = p > 0 ? Math.round((diff / p) * 100) : null;
  return { direction, pct, diff };
}

/** A share between 0 and 1 as a whole percentage string, or "–" when unknown. */
export function formatRate(rate) {
  const n = Number(rate);
  if (rate === null || rate === undefined || !Number.isFinite(n)) return '–';
  const pct = Math.max(0, Math.min(1, n)) * 100;
  return `${pct > 0 && pct < 1 ? pct.toFixed(1) : Math.round(pct)}%`;
}

/** "Good morning" / "Good afternoon" / "Good evening" for a local hour. */
export function greeting(date = new Date()) {
  const hour = date instanceof Date ? date.getHours() : Number(date);
  if (hour >= 5 && hour < 12) return 'Good morning';
  if (hour >= 12 && hour < 18) return 'Good afternoon';
  return 'Good evening';
}

/** "1 lead" / "3 leads" (formatted count). */
export function plural(n, singular, pluralForm = `${singular}s`) {
  const count = Number(n) || 0;
  return `${formatCount(count)} ${count === 1 ? singular : pluralForm}`;
}

const ACTIVITY_NOUNS = {
  campaign_started: ['campaign started', 'campaigns started'],
  campaign_completed: ['campaign finished', 'campaigns finished'],
  campaign_failed: ['campaign stopped with a problem', 'campaigns stopped with a problem'],
  lead_qualified: ['business worth pitching found', 'businesses worth pitching found'],
  preview_built: ['preview website built', 'preview websites built'],
  email_sent: ['email sent', 'emails sent'],
  email_sent_dry_run: ['practice email written (dry run)', 'practice emails written (dry run)'],
  reply: ['reply', 'replies'],
  payment: ['payment', 'payments'],
  opt_out: ['opt-out', 'opt-outs'],
  call_outcome: ['call logged', 'calls logged'],
  renewal: ['renewal paid', 'renewals paid'],
  renewal_failed: ['renewal payment failed', 'renewal payments failed'],
  subscription_ended: ['monthly plan ended', 'monthly plans ended'],
  refund: ['refund', 'refunds'],
  chargeback: ['chargeback update', 'chargeback updates'],
};
const ACTIVITY_ORDER = ['payment', 'chargeback', 'refund', 'renewal_failed', 'renewal', 'subscription_ended', 'reply', 'lead_qualified', 'preview_built', 'email_sent', 'email_sent_dry_run',
  'campaign_started', 'campaign_completed', 'campaign_failed', 'call_outcome', 'opt_out'];

/**
 * Plain sentences about the activity items newer than `since` (ISO), most important first:
 * ["2 replies", "14 businesses found without a website", ...]. Autopilot notes are not counted.
 */
export function summarizeSince(items, since) {
  const cutoff = since ? new Date(since).getTime() : Number.NEGATIVE_INFINITY;
  const counts = {};
  for (const item of Array.isArray(items) ? items : []) {
    if (!item || typeof item.kind !== 'string' || !ACTIVITY_NOUNS[item.kind]) continue;
    const at = new Date(item.at).getTime();
    if (!Number.isFinite(at) || at <= cutoff) continue;
    counts[item.kind] = (counts[item.kind] || 0) + 1;
  }
  return ACTIVITY_ORDER.filter((kind) => counts[kind])
    .map((kind) => plural(counts[kind], ACTIVITY_NOUNS[kind][0], ACTIVITY_NOUNS[kind][1]));
}

// ---------------------------------------------------------------------------------------------
// Dashboard-managed settings
// ---------------------------------------------------------------------------------------------

/** Map of setting key -> field from GET /api/settings groups. */
export function settingsIndex(data) {
  const out = new Map();
  const groups = data && Array.isArray(data.groups) ? data.groups : [];
  for (const group of groups) {
    for (const field of Array.isArray(group && group.fields) ? group.fields : []) {
      if (field && typeof field.key === 'string') out.set(field.key, { ...field, group: group.key });
    }
  }
  return out;
}

/** True for the values the engine reads as "on". */
export function truthy(value) {
  if (value === true) return true;
  if (typeof value === 'number') return value !== 0;
  return typeof value === 'string' && ['1', 'true', 'yes', 'on'].includes(value.trim().toLowerCase());
}

/**
 * The value to send for a setting field from what the owner entered: {value} (string, number,
 * boolean or null to clear) or {error}. Empty text clears a non-secret field; an empty secret
 * means "keep the saved one" ({skip: true}).
 */
export function settingValue(field, raw) {
  const type = field && field.type;
  if (type === 'bool') return { value: truthy(raw) };
  const text = typeof raw === 'string' ? raw.trim() : raw === null || raw === undefined ? '' : String(raw).trim();
  if (type === 'secret') return text ? { value: text } : { skip: true };
  if (!text) return { value: null };
  if (type === 'number') {
    const n = Number(text);
    if (!Number.isFinite(n)) return { error: 'Enter a number.' };
    return { value: n };
  }
  if (type === 'email' && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(text)) return { error: 'Enter an email address.' };
  if (type === 'url' && !safeHttpUrl(text)) return { error: 'Enter a full address starting with https://' };
  return { value: text };
}

/** Field errors from a 422 body {detail: [{loc: ["values", KEY], msg}]} as a Map key -> message. */
export function fieldErrors(body, prefix = 'values') {
  const out = new Map();
  const detail = body && Array.isArray(body.detail) ? body.detail : [];
  for (const item of detail) {
    const loc = Array.isArray(item && item.loc) ? item.loc.map(String) : [];
    const at = loc.indexOf(prefix);
    const key = at >= 0 ? loc[at + 1] : loc.filter((p) => p !== 'body')[0];
    if (key && !out.has(key)) out.set(key, typeof item.msg === 'string' ? item.msg : 'This value is not valid.');
  }
  return out;
}

/** Steps from a setup item's "how" text: lines or numbered sentences, trimmed, non-empty. */
export function splitSteps(how) {
  if (Array.isArray(how)) return how.map((s) => String(s).trim()).filter(Boolean);
  const text = typeof how === 'string' ? how.trim() : '';
  if (!text) return [];
  // "1. Do this 2. Then that" on one line is split at each number; other text only at line breaks.
  const pieces = /^1[.)]\s/.test(text) ? text.split(/\r?\n|\s(?=\d{1,2}[.)]\s)/) : text.split(/\r?\n/);
  return pieces.map((s) => s.replace(/^\s*(?:\d{1,2}[.)]|[-*•])\s+/, '').trim()).filter(Boolean);
}

/**
 * A region the owner typed for the autopilot plan: {value} (trimmed, inner whitespace collapsed)
 * or {error}. existing (array) is checked case-insensitively for duplicates.
 */
export function checkRegion(text, existing = []) {
  const value = String(text ?? '').replace(/\s+/g, ' ').trim();
  if (!value) return { error: 'Type a city, county or ZIP code first.' };
  if (value.length > 120) return { error: 'Keep each region under 120 characters.' };
  const bbox = parseBbox(value);
  if (bbox && bbox.error) return { error: bbox.error };
  const list = Array.isArray(existing) ? existing : [];
  if (list.some((r) => String(r).toLowerCase() === value.toLowerCase())) return { error: 'That region is already in the plan.' };
  if (list.length >= 50) return { error: 'The plan holds up to 50 regions.' };
  return { value };
}

// The engine words go-live blockers for operators ("set RESEND_API_KEY or SMTP_HOST"). The
// dashboard shows them in plain language, with the Setup step that fixes each one. Unknown text
// is shown as it is, so a new blocker is never hidden.
const BLOCKER_RULES = [
  { test: /DRY_RUN/, text: 'Practice mode (dry run) is on. Switch it off below when everything else is ready.', step: 'go_live' },
  { test: /OPERATOR_BUSINESS_NAME/, text: 'Add your business name.', step: 'business' },
  { test: /OPERATOR_POSTAL_ADDRESS/, text: 'Add a real postal address. The law requires it in every marketing email.', step: 'business' },
  { test: /OPERATOR_REPLY_EMAIL/, text: 'Add the email address where replies should go.', step: 'business' },
  { test: /RESEND_API_KEY|SMTP_HOST|sending channel|mailbox for pitches/i, text: 'Connect your own mailbox (SMTP) to send pitches. Resend only sends the welcome email, because its rules forbid cold email.', step: 'email' },
  { test: /REPLY_WEBHOOK_SECRET/, text: 'Add a reply secret (Advanced settings) so replies, bounces and unsubscribes reach the engine. With Resend, paste the signing secret of your Resend webhook (it starts with whsec_); press Generate only if you do not use Resend.', step: 'group:advanced' },
  { test: /PUBLIC_BASE_URL/, text: 'Put the engine online at a public https address, so links in your emails work for everyone.', step: 'engine_online' },
  { test: /PREVIEW_BASE_URL|previews are not publicly reachable/i, text: 'Publish the preview websites at a public https address, so business owners can open them.', step: 'engine_online' },
];

/**
 * {text, step, original} for one go-live blocker: plain words plus where to fix it: a Setup step
 * key, "group:<settings group key>", or null.
 */
export function friendlyBlocker(raw) {
  const original = String(raw ?? '').trim();
  for (const rule of BLOCKER_RULES) {
    if (rule.test.test(original)) return { text: rule.text, step: rule.step, original };
  }
  return { text: original, step: null, original };
}

/** Plain, de-duplicated blocker sentences; dropDryRun leaves out the "dry run is on" one. */
export function friendlyBlockers(list, { dropDryRun = false } = {}) {
  const out = [];
  const seen = new Set();
  for (const raw of Array.isArray(list) ? list : []) {
    const b = friendlyBlocker(raw);
    if (!b.text || (dropDryRun && /DRY_RUN/.test(b.original)) || seen.has(b.text)) continue;
    seen.add(b.text);
    out.push(b);
  }
  return out;
}

// Settings that can never clear a go-live blocker. When a save turns practice mode off with only
// these changed and Setup already says live is not ready, the dashboard lists what is missing
// straight away instead of asking "Go live?" first and then reporting the engine's refusal.
const LIVE_NEUTRAL_KEYS = new Set(['DRY_RUN', 'REQUIRE_APPROVAL', 'DAILY_SEND_CAP']);

/**
 * The go-live blockers that make this save fail for sure, from the last GET /api/setup: [] when the
 * save does not turn DRY_RUN off, when Setup is unknown or ready, or when the save changes other
 * settings too (they might clear a blocker, so the engine decides).
 */
export function knownLiveBlockers(values, setup) {
  if (!values || typeof values !== 'object' || values.DRY_RUN !== false) return [];
  if (!setup || typeof setup !== 'object' || setup.live_ready !== false) return [];
  if (Object.keys(values).some((key) => !LIVE_NEUTRAL_KEYS.has(key))) return [];
  const list = (Array.isArray(setup.live_blockers) ? setup.live_blockers : [])
    .map((b) => String(b ?? '').trim()).filter(Boolean);
  return list.length ? list : ['Finish the steps in Setup first.'];
}

/**
 * What the go-live confirmation says about reviewing emails before they go out. requireApproval
 * is the REQUIRE_APPROVAL setting (true, false, or null when unknown); autopilot is the
 * GET /api/autopilot document (or null). Autopilot approves its own pitches when its auto_approve
 * is on, whatever REQUIRE_APPROVAL says. Returns {text, reviewed (every batch waits for the
 * owner), autopilotApproves, offerTurnOff (turning auto_approve off would bring the review back)}.
 */
export function approvalNotice({ requireApproval = null, autopilot = null } = {}) {
  const autoApprove = Boolean(autopilot && typeof autopilot === 'object' && autopilot.auto_approve);
  const enabled = Boolean(autopilot && typeof autopilot === 'object' && autopilot.enabled);
  if (requireApproval === false) {
    return { reviewed: false, autopilotApproves: autoApprove, offerTurnOff: false,
      text: 'Approval is switched off (Safety switches): every pitch is sent without your review.' };
  }
  if (autoApprove) {
    return { reviewed: false, autopilotApproves: true, offerTurnOff: true, text: enabled
      ? 'Autopilot approves its own pitches automatically: they are sent without your review.'
      : 'Autopilot is set to approve its own pitches automatically: once it is on, they are sent without your review.' };
  }
  if (requireApproval === true) {
    return { reviewed: true, autopilotApproves: false, offerTurnOff: false, text: 'Every batch still waits for your approval.' };
  }
  return { reviewed: false, autopilotApproves: false, offerTurnOff: false,
    text: 'Check the Safety switches to see whether batches wait for your approval.' };
}

/** Joins names as "A", "A and B", "A, B and C". */
function listWords(names) {
  if (names.length < 2) return names.join('');
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

/** The daily budget the hint suggests: about 400 Brave searches at $0.005 each. */
export const SUGGESTED_PAID_BUDGET_USD = 2;

/**
 * Why a saved paid search key does nothing for autopilot: its campaigns use Brave, Serper and
 * Google Places only within the paid budget per day, and 0 switches them off. names lists the
 * configured paid providers ("Brave", "Serper", "Google Places"); '' when there is nothing to say.
 */
export function paidKeyBudgetHint(names, budget) {
  const list = (Array.isArray(names) ? names : []).map((n) => String(n ?? '').trim()).filter(Boolean);
  const n = Number(budget);
  if (!list.length || (Number.isFinite(n) && n > 0)) return '';
  const subject = list.length === 1 ? `Your ${list[0]} key is` : `Your ${listWords(list)} keys are`;
  const search = list.some((name) => name === 'Brave' || name === 'Serper');
  return `${subject} not used by autopilot while its paid search budget is $0. Set a daily budget, for example `
    + `$${SUGGESTED_PAID_BUDGET_USD} (about 400 Brave searches), so autopilot `
    + `${search ? 'can confirm which businesses really have no website' : 'can use it'}.`;
}

/** What kind of email or SMS a message is: {text, customer} ("First email", "Follow-up 2", the welcome email). */
export function emailKindLabel(message) {
  const m = message && typeof message === 'object' ? message : {};
  if (m.variant === 'welcome') return { text: 'Welcome email (new customer)', customer: true };
  const touch = Number(m.touch);
  const followUp = Number.isFinite(touch) && touch > 1 ? Math.floor(touch) - 1 : 0;
  return { text: followUp ? `Follow-up ${followUp}` : 'First email', customer: false };
}

/** How many of the messages (GET /api/messages items) whose id is in ids are after-sale welcome emails. */
export function welcomeEmailsIn(messages, ids) {
  const wanted = ids instanceof Set ? ids : new Set(Array.isArray(ids) ? ids : []);
  let count = 0;
  for (const m of Array.isArray(messages) ? messages : []) {
    if (m && typeof m === 'object' && m.variant === 'welcome' && wanted.has(m.id)) count += 1;
  }
  return count;
}

/**
 * The approval dialog's line about welcome emails in a batch: they go to customers who paid, not
 * to cold prospects, so the owner should know before approving them ('' when there are none).
 */
export function welcomeApprovalNote(count) {
  const n = Math.max(0, Math.floor(Number(count) || 0));
  if (!n) return '';
  return n === 1
    ? 'This batch includes a welcome email to a new customer who has paid. Read it in Outreach first if you want to check it.'
    : `This batch includes ${n} welcome emails to new customers who have paid. Read them in Outreach first if you want to check them.`;
}

/** A random secret as lowercase hex (bytes from the browser's cryptographic generator). */
export function randomSecret(byteCount = 32) {
  const n = Math.max(16, Math.min(64, Math.floor(Number(byteCount) || 32)));
  const bytes = new Uint8Array(n);
  globalThis.crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}
