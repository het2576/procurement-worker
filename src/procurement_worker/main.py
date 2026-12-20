"""Typer CLI."""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from procurement_worker.approval import render_review_packet_text
from procurement_worker.config import load_rules, load_settings
from procurement_worker.errors import MalformedPayloadError, WorkerError
from procurement_worker.ingestion import load_json_file
from procurement_worker.models import ReconciliationResult, ReconciliationStatus, ValidationIssue
from procurement_worker.reconciliation import ordered_discrepancies
from procurement_worker.reconciliation import reconcile as _reconcile
from procurement_worker.validation import parse_invoice, parse_purchase_order

if TYPE_CHECKING:
    from procurement_worker.service import WorkflowService, WorkflowView

app = typer.Typer(
    name="procurement-worker",
    help="Procurement Digital Worker: invoice-to-PO reconciliation workflow.",
    no_args_is_help=True,
)

EXIT_MATCHED = 0
EXIT_NEEDS_REVIEW = 1
EXIT_INVALID = 2


@app.callback()
def _root() -> None:
    """Procurement Digital Worker CLI (keeps Typer in multi-command mode)."""


@app.command()
def version() -> None:
    """Print the package version."""
    typer.echo(_pkg_version("procurement-worker"))


def _print_issues(title: str, issues: list[ValidationIssue]) -> None:
    typer.echo(title)
    for issue in issues:
        typer.echo(f"  [{issue.error_type}] {issue.pointer}: {issue.message}")


def render_result_table(result: ReconciliationResult) -> str:
    """Human-readable checks and discrepancies (deterministic)."""
    lines = [
        f"Reconciliation status: {result.status}",
        f"Invoice {result.invoice_id} | PO {result.po_id} (version {result.po_version}) | "
        f"Currency {result.currency} | rules {result.rules_version}",
        "",
        "Checks",
        f"  {'CHECK':<18} {'SCOPE':<10} {'OUTCOME':<15} {'INVOICE':>12} {'REFERENCE':>12}",
    ]
    for c in result.checks:
        lines.append(
            f"  {c.check_id:<18} {c.scope:<10} {c.outcome:<15} "
            f"{c.invoice_value or '-':>12} {c.reference_value or '-':>12}"
        )
    lines.append("")
    if result.discrepancies:
        lines.append(f"Discrepancies ({len(result.discrepancies)})")
        for d in ordered_discrepancies(result.discrepancies):
            lines.append(f"  [{d.severity}] {d.discrepancy_id} — {d.rule_id} {d.code}")
            lines.append(f"     {d.message}")
    else:
        lines.append("Discrepancies: none")
    lines.append("")
    lines.append(f"Summary: {result.summary}")
    return "\n".join(lines)


@app.command()
def reconcile(
    invoice: Annotated[Path, typer.Option("--invoice", help="Invoice JSON file.")],
    po: Annotated[Path, typer.Option("--po", help="Purchase order JSON file.")],
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON.")] = False,
) -> None:
    """Reconcile one invoice against one PO (no LLM, no LangGraph, no database).

    Exit codes: 0 MATCHED, 1 needs review, 2 invalid input.
    """
    try:
        settings = load_settings()
        rules = load_rules(settings.rules_path)
        raw_invoice = load_json_file(invoice)
        raw_po = load_json_file(po)
    except (MalformedPayloadError, OSError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(EXIT_INVALID) from None
    except WorkerError as exc:
        typer.echo(f"Configuration error: {exc}", err=True)
        raise typer.Exit(EXIT_INVALID) from None

    today = datetime.now(UTC).date()
    inv_res = parse_invoice(raw_invoice, rules, today=today)
    po_res = parse_purchase_order(raw_po, rules)
    if inv_res.invoice is None or po_res.purchase_order is None:
        if inv_res.invoice is None:
            _print_issues(f"Invoice validation failed ({inv_res.status}):", inv_res.issues)
        if po_res.purchase_order is None:
            _print_issues("Purchase order validation failed:", po_res.issues)
        raise typer.Exit(EXIT_INVALID)
    if inv_res.invoice.po_id != po_res.purchase_order.po_id:
        typer.echo(
            f"Error: invoice references {inv_res.invoice.po_id} but the PO file is "
            f"{po_res.purchase_order.po_id}.",
            err=True,
        )
        raise typer.Exit(EXIT_INVALID)

    result = _reconcile(inv_res.invoice, po_res.purchase_order, rules)
    if as_json:
        typer.echo(json.dumps(result.model_dump(mode="json"), indent=2, ensure_ascii=False))
    else:
        typer.echo(render_result_table(result))
    raise typer.Exit(
        EXIT_MATCHED if result.status is ReconciliationStatus.MATCHED else EXIT_NEEDS_REVIEW
    )


@app.command("init-db")
def init_db() -> None:
    """Create or migrate the worker database at PW_WORKER_DB_PATH (idempotent)."""
    from procurement_worker import db

    try:
        settings = load_settings()
        conn = db.connect(settings.worker_db_path)
        try:
            db.migrate(conn)
            schema = db.user_version(conn)
        finally:
            conn.close()
    except WorkerError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(EXIT_INVALID) from None
    typer.echo(f"Worker database ready: {settings.worker_db_path} (schema version {schema})")


@app.command()
def graph() -> None:
    """Print the workflow graph as Mermaid text."""
    from procurement_worker.graph import render_mermaid

    typer.echo(render_mermaid())


@app.command()
def run(
    invoice: Annotated[Path, typer.Option("--invoice", help="Invoice JSON file.")],
    intake_id: Annotated[
        str | None, typer.Option("--intake-id", help="Intake id (default: from payload hash).")
    ] = None,
) -> None:
    """Start a durable workflow for an invoice and print where it stopped."""
    from procurement_worker.ingestion import payload_sha256

    try:
        payload = load_json_file(invoice)
    except (MalformedPayloadError, OSError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(EXIT_INVALID) from None
    intake = intake_id or "cli-" + payload_sha256(payload)[:16]
    with _service() as svc:
        try:
            started = svc.start(intake, payload)
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
        if not started.created:
            typer.echo(f"Intake {intake} already received; nothing started.")
        _print_view(svc.get(started.workflow_id))


@app.command()
def status(workflow_id: Annotated[str, typer.Argument(help="Workflow id.")]) -> None:
    """Show a workflow's status, findings and pending human input."""
    with _service() as svc:
        try:
            _print_view(svc.get(workflow_id))
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None


@app.command()
def events(
    workflow_id: Annotated[str, typer.Argument(help="Workflow id.")],
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON lines.")] = False,
) -> None:
    """Print a workflow's audit trail in order."""
    with _service() as svc:
        try:
            trail = svc.events(workflow_id)
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
    for e in trail:
        if as_json:
            typer.echo(e.model_dump_json())
        else:
            detail = e.payload.get("node") or e.payload.get("to") or ""
            typer.echo(f"{e.timestamp.isoformat()}  {e.actor:<22} {e.event_type}  {detail}")


_DECISIONS = ("approve", "reject", "request_information", "correct_data")


@app.command()
def decide(
    workflow_id: Annotated[str, typer.Argument(help="Workflow id.")],
    reviewer: Annotated[str, typer.Option("--reviewer", help="Reviewer id.")],
    decision: Annotated[str, typer.Option("--decision", help=" | ".join(_DECISIONS))],
    reason: Annotated[str, typer.Option("--reason", help="Why (required).")],
    correct: Annotated[
        list[str] | None,
        typer.Option("--correct", help="FIELD=VALUE (CORRECT_DATA only); repeatable."),
    ] = None,
) -> None:
    """Submit a reviewer decision for the pending review cycle."""
    if decision.lower() not in _DECISIONS:
        typer.echo(f"Error: --decision must be one of {', '.join(_DECISIONS)}", err=True)
        raise typer.Exit(EXIT_INVALID)
    corrections = []
    for item in correct or []:
        field, sep, value = item.partition("=")
        if not sep:
            typer.echo(f"Error: --correct expects FIELD=VALUE, got {item!r}", err=True)
            raise typer.Exit(EXIT_INVALID)
        corrections.append({"field": field.strip(), "new_value": value})
    with _service() as svc:
        try:
            pending = svc.get(workflow_id).pending or {}
            view = svc.submit_decision(
                workflow_id,
                {
                    "reviewer_id": reviewer,
                    "decision": decision.upper(),
                    "reason": reason,
                    "corrections": corrections,
                    "review_cycle": pending.get("review_cycle", 0),
                },
            )
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
        _print_view(view)


@app.command()
def inspect(workflow_id: Annotated[str, typer.Argument(help="Workflow id.")]) -> None:
    """Print the workflow timeline and answer the PRD §16 questions."""
    from procurement_worker.observability import build_timeline, render_timeline

    with _service() as svc:
        try:
            view = svc.get(workflow_id)
            rows = build_timeline(svc.events(workflow_id))
            intake = svc.intakes.get_by_workflow(workflow_id)
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
    typer.echo(render_timeline(rows, view, intake=intake), nl=False)


@app.command()
def review(
    workflow_id: Annotated[str, typer.Argument(help="Workflow id.")],
    reviewer: Annotated[str, typer.Option("--reviewer", help="Reviewer id (DEV ONLY).")],
) -> None:
    """Interactive review: show the packet, choose a decision, give a reason, confirm."""
    from procurement_worker.errors import DecisionRejectedError

    with _service() as svc:
        try:
            pending = svc.get(workflow_id).pending
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
        if pending is None or pending.get("type") != "REVIEW_REQUIRED":
            typer.echo(f"Error: workflow {workflow_id} is not awaiting review.", err=True)
            raise typer.Exit(EXIT_INVALID)
        typer.echo(render_review_packet_text(pending))
        identity = svc.reviewers.get_reviewer(reviewer)
        role = identity.role if identity is not None else None
        mine = [
            choice.lower()
            for choice, roles in (pending.get("allowed_decisions") or {}).items()
            if role in roles
        ]
        typer.echo(f"Reviewer: {reviewer} ({role or 'not registered'}) — DEV-ONLY identity")
        typer.echo(f"Decisions you may take: {', '.join(mine) if mine else 'none'}")
        choice = typer.prompt("Decision").strip().lower()
        if choice not in _DECISIONS:
            typer.echo(f"Error: decision must be one of {', '.join(_DECISIONS)}", err=True)
            raise typer.Exit(EXIT_INVALID)
        reason = typer.prompt("Reason")
        corrections: list[dict[str, str]] = []
        if choice == "correct_data":
            while True:
                item = typer.prompt("Correction FIELD=VALUE (empty to finish)", default="")
                if not item.strip():
                    break
                field, sep, value = item.partition("=")
                if not sep:
                    typer.echo("  expected FIELD=VALUE, e.g. po_id=PO-501")
                    continue
                corrections.append({"field": field.strip(), "new_value": value.strip()})
        if not typer.confirm(f"Submit {choice.upper()} for {workflow_id}?"):
            typer.echo("Nothing submitted.")
            return
        try:
            view = svc.submit_decision(
                workflow_id,
                {
                    "reviewer_id": reviewer,
                    "decision": choice.upper(),
                    "reason": reason,
                    "corrections": corrections,
                    "review_cycle": pending.get("review_cycle", 0),
                },
            )
        except DecisionRejectedError as exc:
            typer.echo(f"Refused ({exc.code}): {exc.message}")
            raise typer.Exit(EXIT_INVALID) from None
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
        _print_view(view)


@app.command("provide-info")
def provide_info(
    workflow_id: Annotated[str, typer.Argument(help="Workflow id.")],
    actor: Annotated[str, typer.Option("--actor", help="Reviewer id.")],
    note: Annotated[str, typer.Option("--note", help="The information provided.")],
) -> None:
    """Provide requested information; the case is re-evaluated."""
    with _service() as svc:
        try:
            view = svc.provide_information(workflow_id, actor, note)
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
        _print_view(view)


@app.command()
def investigate(workflow_id: Annotated[str, typer.Argument(help="Workflow id.")]) -> None:
    """Preview the AI investigation for a paused case (does not change the workflow)."""
    from procurement_worker.approval import render_investigation_lines

    with _service() as svc:
        try:
            outcome = svc.preview_investigation(workflow_id)
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
    typer.echo(
        f"Investigation preview: {outcome.status} · provider {outcome.provider} · model "
        f"{outcome.model or '-'} · attempts {outcome.attempts} · latency {outcome.latency_ms} ms"
    )
    if outcome.error:
        typer.echo(f"Reason: {outcome.error}")
    for line in render_investigation_lines(outcome.model_dump(mode="json")):
        typer.echo(line)


@app.command("reconcile-actions")
def reconcile_actions(
    operator: Annotated[str, typer.Option("--operator", help="Operator id.")],
) -> None:
    """Settle actions whose outcome is unknown against the simulated AP ledger."""
    with _service() as svc:
        try:
            resolutions = svc.resolve_unknown_actions(operator)
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
    if not resolutions:
        typer.echo("No actions with an unknown outcome.")
    for r in resolutions:
        typer.echo(f"{r.workflow_id}  action {r.action_id}  {r.finding}  → {r.workflow_status}")


@app.command()
def recover(
    operator: Annotated[str, typer.Option("--operator", help="Operator id.")],
    workflow_id: Annotated[
        str | None, typer.Option("--workflow-id", help="Recover one workflow.")
    ] = None,
    older_than_minutes: Annotated[
        float, typer.Option("--older-than-minutes", help="Without --workflow-id: idle for N min.")
    ] = 5,
) -> None:
    """Resume stalled workflows from their last checkpoint."""
    with _service() as svc:
        try:
            if workflow_id:
                view = svc.recover(workflow_id, operator)
                typer.echo(f"{view.workflow_id}  recovered → {view.status}")
                return
            outcomes = svc.recover_all(operator, older_than_minutes)
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
    if not outcomes:
        typer.echo("No stalled workflows.")
    for wid, outcome in outcomes:
        typer.echo(f"{wid}  → {outcome}")


@app.command("sweep-overdue")
def sweep_overdue(
    operator: Annotated[str, typer.Option("--operator", help="Operator id.")],
) -> None:
    """Escalate reviews waiting longer than the SLA (never decides anything)."""
    with _service() as svc:
        try:
            ids = svc.sweep_overdue(operator_id=operator)
        except WorkerError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(EXIT_INVALID) from None
    if not ids:
        typer.echo("No newly overdue reviews.")
    for wid in ids:
        typer.echo(f"ESCALATED {wid}")


@app.command("list")
def list_cmd(
    status: Annotated[str | None, typer.Option("--status", help="e.g. AWAITING_REVIEW")] = None,
    escalated: Annotated[
        bool | None, typer.Option("--escalated/--not-escalated", help="Filter by escalation.")
    ] = None,
) -> None:
    """List workflows for operators."""
    from procurement_worker.models import WorkflowStatus

    try:
        wanted = WorkflowStatus(status.upper()) if status else None
    except ValueError:
        typer.echo(f"Error: unknown status {status!r}", err=True)
        raise typer.Exit(EXIT_INVALID) from None
    with _service() as svc:
        rows = svc.list_workflows(wanted, escalated=escalated)
    for r in rows:
        flag = "  ESCALATED" if r.escalated else ""
        typer.echo(
            f"{r.workflow_id}  {r.status:<20} {r.invoice_id or '-':<12} "
            f"{r.reconciliation_status or '-':<16} {r.updated_at}{flag}"
        )
    typer.echo(f"{len(rows)} workflow(s)")


@app.command("eval")
def eval_cmd(
    cases: Annotated[
        Path, typer.Option("--cases", help="Directory of EV-XX.json case files.")
    ] = Path("data/eval/cases"),
    out: Annotated[Path, typer.Option("--out", help="Report directory.")] = Path("reports"),
) -> None:
    """Run the fixed evaluation dataset; exit 1 if a hard gate fails (PRD §34)."""
    from procurement_worker.evaluation import (
        CaseScore,
        render_metric_table,
        run_evaluation,
        write_report,
    )

    if not cases.is_dir():
        typer.echo(f"Error: case directory not found: {cases}", err=True)
        raise typer.Exit(EXIT_INVALID)

    def progress(score: CaseScore) -> None:
        verdict = "PASS" if score.passed else f"FAIL  {score.first_mismatch}"
        typer.echo(f"{score.case_id}  {score.actual_final_status or '-':<16} {verdict}")

    results = run_evaluation(cases, root=Path.cwd(), on_case=progress)
    md, js = write_report(results, out, root=Path.cwd())
    typer.echo("")
    typer.echo(render_metric_table(results.metrics))
    typer.echo("")
    typer.echo(f"{results.cases_passed}/{len(results.scores)} cases passed every expectation.")
    typer.echo(f"Report: {md}  Results: {js}")
    if results.hard_gate_failed:
        typer.echo("HARD GATE FAILED", err=True)
        raise typer.Exit(1)


@app.command()
def serve(
    host: Annotated[str, typer.Option("--host", help="Bind address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Port.")] = 8000,
) -> None:
    """Run the dev API and web dashboard (identities are DEV-ONLY, not authentication)."""
    try:
        import uvicorn

        from procurement_worker.api import create_app, default_service
    except ImportError:
        typer.echo("Error: the API needs the 'api' extra: uv sync --extra api", err=True)
        raise typer.Exit(EXIT_INVALID) from None
    try:
        frontend = load_settings().frontend_dir
    except WorkerError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(EXIT_INVALID) from None
    if (frontend / "index.html").is_file():
        typer.echo(f"Dashboard: http://{host}:{port}/  (development only)")
    else:
        typer.echo(f"No dashboard at {frontend}/index.html; serving the API only.")
    typer.echo(f"API docs:  http://{host}:{port}/docs")
    uvicorn.run(create_app(default_service, frontend_dir=frontend), host=host, port=port)


# =================================================================================================
# Demo (PRD §19, §36.2)
# =================================================================================================

DEMO_ROOT = Path("var/demo")
DEMO_REASON = "Checked with the requester and the warehouse; difference explained."
DEMO_SCENARIOS: dict[int, tuple[str, str]] = {
    1: ("Exact match", "invoice_1040"),
    2: ("Quantity mismatch", "invoice_1024"),
    3: ("Supplier mismatch", "invoice_1026"),
    4: ("Missing PO", "invoice_1027"),
    5: ("LLM unavailable", "invoice_1024 + transient LLM script"),
    6: ("Duplicate event", "invoice_1040 twice"),
    7: ("Interrupted approval", "invoice_1024"),
    8: ("Duplicate execution attempt", "invoice_1024"),
}


class _DemoRun:
    """One scenario: its own directory and SQLite files, the fake LLM, a narrated transcript."""

    def __init__(self, number: int, directory: Path) -> None:
        from procurement_worker.config import Settings

        self.number = number
        self.directory = directory
        self.failures: list[str] = []
        self.settings = Settings(  # type: ignore[call-arg]
            _env_file=None,
            worker_db_path=directory / "worker.sqlite3",
            checkpoint_db_path=directory / "checkpoints.sqlite3",
            llm_provider="fake",
            investigation_enabled=True,
            log_level="WARNING",
        )
        self._services: list[WorkflowService] = []

    def service(
        self, llm_script: list[object] | None = None, *, subdir: str | None = None
    ) -> WorkflowService:
        from procurement_worker.investigation import Investigator
        from procurement_worker.llm import FakeLLMClient
        from procurement_worker.service import WorkflowService, system_clock

        kwargs: dict[str, object] = {}
        if llm_script is not None:
            rules = load_rules(self.settings.rules_path)
            client = FakeLLMClient(llm_script)  # type: ignore[arg-type]
            kwargs["investigator"] = Investigator(
                client, self.settings, rules, system_clock, sleep=lambda _s: None
            )
        settings = self.settings
        if subdir is not None:  # a separate database, e.g. a baseline run
            base = self.directory / subdir
            settings = settings.model_copy(
                update={
                    "worker_db_path": base / "worker.sqlite3",
                    "checkpoint_db_path": base / "checkpoints.sqlite3",
                }
            )
        svc = WorkflowService.from_settings(settings, **kwargs)  # type: ignore[arg-type]
        self._services.append(svc)
        return svc

    def close(self) -> None:
        for svc in self._services:
            svc.close()
        self._services.clear()

    def say(self, text: str) -> None:
        typer.echo(f"• {text}")

    def show(self, text: str) -> None:
        typer.echo(f"    {text}")

    def check(self, ok: bool, reason: str) -> None:
        mark = "ok" if ok else "MISSING"
        typer.echo(f"    [{mark}] {reason}")
        if not ok:
            self.failures.append(reason)


def _invoice(name: int) -> dict[str, object]:
    return load_json_file(Path("data/invoices") / f"invoice_{name}.json")


def _visited(svc: WorkflowService, wid: str) -> list[str]:
    return [str(e.payload["node"]) for e in svc.events(wid) if str(e.event_type) == "node_started"]


def _count(svc: WorkflowService, table: str) -> int:
    return int(svc.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _decision(svc: WorkflowService, wid: str, reviewer: str, choice: str) -> WorkflowView:
    pending = svc.get(wid).pending or {}
    return svc.submit_decision(
        wid,
        {
            "reviewer_id": reviewer,
            "decision": choice,
            "reason": DEMO_REASON,
            "review_cycle": pending.get("review_cycle", 0),
        },
    )


def _first_discrepancy(view: WorkflowView) -> str:
    result = view.reconciliation_result
    if result is None or not result.discrepancies:
        return "none"
    d = result.discrepancies[0]
    return f"{d.discrepancy_id} {d.code}: {d.message}"


def _demo_exact_match(run: _DemoRun) -> None:
    svc = run.service()
    run.say("Intake of invoice INV-1040 against PO-501 (no tax, every line agrees).")
    view = svc.get(svc.start("demo-1040", _invoice(1040)).workflow_id)
    result = view.reconciliation_result
    run.show(f"status {view.status}; reconciliation {result.status if result else '-'}")
    run.check(str(view.status) == "RECONCILED", "workflow RECONCILED")
    run.check("human_review" not in _visited(svc, view.workflow_id), "no human review needed")
    run.check(_count(svc, "actions") == 0, "no action requested")


def _demo_quantity_mismatch(run: _DemoRun) -> None:
    from procurement_worker.approval import render_investigation_lines

    svc = run.service()
    run.say("Intake of invoice INV-1024: 100 units billed, PO-501 ordered 90.")
    view = svc.get(svc.start("demo-1024", _invoice(1024)).workflow_id)
    run.show(f"status {view.status}")
    run.show(f"evidence: {_first_discrepancy(view)}")
    result = view.reconciliation_result
    d = result.discrepancies[0] if result and result.discrepancies else None
    run.check(
        d is not None and d.code == "QUANTITY_OVER" and str(d.difference) == "10",
        "discrepancy QUANTITY_OVER, difference +10",
    )
    run.say("The AI investigation is advisory and labelled as such:")
    inv = view.investigation.model_dump(mode="json") if view.investigation else None
    for line in render_investigation_lines(inv)[:6]:
        run.show(line)
    run.check(
        view.investigation is not None
        and str(view.investigation.status) == "COMPLETED"
        and view.investigation.label == "AI-generated suggestion — not verified",
        "labelled AI summary present",
    )
    run.check(str(view.status) == "AWAITING_REVIEW", "paused at AWAITING_REVIEW for a human")


def _demo_supplier_mismatch(run: _DemoRun) -> None:
    from procurement_worker.errors import DecisionRejectedError

    svc = run.service()
    run.say("Intake of invoice INV-1026: the supplier on the invoice is not the PO's supplier.")
    view = svc.get(svc.start("demo-1026", _invoice(1026)).workflow_id)
    run.show(f"status {view.status}; reconciliation {view.reconciliation_status}")
    run.show(f"evidence: {_first_discrepancy(view)}")
    run.check(view.reconciliation_status == "BLOCKED", "reconciliation BLOCKED")
    run.say("A supervisor tries to approve anyway:")
    try:
        _decision(svc, view.workflow_id, "dev.supervisor", "APPROVE")
        run.check(False, "approve refused")
    except DecisionRejectedError as exc:
        run.show(f"refused ({exc.code}): {exc.message}")
        run.check(exc.code == "NOT_ALLOWED", "approve refused")
    run.say("A reviewer rejects it:")
    final = _decision(svc, view.workflow_id, "dev.reviewer", "REJECT")
    run.show(f"status {final.status}")
    run.check(str(final.status) == "REJECTED", "reject works → REJECTED")
    run.check(_count(svc, "simulated_ap_ledger") == 0, "nothing executed")


def _demo_missing_po(run: _DemoRun) -> None:
    svc = run.service()
    po_files = sorted(p.name for p in svc.settings.po_directory.glob("*.json"))
    run.say("Intake of invoice INV-1027, which references PO-999 (not in the PO repository).")
    view = svc.get(svc.start("demo-1027", _invoice(1027)).workflow_id)
    run.show(f"status {view.status}; reconciliation {view.reconciliation_status}")
    run.show(f"evidence: {_first_discrepancy(view)}")
    state = svc.graph.get_state(svc.config(view.workflow_id)).values
    run.check(view.reconciliation_status == "PO_NOT_FOUND", "PO_NOT_FOUND")
    run.check(state.get("purchase_order") is None, "no PO fabricated (purchase_order is empty)")
    run.check(
        sorted(p.name for p in svc.settings.po_directory.glob("*.json")) == po_files,
        "PO repository unchanged",
    )
    allowed = sorted((view.pending or {}).get("allowed_decisions", {}))
    run.show(f"a human must resolve it; allowed decisions: {', '.join(allowed)}")
    run.check(
        str(view.status) == "AWAITING_REVIEW" and "APPROVE" not in allowed,
        "human resolution requested (approval impossible)",
    )


def _demo_llm_unavailable(run: _DemoRun) -> None:
    from procurement_worker.llm import Transient

    baseline = run.service(subdir="baseline")  # same invoice, working LLM, own database
    expected = baseline.get(
        baseline.start("demo-1024", _invoice(1024)).workflow_id
    ).reconciliation_result
    run.say("The LLM provider fails on every call (scripted transient errors, 2 retries).")
    svc = run.service(llm_script=[Transient()])
    view = svc.get(svc.start("demo-1024", _invoice(1024)).workflow_id)
    inv = view.investigation
    run.show(
        f"investigation {inv.status if inv else '-'} after {inv.attempts if inv else 0} attempts"
    )
    run.show(f"evidence: {_first_discrepancy(view)}")
    run.check(inv is not None and str(inv.status) == "UNAVAILABLE", "investigation UNAVAILABLE")
    run.check(
        view.reconciliation_result is not None
        and expected is not None
        and view.reconciliation_result.discrepancies == expected.discrepancies
        and view.reconciliation_result.status == expected.status,
        "deterministic result identical to the run with a working LLM",
    )
    run.check(str(view.status) == "AWAITING_REVIEW", "still routed to review")


def _demo_duplicate_event(run: _DemoRun) -> None:
    svc = run.service()
    run.say("The same intake event for INV-1040 arrives twice.")
    first = svc.start("demo-1040-dup", _invoice(1040))
    again = svc.start("demo-1040-dup", _invoice(1040))
    run.show(f"first: created={first.created} {first.status}")
    run.show(f"second: created={again.created} (same workflow {again.workflow_id})")
    ignored = [
        e for e in svc.events(first.workflow_id) if str(e.event_type) == "duplicate_intake_ignored"
    ]
    run.check(_count(svc, "workflows") == 1, "one workflow")
    run.check(not again.created and len(ignored) == 1, "second intake reported as duplicate")


def _demo_interrupted_approval(run: _DemoRun) -> None:
    first = run.service()
    run.say("Process A starts INV-1024; it pauses for review.")
    wid = first.start("demo-1024-restart", _invoice(1024)).workflow_id
    run.show(f"status {first.get(wid).status}")
    first.close()
    run.say("Process A stops. Process B starts on the same files and the reviewer approves.")
    second = run.service()
    view = _decision(second, wid, "dev.reviewer", "APPROVE")
    run.show(f"status {view.status}")
    nodes = _visited(second, wid)
    reran = [
        n
        for n in ("intake_invoice", "validate_invoice", "reconcile_records")
        if nodes.count(n) != 1
    ]
    run.show("node runs: " + ", ".join(f"{n}×{nodes.count(n)}" for n in dict.fromkeys(nodes)))
    run.check(str(view.status) == "ACCEPTED", "resumed from the checkpoint → ACCEPTED")
    run.check(not reran, "earlier nodes not re-run")


def _demo_duplicate_execution(run: _DemoRun) -> None:
    svc = run.service()
    run.say("INV-1024 is approved and accepted for processing (simulated AP, not a payment).")
    wid = svc.start("demo-1024-exec", _invoice(1024)).workflow_id
    view = _decision(svc, wid, "dev.reviewer", "APPROVE")
    first_ref = view.execution_result.external_ref if view.execution_result else None
    run.show(f"status {view.status}; AP reference {first_ref}")
    run.say("The executor is called a second time with the same approved state.")
    state = svc.graph.get_state(svc.config(wid)).values
    again = svc.executor.execute(state, svc.ctx)  # type: ignore[arg-type]
    run.show(f"second execution: {again.outcome} (reference {again.external_ref})")
    run.check(again.outcome == "DUPLICATE_PREVENTED", "second execution → DUPLICATE_PREVENTED")
    run.check(_count(svc, "simulated_ap_ledger") == 1, "one ledger row")


_DEMO_FUNCTIONS = {
    1: _demo_exact_match,
    2: _demo_quantity_mismatch,
    3: _demo_supplier_mismatch,
    4: _demo_missing_po,
    5: _demo_llm_unavailable,
    6: _demo_duplicate_event,
    7: _demo_interrupted_approval,
    8: _demo_duplicate_execution,
}


def run_demo_scenario(number: int, root: Path = DEMO_ROOT) -> bool:
    """Run one scenario in ``root/<number>`` (which must not exist) and print its transcript."""
    title, fixture = DEMO_SCENARIOS[number]
    directory = root / str(number)
    directory.mkdir(parents=True)
    typer.echo(f"== Scenario {number} — {title} ({fixture}) ==")
    run = _DemoRun(number, directory)
    try:
        _DEMO_FUNCTIONS[number](run)
    except Exception as exc:
        run.failures.append(f"{type(exc).__name__}: {str(exc)[:200]}")
    finally:
        run.close()
    if run.failures:
        typer.echo(f"RESULT: FAIL ({run.failures[0]})")
    else:
        typer.echo("RESULT: PASS")
    typer.echo(
        f"   (files: {directory}; inspect with PW_WORKER_DB_PATH={directory}/worker.sqlite3)"
    )
    typer.echo("")
    return not run.failures


@app.command()
def demo(
    scenario: Annotated[
        int | None, typer.Argument(help="Scenario 1-8 (PRD §19); all when omitted.", min=1, max=8)
    ] = None,
    fresh: Annotated[
        bool, typer.Option("--fresh", help="Delete the scenario's earlier files under var/demo.")
    ] = False,
) -> None:
    """Run the eight PRD §19 demo scenarios offline (fake LLM, simulated AP, synthetic data)."""
    import shutil

    from procurement_worker.config import Settings
    from procurement_worker.observability import configure_logging

    configure_logging(Settings(_env_file=None, log_level="WARNING"))  # type: ignore[call-arg]
    numbers = [scenario] if scenario is not None else sorted(DEMO_SCENARIOS)
    for n in numbers:
        directory = DEMO_ROOT / str(n)
        if directory.exists():
            if not fresh:
                typer.echo(
                    f"Error: {directory} exists from an earlier run; use --fresh to replace it.",
                    err=True,
                )
                raise typer.Exit(EXIT_INVALID)
            shutil.rmtree(directory)
    results = {n: run_demo_scenario(n) for n in numbers}
    if len(numbers) > 1:
        typer.echo("Summary")
        for n, ok in results.items():
            typer.echo(f"  {n}. {DEMO_SCENARIOS[n][0]:<30} {'PASS' if ok else 'FAIL'}")
    if not all(results.values()):
        raise typer.Exit(1)


@contextmanager
def _service() -> Generator[WorkflowService]:
    from procurement_worker.observability import configure_logging
    from procurement_worker.service import WorkflowService

    try:
        settings = load_settings()
        configure_logging(settings)
        svc = WorkflowService.from_settings(settings)
    except WorkerError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(EXIT_INVALID) from None
    try:
        yield svc
    finally:
        svc.close()


def _print_view(view: WorkflowView) -> None:
    result = view.reconciliation_result
    typer.echo(f"Workflow {view.workflow_id} (intake {view.intake_id})")
    typer.echo(f"Workflow status: {view.status}")
    typer.echo(f"Reconciliation status: {result.status if result else '-'}")
    for issue in view.validation_errors:
        typer.echo(f"  [{issue['error_type']}] {issue['pointer']}: {issue['message']}")
    if result is not None:
        for d in ordered_discrepancies(result.discrepancies):
            typer.echo(f"  [{d.severity}] {d.discrepancy_id} {d.code}: {d.message}")
    execution = view.execution_result
    if execution is not None:
        ref = f" {execution.external_ref}" if execution.external_ref else ""
        typer.echo(f"Simulated action (not a payment): {execution.outcome}{ref}")
    if view.route_reason:
        typer.echo(f"Route reason: {view.route_reason}")
    if view.last_error:
        typer.echo(f"Last error: {view.last_error}")
    if view.escalated:
        typer.echo(f"ESCALATED: review overdue since {view.awaiting_since}")
    pending = view.pending
    if pending and pending.get("type") == "REVIEW_REQUIRED":
        typer.echo("")
        typer.echo(render_review_packet_text(pending))
    elif pending and pending.get("type") == "AWAITING_INFORMATION":
        typer.echo(
            f"Information requested (review cycle {pending.get('review_cycle')}): "
            f"{pending.get('requested')}"
        )
        if pending.get("error"):  # the review text already shows its own refusal line
            err = pending["error"]
            typer.echo(f"Last submission refused: [{err.get('code')}] {err.get('message')}")


if __name__ == "__main__":  # pragma: no cover
    app()
