# Statement reconciliation

[The reconciliation helpers](../src/firstrade_platform/application/statement_reconciliation.py)
work offline. They explain fees on a sale and compare the valuations from
two broker responses.

## Broker-assisted sales

`decompose_sell_fees` handles sales marked `BROKER/DEALER ORDER`. It uses
the CSV trade date to select rates. A conflicting execution date, settlement
on or before the trade date, or missing rate makes the row `unsupported`.

Expected proceeds equal absolute quantity times price, less the broker fee
and the regulatory fee. The latter combines the SEC charge and capped FINRA
fee before rounding up to cents. The default schedule accepts a residual of
at most one cent as `explained`.

The [fee schedule](../src/firstrade_platform/application/firstrade_fee_schedule.py)
sets `verified_through` to `2026-12-01`. Later trades are `unsupported`.
The [monthly check](../.github/workflows/fee-schedule-check.yml) compares
published rates with the schedule. A match can open a pull request to extend
the date. Differences and failed checks require review. The workflow never
changes rates or merges the request.

## Valuation differences

`valuation_basis_difference` subtracts the balance's `long_stock_value`
from the sum of position market values. A small gap can reflect different
quote prices. The default tolerance is 0.1% of the larger valuation, with
a floor of $0.10 and a cap of $25.

A larger gap, conflicting quantities or an empty position list against a
nonzero balance is `unexplained`. Quantity comparison requires both
`position_quantities` and `expected_quantities`. Otherwise `quantity_check`
is `not_performed`.
