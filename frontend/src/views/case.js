import { ApiError, api } from "../api.js";
import { decisionForm } from "../components/decision-form.js";
import { ledger } from "../components/ledger.js";
import { marginNote } from "../components/margin-note.js";
import { nextStepPanel } from "../components/next-step.js";
import { record } from "../components/record.js";
import { stamp } from "../components/stamp.js";
import { stages } from "../components/stages.js";
import { statusMark } from "../components/status-mark.js";
import { toast } from "../components/toast.js";
import { variance } from "../components/variance.js";
import { h, mount } from "../dom.js";
import { count, recorded, when } from "../format.js";
import { nextStep, nextWaiting } from "../guidance.js";
import { caseHref } from "../router.js";
import { allIdentities, identity, onIdentityChange } from "../session.js";
import { cases, refreshCases } from "../store.js";
import { DECISION, reconciliationStatus, refusal } from "../vocabulary.js";

const POLL_MS = 1500;

/**
 * One case: what was billed against what was ordered, the AI's margin note, what the person can
 * do next, and the full record.
 * @param {HTMLElement} main
 * @param {string} workflowId
 * @returns {() => void} cleanup
 */
export function renderCase(main, workflowId) {
  let alive = true;
  /** @type {ReturnType<typeof setTimeout> | undefined} */
  let poll;
  /** Set right after a decision, so the stamp lands once. */
  let freshDecision = false;

  const load = async () => {
    clearTimeout(poll);
    try {
      const [view, timeline] = await Promise.all([api.workflow(workflowId), api.timeline(workflowId)]);
      if (!alive) return;
      draw(view, timeline);
      if (view.status === "IN_PROGRESS" || view.status === "RECEIVED") {
        poll = setTimeout(load, POLL_MS);
      }
    } catch (error) {
      if (!alive) return;
      const code = error instanceof ApiError ? error.code : "";
      mount(
        main,
        h(
          "div",
          { class: "view" },
          h("h1", { class: "view-title" }, code === "WORKFLOW_NOT_FOUND" ? "No such case" : "This case could not be loaded"),
          h("p", null, refusal(code) || "Try again in a moment."),
          h("a", { class: "button button-quiet", href: "#/" }, "Back to the desk"),
        ),
      );
    }
  };

  /** @param {any} view @param {any} timeline */
  const draw = (view, timeline) => {
    const facts = caseFacts(view);
    document.title = `${facts.invoiceId} | Procurement Digital Worker`;
    const result = view.reconciliation_result;
    const checks = Array.isArray(result?.checks) ? result.checks : [];
    const failing = checks.filter((/** @type {any} */ c) => c.outcome === "FAIL").length;
    const step = nextStep({ view, me: identity(), people: allIdentities(), next: nextFor(view) });

    mount(
      main,
      h(
        "article",
        { class: "view case", "aria-labelledby": "case-title" },
        h(
          "header",
          { class: "case-head" },
          h(
            "div",
            { class: "case-heading" },
            h("h1", { id: "case-title", class: "case-title" }, facts.invoiceId),
            h("p", { class: "case-lede" }, facts.lede),
          ),
          statusMark(view.status, { escalated: view.escalated }),
        ),
        stages(view),
        variance(view),
        nextStepPanel(step),
        h(
          "div",
          { class: "case-grid" },
          h(
            "div",
            { class: "case-main" },
            h(
              "section",
              { class: "sheet sheet-ledger", "aria-labelledby": "ledger-title" },
              h(
                "div",
                { class: "sheet-head" },
                h("h2", { id: "ledger-title" }, "Invoice against purchase order"),
                result
                  ? h(
                      "p",
                      { class: "sheet-sub" },
                      `${reconciliationStatus(result.status)}. ${failing ? `${failing} of ${count(checks.length, "check")} disagree.` : `All ${count(checks.length, "check")} agree or do not apply.`}`,
                    )
                  : null,
              ),
              result ? ledger(result) : validationProblems(view),
            ),
            h("section", { class: "sheet sheet-action", "aria-labelledby": "action-title" }, actionPanel(view)),
            h(
              "section",
              { class: "sheet sheet-record", "aria-labelledby": "record-title" },
              h("div", { class: "sheet-head" }, h("h2", { id: "record-title" }, "Record"), h("p", { class: "sheet-sub" }, "Every step, in order, from the audit trail. It cannot be edited.")),
              record(timeline),
            ),
          ),
          h("div", { class: "case-margin" }, marginNote(view.investigation)),
        ),
        h(
          "dl",
          { class: "case-ids" },
          h("dt", null, "Case"),
          h("dd", null, view.workflow_id),
          h("dt", null, "Intake"),
          h("dd", null, view.intake_id),
          h("dt", null, "Started"),
          h("dd", null, when(view.created_at)),
          view.route_reason ? [h("dt", null, "Routing"), h("dd", null, view.route_reason)] : null,
        ),
      ),
    );
    if (freshDecision) {
      // Bring the outcome into view so the person sees the stamp land.
      document.querySelector(".outcome")?.scrollIntoView({ block: "center" });
    }
    freshDecision = false;
  };

  /** What the person can do now, or how the case ended. @param {any} view */
  const actionPanel = (view) => {
    const pending = view.pending;
    if (view.status === "AWAITING_REVIEW" && pending?.type === "REVIEW_REQUIRED") {
      return [
        h("div", { class: "sheet-head" }, h("h2", { id: "action-title" }, "Your decision")),
        decisionForm({
          view,
          pending,
          onDecided: (next, decision) => {
            const spec = DECISION[/** @type {keyof typeof DECISION} */ (decision)];
            toast(`${spec.done}: ${caseFacts(next).invoiceId}.`);
            freshDecision = true;
            refreshCases();
            load();
          },
          onStale: () => {
            refreshCases();
            setTimeout(load, 1200);
          },
        }),
      ];
    }
    if (view.status === "AWAITING_INFORMATION") return informationPanel(view);
    if (view.status === "STALLED" || view.status === "ACTION_UNKNOWN") return operatorPanel(view);
    if (view.status === "IN_PROGRESS" || view.status === "RECEIVED") {
      return [
        h("div", { class: "sheet-head" }, h("h2", { id: "action-title" }, "Checking")),
        h("p", { class: "loading" }, "The worker is checking this invoice. This page updates by itself."),
      ];
    }
    return outcomePanel(view, freshDecision, nextStep({ view, me: identity(), people: allIdentities(), next: nextFor(view) }));
  };

  /** @param {any} view */
  const informationPanel = (view) => {
    const pending = view.pending ?? {};
    const me = identity();
    const note = /** @type {HTMLTextAreaElement} */ (h("textarea", { id: "info-note", rows: "4", maxlength: "2000", required: true }));
    const status = h("div", { class: "form-status", role: "status", "aria-live": "polite" });
    const canAnswer = me?.kind === "reviewer";
    const send = h("button", { type: "submit", class: "button button-primary", disabled: !canAnswer }, "Send information");
    return [
      h("div", { class: "sheet-head" }, h("h2", { id: "action-title" }, "Information requested")),
      h(
        "blockquote",
        { class: "request" },
        h("p", null, pending.requested ?? "No question was recorded."),
        h("footer", null, `Asked by ${pending.requested_by ?? "a reviewer"}`),
      ),
      h(
        "form",
        {
          class: "decision",
          novalidate: true,
          onSubmit: async (/** @type {Event} */ e) => {
            e.preventDefault();
            if (note.value.trim().length < 3) {
              mount(status, problem("Write the information you have, at least 3 characters."));
              return;
            }
            send.setAttribute("disabled", "");
            try {
              await api.resume(view.workflow_id, /** @type {string} */ (me?.id), note.value.trim());
              toast(`Information sent: ${caseFacts(view).invoiceId}. It is being checked again.`);
              refreshCases();
              load();
            } catch (error) {
              send.removeAttribute("disabled");
              mount(status, apiProblem(error));
            }
          },
        },
        h("p", { class: "decision-who" }, canAnswer ? `Answering as ${me?.display_name}.` : "Only a reviewer can provide information. Choose a reviewer under Acting as."),
        h("div", { class: "field" }, h("label", { class: "field-label", for: "info-note" }, "What you found out"), note, h("p", { class: "field-help" }, "The case is checked again with your note on the record.")),
        status,
        h("div", { class: "decision-actions" }, send),
      ),
    ];
  };

  /** @param {any} view */
  const operatorPanel = (view) => {
    const me = identity();
    const stalled = view.status === "STALLED";
    const isOperator = me?.kind === "operator";
    const status = h("div", { class: "form-status", role: "status", "aria-live": "polite" });
    const button = h(
      "button",
      {
        type: "button",
        class: "button button-primary",
        disabled: !isOperator,
        onClick: async (/** @type {Event} */ e) => {
          const b = /** @type {HTMLButtonElement} */ (e.currentTarget);
          b.setAttribute("disabled", "");
          try {
            await api.resume(view.workflow_id, /** @type {string} */ (me?.id));
            toast(stalled ? `Resumed: ${caseFacts(view).invoiceId}.` : `Settled: ${caseFacts(view).invoiceId}.`);
            refreshCases();
            load();
          } catch (error) {
            b.removeAttribute("disabled");
            mount(status, apiProblem(error));
          }
        },
      },
      stalled ? "Resume case" : "Check the ledger and settle",
    );
    return [
      h("div", { class: "sheet-head" }, h("h2", { id: "action-title" }, stalled ? "Stalled" : "Outcome unknown")),
      h(
        "p",
        null,
        stalled
          ? "The case stopped part-way, for example after an outage. Resuming continues from the last saved step; nothing that already happened runs twice."
          : "The worker asked accounts payable to accept this invoice, but did not hear back. Settling checks the simulated ledger and records what actually happened.",
      ),
      view.last_error ? h("p", { class: "problem-detail" }, view.last_error) : null,
      h("p", { class: "decision-who" }, isOperator ? `Acting as ${me?.display_name}, operator.` : "Only an operator can do this. Choose an operator under Acting as."),
      status,
      h("div", { class: "decision-actions" }, button),
    ];
  };

  const stopIdentity = onIdentityChange(() => load());
  load();
  return () => {
    alive = false;
    clearTimeout(poll);
    stopIdentity();
  };
}

/** The longest-waiting other case, as a link target. @param {any} view */
function nextFor(view) {
  const w = nextWaiting(cases(), view.workflow_id);
  return w ? { invoiceId: w.invoice_id ?? w.intake_id, href: caseHref(w.workflow_id) } : null;
}

/**
 * How a finished case ended, with its stamp and the way on to the next piece of work.
 * @param {any} view @param {boolean} fresh @param {import("../guidance.js").NextStep} step
 */
function outcomePanel(view, fresh, step) {
  const d = view.decision;
  const ex = view.execution_result;
  /** @type {{ word: string, tone: "carbon" | "stamp" | "moss", by?: string, at?: string }} */
  let mark;
  /** @type {unknown[]} */
  let lines = [];
  switch (view.status) {
    case "ACCEPTED":
      mark = { word: "Approved", tone: "carbon", by: d?.reviewer_id, at: d?.created_at };
      lines = [
        ex?.external_ref ? `Accepted into accounts payable with reference ${ex.external_ref}. This is a simulated system, and no payment was made.` : "Accepted for processing.",
        ex?.idempotency_key ? h("span", { class: "fine" }, `Idempotency key ${ex.idempotency_key}; a repeat request cannot create a second entry.`) : null,
      ];
      break;
    case "REJECTED":
      mark = { word: "Rejected", tone: "stamp", by: d?.reviewer_id, at: d?.created_at };
      lines = ["Nothing was sent to accounts payable."];
      break;
    case "RECONCILED":
      mark = { word: "Matched", tone: "moss", by: "the worker", at: view.updated_at };
      lines = ["Every check agreed, so no review was needed and no action was taken."];
      break;
    case "INVALID":
      mark = { word: "Invalid", tone: "stamp", at: view.updated_at };
      lines = ["The invoice could not be read, so it was not checked against a PO. Fix the source data and send it again with a new intake ID."];
      break;
    default:
      mark = { word: "Failed", tone: "stamp", at: view.updated_at };
      lines = [view.last_error ?? "The case ended with an error."];
  }
  return [
    h("div", { class: "sheet-head" }, h("h2", { id: "action-title" }, "Outcome")),
    h(
      "div",
      { class: "outcome" },
      stamp({ ...mark, fresh }),
      h(
        "div",
        { class: "outcome-text" },
        lines.filter(Boolean).map((l) => h("p", null, l)),
        d
          ? h(
              "blockquote",
              { class: "quote" },
              h("p", null, d.reason),
              h("footer", null, `${DECISION[/** @type {keyof typeof DECISION} */ (d.decision)]?.done ?? d.decision} by ${d.reviewer_id}, review round ${d.review_cycle}`),
            )
          : null,
        step.action?.kind === "link"
          ? h(
              "div",
              { class: "decision-actions outcome-next" },
              h("a", { class: "button button-primary", href: step.action.href }, step.action.label),
              step.also?.kind === "link" ? h("a", { class: "button button-quiet", href: step.also.href }, step.also.label) : null,
            )
          : null,
      ),
    ),
  ];
}

/** Validation issues for a case that never reached reconciliation. @param {any} view */
function validationProblems(view) {
  const issues = Array.isArray(view.validation_errors) ? view.validation_errors : [];
  if (!issues.length) return h("p", { class: "sheet-sub" }, "This case has not been checked yet.");
  return h(
    "ul",
    { class: "issues" },
    issues.map((/** @type {any} */ i) =>
      h("li", null, h("code", null, i.path ?? i.loc ?? ""), " ", i.message ?? i.msg ?? recorded(i)),
    ),
  );
}

/** Heading facts, taken from whichever part of the view has them. @param {any} view */
function caseFacts(view) {
  const c = view.pending?.case ?? {};
  const r = view.reconciliation_result ?? {};
  const checks = Array.isArray(r.checks) ? r.checks : [];
  const value = (/** @type {string} */ id) => checks.find((/** @type {any} */ x) => x.check_id === id)?.invoice_value;
  const invoiceId = c.invoice_id ?? r.invoice_id ?? view.intake_id;
  const supplier = c.supplier_id ?? value("SUPPLIER_ID");
  const po = c.po_id ?? r.po_id;
  const version = c.po_version ?? r.po_version;
  const total = c.invoice_total ?? value("TOTAL");
  const currency = c.currency ?? r.currency;
  const parts = [
    supplier ? `From supplier ${supplier}` : "Supplier not known",
    po ? `against ${po}${version ? `, version ${version}` : ""}` : "with no purchase order found",
  ];
  const lede = `${parts.join(" ")}.${total ? ` Billed ${total}${currency ? ` ${currency}` : ""}.` : ""}`;
  return { invoiceId, lede };
}

/** @param {string} text */
function problem(text) {
  return h("div", { class: "problem" }, h("p", { class: "problem-title" }, text));
}

/** @param {unknown} error */
function apiProblem(error) {
  if (error instanceof ApiError) {
    return h(
      "div",
      { class: "problem" },
      h("p", { class: "problem-title" }, refusal(error.code) || "The worker refused this."),
      h("p", { class: "problem-detail" }, `${error.code}: ${error.message}`),
    );
  }
  return problem("Something went wrong.");
}

