from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
QPK_SRC = ROOT.parent / "QuantPlatformKit" / "src"
UES_SRC = ROOT.parent / "UsEquityStrategies" / "src"


def _has_catalog_marker(candidate: Path, package_name: str, marker: str) -> bool:
    catalog_path = candidate / package_name / "catalog.py"
    if not catalog_path.exists():
        return False
    return marker in catalog_path.read_text(encoding="utf-8")


def _should_add_local_src(candidate: Path) -> bool:
    if candidate == QPK_SRC:
        return (candidate / "quant_platform_kit" / "common" / "runtime_target.py").exists()
    if candidate == UES_SRC:
        return _has_catalog_marker(
            candidate,
            "us_equity_strategies",
            "global_etf_rotation",
        )
    return True


for candidate in (SRC, ROOT, QPK_SRC, UES_SRC):
    if not _should_add_local_src(candidate):
        continue
    candidate_str = str(candidate)
    if candidate_str not in sys.path:
        sys.path.insert(0, candidate_str)

from scripts.cloud_run_tag_preflight import validate_diagnostic

from firstrade_platform.application.account_facts_publisher import (  # noqa: E402
    AccountFactsPublishError,
    is_blocked_console_host,
    resolve_approved_console_origin,
)
from firstrade_platform.strategy_registry import (  # noqa: E402
    FIRSTRADE_PLATFORM,
    get_platform_profile_status_matrix,
    resolve_strategy_definition,
)
from us_equity_strategies.runtime_adapters import (  # noqa: E402
    describe_platform_runtime_requirements,
)


TARGETS_JSON_ENV = "CLOUD_RUN_SERVICE_TARGETS_JSON"
SHARED_TARGET_FALLBACK_ENV = frozenset(
    {
        "GLOBAL_TELEGRAM_CHAT_ID",
        "NOTIFY_LANG",
        "ACCOUNT_PREFIX",
        "ACCOUNT_REGION",
        "EXECUTION_REPORT_GCS_URI",
    }
)
FIRSTRADE_ACCOUNT_FACTS_ENV = frozenset(
    {
        "FIRSTRADE_ACCOUNT_FACTS_SYNC_ENABLED",
        "FIRSTRADE_ACCOUNT_FACTS_SYNC_URL",
        "QSL_CONSOLE_BASE_URL",
        "FIRSTRADE_ACCOUNT_FACTS_TARGET_ID",
        "FIRSTRADE_ACCOUNT_FACTS_SOURCE_BINDING_ID",
        "FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_KEY",
        "FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_SCOPE",
    }
)
REQUIRED_ENV = ("NOTIFY_LANG",)
PLATFORM_GENERIC_ENV = (
    "GLOBAL_TELEGRAM_CHAT_ID",
    "ACCOUNT_PREFIX",
    "ACCOUNT_REGION",
    "FIRSTRADE_ACCOUNT",
    "FIRSTRADE_COOKIE_DIR",
    "FIRSTRADE_DRY_RUN_ONLY",
    "FIRSTRADE_REUSE_SESSION",
    "FIRSTRADE_SESSION_CACHE_TTL_SECONDS",
    "FIRSTRADE_ENABLE_LIVE_TRADING",
    "FIRSTRADE_ACCOUNT_FACTS_SYNC_ENABLED",
    "FIRSTRADE_ACCOUNT_FACTS_SYNC_URL",
    "QSL_CONSOLE_BASE_URL",
    "FIRSTRADE_ACCOUNT_FACTS_TARGET_ID",
    "FIRSTRADE_ACCOUNT_FACTS_SOURCE_BINDING_ID",
    "FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_KEY",
    "FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_SCOPE",
    "FIRSTRADE_RUN_SMOKE_ON_HTTP",
    "FIRSTRADE_RUN_STRATEGY_ON_HTTP",
    "FIRSTRADE_LIVE_ORDER_ACK",
    "FIRSTRADE_MAX_ORDER_NOTIONAL_USD",
    "FIRSTRADE_MIN_RESERVED_CASH_USD",
    "FIRSTRADE_RESERVED_CASH_RATIO",
    "FIRSTRADE_CASH_ONLY_EXECUTION",
    "FIRSTRADE_SAFE_HAVEN_CASH_SUBSTITUTE_THRESHOLD_USD",
    "FIRSTRADE_SMOKE_SYMBOL",
    "FIRSTRADE_FEATURE_SNAPSHOT_PATH",
    "FIRSTRADE_FEATURE_SNAPSHOT_MANIFEST_PATH",
    "FIRSTRADE_FEATURE_SNAPSHOT_FALLBACK_MODE",
    "FIRSTRADE_FEATURE_SNAPSHOT_FALLBACK_CACHE_DIR",
    "FIRSTRADE_FEATURE_SNAPSHOT_MAX_STALE_DAYS",
    "FIRSTRADE_GCS_STATE_BUCKET",
    "FIRSTRADE_PERSIST_ACCOUNT_SNAPSHOT",
    "FIRSTRADE_PERSIST_STRATEGY_RUNS",
    "FIRSTRADE_PERSIST_SESSION_CACHE",
    "FIRSTRADE_RUN_SESSION_CHECK_ON_HTTP",
    "FIRSTRADE_SESSION_CHECK_INCLUDE_POSITIONS",
    "FIRSTRADE_STATE_PREFIX",
    "FIRSTRADE_STRATEGY_CONFIG_PATH",
    "FIRSTRADE_STRATEGY_PLUGIN_MOUNTS_JSON",
    "FIRSTRADE_MARKET_SIGNAL_HANDOFF_INDEX_URI",
    "FIRSTRADE_MARKET_SIGNAL_HANDOFF_MANIFEST_URI",
    "FIRSTRADE_MARKET_SIGNAL_CONSUMPTION_AUDIT_URI",
    "FIRSTRADE_MARKET_SIGNAL_CACHE_DIR",
    "FIRSTRADE_MARKET_SIGNAL_REQUIRED",
    "FIRSTRADE_MARKET_SIGNAL_FALLBACK_MODE",
    "FIRSTRADE_MARKET_SIGNAL_MAX_STALE_DAYS",
    "STRATEGY_PLUGIN_ALERT_CHANNELS",
    "STRATEGY_PLUGIN_ALERT_EMAIL_RECIPIENTS",
    "STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_EMAIL",
    "STRATEGY_PLUGIN_ALERT_EMAIL_SENDER_PASSWORD_SECRET_NAME",
    "STRATEGY_PLUGIN_ALERT_EMAIL_SMTP_HOST",
    "STRATEGY_PLUGIN_ALERT_EMAIL_SMTP_PORT",
    "STRATEGY_PLUGIN_ALERT_EMAIL_SMTP_SECURITY",
    "STRATEGY_PLUGIN_ALERT_SMS_RECIPIENTS",
    "STRATEGY_PLUGIN_ALERT_SMS_PROVIDER",
    "STRATEGY_PLUGIN_ALERT_SMS_ACCOUNT_ID",
    "STRATEGY_PLUGIN_ALERT_SMS_AUTH_TOKEN_SECRET_NAME",
    "STRATEGY_PLUGIN_ALERT_SMS_SENDER",
    "STRATEGY_PLUGIN_ALERT_SMS_MESSAGING_SERVICE_ID",
    "STRATEGY_PLUGIN_ALERT_SMS_API_BASE_URL",
    "STRATEGY_PLUGIN_ALERT_SMS_BODY_MAX_CHARS",
    "STRATEGY_PLUGIN_ALERT_PUSH_RECIPIENTS",
    "STRATEGY_PLUGIN_ALERT_PUSH_PROVIDER",
    "STRATEGY_PLUGIN_ALERT_PUSH_APP_TOKEN_SECRET_NAME",
    "STRATEGY_PLUGIN_ALERT_PUSH_ACCESS_TOKEN_SECRET_NAME",
    "STRATEGY_PLUGIN_ALERT_PUSH_API_BASE_URL",
    "STRATEGY_PLUGIN_ALERT_PUSH_DEVICE",
    "STRATEGY_PLUGIN_ALERT_PUSH_PRIORITY",
    "STRATEGY_PLUGIN_ALERT_PUSH_TAGS",
    "STRATEGY_PLUGIN_ALERT_PUSH_BODY_MAX_CHARS",
    "STRATEGY_PLUGIN_ALERT_TELEGRAM_CHAT_IDS",
    "STRATEGY_PLUGIN_ALERT_TELEGRAM_BOT_TOKEN_SECRET_NAME",
    "STRATEGY_PLUGIN_ALERT_TELEGRAM_API_BASE_URL",
    "STRATEGY_PLUGIN_ALERT_TELEGRAM_PARSE_MODE",
    "STRATEGY_PLUGIN_ALERT_TELEGRAM_DISABLE_WEB_PAGE_PREVIEW",
    "STRATEGY_PLUGIN_ALERT_TELEGRAM_BODY_MAX_CHARS",
    "FIRSTRADE_RUNTIME_EXECUTION_WINDOW_TRADING_DAYS",
    "INCOME_THRESHOLD_USD",
    "QQQI_INCOME_RATIO",
    "INCOME_LAYER_ENABLED",
    "INCOME_LAYER_START_USD",
    "INCOME_LAYER_MAX_RATIO",
    "CASH_ONLY_EXECUTION",
    "DCA_MODE",
    "DCA_BASE_INVESTMENT_USD",
    "IBIT_ZSCORE_EXIT_ENABLED",
    "IBIT_ZSCORE_EXIT_MODE",
    "IBIT_ZSCORE_EXIT_PARKING_SYMBOL",
    "IBIT_ZSCORE_EXIT_RISK_REDUCED_EXPOSURE",
    "IBIT_ZSCORE_EXIT_RISK_OFF_EXPOSURE",
    "IBIT_ZSCORE_EXIT_ALLOW_OUTSIDE_EXECUTION_WINDOW",
    "FIRSTRADE_BUCKET_E_BUY_CAP_RATIO",
    "FIRSTRADE_BUCKET_E_TRIM_ALERT_RATIO",
    "FIRSTRADE_BUCKET_E_TRIM_TARGET_RATIO",
    "FIRSTRADE_BUCKET_E_MAX_CUMULATIVE_COST_USD",
    "FIRSTRADE_BUCKET_E_SINGLE_TRIM_MAX_USD",
    "FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED",
    "FIRSTRADE_UNIFIED_NAV_SNAPSHOT_URI",
    "FIRSTRADE_UNIFIED_NAV_MAX_AGE_HOURS",
    "FIRSTRADE_CENTRAL_HALT_URI",
    "FIRSTRADE_CENTRAL_HALT_MAX_AGE_SECONDS",
    "FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED",
    "FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE",
    "RUNTIME_TARGET_ENABLED",
    "EXECUTION_REPORT_GCS_URI",
)
SCHEDULER_TIME_DEFAULTS = {
    "main_time": "45 15",
    "probe_time": "35 9,15",
    "precheck_time": "45 9",
    "session_renew_time": "30 16 * * 5",
    "account_facts_sync_time": "45 16 * * 5",
}
SCHEDULER_TIME_ENV = {
    "main_time": "CLOUD_SCHEDULER_MAIN_TIME",
    "probe_time": "CLOUD_SCHEDULER_PROBE_TIME",
    "precheck_time": "CLOUD_SCHEDULER_PRECHECK_TIME",
    "session_renew_time": "CLOUD_SCHEDULER_SESSION_RENEW_TIME",
    "account_facts_sync_time": "CLOUD_SCHEDULER_ACCOUNT_FACTS_SYNC_TIME",
}
BUCKET_E_PLAN_A_PROFILE = "ibit_smart_dca"
BUCKET_E_MAIN_DAYS_OF_MONTH = "25-29"
BUCKET_E_ENV_KEYS = frozenset(
    {
        "FIRSTRADE_BUCKET_E_BUY_CAP_RATIO",
        "FIRSTRADE_BUCKET_E_TRIM_ALERT_RATIO",
        "FIRSTRADE_BUCKET_E_TRIM_TARGET_RATIO",
        "FIRSTRADE_BUCKET_E_MAX_CUMULATIVE_COST_USD",
        "FIRSTRADE_BUCKET_E_SINGLE_TRIM_MAX_USD",
        "FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED",
        "FIRSTRADE_UNIFIED_NAV_SNAPSHOT_URI",
        "FIRSTRADE_UNIFIED_NAV_MAX_AGE_HOURS",
        "FIRSTRADE_CENTRAL_HALT_URI",
        "FIRSTRADE_CENTRAL_HALT_MAX_AGE_SECONDS",
        "FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED",
        "FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE",
    }
)
BUCKET_E_QSL_ALIASES = (
    "QSL_FIRSTRADE_BUCKET_E_BUY_CAP_RATIO",
    "QSL_FIRSTRADE_BUCKET_E_TRIM_ALERT_RATIO",
    "QSL_FIRSTRADE_BUCKET_E_TRIM_TARGET_RATIO",
    "QSL_FIRSTRADE_BUCKET_E_MAX_CUMULATIVE_COST_USD",
    "QSL_FIRSTRADE_BUCKET_E_SINGLE_TRIM_MAX_USD",
    "QSL_FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED",
    "QSL_FIRSTRADE_UNIFIED_NAV_MAX_AGE_HOURS",
    "QSL_FIRSTRADE_CENTRAL_HALT_MAX_AGE_SECONDS",
    "QSL_FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED",
    "QSL_FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE",
)

# Strategy-derived vars: auto-populated from platform-config.json defaults.
def _derive_strategy_env_defaults(strategy_config: dict) -> dict[str, str]:
    """Derive env var defaults from a strategy's platform-config.json entry."""
    if not strategy_config:
        return {}
    features = strategy_config.get("features", {})
    income = strategy_config.get("income_layer_defaults", {})
    options = strategy_config.get("option_overlay_defaults", {})
    dca = strategy_config.get("dca_defaults", {})
    defaults: dict[str, str] = {}

    # --- Features ---
    for feat_key, env_key in (
        ("income_layer", "INCOME_LAYER_ENABLED"),
        ("option_overlay", "OPTION_OVERLAY_ENABLED"),
    ):
        if feat_key in features:
            defaults[env_key] = str(features[feat_key]).lower()

    # --- Income-layer defaults ---
    for cfg_key, env_key in (
        ("start_usd", "INCOME_LAYER_START_USD"),
        ("max_ratio", "INCOME_LAYER_MAX_RATIO"),
    ):
        if cfg_key in income and income[cfg_key] is not None:
            defaults[env_key] = str(income[cfg_key])

    allocations = income.get("allocations") if isinstance(income, dict) else None
    if isinstance(allocations, dict):
        for symbol in ("QQQI", "SPYI"):
            weight = allocations.get(symbol)
            if weight is not None:
                defaults[f"{symbol}_INCOME_RATIO"] = str(weight)

    # --- Option-overlay defaults ---
    for cfg_key, env_key in (
        ("growth_enabled", "OPTION_GROWTH_OVERLAY_ENABLED"),
        ("income_enabled", "OPTION_INCOME_OVERLAY_ENABLED"),
        ("income_recipe", "OPTION_INCOME_OVERLAY_RECIPE"),
        ("income_start_usd", "OPTION_INCOME_OVERLAY_START_USD"),
        ("nav_risk_ratio", "OPTION_INCOME_OVERLAY_NAV_RISK_RATIO"),
        ("growth_recipe", "OPTION_GROWTH_OVERLAY_RECIPE"),
        ("growth_start_usd", "OPTION_GROWTH_OVERLAY_START_USD"),
        ("nav_budget_ratio", "OPTION_GROWTH_OVERLAY_NAV_BUDGET_RATIO"),
    ):
        if cfg_key in options and options[cfg_key] is not None:
            value = options[cfg_key]
            defaults[env_key] = str(value).lower() if isinstance(value, bool) else str(value)

    # --- DCA defaults ---
    for cfg_key, env_key in (
        ("default_mode", "DCA_MODE"),
        ("default_base_investment_usd", "DCA_BASE_INVESTMENT_USD"),
    ):
        if cfg_key in dca and dca[cfg_key] is not None:
            defaults[env_key] = str(dca[cfg_key])

    return defaults


# All vars that can appear as env values (union of platform-generic + strategy-derived).
OPTIONAL_TARGET_ENV = PLATFORM_GENERIC_ENV + (
    "INCOME_LAYER_ENABLED",
    "INCOME_LAYER_START_USD",
    "INCOME_LAYER_MAX_RATIO",
    "INCOME_THRESHOLD_USD",
    "QQQI_INCOME_RATIO",
    "SPYI_INCOME_RATIO",
    "OPTION_OVERLAY_ENABLED",
    "OPTION_GROWTH_OVERLAY_ENABLED",
    "OPTION_INCOME_OVERLAY_ENABLED",
    "OPTION_INCOME_OVERLAY_RECIPE",
    "OPTION_INCOME_OVERLAY_START_USD",
    "OPTION_INCOME_OVERLAY_NAV_RISK_RATIO",
    "OPTION_GROWTH_OVERLAY_RECIPE",
    "OPTION_GROWTH_OVERLAY_START_USD",
    "OPTION_GROWTH_OVERLAY_NAV_BUDGET_RATIO",
    "DCA_MODE",
    "DCA_BASE_INVESTMENT_USD",
    "IBIT_ZSCORE_EXIT_ENABLED",
    "IBIT_ZSCORE_EXIT_MODE",
    "IBIT_ZSCORE_EXIT_PARKING_SYMBOL",
    "IBIT_ZSCORE_EXIT_RISK_REDUCED_EXPOSURE",
    "IBIT_ZSCORE_EXIT_RISK_OFF_EXPOSURE",
    "IBIT_ZSCORE_EXIT_ALLOW_OUTSIDE_EXECUTION_WINDOW",
)




PLATFORM_CONFIG_ENV = "PLATFORM_CONFIG_JSON"


def _require_platform_config_object(config: object, source: str) -> dict:
    if not isinstance(config, dict):
        raise ValueError(f"{source} must contain a JSON object")
    return config


def _load_platform_config(env: Mapping[str, str]) -> dict:
    """Load platform-config.json, preferring explicit env var, falling back to a
    bundled copy or fetching from the QuantRuntimeSettings repo.

    Planning must stop when none of those sources is available: an empty config
    silently drops every strategy-derived variable into ``remove_env_vars``.
    """
    raw = str(env.get(PLATFORM_CONFIG_ENV, "") or "").strip()
    if raw:
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            path = Path(raw)
            if not path.exists():
                raise FileNotFoundError(f"PLATFORM_CONFIG_JSON file not found: {raw}")
            loaded = json.loads(path.read_text(encoding="utf-8"))
        return _require_platform_config_object(loaded, PLATFORM_CONFIG_ENV)

    bundled = ROOT / "platform-config.json"
    if bundled.exists():
        return _require_platform_config_object(
            json.loads(bundled.read_text(encoding="utf-8")), "bundled platform-config.json"
        )

    import subprocess

    unavailable = (
        "platform config unavailable: set PLATFORM_CONFIG_JSON or authenticate gh; "
        "refusing to plan environment removals"
    )
    try:
        result = subprocess.run(
            ["gh", "api",
             "repos/QuantStrategyLab/QuantRuntimeSettings/contents/platform-config.json",
             "--jq", ".content"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(unavailable) from exc
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(unavailable)
    import base64
    try:
        loaded = json.loads(base64.b64decode(result.stdout.strip()).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("platform config response is invalid") from exc
    try:
        return _require_platform_config_object(loaded, "platform config response")
    except ValueError as exc:
        raise RuntimeError("platform config response is invalid") from exc

def build_sync_plan(env: Mapping[str, str] = os.environ) -> dict[str, object]:
    platform_config = _load_platform_config(env)
    target_entries, defaults, per_service_mode = _load_target_entries(env)
    status_rows = {
        str(row["canonical_profile"]): {
            **row,
            **describe_platform_runtime_requirements(
                str(row["canonical_profile"]),
                platform_id=FIRSTRADE_PLATFORM,
            ),
        }
        for row in get_platform_profile_status_matrix()
    }
    planned_targets = [
        _build_target_plan(
            target=target,
            defaults=defaults,
            env=env,
            status_rows=status_rows,
            per_service_mode=per_service_mode,
            platform_config=platform_config,
        )
        for target in target_entries
    ]
    if not planned_targets:
        raise ValueError(
            f"{TARGETS_JSON_ENV}, CLOUD_RUN_SERVICES, or CLOUD_RUN_SERVICE is required"
        )
    return {
        "mode": "per_service" if per_service_mode else "legacy",
        "targets": planned_targets,
    }


def _load_target_entries(
    env: Mapping[str, str],
) -> tuple[list[dict[str, object]], Mapping[str, object], bool]:
    raw_targets = str(env.get(TARGETS_JSON_ENV, "") or "").strip()
    if raw_targets:
        payload = json.loads(raw_targets)
        if isinstance(payload, Mapping):
            raw_entries = payload.get("targets")
            defaults = _coerce_mapping(payload.get("defaults") or {})
        else:
            raw_entries = payload
            defaults = {}
        if not isinstance(raw_entries, Sequence) or isinstance(raw_entries, (str, bytes)):
            raise ValueError(f"{TARGETS_JSON_ENV} must be a JSON array or object with targets")
        entries = [_coerce_mapping(item) for item in raw_entries]
        return entries, defaults, True

    raw_services = str(env.get("CLOUD_RUN_SERVICES", "") or "")
    if not raw_services:
        raw_services = str(env.get("CLOUD_RUN_SERVICE", "") or "")
    services = [
        item
        for chunk in raw_services.replace(";", ",").replace("\n", ",").split(",")
        for item in [chunk]
        if item.strip()
    ]
    return [{"service": service} for service in services], {}, False


def _build_target_plan(
    *,
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    status_rows: Mapping[str, Mapping[str, object]],
    per_service_mode: bool,
    platform_config: dict,
) -> dict[str, object]:
    service_name = _first_non_empty(
        _target_field(target, defaults, "service"),
        _target_field(target, defaults, "service_name"),
        _target_field(target, defaults, "cloud_run_service"),
    )
    runtime_target = _resolve_runtime_target(target, defaults, env, per_service_mode)
    if not service_name:
        service_name = runtime_target.get("service_name") or ""
    if not service_name:
        raise ValueError("Each Cloud Run sync target requires service/service_name")

    # Sync targets must support the fixed no-traffic diagnostic lifecycle.
    # Check the exact configured value; never repair or rename it silently.
    validate_diagnostic(service_name)
    runtime_target_service = runtime_target.get("service_name")
    if runtime_target_service is not None and runtime_target_service != "":
        validate_diagnostic(runtime_target_service)
    if runtime_target_service and runtime_target_service != service_name:
        raise ValueError(
            f"Target {service_name} runtime_target.service_name={runtime_target_service!r} does not match"
        )
    runtime_target["service_name"] = service_name

    raw_profile = str(runtime_target.get("strategy_profile") or "").strip()
    if not raw_profile:
        raise ValueError(f"Target {service_name} runtime_target.strategy_profile is required")
    definition = resolve_strategy_definition(raw_profile, platform_id=FIRSTRADE_PLATFORM)
    canonical_profile = definition.profile
    runtime_target["strategy_profile"] = canonical_profile

    status = status_rows.get(canonical_profile)
    if status is None:
        supported = ", ".join(sorted(status_rows))
        raise ValueError(
            f"Unsupported STRATEGY_PROFILE={raw_profile!r} for {service_name}; supported: {supported}"
        )
    if not status.get("eligible") or not status.get("enabled"):
        raise ValueError(
            f"STRATEGY_PROFILE={raw_profile!r} is not eligible/enabled for {service_name}: {status}"
        )

    # Resolve strategy defaults from platform-config.json
    strategies_cfg = platform_config.get("strategies", {}) if platform_config else {}
    strategy_config = strategies_cfg.get(canonical_profile, {})
    strategy_defaults = _derive_strategy_env_defaults(strategy_config)

    # Overrides from RUNTIME_TARGET_JSON take precedence over strategy defaults
    overrides = runtime_target.get("overrides") if isinstance(runtime_target, Mapping) else None
    if isinstance(overrides, Mapping):
        for key, value in overrides.items():
            strategy_defaults[str(key).upper()] = _coerce_env_value(value) or ""

    env_values: dict[str, str] = {}
    missing: list[str] = []
    for name in REQUIRED_ENV:
        value = _target_env_value(
            target,
            defaults,
            env,
            name,
            per_service_mode=per_service_mode,
            allow_shared_fallback=name in SHARED_TARGET_FALLBACK_ENV,
        )
        if value is None:
            missing.append(f"{service_name}:{name}")
        else:
            env_values[name] = value

    env_values["STRATEGY_PROFILE"] = canonical_profile
    env_values["RUNTIME_TARGET_JSON"] = json.dumps(
        runtime_target,
        separators=(",", ":"),
        sort_keys=True,
    )

    is_current_cloud_run_service = (
        per_service_mode
        and service_name == str(env.get("CLOUD_RUN_SERVICE") or "").strip()
    )
    remove_env_vars: list[str] = []
    for name in OPTIONAL_TARGET_ENV:
        is_current_firstrade_facts_target = (
            name in FIRSTRADE_ACCOUNT_FACTS_ENV
            and is_current_cloud_run_service
            and str(runtime_target.get("platform_id") or "").strip().lower() == "firstrade"
        )
        allow_shared_fallback = (
            name in SHARED_TARGET_FALLBACK_ENV
            or is_current_firstrade_facts_target
            or (name in BUCKET_E_ENV_KEYS and is_current_cloud_run_service)
        )
        value = _target_env_value(
            target,
            defaults,
            env,
            name,
            per_service_mode=per_service_mode,
            allow_shared_fallback=allow_shared_fallback,
        )
        if value is None and name == "FIRSTRADE_DRY_RUN_ONLY":
            dry_run_value = runtime_target.get("dry_run_only")
            if dry_run_value is not None:
                value = _coerce_env_value(dry_run_value)
        # 3. Strategy default from platform-config.json
        if value is None:
            value = strategy_defaults.get(name)
        # 4. Override from RUNTIME_TARGET_JSON.overrides
        if value is None and isinstance(overrides, Mapping):
            override_value = overrides.get(name) or overrides.get(name.lower())
            if override_value is not None:
                value = _coerce_env_value(override_value)
        if name == "QSL_CONSOLE_BASE_URL":
            if value is not None:
                try:
                    value = resolve_approved_console_origin({"QSL_CONSOLE_BASE_URL": value})
                except AccountFactsPublishError:
                    raise ValueError(
                        f"Target {service_name} QSL_CONSOLE_BASE_URL is invalid"
                    ) from None
            elif (
                (not per_service_mode or is_current_firstrade_facts_target)
                and env.get("EXECUTION_EVIDENCE_SYNC_URL")
            ):
                try:
                    value = resolve_approved_console_origin(
                        {"EXECUTION_EVIDENCE_SYNC_URL": env["EXECUTION_EVIDENCE_SYNC_URL"]}
                    )
                except AccountFactsPublishError:
                    raise ValueError(
                        f"Target {service_name} EXECUTION_EVIDENCE_SYNC_URL fallback origin is invalid"
                    ) from None

        if value is None:
            remove_env_vars.append(name)
        else:
            env_values[name] = value

    _reject_retired_console_hosts(service_name=service_name, env_values=env_values, env=env)
    for qsl_name in BUCKET_E_QSL_ALIASES:
        qsl_val = _target_env_value(
            target,
            defaults,
            env,
            qsl_name,
            per_service_mode=per_service_mode,
            allow_shared_fallback=is_current_cloud_run_service,
        )
        if qsl_val is None:
            qsl_val = strategy_defaults.get(qsl_name)
        if qsl_val is None and isinstance(overrides, Mapping):
            override_qsl = overrides.get(qsl_name) or overrides.get(qsl_name.lower())
            if override_qsl is not None:
                qsl_val = _coerce_env_value(override_qsl)
        if qsl_val is None:
            remove_env_vars.append(qsl_name)
        else:
            base_name = qsl_name.removeprefix("QSL_")
            base_val = env_values.get(base_name)
            if base_val is not None and str(base_val).strip() != str(qsl_val).strip():
                raise ValueError(
                    f"Target {service_name} {qsl_name}={qsl_val!r} conflicts with {base_name}={base_val!r}"
                )
            env_values[qsl_name] = qsl_val
    if canonical_profile == BUCKET_E_PLAN_A_PROFILE and _runtime_target_enabled(env_values):
        for qsl_name in ("QSL_FIRSTRADE_CASH_ONLY_EXECUTION", "QSL_DCA_MODE"):
            qsl_val = _target_env_value(
                target,
                defaults,
                env,
                qsl_name,
                per_service_mode=per_service_mode,
                allow_shared_fallback=is_current_cloud_run_service,
            )
            if qsl_val is None:
                qsl_val = strategy_defaults.get(qsl_name)
            if qsl_val is None and isinstance(overrides, Mapping):
                override_qsl = overrides.get(qsl_name) or overrides.get(qsl_name.lower())
                if override_qsl is not None:
                    qsl_val = _coerce_env_value(override_qsl)
            if qsl_val is None:
                remove_env_vars.append(qsl_name)
            else:
                env_values[qsl_name] = qsl_val
        _enforce_bucket_e_plan_a_env(service_name=service_name, env_values=env_values)
    if _runtime_target_enabled(env_values):
        _validate_profile_inputs(
            service_name=service_name,
            env_values=env_values,
            status=status,
            missing=missing,
        )
    if missing:
        raise ValueError(
            "Cloud Run env sync target values are missing:\n"
            + "\n".join(f"  - {item}" for item in missing)
        )

    return {
        "service_name": service_name,
        "strategy_profile": canonical_profile,
        "env": env_values,
        "scheduler": _build_scheduler_plan(
            runtime_target=runtime_target,
            target=target,
            defaults=defaults,
            env=env,
            per_service_mode=per_service_mode,
            strategy_profile=canonical_profile,
        ),
        "remove_env_vars": sorted(set(remove_env_vars) - set(env_values)),
    }


def _build_scheduler_plan(
    *,
    runtime_target: Mapping[str, object],
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    per_service_mode: bool,
    strategy_profile: str,
) -> dict[str, str]:
    runtime_scheduler = runtime_target.get("scheduler") if isinstance(runtime_target, Mapping) else {}
    if not isinstance(runtime_scheduler, Mapping):
        runtime_scheduler = {}
    timezone = str(runtime_scheduler.get("timezone") or "").strip()
    if not timezone:
        timezone = "America/New_York"

    scheduler = {"timezone": timezone}
    if strategy_profile == BUCKET_E_PLAN_A_PROFILE and timezone != "America/New_York":
        raise ValueError(
            f"Target {_target_field(target, defaults, 'service') or ''} "
            f"{BUCKET_E_PLAN_A_PROFILE} scheduler timezone must be 'America/New_York', "
            f"got {timezone!r}"
        )
    for key, env_name in SCHEDULER_TIME_ENV.items():
        configured_value = _target_env_value(
            target,
            defaults,
            env,
            env_name,
            per_service_mode=per_service_mode,
            allow_shared_fallback=True,
        )
        scheduler[key] = str(runtime_scheduler.get(key) or configured_value or SCHEDULER_TIME_DEFAULTS[key])
    if strategy_profile == BUCKET_E_PLAN_A_PROFILE:
        target_name = _target_field(target, defaults, "service") or ""
        runtime_days = str(runtime_scheduler.get("days_of_month") or "").strip()
        configured_days = _target_env_value(
            target,
            defaults,
            env,
            "CLOUD_SCHEDULER_MAIN_DAYS_OF_MONTH",
            per_service_mode=per_service_mode,
            allow_shared_fallback=True,
        )
        days_of_month = runtime_days or configured_days or BUCKET_E_MAIN_DAYS_OF_MONTH
        if days_of_month != BUCKET_E_MAIN_DAYS_OF_MONTH:
            raise ValueError(
                f"Target {target_name} "
                f"{BUCKET_E_PLAN_A_PROFILE} main scheduler must stay monthly "
                f"{BUCKET_E_MAIN_DAYS_OF_MONTH}, got {days_of_month!r}"
            )
        main_fields = str(scheduler["main_time"]).split()
        if len(main_fields) == 5:
            if (
                main_fields[2] != BUCKET_E_MAIN_DAYS_OF_MONTH
                or main_fields[3] != "*"
                or main_fields[4] != "*"
            ):
                raise ValueError(
                    f"Target {target_name} {BUCKET_E_PLAN_A_PROFILE} 5-field main_time "
                    f"must stay monthly {BUCKET_E_MAIN_DAYS_OF_MONTH} * *, got {scheduler['main_time']!r}"
                )
        elif len(main_fields) != 2:
            raise ValueError(
                f"Target {target_name} {BUCKET_E_PLAN_A_PROFILE} main_time must have "
                f"2 time fields or 5 cron fields, got {scheduler['main_time']!r}"
            )
        valid_main_hm = (
            re.fullmatch(r"\d{1,2}", main_fields[0]) is not None
            and re.fullmatch(r"\d{1,2}", main_fields[1]) is not None
            and 0 <= int(main_fields[0]) <= 59
            and 0 <= int(main_fields[1]) <= 23
            and (9, 30) <= (int(main_fields[1]), int(main_fields[0])) < (16, 0)
        )
        if not valid_main_hm:
            raise ValueError(
                f"Target {target_name} {BUCKET_E_PLAN_A_PROFILE} main_time must stay within "
                f"NYSE regular session (09:30-15:59 America/New_York), got {scheduler['main_time']!r}"
            )
        weekly_pairs: dict[str, tuple[int, int]] = {}
        for weekly_key in ("session_renew_time", "account_facts_sync_time"):
            weekly_fields = str(scheduler[weekly_key]).split()
            valid_time = (
                len(weekly_fields) == 5
                and re.fullmatch(r"\d{1,2}", weekly_fields[0]) is not None
                and re.fullmatch(r"\d{1,2}", weekly_fields[1]) is not None
                and 0 <= int(weekly_fields[0]) <= 59
                and 0 <= int(weekly_fields[1]) <= 23
                and weekly_fields[2] == "*"
                and weekly_fields[3] == "*"
                and weekly_fields[4] == "5"
            )
            if not valid_time:
                raise ValueError(
                    f"Target {target_name} {BUCKET_E_PLAN_A_PROFILE} {weekly_key} must stay "
                    f"weekly single-trigger Friday ('M H * * 5') in America/New_York, got {scheduler[weekly_key]!r}"
                )
            weekly_pairs[weekly_key] = (int(weekly_fields[1]), int(weekly_fields[0]))
        if weekly_pairs["session_renew_time"] < (16, 5):
            raise ValueError(
                f"Target {target_name} {BUCKET_E_PLAN_A_PROFILE} session_renew_time must run "
                f"Friday after NYSE close (>= 16:05 America/New_York), got {scheduler['session_renew_time']!r}"
            )
        if weekly_pairs["account_facts_sync_time"] <= weekly_pairs["session_renew_time"]:
            raise ValueError(
                f"Target {target_name} {BUCKET_E_PLAN_A_PROFILE} account_facts_sync_time must run "
                f"strictly after session_renew_time ({scheduler['session_renew_time']!r}), "
                f"got {scheduler['account_facts_sync_time']!r}"
            )
        scheduler["days_of_month"] = BUCKET_E_MAIN_DAYS_OF_MONTH
    return scheduler


def _reject_retired_console_hosts(
    *,
    service_name: str,
    env_values: Mapping[str, str],
    env: Mapping[str, str] | None = None,
) -> None:
    checked: list[tuple[str, str]] = [
        (name, str(env_values.get(name) or "").strip())
        for name in ("QSL_CONSOLE_BASE_URL", "FIRSTRADE_ACCOUNT_FACTS_SYNC_URL", "EXECUTION_EVIDENCE_SYNC_URL")
    ]
    if env is not None and not str(env_values.get("EXECUTION_EVIDENCE_SYNC_URL") or "").strip():
        checked.append(("EXECUTION_EVIDENCE_SYNC_URL", str(env.get("EXECUTION_EVIDENCE_SYNC_URL") or "").strip()))
    for name, value in checked:
        if not value:
            continue
        try:
            host = (urlsplit(value).hostname or "").strip().lower()
        except ValueError:
            host = ""
        if not host or is_blocked_console_host(host, env):
            raise ValueError(
                f"Target {service_name} {name} must not reference a blocked or unapproved workers.dev host"
            )


def _enforce_bucket_e_plan_a_env(
    *,
    service_name: str,
    env_values: dict[str, str],
) -> None:
    _TRUTHY_VALUES = {"true", "1", "yes", "on"}
    _FALSY_VALUES = {"false", "0", "no", "off"}

    for enforced_var in (
        "FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED",
        "QSL_FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED",
    ):
        plan_a_enforced = str(env_values.get(enforced_var) or "").strip().lower()
        if plan_a_enforced and plan_a_enforced not in _TRUTHY_VALUES:
            raise ValueError(
                f"Target {service_name} cannot disable {enforced_var} for "
                f"{BUCKET_E_PLAN_A_PROFILE}"
            )
    env_values["FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED"] = "true"
    if "QSL_FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED" in env_values:
        env_values["QSL_FIRSTRADE_BUCKET_E_PLAN_A_ENFORCED"] = "true"

    zscore_exit = str(env_values.get("IBIT_ZSCORE_EXIT_ENABLED") or "").strip().lower()
    if zscore_exit == "true":
        raise ValueError(
            f"Target {service_name} cannot enable IBIT_ZSCORE_EXIT_ENABLED for "
            f"{BUCKET_E_PLAN_A_PROFILE}"
        )
    env_values["IBIT_ZSCORE_EXIT_ENABLED"] = "false"

    dca_mode = str(env_values.get("DCA_MODE") or "").strip().lower()
    if dca_mode and dca_mode != "fixed":
        raise ValueError(
            f"Target {service_name} DCA_MODE={dca_mode!r} is invalid for "
            f"{BUCKET_E_PLAN_A_PROFILE}; keep DCA_MODE='fixed' (use "
            f"FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE='cash_sweep' when supported)"
        )
    env_values["DCA_MODE"] = "fixed"
    qsl_dca_mode = str(env_values.get("QSL_DCA_MODE") or "").strip().lower()
    if qsl_dca_mode and qsl_dca_mode != "fixed":
        raise ValueError(
            f"Target {service_name} QSL_DCA_MODE={qsl_dca_mode!r} is invalid for "
            f"{BUCKET_E_PLAN_A_PROFILE}; keep QSL_DCA_MODE unset or 'fixed'"
        )
    bucket_e_mode = str(env_values.get("FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE") or "").strip().lower()
    if bucket_e_mode and bucket_e_mode not in {"fixed", "cash_sweep"}:
        raise ValueError(
            f"Target {service_name} FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE={bucket_e_mode!r} "
            f"is invalid for {BUCKET_E_PLAN_A_PROFILE}; use fixed or cash_sweep"
        )
    if bucket_e_mode == "cash_sweep":
        declared_keys: set[str] = set()
        try:
            from firstrade_platform.strategy_loader import load_strategy_entrypoint_for_profile

            entrypoint = load_strategy_entrypoint_for_profile(BUCKET_E_PLAN_A_PROFILE)
            default_cfg = getattr(getattr(entrypoint, "manifest", None), "default_config", None) or {}
            declared_keys = set(default_cfg)
        except (KeyError, LookupError, ValueError):
            declared_keys = set()
        if "investment_amount_mode" not in declared_keys:
            raise ValueError(
                f"Target {service_name} FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE='cash_sweep' "
                f"is not supported by the installed {BUCKET_E_PLAN_A_PROFILE} strategy manifest"
            )
    for auto_trim_var in (
        "FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED",
        "QSL_FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED",
    ):
        auto_trim = str(env_values.get(auto_trim_var) or "").strip().lower()
        if auto_trim and auto_trim not in _FALSY_VALUES:
            raise ValueError(
                f"Target {service_name} {auto_trim_var} must remain false "
                f"for {BUCKET_E_PLAN_A_PROFILE} until all 3 live auto-trim gates pass"
            )
    env_values["FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED"] = "false"
    if "QSL_FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED" in env_values:
        env_values["QSL_FIRSTRADE_BUCKET_E_AUTO_TRIM_ENABLED"] = "false"
    env_values["INCOME_LAYER_ENABLED"] = "false"
    for cash_var in ("QSL_FIRSTRADE_CASH_ONLY_EXECUTION", "FIRSTRADE_CASH_ONLY_EXECUTION"):
        cash_only = str(env_values.get(cash_var) or "").strip().lower()
        if cash_only and cash_only != "true":
            raise ValueError(
                f"Target {service_name} {cash_var} must be true for "
                f"{BUCKET_E_PLAN_A_PROFILE}"
            )
    env_values["FIRSTRADE_CASH_ONLY_EXECUTION"] = "true"


def _validate_profile_inputs(
    *,
    service_name: str,
    env_values: Mapping[str, str],
    status: Mapping[str, object],
    missing: list[str],
) -> None:
    if bool(status.get("requires_snapshot_artifacts")) and not env_values.get(
        "FIRSTRADE_FEATURE_SNAPSHOT_PATH"
    ):
        missing.append(f"{service_name}:FIRSTRADE_FEATURE_SNAPSHOT_PATH")
    if bool(status.get("requires_snapshot_manifest_path")) and not env_values.get(
        "FIRSTRADE_FEATURE_SNAPSHOT_MANIFEST_PATH"
    ):
        missing.append(f"{service_name}:FIRSTRADE_FEATURE_SNAPSHOT_MANIFEST_PATH")
    if (
        bool(status.get("requires_strategy_config_path"))
        and str(status.get("config_source_policy") or "none") == "env_only"
        and not env_values.get("FIRSTRADE_STRATEGY_CONFIG_PATH")
    ):
        missing.append(f"{service_name}:FIRSTRADE_STRATEGY_CONFIG_PATH")


def _runtime_target_enabled(env_values: Mapping[str, str]) -> bool:
    raw = str(env_values.get("RUNTIME_TARGET_ENABLED") or "").strip().lower()
    if not raw:
        return True
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError("RUNTIME_TARGET_ENABLED must be true or false")


def _resolve_runtime_target(
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    per_service_mode: bool,
) -> dict[str, object]:
    configured_service = str(_first_non_empty(
        _target_field(target, defaults, "service"),
        _target_field(target, defaults, "service_name"),
        _target_field(target, defaults, "cloud_run_service"),
    ) or "").strip()
    current_service = str(env.get("CLOUD_RUN_SERVICE", "") or "").strip()
    environment_target = str(env.get("RUNTIME_TARGET_JSON", "") or "").strip()

    # An environment-scoped switch is the desired state for its exact service.
    # It must not be silently replaced by a legacy repository service inventory;
    # sibling services continue to use their own inventory entries.
    raw = environment_target if (
        per_service_mode and environment_target and configured_service == current_service
    ) else _first_non_empty(
        _target_field(target, defaults, "runtime_target"),
        _target_field(target, defaults, "runtime_target_json"),
    )
    if raw is None and not per_service_mode:
        raw = str(env.get("RUNTIME_TARGET_JSON", "") or "").strip() or None
    if raw is None:
        raise ValueError(
            f"{TARGETS_JSON_ENV}.targets[].runtime_target is required in per-service mode"
        )
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        loaded = json.loads(raw)
        if not isinstance(loaded, Mapping):
            raise ValueError("runtime_target_json must decode to a JSON object")
        return dict(loaded)
    raise ValueError("runtime_target must be a JSON object or JSON object string")


def _target_env_value(
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    env_name: str,
    *,
    per_service_mode: bool,
    allow_shared_fallback: bool,
) -> str | None:
    raw = _first_non_empty(
        _target_field(target, defaults, env_name),
        _target_field(target, defaults, env_name.lower()),
    )
    if raw is None and (not per_service_mode or allow_shared_fallback):
        raw = str(env.get(env_name, "") or "").strip() or None
    return _coerce_env_value(raw)


def _target_field(
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    name: str,
) -> object | None:
    for source in (target, _coerce_mapping(target.get("env") or {}), defaults, _coerce_mapping(defaults.get("env") or {})):
        if name in source:
            return source[name]
    return None


def _coerce_mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("Expected a JSON object")
    return value


def _coerce_env_value(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, separators=(",", ":"), sort_keys=True)
    text = str(value).strip()
    return text or None


def _first_non_empty(*values: object | None) -> object | None:
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true", help="Print compact JSON.")
    args = parser.parse_args()

    try:
        plan = build_sync_plan()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(plan, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(plan, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
