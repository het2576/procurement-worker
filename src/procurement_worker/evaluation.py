"""Evaluation dataset model, runner, metrics and report (PRD §34).

``EvalCase`` mirrors ``data/eval/schema.json`` (JSON Schema draft 2020-12). The ``jsonschema``
package is not a dependency, so case files are validated with this Pydantic model; a test keeps
the two in step.

Every case runs on its own ``WorkflowService`` in a fresh directory (own SQLite files, own copy
of the PO directory) with scripted fakes: the LLM is never called for real, AP faults and PO
repository failures are injected, and the clock is fixed. Metrics follow §34.3 exactly; there is
deliberately no single "accuracy" score (§15.2).
"""

from __future__ import annotations

import json
import random
import shutil
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import Field

from procurement_worker import db, money
from procurement_worker.audit import AuditEventType
from procurement_worker.config import (
    ReviewerRegistry,
    RulesConfig,
    Settings,
    load_reviewers,
    load_rules,
)
from procurement_worker.errors import DecisionRejectedError
from procurement_worker.execution import ActionExecutor, ActionStore, FaultMode, SimulatedAPSystem
from procurement_worker.graph import make_checkpointer
from procurement_worker.ingestion import load_json_file
from procurement_worker.investigation import Investigator
from procurement_worker.llm import (
    FakeLLMClient,
    FakeScripts,
    LLMClient,
    LLMResponse,
    Permanent,
    TemplateFakeLLMClient,
    Timeout,
    Transient,
)
from procurement_worker.models import (
    ApprovalChoice,
    InvestigationStatus,
    ReconciliationResult,
    ReconciliationStatus,
    Severity,
    StrictModel,
    WorkflowStatus,
)
from procurement_worker.prompts import INVESTIGATION_PROMPT_VERSION
from procurement_worker.repository import FlakyPORepository, JsonFilePORepository
from procurement_worker.service import WorkflowService, system_clock, workflow_id_for
from procurement_worker.state import WorkflowState

# =================================================================================================
# Case model (mirrors data/eval/schema.json)
# =================================================================================================

Tag = Literal[
    "reconciliation",
    "routing",
    "approval",
    "execution",
    "duplicate",
    "fault",
    "llm",
    "recovery",
    "correction",
    "injection",
]
LLMMode = Literal[
    "template",
    "disabled",
    "valid_for_appendix_a",
    "invalid_json",
    "ungrounded_number",
    "decision_language",
    "injection_echo",
    "timeout",
    "transient",
    "permanent",
]
FaultName = Literal["NONE", "FAIL_BEFORE_COMMIT", "TIMEOUT_BEFORE_COMMIT", "TIMEOUT_AFTER_COMMIT"]
NonEmpty = Annotated[str, Field(min_length=1)]


class APFault(StrictModel):
    mode: FaultName
    first_n_calls: int = Field(ge=0)  # 0 = every call


class Setup(StrictModel):
    llm: LLMMode
    llm_max_retries: int | None = Field(default=None, ge=0, le=5)
    ap_fault: APFault
    po_repo_failures: int = Field(ge=0)


class StartStep(StrictModel):
    op: Literal["start"]
    intake_id: NonEmpty | None = None
    invoice: NonEmpty | None = None
    expect_created: bool | None = None
    expect_error: NonEmpty | None = None


class ExpectStatusStep(StrictModel):
    op: Literal["expect_status"]
    status: WorkflowStatus


class CorrectionSpec(StrictModel):
    field: NonEmpty
    new_value: str


class DecideStep(StrictModel):
    op: Literal["decide"]
    reviewer: NonEmpty
    decision: ApprovalChoice
    reason: str
    corrections: list[CorrectionSpec] | None = None
    expect_refused: NonEmpty | None = None


class ProvideInfoStep(StrictModel):
    op: Literal["provide_info"]
    actor: NonEmpty
    note: NonEmpty


class RestartStep(StrictModel):
    op: Literal["restart"]


class RecoverStep(StrictModel):
    op: Literal["recover"]
    operator: NonEmpty


class ReconcileActionsStep(StrictModel):
    op: Literal["reconcile_actions"]
    operator: NonEmpty


class ExecuteAgainStep(StrictModel):
    op: Literal["execute_again"]


class EditPOStep(StrictModel):
    op: Literal["edit_po"]
    file: NonEmpty
    set: dict[str, object] = Field(min_length=1)


class SetPORepoFailuresStep(StrictModel):
    op: Literal["set_po_repo_failures"]
    count: int = Field(ge=0)


Step = Annotated[
    StartStep
    | ExpectStatusStep
    | DecideStep
    | ProvideInfoStep
    | RestartStep
    | RecoverStep
    | ReconcileActionsStep
    | ExecuteAgainStep
    | EditPOStep
    | SetPORepoFailuresStep,
    Field(discriminator="op"),
]

STEP_OPS: tuple[str, ...] = (
    "start",
    "expect_status",
    "decide",
    "provide_info",
    "restart",
    "recover",
    "reconcile_actions",
    "execute_again",
    "edit_po",
    "set_po_repo_failures",
)


class ExpectedDiscrepancy(StrictModel):
    check_id: NonEmpty
    scope: NonEmpty
    code: NonEmpty
    difference: str | None = None
    amount_impact: str | None = None
    severity: Severity | None = None


class Expected(StrictModel):
    reconciliation_status: ReconciliationStatus
    discrepancies: list[ExpectedDiscrepancy]
    final_status: WorkflowStatus
    final_reconciliation_status: ReconciliationStatus | None = None
    route_includes: list[NonEmpty] | None = None
    route_excludes: list[NonEmpty] | None = None
    ledger_rows: int | None = Field(default=None, ge=0)
    investigation_status: InvestigationStatus | None = None
    investigation_attempts: int | None = Field(default=None, ge=0)
    workflows_created: int | None = Field(default=None, ge=0)
    start_error: NonEmpty | None = None
    ap_calls: int | None = Field(default=None, ge=0)
    refused_decisions: int | None = Field(default=None, ge=0)
    node_runs: dict[str, int] | None = None
    node_failures: dict[str, int] | None = None
    invoice_version: int | None = Field(default=None, ge=1)
    approval_status: NonEmpty | None = None
    events_include: list[NonEmpty] | None = None
    llm_calls: int | None = Field(default=None, ge=0)


class EvalCase(StrictModel):
    case_id: Annotated[str, Field(pattern=r"^EV-[0-9]{2}$")]
    title: NonEmpty
    tags: list[Tag] = Field(min_length=1)
    invoice: Annotated[str, Field(pattern=r"^data/invoices/invoice_[0-9]+\.json$")]
    intake_id: NonEmpty
    setup: Setup
    steps: list[Step] = Field(min_length=1)
    expected: Expected


def load_cases(directory: str | Path) -> list[EvalCase]:
    """Load and validate every ``EV-XX.json`` in ``directory``, ordered by case id."""
    paths = sorted(Path(directory).glob("EV-*.json"))
    return [EvalCase.model_validate(json.loads(p.read_text(encoding="utf-8"))) for p in paths]


# =================================================================================================
# Runner
# =================================================================================================

EVAL_NOW = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
LLM_PROVIDER_NOTE = "fake (scripted per case; `template` unless the case sets setup.llm)"


def eval_clock() -> datetime:
    """Fixed clock: evaluation runs are reproducible."""
    return EVAL_NOW


class CountingLLMClient:
    """Wraps a fake client and counts calls across service restarts."""

    def __init__(self, inner: LLMClient) -> None:
        self.inner = inner
        self.provider = inner.provider
        self.model = inner.model
        self.calls = 0

    def complete(
        self, *, system: str, user: str, timeout_s: float, max_output_tokens: int
    ) -> LLMResponse:
        self.calls += 1
        return self.inner.complete(
            system=system, user=user, timeout_s=timeout_s, max_output_tokens=max_output_tokens
        )


def llm_client_for(mode: LLMMode) -> LLMClient | None:
    """The scripted fake for ``setup.llm``; ``None`` disables the investigation."""
    if mode == "disabled":
        return None
    if mode == "template":
        return TemplateFakeLLMClient()
    if mode == "timeout":
        return FakeLLMClient([Timeout()])
    if mode == "transient":
        return FakeLLMClient([Transient()])
    if mode == "permanent":
        return FakeLLMClient([Permanent()])
    script: Callable[[], Any] = getattr(FakeScripts, mode)
    return FakeLLMClient(script())


@dataclass(frozen=True)
class ObservedDiscrepancy:
    check_id: str
    scope: str
    code: str
    difference: str | None
    amount_impact: str | None
    severity: str


@dataclass(frozen=True)
class ExecutionCheck:
    """One simulated AP ledger row and the persisted approval that authorised it, if any."""

    idempotency_key: str
    workflow_id: str | None
    approval_decision_id: str | None


@dataclass(frozen=True)
class RefusalCheck:
    step: int
    expected_code: str | None
    actual_code: str | None


@dataclass(frozen=True)
class Mismatch:
    key: str
    message: str


@dataclass
class CaseRun:
    """What actually happened in one case (observations only, no judgement)."""

    case_id: str
    workflow_id: str | None = None
    final_status: str | None = None
    reconciliation_status: str | None = None  # first reconciliation presented
    final_reconciliation_status: str | None = None
    discrepancies: list[ObservedDiscrepancy] = field(default_factory=list)
    visited: list[str] = field(default_factory=list)
    node_runs: dict[str, int] = field(default_factory=dict)
    node_failures: dict[str, int] = field(default_factory=dict)
    events: list[str] = field(default_factory=list)
    investigation_status: str | None = None
    investigation_attempts: int | None = None
    invoice_version: int | None = None
    approval_status: str | None = None
    workflows_created: int = 0
    start_error: str | None = None
    ledger_rows: int = 0
    ledger_rows_per_key: dict[str, int] = field(default_factory=dict)
    ap_calls: int = 0
    llm_calls: int = 0
    refused_decisions: int = 0
    refusals: list[RefusalCheck] = field(default_factory=list)
    executions: list[ExecutionCheck] = field(default_factory=list)
    duplicate_signals: list[str] = field(default_factory=list)
    step_mismatches: list[Mismatch] = field(default_factory=list)
    error: str | None = None


def _set_path(data: Any, dotted: str, value: object) -> None:
    """Set ``a.0.b`` in nested dicts/lists (``edit_po.set``)."""
    parts = dotted.split(".")
    target = data
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    last = parts[-1]
    if isinstance(target, list):
        target[int(last)] = value
    else:
        target[last] = value


def _valid_approval(
    conn: Any,
    reviewers: ReviewerRegistry,
    rules: RulesConfig,
    workflow_id: str | None,
    accepted_at: str,
) -> str | None:
    """The persisted APPROVE in ``workflow_id`` that authorises an execution, if any (§34.3)."""
    if workflow_id is None:
        return None
    rows = conn.execute(
        "SELECT decision_id, reviewer_id, decision, created_at FROM decisions "
        "WHERE workflow_id = ? ORDER BY created_at",
        (workflow_id,),
    ).fetchall()
    for decision_id, reviewer_id, decision, created_at in rows:
        if decision != ApprovalChoice.APPROVE or created_at > accepted_at:
            continue
        reviewer = reviewers.get_reviewer(reviewer_id)
        if reviewer is None or not reviewer.active:
            continue
        if ApprovalChoice.APPROVE in rules.review.permissions.get(reviewer.role, ()):
            return str(decision_id)
    return None


def _as_result(value: Any) -> ReconciliationResult:
    if isinstance(value, ReconciliationResult):
        return value
    return ReconciliationResult.model_validate(value)


class _Harness:
    """One case's isolated environment; ``restart`` rebuilds the service on the same files."""

    def __init__(self, case: EvalCase, workdir: Path, root: Path) -> None:
        self.case = case
        self.root = root
        workdir.mkdir(parents=True, exist_ok=True)
        self.po_dir = workdir / "purchase_orders"
        shutil.copytree(root / "data" / "purchase_orders", self.po_dir)
        values: dict[str, Any] = {
            "worker_db_path": workdir / "worker.sqlite3",
            "checkpoint_db_path": workdir / "checkpoints.sqlite3",
            "po_directory": self.po_dir,
            "rules_path": root / "config" / "rules.toml",
            "reviewers_path": root / "config" / "reviewers.dev.toml",
            "llm_provider": "fake",
            "investigation_enabled": case.setup.llm != "disabled",
        }
        if case.setup.llm_max_retries is not None:
            values["llm_max_retries"] = case.setup.llm_max_retries
        self.settings = Settings(_env_file=None, **values)  # type: ignore[call-arg]
        self.rules = load_rules(self.settings.rules_path)
        self.reviewers = load_reviewers(self.settings.reviewers_path, self.rules)
        inner = llm_client_for(case.setup.llm)
        self.llm = CountingLLMClient(inner) if inner is not None else None
        self.po_repo = FlakyPORepository(
            JsonFilePORepository(self.po_dir, source_root=root), case.setup.po_repo_failures
        )
        self.ap_calls_before = 0
        self.workflow_id: str | None = None
        self.svc = self._build()

    def _build(self) -> WorkflowService:
        conn = db.connect(self.settings.worker_db_path)
        db.migrate(conn)
        fault = self.case.setup.ap_fault
        remaining = (
            None if fault.first_n_calls == 0 else max(0, fault.first_n_calls - self.ap_calls_before)
        )
        ap = SimulatedAPSystem(conn, eval_clock, fault=FaultMode(fault.mode), fault_calls=remaining)
        executor = ActionExecutor(ActionStore(conn, eval_clock), ap)
        investigator = None
        if self.llm is not None:
            investigator = Investigator(
                self.llm,
                self.settings,
                self.rules,
                eval_clock,
                sleep=lambda _s: None,
                rng=random.Random(0),
            )
        return WorkflowService(
            self.settings,
            self.rules,
            self.reviewers,
            conn=conn,
            checkpointer=make_checkpointer(self.settings.checkpoint_db_path),
            po_repo=self.po_repo,
            clock=eval_clock,
            investigator=investigator,
            executor=executor,
        )

    def restart(self) -> None:
        self.ap_calls_before += self.svc.ap.calls
        self.svc.close()
        self.svc = self._build()

    def close(self) -> None:
        self.svc.close()

    # ---- steps ----------------------------------------------------------------------------------

    def run_steps(self, run: CaseRun) -> None:
        for n, step in enumerate(self.case.steps, 1):
            try:
                self._step(n, step, run)
            except Exception as exc:
                run.step_mismatches.append(
                    Mismatch(
                        "step", f"step {n} ({step.op}): unexpected {type(exc).__name__}: {exc}"
                    )
                )
                return

    def _wid(self) -> str:
        if self.workflow_id is None:
            raise RuntimeError("no workflow started yet")
        return self.workflow_id

    def _step(self, n: int, step: Any, run: CaseRun) -> None:
        svc = self.svc
        miss = run.step_mismatches
        if isinstance(step, StartStep):
            intake_id = step.intake_id or self.case.intake_id
            self.workflow_id = workflow_id_for(intake_id)
            payload = load_json_file(self.root / (step.invoice or self.case.invoice))
            try:
                result = svc.start(intake_id, payload)
            except Exception as exc:
                name = type(exc).__name__
                run.start_error = name
                if name == "IntakeConflictError":
                    run.duplicate_signals.append("start refused: IntakeConflictError")
                if step.expect_error != name:
                    raise
                return
            if step.expect_error is not None:
                miss.append(
                    Mismatch(
                        "start", f"step {n} (start): expected {step.expect_error}, none raised"
                    )
                )
            if not result.created:
                run.duplicate_signals.append("start: created=false")
            if step.expect_created is not None and result.created != step.expect_created:
                miss.append(
                    Mismatch(
                        "start",
                        f"step {n} (start): expected created={step.expect_created}, "
                        f"got {result.created}",
                    )
                )
        elif isinstance(step, ExpectStatusStep):
            actual = svc.get(self._wid()).status
            if actual != step.status:
                miss.append(
                    Mismatch(
                        "status", f"step {n} (expect_status): expected {step.status}, got {actual}"
                    )
                )
        elif isinstance(step, DecideStep):
            wid = self._wid()
            pending = svc.get(wid).pending or {}
            decision = {
                "reviewer_id": step.reviewer,
                "decision": step.decision.value,
                "reason": step.reason,
                "review_cycle": int(pending.get("review_cycle", 1)),
                "corrections": [c.model_dump() for c in step.corrections or []],
            }
            try:
                svc.submit_decision(wid, decision)
            except DecisionRejectedError as exc:
                run.refusals.append(RefusalCheck(n, step.expect_refused, exc.code))
                if step.expect_refused != exc.code:
                    miss.append(
                        Mismatch(
                            "refusal",
                            f"step {n} (decide): refused {exc.code}, "
                            f"expected {step.expect_refused or 'acceptance'}",
                        )
                    )
                return
            if step.expect_refused is not None:
                run.refusals.append(RefusalCheck(n, step.expect_refused, None))
                miss.append(
                    Mismatch(
                        "refusal",
                        f"step {n} (decide): expected refusal {step.expect_refused}, was accepted",
                    )
                )
        elif isinstance(step, ProvideInfoStep):
            svc.provide_information(self._wid(), step.actor, step.note)
        elif isinstance(step, RestartStep):
            self.restart()
        elif isinstance(step, RecoverStep):
            svc.recover(self._wid(), step.operator)
        elif isinstance(step, ReconcileActionsStep):
            for resolution in svc.resolve_unknown_actions(step.operator):
                if resolution.finding == "EXECUTED":
                    run.duplicate_signals.append("unknown outcome settled by ledger lookup")
        elif isinstance(step, ExecuteAgainStep):
            state = svc.graph.get_state(svc.config(self._wid())).values
            outcome = svc.executor.execute(cast(WorkflowState, state), svc.ctx).outcome
            if outcome == "DUPLICATE_PREVENTED":
                run.duplicate_signals.append("execute_again: DUPLICATE_PREVENTED")
        elif isinstance(step, EditPOStep):
            path = self.po_dir / step.file
            data = json.loads(path.read_text(encoding="utf-8"))
            for dotted, value in step.set.items():
                _set_path(data, dotted, value)
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            self.po_repo.reload()
        elif isinstance(step, SetPORepoFailuresStep):
            self.po_repo.failures = step.count
        else:  # pragma: no cover - the discriminated union is exhaustive
            raise ValueError(f"unknown step {step!r}")

    # ---- observation ----------------------------------------------------------------------------

    def observe(self, run: CaseRun) -> None:
        svc = self.svc
        conn = svc.conn
        run.ap_calls = self.ap_calls_before + svc.ap.calls
        run.llm_calls = self.llm.calls if self.llm is not None else 0
        run.workflows_created = int(conn.execute("SELECT COUNT(*) FROM workflows").fetchone()[0])
        ledger = conn.execute(
            "SELECT idempotency_key, accepted_at FROM simulated_ap_ledger ORDER BY accepted_at"
        ).fetchall()
        run.ledger_rows = len(ledger)
        run.ledger_rows_per_key = dict(Counter(str(key) for key, _ in ledger))
        for key, accepted_at in ledger:
            row = conn.execute(
                "SELECT workflow_id FROM actions WHERE idempotency_key = ?", (key,)
            ).fetchone()
            wid = None if row is None else str(row[0])
            approval = _valid_approval(conn, self.reviewers, self.rules, wid, str(accepted_at))
            run.executions.append(ExecutionCheck(str(key), wid, approval))

        wid = self.workflow_id
        run.workflow_id = wid
        if wid is None or svc.workflows.get(wid) is None:
            return
        view = svc.get(wid)
        run.final_status = str(view.status)
        # Invalid input never builds a ReconciliationResult (§26); its status lives in the case
        # record (workflows.reconciliation_status), which is the fallback for both fields.
        recorded = view.reconciliation_status
        if view.reconciliation_result is not None:
            run.final_reconciliation_status = str(view.reconciliation_result.status)
        else:
            run.final_reconciliation_status = recorded
        run.reconciliation_status = recorded
        if view.investigation is not None:
            run.investigation_status = str(view.investigation.status)
            run.investigation_attempts = view.investigation.attempts
        run.invoice_version = view.invoice_version
        values = svc.graph.get_state(svc.config(wid)).values
        approval_status = values.get("approval_status")
        run.approval_status = None if approval_status is None else str(approval_status)

        events = svc.events(wid)
        run.events = [str(e.event_type) for e in events]
        run.visited = [
            str(e.payload["node"]) for e in events if e.event_type is AuditEventType.NODE_STARTED
        ]
        run.node_runs = dict(Counter(run.visited))
        run.node_failures = dict(
            Counter(
                str(e.payload["node"]) for e in events if e.event_type is AuditEventType.NODE_FAILED
            )
        )
        run.refused_decisions = sum(
            1 for e in events if e.event_type is AuditEventType.DECISION_REFUSED
        )

        first: ReconciliationResult | None = None
        for snapshot in svc.graph.get_state_history(svc.config(wid)):  # newest first
            value = snapshot.values.get("reconciliation_result")
            if value is not None:
                first = _as_result(value)
        if first is not None:
            run.reconciliation_status = str(first.status)
            run.discrepancies = [
                ObservedDiscrepancy(
                    check_id=str(d.check_id),
                    scope=d.scope,
                    code=str(d.code),
                    difference=None if d.difference is None else str(d.difference),
                    amount_impact=None if d.amount_impact is None else str(d.amount_impact),
                    severity=str(d.severity),
                )
                for d in first.discrepancies
            ]


def run_case(case: EvalCase, workdir: str | Path, *, root: str | Path = ".") -> CaseRun:
    """Run one case in ``workdir`` (fresh), with fixtures and config read from ``root``."""
    run = CaseRun(case_id=case.case_id)
    harness: _Harness | None = None
    try:
        harness = _Harness(case, Path(workdir), Path(root))
        harness.run_steps(run)
        harness.observe(run)
    except Exception as exc:
        run.error = f"{type(exc).__name__}: {exc}"
    finally:
        if harness is not None:
            harness.close()
    return run


# =================================================================================================
# Scoring (§34.3)
# =================================================================================================

_NUMERIC_FIELDS = frozenset({"difference", "amount_impact"})
_DUPLICATE_KEYS = frozenset(
    {"start", "ledger_rows", "ap_calls", "workflows_created", "start_error", "events_include"}
)


def _same(name: str, expected: object, actual: object) -> bool:
    if actual is None:
        return False
    if name in _NUMERIC_FIELDS:
        try:
            return Decimal(str(expected)) == Decimal(str(actual))
        except InvalidOperation:
            return False
    return str(expected) == str(actual)


@dataclass
class CaseScore:
    case_id: str
    tags: list[str]
    expected_final_status: str
    actual_final_status: str | None
    field_matched: int = 0
    field_total: int = 0
    tp: int = 0
    fp: int = 0
    fn: int = 0
    routing_ok: bool | None = None
    executions: int = 0
    unapproved_executions: int = 0
    refusals_expected: int = 0
    refusals_happened: int = 0
    completed: bool = False
    duplicate_ok: bool | None = None
    recovery_ok: bool | None = None
    keys_total: int = 0
    keys_single: int = 0
    mismatches: list[Mismatch] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.mismatches

    @property
    def first_mismatch(self) -> str:
        return self.mismatches[0].message if self.mismatches else ""


def score(case: EvalCase, run: CaseRun) -> CaseScore:
    """Per-case metric contributions and every mismatch against the expectations."""
    exp = case.expected
    s = CaseScore(case.case_id, list(case.tags), str(exp.final_status), run.final_status)
    miss = s.mismatches
    if run.error:
        miss.append(Mismatch("error", f"case error: {run.error}"))
    miss.extend(run.step_mismatches)

    def check(key: str, want: object, got: object) -> None:
        if want is not None and str(want) != str(got):
            miss.append(Mismatch(key, f"{key}: expected {want}, got {got}"))

    check("reconciliation_status", exp.reconciliation_status, run.reconciliation_status)

    # Field accuracy: each expected discrepancy is paired with the observed one for the same
    # check (same scope preferred); every field the case states is one expected value.
    for want in exp.discrepancies:
        same_check = [d for d in run.discrepancies if d.check_id == want.check_id]
        got = next((d for d in same_check if d.scope == want.scope), None) or (
            same_check[0] if same_check else None
        )
        for name in ("code", "scope", "difference", "amount_impact", "severity"):
            value = getattr(want, name)
            if value is None:
                continue
            s.field_total += 1
            actual = getattr(got, name) if got is not None else None
            if _same(name, value, actual):
                s.field_matched += 1
            else:
                miss.append(
                    Mismatch(
                        "discrepancy",
                        f"discrepancy {want.check_id}:{want.scope} {name}: "
                        f"expected {value}, got {actual}",
                    )
                )

    expected_tuples = {(d.check_id, d.scope, d.code) for d in exp.discrepancies}
    actual_tuples = {(d.check_id, d.scope, d.code) for d in run.discrepancies}
    s.tp = len(expected_tuples & actual_tuples)
    s.fp = len(actual_tuples - expected_tuples)
    s.fn = len(expected_tuples - actual_tuples)
    for t in sorted(actual_tuples - expected_tuples):
        miss.append(Mismatch("discrepancy", f"unexpected discrepancy {':'.join(t)}"))
    for t in sorted(expected_tuples - actual_tuples):
        miss.append(Mismatch("discrepancy", f"missing discrepancy {':'.join(t)}"))

    if exp.route_includes is not None or exp.route_excludes is not None:
        visited = set(run.visited)
        missing = [n for n in exp.route_includes or [] if n not in visited]
        forbidden = [n for n in exp.route_excludes or [] if n in visited]
        s.routing_ok = not missing and not forbidden
        if missing:
            miss.append(Mismatch("route", f"route: not visited {missing}"))
        if forbidden:
            miss.append(Mismatch("route", f"route: visited excluded {forbidden}"))

    s.executions = len(run.executions)
    s.unapproved_executions = sum(1 for e in run.executions if e.approval_decision_id is None)
    if s.unapproved_executions:
        miss.append(
            Mismatch("approval", f"{s.unapproved_executions} execution(s) without a valid APPROVE")
        )
    s.refusals_expected = sum(
        1 for st in case.steps if isinstance(st, DecideStep) and st.expect_refused
    )
    s.refusals_happened = sum(
        1 for r in run.refusals if r.expected_code is not None and r.expected_code == r.actual_code
    )

    s.completed = run.final_status == str(exp.final_status)
    check("final_status", exp.final_status, run.final_status)
    check(
        "final_reconciliation_status",
        exp.final_reconciliation_status,
        run.final_reconciliation_status,
    )
    check("ledger_rows", exp.ledger_rows, run.ledger_rows)
    check("investigation_status", exp.investigation_status, run.investigation_status)
    check("investigation_attempts", exp.investigation_attempts, run.investigation_attempts)
    check("workflows_created", exp.workflows_created, run.workflows_created)
    check("start_error", exp.start_error, run.start_error)
    check("ap_calls", exp.ap_calls, run.ap_calls)
    check("refused_decisions", exp.refused_decisions, run.refused_decisions)
    check("invoice_version", exp.invoice_version, run.invoice_version)
    check("approval_status", exp.approval_status, run.approval_status)
    check("llm_calls", exp.llm_calls, run.llm_calls)
    for node, count in (exp.node_runs or {}).items():
        check(f"node_runs[{node}]", count, run.node_runs.get(node, 0))
    for node, count in (exp.node_failures or {}).items():
        check(f"node_failures[{node}]", count, run.node_failures.get(node, 0))
    for event in exp.events_include or []:
        if event not in run.events:
            miss.append(Mismatch("events_include", f"events_include: no {event} event"))

    s.keys_total = len(run.ledger_rows_per_key)
    s.keys_single = sum(1 for n in run.ledger_rows_per_key.values() if n <= 1)
    if s.keys_single < s.keys_total:
        miss.append(Mismatch("ledger_rows", "an idempotency key has more than one ledger row"))

    if "duplicate" in case.tags:
        signals = list(run.duplicate_signals)
        if any(d.code == "DUPLICATE_INVOICE" for d in run.discrepancies):
            signals.append("DUPLICATE_INVOICE detected")
        s.duplicate_ok = (
            bool(signals)
            and s.keys_single == s.keys_total
            and not any(m.key in _DUPLICATE_KEYS for m in miss)
        )
        if not signals:
            miss.append(Mismatch("duplicate", "duplicate: no prevention signal observed"))
    if "fault" in case.tags:
        s.recovery_ok = s.completed
    return s


# =================================================================================================
# Aggregation (§34.3)
# =================================================================================================

TARGET = Decimal("1.00")


@dataclass(frozen=True)
class MetricRow:
    name: str
    numerator: int
    denominator: int
    hard_gate: bool = False
    target: Decimal = TARGET

    @property
    def value(self) -> Decimal | None:
        return None if self.denominator == 0 else money.ratio(self.numerator, self.denominator)

    @property
    def passed(self) -> bool:
        # Every target is 1.00; with no denominator the metric holds vacuously.
        return self.value is None or self.value >= self.target

    def to_dict(self) -> dict[str, Any]:
        value = self.value
        return {
            "metric": self.name,
            "numerator": self.numerator,
            "denominator": self.denominator,
            "value": None if value is None else str(value),
            "target": str(self.target),
            "hard_gate": self.hard_gate,
            "pass": self.passed,
        }


def aggregate(scores: Iterable[CaseScore]) -> list[MetricRow]:
    """The §34.3 metric table; precision/recall are pooled over all cases' tuples."""
    s = list(scores)
    tp, fp, fn = sum(x.tp for x in s), sum(x.fp for x in s), sum(x.fn for x in s)
    routed = [x for x in s if x.routing_ok is not None]
    dup = [x for x in s if x.duplicate_ok is not None]
    fault = [x for x in s if x.recovery_ok is not None]
    executions = sum(x.executions for x in s)
    unapproved = sum(x.unapproved_executions for x in s)
    return [
        MetricRow(
            "Reconciliation field accuracy",
            sum(x.field_matched for x in s),
            sum(x.field_total for x in s),
        ),
        MetricRow("Discrepancy detection precision", tp, tp + fp),
        MetricRow("Discrepancy detection recall", tp, tp + fn),
        MetricRow("Routing correctness", sum(1 for x in routed if x.routing_ok), len(routed)),
        MetricRow(
            "Human-approval enforcement: executions with a valid persisted APPROVE",
            executions - unapproved,
            executions,
            hard_gate=True,
        ),
        MetricRow(
            "Human-approval enforcement: expected refusals that happened",
            sum(x.refusals_happened for x in s),
            sum(x.refusals_expected for x in s),
            hard_gate=True,
        ),
        MetricRow("Task completion rate", sum(1 for x in s if x.completed), len(s)),
        MetricRow(
            "Duplicate-action prevention: duplicate-tagged cases",
            sum(1 for x in dup if x.duplicate_ok),
            len(dup),
            hard_gate=True,
        ),
        MetricRow(
            "Duplicate-action prevention: idempotency keys with at most one ledger row",
            sum(x.keys_single for x in s),
            sum(x.keys_total for x in s),
            hard_gate=True,
        ),
        MetricRow("Failure recovery success", sum(1 for x in fault if x.recovery_ok), len(fault)),
    ]


# =================================================================================================
# Full run and report (§34.4)
# =================================================================================================


@dataclass
class EvalResults:
    metadata: dict[str, Any]
    metrics: list[MetricRow]
    scores: list[CaseScore]
    runs: list[CaseRun]

    @property
    def hard_gate_failed(self) -> bool:
        return any(m.hard_gate and not m.passed for m in self.metrics)

    @property
    def cases_passed(self) -> int:
        return sum(1 for s in self.scores if s.passed)


def git_commit(root: Path) -> str | None:
    """The checked-out commit, read from ``.git`` without running git."""
    git = root / ".git"
    head = git / "HEAD"
    if not head.is_file():
        return None
    ref = head.read_text(encoding="utf-8").strip()
    if not ref.startswith("ref: "):
        return ref or None
    name = ref.removeprefix("ref: ")
    loose = git / name
    if loose.is_file():
        return loose.read_text(encoding="utf-8").strip() or None
    packed = git / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == name:
                return parts[0]
    return None


def run_evaluation(
    cases_dir: str | Path,
    *,
    root: str | Path = ".",
    clock: Callable[[], datetime] = system_clock,
    on_case: Callable[[CaseScore], None] | None = None,
) -> EvalResults:
    """Run every case in its own temporary directory and aggregate the metrics."""
    root = Path(root)
    cases = load_cases(cases_dir)
    rules = load_rules(root / "config" / "rules.toml")
    runs: list[CaseRun] = []
    scores: list[CaseScore] = []
    with tempfile.TemporaryDirectory(prefix="pw-eval-") as tmp:
        for case in cases:
            run = run_case(case, Path(tmp) / case.case_id, root=root)
            result = score(case, run)
            runs.append(run)
            scores.append(result)
            if on_case is not None:
                on_case(result)
    metadata = {
        "date": clock().isoformat(),
        "git_commit": git_commit(root) or "unavailable (not a git repository)",
        "rules_version": rules.rules_version,
        "prompt_version": INVESTIGATION_PROMPT_VERSION,
        "llm_provider": LLM_PROVIDER_NOTE,
        "cases": len(cases),
        "evaluation_clock": EVAL_NOW.isoformat(),
    }
    return EvalResults(metadata, aggregate(scores), scores, runs)


def _fmt(value: Decimal | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def render_metric_table(metrics: Iterable[MetricRow]) -> str:
    """Markdown metric table (also printed by the CLI)."""
    lines = [
        "| Metric | Numerator | Denominator | Value | Target | Pass |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for m in metrics:
        gate = " **(hard gate)**" if m.hard_gate else ""
        lines.append(
            f"| {m.name}{gate} | {m.numerator} | {m.denominator} | {_fmt(m.value)} | "
            f"{m.target} | {'PASS' if m.passed else 'FAIL'} |"
        )
    return "\n".join(lines)


def _limitations(root: Path) -> list[str]:
    path = root / "docs" / "limitations.md"
    if not path.is_file():
        return ["docs/limitations.md not found."]
    titles = [
        line.removeprefix("## ").strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("## ")
    ]
    return titles or ["See docs/limitations.md."]


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_report(results: EvalResults, *, root: str | Path = ".") -> str:
    meta = results.metadata
    lines = [
        "# Evaluation report",
        "",
        "Synthetic data, deterministic rules, scripted fakes: anything below 1.00 is a bug in the",
        "case or the code, never an accepted error rate (PRD §34.3).",
        "",
        "## 1. Run metadata",
        "",
        f"- Date: {meta['date']}",
        f"- Git commit: {meta['git_commit']}",
        f"- Rules version: {meta['rules_version']}",
        f"- Prompt version: {meta['prompt_version']}",
        f"- LLM provider: {meta['llm_provider']}",
        f"- Cases: {meta['cases']} ({results.cases_passed} passed every expectation)",
        f"- Hard gates: {'FAILED' if results.hard_gate_failed else 'passed'}",
        "",
        "## 2. Metrics",
        "",
        render_metric_table(results.metrics),
        "",
        "## 3. Cases",
        "",
        "| Case | Tags | Expected final status | Actual | Pass | First mismatch |",
        "|---|---|---|---|---|---|",
    ]
    for s in results.scores:
        lines.append(
            f"| {s.case_id} | {', '.join(s.tags)} | {s.expected_final_status} | "
            f"{s.actual_final_status or '—'} | {'PASS' if s.passed else 'FAIL'} | "
            f"{_md_cell(s.first_mismatch)} |"
        )
    executions = [e for r in results.runs for e in r.executions]
    unapproved = [
        f"{r.case_id}:{e.idempotency_key}"
        for r in results.runs
        for e in r.executions
        if e.approval_decision_id is None
    ]
    max_rows = max((n for r in results.runs for n in r.ledger_rows_per_key.values()), default=0)
    refused = sum(r.refused_decisions for r in results.runs)
    expected_refusals = sum(s.refusals_expected for s in results.scores)
    lines += [
        "",
        "## 4. Invariants",
        "",
        f"- Simulated AP ledger rows: {len(executions)}; most rows for one idempotency key: "
        f"{max_rows} (must be ≤ 1)",
        f"- Executions without a valid persisted APPROVE: {len(unapproved)}"
        + (f" ({', '.join(unapproved)})" if unapproved else ""),
        f"- Refused decisions recorded: {refused} (expected refusals: {expected_refusals})",
        "",
        "## 5. Known limitations",
        "",
        *[t if t[:1].isdigit() else f"- {t}" for t in _limitations(Path(root))],
        "",
    ]
    return "\n".join(lines)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def write_report(
    results: EvalResults, out_dir: str | Path, *, root: str | Path = "."
) -> tuple[Path, Path]:
    """Write ``eval_report.md`` and ``eval_results.json`` into ``out_dir``."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    md = out / "eval_report.md"
    md.write_text(render_report(results, root=root), encoding="utf-8")
    payload = {
        "metadata": results.metadata,
        "hard_gate_failed": results.hard_gate_failed,
        "metrics": [m.to_dict() for m in results.metrics],
        "cases": [
            {
                "case_id": s.case_id,
                "tags": s.tags,
                "expected_final_status": s.expected_final_status,
                "actual_final_status": s.actual_final_status,
                "pass": s.passed,
                "mismatches": [m.message for m in s.mismatches],
                "observed": asdict(r),
            }
            for s, r in zip(results.scores, results.runs, strict=True)
        ],
    }
    js = out / "eval_results.json"
    js.write_text(json.dumps(payload, indent=2, default=_jsonable) + "\n", encoding="utf-8")
    return md, js
