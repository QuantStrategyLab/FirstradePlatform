"""Safe wrapper around the unofficial `firstrade` Python package.

The upstream package is a reverse-engineered client. This module keeps the
platform boundary explicit and defaults every order path to preview mode.
"""

from __future__ import annotations

import json
import http.client
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from hashlib import sha256
from math import isfinite
from pathlib import Path
import re
from time import time
from threading import RLock
from typing import Any, Callable
from urllib.parse import urlsplit

from firstrade_platform.application.account_payload_utils import flatten_values, float_or_none
from firstrade_platform.application.state_persistence import GcsStateStore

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


class FirstradeCachedSessionError(FirstradePlatformError):
    """Closed diagnostic codes; provider bodies and credentials never escape."""

    def __init__(self, reason_code: str, *, stage: str = "cache", http_status: int | None = None):
        if reason_code not in {
            "cache_missing_or_stale", "cache_missing", "cache_stale", "cache_invalid",
            "cache_read_failed", "cache_config_error", "cache_tokens_incomplete",
            "cache_only_unsupported_client", "read_timeout",
            "read_network_error", "read_http_error", "read_invalid_payload",
            "read_provider_error", "account_data_invalid",
        } or stage not in {"cache", "userinfo", "account_list", "account_read"}:
            raise ValueError("invalid_cached_session_diagnostic")
        super().__init__("Firstrade cached session unavailable.")
        self.reason_code = reason_code
        self.stage = stage
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None


@dataclass(frozen=True)
class FirstradeCredentials:
    username: str
    password: str
    pin: str = ""
    email: str = ""
    phone: str = ""
    mfa_secret: str = ""
    mfa_code: str = ""
    cookie_dir: str = ".runtime/firstrade-cookies"
    reuse_session: bool = False
    session_cache_ttl_seconds: int = 691_200
    persist_session_cache: bool = False
    gcs_state_bucket: str = ""
    gcs_state_prefix: str = "firstrade-platform"
    debug: bool = False

    @classmethod
    def from_env(
        cls, env: Callable[[str, str | None], str | None] = os.getenv,
        *, include_login_credentials: bool = True,
    ) -> "FirstradeCredentials":
        def _get_credential(secret_name: str, env_var: str) -> str:
            try:
                from quant_platform_kit.cloud import get_secret_store

                return get_secret_store().get_secret(secret_name, project_id="firstradequant")
            except Exception:
                return env(env_var, "") or ""

        username = _get_credential("firstrade-username", "FIRSTRADE_USERNAME")
        password = _get_credential("firstrade-password", "FIRSTRADE_PASSWORD") if include_login_credentials else ""
        return cls(
            username=username.strip(),
            password=password,
            pin=(env("FIRSTRADE_PIN", "") or "") if include_login_credentials else "",
            email=(env("FIRSTRADE_MFA_EMAIL", "") or "") if include_login_credentials else "",
            phone=(env("FIRSTRADE_MFA_PHONE", "") or "") if include_login_credentials else "",
            mfa_secret=_get_credential("firstrade-mfa-secret", "FIRSTRADE_MFA_SECRET") if include_login_credentials else "",
            mfa_code=(env("FIRSTRADE_MFA_CODE", "") or "") if include_login_credentials else "",
            cookie_dir=env("FIRSTRADE_COOKIE_DIR", ".runtime/firstrade-cookies")
            or ".runtime/firstrade-cookies",
            reuse_session=(env("FIRSTRADE_REUSE_SESSION", "false") or "").strip().lower() == "true",
            session_cache_ttl_seconds=_coerce_positive_int(
                env("FIRSTRADE_SESSION_CACHE_TTL_SECONDS", "691200"),
                default=691_200,
            ),
            persist_session_cache=(env("FIRSTRADE_PERSIST_SESSION_CACHE", "false") or "")
            .strip()
            .lower()
            == "true",
            gcs_state_bucket=(env("FIRSTRADE_GCS_STATE_BUCKET", "") or "").strip(),
            gcs_state_prefix=env("FIRSTRADE_STATE_PREFIX", "firstrade-platform")
            or "firstrade-platform",
            debug=(env("FIRSTRADE_DEBUG", "false") or "").lower() == "true",
        )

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


@dataclass(frozen=True)
class StockOrderRequest:
    account: str
    symbol: str
    side: str
    quantity: int | None = None
    notional_usd: float | None = None
    price_type: str = "market"
    duration: str = "day"
    limit_price: float | None = None
    stop_price: float | None = None
    max_notional_usd: float | None = None


def is_live_trading_enabled(env: Callable[[str, str | None], str | None] = os.getenv) -> bool:
    return (env("FIRSTRADE_ENABLE_LIVE_TRADING", "false") or "").strip().lower() == "true"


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




def _coerce_positive_float(value: float | None, field: str) -> float | None:
    if value is None:
        return None
    coerced = float(value)
    if coerced <= 0:
        raise FirstradeSafetyError(f"{field} must be positive.")
    return coerced


def _coerce_positive_int(value: str | None, *, default: int) -> int:
    try:
        coerced = int(str(value or "").strip())
    except ValueError:
        return default
    return coerced if coerced > 0 else default


def validate_stock_order(
    request: StockOrderRequest,
    *,
    dry_run: bool,
    live_trading_enabled: bool = False,
    explicit_live_ack: bool = False,
) -> None:
    symbol = str(request.symbol or "").strip().upper()
    if not symbol:
        raise FirstradeSafetyError("Order symbol must be non-empty.")
    side = str(request.side or "").strip().lower()
    if side not in {"buy", "sell"}:
        raise FirstradeSafetyError("Order side must be either 'buy' or 'sell'.")

    quantity_set = request.quantity is not None
    notional_set = request.notional_usd is not None
    if quantity_set == notional_set:
        raise FirstradeSafetyError("Set exactly one of quantity or notional_usd.")

    if request.quantity is not None and int(request.quantity) <= 0:
        raise FirstradeSafetyError("quantity must be a positive integer.")
    notional_usd = _coerce_positive_float(request.notional_usd, "notional_usd")
    max_notional_usd = _coerce_positive_float(request.max_notional_usd, "max_notional_usd")

    price_type = str(request.price_type or "").strip().lower()
    if price_type not in {"market", "limit", "stop", "stop_limit"}:
        raise FirstradeSafetyError("price_type must be market, limit, stop, or stop_limit.")
    duration = str(request.duration or "").strip().lower()
    if duration not in {"day", "day_ext", "overnight", "gt90"}:
        raise FirstradeSafetyError("duration must be day, day_ext, overnight, or gt90.")
    if notional_usd is not None:
        if side != "buy":
            raise FirstradeSafetyError("Notional orders are restricted to buy-side validation.")
        if price_type != "market":
            raise FirstradeSafetyError("Notional validation only supports market preview/orders.")
        if max_notional_usd is not None and notional_usd > max_notional_usd:
            raise FirstradeSafetyError(
                f"notional_usd {notional_usd:.2f} exceeds max_notional_usd {max_notional_usd:.2f}."
            )

    if price_type in {"limit", "stop_limit"}:
        _coerce_positive_float(request.limit_price, "limit_price")
    if price_type in {"stop", "stop_limit"}:
        _coerce_positive_float(request.stop_price, "stop_price")

    if dry_run:
        return

    if not live_trading_enabled:
        raise FirstradeSafetyError("Live trading is blocked unless FIRSTRADE_ENABLE_LIVE_TRADING=true.")
    if not explicit_live_ack:
        raise FirstradeSafetyError("Live trading requires --yes-i-understand-unofficial-api-risk.")
    if request.quantity is not None:
        if request.limit_price is None:
            raise FirstradeSafetyError("Live quantity orders must use a limit price for local notional checks.")
        estimated_notional = int(request.quantity) * float(request.limit_price)
        if max_notional_usd is not None and estimated_notional > max_notional_usd:
            raise FirstradeSafetyError(
                f"estimated order notional {estimated_notional:.2f} exceeds max_notional_usd "
                f"{max_notional_usd:.2f}."
            )


class FirstradeBrokerClient:
    def __init__(
        self,
        credentials: FirstradeCredentials,
        *,
        live_trading_enabled: bool = False,
        session_factory: Callable[..., Any] | None = None,
        account_data_factory: Callable[[Any], Any] | None = None,
        order_factory: Callable[[Any], Any] | None = None,
        quote_factory: Callable[[Any, str, str], Any] | None = None,
        ohlc_factory: Callable[[Any, str, str], Any] | None = None,
        session_cache_store: GcsStateStore | None = None,
    ) -> None:
        self.credentials = credentials
        self.live_trading_enabled = live_trading_enabled
        self._session_factory = session_factory
        self._account_data_factory = account_data_factory
        self._order_factory = order_factory
        self._quote_factory = quote_factory
        self._ohlc_factory = ohlc_factory
        self._session_cache_store = session_cache_store
        self.session: Any | None = None
        self.account_data: Any | None = None
        self.session_reused = False
        self.read_only_transport_enabled = False
        self._readonly_history_url: str | None = None
        self._readonly_history_used = False
        self.read_only_history_response_bytes: bytes | None = None
        self.read_only_request_attempts = 0

    def connect(
        self,
        *,
        force_login: bool = False,
        defer_cache_save: bool = False,
        allow_fresh_login: bool = True,
    ) -> "FirstradeBrokerClient":
        """Log in or reuse cache; forced callers may defer saving until validation."""
        if defer_cache_save and not force_login:
            raise FirstradeSafetyError("Deferred cache saving requires a forced login.")
        if force_login and not allow_fresh_login:
            raise FirstradeSafetyError("Forced login conflicts with cached-only session reuse.")
        self.read_only_transport_enabled = False
        if force_login or allow_fresh_login:
            self.credentials.require_login_fields()
        elif not self.credentials.username.strip():
            raise FirstradeCachedSessionError("cache_config_error")
        session_factory = self._session_factory
        account_data_factory = self._account_data_factory
        if session_factory is None or account_data_factory is None:
            from firstrade.account import FTAccountData, FTSession

            session_factory = FTSession
            account_data_factory = FTAccountData

        cookie_dir = Path(self.credentials.cookie_dir)
        cookie_dir.mkdir(parents=True, exist_ok=True)
        session = self._build_session(session_factory, cookie_dir, debug=False if force_login else self.credentials.debug)
        if not force_login and self.credentials.reuse_session and self._try_cached_session(
            session,
            account_data_factory=account_data_factory,
            cookie_dir=cookie_dir,
            prefer_shared=not allow_fresh_login,
            persist_refresh=allow_fresh_login,
        ):
            return self
        if not force_login and not allow_fresh_login:
            raise FirstradeCachedSessionError("cache_missing_or_stale")

        if force_login:
            self._login_for_renewal(session)
        else:
            self._login(session)
        self.session = session
        self.account_data = account_data_factory(session)
        self.session_reused = False
        if not defer_cache_save:
            self._save_session_cache(cookie_dir)
        return self

    def _login(self, session: Any, diagnostic: dict[str, str] | None = None) -> None:
        needs_mfa_code = bool(session.login())
        if diagnostic is not None:
            if needs_mfa_code:
                diagnostic["challenge_required"] = "yes"
            elif diagnostic["challenge_required"] == "unknown":
                diagnostic["challenge_required"] = "no"
        if needs_mfa_code:
            if not self.credentials.mfa_code:
                raise FirstradeMfaRequired(
                    "Firstrade requested MFA. Set FIRSTRADE_MFA_CODE and retry this one validation run."
                )
            session.login_two(self.credentials.mfa_code)

    def _login_for_renewal(self, session: Any) -> None:
        # The pinned SDK handles seed MFA inside login() and replaces login_json.
        # Observe the actual handlers; configured credentials alone prove no branch.
        diagnostic = {
            "event": "firstrade_session_renew_auth",
            "challenge_required": "unknown",
            "method": "none",
            "outcome": "failed",
        }
        originals = {}
        for name, field, value in (
            ("_handle_mfa", "challenge_required", "yes"),
            ("_handle_secret_mfa", "method", "seed-auto"),
        ):
            handler = getattr(session, name, None)
            if callable(handler):
                originals[name] = handler

                def observed(*args, _handler=handler, _field=field, _value=value, **kwargs):
                    diagnostic[_field] = _value
                    return _handler(*args, **kwargs)

                setattr(session, name, observed)
        with suppress_firstrade_http_debug():
            try:
                self._login(session, diagnostic)
                diagnostic["outcome"] = "success"
            except FirstradeMfaRequired:
                diagnostic["outcome"] = "mfa_required"
                raise
            finally:
                for name, handler in originals.items():
                    setattr(session, name, handler)
                # Only fixed categories: never serialize SDK state, credentials or errors.
                try:
                    print(json.dumps(diagnostic, sort_keys=True), flush=True)
                except OSError:
                    pass

    def connect_read_only(self) -> "FirstradeBrokerClient":
        """Reuse cached authentication for account reads; never log in or change the cache."""
        if (
            self.live_trading_enabled or self.session is not None or self.account_data is not None
            or not self.credentials.username.strip() or not self.credentials.reuse_session
        ):
            raise FirstradeSafetyError("Firstrade cached-only connection requires a fresh non-trading client.")
        payload = self._load_read_only_session_cache(Path(self.credentials.cookie_dir))
        if not payload:
            raise FirstradeCachedSessionError("cache_missing_or_stale")
        if not isinstance(payload.get("access-token"), str) or not payload["access-token"]:
            raise FirstradeCachedSessionError("cache_tokens_incomplete")
        from firstrade.account import FTAccountData, FTSession
        import requests

        session_factory = self._session_factory or FTSession
        account_data_factory = self._account_data_factory or FTAccountData
        session = session_factory(username="", password="", save_session=False, debug=False)
        transport = session.session
        transport.trust_env = False
        original_request = transport.request
        read_stage = "cache"

        def read_only_request(method, url, **kwargs):
            nonlocal read_stage
            parsed = urlsplit(url)
            history_read = self._readonly_history_url is not None and url == self._readonly_history_url
            if str(method).lower() != "get" or (
                parsed.scheme != "https" or parsed.netloc != "api3x.firstrade.com"
                or (not history_read and parsed.path not in {
                    "/private/userinfo", "/private/acct_list", "/private/balances",
                    "/private/positions", "/private/order_status",
                })
            ):
                raise FirstradeSafetyError("Firstrade read-only request denied.")
            if history_read:
                self._readonly_history_url = None
                if kwargs:
                    raise FirstradeSafetyError("Firstrade history request parameters denied.")
            read_stage = {"/private/userinfo": "userinfo", "/private/acct_list": "account_list"}.get(parsed.path, "account_read")
            kwargs.update(timeout=(5, 15), allow_redirects=False)
            try:
                self.read_only_request_attempts += 1
                response = original_request(method, url, **kwargs)
            except requests.Timeout:
                raise FirstradeCachedSessionError("read_timeout", stage=read_stage) from None
            except requests.RequestException:
                raise FirstradeCachedSessionError("read_network_error", stage=read_stage) from None
            if not 200 <= response.status_code < 300:
                raise FirstradeCachedSessionError("read_http_error", stage=read_stage, http_status=response.status_code)
            if history_read and len(response.content) > 2 * 1024 * 1024:
                raise FirstradeCachedSessionError("read_invalid_payload", stage=read_stage)
            try:
                body = response.json()
            except ValueError:
                raise FirstradeCachedSessionError("read_invalid_payload", stage=read_stage) from None
            if not isinstance(body, (dict, list)):
                raise FirstradeCachedSessionError("read_invalid_payload", stage=read_stage)
            if isinstance(body, dict) and body.get("error"):
                raise FirstradeCachedSessionError("read_provider_error", stage=read_stage)
            if history_read:
                self.read_only_history_response_bytes = response.content
            return response

        transport.request = read_only_request
        try:
            session.build_session_from_tokens(payload)
            account_data = account_data_factory(session)
        except FirstradeCachedSessionError:
            transport.close()
            raise
        except Exception:
            transport.close()
            raise FirstradeCachedSessionError("account_data_invalid", stage=read_stage) from None
        self.session, self.account_data = session, account_data
        self.session_reused = True
        self.read_only_transport_enabled = True
        return self

    def get_account_history_read_only(self, account: str, start: str, end: str) -> dict:
        """Read one first page for one cached account and at most 31 closed days."""
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            today = datetime.now(timezone.utc).date()
            valid_dates = (first.isoformat() == start and last.isoformat() == end
                           and 0 <= (last - first).days <= 30
                           and 0 < (today - last).days <= (today - first).days <= 365)
        except (TypeError, ValueError):
            valid_dates = False
        if (not valid_dates or not isinstance(account, str)
                or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", account, re.ASCII)
                or self.live_trading_enabled or not self.session_reused
                or not self.read_only_transport_enabled or self.session is None
                or self.account_data is None or self._readonly_history_used
                or self.account_numbers().count(account) != 1):
            raise FirstradeSafetyError("Firstrade history read scope unavailable.")
        from firstrade import urls
        self._readonly_history_used = True
        self._readonly_history_url = urls.account_history(account, "cust", [start, end])
        try:
            return self.account_data.get_account_history(account, "cust", [start, end])
        except FirstradeCachedSessionError:
            raise
        except Exception:
            raise FirstradeCachedSessionError("read_invalid_payload", stage="account_read") from None
        finally:
            self._readonly_history_url = None

    def close(self) -> None:
        self._readonly_history_url = None
        self.read_only_history_response_bytes = None
        session, self.session = self.session, None
        self.account_data = None
        self.session_reused = False
        self.read_only_transport_enabled = False
        if session is not None:
            session.session.close()

    def _build_session(
        self, session_factory: Callable[..., Any], cookie_dir: Path, *, debug: bool | None = None,
    ) -> Any:
        # SDK construction with debug=True mutates process-wide logging state.
        # Serialize that mutation with renewal's temporary suppression scope.
        with _HTTP_DEBUG_LOCK:
            return session_factory(
                username=self.credentials.username,
                password=self.credentials.password,
                pin=self.credentials.pin,
                email=self.credentials.email,
                phone=self.credentials.phone,
                mfa_secret=self.credentials.mfa_secret,
                profile_path=str(cookie_dir),
                debug=self.credentials.debug if debug is None else debug,
            )

    def _session_cache_path(self, cookie_dir: Path) -> Path:
        return cookie_dir / f"ft_session_{self._session_cache_identity()}.json"

    def _load_read_only_session_cache(self, cookie_dir: Path) -> dict[str, Any] | None:
        if not self.credentials.persist_session_cache and self._session_cache_store is None:
            return self._load_session_cache(cookie_dir)
        try:
            store = self._session_state_store()
        except Exception:
            raise FirstradeCachedSessionError("cache_config_error") from None
        if store is None:
            raise FirstradeCachedSessionError("cache_config_error")
        try:
            payload = store.read_json(self._session_state_key())
        except Exception:
            raise FirstradeCachedSessionError("cache_read_failed") from None
        if payload is None:
            raise FirstradeCachedSessionError("cache_missing")
        if not self._is_valid_session_cache_payload(payload):
            try:
                saved_at = float(payload.get("saved_at") or 0.0)
            except (AttributeError, TypeError, ValueError):
                saved_at = 0.0
            if isfinite(saved_at) and saved_at > 0 and not 0 <= time() - saved_at <= max(
                1, int(self.credentials.session_cache_ttl_seconds or 1)
            ):
                raise FirstradeCachedSessionError("cache_stale")
            raise FirstradeCachedSessionError("cache_invalid")
        return payload

    def _load_session_cache(
        self, cookie_dir: Path, *, prefer_shared: bool = False
    ) -> dict[str, Any] | None:
        local_payload: dict[str, Any] | None = None
        path = self._session_cache_path(cookie_dir)
        try:
            candidate = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            candidate = None
        if self._is_valid_session_cache_payload(candidate):
            local_payload = candidate
        if not prefer_shared and local_payload is not None:
            return local_payload
        store = self._session_state_store()
        persisted_payload: dict[str, Any] | None = None
        if store is not None:
            try:
                candidate = store.read_json(self._session_state_key())
            except Exception:
                candidate = None
            if self._is_valid_session_cache_payload(candidate):
                persisted_payload = candidate
        if persisted_payload is not None and local_payload is not None:
            return (
                persisted_payload
                if float(persisted_payload.get("saved_at") or 0.0)
                >= float(local_payload.get("saved_at") or 0.0)
                else local_payload
            )
        return persisted_payload if persisted_payload is not None else local_payload

    def _is_valid_session_cache_payload(self, payload: Any) -> bool:
        if not isinstance(payload, dict):
            return False
        try:
            saved_at = float(payload.get("saved_at") or 0.0)
        except (TypeError, ValueError):
            return False
        ttl = max(1, int(self.credentials.session_cache_ttl_seconds or 1))
        age = time() - saved_at
        if not isfinite(saved_at) or saved_at <= 0.0 or not 0 <= age <= ttl:
            return False
        return all(isinstance(payload.get(key), str) and payload[key].strip() for key in ("ftat", "sid"))

    def _try_cached_session(
        self,
        session: Any,
        *,
        account_data_factory: Callable[[Any], Any],
        cookie_dir: Path,
        prefer_shared: bool = False,
        persist_refresh: bool = True,
    ) -> bool:
        payload = self._load_session_cache(cookie_dir, prefer_shared=prefer_shared)
        if not payload:
            return False
        try:
            from firstrade import urls

            if hasattr(session, "build_session_from_tokens"):
                session.build_session_from_tokens(payload)
            else:
                session.session.headers.update(urls.session_headers())
                session.session.headers["access-token"] = str(
                    payload.get("access-token") or urls.access_token()
                )
                session.session.headers["ftat"] = str(payload["ftat"])
                session.session.headers["sid"] = str(payload["sid"])
                cookies = payload.get("cookies")
                if isinstance(cookies, dict) and hasattr(session.session, "cookies"):
                    session.session.cookies.update(cookies)
            account_data = account_data_factory(session)
        except Exception as exc:
            is_transient_error = (
                isinstance(exc, (TimeoutError, ConnectionError, OSError))
                or (
                    isinstance(exc, FirstradeCachedSessionError)
                    and exc.reason_code in {"read_timeout", "read_network_error"}
                )
                or type(exc).__module__.split(".", 1)[0] in {"requests", "urllib3"}
            )
            if (
                not prefer_shared
                and persist_refresh
                and not is_transient_error
            ):
                try:
                    self._session_cache_path(cookie_dir).unlink()
                except OSError:
                    pass
            return False
        self.session = session
        self.account_data = account_data
        self.session_reused = True
        if persist_refresh:
            self._save_session_cache(cookie_dir)
        return True

    def _save_session_cache(self, cookie_dir: Path) -> None:
        if not self.credentials.reuse_session or self.session is None:
            return
        session_obj = getattr(self.session, "session", None)
        headers = getattr(session_obj, "headers", {}) or {}
        cookies = {}
        if hasattr(session_obj, "cookies"):
            try:
                cookies = session_obj.cookies.get_dict()
            except Exception:
                cookies = {}
        payload = {
            "access-token": headers.get("access-token"),
            "ftat": headers.get("ftat"),
            "sid": headers.get("sid"),
            "cookies": cookies,
            "saved_at": time(),
        }
        if not payload["ftat"] or not payload["sid"]:
            return
        try:
            self._session_cache_path(cookie_dir).write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass
        store = self._session_state_store()
        if store is None:
            return
        try:
            store.write_json(self._session_state_key(), payload)
        except Exception:
            return

    def save_verified_session_cache(self) -> None:
        """Persist a validated forced-login session; fail closed on shared-store failure."""
        if not self.credentials.reuse_session or not self.credentials.persist_session_cache or self.session is None:
            raise FirstradeSafetyError("Validated session cache is unavailable.")
        session_obj = getattr(self.session, "session", None)
        headers = getattr(session_obj, "headers", {}) or {}
        cookies = {}
        if hasattr(session_obj, "cookies"):
            try:
                cookies = session_obj.cookies.get_dict()
            except Exception:
                cookies = {}
        payload = {
            "access-token": headers.get("access-token"),
            "ftat": headers.get("ftat"),
            "sid": headers.get("sid"),
            "cookies": cookies,
            "saved_at": time(),
        }
        if any(not isinstance(payload[key], str) or not payload[key].strip()
               for key in ("access-token", "ftat", "sid")):
            raise FirstradeSafetyError("Validated session cache is unavailable.")
        try:
            store = self._session_state_store()
            if store is None or store.write_json(self._session_state_key(), payload) is not True:
                raise FirstradeSafetyError("Validated session cache is unavailable.")
        except Exception:
            raise FirstradeSafetyError("Validated session cache is unavailable.") from None
        try:
            self._session_cache_path(Path(self.credentials.cookie_dir)).write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def _session_state_store(self) -> GcsStateStore | None:
        if self._session_cache_store is not None:
            return self._session_cache_store
        if not self.credentials.persist_session_cache or not self.credentials.gcs_state_bucket:
            return None
        return GcsStateStore(
            bucket=self.credentials.gcs_state_bucket,
            prefix=self.credentials.gcs_state_prefix,
        )

    def _session_state_key(self) -> str:
        return f"sessions/{self._session_cache_identity()}/latest.json"

    def _session_cache_identity(self) -> str:
        username = str(self.credentials.username or "").strip().lower()
        if not username:
            return "unknown"
        return sha256(username.encode("utf-8")).hexdigest()[:16]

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

    def list_account_summaries(self) -> list[dict[str, Any]]:
        _, account_data = self.require_connected()
        balances = dict(getattr(account_data, "account_balances", {}) or {})
        return [
            {
                "account": mask_account_id(account),
                "total_value": balances.get(account),
            }
            for account in self.account_numbers()
        ]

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

    def get_positions(self, account: str) -> dict[str, Any]:
        _, account_data = self.require_connected()
        return dict(account_data.get_positions(account))

    def get_orders(self, account: str, *, per_page: int = 0) -> list[dict[str, Any]]:
        _, account_data = self.require_connected()
        payload = account_data.get_orders(account, per_page=per_page)
        if isinstance(payload, dict):
            for key in ("items", "orders", "data", "result"):
                value = payload.get(key)
                if isinstance(value, list):
                    payload = value
                    break
        if not isinstance(payload, list) or any(not isinstance(row, dict) for row in payload):
            raise FirstradePlatformError("Firstrade returned an invalid order response.")
        return [dict(row) for row in payload]

    def get_order_status(self, account: str, order_id: str) -> dict[str, Any] | None:
        from collections.abc import Mapping

        normalized_order_id = str(order_id or "").strip()
        if not normalized_order_id:
            return None
        for row in self.get_orders(account):
            if not _payload_contains_order_id(row, normalized_order_id):
                continue
            status = _first_text_from_payload(
                row,
                "status",
                "order_status",
                "state",
                "status_description",
                "description",
            )
            def execution_field(payload: Any, candidate_key: str) -> tuple[bool, Any]:
                # Keep the original value: flattening erases empty containers.
                if isinstance(payload, Mapping):
                    for key, value in payload.items():
                        if _sanitize_payload_key(str(key).rsplit(".", 1)[-1]) == candidate_key:
                            return True, value
                        present, found = execution_field(value, candidate_key)
                        if present:
                            return True, found
                elif isinstance(payload, list):
                    for item in payload:
                        present, found = execution_field(item, candidate_key)
                        if present:
                            return True, found
                return False, None

            def execution_number(*candidate_keys: str) -> float | None:
                # Field precedence must not depend on SDK dictionary order.
                # Explicit zero or invalid execution values must not fall
                # through to a conflicting, larger alternative.
                for key in candidate_keys:
                    present, value = execution_field(row, _sanitize_payload_key(key))
                    if present and value is not None:
                        return float_or_none(value)
                return None

            executed_qty = execution_number(
                "executed_qty",
                "executed_quantity",
                "filled_quantity",
                "filled_qty",
                "filled",
                "filled_shares",
                "executed_shares",
                "quantity_filled",
            )
            executed_price = execution_number(
                "executed_price",
                "average_fill_price",
                "avg_fill_price",
                "avg_price",
                "average_price",
                "fill_price",
                "filled_price",
            )
            return {
                "status": status or "",
                "executed_qty": max(0.0, float(executed_qty or 0.0)),
                "executed_price": max(0.0, float(executed_price or 0.0)),
                "broker_order_id": normalized_order_id,
                "raw_payload": dict(row),
            }
        return None

    def get_quote(self, account: str, symbol: str) -> dict[str, Any]:
        session, _ = self.require_connected()
        quote_factory = self._quote_factory
        if quote_factory is None:
            from firstrade.symbols import SymbolQuote

            quote_factory = SymbolQuote
        quote = quote_factory(session, account, symbol.upper())
        return {
            "symbol": getattr(quote, "symbol", symbol.upper()),
            "last": getattr(quote, "last", None),
            "bid": getattr(quote, "bid", None),
            "ask": getattr(quote, "ask", None),
            "quote_time": getattr(quote, "quote_time", None),
            "last_trade_time": getattr(quote, "last_trade_time", None),
            "company_name": getattr(quote, "company_name", None),
            "exchange": getattr(quote, "exchange", None),
            "is_fractional": getattr(quote, "is_fractional", None),
            "realtime": getattr(quote, "realtime", None),
        }

    def get_ohlc(self, symbol: str, range_: str = "1d") -> list[tuple[Any, ...]]:
        session, _ = self.require_connected()
        ohlc_factory = self._ohlc_factory
        if ohlc_factory is None:
            from firstrade.symbols import SymbolOHLC

            ohlc_factory = SymbolOHLC
        ohlc = ohlc_factory(session, symbol.upper(), range_)
        return list(getattr(ohlc, "candles", []))

    def place_stock_order(
        self,
        request: StockOrderRequest,
        *,
        dry_run: bool = True,
        explicit_live_ack: bool = False,
    ) -> dict[str, Any]:
        validate_stock_order(
            request,
            dry_run=dry_run,
            live_trading_enabled=self.live_trading_enabled,
            explicit_live_ack=explicit_live_ack,
        )
        session, _ = self.require_connected()
        order_factory = self._order_factory
        if order_factory is None:
            from firstrade.order import Duration, Order, OrderType, PriceType
        else:
            from firstrade.order import Duration, OrderType, PriceType
            Order = order_factory

        price_type = {
            "market": PriceType.MARKET,
            "limit": PriceType.LIMIT,
            "stop": PriceType.STOP,
            "stop_limit": PriceType.STOP_LIMIT,
        }[request.price_type.lower()]
        duration = {
            "day": Duration.DAY,
            "day_ext": Duration.DAY_EXT,
            "overnight": Duration.OVERNIGHT,
            "gt90": Duration.GT90,
        }[request.duration.lower()]
        order_type = {
            "buy": OrderType.BUY,
            "sell": OrderType.SELL,
        }[request.side.lower()]

        order = Order(session)
        notional = request.notional_usd is not None
        price = float(request.notional_usd if notional else (request.limit_price or 0.0))
        return dict(
            order.place_order(
                account=request.account,
                symbol=request.symbol.upper(),
                price_type=price_type,
                order_type=order_type,
                duration=duration,
                quantity=int(request.quantity or 0),
                price=price,
                stop_price=request.stop_price,
                dry_run=dry_run,
                notional=notional,
            )
        )


def _sanitize_payload_key(value: Any) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _first_payload_value(payload: Any, *candidate_keys: str) -> Any:
    flattened = flatten_values(payload)
    candidates = {_sanitize_payload_key(key) for key in candidate_keys}
    for key, value in flattened.items():
        if _sanitize_payload_key(key.rsplit(".", 1)[-1]) in candidates:
            return value
    return None


def _first_text_from_payload(payload: Any, *candidate_keys: str) -> str | None:
    value = _first_payload_value(payload, *candidate_keys)
    text = str(value or "").strip()
    return text or None


def _first_numeric_from_payload(payload: Any, *candidate_keys: str) -> float | None:
    return float_or_none(_first_payload_value(payload, *candidate_keys))


def _payload_contains_order_id(payload: Any, order_id: str) -> bool:
    normalized_order_id = str(order_id or "").strip()
    if not normalized_order_id:
        return False
    for key, value in flatten_values(payload).items():
        key_normalized = _sanitize_payload_key(key)
        if "order" not in key_normalized:
            continue
        if not any(token in key_normalized for token in ("id", "number", "orderno")):
            continue
        if str(value or "").strip() == normalized_order_id:
            return True
    return False
