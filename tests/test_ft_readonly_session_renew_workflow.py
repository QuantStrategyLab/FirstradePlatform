"""Contract and unit tests for the read-only Firstrade /session-renew workflow."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from scripts.verify_probe_renewal_log import (
    evaluate_attempt_finished_logs,
    parse_rfc3339_utc,
    validate_session_renew_scheduler_job,
    verify_session_cache_renewed,
)

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ft-readonly-session-renew.yml"


def test_readonly_session_renew_workflow_is_strictly_bounded() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert "if: github.ref == 'refs/heads/main'" in raw
    assert "contents: read" in raw
    assert "id-token: write" in raw
    assert not re.search(r"^\s+environment:", raw, flags=re.MULTILINE)

    # Dispatches only the dedicated /session-renew scheduler job after describing & validating it,
    # and verifies GCS session-cache generation/timestamp advancement without mutating resources.
    assert 'job_name="${CLOUD_RUN_SERVICE}-session-renew-scheduler"' in raw
    assert "gcloud scheduler jobs describe" in raw
    assert "validate-job" in raw
    assert "evaluate-logs" in raw
    assert "verify-cache" in raw
    assert "gcloud storage objects list" in raw
    assert 'jsonPayload.\\"@type\\"' in raw
    assert "scripts/verify_probe_renewal_log.py" in raw
    assert "gcloud run services describe" not in raw
    assert "gcloud scheduler jobs create" not in raw
    assert "gcloud scheduler jobs update" not in raw
    assert "allow_live_execution" not in raw
    assert "/dry-run" not in raw
    assert '"/run"' not in raw


def test_validate_session_renew_scheduler_job_enforces_endpoint_and_oidc() -> None:
    valid_job = {
        "name": "projects/example/locations/us-central1/jobs/ft-session-renew-scheduler",
        "state": "ENABLED",
        "httpTarget": {
            "uri": "https://ft-service.example.run.app/session-renew",
            "httpMethod": "POST",
            "oidcToken": {"serviceAccountEmail": "invoker@example.iam.gserviceaccount.com"},
        },
    }
    validate_session_renew_scheduler_job(valid_job)

    # Rejects /run or /probe or non-HTTPS or missing OIDC or paused job.
    for bad_uri in (
        "https://ft-service.example.run.app/run",
        "https://ft-service.example.run.app/probe",
        "http://ft-service.example.run.app/session-renew",
        "https://ft-service.example.run.app/session-renew?foo=bar",
    ):
        bad_job = {**valid_job, "httpTarget": {**valid_job["httpTarget"], "uri": bad_uri}}
        with pytest.raises(ValueError, match="scheduler_uri_mismatch"):
            validate_session_renew_scheduler_job(bad_job)

    with pytest.raises(ValueError, match="scheduler_oidc_missing"):
        validate_session_renew_scheduler_job(
            {**valid_job, "httpTarget": {"uri": valid_job["httpTarget"]["uri"], "httpMethod": "POST"}}
        )

    with pytest.raises(ValueError, match="scheduler_job_not_enabled"):
        validate_session_renew_scheduler_job({**valid_job, "state": "PAUSED"})


def test_parse_rfc3339_utc_handles_nanoseconds() -> None:
    dt = parse_rfc3339_utc("2026-12-03T16:10:00.123456789Z")
    assert dt.year == 2026 and dt.microsecond == 123456


def test_evaluate_attempt_finished_logs_outcomes_and_url_correlation() -> None:
    triggered = "2026-12-03T16:10:00.000000Z"

    # Older entries are ignored -> pending
    assert evaluate_attempt_finished_logs(
        [{"timestamp": "2026-12-03T16:09:59.999999999Z", "jsonPayload": {"status": "OK"}}],
        triggered,
    ) == "pending"
    assert evaluate_attempt_finished_logs([], triggered) == "pending"

    # Proto3 omits default status=OK (or serializes null / "" / {} / {"code": 0}) on terminal
    # AttemptFinished using the exact @type filtered by ft-readonly-session-renew.yml.
    attempt_finished_type = "type.googleapis.com/google.cloud.scheduler.logging.AttemptFinished"
    attempt_started_type = "type.googleapis.com/google.cloud.scheduler.logging.AttemptStarted"
    assert attempt_finished_type in WORKFLOW_PATH.read_text(encoding="utf-8")
    for omitted_payload in (
        {
            "@type": attempt_finished_type,
            "jobName": "projects/example/locations/us-central1/jobs/ft-session-renew-scheduler",
            "targetType": "HTTP",
            "url": "https://ft-service.example.run.app/session-renew",
        },
        {"@type": attempt_finished_type, "status": None, "url": "https://ft-service.example.run.app/session-renew"},
        {"@type": attempt_finished_type, "status": "", "url": "https://ft-service.example.run.app/session-renew"},
        {"@type": attempt_finished_type, "status": {}, "url": "https://ft-service.example.run.app/session-renew"},
        {"@type": attempt_finished_type, "status": {"code": 0}, "url": "https://ft-service.example.run.app/session-renew"},
    ):
        assert evaluate_attempt_finished_logs(
            [{"timestamp": "2026-12-03T16:10:05.123456789Z", "jsonPayload": omitted_payload}],
            triggered,
        ) == "ok"

    # Non-zero google.rpc.Status dict fails closed
    assert evaluate_attempt_finished_logs(
        [
            {
                "timestamp": "2026-12-03T16:10:05Z",
                "jsonPayload": {
                    "@type": attempt_finished_type,
                    "status": {"code": 13},
                    "url": "https://ft-service.example.run.app/session-renew",
                },
            }
        ],
        triggered,
    ) == "failed:13"

    # Unrelated status-less entries without @type (even without matching URL) are ignored -> pending
    assert evaluate_attempt_finished_logs(
        [
            {
                "timestamp": "2026-12-03T16:10:05.123456789Z",
                "jsonPayload": {"url": "https://unrelated.example.invalid/other"},
            }
        ],
        triggered,
    ) == "pending"

    # Missing @type with omitted status fails closed to pending (never trusts absence of evidence)
    assert evaluate_attempt_finished_logs(
        [
            {
                "timestamp": "2026-12-03T16:10:05.123456789Z",
                "jsonPayload": {"url": "https://ft-service.example.run.app/session-renew"},
            }
        ],
        triggered,
    ) == "pending"

    # Newer non-terminal AttemptStarted entry must be skipped and cannot mask an earlier failed AttemptFinished
    assert evaluate_attempt_finished_logs(
        [
            {
                "timestamp": "2026-12-03T16:10:05Z",
                "jsonPayload": {
                    "@type": attempt_finished_type,
                    "status": 13,
                    "url": "https://ft-service.example.run.app/session-renew",
                },
            },
            {
                "timestamp": "2026-12-03T16:10:15Z",
                "jsonPayload": {
                    "@type": attempt_started_type,
                    "url": "https://ft-service.example.run.app/session-renew",
                },
            },
        ],
        triggered,
    ) == "failed:13"

    # AttemptFinished with omitted status but mismatched URL still fails closed
    assert evaluate_attempt_finished_logs(
        [
            {
                "timestamp": "2026-12-03T16:10:05Z",
                "jsonPayload": {
                    "@type": attempt_finished_type,
                    "url": "https://ft-service.example.run.app/run",
                },
            }
        ],
        triggered,
    ) == "failed:unexpected_target_url"

    # Success codes with matching /session-renew URL
    for ok_status in ("OK", 0, 200, "200"):
        assert evaluate_attempt_finished_logs(
            [
                {
                    "timestamp": "2026-12-03T16:10:05.123456789Z",
                    "jsonPayload": {
                        "status": ok_status,
                        "url": "https://ft-service.example.run.app/session-renew",
                    },
                }
            ],
            triggered,
        ) == "ok"

    # Mismatched target URL fails closed even on HTTP 200
    assert evaluate_attempt_finished_logs(
        [
            {
                "timestamp": "2026-12-03T16:10:05Z",
                "jsonPayload": {
                    "status": 200,
                    "url": "https://ft-service.example.run.app/run",
                },
            }
        ],
        triggered,
    ) == "failed:unexpected_target_url"

    # Failure codes and newest timestamp precedence (missing url fails closed)
    assert evaluate_attempt_finished_logs(
        [{"timestamp": "2026-12-03T16:10:05Z", "jsonPayload": {"status": 200}}],
        triggered,
    ) == "failed:unexpected_target_url"
    assert evaluate_attempt_finished_logs(
        [
            {
                "timestamp": "2026-12-03T16:10:05Z",
                "jsonPayload": {"status": 200, "url": "https://ft-service.example.run.app/session-renew"},
            },
            {
                "timestamp": "2026-12-03T16:10:15Z",
                "jsonPayload": {"status": 503, "url": "https://ft-service.example.run.app/session-renew"},
            },
        ],
        triggered,
    ) == "failed:503"


def test_verify_session_cache_renewed_requires_real_generation_or_time_advance() -> None:
    triggered = "2026-12-03T16:10:00.000000Z"
    before = [
        {
            "name": "firstrade-platform/sessions/default.json",
            "generation": "1001",
            "updated": "2026-12-03T10:00:00Z",
        }
    ]

    # Unchanged object or generation change with stale updated timestamp fails closed
    assert verify_session_cache_renewed(before, before, triggered) is False
    assert verify_session_cache_renewed(before, [], triggered) is False
    stale_gen = [
        {
            "name": "firstrade-platform/sessions/default.json",
            "generation": "1002",
            "updated": "2026-12-03T16:09:59Z",
        }
    ]
    assert verify_session_cache_renewed(before, stale_gen, triggered) is False

    # Generation changed -> renewed
    after_gen = [
        {
            "name": "firstrade-platform/sessions/default.json",
            "generation": "1002",
            "updated": "2026-12-03T16:10:12Z",
        }
    ]
    assert verify_session_cache_renewed(before, after_gen, triggered) is True

    # Newly created session cache object after triggered_at -> renewed
    assert verify_session_cache_renewed([], after_gen, triggered) is True
