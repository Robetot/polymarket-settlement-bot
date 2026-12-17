"""Crypto price markets resolved on Binance 1-minute candles.

Handles three families (Yes/No outcomes, description must name Binance):
  * "above X on <date>"        -> close of the 1m candle at the market's endDate
    (also "greater than X"; "below X" / "less than X" use the same candle)
  * "between X and Y on <date>" -> same candle
  * "reach X" / "dip to X" over a date window -> any 1m High >= X / Low <= X in the window

Questions with negation or inclusive wording ("not", "at least", "or equal"...) or with both
"above" and "below" are left unknown, as are above/below questions whose rules don't say
higher/lower than.

Decided only from candles that have fully closed. A touch decides "Yes" as soon as it
happens; "No" on a touch market is decided only after the whole window has closed.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .. import http
from ..polymarket import Market
from .base import Checker, Verdict, yes_no

ET = ZoneInfo("America/New_York")

ASSETS = {
    "bitcoin": "BTCUSDT", "btc": "BTCUSDT",
    "ethereum": "ETHUSDT", "eth": "ETHUSDT",
    "solana": "SOLUSDT", "sol": "SOLUSDT",
    "xrp": "XRPUSDT", "ripple": "XRPUSDT",
    "dogecoin": "DOGEUSDT", "doge": "DOGEUSDT",
    "bnb": "BNBUSDT",
}
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1)}

NUM = r"\$?([\d][\d,]*(?:\.\d+)?)\s*(k)?"
RE_ABOVE = re.compile(rf"\b(?:above|greater than)\s+{NUM}", re.I)
RE_BELOW = re.compile(rf"\b(?:below|less than)\s+{NUM}", re.I)
RE_BETWEEN = re.compile(rf"\bbetween\s+{NUM}\s+and\s+{NUM}", re.I)
RE_REACH = re.compile(rf"\b(reach|hit)\s+{NUM}", re.I)
RE_DIP = re.compile(rf"\bdip\s+to\s+{NUM}", re.I)
RE_RANGE = re.compile(r"\b(january|february|march|april|may|june|july|august|september|october|"
                      r"november|december)\s+(\d{1,2})(?:\s*[-–]\s*(?:(january|february|march|april|may|"
                      r"june|july|august|september|october|november|december)\s+)?(\d{1,2}))?", re.I)
RE_ET_TIME = re.compile(r"\b(\d{1,2}):(\d{2})\s*(am|pm|a\.m\.|p\.m\.)?\s*(?:in the\s+)?ET\b", re.I)
# Wording the parser does not model: negation, inclusive bounds, "or more"-style tails.
# Any of these in the question makes the verdict unknown rather than risk reading it backwards.
RE_HEDGE = re.compile(r"\b(?:not|never|or equal|equal to|at least|at most|no more than|no less than|"
                      r"or more|or less|or higher|or lower|or above|or below)\b|n't\b", re.I)
RE_PAIR =re.compile(r"\b([A-Z]{2,10})\s*/?\s*USDT\b")


def _num(s: str, k: str | None) -> float:
    v = float(s.replace(",", ""))
    return v * 1000 if k else v


def asset_symbol(m: Market) -> str | None:
    pair = RE_PAIR.search(m.description)
    if pair:
        return f"{pair.group(1)}USDT"
    q = m.question.lower()
    for word, sym in ASSETS.items():
        if re.search(rf"\b{re.escape(word)}\b", q):
            return sym
    return None


def window_from_question(q: str, end: datetime) -> tuple[datetime, datetime] | None:
    """'December 15-21' -> [Dec 15 00:00 ET, Dec 21 24:00 ET]; 'on December 16' -> that ET day."""
    mt = RE_RANGE.search(q)
    if not mt:
        return None
    m1, d1, m2, d2 = mt.group(1).lower(), int(mt.group(2)), mt.group(3), mt.group(4)
    year = end.astimezone(ET).year
    start_month = MONTHS[m1]
    end_month = MONTHS[m2.lower()] if m2 else start_month
    end_day = int(d2) if d2 else d1
    start_year = year - 1 if start_month == 12 and end.astimezone(ET).month == 1 else year
    try:
        start = datetime(start_year, start_month, d1, tzinfo=ET)
        stop = datetime(year, end_month, end_day, tzinfo=ET) + timedelta(days=1)
    except ValueError:
        return None
    return start.astimezone(timezone.utc), stop.astimezone(timezone.utc)


class CryptoChecker(Checker):
    family = "crypto"

    def matches(self, m: Market) -> bool:
        return yes_no(m) and "binance" in m.description.lower() and asset_symbol(m) is not None

    # -- data ---------------------------------------------------------------
    def klines(self, symbol: str, interval: str, start: datetime, end: datetime) -> list[list]:
        out: list[list] = []
        cursor = int(start.timestamp() * 1000)
        stop = int(end.timestamp() * 1000) - 1
        for _ in range(50):  # hard cap: 50 pages = 50,000 candles, far more than any market window
            if cursor > stop:
                break
            rows = http.get_json(self.cfg["klines_url"], {
                "symbol": symbol, "interval": interval, "startTime": cursor, "endTime": stop,
                "limit": 1000})
            if not isinstance(rows, list) or not rows:
                break
            out.extend(rows)
            nxt = int(rows[-1][0]) + 1
            if nxt <= cursor:
                break  # no progress: stop instead of looping
            cursor = nxt
            if len(rows) < 1000:
                break
        return out

    def extremes(self, symbol: str, start: datetime, end: datetime, now: datetime
                 ) -> tuple[float | None, float | None, datetime]:
        """Max high / min low over fully closed 1m candles in [start, min(end, now))."""
        upto = min(end, now.replace(second=0, microsecond=0))
        if upto <= start:
            return None, None, start
        # Whole hours via 1h candles, edges via 1m candles (same Binance data).
        h0 = start if start.minute == 0 and start.second == 0 else \
            (start + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        h1 = upto.replace(minute=0, second=0, microsecond=0)
        rows: list[list] = []
        if h1 > h0:
            rows += self.klines(symbol, "1h", h0, h1)
            rows += self.klines(symbol, "1m", start, h0) if h0 > start else []
            rows += self.klines(symbol, "1m", h1, upto) if upto > h1 else []
        else:
            rows += self.klines(symbol, "1m", start, upto)
        if not rows:
            return None, None, start
        highs = [float(r[2]) for r in rows]
        lows = [float(r[3]) for r in rows]
        if not all(math.isfinite(x) and x > 0 for x in highs + lows):
            raise ValueError("non-finite or non-positive candle prices")
        hi, lo = max(highs), min(lows)
        return hi, lo, upto

    # -- logic --------------------------------------------------------------
    def check(self, m: Market, now: datetime) -> Verdict:
        sym = asset_symbol(m)
        if not sym or m.end_date is None:
            return Verdict.unknown("no asset or end date")
        q = m.question
        if RE_HEDGE.search(q):
            return Verdict.unknown("question has negation or inclusive wording the parser does not model")
        if RE_ABOVE.search(q) and RE_BELOW.search(q):
            return Verdict.unknown("question says both above and below")
        try:
            if (b := RE_BETWEEN.search(q)):
                lo, hi = _num(b.group(1), b.group(2)), _num(b.group(3), b.group(4))
                return self._close_at(m, now, sym, lambda c: lo <= c <= hi,
                                      f"{sym} close in [{lo:g}, {hi:g}]", edges=(lo, hi))
            if (a := RE_ABOVE.search(q)):
                x = _num(a.group(1), a.group(2))
                if not re.search(r"\b(higher|greater) than\b|\babove\b", m.description, re.I):
                    return Verdict.unknown("question says above but the rules don't say higher than")
                return self._close_at(m, now, sym, lambda c: c > x, f"{sym} close > {x:g}", edges=(x,))
            if (lt := RE_BELOW.search(q)):
                x = _num(lt.group(1), lt.group(2))
                if not re.search(r"\b(lower|less) than\b|\bbelow\b", m.description, re.I):
                    return Verdict.unknown("question says below but the rules don't say lower than")
                return self._close_at(m, now, sym, lambda c: c < x, f"{sym} close < {x:g}", edges=(x,))
            if (r := RE_REACH.search(q)):
                return self._touch(m, now, sym, _num(r.group(2), r.group(3)), up=True)
            if (d := RE_DIP.search(q)):
                return self._touch(m, now, sym, _num(d.group(1), d.group(2)), up=False)
        except http.HttpError as e:
            return Verdict.unknown(f"price source error: {e}")
        return Verdict.unknown("unrecognised crypto question")

    def _close_at(self, m: Market, now: datetime, sym: str, cond, label: str,
                  edges: tuple[float, ...]) -> Verdict:
        desc = m.description.lower()
        if "1 minute candle" not in desc and "1-minute candle" not in desc:
            return Verdict.unknown("description does not name the 1-minute candle")
        t = m.end_date.replace(second=0, microsecond=0)
        tm = RE_ET_TIME.search(m.description)
        if not tm:
            return Verdict.unknown("description gives no ET observation time")
        hh, mm, ap = int(tm.group(1)), int(tm.group(2)), (tm.group(3) or "").lower().replace(".", "")
        if ap == "pm" and hh < 12:
            hh += 12
        elif ap == "am" and hh == 12:
            hh = 0
        t_et = t.astimezone(ET)
        if (t_et.hour, t_et.minute) != (hh, mm):
            return Verdict.unknown(f"endDate {t_et:%H:%M} ET != described time {hh:02d}:{mm:02d} ET")
        # Older wording: "the 1 minute candle for 12:00" (candle opening 12:00).
        # Newer wording: "the 1 minute candle ... closing at 12:00" (candle opening 11:59).
        if re.search(r"closing at\s+\d{1,2}:\d{2}", m.description, re.I):
            t = t - timedelta(minutes=1)
        if now < t + timedelta(minutes=2):
            return Verdict.undecided(f"observation candle {t:%Y-%m-%d %H:%M}Z not closed yet")
        rows = self.klines(sym, "1m", t, t + timedelta(minutes=1))
        if not rows or int(rows[0][0]) != int(t.timestamp() * 1000):
            return Verdict.unknown("observation candle missing")
        close = float(rows[0][4])
        if any(abs(close - e) < 1e-9 for e in edges):
            return Verdict.unknown(f"close {close} sits exactly on a boundary")
        winner = "Yes" if cond(close) else "No"
        return Verdict.decided(winner, f"Binance {sym} 1m close at {t:%Y-%m-%d %H:%M}Z = {close} -> {label}: {winner}")

    def _touch(self, m: Market, now: datetime, sym: str, x: float, up: bool) -> Verdict:
        win = window_from_question(m.question, m.end_date)
        if win is None:
            return Verdict.unknown("could not parse the date window from the question")
        start, end = win
        if abs((end - m.end_date).total_seconds()) > 6 * 3600:
            return Verdict.unknown(f"parsed window end {end:%Y-%m-%d %H:%M}Z disagrees with endDate")
        hi, lo, upto = self.extremes(sym, start, end, now)
        if hi is None:
            return Verdict.undecided("window has not started")
        buf = self.cfg.get("touch_buffer_pct", 0.0) / 100.0
        touched = hi >= x * (1 + buf) if up else lo <= x * (1 - buf)
        word = "high" if up else "low"
        val = hi if up else lo
        if touched:
            return Verdict.decided("Yes", f"Binance {sym} 1m {word} {val} {'>=' if up else '<='} {x:g} "
                                          f"between {start:%m-%d %H:%M}Z and {upto:%m-%d %H:%M}Z")
        if upto >= end:
            return Verdict.decided("No", f"Binance {sym} window {start:%m-%d %H:%M}Z-{end:%m-%d %H:%M}Z closed; "
                                         f"{word} {val} never {'reached' if up else 'fell to'} {x:g}")
        return Verdict.undecided(f"window open until {end:%m-%d %H:%M}Z; {word} so far {val}")
