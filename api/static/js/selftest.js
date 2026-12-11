// Self-test page: walk the owner's own test business through every stage of a sale (wse/app/selftest.py).
// The engine runs the real pipeline; this page shows where it stands and offers the owner's next step.

import { ApiError } from './api.js';
import { append, byId, clear, confirmDialog, errorState, extLink, h, icon, toast, withBusy } from './dom.js';
import { formatDateTime, humanize, relativeTime } from './helpers.js';

const FIELDS = ['business_name', 'profession', 'city', 'region', 'email', 'phone'];
const INPUT_ID = { business_name: 'st-name', profession: 'st-profession', city: 'st-city', region: 'st-region',
  email: 'st-email', phone: 'st-phone' };

// The owner's next step: what it means, and the buttons that take it.
const NEXT = {
  working: { tone: 'info', title: 'The engine is working on it', text: 'Building the demo website, finding the contact details and writing the pitch email. This takes a few seconds.' },
  send_pitch: { tone: 'info', title: 'Next: send the pitch', text: 'The pitch email is written and waiting for your approval, just as a real one would. Read it below, then send it. In practice mode it is recorded, not delivered.' },
  reply: { tone: 'info', title: 'Next: their reply', text: 'Pretend to be the business owner replying to the pitch. The reply goes through the same handler a real reply email does, which reads what they want.' },
  pay: { tone: 'info', title: 'Next: their payment', text: 'Pretend they claimed the website and paid. A Stripe test-mode payment goes through the same handler a real payment does. It never counts as revenue.' },
  send_welcome: { tone: 'info', title: 'Next: the welcome email', text: 'After a payment the engine writes a welcome email to the new customer. Send it (practice).' },
  deliver: { tone: 'info', title: 'Last step: deliver their website', text: 'With a real customer, you build their website and then mark it delivered. Mark it delivered to finish.' },
  done: { tone: 'ok', title: 'Every stage worked', text: 'The test business went from found to delivered. Delete the self-test when you are done looking, or start over.' },
  problem: { tone: 'warn', title: 'The self-test is stuck', text: '' },
};

export class SelfTestView {
  constructor(app) {
    this.app = app;
    this.data = null;
    this.sig = '';
    this.formOpen = false;
    this.opened = new Set(); // the emails the owner opened (kept open across redraws)
    byId('st-form').addEventListener('submit', (e) => this.start(e));
    byId('st-cancel').addEventListener('click', () => { this.formOpen = false; this.render(); });
    byId('st-restart').addEventListener('click', () => {
      this.formOpen = true;
      this.render();
      byId('st-name').focus();
    });
    byId('st-delete').addEventListener('click', () => this.remove());
  }

  heading() {
    return byId('st-title');
  }

  async show() {
    this.renderForm();
    await this.load();
  }

  poll() {
    this.load(true);
  }

  async load(quiet = false) {
    const errorHost = clear(byId('st-error'));
    try {
      this.update(await this.app.api.selfTest());
    } catch (err) {
      if (quiet && this.data) return;
      errorHost.append(errorState(err, () => this.load(), { what: 'the self-test' }));
    }
    this.schedule();
  }

  // Redraw only when something changed, so a background refresh never swaps a button out from under a click or
  // closes an email the owner opened to read.
  update(data, force = false) {
    const sig = JSON.stringify(data);
    if (!force && sig === this.sig) return;
    this.sig = sig;
    this.data = data;
    this.render();
  }

  // While the engine works, look again soon (the app's own poll is slower).
  schedule() {
    clearTimeout(this.timer);
    if (this.data && this.data.active && this.data.next === 'working' && this.app.viewKey === 'self-test') {
      // A hidden tab keeps only the timer (no request) and looks again once it is visible.
      this.timer = setTimeout(() => (document.hidden ? this.schedule() : this.load(true)), 2500);
    }
  }

  hide() {
    clearTimeout(this.timer);
  }

  renderForm() {
    const select = byId('st-profession');
    const current = select.value || 'plumber';
    clear(select);
    for (const p of this.app.professions) {
      if (!p || typeof p.key !== 'string') continue;
      select.append(h('option', { value: p.key, text: p.label || humanize(p.key) }));
    }
    if ([...select.options].some((o) => o.value === current)) select.value = current;
    const email = byId('st-email');
    const reply = this.app.config && typeof this.app.config.operator_reply_email === 'string' ? this.app.config.operator_reply_email : '';
    if (!email.value && reply) email.value = reply;
  }

  render() {
    const d = this.data || {};
    const active = Boolean(d.active);
    byId('st-start').hidden = active && !this.formOpen;
    byId('st-cancel').hidden = !active;
    byId('st-run').hidden = !active;
    if (!active) return;
    byId('st-run-name').textContent = d.business_name || 'Self-test';
    byId('st-run-sub').textContent = [humanize(d.profession || ''), [d.city, d.region].filter(Boolean).join(', '),
      d.created_at ? `started ${relativeTime(d.created_at)}` : ''].filter(Boolean).join(' · ');
    byId('st-open-campaign').href = `#/campaigns/${d.campaign_id}`;
    this.renderNext(d);
    this.renderStages(d);
    this.renderMade(d);
  }

  renderNext(d) {
    const spec = NEXT[d.next] || NEXT.working;
    const host = clear(byId('st-next'));
    const text = d.next === 'problem' ? (d.problem || 'Open the test business to see what happened.') : spec.text;
    const box = h('div', { class: `alert alert--${spec.tone}` }, icon(d.next === 'done' ? 'check-circle' : d.next === 'problem' ? 'alert' : 'info'),
      h('div', null, h('p', null, h('strong', { text: spec.title })), h('p', { text: text })));
    host.append(box);
    const actions = h('div', { class: 'form-actions st-actions' });
    const button = (label, iconName, run, primary = true) => {
      const b = h('button', { class: `btn ${primary ? 'btn--primary' : ''}`, type: 'button' }, icon(iconName), label);
      b.addEventListener('click', () => this.act(b, run));
      return b;
    };
    const api = this.app.api;
    if (d.next === 'send_pitch') actions.append(button('Approve and send (practice)', 'send', () => api.selfTestSendPitch()));
    if (d.next === 'reply') {
      actions.append(button('Reply: I’m interested', 'reply', () => api.selfTestReply('interested')),
        button('Reply: I have a question', 'message', () => api.selfTestReply('question'), false));
    }
    if (d.next === 'pay') actions.append(button('Pay with a test card', 'wallet', () => api.selfTestPay()));
    if (d.next === 'send_welcome') actions.append(button('Send the welcome email (practice)', 'send', () => api.selfTestSendWelcome()));
    if (d.next === 'deliver') actions.append(button('Mark their website delivered', 'package', () => api.selfTestDeliver()));
    if (d.next === 'problem' && d.lead_id) {
      const open = h('button', { class: 'btn', type: 'button' }, icon('eye'), 'Open the test business');
      open.addEventListener('click', () => this.app.openLead(d.lead_id));
      actions.append(open);
    }
    if (actions.childNodes.length) host.append(actions);
  }

  renderStages(d) {
    const list = clear(byId('st-stages'));
    const stages = Array.isArray(d.stages) ? d.stages : [];
    const firstOpen = stages.findIndex((s) => !s.done && !s.skipped);
    stages.forEach((s, i) => {
      const tone = s.done ? 'good' : s.skipped ? '' : i === firstOpen ? 'accent' : '';
      const state = s.done ? (s.at ? formatDateTime(s.at) : 'Done') : s.skipped ? 'Skipped: they paid without replying'
        : i === firstOpen ? (d.next === 'working' ? 'Working on it…' : 'Waiting for you') : 'Not yet';
      list.append(h('li', { class: `timeline__item${s.done ? ' st-stage--done' : ''}` },
        h('span', { class: `timeline__dot${tone ? ` timeline__dot--${tone}` : ''}`, 'aria-hidden': 'true' }),
        h('div', { class: 'timeline__body' },
          h('span', { class: 'timeline__title', text: s.label }),
          h('span', { class: 'timeline__meta' }, h('span', { class: 'sr-only', text: s.done ? 'Done. ' : '' }), state))));
    });
  }

  renderMade(d) {
    const host = clear(byId('st-made'));
    const links = [];
    if (d.preview_url) links.push(extLink(d.preview_url, 'Open the demo website', 'btn btn--sm'));
    if (d.claim_url) links.push(extLink(d.claim_url, 'Open the claim page', 'btn btn--sm'));
    if (d.lead_id) {
      const lead = h('button', { class: 'btn btn--sm', type: 'button' }, icon('eye'), 'Open the test business');
      lead.addEventListener('click', () => this.app.openLead(d.lead_id));
      links.push(lead);
    }
    if (links.length) host.append(h('div', { class: 'form-actions' }, links));
    if (d.copy_source) {
      host.append(h('p', { class: 'muted st-note', text: d.copy_source === 'template'
        ? 'The demo website uses the built-in wording. Add an AI key in Setup to have each one written for the business.'
        : 'The demo website’s wording was written by AI and checked against the business’s facts.' }));
    }
    const box = (title, ...content) => {
      const el = h('details', { class: 'message__body st-mail' }, ...content);
      el.open = this.opened.has(title);
      el.addEventListener('toggle', () => { if (el.open) this.opened.add(title); else this.opened.delete(title); });
      return el;
    };
    const mail = (title, m) => {
      if (!m) return null;
      const meta = [`To ${m.to}`, humanize(m.status), m.sent_at ? relativeTime(m.sent_at) : ''].filter(Boolean).join(' · ');
      return box(title, h('summary', null, h('strong', { text: title }), ' ', h('span', { class: 'muted', text: meta })),
        h('p', { class: 'st-mail__subject' }, h('strong', { text: m.subject || '(no subject)' })),
        h('pre', { class: 'prose-pre', text: m.body || '' }));
    };
    append(host, mail('The pitch email', d.pitch));
    if (d.reply) {
      host.append(box('Their reply', h('summary', null, h('strong', { text: 'Their reply' }), ' ',
        h('span', { class: 'muted', text: `Read as: ${humanize(d.reply.intent || 'reply')}` })),
      h('pre', { class: 'prose-pre', text: d.reply.text || '' })));
    }
    append(host, mail('The welcome email', d.welcome));
  }

  async act(button, run) {
    await withBusy(button, async () => {
      try {
        this.update(await run());
      } catch (err) {
        toast(err instanceof ApiError ? err.message : 'That step did not work. Try again.', 'danger');
        await this.load(true);
      }
    });
    this.schedule();
  }

  fieldError(field, message) {
    const input = byId(INPUT_ID[field]);
    const el = byId(`${INPUT_ID[field]}-error`);
    el.textContent = message || '';
    el.hidden = !message;
    if (message) input.setAttribute('aria-invalid', 'true');
    else input.removeAttribute('aria-invalid');
  }

  async start(event) {
    event.preventDefault();
    const general = byId('st-form-error');
    general.hidden = true;
    const body = {};
    for (const field of FIELDS) {
      this.fieldError(field, '');
      const value = byId(INPUT_ID[field]).value.trim();
      if (value) body[field] = value;
    }
    const missing = ['business_name', 'profession', 'city', 'region', 'email'].filter((f) => !body[f]);
    for (const field of missing) this.fieldError(field, 'Fill this in.');
    if (missing.length) {
      byId(INPUT_ID[missing[0]]).focus();
      return;
    }
    if (this.data && this.data.active) {
      const ok = await confirmDialog({ title: 'Start over?', body: 'This deletes the current self-test and everything it made, then starts a new one.', confirmLabel: 'Start over', tone: 'danger' });
      if (!ok) return;
    }
    await withBusy(byId('st-submit'), async () => {
      try {
        this.formOpen = false;
        this.opened.clear();
        this.update(await this.app.api.startSelfTest(body), true);
        toast('Self-test started.', 'ok');
        byId('st-run-name').focus?.();
      } catch (err) {
        const detail = err instanceof ApiError && err.body ? err.body.detail : null;
        let placed = false;
        if (Array.isArray(detail)) {
          for (const item of detail) {
            const loc = Array.isArray(item && item.loc) ? item.loc.map(String) : [];
            const field = FIELDS.find((f) => loc.includes(f));
            if (field) { this.fieldError(field, item && typeof item.msg === 'string' ? item.msg : 'is invalid'); placed = true; }
          }
        }
        if (!placed) {
          clear(general).append(icon('alert'), h('p', { text: err.message || 'The self-test could not be started.' }));
          general.hidden = false;
        }
      }
    });
    this.schedule();
  }

  async remove() {
    const ok = await confirmDialog({ title: 'Delete the self-test?', body: 'This removes the test business, its demo website, its practice emails and its test payment. Your real campaigns are not touched.', confirmLabel: 'Delete', tone: 'danger' });
    if (!ok) return;
    try {
      await this.app.api.deleteSelfTest();
      toast('Self-test deleted.', 'ok');
      this.formOpen = false;
      await this.load();
    } catch (err) {
      toast(err instanceof ApiError ? err.message : 'The self-test could not be deleted.', 'danger');
    }
  }
}
