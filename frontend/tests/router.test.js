import assert from "node:assert/strict";
import { test } from "node:test";

import { caseHref, hrefFor, parseRoute } from "../src/router.js";
import { sortForTray } from "../src/store.js";
import {
  DECISION,
  REFUSAL,
  TRAY_GROUPS,
  WORKFLOW_STATUS,
  checkName,
  discrepancyName,
  eventName,
  humanize,
} from "../src/vocabulary.js";

test("routes", () => {
  assert.deepEqual(parseRoute(""), { name: "home" });
  assert.deepEqual(parseRoute("#/"), { name: "home" });
  assert.deepEqual(parseRoute("#/new"), { name: "new" });
  assert.deepEqual(parseRoute("#/cases/wf-79e1-abc"), { name: "case", id: "wf-79e1-abc" });
  assert.deepEqual(parseRoute("#/cases/wf-1/"), { name: "case", id: "wf-1" });
  assert.equal(parseRoute("#/cases/<script>").name, "missing");
  assert.equal(parseRoute("#/elsewhere").name, "missing");
  assert.equal(caseHref("wf-1"), "#/cases/wf-1");
  assert.equal(hrefFor({ name: "new" }), "#/new");
});

test("every workflow status has a tray group and a label", () => {
  const grouped = TRAY_GROUPS.flatMap((g) => g.statuses);
  for (const status of Object.keys(WORKFLOW_STATUS)) {
    assert.ok(grouped.includes(status), `${status} is in a tray group`);
  }
  assert.equal(new Set(grouped).size, grouped.length, "no status is in two groups");
});

test("unknown codes still read as words", () => {
  assert.equal(humanize("SOME_NEW_CODE"), "Some new code");
  assert.equal(checkName("BRAND_NEW_CHECK"), "Brand new check");
  assert.equal(discrepancyName("QUANTITY_OVER"), "More units billed than ordered");
  assert.equal(eventName("po_fetched"), "Purchase order fetched");
  assert.equal(eventName(""), "");
});

test("each decision has one verb from button to confirmation", () => {
  for (const spec of Object.values(DECISION)) {
    assert.ok(spec.label && spec.hint && spec.action && spec.done);
  }
  assert.ok(REFUSAL.NOT_ALLOWED && REFUSAL.UNKNOWN_REVIEWER && REFUSAL.IMPERSONATION);
});

test("the tray puts the longest wait first", () => {
  const sorted = sortForTray([
    { workflow_id: "b", awaiting_since: "2026-12-20T10:00:00Z" },
    { workflow_id: "a", awaiting_since: "2026-12-20T09:00:00Z" },
    { workflow_id: "c", updated_at: "2026-12-20T11:00:00Z" },
  ]);
  assert.deepEqual(
    sorted.map((w) => w.workflow_id),
    ["a", "b", "c"],
  );
});
