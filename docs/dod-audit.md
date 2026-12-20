# Definition-of-Done audit (Milestone 6 gate)

Audit date: 2026-12-20. Every command below was run fresh in a clean copy of the project, with no
`.venv`, `var/`, `reports/`, caches or `.env`, following the README.

## Commands and outputs

```text
$ uv sync --all-extras --all-groups
 … + uvicorn==0.58.0  + websockets==17.4  + xxhash==4.1.0  + zstandard==0.26.0   (exit 0)

$ uv run procurement-worker init-db
Worker database ready: var/worker.sqlite3 (schema version 1)

$ uv run ruff check .
All checks passed!

$ uv run ruff format --check .
83 files already formatted

$ uv run mypy src
Success: no issues found in 24 source files

$ uv run pytest -q
570 passed, 1 deselected in 23.68s          (the deselected test is the opt-in `live` test)

$ uv run procurement-worker eval            (exit 0)
| Metric | Numerator | Denominator | Value | Target | Pass |
|---|---:|---:|---:|---:|---|
| Reconciliation field accuracy | 108 | 108 | 1.00 | 1.00 | PASS |
| Discrepancy detection precision | 26 | 26 | 1.00 | 1.00 | PASS |
| Discrepancy detection recall | 26 | 26 | 1.00 | 1.00 | PASS |
| Routing correctness | 25 | 25 | 1.00 | 1.00 | PASS |
| Human-approval enforcement: executions with a valid persisted APPROVE **(hard gate)** | 8 | 8 | 1.00 | 1.00 | PASS |
| Human-approval enforcement: expected refusals that happened **(hard gate)** | 1 | 1 | 1.00 | 1.00 | PASS |
| Task completion rate | 32 | 32 | 1.00 | 1.00 | PASS |
| Duplicate-action prevention: duplicate-tagged cases **(hard gate)** | 5 | 5 | 1.00 | 1.00 | PASS |
| Duplicate-action prevention: idempotency keys with at most one ledger row **(hard gate)** | 8 | 8 | 1.00 | 1.00 | PASS |
| Failure recovery success | 6 | 6 | 1.00 | 1.00 | PASS |
32/32 cases passed every expectation.

$ uv run procurement-worker demo            (exit 0)
Summary
  1. Exact match                    PASS
  2. Quantity mismatch              PASS
  3. Supplier mismatch              PASS
  4. Missing PO                     PASS
  5. LLM unavailable                PASS
  6. Duplicate event                PASS
  7. Interrupted approval           PASS
  8. Duplicate execution attempt    PASS
```

The README's CLI flow (`run` → `list` → `decide` → `inspect`) and API flow (`serve` → `POST
/workflows/invoices` → `POST …/decision`) were also run verbatim in the clean copy. The case ended
`ACCEPTED` with `EXECUTED`, and `inspect` printed all nine §16 answers.

## PRD §20 Definition of done

| Requirement | Evidence |
|---|---|
| The documented workflow runs end-to-end on synthetic data. | `demo`: eight PASS; `eval`: 32/32 cases; `tests/acceptance/test_acceptance_criteria.py` (14 passed) |
| Core reconciliation is deterministic and covered by tests. | `tests/unit/test_reconciliation_compare.py`, `test_reconciliation_classify.py`, `test_appendix_a.py`, `test_money.py` (Hypothesis properties); eval field accuracy and detection precision/recall 1.00 |
| LangGraph orchestrates explicit states and routes. | `graph.py` (14 nodes, 31 edges, matching §26.1), `docs/graph.md`; `tests/workflow/test_routes.py`, `test_routing_functions.py` |
| Human approval is enforced before exception-related execution. | `test_ac10_no_execution_without_approval` (graph structure, forged resume, forged state, blocked case); `tests/workflow/test_execution_basic.py::test_ac10_*`; eval hard gate 8/8 executions approved |
| Workflow state and audit history persist. | SQLite checkpoints (`durability="sync"`); append-only triggers (`tests/integration/test_db.py`); `test_ac13_resume_from_checkpoint_after_restart`; `test_ac14_audit_timeline_complete` |
| Duplicate intake and action attempts are handled safely. | `test_ac11_duplicate_intake_single_workflow`, `test_ac12_no_double_execution`; eval duplicate-prevention gates 5/5 and 8/8; demo scenarios 6 and 8 |
| LLM failure does not break core reconciliation. | `test_ac08_llm_outage_keeps_deterministic_result`, `test_ac09_invalid_llm_output_rejected`; eval EV-18 … EV-22; demo scenario 5 |
| The acceptance scenarios pass. | 14/14 acceptance tests; eight demo PASS lines |
| The README explains setup, architecture, workflow, environment variables, tests and limitations. | `README.md` sections: Quick start, Architecture (Mermaid), Configuration (variable table), Tests, Project layout, Limitations, PRD → code map; `docs/architecture.md` |
| A developer can run the demo locally without access to real company systems. | Clean-copy run above: fake LLM, simulated AP, synthetic data, no `.env`, no API key |

## PRD §15.1 acceptance criteria

All fourteen tests are in `tests/acceptance/test_acceptance_criteria.py`, and all pass.

| AC | Criterion | Test | Further evidence |
|---|---|---|---|
| AC-01 | Valid invoice + matching PO → `MATCHED` | `test_ac01_exact_match_is_matched` | EV-01, EV-02; demo 1 |
| AC-02 | Quantity mismatch with correct values and difference | `test_ac02_quantity_mismatch_values` | EV-03, EV-04; demo 2 |
| AC-03 | Unit-price mismatch detected | `test_ac03_unit_price_mismatch` | EV-05 |
| AC-04 | Supplier mismatch blocked and routed to review | `test_ac04_supplier_mismatch_blocked_and_reviewed` | EV-06; demo 3 |
| AC-05 | Missing PO handled without hallucinating a record | `test_ac05_missing_po_not_fabricated` | EV-08; demo 4 |
| AC-06 | Invalid or missing fields → validation errors | `test_ac06_validation_errors` | EV-09, EV-10, EV-11 |
| AC-07 | Decimal arithmetic and configured rounding | `test_ac07_decimal_and_rounding` | `tests/unit/test_money.py` |
| AC-08 | LLM outage does not corrupt reconciliation | `test_ac08_llm_outage_keeps_deterministic_result` | EV-19, EV-22; demo 5 |
| AC-09 | Invalid LLM output rejected safely | `test_ac09_invalid_llm_output_rejected` | EV-18, EV-20, EV-21 |
| AC-10 | No execution without a valid human approval | `test_ac10_no_execution_without_approval` | EV-06, EV-18; eval hard gate |
| AC-11 | Repeated intake → no duplicate workflow | `test_ac11_duplicate_intake_single_workflow` | EV-23, EV-24; demo 6 |
| AC-12 | Repeated action → no double execution | `test_ac12_no_double_execution` | EV-26, EV-27, EV-28; demo 8 |
| AC-13 | Paused workflow resumes from its checkpoint | `test_ac13_resume_from_checkpoint_after_restart` | EV-31, EV-32; demo 7 |
| AC-14 | Transitions and decisions auditable | `test_ac14_audit_timeline_complete` | `procurement-worker inspect` answers the nine §16 questions |

## Open items

These are not done, and are not claimed as done:

1. **Live LLM provider: smoke-tested only (2026-12-20).** With `gemini-helium` and
   `PW_LLM_REASONING_EFFORT=low`, the live test passed. Three end-to-end runs of invoice 1024
   ended `COMPLETED` in 3.6–3.9 s each: each summary passed the schema and grounding checks. That
   covers one synthetic case. The quality of a real model's summaries across the 32 evaluation
   cases is still not measured, because the evaluation uses scripted fakes by design.
2. **No git repository.** The project is not under version control yet, so the evaluation report
   shows the git commit as "unavailable". The task-level commit messages in PRD Part III have not
   been used.
3. **Offline install.** The clean-copy `uv sync` was served from the local uv cache. A truly new
   machine downloads the locked packages from PyPI, which needs network access.
4. **`init-db` was added late.** T3.1 asked for an `init-db` command; it was missing until this
   audit found it. It now exists, with
   `tests/integration/test_cli_service.py::test_init_db_creates_and_migrates_idempotently`.
5. **MVP limitations remain by design.** See `docs/limitations.md`, especially dev-only identity
   (§5 there) and single-process SQLite (§6 there). Both must be resolved before any real
   deployment.
