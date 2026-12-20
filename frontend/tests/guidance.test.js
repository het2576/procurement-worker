import assert from "node:assert/strict";
import { test } from "node:test";

import { abilities, caseStages, isFinished, nextStep, nextWaiting } from "../src/guidance.js";
import { parseRoute, hrefFor } from "../src/router.js";
import { WORKFLOW_STATUS } from "../src/vocabulary.js";

const reviewer = { id: "dev.reviewer", display_name: "Dev Reviewer", role: "ap_reviewer", active: true, kind: "reviewer" };
const supervisor = { id: "dev.supervisor", display_name: "Dev Supervisor", role: "ap_supervisor", active: true, kind: "reviewer" };
const inactive = { id: "dev.inactive", display_name: "Former Reviewer", role: "ap_reviewer", active: false, kind: "reviewer" };
const operator = { id: "dev.operator", display_name: "Dev Operator", kind: "operator" };
const people = /** @type {any[]} */ ([inactive, supervisor, reviewer, operator]);

const states = (/** @type {any} */ view) => caseStages(view).map((s) => s.state);

test("stages: a case waiting for review is at the decision", () => {
  assert.deepEqual(states({ status: "AWAITING_REVIEW", reconciliation_result: {} }), ["done", "done", "current", "todo"]);
});

test("stages: a matched case skips the decision", () => {
  const stages = caseStages({ status: "RECONCILED", reconciliation_result: {} });
  assert.deepEqual(stages.map((s) => s.state), ["done", "done", "skipped", "done"]);
  assert.match(stages[2].note, /everything agreed/);
});

test("stages: an invalid invoice stops at reading", () => {
  assert.deepEqual(states({ status: "INVALID" }), ["stopped", "skipped", "skipped", "done"]);
});

test("stages: approved and rejected cases are closed", () => {
  assert.deepEqual(states({ status: "ACCEPTED", reconciliation_result: {}, decision: {} }), ["done", "done", "done", "done"]);
  assert.match(caseStages({ status: "REJECTED", reconciliation_result: {}, decision: {} })[3].note, /nothing sent/);
});

test("stages: a stopped case stops where it got to", () => {
  assert.deepEqual(states({ status: "ACTION_UNKNOWN", reconciliation_result: {}, decision: {} }), ["done", "done", "done", "stopped"]);
  assert.deepEqual(states({ status: "STALLED", reconciliation_result: {} }), ["done", "done", "stopped", "todo"]);
  assert.deepEqual(states({ status: "STALLED" }), ["done", "stopped", "todo", "todo"]);
});

test("stages: every status gives four stages with exactly one or no current stage", () => {
  for (const status of Object.keys(WORKFLOW_STATUS)) {
    const stages = caseStages({ status, reconciliation_result: {} });
    assert.equal(stages.length, 4);
    assert.ok(stages.filter((s) => s.state === "current").length <= 1, status);
  }
});

test("next step: an active reviewer is sent to the decision", () => {
  const step = nextStep({ view: { status: "AWAITING_REVIEW" }, me: /** @type {any} */ (reviewer), people, next: null });
  assert.equal(step.tone, "yours");
  assert.deepEqual(step.action, { kind: "scroll", label: "Go to the decision" });
});

test("next step: an operator is offered a switch to an active AP reviewer", () => {
  const step = nextStep({ view: { status: "AWAITING_REVIEW" }, me: /** @type {any} */ (operator), people, next: null });
  assert.equal(step.tone, "someone");
  assert.deepEqual(step.action, { kind: "switch", label: "Act as Dev Reviewer", personId: "dev.reviewer" });
});

test("next step: an inactive reviewer may still try, to see the refusal", () => {
  const step = nextStep({ view: { status: "AWAITING_REVIEW" }, me: /** @type {any} */ (inactive), people, next: null });
  assert.equal(step.action?.kind, "switch");
  assert.equal(step.also?.kind, "scroll");
});

test("next step: stopped cases point a reviewer to an operator", () => {
  const step = nextStep({ view: { status: "STALLED" }, me: /** @type {any} */ (reviewer), people, next: null });
  assert.deepEqual(step.action, { kind: "switch", label: "Act as Dev Operator", personId: "dev.operator" });
  const mine = nextStep({ view: { status: "ACTION_UNKNOWN" }, me: /** @type {any} */ (operator), people, next: null });
  assert.equal(mine.tone, "yours");
});

test("next step: a finished case points to the next waiting case, or to a new check", () => {
  const next = { invoiceId: "INV-1027", href: "#/cases/wf-2" };
  const step = nextStep({ view: { status: "ACCEPTED" }, me: /** @type {any} */ (reviewer), people, next });
  assert.deepEqual(step.action, { kind: "link", label: "Next: INV-1027", href: "#/cases/wf-2" });
  const none = nextStep({ view: { status: "REJECTED" }, me: /** @type {any} */ (reviewer), people, next: null });
  assert.equal(none.action?.kind === "link" && none.action.href, "#/new");
});

test("next step: a case being checked asks the person to wait", () => {
  assert.equal(nextStep({ view: { status: "IN_PROGRESS" }, me: null, people, next: null }).action, null);
});

test("abilities describe each kind of person", () => {
  assert.match(abilities(/** @type {any} */ (supervisor)), /correct data/);
  assert.doesNotMatch(abilities(/** @type {any} */ (reviewer)), /correct data/);
  assert.match(abilities(/** @type {any} */ (operator)), /Cannot decide/);
  assert.match(abilities(/** @type {any} */ (inactive)), /refuses/);
  assert.equal(abilities(null), "");
});

test("the next waiting case is the oldest one, never the current case", () => {
  const list = [
    { workflow_id: "a", status: "AWAITING_REVIEW", awaiting_since: "2026-12-20 10:00:00" },
    { workflow_id: "b", status: "AWAITING_REVIEW", awaiting_since: "2026-12-20 09:00:00" },
    { workflow_id: "c", status: "ACCEPTED" },
  ];
  assert.equal(nextWaiting(list)?.workflow_id, "b");
  assert.equal(nextWaiting(list, "b")?.workflow_id, "a");
  assert.equal(nextWaiting([list[2]]), null);
  assert.ok(isFinished("ACCEPTED") && !isFinished("AWAITING_REVIEW"));
});

test("guide and preselected-sample routes", () => {
  assert.deepEqual(parseRoute("#/guide"), { name: "guide" });
  assert.deepEqual(parseRoute("#/new/invoice_1024"), { name: "new", sample: "invoice_1024" });
  assert.equal(parseRoute("#/new/../etc").name, "missing");
  assert.equal(hrefFor({ name: "new", sample: "invoice_1001" }), "#/new/invoice_1001");
  assert.equal(hrefFor({ name: "guide" }), "#/guide");
});
