"""Evaluate Cloud Scheduler AttemptFinished logs for read-only Firstrade probe renewal."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any

_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")


def parse_rfc3339_utc(value: str) -> datetime:
    """Parse RFC3339 timestamps (including nanosecond precision) to UTC datetime."""
    match = _TS_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f"invalid_timestamp:{value!r}")
    base, frac, tz = match.groups()
    micros = f".{frac[:6].ljust(6, '0')}" if frac else ""
    tz_norm = "+00:00" if tz == "Z" else tz
    return datetime.fromisoformat(f"{base}{micros}{tz_norm}").astimezone(timezone.utc)


def evaluate_attempt_finished_logs(entries: list[dict[str, Any]], triggered_at: str) -> str:
    """Return 'ok', 'pending', or 'failed:<status>' for the newest entry at/after triggered_at."""
    triggered = parse_rfc3339_utc(triggered_at)
    candidates: list[tuple[datetime, dict[str, Any]]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ts_raw = entry.get("timestamp")
        if not isinstance(ts_raw, str):
            continue
        try:
            dt = parse_rfc3339_utc(ts_raw)
        except ValueError:
            continue
        if dt >= triggered:
            candidates.append((dt, entry))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    for _dt, entry in candidates:
        payload = entry.get("jsonPayload")
        if not isinstance(payload, dict) or "status" not in payload:
            continue
        raw_status = payload["status"]
        if raw_status is None or isinstance(raw_status, bool):
            continue
        if isinstance(raw_status, int):
            return "ok" if raw_status == 0 or 200 <= raw_status < 300 else f"failed:{raw_status}"
        text = str(raw_status).strip().upper()
        if not text:
            continue
        if text == "OK" or (text.isdigit() and (int(text) == 0 or 200 <= int(text) < 300)):
            return "ok"
        return f"failed:{text}"
    return "pending"


def main() -> int:
    raw_logs = os.environ.get("LOGS_JSON", "[]") or "[]"
    triggered_at = os.environ.get("TRIGGERED_AT", "")
    try:
        entries = json.loads(raw_logs)
    except json.JSONDecodeError:
        print("failed:invalid_logs")
        return 0
    if not isinstance(entries, list) or not triggered_at:
        print("failed:invalid_logs")
        return 0
    try:
        print(evaluate_attempt_finished_logs(entries, triggered_at))
    except ValueError:
        print("failed:invalid_triggered_at")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
