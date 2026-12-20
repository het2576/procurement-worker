"""Exception taxonomy (PRD §33.1).

Only ``TransientError`` subclasses are retried (bounded, with backoff and jitter).
Data problems (validation, reconciliation) are returned as state, never raised.
"""

from __future__ import annotations


class WorkerError(Exception):
    """Base class for every error raised by the digital worker."""


# ---- Transient: retried -------------------------------------------------------
class TransientError(WorkerError):
    """A failure that may succeed if retried (bounded retries with backoff + jitter)."""


class TransientRepositoryError(TransientError):
    """SQLite busy/locked, or the PO source is temporarily unavailable."""


class LLMTransientError(TransientError):
    """LLM rate limit, 5xx or connection error."""


# ---- Outcome unknown: never retried blindly -------------------------------------
class OutcomeUnknownError(WorkerError):
    """An external action may or may not have taken effect; reconcile before retrying."""


class APTimeoutError(OutcomeUnknownError):
    """The simulated AP call timed out (it may or may not have committed)."""


# ---- Not retried ----------------------------------------------------------------
class LLMTimeoutError(WorkerError):
    """The LLM call exceeded its time budget; not retried (budget already spent)."""


class WorkflowStalledError(WorkerError):
    """The graph failed after node retries; workflow is STALLED until an operator recovers it."""


# ---- Permanent: never retried ---------------------------------------------------
class PermanentError(WorkerError):
    """A failure that will not succeed on retry; surfaced as data or as a 4xx."""


class ConfigError(PermanentError):
    """Invalid configuration (file or environment)."""


class MalformedPayloadError(PermanentError):
    """A payload is not parseable JSON or its top level is not an object."""


class IntakeConflictError(PermanentError):
    """An intake ID was reused with a different payload."""


class DuplicatePORecordError(PermanentError):
    """Two PO files carry the same po_id and the same version."""


class DecisionRejectedError(PermanentError):
    """A human decision failed validation (codes from PRD §30.5)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class DecisionConflictError(PermanentError):
    """A decision already exists for this workflow and review cycle."""


class WorkflowStateError(PermanentError):
    """The operation is not valid in the workflow's current status."""


class InvalidModelOutputError(PermanentError):
    """The LLM output failed the validation pipeline (PRD §32.6)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LLMPermanentError(PermanentError):
    """Authentication, configuration or bad request: retrying will not help."""


class APRejectedError(PermanentError):
    """The simulated AP system refused the request: definitely not executed."""


class WorkflowNotFoundError(PermanentError):
    """No workflow with this id exists."""
