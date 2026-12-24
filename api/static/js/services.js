// Setup, one service at a time: what it gives, what it costs, how long it takes, whether it is needed
// yet, and only the fields it really needs. The complete list of steps and settings stays below it on
// the same page (js/setup.js), and the switch for real sending is the same guarded one.

import { byId, clear, extLink, h, icon } from './dom.js';
import { splitSteps } from './helpers.js';
import { t } from './texts.js';
import { settingsForm } from './widgets.js';

// key: the step in GET /api/setup. fields: asked first. more: only for the special cases.
const SERVICES = [
  {
    key: 'business', icon: 'briefcase', title: 'Your name and address',
    gives: 'Your letters are signed with your name. The law asks for a real postal address in every letter.',
    cost: 'Nothing', time: 'About 3 minutes', later: 'Not needed for practice. Needed before the first real letter.',
    fields: ['OPERATOR_BUSINESS_NAME', 'OPERATOR_SENDER_NAME', 'OPERATOR_POSTAL_ADDRESS', 'OPERATOR_REPLY_EMAIL'],
  },
  {
    key: 'email', icon: 'mail', title: 'Your mailbox',
    gives: 'The letters you approve are emailed from your own address, and answers show up in the Inbox here.',
    cost: 'Only what your mailbox costs. Use a separate one for this, not your main address.',
    time: 'About 15 minutes, once you have the mailbox', later: 'Not needed for practice, and not for phone calls.',
    fields: ['SMTP_HOST', 'SMTP_PORT', 'SMTP_USER', 'SMTP_PASSWORD', 'IMAP_HOST'],
    more: ['IMAP_PORT', 'IMAP_USER', 'IMAP_PASSWORD', 'RESEND_API_KEY', 'REPLY_WEBHOOK_SECRET'],
    presets: true,
  },
  {
    key: 'engine_online', icon: 'globe', title: 'Previews others can open',
    gives: 'A business can open its preview from your letter, wherever it is.',
    cost: 'Nothing extra when the engine runs on your server', time: 'About 5 minutes', later: 'Not needed for practice: you can open the previews yourself.',
    fields: ['PUBLIC_BASE_URL'], more: ['PREVIEW_BASE_URL'],
  },
  {
    key: 'payments', icon: 'dollar', title: 'Getting paid',
    gives: 'A customer who wants the website pays you by card, straight from the preview.',
    cost: 'Stripe keeps a part of each payment. See its prices before you start.', time: 'About 10 minutes, once you have a Stripe account',
    later: 'Not needed yet. Do it when the first business says yes.',
    fields: ['STRIPE_PAYMENT_LINK'], more: ['STRIPE_SECRET_KEY', 'STRIPE_WEBHOOK_SECRET'],
  },
  {
    key: 'alerts', icon: 'bell', title: 'A message on your phone', extra: true,
    gives: 'Your phone tells you when a business answers or pays.',
    cost: 'Nothing, with the free ntfy app', time: 'About 3 minutes', later: 'Optional.',
    fields: ['ALERT_WEBHOOK_URL'],
  },
  {
    key: 'better_leads', icon: 'search', title: 'A web search for every business', extra: true,
    gives: 'The engine can then confirm “no website” with a finished web search. Without it you check the unsure ones yourself, a few seconds each.',
    cost: 'The search company charges per search. Nothing is spent until you set a daily budget under Autopilot; it is $0 until then.',
    time: 'About 5 minutes', later: 'Optional.',
    fields: ['BRAVE_API_KEY'], more: ['SERPER_API_KEY'],
  },
];

// Servers of the mailbox most people have; they only fill in the form, nothing is saved by it.
const GOOGLE = { SMTP_HOST: 'smtp.gmail.com', SMTP_PORT: '587', IMAP_HOST: 'imap.gmail.com' };

export class Services {
  /** view: the SetupView (its fields, reload and the guarded switch for real sending). */
  constructor(app, view) {
    this.app = app;
    this.view = view;
    this.open = null;
    this.touched = false;
  }

  render() {
    const setup = this.app.setup;
    const items = new Map((setup && Array.isArray(setup.items) ? setup.items : []).map((i) => [i.key, i]));
    byId('services').hidden = !items.size;
    byId('setup-more').hidden = false;
    if (!items.size) {
      byId('setup-more').open = true; // an engine without the checklist: the settings are all there is
      return;
    }
    const known = SERVICES.filter((s) => items.has(s.key));
    const main = known.filter((s) => !s.extra);
    const next = main.find((s) => items.get(s.key).status !== 'done');
    if (!this.touched) this.open = next ? next.key : items.has('go_live') && !this.app.live ? 'go_live' : null;
    const ready = main.filter((s) => items.get(s.key).status === 'done').length;
    const host = clear(byId('services-list'));
    host.append(
      h('p', { class: `alert ${this.app.live ? 'alert--ok' : 'alert--info'} services__say` }, icon(this.app.live ? 'check-circle' : 'shield'), h('span', { text: this.app.live
        ? t('You send for real. Letters go out only after you approve them.')
        : t('You need none of this to find businesses, see previews and read the letters. Set it up when you want to send real letters or take money.') })),
      h('p', { class: 'services__count muted', text: t('{n} of {all} ready', { n: ready, all: main.length }) }),
      h('ol', { class: 'setup-list' }, main.map((s) => this.item(s, items.get(s.key))), items.has('go_live') ? this.startForReal(items.get('go_live')) : null),
      h('h3', { class: 'services__extra', text: t('Nice to have') }),
      h('ul', { class: 'setup-list' }, known.filter((s) => s.extra).map((s) => this.item(s, items.get(s.key)))));
  }

  toggle(key) {
    this.touched = true;
    this.open = this.open === key ? null : key;
    this.render();
    const head = document.getElementById(`svc-head-${key}`);
    if (!head) return;
    head.focus({ preventScroll: true });
    const top = head.getBoundingClientRect().top;
    if (top < 70 || top > window.innerHeight * 0.6) window.scrollBy(0, top - 90);
  }

  frame(key, iconName, title, sub, status, body) {
    const open = this.open === key;
    const [label, tone] = status;
    const li = h('li', { class: ['setup-item', tone === 'ok' && 'setup-item--done', tone === 'warn' && 'setup-item--warning'] },
      h('button', { class: 'setup-item__head', type: 'button', id: `svc-head-${key}`, 'aria-expanded': String(open), 'aria-controls': open ? `svc-body-${key}` : null, onclick: () => this.toggle(key) },
        h('span', { class: 'setup-item__status', 'aria-hidden': 'true' }, icon(tone === 'ok' ? 'check' : iconName)),
        h('span', null, h('span', { class: 'setup-item__title', text: t(title) }), h('span', { class: 'setup-item__why', text: sub })),
        h('span', { class: `pill pill--${tone}`, text: label }),
        h('span', { class: 'setup-item__chev', 'aria-hidden': 'true' }, icon('chevron-down'))));
    if (open) li.append(h('div', { class: 'setup-item__body', id: `svc-body-${key}` }, body()));
    return li;
  }

  item(service, step) {
    const status = step.status === 'done' ? [t('Ready'), 'ok'] : step.status === 'warning' ? [t('Check this'), 'warn']
      : service.extra ? [t('Optional'), 'muted'] : [t('Not needed yet'), 'neutral'];
    return this.frame(service.key, service.icon, service.title, step.status === 'done' ? t('Done.') : t(service.later), status, () => {
      const fact = (label, text) => h('div', { class: 'fact' }, h('dt', { text: t(label) }), h('dd', { text: t(text) }));
      const fields = this.view.fieldsFor(service.fields);
      const form = fields.length ? settingsForm(this.app, fields, {
        idPrefix: `svc-${service.key}`, submitLabel: t('Save'), compact: true, onSaved: () => { this.touched = false; this.view.reload(); }, onStep: (s) => this.view.openStep(s),
      }) : null;
      const more = this.view.fieldsFor(service.more || []);
      return [
        h('dl', { class: 'facts' }, fact('What you get', service.gives), fact('What it costs', service.cost), fact('How long it takes', service.time)),
        step.status === 'warning' ? h('p', { class: 'alert alert--warn' }, icon('alert'), h('span', { text: step.note || step.why })) : null,
        service.presets && form ? this.presets(form) : null,
        form ? form.el : null,
        h('details', { class: 'services__how' }, h('summary', null, t('Show me how, step by step')),
          h('ol', { class: 'setup-item__how' }, splitSteps(step.how).map((s) => h('li', { text: s }))),
          step.link ? h('p', null, extLink(step.link, t('Read the official guide'))) : null,
          more.length ? h('div', { class: 'services__more' }, h('p', { class: 'field-label', text: t('Only for special cases') }), settingsForm(this.app, more, {
            idPrefix: `svc-more-${service.key}`, submitLabel: t('Save'), compact: true, onSaved: () => this.view.reload(), onStep: (s) => this.view.openStep(s),
          }).el) : null),
      ];
    });
  }

  /** Gmail in one tap: fills the server names; the owner types the address and the app password. */
  presets(form) {
    const note = h('p', { class: 'help', role: 'status' });
    return h('div', { class: 'services__presets' },
      h('button', { class: 'btn btn--sm', type: 'button', onclick: () => {
        for (const control of form.controls) {
          const value = GOOGLE[control.field.key];
          const input = control.el.querySelector('input');
          if (value && input) input.value = value;
        }
        note.textContent = t('Filled in. Now type your full address and an app password: Google makes one for you under “App passwords” in your Google account.');
        const user = form.controls.find((c) => c.field.key === 'SMTP_USER');
        if (user) user.focus();
      } }, icon('mail'), t('I use Gmail or Google Workspace')), note);
  }

  startForReal(step) {
    const ready = this.app.setup && this.app.setup.live_ready;
    const status = this.app.live ? [t('On'), 'ok'] : ready ? [t('Ready'), 'accent'] : [t('Later'), 'neutral'];
    return this.frame('go_live', 'send', 'Start for real', this.app.live ? t('Letters you approve are really sent.') : t('The last step. Until then nothing is sent.'), status,
      () => [step.status === 'done' ? null : h('p', { class: 'muted', text: t('Real letters go to real businesses. You still approve every batch, and there is a daily limit.') }), this.view.goLive(this.app.setup)]);
  }
}
