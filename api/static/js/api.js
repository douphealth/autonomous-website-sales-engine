// API client for the control plane: connection storage, authenticated fetch and the SSE stream.
//
// Every request goes through ROUTES, the single list of API endpoints the UI calls
// (tests/app/test_phase6_ui.py checks it against the API contract and the app's routes).

import { buildQuery, createSSEParser, errorMessage, isId } from './helpers.js';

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
});

export class ApiError extends Error {
  constructor(status, message, body = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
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

// ---------------------------------------------------------------------------------------------
// Client
// ---------------------------------------------------------------------------------------------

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

export class ApiClient {
  /**
   * @param {{base?: string, token?: string}} conn  base '' means same origin.
   * @param {{onAuthError?: (err: ApiError) => void}} hooks
   */
  constructor(conn = {}, hooks = {}) {
    this.base = conn.base || '';
    this.token = conn.token || '';
    this.onAuthError = hooks.onAuthError || null;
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

  headers(accept, json) {
    const headers = { Accept: accept };
    if (json) headers['Content-Type'] = 'application/json';
    if (this.token) headers.Authorization = `Bearer ${this.token}`;
    return headers;
  }

  /**
   * Call a route. Resolves with the parsed JSON body (or the Response when raw is set) and
   * rejects with ApiError for HTTP errors and network failures.
   */
  async request(route, { id, query, body, signal, raw = false, accept = 'application/json' } = {}) {
    const { method, url } = this.target(route, id, query);
    let res;
    try {
      res = await fetch(url, {
        method,
        headers: this.headers(accept, body !== undefined),
        body: body === undefined ? undefined : JSON.stringify(body),
        signal,
        cache: 'no-store',
        credentials: this.base ? 'omit' : 'same-origin',
        referrerPolicy: 'no-referrer',
      });
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      const cors = this.base ? ' and that CORS_ORIGINS on the server lists the origin of this page' : '';
      throw new ApiError(0, `Could not reach the API at ${this.label}. Check that it is running${cors}.`);
    }
    if (res.ok && raw) return res;
    const data = await readBody(res);
    if (!res.ok) {
      const err = new ApiError(res.status, errorMessage(res.status, data), data);
      if (err.isAuth && this.onAuthError) this.onAuthError(err);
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
