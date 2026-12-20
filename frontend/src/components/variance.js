import { h } from "../dom.js";
import { count, recorded, scopeLabel, signed } from "../format.js";
import { checkName, discrepancyName } from "../vocabulary.js";

const SEVERITY_ORDER = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"];

/**
 * The case's headline difference, set as an equation of the two copies:
 *   100 (invoice) against 90 (PO) = +10
 * It is the first thing a reviewer reads. The full ledger below has every check.
 * @param {any} view the workflow view
 */
export function variance(view) {
  const result = view.reconciliation_result;
  if (!result) {
    const issues = Array.isArray(view.validation_errors) ? view.validation_errors.length : 0;
    return h(
      "section",
      { class: "variance", dataset: { kind: "unread" }, "aria-label": "Main finding" },
      h("p", { class: "variance-what" }, "The invoice could not be read"),
      h(
        "p",
        { class: "variance-sentence" },
        issues ? `${count(issues, "problem")} stopped the check before it began.` : "Nothing was compared.",
      ),
    );
  }

  const checks = Array.isArray(result.checks) ? result.checks : [];
  const discrepancies = Array.isArray(result.discrepancies) ? [...result.discrepancies] : [];

  if (!discrepancies.length) {
    const agree = checks.filter((/** @type {any} */ c) => c.outcome === "PASS").length;
    return h(
      "section",
      { class: "variance", dataset: { kind: "agree" }, "aria-label": "Main finding" },
      h("p", { class: "variance-what" }, "Invoice and purchase order agree"),
      h("p", { class: "variance-sentence" }, `${agree} of ${count(checks.length, "check")} agree; the rest do not apply.`),
    );
  }

  discrepancies.sort((a, b) => rank(a) - rank(b));
  const d = discrepancies[0];
  const numeric = Boolean(d.difference);
  const more = discrepancies.length - 1;

  return h(
    "section",
    { class: "variance", dataset: { kind: numeric ? "numeric" : "mismatch", severity: d.severity }, "aria-label": "Main difference" },
    h(
      "p",
      { class: "variance-what" },
      checkName(d.check_id),
      scopeLabel(d.scope) ? ` on ${scopeLabel(d.scope)}` : "",
      h("span", { class: "variance-code" }, discrepancyName(d.code)),
    ),
    h(
      "div",
      { class: "variance-eq" },
      term("invoice", d.invoice_value, "on the invoice"),
      h("span", { class: "variance-op", "aria-hidden": "true" }, numeric ? "against" : "≠"),
      h("span", { class: "visually-hidden" }, numeric ? "against" : "does not match"),
      term("po", d.reference_value, "on the purchase order"),
      numeric
        ? [
            h("span", { class: "variance-op", "aria-hidden": "true" }, "="),
            h("span", { class: "visually-hidden" }, "a difference of"),
            term("diff", signed(d.difference), d.amount_impact ? `${signed(d.amount_impact)} on the amount` : "difference"),
          ]
        : null,
    ),
    more ? h("p", { class: "variance-more" }, `${count(more, "more difference")} in the ledger below.`) : null,
  );
}

/** @param {"invoice" | "po" | "diff"} copy @param {unknown} value @param {string} label */
function term(copy, value, label) {
  const missing = value === null || value === undefined || value === "";
  return h(
    "div",
    { class: "variance-term", dataset: { copy } },
    h("span", { class: "variance-figure", dataset: { missing: String(missing) } }, missing ? "none" : recorded(value)),
    h("span", { class: "variance-label" }, label),
  );
}

/** Most severe first, then the biggest amount (by string length, never by float). @param {any} d */
function rank(d) {
  const s = SEVERITY_ORDER.indexOf(d.severity);
  return (s === -1 ? SEVERITY_ORDER.length : s) * 1000 - String(d.amount_impact ?? "").replace(/^-/, "").length;
}
