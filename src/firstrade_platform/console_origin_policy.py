"""Pure-stdlib approved Console origin / retired host policy checks."""

from __future__ import annotations

from collections.abc import Mapping

_WORKERS_DEV_SUFFIX = "workers.dev"
_APPROVED_WORKERS_ORG_SUFFIX = "quantstrategylab.workers.dev"


def _normalize_console_host(raw: str) -> str:
    value = raw.strip().lower()
    if not value:
        return ""
    if value.startswith("["):
        end_bracket = value.find("]")
        if end_bracket != -1:
            value = value[1:end_bracket]
    elif value.count(":") == 1:
        host_part, _, port_part = value.rpartition(":")
        if host_part and port_part.isdigit():
            value = host_part
    return value.strip().rstrip(".")


def is_blocked_console_host(
    host: str,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True for unapproved ``*.workers.dev`` hosts or explicitly retired hosts."""
    normalized = _normalize_console_host(host)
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
            blocked = _normalize_console_host(raw_blocked)
            if blocked and (normalized == blocked or normalized.endswith(f".{blocked}")):
                return True
    return False
