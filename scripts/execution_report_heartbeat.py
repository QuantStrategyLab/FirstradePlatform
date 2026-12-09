#!/usr/bin/env python3
"""Verify that an expected runtime report was written recently."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import urllib.request
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from quant_platform_kit.common.execution_heartbeat_io import (
    base_report_uris,
    cat_gcs_json,
    describe_scheduler_job,
    enabled_value,
    env_bool,
    hydrate_runtime_target_schedules,
    list_gcs_objects,
    load_telegram_token_from_secret,
    month_segments,
    notice,
    notification_locale,
    object_updated_at,
    object_uri,
    parse_timestamp,
    payload_account_scope,
    payload_service_name,
    report_errors,
    report_execution_status,
    report_globs,
    report_notification_failure,
    report_status,
    run_gcloud,
    runtime_target_enabled,
    runtime_target_payload,
    scheduler_location,
    send_telegram,
    split_values,
    telegram_secret_project,
)
from quant_platform_kit.common.execution_receipts import validate_execution_receipt
from quant_platform_kit.common.operational_notification_localization import (
    format_operational_alert,
    format_operational_heartbeat_status,
)

from quant_platform_kit.common.runtime_heartbeat_policy import filter_due_targets, filter_services_for_targets, load_runtime_targets, match_payload_target, runtime_target_configuration_has_enabled_targets, runtime_target_configuration_present, target_key, target_label, target_latest_due_at


DEFAULT_ACCEPT_STATUSES = {"ok", "skipped", "success", "completed", "no_action"}
DEFAULT_REJECT_STATUSES = {"error", "failed", "failure", "cancelled", "canceled", "timed_out"}
DEFAULT_ACCEPT_STAGES = {
    "DRY_RUN_COMPLETED",
    "FUNDING_BLOCKED",
    "NO_ACTION",
    "ORDERS_PLANNED",
    "PARTIAL_SUBMITTED",
    "RECONCILED",
    "SUBMITTED",
    "COMPLETED",
}
DEFAULT_REJECT_STAGES = {"ERROR", "EXECUTION_BLOCKED", "FAILED", "FAILURE"}


def _split_values(raw: str | None) -> list[str]:
    return split_values(raw)


def _env_bool(name: str, default: bool = False) -> bool:
    return env_bool(name, default)


def _notification_locale() -> str:
    return notification_locale()


def _notice(key: str, /, **values: object) -> str:
    return notice(key, **values)


def _enabled_value(value: Any, *, default: bool = True) -> bool:
    return enabled_value(value, default=default)


def _parse_day_of_month_field(raw: str) -> set[int] | None:
    text = str(raw or "").strip()
    if not text or text in {"*", "?"}:
        return None
    days: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            try:
                step = max(1, int(step_text))
            except ValueError:
                return None
        if "-" in part:
            start_text, end_text = part.split("-", 1)
            try:
                start = int(start_text)
                end = int(end_text)
            except ValueError:
                return None
            if start > end:
                return None
            days.update(day for day in range(start, end + 1, step) if 1 <= day <= 31)
            continue
        try:
            day = int(part)
        except ValueError:
            return None
        if 1 <= day <= 31:
            days.add(day)
    return days or None


def _runtime_target_payload() -> dict[str, Any]:
    return runtime_target_payload()


def _runtime_target_enabled() -> bool:
    return runtime_target_enabled()


def _runtime_target_scheduler() -> dict[str, Any]:
    payload = _runtime_target_payload()
    scheduler = payload.get("scheduler") if isinstance(payload, dict) else None
    return scheduler if isinstance(scheduler, dict) else {}


def _heartbeat_skip_reason_for_schedule(since: dt.datetime, now: dt.datetime) -> str | None:
    scheduler = _runtime_target_scheduler()
    cron = str(scheduler.get("main_time") or "").strip()
    fields = cron.split()
    # Restricted DOM and DOW use OR; DOM alone cannot prove the schedule is idle.
    if len(fields) != 5 or fields[4] != "*":
        return None
    expected_days = _parse_day_of_month_field(fields[2])
    if not expected_days:
        return None
    timezone_name = str(scheduler.get("timezone") or "UTC").strip() or "UTC"
    try:
        timezone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    local_since_date = since.astimezone(timezone).date()
    local_now_date = now.astimezone(timezone).date()
    cursor = local_since_date
    while cursor <= local_now_date:
        if cursor.day in expected_days:
            return None
        cursor += dt.timedelta(days=1)
    day_text = ",".join(str(day) for day in sorted(expected_days))
    return (
        f"runtime scheduler main_time is not due today "
        f"({timezone_name} date_window={local_since_date.isoformat()}.."
        f"{local_now_date.isoformat()}; expected day(s)={day_text})"
    )


def _parse_timestamp(value: Any, *, require_timezone: bool = False) -> dt.datetime | None:
    return parse_timestamp(value, require_timezone=require_timezone)


def _month_segments(start: dt.datetime, end: dt.datetime) -> list[str]:
    # Firstrade archives use both separators; keep hyphen and underscore paths.
    segments: list[str] = []
    for month in month_segments(start, end):
        segments.extend([month, month.replace("-", "_")])
    return segments


def _base_report_uris() -> list[str]:
    has_explicit = bool(
        _split_values(os.environ.get("RUNTIME_HEARTBEAT_GCS_URIS"))
        or _split_values(os.environ.get("EXECUTION_REPORT_GCS_URI"))
    )
    if has_explicit:
        return base_report_uris(os.environ)
    # The state bucket is Firstrade's fallback-only report root.
    return base_report_uris(os.environ, include_firstrade_state_bucket=True)


def _load_required_services() -> list[str]:
    services = []
    enabled_target_services = []
    disabled_target_services = []
    for name in (
        "RUNTIME_HEARTBEAT_REQUIRED_SERVICES",
        "CLOUD_RUN_SERVICES",
        "CLOUD_RUN_SERVICE",
    ):
        services.extend(_split_values(os.environ.get(name)))

    raw_targets = (os.environ.get("CLOUD_RUN_SERVICE_TARGETS_JSON") or "").strip()
    if raw_targets:
        try:
            payload = json.loads(raw_targets)
            targets = payload.get("targets") if isinstance(payload, dict) else payload
            if isinstance(targets, list):
                for target in targets:
                    if not isinstance(target, dict):
                        continue
                    runtime_target = target.get("runtime_target") or target.get("runtime_target_json")
                    if isinstance(runtime_target, str):
                        try:
                            runtime_target = json.loads(runtime_target)
                        except json.JSONDecodeError:
                            runtime_target = {}
                    enabled_value = target.get("runtime_target_enabled")
                    if enabled_value is None:
                        enabled_value = target.get("RUNTIME_TARGET_ENABLED")
                    if enabled_value is None and isinstance(runtime_target, dict):
                        enabled_value = runtime_target.get("runtime_target_enabled")
                    for key in ("service", "service_name", "cloud_run_service"):
                        value = target.get(key) or (
                            runtime_target.get(key) if isinstance(runtime_target, dict) else None
                        )
                        if value:
                            target_services = _split_values(str(value))
                            if _enabled_value(enabled_value, default=True):
                                enabled_target_services.extend(target_services)
                            else:
                                disabled_target_services.extend(target_services)
                            break
        except json.JSONDecodeError:
            pass

    configured_targets = load_runtime_targets(os.environ, include_disabled=True)
    if configured_targets:
        enabled_target_services = [
            str(target.get("service") or "").strip()
            for target in configured_targets
            if target.get("enabled") is True
        ]
        disabled_target_services = [
            str(target.get("service") or "").strip()
            for target in configured_targets
            if target.get("enabled") is False
        ]

    services.extend(enabled_target_services)
    disabled = set(disabled_target_services) - set(enabled_target_services)
    seen = set()
    unique = []
    for service in services:
        if service not in seen and service not in disabled:
            seen.add(service)
            unique.append(service)
    return unique


def _report_globs(since: dt.datetime, now: dt.datetime) -> list[str]:
    patterns = report_globs(
        since,
        now,
        env=os.environ,
        base_uris=_base_report_uris(),
    )
    if _split_values(os.environ.get("RUNTIME_HEARTBEAT_GCS_GLOBS")):
        return patterns
    # The shared globs use "YYYY-MM"; Firstrade also scans "YYYY_MM" archives.
    expanded: list[str] = []
    for pattern in patterns:
        expanded.append(pattern)
        prefix, separator, tail = pattern.partition("/**/")
        if not separator:
            continue
        month, _, remainder = tail.partition("/")
        if re.fullmatch(r"\d{4}-\d{2}", month):
            expanded.append(
                f"{prefix}/**/{month.replace('-', '_')}/{remainder}"
            )
    return expanded


def _run_gcloud(args: list[str]) -> subprocess.CompletedProcess[str]:
    return run_gcloud(args)


def _scheduler_location() -> str:
    return scheduler_location()


def _describe_scheduler_job(
    job_name: str,
    *,
    project: str | None,
) -> dict[str, Any] | None:
    return describe_scheduler_job(
        job_name,
        project=project,
        location=_scheduler_location(),
        env=os.environ,
        runner=_run_gcloud,
    )


def _hydrate_runtime_target_schedules(
    targets: list[dict[str, Any]],
    *,
    project: str | None,
) -> list[dict[str, Any]]:
    return hydrate_runtime_target_schedules(
        targets,
        project=project,
        env=os.environ,
        describe_job=_describe_scheduler_job,
    )


def _project_runner(project: str | None):
    if not project:
        return _run_gcloud

    def runner(args: list[str]) -> subprocess.CompletedProcess[str]:
        return _run_gcloud([*args, "--project", project])

    return runner


def _list_gcs_objects(gcs_glob: str, *, project: str | None) -> list[dict[str, Any]]:
    return list_gcs_objects(gcs_glob, runner=_project_runner(project))


def _cat_gcs_json(uri: str, *, project: str | None) -> dict[str, Any] | None:
    payload = cat_gcs_json(uri, runner=_project_runner(project))
    return payload or None


def _object_uri(entry: dict[str, Any]) -> str:
    return object_uri(entry)


def _object_updated_at(entry: dict[str, Any]) -> dt.datetime | None:
    return object_updated_at(entry)


def _report_errors(payload: dict[str, Any]) -> list[Any]:
    return report_errors(payload)


def _report_status(payload: dict[str, Any]) -> tuple[str, str]:
    summary = payload.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    stage = str(payload.get("stage") or summary.get("stage") or "").strip()
    return report_status(payload), stage


def _report_notification_failure(payload: dict[str, Any]) -> str:
    return report_notification_failure(payload) or ""


def _payload_service_name(payload: dict[str, Any]) -> str:
    return payload_service_name(payload)


def _payload_account_scope(payload: dict[str, Any]) -> str:
    return payload_account_scope(payload)


def _payload_matches(
    payload: dict[str, Any],
    required_services: list[str],
    *,
    required_targets: list[dict[str, Any]] | None = None,
) -> tuple[bool, str, str]:
    expected_platform = (os.environ.get("RUNTIME_HEARTBEAT_REPORT_PLATFORM") or "").strip().lower()
    if expected_platform:
        platform = str(payload.get("platform") or "").strip().lower()
        if platform != expected_platform:
            return False, "", f"platform={platform or '-'}"

    expected_scope = (os.environ.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE") or "").strip().lower()
    if expected_scope:
        account_scope = _payload_account_scope(payload).lower()
        if account_scope != expected_scope:
            return False, "", f"account_scope={account_scope or '-'}"

    service_name = _payload_service_name(payload)
    if required_services and service_name not in required_services:
        return False, service_name, f"service_name={service_name or '-'}"
    if required_targets:
        matched_target, reason = match_payload_target(payload, required_targets)
        if matched_target:
            return True, matched_target, reason
        target_services = {
            str(target.get("service") or "").strip()
            for target in required_targets
        }
        if service_name in target_services:
            return False, service_name, reason
    return True, service_name, "matched filters"


def _is_accepted_report(payload: dict[str, Any]) -> tuple[bool, str]:
    accepted_statuses = {
        value.lower()
        for value in (_split_values(os.environ.get("RUNTIME_HEARTBEAT_ACCEPT_STATUSES")) or DEFAULT_ACCEPT_STATUSES)
    }
    reject_statuses = {
        value.lower()
        for value in (_split_values(os.environ.get("RUNTIME_HEARTBEAT_REJECT_STATUSES")) or DEFAULT_REJECT_STATUSES)
    }
    accepted_stages = {
        value.upper()
        for value in (_split_values(os.environ.get("RUNTIME_HEARTBEAT_ACCEPT_STAGES")) or DEFAULT_ACCEPT_STAGES)
    }
    reject_stages = {
        value.upper()
        for value in (_split_values(os.environ.get("RUNTIME_HEARTBEAT_REJECT_STAGES")) or DEFAULT_REJECT_STAGES)
    }
    allow_errors = _env_bool("RUNTIME_HEARTBEAT_ACCEPT_REPORTS_WITH_ERRORS", False)

    status, stage = _report_status(payload)
    status_key = status.lower()
    stage_key = stage.upper()
    errors = _report_errors(payload)
    notification_failure = _report_notification_failure(payload)
    if errors and not allow_errors:
        return False, f"errors={len(errors)} status={status or '-'} stage={stage or '-'}"
    if notification_failure:
        return False, notification_failure
    if status_key in reject_statuses or stage_key in reject_stages:
        return False, f"rejected status={status or '-'} stage={stage or '-'}"
    summary = payload.get("summary")
    execution_status = str(
        (summary.get("execution_status") if isinstance(summary, dict) else None)
        or payload.get("execution_status")
        or ""
    ).strip().lower()
    if (
        execution_status in {"blocked", "error", "failed", "failure"}
        or execution_status.endswith("_blocked")
    ):
        return False, "rejected inner execution status"
    if status_key and status_key in accepted_statuses:
        return True, f"status={status}"
    if stage_key and stage_key in accepted_stages:
        return True, f"stage={stage}"
    if not status_key and not stage_key and not errors and not _env_bool("RUNTIME_HEARTBEAT_REQUIRE_STATUS", False):
        return True, "report exists"
    return False, f"unaccepted status={status or '-'} stage={stage or '-'}"




def _report_execution_status(payload: dict[str, Any]) -> str:
    return report_execution_status(payload)


def _market_closed_by_calendar(payload: dict[str, Any]) -> bool:
    """Recheck closure across the run; a producer's fail-closed fallback is not proof."""
    try:
        import pandas_market_calendars as mcal
        timezone = ZoneInfo(str(payload.get("market_timezone") or ""))
        started = _parse_timestamp(payload.get("started_at"), require_timezone=True)
        finished = _parse_timestamp(payload.get("finished_at"), require_timezone=True)
        if started is None or finished is None or finished < started:
            return False
        calendar = mcal.get_calendar(str(payload.get("market_calendar") or ""))
        if str(calendar.tz) != str(timezone):
            return False
        schedule = calendar.schedule(
            start_date=started.astimezone(timezone).date(),
            end_date=finished.astimezone(timezone).date(),
        )
        if len(schedule.index) == 0:
            return True
        for _day, session in schedule.iterrows():
            opened = _parse_timestamp(session.get("market_open"), require_timezone=True)
            closed = _parse_timestamp(session.get("market_close"), require_timezone=True)
            if opened is None or closed is None or closed <= opened:
                return False
            if started < closed and finished >= opened:
                return False
        return True
    except Exception:  # noqa: BLE001 - unreadable calendar must remain visible
        return False


def _is_quiet_report(payload: dict[str, Any], *, now: dt.datetime | None = None) -> bool:
    """Quiet a complete healthy receipt without duplicating the business notification."""
    if payload.get("errors") != [] or not isinstance(payload.get("errors"), list):
        return False
    if _report_errors(payload) or _report_notification_failure(payload):
        return False
    started = _parse_timestamp(payload.get("started_at"), require_timezone=True)
    finished = _parse_timestamp(payload.get("finished_at"), require_timezone=True)
    if started is None or finished is None or finished < started or (now is not None and finished > now + dt.timedelta(minutes=5)):
        return False
    summary = payload.get("summary")
    diagnostics = payload.get("diagnostics")
    if not isinstance(summary, dict) or not isinstance(diagnostics, dict):
        return False
    for scope in (payload, summary, diagnostics):
        scope_status = str(scope.get("status") or "").strip().lower()
        scope_stage = str(scope.get("stage") or "").strip().upper()
        if scope_status and scope_status not in {"ok", "success", "completed", "no_action", "skipped"}:
            return False
        if scope_stage == "FUNDING_BLOCKED" or (scope_stage and scope_stage not in DEFAULT_ACCEPT_STAGES):
            return False
        if any(scope.get(key) for key in (
            "pending_reconciliation", "reconciliation_required", "execution_blocked",
            "plugin_error", "persistence_error", "report_persistence_error", "notification_error",
        )):
            return False
        for key in ("order_events_count", "orders_pending_count", "orders_filled_count", "orders_partially_filled_count"):
            if key in scope and (type(scope[key]) is not int or scope[key] < 0):
                return False
        execution_status = str(scope.get("execution_status") or "").strip().lower()
        if execution_status and execution_status not in {"no_op", "no_action", "completed", "dry_run_completed", "executed", "submitted", "broker_acknowledged", "partially_filled", "pending"}:
            return False
    if "execution_receipt" in payload:
        try:
            receipt = validate_execution_receipt(payload["execution_receipt"])
        except (ValueError, TypeError):
            return False
        if (
            receipt["outcome"] in {"reconciliation_required", "failed", "risk_blocked"}
            or receipt["strategy_profile"] != payload.get("strategy_profile")
            or receipt["platform"] != {"interactive_brokers": "ibkr", "charles_schwab": "schwab"}.get(payload.get("platform"), payload.get("platform"))
        ):
            return False
    status, _stage = _report_status(payload)
    if status.lower() == "skipped":
        runtime_target = payload.get("runtime_target")
        closure_payload = dict(payload)
        for key in ("market", "market_calendar", "market_timezone"):
            nested = runtime_target.get(key) if isinstance(runtime_target, dict) else None
            if payload.get(key) and nested and payload[key] != nested:
                return False
            closure_payload[key] = payload.get(key) or nested
        if diagnostics.get("skip_reason") != "market_closed":
            return False
        for scope in (payload, summary, diagnostics):
            if any(scope.get(key) for key in (
                "orders_submitted", "submitted_orders", "orders_pending", "orders_filled",
                "orders_partially_filled", "option_orders_submitted", "option_orders_pending",
                "option_orders_filled", "option_orders_partially_filled",
            )):
                return False
            if any(scope.get(key, 0) != 0 for key in (
                "order_events_count", "orders_pending_count", "orders_filled_count", "orders_partially_filled_count",
            )):
                return False
            if str(scope.get("execution_status") or "").lower() not in {"", "no_op", "no_action"}:
                return False
        if "execution_receipt" in payload and receipt["outcome"] not in {"not_due", "no_action", "no_signal", "no_rebalance"}:
            return False
        if not closure_payload.get("market") or not closure_payload.get("market_calendar"):
            return False
        try:
            ZoneInfo(str(closure_payload.get("market_timezone") or ""))
        except (ValueError, ZoneInfoNotFoundError):
            return False
        return _market_closed_by_calendar(closure_payload)
    return (
        status.lower() in {"ok", "success", "completed", "no_action"}
        and str(summary.get("execution_status") or "").lower() in {"no_op", "no_action", "completed", "dry_run_completed", "executed", "submitted", "broker_acknowledged", "partially_filled", "pending"}
        and type(summary.get("order_events_count")) is int
        and summary["order_events_count"] >= 0
    )



def _telegram_secret_project() -> str | None:
    return telegram_secret_project()


def _load_telegram_token_from_secret() -> str:
    secret_name = (os.environ.get("TELEGRAM_TOKEN_SECRET_NAME") or "").strip()
    return load_telegram_token_from_secret(
        secret_name,
        env=os.environ,
        runner=_run_gcloud,
    ) or ""


def _telegram_token() -> str:
    direct_token = (os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TG_TOKEN") or "").strip()
    if direct_token:
        return direct_token
    return _load_telegram_token_from_secret()


def _send_telegram(message: str) -> bool:
    token = _telegram_token()
    environment = os.environ if not token else {**os.environ, "TELEGRAM_TOKEN": token}
    return send_telegram(
        message,
        env=environment,
        urlopen=urllib.request.urlopen,
        token_loader=lambda _secret_name: token,
    )




def _deliver_alert(message: str, *, kind: str, now: dt.datetime, affected_keys=None) -> bool:
    from firstrade_platform.notifications.unified import alert_text, enabled, notify_heartbeat
    if not enabled():
        return _send_telegram(message)
    result = notify_heartbeat(kind=kind, send=lambda: _send_telegram(alert_text(kind, _notification_locale())),
                              now=now, affected_keys=affected_keys)
    return any(item.get("transport_acknowledged") for item in result.get("deliveries", []))


def _send_normal_heartbeat(name: str, detail: str, *, quiet_eligible: bool = True,
                           now: dt.datetime | None = None, recovery_reports=(), affected_keys=None) -> int:
    from firstrade_platform.notifications.unified import alert_text, coverage_locale, enabled, notify_heartbeat
    if quiet_eligible or enabled():
        locale = coverage_locale() if quiet_eligible else _notification_locale()
        message = alert_text("candidate_write_failure" if quiet_eligible else "receipt_unacceptable", locale)
        def send_attention():
            marker = os.environ.get("RUNTIME_HEARTBEAT_COVERAGE_ACK_PATH")
            if quiet_eligible and marker:
                try:
                    Path(marker).write_text("attempted\n")
                except OSError:
                    pass
            acknowledged = _send_telegram(message[:3900])
            if quiet_eligible and acknowledged is True and marker:
                try:
                    Path(marker).write_text("acknowledged\n")
                except OSError:
                    pass
            return acknowledged
        result = notify_heartbeat(kind="healthy_heartbeat" if quiet_eligible else "receipt_unacceptable",
            send=send_attention, now=now or dt.datetime.now(dt.timezone.utc),
            recovery_reports=recovery_reports, affected_keys=affected_keys)
        return 1 if result.get("failed") or not result.get("candidate_persisted") else 0
    if quiet_eligible and not _env_bool("RUNTIME_HEARTBEAT_NOTIFY_ON_SUCCESS", False):
        return 0
    if quiet_eligible:
        message = format_operational_heartbeat_status(
            locale=_notification_locale(), name=name, detail=detail,
        )
    else:
        message = format_operational_alert(
            locale=_notification_locale(), alert_type="execution_report_heartbeat", name=name,
            issues=["运行检查证据待核对" if _notification_locale() == "zh" else "Runtime check evidence needs review"],
            technical_details=[detail],
        )
    print(message)
    return 0 if _send_telegram(message[:3900]) else 1


def main(now: dt.datetime | None = None) -> int:
    project = (
        os.environ.get("RUNTIME_HEARTBEAT_GCP_PROJECT_ID")
        or os.environ.get("GCP_PROJECT_ID")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
    )
    name = os.environ.get("RUNTIME_HEARTBEAT_NAME") or os.environ.get("GITHUB_REPOSITORY") or "runtime"
    raw_target_enabled = (os.environ.get("RUNTIME_TARGET_ENABLED") or "").strip()
    explicit_disabled = bool(raw_target_enabled) and not _enabled_value(raw_target_enabled, default=True)
    if explicit_disabled or (
        not _runtime_target_enabled()
        and not runtime_target_configuration_has_enabled_targets(os.environ)
    ):
        print(f"Execution report heartbeat skipped for {name}: runtime target is disabled")
        return 0
    if (
        runtime_target_configuration_present(os.environ)
        and not runtime_target_configuration_has_enabled_targets(os.environ)
    ):
        print(
            f"Execution report heartbeat skipped for {name}: "
            "no enabled runtime target matches this heartbeat"
        )
        return 0
    lookback_hours = float(os.environ.get("RUNTIME_HEARTBEAT_LOOKBACK_HOURS") or "36")
    max_reports = int(os.environ.get("RUNTIME_HEARTBEAT_MAX_REPORTS_TO_READ") or "20")
    fail_workflow = _env_bool("RUNTIME_HEARTBEAT_FAIL_WORKFLOW_ON_ALERT", True)
    required_services = _load_required_services()

    now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    now = now.astimezone(dt.timezone.utc)
    since = now - dt.timedelta(hours=lookback_hours)
    due_since = now - dt.timedelta(hours=24)
    runtime_targets = load_runtime_targets(os.environ)
    try:
        runtime_targets = _hydrate_runtime_target_schedules(
            runtime_targets,
            project=project,
        )
    except RuntimeError as exc:
        message = format_operational_alert(
            locale=_notification_locale(),
            alert_type="execution_report_heartbeat",
            name=name,
            context={"lookback_hours": lookback_hours},
            issues=[_notice("heartbeat_scheduler_policy_error")],
            technical_details=[str(exc)],
        )
        print(message)
        _deliver_alert(message, kind="real_error", now=now)
        return 1 if fail_workflow else 0
    publication_grace_minutes = float(
        os.environ.get("RUNTIME_HEARTBEAT_PUBLICATION_GRACE_MINUTES") or "30"
    )
    if publication_grace_minutes < 0:
        raise ValueError("RUNTIME_HEARTBEAT_PUBLICATION_GRACE_MINUTES must be non-negative")
    due_targets, target_schedule_evaluated = filter_due_targets(
        runtime_targets,
        since=due_since,
        now=now,
        market_aware=_env_bool("RUNTIME_HEARTBEAT_MARKET_AWARE", True),
        publication_grace=dt.timedelta(minutes=publication_grace_minutes),
    )
    if runtime_targets and target_schedule_evaluated and not due_targets:
        target_names = ", ".join(target_label(target) for target in runtime_targets)
        schedule_reason = _heartbeat_skip_reason_for_schedule(due_since, now)
        print(
            f"Execution report heartbeat skipped for {name}: "
            + (
                schedule_reason
                or "no runtime target main schedule was due on an open market session "
                f"({target_names})"
            )
        )
        return 0
    if not runtime_targets:
        schedule_skip_reason = _heartbeat_skip_reason_for_schedule(due_since, now)
        if schedule_skip_reason:
            print(f"Execution report heartbeat skipped for {name}: {schedule_skip_reason}")
            return 0
    if due_targets:
        required_services = filter_services_for_targets(
            required_services,
            due_targets,
            all_targets=runtime_targets,
        )
    required_targets = [
        target
        for target in due_targets
        if not required_services or str(target.get("service") or "").strip() in required_services
    ]
    required_keys = [target_key(target) for target in required_targets]
    required_labels = {
        target_key(target): target_label(target)
        for target in required_targets
    }
    required_due_at = {
        target_key(target): due_at
        for target in required_targets
        if (due_at := target_latest_due_at(target)) is not None
    }
    target_services = {
        str(target.get("service") or "").strip()
        for target in required_targets
    }
    for service in required_services:
        if service not in target_services:
            required_keys.append(service)
            required_labels[service] = service
    if required_keys:
        max_reports = max(max_reports, min(200, len(required_keys) * 4))

    globs = _report_globs(since, now)
    if not globs:
        raise SystemExit("No heartbeat GCS report URI configured")

    objects: dict[str, tuple[str, dt.datetime]] = {}
    list_errors = []
    for gcs_glob in globs:
        try:
            for entry in _list_gcs_objects(gcs_glob, project=project):
                uri = _object_uri(entry)
                updated = _object_updated_at(entry)
                if uri and updated and updated >= since:
                    objects[uri] = (uri, updated)
        except RuntimeError as exc:
            list_errors.append(f"{gcs_glob}: {exc}")

    sorted_objects = sorted(objects.values(), key=lambda item: item[1], reverse=True)
    accepted = []
    accepted_payloads = {}
    accepted_by_service: dict[str, tuple[str, dt.datetime, str]] = {}
    inspected = []
    quiet_by_service = {}
    quiet_reports = []
    visible_report_details = []
    read_incomplete = False
    latest_report_seen = set()
    latest_services_seen = set()
    unreadable_objects = []
    latest_report_issues = []
    unacceptable_keys = set()
    for uri, updated in sorted_objects[:max_reports]:
        payload = _cat_gcs_json(uri, project=project)
        if payload is None:
            unreadable_objects.append(updated)
            inspected.append(f"- {updated.isoformat()} {uri} unreadable")
            continue
        matches, service_name, filter_reason = _payload_matches(
            payload,
            required_services,
            required_targets=required_targets,
        )
        if not matches:
            raw_service = _payload_service_name(payload)
            known_services = set(required_services) | target_services
            if raw_service in known_services and raw_service not in latest_services_seen:
                latest_services_seen.add(raw_service)
                latest_report_issues.append(f"{raw_service}: conflicting report identity ({filter_reason})")
                unacceptable_keys.add(raw_service)
            inspected.append(f"- {updated.isoformat()} {uri} skipped {filter_reason}")
            continue
        if updated < due_since:
            inspected.append(f"- {updated.isoformat()} {uri} skipped predates current heartbeat window")
            continue
        latest_due_at = required_due_at.get(service_name)
        if latest_due_at is not None and updated < latest_due_at:
            inspected.append(
                f"- {updated.isoformat()} {uri} skipped "
                f"predates latest due schedule {latest_due_at.isoformat()}"
            )
            continue
        ok, reason = _is_accepted_report(payload)
        latest_services_seen.add(_payload_service_name(payload))
        is_latest_report = service_name not in latest_report_seen
        if is_latest_report:
            latest_report_seen.add(service_name)
            if not ok:
                latest_report_issues.append(f"{service_name or name}: {reason}")
                unacceptable_keys.add(service_name)
        inspected.append(f"- {updated.isoformat()} {uri} {reason}")
        if ok and is_latest_report:
            accepted_payloads[service_name] = payload
            quiet = _is_quiet_report(payload, now=now)
            freshness_detail = ""
            if quiet and latest_due_at is not None:
                finished_at = _parse_timestamp(payload.get("finished_at"), require_timezone=True)
                if finished_at is None or finished_at < latest_due_at:
                    quiet = False
                    freshness_detail = "; payload finished_at predates latest due schedule"
            if not quiet:
                visible_report_details.append(
                    f"{service_name or name}: execution_status={_report_execution_status(payload) or 'unconfirmed'}; {reason}{freshness_detail}"
                )
            if required_keys:
                quiet_by_service.setdefault(service_name, quiet)
                accepted_by_service.setdefault(service_name, (uri, updated, reason))
            else:
                accepted.append((uri, updated, reason))
                quiet_reports.append(quiet)

    read_incomplete = bool(unreadable_objects)
    if (
        required_keys
        and all(key in accepted_by_service and quiet_by_service.get(key) for key in required_keys)
        and not latest_report_issues
    ):
        latest_complete_floor = min(accepted_by_service[key][1] for key in required_keys)
        read_incomplete = any(updated >= latest_complete_floor for updated in unreadable_objects)

    if required_keys:
        missing = [key for key in required_keys if key not in accepted_by_service]
        if not missing and not list_errors and not read_incomplete and not latest_report_issues:
            details = ", ".join(
                f"{required_labels[key]}@{accepted_by_service[key][1].isoformat()}"
                for key in required_keys
            )
            if visible_report_details:
                details += "; " + "; ".join(visible_report_details)
            print(f"Execution report heartbeat OK for {name}: {details}")
            return _send_normal_heartbeat(
                name, _notice("heartbeat_accepted_report", detail=details) if all(quiet_by_service[key] for key in required_keys) else details,
                quiet_eligible=all(quiet_by_service[key] for key in required_keys),
                now=now, recovery_reports=list(accepted_payloads.values()) if all(quiet_by_service[key] for key in required_keys) else (),
                affected_keys=[key for key in required_keys if not quiet_by_service[key]] if not all(quiet_by_service[key] for key in required_keys) else None,
            )
    if accepted and not list_errors and not read_incomplete and not latest_report_issues:
        uri, updated, reason = accepted[0]
        print(
            f"Execution report heartbeat OK for {name}: {reason}, updated={updated.isoformat()}, uri={uri}"
        )
        return _send_normal_heartbeat(
            name,
            _notice("heartbeat_accepted_report", detail=f"{reason}, {updated.isoformat()}") if all(quiet_reports) else "; ".join(visible_report_details),
            quiet_eligible=all(quiet_reports),
            now=now, recovery_reports=list(accepted_payloads.values()) if all(quiet_reports) else (),
            affected_keys=[key for key in accepted_payloads] if not all(quiet_reports) else None,
        )

    issues = []
    technical_details = list(latest_report_issues)
    if read_incomplete or latest_report_issues:
        issues.append(_notice("heartbeat_no_acceptable_report", count=min(len(sorted_objects), max_reports)))
    if list_errors:
        issues.append(_notice("heartbeat_list_failed"))
        technical_details.extend(list_errors[:3])
    if not sorted_objects:
        issues.append(_notice("heartbeat_no_recent_report", lookback_hours=f"{lookback_hours:g}"))
    elif required_keys:
        missing = [key for key in required_keys if key not in accepted_by_service]
        issues.append(
            _notice(
                "heartbeat_missing_acceptable_report",
                targets=", ".join(required_labels[key] for key in missing),
            )
        )
    else:
        issues.append(
            _notice(
                "heartbeat_no_acceptable_report",
                count=min(len(sorted_objects), max_reports),
            )
        )

    run_url = ""
    if os.environ.get("GITHUB_SERVER_URL") and os.environ.get("GITHUB_REPOSITORY") and os.environ.get("GITHUB_RUN_ID"):
        run_url = (
            f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
            f"/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        )
    message = format_operational_alert(
        locale=_notification_locale(),
        alert_type="execution_report_heartbeat",
        name=name,
        context={"lookback_hours": f"{lookback_hours:g}"},
        issues=issues,
        recent_reports=inspected[:max_reports],
        technical_details=technical_details,
        workflow_url=run_url,
    )
    print(message)
    affected = None if list_errors or read_incomplete else (
        list(unacceptable_keys | {key for key in required_keys if key not in accepted_by_service})
        if required_keys or unacceptable_keys else None)
    _deliver_alert(message[:3900], kind="receipt_unacceptable" if sorted_objects else "receipt_missing",
                   now=now, affected_keys=affected)
    return 1 if fail_workflow else 0


if __name__ == "__main__":
    raise SystemExit(main())
