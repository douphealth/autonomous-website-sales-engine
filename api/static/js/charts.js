// Hand-built SVG charts: the daily activity bar chart (with tooltips, keyboard navigation and a
// data table alternative), sparklines, the funnel and bar lists. Geometry comes from scale.js.

import { announce, h, svg } from './dom.js';
import { formatCount, percent } from './helpers.js';
import { areaPath, barLayout, funnelWidths, linePath, slotAt, sparkPoints } from './scale.js';

const VB_W = 720;
const VB_H = 240;
const M = { top: 14, right: 8, bottom: 28, left: 44 };

/** "Nov 30" for a "YYYY-MM-DD" day (read as a calendar date, not shifted by time zone). */
export function dayLabel(day, opts = { month: 'short', day: 'numeric' }) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(day || ''));
  if (!m) return String(day || '');
  const date = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return date.toLocaleDateString(undefined, opts);
}

/**
 * Bar chart of one series over days. rows: [{date, ...}] oldest first; key: the field to plot;
 * format(value) -> text; scaleDown: divide values before plotting (cents -> dollars).
 */
export function activityChart(rows, { key, label, format = formatCount, scaleDown = 1, integer = true }) {
  const list = Array.isArray(rows) ? rows : [];
  const raw = list.map((r) => {
    const n = Number(r && r[key]);
    return Number.isFinite(n) ? n : 0;
  });
  const values = raw.map((v) => v / scaleDown);
  const plotW = VB_W - M.left - M.right;
  const plotH = VB_H - M.top - M.bottom;
  const { bars, axis, slot, y } = barLayout(values, { width: plotW, height: plotH, left: M.left, top: M.top, integer });
  const total = raw.reduce((a, b) => a + b, 0);
  const best = raw.reduce((bi, v, i) => (v > raw[bi] ? i : bi), 0);

  const grid = axis.ticks.map((t) => svg('g', null,
    svg('line', { class: 'chart__grid', x1: M.left, x2: VB_W - M.right, y1: y(t), y2: y(t) }),
    svg('text', { class: 'chart__axis', x: M.left - 8, y: y(t) + 4, 'text-anchor': 'end', text: compactAxis(t) })));
  const every = list.length > 60 ? 14 : list.length > 20 ? 7 : list.length > 10 ? 2 : 1;
  const xLabels = list.map((r, i) => ((list.length - 1 - i) % every === 0
    ? svg('text', { class: 'chart__axis', x: M.left + i * slot + slot / 2, y: VB_H - 8, 'text-anchor': 'middle', text: dayLabel(r.date) })
    : null));
  const barEls = bars.map((b) => svg('rect', {
    class: ['chart__bar', b.value <= 0 && 'chart__bar--zero'], x: b.x.toFixed(2), y: (b.value > 0 ? b.y : M.top + plotH - 2).toFixed(2),
    width: b.w.toFixed(2), height: (b.value > 0 ? Math.max(2, b.h) : 2).toFixed(2), rx: Math.min(4, b.w / 3).toFixed(2),
  }));
  const chartSvg = svg('svg', { viewBox: `0 0 ${VB_W} ${VB_H}`, 'aria-hidden': 'true', focusable: 'false' },
    grid, barEls, xLabels);

  const summary = list.length
    ? `${label}: ${format(total)} in ${formatCount(list.length)} days${total ? `, most on ${dayLabel(list[best].date)} (${format(raw[best])})` : ''}.`
    : `${label}: no data yet.`;
  const tip = h('div', { class: 'chart__tip', hidden: true });
  const chart = h('div', {
    class: 'chart', tabindex: '0', role: 'img', 'aria-label': `${summary} Use the left and right arrow keys to read each day.`,
  }, chartSvg, tip);

  let active = -1;
  const show = (i, speak) => {
    if (i < 0 || i >= bars.length) {
      active = -1;
      tip.hidden = true;
      chart.classList.remove('has-active');
      barEls.forEach((el) => el.classList.remove('is-active'));
      return;
    }
    active = i;
    barEls.forEach((el, j) => el.classList.toggle('is-active', j === i));
    chart.classList.add('has-active');
    const b = bars[i];
    const text = `${dayLabel(list[i].date, { weekday: 'short', month: 'short', day: 'numeric' })}`;
    tip.replaceChildren(h('strong', { text: format(raw[i]) }), text);
    tip.hidden = false;
    const rect = chartSvg.getBoundingClientRect();
    const sx = rect.width / VB_W;
    const sy = rect.height / VB_H;
    const x = (b.x + b.w / 2) * sx;
    const top = (b.value > 0 ? b.y : M.top + plotH) * sy - 8;
    const half = 60;
    chart.style.setProperty('--tx', `${Math.max(half, Math.min(rect.width - half, x)).toFixed(1)}px`);
    chart.style.setProperty('--ty', `${Math.max(28, top).toFixed(1)}px`);
    if (speak) announce(`${text}: ${format(raw[i])} ${label.toLowerCase()}`, true);
  };
  chartSvg.addEventListener('pointermove', (e) => {
    const rect = chartSvg.getBoundingClientRect();
    if (!rect.width) return;
    const x = ((e.clientX - rect.left) / rect.width) * VB_W;
    const i = slotAt(x, { left: M.left, slot, count: bars.length });
    if (i !== active) show(i, false);
  });
  chartSvg.addEventListener('pointerleave', () => show(-1));
  chart.addEventListener('blur', () => show(-1));
  chart.addEventListener('keydown', (e) => {
    let next = null;
    if (e.key === 'ArrowRight') next = active < 0 ? bars.length - 1 : Math.min(bars.length - 1, active + 1);
    else if (e.key === 'ArrowLeft') next = active < 0 ? bars.length - 1 : Math.max(0, active - 1);
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = bars.length - 1;
    else if (e.key === 'Escape') next = -1;
    if (next === null) return;
    e.preventDefault();
    show(next, next >= 0);
  });

  const table = h('table', { class: 'mini-table' },
    h('caption', { class: 'sr-only', text: `${label} per day` }),
    h('thead', null, h('tr', null, h('th', { scope: 'col', text: 'Day' }), h('th', { scope: 'col', class: 'num', text: label }))),
    h('tbody', null, [...list].reverse().map((r, i) => h('tr', null,
      h('th', { scope: 'row', text: dayLabel(r.date, { weekday: 'short', month: 'short', day: 'numeric' }) }),
      h('td', { class: 'num', text: format(raw[list.length - 1 - i]) })))));
  return h('div', null, chart, h('p', { class: 'chart__summary', 'aria-hidden': 'true', text: summary }),
    h('details', { class: 'chart__table' }, h('summary', { text: 'Show the numbers as a table' }), h('div', { class: 'mini-table-wrap' }, table)));
}

function compactAxis(v) {
  if (Math.abs(v) >= 1000) return `${Math.round(v / 100) / 10}k`;
  return Number.isInteger(v) ? String(v) : v.toFixed(1);
}

/** A small sparkline (decorative: the numbers are in the text next to it). */
export function sparkline(values, width = 76, height = 26) {
  const points = sparkPoints(values, width, height);
  if (!points.length) return null;
  return svg('svg', { class: 'spark', viewBox: `0 0 ${width} ${height}`, 'aria-hidden': 'true', focusable: 'false', preserveAspectRatio: 'none' },
    svg('path', { class: 'spark__area', d: areaPath(points, height) }),
    svg('path', { class: 'spark__line', d: linePath(points) }));
}

/**
 * The sales funnel as horizontal bars: steps [{label, value}] with the share kept from the
 * previous step under each bar.
 */
export function funnelViz(steps) {
  const widths = funnelWidths(steps.map((s) => s.value));
  return h('ol', { class: 'funnel-viz' }, steps.map((s, i) => {
    const prev = i > 0 ? Number(steps[i - 1].value) || 0 : 0;
    const share = i > 0 && prev > 0 ? `${percent(s.value, prev)}% of ${s.from || steps[i - 1].label.toLowerCase()}` : '';
    return h('li', { class: 'funnel-viz__row', vars: { '--i': i } },
      h('span', { class: 'funnel-viz__label', text: s.label }),
      h('span', { class: 'funnel-viz__track', 'aria-hidden': 'true' },
        h('span', { class: 'funnel-viz__bar', vars: { '--w': `${widths[i]}%`, '--i': i } })),
      h('span', { class: 'funnel-viz__value', text: formatCount(s.value) }),
      share ? h('span', { class: 'funnel-viz__rate', text: share }) : null);
  }));
}

/** Labelled horizontal bars: rows [{label, value, sub?}] (largest first). */
export function barList(rows, { tone = '', format = formatCount } = {}) {
  const list = Array.isArray(rows) ? rows : [];
  const max = list.reduce((m, r) => Math.max(m, Number(r.value) || 0), 0);
  return h('ul', { class: ['barlist', tone && `barlist--${tone}`] }, list.map((r) => h('li', { class: 'barlist__row' },
    h('span', { class: 'barlist__label', text: r.label }),
    h('span', { class: 'barlist__value', text: format(r.value) }),
    h('span', { class: 'barlist__track', 'aria-hidden': 'true' },
      h('span', { class: 'barlist__fill', vars: { '--pct': `${max ? percent(r.value, max) : 0}%` } })),
    r.sub ? h('span', { class: 'barlist__sub', text: r.sub }) : null)));
}

/** A progress ring for a 0-100 score with the number in the middle. */
export function progressRing(score, { label = 'done' } = {}) {
  const n = Math.max(0, Math.min(100, Math.round(Number(score) || 0)));
  const r = 42;
  const c = 2 * Math.PI * r;
  const value = svg('circle', {
    class: 'ring__value', cx: 50, cy: 50, r, 'stroke-dasharray': c.toFixed(2), 'stroke-dashoffset': c.toFixed(2),
    transform: 'rotate(-90 50 50)', stroke: 'url(#ring-grad)',
  });
  const ring = svg('svg', { class: 'ring', viewBox: '0 0 100 100', role: 'img', 'aria-label': `Setup ${n}% ${label}` },
    svg('defs', null, svg('linearGradient', { id: 'ring-grad', x1: '0', y1: '0', x2: '1', y2: '1' },
      svg('stop', { offset: '0%', class: 'ring__stop-1' }), svg('stop', { offset: '100%', class: 'ring__stop-2' }))),
    svg('circle', { class: 'ring__track', cx: 50, cy: 50, r }),
    value,
    svg('text', { class: 'ring__text', x: 50, y: 52, 'text-anchor': 'middle', text: `${n}%` }),
    svg('text', { class: 'ring__sub', x: 50, y: 66, 'text-anchor': 'middle', text: label }));
  // Animate from empty to the score on the next frame (CSS transition; instant with reduced motion).
  requestAnimationFrame(() => requestAnimationFrame(() => value.setAttribute('stroke-dashoffset', (c * (1 - n / 100)).toFixed(2))));
  return ring;
}
