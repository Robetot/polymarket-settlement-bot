"""Offline tests. Run: python -m unittest -v   (or pytest)"""
from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from settlebot import http
from settlebot.checkers import Status, Verdict
from settlebot.checkers.central_bank import CentralBankChecker, market_condition, parse_change_bps
from settlebot.checkers.crypto import CryptoChecker, window_from_question
from settlebot.checkers.esports import EsportsChecker
from settlebot.checkers.sports import SportsChecker
from settlebot.config import DEFAULTS, Config
from settlebot.engine import Engine
from settlebot.fees import taker_fee
from settlebot.ledger import Ledger
from settlebot.polymarket import Market, OrderBook, parse_ts
from settlebot.risk import bet_budget, simulate_fill
from settlebot.rules import candidate_outcome, check_rules

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
UTC = timezone.utc


def load(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


def gamma_market(**over):
    """A Gamma /markets row shaped like the live API (JSON-encoded list fields)."""
    d = {
        "id": "1001", "question": "Will Bitcoin reach $46,000 December 15-21?", "conditionId": "0xabc",
        "slug": "btc-reach-46k", "description": "This market resolves Yes if any Binance 1 minute candle for "
        "BTC/USDT between Dec 15 12:00 AM ET and Dec 21 11:59 PM ET has a final High price equal to or greater "
        "than the price specified.",
        "outcomes": "[\"Yes\", \"No\"]", "outcomePrices": "[\"0.991\", \"0.009\"]",
        "clobTokenIds": "[\"111\", \"222\"]", "endDate": "2026-12-22T05:00:00Z",
        "bestBid": 0.99, "bestAsk": 0.992, "liquidityNum": 20000, "volumeNum": 500000,
        "acceptingOrders": True, "closed": False, "active": True, "feesEnabled": True,
        "feeSchedule": {"exponent": 1, "rate": 0.07, "takerOnly": True, "rebateRate": 0.2},
        "umaResolutionStatuses": "[]", "orderPriceMinTickSize": 0.001, "orderMinSize": 5,
        "events": [{"id": "9001", "slug": "bitcoin-weekly", "title": "BTC weekly", "negRisk": False}],
    }
    d.update(over)
    return d


def cfg():
    return Config(json.loads(json.dumps(DEFAULTS)))


class TestParsing(unittest.TestCase):
    def test_market_fields(self):
        m = Market.from_gamma(gamma_market(gameStartTime="2026-12-17 00:00:00+00"))
        self.assertEqual(m.outcomes, ["Yes", "No"])
        self.assertEqual(m.token_ids, ["111", "222"])
        self.assertEqual(m.outcome_prices, [0.991, 0.009])
        self.assertEqual(m.game_start, datetime(2026, 12, 17, tzinfo=UTC))
        self.assertEqual(m.event_id, "9001")

    def test_parse_ts(self):
        self.assertEqual(parse_ts("2026-12-17T00:00:00Z"), datetime(2026, 12, 17, tzinfo=UTC))
        self.assertIsNone(parse_ts("garbage"))

    def test_resolved_outcome(self):
        m = Market.from_gamma(gamma_market(closed=True, outcomePrices="[\"1\", \"0\"]"))
        self.assertEqual(m.resolved_outcome, "Yes")
        m = Market.from_gamma(gamma_market(closed=True, outcomePrices="[\"0.5\", \"0.5\"]"))
        self.assertEqual(m.resolved_outcome, "50-50")


class TestFees(unittest.TestCase):
    def test_docs_example(self):  # docs: 100 shares crypto at $0.50 -> $1.75
        self.assertAlmostEqual(taker_fee(100, 0.5, True, {"rate": 0.07, "exponent": 1}), 1.75)

    def test_near_one_and_disabled(self):
        self.assertAlmostEqual(taker_fee(100, 0.99, True, {"rate": 0.05, "exponent": 1}), 0.0495)
        self.assertEqual(taker_fee(100, 0.99, False, None), 0.0)


class TestRules(unittest.TestCase):
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)

    def test_pass(self):
        m = Market.from_gamma(gamma_market())
        c = cfg()
        self.assertIsNone(check_rules(m, self.now, c["rules"], c["scan"]))

    def test_red_flag_and_dispute_and_horizon(self):
        c = cfg()
        m = Market.from_gamma(gamma_market(description="Resolves per a consensus of credible reporting."))
        self.assertIn("vague", check_rules(m, self.now, c["rules"], c["scan"]))
        m = Market.from_gamma(gamma_market(umaResolutionStatuses="[\"proposed\", \"disputed\"]"))
        self.assertIn("dispute", check_rules(m, self.now, c["rules"], c["scan"]))
        m = Market.from_gamma(gamma_market(endDate="2026-12-30T00:00:00Z"))
        self.assertEqual(check_rules(m, self.now, c["rules"], c["scan"]), "settles beyond horizon")

    def test_candidate_outcome_no_side(self):
        m = Market.from_gamma(gamma_market(bestBid=0.008, bestAsk=0.01))
        self.assertEqual(candidate_outcome(m, 0.985, 0.998), (1, "No"))
        m = Market.from_gamma(gamma_market(bestBid=0.5, bestAsk=0.51))
        self.assertIsNone(candidate_outcome(m, 0.985, 0.998))


def fake_klines(high=45000.0, low=43000.0, close=44100.0):
    def _get_json(url, params=None, **kw):
        start, end = params["startTime"], params["endTime"]
        step = 3_600_000 if params["interval"] == "1h" else 60_000
        rows, t = [], start - start % step
        while t <= end and len(rows) < 1000:
            rows.append([t, "44000", str(high), str(low), str(close), "1", t + step - 1])
            t += step
        return rows
    return _get_json


class TestCrypto(unittest.TestCase):
    c = CryptoChecker(DEFAULTS["checkers"]["crypto"])

    def test_window(self):
        s, e = window_from_question("Will Bitcoin reach $46,000 December 15-21?", datetime(2026, 12, 22, 5, tzinfo=UTC))
        self.assertEqual(s, datetime(2026, 12, 15, 5, tzinfo=UTC))
        self.assertEqual(e, datetime(2026, 12, 22, 5, tzinfo=UTC))

    def test_touch_yes_early(self):
        m = Market.from_gamma(gamma_market())
        with mock.patch.object(http, "get_json", fake_klines(high=46100)):
            v = self.c.check(m, datetime(2026, 12, 17, 3, 30, tzinfo=UTC))
        self.assertEqual((v.status, v.winner), (Status.DECIDED, "Yes"))

    def test_touch_no_only_after_window(self):
        m = Market.from_gamma(gamma_market())
        with mock.patch.object(http, "get_json", fake_klines(high=45000)):
            mid = self.c.check(m, datetime(2026, 12, 17, 3, 30, tzinfo=UTC))
            after = self.c.check(m, datetime(2026, 12, 22, 5, 10, tzinfo=UTC))
        self.assertEqual(mid.status, Status.UNDECIDED)
        self.assertEqual((after.status, after.winner), (Status.DECIDED, "No"))

    def test_dip(self):
        m = Market.from_gamma(gamma_market(question="Will Bitcoin dip to $41,000 December 15-21?"))
        with mock.patch.object(http, "get_json", fake_klines(low=40900)):
            v = self.c.check(m, datetime(2026, 12, 17, 3, 30, tzinfo=UTC))
        self.assertEqual(v.winner, "Yes")

    def test_above_close(self):
        desc = ("Resolves Yes if the Binance 1 minute candle for BTC/USDT 12:00 in the ET timezone (noon) on the "
                "date specified has a final Close price higher than the price specified.")
        m = Market.from_gamma(gamma_market(question="Bitcoin above 44,000 on December 17?", description=desc,
                                           endDate="2026-12-17T17:00:00Z"))
        with mock.patch.object(http, "get_json", fake_klines(close=44100)):
            early = self.c.check(m, datetime(2026, 12, 17, 16, tzinfo=UTC))
            late = self.c.check(m, datetime(2026, 12, 17, 17, 5, tzinfo=UTC))
        self.assertEqual(early.status, Status.UNDECIDED)
        self.assertEqual((late.status, late.winner), (Status.DECIDED, "Yes"))

    def test_above_closing_at_uses_previous_candle(self):
        desc = ('Resolves Yes if the Binance 1 minute candle for BTC/USDT closing at 12:00 in the ET timezone '
                '(noon) on the date specified has a final "Close" price higher than the price specified.')
        m = Market.from_gamma(gamma_market(question="Will the price of Bitcoin be above $50,000 on November 28?",
                                           description=desc, endDate="2026-11-28T17:00:00Z"))
        seen = {}

        def gj(url, params=None, **kw):
            seen["start"] = params["startTime"]
            return [[params["startTime"], "1", "1", "1", "50100", "1", params["startTime"] + 59999]]
        with mock.patch.object(http, "get_json", gj):
            v = self.c.check(m, datetime(2026, 11, 28, 17, 5, tzinfo=UTC))
        self.assertEqual(v.winner, "Yes")
        self.assertEqual(seen["start"], int(datetime(2026, 11, 28, 16, 59, tzinfo=UTC).timestamp() * 1000))

    def test_above_time_mismatch_is_unknown(self):
        desc = "Binance 1 minute candle for BTC/USDT 12:00 in the ET timezone, Close price."
        m = Market.from_gamma(gamma_market(question="Bitcoin above 44,000 on December 17?", description=desc,
                                           endDate="2026-12-17T20:00:00Z"))
        v = self.c.check(m, datetime(2026, 12, 18, tzinfo=UTC))
        self.assertEqual(v.status, Status.UNKNOWN)


class TestSports(unittest.TestCase):
    def market(self):
        return Market.from_gamma(gamma_market(
            question="Clippers vs. Hornets", outcomes="[\"Clippers\", \"Hornets\"]", sportsMarketType="moneyline",
            gameStartTime="2026-12-17 00:00:00+00", endDate="2026-12-17T00:00:00Z", description="NBA game",
            events=[{"id": "77", "slug": "nba-lac-cha-2026-12-16", "seriesSlug": "nba-2026"}]))

    def test_final(self):
        sc = SportsChecker(DEFAULTS["checkers"]["sports"])
        m = self.market()
        self.assertTrue(sc.matches(m))
        with mock.patch.object(http, "get_json", return_value=load("espn_nba_final.json")):
            v = sc.check(m, datetime(2026, 12, 17, 3, tzinfo=UTC))
        self.assertEqual((v.status, v.winner), (Status.DECIDED, "Hornets"))

    def test_in_progress(self):
        sc = SportsChecker(DEFAULTS["checkers"]["sports"])
        data = load("espn_nba_final.json")
        st = data["events"][0]["competitions"][0]["status"]["type"]
        st.update(completed=False, state="in", name="STATUS_IN_PROGRESS")
        with mock.patch.object(http, "get_json", return_value=data):
            v = sc.check(self.market(), datetime(2026, 12, 17, 1, tzinfo=UTC))
        self.assertEqual(v.status, Status.UNDECIDED)


class TestEsports(unittest.TestCase):
    def test_no_token_is_unknown(self):
        m = Market.from_gamma(gamma_market(question="Counter-Strike: NAVI vs FaZe (BO3)",
                                           outcomes="[\"NAVI\", \"FaZe\"]", description="",
                                           events=[{"id": "5", "slug": "cs2-navi-faze-2026-12-16"}]))
        ec = EsportsChecker(DEFAULTS["checkers"]["esports"])
        self.assertTrue(ec.matches(m))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ec.check(m, datetime(2026, 12, 23, tzinfo=UTC)).status, Status.UNKNOWN)

    def test_finished(self):
        m = Market.from_gamma(gamma_market(question="Counter-Strike: NAVI vs FaZe (BO3)",
                                           outcomes="[\"NAVI\", \"FaZe\"]", description="",
                                           gameStartTime="2026-12-16 15:00:00+00",
                                           events=[{"id": "5", "slug": "cs2-navi-faze-2026-12-16"}]))
        ec = EsportsChecker(DEFAULTS["checkers"]["esports"])
        with mock.patch.dict(os.environ, {"PANDASCORE_TOKEN": "x"}), \
                mock.patch.object(http, "get_json", return_value=load("pandascore_finished.json")):
            v = ec.check(m, datetime(2026, 12, 16, 19, tzinfo=UTC))
        self.assertEqual((v.status, v.winner), (Status.DECIDED, "FaZe"))


class TestCentralBank(unittest.TestCase):
    def test_parse_statements(self):
        self.assertEqual(parse_change_bps("the Committee decided to lower the target range for the federal "
                                          "funds rate by 1/4 percentage point to 3-1/2 to 3-3/4 percent."), -25)
        # Live wording, Dec 9 2026 FOMC statement
        self.assertEqual(parse_change_bps("decided to raise the target range for the federal funds rate by 1/4 "
                                          "percentage point to 4 to 4-1/4 percent"), 25)
        self.assertEqual(parse_change_bps("the Committee decided to maintain the target range for the federal "
                                          "funds rate at 3-1/2 to 3-3/4 percent."), 0)
        self.assertEqual(parse_change_bps("<p>The Governing Council today decided to lower the three key ECB "
                                          "interest rates by 25 basis points.</p>"), -25)
        self.assertEqual(parse_change_bps("The Governing Council today decided to keep the three key ECB "
                                          "interest rates unchanged."), 0)

    def test_market_condition(self):
        pred, _ = market_condition("Fed decreases interest rates by 25 bps after December 2026 meeting?")
        self.assertTrue(pred(-25) and not pred(-50))
        pred, _ = market_condition("Fed decreases interest rates by 50+ bps after December 2026 meeting?")
        self.assertTrue(pred(-75) and not pred(-25))
        pred, _ = market_condition("No change in Fed interest rates after December 2026 meeting?")
        self.assertTrue(pred(0) and not pred(-25))

    def test_check_with_feed(self):
        rss = (b"<rss><channel><item><title>Federal Reserve issues FOMC statement</title>"
               b"<link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20261216a.htm</link>"
               b"<pubDate>Wed, 16 Dec 2026 19:00:00 GMT</pubDate></item></channel></rss>")
        page = (b"<html><p>the Committee decided to lower the target range for the federal funds rate by "
                b"1/4 percentage point to 3-1/4 to 3-1/2 percent.</p></html>")
        m = Market.from_gamma(gamma_market(question="Fed decreases interest rates by 25 bps after December 2026 meeting?",
                                           endDate="2026-12-16T00:00:00Z", description="Fed decision"))
        cb = CentralBankChecker(DEFAULTS["checkers"]["central_bank"])
        self.assertTrue(cb.matches(m))
        with mock.patch.object(http, "get", side_effect=[rss, page]):
            v = cb.check(m, datetime(2026, 12, 16, 20, tzinfo=UTC))
        self.assertEqual((v.status, v.winner), (Status.DECIDED, "Yes"))


class TestRisk(unittest.TestCase):
    def test_budget_caps(self):
        r = DEFAULTS["risk"]
        self.assertEqual(bet_budget(r, open_total=0, open_event=0, open_family=0), 20.0)
        self.assertEqual(bet_budget(r, open_total=0, open_event=35, open_family=0), 5.0)
        self.assertEqual(bet_budget(r, open_total=500, open_event=0, open_family=0), 0.0)

    def test_fill_walks_book(self):
        m = Market.from_gamma(gamma_market())
        book = OrderBook.from_clob("111", {"asks": [{"price": "0.999", "size": "1000"},
                                                    {"price": "0.993", "size": "10"},
                                                    {"price": "0.992", "size": "8"}], "bids": []})
        f = simulate_fill(book, m, 20.0, 0.998, DEFAULTS["fees"])
        self.assertEqual([p for p, _ in f.levels], [0.992, 0.993])
        self.assertAlmostEqual(f.shares, 18.0)
        self.assertLessEqual(f.cost + f.fee, 20.0)


class FakeGamma:
    def __init__(self, rows, resolved=None):
        self.rows, self.resolved = rows, resolved

    def markets_ending_between(self, start, end):
        return [Market.from_gamma(r) for r in self.rows]

    def market(self, mid):
        return Market.from_gamma(self.resolved) if self.resolved else None


class FakeClob:
    def book(self, token):
        return OrderBook.from_clob(token, {"asks": [{"price": "0.992", "size": "5000"}], "bids": []})


class StubChecker:
    family = "crypto"

    def __init__(self, winner):
        self.winner = winner

    def matches(self, m):
        return True

    def check(self, m, now):
        return Verdict(Status.DECIDED, self.winner, "stub evidence")


class TestEngine(unittest.TestCase):
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)

    def test_trade_then_settle(self):
        led = Ledger(":memory:")
        eng = Engine(cfg(), led, FakeGamma([gamma_market()], gamma_market(closed=True, outcomePrices="[\"1\",\"0\"]")),
                     FakeClob(), [StubChecker("Yes")])
        res = eng.scan(self.now)
        self.assertEqual(res.traded, ["1001"])
        t = led.open_trades()[0]
        self.assertEqual(t["outcome"], "Yes")
        self.assertAlmostEqual(t["avg_price"], 0.992)
        self.assertEqual(eng.scan(self.now).traded, [])  # no double buy
        self.assertEqual(eng.settle(), 1)
        t = led.all_trades()[0]
        self.assertEqual(t["status"], "won")
        self.assertAlmostEqual(t["pnl"], t["shares"] - t["cost"] - t["fee"])

    def test_contradiction_is_skipped(self):
        led = Ledger(":memory:")
        eng = Engine(cfg(), led, FakeGamma([gamma_market()]), FakeClob(), [StubChecker("No")])
        res = eng.scan(self.now)
        self.assertEqual(res.traded, [])
        self.assertIn("CONTRADICTION", res.rows[0]["reason"])

    def test_dry_run_writes_nothing(self):
        led = Ledger(":memory:")
        eng = Engine(cfg(), led, FakeGamma([gamma_market()]), FakeClob(), [StubChecker("Yes")], dry_run=True)
        self.assertEqual(eng.scan(self.now).traded, ["1001"])
        self.assertEqual(led.all_trades(), [])


if __name__ == "__main__":
    unittest.main()
