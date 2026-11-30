// Sales Engine control plane: entry point.
//
// Works same-origin when FastAPI serves it at / and as a static site (Cloudflare Pages), where it
// asks for the API address and token first. No framework, no external requests, no HTML parsing:
// see js/dom.js for how API data reaches the page.

import { ApiClient, ApiError, clearConnection, loadConnection, saveConnection } from './js/api.js';
import { CampaignView } from './js/campaign.js';
import { byId, clear, h, icon, pill, toast, withBusy } from './js/dom.js';
import {
  formatCount, humanize, isId, isTerminalStatus, mixedContentProblem, normalizeBaseUrl, parseBbox, percent,
} from './js/helpers.js';
import { LeadDialog } from './js/lead.js';

const HEALTH_MS = 30000;
const LIST_MS = 15000;
const PROVIDERS = ['google_places', 'serper', 'brave', 'llm', 'hunter', 'resend', 'smtp', 'twilio', 'stripe', 'cloudflare'];

const app = {
  api: null,
  config: null,
  health: null,
  campaigns: [],
  sameOrigin: true,
  view: null,
  leadDialog: null,
  timers: [],
  authPrompted: false,
  openLead(id) {
    if (!isId(id) || !app.view || !app.view.id) return;
    location.hash = `#/c/${app.view.id}/l/${id}`;
  },
  onCampaign(campaign) {
    upsertCampaign(campaign);
  },
};

// ---------------------------------------------------------------------------------------------
// Connection
// ---------------------------------------------------------------------------------------------

function hooks() {
  return {
    onAuthError(err) {
      if (app.authPrompted) return;
      app.authPrompted = true;
      stopApp();
      showConnect({ needBase: !app.sameOrigin, message: err.message, status: err.status });
    },
  };
}

function showOnly(id) {
  for (const name of ['boot', 'connect', 'app']) byId(name).hidden = name !== id;
}

function showConnect({ needBase = true, message = '', status = 0 } = {}) {
  showOnly('connect');
  const saved = loadConnection();
  byId('connect-base-field').hidden = !needBase;
  byId('connect-title').textContent = needBase ? 'Connect to your API' : 'API token required';
  byId('connect-intro').textContent = needBase
    ? 'This control plane runs in your browser and talks to the Sales Engine API that you run yourself.'
    : `The API at ${location.host} needs a token for this browser.`;
  if (saved) {
    if (saved.base) byId('connect-base').value = saved.base;
    byId('connect-remember').checked = saved.remember;
  }
  byId('connect-token').value = '';
  const box = clear(byId('connect-message'));
  box.hidden = !message;
  if (message) {
    const hint = status === 403 && !needBase
      ? ' Open the UI from this computer, or set API_TOKEN on the server and enter it here.' : '';
    box.append(icon('alert'), h('p', { text: `${message}${hint}` }));
  }
  byId('connect-cors').textContent = `CORS_ORIGINS=${location.origin}`;
  byId('connect-help').hidden = !needBase;
  (needBase ? byId('connect-base') : byId('connect-token')).focus();
}

async function onConnect(event) {
  event.preventDefault();
  const needBase = !byId('connect-base-field').hidden;
  const errorEl = byId('connect-base-error');
  errorEl.hidden = true;
  byId('connect-base').removeAttribute('aria-invalid');
  let base = '';
  if (needBase) {
    const parsed = normalizeBaseUrl(byId('connect-base').value);
    const problem = parsed.url ? mixedContentProblem(location.href, parsed.url) : null;
    if (parsed.error || problem) {
      errorEl.textContent = parsed.error || problem;
      errorEl.hidden = false;
      byId('connect-base').setAttribute('aria-invalid', 'true');
      byId('connect-base').focus();
      return;
    }
    base = parsed.url === location.origin ? '' : parsed.url;
  }
  const token = byId('connect-token').value.trim();
  const client = new ApiClient({ base, token }, {});
  const box = clear(byId('connect-message'));
  box.hidden = true;
  await withBusy(byId('connect-submit'), async () => {
    try {
      const health = await client.health();
      if (!health || typeof health !== 'object' || !('ok' in health)) {
        throw new ApiError(0, 'That address answered, but it is not a Sales Engine API.');
      }
      await client.config();
      saveConnection({ base, token }, byId('connect-remember').checked);
      app.sameOrigin = !base;
      app.api = new ApiClient({ base, token }, hooks());
      app.authPrompted = false;
      byId('connect-token').value = '';
      await start();
    } catch (err) {
      box.hidden = false;
      box.append(icon('alert'), h('p', { text: err.message || 'Could not connect.' }));
    }
  });
}

function disconnect() {
  clearConnection();
  stopApp();
  app.api = null;
  app.config = null;
  history.replaceState(null, '', location.pathname + location.search);
  boot();
}

/** Find the API: a saved remote connection, else the page's own origin, else ask. */
async function boot() {
  showOnly('boot');
  app.authPrompted = false;
  const saved = loadConnection();
  if (saved && saved.base) {
    app.sameOrigin = false;
    app.api = new ApiClient(saved, hooks());
    await start();
    return;
  }
  const probe = new ApiClient({ token: saved ? saved.token : '' }, hooks());
  try {
    const health = await probe.health();
    if (health && typeof health === 'object' && 'ok' in health) {
      app.sameOrigin = true;
      app.api = probe;
      await start();
      return;
    }
  } catch {
    // not served by the API (static hosting): ask where it is
  }
  showConnect({ needBase: true });
}

async function start() {
  let config;
  let health;
  try {
    [config, health] = await Promise.all([app.api.config(), app.api.health()]);
  } catch (err) {
    if (err instanceof ApiError && err.isAuth) return; // onAuthError already showed the prompt
    showConnect({ needBase: !app.sameOrigin, message: err.message });
    return;
  }
  app.config = config || {};
  app.health = health || {};
  showOnly('app');
  renderHeader();
  renderNewCampaignForm();
  if (!app.view) {
    app.view = new CampaignView(app);
    app.leadDialog = new LeadDialog(app);
  }
  await loadCampaigns();
  route();
  app.timers.push(setInterval(refreshHealth, HEALTH_MS));
  app.timers.push(setInterval(() => {
    if (!document.hidden && app.campaigns.some((c) => !isTerminalStatus(c.status))) loadCampaigns();
  }, LIST_MS));
}

function stopApp() {
  for (const t of app.timers) clearInterval(t);
  app.timers = [];
  if (app.leadDialog) app.leadDialog.close();
  if (app.view) app.view.close();
}

// ---------------------------------------------------------------------------------------------
// Header: mode badge, health, providers, connection
// ---------------------------------------------------------------------------------------------

function renderHeader() {
  const c = app.config;
  const badge = byId('mode-badge');
  const blockers = Array.isArray(c.live_blockers) ? c.live_blockers.map(String) : [];
  if (c.live_ready) {
    badge.textContent = 'Live available';
    badge.className = 'mode-badge mode-badge--live';
    badge.title = 'Live outreach is configured. Pitches still run in dry run unless you choose Live.';
  } else {
    badge.textContent = 'Dry run';
    badge.className = 'mode-badge mode-badge--dry';
    badge.title = blockers.length ? `Live outreach is off:\n${blockers.join('\n')}` : 'Live outreach is off.';
  }
  renderHealth();

  const chips = clear(byId('provider-chips'));
  const providers = c.providers && typeof c.providers === 'object' ? c.providers : {};
  for (const key of PROVIDERS) {
    const value = providers[key];
    const on = key === 'llm' ? typeof value === 'string' && value !== '' : value === true;
    const label = key === 'llm' && on ? `LLM: ${humanize(value)}` : humanize(key);
    chips.append(h('li', { class: `chip ${on ? 'chip--on' : 'chip--off'}`, title: on ? `${label} is configured` : `${humanize(key)} is not configured` },
      on ? icon('check') : h('span', { class: 'chip__dot', 'aria-hidden': 'true' }),
      h('span', { text: label }),
      h('span', { class: 'sr-only', text: on ? ' (configured)' : ' (not configured)' })));
  }

  const conn = byId('connection');
  const remote = !app.sameOrigin;
  conn.hidden = !(remote || app.api.token);
  byId('connection-host').textContent = remote ? app.api.label : '';
  byId('connection-host').hidden = !remote;
  byId('footer-version').textContent = app.health && app.health.version ? `Sales Engine ${app.health.version}.` : '';
}

function renderHealth() {
  const hl = app.health || {};
  const el = byId('health');
  const ok = hl.ok === true;
  el.className = `health ${ok ? 'health--ok' : 'health--bad'}`;
  const queue = hl.queue === 'arq' ? 'Redis queue' : hl.queue === 'inprocess' ? 'in-process queue' : '';
  byId('health-text').textContent = ok ? `API healthy${queue ? ` · ${queue}` : ''}`
    : hl.ok === undefined ? 'API unreachable' : 'Database not answering';
  const db = typeof hl.db === 'string' && hl.db ? humanize(hl.db) : '';
  el.title = [hl.version && `Version ${hl.version}`, db && `Database: ${db}${ok ? '' : ' (not answering)'}`,
    queue && `Queue: ${queue}`, hl.dry_run !== undefined && `Global dry run: ${hl.dry_run ? 'on' : 'off'}`]
    .filter(Boolean).join('\n');
}

async function refreshHealth() {
  if (!app.api) return;
  try {
    app.health = await app.api.health();
  } catch {
    app.health = {};
  }
  renderHealth();
}

// ---------------------------------------------------------------------------------------------
// New campaign form
// ---------------------------------------------------------------------------------------------

function renderNewCampaignForm() {
  const select = byId('nc-profession');
  const current = select.value;
  clear(select);
  select.append(h('option', { value: '', text: 'Choose a profession' }));
  const professions = Array.isArray(app.config.professions) ? app.config.professions : [];
  for (const p of professions) {
    if (!p || typeof p.key !== 'string') continue;
    select.append(h('option', { value: p.key, text: p.label || humanize(p.key) }));
  }
  if (current) select.value = current;
  const dry = byId('nc-dry');
  const liveReady = Boolean(app.config.live_ready);
  dry.disabled = !liveReady;
  if (!liveReady) dry.checked = true;
  byId('nc-dry-help').textContent = liveReady
    ? 'Nothing is sent to any business: pitches are generated and logged only. Untick to allow live outreach for this campaign; each live run still asks for confirmation.'
    : 'Nothing is sent to any business: pitches are generated and logged only. Live outreach is not configured on the server.';
}

function fieldError(id, message) {
  const input = byId(id);
  const el = byId(`${id}-error`);
  el.textContent = message || '';
  el.hidden = !message;
  if (message) input.setAttribute('aria-invalid', 'true');
  else input.removeAttribute('aria-invalid');
}

async function onCreateCampaign(event) {
  event.preventDefault();
  const region = byId('nc-region').value.trim();
  const profession = byId('nc-profession').value;
  const maxText = byId('nc-max').value.trim();
  const name = byId('nc-name').value.trim();
  const general = byId('nc-error');
  general.hidden = true;
  fieldError('nc-region', '');
  fieldError('nc-profession', '');
  fieldError('nc-max', '');

  let invalid = null;
  const bbox = parseBbox(region);
  if (!region) invalid = ['nc-region', 'Enter a city, county, ZIP code or bounding box.'];
  else if (bbox && bbox.error) invalid = ['nc-region', bbox.error];
  if (invalid) fieldError(...invalid);
  if (!profession) {
    fieldError('nc-profession', 'Choose a profession.');
    invalid = invalid || ['nc-profession'];
  }
  let maxLeads = null;
  if (maxText) {
    maxLeads = Number(maxText);
    if (!Number.isInteger(maxLeads) || maxLeads < 1) {
      fieldError('nc-max', 'Use a whole number of at least 1.');
      invalid = invalid || ['nc-max'];
    }
  }
  if (invalid) {
    byId(invalid[0]).focus();
    return;
  }

  const body = { region, profession, dry_run: byId('nc-dry').checked };
  if (name) body.name = name;
  if (maxLeads) body.limits = { max_leads: maxLeads };
  await withBusy(byId('nc-submit'), async () => {
    try {
      const campaign = await app.api.createCampaign(body);
      upsertCampaign(campaign, true);
      byId('nc-region').value = '';
      byId('nc-name').value = '';
      toast(`Campaign started: ${campaign.name}.`, 'ok');
      location.hash = `#/c/${campaign.id}`;
    } catch (err) {
      const detail = err instanceof ApiError && err.body ? err.body.detail : null;
      let placed = false;
      if (Array.isArray(detail)) {
        for (const item of detail) {
          const loc = Array.isArray(item && item.loc) ? item.loc.map(String) : [];
          const msg = item && typeof item.msg === 'string' ? item.msg : 'is invalid';
          if (loc.includes('region')) { fieldError('nc-region', msg); placed = true; }
          if (loc.includes('profession')) { fieldError('nc-profession', msg); placed = true; }
          if (loc.includes('max_leads')) { fieldError('nc-max', msg); placed = true; }
        }
      } else if (err.status === 422 && typeof detail === 'string') {
        const lower = detail.toLowerCase();
        if (lower.includes('profession')) { fieldError('nc-profession', detail); placed = true; }
        else if (lower.includes('region') || lower.includes('bbox')) { fieldError('nc-region', detail); placed = true; }
      }
      if (!placed) {
        clear(general).append(icon('alert'), h('p', { text: err.message || 'The campaign could not be created.' }));
        general.hidden = false;
      }
    }
  });
}

// ---------------------------------------------------------------------------------------------
// Campaign list
// ---------------------------------------------------------------------------------------------

async function loadCampaigns() {
  try {
    const data = await app.api.campaigns();
    app.campaigns = data && Array.isArray(data.items) ? data.items : [];
  } catch (err) {
    if (!(err instanceof ApiError && err.isAuth)) toast(err.message, 'danger');
  }
  renderCampaignList();
}

function upsertCampaign(campaign, prepend = false) {
  if (!campaign || !isId(campaign.id)) return;
  const i = app.campaigns.findIndex((c) => c.id === campaign.id);
  if (i >= 0) app.campaigns[i] = { ...app.campaigns[i], ...campaign };
  else if (prepend) app.campaigns.unshift(campaign);
  else app.campaigns.push(campaign);
  renderCampaignList();
}

function renderCampaignList() {
  const list = clear(byId('campaign-list'));
  if (!app.campaigns.length) {
    list.append(h('li', { class: 'campaign-list__empty' }, h('p', { text: 'No campaigns yet.' }),
      h('p', { class: 'muted', text: 'Start one with the form above.' })));
    return;
  }
  const openId = app.view ? app.view.id : null;
  for (const c of app.campaigns) {
    const s = c.stages || {};
    const base = Number(s.discovered) || 0;
    list.append(h('li', null, h('a', {
      class: 'campaign-item',
      href: `#/c/${c.id}`,
      'aria-current': c.id === openId ? 'page' : null,
    },
    h('span', { class: 'campaign-item__top' }, h('span', { class: 'campaign-item__name', text: c.name || 'Campaign' }), pill(c.status)),
    h('span', { class: 'campaign-item__meta', text: [c.profession_label || humanize(c.profession), c.region_label || c.region_query].filter(Boolean).join(' · ') }),
    h('span', { class: 'campaign-item__stages' },
      [['Found', s.discovered], ['No site', s.active_no_site], ['Previews', s.preview_built], ['Pitched', s.pitched]]
        .map(([label, value]) => h('span', { class: 'mini-stat' }, h('strong', { text: formatCount(Number(value) || 0) }), ` ${label}`))),
    h('span', { class: 'campaign-item__bar', 'aria-hidden': 'true' },
      h('span', { class: 'campaign-item__fill', vars: { '--pct': `${percent(s.preview_built, base)}%` } })))));
  }
}

// ---------------------------------------------------------------------------------------------
// Routing: #/c/<campaign id> and #/c/<campaign id>/l/<lead id>
// ---------------------------------------------------------------------------------------------

async function route() {
  if (!app.view || !app.api || byId('app').hidden) return;
  const match = /^#\/c\/([0-9a-f]{32})(?:\/l\/([0-9a-f]{32}))?$/.exec(location.hash);
  document.body.classList.toggle('has-campaign', Boolean(match));
  if (!match) {
    app.leadDialog.close();
    app.view.close();
    renderCampaignList();
    return;
  }
  const [, campaignId, leadId] = match;
  const opening = app.view.id !== campaignId;
  if (opening) {
    app.leadDialog.close();
    const pending = app.view.open(campaignId);
    renderCampaignList();
    if (window.matchMedia('(max-width: 960px)').matches) window.scrollTo(0, 0);
    await pending;
  }
  if (leadId) {
    app.leadDialog.open(leadId, {
      onClose: () => {
        if (location.hash.includes(`/l/${leadId}`)) history.replaceState(null, '', `#/c/${campaignId}`);
      },
    });
  } else if (app.leadDialog.isOpen) {
    app.leadDialog.close();
  }
}

// ---------------------------------------------------------------------------------------------
// Wiring
// ---------------------------------------------------------------------------------------------

function wire() {
  byId('connect-form').addEventListener('submit', onConnect);
  byId('disconnect').addEventListener('click', disconnect);
  byId('new-campaign').addEventListener('submit', onCreateCampaign);
  byId('campaigns-refresh').addEventListener('click', (e) => withBusy(e.currentTarget, loadCampaigns));
  byId('nc-region').addEventListener('input', () => fieldError('nc-region', ''));
  byId('nc-profession').addEventListener('change', () => fieldError('nc-profession', ''));
  window.addEventListener('hashchange', route);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && app.api && !byId('app').hidden) refreshHealth();
  });
}

wire();
boot();
