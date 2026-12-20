"""Decimal-safe JSON loading, canonical JSON, hashing, intake envelope.

JSON numbers never pass through ``float``: they are parsed with ``parse_float=Decimal``.
NaN/Infinity literals are rejected.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, Field

from procurement_worker.errors import MalformedPayloadError
from procurement_worker.models import StrictModel


def _reject_constant(name: str) -> Any:
    raise MalformedPayloadError(f"JSON constant {name} is not allowed")


def load_json_text(text: str | bytes) -> dict[str, Any]:
    """Parse JSON with ``Decimal`` numbers; the top level must be an object."""
    try:
        data = json.loads(text, parse_float=Decimal, parse_constant=_reject_constant)
    except MalformedPayloadError:
        raise
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise MalformedPayloadError(f"invalid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise MalformedPayloadError(
            f"top-level JSON value must be an object, got {type(data).__name__}"
        )
    return data


def load_json_file(path: str | Path) -> dict[str, Any]:
    """Load a UTF-8 JSON object file with ``Decimal`` numbers."""
    return load_json_text(Path(path).read_text(encoding="utf-8"))


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"{type(value).__name__} is not JSON serialisable")


def canonical_json(payload: Any) -> str:
    """Stable JSON: sorted keys, compact separators, ``Decimal`` via ``str()``."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    )


def payload_sha256(payload: Any) -> str:
    """Hex SHA-256 of ``canonical_json(payload)``."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class IntakeEnvelope(StrictModel):
    """A received intake: immutable payload plus identifiers."""

    intake_id: str = Field(min_length=1, max_length=128)
    payload: dict[str, Any]
    correlation_id: str = Field(min_length=1)
    received_at: AwareDatetime
