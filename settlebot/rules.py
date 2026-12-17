"""Rules filter: cheap checks that drop a market before any outside source is called."""
from __future__ import annotations

from datetime import datetime, timedelta

from .polymarket import Market


def candidate_outcome(m: Market, min_price: float, max_price: float) -> tuple[int, str] | None:
    """Pick the outcome whose price sits in the 98.5c+ band.

    Gamma's bestAsk is for the first outcome (index 0). For other outcomes the ask is
    approximated as 1 - bestBid; the live CLOB book is checked before any fill anyway.
    """
    if len(m.outcomes) != 2 or len(m.token_ids) != 2:
        return None
    asks: list[float | None] = [m.best_ask, (1.0 - m.best_bid) if m.best_bid is not None else None]
    for i, a in enumerate(asks):
        if a is None and m.outcome_prices:
            a = m.outcome_prices[i]
        if a is not None and min_price <= a <= max_price:
            return i, m.outcomes[i]
    return None


def check_rules(m: Market, now: datetime, cfg: dict, scan_cfg: dict, family: str | None = None) -> str | None:
    """Return a skip reason, or None if the market passes."""
    if m.closed or not m.active:
        return "not active"
    if not m.accepting_orders:
        return "not accepting orders"
    if m.end_date is None:
        return "no end date"
    if m.end_date > now + timedelta(hours=scan_cfg["horizon_hours"]):
        return "settles beyond horizon"
    if m.end_date < now - timedelta(hours=cfg["max_resolution_lag_hours"]):
        return "end date long past (resolution stuck?)"
    if m.liquidity < scan_cfg["min_liquidity"]:
        return "liquidity below minimum"
    bad = set(cfg["skip_uma_statuses"])
    if any(s in bad for s in m.uma_statuses):
        return f"resolution dispute ({','.join(m.uma_statuses)})"
    if family in set(cfg.get("red_flag_exempt_families", [])):
        return None
    text = f"{m.question}\n{m.description}".lower()
    for phrase in cfg["red_flag_phrases"]:
        if phrase.lower() in text:
            return f"vague wording: '{phrase}'"
    return None
