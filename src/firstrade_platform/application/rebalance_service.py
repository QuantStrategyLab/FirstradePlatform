"""Firstrade strategy execution orchestration.

The service follows the same boundary as the other platform repositories:
strategy logic stays in UsEquityStrategies, while this module assembles broker
inputs, maps strategy decisions to a value-target plan, and routes orders
through Firstrade-specific ports.
"""

from __future__ import annotations

import inspect
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from firstrade_platform.application.bucket_e_cap import (
    CAP_REACHED_REASON,
    FUTURE_REASON,
    INVALID_REASON,
    NONPOSITIVE_REASON,
    STALE_REASON,
    UNREADABLE_REASON,
    URI_MISSING_REASON,
    evaluate_bucket_e_cap,
    with_trim_share_estimate,
)
from firstrade_platform.application.execution_service import (
    BUCKET_E_PLAN_A_BUY_CAP_PAUSED_REASON,
    BUCKET_E_PLAN_A_BUY_IBIT_ONLY_REASON,
    ExecutionCycleResult,
    execute_value_target_plan,
    substitute_small_safe_haven_targets_with_cash,
)
from firstrade_platform.central_halt_guard import load_central_halt_decision
from firstrade_platform.application.runtime_control_client import (
    CONTROL_ACCOUNT_ENV,
    CONTROL_ENDPOINT_ENV,
    CONTROL_TOKEN_ENV,
    apply_runtime_control_gate,
)
from firstrade_platform.application.firstrade_client import (
    FirstradeBrokerClient,
    FirstradeCachedSessionError,
    FirstradeCredentials,
    FirstradePlatformError,
    mask_account_id,
)
from firstrade_platform.application.runtime_broker_adapters import build_runtime_broker_adapters
from firstrade_platform.application.signal_snapshot import build_signal_snapshot
from firstrade_platform.application.state_persistence import (
    GcsStateStore, build_gcs_state_store_from_env, legacy_account_state_id,
)
from firstrade_platform.application.strategy_run_persistence import (
    build_strategy_run_state,
    claim_live_strategy_run,
    has_effective_live_submission_claim,
    is_duplicate_live_run,
    persist_strategy_run_state,
    read_live_strategy_run_claim,
    read_latest_strategy_run_state,
    resolve_strategy_run_period,
)
from firstrade_platform.decision_mapper import map_strategy_decision_to_plan
from firstrade_platform.notifications.telegram import build_sender, build_translator, render_cycle_notification
from quant_platform_kit.common.execution_outcomes import (
    DEFAULT_EXECUTION_BLOCKING_SKIP_REASONS,
    filter_execution_blocking_skips,
    is_funding_block,
    resolve_strategy_run_stage,
)
from quant_platform_kit.common.runtime_inputs import (
    build_semiconductor_rotation_indicators_from_history,
    required_semiconductor_rotation_history_lookback,
)
from quant_platform_kit.common.strategy_plugins import (
    attach_strategy_plugin_metadata,
    build_strategy_plugin_error_notification_lines,
    build_strategy_plugin_report_payload,
    load_configured_strategy_plugin_signals,
    parse_strategy_plugin_mounts,
)
from quant_platform_kit.notifications.events import NotificationPublisher
from quant_platform_kit.notifications.strategy_plugin_alerts import (
    StrategyPluginAlertStateSettings,
    build_strategy_plugin_alert_context_label as build_alert_context_label,
    publish_strategy_plugin_alerts as dispatch_strategy_plugin_alerts,
)
from quant_platform_kit.common.runtime_inputs import build_strategy_evaluation_inputs
from quant_platform_kit.strategy_lifecycle.performance_monitor import try_record_platform_execution
from firstrade_platform.market_hours import is_market_open_now
from firstrade_platform.runtime_config_support import (
    BucketERuntimeSettings,
    IBIT_SMART_DCA_PROFILE,
    PlatformRuntimeSettings,
    load_bucket_e_runtime_settings,
    load_platform_runtime_settings,
)
from firstrade_platform.runtime_execution_policy import dca_execution_unsupported_reason, notional_buy_execution_enabled
from quant_platform_kit.common.us_equity_sessions import Session, session_gate
from us_equity_strategies.signals import resolve_external_market_signal_inputs
from firstrade_platform.strategy_runtime import load_strategy_runtime

_MARKET_CALENDAR = os.getenv("FIRSTRADE_MARKET_CALENDAR", "NYSE")
_MARKET_TIMEZONE = os.getenv("FIRSTRADE_MARKET_TIMEZONE", "America/New_York")

LIMIT_SELL_DISCOUNT = 0.995
LIMIT_BUY_PREMIUM = 1.005
DEFAULT_LIMIT_BUY_PREMIUM_BY_SYMBOL = {"SOXL": 1.015, "TQQQ": 1.010}
BUCKET_E_OPERATIONAL_PAUSE_REASONS = frozenset(
    {
        URI_MISSING_REASON,
        UNREADABLE_REASON,
        INVALID_REASON,
        STALE_REASON,
        FUTURE_REASON,
        NONPOSITIVE_REASON,
    }
)
BROKER_EXECUTION_BLOCKING_SKIP_REASONS = frozenset(
    {
        *DEFAULT_EXECUTION_BLOCKING_SKIP_REASONS,
        "broker_rejected",
        "fractional_trading_disclosure_required",
        "central_halt",
        "market_closed",
        *BUCKET_E_OPERATIONAL_PAUSE_REASONS,
    }
)
CENTRAL_HALT_SKIP_REASON = "central_halt"


class _PreSubmissionExecutionBlock(Exception):
    """Raised before claiming/submitting a live order when execution must retry later."""

    def __init__(self, reason: str, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = dict(details or {})


def _load_limit_buy_premium_by_symbol(*env_names: str) -> dict[str, float]:
    raw_value = ""
    for env_name in env_names:
        value = os.getenv(env_name)
        if value and value.strip():
            raw_value = value.strip()
            break
    if not raw_value:
        return dict(DEFAULT_LIMIT_BUY_PREMIUM_BY_SYMBOL)
    try:
        payload = json.loads(raw_value)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid limit buy premium map JSON: {raw_value!r}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Limit buy premium map must be a JSON object keyed by symbol.")
    parsed: dict[str, float] = {}
    for symbol, premium in payload.items():
        symbol_text = str(symbol or "").strip().upper()
        if not symbol_text:
            continue
        premium_value = float(premium)
        if premium_value <= 0.0:
            raise ValueError(f"Limit buy premium for {symbol_text} must be positive.")
        parsed[symbol_text] = premium_value
    return parsed


LIMIT_BUY_PREMIUM_BY_SYMBOL = _load_limit_buy_premium_by_symbol(
    "FIRSTRADE_LIMIT_BUY_PREMIUM_BY_SYMBOL_JSON",
    "LIMIT_BUY_PREMIUM_BY_SYMBOL_JSON",
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_project_id() -> str | None:
    return os.getenv("GOOGLE_CLOUD_PROJECT")


def _series_from_price_history(market_data_port, symbol: str) -> pd.Series:
    series = market_data_port.get_price_series(symbol)
    index = pd.DatetimeIndex([pd.Timestamp(point.as_of) for point in series.points])
    closes = [float(point.close) for point in series.points]
    return pd.Series(closes, index=index, dtype=float)


def _build_price_history(market_data_port, symbol: str) -> list[dict[str, float]]:
    series = market_data_port.get_price_series(symbol)
    return [
        {
            "close": float(point.close),
            "high": float(point.close),
            "low": float(point.close),
        }
        for point in series.points
    ]


def _build_market_history_loader(market_data_port):
    def load_market_history(_broker_client, symbol, *_args, **_kwargs):
        return _series_from_price_history(market_data_port, str(symbol).strip().upper())

    return load_market_history


def _build_derived_indicators(market_data_port, *, trend_ma_window: int):
    lookback = required_semiconductor_rotation_history_lookback(trend_ma_window=trend_ma_window)
    soxl = _series_from_price_history(market_data_port, "SOXL").tail(lookback)
    soxx = _series_from_price_history(market_data_port, "SOXX").tail(lookback)
    return build_semiconductor_rotation_indicators_from_history(
        soxl_history=soxl,
        soxx_history=soxx,
        trend_ma_window=trend_ma_window,
    )


def _ibit_smart_multiplier_enabled(
    strategy_profile: str | None,
    strategy_runtime_config: Mapping[str, Any],
) -> bool:
    if str(strategy_profile or "").strip().lower() != IBIT_SMART_DCA_PROFILE:
        return False
    return bool(strategy_runtime_config.get("smart_multiplier_enabled"))


def build_market_inputs(
    *,
    available_inputs: set[str],
    market_data_port,
    benchmark_symbol: str,
    strategy_runtime_config: Mapping[str, Any],
    strategy_profile: str | None = None,
    runtime_settings: PlatformRuntimeSettings | None = None,
    log_message: Callable[[str], None] = print,
) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    if runtime_settings is not None and strategy_profile is not None:
        inputs.update(
            resolve_external_market_signal_inputs(
                strategy_profile=strategy_profile,
                available_inputs=available_inputs,
                runtime_settings=runtime_settings,
                logger=log_message,
            )
        )
    skip_broker_market_history = _ibit_smart_multiplier_enabled(
        strategy_profile,
        strategy_runtime_config,
    )
    if "market_history" in available_inputs and not skip_broker_market_history:
        inputs["market_history"] = _build_market_history_loader(market_data_port)
    if "benchmark_history" in available_inputs:
        inputs["benchmark_history"] = _build_price_history(market_data_port, benchmark_symbol)
    if "qqq_history" in available_inputs:
        inputs["qqq_history"] = _build_price_history(market_data_port, benchmark_symbol)
    if (
        ("derived_indicators" in available_inputs and "derived_indicators" not in inputs)
        or ("indicators" in available_inputs and "indicators" not in inputs)
    ):
        indicators = _build_derived_indicators(
            market_data_port,
            trend_ma_window=int(strategy_runtime_config.get("trend_ma_window", 150)),
        )
        if "derived_indicators" in available_inputs:
            inputs["derived_indicators"] = indicators
        if "indicators" in available_inputs:
            inputs["indicators"] = indicators
    return inputs


def _attach_bucket_e_fields(
    result: dict[str, Any],
    *,
    bucket_e_cap: Any,
    central_halt: Any,
) -> None:
    if bucket_e_cap.active:
        result["bucket_e_cap"] = bucket_e_cap.as_dict()
        result["trim_alert_triggered"] = bucket_e_cap.trim_alert_triggered
        result["bucket_e_buy_paused"] = bucket_e_cap.buy_paused
    if central_halt is not None:
        result["central_halt"] = central_halt.as_dict()


def _connect_client(
    *,
    credentials: FirstradeCredentials,
    live_trading_enabled: bool,
    allow_fresh_login: bool = True,
    client_factory: Callable[..., FirstradeBrokerClient] = FirstradeBrokerClient,
) -> FirstradeBrokerClient:
    client = client_factory(
        credentials,
        live_trading_enabled=live_trading_enabled,
    )
    if allow_fresh_login:
        return client.connect()
    try:
        params = inspect.signature(client.connect).parameters
    except (TypeError, ValueError):
        params = {}
    if "allow_fresh_login" in params:
        return client.connect(allow_fresh_login=False)
    raise FirstradeCachedSessionError("cache_only_unsupported_client")


def _runtime_target_account_selector(runtime_target: object) -> str | None:
    if runtime_target is None:
        return None
    selectors = getattr(runtime_target, "account_selector", None)
    if not isinstance(selectors, (tuple, list)) or len(selectors) != 1:
        raise FirstradePlatformError(
            "Runtime target must declare exactly one Firstrade account selector."
        )
    selector = selectors[0]
    if not isinstance(selector, str) or not selector.strip():
        raise FirstradePlatformError(
            "Runtime target must declare exactly one Firstrade account selector."
        )
    return selector.strip()


def _select_runtime_target_account(
    client: FirstradeBrokerClient, expected_selector: str
) -> str:
    account_numbers = getattr(client, "account_numbers", None)
    if not callable(account_numbers):
        raise FirstradePlatformError(
            "Configured Firstrade account selector did not match the connected account list."
        )
    accounts = account_numbers()
    if (
        not isinstance(accounts, (tuple, list))
        or sum(account == expected_selector for account in accounts) != 1
    ):
        raise FirstradePlatformError(
            "Configured Firstrade account selector did not match the connected account list."
        )
    selected = client.select_account(expected_selector)
    if selected != expected_selector:
        raise FirstradePlatformError(
            "Configured Firstrade account selector did not match the connected account list."
        )
    return expected_selector


def _publish_cycle_notification(
    result: Mapping[str, Any],
    *,
    settings: PlatformRuntimeSettings,
    notification_sender: Callable[[str], None] | None = None,
    log_message: Callable[[str], None] = print,
) -> bool:
    sender = notification_sender
    if sender is None:
        if not settings.tg_token or not settings.tg_chat_id:
            return False
        sender = build_sender(settings.tg_token, settings.tg_chat_id)
    notification = render_cycle_notification(result, lang=settings.notify_lang)
    def publish_log(text: str) -> None:
        try:
            log_message(text, flush=True)
        except TypeError:
            log_message(text)

    delivery_sent = True

    def send_and_capture(text: str) -> bool | None:
        nonlocal delivery_sent
        outcome = sender(text)
        delivery_sent = outcome is not False
        return outcome

    NotificationPublisher(
        log_message=publish_log,
        send_message=send_and_capture,
    ).publish(notification)
    return delivery_sent


def _report_unarchived_direct_coverage(result, *, settings, notification_sender=None):
    from firstrade_platform.notifications.unified import alert_text, coverage_locale, cycle_kind
    routine = cycle_kind(result) in {"routine_cycle", "order_submitted", "fill"}
    if routine and result.get("dry_run_only") is True:
        return True
    if routine or result.get("routine_observation_counts"):
        result["notification_digest_coverage_error"] = "daily_digest_coverage_unconfirmed"
        try:
            sender = notification_sender or build_sender(settings.tg_token, settings.tg_chat_id)
            sender(alert_text("candidate_write_failure", coverage_locale()))
        except Exception:
            print("notification_consolidation_failed; coverage_unknown", flush=True)
    return routine


def _should_publish_cycle_notification(result: Mapping[str, Any]) -> bool:
    from quant_platform_kit.notifications.digest_routing import daily_digest_enabled
    if daily_digest_enabled() and (result.get("ok") is False or any(result.get(key) for key in (
        "error", "errors", "strategy_run_persistence_error", "strategy_plugin_error",
        "strategy_plugin_alert_error", "pending_reconciliation", "orders_pending_count",
        "execution_blocked", "execution_blocking_skips", "auth_expired",
    )) or (result.get("trim_alert_triggered") and result.get("dry_run_only") is not True)):
        return True
    suppressed = bool(result.get("notification_suppressed_by_policy"))
    repeat_funding = result.get("notification_suppressed_reason") == "repeat_funding_blocked"
    if suppressed and not repeat_funding:
        return False
    from quant_platform_kit.notifications.digest_routing import defer_routine_cycle_to_digest
    notification_evidence = dict(result)
    if not notification_evidence.get("execution_status") and result.get("ok") is True:
        notification_evidence["execution_status"] = "completed"
    if result.get("dry_run_only") is not True and defer_routine_cycle_to_digest(
        notification_evidence, submitted_order_count=len(result.get("submitted_orders") or ()),
        submitted_orders=result.get("submitted_orders") or ()):
        return False
    # Preview orders are evidence, not a real broker submission.
    if result.get("submitted_orders") and result.get("dry_run_only") is not True:
        return True
    independent_attention = any(result.get(field) for field in (
        "pending_reconciliation",
        "strategy_run_persistence_error", "strategy_plugin_error",
        "strategy_plugin_alert_error", "notification_error",
    )) or any(result.get(field) for field in (
        "orders_pending_count", "strategy_plugin_alert_failed_count",
        "strategy_plugin_alert_telegram_failed_count",
        "strategy_plugin_alert_email_failed_count", "strategy_plugin_alert_sms_failed_count",
        "strategy_plugin_alert_push_failed_count", "strategy_plugin_alert_webhook_failed_count",
    ))
    status = str(result.get("execution_status") or "").strip().lower()
    if status not in {"", "no_op", "no_action", "completed", "executed", "dry_run", "dry_run_completed"}:
        independent_attention = True
    if suppressed:
        # Repeat-funding dedup covers that funding block alone, not a new
        # independent persistence/plugin/delivery failure or pending outcome.
        return independent_attention
    if result.get("error") or result.get("ok") is False:
        return True
    if result.get("execution_blocked") or result.get("execution_blocking_skips") or result.get("auth_expired"):
        return True
    if result.get("trim_alert_triggered") and result.get("dry_run_only") is not True:
        return True
    # Healthy zero-order cycles and successful previews retain their report/log
    # evidence without a separate message. Incomplete outcomes stay visible.
    return independent_attention or result.get("ok") is not True


def load_strategy_plugin_signals(
    raw_mounts,
    *,
    strategy_profile: str,
    parse_mounts_fn=parse_strategy_plugin_mounts,
    load_signals_fn=load_configured_strategy_plugin_signals,
):
    if not raw_mounts:
        return (), None
    try:
        mounts = parse_mounts_fn(raw_mounts)
        if not mounts:
            return (), None
        return load_signals_fn(mounts, strategy_profile=strategy_profile), None
    except Exception as exc:
        return (), f"{type(exc).__name__}: {exc}"


def attach_strategy_plugin_result(
    result: dict[str, Any],
    *,
    signals,
    error: str | None,
    translator: Callable[..., str],
) -> dict[str, Any]:
    if signals:
        result.update(build_strategy_plugin_report_payload(signals))
    if error:
        result["strategy_plugin_error"] = error
        result["strategy_plugin_error_lines"] = build_strategy_plugin_error_notification_lines(
            error,
            translator=translator,
        )
    return result


def build_strategy_plugin_alert_context_label(settings: PlatformRuntimeSettings) -> str:
    return build_alert_context_label(
        platform_id="firstrade",
        strategy_profile=settings.strategy_profile,
        account_scope=settings.account_region or settings.account_prefix,
        service_name=settings.account_prefix,
        runtime_target=settings.runtime_target,
    )


def build_strategy_plugin_alert_state_settings(
    settings: PlatformRuntimeSettings,
    *,
    env_reader: Callable[[str, str | None], str | None] = os.getenv,
):
    state_bucket = env_reader("FIRSTRADE_GCS_STATE_BUCKET", None)
    state_prefix = env_reader("FIRSTRADE_STATE_PREFIX", "firstrade-platform") or "firstrade-platform"
    state_gcs_uri = f"gs://{state_bucket}/{state_prefix}" if state_bucket else None
    return StrategyPluginAlertStateSettings.from_env(
        env_reader=env_reader,
        project_id=settings.project_id,
        fallback_cloud_prefix_uri=state_gcs_uri,
    )


def publish_strategy_plugin_alerts(
    signals,
    *,
    settings: PlatformRuntimeSettings,
    translator: Callable[..., str],
    log_message: Callable[..., Any] = print,
    env_reader: Callable[[str, str | None], str | None] = os.getenv,
):
    from firstrade_platform.notifications.digest_snapshot.digest_routing import immediate_plugin_signals
    return dispatch_strategy_plugin_alerts(
        immediate_plugin_signals(signals, mode="daily_digest"),
        notification_settings=settings,
        translator=translator,
        strategy_label=settings.strategy_profile,
        context_label=build_strategy_plugin_alert_context_label(settings),
        state_settings=build_strategy_plugin_alert_state_settings(settings, env_reader=env_reader),
        log_message=log_message,
    )


def empty_strategy_plugin_alert_report_fields() -> dict[str, Any]:
    return {
        "strategy_plugin_alert_attempted_count": 0,
        "strategy_plugin_alert_sent_count": 0,
        "strategy_plugin_alert_skipped_count": 0,
        "strategy_plugin_alert_failed_count": 0,
        "strategy_plugin_alert_email_attempted_count": 0,
        "strategy_plugin_alert_email_sent_count": 0,
        "strategy_plugin_alert_email_skipped_count": 0,
        "strategy_plugin_alert_email_failed_count": 0,
        "strategy_plugin_alert_email_deliveries": [],
        "strategy_plugin_alert_sms_attempted_count": 0,
        "strategy_plugin_alert_sms_sent_count": 0,
        "strategy_plugin_alert_sms_skipped_count": 0,
        "strategy_plugin_alert_sms_failed_count": 0,
        "strategy_plugin_alert_sms_deliveries": [],
    }


def _runtime_metadata_with_execution_policy(
    metadata: Mapping[str, Any] | None,
    *,
    settings: PlatformRuntimeSettings,
) -> dict[str, Any]:
    runtime_metadata = dict(metadata or {})
    runtime_metadata["firstrade_execution_policy"] = {
        "reserved_cash_floor_usd": float(settings.reserved_cash_floor_usd or 0.0),
        "reserved_cash_ratio": float(settings.reserved_cash_ratio or 0.0),
        "cash_only_execution": bool(settings.cash_only_execution),
    }
    return runtime_metadata


def _unsupported_strategy_execution_result(
    *,
    settings: PlatformRuntimeSettings,
    skip_reason: str,
    strategy_plugin_signals,
    strategy_plugin_error: str | None,
    translator: Callable[..., str],
) -> dict[str, Any]:
    skipped_orders = [{"reason": skip_reason, "strategy_profile": settings.strategy_profile}]
    result = {
        "ok": True,
        "status": "skipped",
        "skip_reason": skip_reason,
        "api_kind": "unofficial-reverse-engineered",
        "strategy_profile": settings.strategy_profile,
        "strategy_display_name": settings.strategy_display_name,
        "dry_run_only": settings.dry_run_only,
        "live_trading_enabled": settings.live_trading_enabled,
        "submitted_orders": [],
        "skipped_orders": skipped_orders,
        "action_done": False,
        "strategy_run_stage": "NO_ACTION",
        **empty_strategy_plugin_alert_report_fields(),
    }
    return attach_strategy_plugin_result(
        result,
        signals=strategy_plugin_signals,
        error=strategy_plugin_error,
        translator=translator,
    )


def run_strategy_cycle(
    *,
    runtime_settings: PlatformRuntimeSettings | None = None,
    credentials: FirstradeCredentials | None = None,
    client_factory: Callable[..., FirstradeBrokerClient] = FirstradeBrokerClient,
    state_store: GcsStateStore | None = None,
    notification_sender: Callable[[str], None] | None = None,
    env_reader: Callable[[str, str | None], str | None] = os.getenv,
    send_cycle_notification: bool = True,
    dispatch_plugin_alerts: bool = True,
    verified_account_callback: Callable[[str], None] | None = None,
    bucket_e_settings: BucketERuntimeSettings | None = None,
) -> dict[str, Any]:
    settings = runtime_settings or load_platform_runtime_settings(project_id_resolver=get_project_id)
    control_env = {
        key: str(env_reader(key, "") or "")
        for key in (CONTROL_ENDPOINT_ENV, CONTROL_TOKEN_ENV, CONTROL_ACCOUNT_ENV)
    }
    gated_dry_run, control_decision = apply_runtime_control_gate(
        bool(settings.dry_run_only),
        platform="firstrade",
        account="live",
        env=control_env,
    )
    if gated_dry_run and not settings.dry_run_only:
        reason = control_decision.reason if control_decision is not None else "control_plane_clamped"
        role = control_decision.observation_role if control_decision is not None else "paused"
        print(
            f"[Runtime control gate] clamped_to_dry_run reason={reason} role={role}",
            flush=True,
        )
        settings = replace(settings, dry_run_only=True)
    result = _run_strategy_cycle_inner(
        settings=settings,
        credentials=credentials,
        client_factory=client_factory,
        state_store=state_store,
        notification_sender=notification_sender,
        env_reader=env_reader,
        send_cycle_notification=send_cycle_notification,
        dispatch_plugin_alerts=dispatch_plugin_alerts,
        verified_account_callback=verified_account_callback,
        bucket_e_settings=bucket_e_settings,
    )
    if isinstance(result, dict) and control_decision is not None and control_decision.configured:
        result["runtime_control"] = control_decision.to_diagnostics()
    return result


def _run_strategy_cycle_inner(
    *,
    settings: PlatformRuntimeSettings,
    credentials: FirstradeCredentials | None = None,
    client_factory: Callable[..., FirstradeBrokerClient] = FirstradeBrokerClient,
    state_store: GcsStateStore | None = None,
    notification_sender: Callable[[str], None] | None = None,
    env_reader: Callable[[str, str | None], str | None] = os.getenv,
    send_cycle_notification: bool = True,
    dispatch_plugin_alerts: bool = True,
    verified_account_callback: Callable[[str], None] | None = None,
    bucket_e_settings: BucketERuntimeSettings | None = None,
) -> dict[str, Any]:
    now = _utcnow()
    bucket_e = bucket_e_settings or load_bucket_e_runtime_settings()
    translator = build_translator(settings.notify_lang)
    plan_a_enforced = bool(
        getattr(settings, "bucket_e_plan_a_enforced", bucket_e.bucket_e_plan_a_enforced)
        or settings.strategy_profile == IBIT_SMART_DCA_PROFILE
    )
    live_execution = not bool(settings.dry_run_only)
    unified_nav_uri = getattr(settings, "unified_nav_snapshot_uri", bucket_e.unified_nav_snapshot_uri)
    bucket_e_cap = evaluate_bucket_e_cap(
        snapshot_uri=unified_nav_uri,
        buy_cap_ratio=float(getattr(settings, "bucket_e_buy_cap_ratio", bucket_e.bucket_e_buy_cap_ratio)),
        trim_alert_ratio=float(getattr(settings, "bucket_e_trim_alert_ratio", bucket_e.bucket_e_trim_alert_ratio)),
        trim_target_ratio=float(getattr(settings, "bucket_e_trim_target_ratio", bucket_e.bucket_e_trim_target_ratio)),
        max_age_hours=float(getattr(settings, "unified_nav_max_age_hours", bucket_e.unified_nav_max_age_hours)),
        max_cumulative_cost_usd=getattr(
            settings,
            "bucket_e_max_cumulative_cost_usd",
            bucket_e.bucket_e_max_cumulative_cost_usd,
        ),
        single_trim_max_usd=getattr(
            settings,
            "bucket_e_single_trim_max_usd",
            bucket_e.bucket_e_single_trim_max_usd,
        ),
        auto_trim_enabled=bool(
            getattr(settings, "bucket_e_auto_trim_enabled", bucket_e.bucket_e_auto_trim_enabled)
        ),
        required=bool(unified_nav_uri or (plan_a_enforced and live_execution)),
        now=now,
    )
    central_halt_uri = getattr(settings, "central_halt_uri", bucket_e.central_halt_uri)
    resolved_central_halt_max_age_seconds = int(
        getattr(settings, "central_halt_max_age_seconds", bucket_e.central_halt_max_age_seconds)
    )
    central_halt = load_central_halt_decision(
        uri=central_halt_uri,
        max_age_seconds=resolved_central_halt_max_age_seconds,
        now=now,
    ) if (central_halt_uri or (plan_a_enforced and live_execution)) else None

    def log_message(message: str) -> None:
        print(message, flush=True)

    strategy_plugin_signals, strategy_plugin_error = load_strategy_plugin_signals(
        settings.strategy_plugin_mounts_json,
        strategy_profile=settings.strategy_profile,
    )
    unsupported_reason = dca_execution_unsupported_reason(settings.strategy_profile)
    if unsupported_reason is not None:
        return _unsupported_strategy_execution_result(
            settings=settings,
            skip_reason=unsupported_reason,
            strategy_plugin_signals=strategy_plugin_signals,
            strategy_plugin_error=strategy_plugin_error,
            translator=translator,
        )
    expected_account = _runtime_target_account_selector(settings.runtime_target)
    configured_account = (
        str(env_reader("FIRSTRADE_ACCOUNT", "") or "").strip()
        if expected_account is not None
        else None
    )
    if configured_account and configured_account != expected_account:
        raise FirstradePlatformError(
            "FIRSTRADE_ACCOUNT conflicts with the runtime target account selector."
        )
    resolved_credentials = credentials or FirstradeCredentials.from_env(env_reader)
    store = state_store or build_gcs_state_store_from_env(env_reader)
    persist_strategy_runs = bool(settings.persist_strategy_runs and store is not None)
    try:
        client = _connect_client(
            credentials=resolved_credentials,
            live_trading_enabled=settings.live_trading_enabled,
            allow_fresh_login=not (plan_a_enforced and not settings.dry_run_only),
            client_factory=client_factory,
        )
    except FirstradeCachedSessionError as exc:
        if not (plan_a_enforced and not settings.dry_run_only):
            raise
        result = {
            "ok": True,
            "status": "skipped",
            "skip_reason": exc.reason_code,
            "auth_expired": True,
            "api_kind": "unofficial-reverse-engineered",
            "strategy_profile": settings.strategy_profile,
            "strategy_display_name": settings.strategy_display_name,
            "dry_run_only": settings.dry_run_only,
            "live_trading_enabled": settings.live_trading_enabled,
            "session_reused": False,
            "submitted_orders": [],
            "skipped_orders": [{"reason": exc.reason_code}],
            "action_done": False,
            "strategy_run_stage": "NO_ACTION",
            **empty_strategy_plugin_alert_report_fields(),
        }
        _attach_bucket_e_fields(
            result,
            bucket_e_cap=bucket_e_cap,
            central_halt=central_halt,
        )
        return attach_strategy_plugin_result(
            result,
            signals=strategy_plugin_signals,
            error=strategy_plugin_error,
            translator=translator,
        )
    print(f"Firstrade session reused={bool(getattr(client, 'session_reused', False))}", flush=True)
    account = (
        _select_runtime_target_account(client, expected_account)
        if expected_account is not None
        else client.select_account(env_reader("FIRSTRADE_ACCOUNT", "") or None)
    )
    if expected_account is not None and verified_account_callback is not None:
        verified_account_callback(account)
    bucket_e_runtime_overrides = (
        {"remaining_cap_headroom_usd": float(bucket_e_cap.remaining_cap_headroom_usd)}
        if plan_a_enforced and bucket_e_cap.active
        else None
    )
    strategy_runtime = load_strategy_runtime(
        settings.strategy_profile,
        runtime_settings=settings,
        runtime_overrides=bucket_e_runtime_overrides,
        bucket_e_settings=bucket_e,
        logger=log_message,
    )
    broker_adapters = build_runtime_broker_adapters(
        client=client,
        account=account,
        strategy_symbols=tuple(strategy_runtime.managed_symbols),
        account_hash=mask_account_id(account),
        live_orders=not settings.dry_run_only,
        live_order_ack=settings.live_order_ack,
        max_order_notional_usd=settings.max_order_notional_usd,
        cash_only_execution=settings.cash_only_execution,
    )
    market_data_port = broker_adapters.build_market_data_port()
    portfolio_port = broker_adapters.build_portfolio_port()
    execution_port = broker_adapters.build_execution_port()
    snapshot = portfolio_port.get_portfolio_snapshot()
    snapshot = attach_strategy_plugin_metadata(snapshot, strategy_plugin_signals)
    if bucket_e_cap.active and bucket_e_cap.trim_alert_triggered:
        ibit_price_usd: float | None = None
        try:
            quote = market_data_port.get_quote("IBIT")
            if quote is not None and getattr(quote, "last_price", None):
                ibit_price_usd = float(quote.last_price)
        except Exception:
            ibit_price_usd = None
        if ibit_price_usd is None or ibit_price_usd <= 0.0:
            positions = getattr(snapshot, "positions", None) or ()
            pos = None
            if isinstance(positions, Mapping):
                pos = positions.get("IBIT")
            else:
                for candidate in positions:
                    if str(getattr(candidate, "symbol", "") or "").strip().upper() == "IBIT":
                        pos = candidate
                        break
            if pos is not None:
                qty = float(getattr(pos, "quantity", 0.0) or 0.0)
                mv = float(getattr(pos, "market_value", 0.0) or 0.0)
                if qty > 0.0 and mv > 0.0:
                    ibit_price_usd = mv / qty
        bucket_e_cap = with_trim_share_estimate(bucket_e_cap, ibit_price_usd)

    available_inputs = set(strategy_runtime.runtime_adapter.available_inputs)
    benchmark_symbol = str(strategy_runtime.merged_runtime_config.get("benchmark_symbol", "QQQ"))
    market_inputs = build_market_inputs(
        available_inputs=available_inputs,
        market_data_port=market_data_port,
        benchmark_symbol=benchmark_symbol,
        strategy_runtime_config=strategy_runtime.merged_runtime_config,
        strategy_profile=settings.strategy_profile,
        runtime_settings=settings,
        log_message=log_message,
    )
    evaluation_inputs = build_strategy_evaluation_inputs(
        available_inputs=available_inputs,
        market_inputs=market_inputs,
        portfolio_snapshot=snapshot,
        translator=translator,
    )
    evaluation = strategy_runtime.evaluate(**evaluation_inputs)
    plan = map_strategy_decision_to_plan(
        evaluation.decision,
        snapshot=snapshot,
        strategy_profile=settings.strategy_profile,
        runtime_metadata=_runtime_metadata_with_execution_policy(
            getattr(evaluation, "metadata", None),
            settings=settings,
        ),
    )
    plan = substitute_small_safe_haven_targets_with_cash(
        plan,
        threshold_usd=settings.safe_haven_cash_substitute_threshold_usd,
    )
    plan.setdefault("execution", {})["cash_only_execution"] = bool(settings.cash_only_execution)
    run_period = resolve_strategy_run_period(
        now=now,
        plan=plan,
        evaluation_metadata=getattr(evaluation, "metadata", None),
    )
    masked_account = mask_account_id(account)
    state_account = legacy_account_state_id(account)
    existing_run = None
    if persist_strategy_runs and not settings.dry_run_only:
        existing_run = read_latest_strategy_run_state(
            store=store,
            account=state_account,
            strategy_profile=strategy_runtime.profile,
            run_period=run_period,
        )
        existing_submission_claim = read_live_strategy_run_claim(
            store=store,
            account=state_account,
            strategy_profile=strategy_runtime.profile,
            run_period=run_period,
        )
        claim_blocks_repeat = has_effective_live_submission_claim(existing_submission_claim)
        if claim_blocks_repeat or is_duplicate_live_run(existing_run):
            existing_state = dict(existing_run or {})
            duplicate_stage = str(existing_state.get("stage") or "PENDING_SUBMISSION")
            duplicate_skipped_orders = [
                {
                    "reason": "duplicate_live_strategy_run",
                    "run_period": run_period,
                }
            ]
            strategy_run_persisted = False
            strategy_run_persistence_error = None
            duplicate_state = build_strategy_run_state(
                stage=duplicate_stage,
                account=masked_account,
                strategy_profile=strategy_runtime.profile,
                strategy_display_name=strategy_runtime.display_name,
                run_period=run_period,
                dry_run_only=settings.dry_run_only,
                live_trading_enabled=settings.live_trading_enabled,
                session_reused=bool(getattr(client, "session_reused", False)),
                portfolio_snapshot=plan.get("portfolio", {}),
                evaluation_metadata=getattr(evaluation, "metadata", None),
                plan=plan,
                skipped_orders=duplicate_skipped_orders,
                action_done=False,
                now=now,
            )
            duplicate_state["idempotency_skipped"] = True
            duplicate_state["existing_strategy_run_stage"] = existing_state.get("stage")
            duplicate_state["existing_strategy_run_as_of"] = existing_state.get("as_of")
            if not claim_blocks_repeat:
                try:
                    strategy_run_persisted = persist_strategy_run_state(
                        store=store,
                        state=duplicate_state,
                        storage_account=state_account,
                        now=now,
                    )
                except Exception as exc:
                    strategy_run_persisted = False
                    strategy_run_persistence_error = f"{type(exc).__name__}: {exc}"
            result = {
                "ok": True,
                "api_kind": "unofficial-reverse-engineered",
                "account": account,
                "strategy_profile": strategy_runtime.profile,
                "strategy_display_name": strategy_runtime.display_name,
                "dry_run_only": settings.dry_run_only,
                "live_trading_enabled": settings.live_trading_enabled,
                "session_reused": bool(getattr(client, "session_reused", False)),
                "strategy_run_period": run_period,
                "strategy_run_stage": duplicate_stage,
                "strategy_run_persisted": strategy_run_persisted,
                "idempotency_skipped": True,
                "submission_claim_blocks_repeat": claim_blocks_repeat,
                "existing_strategy_run_stage": existing_state.get("stage"),
                "existing_strategy_run_as_of": existing_state.get("as_of"),
                "submitted_orders": [],
                "skipped_orders": duplicate_skipped_orders,
                "action_done": False,
                **empty_strategy_plugin_alert_report_fields(),
            }
            if strategy_run_persistence_error:
                result["strategy_run_persistence_error"] = strategy_run_persistence_error
            _attach_bucket_e_fields(
                result,
                bucket_e_cap=bucket_e_cap,
                central_halt=central_halt,
            )
            return attach_strategy_plugin_result(
                result,
                signals=strategy_plugin_signals,
                error=strategy_plugin_error,
                translator=translator,
            )
    strategy_plugin_alert_result = None
    strategy_plugin_alert_error = None
    if dispatch_plugin_alerts:
        try:
            strategy_plugin_alert_result = publish_strategy_plugin_alerts(
                strategy_plugin_signals,
                settings=settings,
                translator=translator,
                env_reader=env_reader,
            )
        except Exception as exc:
            strategy_plugin_alert_error = f"{type(exc).__name__}: {exc}"
    strategy_run_persisted = False
    strategy_run_persistence_error = None
    if persist_strategy_runs:
        planned_state = build_strategy_run_state(
            stage="ORDERS_PLANNED",
            account=masked_account,
            strategy_profile=strategy_runtime.profile,
            strategy_display_name=strategy_runtime.display_name,
            run_period=run_period,
            dry_run_only=settings.dry_run_only,
            live_trading_enabled=settings.live_trading_enabled,
            session_reused=bool(getattr(client, "session_reused", False)),
            portfolio_snapshot=plan.get("portfolio", {}),
            evaluation_metadata=getattr(evaluation, "metadata", None),
            plan=plan,
            now=now,
        )
        try:
            strategy_run_persisted = persist_strategy_run_state(
                store=store,
                state=planned_state,
                storage_account=state_account,
                now=now,
            )
        except Exception as exc:
            strategy_run_persisted = False
            strategy_run_persistence_error = f"{type(exc).__name__}: {exc}"

    submission_claim_acquired = False

    def acquire_submission_claim() -> bool:
        nonlocal submission_claim_acquired, central_halt
        if not persist_strategy_runs:
            raise ValueError(
                "Live submission requires enabled strategy-run persistence and a durable state store."
            )
        check_now = _utcnow()
        try:
            _session, session_allowed = session_gate(
                check_now.astimezone(ZoneInfo("America/New_York")),
                enabled_sessions=frozenset({Session.REGULAR}),
            )
        except Exception as exc:
            raise _PreSubmissionExecutionBlock(
                "market_closed",
                {"market_hours_check_error": f"{type(exc).__name__}: {exc}"},
            ) from exc
        market_open = is_market_open_now(
            calendar_name="NYSE",
            timezone_name="America/New_York",
            now=check_now,
        )
        market_error = None
        if isinstance(market_open, tuple):
            market_open, market_error = market_open
        if not session_allowed or not market_open:
            details = (
                {"market_hours_check_error": f"{type(market_error).__name__}: {market_error}"}
                if market_error is not None
                else {}
            )
            raise _PreSubmissionExecutionBlock("market_closed", details)
        if central_halt_uri or (plan_a_enforced and not settings.dry_run_only):
            refreshed_halt = load_central_halt_decision(
                uri=central_halt_uri,
                max_age_seconds=resolved_central_halt_max_age_seconds,
                now=_utcnow(),
            )
            if refreshed_halt.halted:
                central_halt = refreshed_halt
                raise _PreSubmissionExecutionBlock(
                    CENTRAL_HALT_SKIP_REASON,
                    {"central_halt": refreshed_halt.as_dict()},
                )
        if submission_claim_acquired:
            return True
        submission_claim_acquired = claim_live_strategy_run(
            store=store,
            account=state_account,
            strategy_profile=strategy_runtime.profile,
            run_period=run_period,
            now=now,
        )
        return submission_claim_acquired

    if plan_a_enforced:
        plan.setdefault("execution", {})["bucket_e_plan_a_enforced"] = True
    if bucket_e_cap.active:
        plan.setdefault("execution", {})["bucket_e_cap"] = bucket_e_cap.as_dict()
    if central_halt is not None and central_halt.halted:
        execution_result = ExecutionCycleResult(
            submitted_orders=(),
            skipped_orders=(
                {
                    "reason": CENTRAL_HALT_SKIP_REASON,
                    "central_halt": central_halt.as_dict(),
                },
            ),
            action_done=False,
        )
    else:
        execution_result = execute_value_target_plan(
            plan=plan,
            market_data_port=market_data_port,
            execution_port=execution_port,
            dry_run_only=settings.dry_run_only,
            limit_sell_discount=LIMIT_SELL_DISCOUNT,
            limit_buy_premium=LIMIT_BUY_PREMIUM,
            limit_buy_premium_by_symbol=LIMIT_BUY_PREMIUM_BY_SYMBOL,
            max_order_notional_usd=settings.max_order_notional_usd,
            safe_haven_cash_substitute_threshold_usd=settings.safe_haven_cash_substitute_threshold_usd,
            cash_only_execution=settings.cash_only_execution,
            notional_buy_execution=notional_buy_execution_enabled(settings.strategy_profile),
            fetch_order_status=lambda broker_order_id: client.get_order_status(account, broker_order_id),
            before_live_submission=(
                acquire_submission_claim
                if not settings.dry_run_only
                else None
            ),
            allow_sell_orders=not plan_a_enforced,
            allowed_buy_symbols=("IBIT",) if plan_a_enforced else None,
            buy_notional_limit_by_symbol=(
                {"IBIT": float(bucket_e_cap.remaining_cap_headroom_usd)}
                if plan_a_enforced and bucket_e_cap.active
                else None
            ),
        )
    if execution_result.idempotency_blocked:
        existing_run = read_latest_strategy_run_state(
            store=store,
            account=state_account,
            strategy_profile=strategy_runtime.profile,
            run_period=run_period,
        ) or {
            "stage": "PENDING_SUBMISSION",
            "as_of": now.isoformat(),
            "claim_only": True,
        }
        result = {
            "ok": True,
            "api_kind": "unofficial-reverse-engineered",
            "account": account,
            "strategy_profile": strategy_runtime.profile,
            "strategy_display_name": strategy_runtime.display_name,
            "dry_run_only": settings.dry_run_only,
            "live_trading_enabled": settings.live_trading_enabled,
            "session_reused": bool(getattr(client, "session_reused", False)),
            "strategy_run_period": run_period,
            "strategy_run_stage": str(existing_run.get("stage") or "PENDING_SUBMISSION"),
            "strategy_run_persisted": strategy_run_persisted,
            "idempotency_skipped": True,
            "existing_strategy_run_stage": existing_run.get("stage"),
            "existing_strategy_run_as_of": existing_run.get("as_of"),
            "submitted_orders": [],
            "skipped_orders": list(execution_result.skipped_orders),
            "action_done": False,
            **empty_strategy_plugin_alert_report_fields(),
        }
        if strategy_run_persistence_error:
            result["strategy_run_persistence_error"] = strategy_run_persistence_error
        _attach_bucket_e_fields(
            result,
            bucket_e_cap=bucket_e_cap,
            central_halt=central_halt,
        )
        return attach_strategy_plugin_result(
            result,
            signals=strategy_plugin_signals,
            error=strategy_plugin_error,
            translator=translator,
        )
    submitted_orders = list(execution_result.submitted_orders)
    skipped_orders = list(execution_result.skipped_orders)
    execution_notes = list(execution_result.execution_notes)
    if (
        plan_a_enforced
        and bucket_e_cap.buy_paused
        and bucket_e_cap.pause_reason in BUCKET_E_OPERATIONAL_PAUSE_REASONS
        and not submitted_orders
    ):
        skipped_orders.append(
            {
                "reason": str(bucket_e_cap.pause_reason),
                "bucket_e_cap": bucket_e_cap.as_dict(),
            }
        )
    decision_diagnostics = dict(getattr(evaluation.decision, "diagnostics", {}) or {})
    strategy_funding_shortfall = (
        not submitted_orders
        and str(
            decision_diagnostics.get("dca_skip_reason")
            or decision_diagnostics.get("skip_reason")
            or ""
        ).strip().lower()
        == "insufficient_cash"
    )
    if strategy_funding_shortfall:
        skipped_orders.append({"reason": "insufficient_cash"})
    blocking_skips = filter_execution_blocking_skips(
        skipped_orders,
        blocking_reasons=BROKER_EXECUTION_BLOCKING_SKIP_REASONS,
    )
    execution_blocked = bool(blocking_skips)
    funding_blocked = is_funding_block(blocking_skips)
    funding_block = funding_blocked and not execution_result.action_done
    expected_funding_skip = (
        funding_block
        and not execution_result.broker_submission_done
        and not submitted_orders
        and not execution_result.pending_reconciliation
    )
    strategy_run_stage = (
        "PENDING_RECONCILIATION"
        if execution_result.pending_reconciliation
        else resolve_strategy_run_stage(
            dry_run_only=settings.dry_run_only,
            execution_blocked=execution_blocked,
            terminal_funding_block=funding_block,
            action_done=execution_result.action_done,
        )
    )
    signal_metadata = dict(getattr(evaluation, "metadata", None) or {})
    if bucket_e_cap.active:
        signal_metadata["bucket_e_cap"] = bucket_e_cap.as_dict()
    signal_snapshot = build_signal_snapshot(
        platform="firstrade",
        strategy_profile=strategy_runtime.profile,
        execution={
            **dict(plan.get("execution", {}) or {}),
            "latest_price_source": "firstrade_ohlc_with_live_quote_overlay",
        },
        allocation=plan.get("allocation", {}),
        metadata=signal_metadata,
    )
    print("signal_snapshot " + json.dumps(signal_snapshot, ensure_ascii=False), flush=True)
    result = {
        "ok": not execution_blocked or expected_funding_skip,
        "api_kind": "unofficial-reverse-engineered",
        "account": account,
        "strategy_profile": strategy_runtime.profile,
        "strategy_display_name": strategy_runtime.display_name,
        "strategy_metadata": getattr(settings, "strategy_metadata", None),
        "dry_run_only": settings.dry_run_only,
        "live_trading_enabled": settings.live_trading_enabled,
        "session_reused": bool(getattr(client, "session_reused", False)),
        "strategy_run_period": run_period,
        "strategy_run_stage": strategy_run_stage,
        "strategy_run_persisted": strategy_run_persisted,
        "portfolio": plan.get("portfolio", {}),
        "heartbeat_account_snapshot": {
            "available_cash": snapshot.cash_balance,
            "net_assets": (getattr(snapshot, "metadata", {}) or {}).get("broker_account_equity"),
            "observed_at": snapshot.as_of.isoformat(),
        },
        "allocation": plan.get("allocation", {}),
        "execution": plan.get("execution", {}),
        "signal_snapshot": signal_snapshot,
        "submitted_orders": submitted_orders,
        "skipped_orders": skipped_orders,
        "execution_notes": execution_notes,
        "action_done": execution_result.action_done,
        "broker_submission_done": execution_result.broker_submission_done,
        "execution_status": (
            "pending_reconciliation" if execution_result.pending_reconciliation else ""
        ),
        "orders_pending_count": (
            len(submitted_orders) if execution_result.pending_reconciliation else 0
        ),
    }
    if bucket_e_cap.active:
        result["bucket_e_cap"] = bucket_e_cap.as_dict()
        result["trim_alert_triggered"] = bucket_e_cap.trim_alert_triggered
        result["bucket_e_buy_paused"] = bucket_e_cap.buy_paused
    if central_halt is not None:
        result["central_halt"] = central_halt.as_dict()
    if dispatch_plugin_alerts:
        from firstrade_platform.notifications.digest_snapshot.digest_candidates import routine_observation_counts
        result["routine_observation_counts"] = routine_observation_counts(strategy_plugin_signals)
    if execution_blocked:
        market_closed_only = all(
            str(item.get("reason") or "") == "market_closed" for item in blocking_skips
        )
        result["execution_blocked"] = True
        result["execution_block_retryable"] = (not submission_claim_acquired) and (
            not market_closed_only
        )
        result["execution_blocking_skips"] = blocking_skips
        if market_closed_only:
            result["skip_reason"] = "market_closed"
        if not expected_funding_skip and not market_closed_only:
            result["error"] = "Strategy execution blocked; see execution_blocking_skips."
    if funding_blocked:
        result["funding_blocked"] = True
        if str((existing_run or {}).get("stage") or "").upper() == "FUNDING_BLOCKED":
            result["notification_suppressed_by_policy"] = True
            result["notification_suppressed_reason"] = "repeat_funding_blocked"
    if strategy_run_persistence_error:
        result["strategy_run_persistence_error"] = strategy_run_persistence_error
    if strategy_plugin_alert_result is not None:
        result.update(strategy_plugin_alert_result.to_report_fields())
    else:
        result.update(empty_strategy_plugin_alert_report_fields())
    if strategy_plugin_alert_error:
        result["strategy_plugin_alert_error"] = strategy_plugin_alert_error
    attach_strategy_plugin_result(
        result,
        signals=strategy_plugin_signals,
        error=strategy_plugin_error,
        translator=translator,
    )
    if persist_strategy_runs:
        completed_state = build_strategy_run_state(
            stage=strategy_run_stage,
            account=masked_account,
            strategy_profile=strategy_runtime.profile,
            strategy_display_name=strategy_runtime.display_name,
            run_period=run_period,
            dry_run_only=settings.dry_run_only,
            live_trading_enabled=settings.live_trading_enabled,
            session_reused=bool(getattr(client, "session_reused", False)),
            portfolio_snapshot=plan.get("portfolio", {}),
            evaluation_metadata=getattr(evaluation, "metadata", None),
            plan=plan,
            submitted_orders=submitted_orders,
            skipped_orders=skipped_orders,
            execution_notes=execution_notes,
            action_done=execution_result.action_done,
            broker_submission_done=execution_result.broker_submission_done,
            execution_status=result["execution_status"],
            orders_pending_count=result["orders_pending_count"],
            now=now,
        )
        try:
            result["strategy_run_persisted"] = persist_strategy_run_state(
                store=store,
                state=completed_state,
                storage_account=state_account,
                now=now,
            )
        except Exception as exc:
            result["strategy_run_persisted"] = False
            result["strategy_run_persistence_error"] = f"{type(exc).__name__}: {exc}"
    routine_without_archive = send_cycle_notification and _report_unarchived_direct_coverage(
        result, settings=settings, notification_sender=notification_sender)
    if routine_without_archive:
        result["notification_sent"] = False
        result["notification_suppressed"] = True
        if result.get("dry_run_only") is True:
            result["notification_suppressed_reason"] = "dry_run_preview"
        else:
            result["notification_suppressed_reason"] = "daily_digest_coverage_unconfirmed"
            result["notification_error"] = "daily_digest_coverage_unconfirmed"
    elif send_cycle_notification and _should_publish_cycle_notification(result):
        try:
            result["notification_sent"] = _publish_cycle_notification(
                result,
                settings=settings,
                notification_sender=notification_sender,
            )
            if not result["notification_sent"]:
                result["notification_error"] = "delivery_not_acknowledged"
        except Exception as exc:
            result["notification_sent"] = False
            result["notification_error"] = f"{type(exc).__name__}: {exc}"
    elif send_cycle_notification:
        result["notification_sent"] = False
        result["notification_suppressed"] = True
        result.setdefault("notification_suppressed_reason", "policy_or_incomplete_cycle")
    else:
        result["notification_sent"] = False
        result["notification_suppressed"] = True
    try_record_platform_execution(
        strategy_runtime.profile,
        {
            "platform": "firstrade",
            "action_done": result.get("action_done"),
            "broker_submission_done": result.get("broker_submission_done"),
            "execution_status": result.get("execution_status"),
            "orders_pending_count": result.get("orders_pending_count"),
            "strategy_run_stage": result.get("strategy_run_stage"),
            "dry_run_only": settings.dry_run_only,
            "submitted_orders": result.get("submitted_orders"),
            "skipped_orders": result.get("skipped_orders"),
            "error": result.get("error"),
            "total_equity": (result.get("portfolio") or {}).get("total_equity")
            or (result.get("portfolio") or {}).get("equity"),
        },
    )
    return result
