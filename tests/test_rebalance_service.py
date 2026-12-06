from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from firstrade_platform.application.firstrade_client import (
    FirstradeBrokerClient,
    FirstradeCredentials,
    FirstradePlatformError,
)
from firstrade_platform.application.rebalance_service import (
    _publish_cycle_notification,
    _runtime_metadata_with_execution_policy,
    run_strategy_cycle,
)
from firstrade_platform.notifications.telegram import I18N, build_translator, render_cycle_summary
from quant_platform_kit.common.strategy_contracts import (
    PositionTarget,
    StrategyDecision,
)
from firstrade_platform.runtime_config_support import (
    BucketERuntimeSettings,
    PlatformRuntimeSettings,
)


def _runtime_settings() -> PlatformRuntimeSettings:
    return PlatformRuntimeSettings(
        project_id=None,
        account_prefix="FIRSTRADE",
        account_region="US",
        strategy_profile="tqqq_growth_income",
        strategy_display_name="TQQQ Growth Income",
        strategy_domain="us_equity",
        notify_lang="en",
        tg_token=None,
        tg_chat_id=None,
        dry_run_only=True,
        live_trading_enabled=False,
        run_strategy_on_http=False,
        live_order_ack=False,
        max_order_notional_usd=25.0,
    )


def _runtime_settings_with_persistence(**overrides) -> PlatformRuntimeSettings:
    base = _runtime_settings()
    values = dict(base.__dict__)
    values.update(overrides)
    return PlatformRuntimeSettings(**values)


def test_publish_cycle_notification_propagates_delivery_failure():
    sent = _publish_cycle_notification(
        {"ok": False, "error": "execution failed"},
        settings=_runtime_settings(),
        notification_sender=lambda _message: False,
        log_message=lambda _message: None,
    )

    assert sent is False


def test_runtime_metadata_uses_platform_execution_policy_over_strategy_metadata():
    metadata = {
        "signal": "ok",
        "firstrade_execution_policy": {
            "reserved_cash_floor_usd": 1.0,
            "reserved_cash_ratio": 0.0,
        },
    }

    result = _runtime_metadata_with_execution_policy(
        metadata,
        settings=_runtime_settings_with_persistence(
            reserved_cash_floor_usd=250.0,
            reserved_cash_ratio=0.03,
        ),
    )

    assert result == {
        "signal": "ok",
        "firstrade_execution_policy": {
            "reserved_cash_floor_usd": 250.0,
            "reserved_cash_ratio": 0.03,
            "cash_only_execution": True,
        },
    }



class FakeFirstradeClient:
    def __init__(self, _credentials, *, live_trading_enabled=False):
        self.live_trading_enabled = live_trading_enabled
        self.orders = []
        self.accounts = ["12345678"]
        self.selected_account = None
        self.connect_calls = 0
        self.account_numbers_calls = 0
        self.select_account_calls = []
        self.balance_calls = []
        self.position_calls = []

    def connect(self, *, allow_fresh_login: bool = True):
        self.connect_calls += 1
        return self

    def account_numbers(self):
        self.account_numbers_calls += 1
        return list(self.accounts)

    def select_account(self, requested_account=None):
        self.select_account_calls.append(requested_account)
        if self.selected_account is not None:
            return self.selected_account
        return requested_account or (self.accounts[0] if len(self.accounts) == 1 else "")

    def get_balances(self, account):
        self.balance_calls.append(account)
        return {"total_value": "1000.00", "cash": "1000.00", "buying_power": "1000.00"}

    def get_positions(self, account):
        self.position_calls.append(account)
        return {"items": []}

    def get_quote(self, _account, symbol):
        return {"symbol": symbol, "last": "10.00", "bid": "9.90", "ask": "10.10"}

    def get_ohlc(self, _symbol, _range):
        return [(1700000000000 + index * 86400000, 9, 11, 8, 10 + index, 1000) for index in range(5)]

    def get_order_status(self, _account, _order_id):
        return None

    def place_stock_order(self, request, dry_run=True, explicit_live_ack=False):
        self.orders.append((request, dry_run, explicit_live_ack))
        response = {
            "preview": dry_run,
            "symbol": request.symbol,
            "quantity": request.quantity,
            "price_type": request.price_type,
        }
        if not dry_run:
            response.update(
                {
                    "statusCode": 200,
                    "result": {"order_id": f"OID-{len(self.orders)}"},
                }
            )
        return response


class FakeStrategyRuntime:
    profile = "tqqq_growth_income"
    display_name = "TQQQ Growth Income"
    managed_symbols = ("AAA",)
    runtime_adapter = SimpleNamespace(available_inputs=frozenset({"portfolio_snapshot"}))
    merged_runtime_config = {"benchmark_symbol": "QQQ"}

    def evaluate(self, **inputs):
        assert "portfolio_snapshot" in inputs
        return SimpleNamespace(
            decision=StrategyDecision(
                positions=(
                    PositionTarget(symbol="AAA", target_value=50.0, role="risk"),
                ),
                diagnostics={"execution_annotations": {"trade_threshold_value": 1.0}},
            ),
            metadata={"strategy_profile": self.profile},
        )


class FakeStateStore:
    def __init__(self):
        self.payloads = {}
        self.writes = []

    def read_json(self, key):
        return self.payloads.get(key)

    def write_json(self, key, payload):
        self.payloads[key] = dict(payload)
        self.writes.append((key, dict(payload)))
        return True

    def create_json(self, key, payload):
        if key in self.payloads:
            return False
        self.payloads[key] = dict(payload)
        return True


def _latest_strategy_run_payloads(store: FakeStateStore) -> list[dict]:
    return [payload for key, payload in store.writes if key.endswith("latest.json")]


@pytest.fixture
def live_cycle(monkeypatch):
    client = FakeFirstradeClient(None, live_trading_enabled=True)
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FakeStrategyRuntime(),
    )
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service._utcnow",
        lambda: datetime(2026, 9, 4, 14, 30, tzinfo=timezone.utc),
    )

    def run(*, store=None, **overrides):
        settings = dict(
            dry_run_only=False, live_trading_enabled=True,
            live_order_ack=True, persist_strategy_runs=True,
        )
        settings.update(overrides)
        return run_strategy_cycle(
            runtime_settings=_runtime_settings_with_persistence(**settings),
            credentials=FirstradeCredentials(username="", password=""),
            client_factory=lambda *_args, **_kwargs: client,
            state_store=store,
            env_reader=lambda _name, default=None: default,
            send_cycle_notification=False,
            dispatch_plugin_alerts=False,
        )

    return run, client


@pytest.mark.parametrize("execution_fields,expected_buy_quantity", [
    ({}, 0),
    ({"executed_qty": 0, "executed_price": 0}, 0),
    ({"filled_quantity": 3, "avg_price": 10}, 2),
])
def test_live_sell_release_uses_real_order_status_execution_fields(
    monkeypatch, execution_fields, expected_buy_quantity,
):
    import firstrade_platform.application.rebalance_service as module

    class OrderReadClient(FakeFirstradeClient):
        get_orders = FirstradeBrokerClient.get_orders
        get_order_status = FirstradeBrokerClient.get_order_status

        def require_connected(self):
            return object(), self.account_data

        def get_balances(self, _account):
            return {"total_value": 100.0, "cash": 0.0, "buying_power": 0.0}

        def get_positions(self, _account):
            return {"items": [{"symbol": "AAA", "quantity": 10, "market_value": 100.0}]}

    class SellThenBuyRuntime(FakeStrategyRuntime):
        managed_symbols = ("AAA", "BBB")

        def evaluate(self, **inputs):
            assert "portfolio_snapshot" in inputs
            return SimpleNamespace(
                decision=StrategyDecision(
                    positions=(PositionTarget(symbol="AAA", target_value=0.0, role="risk"),
                               PositionTarget(symbol="BBB", target_value=80.0, role="risk")),
                    diagnostics={"execution_annotations": {"trade_threshold_value": 1.0}},
                ),
                metadata={"strategy_profile": self.profile, "snapshot_as_of": fixed_now.isoformat()},
            )

    fixed_now = datetime(2026, 5, 15, 14, 0, tzinfo=timezone.utc)
    row = {"order_id": "OID-1", "status": "PartiallyFilled" if expected_buy_quantity else "accepted",
           "quantity": 10, "limit_price": 9.95, **execution_fields}
    reads = []

    def sdk_orders(*_args, **_kwargs):
        reads.append(dict(row))
        return [row]

    client = OrderReadClient(None, live_trading_enabled=True)
    client.account_data = SimpleNamespace(get_orders=sdk_orders)
    real_adapters = module.build_runtime_broker_adapters
    monkeypatch.setattr(module, "_utcnow", lambda: fixed_now)
    monkeypatch.setattr(module, "load_strategy_runtime", lambda *_args, **_kwargs: SellThenBuyRuntime())
    monkeypatch.setattr(module, "build_runtime_broker_adapters", lambda **kwargs: real_adapters(**kwargs, clock=lambda: fixed_now))
    monkeypatch.setattr(module, "try_record_platform_execution", lambda *_args, **_kwargs: None)

    result = run_strategy_cycle(
        runtime_settings=_runtime_settings_with_persistence(
            dry_run_only=False, live_trading_enabled=True, live_order_ack=True,
            max_order_notional_usd=100.0, persist_strategy_runs=True,
        ),
        credentials=FirstradeCredentials(username="", password=""),
        client_factory=lambda *_args, **_kwargs: client,
        state_store=FakeStateStore(), env_reader=lambda _name, default=None: default,
        send_cycle_notification=False, dispatch_plugin_alerts=False,
    )

    assert reads
    assert result["portfolio"]["liquid_cash"] == 0.0
    assert [(request.side, request.symbol, request.quantity) for request, *_ in client.orders] == (
        [("sell", "AAA", 10), ("buy", "BBB", expected_buy_quantity)]
        if expected_buy_quantity else [("sell", "AAA", 10)]
    )
    if expected_buy_quantity:
        assert expected_buy_quantity * client.orders[-1][0].limit_price <= 30.0
    else:
        assert any(order["reason"] == "pending_sell_release" for order in result["skipped_orders"])
    assert result["strategy_run_stage"] == "PENDING_RECONCILIATION"
    assert result["action_done"] is False


@pytest.mark.parametrize("persist,has_store", [(True, False), (False, False), (False, True)])
def test_live_submission_requires_enabled_persistence_and_store(live_cycle, persist, has_store):
    run, client = live_cycle
    store = FakeStateStore() if has_store else None
    for _ in range(2):
        with pytest.raises(ValueError, match="persistence"):
            run(store=store, persist_strategy_runs=persist)
    assert client.orders == []


def test_live_noop_without_persistence_does_not_acquire_claim(live_cycle, monkeypatch):
    run, client = live_cycle
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.map_strategy_decision_to_plan",
        lambda *_args, **_kwargs: {
            "allocation": {"targets": {}},
            "portfolio": {},
            "execution": {"current_min_trade": 1.0},
        },
    )
    result = run(persist_strategy_runs=False)
    assert result["ok"] is True
    assert result["strategy_run_stage"] == "NO_ACTION"
    assert client.orders == []


def test_dry_run_without_persistence_only_previews(live_cycle, monkeypatch):
    run, client = live_cycle

    def unexpected_claim(**_kwargs):
        pytest.fail("dry-run must not acquire a live claim")

    monkeypatch.setattr("firstrade_platform.application.rebalance_service.claim_live_strategy_run", unexpected_claim)
    result = run(dry_run_only=True, persist_strategy_runs=False)
    assert result["strategy_run_stage"] == "DRY_RUN_COMPLETED"
    assert client.orders
    assert all(dry_run for _request, dry_run, _ack in client.orders)


def test_accepted_timeout_retains_claim_and_blocks_repeat(live_cycle, monkeypatch):
    run, client = live_cycle
    store = FakeStateStore()
    place_order = client.place_stock_order

    def accepted_then_timeout(*args, **kwargs):
        place_order(*args, **kwargs)
        raise TimeoutError("synthetic submission timeout")

    monkeypatch.setattr(client, "place_stock_order", accepted_then_timeout)
    with pytest.raises(TimeoutError):
        run(store=store)
    claims = {key: dict(value) for key, value in store.payloads.items() if "/claims/" in key}
    assert len(claims) == 1
    repeated = run(store=store)
    assert repeated["submission_claim_blocks_repeat"] is True
    assert len(client.orders) == 1
    assert all(store.payloads[key] == value for key, value in claims.items())


def test_completed_write_failure_preserves_submission_and_blocks_repeat(live_cycle):
    run, client = live_cycle

    class CompletedWriteFailureStore(FakeStateStore):
        def write_json(self, key, payload):
            if payload.get("stage") == "PENDING_RECONCILIATION":
                raise RuntimeError("synthetic completed-state write failure")
            return super().write_json(key, payload)

    store = CompletedWriteFailureStore()
    result = run(store=store)
    assert result["strategy_run_persisted"] is False
    assert result["broker_submission_done"] is True
    assert result["submitted_orders"][0]["status"] == "submitted"
    assert result["strategy_run_stage"] == "PENDING_RECONCILIATION"
    repeated = run(store=store)
    assert repeated["submission_claim_blocks_repeat"] is True
    assert len(client.orders) == 1


def test_notification_i18n_keys_are_aligned():
    assert set(I18N["zh"]) == set(I18N["en"])
    assert build_translator("zh")("account_label", account="****1234") == "🆔 账户: ****1234"
    assert build_translator("en")("account_label", account="****1234") == "🆔 Account: ****1234"
    zh = build_translator("zh")
    assert (
        zh(
            "blend_gate_reason_volatility_delever_dynamic",
            symbol="SOXX",
            window=10,
            volatility="61.0%",
            threshold="60.0%",
            threshold_detail=zh(
                "blend_gate_volatility_threshold_detail_dynamic",
                percentile="p95",
                lookback="252",
                floor="50.0%",
                cap="75.0%",
                sample_count="252",
            ),
            redirect_symbol="SOXX",
        )
        == "SOXX 10 日年化波动率 61.0% 高于实际阈值 60.0%（动态 p95，252日窗口，范围 50.0%-75.0%，样本 252），SOXL 转向 SOXX"
    )
    assert (
        zh(
            "strategy_plugin_line",
            plugin=zh("strategy_plugin_name_market_regime_control"),
            enabled=zh("strategy_plugin_enabled_true"),
            mode=zh("strategy_plugin_mode_shadow"),
            route=zh("strategy_plugin_route_risk_reduced"),
            action=zh("strategy_plugin_action_delever"),
        )
        == "🧩 插件：市场状态控制 | 启用：是 | 状态：风险降低 | 提醒：降杠杆"
    )
    assert "策略侧已批准" in zh("strategy_plugin_guidance_market_regime_control_risk_reduced_delever")
    en = build_translator("en")
    assert en("strategy_plugin_name_market_regime_control") == "Market Regime Control"
    assert (
        en(
            "blend_gate_reason_volatility_delever_dynamic",
            symbol="SOXX",
            window=10,
            volatility="61.0%",
            threshold="60.0%",
            threshold_detail=en(
                "blend_gate_volatility_threshold_detail_dynamic",
                percentile="p95",
                lookback="252",
                floor="50.0%",
                cap="75.0%",
                sample_count="252",
            ),
            redirect_symbol="SOXX",
        )
        == "SOXX 10d annualized volatility 61.0% is above effective threshold 60.0% (dynamic p95, 252d lookback, bounded 50.0%-75.0%, samples 252); redirect SOXL to SOXX"
    )


def test_run_strategy_cycle_builds_dry_run_order(monkeypatch):
    observed = {}
    messages = []

    def fake_client_factory(*args, **kwargs):
        client = FakeFirstradeClient(*args, **kwargs)
        observed["client"] = client
        return client

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FakeStrategyRuntime(),
    )

    result = run_strategy_cycle(
        runtime_settings=_runtime_settings(),
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=fake_client_factory,
        notification_sender=messages.append,
        env_reader=lambda _name, default=None: default,
    )

    assert result["ok"] is True
    assert result["dry_run_only"] is True
    assert result["action_done"] is True
    assert result["submitted_orders"] == [
        {
            "symbol": "AAA",
            "side": "buy",
            "quantity": 2.0,
            "order_type": "limit",
            "limit_price": 10.05,
            "status": "previewed",
            "broker_order_id": None,
            "raw_payload": {
                "preview": True,
                "symbol": "AAA",
                "quantity": 2,
                "price_type": "limit",
            },
        }
    ]
    request, dry_run, explicit_live_ack = observed["client"].orders[0]
    assert request.limit_price == 10.05
    assert dry_run is True
    assert explicit_live_ack is False
    assert observed["client"].select_account_calls == [None]
    assert result["notification_sent"] is False
    assert result["notification_suppressed"] is True
    assert messages == []


@pytest.mark.parametrize(
    "selectors",
    [None, (), ("",), ("SYNTHETIC_ACCOUNT_A", "SYNTHETIC_ACCOUNT_B")],
)
def test_runtime_target_requires_exactly_one_account_selector_before_connect(
    selectors, monkeypatch
):
    factory_calls = []
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: pytest.fail("strategy must not load"),
    )

    def client_factory(*args, **kwargs):
        factory_calls.append((args, kwargs))
        return FakeFirstradeClient(*args, **kwargs)

    with pytest.raises(
        FirstradePlatformError,
        match="Runtime target must declare exactly one Firstrade account selector",
    ) as caught:
        run_strategy_cycle(
            runtime_settings=_runtime_settings_with_persistence(
                runtime_target=SimpleNamespace(account_selector=selectors)
            ),
            credentials=FirstradeCredentials(username="user", password="pass"),
            client_factory=client_factory,
            env_reader=lambda _name, default=None: default,
            send_cycle_notification=False,
        )

    assert factory_calls == []
    assert "SYNTHETIC_ACCOUNT" not in str(caught.value)


def test_runtime_target_rejects_conflicting_legacy_account_before_connect():
    factory_calls = []

    def client_factory(*args, **kwargs):
        factory_calls.append((args, kwargs))
        return FakeFirstradeClient(*args, **kwargs)

    def env_reader(name, default=None):
        if name == "FIRSTRADE_ACCOUNT":
            return "SYNTHETIC_OTHER_ACCOUNT"
        return default

    with pytest.raises(FirstradePlatformError, match="FIRSTRADE_ACCOUNT conflicts with the runtime target account selector") as caught:
        run_strategy_cycle(
            runtime_settings=_runtime_settings_with_persistence(
                runtime_target=SimpleNamespace(account_selector=("SYNTHETIC_ACCOUNT",))
            ),
            credentials=FirstradeCredentials(username="user", password="pass"),
            client_factory=client_factory,
            env_reader=env_reader,
            send_cycle_notification=False,
        )

    assert factory_calls == []
    assert "SYNTHETIC" not in str(caught.value)


@pytest.mark.parametrize(
    ("accounts", "selected"),
    [
        (["SYNTHETIC_OTHER_ACCOUNT"], None),
        (["SYNTHETIC_ACCOUNT", "SYNTHETIC_ACCOUNT"], None),
        (["SYNTHETIC_ACCOUNT"], "SYNTHETIC_OTHER_ACCOUNT"),
    ],
)
def test_runtime_target_native_account_mismatch_stops_before_strategy_and_snapshot(
    accounts, selected, monkeypatch
):
    observed = {}
    strategy_calls = []
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: strategy_calls.append(True),
    )

    def client_factory(*args, **kwargs):
        client = FakeFirstradeClient(*args, **kwargs)
        client.accounts = accounts
        client.selected_account = selected
        observed["client"] = client
        return client

    with pytest.raises(FirstradePlatformError, match="Configured Firstrade account selector did not match the connected account list") as caught:
        run_strategy_cycle(
            runtime_settings=_runtime_settings_with_persistence(
                runtime_target=SimpleNamespace(account_selector=("SYNTHETIC_ACCOUNT",))
            ),
            credentials=FirstradeCredentials(username="user", password="pass"),
            client_factory=client_factory,
            env_reader=lambda _name, default=None: default,
            send_cycle_notification=False,
        )

    client = observed["client"]
    assert client.connect_calls == 1
    assert client.account_numbers_calls == 1
    assert client.select_account_calls == (
        ["SYNTHETIC_ACCOUNT"]
        if accounts.count("SYNTHETIC_ACCOUNT") == 1
        else []
    )
    assert client.balance_calls == []
    assert client.position_calls == []
    assert client.orders == []
    assert strategy_calls == []
    assert "SYNTHETIC" not in str(caught.value)


def test_runtime_target_selects_exact_account_before_strategy_and_snapshot(monkeypatch):
    observed = {}
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FakeStrategyRuntime(),
    )

    def client_factory(*args, **kwargs):
        client = FakeFirstradeClient(*args, **kwargs)
        client.accounts = ["SYNTHETIC_ACCOUNT"]
        observed["client"] = client
        return client

    result = run_strategy_cycle(
        runtime_settings=_runtime_settings_with_persistence(
            runtime_target=SimpleNamespace(account_selector=("SYNTHETIC_ACCOUNT",))
        ),
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=client_factory,
        env_reader=lambda _name, default=None: default,
        send_cycle_notification=False,
    )

    client = observed["client"]
    assert result["ok"] is True
    assert result["account"] == "SYNTHETIC_ACCOUNT"
    assert client.select_account_calls == ["SYNTHETIC_ACCOUNT"]
    assert client.balance_calls == ["SYNTHETIC_ACCOUNT"]
    assert client.position_calls == ["SYNTHETIC_ACCOUNT"]
    assert len(client.orders) == 1


@pytest.mark.parametrize(
    ("selectors", "configured_account"),
    [
        (None, None),
        (("SYNTHETIC_ACCOUNT_A", "SYNTHETIC_ACCOUNT_B"), None),
        (("SYNTHETIC_ACCOUNT",), "SYNTHETIC_OTHER_ACCOUNT"),
    ],
)
def test_unsupported_strategy_returns_before_runtime_account_validation(
    selectors, configured_account, monkeypatch
):
    client_factory_calls = []
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.dca_execution_unsupported_reason",
        lambda _profile: "Synthetic unsupported strategy",
    )
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: pytest.fail("strategy must not load"),
    )

    def client_factory(*args, **kwargs):
        client_factory_calls.append((args, kwargs))
        return FakeFirstradeClient(*args, **kwargs)

    def env_reader(name, default=None):
        if name == "FIRSTRADE_ACCOUNT":
            return configured_account or default
        return default

    result = run_strategy_cycle(
        runtime_settings=_runtime_settings_with_persistence(
            runtime_target=SimpleNamespace(account_selector=selectors)
        ),
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=client_factory,
        env_reader=env_reader,
        send_cycle_notification=False,
    )

    assert result["ok"] is True
    assert result["status"] == "skipped"
    assert result["strategy_run_stage"] == "NO_ACTION"
    assert result["submitted_orders"] == []
    assert client_factory_calls == []


def test_run_strategy_cycle_persists_broker_rejection_as_retryable_block(monkeypatch, tmp_path):
    class IbitRuntime(FakeStrategyRuntime):
        profile = "ibit_smart_dca"
        display_name = "IBIT Smart DCA"
        managed_symbols = ("IBIT",)

        def evaluate(self, **inputs):
            assert "portfolio_snapshot" in inputs
            return SimpleNamespace(
                decision=StrategyDecision(
                    positions=(
                        PositionTarget(symbol="IBIT", target_value=50.0, role="risk"),
                    ),
                    diagnostics={"execution_annotations": {"trade_threshold_value": 1.0}},
                ),
                metadata={"strategy_profile": self.profile},
            )

    class RejectedOrderClient(FakeFirstradeClient):
        def place_stock_order(self, request, dry_run=True, explicit_live_ack=False):
            self.orders.append((request, dry_run, explicit_live_ack))
            return {
                "statusCode": 400,
                "error": "Bad Request",
                "message": (
                    "Fractional Shares Trading Disclosure must be accepted before placing order."
                ),
                "refCode": 1219,
            }

    store = FakeStateStore()
    messages = []
    fixed_now = datetime(2026, 7, 27, 19, 45, tzinfo=timezone.utc)
    halt_path = tmp_path / "central_halt.json"
    halt_path.write_text(
        json.dumps(
            {
                "schema": "qsl.central_halt.v1",
                "halted": False,
                "reason": "synthetic-clear",
                "updated_at": fixed_now.isoformat().replace("+00:00", "Z"),
            }
        ),
        encoding="utf-8",
    )
    nav_path = tmp_path / "unified_nav.json"
    nav_path.write_text(
        json.dumps(
            {
                "schema_version": "qsl.unified_nav.v1",
                "as_of": fixed_now.isoformat().replace("+00:00", "Z"),
                "unified_investable_nav_usd": 1000.0,
                "bucket_e_value_usd": 0.0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: IbitRuntime(),
    )
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.notional_buy_execution_enabled",
        lambda _profile: True,
    )
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service._utcnow",
        lambda: fixed_now,
    )

    result = run_strategy_cycle(
        runtime_settings=_runtime_settings_with_persistence(
            strategy_profile="ibit_smart_dca",
            strategy_display_name="IBIT Smart DCA",
            notify_lang="zh",
            dry_run_only=False,
            live_trading_enabled=True,
            live_order_ack=True,
            max_order_notional_usd=None,
            persist_strategy_runs=True,
        ),
        bucket_e_settings=BucketERuntimeSettings(
            central_halt_uri=str(halt_path),
            unified_nav_snapshot_uri=str(nav_path),
        ),
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=RejectedOrderClient,
        state_store=store,
        notification_sender=messages.append,
        env_reader=lambda _name, default=None: default,
    )

    latest_payload = store.writes[-2][1]
    assert result["ok"] is False
    assert result["action_done"] is False
    assert result["strategy_run_stage"] == "EXECUTION_BLOCKED"
    assert result["submitted_orders"] == []
    assert result["skipped_orders"][0]["reason"] == "fractional_trading_disclosure_required"
    assert latest_payload["stage"] == "EXECUTION_BLOCKED"
    assert "请先在 Firstrade 接受零碎股交易披露" in messages[0]
    assert "已提交" not in messages[0]


def test_render_cycle_summary_formats_notional_market_buy_as_usd():
    message = render_cycle_summary(
        {
            "account": "****1234",
            "strategy_profile": "ibit_smart_dca",
            "strategy_display_name": "IBIT Smart DCA",
            "dry_run_only": False,
            "portfolio": {
                "total_equity": 150.0,
                "liquid_cash": 80.0,
                "market_values": {"IBIT": 70.0},
                "quantities": {"IBIT": 2.0},
            },
            "allocation": {"targets": {"IBIT": 150.0}},
            "execution": {"reserved_cash": 0.0, "investable_cash": 80.0},
            "submitted_orders": [
                {
                    "symbol": "IBIT",
                    "side": "buy",
                    "quantity": 0.0,
                    "notional_usd": 80.0,
                    "order_type": "market",
                    "status": "submitted",
                    "broker_order_id": "OID-123",
                    "raw_payload": {},
                }
            ],
            "skipped_orders": [],
            "execution_notes": [],
        },
        lang="zh",
    )

    assert "📈 已提交市价买入 IBIT: $80.00" in message
    assert "80股" not in message
    assert "限价单可能未成交或取消" not in message


def test_run_strategy_cycle_translates_weight_targets_when_balance_total_missing(monkeypatch):
    class CashOnlyClient(FakeFirstradeClient):
        def get_balances(self, _account):
            return {"cash_balance": "$1000.00", "buying_power": "$1000.00"}

    class WeightTargetRuntime(FakeStrategyRuntime):
        profile = "russell_top50_leader_rotation"
        display_name = "Russell Top50 Leader Rotation"

        def evaluate(self, **inputs):
            assert "portfolio_snapshot" in inputs
            return SimpleNamespace(
                decision=StrategyDecision(
                    positions=(
                        PositionTarget(symbol="AAA", target_weight=0.5, role="risk"),
                    ),
                    diagnostics={},
                ),
                metadata={"strategy_profile": self.profile},
            )

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: WeightTargetRuntime(),
    )

    result = run_strategy_cycle(
        runtime_settings=_runtime_settings_with_persistence(
            strategy_profile="russell_top50_leader_rotation",
            strategy_display_name="Russell Top50 Leader Rotation",
        ),
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=CashOnlyClient,
        env_reader=lambda _name, default=None: default,
    )

    assert result["ok"] is True
    assert result["portfolio"]["total_equity"] == 1000.0
    assert result["allocation"]["targets"]["AAA"] == 500.0
    assert result["submitted_orders"][0]["symbol"] == "AAA"


def test_run_strategy_cycle_no_executes_weight_targets_when_total_equity_zero(monkeypatch):
    messages = []

    class ZeroEquityClient(FakeFirstradeClient):
        def get_balances(self, _account):
            return {"total_value": "$0.00", "cash_balance": "$0.00", "buying_power": "$0.00"}

    class WeightTargetRuntime(FakeStrategyRuntime):
        profile = "russell_top50_leader_rotation"
        display_name = "Russell Top50 Leader Rotation"

        def evaluate(self, **inputs):
            assert "portfolio_snapshot" in inputs
            return SimpleNamespace(
                decision=StrategyDecision(
                    positions=(
                        PositionTarget(symbol="AAA", target_weight=0.5, role="risk"),
                    ),
                    diagnostics={},
                ),
                metadata={"strategy_profile": self.profile},
            )

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: WeightTargetRuntime(),
    )

    result = run_strategy_cycle(
        runtime_settings=_runtime_settings_with_persistence(
            strategy_profile="russell_top50_leader_rotation",
            strategy_display_name="Russell Top50 Leader Rotation",
        ),
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=ZeroEquityClient,
        notification_sender=messages.append,
        env_reader=lambda _name, default=None: default,
    )

    assert result["ok"] is True
    assert result["portfolio"]["total_equity"] == 0.0
    assert result["allocation"]["targets"]["AAA"] == 0.0
    assert result["submitted_orders"] == []
    assert result["skipped_orders"] == [
        {"symbol": "AAA", "reason": "below_trade_threshold", "delta_value": 0.0}
    ]
    assert result["notification_sent"] is False
    assert result["notification_suppressed"] is True
    assert messages == []


def test_run_strategy_cycle_loads_strategy_plugin_report_and_sends_email(
    monkeypatch,
    tmp_path,
):
    signal_path = tmp_path / "latest_signal.json"
    signal_path.write_text(
        json.dumps(
            {
                "strategy": "tqqq_growth_income",
                "plugin": "crisis_response_shadow",
                "mode": "shadow",
                "configured_mode": "shadow",
                "effective_mode": "shadow",
                "schema_version": "crisis_response_shadow.v1",
                "as_of": "2026-05-24",
                "canonical_route": "true_crisis",
                "suggested_action": "defend",
                "would_trade_if_enabled": True,
                "execution_controls": {},
            }
        ),
        encoding="utf-8",
    )
    mount_config = json.dumps(
        {
            "strategy_plugins": [
                {
                    "strategy": "tqqq_growth_income",
                    "plugin": "crisis_response_shadow",
                    "signal_path": str(signal_path),
                }
            ]
        }
    )
    settings = _runtime_settings_with_persistence(
        strategy_plugin_mounts_json=mount_config,
        strategy_plugin_alert_email_recipients=("voice@example.com",),
        strategy_plugin_alert_email_sender_email="bot@example.com",
        strategy_plugin_alert_email_sender_password="app-password",
    )
    messages = []
    observed_alerts = []

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FakeStrategyRuntime(),
    )

    def fake_dispatch(signals, **kwargs):
        observed_alerts.append((tuple(signals), kwargs))
        return SimpleNamespace(
            to_report_fields=lambda: {
                "strategy_plugin_alert_attempted_count": 2,
                "strategy_plugin_alert_sent_count": 2,
                "strategy_plugin_alert_skipped_count": 0,
                "strategy_plugin_alert_failed_count": 0,
                "strategy_plugin_alert_email_attempted_count": 1,
                "strategy_plugin_alert_email_sent_count": 1,
                "strategy_plugin_alert_email_skipped_count": 0,
                "strategy_plugin_alert_email_failed_count": 0,
                "strategy_plugin_alert_email_deliveries": [
                    {"subject": "Crisis plugin alert", "status": "sent"}
                ],
                "strategy_plugin_alert_sms_attempted_count": 1,
                "strategy_plugin_alert_sms_sent_count": 1,
                "strategy_plugin_alert_sms_skipped_count": 0,
                "strategy_plugin_alert_sms_failed_count": 0,
                "strategy_plugin_alert_sms_deliveries": [
                    {"subject": "Crisis plugin alert", "status": "sent"}
                ],
            },
        )

    monkeypatch.setattr("firstrade_platform.application.rebalance_service.dispatch_strategy_plugin_alerts", fake_dispatch)

    result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=FakeFirstradeClient,
        notification_sender=messages.append,
        env_reader=lambda _name, default=None: default,
    )

    assert result["strategy_plugins"][0]["canonical_route"] == "true_crisis"
    assert result["strategy_plugin_alert_email_sent_count"] == 1
    assert result["strategy_plugin_alert_sms_sent_count"] == 1
    assert "strategy_plugin_lines" not in result
    assert len(observed_alerts) == 1
    assert observed_alerts[0][0][0].canonical_route == "true_crisis"
    assert "firstrade" in observed_alerts[0][1]["context_label"]
    assert observed_alerts[0][1]["notification_settings"] is settings
    assert observed_alerts[0][1]["state_settings"] is not None
    assert result["strategy_plugin_alert_email_deliveries"][0]["status"] == "sent"
    assert result["strategy_plugin_alert_sms_deliveries"][0]["status"] == "sent"
    assert result["notification_sent"] is False
    assert result["notification_suppressed"] is True
    assert messages == []


def test_run_strategy_cycle_strategy_plugin_load_error_is_non_blocking(monkeypatch):
    settings = _runtime_settings_with_persistence(strategy_plugin_mounts_json="{bad-json")

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FakeStrategyRuntime(),
    )

    result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=FakeFirstradeClient,
        env_reader=lambda _name, default=None: default,
    )

    assert result["ok"] is True
    assert result["action_done"] is True
    assert result["strategy_plugin_error"].startswith("JSONDecodeError:")
    assert result["strategy_plugin_error_lines"] == (
        "⚠️ Plugin signal failed to load: invalid plugin mount JSON; this run falls back to built-in strategy rules",
        "🧩 Plugin impact this run: no usable plugin signal loaded",
    )
    assert result["strategy_plugin_alert_email_sent_count"] == 0
    assert result["strategy_plugin_alert_sms_sent_count"] == 0


def test_run_strategy_cycle_dry_run_preserves_live_strategy_run_state(monkeypatch):
    store = FakeStateStore()
    key = "strategy-runs/____5678/tqqq_growth_income/2026_05/latest.json"
    existing_state = {
        "stage": "SUBMITTED",
        "as_of": "2026-05-01T01:02:03+00:00",
        "dry_run_only": False,
    }
    store.payloads[key] = dict(existing_state)

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FakeStrategyRuntime(),
    )
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service._utcnow",
        lambda: datetime(2026, 5, 15, tzinfo=timezone.utc),
    )

    result = run_strategy_cycle(
        runtime_settings=_runtime_settings_with_persistence(persist_strategy_runs=True),
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=FakeFirstradeClient,
        state_store=store,
        env_reader=lambda _name, default=None: default,
    )

    assert store.payloads[key] == existing_state
    dry_run_key = "strategy-runs/dry-run/____5678/tqqq_growth_income/2026_05/latest.json"
    dry_run_state = store.payloads[dry_run_key]
    assert dry_run_state["stage"] == "DRY_RUN_COMPLETED"
    assert dry_run_state["dry_run_only"] is True
    assert dry_run_state["submitted_orders"][0]["symbol"] == "AAA"
    assert dry_run_state["plan"]["allocation"]["targets"]["AAA"] == 50.0
    assert result["strategy_run_persisted"] is True
    assert result["strategy_run_period"] == "2026-05"
    assert result["strategy_run_stage"] == "DRY_RUN_COMPLETED"
    assert result["submitted_orders"][0]["symbol"] == "AAA"


def test_run_strategy_cycle_skips_duplicate_live_monthly_run(monkeypatch):
    store = FakeStateStore()
    settings = _runtime_settings_with_persistence(
        dry_run_only=False,
        live_trading_enabled=True,
        live_order_ack=True,
        persist_strategy_runs=True,
    )
    key = "strategy-runs/____5678/tqqq_growth_income/2026_05/latest.json"
    store.payloads[key] = {
        "stage": "SUBMITTED",
        "as_of": "2026-05-01T01:02:03+00:00",
        "dry_run_only": False,
    }
    observed = {}

    def fake_client_factory(*args, **kwargs):
        client = FakeFirstradeClient(*args, **kwargs)
        observed["client"] = client
        return client

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FakeStrategyRuntime(),
    )
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service._utcnow",
        lambda: datetime(2026, 5, 15, tzinfo=timezone.utc),
    )

    result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=fake_client_factory,
        state_store=store,
        env_reader=lambda _name, default=None: default,
    )

    assert result["idempotency_skipped"] is True
    assert result["action_done"] is False
    assert result["strategy_run_stage"] == "SUBMITTED"
    assert result["strategy_run_persisted"] is True
    assert observed["client"].orders == []
    latest_payloads = _latest_strategy_run_payloads(store)
    assert len(latest_payloads) == 1
    assert latest_payloads[0]["stage"] == "SUBMITTED"
    assert latest_payloads[0]["idempotency_skipped"] is True
    assert latest_payloads[0]["existing_strategy_run_stage"] == "SUBMITTED"
    assert latest_payloads[0]["skipped_orders"] == [
        {"reason": "duplicate_live_strategy_run", "run_period": "2026-05"}
    ]
    assert len(store.writes) == 2


def test_run_strategy_cycle_skips_duplicate_live_monthly_no_action(monkeypatch):
    store = FakeStateStore()
    settings = _runtime_settings_with_persistence(
        dry_run_only=False,
        live_trading_enabled=True,
        live_order_ack=True,
        persist_strategy_runs=True,
    )
    key = "strategy-runs/____5678/tqqq_growth_income/2026_05/latest.json"
    store.payloads[key] = {
        "stage": "NO_ACTION",
        "as_of": "2026-05-01T01:02:03+00:00",
        "dry_run_only": False,
    }
    observed = {}

    def fake_client_factory(*args, **kwargs):
        client = FakeFirstradeClient(*args, **kwargs)
        observed["client"] = client
        return client

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FakeStrategyRuntime(),
    )
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service._utcnow",
        lambda: datetime(2026, 5, 15, tzinfo=timezone.utc),
    )

    result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=fake_client_factory,
        state_store=store,
        env_reader=lambda _name, default=None: default,
    )

    assert result["idempotency_skipped"] is True
    assert result["existing_strategy_run_stage"] == "NO_ACTION"
    assert result["action_done"] is False
    assert result["strategy_run_stage"] == "NO_ACTION"
    assert result["strategy_run_persisted"] is True
    assert observed["client"].orders == []
    latest_payloads = _latest_strategy_run_payloads(store)
    assert len(latest_payloads) == 1
    assert latest_payloads[0]["stage"] == "NO_ACTION"
    assert latest_payloads[0]["idempotency_skipped"] is True
    assert latest_payloads[0]["existing_strategy_run_stage"] == "NO_ACTION"
    assert latest_payloads[0]["skipped_orders"] == [
        {"reason": "duplicate_live_strategy_run", "run_period": "2026-05"}
    ]
    assert len(store.writes) == 2


def test_run_strategy_cycle_persists_live_execution_blocked_without_terminal_stage(monkeypatch):
    store = FakeStateStore()
    settings = _runtime_settings_with_persistence(
        dry_run_only=False,
        live_trading_enabled=True,
        live_order_ack=True,
        persist_strategy_runs=True,
        max_order_notional_usd=1.0,
    )

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FakeStrategyRuntime(),
    )

    result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=FakeFirstradeClient,
        state_store=store,
        env_reader=lambda _name, default=None: default,
    )

    latest_payload = store.writes[-2][1]
    assert result["action_done"] is False
    assert result["ok"] is False
    assert result["execution_blocked"] is True
    assert result["execution_block_retryable"] is True
    assert result["strategy_run_stage"] == "EXECUTION_BLOCKED"
    assert latest_payload["stage"] == "EXECUTION_BLOCKED"


def test_run_strategy_cycle_retries_live_funding_block_after_cash_arrives(monkeypatch):
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service._utcnow",
        lambda: datetime(2026, 5, 15, 14, 0, tzinfo=timezone.utc),
    )
    store = FakeStateStore()
    settings = _runtime_settings_with_persistence(
        dry_run_only=False,
        live_trading_enabled=True,
        live_order_ack=True,
        persist_strategy_runs=True,
        max_order_notional_usd=None,
    )

    available_cash = {"value": "50.00"}
    observed_clients = []
    messages = []

    class FundingBlockedClient(FakeFirstradeClient):
        def get_balances(self, _account):
            return {
                "total_value": "150.00",
                "cash": available_cash["value"],
                "buying_power": available_cash["value"],
            }

        def get_quote(self, _account, symbol):
            return {"symbol": symbol, "last": "100.00", "bid": "99.90", "ask": "100.10"}

    class FundingBlockedRuntime(FakeStrategyRuntime):
        def evaluate(self, **inputs):
            assert "portfolio_snapshot" in inputs
            return SimpleNamespace(
                decision=StrategyDecision(
                    positions=(
                        PositionTarget(symbol="AAA", target_value=150.0, role="risk"),
                    ),
                    diagnostics={"execution_annotations": {"trade_threshold_value": 1.0}},
                ),
                metadata={"strategy_profile": self.profile},
            )

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: FundingBlockedRuntime(),
    )

    def funding_blocked_client_factory(*args, **kwargs):
        client = FundingBlockedClient(*args, **kwargs)
        observed_clients.append(client)
        return client

    result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=funding_blocked_client_factory,
        state_store=store,
        notification_sender=messages.append,
        env_reader=lambda _name, default=None: default,
    )

    latest_payload = store.writes[-2][1]
    assert result["action_done"] is False
    assert result["ok"] is True
    assert "error" not in result
    assert result["execution_blocked"] is True
    assert result["execution_block_retryable"] is True
    assert result["funding_blocked"] is True
    assert result["strategy_run_stage"] == "FUNDING_BLOCKED"
    assert result["skipped_orders"][0]["reason"] == "insufficient_cash_for_whole_share"
    assert latest_payload["stage"] == "FUNDING_BLOCKED"
    assert not [key for key in store.payloads if key.startswith("strategy-runs/claims/")]
    assert observed_clients[0].orders == []
    assert result["notification_sent"] is True
    assert len(messages) == 1

    write_count = len(store.writes)
    repeated_funding_result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=funding_blocked_client_factory,
        state_store=store,
        notification_sender=messages.append,
        env_reader=lambda _name, default=None: default,
    )

    assert repeated_funding_result["funding_blocked"] is True
    assert repeated_funding_result["notification_suppressed_reason"] == "repeat_funding_blocked"
    assert repeated_funding_result["notification_sent"] is False
    assert len(messages) == 1

    available_cash["value"] = "150.00"
    second_result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=funding_blocked_client_factory,
        state_store=store,
        notification_sender=messages.append,
        env_reader=lambda _name, default=None: default,
    )

    assert second_result.get("idempotency_skipped") is not True
    assert second_result["broker_submission_done"] is True
    assert second_result["strategy_run_stage"] == "PENDING_RECONCILIATION"
    assert second_result["strategy_run_persisted"] is True
    assert len(store.writes) == write_count + 8
    assert second_result["submitted_orders"][0]["symbol"] == "AAA"
    assert observed_clients[2].orders[0][1] is False
    claim_keys = [key for key in store.payloads if key.startswith("strategy-runs/claims/")]
    assert len(claim_keys) == 1
    latest_payloads = _latest_strategy_run_payloads(store)
    assert latest_payloads[-1]["stage"] == "PENDING_RECONCILIATION"
    assert len(messages) == 2

    write_count_after_submission = len(store.writes)
    after_submission_result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=funding_blocked_client_factory,
        state_store=store,
        notification_sender=messages.append,
        env_reader=lambda _name, default=None: default,
    )

    assert after_submission_result["idempotency_skipped"] is True
    assert after_submission_result["submission_claim_blocks_repeat"] is True
    assert after_submission_result["strategy_run_stage"] == "PENDING_RECONCILIATION"
    assert observed_clients[3].orders == []
    assert len(store.writes) == write_count_after_submission


def test_run_strategy_cycle_persists_live_partial_submission_as_non_terminal(monkeypatch):
    store = FakeStateStore()
    store.payloads["strategy-runs/____5678/tqqq_growth_income/2026_05/latest.json"] = {
        "stage": "FUNDING_BLOCKED", "as_of": "2026-05-01T01:02:03+00:00",
        "dry_run_only": False,
    }
    messages = []
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service._utcnow",
        lambda: datetime(2026, 5, 15, 14, 0, tzinfo=timezone.utc),
    )
    settings = _runtime_settings_with_persistence(
        dry_run_only=False,
        live_trading_enabled=True,
        live_order_ack=True,
        persist_strategy_runs=True,
        # A configured cap classifies a zero share as buy_quantity_zero.
        # No cap reaches the actual insufficient-cash funding branch instead.
        max_order_notional_usd=None,
    )

    class PartialRuntime(FakeStrategyRuntime):
        managed_symbols = ("AAA", "BBB")

        def evaluate(self, **inputs):
            assert "portfolio_snapshot" in inputs
            return SimpleNamespace(
                decision=StrategyDecision(
                    positions=(
                        PositionTarget(symbol="AAA", target_value=50.0, role="risk"),
                        PositionTarget(symbol="BBB", target_value=150.0, role="risk"),
                    ),
                    diagnostics={"execution_annotations": {"trade_threshold_value": 1.0}},
                ),
                metadata={"strategy_profile": self.profile},
            )

    class PartialClient(FakeFirstradeClient):
        def get_balances(self, _account):
            return {"total_value": "100.00", "cash": "60.00", "buying_power": "60.00"}

        def get_quote(self, _account, symbol):
            prices = {"AAA": "10.00", "BBB": "100.00"}
            return {"symbol": symbol, "last": prices[symbol], "bid": "9.90", "ask": "10.10"}

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: PartialRuntime(),
    )

    result = run_strategy_cycle(
        runtime_settings=settings,
        credentials=FirstradeCredentials(username="user", password="pass"),
        client_factory=PartialClient,
        state_store=store,
        notification_sender=messages.append,
        env_reader=lambda _name, default=None: default,
    )

    latest_payload = store.writes[-2][1]
    assert result["action_done"] is False
    assert result["broker_submission_done"] is True
    assert result["execution_status"] == "pending_reconciliation"
    assert result["orders_pending_count"] == 1
    assert result["ok"] is False
    assert result["execution_blocked"] is True
    assert result["strategy_run_stage"] == "PENDING_RECONCILIATION"
    assert latest_payload["stage"] == "PENDING_RECONCILIATION"
    assert latest_payload["broker_submission_done"] is True
    assert len(result["submitted_orders"]) == result["orders_pending_count"] == 1
    assert result["funding_blocked"] is True
    assert [item["reason"] for item in result["execution_blocking_skips"]] == [
        "insufficient_cash_for_whole_share"
    ]
    assert result["notification_suppressed_by_policy"] is True
    assert result["notification_suppressed_reason"] == "repeat_funding_blocked"
    assert result["notification_sent"] is True
    assert len(messages) == 1


def test_render_cycle_summary_formats_skipped_orders_in_unified_chinese_template():
    message = render_cycle_summary(
        {
            "account": "****1234",
            "strategy_profile": "tqqq_growth_income",
            "strategy_display_name": "TQQQ 增长收益",
            "dry_run_only": False,
            "portfolio": {
                "total_equity": 98.65,
                "liquid_cash": 98.65,
                "portfolio_rows": (("TQQQ", "QQQ"), ("BOXX",)),
                "market_values": {"TQQQ": 0.0, "QQQ": 0.0, "BOXX": 0.0},
                "quantities": {"TQQQ": 0, "QQQ": 0, "BOXX": 0},
            },
            "allocation": {"targets": {"TQQQ": 44.39, "QQQ": 44.39, "BOXX": 7.89}},
            "execution": {
                "reserved_cash": 1.97,
                "investable_cash": 96.68,
                "signal_display": "entry",
                "signal_date": "2026-05-20",
                "effective_date": "2026-05-21",
                "execution_timing_contract": "next_trading_day",
            },
            "submitted_orders": [],
            "skipped_orders": [
                {"symbol": "TQQQ", "reason": "buy_quantity_zero"},
                {"symbol": "QQQ", "reason": "buy_quantity_zero"},
                {"symbol": "BOXX", "reason": "below_trade_threshold"},
            ],
        },
        lang="zh",
    )

    assert "🔔 【调仓指令】" in message
    assert "🆔 账户: ******34" in message
    assert "📌 策略账户概览" in message
    assert "⏱ 执行时点:" not in message
    assert "🎯 信号:" not in message
    assert "调仓变化: BOXX +7.89 USD, QQQ +44.39 USD, TQQQ +44.39 USD" in message
    assert "🧾 执行明细" in message
    assert "未下单: 原因=TQQQ,QQQ（整数股不足 1 股，无需下单）, BOXX（低于调仓阈值）" in message
    assert "profile:" not in message
    assert "targets:" not in message


def test_render_cycle_summary_localizes_strategy_signal_codes():
    message = render_cycle_summary(
        {
            "account": "****1234",
            "strategy_profile": "soxl_soxx_trend_income",
            "strategy_display_name": "SOXL/SOXX 半导体趋势收益",
            "dry_run_only": True,
            "portfolio": {
                "total_equity": 0.0,
                "liquid_cash": 0.0,
                "portfolio_rows": (("SOXL", "SOXX", "BOXX"), ("QQQI", "SPYI")),
                "market_values": {"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0, "QQQI": 0.0, "SPYI": 0.0},
                "quantities": {"SOXL": 0, "SOXX": 0, "BOXX": 0, "QQQI": 0, "SPYI": 0},
            },
            "allocation": {"targets": {"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0, "QQQI": 0.0, "SPYI": 0.0}},
            "execution": {
                "reserved_cash": 0.0,
                "investable_cash": 0.0,
                "dashboard_text": "\n".join(
                    (
                        "📌 策略账户概览",
                        "💼 策略持仓",
                        "  - SOXL: $0.00 / 0股",
                        "🎯 信号: signal_blend_gate_risk_on: soxl_ratio=70.0%, soxx_ratio=20.0%, trend_symbol=SOXX, window=140",
                    )
                ),
                "status_display": "market_status_blend_gate_risk_on: asset=SOXX+SOXL",
                "signal_display": "signal_blend_gate_risk_on: soxl_ratio=70.0%, soxx_ratio=20.0%, trend_symbol=SOXX, window=140 | small_account_warning_note: min_recommended_equity=$1,000, portfolio_equity=$0, reason=integer-share minimum position sizing may prevent backtest replication",
                "signal_date": "2026-05-23",
                "effective_date": "2026-05-25",
                "execution_timing_contract": "next_trading_day",
            },
            "submitted_orders": [],
            "skipped_orders": [],
        },
        lang="zh",
    )

    assert "📊 市场状态:" not in message
    assert "🎯 信号:" not in message
    assert "小账户提示" not in message
    assert "signal_blend_gate_risk_on" not in message
    assert "soxl_ratio" not in message
    assert "small_account_warning_note" not in message


def test_render_cycle_summary_includes_small_account_cash_note_zh():
    message = render_cycle_summary(
        {
            "account": "****1234",
            "strategy_profile": "soxl_soxx_trend_income",
            "strategy_display_name": "SOXL/SOXX 半导体趋势收益",
            "dry_run_only": False,
            "portfolio": {
                "total_equity": 1294.0,
                "liquid_cash": 1294.0,
                "portfolio_rows": (("SOXL", "SOXX"), ("BOXX",)),
                "market_values": {"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0},
                "quantities": {"SOXL": 0, "SOXX": 0, "BOXX": 0},
            },
            "allocation": {"targets": {"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0}},
            "execution": {
                "reserved_cash": 38.82,
                "investable_cash": 1255.18,
                "signal_date": "2026-05-26",
                "effective_date": "2026-05-27",
                "execution_timing_contract": "next_trading_day",
            },
            "submitted_orders": [],
            "skipped_orders": [],
            "execution_notes": [
                {
                    "symbol": "SOXX",
                    "target_value": 194.10,
                    "price": 525.0,
                    "cash_symbols": ("BOXX",),
                },
                {
                    "kind": "small_account_allocation_drift",
                    "symbol": "SOXX",
                    "target_weight": 0.15,
                    "projected_weight": 0.0,
                    "drift_weight": -0.15,
                },
            ],
        },
        lang="zh",
    )

    assert "ℹ️ [买入说明] SOXX.US 目标金额 $194.10 低于 1 股价格 $525.00" in message
    assert "小账户本轮保留现金，不回补 BOXX.US" in message
    assert "📏 整数股偏离：若本轮订单全部成交，SOXX.US 预计 0.0% vs 目标 15.0%（-15.0pp）" in message


def test_render_cycle_summary_includes_small_account_bootstrap_note_zh():
    message = render_cycle_summary(
        {
            "account": "****1234",
            "strategy_profile": "soxl_soxx_trend_income",
            "strategy_display_name": "SOXL/SOXX 半导体趋势收益",
            "dry_run_only": False,
            "portfolio": {
                "total_equity": 623.39,
                "liquid_cash": 623.39,
                "portfolio_rows": (("SOXL", "SOXX"), ("BOXX",)),
                "market_values": {"SOXL": 0.0, "SOXX": 0.0, "BOXX": 0.0},
                "quantities": {"SOXL": 0, "SOXX": 0, "BOXX": 0},
            },
            "allocation": {
                "targets": {"SOXL": 233.18, "SOXX": 0.0, "BOXX": 0.0},
                "small_account_whole_share_bootstrap_symbols": ("SOXL",),
            },
            "execution": {
                "reserved_cash": 150.0,
                "investable_cash": 473.39,
                "signal_date": "2026-06-23",
                "effective_date": "2026-06-24",
                "execution_timing_contract": "next_trading_day",
            },
            "submitted_orders": [],
            "skipped_orders": [],
        },
        lang="zh",
    )

    assert "ℹ️ [买入说明] SOXL.US 目标金额接近 1 股" in message
    assert "小账户整数股兼容，本轮允许按 1 股下单" in message


def test_render_cycle_summary_formats_skipped_orders_in_unified_english_template():
    message = render_cycle_summary(
        {
            "account": "****1234",
            "strategy_profile": "tqqq_growth_income",
            "strategy_display_name": "TQQQ Growth Income",
            "dry_run_only": False,
            "portfolio": {
                "total_equity": 98.65,
                "liquid_cash": 98.65,
                "portfolio_rows": (("TQQQ", "QQQ"), ("BOXX",)),
                "market_values": {"TQQQ": 0.0, "QQQ": 0.0, "BOXX": 0.0},
                "quantities": {"TQQQ": 0, "QQQ": 0, "BOXX": 0},
            },
            "allocation": {"targets": {"TQQQ": 44.39, "QQQ": 44.39, "BOXX": 7.89}},
            "execution": {
                "reserved_cash": 1.97,
                "investable_cash": 96.68,
                "signal_display": "entry",
                "signal_date": "2026-05-20",
                "effective_date": "2026-05-21",
                "execution_timing_contract": "next_trading_day",
            },
            "submitted_orders": [],
            "skipped_orders": [
                {"symbol": "TQQQ", "reason": "buy_quantity_zero"},
                {"symbol": "QQQ", "reason": "buy_quantity_zero"},
                {"symbol": "BOXX", "reason": "below_trade_threshold"},
            ],
        },
        lang="en",
    )

    assert "🔔 【Rebalance Instruction】" in message
    assert "🆔 Account: ******34" in message
    assert "📌 Strategy Account" in message
    assert "⏱ Timing:" not in message
    assert "🎯 Signal:" not in message
    assert "Target changes: BOXX +7.89 USD, QQQ +44.39 USD, TQQQ +44.39 USD" in message
    assert "🧾 Execution details" in message
    assert (
        "No order submitted: reason=TQQQ,QQQ (whole-share quantity rounds to 0; no order needed), "
        "BOXX (below trade threshold)"
    ) in message
    assert "账户" not in message
    assert "信号" not in message
    assert "profile:" not in message
    assert "targets:" not in message


def test_render_cycle_summary_shows_funding_blocked_banner():
    message = render_cycle_summary(
        {
            "account": "****1234",
            "strategy_profile": "russell_top50_leader_rotation",
            "strategy_display_name": "Russell Top50 Leader Rotation",
            "dry_run_only": False,
            "execution_blocked": True,
            "execution_block_retryable": True,
            "funding_blocked": True,
            "execution_blocking_skips": [
                {"symbol": "NVDA", "reason": "insufficient_cash_for_whole_share"}
            ],
            "portfolio": {
                "total_equity": 50.0,
                "liquid_cash": 50.0,
                "portfolio_rows": (("NVDA",),),
                "market_values": {"NVDA": 0.0},
                "quantities": {"NVDA": 0},
            },
            "allocation": {"targets": {"NVDA": 500.0}},
            "execution": {},
            "submitted_orders": [],
            "skipped_orders": [
                {"symbol": "NVDA", "reason": "insufficient_cash_for_whole_share"}
            ],
        },
        lang="zh",
    )

    assert "⚠️ 资金不足，已提醒；资金到账后将在窗口内自动重试: NVDA（现金不足以买入一整股）" in message


def test_render_cycle_summary_shows_retryable_execution_blocked_banner():
    message = render_cycle_summary(
        {
            "account": "****1234",
            "strategy_profile": "russell_top50_leader_rotation",
            "strategy_display_name": "Russell Top50 Leader Rotation",
            "dry_run_only": False,
            "execution_blocked": True,
            "execution_block_retryable": True,
            "execution_blocking_skips": [
                {"symbol": "NVDA", "reason": "quote_unavailable"}
            ],
            "portfolio": {
                "total_equity": 500.0,
                "liquid_cash": 500.0,
                "portfolio_rows": (("NVDA",),),
                "market_values": {"NVDA": 0.0},
                "quantities": {"NVDA": 0},
            },
            "allocation": {"targets": {"NVDA": 500.0}},
            "execution": {},
            "submitted_orders": [],
            "skipped_orders": [
                {"symbol": "NVDA", "reason": "quote_unavailable"}
            ],
        },
        lang="en",
    )

    assert "⚠️ Execution blocked; retryable within window: NVDA (quote unavailable)" in message


@pytest.mark.parametrize("result", [
    {"ok": True, "dry_run_only": False, "submitted_orders": []},
    {"ok": True, "dry_run_only": True, "submitted_orders": []},
    {"ok": True, "dry_run_only": True, "submitted_orders": [{"status": "dry_run"}]},
    {"ok": True, "dry_run_only": True, "action_done": True, "submitted_orders": [{"status": "preview"}]},
])
def test_cycle_notification_quiets_only_verified_success_and_dry_run_preview(result):
    from firstrade_platform.application.rebalance_service import _should_publish_cycle_notification

    assert not _should_publish_cycle_notification(result)


@pytest.mark.parametrize("change", [
    {"ok": False},
    {"error": "synthetic_error"},
    {"execution_blocked": True},
    {"execution_blocking_skips": [{"reason": "broker_rejected"}]},
    {"execution_status": "pending_reconciliation"},
    {"execution_status": "unknown"},
    {"orders_pending_count": 1},
    {"strategy_run_persistence_error": "synthetic_error"},
    {"strategy_plugin_error": "synthetic_error"},
    {"strategy_plugin_alert_error": "synthetic_error"},
    {"strategy_plugin_alert_failed_count": 1},
    {"strategy_plugin_alert_telegram_failed_count": 1},
    {"pending_reconciliation": True},
])
def test_cycle_notification_preserves_zero_order_attention(change):
    from firstrade_platform.application.rebalance_service import _should_publish_cycle_notification

    result = {"ok": True, "dry_run_only": False, "submitted_orders": [], **change}
    before = json.loads(json.dumps(result))
    assert _should_publish_cycle_notification(result)
    assert result == before


def test_cycle_notification_preserves_real_submission_and_existing_repeat_funding_policy():
    from firstrade_platform.application.rebalance_service import _should_publish_cycle_notification

    assert _should_publish_cycle_notification({
        "ok": True, "dry_run_only": False,
        "submitted_orders": [{"status": "submitted"}],
    })
    assert _should_publish_cycle_notification({
        "ok": True, "dry_run_only": False,
        "submitted_orders": [{"status": "filled"}],
        "notification_suppressed_by_policy": True,
        "notification_suppressed_reason": "repeat_funding_blocked",
    })
    assert not _should_publish_cycle_notification({
        "ok": False, "error": "funding_blocked", "dry_run_only": False,
        "submitted_orders": [], "notification_suppressed_by_policy": True,
        "notification_suppressed_reason": "repeat_funding_blocked",
    })


@pytest.mark.parametrize("attention", [
    {"strategy_run_persistence_error": "synthetic_error"},
    {"strategy_plugin_error": "synthetic_error"},
    {"strategy_plugin_alert_error": "synthetic_error"},
    {"strategy_plugin_alert_failed_count": 1},
    {"strategy_plugin_alert_telegram_failed_count": 1},
    {"notification_error": "delivery_not_acknowledged"},
    {"pending_reconciliation": True},
    {"orders_pending_count": 1},
    {"execution_status": "pending_reconciliation"},
])
def test_repeat_funding_suppression_keeps_independent_new_attention(attention):
    from firstrade_platform.application.rebalance_service import _should_publish_cycle_notification

    result = {
        "ok": False, "error": "Strategy execution blocked; see execution_blocking_skips.",
        "execution_blocked": True, "funding_blocked": True,
        "execution_blocking_skips": [{"reason": "insufficient_cash_for_whole_share"}],
        "dry_run_only": False, "submitted_orders": [],
        "notification_suppressed_by_policy": True,
        "notification_suppressed_reason": "repeat_funding_blocked", **attention,
    }
    assert _should_publish_cycle_notification(result)


def test_unrecognized_suppression_policy_keeps_existing_authority():
    from firstrade_platform.application.rebalance_service import _should_publish_cycle_notification

    for change in (
        {"strategy_plugin_error": "synthetic_error"},
        {"submitted_orders": [{"status": "submitted"}]},
    ):
        result = {
            "ok": True, "dry_run_only": False, "submitted_orders": [],
            "notification_suppressed_by_policy": True,
            "notification_suppressed_reason": "other_existing_policy", **change,
        }
        assert not _should_publish_cycle_notification(result)


def test_native_repeat_funding_result_keeps_late_persistence_error(live_cycle, monkeypatch):
    from firstrade_platform.application.execution_service import ExecutionCycleResult
    from firstrade_platform.application.rebalance_service import _should_publish_cycle_notification, persist_strategy_run_state

    run, _client = live_cycle
    store = FakeStateStore()
    store.payloads["strategy-runs/____5678/tqqq_growth_income/2026_09/latest.json"] = {
        "stage": "FUNDING_BLOCKED", "as_of": "2026-09-01T01:02:03+00:00",
        "dry_run_only": False,
    }
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.execute_value_target_plan",
        lambda **_kwargs: ExecutionCycleResult(
            submitted_orders=(), skipped_orders=({"reason": "insufficient_cash_for_whole_share"},),
            action_done=False,
        ),
    )
    def fail_final_funding_persistence(*, store, state, storage_account, now):
        if state["stage"] == "FUNDING_BLOCKED":
            raise RuntimeError("synthetic_final_persistence_failure")
        return persist_strategy_run_state(store=store, state=state, storage_account=storage_account, now=now)
    monkeypatch.setattr("firstrade_platform.application.rebalance_service.persist_strategy_run_state", fail_final_funding_persistence)

    result = run(store=store)
    assert result["submitted_orders"] == []
    assert result["notification_suppressed_reason"] == "repeat_funding_blocked"
    assert result["strategy_run_persisted"] is False
    assert "synthetic_final_persistence_failure" in result["strategy_run_persistence_error"]
    assert _should_publish_cycle_notification(result)


def test_preexisting_submission_claim_still_blocks_after_display_redaction(live_cycle):
    from firstrade_platform.application.strategy_run_persistence import LIVE_SUBMISSION_CLAIM_BOUNDARY

    run, client = live_cycle
    key = "strategy-runs/claims/____5678/tqqq_growth_income/2026_09.json"
    claim = {"stage": "PENDING_SUBMISSION", "submission_claim_boundary": LIVE_SUBMISSION_CLAIM_BOUNDARY}
    store = FakeStateStore()
    store.payloads[key] = dict(claim)
    result = run(store=store)
    assert result["submission_claim_blocks_repeat"] is True
    assert client.orders == []
    assert store.payloads[key] == claim
    assert not store.writes


def test_run_strategy_cycle_blocks_live_ibit_on_central_halt_and_stale_nav(monkeypatch, tmp_path):
    fixed_now = datetime(2026, 7, 27, 19, 45, tzinfo=timezone.utc)
    halted_path = tmp_path / "central_halt_true.json"
    halted_path.write_text(
        json.dumps(
            {
                "schema": "qsl.central_halt.v1",
                "halted": True,
                "reason": "risk_halt",
                "updated_at": fixed_now.isoformat().replace("+00:00", "Z"),
            }
        ),
        encoding="utf-8",
    )
    clear_path = tmp_path / "central_halt_false.json"
    clear_path.write_text(
        json.dumps(
            {
                "schema": "qsl.central_halt.v1",
                "halted": False,
                "reason": "synthetic-clear",
                "updated_at": fixed_now.isoformat().replace("+00:00", "Z"),
            }
        ),
        encoding="utf-8",
    )
    fresh_nav_path = tmp_path / "fresh_unified_nav.json"
    fresh_nav_path.write_text(
        json.dumps(
            {
                "schema_version": "qsl.unified_nav.v1",
                "as_of": fixed_now.isoformat().replace("+00:00", "Z"),
                "unified_investable_nav_usd": 1000.0,
                "bucket_e_value_usd": 0.0,
            }
        ),
        encoding="utf-8",
    )
    stale_nav_path = tmp_path / "stale_unified_nav.json"
    stale_nav_path.write_text(
        json.dumps(
            {
                "schema_version": "qsl.unified_nav.v1",
                "as_of": "2026-07-18T19:45:00Z",
                "unified_investable_nav_usd": 1000.0,
                "bucket_e_value_usd": 0.0,
            }
        ),
        encoding="utf-8",
    )

    class IbitRuntime(FakeStrategyRuntime):
        profile = "ibit_smart_dca"
        display_name = "IBIT Smart DCA"
        managed_symbols = ("IBIT",)

        def evaluate(self, **_kwargs):
            return SimpleNamespace(
                decision=StrategyDecision(
                    positions=(
                        PositionTarget(symbol="IBIT", target_value=200.0, role="risk"),
                    ),
                    diagnostics={"execution_annotations": {"trade_threshold_value": 1.0}},
                ),
                metadata={"strategy_profile": self.profile},
            )

    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service.load_strategy_runtime",
        lambda *_args, **_kwargs: IbitRuntime(),
    )
    monkeypatch.setattr(
        "firstrade_platform.application.rebalance_service._utcnow",
        lambda: fixed_now,
    )
    settings = _runtime_settings_with_persistence(
        strategy_profile="ibit_smart_dca",
        dry_run_only=False,
        live_trading_enabled=True,
        live_order_ack=True,
        max_order_notional_usd=None,
        persist_strategy_runs=True,
    )

    for halt_uri, nav_uri, expect_halted in (
        (str(halted_path), str(fresh_nav_path), True),
        (str(clear_path), str(stale_nav_path), False),
    ):
        client = FakeFirstradeClient(FirstradeCredentials(username="user", password="pass"), live_trading_enabled=True)
        result = run_strategy_cycle(
            runtime_settings=settings,
            bucket_e_settings=BucketERuntimeSettings(
                central_halt_uri=halt_uri,
                unified_nav_snapshot_uri=nav_uri,
                bucket_e_plan_a_enforced=True,
            ),
            credentials=FirstradeCredentials(username="user", password="pass"),
            client_factory=lambda *_a, **_k: client,
            state_store=FakeStateStore(),
            env_reader=lambda _name, default=None: default,
            send_cycle_notification=False,
            dispatch_plugin_alerts=False,
        )
        assert client.orders == []
        assert result["submitted_orders"] == []
        assert result["execution_blocked"] is True
        assert result["central_halt"]["halted"] is expect_halted
        if expect_halted:
            assert result["central_halt"]["reason"] == "risk_halt"
        else:
            assert result["bucket_e_buy_paused"] is True
            assert result["bucket_e_cap"]["pause_reason"] == "bucket_e_unified_nav_stale"
            assert any(
                item.get("reason") == "bucket_e_unified_nav_stale"
                for item in result["execution_blocking_skips"]
            )
