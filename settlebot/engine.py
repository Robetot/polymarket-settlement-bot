"""Trading loop: manage open orders and positions, settle resolved markets, then look for entries.

All orders go to the PaperExchange (simulated). The engine never calls an order endpoint.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import http
from .checkers import Checker, Status, Verdict
from .exchange import PaperExchange
from .fees import taker_fee
from .polymarket import Clob, Gamma, Market, OrderBook, utcnow, window
from .risk import bet_budget
from .rules import candidate_outcome, check_rules

log = logging.getLogger(__name__)


@dataclass
class ScanResult:
    seen: int = 0
    in_band: int = 0
    traded: list[str] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    errors: int = 0
    malformed: int = 0


@dataclass
class ManageResult:
    markets: int = 0
    fills: int = 0
    cancelled: int = 0
    exits: int = 0
    settled: int = 0
    errors: int = 0
    notes: list[str] = field(default_factory=list)


class Engine:
    def __init__(self, cfg, ex: PaperExchange, gamma: Gamma, clob: Clob, checkers: list[Checker],
                 dry_run: bool = False):
        self.cfg = cfg
        self.ex = ex
        self.gamma = gamma
        self.clob = clob
        self.checkers = checkers
        self.dry_run = dry_run
        self._verdicts: dict[str, tuple[datetime, Verdict]] = {}

    # ---------------------------------------------------------------- helpers
    def _checker_for(self, m: Market) -> Checker | None:
        for c in self.checkers:
            try:
                if c.matches(m):
                    return c
            except Exception:
                log.exception("checker %s.matches failed on %s", c.family, m.id)
        return None

    def _family_checker(self, family: str) -> Checker | None:
        return next((c for c in self.checkers if c.family == family), None)

    def _verdict(self, c: Checker, m: Market, now: datetime, max_age_sec: float = 0) -> Verdict:
        cached = self._verdicts.get(m.id)
        if cached and max_age_sec and (now - cached[0]).total_seconds() < max_age_sec:
            return cached[1]
        try:
            v = c.check(m, now)
        except http.HttpError as e:  # source down or bad data: not a bug, just no verdict this time
            log.warning("checker %s: source error on %s: %s", c.family, m.id, e)
            v = Verdict.unknown(f"checker error: {e}")
        except Exception as e:  # a bug in a checker: log the traceback, never trade on it
            log.exception("checker %s failed on %s", c.family, m.id)
            v = Verdict.unknown(f"checker error: {type(e).__name__}: {e}")
        self._verdicts[m.id] = (now, v)
        return v

    def _note(self, res: ScanResult, m: Market, outcome, ask, family, decision, reason):
        res.rows.append({"market_id": m.id, "question": m.question, "outcome": outcome, "ask": ask,
                         "family": family, "decision": decision, "reason": reason})
        if not self.dry_run:
            self.ex.observe(m, outcome, ask, family, decision, reason)

    def _fee_per_share(self, m: Market, price: float) -> float:
        f = self.cfg["fees"]
        return taker_fee(1.0, price, m.fees_enabled, m.fee_schedule, f["default_rate"], f["default_exponent"])

    def _budget(self, m: Market, family: str) -> float:
        risk = dict(self.cfg["risk"])
        risk["bankroll_usd"] = self.ex.equity()
        ov = (risk.get("family_fraction_overrides") or {}).get(family)
        if ov is not None:
            risk["max_family_fraction"] = ov
        return min(bet_budget(risk, open_total=self.ex.exposure(),
                              open_event=self.ex.exposure(event_id=m.event_id) if m.event_id else 0.0,
                              open_family=self.ex.exposure(family=family)),
                   self.ex.available_cash())

    # ------------------------------------------------------------------ cycle
    def cycle(self, now: datetime | None = None) -> tuple[ManageResult, ScanResult]:
        now = now or utcnow()
        return self.manage(now), self.scan(now)

    # ----------------------------------------------------------------- manage
    def manage(self, now: datetime | None = None) -> ManageResult:
        """Settle resolved markets, match resting orders, cancel stale entries, run exits."""
        now = now or utcnow()
        res = ManageResult()
        tokens: dict[str, set[str]] = {}
        for o in self.ex.open_orders():
            tokens.setdefault(o["market_id"], set()).add(o["token_id"])
        for p in self.ex.open_positions():
            tokens.setdefault(p["market_id"], set()).add(p["token_id"])
        for market_id, toks in tokens.items():
            res.markets += 1
            try:
                self._manage_one(market_id, toks, res, now)
            except Exception as e:  # one bad market must not stop the others being managed
                self.ex.rollback()  # never commit a half-applied fill or settlement
                res.errors += 1
                res.notes.append(f"{market_id}: manage failed: {type(e).__name__}: {e}")
                log.exception("manage failed on market %s", market_id)
        self.ex.forget_books({t for ts in tokens.values() for t in ts})
        self._prune_verdicts(now)
        return res

    def _manage_one(self, market_id: str, toks: set[str], res: ManageResult, now: datetime) -> None:
        try:
            m = self.gamma.market(market_id)
        except http.HttpError as e:
            res.errors += 1
            res.notes.append(f"{market_id}: market fetch failed: {e}")
            return
        if m is None:
            return
        resolved = m.resolved_outcome
        if resolved is not None:
            res.settled += self.ex.settle(m, resolved, now)
            res.notes.append(f"settled {m.question} -> {resolved}")
            return
        if m.closed:
            self.ex.cancel_market(m.id, "market closed, awaiting resolution", now)
            return
        for tok in toks:
            try:
                book = self.clob.book(tok)
            except http.HttpError as e:
                res.errors += 1
                res.notes.append(f"{market_id}: book fetch failed: {e}")
                continue
            res.fills += len(self.ex.on_book(book, now))
            self.ex.mark(book, now)
            res.cancelled += self._review_entries(m, tok, now)
            res.exits += self._review_exit(m, tok, book, now)

    def _prune_verdicts(self, now: datetime) -> None:
        """Keep the verdict cache bounded: drop entries older than a day."""
        for k, (t, _) in list(self._verdicts.items()):
            if (now - t).total_seconds() > 86400:
                del self._verdicts[k]

    def _review_entries(self, m: Market, tok: str, now: datetime) -> int:
        """Cancel resting entry orders that no longer make sense."""
        n = 0
        for o in self.ex.open_orders(tok):
            if o["side"] != "BUY":
                continue
            why = check_rules(m, now, self.cfg["rules"], self.cfg["scan"], family=o["family"])
            if why is None:
                c = self._family_checker(o["family"])
                v = self._verdict(c, m, now, self.cfg["exit"]["recheck_sec"]) if c else Verdict.unknown("no checker")
                if v.status != Status.DECIDED or (v.winner or "").lower() != o["outcome"].lower():
                    why = f"result no longer confirmed ({v.status.value}: {v.evidence[:80]})"
            if why:
                self.ex.cancel(o["id"], f"entry cancelled: {why}", now)
                n += 1
        return n

    def _review_exit(self, m: Market, tok: str, book: OrderBook, now: datetime) -> int:
        ex_cfg = self.cfg["exit"]
        pos = self.ex.position(tok)
        if pos is None or pos["status"] != "open" or pos["shares"] <= 0:
            return 0
        free = pos["shares"] - self.ex.reserved_shares(tok)
        if free <= 0 or free < (m.min_size or 0):
            return 0
        best_bid = book.bids[0].price if book.bids else None
        reason, limit = None, None
        # 1) the case for holding broke: dispute, or the source now says the other side won
        if any(s in set(self.cfg["rules"]["skip_uma_statuses"]) for s in m.uma_statuses):
            reason, limit = "resolution disputed", ex_cfg["emergency_min_price"]
        else:
            c = self._family_checker(pos["family"])
            if c is not None:
                v = self._verdict(c, m, now, ex_cfg["recheck_sec"])
                if v.status == Status.DECIDED and (v.winner or "").lower() != pos["outcome"].lower():
                    reason, limit = f"source now says {v.winner}: {v.evidence[:80]}", ex_cfg["emergency_min_price"]
        # 2) optional early take-profit, which frees the capital before settlement
        tp = ex_cfg.get("take_profit_bid") or 0
        if reason is None and tp and best_bid is not None and best_bid >= tp:
            reason, limit = f"take profit at bid {best_bid}", tp
        if reason is None:
            return 0
        if best_bid is None or best_bid < limit:
            log.warning("exit wanted for %s (%s) but best bid %s < floor %s", m.question, reason, best_bid, limit)
            return 0
        if self.dry_run:
            return 1
        r = self.ex.place_order(m, tok, pos["outcome"], pos["family"], "SELL", limit, free, book,
                                tif="FAK", purpose="exit", now=now)
        log.info("PAPER SELL %s %s: %s -> %s filled %.2f @ %s", m.question, pos["outcome"], reason, r.status,
                 r.filled, r.avg_price)
        return 1 if r.filled > 0 else 0

    # ------------------------------------------------------------------- scan
    def scan(self, now: datetime | None = None) -> ScanResult:
        now = now or utcnow()
        sc, rules, risk = self.cfg["scan"], self.cfg["rules"], self.cfg["risk"]
        start, end = window(now, sc["lookback_hours"], sc["horizon_hours"])
        markets = self.gamma.markets_ending_between(start, end)
        res = ScanResult(seen=len(markets))
        for m in markets:
            try:
                self._scan_one(m, res, now, sc, rules, risk)
            except Exception as e:  # a market that breaks the scan is logged and skipped
                self.ex.rollback()
                res.errors += 1
                log.exception("scan failed on market %s", m.id)
                self._note(res, m, None, None, None, "skipped", f"internal error: {type(e).__name__}: {e}")
        res.malformed = getattr(self.gamma, "malformed", 0)
        return res

    def _scan_one(self, m: Market, res: ScanResult, now: datetime, sc: dict, rules: dict, risk: dict) -> None:
        pick = candidate_outcome(m, sc["min_price"], sc["max_price"])
        if pick is None:
            return
        res.in_band += 1
        idx, outcome = pick
        approx = m.best_ask if idx == 0 else (1 - m.best_bid if m.best_bid is not None else None)
        if self.ex.has_activity(m.id):
            self._note(res, m, outcome, approx, None, "skipped", "already in this market")
            return
        checker = self._checker_for(m)
        family = checker.family if checker else None
        why = check_rules(m, now, rules, sc, family=family)
        if why:
            self._note(res, m, outcome, approx, family, "skipped", why)
            return
        if checker is None:
            self._note(res, m, outcome, approx, None, "skipped", "no checker for this market type")
            return
        v = self._verdict(checker, m, now)
        if v.status != Status.DECIDED:
            self._note(res, m, outcome, approx, family, "skipped", f"{v.status.value}: {v.evidence}")
            return
        if (v.winner or "").lower() != outcome.lower():
            self._note(res, m, outcome, approx, family, "skipped",
                       f"CONTRADICTION: source says {v.winner} won but market prices {outcome}: {v.evidence}")
            return
        token = m.token_ids[idx]
        try:
            book = self.clob.book(token)
        except http.HttpError as e:
            self._note(res, m, outcome, approx, family, "skipped", f"order book error: {e}")
            return
        price, tif, post_only, expires = self._entry_price(m, book, now)
        if price is None:
            self._note(res, m, outcome, book.best_ask, family, "skipped",
                       f"live best ask {book.best_ask} above max {sc['max_price']}")
            return
        fee_ps = 0.0 if post_only else self._fee_per_share(m, price)
        edge = 1.0 - price - fee_ps
        if edge < risk["min_edge_after_fees"]:
            self._note(res, m, outcome, book.best_ask, family, "skipped",
                       f"edge {edge:.4f}/share after fees below minimum")
            return
        budget = self._budget(m, family)
        shares = math.floor(budget / (price + fee_ps) * 100) / 100
        if budget < risk["min_bet_usd"] or (m.min_size and shares < m.min_size):
            self._note(res, m, outcome, book.best_ask, family, "skipped", f"risk caps leave ${budget:.2f}")
            return
        if self.dry_run:
            self._note(res, m, outcome, book.best_ask, family, "would trade",
                       f"{tif} BUY {shares:g} @ {price} (edge {edge:.4f}/sh); {v.evidence}")
            res.traded.append(m.id)
            return
        r = self.ex.place_order(m, token, outcome, family, "BUY", price, shares, book, tif=tif,
                                post_only=post_only, expires_at=expires, purpose="entry",
                                evidence=v.evidence, now=now)
        desc = (f"{tif} BUY {shares:g} @ {price}: {r.status}, filled {r.filled:g}"
                + (f" avg {r.avg_price:.4f} fee {r.fees:.5f}" if r.filled else "")
                + (f" ({r.reason})" if r.reason else "") + f"; {v.evidence}")
        decision = "traded" if r.filled > 0 else ("resting" if r.status in ("open", "partial") else "unfilled")
        self._note(res, m, outcome, book.best_ask, family, decision, desc)
        if r.filled > 0 or r.status in ("open", "partial"):
            res.traded.append(m.id)
        log.info("PAPER %s | %s | %s", m.question, outcome, desc)

    def _entry_price(self, m: Market, book: OrderBook, now: datetime):
        """(limit price, tif, post_only, expires_at) for an entry, or (None, ...) if too expensive."""
        sc, entry = self.cfg["scan"], self.cfg["entry"]
        tick = m.tick_size or 0.01
        best_ask = book.best_ask
        best_bid = book.bids[0].price if book.bids else None
        if entry["mode"] == "maker":
            px = (best_bid + tick) if best_bid is not None else sc["min_price"]
            if best_ask is not None and px >= best_ask - 1e-9:
                px = best_bid if best_bid is not None else best_ask - tick
            px = min(round(px, 6), sc["max_price"])
            ttl = now + timedelta(minutes=entry["maker_ttl_min"])
            exp = min(ttl, m.end_date) if m.end_date and m.end_date > now else ttl
            return px, "GTD", True, exp
        if best_ask is None or best_ask > sc["max_price"] + 1e-9:
            return None, None, False, None
        px = min(sc["max_price"], best_ask + entry["slippage_ticks"] * tick)
        return round(px, 6), entry["taker_tif"], False, None
