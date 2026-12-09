"""Thin adapter delegating digest-candidate projection to QuantPlatformKit."""

from __future__ import annotations

from quant_platform_kit.notifications.digest_candidates import (
    _ROUTINE_ACTIONS,
    _ROUTINE_ROUTES,
    cycle_evidence,
    project_reports,
    routine_observation_counts,
    summary_evidence,
)

__all__ = [
    "_ROUTINE_ACTIONS",
    "_ROUTINE_ROUTES",
    "cycle_evidence",
    "project_reports",
    "routine_observation_counts",
    "summary_evidence",
]
