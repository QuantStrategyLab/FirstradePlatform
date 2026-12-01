from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"

GCP_SECRETS = (
    "GCP_PROJECT_ID",
    "GCP_WORKLOAD_IDENTITY_SERVICE_ACCOUNT",
    "GCP_SCHEDULER_SERVICE_ACCOUNT",
    "GCP_RUNTIME_SERVICE_ACCOUNT",
)

PROJECT_AND_WORKLOAD_IDENTITY = {
    "GCP_PROJECT_ID",
    "GCP_WORKLOAD_IDENTITY_SERVICE_ACCOUNT",
}

# Expected preflight coverage per job, not merely per workflow: a job must check
# exactly the four migrated secrets it actually uses.
TOUCHED_WORKFLOW_JOBS = {
    "diagnose-cached-stage-failure.yml": {
        "diagnose": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "execution-report-heartbeat.yml": {
        "account_facts": PROJECT_AND_WORKLOAD_IDENTITY,
        "heartbeat": PROJECT_AND_WORKLOAD_IDENTITY,
        "runtime_daily": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "ft-adopt-facts-revision.yml": {
        "adopt": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "ft-afs-align-broker-account.yml": {
        "align": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "ft-afs-auth-debug.yml": {
        "debug": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "ft-afs-grant-deploy-secret-access.yml": {
        "grant": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "ft-session-check-marker-reset.yml": {
        "marker": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "ft-session-renew-verify.yml": {
        "verify": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "invoke-cloud-run.yml": {
        "invoke": {
            "GCP_PROJECT_ID",
            "GCP_WORKLOAD_IDENTITY_SERVICE_ACCOUNT",
            "GCP_SCHEDULER_SERVICE_ACCOUNT",
        },
    },
    "notify-route-check.yml": {
        "route-check": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "paper-notification-preview.yml": {
        "preview": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "publish-runtime-daily-once.yml": {
        "publish": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "runtime-target-lifecycle.yml": {
        "lifecycle": PROJECT_AND_WORKLOAD_IDENTITY,
        "account_data_readiness": PROJECT_AND_WORKLOAD_IDENTITY,
    },
    "sync-cloud-run-env.yml": {
        "sync-account-facts-configuration": PROJECT_AND_WORKLOAD_IDENTITY,
        "stage-cached-balance-diagnostic": PROJECT_AND_WORKLOAD_IDENTITY,
        "deploy-cloud-run": set(GCP_SECRETS),
        "release-cached-currency": PROJECT_AND_WORKLOAD_IDENTITY,
    },
}

JOB_START = re.compile(r"(?m)^  ([A-Za-z0-9_-]+):\s*$")
PREFLIGHT_START = re.compile(r"(?m)^      - name: Preflight required secrets$")
PREFLIGHT_SECRET = re.compile(r'test -n "\$\{([A-Z0-9_]+):-\}"')
WRITE_STEP = re.compile(
    r"(?:"
    r"\bdocker push\b"
    r"|\bgcloud run deploy\b"
    r"|\bgcloud run services update(?:-traffic)?\b"
    r"|\bgcloud run services (?:add|set|remove)-iam-policy-binding\b"
    r"|\bgcloud scheduler jobs (?:create|update|run|resume|pause|delete)\b"
    r"|\bgcloud secrets (?:add|remove)-iam-policy-binding\b"
    r"|\bgcloud artifacts docker images delete\b"
    r"|\bgcloud storage (?:cp|mv|rm)\b"
    r"|scripts/reconcile_cloud_runtime\.py (?:traffic|scheduler-cleanup)"
    r"|scripts/release_cached_currency\.py"
    r"|scripts/publish_runtime_daily\.py"
    r"|scripts/sync_cached_account_facts\.py"
    r"|scripts/send_paper_notification_preview\.py"
    r"|actions/upload-artifact@"
    r")"
)


def _jobs(workflow: str) -> dict[str, str]:
    jobs_section = workflow.split("\njobs:\n", 1)[1]
    starts = list(JOB_START.finditer(jobs_section))
    assert starts, "workflow declares no jobs"
    jobs: dict[str, str] = {}
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(jobs_section)
        jobs[start.group(1)] = jobs_section[start.start() : end]
    return jobs


def _preflight_positions(job: str) -> list[int]:
    return [match.start() for match in PREFLIGHT_START.finditer(job)]


def _preflight_names(job: str) -> set[str]:
    names: set[str] = set()
    for position in _preflight_positions(job):
        step = job[position:]
        next_step = re.search(r"\n      - ", step)
        names.update(PREFLIGHT_SECRET.findall(step[: next_step.start()] if next_step else step))
    return names


def _preflight_script(job: str) -> str:
    step = job[_preflight_positions(job)[0] :]
    match = re.search(r"(?m)^        run: \|\n((?:          .*\n|\n)+)", step)
    assert match is not None
    return "\n".join(
        line[10:] if line.startswith("          ") else line
        for line in match.group(1).splitlines()
    )


def _without_preflight(job: str) -> str:
    for position in sorted(_preflight_positions(job), reverse=True):
        rest = job[position:]
        next_step = re.search(r"\n      - ", rest)
        end = position + next_step.start() if next_step else len(job)
        job = job[:position] + job[end:]
    return job


@pytest.mark.parametrize("workflow_name, expected_jobs", sorted(TOUCHED_WORKFLOW_JOBS.items()))
def test_touched_workflow_preflights_secrets_before_writes(workflow_name, expected_jobs):
    workflow = (WORKFLOW_DIR / workflow_name).read_text(encoding="utf-8")
    jobs = _jobs(workflow)

    assert set(jobs) == set(expected_jobs), (
        f"{workflow_name}: expected jobs {sorted(expected_jobs)}, found {sorted(jobs)}"
    )

    for job_name, job in jobs.items():
        expected = set(expected_jobs[job_name])
        positions = _preflight_positions(job)
        names = _preflight_names(job)
        first_write = WRITE_STEP.search(job)

        assert positions, f"{workflow_name}:{job_name} is missing a preflight"
        assert names == expected, (
            f"{workflow_name}:{job_name} preflight checks {sorted(names)}, "
            f"expected {sorted(expected)}"
        )
        directly_used = {secret for secret in GCP_SECRETS if secret in _without_preflight(job)}
        assert directly_used <= expected, (
            f"{workflow_name}:{job_name} uses secrets without a preflight check: "
            f"{sorted(directly_used - expected)}"
        )
        if first_write is not None:
            assert min(positions) < first_write.start(), (
                f"{workflow_name}:{job_name} preflight must precede its first write step"
            )


def test_sync_deploy_preflight_covers_all_four_secrets():
    workflow = (WORKFLOW_DIR / "sync-cloud-run-env.yml").read_text(encoding="utf-8")
    deploy = _jobs(workflow)["deploy-cloud-run"]

    assert _preflight_names(deploy) == set(GCP_SECRETS)
    first_write = WRITE_STEP.search(deploy)
    assert first_write is not None
    assert min(_preflight_positions(deploy)) < first_write.start()


def test_invoke_workflow_call_declares_required_secrets():
    workflow = (WORKFLOW_DIR / "invoke-cloud-run.yml").read_text(encoding="utf-8")
    workflow_call = workflow.split("  workflow_call:\n", 1)[1].split("\npermissions:", 1)[0]
    secrets_block = workflow_call.split("    secrets:\n", 1)[1]
    declared = dict(re.findall(r"(?m)^      ([A-Z0-9_]+):\n        required: (true|false)$", secrets_block))

    assert declared == {
        "GCP_PROJECT_ID": "true",
        "GCP_SCHEDULER_SERVICE_ACCOUNT": "true",
        "GCP_WORKLOAD_IDENTITY_SERVICE_ACCOUNT": "true",
    }
    # These two keep their pre-existing sourcing and must not become a new
    # required caller contract.
    assert "CLOUD_RUN_SERVICE" not in declared
    assert "GCP_WORKLOAD_IDENTITY_PROVIDER" not in declared
    assert "CLOUD_RUN_SERVICE: ${{ secrets.CLOUD_RUN_SERVICE }}" in workflow
    assert "workload_identity_provider: ${{ secrets.GCP_WORKLOAD_IDENTITY_PROVIDER }}" in workflow


def test_adopt_facts_preflights_project_before_traffic_switch():
    workflow = (WORKFLOW_DIR / "ft-adopt-facts-revision.yml").read_text(encoding="utf-8")
    job = _jobs(workflow)["adopt"]

    assert "GCP_PROJECT_ID" in _preflight_names(job)
    traffic_switch = job.index('gcloud run services update-traffic "${CLOUD_RUN_SERVICE}"')
    assert min(_preflight_positions(job)) < traffic_switch


def test_deploy_preflight_fails_closed_for_each_secret_it_uses():
    workflow = (WORKFLOW_DIR / "sync-cloud-run-env.yml").read_text(encoding="utf-8")
    script = _preflight_script(_jobs(workflow)["deploy-cloud-run"])
    base_env = {**os.environ, **{name: "synthetic-value" for name in GCP_SECRETS}}

    passed = subprocess.run(
        ["bash", "-c", script], env=base_env, capture_output=True, text=True, check=False
    )
    assert passed.returncode == 0

    for name in GCP_SECRETS:
        failed = subprocess.run(
            ["bash", "-c", script],
            env={**base_env, name: ""},
            capture_output=True,
            text=True,
            check=False,
        )
        assert failed.returncode != 0, f"preflight accepted an empty {name}"
        assert f"missing secret {name}" in failed.stdout
