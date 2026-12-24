// Lead detail drawer: business facts, scores, preview (sandboxed iframe), QA, timeline,
// evidence, messages and conversions.

import {
  compactDetail, formatCount, formatDateTime, formatUSD, humanize, previewFrameUrl, relativeTime, safeHttpUrl, telHref,
} from './helpers.js';
import { append, byId, clear, confirmDialog, emptyState, extLink, h, icon, kvList, pill, toast, withBusy } from './dom.js';

/** [outcome, button label, button class] for POST /api/leads/{id}/reply-outcome. */
const REPLY_OUTCOMES = [
  ['handled', 'I answered them', 'btn'],
  ['won', 'They bought', 'btn btn--primary'],
  ['not_interested', 'Not interested', 'btn btn--ghost'],
  ['opted_out', 'They asked to stop', 'btn btn--danger-ghost'],
];

/** Order stages (wse.app.outreach.fulfilment) and how the dashboard names them. */
const ORDER_STAGES = [
  ['PAID', 'Paid'],
  ['OWNERSHIP_VERIFIED', 'Ownership confirmed'],
  ['FACTS_APPROVED', 'Details approved'],
  ['SITE_BUILT', 'Final site built'],
  ['DELIVERED', 'Verified live'],
  ['ACCEPTED', 'Accepted by the customer'],
  ['CANCELLED', 'Cancelled'],
];

function section(title, ...children) {
  return h('section', { class: 'ld-section' }, h('h3', { class: 'ld-section__title', text: title }), ...children);
}

function scoreMeter(label, value, help) {
  const n = Number(value);
  const has = value !== null && value !== undefined && Number.isFinite(n);
  const tone = !has ? 'none' : n >= 70 ? 'high' : n >= 40 ? 'mid' : 'low';
  return h('div', { class: `meter meter--${tone}` },
    h('div', { class: 'meter__top' }, h('span', { class: 'meter__label', text: label }),
      h('span', { class: 'meter__value' }, has ? String(Math.round(n)) : '–', h('span', { class: 'meter__max', text: '/100' }))),
    h('div', { class: 'meter__track', role: 'meter', 'aria-label': label, 'aria-valuemin': '0', 'aria-valuemax': '100',
      'aria-valuenow': has ? String(Math.round(n)) : null, 'aria-valuetext': has ? null : 'Not scored' },
    h('span', { class: 'meter__fill', vars: { '--pct': `${has ? Math.max(0, Math.min(100, n)) : 0}%` } })),
    h('p', { class: 'help', text: help }));
}

/** Render a QA summary of unknown shape as readable text, never as markup. */
function qaSummary(summary) {
  if (summary === null || summary === undefined || summary === '') return h('p', { class: 'muted', text: 'No QA summary.' });
  if (typeof summary !== 'object') return h('p', { text: String(summary) });
  const rows = [];
  const lists = [];
  for (const [key, value] of Object.entries(summary)) {
    if (value === null || value === undefined || value === '') continue;
    if (Array.isArray(value)) {
      if (value.length) lists.push([key, value]);
      else rows.push([humanize(key), 'none']);
    } else if (value && typeof value === 'object') rows.push([humanize(key), compactDetail(value)]);
    else if (typeof value === 'boolean') rows.push([humanize(key), value ? 'yes' : 'no']);
    else rows.push([humanize(key), String(value)]);
  }
  return h('div', { class: 'qa' }, kvList(rows, 'kv kv--compact'),
    lists.map(([key, values]) => h('div', { class: 'qa__list' }, h('p', { class: 'qa__title', text: humanize(key) }),
      h('ul', { class: 'bullets' }, values.slice(0, 30).map((v) => h('li', {
        text: typeof v === 'object' && v !== null ? compactDetail(v) : String(v),
      }))))));
}

/** How a "no website" verdict was reached (GET /api/leads/{id} absence_check). Free checks are a review priority. */
const ABSENCE_PILL = {
  web_search: { class: 'pill', text: 'No site: confirmed by web search',
    title: 'A completed web search found no website and every candidate site was ruled out.' },
  free_checks_only: { class: 'pill pill--warn', text: 'No site: free checks only, review first',
    title: 'Only the free checks (web index, guessed domains) found nothing. That is not proof of no website: check before you pitch. The pitch wording stays neutral.' },
};

export class LeadDialog {
  constructor(app) {
    this.app = app;
    this.dialog = byId('lead-dialog');
    this.leadId = null;
    this.ctrl = null;
    this.opener = null;
    this.onClose = null;
    byId('ld-close').addEventListener('click', () => this.dialog.close());
    this.observer = null;
    this.dialog.addEventListener('close', () => {
      if (this.ctrl) this.ctrl.abort();
      if (this.observer) this.observer.disconnect();
      this.observer = null;
      clear(byId('ld-body'));
      const id = this.leadId;
      this.leadId = null;
      if (this.opener && document.contains(this.opener)) this.opener.focus();
      this.opener = null;
      if (id && this.onClose) this.onClose(id);
    });
    this.dialog.addEventListener('click', (e) => {
      if (e.target === this.dialog) this.dialog.close();
    });
  }

  get api() {
    return this.app.api;
  }

  get isOpen() {
    return this.dialog.open;
  }

  async open(leadId, { onClose } = {}) {
    if (this.leadId === leadId && this.dialog.open) return;
    this.onClose = onClose || null;
    if (!this.dialog.open) {
      this.opener = document.activeElement;
      this.dialog.showModal();
    }
    this.leadId = leadId;
    byId('ld-title').textContent = 'Loading lead…';
    byId('ld-sub').textContent = '';
    clear(byId('ld-pills'));
    clear(byId('ld-body')).append(h('div', { class: 'skeleton' }, h('span'), h('span'), h('span')));
    await this.load();
  }

  close() {
    if (this.dialog.open) this.dialog.close();
  }

  async load() {
    const leadId = this.leadId;
    if (this.ctrl) this.ctrl.abort();
    const ctrl = new AbortController();
    this.ctrl = ctrl;
    try {
      const data = await this.api.lead(leadId, ctrl.signal);
      if (ctrl.signal.aborted || this.leadId !== leadId) return;
      this.render(data || {});
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      byId('ld-title').textContent = 'Lead unavailable';
      clear(byId('ld-body')).append(h('div', { class: 'alert alert--danger', role: 'alert' }, icon('alert'),
        h('p', { text: err.message || 'Could not load this lead.' })));
    }
  }

  render(data) {
    const lead = data.lead || {};
    byId('ld-title').textContent = lead.name || 'Lead';
    byId('ld-sub').textContent = [lead.city, lead.region].filter(Boolean).join(', ');
    // How "no website" was reached says more than the bare status and its reason, which would repeat it.
    const told = lead.website_status === 'NO_SITE' && Boolean(ABSENCE_PILL[data.absence_check]);
    append(clear(byId('ld-pills')), pill(lead.state), told ? null : pill(lead.website_status),
      lead.reason_code && !(told && ['NO_WEBSITE_EVIDENCE', 'QUEUED'].includes(lead.reason_code)) ? h('span', { class: 'pill pill--outline', title: lead.reason_code, text: humanize(lead.reason_code) }) : null,
      ABSENCE_PILL[data.absence_check] ? h('span', ABSENCE_PILL[data.absence_check]) : null);

    const previews = Array.isArray(data.previews) ? data.previews : [];
    const main = h('div', { class: 'ld-main' },
      this.factsSection(lead),
      this.websiteSection(lead.website_audit),
      section('Scores', h('div', { class: 'meters' },
        scoreMeter('Confidence', lead.confidence_score, lead.website_status === 'POOR_SITE'
          ? 'How sure the verifier is that the outdated site is this business\'s own.'
          : 'How sure the verifier is that the business has no working website.'),
        scoreMeter('Commercial score', lead.commercial_score, 'Trade value, reviews and reachable contacts.'))),
      this.timelineSection(Array.isArray(data.transitions) ? data.transitions : []),
      this.evidenceSection(Array.isArray(data.evidence) ? data.evidence : []));
    const side = h('div', { class: 'ld-side' },
      this.previewSection(lead, previews),
      this.sameBusinessSection(Array.isArray(data.same_business) ? data.same_business : []),
      this.messagesSection(Array.isArray(data.messages) ? data.messages : []),
      this.conversionsSection(Array.isArray(data.conversions) ? data.conversions : [], lead));
    // On a phone the preview and the letters come first, the facts below them.
    clear(byId('ld-body')).append(h('div', { class: 'ld-grid' }, side, main));
  }

  /** An outdated site's address, score and the problems the pitch can cite (POOR_SITE leads only). */
  websiteSection(audit) {
    if (!audit || typeof audit !== 'object') return null;
    const issues = (Array.isArray(audit.issues) ? audit.issues : []).filter((i) => i && i.description);
    const url = safeHttpUrl(audit.url);
    return section('Their current website', kvList([
      ['Address', url ? extLink(url, url) : (audit.url || null)],
      ['Quality score', Number.isFinite(Number(audit.score)) && audit.score !== null ? `${audit.score} / 100` : null],
      ['Checked', audit.checked_at ? `${formatDateTime(audit.checked_at)} (${relativeTime(audit.checked_at)})` : null],
    ]), issues.length
      ? h('ul', { class: 'issue-list' }, issues.map((i) => h('li', { title: i.evidence || null },
        h('span', { class: `pill pill--${i.severity === 'critical' ? 'danger' : 'warn'}`, text: humanize(i.severity) }), ' ',
        i.description)))
      : emptyState('No problems recorded.'));
  }

  factsSection(lead) {
    const address = [lead.street, [lead.city, [lead.region, lead.postcode].filter(Boolean).join(' ')].filter(Boolean).join(', '),
      lead.country].filter(Boolean).join(', ');
    const phone = lead.phone ? (telHref(lead.phone)
      ? h('a', { class: 'link', href: telHref(lead.phone) }, icon('phone', 'icon--inline'), lead.phone) : lead.phone) : null;
    const socials = (Array.isArray(lead.socials) ? lead.socials : []).filter((s) => typeof s === 'string');
    const sources = Array.isArray(lead.sources) ? lead.sources : [];
    const coords = Number.isFinite(Number(lead.lat)) && Number.isFinite(Number(lead.lon)) && lead.lat !== null && lead.lon !== null
      ? `${Number(lead.lat).toFixed(5)}, ${Number(lead.lon).toFixed(5)}` : null;
    return section('Business', kvList([
      ['Address', address || null],
      ['Phone', phone],
      ['Email', lead.email || null],
      ['Listed website', lead.listed_website ? extLink(lead.listed_website, lead.listed_website) : 'None listed'],
      ['Socials', socials.length ? h('ul', { class: 'inline-list' }, socials.map((s) => h('li', null, extLink(s, s)))) : null],
      ['Operating status', lead.operating_status ? humanize(lead.operating_status) : null],
      ['Sources', sources.length ? h('span', { class: 'chips chips--plain' }, sources.map((s) => h('span', { class: 'chip', text: humanize(s) }))) : null],
      ['Coordinates', coords],
      ['Updated', lead.updated_at ? `${formatDateTime(lead.updated_at)} (${relativeTime(lead.updated_at)})` : null],
    ]));
  }

  previewSection(lead, previews) {
    const sorted = [...previews].sort((a, b) => Number(b.version) - Number(a.version));
    const rebuild = h('button', { class: 'btn btn--sm', type: 'button', onclick: (e) => this.rebuild(lead, e.currentTarget) },
      icon('refresh'), 'Rebuild preview');
    if (!sorted.length) {
      return section('Preview', emptyState('No preview yet.',
        'Previews are built for verified leads that have no website.'), h('div', { class: 'ld-actions' }, rebuild));
    }
    const frameHost = h('div', { class: 'preview-frame' });
    const stage = h('div', { class: 'preview-stage' }, frameHost);
    const details = h('div', { class: 'preview-details' });
    const device = h('div', { class: 'segmented segmented--sm', role: 'group', 'aria-label': 'Preview width' });
    // The page renders at a real desktop (1280 px) or phone (390 px) width and is scaled to fit.
    const fit = () => {
      const width = stage.clientWidth;
      if (!width) return;
      const mobile = frameHost.classList.contains('preview-frame--mobile');
      const scale = mobile ? Math.min(1, width / 390) : width / 1280;
      frameHost.style.setProperty('--scale', scale.toFixed(4));
    };
    if (this.observer) this.observer.disconnect();
    if (typeof ResizeObserver === 'function') {
      this.observer = new ResizeObserver(fit);
      this.observer.observe(stage);
    }
    const setDevice = (mobile) => {
      frameHost.classList.toggle('preview-frame--mobile', mobile);
      for (const b of device.querySelectorAll('button')) b.setAttribute('aria-pressed', String(b.dataset.mobile === String(mobile)));
      fit();
    };
    device.append(
      h('button', { class: 'segmented__btn', type: 'button', dataset: { mobile: 'false' }, 'aria-pressed': 'true', onclick: () => setDevice(false) }, 'Desktop'),
      h('button', { class: 'segmented__btn', type: 'button', dataset: { mobile: 'true' }, 'aria-pressed': 'false', onclick: () => setDevice(true) }, 'Mobile'));

    const pageHref = globalThis.location ? globalThis.location.href : undefined;
    // The newest QA-passed version: the only one the API serves at /preview/<slug>/.
    const served = sorted.find((p) => p.qa_passed);
    const show = (preview) => {
      // The public address (what a pitch links to) opens in a new tab; the frame shows the API's own
      // copy, which the API lets this UI frame (see previewFrameUrl in helpers.js).
      const url = safeHttpUrl(preview.url || '', this.app.api.base || pageHref);
      const frameUrl = url && preview.qa_passed ? previewFrameUrl(this.app.api.base, lead.slug, pageHref) : null;
      clear(frameHost);
      if (frameUrl) {
        // Sandboxed without allow-scripts: the page cannot run code, submit forms, open popups or
        // navigate this window. allow-same-origin only lets it keep its real origin (some browsers
        // and blockers refuse to load opaque-origin frames); with scripts off that grants nothing.
        frameHost.append(h('iframe', {
          src: frameUrl,
          sandbox: 'allow-same-origin',
          referrerpolicy: 'no-referrer',
          loading: 'lazy',
          title: `Preview website for ${lead.name || 'this business'}`,
        }));
      } else {
        frameHost.append(emptyState(
          preview.qa_passed === false ? 'This version did not pass QA.' : 'This version has no preview address.',
          preview.qa_passed === false ? 'It is not shown or published. Rebuild the preview to try again.' : ''));
      }
      const older = frameUrl && served && preview !== served;
      const shots = [['Desktop screenshot', preview.screenshot_desktop_url], ['Mobile screenshot', preview.screenshot_mobile_url]]
        .map(([label, value]) => [label, safeHttpUrl(value || '', this.app.api.base || pageHref)])
        .filter(([, value]) => value);
      append(clear(details),
        h('div', { class: 'preview-links' },
          url ? extLink(url, 'Open preview in a new tab', 'btn btn--sm') : null, rebuild),
        frameUrl ? h('p', { class: 'help', text: older
          ? `Only the newest version that passed QA is served, so the frame shows v${served.version}.`
          : 'Shown from this API without scripts. The new-tab link opens the address that pitches use.' }) : null,
        kvList([
          ['Version', `v${preview.version}${sorted.length > 1 ? ` of ${sorted.length}` : ''}`],
          ['Template', preview.template ? humanize(preview.template) : null],
          ['Text', preview.copy_source === 'template' ? 'Standard text' : preview.copy_source ? humanize(preview.copy_source) : null],
          ['QA', preview.qa_passed ? pill('qa', 'Passed', 'ok') : pill('qa', 'Failed', 'danger')],
          ['Built', preview.created_at ? formatDateTime(preview.created_at) : null],
        ], 'kv kv--compact'),
        shots.length ? h('div', { class: 'shots' }, shots.map(([label, value]) => h('a', {
          class: 'shot', href: value, target: '_blank', rel: 'noopener noreferrer', referrerpolicy: 'no-referrer',
        }, h('img', { src: value, alt: label, loading: 'lazy', referrerpolicy: 'no-referrer' }), h('span', { text: label })))) : null,
        h('details', { class: 'qa-details', open: preview.qa_passed === false },
          h('summary', { text: 'QA summary' }), qaSummary(preview.qa_summary)));
    };

    const controls = h('div', { class: 'preview-controls' }, device);
    if (sorted.length > 1) {
      const select = h('select', { class: 'select--sm', 'aria-label': 'Preview version' },
        sorted.map((p, i) => h('option', { value: String(i), text: `v${p.version}${p.qa_passed ? '' : ' (QA failed)'}` })));
      select.addEventListener('change', () => show(sorted[Number(select.value)]));
      controls.append(select);
    }
    const initial = sorted.find((p) => p.qa_passed) || sorted[0];
    show(initial);
    requestAnimationFrame(fit);
    return section('Preview', controls, stage, details);
  }

  /** The same business found by other campaigns (business registry): an opt-out or contact there covers this lead. */
  sameBusinessSection(others) {
    if (!others.length) return null;
    return section('Same business in other campaigns',
      h('p', { class: 'muted', text: 'An opt-out or a message there also covers this lead.' }),
      h('ul', { class: 'mini-log' }, others.filter((o) => o && o.lead_id).map((o) => h('li', { class: 'mini-log__item' },
        h('button', { class: 'linklike', type: 'button', onclick: () => this.open(o.lead_id, { onClose: this.onClose }) },
          o.campaign_name || 'Another campaign'), ' ', pill(o.state),
        o.reason_code ? h('span', { class: 'muted', title: o.reason_code, text: ` ${humanize(o.reason_code)}` }) : null))));
  }

  timelineSection(transitions) {
    if (!transitions.length) return section('History', h('p', { class: 'muted', text: 'Nothing has happened to this business yet.' }));
    const list = h('ol', { class: 'timeline' });
    for (const t of transitions) {
      const detail = compactDetail(t.detail);
      list.append(h('li', { class: 'timeline__item' },
        h('span', { class: `timeline__dot dot--${String(t.to_state || '').toLowerCase()}`, 'aria-hidden': 'true' }),
        h('div', { class: 'timeline__body' },
          h('p', { class: 'timeline__move' }, t.from_state ? pill(t.from_state) : h('span', { class: 'muted', text: 'New' }),
            h('span', { class: 'timeline__arrow', 'aria-label': 'to', text: '→' }), pill(t.to_state)),
          h('p', { class: 'timeline__reason' },
            t.reason_code ? h('strong', { title: t.reason_code, text: humanize(t.reason_code) }) : null,
            h('time', { class: 'muted', datetime: t.at || null, text: t.reason_code ? ` · ${formatDateTime(t.at)}` : formatDateTime(t.at) })),
          detail ? h('p', { class: 'timeline__detail', text: detail }) : null)));
    }
    return section('History', list);
  }

  evidenceSection(evidence) {
    if (!evidence.length) return section('Evidence', h('p', { class: 'muted', text: 'No verification evidence recorded yet.' }));
    const list = h('ul', { class: 'evidence' });
    const totalCost = evidence.reduce((sum, e) => sum + (Number(e.cost_usd) || 0), 0);
    for (const e of evidence) {
      const detail = e.detail && typeof e.detail === 'object' && Object.keys(e.detail).length
        ? h('details', null, h('summary', { text: 'Details' }), h('pre', { class: 'code', text: JSON.stringify(e.detail, null, 2) })) : null;
      list.append(h('li', { class: 'evidence__item' },
        h('div', { class: 'evidence__head' },
          h('span', { class: 'evidence__kind', text: humanize(e.kind) }),
          h('span', { class: 'pill pill--outline', text: humanize(e.outcome), title: e.outcome || null }),
          h('span', { class: 'muted evidence__source', text: humanize(e.source) })),
        e.subject ? h('p', { class: 'evidence__subject', text: e.subject }) : null,
        h('p', { class: 'evidence__meta muted' },
          [e.latency_ms !== null && e.latency_ms !== undefined ? `${formatCount(e.latency_ms)} ms` : null,
            Number(e.cost_usd) ? formatUSD(e.cost_usd) : null, formatDateTime(e.created_at)].filter(Boolean).join(' · ')),
        detail));
    }
    return section(`Evidence (${formatCount(evidence.length)})`,
      totalCost ? h('p', { class: 'help', text: `Verification spend for this lead: ${formatUSD(totalCost)}` }) : null, list);
  }

  messagesSection(messages) {
    if (!messages.length) return section('Messages', h('p', { class: 'muted', text: 'No outreach for this lead yet.' }));
    const list = h('ul', { class: 'mini-log' });
    for (const m of messages) {
      list.append(h('li', { class: 'mini-log__item' },
        h('div', { class: 'mini-log__head' }, h('strong', { text: humanize(m.channel) }), pill(m.status),
          m.dry_run ? h('span', { class: 'pill pill--neutral', text: 'Dry run' }) : null,
          h('span', { class: 'muted', text: formatDateTime(m.sent_at || m.created_at) })),
        h('p', { class: 'mini-log__to' }, h('span', { class: 'muted', text: 'To ' }), m.to_address || '–'),
        m.subject ? h('p', { class: 'mini-log__subject', text: m.subject }) : null,
        h('details', null, h('summary', { text: m.channel === 'call' ? 'Call script' : 'Message text' }),
          h('pre', { class: 'prose-pre', text: m.body || '' })),
        m.error ? h('p', { class: 'message__error' }, icon('alert'), m.error) : null));
    }
    return section(`Messages (${formatCount(messages.length)})`, list);
  }

  conversionsSection(conversions, lead) {
    const minutes = h('input', { class: 'input', type: 'number', min: '1', max: '240', step: '1',
      inputmode: 'numeric', 'aria-label': 'Minutes you spent on this business', placeholder: 'Minutes spent' });
    const save = h('button', { class: 'btn btn--sm', type: 'submit' }, 'Log my time');
    const logTime = h('form', { class: 'input-group', onsubmit: (e) => { e.preventDefault(); this.logTime(lead, minutes, save); } },
      minutes, save);
    const optOut = h('div', null, logTime, lead.state === 'DISQUALIFIED' && lead.reason_code === 'OPTED_OUT' ? null
      : h('div', { class: 'ld-actions' }, h('button', { class: 'btn btn--sm btn--danger-ghost', type: 'button',
        onclick: (e) => this.optOut(lead, e.currentTarget) }, 'Do not contact this business')));
    if (!conversions.length) {
      return section('Conversions', h('p', { class: 'muted', text: 'No replies, intents or payments yet.' }), optOut);
    }
    const paid = conversions.some((c) => c.kind === 'PAYMENT');
    // A reply waits in the inbox until the owner says what came of it.
    const replied = lead.state === 'REPLIED' ? h('div', { class: 'alert alert--info' }, icon('mail'),
      h('div', null, h('p', { class: 'alert__title', text: 'They replied: what happened next?' }),
        h('p', { text: lead.email ? `Answer them from your own email (${lead.email}), then record the outcome here so it leaves your inbox.`
          : 'Answer them, then record the outcome here so it leaves your inbox.' }),
        h('div', { class: 'ld-actions' }, REPLY_OUTCOMES.map(([outcome, label, cls]) => h('button', {
          class: `${cls} btn--sm`, type: 'button', onclick: (e) => this.recordReply(lead, outcome, label, e.currentTarget),
        }, label))))) : null;
    const deliver = paid ? this.orderPanel(lead) : null;
    return section('Conversions', deliver, replied, h('ul', { class: 'mini-log' }, conversions.map((c) => h('li', { class: 'mini-log__item' },
      h('div', { class: 'mini-log__head' }, h('strong', { text: humanize(c.kind) }),
        c.intent ? pill(c.intent, humanize(c.intent), 'info') : null,
        h('span', { class: 'muted', text: `${humanize(c.source)} · ${formatDateTime(c.created_at)}` })),
      typeof c.text === 'string' && c.text.trim()
        ? h('blockquote', { class: 'prose-pre', text: c.text.trim().slice(0, 2000) }) : null))), optOut);
  }

  async recordReply(lead, outcome, label, button) {
    if (outcome === 'opted_out' || outcome === 'not_interested') {
      const ok = await confirmDialog({
        title: `Record “${label}”?`,
        body: outcome === 'opted_out'
          ? `${lead.name || 'This business'} is added to your do-not-contact list and never contacted again.`
          : `${lead.name || 'This business'} is not pitched again.`,
        confirmLabel: label,
        tone: 'danger',
      });
      if (!ok) return;
    }
    await withBusy(button, async () => {
      try {
        await this.api.replyOutcome(lead.id, outcome);
        toast(`Recorded: ${label}.`, 'ok');
        this.app.refreshAttention();
        this.load();
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  /** Minutes the owner spent on this business: the pilot report's owner-time cost per positive reply. */
  async logTime(lead, input, button) {
    const value = Number(input.value);
    if (!Number.isInteger(value) || value < 1 || value > 240) {
      toast('Enter whole minutes from 1 to 240.', 'danger');
      return;
    }
    await withBusy(button, async () => {
      try {
        await this.api.ownerTime(lead.id, value);
        toast(`Logged ${value} minute${value === 1 ? '' : 's'}.`, 'ok');
        this.load();
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  async optOut(lead, button) {
    const ok = await confirmDialog({
      title: 'Never contact this business again?',
      body: `Use this when ${lead.name || 'they'} asked you to stop (by email, phone or in person). Their email address and phone number are added to your do-not-contact list, and any queued messages are cancelled. This cannot be undone from the dashboard.`,
      confirmLabel: 'Do not contact',
      tone: 'danger',
    });
    if (!ok) return;
    await withBusy(button, async () => {
      try {
        await this.api.optOut(lead.id);
        toast('Added to your do-not-contact list.', 'ok');
        this.app.refreshAttention();
        this.load();
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  /** The paying customer's order: each step with its evidence, then the next step's form. */
  orderPanel(lead) {
    const box = h('div', { class: 'alert alert--ok' }, icon('package'),
      h('div', null, h('p', { class: 'alert__title', text: 'This business paid: deliver their website' }),
        h('p', { class: 'muted', text: 'Loading their order…' })));
    this.api.order(lead.id).then((order) => {
      if (this.leadId === lead.id) box.replaceWith(this.renderOrder(lead, order));
    }).catch((err) => {
      clear(box.lastChild);
      append(box.lastChild, h('p', { class: 'alert__title', text: 'This business paid: deliver their website' }),
        h('p', { text: err.message }));
    });
    return box;
  }

  renderOrder(lead, order) {
    const done = ORDER_STAGES.filter(([stage]) => order.steps && order.steps[stage]);
    const log = h('ol', { class: 'mini-log' }, done.map(([stage, label]) => {
      const step = order.steps[stage];
      const ev = step.evidence || {};
      const detail = [ev.method ? (order.ownership_methods || {})[ev.method] || ev.method : null, ev.reference, ev.note,
        ev.url ? `Found live at ${ev.url}` : null, ev.reason].filter(Boolean).join(' · ');
      return h('li', { class: 'mini-log__item' }, h('div', { class: 'mini-log__head' }, h('strong', { text: label }),
        h('span', { class: 'muted', text: `${humanize(step.by || '')} · ${formatDateTime(step.at)}` })),
        detail ? h('p', { text: detail }) : null);
    }));
    const title = order.stage === 'CANCELLED' ? 'Order cancelled'
      : order.stage === 'ACCEPTED' ? 'Website delivered and accepted' : 'This business paid: deliver their website';
    const tone = order.stage === 'CANCELLED' ? 'alert--warning' : 'alert--ok';
    const download = order.has_final_site ? h('button', { class: 'btn btn--sm btn--ghost', type: 'button',
      onclick: (e) => this.downloadSite(lead, order, e.currentTarget) }, icon('package'), 'Download site files') : null;
    return h('div', { class: `alert ${tone}` }, icon('package'),
      h('div', null, h('p', { class: 'alert__title', text: title }), log, this.orderNext(lead, order),
        download ? h('div', { class: 'ld-actions' }, download) : null));
  }

  orderNext(lead, order) {
    const next = order.next;
    if (!next) return null;
    const id = `order-${lead.id}`;
    const note = h('textarea', { id: `${id}-note`, class: 'input', rows: '2', maxlength: '2000',
      placeholder: 'What you checked, in a sentence' });
    const field = (label, control) => h('p', null, h('label', { for: control.id, text: label }), control);
    const submit = (label, run) => h('div', { class: 'ld-actions' }, h('button', { class: 'btn btn--sm btn--primary', type: 'button',
      onclick: (e) => this.orderAction(lead, e.currentTarget, run) }, label));
    if (next === 'OWNERSHIP_VERIFIED') {
      const method = h('select', { id: `${id}-method` }, h('option', { value: '', text: 'Choose how you confirmed it' }),
        Object.entries(order.ownership_methods || {}).map(([value, text]) => h('option', { value, text })));
      return h('div', null, h('p', { text: 'Anyone with the preview link can pay. Before you build anything, confirm the payer runs this business.' }),
        field('How you confirmed it', method), field('Note', note),
        submit('Record ownership check', () => this.api.orderStep(lead.id, { stage: next, method: method.value, note: note.value })));
    }
    if (next === 'FACTS_APPROVED' || next === 'ACCEPTED') {
      const reference = h('input', { id: `${id}-ref`, class: 'input', type: 'text', maxlength: '300',
        placeholder: 'For example: their reply of 12 Dec, subject “Re: your website”' });
      const intro = next === 'FACTS_APPROVED'
        ? 'Ask them to confirm the name, phone, address, hours and services the site shows. Record their answer here.'
        : 'Ask them to confirm they accept the live website. Record their answer here.';
      return h('div', null, h('p', { text: intro }), field('Their message', reference), field('Note', note),
        submit(next === 'FACTS_APPROVED' ? 'Record approved details' : 'Record acceptance',
          () => this.api.orderStep(lead.id, { stage: next, reference: reference.value, note: note.value })));
    }
    if (next === 'SITE_BUILT') {
      return h('div', null, h('p', { text: 'Build their own site: the preview without the “unofficial” notice, claim button or removal link, checked before you can download it.' }),
        submit('Build final site', () => this.api.orderFinalSite(lead.id)));
    }
    const url = h('input', { id: `${id}-url`, class: 'input', type: 'url', maxlength: '2048', placeholder: 'Their web address, starting with https' });
    return h('div', null, h('p', { text: 'Install the downloaded files on their domain. The engine then loads the address over HTTPS and looks for this order’s site there; only that counts as delivered.' }),
      field('Their live address', url), submit('Check live site', () => this.api.orderVerifyDelivery(lead.id, url.value.trim())));
  }

  async orderAction(lead, button, run) {
    await withBusy(button, async () => {
      try {
        await run();
        toast('Saved.', 'ok');
        this.app.refreshAttention();
        this.load();
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  async downloadSite(lead, order, button) {
    await withBusy(button, async () => {
      try {
        const blob = await this.api.orderPackage(lead.id);
        const link = h('a', { download: `website-${order.id.slice(0, 8)}.zip` });
        link.href = URL.createObjectURL(blob);
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 10000);
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }

  async rebuild(lead, button) {
    await withBusy(button, async () => {
      try {
        const r = await this.api.rebuildPreview(lead.id);
        toast(r && r.queued ? 'Preview rebuild queued. This view refreshes in a few seconds.' : 'The preview was not queued for a rebuild.',
          r && r.queued ? 'ok' : 'info');
        if (r && r.queued) {
          setTimeout(() => {
            if (this.leadId === lead.id) this.load();
          }, 5000);
        }
      } catch (err) {
        toast(err.message, 'danger');
      }
    });
  }
}
