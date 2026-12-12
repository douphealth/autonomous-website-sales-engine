// Sales Engine dashboard: entry point.
//
// Works same-origin when FastAPI serves it at / and as a static site (Cloudflare Pages), where it
// reads config.json and connects to the engine over CORS (js/connect.js). No framework, no external
// requests, no HTML parsing: see js/dom.js for how API data reaches the page.

import { ApiError } from './js/api.js';
import { AutopilotView } from './js/autopilot.js';
import { CampaignView } from './js/campaign.js';
import { CampaignsView } from './js/campaigns.js';
import { Connect } from './js/connect.js';
import { announce, byId, getPref, h, setPref, toast, withBusy } from './js/dom.js';
import {
  humanize, isId, isTerminalStatus, parseConnectLink, parseRoute, relativeTime, routeHash, settingsIndex,
} from './js/helpers.js';
import { InboxView } from './js/inbox.js';
import { LeadDialog } from './js/lead.js';
import { LeadsView } from './js/leads.js';
import { OutreachPage } from './js/outreach.js';
import { OverviewView } from './js/overview.js';
import { RevenueView } from './js/revenue.js';
import { SelfTestView } from './js/selftest.js';
import { SetupView } from './js/setup.js';
import { SystemView } from './js/system.js';

const POLL_MS = 15000;
const HEALTH_MS = 30000;
const SLOW_MS = 60000;

const TITLES = {
  overview: 'Overview', inbox: 'Inbox', autopilot: 'Autopilot', campaigns: 'Campaigns', campaign: 'Campaign',
  leads: 'Leads', outreach: 'Outreach', revenue: 'Revenue', setup: 'Setup', 'self-test': 'Self-test', system: 'System',
};

const app = {
  api: null,
  config: {},
  health: {},
  sameOrigin: true,
  campaigns: [],
  campaignsLoaded: false,
  attention: null,
  setup: null,
  autopilot: null,
  autopilotMissing: false,
  settings: null,
  settingsIdx: new Map(),
  route: null,
  viewKey: null,
  views: {},
  campaignView: null,
  leadDialog: null,
  timers: [],
  authPrompted: false,
  started: false,
  // True while the engine does not answer (set by every API request through onReachability).
  offline: false,
  lastAnswerAt: null,
  previousVisit: getPref('lastVisit'),
  pendingFilter: null,

  get professions() {
    return Array.isArray(this.config.professions) ? this.config.professions : [];
  },
  get live() {
    return this.config.dry_run === false;
  },
  professionLabel(key) {
    const p = this.professions.find((item) => item && item.key === key);
    return p && p.label ? p.label : humanize(key);
  },
  navigate(hash) {
    if (location.hash === hash) route();
    else location.hash = hash;
  },
  openLead(id) {
    if (!isId(id)) return;
    location.hash = routeHash({ ...(app.route || { page: 'overview' }), lead: id });
  },
  onCampaign(campaign) {
    upsertCampaign(campaign);
  },
  settingValue(key) {
    const field = app.settingsIdx.get(key);
    return field ? field.value : null;
  },
  async settingsChanged(data) {
    if (data && Array.isArray(data.groups)) setSettings(data);
    await Promise.allSettled([refreshConfig(), refreshSetup()]);
    renderChrome();
  },
  loadCampaigns: () => loadCampaigns(),
  refreshAttention: () => refreshAttention(),
  renderBadges: () => renderBadges(),
  refreshAutopilot: () => refreshAutopilot(),
  refreshSetup: () => refreshSetup(),
  loadSettings: () => loadSettings(),
  disconnect: () => disconnect(),
  renderChrome: () => renderChrome(),
};

const connect = new Connect({
  hooks: {
    onAuthError(err) {
      if (app.authPrompted) return;
      app.authPrompted = true;
      const base = app.api ? app.api.base : '';
      stopApp();
      connect.authFailed(err.message, err.status, base);
    },
    onReachability: (ok) => setReachable(ok),
  },
  onConnected: (client, info) => start(client, info),
});

// ---------------------------------------------------------------------------------------------
// Start and stop
// ---------------------------------------------------------------------------------------------

function createViews() {
  app.campaignView = new CampaignView(app);
  app.leadDialog = new LeadDialog(app);
  app.views = {
    overview: new OverviewView(app),
    inbox: new InboxView(app),
    autopilot: new AutopilotView(app),
    campaigns: new CampaignsView(app),
    campaign: {
      show: (route) => app.campaignView.open(route.id),
      hide: () => app.campaignView.close(),
      heading: () => byId('cv-title'),
    },
    leads: new LeadsView(app),
    outreach: new OutreachPage(app),
    revenue: new RevenueView(app),
    setup: new SetupView(app),
    'self-test': new SelfTestView(app),
    system: new SystemView(app),
  };
}

async function start(client, { sameOrigin }) {
  app.api = client;
  app.sameOrigin = sameOrigin;
  app.authPrompted = false;
  let config;
  let health;
  try {
    [config, health] = await Promise.all([client.config(), client.health()]);
  } catch (err) {
    if (err instanceof ApiError && err.isAuth) return; // onAuthError already showed the key prompt
    connect.show({ base: client.base, fixed: !client.base, probe: { kind: 'unreachable', base: client.base } });
    return;
  }
  app.config = config || {};
  app.health = health || {};
  for (const name of ['boot', 'connect']) byId(name).hidden = true;
  byId('app').hidden = false;
  if (!app.views.overview) createViews();
  app.started = true;
  app.offline = false;
  app.lastAnswerAt = new Date().toISOString();
  renderOffline();
  renderChrome();
  await Promise.allSettled([loadCampaigns(), refreshAttention(), refreshSetup(), refreshAutopilot(), loadSettings()]);
  renderChrome();
  app.viewKey = null;
  app.route = null;
  await route();
  startTimers();
}

function stopApp() {
  app.started = false;
  for (const t of app.timers) clearInterval(t);
  app.timers = [];
  renderOffline();
  if (app.leadDialog) app.leadDialog.close();
  const view = app.views[app.viewKey];
  if (view && view.hide) view.hide();
  app.viewKey = null;
}

function disconnect() {
  stopApp();
  app.api = null;
  app.settings = null;
  app.settingsIdx = new Map();
  app.attention = null;
  app.setup = null;
  app.autopilot = null;
  app.campaigns = [];
  history.replaceState(null, '', location.pathname + location.search);
  connect.disconnect();
}

function startTimers() {
  for (const t of app.timers) clearInterval(t);
  app.timers = [
    setInterval(tick, POLL_MS),
    setInterval(refreshHealth, HEALTH_MS),
    setInterval(() => {
      if (!document.hidden && app.started) {
        refreshSetup();
        refreshAutopilot();
        refreshConfig();
      }
    }, SLOW_MS),
  ];
}

// ---------------------------------------------------------------------------------------------
// Engine reachability: a banner on every page while the engine does not answer
// ---------------------------------------------------------------------------------------------

/** Every API request reports here whether the engine answered. */
function setReachable(ok) {
  if (ok) app.lastAnswerAt = new Date().toISOString();
  const offline = !ok;
  if (offline === app.offline) {
    if (offline && app.started) renderOffline();
    return;
  }
  app.offline = offline;
  if (!app.started) return;
  renderOffline();
  if (offline) {
    app.health = {};
    renderHealth();
    announce('Your engine is not answering. The dashboard keeps trying.', true);
  } else {
    announce('Your engine is answering again.', true);
    // Catch up after the request that just succeeded has been handled.
    setTimeout(() => {
      refreshHealth();
      tick();
    }, 0);
  }
  const view = app.views[app.viewKey];
  if (view && typeof view.reachabilityChanged === 'function') view.reachabilityChanged(!offline);
}

function renderOffline() {
  const banner = byId('offline-banner');
  banner.hidden = !(app.started && app.offline);
  if (banner.hidden) return;
  byId('offline-banner-when').textContent = app.lastAnswerAt
    ? `It last answered ${relativeTime(app.lastAnswerAt)}; you are seeing the latest numbers from then.`
    : '';
}

async function retryNow(button) {
  await withBusy(button, async () => {
    await refreshHealth();
    await tick();
  });
  if (app.offline) toast('Still no answer from your engine. The dashboard keeps trying on its own.', 'info', 5000);
}

/** Live updates every 15 s while the tab is visible: the inbox count and whatever page is open. */
let ticking = null;
function tick() {
  if (document.hidden || !app.started) return Promise.resolve();
  // One refresh at a time: the interval, the tab becoming visible and a reconnect can all ask at once.
  if (!ticking) {
    ticking = (async () => {
      await refreshAttention();
      const view = app.views[app.viewKey];
      if (view && typeof view.poll === 'function') view.poll();
      if (app.campaigns.some((c) => !isTerminalStatus(c.status))) loadCampaigns();
    })().finally(() => { ticking = null; });
  }
  return ticking;
}

// ---------------------------------------------------------------------------------------------
// Shared data
// ---------------------------------------------------------------------------------------------

function isMissing(err) {
  return err instanceof ApiError && err.status === 404;
}

async function refreshConfig() {
  if (!app.api) return;
  try {
    app.config = (await app.api.config()) || {};
  } catch {
    // keep the last known configuration
  }
  renderChrome();
}

async function refreshHealth() {
  if (!app.api || document.hidden) return;
  try {
    app.health = await app.api.health();
  } catch {
    app.health = {};
  }
  renderHealth();
}

async function refreshAttention() {
  if (!app.api) return;
  try {
    app.attention = await app.api.attention();
  } catch (err) {
    if (isMissing(err)) app.attention = null;
  }
  renderBadges();
  if (app.viewKey === 'inbox') app.views.inbox.render();
}

async function refreshSetup() {
  if (!app.api) return;
  try {
    app.setup = await app.api.setup();
  } catch (err) {
    if (isMissing(err)) app.setup = null;
  }
  renderBadges();
}

async function refreshAutopilot() {
  if (!app.api) return;
  try {
    app.autopilot = await app.api.autopilot();
    app.autopilotMissing = false;
  } catch (err) {
    if (isMissing(err)) {
      app.autopilot = null;
      app.autopilotMissing = true;
    }
  }
  renderChrome();
}

function setSettings(data) {
  app.settings = data;
  app.settingsIdx = settingsIndex(data);
}

async function loadSettings() {
  if (!app.api) return null;
  try {
    setSettings(await app.api.settings());
  } catch {
    // older engine or offline: the pages that need settings show their own error state
  }
  return app.settings;
}

async function loadCampaigns() {
  if (!app.api) return;
  try {
    const data = await app.api.campaigns();
    app.campaigns = data && Array.isArray(data.items) ? data.items : [];
    app.campaignsLoaded = true;
  } catch {
    // the campaigns page shows its own error
  }
  if (app.viewKey === 'campaigns') app.views.campaigns.render();
}

function upsertCampaign(campaign, prepend = false) {
  if (!campaign || !isId(campaign.id)) return;
  const i = app.campaigns.findIndex((c) => c.id === campaign.id);
  if (i >= 0) app.campaigns[i] = { ...app.campaigns[i], ...campaign };
  else if (prepend) app.campaigns.unshift(campaign);
  else app.campaigns.push(campaign);
}
app.upsertCampaign = upsertCampaign;

// ---------------------------------------------------------------------------------------------
// Chrome: mode badge, autopilot chip, health, badges
// ---------------------------------------------------------------------------------------------

function renderChrome() {
  const live = app.live;
  const badge = byId('mode-badge');
  badge.textContent = live ? 'Live' : 'Dry run';
  badge.className = `mode-badge ${live ? 'mode-badge--live' : 'mode-badge--dry'}`;
  badge.title = live ? 'Live: approved pitches are really emailed to businesses.' : 'Dry run: pitches are written and logged, nothing is sent.';
  const card = byId('mode-card');
  card.className = `mode-card${live ? ' mode-card--live' : ''}`;
  byId('mode-card-label').textContent = live ? 'Live sending on' : 'Dry run';
  byId('mode-card-text').textContent = live
    ? 'Approved pitches are emailed to businesses, within your daily limit.'
    : 'Practice mode: pitches are written, nothing is sent. Go live from Setup when you are ready.';

  const chip = byId('autopilot-chip');
  const ap = app.autopilot;
  chip.hidden = app.autopilotMissing;
  const state = ap && ap.status && typeof ap.status.state === 'string' ? ap.status.state : ap && ap.enabled ? 'idle' : 'off';
  const words = { off: 'Autopilot off', idle: 'Autopilot on', running: 'Autopilot running', waiting: 'Autopilot waiting', blocked: 'Autopilot needs you' };
  byId('autopilot-chip-text').textContent = words[state] || 'Autopilot';
  chip.className = `status-chip${state === 'running' ? ' status-chip--running' : state === 'blocked' ? ' status-chip--blocked' : state !== 'off' ? ' status-chip--on' : ''}`;
  chip.title = ap && ap.status && ap.status.message ? String(ap.status.message) : words[state] || '';
  chip.setAttribute('aria-label', words[state] || 'Autopilot');
  byId('dot-autopilot').hidden = !(ap && ap.enabled);
  renderHealth();
  renderBadges();
}

function renderHealth() {
  const hl = app.health || {};
  const el = byId('health');
  const ok = hl.ok === true;
  el.className = `health ${ok ? 'health--ok' : 'health--bad'}`;
  byId('health-text').textContent = ok ? 'Engine online' : hl.ok === undefined ? 'Engine unreachable' : 'Database not answering';
  el.title = [hl.version && `Version ${hl.version}`, hl.db && `Database: ${humanize(hl.db)}`,
    hl.queue && `Queue: ${hl.queue === 'arq' ? 'Redis worker' : 'inside the engine'}`].filter(Boolean).join('\n');
}

function setBadge(el, count, srText) {
  el.hidden = !count;
  if (count) el.replaceChildren(count > 99 ? '99+' : String(count), h('span', { class: 'sr-only', text: ` ${srText}` }));
}

function renderBadges() {
  const n = app.attention ? Number(app.attention.count) || 0 : 0;
  setBadge(byId('badge-inbox'), n, n === 1 ? 'item needs you' : 'items need you');
  setBadge(byId('tabbar-badge-inbox'), n, n === 1 ? 'item needs you' : 'items need you');
  const s = app.setup;
  const left = s && Number(s.score) < 100 ? Math.max(1, (Number(s.total) || 0) - (Number(s.done) || 0)) : 0;
  setBadge(byId('badge-setup'), left, 'setup steps left');
  setBadge(byId('sheet-badge-setup'), left, 'setup steps left');
  const more = byId('tabbar-badge-more');
  more.hidden = !left;
  if (left) more.replaceChildren(h('span', { class: 'sr-only', text: 'Setup is not finished' }));
}

// ---------------------------------------------------------------------------------------------
// Routing: #/overview, #/campaigns/<id>, #/outreach/calls, ... and /lead/<id> for the drawer
// ---------------------------------------------------------------------------------------------

function updateNav(page) {
  for (const link of document.querySelectorAll('[data-page]')) {
    if (link.dataset.page === page) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
}

function visibleHeading(key) {
  const view = app.views[key];
  if (view && typeof view.heading === 'function') return view.heading();
  const section = document.querySelector(`.view[data-view="${key}"]`);
  if (!section) return null;
  return [...section.querySelectorAll('h1')].find((el) => el.offsetParent !== null) || null;
}

async function route() {
  if (!app.started) return;
  const r = parseRoute(location.hash);
  if (location.hash !== r.canonical) history.replaceState(null, '', r.canonical);
  const key = r.page === 'campaigns' && r.id ? 'campaign' : r.page;
  const prev = app.route;
  app.route = r;
  const switched = key !== app.viewKey;
  const changed = switched || (key === 'campaign' && (!prev || prev.id !== r.id)) || (key === 'outreach' && (!prev || prev.tab !== r.tab));
  if (switched) {
    const old = app.views[app.viewKey];
    if (old && old.hide) old.hide();
    for (const section of document.querySelectorAll('.view')) section.hidden = section.dataset.view !== key;
    app.viewKey = key;
    updateNav(r.page);
    document.title = `${TITLES[key]} · Sales Engine`;
    byId('topbar-page').textContent = TITLES[key];
    const menu = byId('more-menu');
    if (menu.open) menu.close();
    if (prev) window.scrollTo(0, 0);
  }
  if (changed) {
    const view = app.views[key];
    const pending = view && view.show ? view.show(r) : null;
    if (switched && prev) {
      const heading = visibleHeading(key);
      if (heading) heading.focus({ preventScroll: true });
      announce(`${TITLES[key]} page`, true);
    }
    await pending;
  }
  if (r.lead) {
    app.leadDialog.open(r.lead, {
      onClose: () => {
        const now = parseRoute(location.hash);
        if (now.lead === r.lead) history.replaceState(null, '', routeHash({ ...now, lead: null }));
        if (app.route) app.route = { ...app.route, lead: null };
      },
    });
  } else if (app.leadDialog.isOpen) {
    app.leadDialog.close();
  }
}

// ---------------------------------------------------------------------------------------------
// Theme
// ---------------------------------------------------------------------------------------------

const THEMES = ['system', 'light', 'dark'];

function applyTheme(theme) {
  const root = document.documentElement;
  if (theme === 'light' || theme === 'dark') root.dataset.theme = theme;
  else delete root.dataset.theme;
  const text = `Theme: ${theme}`;
  const iconName = theme === 'light' ? 'sun' : theme === 'dark' ? 'moon' : 'monitor';
  for (const id of ['theme-toggle', 'theme-toggle-sheet']) {
    const button = byId(id);
    button.querySelector('use').setAttribute('href', `#i-${iconName}`);
    button.setAttribute('aria-label', `${text}. Change the colour theme.`);
  }
  byId('theme-label').textContent = text;
  byId('theme-label-sheet').textContent = text;
}

function cycleTheme() {
  const current = getPref('theme', 'system');
  const next = THEMES[(THEMES.indexOf(THEMES.includes(current) ? current : 'system') + 1) % THEMES.length];
  setPref('theme', next === 'system' ? null : next);
  applyTheme(next);
  announce(`Colour theme: ${next}`, true);
}

// ---------------------------------------------------------------------------------------------
// Wiring
// ---------------------------------------------------------------------------------------------

function rememberVisit() {
  if (app.started) setPref('lastVisit', new Date().toISOString());
}

function wire() {
  applyTheme(getPref('theme', 'system'));
  byId('theme-toggle').addEventListener('click', cycleTheme);
  byId('theme-toggle-sheet').addEventListener('click', cycleTheme);
  byId('offline-retry').addEventListener('click', (e) => retryNow(e.currentTarget));
  window.addEventListener('hashchange', () => {
    // A connect link opened while the dashboard runs goes to the connect screen (it never connects by itself).
    if (parseConnectLink(location.hash)) {
      if (app.started) stopApp();
      connect.boot();
      return;
    }
    route();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      rememberVisit();
      return;
    }
    if (app.api && app.started) {
      refreshHealth();
      tick();
    }
  });
  window.addEventListener('pagehide', rememberVisit);

  const menu = byId('more-menu');
  byId('tabbar-more').addEventListener('click', () => {
    if (!menu.open) menu.showModal();
  });
  byId('more-close').addEventListener('click', () => menu.close());
  menu.addEventListener('click', (e) => {
    if (e.target === menu || e.target.closest('a')) menu.close();
  });
}

wire();
connect.boot();
