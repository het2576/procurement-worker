/**
 * Who the person is acting as (DEV ONLY). Remembered in this browser between visits. The
 * server re-checks every identity on every request; this is a convenience, not a login.
 */

const KEY = "pdw.identity";

/**
 * @typedef {{ id: string, display_name: string, role?: string, active?: boolean,
 *   kind: "reviewer" | "operator" }} Identity
 */

/** @type {Identity[]} */
let identities = [];
/** @type {Identity | null} */
let current = null;
let reasonMinLength = 10;
/** @type {Set<(identity: Identity | null) => void>} */
const listeners = new Set();

/**
 * Load the registry from GET /dev/identities and pick the remembered or first active reviewer.
 * @param {{ reviewers: Array<Omit<Identity, "kind">>, operators: Array<Omit<Identity, "kind">>,
 *   reason_min_length?: number }} registry
 */
export function setRegistry(registry) {
  identities = [
    ...registry.reviewers.map((r) => /** @type {Identity} */ ({ ...r, kind: "reviewer" })),
    ...registry.operators.map((o) => /** @type {Identity} */ ({ ...o, kind: "operator" })),
  ];
  reasonMinLength = registry.reason_min_length ?? reasonMinLength;
  const remembered = safeGet();
  current =
    identities.find((i) => i.id === remembered) ??
    identities.find((i) => i.kind === "reviewer" && i.active !== false) ??
    identities[0] ??
    null;
  notify();
}

export const allIdentities = () => identities;
export const identity = () => current;
export const minReasonLength = () => reasonMinLength;

/** @param {string} id */
export function choose(id) {
  const next = identities.find((i) => i.id === id);
  if (!next || next === current) return;
  current = next;
  try {
    localStorage.setItem(KEY, id);
  } catch {
    /* storage may be unavailable; the choice still holds for this page */
  }
  notify();
}

/** @param {(identity: Identity | null) => void} fn */
export function onIdentityChange(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

function notify() {
  for (const fn of listeners) fn(current);
}

function safeGet() {
  try {
    return localStorage.getItem(KEY);
  } catch {
    return null;
  }
}
