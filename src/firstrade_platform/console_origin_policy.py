"""Pure-stdlib approved Console origin / retired host policy checks."""

from __future__ import annotations

from collections.abc import Mapping

_WORKERS_DEV_SUFFIX = "workers.dev"
_APPROVED_WORKERS_ORG_SUFFIX = "quantstrategylab.workers.dev"


def is_blocked_console_host(
    host: str,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True for unapproved ``*.workers.dev`` hosts or explicitly retired hosts."""
    normalized = host.strip().lower().rstrip(".")
    if not normalized:
        return True
    if normalized == _WORKERS_DEV_SUFFIX or (
        normalized.endswith(f".{_WORKERS_DEV_SUFFIX}")
        and normalized != _APPROVED_WORKERS_ORG_SUFFIX
        and not normalized.endswith(f".{_APPROVED_WORKERS_ORG_SUFFIX}")
    ):
        return True
    if environ is not None:
        for raw_blocked in str(environ.get("QSL_RETIRED_CONSOLE_HOSTS") or "").split(","):
            blocked = raw_blocked.strip().lower().rstrip(".")
            if blocked and (normalized == blocked or normalized.endswith(f".{blocked}")):
                return True
    return False
