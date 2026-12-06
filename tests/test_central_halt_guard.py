from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from firstrade_platform.central_halt_guard import (
    CLEAR,
    EXPIRED_MARKER,
    FUTURE_TIMESTAMP,
    HALT_SCHEMA,
    HALTED_BY_MARKER,
    INVALID_MARKER,
    INVALID_SCHEMA,
    INVALID_TIMESTAMP,
    MISSING_MARKER,
    STALE_MARKER,
    UNREADABLE_MARKER,
    evaluate_central_halt_marker,
    load_central_halt_decision,
)


FIXED_NOW = datetime(2026, 5, 1, 15, 0, 0, tzinfo=timezone.utc)


def _valid_marker(
    *,
    halted: bool = False,
    reason: str | None = None,
    updated_at: str | None = None,
    expires_at: str | None = None,
    schema: str = HALT_SCHEMA,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": schema,
        "halted": halted,
        "updated_at": updated_at if updated_at is not None else "2026-05-01T14:30:00Z",
    }
    if reason is not None:
        payload["reason"] = reason
    if expires_at is not None:
        payload["expires_at"] = expires_at
    return payload


def _install_fake_qpk_central_halt(monkeypatch: pytest.MonkeyPatch, fn) -> None:
    qpk_mod = types.ModuleType("quant_platform_kit")
    risk_mod = types.ModuleType("quant_platform_kit.risk")
    halt_mod = types.ModuleType("quant_platform_kit.risk.central_halt")
    halt_mod.evaluate_central_halt = fn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "quant_platform_kit", qpk_mod)
    monkeypatch.setitem(sys.modules, "quant_platform_kit.risk", risk_mod)
    monkeypatch.setitem(sys.modules, "quant_platform_kit.risk.central_halt", halt_mod)


def _force_local_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "firstrade_platform.central_halt_guard._qpk_evaluate",
        lambda *args, **kwargs: None,
    )


def test_load_missing_and_unreadable_markers(tmp_path: Path) -> None:
    empty_uri = load_central_halt_decision(uri="", now=FIXED_NOW)
    assert empty_uri.halted is True
    assert empty_uri.is_valid is False
    assert empty_uri.reason == MISSING_MARKER

    missing_file = load_central_halt_decision(
        uri=str(tmp_path / "does-not-exist.json"),
        now=FIXED_NOW,
    )
    assert missing_file.halted is True
    assert missing_file.is_valid is False
    assert missing_file.reason == MISSING_MARKER

    class NotFound(Exception):
        pass

    not_found = load_central_halt_decision(
        uri="gs://example-bucket/halt.json",
        now=FIXED_NOW,
        reader=lambda _uri: (_ for _ in ()).throw(NotFound("missing")),
    )
    assert not_found.halted is True
    assert not_found.reason == MISSING_MARKER

    unreadable = load_central_halt_decision(
        uri="gs://example-bucket/halt.json",
        now=FIXED_NOW,
        reader=lambda _uri: (_ for _ in ()).throw(RuntimeError("network error")),
    )
    assert unreadable.halted is True
    assert unreadable.is_valid is False
    assert unreadable.reason == UNREADABLE_MARKER

    invalid_json = load_central_halt_decision(
        uri="gs://example-bucket/halt.json",
        now=FIXED_NOW,
        reader=lambda _uri: b"{not-json",
    )
    assert invalid_json.halted is True
    assert invalid_json.is_valid is False
    assert invalid_json.reason == INVALID_MARKER


def test_evaluate_invalid_schema_and_timestamps(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_local_parser(monkeypatch)

    bad_schema = evaluate_central_halt_marker(
        _valid_marker(schema="qsl.wrong.v1"),
        now=FIXED_NOW,
    )
    assert bad_schema.halted is True
    assert bad_schema.is_valid is False
    assert bad_schema.reason == INVALID_SCHEMA

    bad_halted_type = evaluate_central_halt_marker(
        {"schema": HALT_SCHEMA, "halted": "false", "updated_at": "2026-05-01T14:30:00Z"},
        now=FIXED_NOW,
    )
    assert bad_halted_type.halted is True
    assert bad_halted_type.is_valid is False
    assert bad_halted_type.reason == INVALID_SCHEMA

    bad_updated_at = evaluate_central_halt_marker(
        _valid_marker(updated_at="2026-05-01 14:30:00"),
        now=FIXED_NOW,
    )
    assert bad_updated_at.halted is True
    assert bad_updated_at.is_valid is False
    assert bad_updated_at.reason == INVALID_TIMESTAMP

    bad_expires_at = evaluate_central_halt_marker(
        _valid_marker(expires_at="not-a-timestamp"),
        now=FIXED_NOW,
    )
    assert bad_expires_at.halted is True
    assert bad_expires_at.is_valid is False
    assert bad_expires_at.reason == INVALID_TIMESTAMP


def test_evaluate_future_stale_expired_explicit_halt_and_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_local_parser(monkeypatch)

    future_ts = (FIXED_NOW + timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    future_decision = evaluate_central_halt_marker(
        _valid_marker(updated_at=future_ts),
        now=FIXED_NOW,
    )
    assert future_decision.halted is True
    assert future_decision.is_valid is False
    assert future_decision.reason == FUTURE_TIMESTAMP

    stale_ts = (FIXED_NOW - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
    stale_decision = evaluate_central_halt_marker(
        _valid_marker(updated_at=stale_ts),
        now=FIXED_NOW,
        max_age_seconds=3600,
    )
    assert stale_decision.halted is True
    assert stale_decision.is_valid is False
    assert stale_decision.reason == STALE_MARKER

    expired_decision = evaluate_central_halt_marker(
        _valid_marker(expires_at="2026-05-01T15:00:00Z"),
        now=FIXED_NOW,
    )
    assert expired_decision.halted is True
    assert expired_decision.is_valid is False
    assert expired_decision.reason == EXPIRED_MARKER

    explicit_halt = evaluate_central_halt_marker(
        _valid_marker(halted=True, reason="MANUAL_INCIDENT_HALT"),
        now=FIXED_NOW,
    )
    assert explicit_halt.halted is True
    assert explicit_halt.is_valid is True
    assert explicit_halt.reason == "MANUAL_INCIDENT_HALT"

    explicit_halt_default_reason = evaluate_central_halt_marker(
        _valid_marker(halted=True),
        now=FIXED_NOW,
    )
    assert explicit_halt_default_reason.halted is True
    assert explicit_halt_default_reason.reason == HALTED_BY_MARKER

    clear_decision = evaluate_central_halt_marker(
        _valid_marker(halted=False, expires_at="2026-05-01T18:00:00Z"),
        now=FIXED_NOW,
    )
    assert clear_decision.halted is False
    assert clear_decision.is_valid is True
    assert clear_decision.reason == CLEAR


def test_qpk_non_import_exception_fails_closed_instead_of_falling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _exploding_qpk(*_args, **_kwargs):
        raise ValueError("signature verification failed")

    _install_fake_qpk_central_halt(monkeypatch, _exploding_qpk)

    # Even though the marker looks CLEAR to the local parser, a QPK evaluation
    # error must fail closed rather than falling back to the local parser.
    decision = evaluate_central_halt_marker(
        _valid_marker(halted=False),
        now=FIXED_NOW,
        marker_uri="gs://example-bucket/halt.json",
    )
    assert decision.halted is True
    assert decision.is_valid is False
    assert decision.reason == UNREADABLE_MARKER
    assert decision.marker_uri == "gs://example-bucket/halt.json"


def test_qpk_malformed_decision_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_qpk_central_halt(monkeypatch, lambda *_args, **_kwargs: object())

    decision = evaluate_central_halt_marker(
        _valid_marker(halted=False),
        now=FIXED_NOW,
    )
    assert decision.halted is True
    assert decision.is_valid is False
    assert decision.reason == UNREADABLE_MARKER


def test_qpk_unavailable_import_error_falls_back_to_local_parser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Remove any cached central_halt module and install a stub without evaluate_central_halt
    # so importing it raises AttributeError/ImportError.
    qpk_mod = types.ModuleType("quant_platform_kit")
    risk_mod = types.ModuleType("quant_platform_kit.risk")
    halt_mod = types.ModuleType("quant_platform_kit.risk.central_halt")
    monkeypatch.setitem(sys.modules, "quant_platform_kit", qpk_mod)
    monkeypatch.setitem(sys.modules, "quant_platform_kit.risk", risk_mod)
    monkeypatch.setitem(sys.modules, "quant_platform_kit.risk.central_halt", halt_mod)

    raw_bytes = json.dumps(_valid_marker(halted=False)).encode("utf-8")
    decision = load_central_halt_decision(
        uri="gs://example-bucket/halt.json",
        now=FIXED_NOW,
        reader=lambda _uri: raw_bytes,
    )
    assert decision.halted is False
    assert decision.is_valid is True
    assert decision.reason == CLEAR
