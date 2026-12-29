from pathlib import Path


def test_natural_daily_source_uses_only_masked_target_secret():
    root = Path(__file__).resolve().parents[1]
    scheduled = (root / ".github/workflows/execution-report-heartbeat.yml").read_text().split("  runtime_daily:\n", 1)[1]
    assert "RUNTIME_TARGET_JSON: ${{ secrets.RUNTIME_TARGET_JSON }}" in scheduled
    assert "vars.RUNTIME_TARGET_JSON" not in scheduled
    assert "FIRSTRADE_ACCOUNT_FACTS_SYNC_URL: ${{ vars.FIRSTRADE_ACCOUNT_FACTS_SYNC_URL }}" in scheduled
    assert "QSL_CONSOLE_BASE_URL: ${{ vars.QSL_CONSOLE_BASE_URL }}" in scheduled
    assert "inputs.as_schedule && github.ref == 'refs/heads/main'" in scheduled
    assert "github.run_attempt == 1" in scheduled
    assert "scripts.publish_runtime_daily" in scheduled
    assert "RUNTIME_DAILY_BUSINESS_DATE" in scheduled
