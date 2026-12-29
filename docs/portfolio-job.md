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
  [session renewal](account-archive-history.md#session-renewal) keeps it
  alive. The runtime identity needs read access to this one object. The job
  never logs in. A blocked or expired session is an ordinary broker outage:
  the call ends without an order and the next one tries again.
- Example for `adapter`: `{"account": "<account number>", "max_pending_fee": "0.10", "orders_reach_days": 30}`.
  `max_pending_fee` is the largest charge expected for one fill.
  `orders_reach_days` states how many days back the order list is complete.
  The opening needs 30 days, and daily operation needs the previous session
  across weekends and holidays. Set it only to what the probe has shown.
- The library is unofficial and has no published schema. Run mode `probe`
  first. It prints the field names of the answers without values. Correct the
  table at the top of `portfolio_broker.py` when a name differs.
- The order list has no single executions. A fill is booked once its order is
  final, and its charge once the trade day is over.
- Past days are valued with the raw closes of the provider that also serves
  the signals.
