import { api } from "./api.js";

/**
 * The list of cases, shared by the tray and the overview. Refreshed on demand and on a gentle
 * interval while the page is visible; the server stays the only source of truth.
 */

/** @type {any[]} */
let workflows = [];
/** @type {unknown} */
let lastError = null;
let loaded = false;
/** @type {Set<() => void>} */
const listeners = new Set();

export const cases = () => workflows;
export const casesError = () => lastError;
export const casesLoaded = () => loaded;

export async function refreshCases() {
  try {
    const data = await api.listWorkflows();
    workflows = Array.isArray(data?.workflows) ? data.workflows : [];
    lastError = null;
  } catch (error) {
    lastError = error;
  }
  loaded = true;
  for (const fn of listeners) fn();
}

/** @param {() => void} fn */
export function onCasesChange(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

/** Refresh every `ms` while the tab is visible. @param {number} ms */
export function keepFresh(ms) {
  setInterval(() => {
    if (document.visibilityState === "visible") refreshCases();
  }, ms);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") refreshCases();
  });
}

/**
 * Cases sorted for a reviewer: oldest wait first for open work, newest first for finished.
 * Pure, so it can be tested. @param {any[]} list
 */
export function sortForTray(list) {
  return [...list].sort((a, b) => {
    const ka = a.awaiting_since || a.updated_at || a.created_at || "";
    const kb = b.awaiting_since || b.updated_at || b.created_at || "";
    return ka < kb ? -1 : ka > kb ? 1 : 0;
  });
}
