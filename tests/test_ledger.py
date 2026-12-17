"""Exact money accounting, foreign keys and the v2 -> v3 migration (follow-ups from the outside audit)."""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from decimal import ROUND_HALF_EVEN, Decimal

from settlebot.config import DEFAULTS
from settlebot.exchange import MIGRATIONS, SCHEMA_V1, SCHEMA_VERSION, PaperExchange
from settlebot.polymarket import Market
from tests.test_bot import book, gamma_market

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = Decimal
CENT6 = Decimal("0.000001")


def raw(ex: PaperExchange, q: str, a=()):
    c = ex.db.cursor()
    c.row_factory = None
    return c.execute(q, a).fetchall()


class TestExactAccounting(unittest.TestCase):
    def setUp(self):
        self.ex = PaperExchange(":memory:", 1000.0, DEFAULTS["fees"])
        self.m = Market.from_gamma(gamma_market())

    def fees(self) -> Decimal:
        return D(raw(self.ex, "SELECT COALESCE(SUM(fee), 0) FROM fills")[0][0]) / 10**6

    def test_buys_sells_and_settlement_are_exact_to_the_millionth(self):
        ex, m = self.ex, self.m
        buys = [("0.57", "7.77"), ("0.29", "13.13"), ("0.993", "8.03"), ("0.57", "9.99")]
        for p, q in buys:
            r = ex.place_order(m, "111", "Yes", "crypto", "BUY", float(p), float(q),
                               book(asks=[(float(p), 1000)]), tif="FAK")
            self.assertEqual(r.filled, float(q))
        cost = sum(D(p) * D(q) for p, q in buys) + self.fees()
        shares = sum(D(q) for _, q in buys)                       # 36.44
        self.assertEqual(ex.cash_exact, D(1000) - cost)
        self.assertEqual(raw(ex, "SELECT shares, cost FROM positions")[0], (int(shares * 10**6), int(cost * 10**6)))
        self.assertEqual(ex.reconcile(), [])

        # partial sell: average-cost basis, rounded half to even to the millionth
        fee_before = self.fees()
        ex.place_order(m, "111", "Yes", "crypto", "SELL", 0.61, 10.01, book(bids=[(0.61, 1000)]), tif="FAK")
        sell_fee = self.fees() - fee_before
        basis = (cost * D("10.01") / shares).quantize(CENT6, rounding=ROUND_HALF_EVEN)
        self.assertNotEqual(basis, (cost * D("10.01") / shares).quantize(CENT6, rounding="ROUND_FLOOR"))
        left_cost = D(raw(ex, "SELECT cost FROM positions")[0][0]) / 10**6
        self.assertEqual(left_cost, cost - basis)
        realized = D(raw(ex, "SELECT realized FROM positions")[0][0]) / 10**6
        self.assertEqual(realized, D("0.61") * D("10.01") - sell_fee - basis)

        # settlement of the rest pays exactly 1.00 a share; total P&L is exact
        ex.settle(m, "Yes")
        total_fees = self.fees()
        expect_cash = (D(1000) - sum(D(p) * D(q) for p, q in buys) + D("0.61") * D("10.01")
                       + (shares - D("10.01")) - total_fees)
        self.assertEqual(ex.cash_exact, expect_cash)
        pnl = D(raw(ex, "SELECT realized FROM positions")[0][0]) / 10**6
        self.assertEqual(pnl, expect_cash - D(1000))
        self.assertEqual(ex.reconcile(), [])

    def test_selling_in_pieces_uses_up_cost_exactly(self):
        ex, m = self.ex, self.m
        ex.place_order(m, "111", "Yes", "crypto", "BUY", 0.7, 20, book(asks=[(0.7, 100)]), tif="FAK")
        cost_u = raw(ex, "SELECT cost FROM positions")[0][0]
        for q in (6, 6, 8):
            ex.place_order(m, "111", "Yes", "crypto", "SELL", 0.7, q, book(bids=[(0.7, 100)]), tif="FAK")
        shares, cost, status = raw(ex, "SELECT shares, cost, status FROM positions")[0]
        self.assertEqual((shares, cost, status), (0, 0, "closed"))
        proceeds_u = sum(int(r[0]) - int(r[1]) for r in raw(ex, "SELECT price * size / 1000000, fee FROM fills "
                                                                "WHERE side = 'SELL'"))
        self.assertEqual(raw(ex, "SELECT realized FROM positions")[0][0], proceeds_u - cost_u)
        self.assertEqual(ex.reconcile(), [])

    def test_ledger_columns_are_stored_as_integers(self):
        ex, m = self.ex, self.m
        ex.place_order(m, "111", "Yes", "crypto", "BUY", 0.57, 7.77, book(asks=[(0.57, 100)]), tif="FAK")
        for t, cols in (("account", "value"), ("orders", "price, size, filled, notional, fees"),
                        ("fills", "price, size, fee"), ("positions", "shares, cost, bought, fees"),
                        ("cash_log", "delta, balance")):
            types = raw(ex, f"SELECT DISTINCT " + ", ".join(f"typeof({c})" for c in cols.split(", ")) + f" FROM {t}")
            self.assertTrue(all(v == "integer" for row in types for v in row), (t, types))


class TestForeignKeys(unittest.TestCase):
    def setUp(self):
        self.ex = PaperExchange(":memory:", 1000.0, DEFAULTS["fees"])
        m = Market.from_gamma(gamma_market())
        self.ex.place_order(m, "111", "Yes", "crypto", "BUY", 0.992, 10, book(asks=[(0.992, 100)]), tif="FAK")

    def test_fill_for_a_missing_order_is_refused(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.ex.db.execute("INSERT INTO fills (ts, order_id, token_id, side, price, size, fee, liquidity) "
                               "VALUES ('t', 999, '111', 'BUY', 1, 1, 0, 'taker')")

    def test_position_with_fills_cannot_be_deleted(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.ex.db.execute("DELETE FROM positions")

    def test_order_cannot_be_overfilled(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.ex.db.execute("UPDATE orders SET filled = size + 1")

    def test_reconcile_reports_orphans_written_with_checks_off(self):
        self.ex.db.commit()
        self.ex.db.execute("PRAGMA foreign_keys=OFF")
        self.ex.db.execute("DELETE FROM orders")
        self.ex.db.commit()
        self.assertTrue(any("missing order" in b for b in self.ex.reconcile()), self.ex.reconcile())


# ----------------------------------------------------------------------------- migration
def make_v2(path: str, *, cash: float = 990.0384000000001, shares: float = 10.000000000000002,
            orphan: bool = False) -> None:
    """A synthetic v2 database as the float-era code wrote it: one filled 10-share buy at 0.992."""
    db = sqlite3.connect(path)
    db.executescript(SCHEMA_V1)
    db.executescript(MIGRATIONS[0])
    db.executescript(f"""
        INSERT INTO account VALUES ('cash', {cash}), ('starting_cash', 1000.0);
        INSERT INTO cash_log (ts, delta, balance, reason) VALUES
            ('2026-12-16T00:00:00Z', 1000.0, 1000.0, 'deposit (paper bankroll)'),
            ('2026-12-16T00:01:00Z', -9.9616, 990.0384000000001, 'buy 10 @ 0.992 order 1');
        INSERT INTO orders (id, created_at, updated_at, market_id, token_id, outcome, family, question, side,
            price, size, filled, notional, fees, tif, status, fee_rate, fee_exp, fees_enabled, tick, purpose)
            VALUES (1, 't', 't', '1001', '111', 'Yes', 'crypto', 'q', 'BUY', 0.992, 10.0, 10.000000000000002,
                    9.920000000000002, 0.0416, 'FAK', 'filled', 0.07, 1, 1, 0.001, 'entry');
        INSERT INTO fills (ts, order_id, token_id, side, price, size, fee, liquidity)
            VALUES ('t', {99 if orphan else 1}, '111', 'BUY', 0.992, 10.0, 0.0416, 'taker');
        INSERT INTO positions (token_id, market_id, outcome, family, question, shares, cost, bought, fees,
            status, opened_at) VALUES ('111', '1001', 'Yes', 'crypto', 'q', {shares}, 9.9616, 10.0, 0.0416,
            'open', 't');
        PRAGMA user_version = 2;
    """)
    db.commit()
    db.close()


def snapshot(path: str) -> list:
    db = sqlite3.connect(path)
    try:
        out = [db.execute("PRAGMA user_version").fetchone()[0]]
        for t in ("account", "orders", "fills", "positions", "cash_log"):
            out.append(db.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall())
        return out
    finally:
        db.close()


class TestMigrationV3(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "old.db")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_v2_database_migrates_exactly(self):
        make_v2(self.path)
        ex = PaperExchange(self.path, 1000.0, DEFAULTS["fees"])
        self.assertEqual(ex.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(ex.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(ex.cash_exact, D("990.0384"))
        self.assertEqual(raw(ex, "SELECT shares, cost, fees FROM positions"), [(10_000_000, 9_961_600, 41_600)])
        self.assertEqual(raw(ex, "SELECT filled, notional FROM orders"), [(10_000_000, 9_920_000)])
        self.assertEqual(ex.reconcile(), [])
        self.assertEqual(PaperExchange._integrity_check(self.path), "ok")
        ex.settle(Market.from_gamma(gamma_market()), "Yes")      # the bot carries on with the old books
        self.assertEqual(ex.cash_exact, D("1000.0384"))
        self.assertEqual(ex.reconcile(), [])
        ex.db.close()

    def test_v1_database_migrates_through_v2(self):
        db = sqlite3.connect(self.path)
        db.executescript(SCHEMA_V1)
        db.execute("INSERT INTO account VALUES ('cash', 900.5), ('starting_cash', 1000)")
        db.execute("INSERT INTO cash_log (ts, delta, balance, reason) VALUES ('t', 900.5, 900.5, 'x')")
        db.commit()
        db.close()
        ex = PaperExchange(self.path, 1000.0, DEFAULTS["fees"])
        self.assertEqual(ex.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(ex.cash_exact, D("900.5"))
        self.assertEqual(ex.reconcile(), [])
        ex.db.close()

    def assert_refused_and_untouched(self, msg: str) -> None:
        before = snapshot(self.path)
        with self.assertRaisesRegex(RuntimeError, msg):
            PaperExchange(self.path, 1000.0, DEFAULTS["fees"])
        self.assertEqual(snapshot(self.path), before)            # still v2, same rows, same float values

    def test_books_that_do_not_add_up_are_refused_not_rounded_away(self):
        make_v2(self.path, cash=995.0)
        self.assert_refused_and_untouched("cash")

    def test_shares_that_do_not_match_fills_are_refused(self):
        make_v2(self.path, shares=12.0)
        self.assert_refused_and_untouched("shares")

    def test_orphan_rows_are_refused(self):
        make_v2(self.path, orphan=True)
        self.assert_refused_and_untouched("missing")


KILLER = textwrap.dedent("""
    import os, sqlite3, sys
    sys.path.insert(0, sys.argv[3])
    path, kill_at = sys.argv[1], int(sys.argv[2])
    real, seen = sqlite3.connect, [0]
    def connect(*a, **k):
        db = real(*a, **k)
        def trace(stmt):
            if stmt.lstrip().upper().startswith("BEGIN IMMEDIATE") or seen[0]:
                seen[0] += 1
                if seen[0] == kill_at:
                    os._exit(9)          # like kill -9: no rollback, no close
        db.set_trace_callback(trace)
        return db
    sqlite3.connect = connect
    from settlebot.config import DEFAULTS
    from settlebot.exchange import PaperExchange
    PaperExchange(path, 1000.0, DEFAULTS["fees"])
    print("finished", seen[0])
""")


class TestMigrationCrash(unittest.TestCase):
    def test_crash_at_every_step_of_the_migration_is_recoverable(self):
        d = tempfile.mkdtemp()
        try:
            base = os.path.join(d, "v2.db")
            make_v2(base)
            v2 = snapshot(base)

            def run(kill_at: int) -> subprocess.CompletedProcess:
                path = os.path.join(d, f"k{kill_at}.db")
                shutil.copy(base, path)
                return path, subprocess.run([sys.executable, "-c", KILLER, path, str(kill_at), ROOT], cwd=ROOT,
                                            capture_output=True, text=True, timeout=60)

            _, full = run(10**6)                       # count the statements of one whole migration
            self.assertEqual(full.returncode, 0, full.stderr)
            steps = int(full.stdout.split()[-1])
            self.assertGreater(steps, 20)
            outcomes = {"v2 untouched": 0, "v3 committed": 0}
            for k in range(1, steps + 1):
                path, p = run(k)
                if p.returncode == 0:                  # the kill point came after the migration finished
                    continue
                self.assertEqual(p.returncode, 9, p.stderr)
                state = snapshot(path)
                if state[0] == 2:
                    self.assertEqual(state, v2, f"killed at step {k}: v2 data changed")
                    outcomes["v2 untouched"] += 1
                else:
                    self.assertEqual(state[0], 3, f"killed at step {k}")
                    outcomes["v3 committed"] += 1
                self.assertEqual(PaperExchange._integrity_check(path), "ok", f"killed at step {k}")
                ex = PaperExchange(path, 1000.0, DEFAULTS["fees"])   # restart finishes or reruns the migration
                self.assertEqual(ex.db.execute("PRAGMA user_version").fetchone()[0], 3, f"step {k}")
                self.assertEqual(ex.cash_exact, D("990.0384"), f"step {k}")
                self.assertEqual(ex.reconcile(), [], f"step {k}")
                ex.db.close()
            self.assertGreater(outcomes["v2 untouched"], 10)
            print(f"\n[migration crash test] killed at each of {steps} steps: {outcomes}; every restart migrated "
                  f"to v3 with exact books", file=sys.stderr)
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
