"""Login, account validation and session cache format shared by the service and renewal job."""

from __future__ import annotations

import http.client
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import RLock
from time import time
from typing import Any, Callable

_HTTP_DEBUG_LOCK = RLock()


@contextmanager
def suppress_firstrade_http_debug():
    """Quiet inherited SDK debug state for the entire renewal, then restore it."""
    with _HTTP_DEBUG_LOCK:
        debuglevel = http.client.HTTPConnection.debuglevel
        loggers = [logging.getLogger(name) for name in (
            "", "requests.packages.urllib3", "urllib3", "urllib3.connectionpool",
        )]
        levels = [logger.level for logger in loggers]
        http.client.HTTPConnection.debuglevel = 0
        for logger in loggers:
            logger.setLevel(logging.WARNING)
        try:
            yield
        finally:
            http.client.HTTPConnection.debuglevel = debuglevel
            for logger, level in zip(loggers, levels):
                logger.setLevel(level)


class FirstradePlatformError(RuntimeError):
    """Base error for platform integration failures."""


class FirstradeCredentialsError(FirstradePlatformError):
    """Raised when required credentials are missing."""


class FirstradeMfaRequired(FirstradePlatformError):
    """Raised when interactive MFA is required but no MFA code was provided."""


class FirstradeSafetyError(FirstradePlatformError):
    """Raised when an order violates local safety controls."""


@dataclass(frozen=True)
class LoginCredentials:
    username: str
    password: str
    pin: str = ""
    email: str = ""
    phone: str = ""
    mfa_secret: str = ""
    mfa_code: str = ""

    def require_login_fields(self) -> None:
        missing = []
        if not self.username:
            missing.append("FIRSTRADE_USERNAME")
        if not self.password:
            missing.append("FIRSTRADE_PASSWORD")
        if missing:
            raise FirstradeCredentialsError(
                "Missing required Firstrade credential environment variables: "
                + ", ".join(missing)
            )


def build_session(
    credentials: LoginCredentials, session_factory: Callable[..., Any], cookie_dir: Path, *, debug: bool = False,
) -> Any:
    # SDK construction with debug=True mutates process-wide logging state.
    # Serialize that mutation with renewal's temporary suppression scope.
    with _HTTP_DEBUG_LOCK:
        return session_factory(
            username=credentials.username,
            password=credentials.password,
            pin=credentials.pin,
            email=credentials.email,
            phone=credentials.phone,
            mfa_secret=credentials.mfa_secret,
            profile_path=str(cookie_dir),
            debug=debug,
        )


def login(session: Any, mfa_code: str, diagnostic: dict[str, str] | None = None) -> None:
    needs_mfa_code = bool(session.login())
    if diagnostic is not None:
        if needs_mfa_code:
            diagnostic["challenge_required"] = "yes"
        elif diagnostic["challenge_required"] == "unknown":
            diagnostic["challenge_required"] = "no"
    if needs_mfa_code:
        if not mfa_code:
            raise FirstradeMfaRequired(
                "Firstrade requested MFA. Set FIRSTRADE_MFA_CODE and retry this one validation run."
            )
        session.login_two(mfa_code)


def mask_account_id(account_id: str) -> str:
    """Expose at most two trailing characters; fully mask shorter identifiers."""
    value = str(account_id or "")
    if len(value) <= 2:
        return "*" * len(value)
    return f"{'*' * (len(value) - 2)}{value[-2:]}"


def normalize_account_number(value: object) -> str | None:
    """Coerce Firstrade account identifiers to comparable non-empty strings."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, float):
        if not value.is_integer():
            return None
        text = str(int(value))
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    return text or None


class SessionReader:
    def __init__(self, session: Any = None, account_data: Any = None):
        self.session = session
        self.account_data = account_data

    def require_connected(self) -> tuple[Any, Any]:
        if self.session is None or self.account_data is None:
            raise FirstradePlatformError("Firstrade client is not connected.")
        return self.session, self.account_data

    def account_numbers(self) -> list[str]:
        _, account_data = self.require_connected()
        normalized: list[str] = []
        for item in list(getattr(account_data, "account_numbers", []) or []):
            account = normalize_account_number(item)
            if account is not None:
                normalized.append(account)
        return normalized

    def select_account(self, requested_account: str | None = None) -> str:
        accounts = self.account_numbers()
        if requested_account:
            wanted = normalize_account_number(requested_account)
            if wanted is None or wanted not in accounts:
                raise FirstradePlatformError(
                    f"Requested account {mask_account_id(str(requested_account or ''))} was not returned by Firstrade."
                )
            return wanted
        if len(accounts) == 1:
            return accounts[0]
        if not accounts:
            raise FirstradePlatformError("Firstrade returned no accounts.")
        raise FirstradePlatformError(
            "Multiple Firstrade accounts are available; set FIRSTRADE_ACCOUNT or pass --account."
        )

    def get_balances(self, account: str) -> dict[str, Any]:
        _, account_data = self.require_connected()
        balances = dict(account_data.get_account_balances(account))
        account_balances = {
            key: value
            for raw_key, value in dict(getattr(account_data, "account_balances", {}) or {}).items()
            if (key := normalize_account_number(raw_key)) is not None
        }
        account_list_total_value = account_balances.get(account)
        if account_list_total_value is not None and "account_list_total_value" not in balances:
            balances["account_list_total_value"] = account_list_total_value
        return balances


def validate_session(client: SessionReader, requested_account: str | None):
    account = client.select_account(requested_account)
    return account, client.get_balances(account)


def session_state_key(username: str) -> str:
    return f"sessions/{session_cache_identity(username)}/latest.json"


def session_cache_identity(username: str) -> str:
    username = str(username or "").strip().lower()
    if not username:
        return "unknown"
    return sha256(username.encode("utf-8")).hexdigest()[:16]


def session_cache_payload(session: Any) -> dict[str, Any]:
    session_obj = getattr(session, "session", None)
    headers = getattr(session_obj, "headers", {}) or {}
    cookies = {}
    if hasattr(session_obj, "cookies"):
        try:
            cookies = session_obj.cookies.get_dict()
        except Exception:
            cookies = {}
    return {
        "access-token": headers.get("access-token"),
        "ftat": headers.get("ftat"),
        "sid": headers.get("sid"),
        "cookies": cookies,
        "saved_at": time(),
    }


def verified_session_payload(session: Any) -> dict[str, Any]:
    payload = session_cache_payload(session)
    if any(not isinstance(payload[key], str) or not payload[key].strip()
           for key in ("access-token", "ftat", "sid")):
        raise FirstradeSafetyError("Validated session cache is unavailable.")
    return payload
