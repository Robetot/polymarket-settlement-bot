"""SQLite paper ledger: paper fills, settlements and every scan decision."""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    opened_at     TEXT NOT NULL,
    market_id     TEXT NOT NULL,
    condition_id  TEXT,
    event_id      TEXT,
    token_id      TEXT NOT NULL,
    question      TEXT NOT NULL,
    outcome       TEXT NOT NULL,
    family        TEXT NOT NULL,
    evidence      TEXT,
    shares        REAL NOT NULL,
    avg_price     REAL NOT NULL,
    cost          REAL NOT NULL,
    fee           REAL NOT NULL,
    best_ask      REAL,
    levels_json   TEXT,
    end_date      TEXT,
    status        TEXT NOT NULL DEFAULT 'open',   -- open | won | lost | split
    resolved_as   TEXT,
    payout        REAL,
    pnl           REAL,
    settled_at    TEXT,
    UNIQUE (market_id, outcome)
);
CREATE TABLE IF NOT EXISTS observations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    market_id  TEXT NOT NULL,
    question   TEXT NOT NULL,
    outcome    TEXT,
    best_ask   REAL,
    family     TEXT,
    decision   TEXT NOT NULL,   -- traded | skipped
    reason     TEXT
);
CREATE INDEX IF NOT EXISTS obs_ts ON observations (ts);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Fill:
    shares: float
    avg_price: float
    cost: float
    fee: float
    levels: list[tuple[float, float]]


class Ledger:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # --- writes -----------------------------------------------------------
    def record_trade(self, *, market, outcome: str, token_id: str, family: str,
                     evidence: str, fill: Fill, best_ask: float | None) -> int:
        cur = self.db.execute(
            """INSERT INTO trades (opened_at, market_id, condition_id, event_id, token_id, question,
               outcome, family, evidence, shares, avg_price, cost, fee, best_ask, levels_json, end_date)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now_iso(), market.id, market.condition_id, market.event_id, token_id, market.question,
             outcome, family, evidence, fill.shares, fill.avg_price, fill.cost, fill.fee, best_ask,
             json.dumps(fill.levels), market.end_date.isoformat() if market.end_date else None))
        self.db.commit()
        return int(cur.lastrowid)

    def observe(self, market, outcome: str | None, best_ask: float | None, family: str | None,
                decision: str, reason: str) -> None:
        self.db.execute(
            "INSERT INTO observations (ts, market_id, question, outcome, best_ask, family, decision, reason)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (now_iso(), market.id, market.question, outcome, best_ask, family, decision, reason))
        self.db.commit()

    def settle(self, trade_id: int, resolved_as: str) -> None:
        t = self.db.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
        if t is None or t["status"] != "open":
            return
        if resolved_as == "50-50":
            payout, status = 0.5 * t["shares"], "split"
        elif resolved_as.lower() == t["outcome"].lower():
            payout, status = 1.0 * t["shares"], "won"
        else:
            payout, status = 0.0, "lost"
        pnl = payout - t["cost"] - t["fee"]
        self.db.execute(
            "UPDATE trades SET status=?, resolved_as=?, payout=?, pnl=?, settled_at=? WHERE id=?",
            (status, resolved_as, payout, pnl, now_iso(), trade_id))
        self.db.commit()

    # --- reads ------------------------------------------------------------
    def has_position(self, market_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM trades WHERE market_id = ? LIMIT 1",
                               (market_id,)).fetchone() is not None

    def open_trades(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM trades WHERE status = 'open'").fetchall()

    def open_exposure(self, *, event_id: str | None = None, family: str | None = None) -> float:
        q, args = "SELECT COALESCE(SUM(cost + fee), 0) FROM trades WHERE status = 'open'", []
        if event_id is not None:
            q += " AND event_id = ?"
            args.append(event_id)
        if family is not None:
            q += " AND family = ?"
            args.append(family)
        return float(self.db.execute(q, args).fetchone()[0])

    def realized_pnl(self) -> float:
        return float(self.db.execute(
            "SELECT COALESCE(SUM(pnl), 0) FROM trades WHERE status != 'open'").fetchone()[0])

    def all_trades(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM trades ORDER BY id").fetchall()

    def observation_summary(self, since_iso: str | None = None) -> list[sqlite3.Row]:
        key = ("CASE WHEN instr(reason, ':') > 0 THEN substr(reason, 1, instr(reason, ':') - 1) "
               "ELSE reason END")
        q = f"SELECT decision, {key} AS reason, COUNT(*) AS n FROM observations"
        args: list = []
        if since_iso:
            q += " WHERE ts >= ?"
            args.append(since_iso)
        q += " GROUP BY decision, 2 ORDER BY n DESC"
        return self.db.execute(q, args).fetchall()
