"""Firstrade session of the portfolio job. Run as python -m scripts.start_portfolio ROLE."""

from datetime import timedelta
import json
import os

from firstrade.account import FTSession
from quant_platform_kit.cloud.gcp_provider import GcpObjectStore
from quant_platform_kit.portfolio_book import job
from quant_platform_kit.portfolio_book.signal_inputs import daily_rows

from firstrade_platform.application.portfolio_broker import PortfolioBroker, Settings, closes
from scripts.probe_portfolio_broker import _readonly, probe


def adapter(cfg):
    return Settings(**{k: v for k, v in cfg.adapter.items() if k != "account"})


def session(cfg):
    """The session renewal keeps the stored login alive. The job reads it, never logs in and can only read."""
    tokens = json.loads(GcpObjectStore(os.environ["GCP_PROJECT_ID"]).read_text(cfg.login))
    if not all(tokens.get(k) for k in ("access-token", "ftat", "sid")):
        raise ValueError("login")
    firstrade = FTSession()
    firstrade.session.trust_env = False
    firstrade.build_session_from_tokens(tokens)
    return _readonly(firstrade, {})


def connect(cfg, settings, state):
    history = job.secret(cfg.history_secret)
    return PortfolioBroker(session(cfg), cfg.adapter["account"], settings, now=job.now,
                           daily=lambda symbol, day: daily_rows(symbol, day - timedelta(days=14), day, history))


def check(cfg, settings, funds, report):
    probe(session(cfg), cfg.adapter["account"], settings, funds, {}, report)


if __name__ == "__main__":
    job.main(job.Platform("firstrade", adapter, connect, closes, check))
