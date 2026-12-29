# Contributing

Keep this repository conservative. Firstrade support is based on an unofficial
reverse-engineered package, so changes should preserve local safety controls and
make failure modes obvious.

- Do not remove the default dry-run behavior.
- Do not weaken the live order gates in `src/firstrade_platform/application/firstrade_client.py`.
- Do not add credentials, cookies, account IDs, balances, or raw order payloads
  to examples or tests.
- Keep upstream attribution in `NOTICE.md`.
- Prefer small tests that mock the broker boundary. Do not require live
  Firstrade credentials in CI.

Run the [local checks](README.md#quick-start) before opening a pull request.
Check dependencies with `uv pip check` and build the package with
`uv run --no-sync python -m build`.

Documentation follows the [QuantStrategyLab documentation style guide](https://github.com/QuantStrategyLab/.github/blob/main/docs/STYLE_GUIDE.md).
