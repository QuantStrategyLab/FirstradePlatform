"""Renew the stored Firstrade session once. Run as python -m scripts.renew_session."""

import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin

from firstrade import urls
from firstrade.account import FTAccountData, FTSession
from google.api_core.exceptions import NotFound, PreconditionFailed
from google.cloud import secretmanager_v1, storage

from firstrade_platform.application.session_renewal import (
    FirstradeMfaRequired,
    LoginCredentials,
    SessionReader,
    build_session,
    login,
    session_state_key,
    suppress_firstrade_http_debug,
    validate_session,
    verified_session_payload,
)


def credentials(project, refs):
    client = secretmanager_v1.SecretManagerServiceClient()
    values = {}
    for field, ref in refs.items():
        name = client.secret_version_path(project, ref, "latest")
        values[field] = client.access_secret_version(request={"name": name}).payload.data.decode()
    values["username"] = values["username"].strip()
    result = LoginCredentials(**values)
    result.require_login_fields()
    return result


def restrict_requests(session):
    """Allow only the pinned SDK's login, MFA and validation calls, each at most once."""
    transport = session.session
    transport.trust_env = False
    request = transport.request
    root = urljoin(urls.login(), "/")
    allowed = {
        ("get", root), ("post", urls.login()), ("post", urls.request_code()), ("post", urls.verify_pin()),
        ("get", urls.user_info()), ("get", urls.account_list()), ("get", urls.account_balances("").split("?")[0]),
    }

    def restricted(method, url, **kwargs):
        allowed.remove((method, url.split("?")[0]))
        kwargs["allow_redirects"] = False
        response = request(method, url, **kwargs)
        if not 200 <= response.status_code < 300:
            raise ValueError("http")
        if method == "get" and url != root and response.json().get("error"):
            raise ValueError("account")
        return response

    transport.request = restricted


def main():
    stage = "settings"
    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with suppress_firstrade_http_debug():
            project = os.environ["GCP_PROJECT_ID"]
            cfg = json.loads(os.environ["SESSION_RENEWAL_SETTINGS"])
            user = credentials(project, cfg["secrets"])
            if not cfg["login"].endswith("/" + session_state_key(user.username)):
                raise ValueError("login")
            stage = "generation"
            blob = storage.Blob.from_uri(cfg["login"], client=storage.Client(project=project))
            try:
                blob.reload()
                generation = int(blob.generation)
            except NotFound:
                generation = 0

            stage = "login"
            with TemporaryDirectory() as directory:
                session = build_session(user, FTSession, Path(directory))
                restrict_requests(session)
                with session.session:
                    login(session, user.mfa_code)
                    stage = "validation"
                    validate_session(SessionReader(session, FTAccountData(session)), cfg.get("account"))
                    payload = verified_session_payload(session)

            stage = "save"
            blob.upload_from_string(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                content_type="application/json", if_generation_match=generation, retry=None,
            )
    except FirstradeMfaRequired:
        print("stage=login reason=mfa_required")
        return 1
    except PreconditionFailed:
        print("stage=save reason=generation_changed")
        return 1
    except Exception:
        print(f"stage={stage} reason=failed")
        return 1
    finally:
        logging.disable(previous_level)
    print("stage=save reason=success")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
