from datetime import datetime, timezone
import json
import fnmatch
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import Forbidden, NotFound, PreconditionFailed
from google.cloud import storage

from scripts import publish_digest_before_read as publisher

NOW = datetime(2026, 10, 31, 22, 10, tzinfo=timezone.utc)
PLATFORM = "firstrade"
ENV = {
    "DIGEST_PUBLISH_ENABLED": "true", "RUNTIME_TARGET_ENABLED": "true",
    "QSL_ROUTINE_NOTIFICATION_MODE": "daily_digest",
    "RUNTIME_TARGET_JSON": json.dumps({"platform_id": PLATFORM,
        "strategy_profile": "synthetic-strategy", "service_name": "synthetic-service",
        "account_scope": "synthetic-scope", "account_selector": ["synthetic-account"],
        "deployment_selector": "synthetic-deployment", "dry_run_only": False}),
    "DIGEST_CANDIDATES_GCS_URI": "gs://synthetic-candidates/digest",
    "EXECUTION_REPORT_GCS_URI": "gs://synthetic-archive/reports",
    "DIGEST_STORE_TARGET": "synthetic-slot", "DIGEST_OPAQUE_ACCOUNT_UID": "synthetic-uid",
    "DIGEST_TARGET_ID": "synthetic-target",
    "DIGEST_NOTIFICATION_SCHEDULE_JSON": json.dumps({"scheduler": {
        "main_time": "45 15 * * 1-5", "timezone": "America/New_York"}}),
}


class Blob:
    def __init__(self, name):
        self.name, self.body, self.generation, self.size = name, None, None, None
        self.metadata = {}
        self.updated = NOW
        self.writes = 0

    def reload(self, **kwargs):
        assert kwargs == {"retry": None, "timeout": 30}
        if self.body is None:
            raise NotFound("synthetic missing object")

    def download_as_bytes(self, **kwargs):
        self.reload(retry=None, timeout=30)
        assert kwargs["retry"] is None
        if "if_generation_match" in kwargs:
            assert kwargs["if_generation_match"] == self.generation
        return self.body.encode()

    def download_as_text(self, **kwargs):
        return self.download_as_bytes(**kwargs).decode()

    def upload_from_string(self, body, **kwargs):
        assert kwargs["retry"] is None
        if "if_generation_match" in kwargs and kwargs["if_generation_match"] != (self.generation or 0):
            raise PreconditionFailed("synthetic conflict")
        self.body, self.size = body, len(body.encode())
        self.generation = (self.generation or 0) + 1
        self.writes += 1


class Client:
    def __init__(self):
        self.blobs, self.lists = {}, []

    def bucket(self, name):
        return SimpleNamespace(blob=lambda key: self.blob(f"gs://{name}/{key}"))

    def blob(self, uri):
        return self.blobs.setdefault(uri, Blob(uri))

    def list_blobs(self, bucket, **kwargs):
        self.lists.append((bucket, kwargs))
        assert kwargs["retry"] is None and kwargs["max_results"] == 10001
        prefix = f"gs://{bucket}/"
        return [SimpleNamespace(name=uri[len(prefix):], updated=blob.updated)
                for uri, blob in self.blobs.items()
                if uri.startswith(prefix) and fnmatch.fnmatchcase(uri[len(prefix):], kwargs["match_glob"])]


@pytest.fixture
def client(monkeypatch):
    value = Client()
    monkeypatch.setattr(storage, "Client", lambda: value)
    monkeypatch.setattr(storage.Blob, "from_string", lambda uri, **kwargs: value.blob(uri))
    return value


def test_real_projector_publishes_completed_weekend_then_reads_exact_object(client):
    result = publisher.publish(ENV, now=lambda: NOW, client=client)
    assert result == {"status": "published", "business_day": "2026-10-31", "readback_verified": True}
    uri = f"gs://synthetic-candidates/digest/{PLATFORM}/2026-10-31/synthetic-slot.json"
    rows = json.loads(client.blobs[uri].body)["runs"]
    assert rows[0]["actually_ran"] is False
    assert rows[0].get("order_count") is None and rows[0].get("fill_count") is None
    assert client.lists


FUNDS = "gs://synthetic-funds/accounts/synthetic_account/funds/latest.json"


@pytest.mark.parametrize("account,currency,configured,expected_currency,observed,has_facts", [
    ("synthetic-account", "USD", None, "USD", "2026-10-31T21:30:00+00:00", True),
    ("synthetic-account", None, None, None, "2026-10-31T21:30:00+00:00", True),
    ("synthetic-account", None, "USD", "USD", "2026-10-31T21:30:00+00:00", True),
    ("synthetic-account", "CAD", "USD", "CAD", "2026-10-31T21:30:00+00:00", True),
    ("synthetic-account", "$", "USD", None, "2026-10-31T21:30:00+00:00", True),
    ("synthetic-account", None, "$", None, "2026-10-31T21:30:00+00:00", True),
    ("different-account", None, "USD", None, "2026-10-31T21:30:00+00:00", False),
    ("synthetic-account", None, "USD", None, "2026-10-31T22:05:00+00:00", False),
    ("synthetic-account", "USD", "USD", "USD", "2026-10-12T20:00:00+00:00", True),
    ("synthetic-account", "USD", "USD", "USD", "2026-09-10T20:00:00+00:00", False),
])
def test_completed_window_uses_only_bound_funds_observation(
    client, account, currency, configured, expected_currency, observed, has_facts,
):
    env = {**ENV, "DIGEST_FUNDS_SNAPSHOT_GCS_URI": FUNDS}
    if configured is not None:
        env["DIGEST_FUNDS_SNAPSHOT_CURRENCY"] = configured
    client.blob(FUNDS).upload_from_string(json.dumps({
        "account": account, "source": "cached_account_facts", "session_reused": True,
        "as_of": observed, "observed_finished_at": observed,
        "balance_metrics": {"total_equity": "125.50", "currency": currency},
        "coverage": {"positions_requested": True},
        "positions": [{"symbol": "SYN", "quantity": "-2"}],
    }), retry=None)
    assert publisher.publish(env, now=lambda: NOW, client=client)["readback_verified"]
    uri = "gs://synthetic-candidates/digest/firstrade/2026-10-31/synthetic-slot.json"
    payload = json.loads(client.blobs[uri].body)
    row, = payload["runs"]
    assert row["actually_ran"] is False and row["scheduled_idle"] is True
    assert row.get("order_count") is None and row.get("fill_count") is None
    if not has_facts:
        assert "account_daily_facts" not in row
        return
    assert account not in json.dumps(row)
    facts, = row["account_daily_facts"]["snapshots"]
    assert facts["as_of"] == observed
    assert facts.get("equity") == (125.50 if expected_currency else None)
    assert facts.get("equity_currency") == expected_currency
    assert json.loads(client.blobs[FUNDS].body)["balance_metrics"]["currency"] == currency
    assert facts["holdings"] == [{"symbol": "SYN", "quantity": -2.0, "asset_type": "security"}]
    assert facts.get("holdings_complete") is not True
    # A report-only projection cannot erase an accepted account observation.
    assert publisher.publish(ENV, now=lambda: NOW, client=client)["readback_verified"]
    assert json.loads(client.blobs[uri].body)["runs"][0]["account_daily_facts"] == row["account_daily_facts"]


def test_configured_currency_does_not_carry_over_to_other_target_bindings():
    from firstrade_platform.notifications.unified import _bindings

    bindings = _bindings({
        "DIGEST_FUNDS_SNAPSHOT_CURRENCY": "USD",
        "DIGEST_TARGET_BINDINGS_JSON": json.dumps([{"DIGEST_FUNDS_SNAPSHOT_CURRENCY": "CAD"}, {}]),
    })
    assert [binding.get("DIGEST_FUNDS_SNAPSHOT_CURRENCY") for binding in bindings] == ["CAD", None]


def test_unavailable_funds_snapshot_preserves_execution_coverage(client):
    env = {**ENV, "DIGEST_FUNDS_SNAPSHOT_GCS_URI": FUNDS}
    assert publisher.publish(env, now=lambda: NOW, client=client)["readback_verified"]
    row, = json.loads(client.blobs["gs://synthetic-candidates/digest/firstrade/2026-10-31/synthetic-slot.json"].body)["runs"]
    assert row["scheduled_idle"] is True and "account_daily_facts" not in row


@pytest.mark.parametrize("hour,minute", [(21, 59), (22, 40), (23, 0), (1, 16)])
def test_early_or_delayed_start_never_calls_emitter(hour, minute):
    now = NOW.replace(hour=hour, minute=minute)
    with pytest.raises(ValueError, match="publication_window_closed"):
        publisher.publish(ENV, now=lambda: now,
                          emit=lambda *a, **kw: pytest.fail("producer must not run"))


@pytest.mark.parametrize("key,value", [
    ("DIGEST_PUBLISH_ENABLED", "false"), ("RUNTIME_TARGET_ENABLED", "false"),
    ("QSL_ROUTINE_NOTIFICATION_MODE", "immediate"),
    ("DIGEST_TARGET_BINDINGS_JSON", "[{}]"), ("DIGEST_STORE_TARGET", ""),
])
def test_configuration_failure_prevents_io(key, value):
    with pytest.raises(ValueError):
        publisher.publish({**ENV, key: value}, now=lambda: NOW,
                          emit=lambda *a, **kw: pytest.fail("producer must not run"))


def test_due_but_absent_does_not_publish_idle(client):
    trading_day_now = datetime(2026, 10, 30, 22, 10, tzinfo=timezone.utc)
    env = {**ENV, "DIGEST_NOTIFICATION_SCHEDULE_JSON": json.dumps({"scheduler": {
        "main_time": "45 15 * * *", "timezone": "America/New_York"}})}
    with pytest.raises(ValueError, match="candidate_due_source_absent"):
        publisher.publish(env, now=lambda: trading_day_now, client=client)
    assert not any(blob.writes for blob in client.blobs.values())


@pytest.mark.parametrize("body", [
    {"runs": []}, {"runs": [{"actually_ran": False, "business_day": "2026-10-30"}]},
    {"runs": [{"actually_ran": False, "business_day": "2026-10-31", "target_id": "wrong"}]},
])
def test_success_without_valid_readback_fails(client, body):
    def emit(*a, **kw):
        uri = f"gs://synthetic-candidates/digest/{PLATFORM}/2026-10-31/synthetic-slot.json"
        client.blob(uri).upload_from_string(json.dumps(body), retry=None)
        return {"status": "projected", "uploaded": True}
    with pytest.raises(ValueError, match="readback_invalid"):
        publisher.publish(ENV, now=lambda: NOW, client=client, emit=emit)


def test_unconfirmed_upload_never_reports_success(client):
    with pytest.raises(ValueError, match="publication_unconfirmed"):
        publisher.publish(ENV, now=lambda: NOW, client=client,
                          emit=lambda *a, **kw: {"status": "projected", "uploaded": False})


def test_unknown_write_is_not_retried(client):
    calls = []
    def emit(*a, **kw):
        calls.append(1)
        raise TimeoutError("synthetic sensitive transport detail")
    with pytest.raises(TimeoutError):
        publisher.publish(ENV, now=lambda: NOW, client=client, emit=emit)
    assert len(calls) == 1


def test_read_permission_denial_is_not_missing(client, monkeypatch):
    monkeypatch.setattr(client, "list_blobs", lambda *a, **kw: (_ for _ in ()).throw(Forbidden("private")))
    with pytest.raises(Forbidden):
        publisher.publish(ENV, now=lambda: NOW, client=client)
    assert not any(blob.writes for blob in client.blobs.values())


def test_late_finish_cannot_be_reported_as_timely(client):
    moments = iter([NOW, NOW.replace(hour=22, minute=55)])
    with pytest.raises(ValueError, match="deadline_missed"):
        publisher.publish(ENV, now=lambda: next(moments), client=client)


def test_main_redacts_exception_and_clears_watchdog(monkeypatch, capsys):
    alarms = []
    monkeypatch.setattr(publisher.signal, "signal", lambda *a: None)
    monkeypatch.setattr(publisher.signal, "alarm", alarms.append)
    monkeypatch.setattr(publisher, "publish", lambda *a: (_ for _ in ()).throw(RuntimeError("private-value")))
    assert publisher.main([]) == 1
    output = capsys.readouterr().out
    assert "private-value" not in output
    assert json.loads(output)["status"] == "failed"
    assert alarms == [600, 0]


def test_watchdog_escapes_producer_exception_handlers(monkeypatch, capsys):
    monkeypatch.setattr(publisher.signal, "signal", lambda *a: None)
    monkeypatch.setattr(publisher.signal, "alarm", lambda *a: None)
    def emit(*a):
        try:
            raise publisher.DeadlineExceeded()
        except Exception:
            pytest.fail("deadline must escape producer catch-all")
    monkeypatch.setattr(publisher, "publish", emit)
    assert publisher.main([]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"


@pytest.mark.parametrize("stage", ["candidate_read", "candidate_write"])
def test_persistence_diagnostic_identifies_operation_without_raw_error(stage, monkeypatch, capsys):
    from firstrade_platform.notifications.unified import _merge, CandidateStorageError
    calls = []
    class Store:
        def read(self, uri):
            calls.append("read")
            if stage == "candidate_read":
                raise Forbidden("private resource and credential context")
            return None, None
        def compare_and_set(self, *args):
            calls.append("write")
            raise Forbidden("private resource and credential context")
    with pytest.raises(CandidateStorageError) as caught:
        _merge(Store(), "gs://synthetic/path", {}, {}, idle={"actually_ran": False})
    assert caught.value.stage == stage
    assert caught.value.category == "permission_denied"
    assert len(calls) == (1 if stage == "candidate_read" else 2)
    def fail(*a):
        raise caught.value
    monkeypatch.setattr(publisher, "publish", fail)
    monkeypatch.setattr(publisher.signal, "signal", lambda *a: None)
    monkeypatch.setattr(publisher.signal, "alarm", lambda *a: None)
    assert publisher.main([]) == 1
    output = capsys.readouterr().out
    assert "private resource" not in output
    assert json.loads(output)["stage"] == stage


def test_existing_business_report_uses_native_archive_reader_and_verified_publication(client):
    from firstrade_platform.notifications.digest_snapshot.digest_candidates import cycle_evidence
    env = {**ENV, "FIRSTRADE_UNIFIED_NOTIFICATION_ENABLED": "true",
           "RUNTIME_HEARTBEAT_REPORT_PLATFORM": "firstrade",
           "IBKR_NOTIFICATION_MARKER_GCS_URI": "gs://synthetic-candidates/markers"}
    target = json.loads(env["RUNTIME_TARGET_JSON"])
    report = {"schema_version": "runtime_report.v1", "platform": "firstrade",
              "strategy_profile": target["strategy_profile"], "service_name": target["service_name"],
              "runtime_target": target, "run_id": "synthetic-run", "dry_run": False,
              "status": "ok", "started_at": "2026-10-31T20:00:00+00:00",
              "summary": {"notification_digest": cycle_evidence(
                  {"execution_status": "no_action", "broker_submission_done": False}, [])}}
    archive = client.blob("gs://synthetic-archive/reports/firstrade/synthetic/2026-10/run.json")
    archive.upload_from_string(json.dumps(report), retry=None)
    stamp = "2026-10-31T21:30:00+00:00"
    client.blob(FUNDS).upload_from_string(json.dumps({
        "account": "synthetic-account", "source": "cached_account_facts", "session_reused": True,
        "as_of": stamp, "observed_finished_at": stamp,
        "balance_metrics": {"total_equity": "125.50", "currency": "USD"},
    }), retry=None)
    result = publisher.publish({**env, "DIGEST_FUNDS_SNAPSHOT_GCS_URI": FUNDS}, now=lambda: NOW, client=client)
    assert result["readback_verified"] is True
    uri = f"gs://synthetic-candidates/digest/{PLATFORM}/2026-10-31/synthetic-slot.json"
    rows = json.loads(client.blobs[uri].body)["runs"]
    assert rows and all(row["actually_ran"] is True for row in rows)
    assert all(row["business_day"] == "2026-10-31" for row in rows)
    assert rows[0]["account_daily_facts"] == {"snapshots": [
        {"as_of": stamp, "equity": 125.50, "equity_currency": "USD"}]}
    assert publisher.publish(env, now=lambda: NOW, client=client)["readback_verified"]
    assert json.loads(client.blobs[uri].body)["runs"] == rows


@pytest.mark.parametrize("key,value", [
    ("platform_id", "another-platform"), ("service_name", ""),
    ("account_scope", None), ("dry_run_only", "false"),
    ("account_selector", []), ("account_selector", "synthetic-account"),
])
def test_invalid_runtime_identity_is_rejected_before_idle_projection(key, value):
    target = {**json.loads(ENV["RUNTIME_TARGET_JSON"]), key: value}
    with pytest.raises(ValueError, match="target_invalid"):
        publisher.publish({**ENV, "RUNTIME_TARGET_JSON": json.dumps(target)}, now=lambda: NOW,
                          emit=lambda *a, **kw: pytest.fail("must not project an invalid target"))


@pytest.mark.parametrize("args, exit_code", [(["--help"], 0), (["--unknown"], 2)])
def test_cli_arguments_exit_before_publication_or_watchdog(args, exit_code, monkeypatch, capsys):
    def unexpected(*a, **kw):
        pytest.fail("CLI argument handling must not start publication or the watchdog")
    monkeypatch.setattr(publisher, "publish", unexpected)
    monkeypatch.setattr(publisher.signal, "signal", unexpected)
    monkeypatch.setattr(publisher.signal, "alarm", unexpected)
    with pytest.raises(SystemExit) as caught:
        publisher.main(args)
    assert caught.value.code == exit_code
    output = capsys.readouterr()
    assert "usage:" in (output.out if exit_code == 0 else output.err)
