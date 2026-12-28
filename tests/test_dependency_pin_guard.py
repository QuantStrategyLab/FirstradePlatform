from __future__ import annotations

import textwrap
from pathlib import Path


CI_WORKFLOW = Path(".github/workflows/ci.yml")


def test_dependency_pin_guard_is_blocking_in_ci() -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    step_start = workflow.index("name: Check QPK pin consistency")
    next_step = workflow.find("\n      - name:", step_start + 1)
    step = workflow[step_start : next_step if next_step != -1 else len(workflow)]

    assert "external/QuantPlatformKit/scripts/check_qpk_pin_consistency.py" in step
    assert 'steps.locked-shared-refs.outputs.quant_platform_kit' in step
    assert '--pin-file "$RUNNER_TEMP/firstrade-qpk-pin"' in step
    assert "continue-on-error" not in step


def test_ci_shared_checkouts_use_locked_refs() -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "name: Read locked shared dependency refs" in workflow
    for name, directory in (
        ("quant_platform_kit", "QuantPlatformKit"),
        ("us_equity_strategies", "UsEquityStrategies"),
    ):
        assert f"ref: ${{{{ steps.locked-shared-refs.outputs.{name} }}}}" in workflow
        assert f'git -C external/{directory} rev-parse HEAD' in workflow
    assert "git ls-remote" not in workflow
    assert "uv pip install --no-deps -e" not in workflow
    assert "uv sync --frozen --extra test" in workflow
    assert "uv pip check" in workflow
    assert "uv lock --check" in workflow


def test_ci_installed_shared_identity_matches_lock(monkeypatch) -> None:
    import importlib.metadata
    import json
    import tomllib

    import pytest

    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    smoke = workflow.split("name: Smoke import pinned shared packages", 1)[1]
    code = textwrap.dedent(smoke.split("<<'PY'\n", 1)[1].split("\n          PY", 1)[0])
    refs = {
        package["name"]: package["source"]["git"].rsplit("#", 1)[1]
        for package in tomllib.loads(Path("uv.lock").read_text())["package"]
        if package["name"] in {"quant-platform-kit", "us-equity-strategies"}
    }
    identities = {name: {"vcs_info": {"commit_id": ref}} for name, ref in refs.items()}

    class Distribution:
        def __init__(self, name):
            self.name = name

        def read_text(self, filename):
            assert filename == "direct_url.json"
            return json.dumps(identities[self.name])

    monkeypatch.setattr(importlib.metadata, "distribution", Distribution)
    exec(code, {})
    for name in refs:
        for invalid in ({"vcs_info": {"commit_id": "0" * 40}}, {"dir_info": {"editable": True}}):
            with monkeypatch.context() as context:
                context.setitem(identities, name, invalid)
                with pytest.raises(AssertionError):
                    exec(code, {})
