"""Read-only Firstrade external cash-flow classifier and Console sync helper."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

EXTERNAL_FLOW_SCHEMA_VERSION = "external_flow.v2"
ACCOUNT_EXTERNAL_FLOW_SCHEMA_VERSION = "account_external_flow.v1"
FIRSTRADE_EXTERNAL_FLOW_SOURCE = "firstrade_history"
USER_AGENT = "QSL-Firstrade-ExternalFlow/1.0"

_EXCLUDED_TOKENS = (
    "BOUGHT",
    "SOLD",
    "BUY",
    "SELL",
    "DIVIDEND",
    "REINVEST",
    "INTEREST",
    "COMMISSION",
    "FEE",
    "WITHHOLDING",
    "TAX",
    "SPLIT",
    "MERGER",
    "OPTION",
    "ASSIGN",
    "EXERCISED",
    "EXPIRED",
    "JOURNAL",
    "ADR",
    "SWEEP",
)
_EXTERNAL_KEYWORDS = (
    "ACH",
    "WIRE",
    "DEPOSIT",
    "WITHDRAW",
    "FUNDS RECEIVED",
    "FUNDS SENT",
    "MONEYLINK",
    "BANK TRANSFER",
    "ELECTRONIC FUND",
    "CHECK RECEIVED",
    "CHECK DEPOSIT",
    "CHECK WITHDRAW",
    "TRANSFER IN",
    "TRANSFER OUT",
)
_DEPOSIT_ONLY_HINTS = ("DEPOSIT", "FUNDS RECEIVED", "TRANSFER IN", "WIRE IN", "ACH IN", "ACH CREDIT")
_WITHDRAWAL_ONLY_HINTS = ("WITHDRAW", "FUNDS SENT", "TRANSFER OUT", "WIRE OUT", "ACH OUT", "ACH DEBIT")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, "redirect_refused", headers, fp)


def _format_decimal(value: Decimal) -> str:
    normalized = value.quantize(Decimal("0.01")) if value == value.quantize(Decimal("0.01")) else value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"", "-0"} else text


def _parse_report_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    for pattern, fmt in (
        (r"\d{4}-\d{2}-\d{2}", "%Y-%m-%d"),
        (r"\d{4}/\d{2}/\d{2}", "%Y/%m/%d"),
        (r"\d{8}", "%Y%m%d"),
    ):
        if re.fullmatch(pattern, text):
            try:
                return datetime.strptime(text, fmt).date().isoformat()
            except ValueError:
                return None
    return None


def _parse_amount(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    cleaned = str(value).strip().replace(",", "").replace("$", "")
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() and dec != 0 else None


def classify_firstrade_history_row(
    row: Mapping[str, Any],
    *,
    account_hash: str,
) -> dict[str, Any] | None:
    """Classify one Firstrade account_history row into an external_flow.v2 record or None."""
    if not isinstance(row, Mapping):
        return None
    # Security-linked rows (trades, dividends, splits, corporate actions) are never external cash flows.
    if str(row.get("symbol") or "").strip():
        return None

    trans_str = str(row.get("trans_str") or "").strip()
    description = str(row.get("description") or "").strip()
    combined = f"{trans_str} {description}".upper()
    if not combined.strip():
        return None
    if any(tok in combined for tok in _EXCLUDED_TOKENS):
        return None
    if not any(kw in combined for kw in _EXTERNAL_KEYWORDS):
        return None

    effective_date = _parse_report_date(row.get("report_date"))
    if effective_date is None:
        return None

    amount = _parse_amount(row.get("amount"))
    if amount is None:
        return None

    is_deposit_hint = any(h in combined for h in _DEPOSIT_ONLY_HINTS)
    is_withdrawal_hint = any(h in combined for h in _WITHDRAWAL_ONLY_HINTS)
    if is_deposit_hint and not is_withdrawal_hint and amount <= 0:
        return None
    if is_withdrawal_hint and not is_deposit_hint and amount >= 0:
        return None

    flow_type = "deposit" if amount > 0 else "withdrawal"
    amount_text = _format_decimal(amount)
    source_ref = hashlib.sha256(
        f"{FIRSTRADE_EXTERNAL_FLOW_SOURCE}\0{account_hash}\0{effective_date}\0{amount_text}\0{trans_str}\0{description}".encode("utf-8")
    ).hexdigest()
    return {
        "source_ref": source_ref,
        "type": flow_type,
        "amount": amount_text,
        "effective_date": effective_date,
        "settlement_date": None,
        "transfer_ref": None,
    }


def build_firstrade_external_flow_payload(
    history_payload: Mapping[str, Any],
    *,
    target_id: str,
    source_binding_id: str,
    account_scope: str,
    account_selector: str,
    account_id: str,
    period_start: str,
    period_end: str,
) -> dict[str, Any]:
    """Build Console account_external_flow.v1 + external_flow.v2 payload from Firstrade account_history."""
    start_d = date.fromisoformat(period_start)
    end_d = date.fromisoformat(period_end)
    if end_d < start_d or (end_d - start_d) > timedelta(days=30):
        raise ValueError("external_flow_window_invalid")

    if not isinstance(history_payload, Mapping):
        raise ValueError("invalid_history_payload")
    if history_payload.get("error") not in (None, "", False):
        raise ValueError("history_provider_error")

    raw_items = history_payload.get("items")
    if raw_items is None:
        raw_items = []
    if not isinstance(raw_items, list):
        raise ValueError("invalid_history_items")

    acct_hash = hashlib.sha256(str(account_id or "").strip().encode("utf-8")).hexdigest()
    by_ref: dict[str, dict[str, Any]] = {}
    for row in raw_items:
        rec = classify_firstrade_history_row(row, account_hash=acct_hash)
        if rec is None:
            continue
        eff_d = date.fromisoformat(rec["effective_date"])
        if start_d <= eff_d <= end_d:
            by_ref[rec["source_ref"]] = rec

    records = sorted(by_ref.values(), key=lambda r: r["source_ref"])
    return {
        "schema_version": ACCOUNT_EXTERNAL_FLOW_SCHEMA_VERSION,
        "target_id": target_id,
        "source_binding_id": source_binding_id,
        "account_scope": str(account_scope or "").strip(),
        "account_selector": str(account_selector or "default").strip() or "default",
        "externalFlow": {
            "schema_version": EXTERNAL_FLOW_SCHEMA_VERSION,
            "windows": [{
                "currency": "USD",
                "date": period_end,
                "period_start": period_start,
                "period_end": period_end,
                "coverage": "reported",
                "source": FIRSTRADE_EXTERNAL_FLOW_SOURCE,
                "time_precision": "date",
                "records": records,
            }],
        },
    }


def derive_external_flow_sync_url(account_facts_sync_url: str) -> str:
    parsed = urllib.parse.urlparse(str(account_facts_sync_url or "").strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("invalid_sync_url")
    return f"https://{parsed.netloc}/api/account-facts/external-flow/sync"


def publish_firstrade_external_flows(
    payload: Mapping[str, Any],
    *,
    sync_url: str,
    sync_token: str,
    opener: Any = None,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    token = str(sync_token or "").strip()
    if not token:
        return {"ok": False, "status": "missing_sync_token"}
    endpoint = derive_external_flow_sync_url(sync_url)
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    http_opener = opener if opener is not None else urllib.request.build_opener(_NoRedirect())
    try:
        with http_opener.open(req, timeout=max(1.0, min(float(timeout_seconds), 30.0))) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(16384)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        return {"ok": False, "status": f"http_{code}"}
    except Exception:
        return {"ok": False, "status": "unreachable"}

    if status != 200:
        return {"ok": False, "status": f"http_{status}"}
    try:
        ack = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"ok": False, "status": "invalid_ack"}
    if not isinstance(ack, dict) or ack.get("ok") is not True or ack.get("stored") is not True:
        return {"ok": False, "status": "invalid_ack"}
    return {
        "ok": True,
        "status": "unchanged" if ack.get("unchanged") is True else "published",
        "window_count": ack.get("window_count"),
        "record_count": ack.get("record_count"),
    }


def sync_firstrade_external_flows_best_effort(
    client: Any,
    *,
    account_id: str,
    config: Any,
    account_scope: str,
    now: datetime | None = None,
    opener: Any = None,
) -> dict[str, Any]:
    """Read-only, non-fatal external cash-flow sync using an already-connected Firstrade client."""
    reader = getattr(client, "get_account_history_read_only", None)
    if not callable(reader):
        return {"ok": False, "status": "history_reader_unavailable"}
    now_dt = now if now is not None else datetime.now(timezone.utc)
    end_d = now_dt.date()
    start_d = end_d - timedelta(days=30)
    try:
        history_payload = reader(account_id, start_d.isoformat(), end_d.isoformat())
        payload = build_firstrade_external_flow_payload(
            history_payload,
            target_id=str(getattr(config, "target_id", "")),
            source_binding_id=str(getattr(config, "source_binding_id", "")),
            account_scope=account_scope,
            account_selector="default",
            account_id=account_id,
            period_start=start_d.isoformat(),
            period_end=end_d.isoformat(),
        )
        return publish_firstrade_external_flows(
            payload,
            sync_url=str(getattr(config, "sync_url", "")),
            sync_token=str(getattr(config, "sync_token", "")),
            opener=opener,
        )
    except Exception as exc:
        return {"ok": False, "status": f"error_{type(exc).__name__}"}
