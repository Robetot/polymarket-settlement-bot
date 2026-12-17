"""Offline verification of the wider market scan (branch claude/scan-coverage).

Everything here runs on synthetic data with known answers (tests/synth_gamma.py); nothing
touches the network. Checks map to audit/SCAN-VERIFICATION.md:

  V1 completeness   TestCompleteness            ~30,000 markets, no missing / duplicate / out-of-window
  V2 parsing        TestCryptoWordingGroundTruth hand-written expected verdicts, not old-code output
  V3 safety         TestSafetyFilters + V2 rows  vague / ambiguous / illiquid / undecided never trade
  V6 failures       TestScanFailures            missing fields, bad rows, duplicates, odd responses
  V7 alternative    SlicedGamma runs through V1 and V6 beside Gamma
"""
from __future__ import annotations

import json
import logging
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from settlebot import http
from settlebot.checkers import Status
from settlebot.checkers.crypto import CryptoChecker
from settlebot.config import DEFAULTS
from settlebot.polymarket import Gamma, Market
from settlebot.rules import check_rules
from settlebot.scan_slices import SlicedGamma
from tests.synth_gamma import Dataset, Server
from tests.test_bot import FakeClob, FakeGamma, StubChecker, cfg, fake_klines, gamma_market

UTC = timezone.utc
START = datetime(2026, 12, 16, 12, tzinfo=UTC)   # lookback 48h ...
NOW = datetime(2026, 12, 18, 12, tzinfo=UTC)
END = datetime(2026, 12, 19, 12, tzinfo=UTC)     # ... horizon 24h, the bot's default window


def scanners(branch_pages=300, sliced_pages=330):
    """Each scanner with its default page budget (sliced pays about one extra page per 3-hour slice)."""
    return {"Gamma (branch)": Gamma("https://g", page_size=100, max_pages=branch_pages),
            "SlicedGamma (alternative)": SlicedGamma("https://g", page_size=100, max_pages=sliced_pages)}


def run(g, server, a=START, b=END):
    with mock.patch.object(http, "get_json", side_effect=server):
        if isinstance(g, SlicedGamma):
            return g.markets_ending_between(a, b, center=NOW)
        return g.markets_ending_between(a, b)


class TestCompleteness(unittest.TestCase):
    """V1: 29,990 open markets in the window, 4,000 outside it, 500 closed inside it."""

    @classmethod
    def setUpClass(cls):
        cls.ds = Dataset(START, END, n_in=29_990, n_out=4_000, n_closed=500, seed=11)

    def test_ground_truth_is_what_was_generated(self):
        self.assertEqual(len(self.ds.ids_in), 29_990)
        self.assertEqual(self.ds.expected(START, END), self.ds.ids_in)

    def test_every_market_once_and_nothing_else(self):
        for name, g in scanners().items():
            with self.subTest(name):
                got = run(g, Server(self.ds))
                ids = [m.id for m in got]
                self.assertEqual(len(ids), len(set(ids)), "duplicate markets")
                self.assertEqual(set(ids), self.ds.ids_in, "missing or extra markets")
                self.assertTrue(all(START <= m.end_date <= END for m in got))
                self.assertFalse(g.truncated)
                self.assertEqual((g.malformed, g.out_of_window), (0, 0))
                self.assertEqual(g.sort, "volumeNum")

    def test_edges_of_the_window_are_inside(self):
        edge = {m for m, t in self.ds.end_ts.items() if self.ds.open[m] and t in (int(START.timestamp()),
                                                                                  int(END.timestamp()))}
        self.assertGreaterEqual(len(edge), 2)
        for name, g in scanners().items():
            with self.subTest(name):
                self.assertTrue(edge <= {m.id for m in run(g, Server(self.ds))})


class TestPageBudget(unittest.TestCase):
    """V1/V7: more markets than the page budget. Both must say so; which markets are lost differs."""

    @classmethod
    def setUpClass(cls):
        cls.ds = Dataset(START, END, n_in=3_500, n_out=300, seed=12)

    def test_over_budget_is_reported_not_silent(self):
        for name, g in scanners(30, 30).items():  # the same 30 requests each; 3,500 markets need 35+
            with self.subTest(name), self.assertLogs("settlebot", "WARNING"):
                got = run(g, Server(self.ds))
                ids = [m.id for m in got]
                self.assertTrue(g.truncated)
                self.assertEqual(len(ids), len(set(ids)))
                self.assertTrue(set(ids) <= self.ds.ids_in)
                self.assertGreater(len(ids), 2_000)

    def test_branch_unsorted_loses_markets_regardless_of_end_time(self):
        # live Gamma refused both sort fields' snake_case form; with neither accepted the cap is arbitrary
        g = Gamma("https://g", page_size=100, max_pages=30)
        got = {m.id for m in run(g, Server(self.ds, refuse_orders=("volumeNum", "volume_num")))}
        near = self.ds.expected(NOW - timedelta(hours=3), NOW + timedelta(hours=3))
        self.assertIsNone(g.sort)
        self.assertLess(len(near & got), len(near))  # some markets ending near now were dropped

    def test_sliced_keeps_every_market_near_now(self):
        g = SlicedGamma("https://g", page_size=100, max_pages=30)
        got = {m.id for m in run(g, Server(self.ds, refuse_orders=("volumeNum", "volume_num")))}
        near = self.ds.expected(NOW - timedelta(hours=12), NOW + timedelta(hours=12))
        self.assertEqual(near - got, set())
        unread_ids = set().union(*(self.ds.expected(a, b) for a, b in g.unread)) - got
        self.assertTrue(unread_ids)
        far = min(min(abs((a - NOW).total_seconds()), abs((b - NOW).total_seconds())) for a, b in g.unread)
        self.assertGreaterEqual(far, 12 * 3600)


class TestServerIgnoresWindow(unittest.TestCase):
    """V6: a server that ignores end_date_min/max must not let out-of-window markets in."""

    def test_out_of_window_rows_are_dropped_and_reported(self):
        ds = Dataset(START, END, n_in=900, n_out=900, seed=13)
        for name, g in scanners().items():
            with self.subTest(name), self.assertLogs("settlebot", "WARNING") as cm:
                got = run(g, Server(ds, honour_window=False))
                self.assertEqual({m.id for m in got}, ds.ids_in)
                self.assertGreater(g.out_of_window, 0)
                self.assertTrue(any("outside the requested end-date window" in r for r in cm.output))


def crypto_market(q, word="higher", pair="BTC/USDT", venue="Binance", end="2026-12-18T17:00:00Z"):
    desc = (f"Resolves Yes if the {venue} 1 minute candle for {pair} 12:00 in the ET timezone (noon) on the date "
            f"specified has a final Close price {word} than the price specified.")
    return Market.from_gamma(gamma_market(question=q, description=desc, endDate=end))


AFTER = datetime(2026, 12, 18, 17, 5, tzinfo=UTC)
BEFORE = datetime(2026, 12, 18, 16, 0, tzinfo=UTC)
D, U, N = Status.DECIDED, Status.UNKNOWN, Status.UNDECIDED
# (question, rules say "<word> than", pair, Binance 1m close, check time, expected (status, winner))
# Expected answers were written by hand from the question's plain meaning, before running the code.
GROUND_TRUTH = [
    ("Will the price of Bitcoin be above $100,000 on December 18?", "higher", "BTC/USDT", 100500, AFTER, (D, "Yes")),
    ("Will the price of Bitcoin be above $100,000 on December 18?", "higher", "BTC/USDT", 99000, AFTER, (D, "No")),
    ("Bitcoin above 100k on December 18?", "higher", "BTC/USDT", 100001, AFTER, (D, "Yes")),
    ("Will Bitcoin be ABOVE $100K on December 18?", "higher", "BTC/USDT", 100100, AFTER, (D, "Yes")),
    ("Will the price of Bitcoin be greater than $100,000 on December 18?", "higher", "BTC/USDT", 99999, AFTER, (D, "No")),
    ("Will the price of Bitcoin be greater than $100,000 on December 18?", "greater", "BTC/USDT", 100002, AFTER, (D, "Yes")),
    ("Will the price of Bitcoin be less than $100,000 on December 18?", "lower", "BTC/USDT", 99999, AFTER, (D, "Yes")),
    ("Will the price of Bitcoin be less than $100,000 on December 18?", "less", "BTC/USDT", 100500, AFTER, (D, "No")),
    ("Will the price of Bitcoin be below $100,000 on December 18?", "lower", "BTC/USDT", 100001, AFTER, (D, "No")),
    ("Will the price of XRP be below $1.50 on December 18?", "lower", "XRP/USDT", 1.25, AFTER, (D, "Yes")),
    ("Will the price of XRP be greater than $1.20 on December 18?", "higher", "XRP/USDT", 1.25, AFTER, (D, "Yes")),
    ("Will the price of Ethereum be above $3,500 on December 18?", "higher", "ETH/USDT", 3600, AFTER, (D, "Yes")),
    ("Will the price of Solana be less than $150 on December 18?", "lower", "SOL/USDT", 151, AFTER, (D, "No")),
    ("Will the price of Bitcoin be above $1,000,000 on December 18?", "higher", "BTC/USDT", 100000, AFTER, (D, "No")),
    ("Will the price of Bitcoin be between $98,000 and $100,000 on December 18?", "higher", "BTC/USDT", 99000, AFTER, (D, "Yes")),
    ("Will the price of Bitcoin be between $98,000 and $100,000 on December 18?", "higher", "BTC/USDT", 100500, AFTER, (D, "No")),
    # not decidable yet
    ("Will the price of Bitcoin be above $100,000 on December 18?", "higher", "BTC/USDT", 100500, BEFORE, (N, None)),
    ("Will the price of Bitcoin be less than $100,000 on December 18?", "lower", "BTC/USDT", 99000, BEFORE, (N, None)),
    # close exactly on a boundary
    ("Will the price of Bitcoin be above $100,000 on December 18?", "higher", "BTC/USDT", 100000, AFTER, (U, None)),
    ("Will the price of XRP be greater than $1.20 on December 18?", "higher", "XRP/USDT", 1.20, AFTER, (U, None)),
    ("Will the price of Bitcoin be between $98,000 and $100,000 on December 18?", "higher", "BTC/USDT", 98000, AFTER, (U, None)),
    # rules contradict or don't confirm the question
    ("Will the price of Bitcoin be less than $100,000 on December 18?", "higher", "BTC/USDT", 99000, AFTER, (U, None)),
    ("Will the price of Bitcoin be below $100,000 on December 18?", "higher", "BTC/USDT", 99000, AFTER, (U, None)),
    ("Will the price of Bitcoin be above $100,000 on December 18?", "lower", "BTC/USDT", 100500, AFTER, (U, None)),
    ("Will the price of Bitcoin be greater than $100,000 on December 18?", "lower", "BTC/USDT", 100500, AFTER, (U, None)),
    # ambiguous, negated or inclusive wording
    ("Will Bitcoin not be above $100,000 on December 18?", "higher", "BTC/USDT", 100500, AFTER, (U, None)),
    ("Won't Bitcoin close above $100,000 on December 18?", "higher", "BTC/USDT", 100500, AFTER, (U, None)),
    ("Will Bitcoin be above or equal to $100,000 on December 18?", "higher", "BTC/USDT", 100500, AFTER, (U, None)),
    ("Will Bitcoin be greater than or equal to $100,000 on December 18?", "higher", "BTC/USDT", 100500, AFTER, (U, None)),
    ("Will Bitcoin be less than or equal to $100,000 on December 18?", "lower", "BTC/USDT", 99000, AFTER, (U, None)),
    ("Will Bitcoin be at least $100,000 on December 18?", "higher", "BTC/USDT", 100500, AFTER, (U, None)),
    ("Will Bitcoin be at most $100,000 on December 18?", "lower", "BTC/USDT", 99000, AFTER, (U, None)),
    ("Will Bitcoin be $100,000 or more on December 18?", "higher", "BTC/USDT", 100500, AFTER, (U, None)),
    ("Will Bitcoin be no less than $100,000 on December 18?", "higher", "BTC/USDT", 100500, AFTER, (U, None)),
    ("Will Bitcoin be above $90,000 or below $80,000 on December 18?", "higher", "BTC/USDT", 95000, AFTER, (U, None)),
    # a range written as "above ... and below ..." (plain meaning: No at 96,000; "above" alone would say Yes)
    ("Will Bitcoin close above $90,000 and below $95,000 on December 18?", "higher", "BTC/USDT", 96000, AFTER, (U, None)),
    ("Will Bitcoin never be below $100,000 on December 18?", "lower", "BTC/USDT", 100500, AFTER, (U, None)),
    ("Will Bitcoin be around $100,000 on December 18?", "higher", "BTC/USDT", 100500, AFTER, (U, None)),
]


class TestCryptoWordingGroundTruth(unittest.TestCase):
    """V2/V3: each question against a verdict written by hand."""
    c = CryptoChecker(DEFAULTS["checkers"]["crypto"])

    def test_table(self):
        wrong = []
        for q, word, pair, close, at, want in GROUND_TRUTH:
            m = crypto_market(q, word, pair)
            with mock.patch.object(http, "get_json", fake_klines(close=close)):
                v = self.c.check(m, at)
            if (v.status, v.winner) != want:
                wrong.append(f"{q!r} close={close}: got {(v.status.value, v.winner)} want {(want[0].value, want[1])}"
                             f" ({v.evidence})")
        self.assertEqual(wrong, [])

    def test_table_size_and_balance(self):
        kinds = [w[0] for *_, w in GROUND_TRUTH]
        self.assertGreaterEqual(len(GROUND_TRUTH), 38)
        self.assertGreaterEqual(kinds.count(U), 15)  # at least as many must-refuse rows as must-decide

    def test_other_venue_is_not_routed_to_the_binance_checker(self):
        m = crypto_market("Will the price of Bitcoin be above $100,000 on December 18?", venue="Coinbase")
        self.assertFalse(self.c.matches(m))


class TestSafetyFilters(unittest.TestCase):
    """V3/V5: vague wording, low liquidity and undecided verdicts never reach an order."""
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)

    def engine(self, row, checker):
        from settlebot.engine import Engine
        from settlebot.exchange import PaperExchange
        c = cfg()
        ex = PaperExchange(":memory:", c["risk"]["bankroll_usd"], c["fees"])
        self.addCleanup(ex.db.close)
        return Engine(c, ex, FakeGamma([row]), FakeClob(), [checker]), ex

    def orders(self, ex):
        return ex.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]

    def test_every_vague_phrase_is_rejected_in_question_or_rules(self):
        c = cfg()
        for phrase in DEFAULTS["rules"]["red_flag_phrases"]:
            for field in ("question", "description"):
                with self.subTest(phrase=phrase, field=field):
                    base = gamma_market()
                    m = Market.from_gamma(gamma_market(**{field: base[field] + " " + phrase.upper() + "."}))
                    self.assertEqual(check_rules(m, self.now, c["rules"], c["scan"]), f"vague wording: '{phrase}'")

    def test_vague_market_is_not_traded_even_when_a_checker_says_decided(self):
        row = gamma_market(description=gamma_market()["description"] + " Resolution is at the sole discretion of X.")
        eng, ex = self.engine(row, StubChecker("Yes"))
        res = eng.scan(self.now)
        self.assertEqual((res.traded, self.orders(ex)), ([], 0))
        self.assertIn("vague wording", res.rows[0]["reason"])

    def test_liquidity_floor(self):
        c = cfg()
        floor = c["scan"]["min_liquidity"]
        low = Market.from_gamma(gamma_market(liquidityNum=floor - 0.01))
        ok = Market.from_gamma(gamma_market(liquidityNum=floor))
        self.assertEqual(check_rules(low, self.now, c["rules"], c["scan"]), "liquidity below minimum")
        self.assertIsNone(check_rules(ok, self.now, c["rules"], c["scan"]))
        eng, ex = self.engine(gamma_market(liquidityNum=floor - 0.01), StubChecker("Yes"))
        res = eng.scan(self.now)
        self.assertEqual((res.traded, self.orders(ex)), ([], 0))
        self.assertEqual(res.rows[0]["reason"], "liquidity below minimum")

    def test_only_a_decided_verdict_trades(self):
        for status in (Status.UNDECIDED, Status.UNKNOWN):
            with self.subTest(status=status.value):
                eng, ex = self.engine(gamma_market(), StubChecker("Yes", status))  # winner set, status not decided
                res = eng.scan(self.now)
                self.assertEqual((res.traded, self.orders(ex)), ([], 0))
                self.assertTrue(res.rows[0]["reason"].startswith(status.value))
        eng, ex = self.engine(gamma_market(), StubChecker("Yes"))  # control: decided does trade
        self.assertEqual(eng.scan(self.now).traded, ["1001"])

    def test_ambiguous_crypto_question_never_trades_end_to_end(self):
        desc = ("Resolves Yes if the Binance 1 minute candle for BTC/USDT 12:00 in the ET timezone (noon) on the date "
                "specified has a final Close price higher than the price specified.")
        row = gamma_market(question="Will Bitcoin not be above $100,000 on December 21?", description=desc,
                           endDate="2026-12-21T17:00:00Z")
        eng, ex = self.engine(row, CryptoChecker(DEFAULTS["checkers"]["crypto"]))
        with mock.patch.object(http, "get_json", fake_klines(close=100500)):
            res = eng.scan(datetime(2026, 12, 21, 17, 5, tzinfo=UTC))
        self.assertEqual((res.traded, self.orders(ex)), ([], 0))
        self.assertIn("negation", res.rows[0]["reason"])


class TestScanFailures(unittest.TestCase):
    """V6: bad data is skipped and counted; a bad response fails the scan instead of shortening it."""

    @classmethod
    def setUpClass(cls):
        logging.getLogger("settlebot").setLevel(logging.CRITICAL)

    @classmethod
    def tearDownClass(cls):
        logging.getLogger("settlebot").setLevel(logging.NOTSET)

    def ds(self):
        return Dataset(START, END, n_in=450, n_out=50, seed=21)

    def test_missing_fields_and_malformed_rows(self):
        ds = self.ds()
        rows = {r["id"]: r for r in ds.rows if r["id"] in ds.ids_in}
        ids = sorted(rows)
        no_id, no_end, bad_end, bad_px, nan_px, inf_ask = (ids[0:5], ids[5:8], ids[8:11], ids[11:13],
                                                           ids[13:15], ids[15:17])
        for k in no_id:
            del rows[k]["id"]
        for k in no_end:
            del rows[k]["endDate"]
        for k in bad_end:
            rows[k]["endDate"] = "not a date"
        for k in bad_px:
            rows[k]["outcomePrices"] = "[\"1.5\", \"x\"]"
        for k in nan_px:
            rows[k]["outcomePrices"] = "[\"NaN\", \"0\"]"
        for k in inf_ask:
            rows[k]["bestAsk"] = "Infinity"
        srv = Server(ds)  # the server pages by the generator's ids, so rows that lost theirs are still served
        expected = ds.ids_in - set(no_id) - set(no_end) - set(bad_end) - set(bad_px) - set(nan_px)
        for name, g in scanners().items():
            with self.subTest(name):
                got = run(g, srv)
                self.assertEqual({m.id for m in got}, expected)
                self.assertEqual(g.malformed, len(no_id) + len(bad_px) + len(nan_px))
                self.assertEqual(g.out_of_window, len(no_end) + len(bad_end))
                kept = {m.id: m for m in got}
                self.assertTrue(all(kept[k].best_ask is None for k in inf_ask))
                self.assertNotIn("None", kept)

    def test_non_object_rows_are_counted(self):
        def junk(resp, p):
            resp["markets"] += ["garbage", 42, None]
            return resp
        for name, g in scanners().items():
            with self.subTest(name):
                ds = self.ds()
                got = run(g, Server(ds, faults={0: junk}))
                self.assertEqual({m.id for m in got}, ds.ids_in)
                self.assertEqual(g.malformed, 3)

    def test_duplicates_across_pages_and_conflicting_copies(self):
        def conflict(resp, p):
            if resp["markets"]:
                twin = dict(resp["markets"][0], question="CONFLICTING COPY")
                resp["markets"].append(twin)
            return resp
        for name, g in scanners().items():
            with self.subTest(name):
                ds = self.ds()
                got = run(g, Server(ds, dup_every=True, faults={1: conflict, 2: conflict}))
                ids = [m.id for m in got]
                self.assertEqual(len(ids), len(set(ids)))
                self.assertEqual(set(ids), ds.ids_in)
                self.assertFalse(any(m.question == "CONFLICTING COPY" for m in got))  # first copy wins

    def test_unexpected_responses_fail_the_scan(self):
        cases = {
            "list instead of object": lambda r, p: r["markets"],
            "object without markets": lambda r, p: {"data": r["markets"]},
            "markets is an object": lambda r, p: {"markets": {"a": 1}, "next_cursor": r.get("next_cursor")},
            "markets is null": lambda r, p: {"markets": None},
            "next_cursor is a number": lambda r, p: dict(r, next_cursor=200),
            "cursor does not advance": lambda r, p: dict(r, next_cursor=p.get("after_cursor") or "c0"),
            "HTTP 500": lambda r, p: (_ for _ in ()).throw(http.HttpError("GET x failed: HTTP 500")),
        }
        for label, fn in cases.items():
            for name, g in scanners().items():
                with self.subTest(case=label, scanner=name):
                    ds = Dataset(START, END, n_in=450, seed=22)
                    faults = {1: fn}
                    if label == "cursor does not advance":
                        faults = {0: lambda r, p: dict(r, next_cursor="c100"), 1: lambda r, p: dict(r, next_cursor="c100")}
                    with self.assertRaises(http.HttpError):
                        run(g, Server(ds, faults=faults))

    def test_empty_page_with_a_cursor_does_not_end_the_scan(self):
        for name, g in scanners().items():
            with self.subTest(name):
                ds = self.ds()
                got = run(g, Server(ds, faults={0: lambda r, p: {"markets": [], "next_cursor": "c0"}}))
                self.assertEqual({m.id for m in got}, ds.ids_in)


if __name__ == "__main__":
    unittest.main()
