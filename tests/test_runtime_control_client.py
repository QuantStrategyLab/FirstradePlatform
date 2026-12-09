"""Tests for Firstrade fail-closed Console runtime-control-config client."""

from __future__ import annotations

import json
import urllib.error

import pytest

from firstrade_platform.application import rebalance_service
from firstrade_platform.application.runtime_control_client import (
    CONTROL_ENDPOINT_ENV,
    CONTROL_TOKEN_ENV,
    EXPECTED_SCHEMA,
    apply_runtime_control_gate,
    fetch_runtime_control_config,
    is_explicit_control_plane_pause,
)

ENDPOINT = "https://console.example/api/internal/runtime-control-config"
TOKEN = "synthetic_runtime_control_config_read_token_0001"


class _FakeResp:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.status = status
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    def read(self, _limit: int = -1) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _FakeOpener:
    def __init__(self, response: _FakeResp | Exception) -> None:
        self.response = response
        self.requests: list[object] = []

    def open(self, req: object, timeout: float = 5.0) -> _FakeResp:
        self.requests.append(req)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_unconfigured_preserves_local_behavior() -> None:
    decision = fetch_runtime_control_config(platform="firstrade", account="live", env={})
    assert decision.configured is False
    assert decision.trading_enabled is True
    dry_run, dec = apply_runtime_control_gate(False, platform="firstrade", account="live", env={})
    assert dry_run is False
    assert dec is not None and dec.configured is False


def test_invalid_endpoint_and_missing_token_fail_closed() -> None:
    bad_url = fetch_runtime_control_config(
        platform="firstrade",
        account="live",
        env={CONTROL_ENDPOINT_ENV: "http://[invalid", CONTROL_TOKEN_ENV: TOKEN},
    )
    assert bad_url.configured is True
    assert bad_url.trading_enabled is False
    assert bad_url.reason == "invalid_control_endpoint"

    no_tok = fetch_runtime_control_config(
        platform="firstrade",
        account="live",
        env={CONTROL_ENDPOINT_ENV: ENDPOINT},
    )
    assert no_tok.configured is True
    assert no_tok.trading_enabled is False
    assert no_tok.reason == "missing_control_token"


def test_paused_and_network_error_clamp_live_to_dry_run() -> None:
    paused_opener = _FakeOpener(_FakeResp({
        "ok": True,
        "schema_version": EXPECTED_SCHEMA,
        "control": {
            "found": True,
            "observation_role": "paused",
            "execution_mode": "paused",
            "strategy_profile": "ibit_smart_dca",
            "trading_enabled": False,
            "risk_tier": "GROWTH_COMPOUNDING",
            "revision": 1,
        },
    }))
    paused = fetch_runtime_control_config(
        platform="firstrade",
        account="live",
        env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
        opener=paused_opener,
    )
    assert paused.ok is True
    assert paused.trading_enabled is False
    assert paused.reason == "control_plane_paused"

    err_opener = _FakeOpener(urllib.error.URLError("timeout"))
    unreachable = fetch_runtime_control_config(
        platform="firstrade",
        account="live",
        env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
        opener=err_opener,
    )
    assert unreachable.ok is False
    assert unreachable.trading_enabled is False

    dry_run, _ = apply_runtime_control_gate(
        False,
        platform="firstrade",
        account="live",
        fetcher=lambda **_kw: paused,
    )
    assert dry_run is True


def test_fail_closed_on_each_conjunction_clause_and_http_schema_errors() -> None:
    env = {CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN}
    # Even if Console echoes trading_enabled=True, each individual invalid clause must fail closed.
    negative_controls = [
        {"found": False, "observation_role": "active", "execution_mode": "live", "strategy_profile": "ibit_smart_dca", "trading_enabled": True},
        {"found": True, "observation_role": "paused", "execution_mode": "live", "strategy_profile": "ibit_smart_dca", "trading_enabled": True},
        {"found": True, "observation_role": "active", "execution_mode": "paper", "strategy_profile": "ibit_smart_dca", "trading_enabled": True},
        {"found": True, "observation_role": "active", "execution_mode": "live", "strategy_profile": "snapshot_only", "trading_enabled": True},
        {"found": True, "observation_role": "active", "execution_mode": "live", "strategy_profile": None, "trading_enabled": True},
    ]
    for ctrl in negative_controls:
        opener = _FakeOpener(_FakeResp({"ok": True, "schema_version": EXPECTED_SCHEMA, "control": ctrl}))
        dec = fetch_runtime_control_config(platform="firstrade", account="live", env=env, opener=opener)
        assert dec.trading_enabled is False, f"expected fail-closed for {ctrl}"

    # HTTP error, invalid JSON, and invalid schema must all fail closed.
    http_err = _FakeOpener(urllib.error.HTTPError(ENDPOINT, 503, "Service Unavailable", hdrs=None, fp=None))
    assert fetch_runtime_control_config(platform="firstrade", account="live", env=env, opener=http_err).reason == "control_http_503"

    bad_json = _FakeOpener(_FakeResp(b"not-json"))
    assert fetch_runtime_control_config(platform="firstrade", account="live", env=env, opener=bad_json).reason == "invalid_control_json"

    bad_schema = _FakeOpener(_FakeResp({"ok": True, "schema_version": "wrong.v1", "control": {}}))
    assert fetch_runtime_control_config(platform="firstrade", account="live", env=env, opener=bad_schema).reason == "invalid_control_payload"

    # Malformed required field types must fail closed as invalid_control_payload (never coerced with str()).
    malformed_controls = [
        {"found": True, "observation_role": "active", "execution_mode": "live", "strategy_profile": 123, "trading_enabled": True},
        {"found": True, "observation_role": 123, "execution_mode": "live", "strategy_profile": "ibit_smart_dca", "trading_enabled": True},
        {"found": True, "observation_role": "active", "execution_mode": True, "strategy_profile": "ibit_smart_dca", "trading_enabled": True},
        {"found": "true", "observation_role": "active", "execution_mode": "live", "strategy_profile": "ibit_smart_dca", "trading_enabled": True},
        {"found": True, "observation_role": "active", "execution_mode": "live", "strategy_profile": "ibit_smart_dca", "trading_enabled": 1},
        {"found": True, "observation_role": "active", "execution_mode": "live", "strategy_profile": "ibit_smart_dca", "trading_enabled": True, "revision": True},
        {"found": True, "observation_role": "active", "execution_mode": "live", "strategy_profile": [], "trading_enabled": True},
    ]
    for ctrl in malformed_controls:
        opener = _FakeOpener(_FakeResp({"ok": True, "schema_version": EXPECTED_SCHEMA, "control": ctrl}))
        dec = fetch_runtime_control_config(platform="firstrade", account="live", env=env, opener=opener)
        assert dec.ok is False, f"expected ok=False for malformed {ctrl}"
        assert dec.trading_enabled is False, f"expected fail-closed for malformed {ctrl}"
        assert dec.reason == "invalid_control_payload", f"expected invalid_control_payload for {ctrl}"


def test_active_live_permits_execution() -> None:
    active_opener = _FakeOpener(_FakeResp({
        "ok": True,
        "schema_version": EXPECTED_SCHEMA,
        "control": {
            "found": True,
            "observation_role": "active",
            "execution_mode": "live",
            "strategy_profile": "ibit_smart_dca",
            "trading_enabled": True,
            "risk_tier": "GROWTH_COMPOUNDING",
            "revision": 2,
        },
    }))
    active = fetch_runtime_control_config(
        platform="firstrade",
        account="live",
        env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
        opener=active_opener,
    )
    assert active.ok is True
    assert active.trading_enabled is True
    dry_run, _ = apply_runtime_control_gate(
        False,
        platform="firstrade",
        account="live",
        fetcher=lambda **_kw: active,
    )
    assert dry_run is False


@pytest.mark.parametrize(
    ("role", "mode", "reason"),
    [
        ("paused", "paused", "control_plane_paused"),
        ("snapshot_only", "live", "control_plane_snapshot_only"),
    ],
)
def test_explicit_pause_decision_clamps_dry_run_and_matches_helper(
    role: str, mode: str, reason: str
) -> None:
    decision = fetch_runtime_control_config(
        platform="firstrade",
        account="live",
        env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
        opener=_FakeOpener(_FakeResp({
            "ok": True,
            "schema_version": EXPECTED_SCHEMA,
            "control": {
                "found": True,
                "observation_role": role,
                "execution_mode": mode,
                "strategy_profile": "ibit_smart_dca",
                "trading_enabled": False,
                "risk_tier": "GROWTH_COMPOUNDING",
                "revision": 4,
            },
        })),
    )
    assert decision.ok is True and decision.trading_enabled is False
    assert decision.reason == reason
    dry_run, gated = apply_runtime_control_gate(
        False,
        platform="firstrade",
        account="live",
        fetcher=lambda **_kw: decision,
    )
    assert dry_run is True
    assert gated is decision
    assert is_explicit_control_plane_pause(gated) is True


def test_run_strategy_cycle_clamps_dry_run_when_control_plane_pauses(monkeypatch) -> None:
    observed_dry_run: list[bool] = []
    seen_env: list[dict[str, str]] = []

    def _fake_gate(dry_run_only: bool, *, env=None, **_kw: object):
        seen_env.append(dict(env or {}))
        return True, fetch_runtime_control_config(
            platform="firstrade",
            account="live",
            env={CONTROL_ENDPOINT_ENV: ENDPOINT},
        )

    monkeypatch.setattr(rebalance_service, "apply_runtime_control_gate", _fake_gate)
    monkeypatch.setattr(
        rebalance_service,
        "dca_execution_unsupported_reason",
        lambda _profile: "stop_early_for_test",
    )
    monkeypatch.setattr(
        rebalance_service,
        "_unsupported_strategy_execution_result",
        lambda *, settings, **_kw: (observed_dry_run.append(settings.dry_run_only) or {"ok": True, "dry_run_only": settings.dry_run_only}),
    )
    monkeypatch.setattr(rebalance_service, "load_strategy_plugin_signals", lambda *_a, **_kw: ({}, None))
    monkeypatch.setattr(rebalance_service, "evaluate_bucket_e_cap", lambda **_kw: None)
    monkeypatch.setattr(rebalance_service, "load_central_halt_decision", lambda **_kw: None)
    monkeypatch.setattr(rebalance_service, "build_translator", lambda _lang: None)

    settings = rebalance_service.PlatformRuntimeSettings(
        project_id="example-project",
        account_prefix="FIRSTRADE",
        account_region="US",
        strategy_profile="ibit_smart_dca",
        strategy_display_name="IBIT Smart DCA",
        strategy_domain="us_equity",
        notify_lang="en",
        tg_token=None,
        tg_chat_id=None,
        dry_run_only=False,
        live_trading_enabled=True,
        run_strategy_on_http=True,
        live_order_ack=True,
        max_order_notional_usd=100.0,
    )
    fake_env = {CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN}
    result = rebalance_service.run_strategy_cycle(
        runtime_settings=settings,
        env_reader=lambda k, default="": fake_env.get(k, default),
    )
    assert observed_dry_run == [True]
    assert result["dry_run_only"] is True
    assert seen_env[0][CONTROL_ENDPOINT_ENV] == ENDPOINT
    assert result["runtime_control"]["configured"] is True
    assert result["runtime_control"]["trading_enabled"] is False
    assert result["runtime_control"]["reason"] == "missing_control_token"


def test_run_strategy_cycle_permits_live_and_attaches_diagnostics(monkeypatch) -> None:
    observed_dry_run: list[bool] = []
    active_decision = fetch_runtime_control_config(
        platform="firstrade",
        account="live",
        env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
        opener=_FakeOpener(_FakeResp({
            "ok": True,
            "schema_version": EXPECTED_SCHEMA,
            "control": {
                "found": True,
                "observation_role": "active",
                "execution_mode": "live",
                "strategy_profile": "ibit_smart_dca",
                "trading_enabled": True,
                "risk_tier": "GROWTH_COMPOUNDING",
                "revision": 3,
            },
        })),
    )

    monkeypatch.setattr(
        rebalance_service,
        "apply_runtime_control_gate",
        lambda _dry_run_only, **_kw: (False, active_decision),
    )
    monkeypatch.setattr(
        rebalance_service,
        "dca_execution_unsupported_reason",
        lambda _profile: "stop_early_for_test",
    )
    monkeypatch.setattr(
        rebalance_service,
        "_unsupported_strategy_execution_result",
        lambda *, settings, **_kw: (observed_dry_run.append(settings.dry_run_only) or {"ok": True, "dry_run_only": settings.dry_run_only}),
    )
    monkeypatch.setattr(rebalance_service, "load_strategy_plugin_signals", lambda *_a, **_kw: ({}, None))
    monkeypatch.setattr(rebalance_service, "evaluate_bucket_e_cap", lambda **_kw: None)
    monkeypatch.setattr(rebalance_service, "load_central_halt_decision", lambda **_kw: None)
    monkeypatch.setattr(rebalance_service, "build_translator", lambda _lang: None)

    settings = rebalance_service.PlatformRuntimeSettings(
        project_id="example-project",
        account_prefix="FIRSTRADE",
        account_region="US",
        strategy_profile="ibit_smart_dca",
        strategy_display_name="IBIT Smart DCA",
        strategy_domain="us_equity",
        notify_lang="en",
        tg_token=None,
        tg_chat_id=None,
        dry_run_only=False,
        live_trading_enabled=True,
        run_strategy_on_http=True,
        live_order_ack=True,
        max_order_notional_usd=100.0,
    )
    result = rebalance_service.run_strategy_cycle(
        runtime_settings=settings,
        env_reader=lambda _k, default="": default,
    )
    assert observed_dry_run == [False]
    assert result["dry_run_only"] is False
    assert result["runtime_control"]["configured"] is True
    assert result["runtime_control"]["trading_enabled"] is True
    assert result["runtime_control"]["reason"] == "control_plane_active"
    assert result["runtime_control"]["revision"] == 3
