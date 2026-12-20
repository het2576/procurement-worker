# Procurement Digital Worker

Checks supplier invoices against purchase orders (POs), explains every difference with evidence,
and stops for a person whenever a decision is needed. It acts only after a valid approval, the
action is **simulated**, and every step is written to an audit trail that cannot be edited.

Example: an invoice bills 100 units at 500.00, but the PO authorised 90. The worker flags a
quantity overage of +10 units (5000.00 INR), shows both documents line by line, and waits for a
reviewer to approve, reject or ask for more information.

It is a workflow with one small AI step, not a chatbot. Matching, money arithmetic, routing,
permissions and execution are plain, deterministic Python. An optional language model writes a
labelled suggestion for the reviewer, and nothing reads that suggestion to make a decision.

> **Learning project.** All data is synthetic, external actions are simulated, and the reviewer
> identities are for development only (there is no login). Do not use it on real invoices.

## Run it on your machine

You need **Python 3.12+** and **[uv](https://docs.astral.sh/uv/getting-started/installation/)**.
No API key and no internet connection are needed after install: by default, the AI step uses a
built-in offline stand-in.

```bash
git clone https://github.com/het2576/procurement-worker.git
cd procurement-worker
uv sync --all-extras --all-groups         # installs the exact locked versions
uv run procurement-worker serve           # starts the app on your machine only
```

Open **http://127.0.0.1:8000/** in your browser. Stop the server with `Ctrl+C`.

The database is created in `var/` on first use. To start over, stop the server and delete `var/`.

### Try it in the dashboard

1. **Check a new invoice.** Pick a sample invoice. Each one shows the outcome it is built to
   produce (a clean match, a price difference, a duplicate, and so on).
2. **Read the case.** Invoice and PO sit side by side. The difference is written out as a sum, and
   the AI note sits in the margin, clearly marked as a suggestion.
3. **Decide.** Switch to the reviewer identity in the top bar (`dev.reviewer`), then approve,
   reject or request information, and give a reason.
4. **Follow the trail.** The timeline lists every step, who took it and why.

New to it? The **Guide** page in the dashboard walks through the whole flow. Every case page also
shows what happens next and who can do it.

### Or use the command line

```bash
uv run procurement-worker demo            # runs eight scenarios end to end → eight "RESULT: PASS"

uv run procurement-worker run --invoice data/invoices/invoice_1024.json --intake-id my-1024
# → AWAITING_REVIEW: +10 units, 5000.00 INR over the PO, with the review packet
uv run procurement-worker list --status AWAITING_REVIEW
uv run procurement-worker review <workflow_id> --reviewer dev.reviewer   # interactive
uv run procurement-worker decide <workflow_id> --reviewer dev.reviewer --decision approve \
  --reason "Warehouse confirmed the 10 extra units were authorised."
uv run procurement-worker inspect <workflow_id>   # the full timeline of one case
```

Run `uv run procurement-worker --help` for all commands.

## What it does

| Situation | What the worker does |
|---|---|
| Invoice matches its PO within tolerance | Marks it reconciled (not paid) and records why |
| Price, quantity, tax or total differs | Shows the evidence, adds an AI suggestion, waits for a reviewer |
| PO missing or not open, wrong supplier or currency | Stops and asks a reviewer |
| Reviewer approves | Runs the simulated accounts-payable action once, then closes the case |
| Same invoice number from the same supplier again | Blocks it as a duplicate (rule R-12) |
| Reviewer asks for more information | Waits, then checks the case again when it arrives |
| Crash or unknown outcome mid-action | Resumes from its last saved step and never pays twice |

Guarantees enforced in code, not left to the model:

- **Money is exact.** Amounts are `Decimal`, never floating point, and rounding happens in one place.
- **A person approves.** The graph cannot reach the action step without a recorded approval, and
  the action step checks that approval again before it runs.
- **Every action runs at most once.** Each action carries an idempotency key, and a claim
  protocol stops it running twice, even across retries and restarts.
- **The audit trail is append-only.** Audit events and decisions are never updated or deleted.
- **Invoice text is treated as data.** Instructions written inside an invoice are never followed.

## Architecture

```mermaid
graph TD;
	__start__([start]) --> intake_invoice
	intake_invoice --> validate_invoice
	validate_invoice -.-> fetch_purchase_order
	validate_invoice -.-> route_for_review
	validate_invoice -.-> handle_failure
	fetch_purchase_order -.-> validate_purchase_order
	fetch_purchase_order -.-> route_for_review
	validate_purchase_order -.-> reconcile_records
	validate_purchase_order -.-> route_for_review
	reconcile_records --> classify_result
	classify_result -.-> investigate_discrepancy
	classify_result -.-> route_for_review
	classify_result -.-> write_audit_event
	investigate_discrepancy --> route_for_review
	route_for_review --> human_review
	human_review -.-> execute_approved_action
	human_review -.-> await_information
	human_review -.-> validate_invoice
	human_review -.-> write_audit_event
	human_review -.-> handle_failure
	await_information --> validate_invoice
	execute_approved_action -.-> write_audit_event
	execute_approved_action -.-> await_action_reconciliation
	execute_approved_action -.-> fetch_purchase_order
	execute_approved_action -.-> handle_failure
	await_action_reconciliation -.-> execute_approved_action
	await_action_reconciliation -.-> write_audit_event
	await_action_reconciliation -.-> handle_failure
	write_audit_event --> complete_workflow
	complete_workflow --> __end__([end])
	handle_failure --> __end__
```

The workflow is a [LangGraph](https://langchain-ai.github.io/langgraph/) graph, saved to SQLite after
every step. Dotted edges are routes chosen by plain functions of the state. `human_review` pauses
the graph and is the only way into `execute_approved_action`. Regenerate the diagram with
`uv run procurement-worker graph`.

Stack: Python 3.12, Pydantic v2, LangGraph, SQLite, FastAPI, Typer. The dashboard in `frontend/`
is plain HTML, CSS and JavaScript modules with no build step and no npm packages. It talks to the
app only through the API ([frontend/README.md](frontend/README.md)).

More detail: [docs/architecture.md](docs/architecture.md) covers the design, the line between
rules and AI, idempotency and recovery.

## API

With `serve` running, the interactive API reference is at http://127.0.0.1:8000/docs.

```bash
# INV-1025 bills a higher unit price than PO-501
curl -s -X POST localhost:8000/workflows/invoices -H 'Content-Type: application/json' \
  -d "{\"intake_id\": \"api-1025\", \"invoice\": $(cat data/invoices/invoice_1025.json)}"
curl -s localhost:8000/workflows/<workflow_id>        # status, evidence, review packet
curl -s -X POST localhost:8000/workflows/<workflow_id>/decision \
  -H 'X-Dev-Reviewer-Id: dev.reviewer' -H 'Content-Type: application/json' \
  -d '{"decision": "APPROVE", "reason": "Supplier price increase confirmed by purchasing.", "review_cycle": 1}'
```

The `X-Dev-Reviewer-Id` header picks a development identity. It is **not** authentication, and the
API refuses to start when `PW_ENV=production`.

Sending the same invoice twice (from the CLI and then the API, for example) makes the second case
`BLOCKED` as `DUPLICATE_INVOICE`, and approving it returns `403 NOT_ALLOWED`. That is the duplicate
check working.

Development identities live in `config/reviewers.dev.toml`:

| Identity | Can |
|---|---|
| `dev.reviewer` | approve, reject, request information |
| `dev.supervisor` | all of the above, plus correct invoice data |
| `dev.operator` | recover stalled cases, settle actions whose outcome is unknown |

## Use a real language model (optional)

The default AI step is an offline stand-in, so everything works without a key. To use a real model
(Anthropic, OpenAI, Gemini through its OpenAI-compatible endpoint, or a local Ollama server):

```bash
cp .env.example .env      # .env is gitignored: put your key here and nowhere else
```

Then set `PW_LLM_PROVIDER`, `PW_LLM_MODEL` and `PW_LLM_API_KEY` (plus `PW_LLM_BASE_URL` for
OpenAI-compatible servers). Read [docs/llm-providers.md](docs/llm-providers.md) first, including
its note on what data is sent to the provider. The model's output is checked against a schema and
shown only as a suggestion.

## Configuration

Settings come from environment variables starting with `PW_`, or from `.env`. Business rules and
thresholds live in `config/rules.toml`, never in code or prompts.

| Variable | Default | Meaning |
|---|---|---|
| `PW_ENV` | `development` | `production` makes the API refuse to start (its identities are dev-only) |
| `PW_WORKER_DB_PATH` | `var/worker.sqlite3` | Worker database (intakes, workflows, decisions, actions, audit) |
| `PW_CHECKPOINT_DB_PATH` | `var/checkpoints.sqlite3` | Saved workflow state |
| `PW_PO_DIRECTORY` | `data/purchase_orders` | PO JSON files |
| `PW_RULES_PATH` | `config/rules.toml` | Business rules, tolerances, permissions, review deadline |
| `PW_REVIEWERS_PATH` | `config/reviewers.dev.toml` | Development reviewer and operator identities |
| `PW_FRONTEND_DIR` | `frontend` | Dashboard served at `/` |
| `PW_SAMPLE_INVOICES_DIR` | `data/invoices` | Sample invoices offered in the dashboard |
| `PW_INVESTIGATION_ENABLED` | `true` | Run the AI step for cases with differences |
| `PW_LLM_PROVIDER` | `fake` | `fake` (offline), `anthropic` or `openai_compatible` |
| `PW_LLM_MODEL` | (empty) | Model name for a real provider |
| `PW_LLM_BASE_URL` | (empty) | `openai_compatible` only, e.g. `http://localhost:11434/v1` (Ollama) |
| `PW_LLM_API_KEY` | (empty) | Real keys go only in `.env`; never logged or printed |
| `PW_LLM_TIMEOUT_SECONDS` | `20` | Timeout per call |
| `PW_LLM_MAX_RETRIES` | `2` | Retries for temporary provider errors |
| `PW_LLM_MAX_OUTPUT_TOKENS` | `1024` | Output limit per call |
| `PW_LLM_REASONING_EFFORT` | (empty) | `openai_compatible` only: `minimal` to `xhigh`; use `low` for thinking models such as Gemini |
| `PW_LOG_LEVEL` | `INFO` | Log level (stderr) |
| `PW_LOG_FORMAT` | `json` | `json` or `text` |
| `PW_RUN_LIVE_TESTS` | `0` | `1` lets tests marked `live` call a real provider |

## Tests and checks

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest -q
uv run procurement-worker eval              # 32 fixed cases → reports/eval_report.md
PW_RUN_LIVE_TESTS=1 uv run pytest -m live   # optional: calls the real provider in .env
```

- Tests never touch the network: sockets are blocked and every model is a fake.
- Test folders: `unit`, `integration` (SQLite, CLI, API), `workflow` (the graph), `acceptance`
  (one test per acceptance criterion), `eval`, and `live` (opt-in). The dashboard's JavaScript
  tests run inside pytest through Node's built-in test runner when Node is installed.
- `eval` scores each behaviour separately and exits non-zero if a hard gate fails: approval
  enforcement or duplicate-action prevention.

## Project layout

```text
config/                 rules.toml (business rules), reviewers.dev.toml (dev identities)
data/invoices/          synthetic invoices
data/purchase_orders/   synthetic POs
data/eval/              evaluation cases
docs/                   architecture, graph, demo walkthrough, limitations, LLM providers
frontend/               dashboard: static HTML, CSS and JS modules (see frontend/README.md)
src/procurement_worker/
  money.py models.py errors.py        values, types, errors (no I/O)
  ingestion.py validation.py          JSON with Decimal, schema and business checks
  reconciliation.py                   rules R-00 to R-14, comparison and classification
  approval.py investigation.py        review packet and decision policy; the AI step
  llm.py prompts.py                   model adapters and fakes; the versioned prompt
  execution.py                        approval guard and simulated, idempotent action
  audit.py db.py repository.py        append-only audit log, SQLite schema, data access
  state.py nodes.py graph.py          LangGraph state, steps and routing
  service.py                          the single entry point to the workflow
  observability.py evaluation.py      logs and timelines; the evaluation runner
  main.py api.py                      CLI, and the API that also serves the dashboard
tests/                  unit, integration, workflow, acceptance, eval, live
```

## Limitations

Read [docs/limitations.md](docs/limitations.md) before building on this. In short: each invoice is
checked on its own (partial deliveries against one PO are not added up), tax is checked for the
whole invoice rather than per line, lines are matched by item ID only, identities are
development-only, it runs as a single process on SQLite, the AI step is an offline stand-in by
default, and accounts payable is simulated.
