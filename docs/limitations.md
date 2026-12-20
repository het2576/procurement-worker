# Known limitations

The Procurement Digital Worker is an MVP running on synthetic data. The limitations below are
deliberate choices (PRD §22.1), not hidden defects. Each one says what it affects and what would
remove it. Read this before using the worker on real invoices.

## 1. Each invoice is reconciled independently

- **Decision:** D-02. An invoice is compared with the PO's ordered quantities on its own.
- **Impact:** Two invoices that each bill 60 of 90 ordered units both pass the quantity check,
  so together they over-bill by 30 units. Partial deliveries are not tracked.
- **What would fix it:** a per-PO-line ledger of invoiced quantities, checked and updated in the
  same transaction as the reconciliation, plus goods-received notes for a three-way match.

## 2. No cumulative PO consumption

- **Decision:** D-02. Nothing records how much of a PO has already been invoiced or paid.
- **Impact:** The worker cannot detect an invoice that exceeds the PO's *remaining* value, only
  one that exceeds the ordered quantity or price on its own.
- **What would fix it:** the same invoiced-quantity ledger as in §1, with remaining value and
  quantity shown in the review packet and a new rule for over-consumption.

## 3. Tax is checked at header level only

- **Decision:** D-09. Expected tax = quantise(subtotal × `PurchaseOrder.tax_rate`). Without a
  rate, a non-zero tax amount is `TAX_UNVERIFIABLE` and goes to review.
- **Impact:** Line-level tax, mixed rates, and split taxes (for example Indian CGST/SGST/IGST)
  cannot be verified. They are routed to a human, which is safe but adds manual work.
- **What would fix it:** tax lines on the invoice and the PO, a tax-code table in
  `config/rules.toml`, and per-line tax checks.

## 4. Lines are matched by item ID only

- **Decision:** D-01. Exact item ID after normalisation. A missing item ID is
  `MISSING_ITEM_ID`; descriptions are never used to match.
- **Impact:** Suppliers that omit item IDs always produce `INCOMPLETE_DATA` and need a supervisor
  correction, even when the description makes the match obvious.
- **What would fix it:** an exact, normalised-description fallback that proposes a match but
  always requires the reviewer to confirm it.

## 5. Identities are for development only

- **Decision:** PRD §13, D-06. Reviewers and operators come from `config/reviewers.dev.toml`; the
  CLI and API trust the `reviewer_id` they are given. This is not authentication. The web
  dashboard's "Acting as" picker sends the same development header, so it can claim any
  registered person too; a yellow strip on every page says so.
- **Impact:** Anyone who can run the CLI or call the API can act as any registered reviewer. There
  are no approval limits by amount and no segregation-of-duties checks.
- **What would fix it:** an identity provider (OIDC/SSO), with the reviewer taken from the
  authenticated session, plus approval limits and segregation rules in the permission check.

## 6. Single process, SQLite

- **Decision:** D-17. A synchronous graph, SQLite for worker data and checkpoints, and graph
  invocations serialised by a lock.
- **Impact:** One worker process at a time; throughput is limited, and running two processes on
  the same files is not supported. The API (`procurement-worker serve`) holds one
  `WorkflowService` and serialises every call into it with a `threading.Lock`, so concurrent
  requests wait for each other.
- **What would fix it:** a Postgres checkpointer and database, a job queue for workflow runs, and
  row-level locking in place of the in-process lock.

## 7. The LLM grounding check is a heuristic

- **Decision:** PRD §32.6. Numbers and identifiers in the LLM summary must appear in the case
  data, and decision language ("should be approved") is rejected.
- **Impact:** A wrong but grounded statement (correct numbers, wrong reasoning) can pass and be
  shown to the reviewer. It is always labelled "AI-generated suggestion — not verified" and never
  affects matching, routing or execution.
- **What would fix it:** claim-level checks against the structured discrepancies, an evaluation set
  of adversarial summaries, and reviewer feedback on summary quality.

## 8. The LLM is a fake by default

- **Decision:** D-14. `PW_LLM_PROVIDER=fake` uses a deterministic template that restates the case
  data. Tests and the evaluation never call a real model.
- **Impact:** Out of the box, the investigation adds structure but no real insight. The quality of
  a real model's summaries is not measured by the evaluation (it uses scripted fakes).
- **What would fix it:** configure a real provider (see `docs/llm-providers.md`) and add a
  separate, opt-in evaluation of summary quality with live models (`live` tests).

## 9. Accounts payable is simulated

- **Decision:** PRD §31. `SimulatedAPSystem` writes to a local ledger table.
- **Impact:** Nothing reaches a real ERP or payment system. Fault behaviour (timeouts, unknown
  outcomes) is modelled, but a real system's error codes and lookup API are not.
- **What would fix it:** an adapter for the real AP API behind the same `accept` / `lookup`
  interface, keeping the idempotency key and the unknown-outcome reconciliation.

## 10. Exact amount tolerance

- **Decision:** D-03. Amount tolerance is `0.00` after quantising to the currency precision.
- **Impact:** Suppliers that round tax per line, or add a "round off" line, produce discrepancies
  that a human must approve.
- **What would fix it:** a non-zero tolerance per currency in `config/rules.toml`, or an explicit
  round-off field with its own rule.

## 11. No retention or redaction job

- **Decision:** D-07. Raw payloads stay in SQLite; logs hold only IDs, hashes and counts.
- **Impact:** Fine for synthetic data; not acceptable for real supplier data.
- **What would fix it:** a retention policy, a purge job, and field-level redaction before real
  data is used.
