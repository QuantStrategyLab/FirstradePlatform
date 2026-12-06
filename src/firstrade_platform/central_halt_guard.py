"""Fail-closed reader/evaluator for the ``qsl.central_halt.v1`` marker.

The marker is published outside this repository and read immediately before a
live order path.  Any uncertainty (missing or unreadable marker, invalid JSON,
wrong schema, stale timestamp, future timestamp, expired marker or an explicit
``halted`` flag) keeps live submission blocked.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
from pathlib import Path
from typing import Any

HALT_SCHEMA = "qsl.central_halt.v1"
DEFAULT_CENTRAL_HALT_MAX_AGE_SECONDS = 14400
DEFAULT_CENTRAL_HALT_CLOCK_SKEW_SECONDS = 300

MISSING_MARKER = "MISSING_MARKER"
UNREADABLE_MARKER = "UNREADABLE_MARKER"
INVALID_MARKER = "INVALID_MARKER"
INVALID_SCHEMA = "INVALID_SCHEMA"
INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
FUTURE_TIMESTAMP = "FUTURE_TIMESTAMP"
STALE_MARKER = "STALE_MARKER"
EXPIRED_MARKER = "EXPIRED_MARKER"
HALTED_BY_MARKER = "HALTED_BY_MARKER"
CLEAR = "CLEAR"

_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


@dataclass(frozen=True)
class CentralHaltDecision:
    """Evaluated halt state plus the reason and marker identity."""

    halted: bool
    reason: str
    is_valid: bool
    checked_at: datetime
    marker_updated_at: datetime | None = None
    marker_uri: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "halted": self.halted,
            "reason": self.reason,
            "is_valid": self.is_valid,
            "checked_at": _format_utc(self.checked_at),
            "marker_updated_at": (
                _format_utc(self.marker_updated_at) if self.marker_updated_at is not None else None
            ),
            "marker_uri": self.marker_uri,
        }


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _aware_utc(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _parse_timestamp(value: object, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty RFC 3339 string")
    text = value.strip()
    if not _RFC3339_RE.fullmatch(text):
        raise ValueError(f"{field_name} must be RFC 3339")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be RFC 3339") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _decode_marker(marker: object) -> Mapping[str, Any]:
    if isinstance(marker, Mapping):
        return marker
    if isinstance(marker, bytes):
        try:
            text = marker.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("marker bytes must be UTF-8") from exc
    elif isinstance(marker, str):
        text = marker
    else:
        raise ValueError("marker must be a mapping, string, or bytes")
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("marker is not valid JSON") from exc
    if not isinstance(parsed, Mapping):
        raise ValueError("marker must decode to a JSON object")
    return parsed


def _decision(
    *,
    halted: bool,
    reason: str,
    is_valid: bool,
    now: datetime,
    marker_updated_at: datetime | None,
    marker_uri: str | None,
) -> CentralHaltDecision:
    return CentralHaltDecision(
        halted=halted,
        reason=reason,
        is_valid=is_valid,
        checked_at=now,
        marker_updated_at=marker_updated_at,
        marker_uri=marker_uri,
    )


def _self_contained_evaluate(
    marker: object,
    *,
    now: datetime,
    max_age_seconds: int,
    clock_skew_seconds: int,
    marker_uri: str | None,
) -> CentralHaltDecision:
    if marker is None:
        return _decision(
            halted=True,
            reason=MISSING_MARKER,
            is_valid=False,
            now=now,
            marker_updated_at=None,
            marker_uri=marker_uri,
        )
    try:
        payload = _decode_marker(marker)
    except ValueError:
        return _decision(
            halted=True,
            reason=INVALID_MARKER,
            is_valid=False,
            now=now,
            marker_updated_at=None,
            marker_uri=marker_uri,
        )
    if payload.get("schema") != HALT_SCHEMA:
        return _decision(
            halted=True,
            reason=INVALID_SCHEMA,
            is_valid=False,
            now=now,
            marker_updated_at=None,
            marker_uri=marker_uri,
        )
    halted_value = payload.get("halted")
    if not isinstance(halted_value, bool):
        return _decision(
            halted=True,
            reason=INVALID_SCHEMA,
            is_valid=False,
            now=now,
            marker_updated_at=None,
            marker_uri=marker_uri,
        )
    reason_value = payload.get("reason")
    if not isinstance(reason_value, str) or not reason_value.strip():
        reason_value = HALTED_BY_MARKER
    try:
        updated_at = _parse_timestamp(payload.get("updated_at"), "updated_at")
    except ValueError:
        return _decision(
            halted=True,
            reason=INVALID_TIMESTAMP,
            is_valid=False,
            now=now,
            marker_updated_at=None,
            marker_uri=marker_uri,
        )
    expires_at: datetime | None = None
    expires_raw = payload.get("expires_at")
    if expires_raw is not None:
        try:
            expires_at = _parse_timestamp(expires_raw, "expires_at")
        except ValueError:
            return _decision(
                halted=True,
                reason=INVALID_TIMESTAMP,
                is_valid=False,
                now=now,
                marker_updated_at=updated_at,
                marker_uri=marker_uri,
            )
    if updated_at > now + timedelta(seconds=clock_skew_seconds):
        return _decision(
            halted=True,
            reason=FUTURE_TIMESTAMP,
            is_valid=False,
            now=now,
            marker_updated_at=updated_at,
            marker_uri=marker_uri,
        )
    if halted_value:
        return _decision(
            halted=True,
            reason=str(reason_value).strip(),
            is_valid=True,
            now=now,
            marker_updated_at=updated_at,
            marker_uri=marker_uri,
        )
    if now - updated_at > timedelta(seconds=max_age_seconds):
        return _decision(
            halted=True,
            reason=STALE_MARKER,
            is_valid=False,
            now=now,
            marker_updated_at=updated_at,
            marker_uri=marker_uri,
        )
    if expires_at is not None and now >= expires_at:
        return _decision(
            halted=True,
            reason=EXPIRED_MARKER,
            is_valid=False,
            now=now,
            marker_updated_at=updated_at,
            marker_uri=marker_uri,
        )
    return _decision(
        halted=False,
        reason=CLEAR,
        is_valid=True,
        now=now,
        marker_updated_at=updated_at,
        marker_uri=marker_uri,
    )


def _qpk_evaluate(
    marker: object,
    *,
    now: datetime,
    max_age_seconds: int,
    clock_skew_seconds: int,
) -> Any | None:
    try:
        from quant_platform_kit.risk.central_halt import (  # type: ignore[import-not-found]
            evaluate_central_halt,
        )
    except (ImportError, AttributeError):
        return None
    return evaluate_central_halt(
        marker,
        now=now,
        max_age=timedelta(seconds=max_age_seconds),
        clock_skew=timedelta(seconds=clock_skew_seconds),
    )


def evaluate_central_halt_marker(
    marker: object,
    *,
    now: datetime | None = None,
    max_age_seconds: int = DEFAULT_CENTRAL_HALT_MAX_AGE_SECONDS,
    clock_skew_seconds: int = DEFAULT_CENTRAL_HALT_CLOCK_SKEW_SECONDS,
    marker_uri: str | None = None,
) -> CentralHaltDecision:
    """Evaluate a marker object, preferring QPK's contract when importable."""

    checked_at = _aware_utc(now or datetime.now(timezone.utc), "now")
    if not isinstance(max_age_seconds, int) or max_age_seconds <= 0:
        raise ValueError("max_age_seconds must be a positive integer")
    if not isinstance(clock_skew_seconds, int) or clock_skew_seconds < 0:
        raise ValueError("clock_skew_seconds must be a non-negative integer")

    try:
        qpk_decision = _qpk_evaluate(
            marker,
            now=checked_at,
            max_age_seconds=max_age_seconds,
            clock_skew_seconds=clock_skew_seconds,
        )
    except Exception:
        return _decision(
            halted=True,
            reason=UNREADABLE_MARKER,
            is_valid=False,
            now=checked_at,
            marker_updated_at=None,
            marker_uri=marker_uri,
        )
    if qpk_decision is not None:
        if not hasattr(qpk_decision, "reason") or not hasattr(qpk_decision, "halted"):
            return _decision(
                halted=True,
                reason=UNREADABLE_MARKER,
                is_valid=False,
                now=checked_at,
                marker_updated_at=None,
                marker_uri=marker_uri,
            )
        return CentralHaltDecision(
            halted=bool(qpk_decision.halted),
            reason=str(qpk_decision.reason),
            is_valid=bool(getattr(qpk_decision, "is_valid", False)),
            checked_at=checked_at,
            marker_updated_at=getattr(qpk_decision, "marker_updated_at", None),
            marker_uri=marker_uri,
        )
    return _self_contained_evaluate(
        marker,
        now=checked_at,
        max_age_seconds=max_age_seconds,
        clock_skew_seconds=clock_skew_seconds,
        marker_uri=marker_uri,
    )


def read_marker_bytes(uri: str, *, reader: Callable[[str], bytes] | None = None) -> bytes:
    """Read marker bytes from a local path or ``gs://`` object."""

    if reader is not None:
        return reader(uri)
    if uri.startswith("gs://"):
        from google.cloud import storage

        bucket, separator, name = uri[5:].partition("/")
        if not bucket or not separator or not name:
            raise ValueError("central_halt_uri_invalid")
        blob = storage.Client().bucket(bucket).blob(name)
        blob.reload(retry=None, timeout=30)
        if blob.size is not None and blob.size > 1024 * 1024:
            raise ValueError("central_halt_marker_too_large")
        return blob.download_as_bytes(if_generation_match=int(blob.generation), retry=None, timeout=30)
    return Path(uri).read_bytes()


def load_central_halt_decision(
    *,
    uri: str | None,
    max_age_seconds: int = DEFAULT_CENTRAL_HALT_MAX_AGE_SECONDS,
    now: datetime | None = None,
    reader: Callable[[str], bytes] | None = None,
) -> CentralHaltDecision:
    """Read and evaluate a marker URI; every failure is a halted decision."""

    checked_at = _aware_utc(now or datetime.now(timezone.utc), "now")
    normalized_uri = str(uri or "").strip()
    if not normalized_uri:
        return evaluate_central_halt_marker(
            None,
            now=checked_at,
            max_age_seconds=max_age_seconds,
            marker_uri=None,
        )
    try:
        raw_marker = read_marker_bytes(normalized_uri, reader=reader)
    except Exception as exc:
        if isinstance(exc, FileNotFoundError) or type(exc).__name__ == "NotFound":
            return _decision(
                halted=True,
                reason=MISSING_MARKER,
                is_valid=False,
                now=checked_at,
                marker_updated_at=None,
                marker_uri=normalized_uri,
            )
        return _decision(
            halted=True,
            reason=UNREADABLE_MARKER,
            is_valid=False,
            now=checked_at,
            marker_updated_at=None,
            marker_uri=normalized_uri,
        )
    try:
        marker = _decode_marker(raw_marker)
    except ValueError:
        return _decision(
            halted=True,
            reason=INVALID_MARKER,
            is_valid=False,
            now=checked_at,
            marker_updated_at=None,
            marker_uri=normalized_uri,
        )
    return evaluate_central_halt_marker(
        marker,
        now=checked_at,
        max_age_seconds=max_age_seconds,
        marker_uri=normalized_uri,
    )


__all__ = (
    "CentralHaltDecision",
    "CLEAR",
    "DEFAULT_CENTRAL_HALT_CLOCK_SKEW_SECONDS",
    "DEFAULT_CENTRAL_HALT_MAX_AGE_SECONDS",
    "HALT_SCHEMA",
    "evaluate_central_halt_marker",
    "load_central_halt_decision",
    "read_marker_bytes",
)
