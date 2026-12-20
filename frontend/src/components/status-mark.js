import { h } from "../dom.js";
import { statusTone, workflowStatus } from "../vocabulary.js";

/**
 * A workflow status as a small filled mark. Colour is never the only signal: the words are
 * always present.
 * @param {string} status e.g. "AWAITING_REVIEW"
 * @param {{ escalated?: boolean }} [options]
 */
export function statusMark(status, options = {}) {
  return h(
    "span",
    { class: "status-mark", dataset: { tone: statusTone(status) }, title: status },
    workflowStatus(status),
    options.escalated ? h("span", { class: "status-mark-flag" }, "overdue") : null,
  );
}
