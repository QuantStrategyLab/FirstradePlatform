"""Firstrade evidence and single-attempt writes on an already authenticated session."""

import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D
from functools import lru_cache, wraps
from hashlib import sha256
from http.client import HTTPConnection
from zoneinfo import ZoneInfo

from firstrade import urls
from quant_platform_kit.portfolio_book.broker import (
    Account, Answer, Capabilities, Cash, Fill, History, Movement, Order, OrderRecord, Position, Quote,
)
from quant_platform_kit.portfolio_book.reconciliation import FINAL

# Balances, positions, history and quotes as read at the real API on 2026-12-29. Order rows are
# provisional until the account shows one. No recursive lookup or fallback to similarly named fields.
ERROR, RESULT, ITEMS, ALL = "error", "result", "items", "total"
TOTAL, POWER = "cash_balance", "non_margin_buying_power"
SYMBOL, SECURITY, QTY = "symbol", "sec_type", "quantity"
SHARE = 1  # Stocks and funds. Everything else keeps its code in the name.
ID, ENTERED, STATUS, DONE, AVG = "order_id", "entered_time", "status", "filled_quantity", "avg_price"
SIDE, TYPE, LIMIT, DURATION = "transaction", "price_type", "limit_price", "duration"
SIDES = {"B": "buy", "S": "sell"}
DAY_LIMIT = {TYPE: "2", DURATION: "0"}
PRICE_TYPES = {"1", "2", "3", "4", "5", "6"}
PREVIEW, STAGE, ACCOUNT, SHARES, INSTRUCTIONS = "preview", "stage", "account", "shares", "instructions"
STATES = {"WORKING": "working", "SUBMITTED": "working", "PARTIALLYFILLED": "working",
          "PENDINGCANCEL": "working", "FILLED": "filled", "CANCELED": "cancelled",
          "REPLACED": "cancelled", "EXPIRED": "expired", "REJECTED": "rejected"}
DAY, LABEL, DESC, AMOUNT, TXID = "report_date", "trans_str", "description", "amount", "transaction_id"
TRADES = {"BOUGHT": "buy", "SOLD": "sell"}
KINDS = {"TAX": "tax", "WITHHELD": "tax", "WITHHOLDING": "tax", "FEE": "fee", "INTEREST": "interest",
         "DIVIDEND": "dividend", "DEPOSIT": "deposit", "WITHDRAWAL": "withdrawal"}
REAL, REALTIME, STAMP, CLOCK = "realtime", "T", "quote_time", "%I:%M:%S %p"
BOOK = ("bid", "ask", "bid_size", "ask_size")
TRANSFERS = {"ACH", "WIRE"}
ZERO = D(0)


@dataclass(frozen=True)
class Settings:
    currency: str = "USD"
    timezone: str = "America/New_York"
    calendar: str = "NYSE"
    source: str = "firstrade"
    max_pending_fee: D = ZERO
    orders_reach_days: int = 1
    history_days: int = 30
    timeout: int = 10

def _read(fn):
    @wraps(fn)
    def safe(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            pass
        raise ValueError("broker_read_failed")
    return safe

def _number(value):
    n = D(str(value))
    if not n.is_finite(): raise ValueError
    return n

def _json(response):
    return json.loads(response.text, parse_float=D, parse_constant=_number)

def _id(value):
    if type(value) not in (str, int) or not value or not str(value).strip(): raise ValueError
    return str(value)

def _time(value, zone):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None: raise ValueError
    return at.astimezone(zone)

def _clock(value, now):
    """A quote has a New York time of day without a date: the latest one that is not in the future."""
    at = datetime.combine(now.date(), datetime.strptime(value.upper(), CLOCK).time(), now.tzinfo)
    return at if at <= now + timedelta(minutes=1) else at - timedelta(days=1)

def _items(body):
    """Rows of one answer and whether it holds all of them."""
    rows = body[ITEMS]
    if not isinstance(rows, list): raise ValueError
    return rows, body[ALL] == len(rows)

def _unsettled(pairs, today):
    """Proceeds of today's sales settle on the next session. An order that stays open has no trade date."""
    return sum((done * price for r, done, price in pairs
                if r.order.side == "sell" and (r.at.date() == today or r.order.kind == "other")), ZERO)

@lru_cache(maxsize=2)
def _previous(day, calendar):
    import pandas_market_calendars as calendars
    return calendars.get_calendar(calendar).valid_days(day - timedelta(days=30), day - timedelta(days=1))[-1].date()

def _order(row, currency, zone):
    status = STATES.get(row[STATUS].upper(), "unknown")
    size, done = _number(row[QTY]), _number(row[DONE])
    if not 0 <= done <= size or size <= 0 or status == "filled" and done != size: raise ValueError
    if row[TYPE] not in PRICE_TYPES: raise ValueError
    limit = _number(row[LIMIT]) if row[TYPE] == DAY_LIMIT[TYPE] else None
    if limit is not None and limit <= 0: raise ValueError
    kind = "limit" if limit is not None and row[DURATION] == DAY_LIMIT[DURATION] else "other"
    order = Order(_id(row[SYMBOL]), SIDES[row[SIDE]], size, limit, kind)
    record = OrderRecord(_id(row[ID]), _time(row[ENTERED], zone), order, currency, status,
                         done if status in FINAL else ZERO)
    price = _number(row[AVG]) if done else ZERO
    if done and price <= 0: raise ValueError
    return record, done, price

def _movement(row, at, currency, seen):
    amount = _number(row[AMOUNT])
    words = set(re.findall("[A-Z]+", (row[LABEL] + " " + row[DESC]).upper()))
    kind = next((k for word, k in KINDS.items() if word in words), "other")
    if kind == "other" and words & TRANSFERS: kind = "deposit" if amount > 0 else "withdrawal"
    if kind in ("deposit", "withdrawal") and (not amount or row[SYMBOL] or (amount > 0) != (kind == "deposit")):
        kind = "other"
    key = row.get(TXID)
    if not key:
        stamp = json.dumps(row, sort_keys=True, default=str)
        seen[stamp] += 1
        key = sha256(f"{stamp}/{seen[stamp]}".encode()).hexdigest()
    symbol = (row[SYMBOL] or None) if kind == "dividend" else None
    return Movement(_id(key), at, currency, amount, kind, symbol)

def _charge(fees, side, found, rows):
    """Book the whole charge on the last order and zero on the others, once all their shares are traded."""
    if (not found or not rows or any(r.status not in FINAL for r, _, _ in found)
            or sum(abs(_number(row[QTY])) for row in rows) != sum(qty for _, qty, _ in found)):
        return False
    gross = sum(qty * price for _, qty, price in found)
    net = sum(_number(row[AMOUNT]) for row in rows)
    fees.update({r.id: ZERO for r, _, _ in found})
    fees[max(found, key=lambda pair: (pair[0].at, pair[0].id))[0].id] = (gross if side == "sell" else -gross) - net
    return True

def _fees(orders, trades, today):
    """Compare each closed day of a fund and side by itself. An order that stayed open can trade on a
    later day: it waits, and the days after it are added until the shares match."""
    fees, waiting = {}, {}
    for key in sorted(k for k in orders.keys() | trades.keys() if k[2] < today):
        found, rows = orders.get(key, []), trades.get(key, [])
        if _charge(fees, key[1], found, rows): continue
        if _charge(fees, key[1], [f for f in found if f[0].order.kind != "other"], rows):
            found, rows = [f for f in found if f[0].order.kind == "other"], []
        old, past = waiting.pop(key[:2], ([], []))
        found, rows = old + found, past + rows
        if found and not _charge(fees, key[1], found, rows): waiting[key[:2]] = found, rows
    return fees


class PortfolioBroker:
    def __init__(self, session, account, settings=Settings(), *, now=lambda: datetime.now(timezone.utc), daily=None):
        self.session, self.key, self.cfg = session, account, settings
        self.session.debug = False
        self.zone, self.now, self.daily = ZoneInfo(settings.timezone), now, daily
        self.capabilities = Capabilities(False, "next_day", D(1), frozenset({"limit"}),
            frozenset({*KINDS.values(), "other"}), False, _number(settings.max_pending_fee))

    def _request(self, url, data=None):
        # The SDK debug switch also enables http.client tracing. urllib3 logs query strings.
        trace, HTTPConnection.debuglevel = HTTPConnection.debuglevel, 0
        log = logging.getLogger("urllib3.connectionpool")
        prior, log.disabled = log.disabled, True
        try:
            return self.session._request("get" if data is None else "post", url=url, data=data,
                                         timeout=self.cfg.timeout, allow_redirects=False)
        finally:
            log.disabled, HTTPConnection.debuglevel = prior, trace

    def _get(self, url):
        response = self._request(url)
        if response.status_code != 200: raise ValueError
        body = _json(response)
        if isinstance(body, dict) and body.get(ERROR, "") != "": raise ValueError
        return body

    def _orders(self):
        rows, whole = _items(self._get(urls.order_list(self.key)))
        pairs = [_order(r, self.cfg.currency, self.zone) for r in rows]
        if len({r.id for r, _, _ in pairs}) != len(rows): raise ValueError
        return pairs, whole

    @_read
    def account(self) -> Account:
        b = self._get(urls.account_balances(self.key))[RESULT]
        total, power = _number(b[TOTAL]), _number(b[POWER])
        rows, whole = _items(self._get(urls.account_positions(self.key)))
        pairs, listed = self._orders()
        if not whole or not listed: raise ValueError
        held, frozen, positions = Counter(), ZERO, {}
        for r, done, _ in pairs:
            if r.status in FINAL: continue
            order = r.order
            remaining = order.quantity - done
            if order.side == "sell": held[order.symbol] += remaining
            else: frozen += remaining * order.limit if order.limit else max(total, ZERO)
        for row in rows:
            qty = _number(row[QTY])
            symbol = ("SHORT:" if qty < 0 else "") + ("" if row[SECURITY] == SHARE else f"TYPE{row[SECURITY]}:") + _id(row[SYMBOL])
            if symbol in positions: raise ValueError
            positions[symbol] = Position(qty, max(ZERO, qty - held[symbol]))
        settled = min(total, power) - _unsettled(pairs, self.now().astimezone(self.zone).date())
        return Account({self.cfg.currency: Cash(total, settled, frozen)}, positions)

    def _floor(self):
        today = self.now().astimezone(self.zone).date()
        return datetime.combine(today - timedelta(days=self.cfg.orders_reach_days), time.min, self.zone)

    @_read
    def orders(self, since) -> History[OrderRecord]:
        pairs, whole = self._orders()
        rows = tuple(r for r, _, _ in pairs if r.at >= since)
        complete = whole and since >= self._floor()
        closed = _previous(self.now().astimezone(self.zone).date(), self.cfg.calendar) if complete else None
        return History(rows, complete, closed)

    def _history(self, since):
        start, end = since.astimezone(self.zone).date(), self.now().astimezone(self.zone).date()
        rows, complete = [], True
        if self.cfg.history_days < 1: raise ValueError
        while start <= end:
            stop = min(end, start + timedelta(days=self.cfg.history_days - 1))
            page, whole = _items(self._get(urls.account_history(self.key, "cust", [str(start), str(stop)])))
            complete &= whole
            for row in page:
                day = date.fromisoformat(row[DAY])
                if not start <= day <= stop: raise ValueError
                rows.append((datetime.combine(day, time.min, self.zone), row))
            start = stop + timedelta(days=1)
        return rows, complete

    @_read
    def fills(self, since) -> History[Fill]:
        pairs, whole = self._orders()
        rows, complete = self._history(since)
        orders, trades = defaultdict(list), defaultdict(list)
        for r, qty, price in pairs:
            if qty and r.at.date() >= since.astimezone(self.zone).date(): orders[r.order.symbol, r.order.side, r.at.date()].append((r, qty, price))
        for at, row in rows:
            if side := TRADES.get(row[LABEL].upper()): trades[row[SYMBOL], side, at.date()].append(row)
        fees = _fees(orders, trades, self.now().astimezone(self.zone).date())
        fills = tuple(Fill("fill:" + r.id, r.at, r.id, qty, price, fees.get(r.id))
                      for r, qty, price in pairs if r.filled and r.at >= since)
        return History(fills, complete and whole and since >= self._floor())

    @_read
    def movements(self, since) -> History[Movement]:
        # Trades are never movements. One without an order shows up as a joint cash and share difference.
        rows, complete = self._history(since)
        seen = Counter()
        moves = tuple(_movement(row, at, self.cfg.currency, seen) for at, row in rows
                      if at >= since and row[LABEL].upper() not in TRADES)
        if len({m.id for m in moves}) != len(moves): raise ValueError
        return History(moves, complete)

    @_read
    def quotes(self, symbols) -> dict[str, Quote]:
        result = {}
        for symbol in symbols:
            response = self._request(urls.quote(self.key, symbol))
            if response.status_code != 200: raise ValueError
            q = _json(response).get(RESULT)  # An unknown symbol answers with an error and no result.
            if not q or q[SYMBOL] != symbol or q[REAL] != REALTIME: continue
            result[symbol] = Quote(*(_number(q[k]) for k in BOOK), _clock(q[STAMP], self.now().astimezone(self.zone)),
                                   self.cfg.source, False)  # A halt has no field. The quote then stops or loses a side.
        return result

    def _write(self, url, data, cancel=None):
        try:
            response = self._request(url, data)
            if response.status_code in (400, 401, 403, 422): return Answer("rejected")
            if response.status_code == 200:
                body = _json(response)
                key = _id(body[ID])
                if body[ERROR] == "" and (cancel is None or cancel == key): return Answer("accepted", key)
        except Exception:
            pass
        return Answer("unknown")

    def submit(self, order: Order, tag: str) -> Answer:
        try:
            if not (order.kind == "limit" and order.symbol and ":" not in order.symbol
                    and isinstance(order.limit, D) and order.limit.is_finite() and order.limit > 0
                    and isinstance(order.quantity, D) and order.quantity == int(order.quantity) > 0):
                return Answer("rejected")
            side = {v: k for k, v in SIDES.items()}[order.side]
            data = DAY_LIMIT | {ACCOUNT: self.key, SYMBOL: order.symbol, SIDE: side, SHARES: int(order.quantity),
                                INSTRUCTIONS: "0", LIMIT: format(order.limit, "f"), PREVIEW: "true"}
            response = self._request(urls.order(), data)
            if response.status_code != 200 or _json(response)[ERROR] != "":
                return Answer("rejected")
        except Exception:
            return Answer("rejected")
        return self._write(urls.order(), data | {PREVIEW: "false", STAGE: "P"})

    def cancel(self, id: str) -> Answer:
        return self._write(urls.cancel_order(), {ID: id}, id) if id else Answer("rejected")


@_read
def closes(broker: PortfolioBroker, day, symbols) -> dict[str, D]:
    result = {}
    for symbol in symbols:
        rows = {date.fromisoformat(r["date"][:10]): _number(r["close"]) for r in broker.daily(symbol, day)
                if _number(r["volume"]) > 0}
        result[symbol] = rows[max(d for d in rows if d <= day)]
        if result[symbol] <= 0: raise ValueError
    return result
