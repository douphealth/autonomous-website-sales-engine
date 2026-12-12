// Revenue page: totals and the list of payments.

import { byId, clear, emptyBlock, errorState, h, skeleton } from './dom.js';
import { formatCount, formatDateTime, formatMoney, humanize, isId, relativeTime } from './helpers.js';
import { kpiCard } from './widgets.js';

export class RevenueView {
  constructor(app) {
    this.app = app;
    this.data = null;
  }

  heading() {
    return byId('rev-title');
  }

  campaignName(p) {
    if (p.campaign_name) return p.campaign_name;
    const list = Array.isArray(this.app.campaigns) ? this.app.campaigns : [];
    const found = list.find((c) => c && c.id === p.campaign_id);
    return found ? found.name : '';
  }

  async show() {
    if (!this.data) {
      clear(byId('rev-kpis')).append(skeleton('cards', 4));
      clear(byId('rev-list')).append(skeleton('rows', 3));
    }
    await this.load();
  }

  poll() {
    this.load(true);
  }

  async load(quiet = false) {
    const errorHost = clear(byId('rev-error'));
    try {
      this.data = await this.app.api.revenue();
      this.render();
    } catch (err) {
      if (quiet && this.data) return;
      errorHost.append(errorState(err, () => this.load(), { what: 'revenue' }));
      clear(byId('rev-kpis'));
      clear(byId('rev-list'));
    }
  }

  render() {
    const d = this.data || {};
    const items = Array.isArray(d.items) ? d.items : [];
    const paid = Number(d.paid_count) || 0;
    const started = Number(d.checkouts_started) || 0;
    // The server aggregates all live payments in the reporting currency, not the 200-row display list.
    const average = typeof d.average_sale_cents === 'number' && Number.isFinite(d.average_sale_cents) ? d.average_sale_cents : null;
    const averageCount = Number(d.average_sale_count) || 0;
    const testCount = Number(d.test_paid_count) || 0;
    const backOut = (Number(d.refunded_cents) || 0) + (Number(d.chargeback_cents) || 0);
    const subs = Number(d.active_subscriptions) || 0;
    const renewals = Number(d.renewal_count) || 0;
    clear(byId('rev-kpis')).append(
      kpiCard({ label: 'Net revenue', iconName: 'dollar', tone: 'money', value: formatMoney(d.total_cents || 0, d.currency), index: 0,
        delta: backOut ? { direction: 'down', text: `${formatMoney(backOut, d.currency)} refunded`, title: 'Refunds and lost chargebacks, already taken off' } : null }),
      kpiCard({ label: 'Live payment records', iconName: 'users', value: formatCount(paid), index: 1,
        title: 'Payment records, not unique customers; excludes Stripe test mode.' }),
      kpiCard({ label: 'Checkouts started', iconName: 'eye', value: formatCount(started), index: 2,
        title: 'Checkout records. Not a matched conversion cohort.' }),
      kpiCard({ label: 'Average sale', iconName: 'wallet', value: average === null ? '–' : formatMoney(average, d.currency), index: 3,
        delta: { direction: 'flat', text: average === null ? 'No comparable payments' : `${formatCount(averageCount)} ${d.currency} payments`,
          title: 'All live checkout payments with a known amount in this currency, before refunds.' } }),
      kpiCard({ label: 'Monthly recurring', iconName: 'bolt', tone: 'money', value: formatMoney(Number(d.mrr_cents) || 0, d.currency), index: 4,
        delta: { direction: 'flat', text: `${formatCount(subs)} active plan${subs === 1 ? '' : 's'}`, title: 'Monthly plans Stripe has not reported as ended' } }));
    if (renewals) {
      byId('rev-kpis').append(kpiCard({ label: 'Renewals paid', iconName: 'check-circle', value: formatCount(renewals), index: 5,
        delta: { direction: 'flat', text: formatMoney(Number(d.renewal_cents) || 0, d.currency), title: 'Included in net revenue' } }));
    }

    const host = clear(byId('rev-list'));
    if (testCount) {
      host.append(h('p', { class: 'muted', text: `${formatCount(testCount)} test payment${testCount === 1 ? '' : 's'} (${formatMoney(Number(d.test_total_cents) || 0, d.currency)}) from Stripe test mode ${testCount === 1 ? 'is' : 'are'} not counted above.` }));
    }
    if (!items.length) {
      host.append(emptyBlock({
        iconName: 'dollar', tone: 'accent', title: 'No payments yet',
        text: 'When a business pays through your Stripe link, it shows up here and in your inbox, and you get an alert.',
        actions: [h('a', { class: 'btn btn--sm', href: '#/setup' }, 'Check payment setup')],
      }));
      return;
    }
    const rows = items.map((p) => h('tr', null,
      h('td', { 'data-label': 'Date' }, h('time', { datetime: p.at || null, title: formatDateTime(p.at), text: relativeTime(p.at) || '–' })),
      h('th', { scope: 'row', 'data-label': 'Business' }, isId(p.lead_id)
        ? h('button', { class: 'linklike', type: 'button', onclick: () => this.app.openLead(p.lead_id) }, p.lead_name || 'Lead')
        : h('span', { text: p.lead_name || '–' })),
      h('td', { 'data-label': 'Campaign' }, isId(p.campaign_id)
        ? h('a', { class: 'link--plain link--wrap', href: `#/campaigns/${p.campaign_id}` }, this.campaignName(p) || 'Open campaign') : '–'),
      h('td', { class: 'num money', 'data-label': 'Amount', text: p.amount_cents === null || p.amount_cents === undefined ? 'Unknown' : formatMoney(p.amount_cents, p.currency || d.currency) }),
      h('td', { 'data-label': 'Source' }, humanize(p.source) || '–', p.test_mode ? ' ' : null,
        p.test_mode ? h('span', { class: 'pill pill--warn', title: 'Stripe test mode: not real money', text: 'Test' }) : null)));
    host.append(h('div', { class: 'table-wrap table-wrap--flat' }, h('table', { class: 'table table--plain table--stack' },
      h('caption', { class: 'sr-only', text: 'Payments, newest first' }),
      h('thead', null, h('tr', null, h('th', { scope: 'col', text: 'Date' }), h('th', { scope: 'col', text: 'Business' }),
        h('th', { scope: 'col', text: 'Campaign' }), h('th', { scope: 'col', class: 'num', text: 'Amount' }), h('th', { scope: 'col', text: 'Source' }))),
      h('tbody', null, rows))));
  }
}
