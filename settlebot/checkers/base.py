"""Checker interface: does an outside, checkable source show the outcome already happened?"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from ..polymarket import Market


class Status(str, Enum):
    DECIDED = "decided"        # source shows the result; winner is set
    UNDECIDED = "undecided"    # source shows it has not happened yet
    UNKNOWN = "unknown"        # can't tell (parse failed, source down, ambiguous) -> never trade


@dataclass
class Verdict:
    status: Status
    winner: str | None = None
    evidence: str = ""

    @classmethod
    def unknown(cls, why: str) -> "Verdict":
        return cls(Status.UNKNOWN, None, why)

    @classmethod
    def undecided(cls, why: str) -> "Verdict":
        return cls(Status.UNDECIDED, None, why)

    @classmethod
    def decided(cls, winner: str, evidence: str) -> "Verdict":
        return cls(Status.DECIDED, winner, evidence)


class Checker:
    family = "base"

    def __init__(self, cfg: dict):
        self.cfg = cfg

    def matches(self, m: Market) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def check(self, m: Market, now: datetime) -> Verdict:  # pragma: no cover - interface
        raise NotImplementedError


def yes_no(m: Market) -> bool:
    return [o.lower() for o in m.outcomes] == ["yes", "no"]
