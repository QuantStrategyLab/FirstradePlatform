"""The Firstrade session of the shared portfolio job, without network."""

import json
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace as Row

import pytest

job = pytest.importorskip("quant_platform_kit.portfolio_book.job")
from firstrade import urls
from firstrade.account import FTSession

from quant_platform_kit.portfolio_book.broker import Answer
from scripts import start_portfolio as start
from test_portfolio_broker import BUY, KEY, NOW, Session

LOGIN = "gs://example-bucket/sessions/example/latest.json"


@pytest.fixture
def rig(monkeypatch):
    ctx = Row(wire=Session(), history=[], sessions=[],
              tokens={"access-token": "a", "ftat": "f", "sid": "s", "cookies": {"c": "d"}, "saved_at": 1},
              cfg=Row(login=LOGIN, history_secret="example-history", adapter=dict(account=KEY, max_pending_fee="0.1")))

    class Store:
        def __init__(self, project):
            assert project == "example-project"

        def read_text(self, uri):
            assert uri == LOGIN
            return json.dumps(ctx.tokens)

    def request(self, method, url, **kwargs):
        ctx.sessions.append(self)
        return ctx.wire._request(method, url, **kwargs)

    def rows(symbol, first, last, key):
        ctx.history.append((symbol, last - first, key))
        return [dict(date=last.isoformat(), close=4, adjClose=2, volume=1)]

    ctx.wire.debug = False
    monkeypatch.setenv("GCP_PROJECT_ID", "example-project")
    monkeypatch.setattr(FTSession, "_request", request)
    monkeypatch.setattr(FTSession, "login", lambda self: pytest.fail("login"))
    monkeypatch.setattr(job, "secret", lambda name: "value of " + name)
    monkeypatch.setattr(job, "now", lambda: NOW)
    monkeypatch.setattr(start, "GcpObjectStore", Store)
    monkeypatch.setattr(start, "daily_rows", rows)
    return ctx


def test_session_reads_with_the_stored_login_and_cannot_write(rig):
    settings = start.adapter(rig.cfg)
    assert (settings.currency, settings.calendar, settings.timezone) == ("USD", "NYSE", "America/New_York")
    broker = start.connect(rig.cfg, settings, None)
    assert broker.account().cash["USD"].total == 1000 and broker.capabilities.simulated_account is False
    used = rig.sessions[0].session
    assert (used.headers["ftat"], used.headers["sid"], used.cookies["c"]) == ("f", "s", "d")
    assert not used.trust_env
    assert broker.submit(BUY, "") == Answer("rejected") and broker.cancel("1") == Answer("unknown")
    with pytest.raises(ValueError):
        broker.session._request("post", urls.order(), timeout=10, allow_redirects=False)
    assert not rig.wire.writes


def test_missing_token_stops_before_any_request(rig):
    rig.tokens["sid"] = ""
    with pytest.raises(ValueError, match="^login$"):
        start.connect(rig.cfg, start.adapter(rig.cfg), None)
    assert not rig.sessions


def test_past_closes_are_raw(rig):
    broker = start.connect(rig.cfg, start.adapter(rig.cfg), None)
    assert start.closes(broker, NOW.date(), ["TEST"]) == {"TEST": 4}
    assert rig.history == [("TEST", timedelta(days=14), "value of example-history")]


def test_probe_uses_the_same_session(rig):
    report = {}
    start.check(rig.cfg, start.adapter(rig.cfg), ["TEST"], report)
    assert report["fields"]["balances"]["cash_balance"] == ["str"] and not rig.wire.writes


def test_only_manual_main_can_deploy():
    workflow = Path(".github/workflows/deploy-portfolio.yml").read_text()
    assert workflow.split("on:\n", 1)[1].split("permissions:", 1)[0].startswith("  workflow_dispatch:\n")
    assert "    if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'\n" in workflow
    for item in ("environment: main-credentials", "options: [keep, shadow, probe]", "persist-credentials: false",
                 "uv run --no-sync python -m quant_platform_kit.portfolio_book.deploy"):
        assert item in workflow


def test_the_image_has_the_libraries_that_the_kit_imports_late():
    for name in ("google.cloud.secretmanager_v1", "google.cloud.storage", "pandas_market_calendars"):
        import_module(name)
