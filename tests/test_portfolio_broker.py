"""Offline Firstrade wire fixtures and portfolio book replay."""

import json
import logging
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

book = pytest.importorskip("quant_platform_kit.portfolio_book")
from quant_platform_kit.common.runtime_control_client import RuntimeControlDecision
from quant_platform_kit.portfolio_book.broker import Answer, Cash, Order, Position
from quant_platform_kit.portfolio_book.reconciliation import balances

from firstrade_platform.application.portfolio_broker import PortfolioBroker, Settings, closes

NOW = datetime(2026, 12, 8, 10, tzinfo=ZoneInfo("America/New_York"))
START = NOW.replace(hour=0)
BUY = Order("TEST", "buy", D(3), D("4.0025"), "limit")
KEY = "synthetic"


def wire(body, status=200):
    return SimpleNamespace(status_code=status, text=body if isinstance(body, str) else json.dumps(body, default=str))


def page(rows, total=None):
    return wire(dict(error="", items=rows, total=len(rows) if total is None else total))


def tx(label, amount, symbol="", **fields):
    return dict(report_date=str(NOW.date()), trans_str=label, amount=amount, symbol=symbol,
                description="") | fields


def trade(symbol="TEST", qty=1, price="4", amount="-4.01", side="BOUGHT"):
    return tx(side, amount, symbol, quantity=qty, price=price)


def holding(qty, symbol="TEST", kind=1):
    return dict(symbol=symbol, sec_type=kind, quantity=qty)


class Session:
    def __init__(self):
        self.debug = True
        self.now, self.cash = NOW, D(1000)
        self.fields, self.orders, self.positions, self.history = {}, [], [], []
        self.calls, self.writes, self.responses = Counter(), [], {}

    def _request(self, method, url, *, data, timeout, allow_redirects):
        assert not self.debug and not allow_redirects and timeout == 10
        path, query = urlsplit(url).path, parse_qs(urlsplit(url).query)
        name = path.split("/")[-1]
        if method == "post":
            if name == "stock_order":
                name = "preview" if data["preview"] == "true" else "place"
            self.writes.append((name, data))
        else:
            assert method == "get" and query["account"] == [KEY] and data is None
        self.calls[name] += 1
        if name in self.responses:
            answer = self.responses[name]
            if isinstance(answer, Exception): raise answer
            return answer
        return self._write(name, data) if method == "post" else self._read(name, query)

    def _read(self, name, query):
        if name == "balances":
            return wire(dict(result=dict(cash_balance=self.cash, non_margin_buying_power=self.cash) | self.fields))
        if name == "positions": return page(self.positions)
        if name == "order_status": return page(self.orders)
        if name == "account_history":
            start, stop = query["range_arr[]"]
            assert query["range"] == ["cust"] and query["per_page"] == ["1000"]
            return page([r for r in self.history if start <= r["report_date"] <= stop])
        assert name == "quote"
        s, = query["q"]
        return wire(dict(result=None if s == "ABSENT" else dict(symbol=s, realtime="F" if s == "LATE" else "T",
                bid="4", ask="4", bid_size=300, ask_size=200, quote_time=self.now.strftime("%I:%M:%S %p").lower())))

    def _write(self, name, data):
        if name == "preview": return wire(dict(error=""))
        if name == "place":
            key = str(len(self.orders) + 1)
            self.orders.append(dict(order_id=key, entered_time=self.now.isoformat(), symbol=data["symbol"],
                transaction=data["transaction"], price_type=data["price_type"], duration=data["duration"],
                quantity=data["shares"], limit_price=data["limit_price"], status="Submitted", filled_quantity=0))
        else:
            assert name == "cancel_order"
            key = data["order_id"]
            self.orders[int(key) - 1]["status"] = "Canceled"
        return wire(dict(error="", order_id=key))

    def fill(self, n, price="4"):
        row = self.orders[-1]
        row.update(filled_quantity=n, avg_price=price, status="Filled" if n == row["quantity"] else "PartiallyFilled")


def adapter(s, **kwargs):
    return PortfolioBroker(s, KEY, Settings(source="feed", **kwargs), now=lambda: s.now,
                           daily=lambda symbol, day: [dict(date=day.isoformat(), close=4, volume=1)])


def _smoke(s, job, run, first):
    """The one-share test, income and a partial fill whose cash or shares may arrive first."""
    assert run()["reason"] == "order_accepted"
    smoke, = s.orders
    assert smoke["quantity"] == 1
    assert s.calls == dict(balances=4, positions=4, order_status=8, account_history=4,
                           quote=2 * len(job.limits.allowed_symbols), preview=1, place=1)
    assert sum(s.calls.values()) == 40
    symbol = smoke["symbol"]
    s.fill(1)
    s.positions, s.cash = [holding(1, symbol)], s.cash + D("1.99")
    s.history = [trade(symbol), tx("ACH DEPOSIT", 5), tx("DIVIDEND", 1, symbol)]
    s.now += timedelta(minutes=5)
    assert run()["reason"] == "order_accepted"
    assert job.j.head().tested and s.orders[1]["quantity"] > 2
    second = s.orders[1]["symbol"]
    s.fill(2)
    s.history.append(trade(second, qty=2, amount="-8"))
    held = Counter([symbol, second, second])
    after = [holding(n, k) for k, n in held.items()]
    s.now += timedelta(minutes=1)
    if first != "cash": s.positions = after
    if first != "shares": s.cash -= 8
    assert run()["reason"] == "working"
    early = job.j.head()
    assert early.flows == {"USD": 5} and not early.opening_positions
    assert len(early.movements) == 2 and len(early.fills) == 1
    if first == "cash": s.positions = after
    if first == "shares": s.cash -= 8
    return held


@pytest.mark.parametrize("first", ["together", "cash", "shares"])
def test_runner_smoke_income_partial_and_cancel(monkeypatch, first):
    # CI installs the kit without its tests, but checks out the same commit under external.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "external/QuantPlatformKit/tests"))
    monkeypatch.syspath_prepend(str(Path(book.__file__).resolve().parents[3] / "tests"))
    market = pytest.importorskip("portfolio_book_market")
    market.offline(monkeypatch)
    job, s = market.Job(), Session()
    job.cfg = market.runner.Settings("live")
    ctrl = RuntimeControlDecision(True, True, True, "active", "live", "synthetic", True, job.limits.risk_tier, 1, "ok")
    monkeypatch.setattr(market.runner, "fetch_runtime_control_config", lambda **kwargs: ctrl)

    def run():
        b = adapter(s, max_pending_fee="0.02")
        return market.runner.run(job.j, b, job.limits, job.cfg, now=lambda: s.now,
            closes=lambda day: closes(b, day, job.limits.allowed_symbols), history_key="synthetic",
            read_stop=job.read_stop, read_halt=lambda: market.build_halt_marker(halted=False, reason="test", updated_at=s.now))

    held = _smoke(s, job, run, first)
    s.now += timedelta(minutes=1)
    assert run()["reason"] == "working"
    head = job.j.head()
    assert len(head.fills) == 1 and len(head.movements) == 2 and head.orders["2"].filled == 0
    s.now += timedelta(minutes=3)
    before_cancel = sum(s.calls.values())
    assert run()["reason"] == "cancel_accepted"
    assert sum(s.calls.values()) - before_cancel == 30
    assert [k for k, _ in s.writes] == ["preview", "place", "preview", "place", "cancel_order"]
    job.cfg = market.runner.Settings("shadow")
    s.now += timedelta(minutes=5)
    result = run()
    final = job.j.head()
    assert final.orders["2"].status == "cancelled" and len(final.fills) == 2
    assert result["broker_reconciliation"] == "exact"
    assert result["reason"] != "position_difference" and all(f.fee is None for f in final.fills.values())
    assert final.income == {"USD": 1} and not final.fees
    assert final.flows == {"USD": 5} and not final.opening_positions
    assert not head.opening_positions and head.flows == {"USD": 5}
    assert balances(final) == ({"USD": s.cash + D("0.01")}, held)
    s.now += timedelta(days=1)
    run()
    final = job.j.head()
    assert final.fees == {"USD": D("0.01")} and not final.gaps and not final.losses
    assert balances(final) == ({"USD": s.cash}, held)


def test_account_reservations_shorts_options_and_exact_cash():
    s = Session()
    b = adapter(s, currency="CAD")
    s.positions = [holding("5.5"), holding(-3, "ALT"), holding(1, kind=2)]
    s.responses["balances"] = wire('{"result":{"non_margin_buying_power":"5","cash_balance":8.01234567890123456789}}')
    b.submit(replace(BUY, side="sell"), "")
    s.fill(1)
    b.submit(BUY, "")
    a = b.account()
    assert a.cash == {"CAD": Cash(D("8.01234567890123456789"), 1, D("12.0075"))}
    assert a.positions == {"TEST": Position(D("5.5"), D("3.5")), "SHORT:ALT": Position(-3, 0),
                           "TYPE2:TEST": Position(1, 1)}
    assert b.cancel("1") == Answer("accepted", "1")
    assert b.account().positions["TEST"].sellable == D("5.5")


@pytest.mark.parametrize("answer", [
    wire({"result": {"cash_balance": 1, "buying_power": 50, "margin": {"non_margin_buying_power": 10}}}),
    wire({"result": {"cash_balance_change": 10, "non_margin_buying_power": 10}}),
    wire({"result": {"cash_balance": "NaN", "non_margin_buying_power": 10}}),
    wire({"error": "private", "result": {"cash_balance": 1, "non_margin_buying_power": 1}}),
    wire("<html>private</html>"), wire("private", 403), wire("private", 302), TimeoutError("private")])
def test_outage_no_retry_no_disclosure(answer, caplog):
    s = Session()
    s.responses["balances"] = answer
    with caplog.at_level(logging.DEBUG), pytest.raises(ValueError, match="^broker_read_failed$") as err:
        adapter(s).account()
    assert err.value.__context__ is None
    assert "private" not in caplog.text and KEY not in caplog.text
    assert s.calls == {"balances": 1} and not s.debug


@pytest.mark.parametrize("status,expected", [("Surprise", "unknown"), ("PartiallyFilled", "working"),
    ("Canceled", "cancelled"), ("Rejected", "rejected"), ("Expired", "expired"), ("Submitted", "working")])
def test_manual_order_and_history_window(status, expected):
    s = Session()
    b = adapter(s)
    b.submit(BUY, "")
    s.orders[0].update(status=status, price_type="1")
    records = b.orders(START)
    row, = records.rows
    assert (row.at, row.status, row.filled, row.tag, row.order.limit) == (NOW, expected, 0, None, None)
    assert records.complete and records.closed_through == START.date() - timedelta(days=1)
    old = START - timedelta(days=2)
    assert not b.orders(old).complete and b.orders(old).closed_through is None
    assert not b.fills(old).complete and adapter(s, orders_reach_days=2).orders(old).complete
    del s.orders[0]["entered_time"]
    with pytest.raises(ValueError, match="broker_read_failed"):
        b.orders(START)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_final_only_one_fill_weighted_average_and_late_fee(side):
    s = Session()
    b = adapter(s, max_pending_fee="0.50")
    assert b.capabilities.max_pending_fee == D("0.5") and not b.capabilities.echoes_tag
    assert b.submit(replace(BUY, side=side), "private") == Answer("accepted", "1")
    preview, place = s.writes
    assert preview[1]["preview"] == "true" and place[1]["preview"] == "false" and place[1]["stage"] == "P"
    assert all(w["price_type"] == "2" and w["duration"] == "0" and w["limit_price"] == "4.0025"
               and w["shares"] == 3 and "private" not in str(w) for _, w in s.writes)
    s.fill(2, "4.5")
    assert not b.fills(START).rows and b.orders(START).rows[0].filled == 0
    b.cancel("1")
    assert b.orders(START).rows[0].filled == 2
    before, = b.fills(START).rows
    assert before.fee is None and before.quantity == 2 and before.price == D("4.5")
    label, sign = ("BOUGHT", -1) if side == "buy" else ("SOLD", 1)
    s.history = [trade(price=p, amount=sign * p - D("0.01"), side=label) for p in (4, 5)]
    assert b.fills(START).rows == (before,)  # Rows of the open day can still grow.
    s.now += timedelta(days=1)
    assert b.fills(START).rows == (replace(before, fee=D("0.02")),)
    assert not b.movements(START).rows


def test_equal_orders_share_the_charge_of_the_day():
    s = Session()
    b = adapter(s)
    for _ in range(2):
        b.submit(replace(BUY, quantity=D(1)), "")
        s.fill(1)
    s.history = [trade(), trade(amount="-4.02")]
    assert [f.fee for f in b.fills(START).rows] == [None, None]
    s.now += timedelta(days=1)
    assert [f.fee for f in b.fills(START).rows] == [0, D("0.03")]
    assert not b.movements(START).rows


def test_movement_kinds_occurrences_and_older_unlinked_trade():
    s = Session()
    b = adapter(s)
    deposit = tx("ACH DEPOSIT", 10)
    s.history = [deposit, deposit, tx("WIRE", -3, description="WIRE WITHDRAWAL"), tx("DIVIDEND", 5, "TEST"),
                 tx("DIVIDEND", -1, description="FOREIGN TAX WITHHELD"), tx("INTEREST", 1),
                 tx("FEE", -1), tx("JOURNAL", 3, transaction_id="native"), trade()]
    first = b.movements(START)
    assert first.complete and len({r.id for r in first.rows}) == 8
    assert [r.kind for r in first.rows] == ["deposit", "deposit", "withdrawal", "dividend", "tax",
                                           "interest", "fee", "other"]
    assert all(r.at == START for r in first.rows) and first.rows[3].symbol == "TEST"
    assert first.rows[-1].id == "native"
    s.history.reverse()
    s.history.insert(0, tx("ACH DEPOSIT", 3))
    s.history.insert(0, deposit)
    assert set(first.rows) < set(b.movements(START - timedelta(days=1)).rows)
    s.now += timedelta(days=2)
    assert b.movements(START).complete


def test_split_ranges_and_truncated_history():
    s = Session()
    b = adapter(s, orders_reach_days=60)
    s.responses["account_history"] = page([], 1)
    since = START - timedelta(days=60)
    assert not b.movements(since).complete and s.calls["account_history"] == 3
    assert not b.fills(START).complete
    for name in ("positions", "order_status"):
        s.responses = {name: page([], 1)}
        with pytest.raises(ValueError):
            b.account()
    assert not b.orders(START).complete


@pytest.mark.parametrize("text,expected", [("10:00:00 am", NOW), ("12:00:30 am", START + timedelta(seconds=30)),
    ("10:00:20 AM", NOW + timedelta(seconds=20)), ("04:00:00 pm", NOW - timedelta(hours=18))])
def test_a_quote_time_without_a_date_is_never_in_the_future(text, expected):
    s = Session()
    s.responses["quote"] = wire(dict(result=dict(symbol="TEST", realtime="T", bid=4, ask=5, bid_size=1, ask_size=1,
                                                 quote_time=text)))
    assert adapter(s).quotes(["TEST"])["TEST"].at == expected


def test_only_cash_that_settled_counts():
    s = Session()
    s.fields = dict(non_margin_buying_power=900)
    b = adapter(s)
    assert b.account().cash["USD"].settled == 900
    s.fields = dict(non_margin_buying_power=4000)
    b.submit(replace(BUY, side="sell"), "")
    s.fill(3)
    assert b.account().cash["USD"].settled == 1000 - 12
    s.now += timedelta(days=1)
    assert b.account().cash["USD"].settled == 1000
    s.orders[0]["duration"] = "1"
    assert b.account().cash["USD"].settled == 1000 - 12


def test_quotes_and_raw_closes():
    s = Session()
    b = adapter(s)
    q = b.quotes(["ABSENT", "TEST", "LATE"])
    assert set(q) == {"TEST"}
    r = q["TEST"]
    assert (r.at, r.source, r.bid, r.ask, r.bid_size, r.ask_size, r.halted) == (NOW, "feed", 4, 4, 300, 200, False)
    b.daily = lambda symbol, day: [dict(date="2026-12-08", close=10, volume=0),
                                  dict(date="2026-12-07", close="8.15", adjClose=4, volume=20),
                                  dict(date="2026-12-09", close=4, volume=30)]
    assert closes(b, NOW.date(), ["TEST"]) == {"TEST": D("8.15")}
    with pytest.raises(ValueError):
        closes(b, NOW.date().replace(day=1), ["TEST"])


@pytest.mark.parametrize("change", [dict(quantity=D("1.5")), dict(quantity=D(0)), dict(kind="market"),
    dict(limit=None), dict(limit=D("NaN")), dict(side="short"), dict(symbol="OPTION:TEST")])
def test_invalid_order_never_sent(change):
    s = Session()
    assert adapter(s).submit(replace(BUY, **change), "") == Answer("rejected")
    assert not s.calls


@pytest.mark.parametrize("failure", [TimeoutError("private"), wire({"error": "private"}), wire({}), wire("login", 503)])
def test_failed_preview(failure):
    s = Session()
    s.responses["preview"] = failure
    assert adapter(s).submit(BUY, "") == Answer("rejected")
    assert s.calls == {"preview": 1}


@pytest.mark.parametrize("failure,expected", [
    (TimeoutError("private"), "unknown"), (wire({"error": "private"}), "unknown"),
    (wire({"error": ""}), "unknown"), (wire("login"), "unknown"), (wire("", 502), "unknown"),
    (wire("", 307), "unknown"), (wire("", 403), "rejected"), (wire("", 422), "rejected")])
def test_uncertain_writes_are_never_repeated(failure, expected):
    s = Session()
    s.responses = {"place": failure, "cancel_order": failure}
    b = adapter(s)
    assert b.submit(BUY, "") == Answer(expected)
    assert s.calls == {"preview": 1, "place": 1}
    assert b.cancel("1") == Answer(expected)
    assert s.calls == {"preview": 1, "place": 1, "cancel_order": 1}


def test_probe_whitelist():
    from firstrade import urls
    from scripts.probe_portfolio_broker import _readonly

    s = Session()
    safe = _readonly(s, {})
    for method, url, redirects in [("post", urls.order_list(KEY), False), ("get", urls.order(), False),
                                    ("get", "https://example.invalid/private/balances", False),
                                    ("get", urls.account_balances(KEY), True)]:
        with pytest.raises(ValueError):
            safe._request(method, url, timeout=10, allow_redirects=redirects)
    assert not s.calls


@pytest.mark.parametrize("settled", [True, False])
def test_probe_masks_fields_and_labels_even_if_settlement_missing(monkeypatch, settled):
    from scripts import probe_portfolio_broker as probe

    s = Session()
    adapter(s).submit(replace(BUY, quantity=D(1)), "")
    s.fill(1)
    s.orders[0]["remark"] = "private"
    s.cash = D("7.99")
    s.history = [trade(), tx("ACH DEPOSIT", 2, description="ACH private TEST 123")]
    if not settled: s.responses["balances"] = wire(dict(result=dict(cash_balance=s.cash, buying_power=100)))
    s.calls.clear()
    s.writes.clear()
    monkeypatch.setattr(probe.ft, "PortfolioBroker", lambda session, key, cfg: PortfolioBroker(session, key, cfg, now=lambda: NOW + timedelta(days=1)))
    out = probe.probe(s, KEY, Settings(), ["TEST"], {"USD": "10"}, {}, "private")
    raw = json.dumps(out)
    assert all(t not in raw for t in ("TEST", "private", "PRIVATE", KEY, "7.99", "USD"))
    assert out["completed"] is out["cash_exact"] is out["reads_equal"] is settled
    assert out["power_present"] is settled
    assert out["fields"]["balances"]["cash_balance"] == ["str"]
    assert out["fields"]["orders"]["filled_quantity"] == ["int"]
    assert out["fields"]["history"]["report_date"] == ["str"]
    assert out["oldest_order_days"] == 1 and out["states"] == {"filled": 1}
    assert out["movement_ids_equal"] and out["all_quotes_realtime"] and not out["quote_status"]
    assert not out["same_day_trade_row"] and out["charges_present"] and out["remark_echoed"]
    assert "ACH DEPOSIT ACH * * #" in out["names"]
    assert not out["order_id_present"] and not out["trade_times"] and not out["trade_fee_fields"]
    assert not s.writes and set(out["calls"]) == set(out["seconds"]) == set(probe.PATHS.values())


def test_probe_names_every_outcome_without_the_text():
    from scripts import probe_portfolio_broker as probe

    s = Session()
    s.responses.update(balances=wire(dict(error="private reason"), 401), positions=wire(dict(error=None, items=[])),
                       order_status=wire("<html>private</html>", 502))
    out = probe.probe(s, KEY, Settings(), ["TEST"], {}, {})
    assert out["outcomes"] == {"balances": [401, "str"], "positions": [200, "NoneType"],
                               "orders": [502, "no_json"], "history": [200, ""]}
    assert not out["completed"] and "private" not in json.dumps(out)


def test_probe_values_hold_no_amount_date_or_name():
    from scripts import probe_portfolio_broker as probe

    s = Session()
    s.positions = [holding(3, kind=1) | dict(market_value=D(12), purchase_date="2026-01-02", company_name="Private")]
    s.fields = dict(non_margin_buying_power=s.cash, total_account_value=s.cash + 12, margin_balance=0)
    s.history = [tx("ACH DEPOSIT", 2, description="private 123")]
    out = probe.probe(s, KEY, Settings(), ["TEST"], {}, {})
    assert out["cash"] == {"power": "equal", "value_is_cash_plus_holdings": True}
    assert out["values"]["positions"] == {"sec_type": ["1"], "quantity": ["plus"],
                                          "purchase_date": ["9999-99-99"]}
    assert out["values"]["balances"]["margin_balance"] == ["zero"]
    assert out["older"]["rows"] and out["older"]["names"] == ["ACH DEPOSIT * #"]
    out.pop("seconds")  # Measured durations can contain any digits.
    assert all(t not in json.dumps(out).lower() for t in ("private", "2026", "1000"))


def test_trades_are_never_movements_even_when_the_order_is_gone():
    s = Session()
    b = adapter(s)
    b.submit(replace(BUY, quantity=D(1)), "")
    s.fill(1)
    s.history = [trade()]
    s.now += timedelta(days=1)
    assert not b.fills(START + timedelta(days=1)).rows
    assert b.movements(START).complete and not b.movements(START).rows
    s.history.append(trade(amount="-4.02"))
    assert b.fills(START).rows[0].fee is None and not b.movements(START).rows
    s.history.pop()
    s.orders.clear()
    s.now += timedelta(days=9)
    assert b.movements(START).complete and not b.movements(START).rows


def test_rounded_average_price_keeps_the_cash_exact():
    s = Session()
    b = adapter(s)
    b.submit(BUY, "")
    s.fill(3, "4.01")
    s.history = [trade(price=p, amount="-" + p) for p in ("4.01", "4.01", "4.02")]
    s.now += timedelta(days=1)
    fill, = b.fills(START).rows
    assert fill.quantity * fill.price + fill.fee == D("12.04")


def test_unknown_symbol_does_not_hide_other_quotes():
    s = Session()
    request = s._request

    def answer(method, url, **kwargs):
        return wire({"error": "private"}) if "GONE" in url else request(method, url, **kwargs)

    s._request = answer
    assert set(adapter(s).quotes(["GONE", "TEST"])) == {"TEST"}
    s.responses["quote"] = wire("login page")
    with pytest.raises(ValueError, match="broker_read_failed"):
        adapter(s).quotes(["TEST"])


def test_missing_quote_field_and_missing_order_id():
    s = Session()
    s.responses["quote"] = wire(dict(result=dict(symbol="TEST", realtime="T", bid=4)))
    with pytest.raises(ValueError, match="broker_read_failed"):
        adapter(s).quotes(["TEST"])
    s.responses["place"] = wire(dict(error="", order_id=None))
    assert adapter(s).submit(BUY, "") == Answer("unknown")
    assert s.calls["place"] == 1


def test_charge_waits_for_all_rows_of_a_closed_day():
    s = Session()
    b = adapter(s)
    for qty, price in [(1, "4"), (2, "4.5")]:
        b.submit(replace(BUY, quantity=D(qty)), "")
        s.fill(qty, price)
    s.history = [trade(), trade(price="4.2", amount="-4.22")]
    s.now += timedelta(days=1)
    assert [f.fee for f in b.fills(START).rows] == [None, None]
    s.history.append(trade(price="4.8", amount="-4.81"))
    assert [f.fee for f in b.fills(START).rows] == [0, D("0.04")]
    assert not b.movements(START).rows


def test_an_open_order_can_trade_on_a_later_day():
    s = Session()
    b = adapter(s)
    for _ in range(2):
        b.submit(replace(BUY, quantity=D(1)), "")
    s.orders[0]["duration"] = "1"
    s.fill(1)
    s.history = [trade()]
    s.now += timedelta(days=1)
    later = str(s.now.date())
    s.orders[0].update(filled_quantity=1, avg_price="4", status="Filled")
    s.history.append(trade(amount="-4.03") | {"report_date": later})
    assert [f.fee for f in b.fills(START).rows] == [None, D("0.01")]  # The charge of a closed day stays.
    s.now += timedelta(days=1)
    assert [f.fee for f in b.fills(START).rows] == [D("0.03"), D("0.01")]


def test_actual_sdk_request_path_disables_debug(monkeypatch, caplog, capsys):
    from http.client import HTTPConnection

    from firstrade.account import FTSession

    session = FTSession.__new__(FTSession)
    session.debug = True
    calls = []

    def send(method, url, **kwargs):
        calls.append(method)
        logging.getLogger("urllib3.connectionpool").debug("private %s", url)
        assert HTTPConnection.debuglevel == 0 and not kwargs["allow_redirects"]
        return wire("private login page")

    monkeypatch.setattr(HTTPConnection, "debuglevel", 1)
    session.session = SimpleNamespace(request=send)
    with caplog.at_level(logging.DEBUG), pytest.raises(ValueError, match="^broker_read_failed$"):
        PortfolioBroker(session, KEY).quotes(["TEST"])
    assert not session.debug and calls == ["get"]
    assert not capsys.readouterr().out and not caplog.text


def test_probe_keeps_schema_when_order_time_unknown(monkeypatch):
    from scripts import probe_portfolio_broker as probe

    s = Session()
    s.positions = [holding(1)]
    s.orders = [dict(status="Executed", other_timestamp="private")]
    s.history = [trade() | dict(transaction_id="private", commission="private", trade_time="private")]
    monkeypatch.setattr(probe.ft, "PortfolioBroker", lambda session, key, cfg: PortfolioBroker(session, key, cfg, now=lambda: NOW))
    out = probe.probe(s, KEY, Settings(), ["LATE"], {}, {})
    assert not out["completed"] and not out["all_quotes_realtime"]
    assert out["trade_ids"] and out["trade_fee_fields"] and out["trade_times"]
    assert out["fields"]["orders"]["other_timestamp"] == ["str"]
    assert out["values"]["orders"] == {"status": ["Executed"]}
    assert out["fields"]["positions"]["quantity"] == ["int"]
    assert "private" not in json.dumps(out)
