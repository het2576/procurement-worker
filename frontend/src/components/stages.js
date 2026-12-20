import { h } from "../dom.js";
import { caseStages } from "../guidance.js";

const SPOKEN = {
  done: "done",
  current: "in progress",
  stopped: "stopped here",
  skipped: "skipped",
  todo: "not reached",
};

/**
 * The case's journey as four stages, so a person can see where it is and what comes next.
 * The stages are a real sequence, so they are numbered.
 * @param {any} view
 */
export function stages(view) {
  return h(
    "ol",
    { class: "stages", "aria-label": "Where this case is" },
    caseStages(view).map((s, i) =>
      h(
        "li",
        { class: "stage", dataset: { state: s.state }, "aria-current": s.state === "current" ? "step" : false },
        h("span", { class: "stage-mark", "aria-hidden": "true" }, s.state === "done" ? "✓" : s.state === "stopped" ? "!" : String(i + 1)),
        h(
          "span",
          { class: "stage-text" },
          h("span", { class: "stage-label" }, s.label),
          h("span", { class: "stage-note" }, s.note || SPOKEN[s.state]),
          h("span", { class: "visually-hidden" }, `, ${SPOKEN[s.state]}`),
        ),
      ),
    ),
  );
}
