import { h, mount } from "../dom.js";
import { clock, toDate } from "../format.js";
import { eventName } from "../vocabulary.js";

/** Bookkeeping events hidden unless asked for; they repeat what the other events say. */
const ROUTINE = new Set(["node_started", "node_completed", "state_transition"]);

/**
 * The audit record: every event in order, then the answers to the nine PRD §16 questions.
 * The record really is a sequence, so it is drawn as one.
 * @param {{ rows: any[], answers: Array<{ question: string, lines: string[] }> }} timeline
 */
export function record(timeline) {
  const rows = Array.isArray(timeline?.rows) ? timeline.rows : [];
  const routineCount = rows.filter((r) => ROUTINE.has(r.event)).length;
  let showRoutine = false;

  const list = h("ol", { class: "record" });
  const draw = () => {
    mount(
      list,
      rows
        .filter((r) => showRoutine || !ROUTINE.has(r.event))
        .map((r) =>
          h(
            "li",
            { class: "record-row", dataset: { actor: actorKind(r.actor), event: r.event } },
            h("time", { class: "record-time", datetime: toDate(r.time)?.toISOString() ?? r.time }, clock(r.time)),
            h(
              "div",
              { class: "record-body" },
              h("p", { class: "record-event" }, eventName(r.event), h("span", { class: "record-actor" }, ` by ${r.actor}`)),
              r.detail ? h("p", { class: "record-detail" }, r.detail) : null,
            ),
          ),
        ),
    );
  };
  draw();

  const toggle = routineCount
    ? h(
        "label",
        { class: "record-toggle" },
        h("input", {
          type: "checkbox",
          onChange: (/** @type {Event} */ e) => {
            showRoutine = /** @type {HTMLInputElement} */ (e.target).checked;
            draw();
          },
        }),
        ` Show ${routineCount} step-by-step entries`,
      )
    : null;

  const answers = Array.isArray(timeline?.answers) ? timeline.answers : [];

  return h(
    "div",
    { class: "record-wrap" },
    toggle,
    list,
    answers.length
      ? h(
          "details",
          { class: "audit-answers" },
          h("summary", null, "Answers to the nine audit questions"),
          h(
            "ol",
            { class: "audit-list" },
            answers.map((a) =>
              h(
                "li",
                null,
                h("h3", { class: "audit-question" }, a.question.replace(/^\d+\.\s*/, "")),
                h("ul", null, (a.lines ?? []).map((line) => h("li", null, line.replace(/^\s*-\s*/, "")))),
              ),
            ),
          ),
        )
      : null,
  );
}

/** @param {string} actor e.g. "human:dev.reviewer", "system", "llm" */
function actorKind(actor) {
  const a = String(actor || "");
  if (a.startsWith("human:")) return "human";
  if (a.includes("llm") || a.includes("ai")) return "ai";
  return "system";
}
