import assert from "node:assert/strict";
import { test } from "node:test";

import {
  ago,
  count,
  direction,
  intakeId,
  isDecimalString,
  recorded,
  scopeLabel,
  signed,
  spelled,
  toDate,
} from "../src/format.js";

test("signed differences keep the recorded digits and use a real minus", () => {
  assert.equal(signed("20.00"), "+20.00");
  assert.equal(signed("-10"), "\u221210");
  assert.equal(signed("0.00"), "0.00");
  assert.equal(signed("-0.00"), "-0.00");
  assert.equal(signed("5000.00"), "+5000.00");
  assert.equal(signed("abc"), "abc");
  assert.equal(signed(null), "");
});

test("money is never turned into a JavaScript number", () => {
  // Digits that a float would round or reformat must survive exactly.
  assert.equal(signed("0.10"), "+0.10");
  assert.equal(signed("12345678901234567890.01"), "+12345678901234567890.01");
  assert.equal(recorded("46800.00"), "46800.00");
  assert.equal(recorded("1e3"), "1e3");
});

test("direction reads the sign of decimal strings only", () => {
  assert.equal(direction("20.00"), 1);
  assert.equal(direction("-5"), -1);
  assert.equal(direction("0"), 0);
  assert.equal(direction("n/a"), 0);
  assert.equal(direction(5), 0);
  assert.equal(isDecimalString("1."), false);
});

test("recorded values read plainly", () => {
  assert.equal(recorded(null), "not given");
  assert.equal(recorded(""), "not given");
  assert.equal(recorded(["L1", "L2"]), "L1, L2");
  assert.equal(recorded([]), "none");
  assert.equal(recorded("SUP-001"), "SUP-001");
});

test("scope labels", () => {
  assert.equal(scopeLabel("HEADER"), "");
  assert.equal(scopeLabel(null), "");
  assert.equal(scopeLabel("INV-L1"), "line INV-L1");
});

test("timeline times without a zone are read as UTC", () => {
  assert.equal(toDate("2026-12-20 06:44:00")?.toISOString(), "2026-12-20T06:44:00.000Z");
  assert.equal(toDate("2026-12-20T06:44:00+00:00")?.toISOString(), "2026-12-20T06:44:00.000Z");
  assert.equal(toDate("not a date"), null);
  assert.equal(toDate(null), null);
});

test("ago describes waiting time", () => {
  const now = Date.parse("2026-12-20T12:00:00Z");
  assert.equal(ago("2026-12-20T11:59:50Z", now), "just now");
  assert.equal(ago("2026-12-20T11:55:00Z", now), "5 min ago");
  assert.equal(ago("2026-12-20T11:00:00Z", now), "1 hour ago");
  assert.equal(ago("2026-12-20T09:00:00Z", now), "3 hours ago");
  assert.equal(ago("2026-12-19T12:00:00Z", now), "yesterday");
  assert.equal(ago("2026-12-20 11:55:00", now), "5 min ago");
  assert.equal(ago(null, now), "");
});

test("counts and spelled numbers", () => {
  assert.equal(count(1, "check"), "1 check");
  assert.equal(count(13, "check"), "13 checks");
  assert.equal(spelled(0), "No");
  assert.equal(spelled(3), "Three");
  assert.equal(spelled(12), "12");
});

test("intake IDs are slugged and suffixed", () => {
  assert.equal(intakeId("INV-1024", () => 0), "desk-inv-1024-0000");
  assert.match(intakeId("INV 1024!"), /^desk-inv-1024-[0-9a-z]{4}$/);
  assert.match(intakeId(""), /^desk-invoice-[0-9a-z]{4}$/);
});
