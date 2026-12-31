# Portfolio SHADOW job

The job runs the shared portfolio book on a Firstrade account and sends no
orders. Settings, operation and access rights are described in the
[portfolio job of QuantPlatformKit](https://github.com/QuantStrategyLab/QuantPlatformKit/blob/main/docs/portfolio-job.md).
The kit pin must contain `portfolio_book.job`. This page has only what is
special here.

- Deploy with [Deploy portfolio SHADOW job](../.github/workflows/deploy-portfolio.yml)
  on `main`. The approval names the broker `firstrade`.
- `login` is the address of the stored session,
  `gs://<bucket>/<prefix>/sessions/<identity>/latest.json`. The
  [session renewal](#session-renewal) keeps it
  alive. The runtime identity needs read access to this one object. A session
  expires within hours, so a schedule must also call the renewal shortly before
  the first start of the day, for example at 10:00 New York time. The regular
  reads then keep it in use. The job never logs in. A blocked or expired session is an ordinary broker outage:
  the call ends without an order and the next one tries again.
- Example for `adapter`: `{"account": "<account number>", "max_pending_fee": "0.10", "orders_reach_days": 30}`.
  `max_pending_fee` is the largest charge expected for one fill.
  `orders_reach_days` states how many days back the order list is complete.
  The opening needs 30 days, and daily operation needs the previous session
  across weekends and holidays. Set it only to what the probe has shown.
- The library is unofficial and has no published schema. Balances, positions,
  history and quotes were checked with mode `probe` on 2026-12-29. Order rows
  are provisional until the account shows an order. The probe prints field
  names, codes and formats without values. Correct the table at the top of
  `portfolio_broker.py` when a name differs.
- Firstrade has no field for settled cash. The job takes the smaller of cash
  and buying power without margin, less the proceeds of sales that have not
  settled.
- Quotes carry a time of day without a date and no sign of a halt. The job
  takes the latest moment that is not in the future.
- The order list has no single executions. A fill is booked once its order is
  final, and its charge once the trade day is over.
- Past days are valued with the raw closes of the provider that also serves
  the signals.

## Session renewal

Run `python -m scripts.renew_session` once before the portfolio job and account
report. Disable task retries to avoid account lockout. Exit code 0 means the
job logged in, selected the account, read balances and saved the tokens.
A concurrent change to the session object causes a nonzero exit.

Set `GCP_PROJECT_ID` and supply `SESSION_RENEWAL_SETTINGS` as one JSON object.
Use the same `login` URI as the readers and the same Secret Manager IDs as
[the service](account-archive-history.md#session-renewal).

```json
{
  "login": "gs://<bucket>/<prefix>/sessions/<identity>/latest.json",
  "account": "<account-id>",
  "secrets": {
    "username": "<username-secret-id>",
    "password": "<password-secret-id>",
    "mfa_secret": "<seed-secret-id>"
  }
}
```

Omit `account` only for a single account. The seed is optional. Other supported
secret references are `pin`, `email`, `phone` and `mfa_code`. An unanswered
challenge ends the run. Grant the job identity `secretmanager.versions.access`
on the referenced secrets and `storage.objects.get`, `storage.objects.create`
and `storage.objects.delete` on the one session object. GCS requires delete
permission to replace an existing object.

## Daily account report

[Deploy account reports](../.github/workflows/deploy-account-report.yml) on
`main` installs one read-only job per entry of `PORTFOLIO_REPORTS`, runs it
and schedules it. The format is in the portfolio job page of the kit.

- `account` is the account number and `login` the stored session. Schedule the
  report after a renewal of that session, the job never logs in.
- `adapter` can be empty. The currency is then the dollar.
- A list of holdings or movements that Firstrade cut short is refused.
