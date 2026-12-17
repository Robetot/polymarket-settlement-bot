"""Polymarket taker fee model.

Docs (Trading > Fees): fee = C * feeRate * p * (1 - p), rounded to 5 decimals, charged
to takers only. Gamma exposes the per-market schedule as
feeSchedule = {"rate": 0.05, "exponent": 1, "takerOnly": true, ...}; we apply
fee = C * rate * (p * (1 - p)) ** exponent, which equals the docs formula at exponent 1.
"""
from __future__ import annotations


def taker_fee(shares: float, price: float, fees_enabled: bool, schedule: dict | None,
              default_rate: float = 0.05, default_exponent: float = 1) -> float:
    if not fees_enabled or shares <= 0:
        return 0.0
    rate = default_rate
    exponent = default_exponent
    if isinstance(schedule, dict):
        rate = float(schedule.get("rate", rate))
        exponent = float(schedule.get("exponent", exponent))
    fee = shares * rate * (price * (1.0 - price)) ** exponent
    return round(fee, 5)
