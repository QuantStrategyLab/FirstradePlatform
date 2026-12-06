from __future__ import annotations

import pytest

from firstrade_platform.application.execution_service import (
    BUCKET_E_PLAN_A_BUY_CAP_PAUSED_REASON,
    execute_value_target_plan,
)


class _StaticQuote:
    def __init__(self, last_price: float) -> None:
        self.last_price = last_price


class _StaticMarketDataPort:
    def __init__(self, price: float = 50.0) -> None:
        self._price = price

    def get_quote(self, _symbol: str) -> _StaticQuote:
        return _StaticQuote(self._price)


class _FailOnSubmitExecutionPort:
    def submit_order(self, _intent):
        raise AssertionError("No order may be submitted when buy cap headroom is <= 0")


@pytest.mark.parametrize("cap_limit", [0.0, -10.0])
def test_notional_buy_execution_zero_or_negative_cap_records_pause_skip(cap_limit: float) -> None:
    result = execute_value_target_plan(
        plan={
            "allocation": {"targets": {"IBIT": 1000.0}},
            "portfolio": {
                "market_values": {"IBIT": 500.0},
                "sellable_quantities": {"IBIT": 10.0},
                "liquid_cash": 500.0,
                "positions": {},
            },
            "execution": {"investable_cash": 500.0, "current_min_trade": 10.0},
        },
        market_data_port=_StaticMarketDataPort(50.0),
        execution_port=_FailOnSubmitExecutionPort(),
        dry_run_only=True,
        notional_buy_execution=True,
        allow_sell_orders=False,
        allowed_buy_symbols=("IBIT",),
        buy_notional_limit_by_symbol={"IBIT": cap_limit},
    )

    assert result.submitted_orders == ()
    assert result.action_done is False
    assert result.skipped_orders == (
        {
            "symbol": "IBIT",
            "side": "buy",
            "reason": BUCKET_E_PLAN_A_BUY_CAP_PAUSED_REASON,
            "remaining_cap_headroom_usd": 0.0,
        },
    )
