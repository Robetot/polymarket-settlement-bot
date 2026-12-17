"""One scan pass: find 98.5c+ markets settling soon, confirm they're decided, paper-buy."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from . import http
from .checkers import Checker, Status
from .ledger import Ledger
from .polymarket import Clob, Gamma, Market, utcnow, window
from .risk import bet_budget, edge_after_fees, simulate_fill
from .rules import candidate_outcome, check_rules

log = logging.getLogger(__name__)


@dataclass
class ScanResult:
    seen: int = 0
    in_band: int = 0
    traded: list[str] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)  # one per in-band market, for display


class Engine:
    def __init__(self, cfg, ledger: Ledger, gamma: Gamma, clob: Clob, checkers: list[Checker],
                 dry_run: bool = False):
        self.cfg = cfg
        self.ledger = ledger
        self.gamma = gamma
        self.clob = clob
        self.checkers = checkers
        self.dry_run = dry_run

    def _checker_for(self, m: Market) -> Checker | None:
        for c in self.checkers:
            try:
                if c.matches(m):
                    return c
            except Exception:  # a checker must never crash the scan
                log.exception("checker %s.matches failed on %s", c.family, m.id)
        return None

    def _note(self, res: ScanResult, m: Market, outcome, ask, family, decision, reason):
        res.rows.append({"market_id": m.id, "question": m.question, "outcome": outcome, "ask": ask,
                         "family": family, "decision": decision, "reason": reason})
        if not self.dry_run:
            self.ledger.observe(m, outcome, ask, family, decision, reason)

    def scan(self, now: datetime | None = None) -> ScanResult:
        now = now or utcnow()
        sc, rules, risk = self.cfg["scan"], self.cfg["rules"], self.cfg["risk"]
        start, end = window(now, sc["lookback_hours"], sc["horizon_hours"])
        markets = self.gamma.markets_ending_between(start, end)
        res = ScanResult(seen=len(markets))
        for m in markets:
            pick = candidate_outcome(m, sc["min_price"], sc["max_price"])
            if pick is None:
                continue
            res.in_band += 1
            idx, outcome = pick
            approx_ask = m.best_ask if idx == 0 else (1 - m.best_bid if m.best_bid is not None else None)

            if self.ledger.has_position(m.id):
                self._note(res, m, outcome, approx_ask, None, "skipped", "already holding")
                continue
            why = check_rules(m, now, rules, sc)
            if why:
                self._note(res, m, outcome, approx_ask, None, "skipped", why)
                continue
            checker = self._checker_for(m)
            if checker is None:
                self._note(res, m, outcome, approx_ask, None, "skipped", "no checker for this market type")
                continue
            try:
                v = checker.check(m, now)
            except Exception as e:
                log.exception("checker %s failed on %s", checker.family, m.id)
                self._note(res, m, outcome, approx_ask, checker.family, "skipped", f"checker error: {e}")
                continue
            if v.status != Status.DECIDED:
                self._note(res, m, outcome, approx_ask, checker.family, "skipped", f"{v.status.value}: {v.evidence}")
                continue
            if (v.winner or "").lower() != outcome.lower():
                self._note(res, m, outcome, approx_ask, checker.family, "skipped",
                           f"CONTRADICTION: source says {v.winner} won but market prices {outcome}: {v.evidence}")
                continue

            token = m.token_ids[idx]
            try:
                book = self.clob.book(token)
            except http.HttpError as e:
                self._note(res, m, outcome, approx_ask, checker.family, "skipped", f"order book error: {e}")
                continue
            if book.best_ask is None or book.best_ask > sc["max_price"]:
                self._note(res, m, outcome, book.best_ask, checker.family, "skipped",
                           f"live best ask {book.best_ask} above max {sc['max_price']}")
                continue
            budget = bet_budget(risk,
                                open_total=self.ledger.open_exposure(),
                                open_event=self.ledger.open_exposure(event_id=m.event_id) if m.event_id else 0.0,
                                open_family=self.ledger.open_exposure(family=checker.family))
            if budget < risk["min_bet_usd"]:
                self._note(res, m, outcome, book.best_ask, checker.family, "skipped",
                           f"risk caps leave ${budget:.2f} (< min bet)")
                continue
            fill = simulate_fill(book, m, budget, sc["max_price"], self.cfg["fees"])
            if fill is None or fill.cost + fill.fee < risk["min_bet_usd"]:
                self._note(res, m, outcome, book.best_ask, checker.family, "skipped", "not enough ask depth")
                continue
            edge = edge_after_fees(fill)
            if edge < risk["min_edge_after_fees"]:
                self._note(res, m, outcome, book.best_ask, checker.family, "skipped",
                           f"edge {edge:.4f}/share after fees below minimum")
                continue
            reason = (f"paper buy {fill.shares:g} @ {fill.avg_price:.4f} (fee {fill.fee:.5f}, "
                      f"edge {edge:.4f}/sh); {v.evidence}")
            if not self.dry_run:
                self.ledger.record_trade(market=m, outcome=outcome, token_id=token, family=checker.family,
                                         evidence=v.evidence, fill=fill, best_ask=book.best_ask)
            self._note(res, m, outcome, book.best_ask, checker.family, "traded", reason)
            res.traded.append(m.id)
            log.info("PAPER TRADE %s | %s | %s", m.question, outcome, reason)
        return res

    def settle(self) -> int:
        """Close open paper trades whose markets have resolved. Returns how many settled."""
        n = 0
        for t in self.ledger.open_trades():
            try:
                m = self.gamma.market(t["market_id"])
            except http.HttpError as e:
                log.warning("settle: market %s fetch failed: %s", t["market_id"], e)
                continue
            if m is None:
                continue
            res = m.resolved_outcome
            if res is None:
                continue
            self.ledger.settle(t["id"], res)
            n += 1
            log.info("SETTLED #%s %s -> %s", t["id"], t["question"], res)
        return n
