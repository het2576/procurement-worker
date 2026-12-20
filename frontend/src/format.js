/**
 * Display formatting. Money and quantities arrive as decimal strings and are shown exactly as
 * recorded: they are never converted to JavaScript numbers (CLAUDE.md rule 1), so "520.00"
 * stays "520.00" and nothing is rounded in the browser.
 */

const MINUS = "\u2212";

const DECIMAL = /^-?\d+(\.\d+)?$/;

/** True for a plain decimal string such as "20.00" or "-10". @param {unknown} value */
export function isDecimalString(value) {
  return typeof value === "string" && DECIMAL.test(value);
}

/** True when a decimal string is zero ("0", "0.00", "-0.0"). @param {string} value */
export function isZero(value) {
  return isDecimalString(value) && /^-?0+(\.0+)?$/.test(value);
}

/**
 * A difference with an explicit sign, typographic minus included: "20.00" → "+20.00",
 * "-10" → "−10", "0.00" → "0.00". Non-decimal values pass through unchanged.
 * @param {unknown} value
 */
export function signed(value) {
  if (value === null || value === undefined || value === "") return "";
  const text = String(value);
  if (!isDecimalString(text) || isZero(text)) return text;
  return text.startsWith("-") ? MINUS + text.slice(1) : `+${text}`;
}

/** Direction of a decimal string: 1, -1 or 0 (0 for anything not a decimal). @param {unknown} v */
export function direction(v) {
  if (!isDecimalString(v) || isZero(/** @type {string} */ (v))) return 0;
  return String(v).startsWith("-") ? -1 : 1;
}

/**
 * A recorded value for display. Lists are joined; missing values read as "not given".
 * @param {unknown} value
 */
export function recorded(value) {
  if (value === null || value === undefined || value === "") return "not given";
  if (Array.isArray(value)) return value.length ? value.map(String).join(", ") : "none";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

/** "HEADER" → "", "INV-L1" → "line INV-L1". @param {string | null | undefined} scope */
export function scopeLabel(scope) {
  if (!scope || scope === "HEADER") return "";
  return `line ${scope}`;
}

/**
 * Parse a timestamp from the API. ISO strings carry their zone; the audit timeline writes
 * "YYYY-MM-DD HH:MM:SS" in UTC without one, so that form is read as UTC, not local time.
 * @param {string | null | undefined} text
 * @returns {Date | null}
 */
export function toDate(text) {
  if (!text) return null;
  const plain = /^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}(\.\d+)?)$/.exec(String(text));
  const date = new Date(plain ? `${plain[1]}T${plain[2]}Z` : String(text));
  return Number.isNaN(date.getTime()) ? null : date;
}

/**
 * How long ago an ISO timestamp was, in words a reviewer reads at a glance.
 * @param {string | null | undefined} iso
 * @param {number} [now] epoch milliseconds, injectable for tests
 */
export function ago(iso, now = Date.now()) {
  const date = toDate(iso);
  if (!date) return "";
  const then = date.getTime();
  const seconds = Math.max(0, Math.round((now - then) / 1000));
  if (seconds < 45) return "just now";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return hours === 1 ? "1 hour ago" : `${hours} hours ago`;
  const days = Math.round(hours / 24);
  return days === 1 ? "yesterday" : `${days} days ago`;
}

/** Local date and time, e.g. "20 Dec 2026, 12:04". @param {string | null | undefined} iso */
export function when(iso) {
  if (!iso) return "";
  const date = toDate(iso);
  if (!date) return String(iso);
  return date.toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** Local clock time with seconds, for the record. @param {string | null | undefined} iso */
export function clock(iso) {
  if (!iso) return "";
  const date = toDate(iso);
  if (!date) return String(iso);
  return date.toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** Count with a noun: (1, "check") → "1 check", (3, "check") → "3 checks". */
export function count(/** @type {number} */ n, /** @type {string} */ noun, plural = `${noun}s`) {
  return `${n} ${n === 1 ? noun : plural}`;
}

const WORDS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine"];

/** A count spelled out at the start of a sentence: 2 → "Two", 12 → "12". @param {number} n */
export function spelled(n) {
  return WORDS[n] ?? String(n);
}

/** A fresh intake ID for the sample picker. @param {string} base @param {() => number} [rand] */
export function intakeId(base, rand = Math.random) {
  const slug = String(base || "invoice")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-|-$/g, "");
  const suffix = Math.floor(rand() * 36 ** 4)
    .toString(36)
    .padStart(4, "0");
  return `desk-${slug}-${suffix}`;
}
