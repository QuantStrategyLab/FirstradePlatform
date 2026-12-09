"""Thin re-export of shared routine digest routing from QuantPlatformKit."""

from __future__ import annotations

from quant_platform_kit.notifications.digest_routing import (
    daily_digest_enabled,
    defer_routine_cycle_to_digest,
    immediate_plugin_signals,
    routine_notification,
)

__all__ = [
    "daily_digest_enabled",
    "defer_routine_cycle_to_digest",
    "immediate_plugin_signals",
    "routine_notification",
]
