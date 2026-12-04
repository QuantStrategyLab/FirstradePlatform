"""Verify pre-dispatch scheduler contract, AttemptFinished logs, and GCS session-cache renewal."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")
EXPECTED_RENEW_PATH = "/session-renew"


def parse_rfc3339_utc(value: str) -> datetime:
    """Parse RFC3339 timestamps (including nanosecond precision) to UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid_timestamp:{value!r}")
    match = _TS_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f"invalid_timestamp:{value!r}")
    base, frac, tz = match.groups()
    micros = f".{frac[:6].ljust(6, '0')}" if frac else ""
    tz_norm = "+00:00" if tz == "Z" else tz
    return datetime.fromisoformat(f"{base}{micros}{tz_norm}").astimezone(timezone.utc)


def validate_session_renew_scheduler_job(
    job: dict[str, Any],
    *,
    expected_path: str = EXPECTED_RENEW_PATH,
) -> None:
    """Fail-closed validation that the Cloud Scheduler job strictly targets HTTPS /session-renew with OIDC."""
    if not isinstance(job, dict):
        raise ValueError("scheduler_job_invalid")
    state = str(job.get("state") or "").upper()
    if state != "ENABLED":
        raise ValueError(f"scheduler_job_not_enabled:{state or 'missing'}")
    http_target = job.get("httpTarget")
    if not isinstance(http_target, dict):
        raise ValueError("scheduler_http_target_missing")
    uri = http_target.get("uri")
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("scheduler_uri_missing")
    parsed = urlsplit(uri.strip())
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith(".run.app")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path != expected_path
    ):
        raise ValueError(f"scheduler_uri_mismatch:{parsed.path or 'empty'}")
    method = str(http_target.get("httpMethod") or "POST").upper()
    if method != "POST":
        raise ValueError(f"scheduler_http_method_invalid:{method}")
    if http_target.get("body"):
        raise ValueError("scheduler_unexpected_body")
    oidc = http_target.get("oidcToken")
    if not isinstance(oidc, dict):
        raise ValueError("scheduler_oidc_missing")
    sa_email = oidc.get("serviceAccountEmail")
    if not isinstance(sa_email, str) or not sa_email.strip() or "@" not in sa_email:
        raise ValueError("scheduler_oidc_service_account_invalid")
    audience = oidc.get("audience")
    if audience is not None:
        if not isinstance(audience, str) or not audience.strip():
            raise ValueError("scheduler_oidc_audience_invalid")
        aud_parsed = urlsplit(audience.strip())
        if aud_parsed.scheme != "https" or aud_parsed.hostname != parsed.hostname:
            raise ValueError("scheduler_oidc_audience_mismatch")


def _entry_matches_expected_path(payload: dict[str, Any], expected_path: str) -> bool:
    raw_url = payload.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return False
    parsed = urlsplit(raw_url.strip())
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.hostname.endswith(".run.app")
        and not parsed.query
        and not parsed.fragment
        and parsed.path == expected_path
    )


def evaluate_attempt_finished_logs(
    entries: list[dict[str, Any]],
    triggered_at: str,
    *,
    expected_path: str = EXPECTED_RENEW_PATH,
) -> str:
    """Return 'ok', 'pending', or 'failed:<status>' for the newest matching entry at/after triggered_at."""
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
        if not isinstance(payload, dict):
            continue
        payload_type = payload.get("@type")
        is_attempt_finished = isinstance(payload_type, str) and payload_type.endswith("AttemptFinished")
        if payload_type is not None and not is_attempt_finished:
            continue
        raw_status = payload.get("status")
        status_omitted_or_empty = (
            raw_status is None
            or (isinstance(raw_status, str) and not raw_status.strip())
            or (isinstance(raw_status, dict) and (not raw_status or raw_status.get("code") == 0))
        )
        # Skip status-less entries that lack an explicit AttemptFinished @type before URL checks.
        if status_omitted_or_empty and not is_attempt_finished:
            continue
        if not _entry_matches_expected_path(payload, expected_path):
            return "failed:unexpected_target_url"
        # Cloud Scheduler AttemptFinished omits proto3 default status (0 / OK) on HTTP 2xx,
        # or serializes it as null / "" / {} / {"code": 0}.
        if status_omitted_or_empty:
            return "ok"
        if isinstance(raw_status, bool):
            continue
        if isinstance(raw_status, dict):
            code = raw_status.get("code")
            if isinstance(code, int) and not isinstance(code, bool):
                return "ok" if code == 0 or 200 <= code < 300 else f"failed:{code}"
            return f"failed:{raw_status}"
        if isinstance(raw_status, int):
            return "ok" if raw_status == 0 or 200 <= raw_status < 300 else f"failed:{raw_status}"
        text = str(raw_status).strip().upper()
        if text == "OK" or (text.isdigit() and (int(text) == 0 or 200 <= int(text) < 300)):
            return "ok"
        return f"failed:{text}"
    return "pending"


def _extract_cache_objects(objects: list[dict[str, Any]]) -> dict[str, tuple[str, datetime | None]]:
    result: dict[str, tuple[str, datetime | None]] = {}
    for item in objects:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        gen = str(item.get("generation") or "").strip()
        updated_raw = item.get("updated") or item.get("updateTime") or ""
        updated_dt: datetime | None = None
        if isinstance(updated_raw, str) and updated_raw.strip():
            try:
                updated_dt = parse_rfc3339_utc(updated_raw)
            except ValueError:
                updated_dt = None
        result[name] = (gen, updated_dt)
    return result


def verify_session_cache_renewed(
    before_objects: list[dict[str, Any]],
    after_objects: list[dict[str, Any]],
    triggered_at: str,
) -> bool:
    """Confirm at least one GCS session-cache object advanced generation or updated >= triggered_at."""
    triggered = parse_rfc3339_utc(triggered_at)
    before_map = _extract_cache_objects(before_objects)
    after_map = _extract_cache_objects(after_objects)
    if not after_map:
        return False
    for name, (after_gen, after_updated) in after_map.items():
        if after_updated is None or after_updated < triggered:
            continue
        if name not in before_map:
            if after_gen:
                return True
            continue
        before_gen, before_updated = before_map[name]
        gen_changed = bool(after_gen) and after_gen != before_gen
        time_advanced = before_updated is None or after_updated > before_updated
        if gen_changed or time_advanced:
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    cmd = args[0] if args else "evaluate-logs"

    if cmd == "validate-job":
        raw_job = os.environ.get("JOB_JSON", "")
        try:
            job = json.loads(raw_job)
            validate_session_renew_scheduler_job(job)
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"failed:{exc}", file=sys.stderr)
            return 1
        print("ok")
        return 0

    if cmd == "verify-cache":
        triggered_at = os.environ.get("TRIGGERED_AT", "")
        try:
            before_objs = json.loads(os.environ.get("BEFORE_CACHE_JSON", "[]") or "[]")
            after_objs = json.loads(os.environ.get("AFTER_CACHE_JSON", "[]") or "[]")
            if not isinstance(before_objs, list) or not isinstance(after_objs, list):
                raise ValueError("invalid_cache_listing")
            renewed = verify_session_cache_renewed(before_objs, after_objs, triggered_at)
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"failed:{exc}", file=sys.stderr)
            return 1
        if not renewed:
            print("failed:session_cache_not_renewed", file=sys.stderr)
            return 1
        print("ok")
        return 0

    if cmd == "evaluate-logs":
        raw_logs = os.environ.get("LOGS_JSON", "[]") or "[]"
        triggered_at = os.environ.get("TRIGGERED_AT", "")
        try:
            entries = json.loads(raw_logs)
        except json.JSONDecodeError:
            print("failed:invalid_logs")
            return 1
        if not isinstance(entries, list) or not triggered_at:
            print("failed:invalid_logs")
            return 1
        try:
            outcome = evaluate_attempt_finished_logs(entries, triggered_at)
        except ValueError:
            print("failed:invalid_triggered_at")
            return 1
        print(outcome)
        return 1 if outcome.startswith("failed:") else 0

    print(f"failed:unknown_command:{cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
