import { h, mount } from "../dom.js";
import { ago, count, spelled } from "../format.js";
import { JOURNEY, isFinished } from "../guidance.js";
import { caseHref } from "../router.js";
import { cases, casesError, casesLoaded, onCasesChange, sortForTray } from "../store.js";
import { reconciliationStatus, refusal, workflowStatus } from "../vocabulary.js";

/**
 * The desk overview. It answers three questions in order: what needs me, where do I click
 * first, and how does this work.
 * @param {HTMLElement} main
 * @returns {() => void} cleanup
 */
export function renderHome(main) {
  const draw = () => {
    if (!casesLoaded()) {
      mount(main, h("div", { class: "view home" }, h("p", { class: "loading" }, "Loading the desk…")));
      return;
    }
    const error = /** @type {any} */ (casesError());
    const all = cases();
    const decide = sortForTray(all.filter((w) => w.status === "AWAITING_REVIEW"));
    const info = all.filter((w) => w.status === "AWAITING_INFORMATION").length;
    const operator = all.filter((w) => w.status === "STALLED" || w.status === "ACTION_UNKNOWN").length;
    const overdue = decide.filter((w) => w.escalated).length;
    const finished = sortForTray(all.filter((w) => isFinished(w.status))).reverse().slice(0, 5);
    const firstRun = all.length === 0 && !error;

    const headline = firstRun
      ? "Check your first invoice."
      : decide.length === 0
        ? "Nothing needs your decision."
        : `${spelled(decide.length)} ${decide.length === 1 ? "invoice needs" : "invoices need"} your decision.`;

    const also = [
      overdue ? `${overdue} of them past the review deadline` : "",
      info ? `${count(info, "case")} waiting for information` : "",
      operator ? `${count(operator, "case")} waiting for an operator` : "",
    ].filter(Boolean);

    const lede = firstRun
      ? "The worker compares each invoice with its purchase order. Anything that disagrees comes to this desk for a person to decide. Start with a sample invoice; it takes a few seconds."
      : also.length
        ? `${sentenceJoin(also)}.`
        : decide.length
          ? "Start with the one that has waited longest."
          : "Every case on the desk is handled. Check another invoice to see the worker again.";

    const oldest = decide[0];
    const actions = oldest
      ? [
          h("a", { class: "button button-primary button-large", href: caseHref(oldest.workflow_id) }, `Review ${oldest.invoice_id ?? oldest.intake_id}`),
          h("a", { class: "button button-quiet", href: "#/new" }, "Check a new invoice"),
        ]
      : [
          h("a", { class: "button button-primary button-large", href: "#/new" }, firstRun ? "Choose a sample invoice" : "Check a new invoice"),
          h("a", { class: "button button-quiet", href: "#/guide" }, "How it works"),
        ];

    mount(
      main,
      h(
        "div",
        { class: "view home" },
        h("h1", { class: "home-headline", dataset: { empty: String(!firstRun && decide.length === 0) } }, headline),
        h("p", { class: "home-also" }, lede),
        h("div", { class: "home-actions" }, actions),
        error ? h("p", { class: "problem-title" }, refusal(/** @type {any} */ (error).code) || "The case list could not be loaded.") : null,
        decide.length
          ? h(
              "section",
              { class: "home-section", "aria-labelledby": "waiting-title" },
              h("h2", { id: "waiting-title", class: "home-section-title" }, "Waiting for a decision"),
              h("ol", { class: "home-list" }, decide.map(tag)),
            )
          : null,
        finished.length
          ? h(
              "section",
              { class: "home-section", "aria-labelledby": "finished-title" },
              h("h2", { id: "finished-title", class: "home-section-title" }, "Recently finished"),
              h("ul", { class: "home-finished" }, finished.map(finishedRow)),
            )
          : null,
        h(
          "section",
          { class: "home-section home-journey", "aria-labelledby": "journey-title" },
          h("h2", { id: "journey-title", class: "home-section-title" }, "How an invoice moves through the desk"),
          h(
            "ol",
            { class: "journey" },
            JOURNEY.map((step, i) =>
              h(
                "li",
                { class: "journey-step" },
                h("span", { class: "journey-number", "aria-hidden": "true" }, String(i + 1)),
                h("h3", { class: "journey-title" }, step.title),
                h("p", { class: "journey-body" }, step.body),
              ),
            ),
          ),
          h("a", { class: "text-link", href: "#/guide" }, "Read the full guide, with who can do what"),
        ),
      ),
    );
  };
  const stop = onCasesChange(draw);
  draw();
  return () => {
    stop();
  };
}

/** A waiting case as a shipping tag. @param {any} w */
function tag(w) {
  return h(
    "li",
    null,
    h(
      "a",
      { class: "home-case", href: caseHref(w.workflow_id), dataset: { reconciliation: w.reconciliation_status ?? "" } },
      h("span", { class: "tag-hole", "aria-hidden": "true" }),
      h("span", { class: "home-case-id" }, w.invoice_id ?? w.intake_id),
      h("span", { class: "home-case-what" }, reconciliationStatus(w.reconciliation_status), w.escalated ? h("span", { class: "slip-flag" }, "Overdue") : null),
      h("span", { class: "home-case-who" }, `${w.supplier_id ?? "Unknown supplier"} on ${w.po_id ?? "no PO"}`),
      h("span", { class: "home-case-when" }, `Waiting ${ago(w.awaiting_since).replace(" ago", "")}`),
      h("span", { class: "home-case-open", "aria-hidden": "true" }, "Open and decide"),
    ),
  );
}

/** A finished case as one line. @param {any} w */
function finishedRow(w) {
  return h(
    "li",
    null,
    h(
      "a",
      { class: "finished-row", href: caseHref(w.workflow_id), dataset: { status: w.status } },
      h("span", { class: "finished-id" }, w.invoice_id ?? w.intake_id),
      h("span", { class: "finished-status" }, workflowStatus(w.status)),
      h("span", { class: "finished-what" }, w.reconciliation_status ? reconciliationStatus(w.reconciliation_status) : ""),
      h("span", { class: "finished-when" }, ago(w.updated_at)),
    ),
  );
}

/** ["a", "b", "c"] → "a, b and c", first letter capitalised. @param {string[]} parts */
function sentenceJoin(parts) {
  const text = parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : parts[0];
  return text.charAt(0).toUpperCase() + text.slice(1);
}
