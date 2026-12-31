"""Exercise the pinned SDK offline, including the transport and the cache readers."""

import json
import logging
import os
import subprocess
import sys
from hashlib import sha256
from types import SimpleNamespace as Row
from urllib.parse import urljoin

import pytest
from firstrade import urls
from firstrade.account import FTSession

from firstrade_platform.application import state_persistence
from firstrade_platform.application.firstrade_client import FirstradeBrokerClient, FirstradeCredentials
from scripts import renew_session as renew
from scripts import start_portfolio

USER = "Example-User"
ACCOUNT = "U00000001"
IDENTITY = sha256(USER.lower().encode()).hexdigest()[:16]
URI = f"gs://example-bucket/example/sessions/{IDENTITY}/latest.json"
SECRET_VALUES = {"user": f" {USER} ", "password": " synthetic ", "seed": "A" * 32, "code": "synthetic-code"}
PRIVATE = "synthetic provider response"


@pytest.fixture
def rig(monkeypatch):
    cfg = dict(login=URI, account=ACCOUNT, secrets=dict(username="user", password="password", mfa_secret="seed"))
    state = Row(cfg=cfg, generation=7, content="previous", calls=[], writes=[], failure=None)

    def secret(request):
        prefix = "projects/example-project/secrets/"
        name = request["name"]
        assert name.startswith(prefix) and name.endswith("/versions/latest")
        ref = name[len(prefix):].split("/")[0]
        return Row(payload=Row(data=SECRET_VALUES[ref].encode()))

    def reload(blob):
        assert f"gs://{blob.bucket.name}/{blob.name}" == URI
        state.calls.append("generation")
        if not state.generation:
            raise renew.NotFound(PRIVATE)
        blob._properties["generation"] = str(state.generation)

    def upload(blob, data, *, content_type, if_generation_match, retry):
        state.calls.append("write")
        state.writes.append(if_generation_match)
        assert content_type == "application/json" and retry is None
        if if_generation_match != state.generation:
            raise renew.PreconditionFailed(PRIVATE)
        if state.failure == "storage":
            raise RuntimeError(PRIVATE)
        state.content = data

    client = Row(secret_version_path=renew.secretmanager_v1.SecretManagerServiceClient.secret_version_path,
                 access_secret_version=secret)
    monkeypatch.setenv("GCP_PROJECT_ID", "example-project")
    monkeypatch.setattr(renew.secretmanager_v1, "SecretManagerServiceClient", lambda: client)
    monkeypatch.setattr(renew.storage, "Client", lambda project: None)
    monkeypatch.setattr(renew.storage.Blob, "reload", reload)
    monkeypatch.setattr(renew.storage.Blob, "upload_from_string", upload)
    monkeypatch.setattr("pyotp.TOTP.now", lambda self: SECRET_VALUES["code"])
    monkeypatch.setattr(urls, "access_token", lambda: "synthetic-access")
    monkeypatch.setattr("requests.Session.request", broker(state))

    def run():
        monkeypatch.setenv("SESSION_RENEWAL_SETTINGS", json.dumps(cfg))
        return renew.main()

    state.run = run
    return state


def broker(state):
    def request(transport, method, url, *, allow_redirects, data=None, **kwargs):
        assert not transport.trust_env and allow_redirects is False
        state.calls.append(url)
        body = {}
        if url == urls.login():
            assert data == {"username": USER, "password": SECRET_VALUES["password"]}
            if state.failure == "login":
                logging.getLogger("firstrade.account").error(PRIVATE)
                raise RuntimeError(PRIVATE)
            if state.failure == "redirect":
                return Row(status_code=307)
            body = {"error": "", "mfa": True, "t_token": "synthetic-challenge"}
        elif url == urls.verify_pin():
            assert data["mfaCode"] == SECRET_VALUES["code"]
            transport.cookies.set("example", "synthetic-cookie")
            body = {"error": "", "sid": "synthetic-sid", "ftat": "synthetic-ftat"}
            if state.failure == "tokens":
                body["sid"] = " "
        elif url == urls.account_list():
            body = {"error": "", "items": [{"account": ACCOUNT, "total_value": None}]}
        elif url == urls.account_balances(ACCOUNT):
            if state.failure == "balances":
                body = {"error": PRIVATE}
            if state.failure == "race":
                state.generation += 1
                state.content = "concurrent"
        elif url not in (urljoin(urls.login(), "/"), urls.user_info()):
            pytest.fail("unexpected request")
        return Row(status_code=200, json=lambda: body)

    return request


@pytest.mark.parametrize("generation", [0, 7])
def test_renew_once_and_read_with_existing_consumers(rig, generation, monkeypatch, capsys, tmp_path):
    rig.generation = generation
    if generation == 0:
        del rig.cfg["account"]
        del rig.cfg["secrets"]["mfa_secret"]
        rig.cfg["secrets"]["mfa_code"] = "code"
    assert rig.run() == 0
    assert capsys.readouterr() == ("stage=save reason=success\n", "")
    assert rig.calls == ["generation", urljoin(urls.login(), "/"), urls.login(), urls.verify_pin(),
                         urls.user_info(), urls.account_list(), urls.account_balances(ACCOUNT), "write"]
    assert rig.writes == [generation]
    def read(uri):
        assert uri == URI
        return rig.content

    monkeypatch.setattr(state_persistence, "_object_store", lambda: Row(read_text=read))
    old = FirstradeBrokerClient(FirstradeCredentials(
        username=USER, password="", persist_session_cache=True,
        gcs_state_bucket="example-bucket", gcs_state_prefix="example",
    ))
    payload = old._load_read_only_session_cache(tmp_path)
    assert payload.pop("saved_at") > 0
    assert payload == {"access-token": "synthetic-access", "ftat": "synthetic-ftat", "sid": "synthetic-sid",
                       "cookies": {"example": "synthetic-cookie"}}
    monkeypatch.setattr(start_portfolio, "GcpObjectStore", lambda project: Row(read_text=read))
    monkeypatch.setattr(start_portfolio, "_readonly", lambda session, out: session)
    assert start_portfolio.session(Row(login=URI)).get_tokens() == payload


@pytest.mark.parametrize("failure,stage,reason", [
    ("login", "login", "failed"), ("redirect", "login", "failed"), ("challenge", "login", "mfa_required"),
    ("account", "validation", "failed"), ("balances", "validation", "failed"), ("tokens", "validation", "failed"),
    ("race", "save", "generation_changed"), ("storage", "save", "failed"),
])
def test_no_retry_or_overwrite(rig, failure, stage, reason, capsys, caplog):
    rig.failure = failure
    if failure == "challenge":
        del rig.cfg["secrets"]["mfa_secret"]
    if failure == "account":
        rig.cfg["account"] = "U00000002"
    assert rig.run() != 0
    assert capsys.readouterr() == (f"stage={stage} reason={reason}\n", "")
    assert not caplog.records
    assert rig.calls.count(urls.login()) == 1
    assert rig.calls.count(urls.verify_pin()) == (0 if stage == "login" else 1)
    assert rig.writes == ([7] if stage == "save" else [])
    assert rig.content == ("concurrent" if failure == "race" else "previous")


def test_wrong_session_object_fails_before_login(rig, capsys):
    rig.cfg["login"] = URI.replace(IDENTITY, "wrong")
    assert rig.run() != 0
    assert capsys.readouterr() == ("stage=settings reason=failed\n", "")
    assert not rig.calls and rig.content == "previous"


def test_transport_blocks_orders_and_second_login(monkeypatch):
    calls = []
    session = FTSession()
    monkeypatch.setattr(session.session, "request", lambda method, url, **kw: calls.append(url) or Row(status_code=200))
    renew.restrict_requests(session)
    session._request("post", urls.login())
    for target in (urls.order(), urls.cancel_order(), urls.option_order(), urls.login()):
        with pytest.raises(KeyError):
            session._request("post", target)
    assert calls == [urls.login()]


def test_import_without_the_old_application():
    subprocess.run([sys.executable, "-c", """
import sys
import scripts.renew_session
allowed = {"firstrade_platform", "firstrade_platform.application", "firstrade_platform.application.session_renewal"}
assert {m for m in sys.modules if m.startswith("firstrade_platform")} == allowed
assert not {"main", "flask", "notifications", "rebalance_service", "execution_service"} & sys.modules.keys()
assert not any(m.startswith(("strategy_", "runtime_")) for m in sys.modules)
"""], check=True, env={**os.environ, "PYTHONPATH": "src:."})
