import { h } from "../dom.js";
import { INVESTIGATION_STATUS, humanize } from "../vocabulary.js";

/** The label the PRD requires on any AI output shown to a reviewer (§32.7). */
export const AI_LABEL = "AI-generated suggestion — not verified";

/**
 * The AI investigation, set apart as a pencil note in the margin: it is advice, never part of
 * the record and never a decision. Facts cite the discrepancy IDs they rest on.
 * @param {any} investigation the workflow's InvestigationOutcome, or null
 */
export function marginNote(investigation) {
  if (!investigation) {
    return h(
      "aside",
      { class: "margin-note", dataset: { state: "none" }, "aria-label": AI_LABEL },
      h("p", { class: "margin-label" }, AI_LABEL),
      h("p", { class: "margin-empty" }, "No AI note for this case."),
    );
  }
  const status = investigation.status;
  const summary = investigation.summary;
  const label = investigation.label || AI_LABEL;

  if (status !== "COMPLETED" || !summary) {
    return h(
      "aside",
      { class: "margin-note", dataset: { state: "unavailable" }, "aria-label": label },
      h("p", { class: "margin-label" }, label),
      h(
        "p",
        { class: "margin-empty" },
        INVESTIGATION_STATUS[/** @type {keyof typeof INVESTIGATION_STATUS} */ (status)] ?? humanize(status),
        ". The checks and your decision do not depend on it.",
      ),
      investigation.error ? h("p", { class: "margin-fine" }, investigation.error) : null,
    );
  }

  const list = (/** @type {string} */ title, /** @type {unknown[]} */ items, /** @type {(x: any) => unknown} */ render) =>
    Array.isArray(items) && items.length
      ? h("section", { class: "margin-part" }, h("h3", null, title), h("ul", null, items.map((x) => h("li", null, render(x)))))
      : null;

  return h(
    "aside",
    { class: "margin-note", dataset: { state: "written" }, "aria-label": label },
    h("p", { class: "margin-label" }, label),
    h("p", { class: "margin-summary" }, summary.summary),
    list("What it read in the record", summary.facts, (f) => [
      f.statement,
      " ",
      h("span", { class: "margin-cite" }, (f.discrepancy_ids ?? []).join(", ")),
    ]),
    list("Possible explanations, unverified", summary.hypotheses, (x) => [
      x.statement,
      h("span", { class: "margin-confirm" }, `Would be confirmed by: ${x.would_be_confirmed_by}`),
    ]),
    list("Questions for you", summary.questions_for_reviewer, (q) => q),
    list("Suggested next steps", summary.suggested_next_steps, (s) => s),
    h(
      "p",
      { class: "margin-fine" },
      `Written by ${investigation.model ?? "an AI model"}`,
      investigation.latency_ms != null ? ` in ${(investigation.latency_ms / 1000).toFixed(1)} s` : "",
      ` with prompt ${investigation.prompt_version ?? "unknown"}.`,
    ),
  );
}
