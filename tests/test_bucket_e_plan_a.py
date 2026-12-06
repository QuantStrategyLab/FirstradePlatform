from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from quant_platform_kit.common.models import ExecutionReport, QuoteSnapshot
from quant_platform_kit.common.strategy_contracts import PositionTarget, StrategyDecision

from firstrade_platform import main
from firstrade_platform.application import rebalance_service
from firstrade_platform.application.bucket_e_cap import (
    CAP_REACHED_REASON,
    STALE_REASON,
    URI_MISSING_REASON,
    evaluate_bucket_e_cap,
)
from firstrade_platform.application.execution_service import (
    BUCKET_E_PLAN_A_BUY_CAP_PAUSED_REASON,
    BUCKET_E_PLAN_A_BUY_IBIT_ONLY_REASON,
    execute_value_target_plan,
)
from firstrade_platform.application.firstrade_client import FirstradeCredentials
from firstrade_platform.central_halt_guard import (
    EXPIRED_MARKER,
    FUTURE_TIMESTAMP,
    INVALID_MARKER,
    INVALID_SCHEMA,
    MISSING_MARKER,
    STALE_MARKER,
    UNREADABLE_MARKER,
    load_central_halt_decision,
)
from firstrade_platform.runtime_config_support import (
    BucketERuntimeSettings,
    PlatformRuntimeSettings,
    load_bucket_e_runtime_settings,
)
from firstrade_platform.strategy_runtime import _build_runtime_overrides

FIXED_NOW = datetime(2026, 7, 27, 19, 45, tzinfo=timezone.utc)


class FakeMarketDataPort:
    def __init__(self, prices):
        self.prices = prices

    def get_quote(self, symbol: str) -> QuoteSnapshot:
        normalized = symbol.upper()
        return QuoteSnapshot(
            symbol=normalized,
            as_of=FIXED_NOW,
            last_price=self.prices[normalized],
        )


class FakeExecutionPort:
    def __init__(self) -> None:
        self.orders = []

    def submit_order(self, order_intent) -> ExecutionReport:
        self.orders.append(order_intent)
        return ExecutionReport(
            symbol=order_intent.symbol,
            side=order_intent.side,
            quantity=order_intent.quantity,
            status="previewed",
            broker_order_id=f"OID-{len(self.orders)}",
            raw_payload={},
        )


def _execution_plan(targets, market_values, quantities=None, cash=1000.0):
    return {
        "allocation": {"targets": targets},
        "portfolio": {
            "market_values": market_values,
            "quantities": quantities or market_values,
            "sellable_quantities": quantities or market_values,
            "liquid_cash": cash,
            "total_equity": cash + sum(market_values.values()),
        },
        "execution": {"current_min_trade": 1.0, "investable_cash": cash},
    }


def test_execution_guard_blocks_sells_and_non_ibit_buys_before_submit():
    execution_port = FakeExecutionPort()
    result = execute_value_target_plan(
        plan=_execution_plan(
            {"IBIT": 100.0, "AAA": 100.0, "ZZZ": 0.0},
            {"IBIT": 0.0, "AAA": 0.0, "ZZZ": 100.0},
            {"ZZZ": 10.0},
        ),
        market_data_port=FakeMarketDataPort({"IBIT": 10.0, "AAA": 10.0, "ZZZ": 10.0}),
        execution_port=execution_port,
        dry_run_only=True,
        allow_sell_orders=False,
        allowed_buy_symbols=("IBIT",),
    )

    assert [(order.side, order.symbol) for order in execution_port.orders] == [("buy", "IBIT")]
    assert {
        item["reason"]
        for item in result.skipped_orders
        if item.get("symbol") in {"AAA", "ZZZ"}
    } == {BUCKET_E_PLAN_A_BUY_IBIT_ONLY_REASON}
    assert result.action_done is True


def test_execution_guard_buy_limit_zero_pauses_ibit_without_selling():
    execution_port = FakeExecutionPort()
    result = execute_value_target_plan(
        plan=_execution_plan(
            {"IBIT": 100.0, "ZZZ": 0.0},
            {"IBIT": 0.0, "ZZZ": 100.0},
            {"ZZZ": 10.0},
        ),
        market_data_port=FakeMarketDataPort({"IBIT": 10.0, "ZZZ": 10.0}),
        execution_port=execution_port,
        dry_run_only=True,
        allow_sell_orders=False,
        allowed_buy_symbols=("IBIT",),
        buy_notional_limit_by_symbol={"IBIT": 0.0},
    )

    assert execution_port.orders == []
    assert any(
        item.get("symbol") == "IBIT"
        and item.get("reason") == BUCKET_E_PLAN_A_BUY_CAP_PAUSED_REASON
        for item in result.skipped_orders
    )
    assert any(
        item.get("symbol") == "ZZZ"
        and item.get("reason") == BUCKET_E_PLAN_A_BUY_IBIT_ONLY_REASON
        for item in result.skipped_orders
    )
    assert result.action_done is False


def test_execution_guard_buy_limit_caps_ibit_notional():
    execution_port = FakeExecutionPort()
    result = execute_value_target_plan(
        plan=_execution_plan({"IBIT": 100.0}, {"IBIT": 0.0}),
        market_data_port=FakeMarketDataPort({"IBIT": 10.0}),
        execution_port=execution_port,
        dry_run_only=True,
        notional_buy_execution=True,
        allow_sell_orders=False,
        allowed_buy_symbols=("IBIT",),
        buy_notional_limit_by_symbol={"IBIT": 40.0},
    )

    assert len(execution_port.orders) == 1
    assert execution_port.orders[0].side == "buy"
    assert execution_port.orders[0].metadata["notional_usd"] == pytest.approx(40.0)
    assert result.submitted_orders[0]["notional_usd"] == pytest.approx(40.0)


def _write_marker(tmp_path, *, halted=False, updated_at=FIXED_NOW, expires_at=None, schema="qsl.central_halt.v1"):
    payload = {
        "schema": schema,
        "halted": halted,
        "reason": "synthetic",
        "updated_at": updated_at.isoformat().replace("+00:00", "Z"),
    }
    if expires_at is not None:
        payload["expires_at"] = expires_at.isoformat().replace("+00:00", "Z")
    path = tmp_path / "central_halt.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "marker,expected_reason,expected_halted",
    [
        (None, MISSING_MARKER, True),
        ("{not-json", INVALID_MARKER, True),
        ({"schema": "other", "halted": False}, INVALID_SCHEMA, True),
        ({"schema": "qsl.central_halt.v1", "halted": "false"}, INVALID_SCHEMA, True),
        (
            {
                "schema": "qsl.central_halt.v1",
                "halted": False,
                "updated_at": (FIXED_NOW - timedelta(hours=5)).isoformat().replace("+00:00", "Z"),
            },
            STALE_MARKER,
            True,
        ),
        (
            {
                "schema": "qsl.central_halt.v1",
                "halted": False,
                "updated_at": (FIXED_NOW + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
            },
            FUTURE_TIMESTAMP,
            True,
        ),
        (
            {
                "schema": "qsl.central_halt.v1",
                "halted": False,
                "updated_at": FIXED_NOW.isoformat().replace("+00:00", "Z"),
                "expires_at": (FIXED_NOW - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
            },
            EXPIRED_MARKER,
            True,
        ),
    ],
)
def test_central_halt_marker_fails_closed(tmp_path, marker, expected_reason, expected_halted):
    if isinstance(marker, dict):
        path = tmp_path / "central_halt.json"
        path.write_text(json.dumps(marker), encoding="utf-8")
        uri = str(path)
    elif isinstance(marker, str):
        path = tmp_path / "invalid.json"
        path.write_text(marker, encoding="utf-8")
        uri = str(path)
    else:
        uri = str(tmp_path / "missing.json")
    decision = load_central_halt_decision(uri=uri, max_age_seconds=14400, now=FIXED_NOW)

    assert decision.halted is expected_halted
    assert decision.reason == expected_reason


def test_central_halt_clear_and_halted_markers(tmp_path):
    clear = load_central_halt_decision(
        uri=str(_write_marker(tmp_path)),
        max_age_seconds=14400,
        now=FIXED_NOW,
    )
    halted = load_central_halt_decision(
        uri=str(_write_marker(tmp_path, halted=True)),
        max_age_seconds=14400,
        now=FIXED_NOW,
    )

    assert clear.halted is False
    assert clear.reason == "CLEAR"
    assert halted.halted is True
    assert halted.reason == "synthetic"
    assert halted.is_valid is True


def test_central_halt_unreadable_uri_fails_closed(tmp_path):
    decision = load_central_halt_decision(
        uri=str(tmp_path),
        max_age_seconds=14400,
        now=FIXED_NOW,
    )

    assert decision.halted is True
    assert decision.reason == UNREADABLE_MARKER


def _write_nav_snapshot(
    tmp_path,
    *,
    as_of=FIXED_NOW,
    nav=10000.0,
    bucket_e=1000.0,
    schema_version="qsl.unified_nav.v1",
):
    path = tmp_path / "unified_nav.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": schema_version,
                "as_of": as_of.isoformat().replace("+00:00", "Z"),
                "unified_investable_nav_usd": nav,
                "bucket_e_value_usd": bucket_e,
            }
        ),
        encoding="utf-8",
    )
    return path


def test_bucket_e_cap_computes_ratio_headroom_and_trim_alert(tmp_path):
    decision = evaluate_bucket_e_cap(
        snapshot_uri=str(_write_nav_snapshot(tmp_path, nav=10000.0, bucket_e=1600.0)),
        buy_cap_ratio=0.10,
        trim_alert_ratio=0.15,
        trim_target_ratio=0.10,
        max_age_hours=192.0,
        required=True,
        now=FIXED_NOW,
    )

    assert decision.current_bucket_e_ratio == pytest.approx(0.16)
    assert decision.remaining_cap_headroom_usd == 0.0
    assert decision.buy_paused is True
    assert decision.pause_reason == CAP_REACHED_REASON
    assert decision.trim_alert_triggered is True
    assert decision.suggested_trim_target_usd == pytest.approx(1000.0)


@pytest.mark.parametrize(
    "snapshot_kwargs,expected_reason",
    [
        ({"as_of": FIXED_NOW - timedelta(hours=193)}, STALE_REASON),
        ({"nav": 0.0}, "bucket_e_unified_nav_nonpositive"),
        ({"schema_version": ""}, "bucket_e_unified_nav_invalid"),
    ],
)
def test_bucket_e_cap_fails_closed_on_bad_snapshot(tmp_path, snapshot_kwargs, expected_reason):
    decision = evaluate_bucket_e_cap(
        snapshot_uri=str(_write_nav_snapshot(tmp_path, **snapshot_kwargs)),
        required=True,
        now=FIXED_NOW,
    )

    assert decision.buy_paused is True
    assert decision.remaining_cap_headroom_usd == 0.0
    assert decision.pause_reason == expected_reason


def test_bucket_e_cap_requires_uri_when_required():
    decision = evaluate_bucket_e_cap(snapshot_uri=None, required=True, now=FIXED_NOW)

    assert decision.active is True
    assert decision.buy_paused is True
    assert decision.pause_reason == URI_MISSING_REASON


def test_bucket_e_cap_inactive_when_not_required():
    decision = evaluate_bucket_e_cap(snapshot_uri=None, required=False, now=FIXED_NOW)

    assert decision.active is False
    assert decision.buy_paused is False


def _runtime_settings(**overrides):
    values = {
        "project_id": None,
        "account_prefix": "FIRSTRADE",
        "account_region": "US",
        "strategy_profile": "ibit_smart_dca",
        "strategy_display_name": "IBIT Smart DCA",
        "strategy_domain": "us_equity",
        "notify_lang": "en",
        "tg_token": None,
        "tg_chat_id": None,
        "dry_run_only": False,
        "live_trading_enabled": True,
        "run_strategy_on_http": False,
        "live_order_ack": True,
        "max_order_notional_usd": None,
    }
    values.update(overrides)
    return PlatformRuntimeSettings(**values)


def test_runtime_settings_bucket_e_defaults_and_env(monkeypatch):
    defaults = load_bucket_e_runtime_settings()
    assert defaults.bucket_e_buy_cap_ratio == 0.10
    assert defaults.bucket_e_trim_alert_ratio == 0.15
    assert defaults.bucket_e_trim_target_ratio == 0.10
    assert defaults.unified_nav_max_age_hours == 192.0
    assert defaults.central_halt_max_age_seconds == 14400

    monkeypatch.setenv("FIRSTRADE_BUCKET_E_BUY_CAP_RATIO", "0.02")
    monkeypatch.setenv("FIRSTRADE_BUCKET_E_TRIM_ALERT_RATIO", "0.05")
    monkeypatch.setenv("FIRSTRADE_BUCKET_E_TRIM_TARGET_RATIO", "0.02")
    monkeypatch.setenv("FIRSTRADE_UNIFIED_NAV_SNAPSHOT_URI", "gs://example-nav/unified.json")
    monkeypatch.setenv("FIRSTRADE_UNIFIED_NAV_MAX_AGE_HOURS", "48")
    monkeypatch.setenv("FIRSTRADE_CENTRAL_HALT_URI", "gs://example-nav/halt.json")
    monkeypatch.setenv("FIRSTRADE_CENTRAL_HALT_MAX_AGE_SECONDS", "3600")
    settings = load_bucket_e_runtime_settings()
    assert settings.bucket_e_buy_cap_ratio == 0.02
    assert settings.bucket_e_trim_alert_ratio == 0.05
    assert settings.bucket_e_trim_target_ratio == 0.02
    assert settings.unified_nav_snapshot_uri == "gs://example-nav/unified.json"
    assert settings.unified_nav_max_age_hours == 48.0
    assert settings.central_halt_uri == "gs://example-nav/halt.json"
    assert settings.central_halt_max_age_seconds == 3600


@pytest.mark.parametrize(
    "env",
    [
        {"FIRSTRADE_BUCKET_E_BUY_CAP_RATIO": "0"},
        {"FIRSTRADE_BUCKET_E_BUY_CAP_RATIO": "1.1"},
        {"FIRSTRADE_BUCKET_E_TRIM_ALERT_RATIO": "0.05"},
        {"FIRSTRADE_BUCKET_E_TRIM_TARGET_RATIO": "0.20"},
        {"FIRSTRADE_UNIFIED_NAV_MAX_AGE_HOURS": "0"},
        {"FIRSTRADE_CENTRAL_HALT_MAX_AGE_SECONDS": "0"},
    ],
)
def test_runtime_settings_reject_invalid_bucket_e_values(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValueError):
        load_bucket_e_runtime_settings()


def test_live_ibit_runtime_overrides_force_plan_a_switches_off():
    settings = _runtime_settings(
        ibit_zscore_exit_enabled=True,
        dca_mode="smart",
        ibit_zscore_exit_parking_symbol="BOXX",
    )

    overrides = _build_runtime_overrides("ibit_smart_dca", settings)

    assert overrides["ibit_zscore_exit_enabled"] is False
    assert overrides["smart_multiplier_enabled"] is False
    assert overrides["cash_substitute_for_dca_enabled"] is False


def test_dry_run_ibit_keeps_preview_overrides():
    settings = _runtime_settings(
        dry_run_only=True,
        live_trading_enabled=False,
        ibit_zscore_exit_enabled=True,
    )

    overrides = _build_runtime_overrides("ibit_smart_dca", settings)

    assert overrides["ibit_zscore_exit_enabled"] is True


def test_force_run_cannot_bypass_live_regular_session(monkeypatch):
    monkeypatch.setattr(main, "_force_strategy_run_env", lambda: True)
    monkeypatch.setattr(main, "session_gate", lambda *_, **__: (main.Session.PRE_MARKET, False))

    live_skip, live_payload = main._should_skip_for_market_hours(live_order_execution=True)
    preview_skip, preview_payload = main._should_skip_for_market_hours(live_order_execution=False)

    assert live_skip is True
    assert live_payload is not None
    assert live_payload["skip_reason"] == "market_closed"
    assert preview_skip is False
    assert preview_payload is None


class _FakeClient:
    def __init__(self, _credentials, *, live_trading_enabled=False):
        self.live_trading_enabled = live_trading_enabled
        self.orders = []
        self.session_reused = False

    def connect(self, *, allow_fresh_login: bool = True):
        return self

    def select_account(self, requested=None):
        return requested or "synthetic-account"

    def get_balances(self, _account):
        return {"total_value": "1000.00", "cash": "1000.00", "buying_power": "1000.00"}

    def get_positions(self, _account):
        return {"items": [{"symbol": "AAA", "quantity": 10, "market_value": 100.0}]}

    def get_quote(self, _account, symbol):
        return {"symbol": symbol, "last": "10.00", "bid": "9.90", "ask": "10.10"}

    def get_ohlc(self, _symbol, _range):
        return [(1700000000000 + index * 86400000, 9, 11, 8, 10 + index, 1000) for index in range(5)]

    def get_order_status(self, _account, _order_id):
        return None

    def place_stock_order(self, request, dry_run=True, explicit_live_ack=False):
        self.orders.append((request, dry_run, explicit_live_ack))
        return {
            "preview": dry_run,
            "symbol": request.symbol,
            "quantity": request.quantity,
            "price_type": request.price_type,
        }


class _FakeRuntime:
    profile = "ibit_smart_dca"
    display_name = "IBIT Smart DCA"
    managed_symbols = ("IBIT", "AAA")
    runtime_adapter = SimpleNamespace(available_inputs=frozenset({"portfolio_snapshot"}))
    merged_runtime_config = {"benchmark_symbol": "QQQ"}

    def evaluate(self, **inputs):
        assert "portfolio_snapshot" in inputs
        return SimpleNamespace(
            decision=StrategyDecision(
                positions=(
                    PositionTarget(symbol="IBIT", target_value=100.0, role="risk"),
                    PositionTarget(symbol="AAA", target_value=0.0, role="risk"),
                ),
                diagnostics={"execution_annotations": {"trade_threshold_value": 1.0}},
            ),
            metadata={"strategy_profile": self.profile},
        )


class _FakeStore:
    def __init__(self):
        self.payloads = {}

    def read_json(self, key):
        return self.payloads.get(key)

    def write_json(self, key, payload):
        self.payloads[key] = dict(payload)
        return True

    def create_json(self, key, payload):
        if key in self.payloads:
            return False
        self.payloads[key] = dict(payload)
        return True


def _run_cycle(monkeypatch, *, settings, dry_run=True, bucket_e_settings=None):
    client = _FakeClient(None, live_trading_enabled=not dry_run)
    monkeypatch.setattr(rebalance_service, "load_strategy_runtime", lambda *_a, **_k: _FakeRuntime())
    monkeypatch.setattr(rebalance_service, "_utcnow", lambda: FIXED_NOW)
    monkeypatch.setattr(rebalance_service, "try_record_platform_execution", lambda *_a, **_k: None)
    return client, rebalance_service.run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="", password=""),
        client_factory=lambda *_a, **_k: client,
        state_store=_FakeStore(),
        env_reader=lambda _name, default=None: default,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
        bucket_e_settings=bucket_e_settings,
    )


def test_run_strategy_cycle_blocks_central_halt_before_any_submit(monkeypatch, tmp_path):
    settings = _runtime_settings(dry_run_only=False, persist_strategy_runs=True)
    bucket_e = BucketERuntimeSettings(
        central_halt_uri=str(_write_marker(tmp_path, halted=True)),
        unified_nav_snapshot_uri=str(_write_nav_snapshot(tmp_path)),
    )

    client, result = _run_cycle(
        monkeypatch,
        settings=settings,
        dry_run=False,
        bucket_e_settings=bucket_e,
    )

    assert client.orders == []
    assert result["submitted_orders"] == []
    assert result["action_done"] is False
    assert result["skipped_orders"][0]["reason"] == "central_halt"
    assert result["central_halt"]["halted"] is True


def test_run_strategy_cycle_pauses_bucket_e_buys_without_selling(monkeypatch, tmp_path):
    settings = _runtime_settings(dry_run_only=True, live_trading_enabled=False)
    bucket_e = BucketERuntimeSettings(
        central_halt_uri=str(_write_marker(tmp_path)),
        unified_nav_snapshot_uri=str(_write_nav_snapshot(tmp_path, nav=10000.0, bucket_e=1600.0)),
    )

    client, result = _run_cycle(
        monkeypatch,
        settings=settings,
        dry_run=True,
        bucket_e_settings=bucket_e,
    )

    assert client.orders == []
    assert result["action_done"] is False
    assert result["bucket_e_cap"]["buy_paused"] is True
    assert result["trim_alert_triggered"] is True
    reasons = {item.get("reason") for item in result["skipped_orders"]}
    assert BUCKET_E_PLAN_A_BUY_CAP_PAUSED_REASON in reasons
    assert BUCKET_E_PLAN_A_BUY_IBIT_ONLY_REASON in reasons


def test_run_strategy_cycle_submits_only_ibit_buy(monkeypatch, tmp_path):
    settings = _runtime_settings(dry_run_only=True, live_trading_enabled=False)
    bucket_e = BucketERuntimeSettings(
        central_halt_uri=str(_write_marker(tmp_path)),
        unified_nav_snapshot_uri=str(_write_nav_snapshot(tmp_path, nav=10000.0, bucket_e=0.0)),
    )

    client, result = _run_cycle(
        monkeypatch,
        settings=settings,
        dry_run=True,
        bucket_e_settings=bucket_e,
    )

    assert [(request.side, request.symbol) for request, *_ in client.orders] == [("buy", "IBIT")]
    assert result["bucket_e_cap"]["current_bucket_e_ratio"] == pytest.approx(0.0)
    assert any(
        item.get("symbol") == "AAA"
        and item.get("reason") == BUCKET_E_PLAN_A_BUY_IBIT_ONLY_REASON
        for item in result["skipped_orders"]
    )


def test_bucket_e_cap_rejects_unrecognized_schema_version(tmp_path):
    from firstrade_platform.application.bucket_e_cap import INVALID_REASON, evaluate_bucket_e_cap

    nav_path = _write_nav_snapshot(tmp_path, schema_version="qsl.unified_nav.v2")
    decision = evaluate_bucket_e_cap(snapshot_uri=str(nav_path), now=FIXED_NOW)
    assert decision.buy_paused is True
    assert decision.pause_reason == INVALID_REASON


def test_execution_service_respects_zero_investable_cash_without_liquid_fallback():
    execution_port = FakeExecutionPort()
    plan = _execution_plan({"IBIT": 100.0}, {"IBIT": 0.0})
    plan["portfolio"]["liquid_cash"] = 500.0
    plan["execution"]["investable_cash"] = 0.0

    result = execute_value_target_plan(
        plan=plan,
        market_data_port=FakeMarketDataPort({"IBIT": 10.0}),
        execution_port=execution_port,
        dry_run_only=True,
        notional_buy_execution=True,
        allow_sell_orders=False,
        allowed_buy_symbols=("IBIT",),
    )

    assert execution_port.orders == []
    assert result.submitted_orders == ()


def test_strategy_runtime_skips_income_layer_and_guards_manifest_compatibility(monkeypatch):
    from quant_platform_kit.common.strategy_contracts import (
        StrategyDecision,
        StrategyManifest,
        StrategyRuntimeAdapter,
    )
    from firstrade_platform.runtime_config_support import BucketERuntimeSettings
    import firstrade_platform.strategy_runtime as strategy_runtime_module

    settings = _runtime_settings(
        strategy_profile="ibit_smart_dca",
        income_layer_enabled=True,
        income_layer_start_usd=100000.0,
        income_layer_max_ratio=0.2,
    )
    assert "income_layer_enabled" not in strategy_runtime_module._build_runtime_overrides(
        "ibit_smart_dca",
        settings,
    )

    def _fake_entrypoint(*, declare_headroom: bool):
        default_config = {"investment_amount_mode": "fixed"}
        if declare_headroom:
            default_config["remaining_cap_headroom_usd"] = None
        return SimpleNamespace(
            manifest=StrategyManifest(
                profile="ibit_smart_dca",
                domain="us_equity",
                display_name="IBIT Smart DCA",
                description="test",
                required_inputs=frozenset({"portfolio_snapshot"}),
                default_config=default_config,
            ),
            evaluate=lambda _ctx: StrategyDecision(),
        )

    monkeypatch.setattr(
        strategy_runtime_module,
        "load_strategy_runtime_adapter_for_profile",
        lambda _p: StrategyRuntimeAdapter(portfolio_input_name="portfolio_snapshot"),
    )
    monkeypatch.setattr(
        strategy_runtime_module,
        "load_strategy_entrypoint_for_profile",
        lambda _p: _fake_entrypoint(declare_headroom=False),
    )
    loaded = strategy_runtime_module.load_strategy_runtime(
        "ibit_smart_dca",
        runtime_settings=settings,
        runtime_overrides={"remaining_cap_headroom_usd": 250.0},
    )
    assert "remaining_cap_headroom_usd" not in loaded.merged_runtime_config

    with pytest.raises(ValueError, match="cash_sweep"):
        strategy_runtime_module.load_strategy_runtime(
            "ibit_smart_dca",
            runtime_settings=settings,
            bucket_e_settings=BucketERuntimeSettings(bucket_e_investment_amount_mode="cash_sweep"),
        )

    monkeypatch.setattr(
        strategy_runtime_module,
        "load_strategy_entrypoint_for_profile",
        lambda _p: _fake_entrypoint(declare_headroom=True),
    )
    supported = strategy_runtime_module.load_strategy_runtime(
        "ibit_smart_dca",
        runtime_settings=settings,
        runtime_overrides={"remaining_cap_headroom_usd": 250.0},
        bucket_e_settings=BucketERuntimeSettings(bucket_e_investment_amount_mode="cash_sweep"),
    )
    assert supported.merged_runtime_config["investment_amount_mode"] == "cash_sweep"
    assert supported.merged_runtime_config["remaining_cap_headroom_usd"] == 250.0


def test_firstrade_client_blocks_fresh_login_when_disallowed(tmp_path):
    from firstrade_platform.application.firstrade_client import (
        FirstradeBrokerClient,
        FirstradeCachedSessionError,
    )

    login_calls = []

    class _FakeSession:
        def __init__(self, *_, **__):
            self.session = SimpleNamespace(cookies=[])

        def login(self):
            login_calls.append("login")
            return False

    client = FirstradeBrokerClient(
        FirstradeCredentials(username="user", password="", cookie_dir=str(tmp_path), reuse_session=True),
        live_trading_enabled=True,
        session_factory=_FakeSession,
        account_data_factory=lambda _s: SimpleNamespace(),
    )
    with pytest.raises(FirstradeCachedSessionError) as exc_info:
        client.connect(allow_fresh_login=False)

    assert exc_info.value.reason_code == "cache_missing_or_stale"
    assert login_calls == []


def test_rebalance_service_rechecks_halt_and_market_hours_before_claim(monkeypatch, tmp_path):
    halt_path = _write_marker(tmp_path, halted=False)
    nav_path = _write_nav_snapshot(tmp_path, nav=10000.0, bucket_e=0.0)
    settings = _runtime_settings(
        dry_run_only=False,
        live_trading_enabled=True,
        live_order_ack=True,
        persist_strategy_runs=True,
    )
    bucket_e = BucketERuntimeSettings(
        central_halt_uri=str(halt_path),
        unified_nav_snapshot_uri=str(nav_path),
        bucket_e_plan_a_enforced=True,
    )

    original_loader = rebalance_service.load_central_halt_decision
    halt_calls = []

    def _flip_halt(**kwargs):
        halt_calls.append(1)
        if len(halt_calls) == 1:
            return original_loader(**kwargs)
        halt_path.write_text(
            json.dumps(
                {
                    "schema": "qsl.central_halt.v1",
                    "halted": True,
                    "reason": "mid-cycle-halt",
                    "updated_at": FIXED_NOW.isoformat().replace("+00:00", "Z"),
                }
            ),
            encoding="utf-8",
        )
        return original_loader(**kwargs)

    monkeypatch.setattr(rebalance_service, "load_central_halt_decision", _flip_halt)
    store = _FakeStore()
    client = _FakeClient(None, live_trading_enabled=True)
    monkeypatch.setattr(rebalance_service, "load_strategy_runtime", lambda *_a, **_k: _FakeRuntime())
    monkeypatch.setattr(rebalance_service, "_utcnow", lambda: FIXED_NOW)
    monkeypatch.setattr(rebalance_service, "try_record_platform_execution", lambda *_a, **_k: None)

    result = rebalance_service.run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="", password=""),
        client_factory=lambda *_a, **_k: client,
        state_store=store,
        env_reader=os.environ.get,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
        bucket_e_settings=bucket_e,
    )

    assert len(halt_calls) == 2
    assert client.orders == []
    assert result["execution_blocked"] is True
    assert result["execution_block_retryable"] is True
    assert result["strategy_run_stage"] == "EXECUTION_BLOCKED"
    assert not any("claim" in k for k in store.payloads)

    halt_path2 = _write_marker(tmp_path, halted=False)
    monkeypatch.setattr(rebalance_service, "load_central_halt_decision", original_loader)
    monkeypatch.setattr(
        rebalance_service,
        "session_gate",
        lambda *_, **__: (rebalance_service.Session.AFTER_HOURS, False),
    )
    store2 = _FakeStore()
    client2 = _FakeClient(None, live_trading_enabled=True)
    closed_result = rebalance_service.run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="", password=""),
        client_factory=lambda *_a, **_k: client2,
        state_store=store2,
        env_reader=lambda _name, default=None: default,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
        bucket_e_settings=BucketERuntimeSettings(
            central_halt_uri=str(halt_path2),
            unified_nav_snapshot_uri=str(nav_path),
            bucket_e_plan_a_enforced=True,
        ),
    )
    assert client2.orders == []
    assert closed_result["execution_blocked"] is True
    assert closed_result["strategy_run_stage"] == "EXECUTION_BLOCKED"
    assert closed_result["skipped_orders"][0]["reason"] == "market_closed"
    assert not any("claim" in k for k in store2.payloads)


def test_rebalance_service_operational_nav_pause_is_retryable_and_idempotency_keeps_cap(
    monkeypatch,
    tmp_path,
):
    stale_nav = _write_nav_snapshot(
        tmp_path,
        as_of=FIXED_NOW - timedelta(hours=300),
        nav=10000.0,
        bucket_e=0.0,
    )
    halt_path = _write_marker(tmp_path, halted=False)
    settings = _runtime_settings(
        dry_run_only=False,
        live_trading_enabled=True,
        live_order_ack=True,
        persist_strategy_runs=True,
    )
    bucket_e = BucketERuntimeSettings(
        central_halt_uri=str(halt_path),
        unified_nav_snapshot_uri=str(stale_nav),
        bucket_e_plan_a_enforced=True,
    )
    _client, stale_result = _run_cycle(
        monkeypatch,
        settings=settings,
        dry_run=False,
        bucket_e_settings=bucket_e,
    )
    assert stale_result["execution_blocked"] is True
    assert stale_result["execution_block_retryable"] is True
    assert stale_result["strategy_run_stage"] == "EXECUTION_BLOCKED"

    # Normal cap-reached pause and ibit-only filtering are expected policy, not execution blocks.
    cap_nav = _write_nav_snapshot(tmp_path, nav=10000.0, bucket_e=1600.0)
    _client_cap, cap_result = _run_cycle(
        monkeypatch,
        settings=settings,
        dry_run=False,
        bucket_e_settings=BucketERuntimeSettings(
            central_halt_uri=str(halt_path),
            unified_nav_snapshot_uri=str(cap_nav),
            bucket_e_plan_a_enforced=True,
        ),
    )
    assert cap_result["ok"] is True
    assert cap_result.get("execution_blocked") is not True
    assert cap_result["strategy_run_stage"] == "NO_ACTION"

    # Pre-existing live claim returns idempotency_skipped with bucket_e_cap and trim metadata.
    open_nav = _write_nav_snapshot(tmp_path, nav=10000.0, bucket_e=0.0)
    store = _FakeStore()
    monkeypatch.setattr(rebalance_service, "load_strategy_runtime", lambda *_a, **_k: _FakeRuntime())
    monkeypatch.setattr(rebalance_service, "_utcnow", lambda: FIXED_NOW)
    monkeypatch.setattr(rebalance_service, "try_record_platform_execution", lambda *_a, **_k: None)
    monkeypatch.setattr(rebalance_service, "claim_live_strategy_run", lambda **_k: False)
    dup_result = rebalance_service.run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="", password=""),
        client_factory=lambda *_a, **_k: _FakeClient(None, live_trading_enabled=True),
        state_store=store,
        env_reader=lambda _name, default=None: default,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
        bucket_e_settings=BucketERuntimeSettings(
            central_halt_uri=str(halt_path),
            unified_nav_snapshot_uri=str(open_nav),
            bucket_e_plan_a_enforced=True,
        ),
    )
    assert dup_result["idempotency_skipped"] is True
    assert dup_result["bucket_e_cap"]["active"] is True
    assert dup_result["trim_alert_triggered"] is False
    assert dup_result["central_halt"]["halted"] is False

    # Pre-cycle duplicate live state (already completed/NO_ACTION) also preserves bucket_e_cap & trim metadata.
    cap_nav_dup = _write_nav_snapshot(tmp_path, nav=10000.0, bucket_e=1600.0)
    store_dup = _FakeStore()
    monkeypatch.setattr(rebalance_service, "is_duplicate_live_run", lambda *_a, **_k: True)
    monkeypatch.setattr(
        rebalance_service,
        "read_latest_strategy_run_state",
        lambda **_k: {"stage": "NO_ACTION", "as_of": FIXED_NOW.isoformat()},
    )
    dup_pre_result = rebalance_service.run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="", password=""),
        client_factory=lambda *_a, **_k: _FakeClient(None, live_trading_enabled=True),
        state_store=store_dup,
        env_reader=lambda _name, default=None: default,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
        bucket_e_settings=BucketERuntimeSettings(
            central_halt_uri=str(halt_path),
            unified_nav_snapshot_uri=str(cap_nav_dup),
            bucket_e_plan_a_enforced=True,
        ),
    )
    assert dup_pre_result["idempotency_skipped"] is True
    assert dup_pre_result["bucket_e_cap"]["buy_paused"] is True
    assert dup_pre_result["trim_alert_triggered"] is True
    assert dup_pre_result["central_halt"]["halted"] is False


def test_account_facts_config_sync_rejects_retired_workers_host():
    from scripts.account_facts_config_sync import ConfigSyncError, approved_console_origin

    for bad_origin in (
        "https://retired-tenant.workers.dev",
        "https://sub.retired-tenant.workers.dev",
    ):
        with pytest.raises(ConfigSyncError, match="destination_not_approved"):
            approved_console_origin({"QSL_CONSOLE_BASE_URL": bad_origin})
    assert (
        approved_console_origin(
            {
                "QSL_CONSOLE_BASE_URL": "https://example-console.example.invalid",
                "QSL_CONSOLE_ALLOWED_HOSTS": "example-console.example.invalid",
            }
        )
        == "https://example-console.example.invalid"
    )


def test_build_cloud_run_env_sync_plan_rejects_unsafe_plan_a_schedules_and_env():
    from scripts.build_cloud_run_env_sync_plan import _build_scheduler_plan, _enforce_bucket_e_plan_a_env

    with pytest.raises(ValueError, match="timezone"):
        _build_scheduler_plan(
            target={"service": "svc"},
            defaults={},
            runtime_target={"scheduler": {"timezone": "UTC"}},
            env={},
            per_service_mode=False,
            strategy_profile="ibit_smart_dca",
        )
    with pytest.raises(ValueError, match="5-field main_time"):
        _build_scheduler_plan(
            target={"service": "svc"},
            defaults={},
            runtime_target={"scheduler": {"main_time": "45 15 * * *"}},
            env={},
            per_service_mode=False,
            strategy_profile="ibit_smart_dca",
        )
    with pytest.raises(ValueError, match="single-trigger Friday"):
        _build_scheduler_plan(
            target={"service": "svc"},
            defaults={},
            runtime_target={"scheduler": {"session_renew_time": "0 21 * * *"}},
            env={},
            per_service_mode=False,
            strategy_profile="ibit_smart_dca",
        )
    with pytest.raises(ValueError, match="QSL_FIRSTRADE_CASH_ONLY_EXECUTION"):
        _enforce_bucket_e_plan_a_env(
            service_name="svc",
            env_values={"QSL_FIRSTRADE_CASH_ONLY_EXECUTION": "false"},
        )
    with pytest.raises(ValueError, match="DCA_MODE"):
        _enforce_bucket_e_plan_a_env(
            service_name="svc",
            env_values={"DCA_MODE": "cash_sweep"},
        )


def test_nav_whitespace_early_close_session_skip_report_and_qsl_sync(
    monkeypatch,
    tmp_path,
):
    from scripts.build_cloud_run_env_sync_plan import build_sync_plan
    from firstrade_platform.application.bucket_e_cap import INVALID_REASON, evaluate_bucket_e_cap
    from firstrade_platform.application.firstrade_client import FirstradeCachedSessionError
    import firstrade_platform.main as main_module

    # 1. Whitespace-padded schema_version is rejected (exact equality only).
    padded_nav = _write_nav_snapshot(tmp_path, schema_version=" qsl.unified_nav.v1 ")
    padded_decision = evaluate_bucket_e_cap(snapshot_uri=str(padded_nav), now=FIXED_NOW)
    assert padded_decision.buy_paused is True
    assert padded_decision.pause_reason == INVALID_REASON

    # 2. NYSE early close (2026-11-27 15:45 ET) blocks live Plan A submission even if FIRSTRADE_MARKET_CALENDAR="24/7".
    monkeypatch.setenv("FIRSTRADE_MARKET_CALENDAR", "24/7")
    early_close_now = datetime(2026, 11, 27, 20, 45, tzinfo=timezone.utc)
    halt_path = _write_marker(tmp_path, halted=False, updated_at=early_close_now)
    nav_path = _write_nav_snapshot(tmp_path, as_of=early_close_now, nav=10000.0, bucket_e=0.0)
    settings = _runtime_settings(
        dry_run_only=False,
        live_trading_enabled=True,
        live_order_ack=True,
        persist_strategy_runs=True,
    )
    store = _FakeStore()
    client = _FakeClient(None, live_trading_enabled=True)
    monkeypatch.setattr(rebalance_service, "load_strategy_runtime", lambda *_a, **_k: _FakeRuntime())
    monkeypatch.setattr(rebalance_service, "_utcnow", lambda: early_close_now)
    monkeypatch.setattr(rebalance_service, "try_record_platform_execution", lambda *_a, **_k: None)
    early_result = rebalance_service.run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="", password=""),
        client_factory=lambda *_a, **_k: client,
        state_store=store,
        env_reader=os.environ.get,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
        bucket_e_settings=BucketERuntimeSettings(
            central_halt_uri=str(halt_path),
            unified_nav_snapshot_uri=str(nav_path),
            bucket_e_plan_a_enforced=True,
        ),
    )
    assert client.orders == []
    assert early_result["execution_blocked"] is True
    assert early_result["execution_block_retryable"] is False
    assert early_result["skipped_orders"][0]["reason"] == "market_closed"
    assert main_module._strategy_result_http_status(early_result) == 200

    # Live entry market-hours gate ignores FIRSTRADE_MARKET_CALENDAR="24/7" when live execution is active.
    monkeypatch.setenv("QSL_FIRSTRADE_DRY_RUN_ONLY", "false")
    seen_cals = []
    orig_open = main_module.is_market_open_now
    monkeypatch.setattr(main_module, "session_gate", lambda *_, **__: (main_module.Session.REGULAR, True))
    monkeypatch.setattr(
        main_module,
        "is_market_open_now",
        lambda **kw: (seen_cals.append(kw.get("calendar_name")) or False),
    )
    skip_entry, _ = main_module._should_skip_for_market_hours()
    assert skip_entry is True
    assert seen_cals and all(cal == "NYSE" for cal in seen_cals)

    # 3. Cached session unavailability on live Plan A skips cleanly without HTTP 500 or retries.
    class _MissingCacheClient:
        def __init__(self, *_a, **_k):
            pass

        def connect(self, *, allow_fresh_login=True):
            assert allow_fresh_login is False
            raise FirstradeCachedSessionError("cache_missing_or_stale")

    monkeypatch.setattr(rebalance_service, "_utcnow", lambda: FIXED_NOW)
    halt_path_ok = _write_marker(tmp_path, halted=False, updated_at=FIXED_NOW)
    nav_path_ok = _write_nav_snapshot(tmp_path, as_of=FIXED_NOW, nav=10000.0, bucket_e=1600.0)
    skip_result = rebalance_service.run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password=""),
        client_factory=_MissingCacheClient,
        state_store=_FakeStore(),
        env_reader=lambda _name, default=None: default,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
        bucket_e_settings=BucketERuntimeSettings(
            central_halt_uri=str(halt_path_ok),
            unified_nav_snapshot_uri=str(nav_path_ok),
            bucket_e_plan_a_enforced=True,
        ),
    )
    assert skip_result["ok"] is True
    assert skip_result["status"] == "skipped"
    assert skip_result["skip_reason"] == "cache_missing_or_stale"
    assert main_module._strategy_result_http_status(skip_result) == 200
    assert skip_result["trim_alert_triggered"] is True

    # 4. Persisted report summary & diagnostics retain bucket_e_cap and trim_alert_triggered on idempotency_skipped.
    summary = main_module._strategy_result_summary(
        {
            "ok": True,
            "idempotency_skipped": True,
            "submitted_orders": [],
            "skipped_orders": [],
            "strategy_run_stage": "NO_ACTION",
            "bucket_e_cap": {"current_bucket_e_ratio": 0.16, "trim_alert_triggered": True},
            "trim_alert_triggered": True,
            "bucket_e_buy_paused": True,
        },
        dry_run=False,
    )
    assert summary["trim_alert_triggered"] is True
    assert summary["bucket_e_cap"]["current_bucket_e_ratio"] == 0.16
    diagnostics = main_module._strategy_result_diagnostics(
        {
            "bucket_e_cap": {"current_bucket_e_ratio": 0.16},
            "trim_alert_triggered": True,
            "bucket_e_buy_paused": False,
        }
    )
    assert diagnostics["trim_alert_triggered"] is True
    assert diagnostics["bucket_e_buy_paused"] is False

    # 5. build_sync_plan rejects QSL_FIRSTRADE_CASH_ONLY_EXECUTION=false & QSL_DCA_MODE=cash_sweep and marks unset QSL_* for removal.
    runtime_target_payload = {
        "platform_id": "firstrade",
        "service_name": "example-bucket-e-svc",
        "strategy_profile": "ibit_smart_dca",
        "execution_mode": "paper",
        "dry_run_only": True,
        "runtime_target_enabled": True,
        "account_scope": "US",
        "account_selector": ["synthetic-account"],
    }
    base_sync_env = {
        "PLATFORM_CONFIG_JSON": '{"strategies":{}}',
        "RUNTIME_TARGET_JSON": json.dumps(runtime_target_payload),
        "NOTIFY_LANG": "en",
        "FIRSTRADE_DRY_RUN_ONLY": "true",
        "FIRSTRADE_PERSIST_STRATEGY_RUNS": "false",
        "FIRSTRADE_STATE_PREFIX": "state",
        "FIRSTRADE_ACCOUNT_SCOPE": "US",
        "QSL_CONSOLE_BASE_URL": "https://console.example.test",
        "CLOUD_RUN_REGION": "us-central1",
        "CLOUD_RUN_SERVICE": "example-bucket-e-svc",
        "EXECUTION_REPORT_GCS_URI": "gs://example-bucket/reports",
    }
    plan = build_sync_plan(base_sync_env)
    target_plan = plan["targets"][0]
    assert "QSL_FIRSTRADE_CASH_ONLY_EXECUTION" in target_plan["remove_env_vars"]
    assert "QSL_DCA_MODE" in target_plan["remove_env_vars"]
    with pytest.raises(ValueError, match="QSL_FIRSTRADE_CASH_ONLY_EXECUTION"):
        build_sync_plan({**base_sync_env, "QSL_FIRSTRADE_CASH_ONLY_EXECUTION": "false"})
    with pytest.raises(ValueError, match="QSL_DCA_MODE"):
        build_sync_plan({**base_sync_env, "QSL_DCA_MODE": "cash_sweep"})

    # All Bucket E QSL_* aliases are cleaned when unset and rejected if conflicting; * * * * 5 weekly cron is rejected.
    for qsl_alias in (
        "QSL_FIRSTRADE_BUCKET_E_BUY_CAP_RATIO",
        "QSL_FIRSTRADE_BUCKET_E_TRIM_ALERT_RATIO",
        "QSL_FIRSTRADE_BUCKET_E_TRIM_TARGET_RATIO",
        "QSL_FIRSTRADE_UNIFIED_NAV_MAX_AGE_HOURS",
        "QSL_FIRSTRADE_CENTRAL_HALT_MAX_AGE_SECONDS",
        "QSL_FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED",
        "QSL_FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE",
    ):
        assert qsl_alias in target_plan["remove_env_vars"]
    with pytest.raises(ValueError, match="QSL_FIRSTRADE_BUCKET_E_BUY_CAP_RATIO"):
        build_sync_plan(
            {
                **base_sync_env,
                "FIRSTRADE_BUCKET_E_BUY_CAP_RATIO": "0.10",
                "QSL_FIRSTRADE_BUCKET_E_BUY_CAP_RATIO": "0.14",
            }
        )
    from scripts.build_cloud_run_env_sync_plan import _build_scheduler_plan

    with pytest.raises(ValueError, match="single-trigger Friday"):
        _build_scheduler_plan(
            target={"service": "svc"},
            defaults={},
            runtime_target={"scheduler": {"session_renew_time": "* * * * 5"}},
            env={},
            per_service_mode=False,
            strategy_profile="ibit_smart_dca",
        )


def test_plan_a_hardening_guards(tmp_path, monkeypatch):
    import json as _json
    import firstrade_platform.main as main_module
    import firstrade_platform.market_hours as market_hours_mod
    import firstrade_platform.application.rebalance_service as rebalance_service
    from firstrade_platform.application.account_facts_publisher import (
        AccountFactsPublishError,
        load_account_facts_publish_config,
    )
    from firstrade_platform.application.firstrade_client import (
        FirstradeBrokerClient,
        FirstradeCredentials,
        FirstradeSafetyError,
    )
    from firstrade_platform.runtime_config_support import BucketERuntimeSettings
    from scripts.build_cloud_run_env_sync_plan import build_sync_plan
    from scripts import firstrade_smoke_check

    # 1. Dry-run POST /run enforces real NYSE calendar even with 24/7 or FIRSTRADE_FORCE_RUN=true.
    early_close_et = datetime(2026, 11, 27, 15, 45, tzinfo=ZoneInfo("America/New_York"))
    monkeypatch.setenv("FIRSTRADE_MARKET_CALENDAR", "24/7")
    monkeypatch.setenv("FIRSTRADE_DRY_RUN_ONLY", "true")
    monkeypatch.setenv("QSL_FIRSTRADE_DRY_RUN_ONLY", "true")
    monkeypatch.setattr(main_module, "MARKET_CALENDAR", "24/7")

    class _EarlyCloseDT:
        @classmethod
        def now(cls, tz=None):
            return early_close_et.astimezone(tz) if tz is not None else early_close_et

    monkeypatch.setattr(main_module, "datetime", _EarlyCloseDT)
    monkeypatch.setattr(market_hours_mod, "datetime", _EarlyCloseDT)
    for force_flag in ("false", "true"):
        monkeypatch.setenv("FIRSTRADE_FORCE_RUN", force_flag)
        with main_module.app.test_request_context("/run", method="POST"):
            dry_skip, dry_payload = main_module._should_skip_for_market_hours()
        assert dry_skip is True and dry_payload is not None and dry_payload["skip_reason"] == "market_closed"

    # 2. Non-Plan-A live rebalance also blocks at NYSE early close inside acquire_submission_claim.
    class _LiveNonPlanARuntime(_FakeRuntime):
        profile = "tqqq_growth_income"
        display_name = "TQQQ Growth Income"
        managed_symbols = ("AAA",)

        def evaluate(self, **_kw):
            return SimpleNamespace(
                decision=StrategyDecision(
                    positions=(PositionTarget(symbol="AAA", target_value=200.0, role="risk"),),
                    diagnostics={"execution_annotations": {"trade_threshold_value": 1.0}},
                ),
                metadata={"strategy_profile": self.profile},
            )

    monkeypatch.setattr(rebalance_service, "load_strategy_runtime", lambda *_a, **_k: _LiveNonPlanARuntime())
    monkeypatch.setattr(rebalance_service, "_utcnow", lambda: early_close_et.astimezone(timezone.utc))
    non_plan_a_client = _FakeClient(None, live_trading_enabled=True)
    non_plan_a_res = rebalance_service.run_strategy_cycle(
        runtime_settings=_runtime_settings(
            strategy_profile="tqqq_growth_income",
            strategy_display_name="TQQQ",
            dry_run_only=False,
            live_trading_enabled=True,
            live_order_ack=True,
            persist_strategy_runs=True,
            run_strategy_on_http=True,
        ),
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=lambda *_a, **_k: non_plan_a_client,
        state_store=_FakeStore(),
        env_reader=os.environ.get,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
    )
    assert non_plan_a_res["execution_blocked"] is True
    assert non_plan_a_res["execution_block_retryable"] is False
    assert non_plan_a_res["skip_reason"] == "market_closed"
    assert non_plan_a_client.orders == []

    # 2b. Second order in same cycle re-checks NYSE & blocks buy if session closes mid-cycle after first sell.
    class _SellThenBuyRuntime(_FakeRuntime):
        profile = "tqqq_growth_income"
        display_name = "TQQQ Growth Income"
        managed_symbols = ("AAA", "BBB")

        def evaluate(self, **_kw):
            return SimpleNamespace(
                decision=StrategyDecision(
                    positions=(
                        PositionTarget(symbol="AAA", target_value=0.0, role="risk"),
                        PositionTarget(symbol="BBB", target_value=200.0, role="risk"),
                    ),
                    diagnostics={"execution_annotations": {"trade_threshold_value": 1.0}},
                ),
                metadata={"strategy_profile": self.profile},
            )

    clock_state = [
        datetime(2026, 11, 27, 12, 59, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    ]

    class _MidCloseClient(_FakeClient):
        def __init__(self, credentials, *, live_trading_enabled=False):
            super().__init__(credentials, live_trading_enabled=live_trading_enabled)
            self._tick = 0

        def get_balances(self, _account):
            return {"total_value": "500.00", "cash": "300.00", "buying_power": "300.00"}

        def get_orders(self, _account):
            return [{"order_id": "OID-SELL", "status": "filled", "filled_quantity": 10, "avg_price": 10.0}]

        def get_order_status(self, _account, _oid):
            return {"order_id": "OID-SELL", "status": "filled", "filled_quantity": 10, "avg_price": 10.0}

        def place_stock_order(self, request, dry_run=True, explicit_live_ack=False):
            self._tick += 1
            out = {
                **super().place_stock_order(request, dry_run=dry_run, explicit_live_ack=explicit_live_ack),
                "order_id": f"OID-{self._tick}",
            }
            if request.side == "sell":
                clock_state[0] = datetime(2026, 11, 27, 13, 1, tzinfo=ZoneInfo("America/New_York")).astimezone(
                    timezone.utc
                )
            return out

    monkeypatch.setattr(rebalance_service, "load_strategy_runtime", lambda *_a, **_k: _SellThenBuyRuntime())
    monkeypatch.setattr(rebalance_service, "_utcnow", lambda: clock_state[0])
    mid_client = _MidCloseClient(None, live_trading_enabled=True)
    mid_res = rebalance_service.run_strategy_cycle(
        runtime_settings=_runtime_settings(
            strategy_profile="tqqq_growth_income",
            strategy_display_name="TQQQ",
            dry_run_only=False,
            live_trading_enabled=True,
            live_order_ack=True,
            persist_strategy_runs=True,
            run_strategy_on_http=True,
        ),
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=lambda *_a, **_k: mid_client,
        state_store=_FakeStore(),
        env_reader=lambda _n, d=None: d,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
    )
    assert [(r.side, r.symbol) for r, *_ in mid_client.orders] == [("sell", "AAA")]
    assert mid_res["execution_blocked"] is True
    assert mid_res["skip_reason"] == "market_closed"

    # 3. Smoke check --live-order refuses outside NYSE regular session, when central halt URI is unset, and on active halt.
    with pytest.raises(FirstradeSafetyError, match="NYSE regular session"):
        firstrade_smoke_check._enforce_live_smoke_safety_gates(now=early_close_et)
    open_et = datetime(2026, 12, 7, 11, 0, tzinfo=ZoneInfo("America/New_York"))
    monkeypatch.delenv("FIRSTRADE_CENTRAL_HALT_URI", raising=False)
    monkeypatch.delenv("FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED", raising=False)
    with pytest.raises(FirstradeSafetyError, match="central halt"):
        firstrade_smoke_check._enforce_live_smoke_safety_gates(now=open_et)
    halt_file = _write_marker(tmp_path, halted=True, updated_at=open_et.astimezone(timezone.utc))
    monkeypatch.setenv("FIRSTRADE_CENTRAL_HALT_URI", str(halt_file))
    with pytest.raises(FirstradeSafetyError, match="central halt"):
        firstrade_smoke_check._enforce_live_smoke_safety_gates(now=open_et)

    # 4. Legacy clients (even with **kwargs) fail closed before calling connect(); force_login + allow_fresh_login=False also refuses.
    class _LegacyClient:
        called = False

        def __init__(self, *_a, **_k):
            pass

        def connect(self):
            type(self).called = True
            return self

    class _KwargsLegacyClient:
        called = False

        def __init__(self, *_a, **_k):
            pass

        def connect(self, **_kwargs):
            type(self).called = True
            return self

    class _IbitPlanARuntime(_FakeRuntime):
        profile = "ibit_smart_dca"
        display_name = "IBIT Smart DCA"
        managed_symbols = ("IBIT",)

    monkeypatch.setattr(rebalance_service, "load_strategy_runtime", lambda *_a, **_k: _IbitPlanARuntime())
    monkeypatch.setattr(rebalance_service, "_utcnow", lambda: FIXED_NOW)
    halt_clear = _write_marker(tmp_path, halted=False, updated_at=FIXED_NOW)
    nav_ok = _write_nav_snapshot(tmp_path, as_of=FIXED_NOW, nav=10000.0, bucket_e=1600.0)
    for bad_client_cls in (_LegacyClient, _KwargsLegacyClient):
        legacy_res = rebalance_service.run_strategy_cycle(
            runtime_settings=_runtime_settings(
                strategy_profile="ibit_smart_dca",
                strategy_display_name="IBIT Smart DCA",
                dry_run_only=False,
                live_trading_enabled=True,
                live_order_ack=True,
                persist_strategy_runs=True,
                run_strategy_on_http=True,
            ),
            credentials=FirstradeCredentials(username="user", password=""),
            client_factory=bad_client_cls,
            state_store=_FakeStore(),
            env_reader=lambda _n, d=None: d,
            send_cycle_notification=False,
            dispatch_plugin_alerts=False,
            bucket_e_settings=BucketERuntimeSettings(
                central_halt_uri=str(halt_clear),
                unified_nav_snapshot_uri=str(nav_ok),
                bucket_e_plan_a_enforced=True,
            ),
        )
        assert bad_client_cls.called is False
        assert legacy_res["status"] == "skipped"
        assert legacy_res["skip_reason"] == "cache_only_unsupported_client"

    # 5. Cached-only client prefers newer shared store cache over stale local file at exact _session_cache_path and never writes back; force_login+cache_only fails closed.
    import firstrade_platform.application.firstrade_client as ft_client_mod

    cookie_dir = tmp_path / "cookies"
    cookie_dir.mkdir()
    now_ts = 10_000.0
    monkeypatch.setattr(ft_client_mod, "time", lambda: now_ts)
    shared_store = _FakeStore()
    seen_ftats: list[str] = []

    class _StubSession:
        def __init__(self, **_kw):
            self.session = SimpleNamespace(headers={}, cookies=None)

        def build_session_from_tokens(self, payload):
            self.session.headers.update(payload)
            seen_ftats.append(payload["ftat"])

    class _StubAccountData:
        def __init__(self, session):
            self.session = session

    cached_client = FirstradeBrokerClient(
        FirstradeCredentials(
            username="user",
            password="",
            cookie_dir=str(cookie_dir),
            reuse_session=True,
            session_cache_ttl_seconds=3600,
            persist_session_cache=True,
        ),
        session_factory=_StubSession,
        account_data_factory=_StubAccountData,
        order_factory=object,
        session_cache_store=shared_store,
    )
    local_cache = cached_client._session_cache_path(cookie_dir)
    local_cache.write_text(
        _json.dumps({"access-token": "at-old", "ftat": "ftat-old", "sid": "sid-old", "cookies": {}, "saved_at": 9000.0}),
        encoding="utf-8",
    )
    assert local_cache.exists()
    state_key = cached_client._session_state_key()
    shared_store.payloads[state_key] = {
        "access-token": "at-new",
        "ftat": "ftat-new",
        "sid": "sid-new",
        "cookies": {},
        "saved_at": 9900.0,
    }
    write_calls = 0
    orig_write = shared_store.write_json

    def _count_writes(key, payload):
        nonlocal write_calls
        write_calls += 1
        return orig_write(key, payload)

    shared_store.write_json = _count_writes
    with pytest.raises(FirstradeSafetyError, match="Forced login conflicts"):
        cached_client.connect(force_login=True, allow_fresh_login=False)
    cached_client.connect(allow_fresh_login=False)
    assert seen_ftats == ["ftat-new"]
    assert write_calls == 0

    # 6. per_service_mode keeps workflow-level Bucket E base vars on active CLOUD_RUN_SERVICE and blocks QSL_ conflict; runtime account_facts_publisher blocks unapproved workers.dev.
    per_svc_env = {
        "PLATFORM_CONFIG_JSON": '{"strategies":{}}',
        "CLOUD_RUN_SERVICE_TARGETS_JSON": _json.dumps(
            {
                "targets": [
                    {
                        "service": "example-bucket-e-svc",
                        "runtime_target": {
                            "platform_id": "firstrade",
                            "service_name": "example-bucket-e-svc",
                            "strategy_profile": "ibit_smart_dca",
                            "execution_mode": "paper",
                            "dry_run_only": True,
                            "runtime_target_enabled": True,
                            "account_scope": "US",
                            "account_selector": ["synthetic-account"],
                        },
                    }
                ]
            }
        ),
        "CLOUD_RUN_SERVICE": "example-bucket-e-svc",
        "NOTIFY_LANG": "en",
        "FIRSTRADE_DRY_RUN_ONLY": "true",
        "FIRSTRADE_PERSIST_STRATEGY_RUNS": "false",
        "FIRSTRADE_STATE_PREFIX": "state",
        "FIRSTRADE_ACCOUNT_SCOPE": "US",
        "QSL_CONSOLE_BASE_URL": "https://console.example.test",
        "FIRSTRADE_UNIFIED_NAV_SNAPSHOT_URI": "gs://example-nav/unified.json",
        "FIRSTRADE_CENTRAL_HALT_URI": "gs://example-halt/halt.json",
        "FIRSTRADE_BUCKET_E_BUY_CAP_RATIO": "0.10",
    }
    per_svc_plan = build_sync_plan(per_svc_env)["targets"][0]
    assert per_svc_plan["env"]["FIRSTRADE_UNIFIED_NAV_SNAPSHOT_URI"] == "gs://example-nav/unified.json"
    assert per_svc_plan["env"]["FIRSTRADE_CENTRAL_HALT_URI"] == "gs://example-halt/halt.json"
    assert per_svc_plan["env"]["FIRSTRADE_BUCKET_E_BUY_CAP_RATIO"] == "0.10"
    with pytest.raises(ValueError, match="QSL_FIRSTRADE_BUCKET_E_BUY_CAP_RATIO"):
        build_sync_plan({**per_svc_env, "QSL_FIRSTRADE_BUCKET_E_BUY_CAP_RATIO": "0.14"})
    with pytest.raises(AccountFactsPublishError, match="destination_not_approved"):
        load_account_facts_publish_config(
            {
                "FIRSTRADE_ACCOUNT_FACTS_SYNC_ENABLED": "true",
                "QSL_CONSOLE_BASE_URL": "https://retired-tenant.workers.dev",
                "FIRSTRADE_ACCOUNT_FACTS_SYNC_URL": "https://retired-tenant.workers.dev/api/account-facts/sync",
                "FIRSTRADE_ACCOUNT_FACTS_SYNC_TOKEN": "tok-1",
                "FIRSTRADE_ACCOUNT_FACTS_TARGET_ID": "target-1",
                "FIRSTRADE_ACCOUNT_FACTS_SOURCE_BINDING_ID": "a" * 64,
                "FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_KEY": "acct-1",
                "FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_SCOPE": "US",
            }
        )


def test_plan_a_notional_buy_freshness_cache_and_schedule_guards(monkeypatch, tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys
    import textwrap

    from firstrade_platform.application.bucket_e_cap import STALE_REASON, evaluate_bucket_e_cap, with_trim_share_estimate
    from firstrade_platform.application.execution_service import execute_value_target_plan
    from firstrade_platform.application.firstrade_client import FirstradeBrokerClient
    from firstrade_platform.notifications.digest_snapshot.digest_routing import defer_routine_cycle_to_digest
    from firstrade_platform.notifications.telegram import render_cycle_notification, render_cycle_summary
    from firstrade_platform.notifications.unified import cycle_kind
    from scripts.build_cloud_run_env_sync_plan import _build_scheduler_plan

    # 1. Notional-buy mid-cycle block retains previously submitted buy order and broker_submission_done=True.
    calls = 0

    def _block_second_buy():
        nonlocal calls
        calls += 1
        if calls == 1:
            return True
        raise rebalance_service._PreSubmissionExecutionBlock("market_closed", {"market_session": "AFTER_HOURS"})

    mid_res = execute_value_target_plan(
        plan={
            "allocation": {"targets": {"QQQ": 200.0, "IBIT": 200.0}},
            "portfolio": {"liquid_cash": 1000.0, "investable_cash": 1000.0, "market_values": {}, "quantities": {}},
            "execution": {"current_min_trade": 10.0, "investable_cash": 1000.0},
        },
        market_data_port=FakeMarketDataPort({"QQQ": 400.0, "IBIT": 50.0}),
        execution_port=FakeExecutionPort(),
        dry_run_only=False,
        notional_buy_execution=True,
        before_live_submission=_block_second_buy,
    )
    assert len(mid_res.submitted_orders) == 1
    assert mid_res.submitted_orders[0]["broker_order_id"] == "OID-1"
    assert mid_res.broker_submission_done is True
    assert mid_res.action_done is False
    assert mid_res.skipped_orders[0]["reason"] == "market_closed"

    # 2. Cross-date weekly unified NAV snapshot (Friday -> Monday/Tuesday within 192h) stays fresh; >192h is STALE_REASON.
    fri_aug21 = datetime(2026, 8, 21, 20, 30, tzinfo=timezone.utc)
    mon_aug24 = datetime(2026, 8, 24, 19, 45, tzinfo=timezone.utc)
    aug25 = datetime(2026, 8, 25, 19, 45, tzinfo=timezone.utc)
    weekly_nav = _write_nav_snapshot(tmp_path, as_of=fri_aug21, nav=10000.0, bucket_e=0.0)
    mon_decision = evaluate_bucket_e_cap(snapshot_uri=str(weekly_nav), max_age_hours=192.0, required=True, now=mon_aug24)
    assert mon_decision.buy_paused is False
    assert mon_decision.pause_reason is None
    assert mon_decision.remaining_cap_headroom_usd == pytest.approx(1000.0)
    tue_decision = evaluate_bucket_e_cap(snapshot_uri=str(weekly_nav), max_age_hours=192.0, required=True, now=aug25)
    assert tue_decision.buy_paused is False
    assert tue_decision.pause_reason is None
    assert tue_decision.remaining_cap_headroom_usd == pytest.approx(1000.0)
    expired_decision = evaluate_bucket_e_cap(
        snapshot_uri=str(weekly_nav),
        max_age_hours=192.0,
        required=True,
        now=fri_aug21 + timedelta(hours=193),
    )
    assert expired_decision.buy_paused is True
    assert expired_decision.pause_reason == STALE_REASON
    assert expired_decision.remaining_cap_headroom_usd == 0.0

    # 3. Non-Plan-A weekly scheduler pause fails loudly on PERMISSION_DENIED even if body says "Resource not found or access denied".
    workflow_text = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "sync-cloud-run-env.yml").read_text()
    start_marker = "          else\n            for non_plan_a_weekly in"
    end_marker = "          fi\n          for managed_job_name in"
    start_idx = workflow_text.index(start_marker) + len("          else\n")
    end_idx = workflow_text.index(end_marker, start_idx)
    pause_snippet = textwrap.dedent(workflow_text[start_idx:end_idx])
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    fake_gcloud = bin_dir / "gcloud"
    fake_gcloud.write_text('#!/usr/bin/env bash\necho "$FAKE_GCLOUD_OUT" >&2\nexit "${FAKE_GCLOUD_RC:-1}"\n')
    fake_gcloud.chmod(0o755)
    base_bash_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CLOUD_RUN_SERVICE": "svc", "GCP_PROJECT_ID": "proj", "scheduler_location": "us-central1", "scheduler_strategy_profile": "tqqq_growth_income", "managed_scheduler_jobs": ""}
    denied_run = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", pause_snippet],
        env={**base_bash_env, "FAKE_GCLOUD_RC": "1", "FAKE_GCLOUD_OUT": "ERROR: (gcloud.scheduler.jobs.describe) PERMISSION_DENIED: Resource not found or access denied"},
        capture_output=True, text=True, check=False,
    )
    assert denied_run.returncode == 1
    not_found_run = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", pause_snippet],
        env={**base_bash_env, "FAKE_GCLOUD_RC": "1", "FAKE_GCLOUD_OUT": "ERROR: (gcloud.scheduler.jobs.describe) NOT_FOUND"},
        capture_output=True, text=True, check=False,
    )
    assert not_found_run.returncode == 0

    # 4. Trim alert (>=15%) computes excess USD + approx IBIT shares, escalates notification, and renders Telegram alert text.
    trim_nav = _write_nav_snapshot(tmp_path, as_of=aug25, nav=10000.0, bucket_e=1800.0)
    trim_cap = with_trim_share_estimate(evaluate_bucket_e_cap(snapshot_uri=str(trim_nav), required=True, now=aug25), 50.0)
    assert trim_cap.trim_alert_triggered is True
    assert trim_cap.suggested_trim_excess_usd == pytest.approx(800.0)
    assert trim_cap.suggested_trim_shares == pytest.approx(16.0)
    trim_result = {
        "ok": True,
        "dry_run_only": False,
        "strategy_profile": "ibit_smart_dca",
        "strategy_display_name": "IBIT Smart DCA",
        "account": "synthetic",
        "submitted_orders": [],
        "skipped_orders": [],
        "portfolio": {"total_equity": 10000.0, "liquid_cash": 100.0, "market_values": {"IBIT": 1800.0}, "quantities": {"IBIT": 36.0}},
        "execution": {"investable_cash": 100.0, "target_symbol": "IBIT"},
        "bucket_e_cap": trim_cap.as_dict(),
        "trim_alert_triggered": True,
    }
    assert rebalance_service._should_publish_cycle_notification(trim_result) is True
    assert cycle_kind(trim_result) == "risk_escalation"
    assert defer_routine_cycle_to_digest(trim_result, submitted_order_count=0, mode="daily_digest") is False
    rendered_en = render_cycle_notification(trim_result, lang="en")
    rendered_zh = render_cycle_summary(trim_result, lang="zh")
    assert "800.00" in rendered_en.detailed_text and "16.00" in rendered_en.detailed_text
    assert "800.00" in rendered_zh and "16.00" in rendered_zh
    assert "16.00" in rendered_en.compact_text

    # 5. Default session TTL covers Friday 16:30 ET -> Monday 09:30 ET; shared cache / TimeoutError preserves local cache.
    monkeypatch.delenv("FIRSTRADE_SESSION_CACHE_TTL_SECONDS", raising=False)
    monkeypatch.setenv("FIRSTRADE_REUSE_SESSION", "true")
    env_creds = FirstradeCredentials.from_env(include_login_credentials=False)
    assert env_creds.session_cache_ttl_seconds == 691_200
    friday_saved = datetime(2026, 8, 21, 20, 30, tzinfo=timezone.utc).timestamp()
    monday_now = datetime(2026, 8, 24, 13, 30, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr("firstrade_platform.application.firstrade_client.time", lambda: monday_now)
    client = FirstradeBrokerClient(env_creds, session_factory=lambda **_: type("_S", (), {"close": lambda self: None})())
    assert client._is_valid_session_cache_payload({"saved_at": friday_saved, "ftat": "s", "sid": "s"}) is True
    cookie_dir = tmp_path / "cookies"
    local_cache = client._session_cache_path(cookie_dir)
    local_cache.parent.mkdir(parents=True)
    local_cache.write_text('{"saved_at": 1, "ftat": "l", "sid": "l"}')
    class _FakeSess:
        def build_session_from_tokens(self, _p): pass
        def close(self): pass
    monkeypatch.setattr(client, "_load_session_cache", lambda *_a, **_k: {"ftat": "s", "sid": "s"})
    client._account_data_factory = lambda _s: (_ for _ in ()).throw(TimeoutError("timeout"))
    assert client._try_cached_session(_FakeSess(), account_data_factory=client._account_data_factory, cookie_dir=cookie_dir, prefer_shared=True, persist_refresh=False) is False
    assert local_cache.exists() is True
    assert client._try_cached_session(_FakeSess(), account_data_factory=client._account_data_factory, cookie_dir=cookie_dir, prefer_shared=False, persist_refresh=True) is False
    assert local_cache.exists() is True

    # 6. Weekly Friday scheduler rejects intraday renewal or sync running before/at renewal.
    with pytest.raises(ValueError, match="after NYSE close"):
        _build_scheduler_plan(
            target={"service": "svc"}, defaults={},
            runtime_target={"scheduler": {"session_renew_time": "0 11 * * 5"}},
            env={}, per_service_mode=False, strategy_profile="ibit_smart_dca",
        )
    with pytest.raises(ValueError, match="strictly after session_renew_time"):
        _build_scheduler_plan(
            target={"service": "svc"}, defaults={},
            runtime_target={"scheduler": {"session_renew_time": "30 16 * * 5", "account_facts_sync_time": "0 10 * * 5"}},
            env={}, per_service_mode=False, strategy_profile="ibit_smart_dca",
        )

    # 7. account_facts_config_sync imports and runs without site-packages/requests.
    stdlib_probe = subprocess.run(
        [
            sys.executable, "-s", "-c",
            "import sys; sys.path = [p for p in sys.path if 'site-packages' not in p]; "
            "from pathlib import Path; sys.path.insert(0, str(Path.cwd() / 'scripts')); sys.path.insert(0, str(Path.cwd() / 'src')); "
            "import account_facts_config_sync as m; "
            "assert 'requests' not in sys.modules; "
            "assert m.approved_console_origin({'QSL_CONSOLE_BASE_URL': 'https://console.example.test'}) == 'https://console.example.test'; "
            "assert m.is_blocked_console_host('unapproved.workers.dev') is True",
        ],
        capture_output=True, text=True, check=False,
    )
    assert stdlib_probe.returncode == 0, stdlib_probe.stderr


def test_plan_a_caps_settled_cash_trim_alerts_and_auth_guards(monkeypatch, tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import textwrap

    from quant_platform_kit.common.models import Position
    from firstrade_platform.application.bucket_e_cap import (
        CUMULATIVE_COST_CAP_REACHED_REASON,
        CUMULATIVE_COST_MISSING_REASON,
        evaluate_bucket_e_cap,
        with_trim_share_estimate,
    )
    from firstrade_platform.application.firstrade_client import FirstradeCachedSessionError
    from firstrade_platform.application.runtime_broker_adapters import _resolve_buying_power
    from firstrade_platform.notifications.unified import cycle_kind, notify_cycle
    from scripts.build_cloud_run_env_sync_plan import _build_scheduler_plan, _enforce_bucket_e_plan_a_env

    # 1. Cumulative cost cap pauses buys even when market-value ratio is below cap; single_trim_max caps trim amount; auto_trim locked off.
    cost_nav = tmp_path / "cost_nav.json"
    cost_nav.write_text(
        json.dumps(
            {
                "schema_version": "qsl.unified_nav.v1",
                "as_of": FIXED_NOW.isoformat().replace("+00:00", "Z"),
                "unified_investable_nav_usd": 10000.0,
                "bucket_e_value_usd": 400.0,
                "bucket_e_cumulative_cost_usd": 500.0,
            }
        ),
        encoding="utf-8",
    )
    cost_decision = evaluate_bucket_e_cap(
        snapshot_uri=str(cost_nav),
        max_cumulative_cost_usd=500.0,
        required=True,
        now=FIXED_NOW,
    )
    assert cost_decision.buy_paused is True
    assert cost_decision.remaining_cap_headroom_usd == 0.0
    assert cost_decision.pause_reason == CUMULATIVE_COST_CAP_REACHED_REASON

    missing_cost_nav = _write_nav_snapshot(tmp_path, as_of=FIXED_NOW, nav=10000.0, bucket_e=400.0)
    missing_cost_dec = evaluate_bucket_e_cap(
        snapshot_uri=str(missing_cost_nav),
        max_cumulative_cost_usd=500.0,
        required=True,
        now=FIXED_NOW,
    )
    assert missing_cost_dec.buy_paused is True
    assert missing_cost_dec.pause_reason == CUMULATIVE_COST_MISSING_REASON

    capped_trim_nav = _write_nav_snapshot(tmp_path, as_of=FIXED_NOW, nav=10000.0, bucket_e=1800.0)
    capped_trim = with_trim_share_estimate(
        evaluate_bucket_e_cap(
            snapshot_uri=str(capped_trim_nav),
            single_trim_max_usd=300.0,
            required=True,
            now=FIXED_NOW,
        ),
        50.0,
    )
    assert capped_trim.suggested_trim_excess_usd == pytest.approx(300.0)
    assert capped_trim.suggested_trim_shares == pytest.approx(6.0)

    with pytest.raises(ValueError, match="bucket_e_auto_trim_enabled"):
        evaluate_bucket_e_cap(snapshot_uri=str(capped_trim_nav), auto_trim_enabled=True, now=FIXED_NOW)
    with pytest.raises(ValueError, match="FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED"):
        _enforce_bucket_e_plan_a_env(
            service_name="svc",
            env_values={"FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED": "true"},
        )

    # 2. Settled cash=0 bounds buying power to 0.0 under cash_only_execution=True.
    assert _resolve_buying_power(
        cash_balance=1000.0,
        reported_buying_power=1000.0,
        settled_cash=0.0,
        cash_only_execution=True,
    ) == 0.0

    # 3. FAILED_PRECONDITION credential-provider not-found exits 1 in weekly pause bash branch.
    workflow_text = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "sync-cloud-run-env.yml").read_text()
    start_marker = "          else\n            for non_plan_a_weekly in"
    end_marker = "          fi\n          for managed_job_name in"
    start_idx = workflow_text.index(start_marker) + len("          else\n")
    end_idx = workflow_text.index(end_marker, start_idx)
    pause_snippet = textwrap.dedent(workflow_text[start_idx:end_idx])
    bin_dir = tmp_path / "fakebin_r7"
    bin_dir.mkdir()
    fake_gcloud = bin_dir / "gcloud"
    fake_gcloud.write_text('#!/usr/bin/env bash\necho "$FAKE_GCLOUD_OUT" >&2\nexit "${FAKE_GCLOUD_RC:-1}"\n')
    fake_gcloud.chmod(0o755)
    fp_run = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", pause_snippet],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CLOUD_RUN_SERVICE": "svc",
            "GCP_PROJECT_ID": "proj",
            "scheduler_location": "us-central1",
            "scheduler_strategy_profile": "tqqq_growth_income",
            "FAKE_GCLOUD_RC": "1",
            "FAKE_GCLOUD_OUT": "ERROR: (gcloud.scheduler.jobs.describe) FAILED_PRECONDITION: Resource not found in the credential provider",
        },
        capture_output=True, text=True, check=False,
    )
    assert fp_run.returncode == 1

    # 4. Unified notification 18% -> 10% -> 19% sends twice after routine recovery clears risk_escalation.
    class _MemCasStore:
        def __init__(self):
            self.data = {}
        def read(self, key):
            return self.data.get(key, (None, None))
        def compare_and_set(self, key, version, value):
            old_v = self.data.get(key, (None, None))[0]
            if old_v != version:
                return False
            self.data[key] = ((old_v or 0) + 1, value)
            return True

    mem_store = _MemCasStore()
    sends = []
    target_cfg = {
        "platform_id": "firstrade",
        "strategy_profile": "ibit_smart_dca",
        "service_name": "synthetic-service",
        "account_scope": "US",
        "account_selector": ["synthetic-selector"],
        "deployment_selector": "synthetic-slot",
        "dry_run_only": False,
    }
    unified_env = {
        "FIRSTRADE_UNIFIED_NOTIFICATION_ENABLED": "true",
        "RUNTIME_TARGET_ENABLED": "true",
        "RUNTIME_TARGET_JSON": json.dumps(target_cfg),
        "DIGEST_STORE_TARGET": "synthetic",
        "DIGEST_OPAQUE_ACCOUNT_UID": "opaque-synthetic",
        "DIGEST_TARGET_ID": "target-synthetic",
        "DIGEST_CANDIDATES_GCS_URI": "gs://example-bucket/candidates",
        "EXECUTION_REPORT_GCS_URI": "gs://example-bucket/reports",
    }
    for idx, (triggered, offset_h) in enumerate([(True, 0), (False, 24), (True, 48)], start=1):
        res = {
            "ok": True,
            "dry_run_only": False,
            "execution_status": "no_action",
            "submitted_orders": [],
            "skipped_orders": [],
            "orders_pending_count": 0,
            "trim_alert_triggered": triggered,
        }
        report_payload = {
            "schema_version": "runtime_report.v1",
            "runtime_target": dict(target_cfg),
            "platform": "firstrade",
            "strategy_profile": "ibit_smart_dca",
            "service_name": "synthetic-service",
            "run_id": f"run-{idx}",
            "started_at": (FIXED_NOW + timedelta(hours=offset_h - 1)).isoformat(),
            "finished_at": (FIXED_NOW + timedelta(hours=offset_h)).isoformat(),
            "status": "ok",
            "dry_run": False,
            "summary": {},
        }
        notify_cycle(
            report_payload,
            res,
            settings=_runtime_settings(),
            send=lambda i=idx: sends.append(i) or True,
            env=unified_env,
            now=FIXED_NOW + timedelta(hours=offset_h),
            store=mem_store,
        )
    assert sends == [1, 3]

    # 5. Tuple positions fallback computes trim shares when live quote is unavailable.
    tuple_positions = (
        Position(symbol="IBIT", quantity=36.0, market_value=1800.0, average_cost=40.0, currency="USD", account_id="m"),
    )
    pos_match = next(p for p in tuple_positions if p.symbol == "IBIT")
    derived_price = pos_match.market_value / pos_match.quantity
    assert with_trim_share_estimate(
        evaluate_bucket_e_cap(snapshot_uri=str(capped_trim_nav), required=True, now=FIXED_NOW),
        derived_price,
    ).suggested_trim_shares == pytest.approx(16.0)

    # 6. .env.example and inspect_account_history_schema default to 691200 (8 days).
    assert "FIRSTRADE_SESSION_CACHE_TTL_SECONDS=691200" in (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    assert '"691200"' in (Path(__file__).resolve().parents[1] / "scripts" / "inspect_account_history_schema.py").read_text()

    # 7. cache_missing_or_stale emits auth_expired=True and classifies as auth_failure (not routine_cycle).
    class _MissingCacheClient:
        def __init__(self, *_a, **_k):
            pass
        def connect(self, *, allow_fresh_login=True):
            raise FirstradeCachedSessionError("cache_missing_or_stale")

    monkeypatch.setattr(rebalance_service, "_utcnow", lambda: FIXED_NOW)
    skip_auth = rebalance_service.run_strategy_cycle(
        runtime_settings=_runtime_settings(dry_run_only=False, live_trading_enabled=True, live_order_ack=True),
        credentials=FirstradeCredentials(username="user", password=""),
        client_factory=_MissingCacheClient,
        state_store=_FakeStore(),
        env_reader=lambda _n, d=None: d,
        send_cycle_notification=False,
        dispatch_plugin_alerts=False,
        bucket_e_settings=BucketERuntimeSettings(
            central_halt_uri=str(_write_marker(tmp_path, halted=False, updated_at=FIXED_NOW)),
            unified_nav_snapshot_uri=str(capped_trim_nav),
            bucket_e_plan_a_enforced=True,
        ),
    )
    assert skip_auth["auth_expired"] is True
    assert cycle_kind(skip_auth) == "auth_failure"
    assert rebalance_service._should_publish_cycle_notification(skip_auth) is True

    # 8. Monthly main_time outside NYSE regular session and unsupported cash_sweep are rejected by sync plan.
    with pytest.raises(ValueError, match="NYSE regular session"):
        _build_scheduler_plan(
            target={"service": "svc"}, defaults={},
            runtime_target={"scheduler": {"main_time": "0 21 25-29 * *"}},
            env={}, per_service_mode=False, strategy_profile="ibit_smart_dca",
        )
    import firstrade_platform.strategy_loader as strategy_loader_module

    class _LegacyManifest:
        default_config = {"dca_mode": "fixed"}

    class _LegacyEntrypoint:
        manifest = _LegacyManifest()

    monkeypatch.setattr(
        strategy_loader_module,
        "load_strategy_entrypoint_for_profile",
        lambda _profile: _LegacyEntrypoint(),
    )
    with pytest.raises(ValueError, match="not supported"):
        _enforce_bucket_e_plan_a_env(
            service_name="svc",
            env_values={"FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE": "cash_sweep"},
        )


def test_plan_a_sync_env_keys_buying_power_cache_and_mid_cycle_halt(monkeypatch, tmp_path):
    import time

    from scripts.build_cloud_run_env_sync_plan import (
        OPTIONAL_TARGET_ENV,
        _reject_retired_console_hosts,
    )
    from firstrade_platform.application.execution_service import execute_value_target_plan
    from firstrade_platform.application.firstrade_client import (
        FirstradeBrokerClient,
        FirstradeCachedSessionError,
    )
    from firstrade_platform.application.runtime_broker_adapters import _resolve_buying_power

    # 1. Cumulative cost, single-trim, and auto-trim env keys are managed by OPTIONAL_TARGET_ENV.
    for key in (
        "FIRSTRADE_BUCKET_E_MAX_CUMULATIVE_COST_USD",
        "FIRSTRADE_BUCKET_E_SINGLE_TRIM_MAX_USD",
        "FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED",
    ):
        assert key in OPTIONAL_TARGET_ENV

    # 2. _reject_retired_console_hosts rejects blocked workers.dev in EXECUTION_EVIDENCE_SYNC_URL.
    with pytest.raises(ValueError, match="EXECUTION_EVIDENCE_SYNC_URL"):
        _reject_retired_console_hosts(
            service_name="example-bucket-e-svc",
            env_values={},
            env={"EXECUTION_EVIDENCE_SYNC_URL": "https://retired-tenant.workers.dev"},
        )

    # 3. _resolve_buying_power never overstates cash when cash_balance is None and reported_buying_power < settled_cash.
    assert (
        _resolve_buying_power(
            cash_balance=None,
            reported_buying_power=100.0,
            settled_cash=1000.0,
            cash_only_execution=True,
        )
        == pytest.approx(100.0)
    )

    # 4. _try_cached_session preserves local session cache on FirstradeCachedSessionError('read_timeout').
    cookie_dir = tmp_path / "cookies"
    cookie_dir.mkdir()
    client = FirstradeBrokerClient(FirstradeCredentials(username="u", password="p", reuse_session=True))
    cache_path = client._session_cache_path(cookie_dir)
    cache_path.write_text(
        json.dumps({"ftat": "tok", "sid": "sid", "saved_at": time.time()}),
        encoding="utf-8",
    )

    class _DummySession:
        def build_session_from_tokens(self, _payload):
            return None

    reused = client._try_cached_session(
        _DummySession(),
        account_data_factory=lambda _s: (_ for _ in ()).throw(FirstradeCachedSessionError("read_timeout")),
        cookie_dir=cookie_dir,
        prefer_shared=False,
        persist_refresh=True,
    )
    assert reused is False
    assert cache_path.exists()

    # 5. Mid-cycle halt after first order submitted preserves submitted_orders and normalizes mixed-case buy symbol.
    from types import SimpleNamespace

    submitted_calls = []

    class _MarketData:
        def get_quote(self, symbol):
            return SimpleNamespace(symbol=symbol, last_price=50.0)

    class _ExecPort:
        def submit_order(self, intent):
            submitted_calls.append(intent.symbol)
            return SimpleNamespace(
                symbol=intent.symbol,
                side=intent.side,
                quantity=intent.quantity,
                status="filled",
                broker_order_id=f"OID-{len(submitted_calls)}",
                raw_payload={},
            )

    gate_calls = {"count": 0}

    def _halt_on_second_order():
        gate_calls["count"] += 1
        if gate_calls["count"] >= 2:
            raise rebalance_service._PreSubmissionExecutionBlock(
                rebalance_service.CENTRAL_HALT_SKIP_REASON,
                {"central_halt": {"halted": True}},
            )
        return True

    plan = {
        "allocation": {
            "targets": {"ibit": 200.0, "ZZZ": 200.0},
        },
        "portfolio": {
            "market_values": {"ibit": 0.0, "ZZZ": 0.0},
            "liquid_cash": 1000.0,
            "positions": {},
        },
        "execution": {
            "investable_cash": 1000.0,
            "current_min_trade": 10.0,
        },
    }
    res = execute_value_target_plan(
        plan=plan,
        market_data_port=_MarketData(),
        execution_port=_ExecPort(),
        dry_run_only=False,
        before_live_submission=_halt_on_second_order,
        allowed_buy_symbols=("IBIT", "ZZZ"),
    )
    assert len(res.submitted_orders) == 1
    assert res.submitted_orders[0]["symbol"] in {"IBIT", "ZZZ"}
    assert res.broker_submission_done is True
    assert res.skipped_orders[0]["reason"] == rebalance_service.CENTRAL_HALT_SKIP_REASON

    # 6. Plan A blocks IBIT sell orders even when IBIT is in allowed_buy_symbols, and sync rejects plan_a_enforced=false.
    sell_res = execute_value_target_plan(
        plan={
            "allocation": {"targets": {"IBIT": 0.0}},
            "portfolio": {
                "market_values": {"IBIT": 500.0},
                "sellable_quantities": {"IBIT": 10.0},
                "liquid_cash": 0.0,
                "positions": {},
            },
            "execution": {"investable_cash": 0.0, "current_min_trade": 10.0},
        },
        market_data_port=_MarketData(),
        execution_port=_ExecPort(),
        dry_run_only=True,
        allow_sell_orders=False,
        allowed_buy_symbols=("IBIT",),
    )
    assert sell_res.submitted_orders == ()
    assert any(
        item.get("symbol") == "IBIT"
        and item.get("side") == "sell"
        and item.get("reason") == BUCKET_E_PLAN_A_BUY_IBIT_ONLY_REASON
        for item in sell_res.skipped_orders
    )
    from scripts.build_cloud_run_env_sync_plan import _enforce_bucket_e_plan_a_env

    with pytest.raises(ValueError, match="FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED"):
        _enforce_bucket_e_plan_a_env(
            service_name="example-bucket-e-svc",
            env_values={"FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED": "false"},
        )
    enforced_env = {}
    _enforce_bucket_e_plan_a_env(service_name="example-bucket-e-svc", env_values=enforced_env)
    assert enforced_env["FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED"] == "true"
    assert enforced_env["FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED"] == "false"


@pytest.mark.parametrize("bad_enforced", ["false", "0", "no", "off", "disabled"])
def test_enforce_bucket_e_plan_a_env_rejects_non_truthy_plan_a_aliases(bad_enforced: str) -> None:
    from scripts.build_cloud_run_env_sync_plan import _enforce_bucket_e_plan_a_env

    for var_name in (
        "FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED",
        "QSL_FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED",
    ):
        with pytest.raises(ValueError, match=var_name):
            _enforce_bucket_e_plan_a_env(
                service_name="example-bucket-e-svc",
                env_values={var_name: bad_enforced},
            )


@pytest.mark.parametrize("bad_auto_trim", ["true", "1", "yes", "on", "enabled"])
def test_enforce_bucket_e_plan_a_env_rejects_truthy_auto_trim_aliases(bad_auto_trim: str) -> None:
    from scripts.build_cloud_run_env_sync_plan import _enforce_bucket_e_plan_a_env

    for var_name in (
        "FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED",
        "QSL_FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED",
    ):
        with pytest.raises(ValueError, match=var_name):
            _enforce_bucket_e_plan_a_env(
                service_name="example-bucket-e-svc",
                env_values={var_name: bad_auto_trim},
            )


def test_enforce_bucket_e_plan_a_env_forces_qsl_aliases_when_present() -> None:
    from scripts.build_cloud_run_env_sync_plan import _enforce_bucket_e_plan_a_env

    env_values = {
        "QSL_FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED": "1",
        "QSL_FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED": "0",
    }
    _enforce_bucket_e_plan_a_env(service_name="example-bucket-e-svc", env_values=env_values)
    assert env_values["FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED"] == "true"
    assert env_values["QSL_FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED"] == "true"
    assert env_values["FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED"] == "false"
    assert env_values["QSL_FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED"] == "false"


def test_notional_buy_execution_records_cap_pause_skip_entry() -> None:
    class _Quote:
        last_price = 50.0

    class _MarketData:
        def get_quote(self, _symbol: str):
            return _Quote()

    class _ExecPort:
        def submit_order(self, _intent):
            raise AssertionError("No buy order should be submitted when buy cap headroom is 0")

    result = execute_value_target_plan(
        plan={
            "allocation": {"targets": {"IBIT": 1000.0}},
            "portfolio": {
                "market_values": {"IBIT": 500.0},
                "sellable_quantities": {"IBIT": 10.0},
                "liquid_cash": 500.0,
                "positions": {},
            },
            "execution": {"investable_cash": 500.0, "current_min_trade": 10.0},
        },
        market_data_port=_MarketData(),
        execution_port=_ExecPort(),
        dry_run_only=True,
        notional_buy_execution=True,
        allow_sell_orders=False,
        allowed_buy_symbols=("IBIT",),
        buy_notional_limit_by_symbol={"IBIT": 0.0},
    )
    assert result.submitted_orders == ()
    assert any(
        item.get("symbol") == "IBIT"
        and item.get("side") == "buy"
        and item.get("reason") == BUCKET_E_PLAN_A_BUY_CAP_PAUSED_REASON
        and item.get("remaining_cap_headroom_usd") == 0.0
        for item in result.skipped_orders
    )


def test_dca_cash_sweep_mapping_restricted_to_ibit_profile() -> None:
    from dataclasses import replace
    from firstrade_platform.strategy_runtime import _build_runtime_overrides

    settings = replace(_runtime_settings(dry_run_only=True), dca_mode="cash_sweep")
    nasdaq_overrides = _build_runtime_overrides("nasdaq_sp500_smart_dca", settings)
    ibit_overrides = _build_runtime_overrides("ibit_smart_dca", settings)

    assert nasdaq_overrides["investment_amount_mode"] == "fixed"
    assert ibit_overrides["investment_amount_mode"] == "cash_sweep"


def test_settled_cash_keyword_matching_excludes_unsettled_balances() -> None:
    from firstrade_platform.application.runtime_broker_adapters import (
        _SETTLED_CASH_KEYWORD_GROUPS,
        _first_numeric_by_keyword_groups,
    )

    unsettled_only = {
        "cash_balance": 1000.0,
        "unsettled_cash": 900.0,
        "unsettled_funds": 900.0,
        "unsettled_balance": 900.0,
    }
    assert (
        _first_numeric_by_keyword_groups(
            unsettled_only,
            _SETTLED_CASH_KEYWORD_GROUPS,
            exclude_keywords=("unsettled",),
        )
        is None
    )

    mixed = {
        "unsettled_cash": 900.0,
        "settled_cash": 100.0,
    }
    assert (
        _first_numeric_by_keyword_groups(
            mixed,
            _SETTLED_CASH_KEYWORD_GROUPS,
            exclude_keywords=("unsettled",),
        )
        == 100.0
    )


def test_portfolio_snapshot_with_only_unsettled_cash_does_not_bypass_cash_only() -> None:
    from firstrade_platform.application.runtime_broker_adapters import build_runtime_broker_adapters

    class _UnsettledOnlyClient:
        def get_balances(self, _account: str):
            return {"unsettled_cash": "900.00"}

        def get_positions(self, _account: str):
            return {"items": []}

    adapters = build_runtime_broker_adapters(
        client=_UnsettledOnlyClient(),
        account="12345678",
        strategy_symbols=("IBIT",),
        cash_only_execution=True,
    )
    snapshot = adapters.build_portfolio_snapshot()
    assert snapshot.cash_balance is None
    assert snapshot.buying_power == 0.0


def test_console_origin_policy_strips_port_and_ipv6_brackets() -> None:
    from firstrade_platform.console_origin_policy import is_blocked_console_host

    assert is_blocked_console_host("evil.workers.dev:443") is True
    assert is_blocked_console_host("evil.workers.dev.:443") is True
    assert is_blocked_console_host("app.quantstrategylab.workers.dev:443") is False
    assert (
        is_blocked_console_host(
            "retired.example.com:8443",
            {"QSL_RETIRED_CONSOLE_HOSTS": "retired.example.com"},
        )
        is True
    )
    assert (
        is_blocked_console_host(
            "[2001:db8::1]:443",
            {"QSL_RETIRED_CONSOLE_HOSTS": "2001:db8::1"},
        )
        is True
    )
