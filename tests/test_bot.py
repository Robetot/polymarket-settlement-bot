"""Offline tests. Run: python -m unittest -v   (or pytest)"""
from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from settlebot import http
from settlebot.checkers import Status, Verdict
from settlebot.checkers.central_bank import (CentralBankChecker, boe_title_rate, market_condition,
                                            parse_boj_change, parse_change_bps)
from settlebot.checkers.crypto import CryptoChecker, window_from_question
from settlebot.checkers.esports import EsportsChecker
from settlebot.checkers.news import NewsChecker, key_names
from settlebot.checkers.sports import SportsChecker
from settlebot.config import DEFAULTS, Config
from settlebot.engine import Engine
from settlebot.fees import taker_fee
from settlebot.exchange import PaperExchange
from settlebot.polymarket import Market, OrderBook, parse_ts
from settlebot.risk import bet_budget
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

    def test_greater_than_and_less_than_wording(self):
        # live run #3: "greater than" / "less than" questions were "unrecognised"
        def mk(q, word):
            desc = (f"Resolves Yes if the Binance 1 minute candle for XRP/USDT 12:00 in the ET timezone (noon) on "
                    f"the date specified has a final Close price {word} than the price specified.")
            return Market.from_gamma(gamma_market(question=q, description=desc, endDate="2026-12-18T17:00:00Z"))
        after = datetime(2026, 12, 18, 17, 5, tzinfo=UTC)
        with mock.patch.object(http, "get_json", fake_klines(close=1.25)):
            gt = self.c.check(mk("Will the price of XRP be greater than $1.20 on December 18?", "higher"), after)
            lt = self.c.check(mk("Will the price of XRP be less than $0.30 on December 18?", "lower"), after)
            bad = self.c.check(mk("Will the price of XRP be less than $0.30 on December 18?", "higher"), after)
        self.assertEqual((gt.status, gt.winner), (Status.DECIDED, "Yes"))
        self.assertEqual((lt.status, lt.winner), (Status.DECIDED, "No"))
        self.assertEqual(bad.status, Status.UNKNOWN)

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


class TestCentralBankMore(unittest.TestCase):
    BOJ_HOLD = ("<html><h1>Statement on Monetary Policy</h1><p>The Bank will encourage the uncollateralized "
                "overnight call rate to remain at around 0.75 percent.</p></html>")
    BOJ_HIKE = ("<html><h1>Statement on Monetary Policy</h1><p>The Bank will encourage the uncollateralized "
                "overnight call rate to remain at around 1.0 percent. ... the Bank decided to change the "
                "guideline from around 0.75 percent to around 1.0 percent.</p></html>")

    def test_boj_parse(self):
        self.assertEqual(parse_boj_change(self.BOJ_HOLD), 0)
        self.assertEqual(parse_boj_change(self.BOJ_HIKE), 25)
        self.assertIsNone(parse_boj_change("<p>Bank of Japan press conference</p>"))

    def test_boe_title_and_vote(self):
        self.assertEqual(boe_title_rate("Bank rate increased to 4% - November 2026 Monetary Policy Summary"), 4.0)
        self.assertEqual(boe_title_rate("Bank rate maintained at 3.75% - September 2026 Monetary Policy Summary"),
                         3.75)
        self.assertEqual(parse_change_bps("the MPC voted by a majority of 6-3 to increase Bank Rate by 0.25 "
                                          "percentage points, to 4%."), 25)

    def test_boj_check(self):
        m = Market.from_gamma(gamma_market(question="Bank of Japan increases rates by 25 bps after December 2026 "
                                           "meeting?", endDate="2026-12-18T00:00:00Z", description="BoJ"))
        cb = CentralBankChecker(DEFAULTS["checkers"]["central_bank"])
        self.assertTrue(cb.matches(m))
        # Dec 18 JST statement: first URL tried is k261218a.htm
        calls = []

        def fake_get(url, *a, **k):
            calls.append(url)
            if url.endswith("k261218a.htm"):
                return self.BOJ_HIKE.encode()
            raise http.HttpError("404")
        with mock.patch.object(http, "get", side_effect=fake_get):
            v = cb.check(m, datetime(2026, 12, 18, 4, tzinfo=UTC))
        self.assertEqual((v.status, v.winner), (Status.DECIDED, "Yes"))
        self.assertTrue(calls[0].startswith("https://www.boj.or.jp/en/mopo/mpmdeci/state_2026/"))
        # before 11:00 JST on the 18th nothing on that day is tried, so it isn't decided
        with mock.patch.object(http, "get", side_effect=http.HttpError("404")):
            v = cb.check(m, datetime(2026, 12, 17, 20, tzinfo=UTC))
        self.assertEqual(v.status, Status.UNDECIDED)

    def test_boe_check_falls_back_to_title(self):
        rss = (b"<rss><channel>"
               b"<item><title>Bank rate increased to 4% - December 2026 Monetary Policy Summary and Minutes</title>"
               b"<link>https://www.bankofengland.co.uk/monetary-policy-summary-and-minutes/2026/december-2026</link>"
               b"<pubDate>Thu, 17 Dec 2026 12:00:00 GMT</pubDate></item>"
               b"<item><title>Bank rate maintained at 3.75% - November 2026 Monetary Policy Summary</title>"
               b"<link>https://www.bankofengland.co.uk/monetary-policy-summary-and-minutes/2026/november-2026</link>"
               b"<pubDate>Thu, 05 Nov 2026 12:00:00 GMT</pubDate></item></channel></rss>")
        m = Market.from_gamma(gamma_market(question="Bank of England increases rates by 25 bps after December 2026 "
                                           "meeting?", endDate="2026-12-17T12:00:00Z", description="BoE"))
        cb = CentralBankChecker(DEFAULTS["checkers"]["central_bank"])
        with mock.patch.object(http, "get", side_effect=[rss, b"<html>no decision sentence</html>"]):
            v = cb.check(m, datetime(2026, 12, 17, 15, tzinfo=UTC))
        self.assertEqual((v.status, v.winner), (Status.DECIDED, "Yes"))


class TestNews(unittest.TestCase):
    def news(self):
        c = dict(DEFAULTS["checkers"]["news"])
        c["enabled"] = True
        return NewsChecker(c)

    def market(self):
        return Market.from_gamma(gamma_market(question="US x Iran ceasefire continues through December 15?",
                                              endDate="2026-12-15T00:00:00Z",
                                              description="consensus of credible reporting"))

    def test_off_by_default_and_matches(self):
        from settlebot.checkers import build_checkers
        self.assertNotIn("news", [c.family for c in build_checkers(DEFAULTS["checkers"])])
        self.assertTrue(self.news().matches(self.market()))
        self.assertEqual(key_names("US x Iran ceasefire continues through December 15?"), ["Iran"])

    def test_waits_for_grace(self):
        v = self.news().check(self.market(), datetime(2026, 12, 15, 6, tzinfo=UTC))
        self.assertEqual(v.status, Status.UNDECIDED)

    def test_no_news_decides_status_quo(self):
        with mock.patch.object(http, "get_json", return_value={"articles": []}):
            v = self.news().check(self.market(), datetime(2026, 12, 16, tzinfo=UTC))
        self.assertEqual((v.status, v.winner), (Status.DECIDED, "Yes"))

    def test_any_hit_is_unknown(self):
        hit = {"articles": [{"domain": "reuters.com", "title": "Iran ceasefire violated, officials say"}]}
        with mock.patch.object(http, "get_json", return_value=hit):
            v = self.news().check(self.market(), datetime(2026, 12, 16, tzinfo=UTC))
        self.assertEqual(v.status, Status.UNKNOWN)

    def test_red_flag_exempt_only_for_news(self):
        m, c, now = self.market(), cfg(), datetime(2026, 12, 16, tzinfo=UTC)
        self.assertIsNotNone(check_rules(m, now, c["rules"], c["scan"], family="crypto"))
        self.assertIsNone(check_rules(m, now, c["rules"], c["scan"], family="news"))


class TestGammaPaging(unittest.TestCase):
    START, END = datetime(2026, 12, 20, tzinfo=UTC), datetime(2026, 12, 23, tzinfo=UTC)  # gamma_market ends Dec 22

    def test_reads_every_cursor_page_past_the_old_offset_wall(self):
        # 2,350 markets: more than Gamma's plain /markets lets you reach by offset (2,100)
        from settlebot.polymarket import Gamma
        n, calls = 2350, []

        def fake(url, params, timeout=None):
            calls.append((url, dict(params)))
            self.assertNotIn("offset", params)
            i = int(params.get("after_cursor", "0"))
            rows = [gamma_market(id=str(k)) for k in range(i, min(i + 100, n))]
            return {"markets": rows, **({"next_cursor": str(i + 100)} if i + 100 < n else {})}
        with mock.patch.object(http, "get_json", side_effect=fake):
            g = Gamma("https://g", page_size=500, max_pages=100)
            got = g.markets_ending_between(self.START, self.END)
        self.assertEqual(len(got), n)
        self.assertFalse(g.truncated)
        self.assertTrue(all(u == "https://g/markets/keyset" for u, _ in calls))
        self.assertEqual(calls[0][1]["limit"], 100)
        self.assertNotIn("after_cursor", calls[0][1])
        self.assertEqual([p.get("after_cursor") for _, p in calls[1:3]], ["100", "200"])

    def test_a_failed_page_fails_the_scan_instead_of_cutting_it_short(self):
        from settlebot.polymarket import Gamma
        first = {"markets": [gamma_market(id="1")], "next_cursor": "a"}
        with mock.patch.object(http, "get_json", side_effect=[first, http.HttpError("GET x failed: HTTP 500")]):
            with self.assertRaises(http.HttpError):
                Gamma("https://g").markets_ending_between(self.START, self.END)

    def test_unknown_sort_field_falls_back_to_unsorted(self):
        from settlebot.polymarket import Gamma
        seen = []

        def fake(url, params, timeout=None):
            seen.append(params.get("order"))
            if "order" in params:
                raise http.HttpError("GET x failed: HTTP 422")
            return {"markets": [gamma_market(id="7")]}
        with mock.patch.object(http, "get_json", side_effect=fake), self.assertLogs("settlebot", "WARNING"):
            g = Gamma("https://g")
            got = g.markets_ending_between(self.START, self.END)
            g.markets_ending_between(self.START, self.END)
        self.assertEqual([m.id for m in got], ["7"])
        self.assertEqual(seen, ["volumeNum", "volume_num", None, None])  # refused fields are not retried
        self.assertIsNone(g.sort)

    def test_second_sort_field_is_used_and_remembered(self):
        from settlebot.polymarket import Gamma
        seen = []

        def fake(url, params, timeout=None):
            seen.append((params.get("order"), params.get("after_cursor")))
            if params.get("order") == "volumeNum":
                raise http.HttpError("GET x failed: HTTP 422")
            if "after_cursor" in params:
                return {"markets": [gamma_market(id="2")]}
            return {"markets": [gamma_market(id="1")], "next_cursor": "c1"}
        with mock.patch.object(http, "get_json", side_effect=fake), self.assertLogs("settlebot", "WARNING"):
            g = Gamma("https://g")
            got = g.markets_ending_between(self.START, self.END)
            g.markets_ending_between(self.START, self.END)
        self.assertEqual([m.id for m in got], ["1", "2"])
        self.assertEqual(g.sort, "volume_num")
        self.assertEqual(seen, [("volumeNum", None), ("volume_num", None), ("volume_num", "c1"),
                                ("volume_num", None), ("volume_num", "c1")])

    def test_unexpected_shape_is_an_error(self):
        from settlebot.polymarket import Gamma
        with mock.patch.object(http, "get_json", return_value=[gamma_market()]):
            with self.assertRaises(http.HttpError):
                Gamma("https://g").markets_ending_between(self.START, self.END)

    def test_ecb_number_first_wording(self):
        pred, _ = market_condition("Will the ECB announce a 25 bps increase at the December 2026 meeting?")
        self.assertTrue(pred(25) and not pred(0))


class TestRisk(unittest.TestCase):
    def test_budget_caps(self):
        r = DEFAULTS["risk"]
        self.assertEqual(bet_budget(r, open_total=0, open_event=0, open_family=0), 20.0)
        self.assertEqual(bet_budget(r, open_total=0, open_event=35, open_family=0), 5.0)
        self.assertEqual(bet_budget(r, open_total=500, open_event=0, open_family=0), 0.0)


def book(asks=(), bids=(), ts="1"):
    return OrderBook.from_clob("111", {"asks": [{"price": str(p), "size": str(s)} for p, s in asks],
                                       "bids": [{"price": str(p), "size": str(s)} for p, s in bids], "timestamp": ts})


class TestExchange(unittest.TestCase):
    def setUp(self):
        self.m = Market.from_gamma(gamma_market())
        self.ex = PaperExchange(":memory:", 1000.0, DEFAULTS["fees"])

    def buy(self, price, size, bk, **kw):
        return self.ex.place_order(self.m, "111", "Yes", "crypto", "BUY", price, size, bk, **kw)

    def test_taker_walks_book_with_fees(self):
        bk = book(asks=[(0.992, 8), (0.993, 10), (0.999, 1000)])
        r = self.buy(0.995, 20, bk, tif="FAK")
        self.assertAlmostEqual(r.filled, 18)
        self.assertEqual(r.status, "cancelled")  # FAK remainder cancelled
        fee = taker_fee(8, 0.992, True, self.m.fee_schedule) + taker_fee(10, 0.993, True, self.m.fee_schedule)
        self.assertAlmostEqual(r.fees, fee, places=5)
        self.assertAlmostEqual(self.ex.cash, 1000 - (8 * 0.992 + 10 * 0.993) - fee, places=6)
        self.assertAlmostEqual(self.ex.position("111")["shares"], 18)

    def test_same_snapshot_liquidity_not_reused(self):
        bk = book(asks=[(0.992, 10)])
        self.assertAlmostEqual(self.buy(0.992, 10, bk, tif="FAK").filled, 10)
        self.assertEqual(self.buy(0.992, 10, bk, tif="FAK").filled, 0)

    def test_fok_and_post_only_and_min_size_reject(self):
        bk = book(asks=[(0.992, 8)], bids=[(0.98, 50)])
        self.assertEqual(self.buy(0.992, 10, bk, tif="FOK").status, "rejected")
        self.assertEqual(self.buy(0.992, 6, bk, post_only=True).status, "rejected")
        self.assertEqual(self.buy(0.99, 2, bk).status, "rejected")
        self.assertEqual(self.ex.cash, 1000.0)

    def test_tick_rounding_and_cash_reservation(self):
        bk = book(asks=[(0.995, 100)], bids=[(0.98, 50)])
        r = self.buy(0.98159, 500, bk, tif="GTC")  # tick 0.001 -> 0.981, rests
        o = self.ex.open_orders()[0]
        self.assertEqual((r.status, o["price"]), ("open", 0.981))
        self.assertGreater(self.ex.reserved_cash(), 490)
        self.assertEqual(self.buy(0.981, 600, bk).status, "rejected")  # not enough free cash

    def test_resting_fill_when_ask_crosses(self):
        self.buy(0.985, 50, book(asks=[(0.995, 100)], bids=[(0.98, 10)]), tif="GTC")
        fills = self.ex.on_book(book(asks=[(0.984, 30), (0.99, 100)], bids=[(0.98, 10)], ts="2"))
        self.assertEqual(len(fills), 1)
        o = self.ex.open_orders()[0]
        self.assertEqual((o["status"], o["filled"]), ("partial", 30))
        f = self.ex.db.execute("SELECT * FROM fills").fetchone()
        self.assertEqual((f["price"], f["liquidity"], f["fee"]), (0.985, "maker", 0.0))  # our price, no fee

    def test_resting_fill_through_queue(self):
        self.buy(0.98, 20, book(asks=[(0.995, 100)], bids=[(0.98, 100)]), tif="GTC")  # 100 ahead of us
        self.ex.on_book(book(asks=[(0.995, 100)], bids=[(0.98, 0.0001)], ts="2"))   # level emptied
        o = self.ex.open_orders()[0]  # credit 0.5 * 100 = 50 traded: queue gone, nothing for us yet
        self.assertEqual(o["filled"], 0)
        self.ex.on_book(book(asks=[(0.995, 100)], bids=[(0.98, 0.0001)], ts="3"))
        self.ex.db.execute("UPDATE orders SET level_size = 60, queue_ahead = 0")
        self.ex.on_book(book(asks=[(0.995, 100)], bids=[(0.98, 0)], ts="4"))       # 60 shrink -> 30 credit
        self.assertEqual(self.ex.db.execute("SELECT status, filled FROM orders").fetchone()[:], ("filled", 20))

    def test_gtd_expiry_and_cancel_release_cash(self):
        now = datetime(2026, 12, 21, 12, tzinfo=UTC)
        self.buy(0.98, 100, book(asks=[(0.995, 100)]), tif="GTD", expires_at=now + timedelta(minutes=5), now=now)
        self.assertLess(self.ex.available_cash(), 1000)
        self.ex.on_book(book(asks=[(0.995, 100)], ts="2"), now + timedelta(minutes=6))
        self.assertEqual(self.ex.open_orders(), [])
        self.assertAlmostEqual(self.ex.available_cash(), 1000)

    def test_sell_and_settle(self):
        self.buy(0.99, 100, book(asks=[(0.99, 100)]), tif="FAK")
        sell = self.ex.place_order(self.m, "111", "Yes", "crypto", "SELL", 0.995, 40, book(bids=[(0.996, 25)], ts="2"),
                                   tif="FAK")
        self.assertAlmostEqual(sell.filled, 25)
        self.assertEqual(sell.avg_price, 0.996)
        self.assertEqual(self.ex.place_order(self.m, "111", "Yes", "crypto", "SELL", 0.99, 80,
                                             book(bids=[(0.99, 100)], ts="3")).status, "rejected")  # only 75 left
        pos = self.ex.position("111")
        self.assertAlmostEqual(pos["shares"], 75)
        self.assertGreater(pos["realized"], 0)
        self.assertEqual(self.ex.settle(self.m, "Yes"), 1)
        pos = self.ex.position("111")
        self.assertEqual(pos["status"], "settled")
        cost_all = 100 * 0.99 + taker_fee(100, 0.99, True, self.m.fee_schedule)
        proceeds = 25 * 0.996 - taker_fee(25, 0.996, True, self.m.fee_schedule)
        self.assertAlmostEqual(pos["realized"], proceeds + 75 - cost_all, places=6)
        self.assertAlmostEqual(self.ex.cash, 1000 - cost_all + proceeds + 75, places=6)

    def test_loss_and_split(self):
        self.buy(0.99, 100, book(asks=[(0.99, 100)]), tif="FAK")
        self.ex.settle(self.m, "50-50")
        self.assertAlmostEqual(self.ex.position("111")["payout"], 50)


class FakeGamma:
    def __init__(self, rows, current=None):
        self.rows, self.current = rows, current

    def markets_ending_between(self, start, end):
        return [Market.from_gamma(r) for r in self.rows]

    def market(self, mid):
        return Market.from_gamma(self.current or self.rows[0])


class FakeClob:
    def __init__(self, asks=((0.992, 5000),), bids=((0.99, 5000),)):
        self.asks, self.bids, self.n = asks, bids, 0

    def book(self, token):
        self.n += 1
        return OrderBook.from_clob(token, {"asks": [{"price": str(p), "size": str(s)} for p, s in self.asks],
                                           "bids": [{"price": str(p), "size": str(s)} for p, s in self.bids],
                                           "timestamp": str(self.n)})


class StubChecker:
    family = "crypto"

    def __init__(self, winner, status=Status.DECIDED):
        self.winner, self.status = winner, status

    def matches(self, m):
        return True

    def check(self, m, now):
        return Verdict(self.status, self.winner, "stub evidence")


class TestEngine(unittest.TestCase):
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)

    def engine(self, checker, gamma=None, clob=None, c=None, dry=False):
        c = c or cfg()
        ex = PaperExchange(":memory:", c["risk"]["bankroll_usd"], c["fees"])
        return Engine(c, ex, gamma or FakeGamma([gamma_market()]), clob or FakeClob(), [checker], dry_run=dry), ex

    def test_buy_then_settle(self):
        resolved = gamma_market(closed=True, outcomePrices="[\"1\",\"0\"]")
        eng, ex = self.engine(StubChecker("Yes"), FakeGamma([gamma_market()], resolved))
        res = eng.scan(self.now)
        self.assertEqual(res.traded, ["1001"])
        pos = ex.open_positions()[0]
        self.assertEqual(pos["outcome"], "Yes")
        self.assertAlmostEqual(pos["cost"] / pos["shares"], 0.992 * (1 + 0.07 * 0.008), places=5)
        self.assertLessEqual(pos["cost"], 20.0 + 1e-9)  # 2% of $1000
        self.assertEqual(eng.scan(self.now).traded, [])  # no double buy
        mres = eng.manage(self.now)
        self.assertEqual(mres.settled, 1)
        pos = ex.db.execute("SELECT * FROM positions").fetchone()
        self.assertEqual(pos["status"], "settled")
        self.assertAlmostEqual(pos["realized"], pos["bought"] - (pos["bought"] * 0.992 + pos["fees"]), places=6)

    def test_contradiction_is_skipped(self):
        eng, ex = self.engine(StubChecker("No"))
        res = eng.scan(self.now)
        self.assertEqual(res.traded, [])
        self.assertIn("CONTRADICTION", res.rows[0]["reason"])

    def test_dry_run_places_nothing(self):
        eng, ex = self.engine(StubChecker("Yes"), dry=True)
        res = eng.scan(self.now)
        self.assertEqual(res.rows[0]["decision"], "would trade")
        self.assertEqual(ex.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

    def test_maker_entry_rests_then_cancels_when_unconfirmed(self):
        c = cfg()
        c.raw["entry"]["mode"] = "maker"
        chk = StubChecker("Yes")
        eng, ex = self.engine(chk, c=c, clob=FakeClob(asks=((0.995, 100),), bids=((0.988, 100),)))
        res = eng.scan(self.now)
        self.assertEqual(res.rows[0]["decision"], "resting")
        o = ex.open_orders()[0]
        self.assertEqual((o["price"], o["post_only"], o["tif"]), (0.989, 1, "GTD"))
        chk.status, chk.winner = Status.UNKNOWN, None
        eng._verdicts.clear()
        self.assertEqual(eng.manage(self.now).cancelled, 1)
        self.assertEqual(ex.open_orders(), [])
        self.assertAlmostEqual(ex.available_cash(), 1000.0)

    def test_emergency_exit_on_dispute(self):
        eng, ex = self.engine(StubChecker("Yes"))
        eng.scan(self.now)
        disputed = gamma_market(umaResolutionStatuses="[\"proposed\", \"disputed\"]")
        eng.gamma = FakeGamma([gamma_market()], disputed)
        eng.clob = FakeClob(bids=((0.9, 5000),))
        mres = eng.manage(self.now)
        self.assertEqual(mres.exits, 1)
        pos = ex.db.execute("SELECT * FROM positions").fetchone()
        self.assertEqual(pos["status"], "closed")
        self.assertLess(pos["realized"], 0)
        o = ex.db.execute("SELECT * FROM orders WHERE side = 'SELL'").fetchone()
        self.assertEqual((o["purpose"], o["tif"]), ("exit", "FAK"))

    def test_no_entry_when_ask_above_max(self):
        eng, ex = self.engine(StubChecker("Yes"), clob=FakeClob(asks=((0.999, 5000),)))
        res = eng.scan(self.now)
        self.assertEqual(res.traded, [])
        self.assertIn("above max", res.rows[0]["reason"])

    def test_report_runs(self):
        from settlebot.report import report
        resolved = gamma_market(closed=True, outcomePrices="[\"1\",\"0\"]")
        eng, ex = self.engine(StubChecker("Yes"), FakeGamma([gamma_market()], resolved))
        eng.scan(self.now)
        eng.manage(self.now)
        out = report(ex)
        self.assertIn("outcome right 1", out)
        self.assertIn("taker fills: 1", out)


if __name__ == "__main__":
    unittest.main()
