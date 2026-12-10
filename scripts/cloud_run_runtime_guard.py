#!/usr/bin/env python3
"""Check Cloud Scheduler and Cloud Run logs, then notify Telegram on failures.

The orchestration and pure checks live in ``quant_platform_kit.cloud``.  This
module keeps Firstrade's profile, historical symbols and monkeypatch seams.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from quant_platform_kit.cloud import _runtime_guard_checks as checks
from quant_platform_kit.cloud import cloud_run_runtime_guard as shared
from quant_platform_kit.cloud.cloud_run_runtime_guard import (
    GuardConfigurationError,
    GuardOptions,
    RuntimeGuardProfile,
    build_parser,
    run_runtime_guard,
)
from quant_platform_kit.common.operational_notification_localization import (
    format_operational_alert,  # re-exported for existing callers
    operational_notification_text,  # re-exported for existing callers
    resolve_operational_notification_locale,  # re-exported for existing callers
)

try:
    from scripts import runtime_guard_alert_dedupe as alert_dedupe
except ModuleNotFoundError:  # executed as `python scripts/cloud_run_runtime_guard.py`
    import runtime_guard_alert_dedupe as alert_dedupe  # type: ignore[no-redef]


PROFILE = RuntimeGuardProfile(
    alert_name="Cloud Run",
    alert_name_from_env=True,
    include_project_in_alert_context=True,
    verbose_gcloud_errors=True,
    disable_link_preview=False,
    success_line_style="services",
)

ERROR_SEVERITIES = set(checks.ERROR_SEVERITIES)
FAILURE_WORDS = checks.FAILURE_WORDS
SCHEDULER_CLOUD_RUN_DEDUP_SECONDS = checks.SCHEDULER_CLOUD_RUN_DEDUP_SECONDS
DEFAULT_LOG_QUERY_MAX_ATTEMPTS = checks.DEFAULT_LOG_QUERY_MAX_ATTEMPTS
DEFAULT_LOG_QUERY_RETRY_SECONDS = checks.DEFAULT_LOG_QUERY_RETRY_SECONDS
_RETRYABLE_LOG_QUERY_MARKERS = checks.RETRYABLE_LOG_QUERY_MARKERS

_split_values = checks.split_values
_cloud_run_log_filter = checks.cloud_run_log_filter
_scheduler_job_names = checks.scheduler_job_names
_scheduler_job_pattern_for_services = checks.scheduler_job_pattern_for_services
_job_matches_service = checks.job_matches_service
_entry_job_name = checks.entry_job_name
_scheduler_entry_since = checks.scheduler_entry_since
_is_duplicate_scheduler_failure = checks.is_duplicate_scheduler_failure
_parse_timestamp = checks.parse_timestamp
_format_timestamp = checks.format_timestamp
_target_field = checks.target_field
_runtime_target = checks.runtime_target
_coerce_bool = checks.coerce_bool
_target_enabled = checks.target_enabled
_target_service_names = checks.target_service_names
_status = checks.entry_status
_entry_text = checks.entry_text
_request_path = checks.request_path
_is_success = checks.is_success
_is_retryable_log_query_error = checks.is_retryable_log_query_error


def _env_bool(name: str, default: bool = False) -> bool:
    return checks.env_bool(os.environ, name, default)


def _notification_locale() -> str:
    return checks.notification_locale(os.environ)


def _notice(key: str, /, **values: object) -> str:
    return checks.notice(os.environ, key, **values)


def _load_services() -> list[str]:
    return checks.load_services(os.environ, PROFILE)


def _service_job_aliases(service: str) -> list[str]:
    name = str(service or "").strip()
    return list(dict.fromkeys((name, name.removesuffix("-service")))) if name else []


def _services_without_success(
    services: list[str],
    success_count_by_service: dict[str, int],
    queried_services: set[str],
) -> list[str]:
    return [
        service
        for service in services
        if service in queried_services and success_count_by_service.get(service, 0) == 0
    ]


def _run_gcloud(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, text=True, capture_output=True, check=False)


def _run_gcloud_json(args: list[str], context: str) -> Any:
    return shared._run_gcloud_json(args, context, _run_gcloud)


def _log_query_retry_config() -> tuple[int, float]:
    return checks.log_query_retry_config(os.environ)


def _run_gcloud_logging(project: str, log_filter: str, limit: int) -> list[dict[str, Any]]:
    settings = SimpleNamespace(project=project, log_limit=limit)
    return shared._run_logging(settings, log_filter, os.environ, _run_gcloud, time.sleep)


def _target_configuration() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return checks.target_configuration(os.environ)


def _target_payloads() -> list[dict[str, Any]]:
    targets, _defaults = _target_configuration()
    return targets


def _region_for_service(service: str) -> str:
    return checks.region_for_service(service, os.environ, PROFILE)


def _latest_ready_revision_started_at(project: str, service: str) -> dt.datetime | None:
    return shared._revision_started_at(
        project, service, _region_for_service(service), _run_gcloud
    )


def _cloud_run_log_since(project: str, service: str, fallback: dt.datetime) -> dt.datetime:
    try:
        revision_start = _latest_ready_revision_started_at(project, service)
    except RuntimeError as exc:
        print(
            f"Unable to resolve latest ready revision for {service}; using lookback window: {exc}",
            file=sys.stderr,
        )
        return fallback
    if revision_start and revision_start > fallback:
        return revision_start
    return fallback


def _is_ignorable_monitor_dispatch_capacity_warning(entry: dict[str, Any]) -> bool:
    return checks.is_ignorable_monitor_dispatch_capacity_warning(entry, os.environ)


def _is_failure(entry: dict[str, Any]) -> bool:
    return checks.is_failure(entry, os.environ, PROFILE)


def _labels(entry: dict[str, Any]) -> dict[str, Any]:
    resource = entry.get("resource") or {}
    labels = resource.get("labels") or {}
    return labels if isinstance(labels, dict) else {}


def _summarize(entry: dict[str, Any]) -> str:
    labels = _labels(entry)
    target = labels.get("service_name") or labels.get("job_id") or labels.get("job_name")
    timestamp = str(entry.get("timestamp") or "-")
    severity = str(entry.get("severity") or "-")
    status = _status(entry)
    status_text = f" status={status}" if status is not None else ""
    text = re.sub(r"\s+", " ", _entry_text(entry)).strip()
    if len(text) > 180:
        text = text[:177] + "..."
    suffix = f" {text}" if text else ""
    return f"- {timestamp} {target or '<unknown>'} severity={severity}{status_text}{suffix}"


def _telegram_secret_project() -> str | None:
    return (
        os.environ.get("RUNTIME_HEARTBEAT_GCP_PROJECT_ID")
        or os.environ.get("RUNTIME_GUARD_GCP_PROJECT_ID")
        or os.environ.get("GCP_PROJECT_ID")
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
    )


def _load_telegram_token_from_secret() -> str:
    secret_name = (os.environ.get("TELEGRAM_TOKEN_SECRET_NAME") or "").strip()
    if not secret_name:
        return ""
    command = ["gcloud", "secrets", "versions", "access", "latest", "--secret", secret_name]
    project = _telegram_secret_project()
    if project:
        command.extend(["--project", project])
    result = _run_gcloud(command)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        print(
            f"Unable to read Telegram token from Secret Manager: {detail or 'gcloud failed'}",
            file=sys.stderr,
        )
        return ""
    return result.stdout.strip()


def _telegram_token() -> str:
    direct_token = (os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TG_TOKEN") or "").strip()
    if direct_token:
        return direct_token
    return _load_telegram_token_from_secret()


def _send_telegram(message: str) -> bool:
    targets: list[tuple[str, str]] = []

    token = _telegram_token()
    for chat_id in _split_values(os.environ.get("GLOBAL_TELEGRAM_CHAT_ID")):
        if token:
            targets.append((token, chat_id))

    unique_targets = list(dict.fromkeys(targets))
    if not unique_targets:
        print("No Telegram token/chat configured; unable to send runtime guard alert.", file=sys.stderr)
        return False

    ok = True
    base_url = "https://api.telegram.org"
    for token_value, chat_id in unique_targets:
        body = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode()
        request = urllib.request.Request(
            f"{base_url.rstrip('/')}/bot{token_value}/sendMessage",
            data=body,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.status >= 400:
                    ok = False
                    print(f"Telegram returned HTTP {response.status}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"Telegram send failed: {type(exc).__name__}", file=sys.stderr)
    return ok


def _arg_value(args: Sequence[str], flag: str) -> str:
    try:
        return args[args.index(flag) + 1]
    except (ValueError, IndexError):
        return ""


_DEFAULT_RUN_GCLOUD_LOGGING = _run_gcloud_logging
_DEFAULT_LATEST_READY_REVISION_STARTED_AT = _latest_ready_revision_started_at


def _gcloud_runner() -> Callable[[Sequence[str]], subprocess.CompletedProcess[str]]:
    """Delegate directly to _run_gcloud unless legacy test hooks are patched."""
    revision_start: dt.datetime | None = None

    def runner(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal revision_start
        command = list(args)
        if _run_gcloud_logging is not _DEFAULT_RUN_GCLOUD_LOGGING and command[:3] == ["gcloud", "logging", "read"]:
            limit = int(_arg_value(command, "--limit") or PROFILE.default_log_limit)
            entries = _run_gcloud_logging(_arg_value(command, "--project"), command[3], limit)
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(entries), stderr="")
        if _latest_ready_revision_started_at is not _DEFAULT_LATEST_READY_REVISION_STARTED_AT:
            if command[1:4] == ["run", "services", "describe"]:
                revision_start = _latest_ready_revision_started_at(
                    _arg_value(command, "--project"), command[4]
                )
                payload = (
                    {"status": {"latestReadyRevisionName": "runtime-guard-revision"}}
                    if revision_start
                    else {}
                )
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
            if command[1:4] == ["run", "revisions", "describe"]:
                payload = (
                    {"metadata": {"creationTimestamp": _format_timestamp(revision_start)}}
                    if revision_start
                    else {}
                )
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        return _run_gcloud(command)

    return runner


_SHARED_FORMAT_ALERT = shared.format_operational_alert


class _CompatStream:
    """Adapt shared-guard output to the pre-refactor CLI contract."""

    _SUPPRESSED_PREFIXES = (
        "Cloud Run log query failed for ",
        "Cloud Scheduler log query failed: ",
        "service configuration error: ",
    )

    def __init__(self, stream: Any, *, success_line: bool = False) -> None:
        self._stream = stream
        self._success_line = success_line
        self._skip_newline = False

    def write(self, text: str) -> int:
        if self._success_line:
            return self._stream.write(text.replace("; successes=", ", successes="))
        if self._skip_newline:
            self._skip_newline = False
            if text == "\n":
                return len(text)
        if text.startswith(self._SUPPRESSED_PREFIXES):
            self._skip_newline = True
            return len(text)
        return self._stream.write(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _format_alert_with_legacy_context_order(*args: Any, **kwargs: Any) -> str:
    context = kwargs.get("context")
    if isinstance(context, dict) and "project" in context:
        kwargs["context"] = {
            "project": context["project"],
            **{key: value for key, value in context.items() if key != "project"},
        }
    return _SHARED_FORMAT_ALERT(*args, **kwargs)


def _options_from_args(args: Any) -> GuardOptions:
    return GuardOptions(
        project=args.project,
        name=args.name,
        services=tuple(args.service or ()),
        region=args.region,
        lookback_minutes=args.lookback_minutes,
        log_limit=args.log_limit,
        require_success=args.require_success,
        fail_workflow_on_alert=args.fail_workflow_on_alert,
        check_scheduler=args.check_scheduler,
        ignore_pre_ready_logs=args.ignore_pre_ready_logs,
        scheduler_job_pattern=args.scheduler_job_pattern,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser(PROFILE)
    # Programmatic callers used the old no-argument entry point; only the CLI
    # passes sys.argv explicitly so a host process's arguments stay untouched.
    args = parser.parse_args([] if argv is None else argv)
    options = _options_from_args(args)
    run_env = os.environ
    if not options.services:
        try:
            services = tuple(_load_services())
        except RuntimeError:
            # Re-run with invalid target JSON so the shared guard reports the
            # same service-configuration issue the local loader just raised.
            run_env = {**os.environ, "CLOUD_RUN_SERVICE_TARGETS_JSON": "{"}
        else:
            options = replace(options, services=services)
            if not services:
                # Keep an explicitly empty inventory empty instead of letting
                # the shared loader re-read services from the environment.
                run_env = {
                    **os.environ,
                    "RUNTIME_GUARD_CLOUD_RUN_SERVICES": "",
                    "CLOUD_RUN_SERVICES": "",
                    "CLOUD_RUN_SERVICE": "",
                    "CLOUD_RUN_SERVICE_TARGETS_JSON": "",
                }
    shared.format_operational_alert = _format_alert_with_legacy_context_order
    try:
        return run_runtime_guard(
            PROFILE,
            env=run_env,
            options=options,
            gcloud=_gcloud_runner(),
            sleep=time.sleep,
            dedupe=alert_dedupe,
            notifier=_send_telegram,
            stdout=_CompatStream(sys.stdout, success_line=True),
            stderr=_CompatStream(sys.stderr),
        )
    except GuardConfigurationError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        shared.format_operational_alert = _SHARED_FORMAT_ALERT


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
