"""Send the balances of one Firstrade account to the console. Run as python -m scripts.report_account."""

from datetime import timedelta

from firstrade import urls
from quant_platform_kit.portfolio_book import job, report

from firstrade_platform.application import portfolio_broker as ft
from firstrade_platform.application.external_flow_sync import build_firstrade_external_flow_payload
from scripts.start_portfolio import session

DAYS = 29


def _text(value):
    return format(ft._number(value), "f")


def _movements(broker, cfg, today):
    """The account history as the console already knows it, so that no movement counts twice."""
    first, last = str(today - timedelta(days=DAYS)), str(today)
    rows, whole = ft._items(broker._get(urls.account_history(cfg.account, "cust", [first, last])))
    if not whole:
        raise ValueError("history")
    return build_firstrade_external_flow_payload(
        {ft.ITEMS: rows}, target_id=cfg.target, source_binding_id=cfg.binding["id"], account_scope=cfg.scope,
        account_selector=cfg.scope, account_id=cfg.account, period_start=first, period_end=last)["externalFlow"]


def read(cfg):
    settings = ft.Settings(**cfg.adapter)
    broker = ft.PortfolioBroker(session(cfg), cfg.account, settings, now=job.now)
    started = job.now()
    balances = broker._get(urls.account_balances(cfg.account))[ft.RESULT]
    rows, whole = ft._items(broker._get(urls.account_positions(cfg.account)))
    if not whole:
        raise ValueError("positions")
    facts = dict(broker_account_id=cfg.account,
                 broker_reported_balances=[{"currency": settings.currency, "net_assets": _text(balances["total_account_value"])}],
                 cash=[{"currency": settings.currency, "cash_balance": _text(balances[ft.TOTAL]),
                        "source_tag": "provider.cash_balance"}])
    if rows:
        facts.update(broker_reported_positions_scope="broker_reported", broker_reported_positions=[
            {"symbol": row[ft.SYMBOL], "quantity": _text(row[ft.QTY]), "market_value": _text(row["market_value"]),
             "currency": settings.currency, "currency_source": "configured"} for row in rows])
    today = started.astimezone(broker.zone).date()
    return report.Reading(facts, started, job.now(), lambda: _movements(broker, cfg, today))


if __name__ == "__main__":
    report.main("firstrade", read)
