"""Regression tests for the outside audit (AUD-xxx ids in each test name or docstring)."""
from __future__ import annotations

import io
import json
import math
import os
import sqlite3
import tempfile
import types
import unittest
import urllib.request
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

from settlebot import http
from settlebot.checkers import Status, build_checkers
from settlebot.checkers.crypto import CryptoChecker
from settlebot.checkers.news import NewsChecker, domain_allowed
from settlebot.config import DEFAULTS, Config, ConfigError, _merge, validate
from settlebot.engine import Engine
from settlebot.exchange import SCHEMA_VERSION, PaperExchange
from settlebot.polymarket import Clob, Gamma, Market, OrderBook
from settlebot.report import report
from tests.test_bot import FakeClob, FakeGamma, StubChecker, book, cfg, gamma_market

UTC = timezone.utc
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)  # matches TestEngine.now (market ends Dec 22)


def raw(**over) -> dict:
    return _merge(DEFAULTS, over)


class FakeResp:
    def __init__(self, body: bytes, length: str | None = None):
        self._b, self.headers = io.BytesIO(body), {}
        if length is not None:
            self.headers["Content-Length"] = length

    def read(self, n=-1):
        return self._b.read(n)


# ----------------------------------------------------------------------------- http
class TestHttp(unittest.TestCase):
    def test_aud014_plain_http_refused(self):
        with self.assertRaises(http.HttpError):
            http.get("http://gamma-api.polymarket.com/markets")
        with self.assertRaises(http.HttpError):
            http.get("file:///etc/passwd")

    def test_aud021_redirect_to_http_refused(self):
        h = http._HttpsOnlyRedirect()
        req = urllib.request.Request("https://a.example/x")
        with self.assertRaises(http.HttpError):
            h.redirect_request(req, None, 302, "Found", {}, "http://a.example/y")

    def test_aud017_authorization_dropped_on_cross_host_redirect(self):
        h = http._HttpsOnlyRedirect()
        req = urllib.request.Request("https://api.pandascore.co/x", headers={"Authorization": "Bearer s3cret"})
        same = h.redirect_request(req, None, 302, "Found", {}, "https://api.pandascore.co/y")
        other = h.redirect_request(req, None, 302, "Found", {}, "https://evil.example/y")
        self.assertIn("Bearer s3cret", str(same.header_items()))
        self.assertNotIn("s3cret", str(other.header_items()))

    def test_aud047_secrets_not_in_error_messages(self):
        url = "https://user:pw@api.example.com/v1/x?token=s3cret&key=abc"
        self.assertEqual(http.redact(url), "https://api.example.com/v1/x?…")
        with mock.patch.object(http._OPENER, "open", side_effect=TimeoutError()), \
                mock.patch.object(http.time, "sleep"):
            with self.assertRaises(http.HttpError) as cm:
                http.get("https://api.example.com/v1/x", {"token": "s3cret"}, retries=2)
        self.assertNotIn("s3cret", str(cm.exception))

    def test_aud005_body_size_capped(self):
        with self.assertRaises(http.HttpError):
            http._read_capped(FakeResp(b"x" * 11), 10)
        with self.assertRaises(http.HttpError):
            http._read_capped(FakeResp(b"x", length="999999999"), 10)
        self.assertEqual(http._read_capped(FakeResp(b"x" * 10), 10), b"x" * 10)

    def test_aud005_invalid_json_is_http_error(self):
        with mock.patch.object(http, "get", return_value=b"<html>oops</html>"):
            with self.assertRaises(http.HttpError):
                http.get_json("https://api.example.com/x")

    def test_no_sleep_after_last_attempt(self):
        with mock.patch.object(http._OPENER, "open", side_effect=TimeoutError()), \
                mock.patch.object(http.time, "sleep") as sl:
            with self.assertRaises(http.HttpError):
                http.get("https://api.example.com/x", retries=3)
        self.assertEqual(sl.call_count, 2)


# ------------------------------------------------------------------------ parsing
class TestDataValidation(unittest.TestCase):
    def test_aud016_nan_and_out_of_range_prices_rejected(self):
        for bad in ('["NaN", "0.5"]', '["Infinity", "0"]', '["1.2", "-0.2"]'):
            with self.assertRaises(ValueError, msg=bad):
                Market.from_gamma(gamma_market(outcomePrices=bad))

    def test_aud016_nan_best_ask_ignored(self):
        m = Market.from_gamma(gamma_market(bestAsk="nan", bestBid="inf"))
        self.assertIsNone(m.best_ask)
        self.assertIsNone(m.best_bid)

    def test_aud016_bad_book_levels_dropped(self):
        b = OrderBook.from_clob("111", {"asks": [{"price": "nan", "size": "5"}, {"price": "1.5", "size": "5"},
                                                 {"price": "0.99", "size": "-1"}, {"price": "0.99", "size": "10"},
                                                 "junk"],
                                        "bids": [{"price": "0.98"}], "timestamp": 123})
        self.assertEqual([(l.price, l.size) for l in b.asks], [(0.99, 10.0)])
        self.assertEqual(b.bids, [])
        self.assertEqual(b.timestamp, "123")
        with self.assertRaises(ValueError):
            OrderBook.from_clob("111", ["not", "a", "dict"])

    def test_aud030_malformed_rows_counted_not_silent(self):
        rows = [gamma_market(id="1"), gamma_market(id="2", outcomePrices='["nan","x"]'), "garbage"]
        with mock.patch.object(http, "get_json", side_effect=[{"markets": rows}]), self.assertLogs("settlebot", "WARNING"):
            g = Gamma("https://g", page_size=100, max_pages=5)
            got = g.markets_ending_between(NOW - timedelta(days=1), NOW + timedelta(days=9))
        self.assertEqual([m.id for m in got], ["1"])
        self.assertEqual(g.malformed, 2)
        self.assertFalse(g.truncated)

    def test_aud030_page_cap_is_reported(self):
        pages = iter({"markets": [gamma_market(id=f"{p}-{i}") for i in range(100)], "next_cursor": f"c{p}"}
                     for p in range(5))
        with mock.patch.object(http, "get_json", side_effect=lambda *a, **k: next(pages)), \
                self.assertLogs("settlebot", "WARNING"):
            g = Gamma("https://g", page_size=100, max_pages=2)
            g.markets_ending_between(NOW - timedelta(days=1), NOW + timedelta(days=9))
        self.assertTrue(g.truncated)

    def test_aud005_malformed_single_market_and_book_are_http_errors(self):
        with mock.patch.object(http, "get_json", return_value=gamma_market(outcomePrices='["nan","1"]')):
            with self.assertRaises(http.HttpError):
                Gamma("https://g").market("1001")
        with mock.patch.object(http, "get_json", return_value=["not a book"]):
            with self.assertRaises(http.HttpError):
                Clob("https://c").book("111")


# ------------------------------------------------------------------------ checkers
class TestCheckers(unittest.TestCase):
    def test_aud015_news_domain_allowlist_is_exact(self):
        allow = ["reuters.com", "bbc.co.uk"]
        self.assertTrue(domain_allowed("reuters.com", allow))
        self.assertTrue(domain_allowed("uk.reuters.com", allow))
        self.assertFalse(domain_allowed("evilreuters.com", allow))
        self.assertFalse(domain_allowed("reuters.com.evil.net", allow))
        self.assertFalse(domain_allowed("notbbc.co.uk", allow))

    def test_aud015_news_ignores_lookalike_domains(self):
        c = NewsChecker(dict(DEFAULTS["checkers"]["news"], enabled=True))
        arts = {"articles": [{"domain": "evilreuters.com", "title": "x"}, {"domain": "www.reuters.com", "title": "y"}]}
        with mock.patch.object(http, "get_json", return_value=arts):
            n, titles = c.gdelt_count("ceasefire", NOW - timedelta(days=1), NOW)
        self.assertEqual((n, titles), (1, ["y"]))

    def test_aud020_experimental_checker_off_unless_enabled(self):
        fams = lambda c: {x.family for x in build_checkers(c)}  # noqa: E731
        base = json.loads(json.dumps(DEFAULTS["checkers"]))
        self.assertNotIn("news", fams(base))
        no_flag = dict(base, news={k: v for k, v in base["news"].items() if k != "enabled"})
        self.assertNotIn("news", fams(no_flag))
        self.assertNotIn("news", fams({k: v for k, v in base.items() if k != "news"}))
        self.assertIn("news", fams(dict(base, news=dict(base["news"], enabled=True))))
        self.assertIn("crypto", fams(base))

    def test_aud018_klines_stops_when_a_page_does_not_advance(self):
        c = CryptoChecker(DEFAULTS["checkers"]["crypto"])
        stuck = [[0, "1", "2", "0.5", "1"]] * 1000  # a full page whose open time never advances
        with mock.patch.object(http, "get_json", return_value=stuck) as g:
            c.klines("BTCUSDT", "1m", datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC))
        self.assertEqual(g.call_count, 1)

    def test_aud018_klines_page_count_is_capped(self):
        c = CryptoChecker(DEFAULTS["checkers"]["crypto"])
        t = {"ms": int(datetime(2020, 1, 1, tzinfo=UTC).timestamp() * 1000)}

        def full_page(*a, **k):  # full 1,000-candle pages over a 6-year window (~3,000 pages uncapped)
            rows = [[t["ms"] + i * 60_000, "1", "2", "0.5", "1"] for i in range(1000)]
            t["ms"] += 1000 * 60_000
            return rows
        with mock.patch.object(http, "get_json", side_effect=full_page) as g:
            c.klines("BTCUSDT", "1m", datetime(2020, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC))
        self.assertEqual(g.call_count, 50)

    def test_aud019_checker_exception_becomes_unknown_not_trade(self):
        class Boom(StubChecker):
            def check(self, m, now):
                raise KeyError("missing field")
        c = cfg()
        ex = PaperExchange(":memory:", 1000.0, c["fees"])
        eng = Engine(c, ex, FakeGamma([gamma_market()]), FakeClob(), [Boom("Yes")])
        res = eng.scan(NOW)
        self.assertEqual(res.traded, [])
        self.assertIn("checker error", res.rows[0]["reason"])


# -------------------------------------------------------------------------- config
class TestConfig(unittest.TestCase):
    def test_defaults_and_examples_are_valid(self):
        validate(raw())

    def test_aud003_bad_values_rejected(self):
        bad = [
            {"mode": "live"},
            {"scan_interval_sec": 0},
            {"manage_interval_sec": -5},
            {"scan_interval_sec": "60"},
            {"risk": {"bankroll_usd": 0}},
            {"risk": {"bankroll_usd": float("nan")}},
            {"risk": {"max_bet_fraction": 1.5}},
            {"risk": {"min_bet_usd": 100, "max_bet_usd": 50}},
            {"scan": {"min_price": 0.999, "max_price": 0.99}},
            {"scan": {"max_price": 1.0}},
            {"scan": {"min_price": float("inf")}},
            {"entry": {"mode": "market"}},
            {"entry": {"taker_tif": "GTC"}},
            {"entry": {"slippage_ticks": 1.5}},
            {"api": {"page_size": 0}},
            {"api": {"gamma_url": "http://gamma-api.polymarket.com"}},
            {"checkers": {"crypto": {"klines_url": "http://x"}}},
            {"checkers": {"news": {"enabled": "yes"}}},
            {"exchange": {"queue_credit": 2}},
        ]
        for over in bad:
            with self.assertRaises(ConfigError, msg=over):
                validate(raw(**over))

    def test_aud017_pandascore_token_only_to_pandascore(self):
        with self.assertRaises(ConfigError):
            validate(raw(checkers={"esports": {"pandascore_url": "https://attacker.example"}}))
        validate(raw(checkers={"esports": {"pandascore_url": "https://api.pandascore.co"}}))

    def test_aud007_zero_bankroll_refused_at_start(self):
        with self.assertRaises(ValueError):
            PaperExchange(":memory:", 0.0, DEFAULTS["fees"])


# -------------------------------------------------------------------------- storage
class TestStorage(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "t.db")

    def test_aud004_starting_cash_is_committed(self):
        ex = PaperExchange(self.path, 1000.0, DEFAULTS["fees"])
        ex.db.close()  # no explicit commit by the caller
        ex2 = PaperExchange(self.path, 5.0, DEFAULTS["fees"])
        self.assertEqual((ex2.cash, ex2.starting_cash), (1000.0, 1000.0))
        self.assertEqual(ex2.db.execute("SELECT COUNT(*) FROM cash_log").fetchone()[0], 1)
        ex2.db.close()

    def test_aud009_wal_and_busy_timeout(self):
        ex = PaperExchange(self.path, 1000.0, DEFAULTS["fees"])
        self.assertEqual(ex.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertGreaterEqual(ex.db.execute("PRAGMA busy_timeout").fetchone()[0], 30000)
        ex.db.close()

    def test_aud010_old_database_is_migrated(self):
        from settlebot.exchange import SCHEMA_V1
        db = sqlite3.connect(self.path)
        db.executescript(SCHEMA_V1)  # v1 tables (dollars as floats), no user_version
        db.execute("INSERT INTO account VALUES ('cash', 900), ('starting_cash', 1000)")
        db.execute("INSERT INTO cash_log (ts, delta, balance, reason) VALUES ('t', 900, 900, 'x')")
        db.commit()
        db.close()
        ex = PaperExchange(self.path, 1000.0, DEFAULTS["fees"])
        cols = {r[1] for r in ex.db.execute("PRAGMA table_info(positions)")}
        self.assertTrue({"mark", "mark_ts"} <= cols)
        self.assertEqual(ex.db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(ex.cash, 900.0)
        ex.db.close()
        PaperExchange(self.path, 1000.0, DEFAULTS["fees"]).db.close()  # reopening is a no-op

    def test_aud010_newer_schema_refused(self):
        PaperExchange(self.path, 1000.0, DEFAULTS["fees"]).db.close()
        db = sqlite3.connect(self.path)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        db.commit()
        db.close()
        with self.assertRaises(RuntimeError):
            PaperExchange(self.path, 1000.0, DEFAULTS["fees"])

    def test_aud054_backup_is_checked_copy(self):
        ex = PaperExchange(self.path, 1000.0, DEFAULTS["fees"])
        dest = ex.backup(os.path.join(self.dir, "b", "copy.db"))
        ex.db.close()
        db = sqlite3.connect(dest)
        # stored as integer millionths of a dollar
        self.assertEqual(db.execute("SELECT value FROM account WHERE key='cash'").fetchone()[0], 1_000_000_000)
        db.close()

    def test_aud054_backup_fails_loudly_if_copy_is_corrupt(self):
        ex = PaperExchange(self.path, 1000.0, DEFAULTS["fees"])
        with mock.patch.object(PaperExchange, "_integrity_check", return_value="*** page 2 is corrupt"):
            with self.assertRaises(RuntimeError):
                ex.backup(os.path.join(self.dir, "bad.db"))
        self.assertEqual(PaperExchange._integrity_check(self.path), "ok")
        ex.db.close()

    def test_aud006_old_observations_pruned(self):
        ex = PaperExchange(":memory:", 1000.0, DEFAULTS["fees"])
        m = Market.from_gamma(gamma_market())
        ex.observe(m, "Yes", 0.99, "crypto", "skipped", "x")
        ex.db.execute("UPDATE observations SET ts = '2020-01-01T00:00:00Z'")
        ex.observe(m, "Yes", 0.99, "crypto", "skipped", "y")
        self.assertEqual(ex.prune_observations(30), 1)
        self.assertEqual(ex.prune_observations(0), 0)  # 0 = keep forever
        self.assertEqual(ex.db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 1)

    def test_aud050_second_run_refused(self):
        from settlebot.__main__ import AlreadyRunning, acquire_lock
        fh = acquire_lock(self.path)
        try:
            with self.assertRaises(AlreadyRunning):
                acquire_lock(self.path)
        finally:
            fh.close()
        acquire_lock(self.path).close()  # free again once the first holder exits

    def test_aud034_reconcile_catches_tampering(self):
        ex = PaperExchange(":memory:", 1000.0, DEFAULTS["fees"])
        m = Market.from_gamma(gamma_market())
        ex.place_order(m, "111", "Yes", "crypto", "BUY", 0.992, 10, book(asks=[(0.992, 100)]), tif="FAK")
        self.assertEqual(ex.reconcile(), [])
        ex.db.execute("UPDATE account SET value = value + 5 WHERE key = 'cash'")
        ex.db.execute("UPDATE positions SET shares = shares + 1")
        bad = ex.reconcile()
        self.assertEqual(len(bad), 2, bad)


# --------------------------------------------------------------------------- engine
class TestEngineResilience(unittest.TestCase):
    def test_aud008_one_bad_market_does_not_stop_manage(self):
        c = cfg()
        ex = PaperExchange(":memory:", 1000.0, c["fees"])
        for mid, tok in (("A", "a1"), ("B", "b1")):
            m = Market.from_gamma(gamma_market(id=mid, clobTokenIds=json.dumps([tok, tok + "x"])))
            ex.place_order(m, tok, "Yes", "crypto", "BUY", 0.98, 10, book(asks=[(0.992, 100)]), tif="GTC")

        class G:
            def market(self, mid):
                if mid == "A":
                    raise ZeroDivisionError("bad data")
                return Market.from_gamma(gamma_market(id="B", clobTokenIds='["b1", "b1x"]'))
        eng = Engine(c, ex, G(), FakeClob(), [StubChecker("Yes")])
        with self.assertLogs("settlebot", "ERROR"):
            res = eng.manage(NOW)
        self.assertEqual((res.markets, res.errors), (2, 1))
        self.assertTrue(any("A: manage failed" in n for n in res.notes))

    def test_aud051_error_mid_fill_rolls_back(self):
        c = cfg()
        ex = PaperExchange(":memory:", 1000.0, c["fees"])
        eng = Engine(c, ex, FakeGamma([gamma_market()]), FakeClob(), [StubChecker("Yes")])
        real = ex._fill

        def half_then_boom(*a, **k):
            real(*a, **k)          # cash, fill and position rows written...
            raise OSError("disk")  # ...then the process hits an error before commit
        with mock.patch.object(ex, "_fill", side_effect=half_then_boom), self.assertLogs("settlebot", "ERROR"):
            res = eng.scan(NOW)
        self.assertEqual(res.errors, 1)
        ex.db.commit()  # a later commit must not persist the half-applied fill
        self.assertEqual(ex.cash, 1000.0)
        self.assertEqual(ex.db.execute("SELECT COUNT(*) FROM fills").fetchone()[0], 0)
        self.assertEqual(ex.reconcile(), [])

    def test_aud051_error_mid_settlement_rolls_back(self):
        c = cfg()
        ex = PaperExchange(":memory:", 1000.0, c["fees"])
        eng = Engine(c, ex, FakeGamma([gamma_market()]), FakeClob(), [StubChecker("Yes")])
        eng.scan(NOW)
        before = (ex.cash, ex.open_positions()[0]["shares"])
        eng.gamma = FakeGamma([gamma_market()], gamma_market(closed=True, outcomePrices='["1","0"]'))
        real = ex._move_cash

        def pay_then_boom(*a, **k):
            real(*a, **k)
            raise OSError("disk")
        with mock.patch.object(ex, "_move_cash", side_effect=pay_then_boom), self.assertLogs("settlebot", "ERROR"):
            res = eng.manage(NOW)
        self.assertEqual(res.errors, 1)
        ex.db.commit()
        self.assertEqual((ex.cash, ex.open_positions()[0]["shares"]), before)
        self.assertEqual(ex.reconcile(), [])

    def test_aud055_caches_are_bounded(self):
        c = cfg()
        ex = PaperExchange(":memory:", 1000.0, c["fees"])
        eng = Engine(c, ex, FakeGamma([gamma_market()]), FakeClob(), [StubChecker("Yes")], dry_run=True)
        eng.scan(NOW)
        self.assertIn("1001", eng._verdicts)
        eng._verdicts["old"] = (NOW - timedelta(days=2), eng._verdicts["1001"][1])
        ex._used["gone"] = (("1", 1), {})
        eng.manage(NOW)
        self.assertNotIn("old", eng._verdicts)
        self.assertIn("1001", eng._verdicts)
        self.assertNotIn("gone", ex._used)

    def test_aud022_positions_marked_at_best_bid(self):
        c = cfg()
        ex = PaperExchange(":memory:", 1000.0, c["fees"])
        eng = Engine(c, ex, FakeGamma([gamma_market()]), FakeClob(), [StubChecker("Yes")])
        eng.scan(NOW)
        eq_cost = ex.equity()
        _, unmarked = ex.marked_equity()
        self.assertEqual(unmarked, 1)
        eng.clob = FakeClob(bids=((0.5, 5000),))
        eng.manage(NOW)
        meq, unmarked = ex.marked_equity()
        shares = ex.open_positions()[0]["shares"]
        self.assertEqual(unmarked, 0)
        self.assertAlmostEqual(meq, ex.cash + shares * 0.5)
        self.assertLess(meq, eq_cost)


# --------------------------------------------------------------------------- report
class TestReport(unittest.TestCase):
    def setUp(self):
        self.ex = PaperExchange(":memory:", 1000.0, DEFAULTS["fees"])
        self.m = Market.from_gamma(gamma_market())

    def test_aud007_report_survives_zero_starting_cash(self):
        self.ex.db.execute("UPDATE account SET value = 0 WHERE key = 'starting_cash'")
        self.assertIn("(n/a)", report(self.ex))

    def test_aud026_results_labeled_hypothetical(self):
        out = report(self.ex)
        self.assertIn("HYPOTHETICAL", out)
        self.assertIn("books reconcile: OK", out)

    def test_aud023_aud035_early_exits_and_partial_sells_count(self):
        ex, m = self.ex, self.m
        ex.place_order(m, "111", "Yes", "crypto", "BUY", 0.99, 100, book(asks=[(0.99, 1000)]), tif="FAK")
        # sell half at a loss: position stays open with negative realized P&L
        ex.place_order(m, "111", "Yes", "crypto", "SELL", 0.5, 50, book(bids=[(0.5, 1000)]), tif="FAK",
                       purpose="exit")
        out = report(ex)
        self.assertIn("partial sells", out)
        self.assertNotIn("realized P&L, all positions: $0.00", out)
        # sell the rest early: counts as a finished, losing trade in the win rate
        ex.place_order(m, "111", "Yes", "crypto", "SELL", 0.5, 50, book(bids=[(0.5, 1000)], ts="2"), tif="FAK",
                       purpose="exit")
        out = report(ex)
        self.assertIn("finished trades: 1  profitable 0  win rate 0.00%", out)

    def test_aud006_report_groups_in_sql(self):
        for i in range(500):
            self.ex.observe(self.m, "Yes", 0.99, "crypto", "skipped", f"no checker: {i}")
        out = report(self.ex)
        self.assertIn("   500  skipped     no checker", out)


class TestWorkflows(unittest.TestCase):
    ROOT = os.path.join(os.path.dirname(__file__), "..", ".github", "workflows")

    def read(self, name):
        with open(os.path.join(self.ROOT, name)) as f:
            return f.read()

    def test_aud001_tests_run_on_push_and_pull_request(self):
        wf = self.read("tests.yml")
        self.assertRegex(wf, r"(?m)^on:\s*\n(\s+push:.*\n)(\s+pull_request:)")
        self.assertIn("unittest discover", wf)

    def test_aud013_actions_pinned_to_commit_sha(self):
        import re
        for name in ("tests.yml", "live-paper-test.yml"):
            uses = re.findall(r"(?m)^\s*-?\s*uses:\s*(\S+)", self.read(name))
            self.assertTrue(uses, name)
            for u in uses:
                self.assertRegex(u, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$", f"{name}: {u} is not pinned to a commit")

    def test_aud002_no_masked_failures(self):
        for name in ("tests.yml", "live-paper-test.yml"):
            wf = self.read(name)
            self.assertNotIn("|| true", wf, name)
            self.assertNotIn("continue-on-error", wf, name)
            self.assertRegex(wf, r"(?m)^defaults:\s*\n\s+run:\s*\n\s+shell: bash", name)  # -eo pipefail
        self.assertIn("name: Verdict", self.read("live-paper-test.yml"))


class TestCli(unittest.TestCase):
    def test_aud057_aud052_run_loop_uses_monotonic_clock_and_flags_failure_streaks(self):
        from settlebot import __main__ as cli

        class Ex:
            def rollback(self): pass
            def prune_observations(self, days): return 0
            def marked_equity(self): return 0.0, 0

        class Eng:
            ex = Ex()
            def manage(self): raise RuntimeError("source down")
            def scan(self): raise RuntimeError("source down")

        t = {"now": 1000.0}

        def mono():
            t["now"] += 7.0
            return t["now"]

        def wall(*_):
            raise AssertionError("wall clock used for scheduling")
        # Only the bot's own `time` is replaced; logging keeps the real clock (3.11/3.12 call time.time()).
        fake_time = types.SimpleNamespace(monotonic=mono, sleep=lambda s: None, time=wall)
        d = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {"SETTLEBOT_DB": os.path.join(d, "x.db")}), \
                mock.patch.object(cli, "make_engine", return_value=Eng()), \
                mock.patch.object(cli, "time", fake_time), \
                mock.patch.object(cli.signal, "signal"), \
                self.assertLogs("settlebot", "ERROR") as logs:
            self.assertEqual(cli.main(["run", "--minutes", "30"]), 0)
        self.assertTrue(any("cycles in a row have failed" in m for m in logs.output))

    def test_aud054_backup_command(self):
        from settlebot.__main__ import main
        d = tempfile.mkdtemp()
        with mock.patch.dict(os.environ, {"SETTLEBOT_DB": os.path.join(d, "x.db")}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(main(["backup", os.path.join(d, "bk.db")]), 0)
        self.assertIn("backup written and checked", buf.getvalue())
        self.assertTrue(os.path.exists(os.path.join(d, "bk.db")))


if __name__ == "__main__":
    unittest.main()


class TestMutationHarness(unittest.TestCase):
    def test_mutation_log_names_each_failing_test_and_its_error(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "mutation_check", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                           "scripts", "mutation_check.py"))
        mc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mc)
        sep, dash = "=" * 70, "-" * 70
        out = (f"F.E\n{sep}\nFAIL: test_a (tests.test_x.TestA.test_a)\n{dash}\nTraceback (most recent call last):\n"
               f'  File "x.py", line 1, in test_a\nAssertionError: 1 != 2\n\n{sep}\n'
               f"ERROR: test_b (tests.test_x.TestB)\n{dash}\nTraceback (most recent call last):\n"
               f'  File "x.py", line 9\nsettlebot.http.HttpError: refusing non-https URL\n\n{dash}\n'
               f"Ran 3 tests in 0.1s\n\nFAILED (failures=1, errors=1)\n")
        self.assertEqual(mc.failures(out), ["FAIL TestA.test_a: AssertionError: 1 != 2",
                                            "ERROR TestB.test_b: settlebot.http.HttpError: refusing non-https URL"])
