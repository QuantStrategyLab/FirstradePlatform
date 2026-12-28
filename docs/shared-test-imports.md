# Shared dependency checks in CI

The ordinary pytest run allows test doubles. [CI](../.github/workflows/ci.yml)
also checks that the shared packages loaded by a small set of contract tests
come from the revisions in `uv.lock`.

After `uv sync --frozen --extra test`, run the same selection from the
repository root.

```bash
uv run --no-sync python -m pytest -q -p test_support.pytest_provenance \
  --shared-import-mode installed-lock tests/test_shared_import_contract.py
```

The plugin checks distribution metadata, module origins and installed file
contents. It rejects editable installs, sibling checkouts that shadow packages
and unapproved test doubles. The declared double must restore the original
module. Look for `SHARED_IMPORT_PROVENANCE_COMPLETE` after the entire selection
passes. The result covers only that selection.

Run `uv run --no-sync python -m pytest -q tests/test_import_provenance.py`
to exercise the rejection cases with temporary packages.
