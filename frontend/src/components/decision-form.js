import { ApiError, api } from "../api.js";
import { h, mount } from "../dom.js";
import { identity, minReasonLength } from "../session.js";
import { CORRECTABLE_FIELDS, DECISION, refusal, roleName } from "../vocabulary.js";

const ORDER = ["APPROVE", "REJECT", "REQUEST_INFORMATION", "CORRECT_DATA"];

/**
 * The reviewer's decision. Options mirror `allowed_decisions` from the server so a person only
 * sees what their role may do; the server still checks everything and its refusal is shown.
 *
 * @param {{ view: any, pending: any, onDecided: (view: any, decision: string) => void,
 *   onStale: () => void }} props
 */
export function decisionForm({ view, pending, onDecided, onStale }) {
  const me = identity();
  const allowed = pending.allowed_decisions ?? {};
  const choices = ORDER.filter((d) => d in allowed);
  const caseName = pending.case?.invoice_id ?? view.workflow_id;
  const minLength = minReasonLength();

  const canChoose = (/** @type {string} */ d) =>
    me?.kind === "reviewer" && Array.isArray(allowed[d]) && allowed[d].includes(me.role ?? "");

  /** @type {string | null} */
  let chosen = null;
  /** @type {Array<{ field: string, new_value: string }>} */
  const corrections = [{ field: "", new_value: "" }];

  const status = h("div", { class: "form-status", role: "status", "aria-live": "polite" });
  const reason = /** @type {HTMLTextAreaElement} */ (
    h("textarea", {
      id: "decision-reason",
      name: "reason",
      rows: "4",
      maxlength: "2000",
      "aria-describedby": "decision-reason-help",
      required: true,
    })
  );
  const correctionArea = h("div", { class: "corrections", hidden: true });
  const actions = h("div", { class: "decision-actions" });

  const lineIds = lineScopes(view);
  const fieldOptions = [
    ...CORRECTABLE_FIELDS,
    ...lineIds.map((id) => ({ value: `line_items[${id}].item_id`, label: `Item ID on line ${id}` })),
  ];

  const drawCorrections = () => {
    mount(
      correctionArea,
      h("p", { class: "field-help" }, "Each correction replaces one value on the invoice, which is then checked again."),
      corrections.map((c, i) =>
        h(
          "div",
          { class: "correction-row" },
          h(
            "label",
            { class: "field-label", for: `correction-field-${i}` },
            "Field",
            h(
              "select",
              {
                id: `correction-field-${i}`,
                onChange: (/** @type {Event} */ e) => {
                  c.field = /** @type {HTMLSelectElement} */ (e.target).value;
                },
              },
              h("option", { value: "", selected: !c.field }, "Choose a field"),
              fieldOptions.map((f) => h("option", { value: f.value, selected: c.field === f.value }, f.label)),
            ),
          ),
          h(
            "label",
            { class: "field-label", for: `correction-value-${i}` },
            "New value",
            h("input", {
              id: `correction-value-${i}`,
              type: "text",
              value: c.new_value,
              autocomplete: "off",
              onInput: (/** @type {Event} */ e) => {
                c.new_value = /** @type {HTMLInputElement} */ (e.target).value;
              },
            }),
          ),
          corrections.length > 1
            ? h(
                "button",
                {
                  type: "button",
                  class: "link-button",
                  onClick: () => {
                    corrections.splice(i, 1);
                    drawCorrections();
                  },
                },
                "Remove",
              )
            : null,
        ),
      ),
      h(
        "button",
        {
          type: "button",
          class: "link-button",
          onClick: () => {
            corrections.push({ field: "", new_value: "" });
            drawCorrections();
          },
        },
        "Add another correction",
      ),
    );
  };

  const drawActions = () => {
    const spec = chosen ? DECISION[/** @type {keyof typeof DECISION} */ (chosen)] : null;
    mount(
      actions,
      h(
        "button",
        { type: "submit", class: "button button-primary", disabled: !chosen, dataset: { decision: chosen ?? "" } },
        spec ? spec.action : "Choose a decision",
      ),
    );
  };

  const showProblem = (/** @type {unknown} */ error) => {
    if (error instanceof ApiError) {
      mount(
        status,
        h(
          "div",
          { class: "problem" },
          h("p", { class: "problem-title" }, refusal(error.code) || "The worker refused this decision."),
          h("p", { class: "problem-detail" }, `${error.code}: ${error.message}`),
        ),
      );
      if (error.code === "NOT_AWAITING" || error.code === "STALE_CYCLE") onStale();
    } else {
      mount(status, h("div", { class: "problem" }, h("p", { class: "problem-title" }, "Something went wrong.")));
    }
  };

  const payload = () => {
    /** @type {{ decision: string, reason: string, review_cycle: number, corrections?: any[] }} */
    const body = { decision: /** @type {string} */ (chosen), reason: reason.value.trim(), review_cycle: pending.review_cycle };
    if (chosen === "CORRECT_DATA") {
      body.corrections = corrections
        .filter((c) => c.field && c.new_value.trim())
        .map((c) => ({ field: c.field, new_value: c.new_value.trim() }));
    }
    return body;
  };

  const confirm = () => {
    const spec = DECISION[/** @type {keyof typeof DECISION} */ (chosen)];
    const yes = h("button", { type: "button", class: "button button-primary", dataset: { decision: chosen ?? "" } }, `Confirm: ${spec.action.toLowerCase()}`);
    const back = h("button", { type: "button", class: "button button-quiet" }, "Go back");
    mount(
      actions,
      h(
        "div",
        { class: "confirm" },
        h(
          "p",
          { class: "confirm-question" },
          `${spec.action} for ${caseName}, as ${me?.display_name}? Your decision and reason are recorded permanently.`,
        ),
        h("div", { class: "confirm-buttons" }, yes, back),
      ),
    );
    back.addEventListener("click", () => {
      drawActions();
      reason.focus();
    });
    yes.addEventListener("click", async () => {
      yes.setAttribute("disabled", "");
      back.setAttribute("disabled", "");
      yes.textContent = "Recording…";
      try {
        const next = await api.decide(view.workflow_id, /** @type {string} */ (me?.id), payload());
        onDecided(next, /** @type {string} */ (chosen));
      } catch (error) {
        drawActions();
        showProblem(error);
      }
    });
    yes.focus();
  };

  const options = choices.map((d) => {
    const spec = DECISION[/** @type {keyof typeof DECISION} */ (d)];
    const enabled = canChoose(d);
    const roles = (allowed[d] ?? []).map(roleName).join(" or ");
    return h(
      "label",
      { class: "choice", dataset: { decision: d, enabled: String(enabled) } },
      h("input", {
        type: "radio",
        name: "decision",
        value: d,
        disabled: !enabled,
        onChange: () => {
          chosen = d;
          correctionArea.hidden = d !== "CORRECT_DATA";
          if (d === "CORRECT_DATA") drawCorrections();
          mount(status);
          drawActions();
        },
      }),
      h(
        "span",
        { class: "choice-text" },
        h("span", { class: "choice-label" }, spec.label),
        h("span", { class: "choice-hint" }, enabled ? spec.hint : `Only an ${roles} can do this.`),
      ),
    );
  });

  const who =
    me?.kind === "reviewer"
      ? `Deciding as ${me.display_name}, ${roleName(me.role ?? "")}. Review round ${pending.review_cycle}.`
      : "Operators cannot decide cases. Choose a reviewer under Acting as.";

  const recommendation = pending.proposed_action?.recommendation;

  const form = h(
    "form",
    {
      class: "decision",
      novalidate: true,
      onSubmit: (/** @type {Event} */ e) => {
        e.preventDefault();
        mount(status);
        if (!chosen) return;
        if (reason.value.trim().length < minLength) {
          mount(status, h("div", { class: "problem" }, h("p", { class: "problem-title" }, `Write a reason of at least ${minLength} characters.`)));
          reason.focus();
          return;
        }
        confirm();
      },
    },
    h("p", { class: "decision-who" }, who),
    recommendation ? h("p", { class: "decision-recommendation" }, recommendation) : null,
    h("fieldset", { class: "choices" }, h("legend", { class: "visually-hidden" }, "Decision"), options),
    correctionArea,
    h(
      "div",
      { class: "field" },
      h("label", { class: "field-label", for: "decision-reason" }, "Reason"),
      reason,
      h(
        "p",
        { class: "field-help", id: "decision-reason-help" },
        `At least ${minLength} characters. It is stored with your decision. For “Ask for information”, write the question.`,
      ),
    ),
    status,
    actions,
  );
  drawActions();
  return form;
}

/** Line IDs that appear in this case's checks, for item-ID corrections. @param {any} view */
function lineScopes(view) {
  const checks = view.reconciliation_result?.checks ?? [];
  /** @type {Set<string>} */
  const ids = new Set();
  for (const c of checks) if (c.scope && c.scope !== "HEADER") ids.add(String(c.scope));
  return [...ids].sort();
}
