"""FastAPI interface (PRD §13, §30.5). Development only.

Identity comes from the ``X-Dev-Reviewer-Id`` / ``X-Dev-Actor-Id`` headers and is checked against
``config/reviewers.dev.toml``. **This is not authentication**: anyone who can reach the API can
claim any registered identity. Every response says so in ``X-Auth-Mode: dev-only``, a warning is
logged at startup, and the app refuses to start with ``PW_ENV=production``.

Request bodies are read raw and parsed with ``ingestion.load_json_text``, so JSON numbers become
``Decimal`` and never ``float``. Responses are serialised the same way: decimals are strings.
One ``WorkflowService`` serves the process; calls into it are serialised by a lock (D-17).

The web dashboard in ``frontend/`` is a separate static client of this API. ``create_app`` serves
it at ``/`` when given its folder; it holds no business logic, so every rule stays enforced here.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from procurement_worker.errors import (
    DecisionConflictError,
    DecisionRejectedError,
    IntakeConflictError,
    MalformedPayloadError,
    WorkerError,
    WorkflowNotFoundError,
    WorkflowStalledError,
    WorkflowStateError,
)
from procurement_worker.ingestion import load_json_file, load_json_text
from procurement_worker.models import WorkflowStatus
from procurement_worker.observability import answer_questions, build_timeline

if TYPE_CHECKING:
    from procurement_worker.service import WorkflowService

log = logging.getLogger("procurement_worker.api")

MAX_BODY_BYTES = 256 * 1024
AUTH_MODE = "dev-only"
REVIEWER_HEADER = "X-Dev-Reviewer-Id"
ACTOR_HEADER = "X-Dev-Actor-Id"

# §30.5 status codes for decision refusals (NOT_OPERATOR: an operator-only call by someone else).
DECISION_STATUS: dict[str, int] = {
    "SCHEMA": 422,
    "NOT_AWAITING": 409,
    "STALE_CYCLE": 409,
    "IMPERSONATION": 403,
    "UNKNOWN_REVIEWER": 403,
    "NOT_ALLOWED": 403,
    "NO_PERMISSION": 403,
    "REASON_REQUIRED": 422,
    "BAD_CORRECTION": 422,
    "NOT_OPERATOR": 403,
}

# What /resume does per status, and the next step to name when it cannot.
RESUMABLE = {
    WorkflowStatus.AWAITING_INFORMATION: "provide information",
    WorkflowStatus.STALLED: "recover from checkpoint",
    WorkflowStatus.ACTION_UNKNOWN: "reconcile the unknown action",
}
NEXT_STEP: dict[WorkflowStatus, str] = {
    WorkflowStatus.AWAITING_REVIEW: "POST /workflows/{id}/decision",
    WorkflowStatus.IN_PROGRESS: "wait; if it stays IN_PROGRESS, an operator may recover it",
}

# Security headers. The dashboard loads only its own files; /docs needs a CDN, so it is exempt.
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
    "form-action 'self'; frame-ancestors 'none'"
)
CSP_EXEMPT = ("/docs", "/redoc", "/openapi.json")
SAMPLE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

T = TypeVar("T")


class ApiError(Exception):
    def __init__(self, http_status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message
        self.extra = extra


def _default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="json")
    raise TypeError(f"not JSON serialisable: {type(value).__name__}")


def json_response(content: Any, status: int = 200) -> Response:
    """JSON without FastAPI's encoder, which would turn ``Decimal`` into ``float``."""
    body = json.dumps(content, default=_default, ensure_ascii=False)
    return Response(content=body, status_code=status, media_type="application/json")


def _error(http_status: int, code: str, message: str, **extra: Any) -> Response:
    return json_response({"error": {"code": code, "message": message, **extra}}, http_status)


def _code_of(exc: WorkerError) -> str:
    """``WorkflowStateError`` messages start with their code (``NOT_AWAITING: ...``)."""
    head = str(exc).split(":", 1)[0]
    return head if head.isupper() and "_" in head else type(exc).__name__


def map_error(exc: Exception) -> Response:
    """Domain errors → HTTP. Messages are safe: they never contain payloads."""
    if isinstance(exc, ApiError):
        return _error(exc.http_status, exc.code, exc.message, **exc.extra)
    if isinstance(exc, DecisionRejectedError):
        return _error(DECISION_STATUS.get(exc.code, 422), exc.code, exc.message)
    if isinstance(exc, WorkflowNotFoundError):
        return _error(404, "WORKFLOW_NOT_FOUND", str(exc))
    if isinstance(exc, IntakeConflictError):
        return _error(409, "INTAKE_CONFLICT", str(exc))
    if isinstance(exc, WorkflowStateError | DecisionConflictError):
        return _error(409, _code_of(exc), str(exc))
    if isinstance(exc, MalformedPayloadError):
        return _error(400, "MALFORMED_PAYLOAD", str(exc))
    if isinstance(exc, WorkflowStalledError):
        return _error(503, "WORKFLOW_STALLED", str(exc))
    if isinstance(exc, WorkerError):
        return _error(500, type(exc).__name__, str(exc))
    log.exception("unhandled API error")
    return _error(500, "INTERNAL_ERROR", "internal error")


async def _json_body(request: Request, *, required: bool = True) -> dict[str, Any]:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ApiError(413, "PAYLOAD_TOO_LARGE", f"body exceeds {MAX_BODY_BYTES} bytes")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError(413, "PAYLOAD_TOO_LARGE", f"body exceeds {MAX_BODY_BYTES} bytes")
    if not raw.strip():
        if required:
            raise ApiError(400, "MALFORMED_PAYLOAD", "a JSON object body is required")
        return {}
    return load_json_text(raw)


def _identity(request: Request, header: str) -> str:
    """DEV-ONLY identity: the header value, checked later against the dev registry.

    This is not authentication; see the module docstring and docs/limitations.md.
    """
    value = (request.headers.get(header) or "").strip()
    if not value:
        raise ApiError(401, "IDENTITY_REQUIRED", f"header {header} is required (dev-only identity)")
    return value


def _str_field(body: dict[str, Any], name: str, *, required: bool) -> str | None:
    value = body.get(name)
    if value is None:
        if required:
            raise ApiError(422, "SCHEMA", f"{name}: required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise ApiError(422, "SCHEMA", f"{name}: expected a non-empty string")
    return value


def _sample_files(directory: Path) -> dict[str, Path]:
    """Synthetic sample invoices by name (file stem). Only these names can be read."""
    if not directory.is_dir():
        return {}
    return {
        p.stem: p
        for p in sorted(directory.glob("*.json"))
        if p.is_file() and SAMPLE_NAME.match(p.stem)
    }


def _sample_expectations(directory: Path) -> dict[str, Any]:
    """``fixture_expectations.json`` beside the samples, if present: what each one tests."""
    path = directory.parent / "fixture_expectations.json"
    try:
        return load_json_file(path) if path.is_file() else {}
    except WorkerError:
        return {}


def list_samples(directory: Path) -> list[dict[str, Any]]:
    expectations = _sample_expectations(directory)
    samples: list[dict[str, Any]] = []
    for name, path in _sample_files(directory).items():
        try:
            invoice = load_json_file(path)
        except WorkerError:
            continue  # unreadable files are not offered
        expected = expectations.get(path.name)
        expected = expected if isinstance(expected, dict) else {}
        lines = invoice.get("line_items")
        samples.append(
            {
                "name": name,
                "invoice_id": invoice.get("invoice_id"),
                "supplier_id": invoice.get("supplier_id"),
                "po_id": invoice.get("po_id"),
                "currency": invoice.get("currency"),
                "total_amount": invoice.get("total_amount"),
                "line_count": len(lines) if isinstance(lines, list) else 0,
                "expected_status": expected.get("status"),
                "expected_codes": [
                    d.get("code")
                    for d in expected.get("discrepancies") or []
                    if isinstance(d, dict) and d.get("code")
                ],
            }
        )
    return samples


def create_app(
    service_factory: Callable[[], WorkflowService], *, frontend_dir: Path | None = None
) -> FastAPI:
    """The API around one ``WorkflowService``, built at startup by ``service_factory``.

    With ``frontend_dir`` (a folder holding ``index.html``), the static dashboard is served at
    ``/``. API routes are registered first, so they always take precedence over static files.
    """
    lock = threading.Lock()
    holder: dict[str, WorkflowService] = {}

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        svc = service_factory()
        if svc.settings.env == "production":
            svc.close()
            raise RuntimeError(
                "refusing to start: the API uses dev-only identity headers, which are not "
                "authentication (PW_ENV=production)"
            )
        log.warning(
            "API identity is DEV-ONLY (%s / %s headers); this is not authentication",
            REVIEWER_HEADER,
            ACTOR_HEADER,
        )
        holder["svc"] = svc
        try:
            yield
        finally:
            holder.pop("svc", None)
            svc.close()

    app = FastAPI(
        title="Procurement Digital Worker (development)",
        description=(
            "Invoice-to-PO reconciliation. Identity headers are DEV-ONLY, not authentication."
        ),
        lifespan=lifespan,
    )

    async def call(fn: Callable[[WorkflowService], T]) -> T:
        svc = holder["svc"]

        def locked() -> T:
            with lock:
                return fn(svc)

        return await run_in_threadpool(locked)

    @app.middleware("http")
    async def auth_mode_header(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        try:
            response = await call_next(request)
        except Exception as exc:
            response = map_error(exc)
        response.headers["X-Auth-Mode"] = AUTH_MODE
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if not request.url.path.startswith(CSP_EXEMPT):
            response.headers["Content-Security-Policy"] = CSP
        return response

    @app.exception_handler(ApiError)
    @app.exception_handler(WorkerError)
    async def worker_error(_request: Request, exc: Exception) -> Response:
        return map_error(exc)

    @app.get("/health")
    async def health() -> Response:
        return json_response({"status": "ok", "auth_mode": AUTH_MODE})

    @app.post("/workflows/invoices")
    async def start_workflow(request: Request) -> Response:
        body = await _json_body(request)
        unknown = sorted(set(body) - {"intake_id", "invoice", "correlation_id"})
        if unknown:
            raise ApiError(422, "SCHEMA", f"unknown fields: {', '.join(unknown)}")
        intake_id = _str_field(body, "intake_id", required=True)
        correlation_id = _str_field(body, "correlation_id", required=False)
        invoice = body.get("invoice")
        if not isinstance(invoice, dict):
            raise ApiError(422, "SCHEMA", "invoice: expected a JSON object")
        assert intake_id is not None
        try:
            result = await call(
                lambda svc: svc.start(intake_id, invoice, correlation_id=correlation_id)
            )
        except WorkflowStalledError as exc:
            from procurement_worker.service import workflow_id_for

            return _error(
                503,
                "WORKFLOW_STALLED",
                str(exc),
                workflow_id=workflow_id_for(intake_id),
                status=WorkflowStatus.STALLED.value,
                next_step="POST /workflows/{id}/resume (operator)",
            )
        return json_response(
            {
                "workflow_id": result.workflow_id,
                "status": result.status.value,
                "created": result.created,
            },
            201 if result.created else 200,
        )

    @app.get("/workflows")
    async def list_workflows(request: Request) -> Response:
        params = request.query_params
        unknown = sorted(set(params) - {"status", "escalated"})
        if unknown:
            raise ApiError(422, "SCHEMA", f"unknown query parameters: {', '.join(unknown)}")
        raw_status = params.get("status")
        try:
            status = WorkflowStatus(raw_status.upper()) if raw_status else None
        except ValueError:
            raise ApiError(422, "SCHEMA", f"status: unknown value {raw_status!r}") from None
        raw_escalated = params.get("escalated")
        flags = {"true": True, "false": False}
        if raw_escalated is not None and raw_escalated.lower() not in flags:
            raise ApiError(422, "SCHEMA", "escalated: expected true or false")
        escalated = flags[raw_escalated.lower()] if raw_escalated is not None else None
        records = await call(lambda svc: svc.list_workflows(status, escalated=escalated))
        return json_response({"workflows": [asdict(r) for r in records]})

    @app.get("/workflows/{workflow_id}")
    async def get_workflow(workflow_id: str) -> Response:
        view = await call(lambda svc: svc.get(workflow_id))
        return json_response({**view.to_dict(), "auth_mode": AUTH_MODE})

    @app.get("/workflows/{workflow_id}/events")
    async def get_events(workflow_id: str) -> Response:
        def events(svc: WorkflowService) -> list[dict[str, Any]]:
            svc.get(workflow_id)  # 404 for an unknown workflow
            return [e.model_dump(mode="json") for e in svc.events(workflow_id)]

        return json_response({"workflow_id": workflow_id, "events": await call(events)})

    @app.get("/workflows/{workflow_id}/timeline")
    async def get_timeline(workflow_id: str) -> Response:
        def timeline(svc: WorkflowService) -> dict[str, Any]:
            view = svc.get(workflow_id)  # 404 for an unknown workflow
            rows = build_timeline(svc.events(workflow_id))
            answers = answer_questions(rows, view, svc.intakes.get_by_workflow(workflow_id))
            return {
                "workflow_id": workflow_id,
                "rows": [
                    {
                        "time": r.time,
                        "actor": r.actor,
                        "event": r.event,
                        "node": r.node,
                        "detail": r.detail,
                    }
                    for r in rows
                ],
                "answers": [{"question": q, "lines": lines} for q, lines in answers],
            }

        return json_response(await call(timeline))

    @app.post("/workflows/{workflow_id}/decision")
    async def submit_decision(workflow_id: str, request: Request) -> Response:
        reviewer_id = _identity(request, REVIEWER_HEADER)
        body = await _json_body(request)
        if "reviewer_id" in body:
            raise ApiError(
                422, "SCHEMA", f"reviewer_id comes from the {REVIEWER_HEADER} header, not the body"
            )
        decision_input = {**body, "reviewer_id": reviewer_id}
        view = await call(lambda svc: svc.submit_decision(workflow_id, decision_input))
        return json_response(view.to_dict())

    @app.post("/workflows/{workflow_id}/resume")
    async def resume(workflow_id: str, request: Request) -> Response:
        actor_id = _identity(request, ACTOR_HEADER)
        body = await _json_body(request, required=False)
        unknown = sorted(set(body) - {"note"})
        if unknown:
            raise ApiError(422, "SCHEMA", f"unknown fields: {', '.join(unknown)}")
        note = _str_field(body, "note", required=False)

        def do_resume(svc: WorkflowService) -> dict[str, Any]:
            status = svc.get(workflow_id).status
            if status is WorkflowStatus.AWAITING_INFORMATION:
                if note is None:
                    raise ApiError(422, "SCHEMA", "note: required to provide information")
                return svc.provide_information(workflow_id, actor_id, note).to_dict()
            if status is WorkflowStatus.STALLED:
                return svc.recover(workflow_id, actor_id).to_dict()
            if status is WorkflowStatus.ACTION_UNKNOWN:
                svc.resolve_unknown_actions(actor_id, workflow_id=workflow_id)
                return svc.get(workflow_id).to_dict()
            raise ApiError(
                409,
                "NOT_RESUMABLE",
                f"workflow {workflow_id} is {status.value}; /resume handles "
                + ", ".join(s.value for s in RESUMABLE),
                status=status.value,
                next_step=NEXT_STEP.get(status, "none: the workflow is finished"),
            )

        return json_response(await call(do_resume))

    # ---- Development helpers for the dashboard (synthetic data, dev-only identities) ----------

    @app.get("/dev/identities")
    async def dev_identities() -> Response:
        def identities(svc: WorkflowService) -> dict[str, Any]:
            registry = svc.reviewers
            return {
                "auth_mode": AUTH_MODE,
                "reviewers": [r.model_dump(mode="json") for r in registry.reviewers],
                "operators": [o.model_dump(mode="json") for o in registry.operators],
                "reason_min_length": svc.rules.review.reason_min_length,
            }

        return json_response(await call(identities))

    @app.get("/dev/sample-invoices")
    async def dev_samples() -> Response:
        directory = await call(lambda svc: svc.settings.sample_invoices_dir)
        return json_response({"invoices": list_samples(directory)})

    @app.get("/dev/sample-invoices/{name}")
    async def dev_sample(name: str) -> Response:
        directory = await call(lambda svc: svc.settings.sample_invoices_dir)
        path = _sample_files(directory).get(name)
        if path is None:
            raise ApiError(404, "SAMPLE_NOT_FOUND", f"no sample invoice named {name!r}")
        return json_response({"name": name, "invoice": load_json_file(path)})

    if frontend_dir is not None and (frontend_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")

    return app


def default_service() -> WorkflowService:
    from procurement_worker.config import load_settings
    from procurement_worker.observability import configure_logging
    from procurement_worker.service import WorkflowService

    settings = load_settings()
    configure_logging(settings)
    return WorkflowService.from_settings(settings)
