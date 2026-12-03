"""Contract tests for the read-only Firstrade session-renew workflow."""

from __future__ import annotations

import re
from pathlib import Path

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ft-readonly-session-renew.yml"


def test_readonly_session_renew_workflow_is_strictly_bounded() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")

    assert "if: github.ref == 'refs/heads/main'" in raw
    assert "contents: read" in raw
    assert "id-token: write" in raw
    assert not re.search(r"^\s+environment:", raw, flags=re.MULTILINE)

    # Dispatches only the pre-provisioned read-only probe scheduler job without mutating
    # Cloud Run or Cloud Scheduler resources, and verifies AttemptFinished status == OK.
    assert 'job_name="${CLOUD_RUN_SERVICE}-probe-scheduler"' in raw
    assert "gcloud run services describe" not in raw
    assert "gcloud scheduler jobs create" not in raw
    assert "gcloud scheduler jobs update" not in raw
    assert "AttemptFinished" in raw
    assert "datetime.fromisoformat" in raw
    assert "allow_live_execution" not in raw
    assert "/dry-run" not in raw
    assert '"/run"' not in raw
