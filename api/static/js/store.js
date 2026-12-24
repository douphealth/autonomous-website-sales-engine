// What this browser remembers between visits: the last picture of the first screen (so it shows at
// once, with its age), and the owner's own notes on leads when the engine cannot keep them.
//
// It lives where the connection lives: in localStorage only when "Remember on this device" is
// ticked, else in sessionStorage. The picture is wiped on Disconnect and when the key is refused.

import { loadConnection } from './api.js';

const LAST_KEY = 'wse.controlPlane.last';
const NOTES_KEY = 'wse.controlPlane.notes';
const VERSION = 1;
const MAX_NOTES = 600;
const MAX_AGE_MS = 14 * 86400e3;

function area() {
  try {
    const saved = loadConnection();
    if (!saved) return null;
    return saved.remember ? globalThis.localStorage : globalThis.sessionStorage;
  } catch {
    return null;
  }
}

function read(key) {
  try {
    const raw = area()?.getItem(key);
    const value = raw ? JSON.parse(raw) : null;
    return value && typeof value === 'object' ? value : null;
  } catch {
    return null;
  }
}

function write(key, value) {
  try {
    area()?.setItem(key, JSON.stringify(value));
  } catch {
    // Full or blocked storage: the next visit simply starts from the engine's answer.
  }
}

/** The last picture for this engine: {at, config, campaigns, today, ...}, or null. */
export function loadLast(base) {
  const last = read(LAST_KEY);
  if (!last || last.v !== VERSION || last.base !== base || !(Date.now() - last.at < MAX_AGE_MS)) return null;
  return last;
}

/** Keep parts of the picture ({config, campaigns, today}); at is when the leads were last fetched. */
export function saveLast(base, patch) {
  const last = loadLast(base) || { v: VERSION, base };
  write(LAST_KEY, { ...last, ...patch, v: VERSION, base, at: patch.today || !last.at ? Date.now() : last.at });
}

/** Forget the picture (names and phone numbers); the notes hold only ids and times and go with Disconnect. */
export function clearLast({ notes = false } = {}) {
  for (const name of ['localStorage', 'sessionStorage']) {
    try {
      globalThis[name].removeItem(LAST_KEY);
      if (notes) globalThis[name].removeItem(NOTES_KEY);
    } catch {
      // blocked storage holds nothing
    }
  }
}

// Notes: {<lead id>: {seen, called, hidden}} with the time each was set.

export function loadNotes() {
  return read(NOTES_KEY) || {};
}

/** Set or take back (time null) one note on a lead. Returns all notes. */
export function setNote(id, name, time = Date.now()) {
  const notes = loadNotes();
  const mine = { ...(notes[id] || {}) };
  if (time) mine[name] = time;
  else delete mine[name];
  delete notes[id];
  if (Object.keys(mine).length) notes[id] = mine; // last in the object: the newest
  const ids = Object.keys(notes);
  for (const old of ids.slice(0, Math.max(0, ids.length - MAX_NOTES))) delete notes[old];
  write(NOTES_KEY, notes);
  return notes;
}
