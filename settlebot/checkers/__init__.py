from __future__ import annotations

from .base import Checker, Status, Verdict
from .central_bank import CentralBankChecker
from .crypto import CryptoChecker
from .esports import EsportsChecker
from .news import NewsChecker
from .sports import SportsChecker

REGISTRY = {
    "crypto": CryptoChecker,
    "sports": SportsChecker,
    "esports": EsportsChecker,
    "central_bank": CentralBankChecker,
    "news": NewsChecker,  # experimental, off by default
}


def build_checkers(cfg: dict) -> list[Checker]:
    out = []
    for name, cls in REGISTRY.items():
        c = cfg.get(name, {})
        if c.get("enabled", True):
            out.append(cls(c))
    return out


__all__ = ["Checker", "Status", "Verdict", "build_checkers", "REGISTRY"]
