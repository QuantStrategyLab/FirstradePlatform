"""Bucket E buy-cap and trim-alert evaluation against a unified NAV snapshot.

The snapshot is published outside this repository.  When the cap check is
required, any missing, unreadable, malformed, stale or non-positive input pauses
new Bucket E buys.  This module never emits a sell order; the trim alert is an
operator-facing signal only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

DEFAULT_BUCKET_E_BUY_CAP_RATIO = 0.10
DEFAULT_BUCKET_E_TRIM_ALERT_RATIO = 0.15
DEFAULT_BUCKET_E_TRIM_TARGET_RATIO = 0.10
DEFAULT_UNIFIED_NAV_MAX_AGE_HOURS = 192.0
UNIFIED_NAV_SCHEMA = "qsl.unified_nav.v1"
UNIFIED_NAV_CLOCK_SKEW = timedelta(minutes=5)
_MARKET_TIMEZONE = ZoneInfo("America/New_York")

URI_MISSING_REASON = "bucket_e_unified_nav_uri_missing"
UNREADABLE_REASON = "bucket_e_unified_nav_unreadable"
INVALID_REASON = "bucket_e_unified_nav_invalid"
STALE_REASON = "bucket_e_unified_nav_stale"
FUTURE_REASON = "bucket_e_unified_nav_future"
NONPOSITIVE_REASON = "bucket_e_unified_nav_nonpositive"
CAP_REACHED_REASON = "bucket_e_buy_cap_reached"
CUMULATIVE_COST_MISSING_REASON = "bucket_e_cumulative_cost_missing"
CUMULATIVE_COST_CAP_REACHED_REASON = "bucket_e_cumulative_cost_cap_reached"


@dataclass(frozen=True)
class BucketECapDecision:
    """Evaluated cap state for one Bucket E cycle."""

    active: bool
    snapshot_uri: str | None
    buy_cap_ratio: float
    trim_alert_ratio: float
    trim_target_ratio: float
    max_age_hours: float
    unified_investable_nav_usd: float | None = None
    bucket_e_value_usd: float | None = None
    current_bucket_e_ratio: float | None = None
    remaining_cap_headroom_usd: float = 0.0
    buy_paused: bool = False
    pause_reason: str | None = None
    trim_alert_triggered: bool = False
    suggested_trim_target_usd: float | None = None
    suggested_trim_excess_usd: float | None = None
    suggested_trim_shares: float | None = None
    ibit_price_usd: float | None = None
    max_cumulative_cost_usd: float | None = None
    bucket_e_cumulative_cost_usd: float | None = None
    remaining_cumulative_cost_headroom_usd: float | None = None
    single_trim_max_usd: float | None = None
    auto_trim_enabled: bool = False
    snapshot_as_of: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "active": self.active,
            "snapshot_uri": self.snapshot_uri,
            "buy_cap_ratio": self.buy_cap_ratio,
            "trim_alert_ratio": self.trim_alert_ratio,
            "trim_target_ratio": self.trim_target_ratio,
            "max_age_hours": self.max_age_hours,
            "unified_investable_nav_usd": self.unified_investable_nav_usd,
            "bucket_e_value_usd": self.bucket_e_value_usd,
            "current_bucket_e_ratio": self.current_bucket_e_ratio,
            "remaining_cap_headroom_usd": self.remaining_cap_headroom_usd,
            "buy_paused": self.buy_paused,
            "pause_reason": self.pause_reason,
            "trim_alert_triggered": self.trim_alert_triggered,
            "suggested_trim_target_usd": self.suggested_trim_target_usd,
            "suggested_trim_excess_usd": self.suggested_trim_excess_usd,
            "suggested_trim_shares": self.suggested_trim_shares,
            "ibit_price_usd": self.ibit_price_usd,
            "max_cumulative_cost_usd": self.max_cumulative_cost_usd,
            "bucket_e_cumulative_cost_usd": self.bucket_e_cumulative_cost_usd,
            "remaining_cumulative_cost_headroom_usd": self.remaining_cumulative_cost_headroom_usd,
            "single_trim_max_usd": self.single_trim_max_usd,
            "auto_trim_enabled": self.auto_trim_enabled,
            "snapshot_as_of": (
                _format_utc(self.snapshot_as_of) if self.snapshot_as_of is not None else None
            ),
        }
        return payload


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _paused(
    *,
    active: bool,
    snapshot_uri: str | None,
    buy_cap_ratio: float,
    trim_alert_ratio: float,
    trim_target_ratio: float,
    max_age_hours: float,
    reason: str,
    max_cumulative_cost_usd: float | None = None,
    single_trim_max_usd: float | None = None,
    snapshot_as_of: datetime | None = None,
) -> BucketECapDecision:
    return BucketECapDecision(
        active=active,
        snapshot_uri=snapshot_uri,
        buy_cap_ratio=buy_cap_ratio,
        trim_alert_ratio=trim_alert_ratio,
        trim_target_ratio=trim_target_ratio,
        max_age_hours=max_age_hours,
        remaining_cap_headroom_usd=0.0,
        buy_paused=active,
        pause_reason=reason if active else None,
        max_cumulative_cost_usd=max_cumulative_cost_usd,
        single_trim_max_usd=single_trim_max_usd,
        auto_trim_enabled=False,
        snapshot_as_of=snapshot_as_of,
    )


def read_snapshot_bytes(uri: str, *, reader: Callable[[str], bytes] | None = None) -> bytes:
    """Read snapshot bytes from a local path or ``gs://`` object."""

    if reader is not None:
        return reader(uri)
    if uri.startswith("gs://"):
        from google.cloud import storage

        bucket, separator, name = uri[5:].partition("/")
        if not bucket or not separator or not name:
            raise ValueError("unified_nav_uri_invalid")
        blob = storage.Client().bucket(bucket).blob(name)
        blob.reload(retry=None, timeout=30)
        if blob.size is not None and blob.size > 2 * 1024 * 1024:
            raise ValueError("unified_nav_snapshot_too_large")
        return blob.download_as_bytes(if_generation_match=int(blob.generation), retry=None, timeout=30)
    return Path(uri).read_bytes()


def _parse_snapshot(raw: bytes) -> Mapping[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("unified_nav_snapshot_invalid") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("unified_nav_snapshot_invalid")
    return payload


def _parse_as_of(value: object) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("unified_nav_as_of_invalid")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("unified_nav_as_of_invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("unified_nav_as_of_invalid")
    return parsed.astimezone(timezone.utc)


def _non_negative_amount(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name}_invalid")
    amount = float(value)
    if amount < 0.0 or amount != amount or amount in (float("inf"), float("-inf")):
        raise ValueError(f"{field_name}_invalid")
    return amount


def _validate_cap_inputs(
    *,
    buy_cap_ratio: float,
    trim_alert_ratio: float,
    trim_target_ratio: float,
    max_age_hours: float,
    max_cumulative_cost_usd: float | None,
    single_trim_max_usd: float | None,
    auto_trim_enabled: bool,
    now: datetime | None,
) -> tuple[datetime, float | None, float | None]:
    if auto_trim_enabled:
        raise ValueError("bucket_e_auto_trim_enabled remains locked off until all 3 live verification gates pass")
    checked_at = now or datetime.now(timezone.utc)
    if checked_at.tzinfo is None or checked_at.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    for name, value in (
        ("buy_cap_ratio", buy_cap_ratio),
        ("trim_alert_ratio", trim_alert_ratio),
        ("trim_target_ratio", trim_target_ratio),
    ):
        if not (0.0 < float(value) <= 1.0):
            raise ValueError(f"{name} must be in (0.0, 1.0]")
    if float(trim_alert_ratio) < float(buy_cap_ratio):
        raise ValueError("trim_alert_ratio must be >= buy_cap_ratio")
    if float(trim_target_ratio) > float(trim_alert_ratio):
        raise ValueError("trim_target_ratio must be <= trim_alert_ratio")
    if not (float(max_age_hours) > 0.0):
        raise ValueError("max_age_hours must be positive")
    cost_cap = _non_negative_amount(max_cumulative_cost_usd, "max_cumulative_cost_usd") if max_cumulative_cost_usd is not None else None
    if cost_cap is not None and cost_cap <= 0.0:
        raise ValueError("max_cumulative_cost_usd must be positive")
    trim_cap = _non_negative_amount(single_trim_max_usd, "single_trim_max_usd") if single_trim_max_usd is not None else None
    if trim_cap is not None and trim_cap <= 0.0:
        raise ValueError("single_trim_max_usd must be positive")
    return checked_at.astimezone(timezone.utc), cost_cap, trim_cap


def evaluate_bucket_e_cap(
    *,
    snapshot_uri: str | None,
    buy_cap_ratio: float = DEFAULT_BUCKET_E_BUY_CAP_RATIO,
    trim_alert_ratio: float = DEFAULT_BUCKET_E_TRIM_ALERT_RATIO,
    trim_target_ratio: float = DEFAULT_BUCKET_E_TRIM_TARGET_RATIO,
    max_age_hours: float = DEFAULT_UNIFIED_NAV_MAX_AGE_HOURS,
    max_cumulative_cost_usd: float | None = None,
    single_trim_max_usd: float | None = None,
    auto_trim_enabled: bool = False,
    required: bool = False,
    now: datetime | None = None,
    reader: Callable[[str], bytes] | None = None,
) -> BucketECapDecision:
    """Evaluate the cap; every required-input failure pauses buys only."""

    checked_at, cost_cap, trim_cap = _validate_cap_inputs(
        buy_cap_ratio=buy_cap_ratio,
        trim_alert_ratio=trim_alert_ratio,
        trim_target_ratio=trim_target_ratio,
        max_age_hours=max_age_hours,
        max_cumulative_cost_usd=max_cumulative_cost_usd,
        single_trim_max_usd=single_trim_max_usd,
        auto_trim_enabled=auto_trim_enabled,
        now=now,
    )
    normalized_uri = str(snapshot_uri or "").strip() or None

    active = bool(required or normalized_uri)
    if not active:
        return BucketECapDecision(
            active=False,
            snapshot_uri=None,
            buy_cap_ratio=float(buy_cap_ratio),
            trim_alert_ratio=float(trim_alert_ratio),
            trim_target_ratio=float(trim_target_ratio),
            max_age_hours=float(max_age_hours),
            buy_paused=False,
            max_cumulative_cost_usd=cost_cap,
            single_trim_max_usd=trim_cap,
            auto_trim_enabled=False,
        )
    if normalized_uri is None:
        return _paused(
            active=True,
            snapshot_uri=None,
            buy_cap_ratio=float(buy_cap_ratio),
            trim_alert_ratio=float(trim_alert_ratio),
            trim_target_ratio=float(trim_target_ratio),
            max_age_hours=float(max_age_hours),
            reason=URI_MISSING_REASON,
        )
    try:
        raw = read_snapshot_bytes(normalized_uri, reader=reader)
    except Exception:
        return _paused(
            active=True,
            snapshot_uri=normalized_uri,
            buy_cap_ratio=float(buy_cap_ratio),
            trim_alert_ratio=float(trim_alert_ratio),
            trim_target_ratio=float(trim_target_ratio),
            max_age_hours=float(max_age_hours),
            reason=UNREADABLE_REASON,
        )
    try:
        payload = _parse_snapshot(raw)
        schema_version = payload.get("schema_version")
        if not isinstance(schema_version, str) or schema_version != UNIFIED_NAV_SCHEMA:
            raise ValueError("schema_version_invalid")
        as_of = _parse_as_of(payload.get("as_of"))
        unified_nav = _non_negative_amount(
            payload.get("unified_investable_nav_usd"), "unified_investable_nav_usd"
        )
        bucket_e_value = _non_negative_amount(
            payload.get("bucket_e_value_usd"), "bucket_e_value_usd"
        )
    except ValueError:
        return _paused(
            active=True,
            snapshot_uri=normalized_uri,
            buy_cap_ratio=float(buy_cap_ratio),
            trim_alert_ratio=float(trim_alert_ratio),
            trim_target_ratio=float(trim_target_ratio),
            max_age_hours=float(max_age_hours),
            reason=INVALID_REASON,
        )
    if as_of > checked_at + UNIFIED_NAV_CLOCK_SKEW:
        return _paused(
            active=True,
            snapshot_uri=normalized_uri,
            buy_cap_ratio=float(buy_cap_ratio),
            trim_alert_ratio=float(trim_alert_ratio),
            trim_target_ratio=float(trim_target_ratio),
            max_age_hours=float(max_age_hours),
            reason=FUTURE_REASON,
            snapshot_as_of=as_of,
        )
    if (
        checked_at - as_of > timedelta(hours=float(max_age_hours))
        or as_of.astimezone(_MARKET_TIMEZONE).date() != checked_at.astimezone(_MARKET_TIMEZONE).date()
    ):
        return _paused(
            active=True,
            snapshot_uri=normalized_uri,
            buy_cap_ratio=float(buy_cap_ratio),
            trim_alert_ratio=float(trim_alert_ratio),
            trim_target_ratio=float(trim_target_ratio),
            max_age_hours=float(max_age_hours),
            reason=STALE_REASON,
            snapshot_as_of=as_of,
        )
    if unified_nav <= 0.0:
        return _paused(
            active=True,
            snapshot_uri=normalized_uri,
            buy_cap_ratio=float(buy_cap_ratio),
            trim_alert_ratio=float(trim_alert_ratio),
            trim_target_ratio=float(trim_target_ratio),
            max_age_hours=float(max_age_hours),
            reason=NONPOSITIVE_REASON,
            snapshot_as_of=as_of,
        )
    cumulative_cost: float | None = None
    if payload.get("bucket_e_cumulative_cost_usd") is not None:
        try:
            cumulative_cost = _non_negative_amount(
                payload.get("bucket_e_cumulative_cost_usd"),
                "bucket_e_cumulative_cost_usd",
            )
        except ValueError:
            return _paused(
                active=True,
                snapshot_uri=normalized_uri,
                buy_cap_ratio=float(buy_cap_ratio),
                trim_alert_ratio=float(trim_alert_ratio),
                trim_target_ratio=float(trim_target_ratio),
                max_age_hours=float(max_age_hours),
                reason=INVALID_REASON,
                max_cumulative_cost_usd=cost_cap,
                single_trim_max_usd=trim_cap,
                snapshot_as_of=as_of,
            )
    if cost_cap is not None and cumulative_cost is None:
        return _paused(
            active=True,
            snapshot_uri=normalized_uri,
            buy_cap_ratio=float(buy_cap_ratio),
            trim_alert_ratio=float(trim_alert_ratio),
            trim_target_ratio=float(trim_target_ratio),
            max_age_hours=float(max_age_hours),
            reason=CUMULATIVE_COST_MISSING_REASON,
            max_cumulative_cost_usd=cost_cap,
            single_trim_max_usd=trim_cap,
            snapshot_as_of=as_of,
        )
    current_ratio = bucket_e_value / unified_nav
    ratio_headroom = max(0.0, float(buy_cap_ratio) * unified_nav - bucket_e_value)
    cost_headroom = max(0.0, cost_cap - cumulative_cost) if (cost_cap is not None and cumulative_cost is not None) else None
    headroom = min(ratio_headroom, cost_headroom) if cost_headroom is not None else ratio_headroom
    buy_paused = headroom <= 0.0
    if not buy_paused:
        pause_reason = None
    elif cost_headroom is not None and cost_headroom <= 0.0:
        pause_reason = CUMULATIVE_COST_CAP_REACHED_REASON
    else:
        pause_reason = CAP_REACHED_REASON
    trim_triggered = current_ratio >= float(trim_alert_ratio)
    trim_target_usd = float(trim_target_ratio) * unified_nav
    raw_trim_excess = max(0.0, bucket_e_value - trim_target_usd) if trim_triggered else 0.0
    capped_trim_excess = min(raw_trim_excess, trim_cap) if (trim_triggered and trim_cap is not None) else raw_trim_excess
    trim_excess_usd = round(capped_trim_excess, 2)
    return BucketECapDecision(
        active=True,
        snapshot_uri=normalized_uri,
        buy_cap_ratio=float(buy_cap_ratio),
        trim_alert_ratio=float(trim_alert_ratio),
        trim_target_ratio=float(trim_target_ratio),
        max_age_hours=float(max_age_hours),
        unified_investable_nav_usd=unified_nav,
        bucket_e_value_usd=bucket_e_value,
        current_bucket_e_ratio=current_ratio,
        remaining_cap_headroom_usd=headroom,
        buy_paused=buy_paused,
        pause_reason=pause_reason,
        trim_alert_triggered=trim_triggered,
        suggested_trim_target_usd=trim_target_usd,
        suggested_trim_excess_usd=trim_excess_usd,
        max_cumulative_cost_usd=cost_cap,
        bucket_e_cumulative_cost_usd=cumulative_cost,
        remaining_cumulative_cost_headroom_usd=cost_headroom,
        single_trim_max_usd=trim_cap,
        auto_trim_enabled=False,
        snapshot_as_of=as_of,
    )


def with_trim_share_estimate(
    decision: BucketECapDecision,
    ibit_price_usd: float | None,
) -> BucketECapDecision:
    """Attach approximate ``IBIT`` shares to trim when trim alert triggers and price is valid."""
    if not decision.active or decision.suggested_trim_excess_usd is None:
        return decision
    price = (
        float(ibit_price_usd)
        if ibit_price_usd is not None and not isinstance(ibit_price_usd, bool)
        else 0.0
    )
    if not (price > 0.0) or price != price or price in (float("inf"), float("-inf")):
        return decision
    shares = round(decision.suggested_trim_excess_usd / price, 2) if decision.trim_alert_triggered else 0.0
    return replace(
        decision,
        ibit_price_usd=round(price, 4),
        suggested_trim_shares=shares,
    )


__all__ = (
    "BucketECapDecision",
    "DEFAULT_BUCKET_E_BUY_CAP_RATIO",
    "DEFAULT_BUCKET_E_TRIM_ALERT_RATIO",
    "DEFAULT_BUCKET_E_TRIM_TARGET_RATIO",
    "DEFAULT_UNIFIED_NAV_MAX_AGE_HOURS",
    "evaluate_bucket_e_cap",
    "read_snapshot_bytes",
    "with_trim_share_estimate",
)
