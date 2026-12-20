import { h } from "../dom.js";
import { choose } from "../session.js";

/**
 * "What to do now": one sentence and one button, placed where the person's eye lands after the
 * headline difference. Switching identity is offered when someone else has to act.
 * @param {import("../guidance.js").NextStep} step
 */
export function nextStepPanel(step) {
  return h(
    "section",
    { class: "next-step", dataset: { tone: step.tone }, "aria-labelledby": "next-step-title" },
    h(
      "div",
      { class: "next-step-text" },
      h("h2", { id: "next-step-title", class: "next-step-title" }, step.title),
      h("p", { class: "next-step-body" }, step.body),
    ),
    step.action || step.also
      ? h("div", { class: "next-step-actions" }, actionControl(step.action, true), actionControl(step.also, false))
      : null,
  );
}

/** @param {import("../guidance.js").StepAction | null} action @param {boolean} primary */
function actionControl(action, primary) {
  if (!action) return null;
  const cls = primary ? "button button-primary" : "button button-quiet";
  if (action.kind === "link") return h("a", { class: cls, href: action.href }, action.label);
  if (action.kind === "switch") {
    return h("button", { type: "button", class: cls, onClick: () => choose(action.personId) }, action.label);
  }
  return h("button", { type: "button", class: cls, onClick: goToAction }, action.label);
}

/** Bring the action sheet into view and put the cursor on its first control. */
export function goToAction() {
  const sheet = document.querySelector(".sheet-action");
  if (!sheet) return;
  sheet.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
  const first = /** @type {HTMLElement | null} */ (
    sheet.querySelector("input:not([disabled]), textarea:not([disabled]), button:not([disabled])")
  );
  first?.focus({ preventScroll: true });
}
