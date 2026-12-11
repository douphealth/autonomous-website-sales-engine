// Inbox: the attention items (replies, new customers, approvals, calls, unclear deliveries,
// failed campaigns, setup) with one-click actions. Also renders the "Needs your attention" card.

import { byId, clear, confirmDialog, emptyBlock, errorState, h, icon, skeleton, toast, withBusy } from './dom.js';
import { formatDateTime, isId, plural, relativeTime, welcomeApprovalNote, welcomeEmailsIn } from './helpers.js';
import { approveIds, resolveDelivery } from './outreach.js';

/**
 * How many of a batch's queued messages are after-sale welcome emails to paying customers, so the
 * approval dialog can say so. 0 when there are none or the engine cannot tell (never blocks approving).
 */
async function welcomeInBatch(api, campaignId, ids) {
  const wanted = new Set(ids);
  let found = 0;
  try {
    for (let offset = 0, pages = 0; pages < 5; pages += 1) {
      const data = await api.allMessages({
        status: 'QUEUED', channel: 'email', campaign_id: isId(campaignId) ? campaignId : undefined, limit: 200, offset,
      });
      const items = data && Array.isArray(data.items) ? data.items : [];
      found += welcomeEmailsIn(items, wanted);
      offset += items.length;
      if (!items.length || offset >= Number(data.total)) break;
    }
  } catch {
    // The dialog then shows the usual text only.
  }
  return found;
}

const KIND_ICON = {
  reply: 'reply', new_customer: 'package', duplicate_charge: 'alert', approval: 'mail', call: 'phone', delivery_unknown: 'alert',
  campaign_failed: 'alert', setup: 'checklist',
};

/** One attention item with its actions. onDone() runs after an action changed something. */
export function attentionItem(app, item, { onDone = null } = {}) {
  const ids = Array.isArray(item.message_ids) ? item.message_ids.filter(isId) : [];
  const done = () => {
    app.refreshAttention();
    if (onDone) onDone();
  };
  const actions = [];
  const openLead = isId(item.lead_id)
    ? h('button', { class: 'btn btn--sm', type: 'button', onclick: () => app.openLead(item.lead_id) }, icon('eye'), 'Open') : null;
  switch (item.action) {
    case 'open_lead':
      if (openLead) actions.push(openLead);
      break;
    case 'open_campaign':
      if (isId(item.campaign_id)) actions.push(h('a', { class: 'btn btn--sm', href: `#/campaigns/${item.campaign_id}` }, 'Open campaign'));
      break;
    case 'approve':
      if (ids.length) {
        actions.push(h('button', {
          class: 'btn btn--sm btn--primary', type: 'button',
          onclick: async (e) => {
            const button = e.currentTarget;
            const welcome = await withBusy(button, () => welcomeInBatch(app.api, item.campaign_id, ids));
            if (welcome === undefined) return; // already working on it
            const ok = await confirmDialog({
              title: `Approve ${plural(ids.length, 'message')}?`,
              body: [app.live
                ? 'Approved emails are sent within your send window and daily limit. Review them first if you are unsure.'
                : 'Practice mode (dry run) is on, so approved messages are only logged, never sent.', welcomeApprovalNote(welcome)].filter(Boolean),
              confirmLabel: 'Approve',
            });
            if (!ok) return;
            const n = await withBusy(button, () => approveIds(app.api, ids));
            if (n) done();
          },
        }, icon('check'), `Approve ${ids.length}`));
      }
      actions.push(h('button', {
        class: 'btn btn--sm', type: 'button',
        onclick: () => {
          app.pendingFilter = { status: 'QUEUED', campaign_id: isId(item.campaign_id) ? item.campaign_id : '' };
          app.navigate('#/outreach');
        },
      }, 'Review'));
      break;
    case 'open_calls':
      actions.push(h('button', {
        class: 'btn btn--sm btn--primary', type: 'button',
        onclick: () => {
          app.pendingFilter = { campaign_id: isId(item.campaign_id) ? item.campaign_id : '' };
          app.navigate('#/outreach/calls');
        },
      }, icon('phone'), 'Open call list'));
      break;
    case 'resolve_message':
      if (ids.length) {
        actions.push(h('button', {
          class: 'btn btn--sm', type: 'button',
          onclick: async (e) => { if (await resolveDelivery(app.api, ids[0], 'delivered', e.currentTarget)) done(); },
        }, 'Delivered'));
        actions.push(h('button', {
          class: 'btn btn--sm btn--ghost', type: 'button',
          onclick: async (e) => { if (await resolveDelivery(app.api, ids[0], 'not_delivered', e.currentTarget)) done(); },
        }, 'Not delivered'));
      }
      if (openLead) actions.push(openLead);
      break;
    case 'open_setup':
      actions.push(h('a', { class: 'btn btn--sm btn--primary', href: '#/setup' }, 'Open setup'));
      break;
    case 'mark_delivered':
      if (isId(item.lead_id)) {
        actions.push(h('button', {
          class: 'btn btn--sm btn--primary', type: 'button',
          onclick: async (e) => {
            const button = e.currentTarget;
            const ok = await confirmDialog({
              title: 'Mark the website as delivered?',
              body: 'Do this once the customer’s website is live. The reminder then leaves your inbox.',
              confirmLabel: 'Mark delivered',
            });
            if (!ok) return;
            await withBusy(button, async () => {
              try {
                await app.api.markDelivered(item.lead_id);
                toast('Marked as delivered. Nice work!', 'ok');
                done();
              } catch (err) {
                toast(err.message, 'danger');
              }
            });
          },
        }, icon('check'), 'Mark delivered'));
      }
      if (openLead) actions.push(openLead);
      break;
    default:
      if (openLead) actions.push(openLead);
  }
  const kind = typeof item.kind === 'string' ? item.kind : 'setup';
  return h('li', { class: ['att', `att--${kind}`, item.priority === 'high' && 'att--high'] },
    h('span', { class: 'att__icon', 'aria-hidden': 'true' }, icon(KIND_ICON[kind] || 'info')),
    h('div', { class: 'att__body' },
      h('p', { class: 'att__title', text: item.title || 'Needs your attention' }),
      item.detail ? h('p', { class: 'att__detail', text: item.detail }) : null,
      item.at ? h('p', { class: 'att__time' }, h('time', { datetime: item.at, title: formatDateTime(item.at), text: relativeTime(item.at) })) : null),
    actions.length ? h('div', { class: 'att__actions' }, actions) : null);
}

export function allCaughtUp() {
  return emptyBlock({
    iconName: 'check-circle', tone: 'celebrate', title: 'All caught up',
    text: 'Nothing needs you right now. Autopilot keeps working; replies, new customers and anything to approve will show up here.',
  });
}

/** Instead of "All caught up" while the engine does not answer: nobody knows what is waiting. */
export function cannotCheck() {
  return emptyBlock({
    iconName: 'alert', title: 'Can’t check right now',
    text: 'Your engine isn’t answering, so new replies, customers and approvals cannot show up here yet. '
      + 'Check that the computer running it is on and the engine’s window is open.',
  });
}

export class InboxView {
  constructor(app) {
    this.app = app;
    this.loading = false;
    byId('inbox-refresh').addEventListener('click', (e) => withBusy(e.currentTarget, () => this.load()));
  }

  heading() {
    return byId('inbox-title');
  }

  async show() {
    if (!this.app.attention) clear(byId('inbox-list')).append(skeleton('rows', 4));
    else this.render();
    await this.load();
  }

  async load() {
    try {
      this.app.attention = await this.app.api.attention();
      this.error = null;
    } catch (err) {
      this.error = err;
    }
    this.render();
    this.app.refreshAttention();
  }

  poll() {
    // app.refreshAttention() (every 15 s) re-renders this view.
  }

  reachabilityChanged() {
    this.render();
  }

  render() {
    const host = clear(byId('inbox-list'));
    const data = this.app.attention;
    if (!data) {
      host.append(errorState(this.error || { status: 404 }, () => this.load(), { what: 'the inbox' }));
      return;
    }
    const items = Array.isArray(data.items) ? data.items : [];
    if (!items.length) {
      host.append(this.app.offline ? cannotCheck() : allCaughtUp());
      return;
    }
    const groups = [
      ['Needs you now', items.filter((i) => i.priority === 'high'), 'alert'],
      ['When you have a moment', items.filter((i) => i.priority !== 'high'), 'clock'],
    ];
    for (const [title, list, iconName] of groups) {
      if (!list.length) continue;
      host.append(h('section', { class: 'inbox__group', 'aria-label': title },
        h('h2', { class: 'inbox__group-title' }, icon(iconName), `${title} · ${list.length}`),
        h('ul', { class: 'att-list' }, list.map((item) => attentionItem(this.app, item, { onDone: () => this.load() })))));
    }
  }
}
