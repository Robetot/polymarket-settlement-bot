"""Paper exchange: simulated Polymarket CLOB orders against live order books.

Nothing here talks to Polymarket's order endpoints. Orders, fills, positions and cash live in
SQLite and behave like the real venue as closely as public data allows:

* Limit orders, BUY or SELL, with time-in-force GTC, GTD (expires_at), FOK (all or nothing)
  and FAK (fill what you can now, cancel the rest). post_only orders are rejected if they
  would cross.
* Prices snap to the market tick (BUY rounds down, SELL rounds up); orders below the
  market's minimum size are rejected.
* The marketable part of an order fills immediately against the live book, level by level,
  at the book's prices (taker, pays the taker fee). Liquidity used in one book snapshot is
  not handed to a second order in the same snapshot.
* The rest rests on the book. A resting order fills (maker, no fee) when
    - the opposite side moves through it (a later snapshot shows asks <= our bid), or
    - the size queued ahead of it at its price is used up: we record the size already
      at our price when we joined, and each later shrink of that level is credited to the
      queue by `queue_credit` (default 0.5, because a shrink can be a cancel, not a trade).
      Size beyond the queue fills us.
* Cash is reserved for open BUY orders and shares for open SELL orders, so the bot can't
  spend money or sell shares it doesn't have.
* Positions use average cost; realized P&L is booked on each sell and at settlement
  (winner pays 1.00, loser 0, a 50-50 resolution 0.50 per share).
"""
from __future__ import annotations

import math
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .fees import taker_fee
from .polymarket import Market, OrderBook

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (key TEXT PRIMARY KEY, value REAL NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    market_id TEXT NOT NULL, event_id TEXT, token_id TEXT NOT NULL, outcome TEXT NOT NULL,
    family TEXT NOT NULL, question TEXT NOT NULL,
    side TEXT NOT NULL,            -- BUY | SELL
    price REAL NOT NULL, size REAL NOT NULL, filled REAL NOT NULL DEFAULT 0,
    notional REAL NOT NULL DEFAULT 0, fees REAL NOT NULL DEFAULT 0,
    tif TEXT NOT NULL,             -- GTC | GTD | FOK | FAK
    post_only INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    status TEXT NOT NULL,          -- open | partial | filled | cancelled | expired | rejected
    reason TEXT,
    queue_ahead REAL, level_size REAL,
    fee_rate REAL, fee_exp REAL, fees_enabled INTEGER, tick REAL,
    decision_ask REAL, decision_bid REAL,
    purpose TEXT                   -- entry | take_profit | exit | ...
);
CREATE INDEX IF NOT EXISTS orders_open ON orders (status);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, order_id INTEGER NOT NULL,
    token_id TEXT NOT NULL, side TEXT NOT NULL, price REAL NOT NULL, size REAL NOT NULL,
    fee REAL NOT NULL, liquidity TEXT NOT NULL      -- taker | maker
);
CREATE TABLE IF NOT EXISTS positions (
    token_id TEXT PRIMARY KEY, market_id TEXT NOT NULL, event_id TEXT, outcome TEXT NOT NULL,
    family TEXT NOT NULL, question TEXT NOT NULL, end_date TEXT,
    shares REAL NOT NULL DEFAULT 0, cost REAL NOT NULL DEFAULT 0,       -- cost incl. buy fees
    bought REAL NOT NULL DEFAULT 0, sold REAL NOT NULL DEFAULT 0,
    realized REAL NOT NULL DEFAULT 0, fees REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',                                -- open | closed | settled
    resolved_as TEXT, payout REAL, opened_at TEXT NOT NULL, closed_at TEXT, evidence TEXT
);
CREATE TABLE IF NOT EXISTS cash_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, delta REAL NOT NULL,
    balance REAL NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, market_id TEXT NOT NULL,
    question TEXT NOT NULL, outcome TEXT, best_ask REAL, family TEXT,
    decision TEXT NOT NULL, reason TEXT
);
CREATE INDEX IF NOT EXISTS obs_ts ON observations (ts);
"""

EPS = 1e-9
SCHEMA_VERSION = 2

# Each entry upgrades a database from version i+1 to i+2 (version 1 = the original tables).
MIGRATIONS = [
    # v2: mark-to-market price for open positions (best bid at the last manage pass)
    "ALTER TABLE positions ADD COLUMN mark REAL; ALTER TABLE positions ADD COLUMN mark_ts TEXT;",
]


def now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class OrderResult:
    order_id: int | None
    status: str
    filled: float
    avg_price: float | None
    fees: float
    reason: str = ""


class PaperExchange:
    def __init__(self, path: str, starting_cash: float, fee_cfg: dict, queue_credit: float = 0.5):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")   # a crash mid-write can't corrupt the file
            self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=30000")     # `report` while `run` writes waits, doesn't fail
        self._migrate()
        self.fee_cfg = fee_cfg
        self.queue_credit = queue_credit
        if self._acct("cash") is None:
            if not (math.isfinite(starting_cash) and starting_cash > 0):
                raise ValueError(f"starting cash must be a positive number, got {starting_cash!r}")
            self._set_acct("cash", starting_cash)
            self._set_acct("starting_cash", starting_cash)
            self._log_cash(starting_cash, "deposit (paper bankroll)")
            self.db.commit()
        self._used: dict[str, tuple[str | None, dict[float, float]]] = {}

    def _migrate(self) -> None:
        ver = self.db.execute("PRAGMA user_version").fetchone()[0]
        fresh = self.db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'account'").fetchone()[0] == 0
        if ver > SCHEMA_VERSION:
            raise RuntimeError(f"database schema v{ver} is newer than this code (v{SCHEMA_VERSION}); update the bot")
        self.db.executescript(SCHEMA)
        if fresh:
            ver = 1
        ver = max(ver, 1)
        while ver < SCHEMA_VERSION:
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(positions)")}
            for stmt in MIGRATIONS[ver - 1].split(";"):
                stmt = stmt.strip()
                if not stmt:
                    continue
                col = stmt.split("ADD COLUMN", 1)[1].split()[0] if "ADD COLUMN" in stmt else None
                if col is None or col not in cols:
                    self.db.execute(stmt)
            ver += 1
        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.db.commit()

    # ------------------------------------------------------------------ account
    def _acct(self, key: str) -> float | None:
        r = self.db.execute("SELECT value FROM account WHERE key = ?", (key,)).fetchone()
        return None if r is None else float(r[0])

    def _set_acct(self, key: str, v: float) -> None:
        self.db.execute("INSERT INTO account (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = ?",
                        (key, v, v))

    def _log_cash(self, delta: float, reason: str) -> None:
        self.db.execute("INSERT INTO cash_log (ts, delta, balance, reason) VALUES (?,?,?,?)",
                        (now_iso(), delta, self.cash, reason))

    @property
    def cash(self) -> float:
        return self._acct("cash") or 0.0

    @property
    def starting_cash(self) -> float:
        return self._acct("starting_cash") or 0.0

    def _move_cash(self, delta: float, reason: str) -> None:
        self._set_acct("cash", self.cash + delta)
        self._log_cash(delta, reason)

    def reserved_cash(self) -> float:
        r = self.db.execute(
            "SELECT COALESCE(SUM((size - filled) * price * (1 + COALESCE(fee_rate, 0))), 0) FROM orders "
            "WHERE side = 'BUY' AND status IN ('open', 'partial')").fetchone()
        return float(r[0])

    def available_cash(self) -> float:
        return self.cash - self.reserved_cash()

    def reserved_shares(self, token_id: str) -> float:
        r = self.db.execute("SELECT COALESCE(SUM(size - filled), 0) FROM orders WHERE token_id = ? AND side = 'SELL' "
                            "AND status IN ('open', 'partial')", (token_id,)).fetchone()
        return float(r[0])

    # ---------------------------------------------------------------- queries
    def position(self, token_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM positions WHERE token_id = ?", (token_id,)).fetchone()

    def open_positions(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM positions WHERE status = 'open' AND shares > ?", (EPS,)).fetchall()

    def open_orders(self, token_id: str | None = None) -> list[sqlite3.Row]:
        q, a = "SELECT * FROM orders WHERE status IN ('open', 'partial')", []
        if token_id:
            q += " AND token_id = ?"
            a.append(token_id)
        return self.db.execute(q + " ORDER BY id", a).fetchall()

    def has_activity(self, market_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM orders WHERE market_id = ? AND side = 'BUY' AND filled > 0 "
                               "UNION SELECT 1 FROM orders WHERE market_id = ? AND status IN ('open','partial') "
                               "LIMIT 1", (market_id, market_id)).fetchone() is not None

    def exposure(self, *, event_id: str | None = None, family: str | None = None) -> float:
        """Cost basis of open positions + cash reserved by open BUY orders (optionally filtered)."""
        pq, oq, pa, oa = ("SELECT COALESCE(SUM(cost), 0) FROM positions WHERE status = 'open'",
                          "SELECT COALESCE(SUM((size - filled) * price), 0) FROM orders "
                          "WHERE side = 'BUY' AND status IN ('open','partial')", [], [])
        for col, val in (("event_id", event_id), ("family", family)):
            if val is not None:
                pq += f" AND {col} = ?"
                oq += f" AND {col} = ?"
                pa.append(val)
                oa.append(val)
        return float(self.db.execute(pq, pa).fetchone()[0]) + float(self.db.execute(oq, oa).fetchone()[0])

    def equity(self) -> float:
        """Cash + open positions at cost. Used for bet sizing (doesn't move with the book)."""
        r = self.db.execute("SELECT COALESCE(SUM(cost), 0) FROM positions WHERE status = 'open'").fetchone()
        return self.cash + float(r[0])

    def marked_equity(self) -> tuple[float, int]:
        """Cash + open shares valued at the last best bid (what selling now would roughly get, before
        fees and depth). Positions never marked count at cost. Returns (equity, unmarked positions)."""
        rows = self.db.execute("SELECT shares, cost, mark FROM positions WHERE status = 'open'").fetchall()
        val, unmarked = 0.0, 0
        for r in rows:
            if r["mark"] is None:
                val += r["cost"]
                unmarked += 1 if r["shares"] > EPS else 0
            else:
                val += r["shares"] * r["mark"]
        return self.cash + val, unmarked

    def mark(self, book: OrderBook, now: datetime | None = None) -> None:
        bid = book.bids[0].price if book.bids else None
        self.db.execute("UPDATE positions SET mark = ?, mark_ts = ? WHERE token_id = ? AND status = 'open'",
                        (bid if bid is not None else 0.0, now_iso(now), book.token_id))
        self.db.commit()

    def rollback(self) -> None:
        """Undo a half-written change (an order, fill or settlement interrupted by an error)."""
        if self.db.in_transaction:
            self.db.rollback()

    def forget_books(self, keep: set[str]) -> None:
        """Drop same-snapshot liquidity bookkeeping for tokens no longer in play (bounds memory)."""
        for tok in list(self._used):
            if tok not in keep:
                del self._used[tok]

    # ------------------------------------------------------------ housekeeping
    def prune_observations(self, days: float, now: datetime | None = None) -> int:
        if days <= 0:
            return 0
        cutoff = now_iso((now or datetime.now(timezone.utc)) - timedelta(days=days))
        n = self.db.execute("DELETE FROM observations WHERE ts < ?", (cutoff,)).rowcount
        self.db.commit()
        return n

    def reconcile(self) -> list[str]:
        """Cross-check the books. Returns problems found (empty list = consistent)."""
        bad: list[str] = []
        log_sum = float(self.db.execute("SELECT COALESCE(SUM(delta), 0) FROM cash_log").fetchone()[0])
        if abs(log_sum - self.cash) > 1e-6:
            bad.append(f"cash ${self.cash:.6f} != sum of cash log ${log_sum:.6f}")
        if self.cash < -1e-6:
            bad.append(f"cash is negative: ${self.cash:.6f}")
        for r in self.db.execute(
                "SELECT p.token_id, p.shares, p.status, "
                "COALESCE((SELECT SUM(CASE WHEN side='BUY' THEN size ELSE -size END) FROM fills f "
                "WHERE f.token_id = p.token_id), 0) net FROM positions p"):
            if r["status"] == "open" and abs(r["net"] - r["shares"]) > 1e-6:
                bad.append(f"position {r['token_id'][:12]}: {r['shares']:.6f} shares but fills net {r['net']:.6f}")
            if r["shares"] < -1e-9:
                bad.append(f"position {r['token_id'][:12]}: negative shares {r['shares']:.6f}")
        for r in self.db.execute("SELECT id, filled, size FROM orders WHERE filled > size + 1e-9"):
            bad.append(f"order #{r['id']} filled {r['filled']} > size {r['size']}")
        return bad

    def backup(self, dest: str) -> str:
        """Copy the database with SQLite's online backup API, then integrity-check the copy."""
        if self.db.in_transaction:  # a backup would wait forever on our own write lock
            raise RuntimeError("uncommitted changes on this connection; refusing to back up")
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        out = sqlite3.connect(dest)
        try:
            self.db.backup(out)
        finally:
            out.close()
        ok = self._integrity_check(dest)
        if ok != "ok":
            raise RuntimeError(f"backup integrity check failed: {ok}")
        return dest

    @staticmethod
    def _integrity_check(path: str) -> str:
        """Re-open the file from disk and let SQLite check every page."""
        db = sqlite3.connect(path)
        try:
            return db.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            db.close()

    # ------------------------------------------------------------- fee helpers
    @staticmethod
    def _fee_params(m: Market, fee_cfg: dict) -> tuple[bool, float, float]:
        sch = m.fee_schedule if isinstance(m.fee_schedule, dict) else {}
        return (m.fees_enabled, float(sch.get("rate", fee_cfg["default_rate"])),
                float(sch.get("exponent", fee_cfg["default_exponent"])))

    @staticmethod
    def _fee(o: sqlite3.Row, size: float, price: float) -> float:
        return taker_fee(size, price, bool(o["fees_enabled"]), {"rate": o["fee_rate"], "exponent": o["fee_exp"]})

    # ----------------------------------------------------------- book helpers
    def _avail(self, book: OrderBook, side: str) -> list[tuple[float, float]]:
        """Opposite-side levels minus liquidity already used in this same snapshot."""
        key = (book.timestamp, id(book))  # one snapshot object = one pool of liquidity
        prev_key, used = self._used.get(book.token_id, (None, {}))
        if prev_key != key:
            used = {}
            self._used[book.token_id] = (key, used)
        levels = book.asks if side == "BUY" else book.bids
        return [(l.price, max(0.0, l.size - used.get(round(l.price, 6), 0.0))) for l in levels]

    def _consume(self, book: OrderBook, price: float, size: float) -> None:
        _, used = self._used.setdefault(book.token_id, ((book.timestamp, id(book)), {}))
        k = round(price, 6)
        used[k] = used.get(k, 0.0) + size

    @staticmethod
    def _level_size(book: OrderBook, side: str, price: float) -> float:
        levels = book.bids if side == "BUY" else book.asks
        return sum(l.size for l in levels if abs(l.price - price) < EPS)

    # ----------------------------------------------------------------- orders
    def place_order(self, m: Market, token_id: str, outcome: str, family: str, side: str, price: float,
                    size: float, book: OrderBook, *, tif: str = "GTC", expires_at: datetime | None = None,
                    post_only: bool = False, purpose: str = "entry", evidence: str = "",
                    now: datetime | None = None) -> OrderResult:
        side, tif = side.upper(), tif.upper()
        tick = m.tick_size or 0.01
        price = (math.floor(price / tick + EPS) if side == "BUY" else math.ceil(price / tick - EPS)) * tick
        price = round(price, 6)
        size = math.floor(size * 100 + EPS) / 100
        fees_on, rate, exp = self._fee_params(m, self.fee_cfg)
        ts = now_iso(now)

        def reject(why: str) -> OrderResult:
            self.db.execute(
                "INSERT INTO orders (created_at, updated_at, market_id, event_id, token_id, outcome, family, question,"
                " side, price, size, tif, post_only, status, reason, purpose) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, ts, m.id, m.event_id, token_id, outcome, family, m.question, side, price, size, tif,
                 int(post_only), "rejected", why, purpose))
            self.db.commit()
            return OrderResult(None, "rejected", 0.0, None, 0.0, why)

        if not (0 < price < 1):
            return reject("price outside (0, 1)")
        if m.min_size and size < m.min_size - EPS:
            return reject(f"size {size} below market minimum {m.min_size}")
        if tif == "GTD" and expires_at is None:
            return reject("GTD needs expires_at")
        if side == "BUY":
            need = size * price * (1 + (rate if fees_on else 0))
            if need > self.available_cash() + EPS:
                return reject(f"insufficient cash: need {need:.2f}, available {self.available_cash():.2f}")
        else:
            pos = self.position(token_id)
            free = (pos["shares"] if pos else 0.0) - self.reserved_shares(token_id)
            if size > free + EPS:
                return reject(f"insufficient shares: have {free:.2f} free")

        opp = self._avail(book, side)
        crosses = [(p, s) for p, s in opp if s > EPS and ((p <= price + EPS) if side == "BUY" else (p >= price - EPS))]
        if post_only and crosses:
            return reject("post-only order would cross")
        if tif == "FOK" and sum(s for _, s in crosses) + EPS < size:
            return reject("FOK: not enough liquidity at the limit")

        cur = self.db.execute(
            "INSERT INTO orders (created_at, updated_at, market_id, event_id, token_id, outcome, family, question, side,"
            " price, size, tif, post_only, expires_at, status, fee_rate, fee_exp, fees_enabled, tick, decision_ask,"
            " decision_bid, purpose) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, ts, m.id, m.event_id, token_id, outcome, family, m.question, side, price, size, tif, int(post_only),
             now_iso(expires_at) if expires_at else None, "open", rate, exp, int(fees_on), tick,
             book.best_ask, book.bids[0].price if book.bids else None, purpose))
        oid = int(cur.lastrowid)
        self._ensure_position(m, token_id, outcome, family, evidence, ts)

        # taker part: walk the opposite side at the book's prices
        remaining = size
        for p, s in sorted(crosses, key=lambda x: x[0], reverse=(side == "SELL")):
            if remaining <= EPS:
                break
            q = math.floor(min(s, remaining) * 100 + EPS) / 100
            if q <= 0:
                continue
            self._fill(oid, q, p, "taker", now)
            self._consume(book, p, q)
            remaining -= q

        o = self._order(oid)
        if o["filled"] >= o["size"] - EPS:
            self._set_status(oid, "filled", now=now)
        elif tif in ("FAK", "FOK"):
            self._set_status(oid, "cancelled", "unfilled remainder cancelled (FAK)", now=now)
        else:
            lvl = self._level_size(book, side, price)
            self.db.execute("UPDATE orders SET queue_ahead = ?, level_size = ?, status = ? WHERE id = ?",
                            (lvl, lvl, "partial" if o["filled"] > 0 else "open", oid))
        self.db.commit()
        o = self._order(oid)
        avg = o["notional"] / o["filled"] if o["filled"] > 0 else None
        return OrderResult(oid, o["status"], o["filled"], avg, o["fees"], o["reason"] or "")

    def cancel(self, order_id: int, reason: str = "cancelled", now: datetime | None = None) -> None:
        o = self._order(order_id)
        if o and o["status"] in ("open", "partial"):
            self._set_status(order_id, "cancelled", reason, now=now)
            self.db.commit()

    def cancel_market(self, market_id: str, reason: str, now: datetime | None = None) -> int:
        rows = self.db.execute("SELECT id FROM orders WHERE market_id = ? AND status IN ('open','partial')",
                               (market_id,)).fetchall()
        for r in rows:
            self.cancel(r["id"], reason, now)
        return len(rows)

    def on_book(self, book: OrderBook, now: datetime | None = None) -> list[int]:
        """Match resting orders on this token against a fresh snapshot. Returns order ids that filled."""
        touched: list[int] = []
        now = now or datetime.now(timezone.utc)
        for o in self.open_orders(book.token_id):
            if o["expires_at"] and now_iso(now) >= o["expires_at"]:
                self._set_status(o["id"], "expired", "GTD expiry", now=now)
                continue
            side, price = o["side"], o["price"]
            remaining = o["size"] - o["filled"]
            got = 0.0
            # 1) the other side moved through our price: those sellers/buyers would have hit us
            for p, s in self._avail(book, side):
                if remaining - got <= EPS:
                    break
                through = p <= price + EPS if side == "BUY" else p >= price - EPS
                if not through or s <= EPS:
                    continue
                q = math.floor(min(s, remaining - got) * 100 + EPS) / 100
                if q > 0:
                    self._fill(o["id"], q, price, "maker", now)
                    self._consume(book, p, q)
                    got += q
            # 2) queue at our level shrank: credit part of the shrink as trades
            lvl_now = self._level_size(book, side, price)
            prev = o["level_size"] if o["level_size"] is not None else lvl_now
            queue = o["queue_ahead"] if o["queue_ahead"] is not None else lvl_now
            shrink = max(0.0, prev - lvl_now) * self.queue_credit
            if shrink > 0 and remaining - got > EPS:
                queue -= shrink
                if queue < 0:
                    q = math.floor(min(-queue, remaining - got) * 100 + EPS) / 100
                    if q > 0:
                        self._fill(o["id"], q, price, "maker", now)
                        got += q
                    queue = 0.0
            self.db.execute("UPDATE orders SET queue_ahead = ?, level_size = ? WHERE id = ?",
                            (max(0.0, queue), lvl_now, o["id"]))
            o2 = self._order(o["id"])
            if o2["filled"] >= o2["size"] - EPS:
                self._set_status(o["id"], "filled", now=now)
            elif o2["filled"] > 0:
                self._set_status(o["id"], "partial", now=now)
            if got > 0:
                touched.append(o["id"])
        self.db.commit()
        return touched

    # ------------------------------------------------------------- settlement
    def settle(self, m: Market, resolved_as: str, now: datetime | None = None) -> int:
        """Pay out every open position in a resolved market. Returns positions settled."""
        self.cancel_market(m.id, "market resolved", now)
        n = 0
        # an entry that never filled leaves an empty position row; drop it
        self.db.execute("DELETE FROM positions WHERE market_id = ? AND status = 'open' AND bought <= ?", (m.id, EPS))
        for pos in self.db.execute("SELECT * FROM positions WHERE market_id = ? AND status = 'open'",
                                   (m.id,)).fetchall():
            if resolved_as == "50-50":
                px = 0.5
            else:
                px = 1.0 if resolved_as.lower() == pos["outcome"].lower() else 0.0
            payout = pos["shares"] * px
            if payout:
                self._move_cash(payout, f"settlement {m.id} {pos['outcome']} @ {px}")
            realized = pos["realized"] + payout - pos["cost"]
            self.db.execute("UPDATE positions SET status='settled', resolved_as=?, payout=?, realized=?, cost=0, "
                            "shares=0, closed_at=? WHERE token_id=?",
                            (resolved_as, payout, realized, now_iso(now), pos["token_id"]))
            n += 1
        self.db.commit()
        return n

    # --------------------------------------------------------------- internals
    def _order(self, oid: int) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()

    def _set_status(self, oid: int, status: str, reason: str | None = None, now: datetime | None = None) -> None:
        self.db.execute("UPDATE orders SET status = ?, reason = COALESCE(?, reason), updated_at = ? WHERE id = ?",
                        (status, reason, now_iso(now), oid))

    def _ensure_position(self, m: Market, token_id: str, outcome: str, family: str, evidence: str, ts: str) -> None:
        if self.position(token_id) is None:
            self.db.execute(
                "INSERT INTO positions (token_id, market_id, event_id, outcome, family, question, end_date, opened_at,"
                " evidence) VALUES (?,?,?,?,?,?,?,?,?)",
                (token_id, m.id, m.event_id, outcome, family, m.question,
                 m.end_date.isoformat() if m.end_date else None, ts, evidence))
        elif evidence:
            self.db.execute("UPDATE positions SET evidence = ?, status = CASE WHEN status = 'closed' THEN 'open' "
                            "ELSE status END WHERE token_id = ?", (evidence, token_id))

    def _fill(self, oid: int, size: float, price: float, liquidity: str, now: datetime | None) -> None:
        o = self._order(oid)
        fee = self._fee(o, size, price) if liquidity == "taker" else 0.0
        ts = now_iso(now)
        self.db.execute("INSERT INTO fills (ts, order_id, token_id, side, price, size, fee, liquidity) "
                        "VALUES (?,?,?,?,?,?,?,?)", (ts, oid, o["token_id"], o["side"], price, size, fee, liquidity))
        self.db.execute("UPDATE orders SET filled = filled + ?, notional = notional + ?, fees = fees + ?, "
                        "updated_at = ? WHERE id = ?", (size, size * price, fee, ts, oid))
        pos = self.position(o["token_id"])
        if o["side"] == "BUY":
            self._move_cash(-(size * price + fee), f"buy {size:g} @ {price} order {oid}")
            self.db.execute("UPDATE positions SET shares = shares + ?, cost = cost + ?, bought = bought + ?, "
                            "fees = fees + ?, status = 'open' WHERE token_id = ?",
                            (size, size * price + fee, size, fee, o["token_id"]))
        else:
            basis = pos["cost"] * (size / pos["shares"]) if pos["shares"] > EPS else 0.0
            proceeds = size * price - fee
            self._move_cash(proceeds, f"sell {size:g} @ {price} order {oid}")
            left = pos["shares"] - size
            self.db.execute("UPDATE positions SET shares = ?, cost = cost - ?, sold = sold + ?, fees = fees + ?, "
                            "realized = realized + ?, status = ?, closed_at = ? WHERE token_id = ?",
                            (max(0.0, left), basis, size, fee, proceeds - basis,
                             "closed" if left <= EPS else "open", ts if left <= EPS else None, o["token_id"]))

    # ------------------------------------------------------------ observations
    def observe(self, m: Market, outcome: str | None, ask: float | None, family: str | None,
                decision: str, reason: str) -> None:
        self.db.execute("INSERT INTO observations (ts, market_id, question, outcome, best_ask, family, decision, "
                        "reason) VALUES (?,?,?,?,?,?,?,?)",
                        (now_iso(), m.id, m.question, outcome, ask, family, decision, reason))
        self.db.commit()
