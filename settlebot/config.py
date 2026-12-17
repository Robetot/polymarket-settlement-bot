"""Configuration: TOML file merged over safe defaults."""
from __future__ import annotations

import copy
import math
import os
import tomllib
from dataclasses import dataclass, field
from typing import Any

DEFAULTS: dict[str, Any] = {
    "mode": "paper",  # paper only; no live order code exists in this project
    "db_path": "data/settlebot.db",
    "observation_retention_days": 30,  # older scan observations are deleted; 0 = keep forever
    "log_level": "INFO",
    "scan_interval_sec": 120,
    "manage_interval_sec": 60,  # match resting orders, run exits, settle resolved markets
    "api": {
        "gamma_url": "https://gamma-api.polymarket.com",
        "clob_url": "https://clob.polymarket.com",
        "timeout_sec": 15,
        "page_size": 100,  # Gamma's keyset pages hold at most 100 markets
        "max_pages": 300,  # up to 30,000 markets per scan (live run #3 found more than 10,000 in the window)
    },
    "scan": {
        # Markets whose endDate is within [now - lookback_hours, now + horizon_hours].
        # Markets past endDate but not yet resolved are often the cleanest "decided" ones.
        "horizon_hours": 24,
        "lookback_hours": 48,
        "min_price": 0.985,   # best ask must be >= this
        "max_price": 0.998,   # never pay more than this per share
        "min_liquidity": 1000.0,
    },
    "rules": {
        "red_flag_phrases": [
            "at the sole discretion",
            "at its discretion",
            "consensus of credible reporting",
            "credible reporting",
            "subjective",
            "may be resolved at",
            "ambiguous",
            "clarification",
        ],
        "skip_uma_statuses": ["disputed", "challenged"],
        "max_resolution_lag_hours": 72,  # skip if endDate passed more than this long ago
        # News markets always say "consensus of credible reporting"; their checker handles that risk.
        "red_flag_exempt_families": ["news"],
    },
    "risk": {
        "bankroll_usd": 1000.0,
        "max_bet_fraction": 0.02,     # per-bet cap as a fraction of bankroll
        "max_bet_usd": 50.0,          # hard per-bet cap
        "min_bet_usd": 5.0,
        "max_event_fraction": 0.04,   # cap across markets in one event
        "max_family_fraction": 0.10,  # cap per checker family (e.g. all crypto bets together)
        "max_open_fraction": 0.50,    # cap on total open exposure
        "min_edge_after_fees": 0.001, # (1 - price) - fee per share must beat this
        # Smaller caps for weaker evidence (fraction of bankroll across the whole family).
        "family_fraction_overrides": {"news": 0.03},
    },
    "entry": {
        # taker: cross the spread now (FAK = fill what's there, cancel the rest), paying the taker fee.
        # maker: rest a post-only bid one tick above the best bid (no fee) for maker_ttl_min minutes.
        "mode": "taker",
        "slippage_ticks": 0,          # how many ticks above the best ask a taker order may pay
        "taker_tif": "FAK",           # FAK or FOK
        "maker_ttl_min": 60,
    },
    "exit": {
        "recheck_sec": 600,           # re-run the result check on held positions this often
        "emergency_min_price": 0.50,  # on a dispute or contradicting source, sell down to this bid
        "take_profit_bid": 0,         # >0: sell early when the best bid reaches this (e.g. 0.999)
    },
    "exchange": {
        # Share of each shrink in the queue ahead of a resting order that counts as trades
        # (the rest is treated as cancels). Lower = more conservative maker fills.
        "queue_credit": 0.5,
    },
    "fees": {
        # Polymarket taker fee: shares * rate * (p * (1 - p)) ** exponent, rounded to 5 dp.
        # Used when a market has fees enabled but no feeSchedule.
        "default_rate": 0.05,
        "default_exponent": 1,
    },
    "checkers": {
        "crypto": {
            "enabled": True,
            "klines_url": "https://data-api.binance.vision/api/v3/klines",
            # Touch markets: only count a touch if price went at least this far past the line.
            "touch_buffer_pct": 0.0,
        },
        "sports": {
            "enabled": True,
            "espn_url": "https://site.api.espn.com/apis/site/v2/sports",
        },
        "esports": {
            "enabled": True,
            "pandascore_url": "https://api.pandascore.co",
            "pandascore_token_env": "PANDASCORE_TOKEN",
        },
        "central_bank": {
            "enabled": True,
            "fed_rss": "https://www.federalreserve.gov/feeds/press_monetary.xml",
            "ecb_rss": "https://www.ecb.europa.eu/rss/press.html",
            "boe_rss": "https://www.bankofengland.co.uk/rss/news",
            "boj_statement_base": "https://www.boj.or.jp/en/mopo/mpmdeci",
        },
        "news": {
            # EXPERIMENTAL and off: confirms only the status-quo side of deadline markets
            # (ceasefire holds / thing did not happen) from the absence of news in GDELT.
            "enabled": False,
            "gdelt_url": "https://api.gdeltproject.org/api/v2/doc/doc",
            "grace_hours": 12,
            "lookback_days": 7,
            "allowed_domains": ["reuters.com", "apnews.com", "bbc.co.uk", "bbc.com", "aljazeera.com",
                                "nytimes.com", "washingtonpost.com", "ft.com", "bloomberg.com"],
            "topics": [
                {"match": "ceasefire|truce", "break_terms": [
                    "ceasefire collapse", "ceasefire violated", "ceasefire broken", "airstrike", "airstrikes",
                    "missile strike", "resumed fighting", "attack"]},
            ],
        },
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class Config:
    raw: dict = field(default_factory=lambda: copy.deepcopy(DEFAULTS))

    def __getitem__(self, key: str) -> Any:
        return self.raw[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.raw.get(key, default)


class ConfigError(SystemExit):
    """Bad config: the bot refuses to start and says which key is wrong."""


def _num(raw: dict, path: str, *, lo: float | None = None, hi: float | None = None,
         lo_open: bool = False, hi_open: bool = False, integer: bool = False) -> None:
    keys = path.split(".")
    v: Any = raw
    for k in keys:
        if not isinstance(v, dict) or k not in v:
            raise ConfigError(f"config: missing {path}")
        v = v[k]
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ConfigError(f"config: {path} must be a number, got {v!r}")
    if not math.isfinite(v):
        raise ConfigError(f"config: {path} must be finite, got {v!r}")
    if integer and int(v) != v:
        raise ConfigError(f"config: {path} must be a whole number, got {v!r}")
    if lo is not None and (v <= lo if lo_open else v < lo):
        raise ConfigError(f"config: {path} must be {'>' if lo_open else '>='} {lo}, got {v!r}")
    if hi is not None and (v >= hi if hi_open else v > hi):
        raise ConfigError(f"config: {path} must be {'<' if hi_open else '<='} {hi}, got {v!r}")


def _https(raw: dict, path: str, v: Any) -> None:
    if not isinstance(v, str) or not v.lower().startswith("https://") or len(v) <= len("https://"):
        raise ConfigError(f"config: {path} must be an https:// URL, got {v!r}")


def validate(raw: dict) -> None:
    """Reject configs that would make the bot misbehave instead of failing later in the loop."""
    if raw.get("mode") != "paper":
        raise ConfigError("Only mode = 'paper' is supported. This bot never places real orders.")
    if not isinstance(raw.get("db_path"), str) or not raw["db_path"]:
        raise ConfigError("config: db_path must be a non-empty string")
    for p in ("scan_interval_sec", "manage_interval_sec", "api.timeout_sec"):
        _num(raw, p, lo=0, lo_open=True)
    _num(raw, "observation_retention_days", lo=0)
    _num(raw, "api.page_size", lo=1, hi=500, integer=True)
    _num(raw, "api.max_pages", lo=1, hi=1000, integer=True)
    _num(raw, "scan.horizon_hours", lo=0)
    _num(raw, "scan.lookback_hours", lo=0)
    _num(raw, "scan.min_price", lo=0, hi=1, lo_open=True, hi_open=True)
    _num(raw, "scan.max_price", lo=0, hi=1, lo_open=True, hi_open=True)
    if raw["scan"]["min_price"] > raw["scan"]["max_price"]:
        raise ConfigError("config: scan.min_price must be <= scan.max_price")
    _num(raw, "scan.min_liquidity", lo=0)
    _num(raw, "rules.max_resolution_lag_hours", lo=0)
    _num(raw, "risk.bankroll_usd", lo=0, lo_open=True)
    for p in ("max_bet_fraction", "max_event_fraction", "max_family_fraction", "max_open_fraction"):
        _num(raw, f"risk.{p}", lo=0, hi=1, lo_open=True)
    _num(raw, "risk.max_bet_usd", lo=0, lo_open=True)
    _num(raw, "risk.min_bet_usd", lo=0)
    if raw["risk"]["min_bet_usd"] > raw["risk"]["max_bet_usd"]:
        raise ConfigError("config: risk.min_bet_usd must be <= risk.max_bet_usd")
    _num(raw, "risk.min_edge_after_fees", lo=0, hi=1)
    ov = raw["risk"].get("family_fraction_overrides", {})
    if not isinstance(ov, dict):
        raise ConfigError("config: risk.family_fraction_overrides must be a table")
    for k in ov:
        _num(raw, f"risk.family_fraction_overrides.{k}", lo=0, hi=1)
    if raw["entry"].get("mode") not in ("taker", "maker"):
        raise ConfigError(f"config: entry.mode must be 'taker' or 'maker', got {raw['entry'].get('mode')!r}")
    if str(raw["entry"].get("taker_tif", "")).upper() not in ("FAK", "FOK"):
        raise ConfigError(f"config: entry.taker_tif must be 'FAK' or 'FOK', got {raw['entry'].get('taker_tif')!r}")
    _num(raw, "entry.slippage_ticks", lo=0, hi=100, integer=True)
    _num(raw, "entry.maker_ttl_min", lo=0, lo_open=True)
    _num(raw, "exit.recheck_sec", lo=0, lo_open=True)
    _num(raw, "exit.emergency_min_price", lo=0, hi=1, hi_open=True)
    _num(raw, "exit.take_profit_bid", lo=0, hi=1)
    _num(raw, "exchange.queue_credit", lo=0, hi=1)
    _num(raw, "fees.default_rate", lo=0, hi=1)
    _num(raw, "fees.default_exponent", lo=0, hi=10)
    _https(raw, "api.gamma_url", raw["api"]["gamma_url"])
    _https(raw, "api.clob_url", raw["api"]["clob_url"])
    for fam, c in raw.get("checkers", {}).items():
        if not isinstance(c, dict):
            raise ConfigError(f"config: checkers.{fam} must be a table")
        if "enabled" in c and not isinstance(c["enabled"], bool):
            raise ConfigError(f"config: checkers.{fam}.enabled must be true or false")
        for k, v in c.items():
            if k.endswith("_url") or k.endswith("_rss") or k.endswith("_base"):
                _https(raw, f"checkers.{fam}.{k}", v)
    # The PandaScore token is sent with every esports request, so only its real host may receive it.
    es = raw.get("checkers", {}).get("esports", {})
    if es.get("pandascore_url"):
        from urllib.parse import urlsplit
        host = (urlsplit(es["pandascore_url"]).hostname or "").lower()
        if host != "api.pandascore.co":
            raise ConfigError("config: checkers.esports.pandascore_url must be https://api.pandascore.co "
                              "(the API token is sent to it)")


def load_config(path: str | None) -> Config:
    data: dict = {}
    if path:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    raw = _merge(DEFAULTS, data)
    env_db = os.environ.get("SETTLEBOT_DB")
    if env_db:
        raw["db_path"] = env_db
    validate(raw)
    return Config(raw)
