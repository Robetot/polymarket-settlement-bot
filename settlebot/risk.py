"""Bet sizing caps."""
from __future__ import annotations


def bet_budget(risk: dict, *, open_total: float, open_event: float, open_family: float) -> float:
    """USD available for one new bet after every cap (bankroll_usd is current equity)."""
    bank = risk["bankroll_usd"]
    caps = [
        bank * risk["max_bet_fraction"],
        risk["max_bet_usd"],
        bank * risk["max_event_fraction"] - open_event,
        bank * risk["max_family_fraction"] - open_family,
        bank * risk["max_open_fraction"] - open_total,
    ]
    return max(0.0, min(caps))
