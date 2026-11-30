// Chart math for the dashboard's hand-built SVG charts: scales, "nice" axis ticks and bar layout.
//
// Pure functions, no DOM and no imports: tests/app/test_phase7_ui.py runs them under node --test.

/** A "nice" number near x (1, 2, 2.5, 5 or 10 times a power of ten); round picks the closest. */
export function niceNumber(x, round = true) {
  const value = Number(x);
  if (!Number.isFinite(value) || value <= 0) return 1;
  const exp = Math.floor(Math.log10(value));
  const base = 10 ** exp;
  const f = value / base;
  let nice;
  if (round) nice = f < 1.5 ? 1 : f < 2.25 ? 2 : f < 3.5 ? 2.5 : f < 7.5 ? 5 : 10;
  else nice = f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10;
  return nice * base;
}

/**
 * Axis ticks from 0 (or min) up to at least max: {min, max, step, ticks}. count is the wished
 * number of intervals. integer forces whole-number steps (counts of leads, messages). An empty
 * or all-zero range gives the axis 0..1 (integer) so a chart of no data still has a baseline.
 */
export function niceTicks(min, max, count = 4, { integer = false } = {}) {
  let lo = Number.isFinite(Number(min)) ? Number(min) : 0;
  let hi = Number.isFinite(Number(max)) ? Number(max) : 0;
  if (lo > hi) [lo, hi] = [hi, lo];
  lo = Math.min(0, lo);
  const n = Math.max(1, Math.floor(Number(count) || 4));
  if (hi - lo <= 0) hi = lo + 1;
  let step = niceNumber((hi - lo) / n, true);
  if (integer) step = Math.max(1, Math.ceil(step));
  const start = Math.floor(lo / step) * step;
  const end = Math.ceil(hi / step) * step;
  const ticks = [];
  for (let v = start, i = 0; v <= end + step / 2 && i < 50; v += step, i += 1) {
    ticks.push(Number(v.toFixed(10)));
  }
  return { min: ticks[0], max: ticks[ticks.length - 1], step, ticks };
}

/** A linear scale from domain [d0, d1] to range [r0, r1]; a zero-width domain maps to r0. */
export function linearScale([d0, d1], [r0, r1]) {
  const span = d1 - d0;
  const scale = (v) => (span === 0 ? r0 : r0 + ((Number(v) - d0) / span) * (r1 - r0));
  scale.invert = (y) => (r1 === r0 ? d0 : d0 + ((Number(y) - r0) / (r1 - r0)) * span);
  return scale;
}

/**
 * Bars for a series of values in a plot of the given size: [{x, y, w, h, value, index}]. The
 * plot area starts at (left, top); bars fill each slot minus gap (0..1 of the slot). Negative
 * and missing values are drawn as 0. Returns {bars, axis, slot}.
 */
export function barLayout(values, { width, height, left = 0, top = 0, gap = 0.28, ticks = 4, integer = true } = {}) {
  const list = (Array.isArray(values) ? values : []).map((v) => {
    const n = Number(v);
    return Number.isFinite(n) && n > 0 ? n : 0;
  });
  const max = list.length ? Math.max(...list) : 0;
  const axis = niceTicks(0, max, ticks, { integer });
  const w = Math.max(0, Number(width) || 0);
  const h = Math.max(0, Number(height) || 0);
  const y = linearScale([axis.min, axis.max], [top + h, top]);
  const slot = list.length ? w / list.length : 0;
  const barWidth = Math.max(1, slot * (1 - Math.max(0, Math.min(0.9, gap))));
  const bars = list.map((value, index) => {
    const yTop = y(value);
    return {
      index,
      value,
      x: left + index * slot + (slot - barWidth) / 2,
      y: yTop,
      w: barWidth,
      h: Math.max(0, top + h - yTop),
    };
  });
  return { bars, axis, slot, y };
}

/**
 * Points for a sparkline of values in a width x height box (oldest left): [[x, y], ...]. A flat or
 * empty series is drawn along the bottom.
 */
export function sparkPoints(values, width, height, pad = 2) {
  const list = (Array.isArray(values) ? values : []).map((v) => (Number.isFinite(Number(v)) ? Number(v) : 0));
  if (!list.length) return [];
  const max = Math.max(...list);
  const min = Math.min(0, ...list);
  const x = linearScale([0, Math.max(1, list.length - 1)], [pad, width - pad]);
  const y = max === min ? () => height - pad : linearScale([min, max], [height - pad, pad]);
  return list.map((v, i) => [round2(list.length === 1 ? width / 2 : x(i)), round2(y(v))]);
}

/** SVG path data through the points ("M x y L x y ..."); empty string for no points. */
export function linePath(points) {
  if (!Array.isArray(points) || !points.length) return '';
  return points.map(([px, py], i) => `${i ? 'L' : 'M'}${px} ${py}`).join(' ');
}

/** The closed area under the points down to baseline y. */
export function areaPath(points, baseline) {
  if (!Array.isArray(points) || !points.length) return '';
  const first = points[0];
  const last = points[points.length - 1];
  return `${linePath(points)} L${last[0]} ${baseline} L${first[0]} ${baseline} Z`;
}

/** The index of the slot under x in a plot that starts at left with slots of width slot. */
export function slotAt(x, { left = 0, slot = 1, count = 0 } = {}) {
  if (!count || !(slot > 0)) return -1;
  const i = Math.floor((Number(x) - left) / slot);
  return Math.max(0, Math.min(count - 1, i));
}

/** Widths in percent for funnel steps relative to the first (at least minPct when non-zero). */
export function funnelWidths(values, minPct = 4) {
  const list = (Array.isArray(values) ? values : []).map((v) => Math.max(0, Number(v) || 0));
  const top = list.length ? Math.max(...list) : 0;
  return list.map((v) => (top <= 0 ? 0 : v === 0 ? 0 : Math.max(minPct, Math.round((v / top) * 1000) / 10)));
}

function round2(v) {
  return Math.round(v * 100) / 100;
}
