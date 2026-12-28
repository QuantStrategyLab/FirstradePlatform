from __future__ import annotations

import pytest

from firstrade_platform.application.account_facts_publisher import (
    AccountFactsPublishConfig,
    AccountFactsPublishError,
    build_firstrade_account_snapshot,
    load_account_facts_publish_config,
    publish_firstrade_account_snapshot,
    resolve_approved_console_origin,
)


SYNTHETIC_CONSOLE_BASE_URL = "https://console.example.test"
SYNTHETIC_SYNC_URL = f"{SYNTHETIC_CONSOLE_BASE_URL}/api/account-facts/sync"


def config(**overrides):
    values = {
        "FIRSTRADE_ACCOUNT_FACTS_SYNC_ENABLED": "true",
        "QSL_CONSOLE_BASE_URL": SYNTHETIC_CONSOLE_BASE_URL,
        "FIRSTRADE_ACCOUNT_FACTS_SYNC_URL": SYNTHETIC_SYNC_URL,
        "FIRSTRADE_ACCOUNT_FACTS_SYNC_TOKEN": "synthetic-facts-token",
        "FIRSTRADE_ACCOUNT_FACTS_TARGET_ID": "firstrade-live-synthetic",
        "FIRSTRADE_ACCOUNT_FACTS_SOURCE_BINDING_ID": "a" * 64,
        "FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_KEY": "firstrade-main",
        "FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_SCOPE": "us",
        "FIRSTRADE_ACCOUNT": "synthetic-native-id",
    }
    values.update(overrides)
    return values


def observation():
    return {
        "status": "available",
        "platform": "firstrade",
        "account_selector_status": "matched",
        "broker_account_id": "synthetic-native-id",
        "observed_started_at": "2026-10-08T08:00:00+00:00",
        "observed_finished_at": "2026-10-08T08:00:03+00:00",
        "balances": {
            "provider_equity": "1234.50",
            "cash_balance": "250.25",
            "available_cash": "240.00",
            "buying_power": "900.00",
            "currency": "USD",
        },
        "positions": [{"symbol": "SYNTH", "market_value": "999"}],
    }


def test_builds_fixed_snapshot_with_only_provider_equity_and_cash():
    cfg = load_account_facts_publish_config(config())

    payload = build_firstrade_account_snapshot(observation(), cfg, account_scope="us")

    assert payload == {
        "schema_version": "firstrade_account_snapshot_history.v1",
        "snapshot_schema_version": "firstrade_account_snapshot.v1",
        "account_scope": "us",
        "target_id": "firstrade-live-synthetic",
        "source_binding": {"kind": "deployment_runtime_account", "status": "bound", "id": "a" * 64},
        "observed_started_at": "2026-10-08T08:00:00+00:00",
        "observed_finished_at": "2026-10-08T08:00:03+00:00",
        "snapshot_atomic": False,
        "observation_date": "2026-10-08",
        "broker_account_id": "synthetic-native-id",
        "broker_reported_balances": [{"currency": "USD", "net_assets": "1234.50"}],
        "cash": [{
            "currency": "USD",
            "cash_balance": "250.25",
            "source_tag": "provider.cash_balance",
        }],
    }
    assert "positions" not in payload
    assert "available_cash" not in repr(payload)
    assert "buying_power" not in repr(payload)


@pytest.mark.parametrize("missing_key", [False, True])
def test_rejects_missing_native_currency_even_with_configured_position_currency(missing_key):
    data = observation()
    data["balances"]["currency"] = None
    if missing_key:
        del data["balances"]["currency"]
    cfg = load_account_facts_publish_config(config(FIRSTRADE_ACCOUNT_FACTS_POSITION_CURRENCY="EUR"))
    with pytest.raises(AccountFactsPublishError, match="^provider_currency_unavailable$"):
        build_firstrade_account_snapshot(data, cfg, account_scope="us")


@pytest.mark.parametrize("missing_key", [False, True])
def test_explicit_balance_currency_resolves_missing_native_currency(missing_key):
    data = observation()
    data["balances"]["currency"] = None
    if missing_key:
        del data["balances"]["currency"]
    cfg = load_account_facts_publish_config(config(FIRSTRADE_ACCOUNT_FACTS_BALANCE_CURRENCY="USD"))
    payload = build_firstrade_account_snapshot(data, cfg, account_scope="us")
    assert payload["broker_reported_balances"] == [{"currency": "USD", "net_assets": "1234.50"}]
    assert payload["cash"][0]["currency"] == "USD"


def test_native_currency_overrides_configured_balance_currency_and_invalid_rejected():
    data = observation()
    data["balances"]["currency"] = "CAD"
    cfg = load_account_facts_publish_config(config(FIRSTRADE_ACCOUNT_FACTS_BALANCE_CURRENCY="USD"))
    payload = build_firstrade_account_snapshot(data, cfg, account_scope="us")
    assert payload["broker_reported_balances"] == [{"currency": "CAD", "net_assets": "1234.50"}]

    for bad in ("usd", "US", "USDX", "USD "):
        with pytest.raises(AccountFactsPublishError, match="^balance_currency_invalid$"):
            load_account_facts_publish_config(config(FIRSTRADE_ACCOUNT_FACTS_BALANCE_CURRENCY=bad))


@pytest.mark.parametrize("value", ["", "usd", "US", "USDX", "USD "])
def test_rejects_invalid_provider_currency(value):
    data = observation()
    data["balances"]["currency"] = value

    with pytest.raises(AccountFactsPublishError, match="provider_currency_unavailable"):
        build_firstrade_account_snapshot(data, load_account_facts_publish_config(config()), account_scope="us")


def test_rejects_missing_provider_equity_and_account_mismatch():
    cfg = load_account_facts_publish_config(config())
    no_equity = observation()
    no_equity["balances"]["provider_equity"] = None
    with pytest.raises(AccountFactsPublishError, match="provider_equity_unavailable"):
        build_firstrade_account_snapshot(no_equity, cfg, account_scope="us")

    wrong_account = observation()
    wrong_account["broker_account_id"] = "different-synthetic-id"
    with pytest.raises(AccountFactsPublishError, match="account_identity_mismatch"):
        build_firstrade_account_snapshot(wrong_account, cfg, account_scope="us")


@pytest.mark.parametrize("value", ["1000000000000000", "0.123456789", "1e3", "1,000", "NaN"])
def test_rejects_qrs_amounts_outside_exact_decimal_contract(value):
    data = observation()
    data["balances"]["provider_equity"] = value

    with pytest.raises(AccountFactsPublishError):
        build_firstrade_account_snapshot(data, load_account_facts_publish_config(config()), account_scope="us")


def test_allows_cash_to_be_absent_without_synthesizing_it():
    data = observation()
    data["balances"]["cash_balance"] = None
    data["balances"]["available_cash"] = None

    payload = build_firstrade_account_snapshot(
        data, load_account_facts_publish_config(config()), account_scope="us"
    )

    assert payload["cash"] == []


@pytest.mark.parametrize("missing_key", [False, True])
def test_available_cash_never_replaces_missing_exact_cash(missing_key):
    data = observation()
    data["balances"]["cash_balance"] = None
    data["balances"]["available_cash"] = "240.00"
    if missing_key:
        del data["balances"]["cash_balance"]

    payload = build_firstrade_account_snapshot(
        data, load_account_facts_publish_config(config()), account_scope="us"
    )

    assert payload["cash"] == []
    assert payload["broker_reported_balances"] == [{"currency": "USD", "net_assets": "1234.50"}]


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"FIRSTRADE_ACCOUNT_FACTS_SYNC_ENABLED": "false"}, "disabled"),
        ({"QSL_CONSOLE_BASE_URL": ""}, "destination_not_approved"),
        ({"QSL_CONSOLE_BASE_URL": "http://console.example.test"}, "destination_not_approved"),
        ({"QSL_CONSOLE_BASE_URL": "https://console.example.test/api/account-facts/sync"}, "destination_not_approved"),
        ({"QSL_CONSOLE_BASE_URL": "https://console.example.test?next=other"}, "destination_not_approved"),
        ({"QSL_CONSOLE_BASE_URL": "https://user@console.example.test"}, "destination_not_approved"),
        ({"QSL_CONSOLE_BASE_URL": "https://console.example.test:8443"}, "destination_not_approved"),
        ({"QSL_CONSOLE_BASE_URL": "https://127.0.0.1"}, "destination_not_approved"),
        ({"QSL_CONSOLE_BASE_URL": "https://localhost"}, "destination_not_approved"),
        ({"FIRSTRADE_ACCOUNT_FACTS_SYNC_URL": "http://console.example.test/api/account-facts/sync"}, "destination_not_approved"),
        ({"FIRSTRADE_ACCOUNT_FACTS_SYNC_URL": "https://other.example.test/api/account-facts/sync"}, "destination_not_approved"),
        ({"FIRSTRADE_ACCOUNT_FACTS_SYNC_URL": "https://console.example.test/api/account-facts/sync?next=other"}, "destination_not_approved"),
        ({"FIRSTRADE_ACCOUNT_FACTS_SOURCE_BINDING_ID": "A" * 64}, "source_binding_invalid"),
        ({"FIRSTRADE_ACCOUNT_FACTS_SYNC_TOKEN": "same", "ACCOUNT_FACTS_SYNC_TOKEN": "same"}, "sync_token_not_dedicated"),
    ],
)
def test_config_is_explicit_and_rejects_unapproved_or_aliased_values(overrides, reason):
    with pytest.raises(AccountFactsPublishError, match=reason):
        load_account_facts_publish_config(config(**overrides))


def test_config_fails_closed_when_approved_console_origin_is_absent():
    values = config()
    values.pop("QSL_CONSOLE_BASE_URL")
    with pytest.raises(AccountFactsPublishError, match="destination_not_approved"):
        load_account_facts_publish_config(values)


@pytest.mark.parametrize(
    "evidence_url",
    [
        "https://console.example.test",
        "https://console.example.test/",
        "https://console.example.test/api/execution-evidence/sync",
    ],
)
def test_origin_fallback_extracts_canonical_https_origin_from_evidence_url(evidence_url):
    env = config(QSL_CONSOLE_BASE_URL="", EXECUTION_EVIDENCE_SYNC_URL=evidence_url)
    assert resolve_approved_console_origin(env) == SYNTHETIC_CONSOLE_BASE_URL
    cfg = load_account_facts_publish_config(env)
    assert cfg.sync_url == SYNTHETIC_SYNC_URL


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "QSL_CONSOLE_BASE_URL": "https://console.example.test/extra",
            "EXECUTION_EVIDENCE_SYNC_URL": "https://console.example.test/api/execution-evidence/sync",
        },
        {
            "QSL_CONSOLE_BASE_URL": "https://console.example.test/api/execution-evidence/sync",
            "EXECUTION_EVIDENCE_SYNC_URL": "https://console.example.test/api/execution-evidence/sync",
        },
        {
            "QSL_CONSOLE_BASE_URL": "",
            "EXECUTION_EVIDENCE_SYNC_URL": "https://console.example.test/unexpected",
        },
        {
            "QSL_CONSOLE_BASE_URL": "",
            "EXECUTION_EVIDENCE_SYNC_URL": "http://console.example.test/api/execution-evidence/sync",
        },
        {
            "QSL_CONSOLE_BASE_URL": "",
            "EXECUTION_EVIDENCE_SYNC_URL": "https://console.example.test/api/execution-evidence/sync?x=1",
        },
        {
            "QSL_CONSOLE_BASE_URL": "",
            "EXECUTION_EVIDENCE_SYNC_URL": "https://user@console.example.test/api/execution-evidence/sync",
        },
        {
            "QSL_CONSOLE_BASE_URL": "",
            "EXECUTION_EVIDENCE_SYNC_URL": "https://console.example.test:8443/api/execution-evidence/sync",
        },
    ],
)
def test_origin_fallback_rejects_invalid_explicit_origin_or_disallowed_evidence_url(overrides):
    with pytest.raises(AccountFactsPublishError, match="destination_not_approved"):
        load_account_facts_publish_config(config(**overrides))


@pytest.mark.parametrize(
    "alias_name",
    [
        "BINANCE_ACCOUNT_FACTS_SYNC_TOKEN",
        "STRATEGY_SWITCH_SYNC_TOKEN",
        "RECONCILIATION_RECOVERY_SYNC_TOKEN",
        "RECONCILIATION_RECOVERY_CONTROLLER_TOKEN",
    ],
)
def test_sync_token_must_be_distinct_from_other_sync_and_control_tokens(alias_name):
    with pytest.raises(AccountFactsPublishError, match="sync_token_not_dedicated"):
        load_account_facts_publish_config(config(**{alias_name: "synthetic-facts-token"}))


def test_private_configuration_is_excluded_from_config_repr():
    cfg = load_account_facts_publish_config(config())
    rendered = repr(cfg)

    assert "synthetic-facts-token" not in rendered
    assert "synthetic-native-id" not in rendered
    assert "firstrade-live-synthetic" not in rendered
    assert "a" * 64 not in rendered


class FakeResponse:
    status_code = 200
    content = b"{}"

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, response=None, fail=False):
        self.response = response
        self.fail = fail
        self.trust_env = True
        self.calls = []
        self.closed = False

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.fail:
            raise RuntimeError("synthetic transport error")
        return self.response

    def close(self):
        self.closed = True


def valid_ack(payload, cfg):
    return {
        "ok": True,
        "stored": True,
        "platform": "firstrade",
        "account_key": cfg.account_key,
        "target_id": cfg.target_id,
        "observation_date": payload["observation_date"],
        "observed_finished_at": payload["observed_finished_at"],
        "return": {"available": False},
    }


def test_publisher_uses_private_token_single_no_redirect_post_and_closes():
    cfg = load_account_facts_publish_config(config())
    payload = build_firstrade_account_snapshot(observation(), cfg, account_scope="us")
    session = FakeSession(FakeResponse(valid_ack(payload, cfg)))

    publish_firstrade_account_snapshot(payload, cfg, session_factory=lambda: session)

    assert session.trust_env is False
    assert session.closed is True
    assert len(session.calls) == 1
    args, kwargs = session.calls[0]
    assert args == (cfg.sync_url,)
    assert kwargs["allow_redirects"] is False
    assert kwargs["timeout"] == (5, 15)
    assert kwargs["headers"] == {"Authorization": "Bearer synthetic-facts-token"}
    assert "broker_account_id" in kwargs["json"]


@pytest.mark.parametrize("ack_mutation", ["ok", "stored", "platform", "account_key", "target_id", "date", "finished", "echo_id"])
def test_publisher_rejects_wrong_ack_and_closes(ack_mutation):
    cfg = load_account_facts_publish_config(config())
    payload = build_firstrade_account_snapshot(observation(), cfg, account_scope="us")
    ack = valid_ack(payload, cfg)
    if ack_mutation == "ok":
        ack["ok"] = False
    elif ack_mutation == "stored":
        ack["stored"] = False
    elif ack_mutation == "platform":
        ack["platform"] = "other"
    elif ack_mutation == "account_key":
        ack["account_key"] = "other"
    elif ack_mutation == "target_id":
        ack["target_id"] = "other"
    elif ack_mutation == "date":
        ack["observation_date"] = "2026-10-07"
    elif ack_mutation == "finished":
        ack["observed_finished_at"] = "2026-10-08T08:00:04+00:00"
    else:
        ack["broker_account_id"] = "synthetic-native-id"
    session = FakeSession(FakeResponse(ack))

    with pytest.raises(AccountFactsPublishError, match="sync_ack_invalid"):
        publish_firstrade_account_snapshot(payload, cfg, session_factory=lambda: session)
    assert session.closed is True


def test_publisher_failure_is_fixed_no_retry_and_closes():
    cfg = load_account_facts_publish_config(config())
    payload = build_firstrade_account_snapshot(observation(), cfg, account_scope="us")
    session = FakeSession(fail=True)

    with pytest.raises(AccountFactsPublishError, match="sync_unavailable"):
        publish_firstrade_account_snapshot(payload, cfg, session_factory=lambda: session)

    assert len(session.calls) == 1
    assert session.closed is True


def test_publisher_rejects_oversized_ack_without_retry():
    cfg = load_account_facts_publish_config(config())
    payload = build_firstrade_account_snapshot(observation(), cfg, account_scope="us")
    response = FakeResponse(valid_ack(payload, cfg))
    response.content = b"x" * 8193
    session = FakeSession(response)

    with pytest.raises(AccountFactsPublishError, match="sync_ack_invalid"):
        publish_firstrade_account_snapshot(payload, cfg, session_factory=lambda: session)

    assert len(session.calls) == 1
    assert session.closed is True


def test_position_currency_setting_enables_native_position_projection():
    data = observation()
    data.update(positions_status="available", positions=[{
        "symbol": "SYNTH", "quantity": "0.25", "market_value": "70.125", "currency": None,
    }])
    cfg = load_account_facts_publish_config(config(FIRSTRADE_ACCOUNT_FACTS_POSITION_CURRENCY="EUR"))
    payload = build_firstrade_account_snapshot(data, cfg, account_scope="us")
    assert payload["broker_reported_positions"] == [{
        "symbol": "SYNTH", "quantity": "0.25", "market_value": "70.125",
        "currency": "EUR", "currency_source": "configured",
    }]
    assert payload["broker_reported_positions_scope"] == "broker_reported"
    assert payload["broker_reported_balances"][0]["net_assets"] == "1234.50"
    assert payload["cash"][0]["cash_balance"] == "250.25"
    data["positions"][0]["currency"] = "USD"
    native = build_firstrade_account_snapshot(data, cfg, account_scope="us")["broker_reported_positions"][0]
    assert native["currency"] == "USD"
    assert "currency_source" not in native
    assert "avg_cost" not in native


@pytest.mark.parametrize("value", ["usd", "BASE", "USD ", 1])
def test_position_currency_setting_requires_an_exact_iso_code(value):
    with pytest.raises(AccountFactsPublishError, match="position_currency_invalid"):
        load_account_facts_publish_config(config(FIRSTRADE_ACCOUNT_FACTS_POSITION_CURRENCY=value))


@pytest.mark.parametrize("patch", [
    {"quantity": None}, {"market_value": None}, {"symbol": "bad-symbol"}, {"currency": "BASE"},
])
def test_invalid_positions_are_never_published_as_complete(patch):
    data = observation()
    data.update(positions_status="available", positions=[{
        "symbol": "SYNTH", "quantity": "1", "market_value": "2", "currency": None, **patch,
    }])
    cfg = load_account_facts_publish_config(config(FIRSTRADE_ACCOUNT_FACTS_POSITION_CURRENCY="USD"))
    with pytest.raises(AccountFactsPublishError):
        build_firstrade_account_snapshot(data, cfg, account_scope="us")


def test_empty_position_page_does_not_claim_complete_inventory():
    data = observation()
    data.update(positions_status="available", positions=[])
    cfg = load_account_facts_publish_config(config(FIRSTRADE_ACCOUNT_FACTS_POSITION_CURRENCY="USD"))
    payload = build_firstrade_account_snapshot(data, cfg, account_scope="us")
    assert "broker_reported_positions" not in payload


def test_default_snapshot_never_carries_long_stock_value():
    cfg = load_account_facts_publish_config(config())
    data = observation()
    data["balances"]["long_stock_value"] = "130.56"

    payload = build_firstrade_account_snapshot(data, cfg, account_scope="us")

    assert payload["broker_reported_balances"] == [{"currency": "USD", "net_assets": "1234.50"}]
    assert "long_stock_value" not in repr(payload)


def test_opt_in_persists_balance_long_stock_value_next_to_net_assets():
    cfg = load_account_facts_publish_config(config())
    data = observation()
    data["balances"]["long_stock_value"] = "130.56"

    payload = build_firstrade_account_snapshot(
        data, cfg, account_scope="us", include_valuation_basis=True)

    assert payload["broker_reported_balances"] == [
        {"currency": "USD", "net_assets": "1234.50", "long_stock_value": "130.56"}]


def test_opt_in_fails_closed_without_long_stock_value():
    cfg = load_account_facts_publish_config(config())

    with pytest.raises(AccountFactsPublishError, match="long_stock_value_unavailable"):
        build_firstrade_account_snapshot(
            observation(), cfg, account_scope="us", include_valuation_basis=True)


def test_opt_in_reports_ambiguous_long_stock_value_distinctly():
    cfg = load_account_facts_publish_config(config())
    data = observation()
    data["balances"]["long_stock_value"] = None
    data["coverage"] = {"long_stock_value_ambiguous": True}

    with pytest.raises(AccountFactsPublishError, match="long_stock_value_ambiguous"):
        build_firstrade_account_snapshot(
            data, cfg, account_scope="us", include_valuation_basis=True)


@pytest.mark.parametrize("cash_balance", ["0.00", "-12.34567890", "250.25000000"])
def test_preserves_exact_cash_and_native_currency_separately(cash_balance):
    data = observation()
    data["balances"].update(currency="EUR", cash_balance=cash_balance)
    cfg = load_account_facts_publish_config(config(FIRSTRADE_ACCOUNT_FACTS_POSITION_CURRENCY="USD"))
    data.update(positions_status="available", positions=[])
    payload = build_firstrade_account_snapshot(data, cfg, account_scope="us")
    assert payload["cash"] == [{
        "currency": "EUR", "cash_balance": cash_balance, "source_tag": "provider.cash_balance",
    }]
    assert payload["broker_reported_balances"] == [{"currency": "EUR", "net_assets": "1234.50"}]


def test_historical_transport_requires_history_only_ack_and_uses_existing_dedicated_token():
    cfg = load_account_facts_publish_config(config())
    payload = build_firstrade_account_snapshot(observation(), cfg, account_scope="us")
    for historical_ack in [True, False]:
        ack = dict(valid_ack(payload, cfg), historical=True, latest_unchanged=historical_ack)
        session = FakeSession(FakeResponse(ack))
        if historical_ack:
            publish_firstrade_account_snapshot(payload, cfg, session_factory=lambda: session, historical=True)
        else:
            with pytest.raises(AccountFactsPublishError, match="sync_ack_invalid"):
                publish_firstrade_account_snapshot(payload, cfg, session_factory=lambda: session, historical=True)
        assert len(session.calls) == 1
        assert session.calls[0][0][0].endswith("/api/account-facts/history/sync")
        assert session.calls[0][1]["headers"] == {"Authorization": f"Bearer {cfg.sync_token}"}
        assert session.calls[0][1]["allow_redirects"] is False


@pytest.mark.parametrize("code", ["SYNTHETIC_ACCOUNT_MARKER", {"private": "SYNTHETIC_ACCOUNT_MARKER"}])
def test_rejected_http_error_cannot_echo_private_identity(code, capsys):
    cfg = load_account_facts_publish_config(config())
    response = FakeResponse({"error": code})
    response.status_code = 400
    with pytest.raises(AccountFactsPublishError, match="sync_rejected"):
        publish_firstrade_account_snapshot({}, cfg, session_factory=lambda: FakeSession(response), historical=True)
    log = capsys.readouterr().out
    assert "SYNTHETIC_ACCOUNT_MARKER" not in log and "status=400" in log


def test_known_static_qrs_conflict_remains_diagnosable(capsys):
    cfg = load_account_facts_publish_config(config())
    response = FakeResponse({"error": "account_facts_daily_conflict"})
    response.status_code = 409
    with pytest.raises(AccountFactsPublishError, match="sync_rejected"):
        publish_firstrade_account_snapshot({}, cfg, session_factory=lambda: FakeSession(response), historical=True)
    assert "error=account_facts_daily_conflict" in capsys.readouterr().out
