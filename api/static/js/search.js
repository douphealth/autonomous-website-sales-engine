// Starting a search from one line: which trade, which town. Always in practice mode and with the same
// number of businesses as an Autopilot search; the longer form under Searches has the other choices.

import { ApiError } from './api.js';
import { byId, clear, getPref, h, setPref, toast, withBusy } from './dom.js';
import { parseBbox } from './helpers.js';
import { t } from './texts.js';

const MAX_LEADS = 60;

/** {value} or {error} for the place typed in: one line, at most 300 characters. */
export function checkPlace(text) {
  const value = String(text ?? '').replace(/\s+/g, ' ').trim();
  if (!value) return { error: t('Type a town and its state, like Austin, TX.') };
  if (value.length > 300) return { error: t('That is too long. Type one town and its state, like Austin, TX.') };
  const box = parseBbox(value);
  if (box && box.error) return { error: t('Type a town and its state, like Austin, TX.') };
  if (/^[a-z .'-]+$/i.test(value) && !/,|\b(county|state)\b/i.test(value)) return { value, hint: t('Add the state, like “{place}, TX”, so the right town is searched.', { place: value }) };
  return { value };
}

export class SearchCard {
  constructor(app, { onStarted }) {
    this.app = app;
    this.onStarted = onStarted;
    this.warned = '';
    byId('td-search').addEventListener('submit', (e) => {
      e.preventDefault();
      this.start();
    });
    byId('td-place').addEventListener('input', () => this.error(''));
  }

  render({ first }) {
    byId('td-search-title').textContent = first ? t('What are you looking for?') : t('Find more businesses');
    const select = byId('td-trade');
    const list = this.app.professions;
    if (select.dataset.n === String(list.length)) return;
    select.dataset.n = String(list.length);
    const last = this.app.campaigns[0];
    const wanted = select.value || getPref('lastTrade') || (last && last.profession) || 'plumber';
    clear(select).append(...list.map((p) => h('option', { value: p.key, text: p.label || p.key })));
    if (list.some((p) => p.key === wanted)) select.value = wanted;
    const towns = [...new Set(this.app.campaigns.map((c) => c.region_query).filter((r) => r && !/^[-\d., ]+$/.test(r)))].slice(0, 20);
    clear(byId('td-places')).append(...towns.map((r) => h('option', { value: r })));
  }

  error(message) {
    const el = byId('td-place-error');
    el.textContent = message;
    el.hidden = !message;
    if (message) byId('td-place').setAttribute('aria-invalid', 'true');
    else byId('td-place').removeAttribute('aria-invalid');
  }

  async start() {
    const input = byId('td-place');
    const place = checkPlace(input.value);
    if (place.error || (place.hint && this.warned !== place.value)) {
      this.warned = place.value || '';
      this.error(place.error || `${place.hint} ${t('Press Start again to search it as it is.')}`);
      input.focus();
      return;
    }
    const profession = byId('td-trade').value;
    await withBusy(byId('td-start'), async () => {
      try {
        const campaign = await this.app.api.createCampaign({ region: place.value, profession, dry_run: true, limits: { max_leads: MAX_LEADS } });
        this.app.upsertCampaign(campaign, true);
        setPref('lastTrade', profession);
        input.value = '';
        this.error('');
        toast(t('The search has started. Nothing is sent to anyone.'), 'ok');
        this.onStarted(campaign);
      } catch (err) {
        const detail = err instanceof ApiError && err.body ? err.body.detail : null;
        const said = Array.isArray(detail) ? detail.map((d) => d && d.msg).filter(Boolean).join(' ') : typeof detail === 'string' ? detail : '';
        if (err.status === 422) {
          this.error(said || t('This place was not understood. Type a town and its state, like Austin, TX.'));
          input.focus();
        } else this.error(err.message);
      }
    });
  }
}
