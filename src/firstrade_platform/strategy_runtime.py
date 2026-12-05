from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from quant_platform_kit.common.feature_snapshot import load_feature_snapshot_guarded
from quant_platform_kit.common.feature_snapshot_runtime import (
    FeatureSnapshotRuntimeSettings,
    evaluate_feature_snapshot_strategy,
)
from quant_platform_kit.common.strategy_contracts import (
    StrategyDecision,
    StrategyEntrypoint,
    StrategyRuntimeAdapter,
    apply_runtime_policy_to_runtime_config,
    build_execution_timing_metadata,
    build_strategy_context_from_available_inputs,
)
from firstrade_platform.runtime_config_support import (
    BucketERuntimeSettings,
    PlatformRuntimeSettings,
    _resolve_bucket_e_investment_amount_mode,
)
from us_equity_strategies.signals import resolve_external_market_signal_inputs
from firstrade_platform.strategy_loader import (
    load_strategy_entrypoint_for_profile,
    load_strategy_runtime_adapter_for_profile,
)

_FEATURE_SNAPSHOT_INPUT = "feature_snapshot"
DCA_PROFILES = frozenset({"nasdaq_sp500_smart_dca", "ibit_smart_dca"})
IBIT_SMART_DCA_PROFILE = "ibit_smart_dca"
IBIT_ZSCORE_EXIT_PROFILE = IBIT_SMART_DCA_PROFILE


@dataclass(frozen=True)
class StrategyEvaluationResult:
    decision: StrategyDecision
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LoadedStrategyRuntime:
    entrypoint: StrategyEntrypoint
    runtime_adapter: StrategyRuntimeAdapter
    runtime_settings: PlatformRuntimeSettings
    runtime_overrides: Mapping[str, Any] = field(default_factory=dict)
    runtime_config: Mapping[str, Any] = field(default_factory=dict)
    merged_runtime_config: Mapping[str, Any] = field(default_factory=dict)
    logger: Callable[[str], None] = print

    @property
    def profile(self) -> str:
        return self.entrypoint.manifest.profile

    @property
    def display_name(self) -> str:
        return str(self.entrypoint.manifest.display_name)

    @property
    def managed_symbols(self) -> tuple[str, ...]:
        configured = self.merged_runtime_config.get("managed_symbols", ())
        return tuple(str(symbol) for symbol in configured)

    def _stamp_portfolio_risk_metadata(self, available_inputs: Mapping[str, Any]) -> dict[str, Any]:
        resolved = dict(available_inputs)
        snapshot = resolved.get("portfolio_snapshot")
        if snapshot is None:
            return resolved
        from quant_platform_kit.strategy_lifecycle.live_equity import stamp_consecutive_losses_on_snapshot

        resolved["portfolio_snapshot"] = stamp_consecutive_losses_on_snapshot(
            snapshot,
            strategy_profile=self.profile,
            logger=self.logger,
        )
        return resolved

    def evaluate(
        self,
        *,
        translator: Callable[[str], str],
        signal_text_fn: Callable[[str], str] | None = None,
        **available_inputs,
    ) -> StrategyEvaluationResult:
        runtime_config = dict(self.runtime_overrides)
        runtime_config.setdefault("translator", translator)
        if signal_text_fn is not None:
            runtime_config.setdefault("signal_text_fn", signal_text_fn)
        apply_runtime_policy_to_runtime_config(runtime_config, self.runtime_adapter)

        if _FEATURE_SNAPSHOT_INPUT in frozenset(self.entrypoint.manifest.required_inputs):
            return self._evaluate_feature_snapshot_strategy(
                runtime_config=runtime_config,
                available_inputs=self._stamp_portfolio_risk_metadata(available_inputs),
            )

        as_of = datetime.now(timezone.utc)
        resolved_available_inputs = self._stamp_portfolio_risk_metadata(available_inputs)
        resolved_available_inputs.update(
            resolve_external_market_signal_inputs(
                strategy_profile=self.profile,
                available_inputs=self.runtime_adapter.available_inputs or self.entrypoint.manifest.required_inputs,
                runtime_settings=self.runtime_settings,
                as_of=as_of,
                logger=self.logger,
            )
        )
        ctx = build_strategy_context_from_available_inputs(
            entrypoint=self.entrypoint,
            runtime_adapter=self.runtime_adapter,
            as_of=as_of,
            available_inputs=resolved_available_inputs,
            runtime_config=runtime_config,
        )
        decision = self.entrypoint.evaluate(ctx)
        return StrategyEvaluationResult(
            decision=decision,
            metadata={
                "strategy_profile": self.profile,
                "strategy_display_name": self.display_name,
                **build_execution_timing_metadata(
                    signal_date=as_of,
                    signal_effective_after_trading_days=(
                        self.runtime_adapter.runtime_policy.signal_effective_after_trading_days
                    ),
                ),
            },
        )

    def _evaluate_feature_snapshot_strategy(
        self,
        *,
        runtime_config: Mapping[str, Any],
        available_inputs: Mapping[str, Any],
    ) -> StrategyEvaluationResult:
        runtime_config = dict(runtime_config)
        runtime_config.setdefault("run_as_of", datetime.now(timezone.utc).replace(tzinfo=None))
        result = evaluate_feature_snapshot_strategy(
            entrypoint=self.entrypoint,
            runtime_adapter=self.runtime_adapter,
            runtime_settings=FeatureSnapshotRuntimeSettings(
                feature_snapshot_path=self.runtime_settings.feature_snapshot_path,
                feature_snapshot_manifest_path=self.runtime_settings.feature_snapshot_manifest_path,
                feature_snapshot_fallback_mode=self.runtime_settings.feature_snapshot_fallback_mode,
                feature_snapshot_fallback_cache_dir=self.runtime_settings.feature_snapshot_fallback_cache_dir,
                feature_snapshot_fallback_max_stale_days=(
                    self.runtime_settings.feature_snapshot_fallback_max_stale_days
                ),
                strategy_config_path=self.runtime_settings.strategy_config_path,
                strategy_config_source=self.runtime_settings.strategy_config_source,
                dry_run_only=self.runtime_settings.dry_run_only,
            ),
            runtime_config=runtime_config,
            merged_runtime_config=self.merged_runtime_config,
            available_inputs=available_inputs,
            base_managed_symbols=self.managed_symbols,
            include_strategy_display_name=True,
            set_run_as_of=True,
            snapshot_loader=load_feature_snapshot_guarded,
        )
        return StrategyEvaluationResult(
            decision=result.decision,
            metadata=result.metadata,
        )

    def load_runtime_parameters(self) -> dict[str, Any]:
        runtime_loader = self.runtime_adapter.runtime_parameter_loader
        if not callable(runtime_loader):
            return {}
        return dict(
            runtime_loader(
                config_path=self.runtime_settings.strategy_config_path,
                logger=self.logger,
            )
            or {}
        )


def _build_runtime_overrides(profile: str, runtime_settings: PlatformRuntimeSettings) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    reserved_cash_floor_usd = getattr(runtime_settings, "reserved_cash_floor_usd", 0.0)
    reserved_cash_ratio = getattr(runtime_settings, "reserved_cash_ratio", None)
    if float(reserved_cash_floor_usd or 0.0) > 0.0:
        overrides["reserved_cash_floor_usd"] = float(reserved_cash_floor_usd)
    if reserved_cash_ratio is not None and float(reserved_cash_ratio or 0.0) > 0.0:
        overrides["reserved_cash_ratio"] = float(reserved_cash_ratio)
    if profile != IBIT_ZSCORE_EXIT_PROFILE:
        income_layer_enabled = getattr(runtime_settings, "income_layer_enabled", None)
        income_layer_start_usd = getattr(runtime_settings, "income_layer_start_usd", None)
        income_layer_max_ratio = getattr(runtime_settings, "income_layer_max_ratio", None)
        if income_layer_enabled is not None:
            overrides["income_layer_enabled"] = income_layer_enabled
        if income_layer_start_usd is not None:
            overrides["income_layer_start_usd"] = income_layer_start_usd
        if income_layer_max_ratio is not None:
            overrides["income_layer_max_ratio"] = income_layer_max_ratio
    if profile in DCA_PROFILES:
        dca_mode = getattr(runtime_settings, "dca_mode", None)
        dca_base_investment_usd = getattr(runtime_settings, "dca_base_investment_usd", None)
        if dca_mode is not None:
            overrides["investment_amount_mode"] = (
                "cash_sweep"
                if profile == IBIT_SMART_DCA_PROFILE and dca_mode == "cash_sweep"
                else "fixed"
            )
            overrides["smart_multiplier_enabled"] = dca_mode == "smart"
        if dca_base_investment_usd is not None:
            overrides["base_investment_usd"] = dca_base_investment_usd
    _apply_ibit_zscore_exit_runtime_overrides(profile, runtime_settings, overrides)
    _apply_bucket_e_plan_a_runtime_overrides(profile, runtime_settings, overrides)
    if profile == "tqqq_growth_income":
        if runtime_settings.income_threshold_usd is not None:
            overrides["income_threshold_usd"] = runtime_settings.income_threshold_usd
        if runtime_settings.qqqi_income_ratio is not None:
            overrides["qqqi_income_ratio"] = runtime_settings.qqqi_income_ratio
    if profile == "russell_top50_leader_rotation":
        if runtime_settings.runtime_execution_window_trading_days is not None:
            overrides["runtime_execution_window_trading_days"] = (
                runtime_settings.runtime_execution_window_trading_days
            )
    return overrides


def _apply_bucket_e_plan_a_runtime_overrides(
    profile: str,
    runtime_settings: PlatformRuntimeSettings,
    overrides: dict[str, Any],
) -> None:
    """Force Bucket E Plan A risk switches off for live Firstrade execution.

    Dry-run keeps the caller's settings so operators can preview what a
    misconfigured live environment *would* have done.  Live execution always
    wins with safe values and never re-enables Z-score exits, smart
    multipliers or cash substitutes.
    """

    if profile != IBIT_ZSCORE_EXIT_PROFILE:
        return
    if bool(getattr(runtime_settings, "dry_run_only", True)):
        return
    overrides["ibit_zscore_exit_enabled"] = False
    overrides["smart_multiplier_enabled"] = False
    overrides["cash_substitute_for_dca_enabled"] = False


def _apply_ibit_zscore_exit_runtime_overrides(
    profile: str,
    runtime_settings: PlatformRuntimeSettings,
    overrides: dict[str, Any],
) -> None:
    if profile != IBIT_ZSCORE_EXIT_PROFILE:
        return
    for setting_name, override_name in (
        ("ibit_zscore_exit_enabled", "ibit_zscore_exit_enabled"),
        ("ibit_zscore_exit_mode", "ibit_zscore_exit_mode"),
        ("ibit_zscore_exit_parking_symbol", "ibit_zscore_exit_parking_symbol"),
        ("ibit_zscore_exit_risk_reduced_exposure", "ibit_zscore_exit_risk_reduced_exposure"),
        ("ibit_zscore_exit_risk_off_exposure", "ibit_zscore_exit_risk_off_exposure"),
        (
            "ibit_zscore_exit_allow_outside_execution_window",
            "ibit_zscore_exit_allow_outside_execution_window",
        ),
    ):
        value = getattr(runtime_settings, setting_name, None)
        if value is not None:
            overrides[override_name] = value


def _apply_bucket_e_manifest_compatibility(
    entrypoint: StrategyEntrypoint,
    overrides: dict[str, Any],
    *,
    requested_investment_amount_mode: str | None = None,
) -> None:
    """Enforce UES manifest compatibility for Bucket E overrides and fail closed if unsupported."""
    declared_config = getattr(getattr(entrypoint, "manifest", None), "default_config", None) or {}
    declared_keys = set(declared_config.keys()) if hasattr(declared_config, "keys") else set()
    if requested_investment_amount_mode is not None and entrypoint.manifest.profile == IBIT_ZSCORE_EXIT_PROFILE:
        overrides["investment_amount_mode"] = requested_investment_amount_mode
    if (
        entrypoint.manifest.profile == IBIT_ZSCORE_EXIT_PROFILE
        and overrides.get("investment_amount_mode") == "cash_sweep"
        and "remaining_cap_headroom_usd" not in declared_keys
    ):
        raise ValueError(
            "investment_amount_mode='cash_sweep' requires a UsEquityStrategies release "
            "declaring remaining_cap_headroom_usd in ibit_smart_dca manifest."
        )
    if "remaining_cap_headroom_usd" in overrides and "remaining_cap_headroom_usd" not in declared_keys:
        overrides.pop("remaining_cap_headroom_usd", None)


def load_strategy_runtime(
    raw_profile: str | None,
    *,
    runtime_settings: PlatformRuntimeSettings,
    runtime_overrides: Mapping[str, Any] | None = None,
    bucket_e_settings: BucketERuntimeSettings | None = None,
    logger: Callable[[str], None] = print,
) -> LoadedStrategyRuntime:
    entrypoint = load_strategy_entrypoint_for_profile(raw_profile)
    runtime_adapter = load_strategy_runtime_adapter_for_profile(raw_profile)
    overrides = _build_runtime_overrides(entrypoint.manifest.profile, runtime_settings)
    overrides.update(runtime_overrides or {})
    requested_mode = (
        bucket_e_settings.bucket_e_investment_amount_mode
        if bucket_e_settings is not None
        else _resolve_bucket_e_investment_amount_mode("FIRSTRADE_BUCKET_E_INVESTMENT_AMOUNT_MODE")
    )
    _apply_bucket_e_manifest_compatibility(
        entrypoint,
        overrides,
        requested_investment_amount_mode=requested_mode,
    )
    runtime = LoadedStrategyRuntime(
        entrypoint=entrypoint,
        runtime_adapter=runtime_adapter,
        runtime_settings=runtime_settings,
        runtime_overrides=overrides,
        logger=logger,
    )
    runtime_config = runtime.load_runtime_parameters()
    merged_runtime_config = dict(entrypoint.manifest.default_config)
    merged_runtime_config.update(runtime_config)
    merged_runtime_config.update(overrides)
    return LoadedStrategyRuntime(
        entrypoint=entrypoint,
        runtime_adapter=runtime_adapter,
        runtime_settings=runtime_settings,
        runtime_overrides=overrides,
        runtime_config=runtime_config,
        merged_runtime_config=merged_runtime_config,
        logger=logger,
    )
