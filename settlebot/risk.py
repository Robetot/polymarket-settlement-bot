"""Bet sizing and paper fills against the live ask book."""
from __future__ import annotations

from .fees import taker_fee
from .ledger import Fill
from .polymarket import Market, OrderBook


def bet_budget(risk: dict, *, open_total: float, open_event: float, open_family: float) -> float:
    """USD available for one new bet after every cap."""
    bank = risk["bankroll_usd"]
    caps = [
        bank * risk["max_bet_fraction"],
        risk["max_bet_usd"],
        bank * risk["max_event_fraction"] - open_event,
        bank * risk["max_family_fraction"] - open_family,
        bank * risk["max_open_fraction"] - open_total,
    ]
    return max(0.0, min(caps))


def simulate_fill(book: OrderBook, market: Market, budget_usd: float, max_price: float,
                  fee_cfg: dict) -> Fill | None:
    """Walk asks from the best price up to max_price, spending at most budget_usd incl. fees.

    Fills at the real ask prices shown in the book (taker), so the ledger reflects what a
    marketable limit order would have paid at that moment.
    """
    spent = fee_total = shares_total = 0.0
    levels: list[tuple[float, float]] = []
    for lvl in book.asks:
        if lvl.price > max_price + 1e-9:
            break
        per_share_fee = taker_fee(1.0, lvl.price, market.fees_enabled, market.fee_schedule,
                                  fee_cfg["default_rate"], fee_cfg["default_exponent"])
        unit = lvl.price + per_share_fee
        room = budget_usd - spent - fee_total
        if room <= 0:
            break
        take = min(lvl.size, room / unit)
        take = float(int(take * 100) / 100)  # whole cents of a share
        if take <= 0:
            break
        fee = taker_fee(take, lvl.price, market.fees_enabled, market.fee_schedule,
                        fee_cfg["default_rate"], fee_cfg["default_exponent"])
        spent += take * lvl.price
        fee_total += fee
        shares_total += take
        levels.append((lvl.price, take))
    if shares_total <= 0:
        return None
    if market.min_size and shares_total < market.min_size:
        return None
    return Fill(shares=round(shares_total, 2), avg_price=spent / shares_total, cost=round(spent, 6),
                fee=round(fee_total, 5), levels=levels)


def edge_after_fees(fill: Fill) -> float:
    """Profit per share if the outcome wins: 1 - avg price - fee per share."""
    return 1.0 - fill.avg_price - fill.fee / fill.shares
