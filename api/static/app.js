// Sales Engine dashboard: entry point.
//
// Works same-origin when FastAPI serves it at / and as a static site (Cloudflare Pages), where it
// reads its configuration and connects to the engine over CORS (js/connect.js). No framework, no
// external requests, no HTML parsing: see js/dom.js for how API data reaches the page.
//
// Only the first screen (js/today.js) is loaded at the start. Every other page is loaded when it is
// opened (PAGE_FILES). A browser that is connected already sees its last picture at once, while the
// engine is asked for the present one (quickStart).

import { ApiClient, ApiError, builtConfig, loadConnection } from './js/api.js';
import { Connect } from './js/connect.js';
import { announce, byId, errorState, getPref, h, setPref, toast, withBusy } from './js/dom.js';
import {
  humanize, isId, isTerminalStatus, parseConnectLink, parseRoute, permanentAddress, relativeTime, routeHash, settingsIndex,
} from './js/helpers.js';
import { clearLast, loadLast, saveLast } from './js/store.js';
import { plain, sayPlainly, t, watchWords } from './js/texts.js';
import { TodayView } from './js/today.js';

// The beat of the live updates. Every page keeps it while something moves (a search runs, the inbox
// or a running campaign is open); a quiet page asks once a minute; a hidden tab never asks.
const POLL_MS = 15000;
const QUIET_MS = 60000;
const SLOW_MS = 300000;
const LIVELY = ['inbox', 'campaign', 'self-test'];
// Shared data a page needs before it can be drawn (loaded once, then every SLOW_MS).
const NEEDS = {
  overview: ['setup', 'autopilot', 'settings'], autopilot: ['setup', 'settings'], campaigns: ['settings'], campaign: ['setup', 'settings', 'autopilot'],
  outreach: ['setup', 'settings'], setup: ['autopilot'], 'self-test': [], system: ['health'],
};

const TITLES = {
  today: 'Today', overview: 'Overview', inbox: 'Inbox', autopilot: 'Autopilot', campaigns: 'Campaigns', campaign: 'Campaign',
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
  // What this browser kept from the last visit (js/store.js), or null.
  last: null,
  started: false,
  // True while the engine does not answer (set by every API request through onReachability).
  offline: false,
  lastAnswerAt: null,
  previousVisit: getPref('lastVisit'),
  pendingFilter: null,

  get professions() {
    return Array.isArray(this.config.professions) ? this.config.professions : [];
  },
  /** Whether this engine offers something newer dashboards use (GET /api/config "features"). */
  has(feature) {
    return Array.isArray(this.config.features) && this.config.features.includes(feature);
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
    location.hash = routeHash({ ...(app.route || { page: 'today' }), lead: id });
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
  addDevice: () => addDevice(),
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
      clearLast();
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

// Every page but the first is its own file, loaded when it is opened for the first time.
const PAGE_FILES = {
  overview: () => import('./js/overview.js').then(({ OverviewView }) => ({ overview: new OverviewView(app) })),
  inbox: () => import('./js/inbox.js').then(({ InboxView }) => ({ inbox: new InboxView(app) })),
  autopilot: () => import('./js/autopilot.js').then(({ AutopilotView }) => ({ autopilot: new AutopilotView(app) })),
  campaigns: () => import('./js/campaigns.js').then(({ CampaignsView }) => ({ campaigns: new CampaignsView(app) })),
  campaign: () => import('./js/campaign.js').then(({ CampaignView }) => {
    app.campaignView = new CampaignView(app);
    return {
      campaign: {
        show: (route) => app.campaignView.open(route.id),
        hide: () => app.campaignView.close(),
        heading: () => byId('cv-title'),
      },
    };
  }),
  leads: () => import('./js/leads.js').then(({ LeadsView }) => ({ leads: new LeadsView(app) })),
  outreach: () => import('./js/outreach.js').then(({ OutreachPage }) => ({ outreach: new OutreachPage(app) })),
  revenue: () => import('./js/revenue.js').then(({ RevenueView }) => ({ revenue: new RevenueView(app) })),
  setup: () => import('./js/setup.js').then(({ SetupView }) => ({ setup: new SetupView(app) })),
  'self-test': () => import('./js/selftest.js').then(({ SelfTestView }) => ({ 'self-test': new SelfTestView(app) })),
  system: () => import('./js/system.js').then(({ SystemView }) => ({ system: new SystemView(app) })),
};

const loading = {};

/** The page's object, loading its file the first time. */
async function openView(key) {
  if (app.views[key]) return app.views[key];
  if (!loading[key]) loading[key] = PAGE_FILES[key]().finally(() => { delete loading[key]; });
  const made = await loading[key];
  if (!app.views[key]) Object.assign(app.views, made);
  return app.views[key];
}

/** The drawer with one lead, used by every page. */
async function openDialog() {
  if (app.leadDialog) return app.leadDialog;
  if (!loading.dialog) loading.dialog = import('./js/lead.js').finally(() => { delete loading.dialog; });
  const { LeadDialog } = await loading.dialog;
  if (!app.leadDialog) app.leadDialog = new LeadDialog(app);
  return app.leadDialog;
}

/**
 * A page file that is gone: a newer dashboard was published while this one was open. Start it once;
 * if that does not help, say what to do.
 */
function fileMissing(err, retry) {
  console.error(err);
  const last = Number(getPref('reloadedAt')) || 0;
  if (!app.offline && globalThis.navigator.onLine !== false && Date.now() - last > 60000) {
    setPref('reloadedAt', String(Date.now()));
    location.reload();
    return null;
  }
  return errorState({ status: 0, message: t('This page could not be loaded. Check your internet connection, then try again.') }, retry, { what: t('this page') });
}

/** Run when the browser has nothing better to do. */
function whenIdle(action, wait = 1500) {
  setTimeout(() => {
    if (typeof globalThis.requestIdleCallback === 'function') globalThis.requestIdleCallback(action, { timeout: 4000 });
    else action();
  }, wait);
}

/**
 * Connected: draw the shell and the open page. probe is the answer that proved the connection (its
 * configuration is not asked for again); without one (quickStart) the last picture stands in for it.
 */
async function start(client, { sameOrigin, probe = null }) {
  app.api = client;
  app.sameOrigin = sameOrigin;
  app.authPrompted = false;
  app.last = loadLast(client.base);
  app.config = (probe && probe.config) || (app.last && app.last.config) || {};
  app.health = (probe && probe.health) || {};
  if (!app.campaigns.length && app.last && Array.isArray(app.last.campaigns)) app.campaigns = app.last.campaigns;
  app.attention = (app.last && app.last.attention) || app.attention;
  if (app.last && app.last.chrome) Object.assign(app, { setup: app.setup || app.last.chrome.setup, autopilot: app.autopilot || app.last.chrome.autopilot });
  if (!app.config.professions && !probe) {
    try {
      app.config = (await client.config()) || {};
      saveLast(client.base, { config: app.config });
    } catch (err) {
      // onAuthError already showed the key prompt; anything else is explained by the connect screen.
      if (!(err instanceof ApiError && err.isAuth)) connect.boot();
      return;
    }
  } else if (!probe) refreshConfig();
  if (probe) saveLast(client.base, { config: app.config });
  for (const name of ['boot', 'connect']) byId(name).hidden = true;
  byId('app').hidden = false;
  if (!app.views.today) app.views.today = new TodayView(app);
  app.views.today.restore(app.last);
  app.started = true;
  app.offline = false;
  app.lastAnswerAt = app.last && !probe ? new Date(app.last.at).toISOString() : new Date().toISOString();
  renderOffline();
  renderChrome();
  startTimers();
  app.viewKey = null;
  app.route = null;
  app.shared = Promise.allSettled([loadCampaigns(), refreshAttention()]);
  const shown = route();
  await app.shared;
  renderChrome();
  if (app.viewKey === 'today') app.views.today.changed();
  await shown;
  whenIdle(() => {
    if (!app.started) return;
    // The badges of Setup and Autopilot, and the files of the two most likely next taps.
    if (!app.last || !app.last.chrome || Date.now() - (app.last.chrome.at || 0) > 600000) refreshChrome();
    openDialog().catch(() => {});
    openView('leads').catch(() => {});
  });
}

/**
 * This browser is connected already: show the dashboard at once instead of asking the engine twice
 * first. A refused key still goes to the connect screen (onAuthError), an engine that does not answer
 * is told by the banner. Everything unusual (a connect link, another engine, a one-off Pages address,
 * no saved key) takes the careful way: connect.boot().
 */
function quickStart() {
  if (parseConnectLink(location.hash)) return false;
  const saved = loadConnection();
  if (!saved || !saved.token) return false;
  const runtime = builtConfig();
  if (runtime ? !runtime.apiUrl || saved.base !== runtime.apiUrl || permanentAddress(location.origin, runtime.production) : saved.base) return false;
  start(new ApiClient(saved, connect.hooks), { sameOrigin: !saved.base });
  return true;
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
  app.campaignsLoaded = false;
  app.last = null;
  clearLast({ notes: true });
  history.replaceState(null, '', location.pathname + location.search);
  connect.disconnect();
}

function startTimers() {
  for (const t of app.timers) clearInterval(t);
  app.timers = [
    setInterval(tick, POLL_MS),
    setInterval(() => {
      if (!document.hidden && app.started && !app.offline) {
        refreshChrome();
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
      tick(true);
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
    await tick(true);
  });
  if (app.offline) toast('Still no answer from your engine. The dashboard keeps trying on its own.', 'info', 5000);
}

/** Live updates while the tab is visible: the inbox count and whatever page is open (see POLL_MS, QUIET_MS). */
let ticking = null;
let lastTick = Date.now();
function tick(now = false) {
  if (document.hidden || !app.started) return Promise.resolve();
  const moving = app.offline || LIVELY.includes(app.viewKey) || app.campaigns.some((c) => !isTerminalStatus(c.status));
  if (now !== true && !moving && Date.now() - lastTick < QUIET_MS - 1000) return Promise.resolve();
  // One refresh at a time: the interval, the tab becoming visible and a reconnect can all ask at once.
  if (!ticking) {
    lastTick = Date.now();
    ticking = (async () => {
      // While the engine is off only one small question is asked; everything follows when it answers.
      if (app.offline) {
        await refreshHealth();
        return;
      }
      const running = app.campaigns.some((c) => !isTerminalStatus(c.status));
      await Promise.allSettled([refreshAttention(), running ? loadCampaigns() : null]);
      const view = app.views[app.viewKey];
      if (view && typeof view.poll === 'function') view.poll();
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
    const before = JSON.stringify([app.config.features, app.config.dry_run, app.config.professions]);
    app.config = (await app.api.config()) || {};
    saveLast(app.api.base, { config: app.config });
    if (app.started && JSON.stringify([app.config.features, app.config.dry_run, app.config.professions]) !== before && app.viewKey === 'today') app.views.today.load();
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
    saveLast(app.api.base, { attention: app.attention });
  } catch (err) {
    if (isMissing(err)) app.attention = null;
  }
  renderBadges();
  if (app.viewKey === 'inbox') app.views.inbox.render();
  if (app.viewKey === 'today') app.views.today.changed();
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

/** Setup and Autopilot: only their badges are always on the screen, so they are asked for rarely. */
async function refreshChrome() {
  await Promise.allSettled([refreshSetup(), refreshAutopilot()]);
  if (!app.api) return;
  const ap = app.autopilot;
  saveLast(app.api.base, { chrome: {
    at: Date.now(), setup: app.setup ? { score: app.setup.score, total: app.setup.total, done: app.setup.done, partial: true } : null,
    autopilot: ap ? { enabled: ap.enabled, status: ap.status, partial: true } : null,
  } });
}

/** Wait for the shared data a page needs (NEEDS); what is known already is not asked for again. */
async function shared(key) {
  // The badge's short version of the plan is not enough for the page itself.
  if (key === 'autopilot' && app.autopilot && app.autopilot.partial) app.autopilot = null;
  if (key === 'setup' && app.setup && app.setup.partial) app.setup = null;
  const missing = {
    setup: () => (!app.setup || app.setup.partial ? refreshSetup() : null),
    autopilot: () => ((!app.autopilot || app.autopilot.partial) && !app.autopilotMissing ? refreshAutopilot() : null),
    settings: () => (app.settings ? null : loadSettings()),
    health: () => (app.health.version ? null : refreshHealth()),
  };
  await Promise.allSettled([key === 'overview' ? app.shared : null, ...(NEEDS[key] || []).map((name) => missing[name]())]);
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
    saveLast(app.api.base, { campaigns: app.campaigns.slice(0, 20) });
  } catch {
    // the campaigns page shows its own error
  }
  if (app.viewKey === 'campaigns') app.views.campaigns.render();
  if (app.viewKey === 'today') app.views.today.changed();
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
  // Any answer proves the engine is there; its own health report also knows about its database.
  const ok = hl.ok === true || (hl.ok === undefined && !app.offline);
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
  // The open setup steps have their own mark, and none of them is needed in practice mode.
  const items = app.attention && Array.isArray(app.attention.items) ? app.attention.items : [];
  const n = app.attention ? Math.max(0, (Number(app.attention.count) || 0) - items.filter((i) => i.kind === 'setup').length) : 0;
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

const places = new Map();
let step = 0;

/** Return to where the page was, when it is long enough for that already. */
function returnTo(y) {
  if (y && document.documentElement.scrollHeight >= y + window.innerHeight * 0.5) window.scrollTo(0, y);
}

async function route() {
  if (!app.started) return;
  // No address at all, or what is left of a connect link, is the first screen.
  if (/^(?:#?\/?|#\/connect\/?)$/.test(location.hash)) history.replaceState(history.state, '', '#/today');
  const r = parseRoute(location.hash);
  if (location.hash !== r.canonical) history.replaceState(history.state, '', r.canonical);
  // Each step of the history has a number, so that going back returns to the same place on the page.
  const back = Boolean(history.state && history.state.step);
  if (app.viewKey) places.set(step, window.scrollY);
  if (!back) history.replaceState({ step: Date.now() + Math.random() }, '');
  step = history.state.step;
  const key = r.page === 'campaigns' && r.id ? 'campaign' : r.page;
  const prev = app.route;
  app.route = r;
  const switched = key !== app.viewKey;
  const changed = switched || (key === 'campaign' && (!prev || prev.id !== r.id)) || (key === 'outreach' && (!prev || prev.tab !== r.tab));
  if (switched) {
    const old = app.views[app.viewKey];
    if (old && old.hide) old.hide();
    for (const section of document.querySelectorAll('.view')) {
      section.hidden = section.dataset.view !== key;
      if (!section.hidden && !section.dataset.plain) {
        section.dataset.plain = 'yes';
        sayPlainly(section);
      }
    }
    app.viewKey = key;
    updateNav(r.page);
    document.title = `${plain(TITLES[key])} · Sales Engine`;
    byId('topbar-page').textContent = TITLES[key];
    const menu = byId('more-menu');
    if (menu.open) menu.close();
    if (prev) window.scrollTo(0, 0);
  }
  const y = back && changed ? places.get(step) || 0 : 0;
  if (changed) {
    let view = app.views[key];
    if (!view || (NEEDS[key] || []).length) {
      const section = document.querySelector(`.view[data-view="${key}"]`);
      section.setAttribute('aria-busy', 'true');
      try {
        [view] = await Promise.all([openView(key), shared(key)]);
      } catch (err) {
        const note = fileMissing(err, () => { note.remove(); app.viewKey = null; route(); });
        if (note) section.prepend(note);
        return;
      } finally {
        section.removeAttribute('aria-busy');
      }
      if (app.route !== r || !app.started) return; // another page was opened meanwhile
    }
    const pending = view && view.show ? view.show(r) : null;
    returnTo(y);
    if (switched && prev) {
      const heading = visibleHeading(key);
      if (heading) heading.focus({ preventScroll: true });
      announce(`${plain(TITLES[key])} page`, true);
    }
    const before = window.scrollY;
    await pending;
    if (y && window.scrollY === before && before !== y) returnTo(y);
    if (app.route !== r) return;
  }
  if (r.lead) {
    let dialog;
    try {
      dialog = await openDialog();
    } catch (err) {
      const note = fileMissing(err, () => location.reload());
      if (note) toast(t('This could not be loaded. Check your internet connection, then try again.'), 'danger');
      return;
    }
    if (app.route !== r) return;
    dialog.open(r.lead, {
      onClose: () => {
        const now = parseRoute(location.hash);
        if (now.lead === r.lead) history.replaceState(history.state, '', routeHash({ ...now, lead: null }));
        if (app.route) app.route = { ...app.route, lead: null };
      },
    });
  } else if (app.leadDialog && app.leadDialog.isOpen) {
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
// The connect screen's two helpers: the one line to copy, and Paste
// ---------------------------------------------------------------------------------------------

function wireConnectExtras() {
  const copy = byId('connect-copy-line');
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText('sales-engine pair');
      byId('connect-copy-label').textContent = t('Copied');
      announce(t('Copied'), true);
      setTimeout(() => { byId('connect-copy-label').textContent = t('Copy this one line'); }, 3000);
    } catch {
      // No clipboard (plain http, or refused): select the line, so that Ctrl+C copies it.
      const line = byId('connect-line');
      getSelection().selectAllChildren(line);
      announce(t('The line is selected. Press Ctrl and C to copy it.'), true);
    }
  });
  const paste = byId('connect-paste');
  paste.hidden = !(navigator.clipboard && typeof navigator.clipboard.readText === 'function');
  paste.addEventListener('click', async () => {
    const field = byId('connect-token');
    let text = '';
    try {
      text = (await navigator.clipboard.readText()).trim();
    } catch {
      // The browser was told not to share the clipboard: the field still takes Ctrl+V.
    }
    field.focus();
    if (!text) {
      announce(t('Nothing to paste. Copy the code first, then press Paste.'), true);
      return;
    }
    field.value = text.slice(0, 2000);
    field.dispatchEvent(new Event('input', { bubbles: true }));
    byId('connect-submit').focus();
  });
}

// ---------------------------------------------------------------------------------------------
// Wiring
// ---------------------------------------------------------------------------------------------

function rememberVisit() {
  if (app.started) setPref('lastVisit', new Date().toISOString());
}

/** "Add a phone or another computer": the System page with a fresh pairing code on it. */
async function addDevice() {
  app.navigate('#/system');
  for (let i = 0; i < 60; i += 1) {
    await new Promise((done) => { setTimeout(done, 200); });
    if (app.route && app.route.page !== 'system') return;
    const card = byId('sys-devices-card');
    if (app.viewKey === 'system' && !card.hidden) {
      if (byId('sys-pair-panel').hidden) byId('sys-pair-new').click();
      card.scrollIntoView({ block: 'start' });
      return;
    }
  }
}

function wire() {
  applyTheme(getPref('theme', 'system'));
  if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
  // Plain words (js/texts.js): the frame now, each page when it is first shown, then everything drawn later.
  for (const el of document.querySelectorAll('.sidebar, .topbar, .tabbar, dialog')) sayPlainly(el);
  for (const id of ['app', 'more-menu', 'lead-dialog', 'confirm-dialog', 'toasts', 'live-announcer']) watchWords(byId(id));
  for (const link of document.querySelectorAll('[data-add-device]')) {
    link.addEventListener('click', (e) => {
      e.preventDefault();
      addDevice();
    });
  }
  wireConnectExtras();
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
    const view = app.views[app.viewKey];
    if (view && typeof view.visibilityChanged === 'function') view.visibilityChanged(!document.hidden);
    if (document.hidden) {
      rememberVisit();
      return;
    }
    if (app.api && app.started && Date.now() - lastTick >= POLL_MS) tick(true);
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
if (!quickStart()) connect.boot();
