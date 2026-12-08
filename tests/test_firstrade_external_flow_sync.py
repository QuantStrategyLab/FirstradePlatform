"""Unit tests for Firstrade read-only external cash-flow classifier and Console sync."""

from __future__ import annotations

import json
from types import SimpleNamespace
import urllib.error

import pytest

from firstrade_platform.application.external_flow_sync import (
    ACCOUNT_EXTERNAL_FLOW_SCHEMA_VERSION,
    EXTERNAL_FLOW_SCHEMA_VERSION,
    FIRSTRADE_EXTERNAL_FLOW_SOURCE,
    build_firstrade_external_flow_payload,
    classify_firstrade_history_row,
    derive_external_flow_sync_url,
    publish_firstrade_external_flows,
)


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

    def open(self, req: object, timeout: float = 15.0) -> _FakeResp:
        self.requests.append(req)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_classifier_accepts_ach_wire_deposit_withdrawal_and_excludes_trades_and_dividends() -> None:
    acct_hash = "c" * 64
    dep = classify_firstrade_history_row(
        {
            "report_date": "2026-12-02",
            "trans_str": "ACH DEPOSIT",
            "symbol": "",
            "amount": "250.00",
            "description": "ACH ELECTRONIC FUNDS TRANSFER",
        },
        account_hash=acct_hash,
    )
    assert dep is not None
    assert dep["type"] == "deposit"
    assert dep["amount"] == "250"
    assert dep["effective_date"] == "2026-12-02"
    assert len(dep["source_ref"]) == 64

    wd = classify_firstrade_history_row(
        {
            "report_date": "2026-12-05",
            "trans_str": "WIRE",
            "symbol": "",
            "amount": "-100.50",
            "description": "OUTGOING WIRE WITHDRAWAL",
        },
        account_hash=acct_hash,
    )
    assert wd is not None
    assert wd["type"] == "withdrawal"
    assert wd["amount"] == "-100.5"

    # Trades, dividends, interest, fees, journal entries, and sign contradictions must be excluded
    for ignored in (
        {"report_date": "2026-12-02", "trans_str": "BOUGHT", "symbol": "IBIT", "amount": "-50.00", "description": "ISHARES BITCOIN TRUST"},
        {"report_date": "2026-12-02", "trans_str": "SOLD", "symbol": "IBIT", "amount": "55.00", "description": "ISHARES BITCOIN TRUST"},
        {"report_date": "2026-12-02", "trans_str": "DIVIDEND", "symbol": "SCHD", "amount": "3.20", "description": "CASH DIVIDEND"},
        {"report_date": "2026-12-02", "trans_str": "INTEREST", "symbol": "", "amount": "0.45", "description": "CREDIT INTEREST"},
        {"report_date": "2026-12-02", "trans_str": "JOURNAL", "symbol": "", "amount": "10.00", "description": "INTERNAL JOURNAL"},
        {"report_date": "2026-12-02", "trans_str": "ACH DEPOSIT", "symbol": "", "amount": "-50.00", "description": "SIGN MISMATCH"},
        {"report_date": "2026-12-02", "trans_str": "ACH WITHDRAWAL", "symbol": "", "amount": "50.00", "description": "SIGN MISMATCH"},
    ):
        assert classify_firstrade_history_row(ignored, account_hash=acct_hash) is None


def test_build_payload_preserves_same_day_flows_and_publishes() -> None:
    history = {
        "error": "",
        "items": [
            {"report_date": "2026-12-02", "trans_str": "ACH DEPOSIT", "symbol": "", "amount": "150.00", "description": "ACH DEPOSIT"},
            {"report_date": "2026-12-02", "trans_str": "ACH DEPOSIT", "symbol": "", "amount": "150.00", "description": "ACH DEPOSIT"},
            {"report_date": "2026-12-03", "trans_str": "BOUGHT", "symbol": "IBIT", "amount": "-50.00", "description": "IBIT BUY"},
            {"report_date": "2026-10-01", "trans_str": "ACH DEPOSIT", "symbol": "", "amount": "500.00", "description": "OUT OF WINDOW"},
        ],
    }
    payload = build_firstrade_external_flow_payload(
        history,
        target_id="firstrade-homepage",
        source_binding_id="d" * 64,
        account_scope="US",
        account_selector="default",
        account_id="synthetic-ft-001",
        period_start="2026-11-10",
        period_end="2026-12-08",
    )
    assert payload["schema_version"] == ACCOUNT_EXTERNAL_FLOW_SCHEMA_VERSION
    assert payload["externalFlow"]["schema_version"] == EXTERNAL_FLOW_SCHEMA_VERSION
    win = payload["externalFlow"]["windows"][0]
    assert win["source"] == FIRSTRADE_EXTERNAL_FLOW_SOURCE
    assert win["currency"] == "USD"
    # Two identical same-day deposits get two distinct deterministic source_refs
    assert len(win["records"]) == 2
    assert len({r["source_ref"] for r in win["records"]}) == 2
    assert win["records"][0]["amount"] == "150"
    assert (
        build_firstrade_external_flow_payload(
            history,
            target_id="firstrade-homepage",
            source_binding_id="d" * 64,
            account_scope="US",
            account_selector="default",
            account_id="synthetic-ft-001",
            period_start="2026-11-10",
            period_end="2026-12-08",
        )
        == payload
    )

    assert (
        derive_external_flow_sync_url("https://console.example/api/account-facts/sync")
        == "https://console.example/api/account-facts/external-flow/sync"
    )
    with pytest.raises(ValueError):
        derive_external_flow_sync_url("http://console.example/api/account-facts/sync")

    opener = _FakeOpener(_FakeResp({"ok": True, "stored": True, "unchanged": False, "window_count": 1, "record_count": 2}))
    res = publish_firstrade_external_flows(
        payload,
        sync_url="https://console.example/api/account-facts/sync",
        sync_token="synthetic_sync_token_0001",
        opener=opener,
    )
    assert res["ok"] is True
    assert res["status"] == "published"
    assert len(opener.requests) == 1

    # Non-fatal on HTTP error
    err = publish_firstrade_external_flows(
        payload,
        sync_url="https://console.example/api/account-facts/sync",
        sync_token="synthetic_sync_token_0001",
        opener=_FakeOpener(urllib.error.HTTPError("https://console.example", 503, "down", None, None)),
    )
    assert err == {"ok": False, "status": "http_503"}


def test_account_facts_sync_endpoint_invokes_external_flow_publish(monkeypatch) -> None:
    from firstrade_platform import main as ft_main

    published_flows: list[dict] = []

    class _StubClient:
        def account_numbers(self):
            return ["synthetic-ft-001"]

        def get_account_history_read_only(self, _acct: str, start: str, end: str):
            from datetime import date, datetime, timezone

            today = datetime.now(timezone.utc).date()
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            assert 0 <= (last - first).days <= 30
            assert last < today
            return {
                "error": "",
                "items": [
                    {"report_date": end, "trans_str": "ACH DEPOSIT", "symbol": "", "amount": "100.00", "description": "ACH DEPOSIT"},
                ],
            }

        def close(self):
            pass

    monkeypatch.setenv("FIRSTRADE_ACCOUNT_FACTS_SYNC_ENABLED", "true")
    monkeypatch.setenv("QSL_CONSOLE_BASE_URL", "https://console.example")
    monkeypatch.setenv("FIRSTRADE_ACCOUNT_FACTS_SYNC_URL", "https://console.example/api/account-facts/sync")
    monkeypatch.setenv("FIRSTRADE_ACCOUNT_FACTS_SYNC_TOKEN", "synthetic_sync_token_0001")
    monkeypatch.setenv("FIRSTRADE_ACCOUNT_FACTS_TARGET_ID", "firstrade-homepage")
    monkeypatch.setenv("FIRSTRADE_ACCOUNT_FACTS_SOURCE_BINDING_ID", "d" * 64)
    monkeypatch.setenv("FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_KEY", "live")
    monkeypatch.setenv("FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_SCOPE", "US")
    monkeypatch.setenv("FIRSTRADE_ACCOUNT_FACTS_BALANCE_CURRENCY", "USD")
    monkeypatch.setattr(ft_main, "READ_ONLY_ACCOUNT_FACTS_CLIENT_BUILDER", lambda: _StubClient())
    monkeypatch.setattr(
        ft_main,
        "_runtime_settings",
        lambda: SimpleNamespace(
            runtime_target=SimpleNamespace(
                platform_id="firstrade",
                account_scope="US",
                account_selector=("synthetic-ft-001",),
            )
        ),
    )
    monkeypatch.setattr(ft_main, "collect_firstrade_account_facts", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(ft_main, "build_firstrade_account_snapshot", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(ft_main, "archive_cached_account_facts", lambda *_a, **_k: None)
    monkeypatch.setattr(ft_main, "publish_firstrade_account_snapshot", lambda *_a, **_k: None)
    monkeypatch.setattr(
        ft_main,
        "publish_firstrade_external_flows",
        lambda payload, **_k: (published_flows.append(dict(payload)) or {"ok": True, "status": "published"}),
    )

    resp = ft_main.app.test_client().post(
        "/account-facts-sync",
        headers={"Authorization": "Bearer synthetic_sync_token_0001"},
    )
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "stored": True}
    assert len(published_flows) == 1
    assert published_flows[0]["externalFlow"]["windows"][0]["source"] == FIRSTRADE_EXTERNAL_FLOW_SOURCE
    assert len(published_flows[0]["externalFlow"]["windows"][0]["records"]) == 1

    # Failure in history read must NOT break /account-facts-sync
    class _BrokenHistoryClient(_StubClient):
        def get_account_history_read_only(self, *_a):
            raise RuntimeError("history_down")

    monkeypatch.setattr(ft_main, "READ_ONLY_ACCOUNT_FACTS_CLIENT_BUILDER", lambda: _BrokenHistoryClient())
    resp_hist_err = ft_main.app.test_client().post(
        "/account-facts-sync",
        headers={"Authorization": "Bearer synthetic_sync_token_0001"},
    )
    assert resp_hist_err.status_code == 200
    assert resp_hist_err.get_json() == {"ok": True, "stored": True}

    # Unexpected exception in publish_firstrade_external_flows must NOT turn /account-facts-sync into 500
    monkeypatch.setattr(ft_main, "READ_ONLY_ACCOUNT_FACTS_CLIENT_BUILDER", lambda: _StubClient())
    monkeypatch.setattr(
        ft_main,
        "publish_firstrade_external_flows",
        lambda *_a, **_k: (_ for _ in ()).throw(ValueError("invalid_sync_url")),
    )
    resp_pub_err = ft_main.app.test_client().post(
        "/account-facts-sync",
        headers={"Authorization": "Bearer synthetic_sync_token_0001"},
    )
    assert resp_pub_err.status_code == 200
    assert resp_pub_err.get_json() == {"ok": True, "stored": True}
