"""Contract and unit tests for the read-only Firstrade session-renew workflow."""

from __future__ import annotations

import re
from pathlib import Path

from scripts.verify_probe_renewal_log import evaluate_attempt_finished_logs, parse_rfc3339_utc

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ft-readonly-session-renew.yml"


def test_readonly_session_renew_workflow_is_strictly_bounded() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert "if: github.ref == 'refs/heads/main'" in raw
    assert "contents: read" in raw
    assert "id-token: write" in raw
    assert not re.search(r"^\s+environment:", raw, flags=re.MULTILINE)

    # Dispatches only the pre-provisioned read-only probe scheduler job without mutating
    # Cloud Run or Cloud Scheduler resources, and uses quoted @type filter + tested helper.
    assert 'job_name="${CLOUD_RUN_SERVICE}-probe-scheduler"' in raw
    assert 'jsonPayload.\\"@type\\"' in raw
    assert "scripts/verify_probe_renewal_log.py" in raw
    assert "gcloud run services describe" not in raw
    assert "gcloud scheduler jobs create" not in raw
    assert "gcloud scheduler jobs update" not in raw
    assert "allow_live_execution" not in raw
    assert "/dry-run" not in raw
    assert '"/run"' not in raw


def test_parse_rfc3339_utc_handles_nanoseconds() -> None:
    dt = parse_rfc3339_utc("2026-12-03T16:10:00.123456789Z")
    assert dt.year == 2026 and dt.microsecond == 123456


def test_evaluate_attempt_finished_logs_outcomes() -> None:
    triggered = "2026-12-03T16:10:00.000000Z"

    # Older entries are ignored -> pending
    assert evaluate_attempt_finished_logs(
        [{"timestamp": "2026-12-03T16:09:59.999999999Z", "jsonPayload": {"status": "OK"}}],
        triggered,
    ) == "pending"
    assert evaluate_attempt_finished_logs([], triggered) == "pending"

    # Success codes: "OK", 0, 200, "200"
    for ok_status in ("OK", 0, 200, "200"):
        assert evaluate_attempt_finished_logs(
            [{"timestamp": "2026-12-03T16:10:05.123456789Z", "jsonPayload": {"status": ok_status}}],
            triggered,
        ) == "ok"

    # Failure codes
    assert evaluate_attempt_finished_logs(
        [{"timestamp": "2026-12-03T16:10:05Z", "jsonPayload": {"status": 503}}],
        triggered,
    ) == "failed:503"
    assert evaluate_attempt_finished_logs(
        [{"timestamp": "2026-12-03T16:10:05Z", "jsonPayload": {"status": "UNAVAILABLE"}}],
        triggered,
    ) == "failed:UNAVAILABLE"

    # Newest timestamp wins when multiple entries exist
    assert evaluate_attempt_finished_logs(
        [
            {"timestamp": "2026-12-03T16:10:05Z", "jsonPayload": {"status": 200}},
            {"timestamp": "2026-12-03T16:10:15Z", "jsonPayload": {"status": 503}},
        ],
        triggered,
    ) == "failed:503"
