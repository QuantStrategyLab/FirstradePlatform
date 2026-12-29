# Cloud Run tag policy excerpt

[cloud_run_tags.py](cloud_run_tags.py) contains the MIT-licensed
`CONTRACT_VERSION`, `TAGGED_URL_BUDGET` and `headroom` definitions from
QuantPlatformKit's `src/quant_platform_kit/operators/cloud_run_tags.py`,
contract `cloud-run-tags/v1`. See the [license](LICENSE) and
[notices](../../NOTICE.md).

[The preflight check](../cloud_run_tag_preflight.py) validates the original
service name before masking it for display. The diagnostic tag `cbd` must
fit the budget. The image build checks name syntax without requiring a tag.
The excerpt cannot allocate tags or change traffic.

Keep the three definitions together when updating the excerpt. Run
`uv run --no-sync python -m pytest -q tests/test_cloud_run_tag_preflight.py`
from the repository root.
