# Daily digest and runtime reports

Routine results go into the daily digest. Failures, uncertain order outcomes
and authentication incidents can trigger immediate alerts. An accepted order
does not establish a fill. Missing evidence leaves counts unknown.

## Heartbeat

[Execution Report Heartbeat](../.github/workflows/execution-report-heartbeat.yml)
runs on dispatch. Unless `snapshot_only` is set, it checks archived execution
reports and projects digest candidates. The central service collects those
records for delivery. A candidate write alone cannot confirm Telegram delivery.

The [binding helper](../scripts/with_heartbeat_digest_binding.py) resolves
missing digest settings for an enabled single target from the revision
serving all traffic. It rejects conflicting identities and traffic changes.
Multiple targets use protected `DIGEST_TARGET_BINDINGS_JSON`.
Keep `QSL_NOTIFICATION_MARKER_GCS_URI` stable so delivery receipts and
incident reservations survive a change of candidate storage.

The separate `runtime_daily` job runs when `as_schedule` is true on the
first attempt on `main`. It uses the New York business date.
[The publisher](../scripts/publish_runtime_daily.py) sends at most one
request to `/api/runtime-daily/sync`. A readable archive with no matching
runs returns `no_attributable_runs` without a request. A failed read with
no matching runs fails the job. A partial projection includes read errors.

## Publication before the central read

The container also includes a single-target publisher. Check its interface
offline with `uv run --no-sync python -m scripts.publish_digest_before_read --help`.

[The publisher](../scripts/publish_digest_before_read.py) requires
`DIGEST_PUBLISH_ENABLED=true`, `RUNTIME_TARGET_ENABLED=true` and
`QSL_ROUTINE_NOTIFICATION_MODE=daily_digest`. It reads archived reports
from `EXECUTION_REPORT_GCS_URI` and verifies the candidate written under
`DIGEST_CANDIDATES_GCS_URI` against the target and business day.

It starts between 06:00 inclusive and 06:40 exclusive in Asia/Shanghai
and checks the previous day's candidate before 06:55. It neither contacts
the broker nor sends Telegram messages.
