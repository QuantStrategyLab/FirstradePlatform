# Isolated paper command verification

`POST /paper-command-consumer` verifies delayed paper commands on demand.
It runs separately from `/run` and `/dry-run`. It reads broker data and
records results without submitting orders.

## Required settings

- `FIRSTRADE_PAPER_EXECUTION_COMMAND_CONSUMER_ENABLED=true`
- `RUNTIME_TARGET_ENABLED=false`
- `FIRSTRADE_DRY_RUN_ONLY=true`
- A `RUNTIME_TARGET_JSON` object with `execution_mode` set to `paper`
- `FIRSTRADE_CASH_ONLY_EXECUTION=true`
- An explicit `FIRSTRADE_ACCOUNT`
- `FIRSTRADE_EXECUTION_COMMAND_CLOUD_URI` or `FIRSTRADE_EXECUTION_COMMAND_DIR`

## Verification

QuantPlatformKit checks the release and binds the command to the platform,
account scope and strategy profile. The adapter then reads the account
with live trading disabled. It compares the command's targets with the
managed symbols, all positions, cash and quotes.

Unmanaged holdings, shorts, invalid prices and inconsistent portfolio
values can block reconciliation. A successful verification confers no
authority to trade. Keep the consumer disabled outside manual checks.
