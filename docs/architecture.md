# Architecture

This document explains how the Procurement Digital Worker is built and why. The authoritative
specification is `PRD.md` Part II (§22–§36). Decisions taken during the build are logged in §22.2.

## 1. Principle: workflow first, bounded LLM

The worker is one LangGraph state machine, not a set of agents (PRD §9.1). Each step is an
explicit node, every route is a pure function of the state, and the whole graph is visible in
`docs/graph.md`. Language understanding is needed in exactly one place: summarising a discrepancy
for the reviewer. That is the only LLM call, and its output is advisory.

| Authoritative (deterministic Python) | Advisory (LLM) |
|---|---|
| Parsing and validation (`validation.py`) | A summary, facts and hypotheses for the reviewer (`investigation.py`) |
| Matching, money arithmetic, tolerances, discrepancies (`reconciliation.py`, `money.py`) | |
| Classification into `MATCHED` / `DISCREPANCY` / `BLOCKED` / … and routing (`graph.py`) | |
| Who may decide what (`approval.py`, `config/rules.toml`) | |
| Whether an action may run, and running it once (`execution.py`) | |

The LLM output is written only to `state["investigation"]`. The node asserts that it writes
nothing else apart from its route reason and audit event IDs (`INVESTIGATION_WRITABLE`). No
routing function, guard or permission check reads that field.

## 2. Components

| Component | Responsibility |
|---|---|
| `money.py`, `models.py`, `errors.py` | `Decimal` arithmetic with configured rounding; frozen Pydantic models; the error taxonomy (only `TransientError` is retried) |
| `ingestion.py`, `validation.py` | JSON parsed with `parse_float=Decimal`; schema errors vs missing fields (`INVALID_INPUT` vs `INCOMPLETE_DATA`) |
| `reconciliation.py` | Rule catalog R-00…R-14: compare invoice and PO, produce evidence-backed `Discrepancy` records, classify |
| `approval.py` | Review packet, allowed decisions per status and role, decision validation (§30.5), data corrections |
| `llm.py`, `prompts.py`, `investigation.py` | Provider adapters (Anthropic, OpenAI-compatible) and fakes; a versioned prompt; output parsing, schema and grounding checks; retries and timeouts |
| `execution.py` | The approval guard; the idempotent `ACCEPT_FOR_PROCESSING` action against a simulated AP system; fault injection |
| `audit.py`, `db.py`, `repository.py` | Append-only audit log (SQLite triggers refuse UPDATE/DELETE); schema; intakes, workflows, decisions, actions |
| `state.py`, `nodes.py`, `graph.py` | Typed graph state; node functions wrapped with audit and retry; conditional edges; the SQLite checkpointer with a deserialisation allowlist |
| `service.py` | `WorkflowService`: the only code that invokes the graph (start, decide, provide information, recover, reconcile actions, SLA sweep) |
| `observability.py` | JSON logs with workflow and correlation IDs; timeline; answers to the PRD §16 questions |
| `evaluation.py` | 32-case evaluation, per-behaviour metrics, report |
| `main.py`, `api.py` | Typer CLI and FastAPI, both thin layers over `WorkflowService` |
| `frontend/` (outside the package) | Reviewer dashboard: static HTML, CSS and ES modules, served by `api.py` at `/`. A client of the HTTP API only; it holds no business rules and never imports Python code |

Dependencies point one way (PRD §23): `money`/`models`/`errors` ← `ingestion`/`validation`/
`reconciliation` ← `approval`/`investigation`/`execution`/`audit` ← `nodes` ← `graph` ← `service`
← `main`/`api` ← `frontend/` (over HTTP). The domain modules never import LangGraph, the database
or an LLM SDK, and the dashboard reaches the system only through the same API as any other client.

## 3. Data flow for one invoice

1. **Intake.** `service.start(intake_id, payload)` stores the raw payload and its SHA-256 in
   `intakes`. The workflow ID is `uuid5(namespace, intake_id)`, so a repeated intake maps to the
   same workflow and is ignored (`duplicate_intake_ignored`). The same intake ID with a different
   payload raises `IntakeConflictError`.
2. **Validate → fetch PO → validate PO → reconcile → classify.** Each node records
   `node_started` / `node_completed` (with `duration_ms` and a `route_reason`) and its domain
   event (`invoice_validated`, `po_fetched`, `reconciliation_completed`, …). A missing PO is
   reported as `PO_NOT_FOUND`; nothing is fabricated.
3. **Investigate (only for discrepancies).** The case data is minimised (§32.3). Untrusted document
   text is escaped and fenced inside the prompt. The answer must be valid JSON and match the
   schema; every number and identifier in it must appear in the case data; decision language is
   rejected. Failure (timeout, outage, invalid output) is recorded and the workflow carries on.
4. **Review.** `human_review` builds the packet and calls `interrupt()`. The workflow is now
   `AWAITING_REVIEW`, checkpointed and durable across restarts.
5. **Decision.** The service validates the decision, compare-and-sets `AWAITING_REVIEW →
   IN_PROGRESS`, appends it to `decisions`, then resumes the graph with it. `APPROVE` →
   `execute_approved_action`; `REJECT` → outcome; `REQUEST_INFORMATION` → `await_information`;
   `CORRECT_DATA` → a new invoice version, re-validated from the start.
6. **Execute.** Guard, stale-evidence check, then the idempotent simulated AP call.
7. **Outcome.** `write_audit_event` records `case_outcome`; the workflow ends `ACCEPTED`,
   `REJECTED`, `RECONCILED`, `INVALID` or `FAILED`.

## 4. The human-approval boundary

Approval is enforced in two independent places (CLAUDE.md rule 5):

- **Structure.** In the graph, every path from START to `execute_approved_action` passes through
  `human_review`, which only routes there for a recorded `APPROVE`. The acceptance test for AC-10
  checks this on the compiled graph.
- **Guard.** `execute_approved_action` checks, every time it runs (§31.3):
  1. the decision is `APPROVE` and the approval status is `APPROVED`;
  2. the decision belongs to this workflow;
  3. the decision exists in the `decisions` table and is identical to the stored row;
  4. the reviewer is still registered, active and allowed to approve this status;
  5. the reconciliation status is approvable.

The guard exists because graph state can be forged: `graph.update_state(..., as_node=
"human_review")` or a hand-built `Command(resume=...)`. Only the service writes to `decisions`,
and only after a validated submission. `human_review` itself re-validates any resume value and
refuses one that has no matching row (`UNRECORDED`). Both paths are covered by tests.

Approval is also tied to the evidence. Just before executing, the node re-reads the PO. If its
version changed since review, the approval is `VOIDED`, nothing is executed, and the case is
reconciled again (D-04).

## 5. Idempotency and recovery

| Risk | Mechanism |
|---|---|
| Repeated intake event | Deterministic workflow ID + `intakes` primary key + payload hash comparison |
| Node re-run after a crash or resume | Audit dedupe keys built from LangGraph's `task_id`; nodes that `interrupt()` perform no side effects before the call |
| Concurrent decisions | Compare-and-set on the workflow status; `UNIQUE(workflow_id, review_cycle)` on `decisions` |
| Same invoice accepted twice | Idempotency key = `sha256("ACCEPT_FOR_PROCESSING|supplier|invoice")`, unique in `actions` and in the AP ledger |
| AP call times out after committing | The action becomes `UNKNOWN` and the workflow `ACTION_UNKNOWN`. An operator reconciles it by looking the key up in the AP ledger: found → `SUCCEEDED`, not found → retried. It is never retried blindly. |
| Transient database or provider errors | `RetryPolicy` on `TransientError` (3 attempts, exponential backoff with jitter); the LLM client has its own bounded retries |
| Retries exhausted | The workflow is marked `STALLED` with the error. `recover` resumes the pending tasks from the last checkpoint, and completed nodes are not re-run. |
| Review never happens | `sweep-overdue` escalates (flag plus event). Nothing is decided automatically (D-18). |

Checkpoints are written with `durability="sync"`, so a decision acknowledged to the reviewer is
on disk.

## 6. Trade-offs and rejected alternatives

| Alternative | Why it was rejected | What would change the decision |
|---|---|---|
| **Multi-agent design** (extractor, matcher, approver agents) | There is one task with one language-understanding step. More agents would add hand-offs, prompts and failure modes without a distinct responsibility for each (PRD §4, §9.1). | Unstructured documents (PDF/OCR extraction) that need their own bounded step |
| **LLM-computed totals or matching** | Not reproducible, not auditable, and it cannot be trusted with money. `Decimal` rules give the same answer every time, with evidence. | Never, for authoritative values |
| **`Command`-based routing** (nodes returning `goto`) | It hides control flow inside node bodies. Conditional edges with pure routing functions keep every route in the compiled graph, where it can be drawn, tested and checked structurally (AC-10). | — |
| **JSON-only graph state** | Typed Pydantic state is easier to reason about. The checkpoint deserialisation risk is closed with an explicit allowlist (D-16). | A serializer change that makes the allowlist hard to maintain |
| **Postgres and a job queue** | A single process on SQLite meets the MVP's needs with no infrastructure (D-17). The API serialises calls with a lock. | Several workers or real throughput: Postgres checkpointer, a queue, row-level locks |
| **LangChain for LLM calls** | A small `LLMClient` protocol over the direct SDKs has fewer moving parts and keeps the core provider-neutral (D-14). | Many providers or tracing integrations |
| **Description-based line matching** | It is fuzzy, i.e. guessing (D-01). | Real data where item IDs are often missing, and then only with reviewer confirmation |

The known consequences of these choices are listed in `docs/limitations.md`.
