// Today: the first screen. What to do now: the businesses ready to call or write to, best first, with
// the reason, the preview, the phone or the letter, and three buttons. Everything else is one step deeper.
//
// It asks as little as possible: one list (and, with an engine that has "today", nothing more), and the
// details of a lead only when its card is on the screen. The last picture is shown at once (js/store.js).

import { byId, clear, confirmDialog, copyButton, errorState, extLink, h, icon, skeleton, toast, withBusy } from './dom.js';
import { callTaskStatus, formatDateTime, isId, isTerminalStatus, relativeTime, telHref } from './helpers.js';
import { SearchCard } from './search.js';
import { loadNotes, saveLast, setNote } from './store.js';
import { t, tn } from './texts.js';

const FIRST = 5;
const MORE = 10;
const PAGE = 40;
const DETAILS_AT_ONCE = 3;
const READY = ['REPLIED', 'PREVIEW_BUILT', 'ENRICHED', 'OUTREACH_QUEUED'];

/** "+15125550117" -> "(512) 555-0117"; anything else as it is. */
export function prettyPhone(phone) {
  const m = /^\+?1?(\d{3})(\d{3})(\d{4})$/.exec(String(phone || '').replace(/[\s().-]/g, ''));
  return m ? `(${m[1]}) ${m[2]}-${m[3]}` : String(phone || '');
}

/**
 * Why this business needs a site: {text, sure}. "No website" only after a completed web search; with
 * the free checks alone (or while nothing is known yet) the owner is asked to look first.
 */
export function reasonFor(card) {
  if (Array.isArray(card.why) && card.why.length && (card.website !== 'NO_SITE' || card.byOwner || card.absence === 'web_search')) return { text: card.why[0], sure: true };
  switch (card.website) {
    case 'BROKEN_SITE': return { text: t('Their website does not open.'), sure: true };
    case 'PARKED': return { text: t('Their web address leads to an empty page.'), sure: true };
    case 'SOCIAL_ONLY': return { text: t('They only have a social media page.'), sure: true };
    case 'POOR_SITE': return { text: t('Their website is old and works badly.'), sure: true };
    case 'NO_SITE':
      return card.absence === 'web_search'
        ? { text: t('No website: a web search found none.'), sure: true }
        : { text: t('Probably no website. Search the name before you contact them.'), sure: false };
    default: return { text: t('Worth a look.'), sure: false };
  }
}

/** A card from a row of GET /api/leads (or the lead of GET /api/leads/today). */
function cardFrom(lead, more = {}) {
  return {
    id: lead.id, name: lead.name || '', trade: lead.profession_label || '', place: [lead.city, lead.region].filter(Boolean).join(', '),
    phone: lead.phone || '', email: lead.email || '', state: lead.state, website: lead.website_status, absence: lead.absence_check || '',
    score: Number(lead.commercial_score) || 0, preview: lead.preview_url || '', campaign: lead.campaign_id || '', updated: lead.updated_at || '',
    why: [], message: null, asked: false, reply: '', ...more,
  };
}

function messageOf(m) {
  if (!m) return null;
  const { retryAt } = callTaskStatus(m);
  return { id: m.id, channel: m.channel, to: m.to_address, subject: m.subject || '', text: m.body || '', status: m.status, dry: Boolean(m.dry_run), retryAt };
}

/** What the lead's own page knows and the list does not. */
function withDetail(card, d) {
  const messages = Array.isArray(d.messages) ? d.messages : [];
  const waiting = messages.find((m) => ['QUEUED', 'APPROVED'].includes(m.status)) || messages[0];
  const issues = d.lead && d.lead.website_audit && Array.isArray(d.lead.website_audit.issues) ? d.lead.website_audit.issues : [];
  const reply = (Array.isArray(d.conversions) ? d.conversions : []).find((c) => c.kind === 'REPLY' || c.kind === 'reply');
  return {
    ...card, asked: true, absence: d.absence_check || card.absence, message: messageOf(waiting), reply: (reply && reply.text) || '',
    why: issues.length && issues[0].description ? [`${issues[0].description.replace(/\.$/, '')}.`] : card.why,
    contacted: messages.some((m) => m.status === 'SENT' && !m.dry_run),
  };
}

function rank(card) {
  if (card.state === 'REPLIED') return 0;
  if (!card.phone && !card.email) return 3;
  return card.website === 'NO_SITE' && card.absence === 'free_checks_only' ? 2 : 1;
}

export class TodayView {
  constructor(app) {
    this.app = app;
    this.cards = [];
    this.total = 0;
    this.toCheck = 0;
    this.at = 0;
    this.loaded = false;
    this.shown = FIRST;
    this.nodes = new Map();
    this.asking = new Set();
    this.refused = new Set();
    this.lastPoll = 0;
    this.search = new SearchCard(app, { onStarted: () => this.started() });
    byId('td-refresh').addEventListener('click', (e) => withBusy(e.currentTarget, () => this.load()));
  }

  /** Start from the last picture this browser kept (or from nothing). */
  restore(last) {
    const kept = last && last.today && Array.isArray(last.today.cards) ? last.today : null;
    Object.assign(this, { cards: kept ? kept.cards : [], total: kept ? kept.total || 0 : 0, toCheck: kept ? kept.toCheck || 0 : 0,
      at: kept ? last.at : 0, loaded: Boolean(kept), failed: null, shown: FIRST });
    this.nodes.clear();
  }

  heading() {
    return byId('td-title');
  }

  async show() {
    this.visible = true;
    this.render();
    this.follow();
    await this.load();
  }

  hide() {
    this.visible = false;
    this.unfollow();
  }

  visibilityChanged(visible) {
    if (visible) this.follow();
    else this.unfollow();
  }

  /** The app's beat (every 15 seconds while a search runs, else once a minute). */
  poll() {
    this.follow();
    const ready = this.readyCount();
    if (this.running().length && ready === this.lastReady) {
      this.render();
      return;
    }
    this.lastReady = ready;
    this.load(true);
  }

  /** The searches or the inbox were asked for again by the app. */
  changed() {
    this.render();
    this.follow();
  }

  /** How many previews all searches have made: a new one means a new card. */
  readyCount() {
    return this.app.campaigns.reduce((sum, c) => sum + (Number(c.stages && c.stages.preview_built) || 0), 0);
  }

  reachabilityChanged() {
    this.render();
  }

  running() {
    return this.app.campaigns.filter((c) => !isTerminalStatus(c.status));
  }

  /** Searches that still bring leads: one that only waits for silent websites (settling) is as good as done. */
  searching() {
    return this.running().filter((c) => !(c.settling && typeof c.settling === 'object'));
  }

  /**
   * While a search runs and the page is on the screen, its live events (one open connection, no
   * asking) move the progress line and bring each new lead. If they stop, the app's beat goes on.
   */
  async follow() {
    const first = this.visible && !document.hidden && !this.app.offline ? this.running()[0] : null;
    if (!first) {
      this.unfollow();
      return;
    }
    if (this.live && this.live.id === first.id) return;
    this.unfollow();
    const ctrl = new AbortController();
    const live = { id: first.id, ctrl };
    this.live = live;
    this.lastReady = this.readyCount();
    try {
      await this.app.api.stream(first.id, {
        signal: ctrl.signal,
        onSnapshot: (campaign) => {
          if (this.live !== live) return;
          this.app.onCampaign(campaign);
          const ready = this.readyCount();
          if (ready !== this.lastReady || isTerminalStatus(campaign.status)) {
            this.lastReady = ready;
            this.load(true);
          } else this.render();
        },
      });
    } catch {
      // closed by us, or the connection broke: the next beat opens it again
    }
    if (this.live === live) this.live = null;
  }

  unfollow() {
    if (this.live) this.live.ctrl.abort();
    this.live = null;
  }

  async started() {
    this.shown = FIRST;
    this.render();
    this.follow();
    window.scrollTo(0, 0);
    byId('td-title').focus({ preventScroll: true });
  }

  async load(quiet = false) {
    const { api } = this.app;
    if (!api) return;
    if (quiet && this.busy) return; // one at a time while leads come in quickly
    this.busy = true;
    try {
      const known = new Map(this.cards.map((c) => [c.id, c]));
      this.refused.clear();
      let cards;
      if (this.app.has('today')) {
        const d = await api.leadsToday(PAGE);
        cards = (d.items || []).filter((i) => i && i.lead && isId(i.lead.id)).map((i) => cardFrom(i.lead, {
          why: Array.isArray(i.why) ? i.why : [], byOwner: Array.isArray(i.why) && /^You looked/.test(i.why[0] || ''), message: messageOf(i.message), asked: 'message' in i && Boolean(i.lead.absence_check),
          seen: i.marks && i.marks.seen_at, called: i.marks && i.marks.called_at,
        }));
        this.total = Number(d.total) || cards.length;
        this.toCheck = Number(d.to_check) || 0;
      } else {
        // In practice mode "contacted" means a rehearsal: nothing was sent, so the business is still to be contacted.
        const state = [...READY, ...(this.app.live ? [] : ['PITCHED'])].join(',');
        const d = await api.allLeads({ state, sort: 'commercial_score', limit: PAGE });
        cards = (d && Array.isArray(d.items) ? d.items : []).filter((l) => isId(l.id)).map((l) => cardFrom(l));
        this.total = d ? Number(d.total) || 0 : 0;
      }
      // Keep what is already known about a lead that did not change.
      this.cards = cards.map((c) => {
        const old = known.get(c.id);
        if (c.asked || !old || !old.asked || old.updated !== c.updated) return c;
        return { ...c, asked: true, absence: old.absence, message: old.message, why: c.why.length ? c.why : old.why, reply: old.reply, contacted: old.contacted };
      });
      if (!this.app.has('today')) this.cards.sort((a, b) => rank(a) - rank(b) || b.score - a.score);
      this.at = Date.now();
      this.loaded = true;
      this.failed = null;
      this.keep();
    } catch (err) {
      if (err && err.isAuth) return;
      if (err && err.status === 404 && this.app.has('today')) {
        this.app.config = { ...this.app.config, features: [] };
        await this.load(quiet);
        return;
      }
      if (!quiet || !this.loaded) this.failed = err;
    } finally {
      this.busy = false;
    }
    this.render();
  }

  keep() {
    saveLast(this.app.api.base, { today: { cards: this.cards.slice(0, 15), total: this.total, toCheck: this.toCheck } });
  }

  /** Ask for the details of the cards on the screen that are not known yet, a few at a time. */
  async ask(list) {
    const todo = list.filter((c) => !c.asked && !this.asking.has(c.id) && !this.refused.has(c.id));
    if (!todo.length || this.app.offline) return;
    for (const c of todo) this.asking.add(c.id);
    const next = async () => {
      const card = todo.shift();
      if (!card) return;
      try {
        const detail = await this.app.api.lead(card.id);
        const i = this.cards.findIndex((c) => c.id === card.id);
        if (i >= 0) this.cards[i] = withDetail(this.cards[i], detail || {});
      } catch {
        this.refused.add(card.id); // the card stays with the careful wording; the next refresh asks again
      } finally {
        this.asking.delete(card.id);
      }
      await next();
    };
    await Promise.all(Array.from({ length: DETAILS_AT_ONCE }, next));
    this.keep();
    this.render();
  }

  // ----- the notes: seen, called, not interested ----------------------------------------------

  noteOf(card, notes) {
    const mine = notes[card.id] || {};
    if (mine.hidden) return 'hidden';
    if (mine.called || card.called) return 'called';
    if (mine.seen || card.seen) return 'seen';
    return '';
  }

  async mark(card, name) {
    const words = { seen: t('Moved to Seen.'), called: card.phone ? t('Moved to Called.') : t('Moved to Written.'), hidden: t('Hidden on this device.') };
    if (this.app.has('marks') && name !== 'hidden') {
      try {
        await this.app.api.markLead(card.id, name);
        card[name] = new Date().toISOString();
      } catch (err) {
        toast(err.message, 'danger');
        return;
      }
    } else setNote(card.id, name);
    this.focusNext(card);
    toast(words[name], 'ok', 7000, { label: t('Undo'), run: () => this.unmark(card) });
  }

  async unmark(card) {
    if (this.app.has('marks') && (card.seen || card.called)) {
      try {
        await this.app.api.markLead(card.id, 'none');
        card.seen = null;
        card.called = null;
      } catch (err) {
        toast(err.message, 'danger');
        return;
      }
    }
    for (const name of ['seen', 'called', 'hidden']) setNote(card.id, name, null);
    this.render();
  }

  /** After a card leaves the list the keyboard goes on with the next one. */
  focusNext(card) {
    const order = [...byId('td-list').querySelectorAll('.lead-card')].map((el) => el.dataset.lead);
    const next = order[order.indexOf(card.id) + 1] || order[order.indexOf(card.id) - 1];
    this.render();
    const target = next && this.nodes.get(next) ? this.nodes.get(next).el.querySelector('.lead-card__name') : byId('td-title');
    if (target) target.focus({ preventScroll: true });
  }

  async notInterested(card, button) {
    const { app } = this;
    const m = card.message;
    const liveCall = app.live && m && m.channel === 'call' && m.status === 'QUEUED' && !m.dry;
    const canTell = app.has('marks') || liveCall || card.state === 'REPLIED' || card.state === 'PITCHED';
    if (!canTell) {
      this.mark(card, 'hidden');
      return;
    }
    const ok = await confirmDialog({
      title: t('Never contact {name} again?', { name: card.name }),
      body: t('No search will write to them or put them on a call list again. This cannot be taken back here.'),
      confirmLabel: t('Yes, not interested'),
    });
    if (!ok) return;
    await withBusy(button, async () => {
      try {
        if (app.has('marks')) await app.api.markLead(card.id, 'not_interested');
        else if (liveCall) await app.api.callOutcome(m.id, 'not_interested');
        else await app.api.replyOutcome(card.id, 'not_interested');
        this.cards = this.cards.filter((c) => c.id !== card.id);
        this.total = Math.max(0, this.total - 1);
        this.keep();
        this.focusNext(card);
        toast(t('Done. They will not be contacted again.'), 'ok');
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  /** After a real call: what happened goes to the engine, not only to this device. */
  async callOutcome(card, outcome, button) {
    await withBusy(button, async () => {
      try {
        await this.app.api.callOutcome(card.message.id, outcome);
        this.cards = this.cards.filter((c) => c.id !== card.id);
        this.keep();
        this.focusNext(card);
        toast(outcome === 'no_answer' ? t('Noted. They come back when it is time to try again.') : t('Noted.'), 'ok');
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  /** Write the letter or the call script now, for this one business, in practice mode only. */
  async write(card, button) {
    await withBusy(button, async () => {
      try {
        await this.app.api.pitch(card.campaign, { mode: 'dry_run', lead_ids: [card.id] });
        card.asked = false;
        this.refused.delete(card.id);
        await this.ask([card]);
        const node = this.nodes.get(card.id);
        const text = node && node.el.querySelector('details');
        if (text) text.open = true;
        else toast(t('No text could be written for this one. Open it to see why.'), 'info');
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  async approve(card, button) {
    const ok = await confirmDialog({
      title: t('Send this letter to {name}?', { name: card.name }),
      body: t('It is really emailed, within your sending hours and your daily limit.'), confirmLabel: t('Yes, send it'),
    });
    if (!ok) return;
    await withBusy(button, async () => {
      try {
        await this.app.api.approve([card.message.id]);
        toast(t('Approved. It goes out within your sending hours.'), 'ok');
        this.cards = this.cards.filter((c) => c.id !== card.id);
        this.focusNext(card);
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  // ----- drawing ------------------------------------------------------------------------------

  render() {
    if (!this.visible) return;
    const notes = loadNotes();
    const now = Date.now();
    const groups = { '': [], seen: [], called: [], hidden: [] };
    for (const c of this.cards) {
      if (c.contacted || (c.message && c.message.retryAt && Date.parse(c.message.retryAt) > now)) continue;
      groups[this.noteOf(c, notes)].push(c);
    }
    const todo = groups[''];
    const left = Math.max(todo.length, this.total - (this.cards.length - todo.length));
    this.renderHead(todo.length ? left : 0);
    this.renderMode();
    this.renderRunning();
    this.renderReplies();
    this.placeSearch(todo.length > 0);

    const error = clear(byId('td-error'));
    if (this.failed && !this.app.offline) error.append(errorState(this.failed, () => this.load(), { what: t('today’s leads') }));

    const list = byId('td-list');
    if (!this.loaded) {
      if (!this.failed && !list.firstChild) list.append(skeleton('rows', 6));
      return;
    }
    const show = todo.slice(0, this.shown);
    const wanted = show.map((c) => this.node(c));
    for (const [id] of this.nodes) if (!show.some((c) => c.id === id)) this.nodes.delete(id);
    if (wanted.length !== list.children.length || wanted.some((el, i) => list.children[i] !== el)) list.replaceChildren(...wanted);

    const more = clear(byId('td-more'));
    const rest = todo.length - show.length;
    if (rest > 0) {
      more.append(h('button', { class: 'btn btn--block', type: 'button', onclick: () => this.showMore() }, tn(Math.min(MORE, rest), 'Show 1 more', 'Show {n} more')));
    } else if (left > todo.length && todo.length) {
      more.append(h('a', { class: 'btn btn--block', href: '#/leads' }, t('See all leads')));
    }
    this.renderCheck();
    this.renderDone(groups);
    this.renderLinks();
    this.ask(show);
  }

  showMore() {
    const first = this.shown;
    this.shown += MORE;
    this.render();
    const next = byId('td-list').children[first];
    if (next) next.querySelector('.lead-card__name').focus({ preventScroll: true });
  }

  renderHead(left) {
    const title = byId('td-title');
    const sub = byId('td-sub');
    const running = this.searching();
    let text;
    let help;
    if (!this.loaded && !this.failed) {
      text = t('Today');
      help = t('Getting your leads…');
    } else if (left) {
      text = tn(left, '1 business to contact', '{n} businesses to contact');
      help = this.app.live ? t('Start at the top. Call or write, then note how it went.')
        : t('Look at them, read the letters. In practice mode nothing is sent.');
    } else if (running.length) {
      text = t('Searching…');
      help = t('Leads appear here one by one. You can close this page; the search goes on.');
    } else if (this.app.campaigns.length) {
      text = t('Nothing left for today');
      help = t('Start another search: a new town or a new trade.');
    } else {
      text = t('Find your first businesses');
      help = t('Choose a trade and a town. You get businesses without a working website, each with a preview you can show them. A search takes from a few minutes to half an hour.');
    }
    if (title.textContent !== text) title.textContent = text;
    if (sub.textContent !== help) sub.textContent = help;
    this.renderWhen();
  }

  renderWhen() {
    byId('td-when').textContent = this.at ? t('Updated {when}', { when: relativeTime(new Date(this.at).toISOString()) }) : '';
  }

  /** Practice mode is always in plain sight, with the way out of it. */
  renderMode() {
    const box = byId('td-mode');
    box.hidden = this.app.live || !this.app.config.professions;
  }

  renderRunning() {
    const host = byId('td-running');
    const cards = this.running().map((c) => {
      const f = c.funnel || {};
      const all = Object.values(f).reduce((s, x) => s + (Number(x) || 0), 0);
      const open = (Number(f.discovered) || 0) + (Number(f.verifying) || 0);
      const done = all - open;
      const ready = Number(c.stages && c.stages.preview_built) || 0;
      const settling = c.settling && typeof c.settling === 'object' ? c.settling : null;
      const pct = all ? Math.round((done / all) * 100) : 0;
      const line = settling
        ? tn(settling.count, 'Ready. 1 website did not answer and is being checked again in the background.', 'Ready. {n} websites did not answer and are being checked again in the background.')
        : all ? t('{done} of {all} checked, {ready} ready', { done, all, ready }) : t('Looking for businesses…');
      return h('section', { class: 'card td-run', 'aria-label': t('Search in progress') },
        h('div', { class: 'td-run__top' }, h('p', { class: 'td-run__name' }, icon('search'), `${c.profession_label || ''} · ${c.region_label || c.region_query || ''}`),
          h('a', { class: 'btn btn--sm btn--ghost', href: `#/campaigns/${c.id}` }, t('Details'))),
        settling ? null : h('div', { class: 'td-run__bar', role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-valuenow': String(pct), 'aria-label': t('Checked') },
          h('span', { vars: { '--pct': `${pct}%` } })),
        h('p', { class: 'td-run__text', text: line }));
    });
    const sig = cards.map((c) => c.textContent).join('|');
    if (host.dataset.sig === sig) return;
    host.dataset.sig = sig;
    host.replaceChildren(...cards);
  }

  renderReplies() {
    const host = clear(byId('td-replies'));
    const items = this.app.attention && Array.isArray(this.app.attention.items) ? this.app.attention.items : [];
    // The engine's own list of today holds only businesses nobody contacted yet: answers are told here.
    const answers = this.app.has('today') ? items.filter((i) => i.kind === 'reply') : [];
    if (answers.length) {
      host.append(h('a', { class: 'td-note', href: answers.length === 1 && isId(answers[0].lead_id) ? `#/today/lead/${answers[0].lead_id}` : '#/inbox' }, icon('message'),
        h('span', { text: answers.length === 1 ? answers[0].title : tn(answers.length, '1 business answered you', '{n} businesses answered you') }), icon('chevron-right')));
    }
    const urgent = items.filter((i) => ['new_customer', 'duplicate_charge', 'campaign_failed', 'delivery_unknown', 'preview_viewed'].includes(i.kind));
    if (urgent.length) {
      host.append(h('a', { class: 'td-note td-note--urgent', href: '#/inbox' }, icon('alert'),
        h('span', { text: urgent.length === 1 ? urgent[0].title : tn(urgent.length, '1 thing needs you', '{n} things need you') }), icon('chevron-right')));
    }
  }

  /** With leads on the screen the search form waits below them; with none it is the first thing to do. */
  placeSearch(hasLeads) {
    const form = byId('td-search');
    const spot = byId(hasLeads ? 'td-search-below' : 'td-search-above');
    if (form.parentElement !== spot) spot.append(form);
    this.search.render({ first: !this.app.campaigns.length });
    form.hidden = !hasLeads && this.searching().length > 0;
  }

  node(card) {
    const known = this.nodes.get(card.id);
    const sig = JSON.stringify([card, this.app.live, this.app.has('marks'), this.asking.has(card.id)]);
    if (known && known.sig === sig) return known.el;
    const el = this.draw(card);
    if (known) {
      const open = known.el.querySelector('details[open]');
      if (open && el.querySelector('details')) el.querySelector('details').open = true;
      if (known.el.contains(document.activeElement)) requestAnimationFrame(() => el.querySelector('.lead-card__name').focus({ preventScroll: true }));
    }
    this.nodes.set(card.id, { el, sig });
    return el;
  }

  draw(card) {
    const { app } = this;
    const m = card.message;
    const replied = card.state === 'REPLIED';
    const reason = reasonFor(card);
    const phone = m && m.channel === 'call' ? m.to : card.phone;
    const dial = app.live && !(m && m.dry) ? telHref(phone) : null;
    const byMail = m ? m.channel === 'email' : !phone && Boolean(card.email);
    const open = () => app.openLead(card.id);

    const reach = [];
    if (phone) {
      reach.push(dial ? h('a', { class: 'btn btn--sm btn--primary', href: dial, 'aria-label': t('Call {name}', { name: card.name }) }, icon('phone'), prettyPhone(phone))
        : h('span', { class: 'lead-card__phone' }, icon('phone'), h('span', { class: 'sr-only', text: t('Phone') }), prettyPhone(phone), copyButton(phone, t('Copy'))));
    }
    if (card.email && (byMail || !phone)) reach.push(h('span', { class: 'lead-card__phone' }, icon('mail'), h('span', { class: 'lead-card__mail', text: card.email })));

    if (!phone && !card.email) reach.push(h('span', { class: 'muted lead-card__none', text: t('No phone or email found yet.') }));
    if (card.preview) reach.push(extLink(card.preview, t('Preview'), 'btn btn--sm lead-card__preview'));
    const facts = card.why.slice(1).filter((w) => !/^(?:Phone|E-mail|No phone)/.test(w)).join(' ');

    let text = null;
    if (replied) {
      text = h('div', { class: 'lead-card__reply' }, h('p', null, h('strong', { text: t('They answered.') }), card.reply ? ` “${card.reply}”` : ''),
        h('button', { class: 'btn btn--sm btn--primary', type: 'button', onclick: open }, t('Read and answer')));
    } else if (m && m.text) {
      const approve = app.live && m.channel === 'email' && m.status === 'QUEUED' && !m.dry;
      text = h('details', { class: 'lead-card__text' },
        h('summary', null, icon(byMail ? 'mail' : 'message'), h('span', { text: byMail ? t('Read the letter') : t('What to say') }), icon('chevron-down')),
        h('div', { class: 'lead-card__letter' }, m.subject ? h('p', { class: 'lead-card__subject', text: m.subject }) : null, h('p', { class: 'lead-card__body', text: m.text }),
          h('div', { class: 'lead-card__row' }, copyButton(m.subject ? `${m.subject}\n\n${m.text}` : m.text, byMail ? t('Copy the letter') : t('Copy the text')),
            approve ? h('button', { class: 'btn btn--sm btn--primary', type: 'button', onclick: (e) => this.approve(card, e.currentTarget) }, icon('send'), t('Send this letter')) : null)));
    } else if (card.asked && !app.live && isId(card.campaign) && card.state === 'ENRICHED' && (phone || card.email)) {
      reach.push(h('button', { class: 'btn btn--sm btn--ghost', type: 'button', onclick: (e) => this.write(card, e.currentTarget) },
        icon(byMail ? 'mail' : 'message'), byMail ? t('Write the letter now') : t('Write what to say')));
    }

    const actions = h('div', { class: 'lead-card__marks' });
    const realCall = app.live && m && m.channel === 'call' && m.status === 'QUEUED' && !m.dry;
    const usual = () => [
      h('button', { class: 'btn btn--sm', type: 'button', onclick: () => this.mark(card, 'seen') }, icon('eye'), t('Seen')),
      h('button', { class: 'btn btn--sm', type: 'button', onclick: () => (realCall ? ask() : this.mark(card, 'called')) }, icon(byMail ? 'mail' : 'phone'), byMail ? t('Written') : t('Called')),
      h('button', { class: 'btn btn--sm btn--ghost', type: 'button', onclick: (e) => this.notInterested(card, e.currentTarget) }, t('Not interested')),
    ];
    const ask = () => {
      const tell = (outcome, label, extra = '') => h('button', { class: `btn btn--sm ${extra}`, type: 'button', onclick: (e) => this.callOutcome(card, outcome, e.currentTarget) }, label);
      actions.replaceChildren(h('p', { class: 'lead-card__ask', text: t('How did the call go?') }), tell('interested', t('Interested'), 'btn--primary'), tell('no_answer', t('No answer')),
        tell('reached', t('Talked, no decision')), tell('not_interested', t('Not interested')), tell('do_not_contact', t('Never call again'), 'btn--danger-ghost'),
        h('button', { class: 'btn btn--sm btn--ghost', type: 'button', onclick: () => { actions.replaceChildren(...usual()); actions.querySelector('button').focus(); } }, t('Back')));
      actions.querySelector('button').focus();
    };
    actions.append(...usual());

    return h('li', { class: ['lead-card', 'card', replied && 'lead-card--reply'], dataset: { lead: card.id, raw: '' } },
      h('div', { class: 'lead-card__head' },
        h('h2', { class: 'lead-card__title' }, h('button', { class: 'linklike lead-card__name', type: 'button', onclick: open }, card.name || t('No name'))),
        h('p', { class: 'muted', text: [card.trade, card.place].filter(Boolean).join(' · ') })),
      h('p', { class: `lead-card__why ${reason.sure ? 'lead-card__why--sure' : 'lead-card__why--check'}` }, icon(reason.sure ? 'check-circle' : 'search'), h('span', { text: reason.text }),
        reason.sure ? null : copyButton(`${card.name} ${card.place}`, t('Copy the name'))),
      facts ? h('p', { class: 'muted lead-card__facts', text: facts }) : null,
      reach.length ? h('div', { class: 'lead-card__row' }, reach) : null,
      text, actions);
  }

  /** The quick check: a person settles in seconds what the free checks cannot (feature to_check). */
  renderCheck() {
    const host = byId('td-check');
    if (!this.app.has('to_check') || !this.toCheck) {
      host.replaceChildren();
      return;
    }
    if (host.firstChild && host.dataset.n === String(this.toCheck)) return;
    host.dataset.n = String(this.toCheck);
    const list = h('ul', { class: 'td-checks', dataset: { raw: '' } });
    const box = h('details', { class: 'card td-fold' },
      h('summary', null, icon('search'), h('span', { text: tn(this.toCheck, '1 business: does it have a website?', '{n} businesses: do they have a website?') }), icon('chevron-down')),
      h('p', { class: 'muted', text: t('Search the name, look for ten seconds, then say what you found. Each “no website” becomes a new lead with a preview.') }), list);
    box.addEventListener('toggle', () => { if (box.open && !list.firstChild) this.loadChecks(list); });
    host.replaceChildren(box);
  }

  async loadChecks(list) {
    list.replaceChildren(h('li', null, skeleton('rows', 3)));
    let data;
    try {
      data = await this.app.api.leadsToCheck(20);
    } catch (err) {
      list.replaceChildren(h('li', null, errorState(err, () => this.loadChecks(list), { what: t('this list') })));
      return;
    }
    const items = (data && Array.isArray(data.items) ? data.items : []).filter((i) => i && i.lead && isId(i.lead.id));
    list.replaceChildren(...items.map((item) => {
      const { lead } = item;
      const none = h('button', { class: 'btn btn--sm', type: 'button', disabled: true, title: t('Open the search first') }, t('No website found'));
      const row = h('li', { class: 'td-check' });
      const say = async (result, button) => {
        await withBusy(button, async () => {
          try {
            await this.app.api.siteCheck(lead.id, result);
            this.toCheck = Math.max(0, this.toCheck - 1);
            row.replaceChildren(h('p', { class: 'muted' }, `${lead.name}: `, result === 'no_website' ? t('its preview is being built now.') : t('set aside.')));
          } catch (err) {
            toast(err.message, 'danger');
          }
        });
      };
      none.addEventListener('click', () => say('no_website', none));
      const search = extLink(item.search_url, t('Search the name'), 'btn btn--sm btn--primary');
      search.addEventListener('click', () => { none.disabled = false; none.removeAttribute('title'); });
      row.append(h('p', { class: 'td-check__name' }, h('strong', { text: lead.name }), h('span', { class: 'muted', text: ` ${[lead.city, lead.region].filter(Boolean).join(', ')}` }),
          Array.isArray(item.maybe) && item.maybe.length ? h('span', { class: 'cell-sub', text: t('Perhaps theirs: {list}', { list: item.maybe.join(', ') }) }) : null),
        h('div', { class: 'lead-card__row' }, search, none, h('button', { class: 'btn btn--sm btn--ghost', type: 'button', onclick: (e) => say('has_website', e.currentTarget) }, t('It has one'))));
      return row;
    }));
  }

  renderDone(groups) {
    const host = byId('td-done');
    const parts = [['called', t('Called or written')], ['seen', t('Seen')], ['hidden', t('Hidden on this device')]].filter(([key]) => groups[key].length);
    const sig = JSON.stringify(parts.map(([key]) => [key, groups[key].map((c) => c.id)]));
    if (host.dataset.sig === sig) return;
    host.dataset.sig = sig;
    const open = new Set([...host.querySelectorAll('details[open]')].map((el) => el.dataset.key));
    host.replaceChildren(...parts.map(([key, title]) => h('details', { class: 'card td-fold', dataset: { key }, open: open.has(key) },
      h('summary', null, icon(key === 'called' ? 'phone' : key === 'seen' ? 'eye' : 'x'), h('span', { text: `${title} (${groups[key].length})` }), icon('chevron-down')),
      this.app.has('marks') ? null : h('p', { class: 'muted', text: t('Noted on this device only.') }),
      h('ul', { class: 'td-rows', dataset: { raw: '' } }, groups[key].map((c) => h('li', null,
        h('button', { class: 'linklike', type: 'button', onclick: () => this.app.openLead(c.id) }, c.name),
        h('button', { class: 'btn btn--sm btn--ghost', type: 'button', onclick: () => this.unmark(c) }, t('Put back'))))))));
  }

  renderLinks() {
    const s = this.app.setup;
    const left = s && Number(s.score) < 100 ? Math.max(1, (Number(s.total) || 0) - (Number(s.done) || 0)) : 0;
    byId('td-setup-left').textContent = left ? tn(left, '1 step left', '{n} steps left') : '';
    byId('td-when').title = this.at ? formatDateTime(new Date(this.at).toISOString()) : '';
  }
}
