"""Read-only schema and portfolio evidence checks on a supplied Firstrade session."""

import re
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlsplit

from firstrade import urls
from quant_platform_kit.portfolio_book.evidence import cash_exact, load, movements_repeat
from quant_platform_kit.portfolio_book.journal import State
from quant_platform_kit.portfolio_book.reconciliation import _read

from firstrade_platform.application import portfolio_broker as ft

ORIGIN = urlsplit(urls.account_balances(""))[:2]
PATHS = {"/private/balances": "balances", "/private/positions": "positions",
         "/private/order_status": "orders", "/private/account_history": "history", "/public/quote": "quotes"}
WORDS = set("ACH CASH JOURNAL WIRE TRANSFER RECEIPT DEPOSIT WITHDRAWAL DIVIDEND DIVIDENDS DIV QUALIFIED "
            "NON FOREIGN TAX WITHHELD WITHHOLDING INTEREST CREDIT DEBIT FEE FEES BUY SELL BOUGHT SOLD REINVESTMENT".split())


def _outcome(response):
    """HTTP status and the shape of the error field, never its text."""
    try:
        body = ft._json(response)
    except ValueError:
        return [response.status_code, "no_json"]
    error = body.get(ft.ERROR, "absent") if isinstance(body, dict) else "list"
    return [response.status_code, error if error in ("", "absent", "list") else type(error).__name__]


def _readonly(session, out):
    session.debug = False
    calls, seconds, outcomes = Counter(), Counter(), {}
    out.update(calls=calls, seconds=seconds, outcomes=outcomes)

    def read(method, url, *, timeout, allow_redirects, data=None):
        parsed = urlsplit(url)
        if (method != "get" or parsed[:2] != ORIGIN or parsed.path not in PATHS
                or allow_redirects is not False or data is not None):
            raise ValueError("broker_read_failed")
        name = PATHS[parsed.path]
        start = monotonic()
        calls[name] += 1
        try:
            response = session._request("get", url=url, timeout=timeout, allow_redirects=False, data=None)
            outcomes[name] = _outcome(response)
            return response
        finally:
            seconds[name] += round(monotonic() - start, 4)

    return SimpleNamespace(_request=read)


def _fields(rows, symbols):
    fields = defaultdict(set)
    for row in rows:
        for name, value in row.items():
            if re.fullmatch("[a-zA-Z_]+", name) and name.upper() not in symbols:
                fields[name].add(type(value).__name__)
    return {name: sorted(types) for name, types in fields.items()}


def _masked(row, symbols):
    text = f"{row.get(ft.LABEL, '')} {row.get(ft.DESC, '')}".upper()
    return " ".join(t if t in WORDS - symbols else "#" if t.isdigit() else "*"
                    for t in re.findall(r"[A-Z]+|[0-9]+", text))


CODES = {"sec_type", "realtime", "show_close", "status", "order_status", "transaction", "price_type", "duration",
         "side", "is_overnight", "loan", "statusCode"}
STAMPS = re.compile("(time|date)$")


def _format(text):
    """The shape of a time: digits as 9, letters as a, except the marks of a time."""
    known = {"T", "Z", "AM", "PM", "ET", "EST", "EDT"}
    words = re.sub("[A-Za-z]+", lambda m: m[0] if m[0].upper() in known else "a" * len(m[0]), text[:40])
    return re.sub("[0-9]", "9", words)


def _values(rows):
    """Short codes, the format of times with every digit masked, and only the sign of an amount."""
    values = defaultdict(set)
    for row in rows:
        for name, value in row.items():
            if name in CODES and re.fullmatch("[A-Za-z0-9_ -]{0,24}", str(value)):
                values[name].add(str(value))
            elif STAMPS.search(name) and isinstance(value, str):
                values[name].add(_format(value))
            elif isinstance(value, (int, Decimal)) and not isinstance(value, bool):
                values[name].add("zero" if value == 0 else "plus" if value > 0 else "minus")
    return {name: sorted(found) for name, found in values.items()}


def _older(broker, today):
    """Rows of the last year in periods of 30 days, only for names and formats."""
    rows, end = [], today.date()
    while len(rows) < 20 and (today.date() - end).days < 360:
        period = [str(end - timedelta(days=29)), str(end)]
        rows += broker._get(urls.account_history(broker.key, "cust", period)).get(ft.ITEMS, [])
        end -= timedelta(days=30)
    return rows


def _cash(row, rows):
    """How the balance fields relate to each other, without any amount."""
    if "non_margin_buying_power" not in row:
        return None
    cash, power = Decimal(str(row["cash_balance"])), Decimal(str(row["non_margin_buying_power"]))
    held = sum(Decimal(str(r["market_value"])) for r in rows)
    return dict(power="equal" if power == cash else "below" if power < cash else "above",
                value_is_cash_plus_holdings=abs(Decimal(str(row["total_account_value"])) - cash - held) < Decimal("1"))


def _quotes(broker, funds, symbols, out):
    quotes = [broker._get(urls.quote(broker.key, s)).get(ft.RESULT) or {} for s in funds]
    out["fields"]["quotes"], out["values"]["quotes"] = _fields(quotes, symbols), _values(quotes)
    out["quote_status"] = any(ft.HALTED in q or ft.STATUS in q for q in quotes)
    out["all_quotes_realtime"] = bool(funds) and all(q.get(ft.REAL) == ft.REALTIME for q in quotes)


def _raw(broker, today):
    """Ask every path before the first failure counts, so that one run shows all outcomes."""
    key, raw, failed = broker.key, {}, False
    period = [str(today.date() - timedelta(days=10)), str(today.date())]
    for name, url in (("balances", urls.account_balances(key)), ("positions", urls.account_positions(key)),
                      ("orders", urls.order_list(key)), ("history", urls.account_history(key, "cust", period))):
        try:
            raw[name] = broker._get(url)
        except Exception:
            failed = True
    if failed:
        raise ValueError("broker_read_failed")
    return raw


def _schema(broker, funds, today, out, expected):
    raw = _raw(broker, today)
    older = _older(broker, today)
    rows = {name: [body.get(ft.RESULT, {})] if name == "balances" else body if isinstance(body, list) else body.get(ft.ITEMS, [])
            for name, body in raw.items()}
    symbols = {str(s).upper() for s in funds} | {str(r.get(ft.SYMBOL)).upper() for group in rows.values() for r in group}
    out["fields"] = {k: _fields(v, symbols) for k, v in rows.items()}
    out["values"] = {k: _values(v) for k, v in rows.items()}
    symbols |= {str(r.get(ft.SYMBOL)).upper() for r in older}
    out["older"] = dict(rows=len(older), fields=_fields(older, symbols), values=_values(older),
                        names=sorted({_masked(r, symbols) for r in older}))
    out["cash"] = _cash(rows["balances"][0], rows["positions"])
    out["envelopes"] = {k: _fields([v], symbols) for k, v in raw.items() if isinstance(v, dict)}
    out["counts"] = {k: len(v) for k, v in rows.items() if k != "balances"}
    trades = [r for r in rows["history"] if (r.get(ft.LABEL) or "").upper() in ft.TRADES]
    remarks = {r[k] for r in rows["orders"] for k in ("remark", "tag") if r.get(k)}
    out.update(names=sorted({_masked(r, symbols) for r in rows["history"]}), trades=len(trades),
               remarks=len(remarks), remark_echoed=bool(expected and expected in remarks),
               margin="margin" in rows["balances"][0], settled_present=ft.SETTLED in rows["balances"][0],
               trade_ids=bool(trades) and all(r.get(ft.TXID) or r.get("id") for r in trades),
               order_id_present=bool(trades) and all(r.get(ft.ID) for r in trades),
               trade_fee_fields=any("fee" in k.lower() or "commission" in k.lower() for r in trades for k in r),
               trade_times=any("time" in k.lower() for r in trades for k in r),
               states=Counter(ft.STATES.get(r.get(ft.STATUS, "").upper(), "unknown") for r in rows["orders"]))
    _quotes(broker, funds, symbols, out)
    ages = [(today.date() - ft._time(r[ft.ENTERED], broker.zone).date()).days for r in rows["orders"]]
    out["oldest_order_days"] = max(ages, default=0)
    out["orders_reach_observed"] = bool(ages and max(ages) >= broker.cfg.orders_reach_days)
    out["cash_fields_differ"] = bool(out["settled_present"] and
        rows["balances"][0].get(ft.TOTAL) != rows["balances"][0][ft.SETTLED])
    return trades


def probe(session, key, settings, funds, opening, out, expected_remark=None):
    """Populate only sanitized evidence. Schema observations survive a failed contract check."""
    out.update(completed=False, cash_exact=False, opening_present=bool(opening), reads_equal=False)
    try:
        broker = ft.PortfolioBroker(_readonly(session, out), key, settings)
        today = broker.now().astimezone(broker.zone).replace(hour=0, minute=0, second=0, microsecond=0)
        trades = _schema(broker, funds, today, out, expected_remark)
        since = max(today - timedelta(days=10), broker._floor())
        state = State(since, {k: Decimal(v) for k, v in opening.items()}, {})
        orders, fills, movements = broker.orders(since), broker.fills(since), broker.movements(since)
        final, charged = load(state, broker, orders, fills, movements)
        current = {k for k in final if state.orders[k].at.date() == today.date()}
        seen = {(r[ft.SYMBOL], ft.TRADES[r[ft.LABEL].upper()], r[ft.DAY]) for r in trades}
        out["fee_dates_match"] = bool(charged) and all(
            (r.order.symbol, r.order.side, str(r.at.date())) in seen for r in orders.rows if r.id in charged)
        out.update(final_executed=len(final), charges_present=bool(final) and final <= charged,
                   executed_today=len(current), same_day_trade_row=any(r[ft.DAY] == str(today.date()) for r in trades),
                   movements=len(movements.rows), movement_ids_equal=movements_repeat(state, broker))
        out["quotes_usable"] = bool(funds) and set(broker.quotes(funds)) == set(funds)
        first = _read(state, broker)
        if not first: return
        out["reads_equal"] = first == _read(state, broker)
        load(state, broker, *first[1:])
        out["cash_exact"] = out["reads_equal"] and cash_exact(state, first[0])
        out["completed"] = True
    except Exception:
        pass
    return out
