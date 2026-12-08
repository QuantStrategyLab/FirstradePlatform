"""Cloud Run entrypoint for Firstrade platform validation and dry-run cycles."""

from __future__ import annotations

from firstrade_platform.notifications.telegram import build_translator

import hashlib
import json
import os
import re
import sys
import traceback
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from flask import Flask, has_request_context, jsonify, request

from quant_platform_kit.common.health import register_health_endpoint
from quant_platform_kit.common.execution_commands import build_execution_command_store_from_env
from quant_platform_kit.common.platform_runner import dispatch_due_monitors, load_monitor_targets
from quant_platform_kit.common.strategy_release import build_runtime_loaded_receipt
from quant_platform_kit.common.us_equity_sessions import Session, session_gate
from firstrade_platform.application.firstrade_client import (
    FirstradeBrokerClient,
    FirstradeCredentials,
    FirstradeCachedSessionError,
    FirstradeMfaRequired,
    FirstradePlatformError,
    is_live_trading_enabled,
    mask_account_id,
)
from firstrade_platform.application.account_facts_readonly import (
    AccountFactsUnavailable,
    collect_firstrade_account_facts,
)
from firstrade_platform.application.account_facts_publisher import (
    AccountFactsPublishError,
    bind_account_facts_runtime_selector,
    build_firstrade_account_snapshot,
    load_account_facts_publish_config,
    publish_firstrade_account_snapshot,
)
from firstrade_platform.application.external_flow_sync import (
    build_firstrade_external_flow_payload,
    publish_firstrade_external_flows,
)
from firstrade_platform.application.paper_execution_admission import (
    evaluate_paper_dry_run_admission,
    paper_dry_run_admission_requested,
)
from firstrade_platform.application.paper_execution_command_consumer import (
    consume_due_paper_execution_commands,
    resolve_paper_execution_command_consumer_enabled,
)
from firstrade_platform.application.rebalance_service import run_strategy_cycle
from firstrade_platform.application.execution_receipt_adapter import (
    attach_strategy_result_execution_receipt,
    attach_unknown_failure_execution_receipt,
    is_expected_funding_skip,
    strategy_result_report_status,
)
from firstrade_platform.application.runtime_broker_adapters import build_runtime_broker_adapters
from firstrade_platform.application.broker_reconciliation import (
    FirstradeReconciliationUnavailable,
    build_reconciliation_candidate,
    collect_read_only_reconciliation_observations,
    reconciliation_enabled,
    validate_reconciliation_candidate,
    validate_reconciliation_preconditions,
)
from firstrade_platform.application.session_check_service import (
    archive_cached_account_facts, run_forced_session_renewal, run_session_check,
)
from firstrade_platform.notifications.telegram import build_sender
from quant_platform_kit.common.runtime_reports import (
    append_runtime_report_error,
    build_runtime_report_base,
    finalize_runtime_report,
    persist_runtime_report,
)
from firstrade_platform.entrypoints.cloud_run import is_market_open_now
from firstrade_platform.runtime_config_support import (
    PlatformRuntimeSettings,
    _runtime_target_enabled_env,
    load_platform_runtime_settings,
    resolve_dry_run_env,
    resolve_telegram_token,
)
from firstrade_platform.strategy_registry import get_platform_profile_status_matrix
from firstrade_platform.strategy_runtime import load_strategy_runtime

MARKET_CALENDAR = os.getenv("FIRSTRADE_MARKET_CALENDAR", "NYSE")
MARKET_TIMEZONE = os.getenv("FIRSTRADE_MARKET_TIMEZONE", "America/New_York")

app = Flask(__name__)
register_health_endpoint(app)  # GET /health /healthz

def _build_read_only_reconciliation_client():
    return FirstradeBrokerClient(
        FirstradeCredentials.from_env(include_login_credentials=False),
        live_trading_enabled=False,
    ).connect_read_only()


READ_ONLY_BROKER_RECONCILIATION_CLIENT_BUILDER = _build_read_only_reconciliation_client
READ_ONLY_ACCOUNT_FACTS_CLIENT_BUILDER = _build_read_only_reconciliation_client

_REDACTED = "<redacted>"
_TELEGRAM_BOT_PATH_RE = re.compile(r"(?i)(/bot)([^/\s]+)")
_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)([?&](?:access[_-]?token|api[_-]?key|auth[_-]?token|key|password|secret|signature|token)=)([^&\s]+)"
)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{8,})")
_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|auth[_-]?token|credential|password|private[_-]?key|secret|token)\s*[:=]\s*([\"']?)([^\"'\s,;]{8,})([\"']?)"
)


def get_project_id() -> str | None:
    return os.getenv("GOOGLE_CLOUD_PROJECT")


# These fields are the complete public diagnostic vocabulary for this route.
_ACCOUNT_FACTS_LOG_REASONS = frozenset({
    "cache_config_error", "cache_read_failed", "cache_missing", "cache_stale",
    "cache_invalid", "cache_tokens_incomplete", "cache_missing_or_stale",
    "read_timeout", "read_network_error", "read_http_error", "read_invalid_payload",
    "read_provider_error", "account_data_invalid", "account_identity_unavailable",
    "account_identity_mismatch", "account_list_empty", "balances_unavailable",
    "positions_unavailable", "readonly_client_unavailable", "sync_unavailable",
    "sync_rejected", "sync_ack_invalid", "configuration_incomplete",
    "account_facts_unavailable", "runtime_target_mismatch", "funds_archive_unavailable",
    "provider_currency_unavailable", "provider_equity_unavailable",
    "balance_currency_invalid", "positions_invalid",
})
_ACCOUNT_FACTS_LOG_STAGES = frozenset({"cache", "userinfo", "account_list", "account_read", "unclassified"})

# Closed diagnostic vocabulary for the read-only session surface. Only these
# fixed literals may cross the HTTP boundary; anything else is reported as
# client_unavailable, never as raw exception text.
_SAFE_READONLY_SESSION_REASONS = frozenset({
    "cache_stale", "cache_missing", "cache_tokens_incomplete", "cache_corrupt",
    "read_timeout", "read_http_error", "session_expired", "auth_rejected",
    "cache_missing_or_stale", "cache_invalid", "cache_read_failed",
    "cache_config_error", "cache_only_unsupported_client",
    "read_network_error", "read_invalid_payload",
    "read_provider_error", "account_data_invalid",
})
_READONLY_SESSION_UNAVAILABLE = "client_unavailable"


def _safe_readonly_session_reason(exc: object) -> str:
    reason = getattr(exc, "reason_code", None)
    return reason if isinstance(reason, str) and reason in _SAFE_READONLY_SESSION_REASONS else _READONLY_SESSION_UNAVAILABLE


def _log_account_facts_failure(reason: object, stage: object = "unclassified", http_status: object = None) -> None:
    reason = reason if isinstance(reason, str) and reason in _ACCOUNT_FACTS_LOG_REASONS else "unknown"
    stage = stage if isinstance(stage, str) and stage in _ACCOUNT_FACTS_LOG_STAGES else "unclassified"
    status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
    entry = {"severity": "WARNING", "message": "account_facts_sync failed",
             "reason": reason, "stage": stage, "http_status": status}
    if (reason in {"cache_missing", "cache_stale", "cache_missing_or_stale"}
            or (reason == "read_http_error" and status == 401
                and stage in {"userinfo", "account_list", "account_read"})):
        entry["recovery_action"] = "manual_session_renewal_required"
    project = get_project_id()
    header = request.headers.get("X-Cloud-Trace-Context", "")
    trace = re.fullmatch(r"([0-9a-fA-F]{32})(?:/[0-9]+)?(?:;o=[01])?", header)
    if isinstance(project, str) and re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project) and trace:
        entry["logging.googleapis.com/trace"] = f"projects/{project}/traces/{trace.group(1).lower()}"
    try:
        sys.stdout.write(json.dumps(entry, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except OSError:
        pass


def _flag(name: str, default: str = "false") -> bool:
    return (os.getenv(name, default) or "").strip().lower() == "true"


def _split_env_list(value: str | None) -> tuple[str, ...]:
    return tuple(
        item.strip()
        for item in str(value or "").replace(";", ",").split(",")
        if item.strip()
    )


def redact_sensitive_text(value: object) -> str:
    text = str(value)
    text = _TELEGRAM_BOT_PATH_RE.sub(r"\1" + _REDACTED, text)
    text = _SENSITIVE_QUERY_RE.sub(r"\1" + _REDACTED, text)
    text = _AUTH_HEADER_RE.sub(r"\1 " + _REDACTED, text)
    return _ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}={_REDACTED}", text)


def _get_telegram_token() -> str:
    # Injected unified bot first; legacy firstrade-telegram-token only as last fallback.
    return resolve_telegram_token() or ""


def _telegram_notification_targets() -> tuple[tuple[str, str], ...]:
    targets: list[tuple[str, str]] = []
    main_token = _get_telegram_token()
    main_chat_id = os.getenv("QSL_GLOBAL_TELEGRAM_CHAT_ID") or os.getenv("GLOBAL_TELEGRAM_CHAT_ID")
    if main_token and main_chat_id:
        targets.append((main_token, main_chat_id))

    seen: set[tuple[str, str]] = set()
    unique_targets: list[tuple[str, str]] = []
    for target in targets:
        if target in seen:
            continue
        seen.add(target)
        unique_targets.append(target)
    return tuple(unique_targets)


def _runtime_error_notification_message(exc: Exception) -> str:
    t = build_translator(os.getenv("QSL_NOTIFY_LANG") or os.getenv("NOTIFY_LANG"))
    title = "runtime_probe_failure_title" if request.path == "/probe" else "runtime_failure_title"
    strategy_name = os.getenv("STRATEGY_DISPLAY_NAME") or os.getenv("STRATEGY_PROFILE") or "Firstrade"
    return "\n".join((
        t(title),
        t("strategy_label", name=strategy_name),
        t("runtime_failure_context", context=os.getenv('ACCOUNT_REGION') or os.getenv('K_SERVICE') or 'Firstrade'),
        t("runtime_failure_result"),
        t("runtime_failure_action"),
    ))


def _notify_runtime_error(exc: Exception) -> bool:
    t = build_translator(os.getenv("QSL_NOTIFY_LANG") or os.getenv("NOTIFY_LANG"))
    targets = _telegram_notification_targets()
    if not targets:
        print(
            t("runtime_notification_missing_target"),
            flush=True,
        )
        return False

    message = _runtime_error_notification_message(exc)
    from firstrade_platform.notifications.unified import enabled, notify_heartbeat
    if enabled():
        def send() -> bool:
            outcomes = [build_sender(token, chat_id)(message) for token, chat_id in targets]
            return all(outcome is True for outcome in outcomes)
        outcome = notify_heartbeat(kind="real_error", send=send, now=datetime.now(timezone.utc),
                                   incident_reason="cycle_real_error", service_name=os.getenv("K_SERVICE"))
        return any(item.get("transport_acknowledged") for item in outcome.get("deliveries", []))
    attempted = False
    for token, chat_id in targets:
        attempted = True
        try:
            if build_sender(token, chat_id)(message) is False:
                print(t("runtime_notification_delivery_failed"), flush=True)
        except Exception:  # pragma: no cover - build_sender normally handles this.
            print(
                t("runtime_notification_delivery_failed"),
                flush=True,
            )
    return attempted


def _safe_exception_text(exc: Exception, *, include_type: bool = False) -> str:
    text = redact_sensitive_text(exc)
    return f"{type(exc).__name__}: {text}" if include_type else text


def _handle_strategy_run_exception(exc: Exception) -> bool:
    t = build_translator(os.getenv("QSL_NOTIFY_LANG") or os.getenv("NOTIFY_LANG"))
    print(t("runtime_failure_log"), flush=True)
    return _notify_runtime_error(exc)


def _build_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _service_name() -> str:
    return os.getenv("K_SERVICE") or "firstrade-quant-service"


def _runtime_settings(*, dry_run_override: bool | None = None) -> PlatformRuntimeSettings:
    settings = load_platform_runtime_settings(project_id_resolver=get_project_id)
    if dry_run_override is None:
        return settings
    runtime_target = settings.runtime_target
    if runtime_target is not None:
        runtime_target = replace(
            runtime_target,
            dry_run_only=bool(dry_run_override),
            execution_environment="dry_run" if dry_run_override else runtime_target.execution_environment,
        )
    return replace(
        settings,
        dry_run_only=bool(dry_run_override),
        live_trading_enabled=False if dry_run_override else settings.live_trading_enabled,
        runtime_target=runtime_target,
    )


def _build_runtime_report(settings: PlatformRuntimeSettings, *, dry_run: bool) -> dict[str, Any]:
    runtime_target = settings.runtime_target
    return build_runtime_report_base(
        platform="firstrade",
        deploy_target="cloud_run",
        service_name=_service_name(),
        strategy_profile=settings.strategy_profile,
        run_id=_build_run_id(),
        run_source="cloud_run",
        runtime_target=runtime_target,
        strategy_domain=settings.strategy_domain,
        account_scope=(
            getattr(runtime_target, "account_scope", None)
            if runtime_target is not None
            else settings.account_region
        ),
        account_region=settings.account_region,
        project_id=settings.project_id or get_project_id(),
        dry_run=dry_run,
        started_at=datetime.now(timezone.utc),
        summary={
            "strategy_display_name": settings.strategy_display_name,
            "strategy_display_name_localized": settings.strategy_display_name,
        },
    )


def _plugin_report_fields(result: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, value in result.items():
        if key in {"strategy_plugins", "routine_observation_counts"} or key.startswith("strategy_plugin_alert_"):
            fields[key] = value
    return fields


def _strategy_result_summary(result: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    submitted_orders = list(result.get("submitted_orders") or ())
    skipped_orders = list(result.get("skipped_orders") or ())
    execution_notes = list(result.get("execution_notes") or ())
    orders_previewed_count = len(submitted_orders) if dry_run else 0
    summary = {
        "action_done": bool(result.get("action_done")),
        "execution_status": result.get("strategy_run_stage"),
        "order_events_count": len(submitted_orders),
        "orders_previewed_count": orders_previewed_count,
        "orders_skipped_count": len(skipped_orders),
        "notes_count": len(execution_notes),
        "dry_run_order_preview_available": bool(dry_run and orders_previewed_count > 0),
        "strategy_run_period": result.get("strategy_run_period"),
        "strategy_run_stage": result.get("strategy_run_stage"),
        "strategy_run_persisted": result.get("strategy_run_persisted"),
        "session_reused": bool(result.get("session_reused")),
        "live_trading_enabled": bool(result.get("live_trading_enabled")),
        "notification_sent": bool(result.get("notification_sent")),
        "notification_suppressed": bool(result.get("notification_suppressed")),
        **_plugin_report_fields(result),
    }
    if result.get("notification_error"):
        summary["notification_error"] = result.get("notification_error")
    if dry_run and submitted_orders:
        summary["orders_previewed"] = submitted_orders
    if skipped_orders:
        summary["orders_skipped"] = skipped_orders
    if execution_notes:
        summary["execution_notes"] = execution_notes
    for key in ("bucket_e_cap", "trim_alert_triggered", "bucket_e_buy_paused", "central_halt"):
        if key in result and result[key] is not None:
            summary[key] = result[key]
    from firstrade_platform.notifications.digest_snapshot.digest_candidates import cycle_evidence
    from firstrade_platform.notifications.unified import known_pending_orders
    evidence = dict(result)
    if not evidence.get("execution_status") and result.get("ok") is True:
        evidence["execution_status"] = "completed"
    summary["notification_digest"] = cycle_evidence(evidence, submitted_orders, dry_run=dry_run,
                                                      known_pending=known_pending_orders(result))
    return summary


def _strategy_result_diagnostics(result: dict[str, Any]) -> dict[str, Any]:
    diagnostics: dict[str, Any] = {}
    signal_snapshot = result.get("signal_snapshot")
    if signal_snapshot:
        diagnostics["signal_snapshot"] = signal_snapshot
    for key in (
        "strategy_plugin_error",
        "strategy_plugin_alert_error",
        "strategy_run_persistence_error",
        "execution_blocked",
        "execution_block_retryable",
        "execution_blocking_skips",
        "funding_blocked",
        "bucket_e_cap",
        "trim_alert_triggered",
        "bucket_e_buy_paused",
        "central_halt",
        "error",
    ):
        value = result.get(key)
        if value is not None and value not in ("", [], {}):
            diagnostics[key] = value
    return diagnostics


def _strategy_result_http_status(result: dict[str, Any]) -> int:
    if is_expected_funding_skip(result):
        return 200
    if result.get("execution_blocked") and result.get("execution_block_retryable"):
        return 500
    return 200


def _persist_runtime_report(report: dict[str, Any]) -> str | None:
    persisted = persist_runtime_report(
        report,
        cloud_prefix_uri=os.getenv("QSL_EXECUTION_REPORT_GCS_URI") or os.getenv("EXECUTION_REPORT_GCS_URI"),
        project_id=get_project_id(),
    )
    if isinstance(persisted, str):
        return persisted
    return getattr(persisted, "gcs_uri", None) or getattr(persisted, "local_path", None)


def _report_archive_confirmed(report: dict[str, Any], report_path: str | None) -> bool:
    from quant_platform_kit.common.runtime_reports import build_runtime_report_cloud_uri
    prefix = os.getenv("QSL_EXECUTION_REPORT_GCS_URI") or os.getenv("EXECUTION_REPORT_GCS_URI")
    if not prefix or not isinstance(report_path, str):
        return False
    try:
        expected = build_runtime_report_cloud_uri(report, cloud_prefix_uri=prefix)
    except (TypeError, ValueError):
        return False
    artifacts = report.get("artifacts")
    return (isinstance(artifacts, dict) and report_path == expected
            and artifacts.get("runtime_report_cloud_uri") == expected)


def _force_strategy_run_env() -> bool:
    return _flag("FIRSTRADE_FORCE_RUN")


def _market_open_skip_payload(*, market_open: bool, error: Exception | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": True,
        "status": "skipped",
        "skip_reason": "market_closed",
        "action_done": False,
        "submitted_orders": [],
        "skipped_orders": [{"reason": "market_closed"}],
    }
    if error is not None:
        payload["market_hours_check_error"] = f"{type(error).__name__}: {error}"
    if _force_strategy_run_env() and not market_open:
        payload["market_hours_bypass_requested"] = True
    return payload


def _live_order_execution_env() -> bool:
    return not resolve_dry_run_env(os.environ, "FIRSTRADE_DRY_RUN_ONLY")


def _is_preview_or_readonly_request() -> bool:
    if not has_request_context():
        return False
    return str(getattr(request, "path", "") or "").strip() in {
        "/dry-run",
        "/probe",
        "/session-renew",
        "/account-facts-sync",
    }


def _should_skip_for_market_hours(
    *,
    live_order_execution: bool | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    if live_order_execution is None:
        live_order_execution = _live_order_execution_env()
    if _force_strategy_run_env() and (
        _is_preview_or_readonly_request()
        or (not live_order_execution and not has_request_context())
    ):
        return False, None
    effective_calendar = "NYSE" if not _is_preview_or_readonly_request() else MARKET_CALENDAR
    effective_timezone = "America/New_York" if not _is_preview_or_readonly_request() else MARKET_TIMEZONE
    try:
        session, session_allowed = session_gate(
            datetime.now(ZoneInfo(effective_timezone)),
            enabled_sessions=frozenset({Session.REGULAR}),
        )
    except Exception as exc:
        print(f"Firstrade market hours check failed: {exc}", flush=True)
        return True, _market_open_skip_payload(market_open=False, error=exc)
    if not session_allowed:
        print(
            f"Firstrade strategy run skipped: US equity session={session.value} is not enabled.",
            flush=True,
        )
        return True, _market_open_skip_payload(market_open=False)
    market_open = is_market_open_now(
        calendar_name=effective_calendar,
        timezone_name=effective_timezone,
    )
    error = None
    if isinstance(market_open, tuple):
        market_open, error = market_open
    if market_open:
        return False, None
    print(
        "Firstrade strategy run skipped: outside US equity regular session.",
        flush=True,
    )
    if error is not None:
        print(f"Firstrade market hours check failed: {error}", flush=True)
    return True, _market_open_skip_payload(market_open=False, error=error)


def _verified_account_facts_binding(account: str, settings: PlatformRuntimeSettings) -> str | None:
    """Bind the account selected by this cycle to the existing facts identity."""
    target = settings.runtime_target
    scope = getattr(target, "account_scope", None)
    deployment = getattr(target, "deployment_selector", None)
    service = _service_name()
    configured = os.environ.get("FIRSTRADE_ACCOUNT_FACTS_SOURCE_BINDING_ID", "")
    if not all(isinstance(value, str) and value for value in (account, scope, deployment, service)):
        return None
    identity = {"platform": "firstrade", "service_name": service,
                "deployment_selector": deployment, "account_scope": scope,
                "broker_account_id": account}
    actual = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return actual if actual == configured else None


def _run_strategy_cycle_with_report(
    *,
    dry_run_override: bool | None = None,
    send_cycle_notification: bool = True,
    dispatch_plugin_alerts: bool = True,
) -> dict[str, Any]:
    settings = _runtime_settings(dry_run_override=dry_run_override)
    dry_run = bool(settings.dry_run_only)
    report = _build_runtime_report(settings, dry_run=dry_run)
    verified_binding = None

    def capture_verified_account(account: str) -> None:
        nonlocal verified_binding
        verified_binding = _verified_account_facts_binding(account, settings)

    def persist_private_report() -> str | None:
        if verified_binding is not None:
            report["account_facts_source_binding_id"] = verified_binding
        try:
            return _persist_runtime_report(report)
        finally:
            report.pop("account_facts_source_binding_id", None)

    from firstrade_platform.notifications.unified import notify_cycle
    unified = bool(send_cycle_notification)
    try:
        cycle_options = {
            "runtime_settings": settings,
            "send_cycle_notification": False if unified else send_cycle_notification,
            "dispatch_plugin_alerts": dispatch_plugin_alerts,
        }
        if os.environ.get("FIRSTRADE_ACCOUNT_FACTS_SOURCE_BINDING_ID"):
            cycle_options["verified_account_callback"] = capture_verified_account
        result = run_strategy_cycle(**cycle_options)
        attach_strategy_result_execution_receipt(report, result, dry_run=dry_run)
        finalize_runtime_report(
            report,
            status=strategy_result_report_status(result),
            summary=_strategy_result_summary(result, dry_run=dry_run),
            diagnostics=_strategy_result_diagnostics(result),
        )
        report_path = None
        try:
            report_path = persist_private_report()
            if report_path:
                print(f"execution_report {report_path}", flush=True)
        except Exception as persist_exc:
            print(f"failed to persist execution report: {persist_exc}", flush=True)
        if unified:
            from firstrade_platform.application.rebalance_service import _publish_cycle_notification
            from firstrade_platform.notifications.unified import alert_text, coverage_locale, cycle_kind
            routine = cycle_kind(result) in {"routine_cycle", "order_submitted", "fill"}
            if dry_run and routine:
                result["notification_consolidation"] = {"route": "preview", "candidate_persisted": False}
                result["notification_sent"] = False
                return result
            def send_failure():
                return build_sender(settings.tg_token, settings.tg_chat_id)(
                    alert_text("candidate_write_failure", coverage_locale()))
            if not _report_archive_confirmed(report, report_path):
                if routine or result.get("routine_observation_counts"):
                    try:
                        send_failure()
                    except Exception:
                        print("notification_consolidation_failed; coverage_unknown", flush=True)
                if routine:
                    result["notification_consolidation"] = {"route": "failed", "candidate_persisted": False}
                    result["notification_sent"] = False
                    return result
                result["report_persistence_error"] = "execution_report_write_unconfirmed"
            delivery = notify_cycle(report, result, settings=settings,
                send=lambda: _publish_cycle_notification(result, settings=settings),
                send_failure=send_failure)
            result["notification_consolidation"] = delivery
            result["notification_sent"] = delivery.get("transport_acknowledged") is True
            if delivery.get("route") == "digest_candidate":
                result["notification_suppressed_reason"] = "deferred_digest"
        return result
    except Exception as exc:
        append_runtime_report_error(
            report,
            stage="strategy_cycle",
            message=str(exc),
            error_type=type(exc).__name__,
        )
        attach_unknown_failure_execution_receipt(report)
        finalize_runtime_report(report, status="error")
        try:
            report_path = persist_private_report()
            if report_path:
                print(f"execution_report {report_path}", flush=True)
        except Exception as persist_exc:
            print(f"failed to persist execution report: {persist_exc}", flush=True)
        raise


def _evaluate_paper_dry_run_admission() -> dict[str, object] | None:
    """Load only release identity needed for an opt-in pre-preview gate."""
    if not paper_dry_run_admission_requested(os.environ):
        return None
    try:
        runtime_target = _runtime_settings(dry_run_override=True).runtime_target
    except (EnvironmentError, ValueError):
        runtime_target = None
    return evaluate_paper_dry_run_admission(runtime_target=runtime_target, env=os.environ)


def _paper_command_consumer_session_date() -> str:
    return datetime.now(ZoneInfo(MARKET_TIMEZONE)).date().isoformat()


def _read_only_execution_ledger_digest(*, runtime_target: object, project_id: str | None) -> tuple[str, int]:
    """Read the durable execution ledger without changing it."""

    from quant_platform_kit.common.execution_state import build_execution_marker_store_from_env

    store = build_execution_marker_store_from_env(
        platform_env_prefix="FIRSTRADE",
        env_reader=os.getenv,
        project_id=project_id,
    )
    return store.calculate_recent_ledger_digest(
        platform=str(getattr(runtime_target, "platform_id", "") or ""),
        strategy_profile=str(getattr(runtime_target, "strategy_profile", "") or ""),
        account_scope=str(getattr(runtime_target, "account_scope", "") or ""),
        execution_mode="live",
    )


def _handle_reconciliation():
    """Return a private, redacted, no-order reconciliation candidate only."""

    if not reconciliation_enabled(os.getenv):
        return jsonify({"status": "blocked", "reason": "broker_reconciliation_disabled"}), 503
    client = None
    try:
        settings = _runtime_settings()
        runtime_target = settings.runtime_target
        validate_reconciliation_preconditions(
            runtime_target=runtime_target,
            client_builder=READ_ONLY_BROKER_RECONCILIATION_CLIENT_BUILDER,
            env_reader=os.getenv,
        )
        requested_account = str(os.getenv("FIRSTRADE_ACCOUNT") or "").strip()
        if not requested_account:
            raise FirstradeReconciliationUnavailable("Firstrade reconciliation requires an explicit account.")
        client = READ_ONLY_BROKER_RECONCILIATION_CLIENT_BUILDER()
        observations = collect_read_only_reconciliation_observations(
            client,
            requested_account=requested_account,
        )
        candidate = build_reconciliation_candidate(
            observations=observations,
            runtime_target=runtime_target,
            project_id=settings.project_id or get_project_id(),
            ledger_digest_reader=lambda: _read_only_execution_ledger_digest(
                runtime_target=runtime_target,
                project_id=settings.project_id or get_project_id(),
            ),
            env_reader=os.getenv,
        )
        return jsonify(validate_reconciliation_candidate(candidate)), 200
    except FirstradeReconciliationUnavailable:
        return jsonify({"status": "blocked", "reason": "broker_reconciliation_unavailable"}), 503
    except Exception:
        return jsonify({"status": "blocked", "reason": "broker_reconciliation_unavailable"}), 503
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass  # Cleanup must not expose provider details or change the safe response.


def _paper_command_consumer_runtime_is_isolated(settings: PlatformRuntimeSettings) -> bool:
    """Require an explicitly disabled, cash-only paper runtime."""

    runtime_target = settings.runtime_target
    return bool(
        runtime_target is not None
        and settings.dry_run_only
        and not settings.runtime_target_enabled
        and settings.cash_only_execution
        and str(getattr(runtime_target, "execution_mode", "") or "").strip().lower() == "paper"
    )


def run_paper_execution_command_consumer() -> dict[str, object]:
    """Verify due paper commands through read-only Firstrade account evidence.

    This function is intentionally outside ``run_strategy_cycle``. It creates
    neither an execution port nor a stock-order request, and opens the
    Firstrade session only after the shared consumer accepts the release and
    exact platform/account/strategy delivery binding.
    """

    settings = _runtime_settings()
    if not _paper_command_consumer_runtime_is_isolated(settings):
        raise RuntimeError(
            "paper command consumer requires RUNTIME_TARGET_ENABLED=false, "
            "FIRSTRADE_DRY_RUN_ONLY=true, a paper runtime target, and cash-only execution"
        )
    if not resolve_paper_execution_command_consumer_enabled(
        env_reader=os.getenv,
        dry_run_only=settings.dry_run_only,
    ):
        raise RuntimeError("paper command consumer is not enabled")
    requested_account = str(os.getenv("FIRSTRADE_ACCOUNT") or "").strip()
    if not requested_account:
        raise RuntimeError("paper command consumer requires an explicit FIRSTRADE_ACCOUNT")

    runtime_target = settings.runtime_target
    expected_release = getattr(runtime_target, "strategy_release", None)
    expected_binding = {
        "platform": "firstrade",
        "account_scope": str(getattr(runtime_target, "account_scope", "") or "unknown"),
        "strategy_profile": str(getattr(runtime_target, "strategy_profile", "") or "unknown"),
    }
    store = build_execution_command_store_from_env(
        platform_env_prefix="FIRSTRADE",
        env_reader=os.getenv,
        project_id=settings.project_id or get_project_id(),
    )
    if not store.cloud_prefix_uri and not store.local_dir:
        raise RuntimeError("Firstrade paper command consumer requires an execution command store")
    strategy_runtime = load_strategy_runtime(
        settings.strategy_profile,
        runtime_settings=settings,
        logger=lambda message: print(message, flush=True),
    )
    managed_symbols = tuple(strategy_runtime.managed_symbols)
    if not managed_symbols:
        raise RuntimeError("Firstrade paper command consumer requires configured managed symbols")

    report = _build_runtime_report(settings, dry_run=True)
    broker_adapters = None
    market_data_port = None

    def _broker_adapters():
        nonlocal broker_adapters
        if broker_adapters is None:
            credentials = FirstradeCredentials.from_env()
            client = FirstradeBrokerClient(
                credentials,
                live_trading_enabled=False,
            ).connect()
            account = client.select_account(requested_account)
            broker_adapters = build_runtime_broker_adapters(
                client=client,
                account=account,
                strategy_symbols=managed_symbols,
                account_hash=mask_account_id(account),
                live_orders=False,
                live_order_ack=False,
                cash_only_execution=True,
            )
        return broker_adapters

    def _load_portfolio():
        return _broker_adapters().build_reconciled_paper_portfolio_snapshot()

    def _load_quote(symbol: str):
        nonlocal market_data_port
        if market_data_port is None:
            market_data_port = _broker_adapters().build_market_data_port()
        return market_data_port.get_quote(symbol)

    try:
        result = consume_due_paper_execution_commands(
            store=store,
            as_of_session=_paper_command_consumer_session_date(),
            claimant=_service_name(),
            portfolio_loader=_load_portfolio,
            quote_loader=_load_quote,
            managed_symbols=managed_symbols,
            runtime_release_receipt=build_runtime_loaded_receipt(
                strategy_release=expected_release,
            ),
            expected_strategy_release=expected_release,
            expected_command_binding=expected_binding,
        )
        finalize_runtime_report(
            report,
            status="ok" if result.get("status") == "ok" else "skipped",
            summary={"paper_execution_command_consumer": result},
        )
        return result
    except Exception as exc:
        append_runtime_report_error(
            report,
            stage="paper_execution_command_consumer",
            message=_safe_exception_text(exc),
            error_type=type(exc).__name__,
        )
        finalize_runtime_report(report, status="error")
        raise
    finally:
        try:
            report_path = _persist_runtime_report(report)
            if report_path:
                print(f"execution_report {report_path}", flush=True)
        except Exception as persist_exc:
            print(f"failed to persist execution report: {persist_exc}", flush=True)


@app.get("/")
def service_info():
    return jsonify(
        {
            "service": "firstrade-platform",
            "api_kind": "unofficial-reverse-engineered",
            "strategy_domain": "us_equity",
            "live_trading_enabled": is_live_trading_enabled(),
            "smoke_on_http": _flag("FIRSTRADE_RUN_SMOKE_ON_HTTP"),
            "session_check_on_http": _flag("FIRSTRADE_RUN_SESSION_CHECK_ON_HTTP"),
            "strategy_run_on_http": _flag("FIRSTRADE_RUN_STRATEGY_ON_HTTP"),
            "as_of": datetime.now(timezone.utc).isoformat(),
        }
    )


@app.get("/profiles")
def profiles():
    return jsonify(
        {
            "platform": "firstrade",
            "strategy_domain": "us_equity",
            "profiles": get_platform_profile_status_matrix(),
        }
    )


@app.get("/smoke")
def smoke():
    if not _flag("FIRSTRADE_RUN_SMOKE_ON_HTTP"):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Set FIRSTRADE_RUN_SMOKE_ON_HTTP=true to allow HTTP-triggered quote validation.",
                }
            ),
            403,
        )
    try:
        credentials = FirstradeCredentials.from_env()
        client = FirstradeBrokerClient(
            credentials,
            live_trading_enabled=is_live_trading_enabled(),
        ).connect()
        account = client.select_account(os.getenv("FIRSTRADE_ACCOUNT") or None)
        symbol = os.getenv("FIRSTRADE_SMOKE_SYMBOL", "SPY")
        return jsonify(
            {
                "ok": True,
                "api_kind": "unofficial-reverse-engineered",
                "selected_account": mask_account_id(account),
                "quote": client.get_quote(account, symbol),
            }
        )
    except FirstradePlatformError as exc:
        return jsonify({"ok": False, "error": _safe_exception_text(exc)}), 500


def session_check():
    if not _flag("FIRSTRADE_RUN_SESSION_CHECK_ON_HTTP"):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": (
                        "Set FIRSTRADE_RUN_SESSION_CHECK_ON_HTTP=true to allow HTTP-triggered "
                        "read-only Firstrade session and account-state checks."
                    ),
                }
            ),
            403,
        )
    try:
        return jsonify(run_session_check())
    except FirstradePlatformError as exc:
        notification_attempted = _notify_runtime_error(exc)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": _safe_exception_text(exc),
                    "runtime_error_notification_attempted": notification_attempted,
                }
            ),
            500,
        )
    except Exception as exc:
        notification_attempted = _notify_runtime_error(exc)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": _safe_exception_text(exc, include_type=True),
                    "runtime_error_notification_attempted": notification_attempted,
                }
            ),
            500,
        )


@app.post("/run")
def run_strategy():
    if not _flag("FIRSTRADE_RUN_STRATEGY_ON_HTTP"):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": (
                        "Set FIRSTRADE_RUN_STRATEGY_ON_HTTP=true to allow HTTP-triggered "
                        "strategy evaluation and guarded order routing."
                    ),
                }
            ),
            403,
        )
    if not _runtime_target_enabled_env():
        return jsonify({"ok": True, "status": "skipped", "skip_reason": "runtime_target_disabled"}), 200
    try:
        if not _runtime_settings().runtime_target_enabled:
            return jsonify({"ok": True, "status": "skipped", "skip_reason": "runtime_target_disabled"}), 200
        skip_for_market, skip_payload = _should_skip_for_market_hours()
        if skip_for_market and skip_payload is not None:
            return jsonify(skip_payload), 200
        result = _run_strategy_cycle_with_report()
        return jsonify(result), _strategy_result_http_status(result)
    except (FirstradePlatformError, EnvironmentError, ValueError) as exc:
        notification_attempted = _handle_strategy_run_exception(exc)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": _safe_exception_text(exc),
                    "runtime_error_notification_attempted": notification_attempted,
                }
            ),
            500,
        )
    except Exception as exc:
        notification_attempted = _handle_strategy_run_exception(exc)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": _safe_exception_text(exc, include_type=True),
                    "runtime_error_notification_attempted": notification_attempted,
                }
            ),
            500,
        )


@app.post("/dry-run")
@app.get("/dry-run")
def dry_run():
    skip_for_market, skip_payload = _should_skip_for_market_hours()
    if skip_for_market and skip_payload is not None:
        return jsonify(skip_payload), 200
    try:
        admission_audit = _evaluate_paper_dry_run_admission()
        if admission_audit is not None and admission_audit["status"] != "admitted":
            return (
                jsonify(
                    {
                        "ok": False,
                        "status": "blocked",
                        "action_done": False,
                        "submitted_orders": [],
                        "skipped_orders": [{"reason": "paper_execution_admission_blocked"}],
                        "paper_execution_admission": admission_audit,
                    }
                ),
                409,
            )
        result = _run_strategy_cycle_with_report(
            dry_run_override=True,
            send_cycle_notification=False,
            dispatch_plugin_alerts=False,
        )
        if admission_audit is not None:
            result = {**result, "paper_execution_admission": admission_audit}
        return jsonify(result)
    except (FirstradePlatformError, EnvironmentError, ValueError) as exc:
        notification_attempted = _handle_strategy_run_exception(exc)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": _safe_exception_text(exc),
                    "runtime_error_notification_attempted": notification_attempted,
                }
            ),
            500,
        )
    except Exception as exc:
        notification_attempted = _handle_strategy_run_exception(exc)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": _safe_exception_text(exc, include_type=True),
                    "runtime_error_notification_attempted": notification_attempted,
                }
            ),
            500,
        )


@app.post("/paper-command-consumer")
def paper_execution_command_consumer():
    """Manual-only endpoint for isolated paper command reconciliation."""

    try:
        return jsonify(run_paper_execution_command_consumer())
    except (FirstradePlatformError, EnvironmentError, ValueError) as exc:
        notification_attempted = _handle_strategy_run_exception(exc)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": _safe_exception_text(exc),
                    "runtime_error_notification_attempted": notification_attempted,
                }
            ),
            500,
        )
    except Exception as exc:
        notification_attempted = _handle_strategy_run_exception(exc)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": _safe_exception_text(exc, include_type=True),
                    "runtime_error_notification_attempted": notification_attempted,
                }
            ),
            500,
        )


@app.post("/reconcile")
def reconcile():
    return _handle_reconciliation()


@app.post("/account-facts-sync")
def account_facts_sync():
    if os.environ.get("FIRSTRADE_ACCOUNT_FACTS_SYNC_ENABLED") != "true":
        return jsonify({"ok": False, "error": "disabled"}), 404

    try:
        config = load_account_facts_publish_config(os.environ, allow_missing_account=True)
    except AccountFactsPublishError as exc:
        return jsonify({"ok": False, "error": exc.reason_code}), 503

    authorization = request.headers.get("Authorization", "")
    expected = f"Bearer {config.sync_token}"
    user_agent = request.headers.get("User-Agent", "")
    # Cloud Scheduler may place the Google ID token in Authorization even when a
    # custom sync token header is configured; Cloud Run IAM already validated it.
    scheduler_oidc = (
        user_agent.startswith("Google-Cloud-Scheduler")
        and authorization.startswith("Bearer ")
        and authorization.count(".") == 2
    )
    if authorization != expected and not scheduler_oidc:
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    try:
        settings = _runtime_settings()
        runtime_target = settings.runtime_target
        if (
            runtime_target is None
            or getattr(runtime_target, "platform_id", None) != "firstrade"
        ):
            raise AccountFactsPublishError("runtime_target_mismatch")
        account_selectors = getattr(runtime_target, "account_selector", ())
        if isinstance(account_selectors, str):
            account_selectors = (account_selectors,)
        if not isinstance(account_selectors, (tuple, list)) or len(account_selectors) != 1:
            raise AccountFactsPublishError("runtime_target_account_selector_invalid")
        config = bind_account_facts_runtime_selector(config, account_selectors[0])
        if getattr(runtime_target, "account_scope", None) != config.account_scope:
            raise AccountFactsPublishError("runtime_target_mismatch")
    except AccountFactsPublishError as exc:
        status = 409 if exc.reason_code in {
            "runtime_target_mismatch",
            "runtime_target_account_selector_invalid",
            "account_identity_mismatch",
        } else 503
        return jsonify({"ok": False, "error": exc.reason_code}), status
    except Exception:
        return jsonify({"ok": False, "error": "runtime_target_unavailable"}), 503

    client = None
    external_flow_payload = None
    try:
        client = READ_ONLY_ACCOUNT_FACTS_CLIENT_BUILDER()
        expected_account = config.account_id
        try:
            broker_accounts = client.account_numbers()
        except Exception:
            broker_accounts = None
        if (
            isinstance(expected_account, str)
            and isinstance(broker_accounts, list)
            and expected_account not in broker_accounts
            and len(broker_accounts) == 1
            and isinstance(broker_accounts[0], str)
            and broker_accounts[0]
        ):
            # RUNTIME_TARGET account_selector may be a deployment label (e.g. platform id)
            # rather than the Firstrade broker account number. For single-account brokers,
            # bind the sole returned account for read-only facts publish only.
            sole = broker_accounts[0]
            app.logger.warning(
                "account_facts_sync sole_account_fallback selector=%s sole=%s",
                mask_account_id(expected_account),
                mask_account_id(sole),
            )
            config = bind_account_facts_runtime_selector(
                replace(config, account_id=None),
                sole,
            )
            expected_account = config.account_id
        observation = collect_firstrade_account_facts(
            client,
            expected_account=expected_account,
            include_positions=config.position_currency is not None,
        )
        payload = build_firstrade_account_snapshot(
            observation,
            config,
            account_scope=str(runtime_target.account_scope),
        )
        history_reader = getattr(client, "get_account_history_read_only", None)
        if callable(history_reader) and isinstance(expected_account, str) and expected_account:
            try:
                end_d = datetime.now(timezone.utc).date() - timedelta(days=1)
                start_d = end_d - timedelta(days=30)
                raw_history = history_reader(expected_account, start_d.isoformat(), end_d.isoformat())
                external_flow_payload = build_firstrade_external_flow_payload(
                    raw_history,
                    target_id=config.target_id,
                    source_binding_id=config.source_binding_id,
                    account_scope=str(runtime_target.account_scope),
                    account_selector="default",
                    account_id=expected_account,
                    period_start=start_d.isoformat(),
                    period_end=end_d.isoformat(),
                )
            except Exception as flow_exc:
                app.logger.warning("account_facts_sync external_flow_read_skipped err=%s", type(flow_exc).__name__)
    except AccountFactsUnavailable as exc:
        if exc.__cause__ is not None:
            cached_cause = exc.__cause__ if isinstance(exc.__cause__, FirstradeCachedSessionError) else None
        elif not exc.__suppress_context__ and isinstance(exc.__context__, FirstradeCachedSessionError):
            cached_cause = exc.__context__
        else:
            cached_cause = None
        _log_account_facts_failure(
            exc.reason_code,
            cached_cause.stage if cached_cause is not None else "unclassified",
            cached_cause.http_status if cached_cause is not None else None,
        )
        body = {"ok": False, "error": exc.reason_code}
        if cached_cause is not None:
            body["reason_code"] = _safe_readonly_session_reason(cached_cause)
        return jsonify(body), 503
    except AccountFactsPublishError as exc:
        _log_account_facts_failure(exc.reason_code)
        return jsonify({"ok": False, "error": exc.reason_code}), 503
    except FirstradePlatformError as exc:
        cached_session_error = isinstance(exc, FirstradeCachedSessionError)
        _log_account_facts_failure(
            exc.reason_code if cached_session_error else "readonly_client_unavailable",
            exc.stage if cached_session_error else "unclassified",
            exc.http_status if cached_session_error else None,
        )
        body = {"ok": False, "error": "readonly_client_unavailable"}
        if cached_session_error:
            body["reason_code"] = _safe_readonly_session_reason(exc)
        return jsonify(body), 503
    except Exception:
        _log_account_facts_failure("account_facts_unavailable")
        return jsonify({"ok": False, "error": "account_facts_unavailable"}), 503
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    try:
        archive_cached_account_facts(observation)
    except Exception:
        _log_account_facts_failure("funds_archive_unavailable")
        return jsonify({"ok": False, "error": "funds_archive_unavailable"}), 503

    try:
        publish_firstrade_account_snapshot(payload, config)
    except AccountFactsPublishError as exc:
        _log_account_facts_failure(exc.reason_code)
        status = 502 if exc.reason_code.startswith("sync_") else 503
        return jsonify({"ok": False, "error": exc.reason_code}), status
    app.logger.info("account_facts_sync published ok")
    if external_flow_payload is not None:
        try:
            flow_res = publish_firstrade_external_flows(
                external_flow_payload,
                sync_url=config.sync_url,
                sync_token=config.sync_token,
            )
            app.logger.info("account_facts_sync external_flow_sync status=%s", flow_res.get("status"))
        except Exception as flow_pub_exc:
            app.logger.warning("account_facts_sync external_flow_publish_failed err=%s", type(flow_pub_exc).__name__)
    return jsonify({"ok": True, "stored": True}), 200


@app.post("/probe")
def probe():
    return session_check()


@app.post("/session-renew")
def session_renew():
    """Manual-only read-only session renewal (Cloud Run IAM / internal ingress like /probe).

    Logs in once, persists the session cache, reads balances. Never runs strategy or orders,
    and never reads or changes the monthly session-check marker.
    """
    if not _flag("FIRSTRADE_RUN_SESSION_CHECK_ON_HTTP"):
        return jsonify({"ok": False, "error": "session_check_on_http_disabled"}), 403
    try:
        return jsonify(run_forced_session_renewal())
    except FirstradeMfaRequired:
        app.logger.warning("session_renew mfa_required")
        return jsonify({"ok": False, "error": "mfa_required"}), 409
    except Exception:
        # SDK/provider exceptions may contain credentials; never log their details or chain.
        app.logger.warning("session_renew failed reason=session_renew_failed")
        return jsonify({"ok": False, "error": "session_renew_failed"}), 503


@app.post("/monitor-dispatch")
@app.get("/monitor-dispatch")
def monitor_dispatch():
    if request.method == "GET":
        return jsonify({"ok": True, "message": "use POST to dispatch due monitor checks"})
    try:
        return jsonify(dispatch_due_monitors(load_monitor_targets()))
    except Exception as exc:
        notification_attempted = _handle_strategy_run_exception(exc)
        return (
            jsonify(
                {
                    "ok": False,
                    "error": _safe_exception_text(exc, include_type=True),
                    "runtime_error_notification_attempted": notification_attempted,
                }
            ),
            500,
        )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
