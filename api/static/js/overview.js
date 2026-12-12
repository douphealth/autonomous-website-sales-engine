// Overview: greeting and what changed since the last visit, KPI cards with weekly deltas, the
// daily activity chart, the funnel, what needs attention, autopilot status, the live activity
// feed and the best professions and regions. Shows the welcome flow on first run.

import { activityChart, barList, funnelViz } from './charts.js';
import { byId, clear, errorState, h, icon, skeleton, switchControl, timeAgo, toast, withBusy } from './dom.js';
import {
  delta, formatCount, formatDateTime, formatMoney, formatRate, formatUSD, greeting, isId, plural, relativeTime,
  summarizeSince, windowSums,
} from './helpers.js';
import { allCaughtUp, attentionItem, cannotCheck } from './inbox.js';
import { WelcomeFlow } from './welcome.js';
import { kpiCard } from './widgets.js';

const METRICS = [
  { key: 'discovered', label: 'Businesses found' },
  { key: 'previews', label: 'Previews built' },
  { key: 'pitched', label: 'Pitched' },
  { key: 'replied', label: 'Replies' },
  { key: 'revenue_cents', label: 'Revenue', money: true },
];

const FEED_ICON = {
  campaign_started: ['play', 'accent'], campaign_completed: ['check-circle', 'good'], campaign_failed: ['alert', 'bad'],
  lead_qualified: ['search', 'accent'], preview_built: ['browser', 'accent'], email_sent: ['send', 'good'],
  email_sent_dry_run: ['mail', ''], reply: ['reply', 'good'], payment: ['dollar', 'good'], opt_out: ['x', 'bad'],
  call_outcome: ['phone', ''], autopilot: ['bolt', 'accent'],
  renewal: ['dollar', 'good'], renewal_failed: ['alert', 'bad'], subscription_ended: ['x', ''], refund: ['wallet', 'bad'],
  chargeback: ['alert', 'bad'],
};

export class OverviewView {
  constructor(app) {
    this.app = app;
    this.days = 30;
    this.metric = 'discovered';
    this.data = null;
    this.feed = [];
    this.feedNext = null;
    this.welcome = new WelcomeFlow(app, { onDone: () => this.show() });
    byId('ov-days').addEventListener('change', (e) => {
      this.days = Number(e.target.value) || 30;
      this.load();
    });
    const group = byId('ov-chart-metric');
    for (const m of METRICS) {
      group.append(h('button', {
        class: 'segmented__btn', type: 'button', dataset: { metric: m.key }, 'aria-pressed': String(m.key === this.metric),
        onclick: () => {
          this.metric = m.key;
          for (const b of group.children) b.setAttribute('aria-pressed', String(b.dataset.metric === m.key));
          this.renderChart();
        },
      }, m.label));
    }
  }

  heading() {
    return this.welcome.visible ? byId('welcome-title') : byId('ov-title');
  }

  async show() {
    if (this.welcome.shouldShow()) {
      byId('overview-main').hidden = true;
      this.welcome.open();
      return;
    }
    this.welcome.close();
    byId('overview-main').hidden = false;
    this.renderGreeting();
    if (!this.data) {
      clear(byId('ov-kpis')).append(skeleton('cards', 7));
      clear(byId('ov-chart')).append(skeleton('block', 1));
      clear(byId('ov-funnel')).append(skeleton('rows', 5));
      clear(byId('ov-feed')).append(skeleton('rows', 5));
      clear(byId('ov-top')).append(skeleton('rows', 4));
    }
    this.renderAttention();
    this.renderAutopilot();
    await this.load();
  }

  poll() {
    if (this.welcome.visible) return;
    this.load();
  }

  /**
   * Fetch the numbers and the feed. A failure never blanks what is already on screen: the last
   * numbers stay on every attempt until the engine answers again (quiet polls included), with the
   * "engine isn't answering" banner (app.js) or, when it answered with an error, a note here saying
   * how old they are. Only a first load that fails shows the error panel alone.
   */
  async load() {
    const { api } = this.app;
    const [overview, activity] = await Promise.allSettled([api.overview(this.days), api.activity({ limit: 25 })]);
    const errorHost = byId('ov-error');
    if (overview.status === 'fulfilled' && overview.value) {
      clear(errorHost);
      this.data = overview.value;
      this.loadedAt = new Date().toISOString();
      this.renderKpis();
      this.renderChart();
      this.renderFunnel();
      this.renderTop();
    } else if (this.data) {
      // The last numbers stay. Not answering at all: the banner at the top of every page already says
      // so, and since when. Answered with an error: this note says the numbers could not be refreshed.
      clear(errorHost);
      if (!this.app.offline) errorHost.append(staleNotice(overview.reason, this.loadedAt, () => this.load()));
    } else {
      clear(errorHost).append(errorState(overview.reason, () => this.load(), { what: 'the overview numbers' }));
      for (const id of ['ov-kpis', 'ov-chart', 'ov-funnel', 'ov-top']) clear(byId(id));
      byId('ov-chart').append(h('p', { class: 'muted', text: 'The chart appears when the engine answers.' }));
    }
    if (activity.status === 'fulfilled' && activity.value) {
      this.feed = Array.isArray(activity.value.items) ? activity.value.items : [];
      this.feedNext = activity.value.next_before || null;
      this.feedLoaded = true;
      this.renderFeed();
    } else if (!this.feedLoaded) {
      clear(byId('ov-feed')).append(errorState(activity.reason, () => this.load(), { what: 'the activity feed' }));
    }
    this.renderGreeting();
    this.renderNext();
    this.renderAttention();
    this.renderAutopilot();
  }

  /** The engine stopped or started answering (app.js): update what depends on it at once. */
  reachabilityChanged() {
    if (this.welcome.visible) return;
    this.renderGreeting();
    this.renderAttention();
    this.renderAutopilot();
  }

  /** Before the first campaign: one card that says what to do next, instead of a page of zeros. */
  renderNext() {
    const host = clear(byId('ov-next'));
    const totals = this.data && this.data.totals;
    if (!totals || Number(totals.campaigns) > 0) return;
    const ap = this.app.autopilot;
    const planned = ap && Array.isArray(ap.regions) && ap.regions.length && Array.isArray(ap.professions) && ap.professions.length;
    const text = ap && ap.enabled
      ? 'Autopilot is on and starts your first campaign at its next run. You can also start it right now from the Autopilot page.'
      : planned
        ? 'Your plan is ready. Turn on autopilot and it starts finding businesses, in dry run, so nothing is sent.'
        : 'Pick the areas and kinds of business you want, then turn on autopilot. Everything runs in dry run until you go live.';
    host.append(h('section', { class: 'card next-step', 'aria-labelledby': 'ov-next-title' },
      h('span', { class: 'next-step__icon', 'aria-hidden': 'true' }, icon('bolt')),
      h('div', { class: 'next-step__body' },
        h('h2', { id: 'ov-next-title', class: 'card__title', text: 'Your next step' }),
        h('p', { class: 'muted', text })),
      h('div', { class: 'next-step__actions' },
        h('a', { class: 'btn btn--primary', href: '#/autopilot' }, icon('bolt'), ap && ap.enabled ? 'Open autopilot' : 'Set up autopilot'),
        h('a', { class: 'btn', href: '#/campaigns' }, 'Start one campaign'))));
  }

  // ----- greeting ------------------------------------------------------------------------------

  renderGreeting() {
    const name = String(this.app.settingValue('OPERATOR_SENDER_NAME') || '').trim().split(/\s+/)[0];
    byId('ov-title').textContent = `${greeting()}${name ? `, ${name}` : ''}`;
    byId('ov-date').textContent = new Date().toLocaleDateString(undefined, { weekday: 'long', month: 'long', day: 'numeric' });
    const since = this.app.previousVisit;
    const parts = [];
    const ap = this.app.autopilot;
    const away = since ? Date.now() - new Date(since).getTime() : 0;
    if (this.app.offline) {
      parts.push('Your engine isn’t answering right now, so these are the latest numbers it sent.');
    } else if (since && away > 10 * 60 * 1000) {
      const news = summarizeSince(this.feed, since);
      parts.push(news.length
        ? `Since your last visit ${relativeTime(since)}: ${news.slice(0, 3).join(', ')}.`
        : `Nothing new since your last visit ${relativeTime(since)}.`);
    } else {
      parts.push('Here is how your engine is doing.');
    }
    if (!this.app.offline && ap && ap.status && ap.status.state === 'running') parts.push('Autopilot is working on a campaign right now.');
    const count = this.app.attention ? Number(this.app.attention.count) || 0 : 0;
    if (count) parts.push(`${plural(count, 'thing needs', 'things need')} you in the inbox.`);
    byId('ov-since').textContent = parts.join(' ');
  }

  // ----- KPIs ----------------------------------------------------------------------------------

  renderKpis() {
    const d = this.data || {};
    const t = d.totals || {};
    const f = d.funnel || {};
    const series = Array.isArray(d.series) ? d.series : [];
    const weekly = series.length >= 14;
    const deltaFor = (key, fmt) => {
      const { current, previous } = windowSums(series, key, 7);
      const dir = weekly ? delta(current, previous) : { direction: 'flat' };
      const text = current ? `${fmt(current)} this week` : 'None this week';
      return { direction: current || previous ? dir.direction : 'flat', text,
        title: `Last 7 days: ${fmt(current)}${weekly ? `; the 7 days before: ${fmt(previous)}` : ''}` };
    };
    const spark = (key) => series.slice(-14).map((r) => Number(r && r[key]) || 0);
    const money = (cents) => formatMoney(cents, t.currency);
    const usd = (v) => formatUSD(v);
    const rates = d.rates || {};
    const cards = [
      // Cumulative funnel numbers ("ever reached"), so they agree with the weekly counts and the chart.
      { label: 'Businesses found', iconName: 'search', value: formatCount(f.discovered ?? t.leads), delta: deltaFor('discovered', formatCount), spark: spark('discovered') },
      { label: 'Worth pitching', iconName: 'globe', value: formatCount(f.active_no_site ?? t.active_no_site),
        delta: { direction: 'flat', text: rates.no_site_rate === null || rates.no_site_rate === undefined ? 'Nothing checked yet' : `${formatRate(rates.no_site_rate)} of found`,
          title: 'Share of checked businesses with no working website or an outdated one' } },
      { label: 'Previews built', iconName: 'browser', value: formatCount(f.preview_built ?? t.previews), delta: deltaFor('previews', formatCount), spark: spark('previews') },
      { label: 'Pitched', iconName: 'send', value: formatCount(f.pitched ?? t.pitched), delta: deltaFor('pitched', formatCount), spark: spark('pitched'),
        title: Number(f.pitched_dry_run) ? `Real pitches only. ${formatCount(f.pitched_dry_run)} practice pitches (nothing sent) are not counted.` : 'Real pitches only' },
      { label: 'Replies', iconName: 'reply', value: formatCount(f.replied ?? t.replied), delta: deltaFor('replied', formatCount), spark: spark('replied') },
      { label: 'Revenue', iconName: 'dollar', tone: 'money', value: money(t.revenue_cents || 0), delta: deltaFor('revenue_cents', money), spark: spark('revenue_cents') },
      { label: 'Discovery & verification', iconName: 'wallet', tone: 'spend', value: usd(t.cost_usd || 0), delta: deltaFor('cost_usd', usd),
        title: 'Recorded discovery and verification costs. Not a complete provider bill; overlaps with tracked API costs.' },
    ];
    const ledger = d.provider_spend;
    if (ledger && ledger.today && ledger.period) {
      const today = ledger.today;
      const period = ledger.period;
      const uncertain = Number(today.unknown_usd) + Number(today.reserved_usd);
      cards.push({ label: 'Tracked API budget today', iconName: 'wallet', tone: 'spend',
        value: today.ledger_entries ? usd(today.counted_usd) : '–',
        delta: { direction: 'flat', text: today.ledger_entries ? `${usd(uncertain)} pending / uncertain` : 'No ledger entries today',
          title: `UTC today · Settled ${usd(today.settled_usd)} · Reserved ${usd(today.reserved_usd)} · Unknown ${usd(today.unknown_usd)}` },
        title: 'Budget accounting, not an invoice. Includes reservations and unknown outcomes; do not add to discovery costs.' });
      const providers = Array.isArray(ledger.by_provider) ? ledger.by_provider : [];
      cards.push({ label: 'Tracked API budget · selected period', iconName: 'wallet', tone: 'spend',
        value: period.ledger_entries ? usd(period.counted_usd) : '–',
        delta: { direction: 'flat', text: period.ledger_entries ? `${formatCount(period.ledger_entries)} ledger entries · ${ledger.days_with_entries} days observed` : 'No tracked provider costs',
          title: providers.map((p) => `${p.provider}: ${usd(p.counted_usd)}`).join(' · ') || 'No provider entries' },
        title: `${ledger.start_date} to ${ledger.end_date} UTC. Tracked calls only; can overlap with discovery and verification costs.` });
    }
    clear(byId('ov-kpis')).append(...cards.map((c, i) => kpiCard({ ...c, index: i })));
  }

  renderChart() {
    const host = clear(byId('ov-chart'));
    const series = this.data && Array.isArray(this.data.series) ? this.data.series : [];
    const metric = METRICS.find((m) => m.key === this.metric) || METRICS[0];
    const currency = this.data && this.data.totals ? this.data.totals.currency : 'USD';
    host.append(activityChart(series, {
      key: metric.key, label: metric.label, integer: !metric.money, scaleDown: metric.money ? 100 : 1,
      format: metric.money ? (v) => formatMoney(v, currency) : formatCount,
    }));
  }

  renderFunnel() {
    const f = (this.data && this.data.funnel) || {};
    const rates = (this.data && this.data.rates) || {};
    const host = clear(byId('ov-funnel'));
    if (!Number(f.discovered)) {
      host.append(h('p', { class: 'muted', text: 'Your funnel fills in as soon as the first campaign finds businesses.' }));
      return;
    }
    host.append(funnelViz([
      { label: 'Found', value: f.discovered },
      { label: 'Worth pitching', value: f.active_no_site, from: 'found' },
      { label: 'Preview built', value: f.preview_built, from: 'worth pitching' },
      { label: 'Pitched', value: f.pitched, from: 'previews' },
      { label: 'Replied', value: f.replied, from: 'pitched' },
      { label: 'Won', value: f.closed, from: 'replied' },
    ]), h('p', { class: 'chart__summary' },
      `Reply rate ${formatRate(rates.reply_rate)} · close rate ${formatRate(rates.close_rate)} · preview rate ${formatRate(rates.preview_rate)}`
      + (Number(f.pitched_dry_run) ? ` · ${formatCount(f.pitched_dry_run)} practice pitches (nothing sent) not counted` : '')));
  }

  renderTop() {
    const d = this.data || {};
    const host = clear(byId('ov-top'));
    const profs = (Array.isArray(d.by_profession) ? d.by_profession : []).slice(0, 6);
    const regions = (Array.isArray(d.by_region) ? d.by_region : []).slice(0, 6);
    if (!profs.length && !regions.length) {
      host.append(h('p', { class: 'muted', text: 'Once campaigns run, the best kinds of business and regions show here.' }));
      return;
    }
    host.append(
      h('div', null, h('h3', null, icon('briefcase'), 'Kinds of business'),
        profs.length ? barList(profs.map((p) => ({
          label: p.label || this.app.professionLabel(p.profession), value: Number(p.leads) || 0,
          sub: `${formatCount(p.previews)} previews · ${formatCount(p.pitched)} pitched · ${formatCount(p.replied)} replies`,
        }))) : h('p', { class: 'muted', text: 'No data yet.' })),
      h('div', null, h('h3', null, icon('pin'), 'Regions'),
        regions.length ? barList(regions.map((r) => ({
          label: r.region_label || 'Unnamed region', value: Number(r.leads) || 0,
          sub: `${formatCount(r.previews)} previews · ${formatCount(r.pitched)} pitched`,
        })), { tone: 'teal' }) : h('p', { class: 'muted', text: 'No data yet.' })));
  }

  // ----- attention, autopilot, feed ---------------------------------------------------------------

  renderAttention() {
    const host = clear(byId('ov-attention'));
    const data = this.app.attention;
    if (!data) {
      host.append(h('p', { class: 'muted', text: 'The inbox appears when the engine answers.' }));
      return;
    }
    const items = Array.isArray(data.items) ? data.items : [];
    if (!items.length) {
      // "All caught up" would be a guess while the engine is not answering.
      if (this.app.offline) {
        host.append(cannotCheck());
        return;
      }
      host.append(allCaughtUp());
      host.firstElementChild.classList.remove('state--celebrate');
      return;
    }
    // The three most urgent; the inbox has the rest.
    const top = [...items].sort((a, b) => (a.priority === 'high' ? 0 : 1) - (b.priority === 'high' ? 0 : 1)).slice(0, 3);
    host.append(h('ul', { class: 'att-list att-list--compact' }, top.map((item) => attentionItem(this.app, item, { onDone: () => this.renderAttention() }))));
    if (items.length > top.length) {
      host.append(h('p', { class: 'feed-more' }, h('a', { href: '#/inbox' }, `See all ${formatCount(items.length)} in the inbox`)));
    }
  }

  renderAutopilot() {
    const host = clear(byId('ov-autopilot'));
    const ap = this.app.autopilot;
    if (!ap) {
      host.append(this.app.autopilotMissing
        ? errorState({ status: 404 }, null, { what: 'autopilot' })
        : h('p', { class: 'muted', text: 'Checking autopilot…' }));
      return;
    }
    const status = ap.status || {};
    const words = { off: 'Off', idle: 'On, waiting for the next run', running: 'Running', waiting: 'Waiting', blocked: 'Needs you' };
    const sw = switchControl({
      checked: Boolean(ap.enabled), label: 'Autopilot', size: 'lg',
      onChange: async (next) => {
        if (next && (!(ap.regions || []).length || !(ap.professions || []).length)) {
          toast('Add at least one region and one kind of business to the plan first.', 'info');
          this.app.navigate('#/autopilot');
          return false;
        }
        try {
          this.app.autopilot = await this.app.api.updateAutopilot({ enabled: next });
          this.app.renderChrome();
          toast(next ? 'Autopilot is on.' : 'Autopilot is paused.', 'ok', 3000);
          this.renderAutopilot();
          return true;
        } catch (err) {
          toast(err.message, 'danger');
          return false;
        }
      },
    });
    const today = status.today || {};
    const offline = this.app.offline;
    const run = h('button', { class: 'btn btn--sm', type: 'button', onclick: (e) => this.runNow(e.currentTarget) }, icon('play'), 'Run now');
    host.append(h('div', { class: 'ap-mini' },
      h('div', { class: 'ap-mini__row' }, sw,
        h('div', { class: 'ap-mini__text' },
          h('p', { class: 'ap-mini__state', text: `${offline ? 'Last known: ' : ''}${words[status.state] || (ap.enabled ? 'On' : 'Off')}` }),
          h('p', { class: 'ap-mini__msg', text: offline
            ? 'Your engine isn’t answering, so this is the last status it sent. Autopilot only works while the engine runs.'
            : status.message || (ap.enabled ? 'Autopilot runs your plan on its own.' : 'Turn it on to run your plan on its own.') }),
          !offline && status.next_run_at ? h('p', { class: 'help' }, 'Next run ', timeAgo(status.next_run_at, relativeTime(status.next_run_at), formatDateTime(status.next_run_at))) : null)),
      h('dl', { class: 'today' },
        tile('Campaigns today', formatCount(today.campaigns_started || 0)),
        tile('Found today', formatCount(today.leads_found || 0)),
        tile('Previews today', formatCount(today.previews_built || 0)),
        tile(this.app.live ? 'Emails sent' : 'Practice emails', formatCount((this.app.live ? today.messages_sent : today.messages_sent_dry_run) || 0))),
      ap.enabled && !offline ? h('div', { class: 'form-actions' }, run) : null));
  }

  async runNow(button) {
    await withBusy(button, async () => {
      try {
        const r = await this.app.api.runAutopilot();
        const started = Array.isArray(r && r.started) ? r.started : [];
        toast(r && r.message ? String(r.message) : started.length ? `Started ${plural(started.length, 'campaign')}.` : 'Nothing is due right now.', started.length ? 'ok' : 'info');
        await Promise.allSettled([this.app.refreshAutopilot(), this.app.loadCampaigns()]);
        this.renderAutopilot();
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  renderFeed() {
    const host = clear(byId('ov-feed'));
    if (!this.feed.length) {
      host.append(h('p', { class: 'muted', text: 'Nothing has happened yet. Activity appears here live as your engine works.' }));
      return;
    }
    const list = h('ul', { class: 'feed-list', 'aria-label': 'Recent activity' }, this.feed.map((item) => feedItem(this.app, item)));
    host.append(list);
    if (this.feedNext) {
      host.append(h('div', { class: 'feed-more' }, h('button', {
        class: 'btn btn--sm btn--ghost', type: 'button',
        onclick: async (e) => {
          await withBusy(e.currentTarget, async () => {
            try {
              const more = await this.app.api.activity({ limit: 25, before: this.feedNext });
              const items = more && Array.isArray(more.items) ? more.items : [];
              this.feed = this.feed.concat(items);
              this.feedNext = more ? more.next_before || null : null;
              this.renderFeed();
            } catch (err) {
              toast(err.message, 'danger');
            }
          });
        },
      }, 'Show older activity')));
    }
  }
}

function tile(label, value) {
  return h('div', null, h('dt', { text: label }), h('dd', { text: value }));
}

/** The numbers on screen are kept when a refresh fails; this says why and how old they are. */
function staleNotice(err, since, retry) {
  const offline = Boolean(err && err.status === 0);
  const age = since ? ` They are from ${relativeTime(since)}.` : '';
  return h('div', { class: 'alert alert--warn stale-note', role: 'status' }, icon('clock'),
    h('div', { class: 'stale-note__text' },
      h('p', { class: 'alert__title', text: offline ? 'Showing your latest numbers' : 'These numbers could not be refreshed' }),
      h('p', { text: `${offline ? 'Your engine isn’t answering right now.' : 'Your engine answered with a problem.'}${age} The dashboard keeps trying.` })),
    h('button', { class: 'btn btn--sm', type: 'button', onclick: (e) => withBusy(e.currentTarget, retry) }, icon('refresh'), 'Try again'));
}

function feedItem(app, item) {
  const [iconName, tone] = FEED_ICON[item.kind] || ['info', ''];
  const title = h('span', { text: item.title || 'Activity' });
  const target = isId(item.lead_id) ? h('button', { class: 'linklike', type: 'button', onclick: () => app.openLead(item.lead_id) }, title)
    : isId(item.campaign_id) ? h('a', { href: `#/campaigns/${item.campaign_id}` }, title) : title;
  return h('li', { class: ['feed-item', tone && `feed-item--${tone}`] },
    h('span', { class: 'feed-item__icon', 'aria-hidden': 'true' }, icon(iconName)),
    h('div', null, h('p', { class: 'feed-item__title' }, target),
      item.detail ? h('p', { class: 'feed-item__detail', text: item.detail }) : null),
    h('span', { class: 'feed-item__time' }, timeAgo(item.at, relativeTime(item.at), formatDateTime(item.at))));
}
