"""Configuration: TOML file merged over safe defaults."""
from __future__ import annotations

import copy
import os
import tomllib
from dataclasses import dataclass, field
from typing import Any

DEFAULTS: dict[str, Any] = {
    "mode": "paper",  # paper only; no live order code exists in this project
    "db_path": "data/settlebot.db",
    "log_level": "INFO",
    "scan_interval_sec": 120,
    "manage_interval_sec": 60,  # match resting orders, run exits, settle resolved markets
    "api": {
        "gamma_url": "https://gamma-api.polymarket.com",
        "clob_url": "https://clob.polymarket.com",
        "timeout_sec": 15,
        "page_size": 100,  # Gamma returns at most 100 rows per page
        "max_pages": 40,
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


def load_config(path: str | None) -> Config:
    data: dict = {}
    if path:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    raw = _merge(DEFAULTS, data)
    if raw.get("mode") != "paper":
        raise SystemExit("Only mode = 'paper' is supported. This bot never places real orders.")
    env_db = os.environ.get("SETTLEBOT_DB")
    if env_db:
        raw["db_path"] = env_db
    return Config(raw)
