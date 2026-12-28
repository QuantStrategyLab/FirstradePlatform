# FirstradePlatform

FirstradePlatform is the Firstrade adapter for QuantStrategyLab's portfolio.
It uses an unofficial, reverse-engineered client. Trading involves risk.
This software is not investment advice.

## Role in the portfolio

Software manages one portfolio with three parts.

- **Core** follows frozen monthly fund allocation rules called V2 in code.
- **Intraday** takes a long or short Nasdaq 100 position through leveraged ETFs
  and closes it each evening. It has a small, fixed allocation.
- **Trend** holds one trend-following fund at a small, fixed allocation.

Each part can be off, in shadow (records only), in paper (a broker practice
account), or live. Deterministic checks control execution. AI review is advisory.

QuantPlatformKit supplies shared runtime code. UsEquityStrategies supplies the
strategies. UsEquitySnapshotPipelines supplies research artifacts and shadow
records. QuantRuntimeSettings manages settings and the web console. Cloud
Scheduler runs trading schedules. Operators follow results in the console
and Telegram.

The older Firstrade strategy services have their strategy schedules paused.
They still report daily balances and positions and supply records for the
daily digest. Deployment and settings sync use
[Deploy Cloud Run](.github/workflows/sync-cloud-run-env.yml).

## Quick start

Use Python 3.12 and uv. From the repository root, install the locked
dependencies and run the offline checks.

```bash
uv sync --frozen --extra test
uv run --no-sync ruff check --exclude external .
PYTHONPATH=src uv run --no-sync lint-imports
uv run --no-sync python -m pytest -q
```

Start the HTTP service locally without broker credentials.

```bash
uv run --no-sync python -m gunicorn --bind 127.0.0.1:8080 firstrade_platform.main:app
```

In a second terminal, run `curl -fsS http://127.0.0.1:8080/` to see the service
flags. Use `GET /health` for health and `GET /profiles` for profile metadata.
The test suite mocks the broker. A configured `POST /dry-run` can access
broker data and write reports.

## Configuration and safety

[.env.example](.env.example) lists runtime settings. Keep credentials, account
selectors, session caches and reports in protected storage. Keep Cloud Run
private and require IAM authentication.

- Keep `FIRSTRADE_DRY_RUN_ONLY=true` and `FIRSTRADE_ENABLE_LIVE_TRADING=false`
  for local work. Never use `POST /run` as a health check.
- A successful login or a profile listing cannot establish account identity
  or permission to trade. Never bypass target checks, trading hours, cash
  and order limits, pause controls or the central halt.
- The strategy runtime records a durable claim before the first live order
  request. Reconcile an uncertain submission before taking further action.
  Never retry it on the assumption that no order reached the broker.
- Keep session renewal separate from cached account reads. Neither path
  may submit orders or resume a strategy schedule.

See the [operator and developer guides](docs/README.md) for account facts,
the daily digest, paper verification, reconciliation and dependency checks.

## Contributing and security

Follow the [contribution guide](CONTRIBUTING.md) and [code of conduct](CODE_OF_CONDUCT.md).
Report vulnerabilities through the [security policy](SECURITY.md).

## License

[MIT](LICENSE). See [third-party notices](NOTICE.md).
