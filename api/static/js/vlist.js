// A long table that stays light: only the rows on the screen (and a few around them) are in the page.
// The rest is two empty rows that keep the length, so the scroll bar and "going back" behave as if
// everything were there. Every row has the same height: the CSS variable --row of the table.

import { h } from './dom.js';

const AROUND = 10;

export class LongTable {
  /**
   * @param {HTMLElement} body  the tbody
   * @param {{columns: number, row: (item: object) => HTMLElement, onNeed: (index: number) => void}} options
   *   row builds one tr; onNeed is called with the last visible index whose row is not loaded yet.
   */
  constructor(body, { columns, row, onNeed }) {
    this.body = body;
    this.table = body.closest('table');
    this.row = row;
    this.onNeed = onNeed;
    this.columns = columns;
    this.items = [];
    this.total = 0;
    this.nodes = new Map(); // key -> {el, item}
    this.top = this.space();
    this.bottom = this.space();
    this.active = false;
    this.frame = 0;
    this.onMove = () => {
      if (!this.frame) this.frame = requestAnimationFrame(() => { this.frame = 0; this.draw(); });
    };
  }

  space() {
    return h('tr', { class: 'long__space', 'aria-hidden': 'true' }, h('td', { colspan: String(this.columns) }));
  }

  /** Follow the scrolling only while the page is open. */
  activate(on) {
    if (on === this.active) return;
    this.active = on;
    const change = on ? 'addEventListener' : 'removeEventListener';
    window[change]('scroll', this.onMove, { passive: true });
    window[change]('resize', this.onMove);
  }

  /** items: the rows loaded so far, in order; total: how many there are altogether. */
  set(items, total) {
    this.items = items;
    this.total = Math.max(total, items.length);
    this.table.setAttribute('aria-rowcount', String(this.total + 1));
    this.draw();
  }

  height() {
    return Number.parseFloat(getComputedStyle(this.table).getPropertyValue('--row')) || 60;
  }

  draw() {
    if (this.body.closest('[hidden]')) return;
    if (this.top.parentElement !== this.body) this.body.replaceChildren(this.top, this.bottom);
    const row = this.height();
    const above = Math.max(0, -this.body.getBoundingClientRect().top);
    const first = Math.max(0, Math.min(this.total, Math.floor(above / row) - AROUND));
    const last = Math.min(this.total, Math.ceil((above + window.innerHeight) / row) + AROUND);
    const wanted = new Map();
    for (let i = first; i < last; i += 1) {
      const item = this.items[i];
      wanted.set(item ? item.id : `wait-${i}`, { i, item });
    }
    // Rows that stay are not touched, so the keyboard keeps its place.
    for (const [key, node] of this.nodes) {
      const next = wanted.get(key);
      if (next && next.item === node.item) continue;
      node.el.remove();
      this.nodes.delete(key);
    }
    let before = this.top;
    for (const [key, { i, item }] of wanted) {
      let node = this.nodes.get(key);
      if (!node) {
        const el = item ? this.row(item)
          : h('tr', { class: 'long__wait', 'aria-hidden': 'true' }, h('td', { colspan: String(this.columns) }, h('span')));
        node = { el, item };
        this.nodes.set(key, node);
      }
      if (before.nextElementSibling !== node.el) before.after(node.el);
      node.el.setAttribute('aria-rowindex', String(i + 2));
      before = node.el;
    }
    this.top.style.setProperty('--h', `${first * row}px`);
    this.bottom.style.setProperty('--h', `${(this.total - last) * row}px`);
    if (last > this.items.length && this.items.length < this.total) this.onNeed(last);
  }
}
