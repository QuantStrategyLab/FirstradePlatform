"""Contract tests for the read-only Firstrade session-renew workflow."""

from __future__ import annotations

from pathlib import Path
import yaml

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ft-readonly-session-renew.yml"


def test_readonly_session_renew_workflow_is_strictly_bounded() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)

    assert data["permissions"] == {"contents": "read"}
    renew = data["jobs"]["renew"]
    assert renew["if"] == "github.ref == 'refs/heads/main'"
    assert renew["permissions"] == {"contents": "read", "id-token": "write"}
    assert "environment" not in renew

    # Hardcodes only /session-renew and never exposes arbitrary paths or /run.
    assert "/session-renew" in raw
    assert "allow_live_execution" not in raw
    assert "/dry-run" not in raw
    assert '"/run"' not in raw
