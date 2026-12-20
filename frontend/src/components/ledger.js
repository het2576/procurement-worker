import { h } from "../dom.js";
import { direction, recorded, scopeLabel, signed } from "../format.js";
import { SEVERITY, checkName, discrepancyName, humanize } from "../vocabulary.js";

/**
 * The comparison ledger: what the supplier billed (canary invoice copy) against what the PO
 * allows (rose PO copy), one row per check. Disagreements come first and open to show their
 * evidence; the checks that agree are folded underneath.
 *
 * @param {any} result the workflow's reconciliation_result (PRD §28)
 */
export function ledger(result) {
  const checks = Array.isArray(result?.checks) ? result.checks : [];
  const discrepancies = Array.isArray(result?.discrepancies) ? result.discrepancies : [];

  const agreeing = checks.filter((c) => c.outcome === "PASS");
  const other = checks.filter((c) => c.outcome !== "PASS" && c.outcome !== "FAIL");

  const table = h(
    "table",
    { class: "ledger" },
    h(
      "caption",
      { class: "visually-hidden" },
      "Each check compares the invoice with the purchase order.",
    ),
    h(
      "thead",
      null,
      h(
        "tr",
        null,
        h("th", { scope: "col", class: "ledger-check" }, "Check"),
        h("th", { scope: "col", class: "ledger-copy", dataset: { copy: "invoice" } }, "Invoice says"),
        h("th", { scope: "col", class: "ledger-copy", dataset: { copy: "po" } }, "PO says"),
        h("th", { scope: "col", class: "ledger-diff" }, "Difference"),
      ),
    ),
    h("tbody", { class: "ledger-disagree" }, discrepancies.map(discrepancyRows)),
  );

  if (other.length) {
    table.appendChild(h("tbody", { class: "ledger-other" }, other.map((c) => checkRow(c))));
  }

  const agreeBody = h("tbody", { class: "ledger-agree", hidden: true }, agreeing.map((c) => checkRow(c)));
  table.appendChild(agreeBody);

  const toggle = agreeing.length
    ? h(
        "button",
        {
          type: "button",
          class: "link-button ledger-toggle",
          "aria-expanded": "false",
          onClick: (/** @type {Event} */ e) => {
            const button = /** @type {HTMLButtonElement} */ (e.currentTarget);
            const open = agreeBody.hidden;
            agreeBody.hidden = !open;
            button.setAttribute("aria-expanded", String(open));
            button.textContent = open
              ? "Hide the checks that agree"
              : `Show the ${agreeing.length} checks that agree`;
          },
        },
        `Show the ${agreeing.length} checks that agree`,
      )
    : null;

  return h("div", { class: "ledger-wrap" }, h("div", { class: "ledger-scroll" }, table), toggle);
}

/** @param {any} d a Discrepancy (PRD §28) */
function discrepancyRows(d) {
  const dir = direction(d.difference);
  const detailId = `evidence-${String(d.discrepancy_id).replace(/[^A-Za-z0-9_-]/g, "-")}`;
  const evidence = Array.isArray(d.evidence) ? d.evidence : [];
  const summary = h(
    "tr",
    { class: "ledger-row", dataset: { outcome: "FAIL", severity: d.severity } },
    h(
      "th",
      { scope: "row", class: "ledger-check" },
      h(
        "button",
        {
          type: "button",
          class: "ledger-open",
          "aria-expanded": "false",
          "aria-controls": detailId,
          onClick: (/** @type {Event} */ e) => {
            const button = /** @type {HTMLButtonElement} */ (e.currentTarget);
            const row = document.getElementById(detailId);
            if (!row) return;
            row.hidden = !row.hidden;
            button.setAttribute("aria-expanded", String(!row.hidden));
          },
        },
        h("span", { class: "ledger-glyph", "aria-hidden": "true" }, "✕"),
        h(
          "span",
          { class: "ledger-name" },
          checkName(d.check_id),
          scopeLabel(d.scope) ? h("span", { class: "ledger-scope" }, ` on ${scopeLabel(d.scope)}`) : null,
        ),
        h("span", { class: "ledger-code" }, discrepancyName(d.code)),
      ),
    ),
    h("td", { class: "ledger-copy figure", dataset: { copy: "invoice", label: "Invoice says" } }, value(d.invoice_value)),
    h("td", { class: "ledger-copy figure", dataset: { copy: "po", label: "PO says" } }, value(d.reference_value)),
    h(
      "td",
      { class: "ledger-diff figure", dataset: { direction: String(dir), label: "Difference" } },
      h(
        "span",
        null,
        d.difference ? signed(d.difference) : "",
        d.amount_impact
          ? h("span", { class: "ledger-impact" }, `${signed(d.amount_impact)} in amount`)
          : null,
      ),
    ),
  );
  const detail = h(
    "tr",
    { class: "ledger-detail", id: detailId, hidden: true },
    h(
      "td",
      { colspan: "4" },
      h(
        "div",
        { class: "evidence" },
        h("p", { class: "evidence-message" }, d.message),
        h(
          "p",
          { class: "evidence-meta" },
          `Rule ${d.rule_id}, severity ${SEVERITY[/** @type {keyof typeof SEVERITY} */ (d.severity)] ?? humanize(d.severity)}`,
          d.blocks_approval ? ". Approval is not possible while this stands." : ".",
        ),
        evidence.length
          ? h(
              "dl",
              { class: "evidence-list" },
              evidence.map((/** @type {any} */ ev) => [
                h(
                  "dt",
                  { dataset: { copy: ev.source === "invoice" ? "invoice" : "po" } },
                  `${ev.source === "invoice" ? "Invoice" : "Purchase order"} ${ev.record_id}, version ${ev.record_version}`,
                ),
                h("dd", null, h("code", null, ev.pointer), " = ", h("span", { class: "figure" }, recorded(ev.value))),
              ]),
            )
          : null,
      ),
    ),
  );
  return [summary, detail];
}

/** @param {any} c a CheckResult (PRD §28) */
function checkRow(c) {
  const glyph = c.outcome === "PASS" ? "✓" : c.outcome === "NOTE" ? "i" : "–";
  return h(
    "tr",
    { class: "ledger-row", dataset: { outcome: c.outcome } },
    h(
      "th",
      { scope: "row", class: "ledger-check" },
      h(
        "span",
        { class: "ledger-static" },
        h("span", { class: "ledger-glyph", "aria-hidden": "true" }, glyph),
        h(
          "span",
          { class: "ledger-name" },
          checkName(c.check_id),
          scopeLabel(c.scope) ? h("span", { class: "ledger-scope" }, ` on ${scopeLabel(c.scope)}`) : null,
        ),
        c.outcome === "NOT_APPLICABLE"
          ? h("span", { class: "ledger-code" }, "Not checked")
          : c.note
            ? h("span", { class: "ledger-code" }, c.note)
            : null,
      ),
    ),
    h("td", { class: "ledger-copy figure", dataset: { copy: "invoice", label: "Invoice says" } }, value(c.invoice_value)),
    h("td", { class: "ledger-copy figure", dataset: { copy: "po", label: "PO says" } }, value(c.reference_value)),
    h("td", { class: "ledger-diff figure", dataset: { label: "Difference" } }, c.difference ? signed(c.difference) : ""),
  );
}

/** A recorded value; a missing one reads as words, not as a figure. @param {unknown} v */
function value(v) {
  if (v === null || v === undefined || v === "") return h("span", { class: "absent" }, "not given");
  return recorded(v);
}
