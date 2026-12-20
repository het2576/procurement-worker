import assert from "node:assert/strict";
import { test } from "node:test";

import { ACTOR_HEADER, ApiError, REVIEWER_HEADER, api, errorFrom, request } from "../src/api.js";

/** A fake fetch that records calls and answers with a fixed status and body. */
function fakeFetch(status, body) {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    return new Response(body === undefined ? "" : JSON.stringify(body), { status });
  };
  return { impl, calls };
}

test("server errors become ApiError with the server's code and message", () => {
  const error = errorFrom(403, { error: { code: "NOT_ALLOWED", message: "no", status: "X" } });
  assert.ok(error instanceof ApiError);
  assert.equal(error.status, 403);
  assert.equal(error.code, "NOT_ALLOWED");
  assert.equal(error.message, "no");
  assert.deepEqual(error.extra, { status: "X" });
  assert.equal(errorFrom(502, null).code, "HTTP_502");
});

test("request returns parsed JSON and throws on error statuses", async () => {
  const ok = fakeFetch(200, { a: "1.10" });
  assert.deepEqual(await request("/x", { fetchImpl: ok.impl }), { a: "1.10" });
  assert.equal(ok.calls[0].init.method, "GET");
  assert.equal(ok.calls[0].init.headers.Accept, "application/json");
  assert.equal("Content-Type" in ok.calls[0].init.headers, false);

  const refused = fakeFetch(409, { error: { code: "NOT_AWAITING", message: "moved on" } });
  await assert.rejects(request("/x", { fetchImpl: refused.impl }), (e) => e.code === "NOT_AWAITING");
});

test("an unreachable server is reported as NETWORK", async () => {
  const down = async () => {
    throw new TypeError("fetch failed");
  };
  await assert.rejects(request("/x", { fetchImpl: down }), (e) => e.code === "NETWORK" && e.status === 0);
});

test("a non-JSON answer is reported, not parsed", async () => {
  const html = async () => new Response("<html>", { status: 200 });
  await assert.rejects(request("/x", { fetchImpl: html }), (e) => e.code === "BAD_RESPONSE");
});

test("decisions send the reviewer in the dev header, never in the body", async () => {
  const seen = [];
  globalThis.fetch = async (url, init) => {
    seen.push({ url, init });
    return new Response("{}", { status: 200 });
  };
  await api.decide("wf-1", "dev.reviewer", { decision: "APPROVE", reason: "r".repeat(12), review_cycle: 1 });
  const { url, init } = seen[0];
  assert.equal(url, "/workflows/wf-1/decision");
  assert.equal(init.method, "POST");
  assert.equal(init.headers[REVIEWER_HEADER], "dev.reviewer");
  assert.equal("reviewer_id" in JSON.parse(init.body), false);

  await api.resume("wf-1", "dev.operator");
  assert.equal(seen[1].init.headers[ACTOR_HEADER], "dev.operator");
  assert.equal(seen[1].init.body, "{}");
});

test("a pasted invoice is sent exactly as written, so numbers are not re-encoded", async () => {
  const seen = [];
  globalThis.fetch = async (url, init) => {
    seen.push(init.body);
    return new Response('{"workflow_id": "wf-2", "status": "INVALID", "created": true}', { status: 201 });
  };
  const raw = '{"invoice_id": "INV-1", "total_amount": 500.10, "tax_amount": 0.00}';
  await api.start("intake-1", raw);
  assert.equal(seen[0], `{"intake_id": "intake-1", "invoice": ${raw}}`);
  assert.ok(seen[0].includes("500.10") && seen[0].includes("0.00"));
});

test("path parts are encoded", async () => {
  const seen = [];
  globalThis.fetch = async (url) => {
    seen.push(url);
    return new Response("{}", { status: 200 });
  };
  await api.workflow("wf/../x");
  await api.sample("../config");
  assert.deepEqual(seen, ["/workflows/wf%2F..%2Fx", "/dev/sample-invoices/..%2Fconfig"]);
});
