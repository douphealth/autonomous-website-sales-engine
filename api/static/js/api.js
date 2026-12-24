// API client for the control plane: connection storage, authenticated fetch and the SSE stream.
//
// Every request goes through ROUTES, the single list of API endpoints the UI calls
// (tests/app/test_phase6_ui.py checks it against the API contract and the app's routes).

import { buildQuery, createSSEParser, errorMessage, isId, mixedContentProblem, parseRuntimeConfig } from './helpers.js';

export const ROUTES = Object.freeze({
  health: 'GET /api/health',
  config: 'GET /api/config',
  campaigns: 'GET /api/campaigns',
  createCampaign: 'POST /api/campaigns',
  campaign: 'GET /api/campaigns/{id}',
  campaignLeads: 'GET /api/campaigns/{id}/leads',
  campaignEvents: 'GET /api/campaigns/{id}/events',
  cancelCampaign: 'POST /api/campaigns/{id}/cancel',
  resumeCampaign: 'POST /api/campaigns/{id}/resume',
  pitch: 'POST /api/campaigns/{id}/pitch',
  campaignMessages: 'GET /api/campaigns/{id}/messages',
  exportCampaign: 'GET /api/campaigns/{id}/export',
  approveMessages: 'POST /api/messages/approve',
  resolveMessage: 'POST /api/messages/{id}/resolve',
  callOutcome: 'POST /api/messages/{id}/call-outcome',
  lead: 'GET /api/leads/{id}',
  rebuildPreview: 'POST /api/leads/{id}/rebuild-preview',
  markDelivered: 'POST /api/leads/{id}/delivered',
  order: 'GET /api/leads/{id}/order',
  orderStep: 'POST /api/leads/{id}/order/steps',
  orderFinalSite: 'POST /api/leads/{id}/order/final-site',
  orderVerifyDelivery: 'POST /api/leads/{id}/order/verify-delivery',
  orderPackage: 'GET /api/leads/{id}/order/package',
  replyOutcome: 'POST /api/leads/{id}/reply-outcome',
  optOut: 'POST /api/leads/{id}/opt-out',
  ownerTime: 'POST /api/leads/{id}/time',
  allLeads: 'GET /api/leads',
  leadsToday: 'GET /api/leads/today',
  leadsToCheck: 'GET /api/leads/to-check',
  siteCheck: 'POST /api/leads/{id}/site-check',
  markLead: 'POST /api/leads/{id}/mark',
  allMessages: 'GET /api/messages',
  overview: 'GET /api/overview',
  activity: 'GET /api/activity',
  attention: 'GET /api/attention',
  revenue: 'GET /api/revenue',
  settings: 'GET /api/settings',
  updateSettings: 'PATCH /api/settings',
  setup: 'GET /api/setup',
  autopilot: 'GET /api/autopilot',
  updateAutopilot: 'PATCH /api/autopilot',
  runAutopilot: 'POST /api/autopilot/run-now',
  selfTest: 'GET /api/self-test',
  startSelfTest: 'POST /api/self-test',
  selfTestSendPitch: 'POST /api/self-test/send-pitch',
  selfTestReply: 'POST /api/self-test/reply',
  selfTestPay: 'POST /api/self-test/pay',
  selfTestSendWelcome: 'POST /api/self-test/send-welcome',
  selfTestDeliver: 'POST /api/self-test/deliver',
  deleteSelfTest: 'DELETE /api/self-test',
  system: 'GET /api/system',
  testAlert: 'POST /api/system/test-alert',
  backup: 'POST /api/system/backup',
  pair: 'POST /api/pair',
  devices: 'GET /api/devices',
  createPairingCode: 'POST /api/devices/pairing-code',
  revokeDevice: 'DELETE /api/devices/{id}',
});

/** Where the deployment's runtime configuration lives (dist/config.json on Pages, a route on the engine). */
export const RUNTIME_CONFIG_PATH = './config.json';

/**
 * The same configuration when the Pages build wrote it into the page itself (one request less at
 * every start), or null: then config.json is asked, as before.
 */
export function builtConfig() {
  const doc = globalThis.document;
  const meta = doc && typeof doc.querySelector === 'function' ? doc.querySelector('meta[name="wse-config"]') : null;
  if (!meta || typeof meta.getAttribute !== 'function') return null;
  try {
    return parseRuntimeConfig(JSON.parse(meta.getAttribute('content')));
  } catch {
    return null;
  }
}

/**
 * Read config.json: {apiUrl} with apiUrl an https:// origin (or loopback http) preset by the
 * deployment, or '' when the file is missing, unreadable or holds no usable address.
 */
export async function loadRuntimeConfig() {
  const built = builtConfig();
  if (built) return built;
  try {
    const res = await fetch(RUNTIME_CONFIG_PATH, {
      cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer', headers: { Accept: 'application/json' },
    });
    if (!res.ok || !(res.headers.get('content-type') || '').includes('json')) return { apiUrl: '' };
    return parseRuntimeConfig(await res.json());
  } catch {
    return { apiUrl: '' };
  }
}

export class ApiError extends Error {
  constructor(status, message, body = null, retryAfter = 0) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
    /** Seconds from a Retry-After header (429), else 0. */
    this.retryAfter = retryAfter;
  }

  get isAuth() {
    return this.status === 401 || this.status === 403;
  }
}

// ---------------------------------------------------------------------------------------------
// Connection (API base URL and token). Kept in sessionStorage, or in localStorage only when the
// operator ticks "Remember on this device".
// ---------------------------------------------------------------------------------------------

const STORAGE_KEY = 'wse.controlPlane.connection';

function stores() {
  const out = [];
  for (const name of ['localStorage', 'sessionStorage']) {
    try {
      const s = globalThis[name];
      if (s) out.push([name, s]);
    } catch {
      // Storage can be blocked (privacy settings); the UI then asks again on each load.
    }
  }
  return out;
}

/** The saved connection {base, token, remember} or null. */
export function loadConnection() {
  for (const [name, store] of stores()) {
    try {
      const raw = store.getItem(STORAGE_KEY);
      if (!raw) continue;
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object') {
        return {
          base: typeof parsed.base === 'string' ? parsed.base : '',
          token: typeof parsed.token === 'string' ? parsed.token : '',
          remember: name === 'localStorage',
        };
      }
    } catch {
      // ignore unreadable entries
    }
  }
  return null;
}

export function saveConnection({ base, token }, remember) {
  clearConnection();
  const target = stores().find(([name]) => name === (remember ? 'localStorage' : 'sessionStorage'));
  if (!target) return;
  try {
    target[1].setItem(STORAGE_KEY, JSON.stringify({ base: base || '', token: token || '' }));
  } catch {
    // quota or privacy mode: the connection lasts for this page only
  }
}

export function clearConnection() {
  for (const [, store] of stores()) {
    try {
      store.removeItem(STORAGE_KEY);
    } catch {
      // ignore
    }
  }
}

// The last engine ADDRESS this browser connected to (never a key), so the connect screen can
// prefill it after a disconnect or on the next visit.
const LAST_ENGINE_KEY = 'wse.controlPlane.lastEngine';

export function loadLastEngine() {
  try {
    const value = globalThis.localStorage ? globalThis.localStorage.getItem(LAST_ENGINE_KEY) : '';
    return typeof value === 'string' && /^https?:\/\/[^\s]+$/.test(value) && value.length <= 300 ? value : '';
  } catch {
    return '';
  }
}

export function saveLastEngine(base) {
  try {
    if (base) globalThis.localStorage.setItem(LAST_ENGINE_KEY, String(base));
  } catch {
    // blocked storage: the address is simply not prefilled next time
  }
}

// ---------------------------------------------------------------------------------------------
// Client
// ---------------------------------------------------------------------------------------------

// A proxy or tunnel answering for an engine that is not there: Bad Gateway, Service Unavailable or
// Gateway Timeout, or Cloudflare's 52x/530 pages, without the engine's JSON body. (The engine's own
// 503 from /api/health carries JSON: the engine is up, its database is not.)
const GATEWAY_DOWN = new Set([502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 527, 530]);

export function gatewayDown(status, body) {
  return GATEWAY_DOWN.has(status) && !(body && typeof body === 'object');
}

async function readBody(res) {
  const type = res.headers.get('content-type') || '';
  try {
    if (type.includes('json')) return await res.json();
    const text = await res.text();
    return text.length > 2000 ? text.slice(0, 2000) : text;
  } catch {
    return null;
  }
}

/**
 * Whether the engine itself answers at base, not only a proxy or tunnel in front of it: its icon
 * loads without CORS. Only https engines sit behind a proxy; any other answer is the engine's own.
 */
function engineServes(base) {
  if (!base.startsWith('https:') || typeof globalThis.Image !== 'function') return Promise.resolve(true);
  return new Promise((resolve) => {
    const img = new globalThis.Image();
    img.onload = () => resolve(true);
    img.onerror = () => resolve(false);
    setTimeout(() => resolve(false), 8000);
    img.src = `${base}/static/favicon.svg?${Date.now()}`;
  });
}

export class ApiClient {
  /**
   * @param {{base?: string, token?: string}} conn  base '' means same origin.
   * @param {{onAuthError?: (err: ApiError) => void, onReachability?: (reachable: boolean) => void}} hooks
   *   onReachability runs after every request: false when nothing answered (the engine or the
   *   computer it runs on is off, or a tunnel in front of it has no engine behind it), true otherwise.
   */
  constructor(conn = {}, hooks = {}) {
    this.base = conn.base || '';
    this.token = conn.token || '';
    this.onAuthError = hooks.onAuthError || null;
    this.onReachability = hooks.onReachability || null;
  }

  reachable(ok) {
    if (!this.onReachability) return;
    try {
      this.onReachability(ok);
    } catch {
      // a listener problem never breaks a request
    }
  }

  /** Where the API lives, for messages ("this origin" when same-origin). */
  get label() {
    if (!this.base) return globalThis.location ? globalThis.location.host : 'this origin';
    try {
      return new URL(this.base).host;
    } catch {
      return this.base;
    }
  }

  target(route, id, query) {
    const spec = ROUTES[route];
    if (!spec) throw new Error(`unknown route ${route}`);
    const [method, template] = spec.split(' ');
    let path = template;
    if (path.includes('{id}')) {
      if (!isId(id)) throw new ApiError(400, 'That id is not valid.');
      path = path.replace('{id}', encodeURIComponent(id));
    }
    return { method, url: `${this.base}${path}${buildQuery(query)}` };
  }

  headers(accept, json, auth = true) {
    const headers = { Accept: accept };
    if (json) headers['Content-Type'] = 'application/json';
    if (this.token && auth) headers.Authorization = `Bearer ${this.token}`;
    return headers;
  }

  /**
   * Call a route. Resolves with the parsed JSON body (or the Response when raw is set) and
   * rejects with ApiError for HTTP errors and network failures. auth false sends no
   * Authorization header and no cookies (pairing: the code is the only credential).
   */
  async request(route, { id, query, body, signal, raw = false, accept = 'application/json', quiet = false, auth = true } = {}) {
    const { method, url } = this.target(route, id, query);
    let res;
    try {
      res = await fetch(url, {
        method,
        headers: this.headers(accept, body !== undefined, auth),
        body: body === undefined ? undefined : JSON.stringify(body),
        signal,
        cache: 'no-store',
        credentials: this.base || !auth ? 'omit' : 'same-origin',
        referrerPolicy: 'no-referrer',
      });
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      this.reachable(false);
      throw new ApiError(0, `Can't reach your engine at ${this.label}. Check that it is running.`);
    }
    if (res.ok && raw) {
      this.reachable(true);
      return res;
    }
    const data = await readBody(res);
    this.reachable(!gatewayDown(res.status, data));
    if (!res.ok) {
      const wait = Number.parseInt(res.headers.get('retry-after') || '', 10);
      const err = new ApiError(res.status, errorMessage(res.status, data), data, Number.isFinite(wait) && wait > 0 ? wait : 0);
      if (err.isAuth && this.onAuthError && !quiet) this.onAuthError(err);
      throw err;
    }
    return data;
  }

  /** {ok, db, queue, dry_run, version}; a 503 with that body (database down) is returned, not thrown. */
  async health(opts) {
    try {
      return await this.request('health', opts);
    } catch (err) {
      if (err instanceof ApiError && err.status === 503 && err.body && typeof err.body === 'object' && 'ok' in err.body) {
        return err.body;
      }
      throw err;
    }
  }

  config() { return this.request('config'); }

  campaigns() { return this.request('campaigns'); }

  createCampaign(body) { return this.request('createCampaign', { body }); }

  campaign(id, query, signal) { return this.request('campaign', { id, query, signal }); }

  leads(id, query, signal) { return this.request('campaignLeads', { id, query, signal }); }

  cancel(id) { return this.request('cancelCampaign', { id, body: {} }); }

  resume(id) { return this.request('resumeCampaign', { id, body: {} }); }

  pitch(id, body) { return this.request('pitch', { id, body }); }

  messages(id, query, signal) { return this.request('campaignMessages', { id, query, signal }); }

  approve(ids) { return this.request('approveMessages', { body: { ids } }); }

  resolve(id, outcome) { return this.request('resolveMessage', { id, body: { outcome } }); }

  callOutcome(id, outcome, note) {
    const body = note ? { outcome, note } : { outcome };
    return this.request('callOutcome', { id, body });
  }

  lead(id, signal) { return this.request('lead', { id, signal }); }

  rebuildPreview(id) { return this.request('rebuildPreview', { id, body: {} }); }

  markDelivered(id, note) { return this.request('markDelivered', { id, body: note ? { note } : {} }); }
  order(id) { return this.request('order', { id }); }
  orderStep(id, body) { return this.request('orderStep', { id, body }); }
  orderFinalSite(id) { return this.request('orderFinalSite', { id, body: {} }); }
  orderVerifyDelivery(id, url) { return this.request('orderVerifyDelivery', { id, body: { url } }); }
  /** The final site's files as a Blob (zip). */
  async orderPackage(id) {
    const res = await this.request('orderPackage', { id, raw: true, accept: 'application/zip' });
    return res.blob();
  }

  /** What came of a reply: handled | won | not_interested | opted_out. Closes its inbox item. */
  replyOutcome(id, outcome, note) { return this.request('replyOutcome', { id, body: note ? { outcome, note } : { outcome } }); }

  /** An unsubscribe request received by hand: the business is never contacted again. */
  optOut(id, note) { return this.request('optOut', { id, body: note ? { note } : {} }); }
  ownerTime(id, minutes) { return this.request('ownerTime', { id, body: { minutes } }); }

  /** Leads across all campaigns: {state, q, profession, campaign_id, sort, limit, offset}. */
  allLeads(query, signal) { return this.request('allLeads', { query, signal }); }

  // The next four exist only when GET /api/config lists the feature: today, to_check, marks (app.has).

  /** Leads ready to contact, best first: {items: [{rank, lead, action, why, message?, marks?}], total, to_check}. */
  leadsToday(limit, signal) { return this.request('leadsToday', { query: { limit }, signal }); }

  /** Businesses only a person can settle: {items: [{lead, why, search_url, maybe}], total}. */
  leadsToCheck(limit, signal) { return this.request('leadsToCheck', { query: { limit }, signal }); }

  /** What the owner found in a normal search: result no_website | has_website (with an optional address). */
  siteCheck(id, result, url) { return this.request('siteCheck', { id, body: url ? { result, url } : { result } }); }

  /** The owner's note on a lead: seen | called | not_interested | none. */
  markLead(id, mark) { return this.request('markLead', { id, body: { mark } }); }

  /** Messages across all campaigns: {status, channel, campaign_id, limit, offset}. */
  allMessages(query, signal) { return this.request('allMessages', { query, signal }); }

  overview(days = 30, signal) { return this.request('overview', { query: { days }, signal }); }

  activity(query, signal) { return this.request('activity', { query, signal }); }

  attention(signal) { return this.request('attention', { signal }); }

  revenue(signal) { return this.request('revenue', { signal }); }

  settings() { return this.request('settings'); }

  /** values: {KEY: value | null}; null puts a setting back to the engine file or the default. */
  updateSettings(values) { return this.request('updateSettings', { body: { values } }); }

  setup(signal) { return this.request('setup', { signal }); }

  autopilot(signal) { return this.request('autopilot', { signal }); }

  updateAutopilot(patch) { return this.request('updateAutopilot', { body: patch }); }

  runAutopilot() { return this.request('runAutopilot', { body: {} }); }

  /** The self-test: where it stands ({active: false} when there is none). */
  selfTest(signal) { return this.request('selfTest', { signal }); }

  startSelfTest(body) { return this.request('startSelfTest', { body }); }

  selfTestSendPitch() { return this.request('selfTestSendPitch', { body: {} }); }

  selfTestReply(kind) { return this.request('selfTestReply', { body: { kind } }); }

  selfTestPay() { return this.request('selfTestPay', { body: {} }); }

  selfTestSendWelcome() { return this.request('selfTestSendWelcome', { body: {} }); }

  selfTestDeliver() { return this.request('selfTestDeliver', { body: {} }); }

  deleteSelfTest() { return this.request('deleteSelfTest'); }

  system(signal) { return this.request('system', { signal }); }

  testAlert() { return this.request('testAlert', { body: {} }); }

  backup() { return this.request('backup', { body: {} }); }

  /**
   * Trade a pairing code for this browser's own device key: {token, device}. Sends no
   * Authorization header and no cookies; failures reject with ApiError (body.reason invalid,
   * expired, used or locked; retryAfter seconds when locked) and never sign the app out.
   */
  /** Redeem a pairing code. signedIn: send this browser's current key too, so the engine does not count a mistake
   *  against the pairing limit (used when a connected browser swaps its master key for a device key). */
  pair(code, name, { signedIn = false } = {}) {
    return this.request('pair', { body: { code, name: name || null }, auth: signedIn, quiet: true });
  }

  /** {devices: [{id, name, created_at, last_used_at, current}], auth: master | device | loopback}. */
  devices(signal) { return this.request('devices', { signal }); }

  /** {code: "XXXX-XXXX", expires_at, ttl_s}: a single-use code for another device. */
  createPairingCode() { return this.request('createPairingCode', { body: {} }); }

  /** Revoke a device's key at once (this browser's own included). quiet: a 401 does not sign out. */
  revokeDevice(id, { quiet = false } = {}) { return this.request('revokeDevice', { id, quiet }); }

  /**
   * Find out whether this connection works, for the Connect screen. Never throws. Returns
   * {kind, status?, health?, config?, gateway?, hadKey, base, pageOrigin} where gateway means a
   * proxy or tunnel answered for an engine that is not running, and kind is one of ok,
   * mixed_content, unreachable, cors, not_engine, needs_key, wrong_key, loopback_only,
   * server_error (helpers.describeProbe turns it into words).
   */
  async probe({ pageHref = globalThis.location ? globalThis.location.href : '' } = {}) {
    let pageOrigin = '';
    try {
      pageOrigin = new URL(pageHref).origin;
    } catch {
      pageOrigin = '';
    }
    const result = { kind: 'unknown', hadKey: Boolean(this.token), base: this.base, pageOrigin };
    if (this.base && pageHref && mixedContentProblem(pageHref, this.base)) return { ...result, kind: 'mixed_content' };
    const { url } = this.target('health');
    let res;
    try {
      res = await fetch(url, { method: 'GET', headers: { Accept: 'application/json' }, cache: 'no-store',
        credentials: this.base ? 'omit' : 'same-origin', referrerPolicy: 'no-referrer' });
    } catch {
      if (!this.base) return { ...result, kind: 'unreachable' };
      // A CORS refusal and a dead address look the same to fetch(). An opaque no-cors request
      // still resolves when something answers, which tells the two apart.
      try {
        await fetch(url, { method: 'GET', mode: 'no-cors', cache: 'no-store', credentials: 'omit',
          referrerPolicy: 'no-referrer' });
        return await engineServes(this.base) ? { ...result, kind: 'cors' }
          : { ...result, kind: 'unreachable', gateway: true };
      } catch {
        return { ...result, kind: 'unreachable' };
      }
    }
    const health = await readBody(res);
    if (gatewayDown(res.status, health)) return { ...result, kind: 'unreachable', gateway: true, status: res.status };
    if (!health || typeof health !== 'object' || !('ok' in health) || !('version' in health)) {
      return { ...result, kind: 'not_engine', status: res.status };
    }
    try {
      const config = await this.request('config', { quiet: true });
      return { ...result, kind: 'ok', health, config };
    } catch (err) {
      const status = err instanceof ApiError ? err.status : 0;
      if (status === 401) return { ...result, kind: this.token ? 'wrong_key' : 'needs_key', status, health };
      // A GET is refused with 403 only by the "no API_TOKEN: this machine only" rule.
      if (status === 403) return { ...result, kind: 'loopback_only', status, health };
      if (status === 0) return { ...result, kind: 'unreachable', health };
      return { ...result, kind: 'server_error', status, health };
    }
  }

  /** The export as a Blob (format "csv" or "json"). */
  async exportBlob(id, format) {
    const accept = format === 'csv' ? 'text/csv' : 'application/json';
    const res = await this.request('exportCampaign', { id, query: { format }, raw: true, accept });
    return res.blob();
  }

  /**
   * Read the campaign's event stream until the server closes it or signal aborts.
   * Calls onSnapshot(campaign) for each "snapshot" event and onActivity() for every chunk
   * (keepalives included), so callers can detect a stalled connection.
   */
  async stream(id, { signal, onSnapshot, onActivity } = {}) {
    const res = await this.request('campaignEvents', { id, signal, raw: true, accept: 'text/event-stream' });
    const type = res.headers.get('content-type') || '';
    if (!type.includes('text/event-stream') || !res.body || !res.body.getReader) {
      throw new ApiError(res.status, 'The API did not open an event stream.');
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder('utf-8');
    const parser = createSSEParser({
      onEvent(event) {
        if (event.type !== 'snapshot' || !onSnapshot) return;
        let data;
        try {
          data = JSON.parse(event.data);
        } catch {
          return;
        }
        if (data && typeof data === 'object') onSnapshot(data);
      },
    });
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (onActivity) onActivity();
        parser.push(decoder.decode(value, { stream: true }));
      }
      parser.push(decoder.decode());
    } finally {
      parser.end();
      try {
        reader.releaseLock();
      } catch {
        // already released
      }
    }
  }
}
