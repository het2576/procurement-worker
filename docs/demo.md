# Demo: the eight PRD §19 scenarios

The demo runs offline. It uses synthetic invoices and POs, the deterministic fake LLM and the
simulated AP system. It needs no API key, no network and no `.env`: the demo forces the fake
provider even if `.env` configures a real one.

## Run it

```bash
uv sync --all-extras --all-groups
uv run procurement-worker demo            # all eight scenarios, then a summary table
uv run procurement-worker demo 2          # one scenario
uv run procurement-worker demo --fresh    # replace files left by an earlier run
```

Each scenario runs in its own directory, `var/demo/<n>/`, with its own SQLite files. When it
finishes, the transcript ends with `RESULT: PASS`, or `RESULT: FAIL (<reason>)`, after checking the
expectations in PRD §36.2. The command exits with 1 if any scenario fails. A directory left by an
earlier run is never deleted silently: the command stops and asks for `--fresh`.

The files are kept, so you can look inside a scenario afterwards:

```bash
PW_WORKER_DB_PATH=var/demo/7/worker.sqlite3 PW_CHECKPOINT_DB_PATH=var/demo/7/checkpoints.sqlite3 \
  uv run procurement-worker list
PW_WORKER_DB_PATH=var/demo/7/worker.sqlite3 PW_CHECKPOINT_DB_PATH=var/demo/7/checkpoints.sqlite3 \
  uv run procurement-worker inspect <workflow_id>
```

| # | Scenario | Fixture | Must show |
|---|---|---|---|
| 1 | Exact match | invoice_1040 | `RECONCILED`, no review, no action |
| 2 | Quantity mismatch | invoice_1024 | discrepancy +10, labelled AI summary, `AWAITING_REVIEW` |
| 3 | Supplier mismatch | invoice_1026 | `BLOCKED`; approve refused; reject works |
| 4 | Missing PO | invoice_1027 | `PO_NOT_FOUND`; no PO fabricated; human resolution requested |
| 5 | LLM unavailable | invoice_1024 + transient script | investigation `UNAVAILABLE`; deterministic result intact; still routed to review |
| 6 | Duplicate event | invoice_1040 twice | one workflow; second intake reported as duplicate |
| 7 | Interrupted approval | invoice_1024 | a new service instance resumes the paused case; approve → `ACCEPTED`; earlier nodes not re-run |
| 8 | Duplicate execution attempt | invoice_1024 | second execution → `DUPLICATE_PREVENTED`; one ledger row |

## Transcript: scenario 2 (quantity mismatch)

```text
== Scenario 2 — Quantity mismatch (invoice_1024) ==
• Intake of invoice INV-1024: 100 units billed, PO-501 ordered 90.
    status AWAITING_REVIEW
    evidence: QUANTITY:INV-L1 QUANTITY_OVER: Line INV-L1 (ITEM-100): invoice quantity 100 vs PO quantity 90 (difference +10; amount impact 5000.00 INR).
    [ok] discrepancy QUANTITY_OVER, difference +10
• The AI investigation is advisory and labelled as such:
    AI-generated suggestion — not verified (investigation.v1, COMPLETED)
      Summary: Invoice INV-1024 was checked against PO-501 and has status DISCREPANCY. Findings: QUANTITY_OVER.
      Facts:
        - Line INV-L1 (ITEM-100): invoice quantity 100 vs PO quantity 90 (difference +10; amount impact 5000.00 INR). [QUANTITY:INV-L1]
      Hypotheses (unverified):
        - The delivered or invoiced quantity may differ from what was ordered. — would be confirmed by: A goods received note or a PO amendment.
    [ok] labelled AI summary present
    [ok] paused at AWAITING_REVIEW for a human
RESULT: PASS
```

## Transcript: scenario 7 (interrupted approval)

```text
== Scenario 7 — Interrupted approval (invoice_1024) ==
• Process A starts INV-1024; it pauses for review.
    status AWAITING_REVIEW
• Process A stops. Process B starts on the same files and the reviewer approves.
    status ACCEPTED
    node runs: intake_invoice×1, validate_invoice×1, fetch_purchase_order×1, validate_purchase_order×1, reconcile_records×1, classify_result×1, investigate_discrepancy×1, route_for_review×1, human_review×1, execute_approved_action×1, write_audit_event×1, complete_workflow×1
    [ok] resumed from the checkpoint → ACCEPTED
    [ok] earlier nodes not re-run
RESULT: PASS
```

## Two-minute talk track

**Problem (20 s).** Accounts payable teams compare every supplier invoice with its purchase order
before accepting it. Most invoices match. The ones that don't need a person, and they need the
evidence laid out: which field, which values, what difference, how much money. A worker that
guesses, or that acts without approval, is worse than no worker.

**Design (30 s).** The worker is a LangGraph state machine over typed state, persisted in SQLite
checkpoints. Validation, matching, totals, classification and routing are deterministic Python with
`Decimal` money and rules in `config/rules.toml` (run scenario 1, then 2). The LLM only writes a
labelled suggestion. Its output is schema-checked and grounding-checked, and nothing reads it to
make a decision (scenario 2's "AI-generated suggestion — not verified").

**The human gate (30 s).** A discrepancy pauses the graph with `interrupt()` and a review packet.
Approval is enforced twice: by the graph structure, and by a guard in the execution node that
re-reads the decision from the append-only `decisions` table. A blocked case cannot be approved by
anyone (scenario 3). A missing PO is reported, never invented (scenario 4).

**Failure handling (25 s).** An LLM outage leaves the deterministic result untouched (scenario 5).
A repeated intake event is ignored (scenario 6). A paused case survives a process restart and
resumes from its checkpoint without re-running earlier nodes (scenario 7). The simulated AP action
uses an idempotency key from the supplier and invoice number, so a second execution is a no-op
(scenario 8). Unknown outcomes are reconciled against the AP ledger, never retried blindly.

**Evaluation (15 s).** `procurement-worker eval` runs 32 fixed cases and reports each behaviour
separately: field accuracy, detection precision and recall, routing, approval enforcement, task
completion, duplicate prevention and failure recovery. Approval and duplicate prevention are hard
gates. Known limitations are listed in `docs/limitations.md`.
