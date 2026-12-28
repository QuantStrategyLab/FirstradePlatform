# Account facts and saved snapshots

## Cached reads

`POST /account-facts-sync` returns 404 unless
`FIRSTRADE_ACCOUNT_FACTS_SYNC_ENABLED=true`. It uses a cached read-only
session. It cannot log in, renew a stale session or place orders.

Keep Cloud Run behind IAM. The handler accepts the dedicated bearer token
or a Scheduler request with an OIDC bearer token validated by Cloud Run.
The outbound request uses `FIRSTRADE_ACCOUNT_FACTS_SYNC_TOKEN` and the
approved console URL ending in `/api/account-facts/sync`. Configure
`FIRSTRADE_ACCOUNT_FACTS_SYNC_URL` against `QSL_CONSOLE_BASE_URL` or the
approved origin from `EXECUTION_EVIDENCE_SYNC_URL`.

The runtime requires one Firstrade account selector and a matching scope.
Protected settings bind the observation to `FIRSTRADE_ACCOUNT_FACTS_TARGET_ID`,
`FIRSTRADE_ACCOUNT_FACTS_SOURCE_BINDING_ID`, `FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_KEY`
and `FIRSTRADE_ACCOUNT_FACTS_ACCOUNT_SCOPE`. When a selector is a deployment
label and the broker returns a single different account, the handler can
use that account for read-only facts. This grants no trading permission.

- The snapshot carries provider equity and exact cash when available.
  `FIRSTRADE_ACCOUNT_FACTS_BALANCE_CURRENCY` supplies a missing balance currency.
- `FIRSTRADE_ACCOUNT_FACTS_POSITION_CURRENCY` enables position collection
  and supplies the currency when a position lacks one.
- If the client supports history reads, the handler also tries to report
  external cash flows. A flow failure does not invalidate a stored snapshot.

## Storage and confirmation

With `FIRSTRADE_PERSIST_ACCOUNT_SNAPSHOT=true`, the service writes the
observation to the latest and historical funds objects before publishing
to the console. The two writes are separate. An archive error returns 503
with `funds_archive_unavailable` and skips publication. A later publication
failure can leave a valid archive. Inspect both outcomes before any retry.

The [heartbeat workflow](../.github/workflows/execution-report-heartbeat.yml)
uses `snapshot_only` to run the existing Scheduler job once. The
[caller](../scripts/sync_cached_account_facts.py) checks its target, method,
OIDC audience and retry settings. It requires Scheduler completion and a
matching HTTP 200 from Cloud Run.

## Session renewal

`POST /session-renew` requires `FIRSTRADE_RUN_SESSION_CHECK_ON_HTTP`,
`FIRSTRADE_REUSE_SESSION` and `FIRSTRADE_PERSIST_SESSION_CACHE` set to
`true`. It logs in with trading disabled, selects the account, reads
balances and saves the verified cache. It leaves the monthly check marker
alone. An empty balance response sets `balances_read=false`.

The [read-only renewal workflow](../.github/workflows/ft-readonly-session-renew.yml)
checks the Scheduler target and OIDC configuration before dispatch. It
requires a successful completion event and evidence of a cache update
since dispatch. Confirm the next snapshot separately.
