"""The Firstrade account report on synthetic broker answers."""

from pathlib import Path
from types import SimpleNamespace as Row

import pytest

report = pytest.importorskip("quant_platform_kit.portfolio_book.report")
from scripts import report_account
from test_portfolio_broker import KEY, NOW, Session, holding, page, tx


@pytest.fixture
def wire(monkeypatch):
    session = Session()
    session.fields = dict(total_account_value="1012.5")
    monkeypatch.setattr(report_account, "session", lambda cfg: session)
    monkeypatch.setattr(report_account.job, "now", lambda: NOW)
    return session


CFG = Row(account=KEY, target="example", scope="live", binding=dict(kind="deployment_runtime_account", id="a" * 64), adapter={})


def test_balances_holdings_and_movements(wire):
    wire.positions = [holding(3) | dict(market_value="12.5")]
    wire.history = [tx("ACH", "5"), tx("BOUGHT", "-4", "TEST")]
    reading = report_account.read(CFG)
    assert reading.facts == dict(
        broker_account_id=KEY, broker_reported_balances=[dict(currency="USD", net_assets="1012.5")],
        cash=[dict(currency="USD", cash_balance="1000", source_tag="provider.cash_balance")],
        broker_reported_positions_scope="broker_reported", broker_reported_positions=[
            dict(symbol="TEST", quantity="3", market_value="12.5", currency="USD", currency_source="configured")])
    window, = reading.movements()["windows"]
    assert (window["period_start"], window["period_end"]) == ("2026-11-09", "2026-12-08")
    assert [r["amount"] for r in window["records"]] == ["5"] and not wire.writes


def test_no_holdings_make_no_claim(wire):
    assert not [name for name in report_account.read(CFG).facts if "positions" in name]


def test_cut_answers_are_refused(wire):
    wire.responses["account_history"] = page([], total=5)
    reading = report_account.read(CFG)
    with pytest.raises(ValueError, match="history"):
        reading.movements()
    wire.responses["positions"] = page([], total=5)
    with pytest.raises(ValueError, match="positions"):
        report_account.read(CFG)


def test_only_manual_main_can_deploy():
    workflow = Path(".github/workflows/deploy-account-report.yml").read_text()
    assert workflow.split("on:\n", 1)[1].split("permissions:", 1)[0].strip() == "workflow_dispatch:"
    for item in ("github.ref == 'refs/heads/main'", "environment: main-credentials", "MODE: report",
                 "SOURCE_COMMIT: ${{ github.sha }}", "persist-credentials: false"):
        assert item in workflow
