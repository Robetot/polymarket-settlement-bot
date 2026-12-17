"""Central-bank rate-decision markets, confirmed from the bank's own publication.

  * Fed  - RSS "Federal Reserve issues FOMC statement" -> statement "decided to lower/raise/maintain ..."
  * ECB  - RSS "Monetary policy decisions" -> "decided to lower/keep the three key ECB interest rates ..."
  * BoE  - RSS "Bank rate increased/maintained/reduced ..." -> MPS page "by 0.25 percentage points",
           falling back to the change between this and the previous MPS headline rate
  * BoJ  - HTML "Statement on Monetary Policy" at /en/mopo/mpmdeci/state_YYYY/kYYMMDD{a,b}.htm
           -> "remain at around X percent" or "from around X percent to around Y percent"

A statement only counts if it was published inside [endDate - 4d, endDate + 2d] and before now.
Anything that can't be read cleanly is UNKNOWN, never a guess.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .. import http
from ..polymarket import Market
from .base import Checker, Verdict, yes_no

TOKYO = ZoneInfo("Asia/Tokyo")

BANKS = {
    "fed": {"pattern": re.compile(r"\bfed\b|federal reserve|\bfomc\b", re.I),
            "title": re.compile(r"fomc statement", re.I), "host": "federalreserve.gov", "rss_key": "fed_rss"},
    "ecb": {"pattern": re.compile(r"\becb\b|european central bank", re.I),
            "title": re.compile(r"monetary policy decisions", re.I), "host": "ecb.europa.eu", "rss_key": "ecb_rss"},
    "boe": {"pattern": re.compile(r"bank of england|\bboe\b", re.I),
            "title": re.compile(r"bank rate .*monetary policy summary", re.I), "host": "bankofengland.co.uk",
            "rss_key": "boe_rss"},
    "boj": {"pattern": re.compile(r"bank of japan|\bboj\b", re.I), "host": "boj.or.jp"},
}
RE_NOCHANGE = re.compile(r"\bno change\b", re.I)
RE_MOVE = re.compile(r"\b(increase|raise|hike|decrease|cut|lower|reduce)s?\b.*?(\d+)\s*(\+)?\s*bps", re.I)
# "a 25 bps increase", "50+ bps cut"
RE_MOVE_AFTER = re.compile(r"(\d+)\s*(\+)?\s*bps\s+(increase|raise|hike|decrease|cut|lower|reduction)", re.I)
SENT = r"(?:[^.]|\.(?=\d))"  # sentence characters; a dot inside a number like 0.25 doesn't end it
RE_DECISION = re.compile(r"decided to (lower|reduce|cut|raise|increase|maintain|keep|leave)\b(" + SENT + r"{0,200})", re.I)
FRACTIONS = {"1/4": 25, "1/2": 50, "3/4": 75, "one-quarter": 25, "one-half": 50, "a quarter": 25}


def plain(text: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def bank_of(m: Market) -> str | None:
    for name, b in BANKS.items():
        if b["pattern"].search(m.question):
            return name
    return None


def market_condition(q: str):
    """Return (predicate on actual change in bps, label), or None if not recognised."""
    if RE_NOCHANGE.search(q):
        return (lambda c: c == 0), "no change"
    mv = RE_MOVE.search(q)
    if mv:
        verb, num, plus = mv.group(1), mv.group(2), mv.group(3)
    else:
        mv = RE_MOVE_AFTER.search(q)
        if not mv:
            return None
        num, plus, verb = mv.group(1), mv.group(2), mv.group(3)
    sign = 1 if verb.lower() in ("increase", "raise", "hike") else -1
    n, plus = int(num) * sign, bool(plus)
    if plus:
        return ((lambda c: c >= n) if sign > 0 else (lambda c: c <= n)), f"{n:+d}+ bps"
    return (lambda c: c == n), f"{n:+d} bps"


def parse_change_bps(text: str) -> int | None:
    """Fed / ECB / BoE decision sentence -> change in bps."""
    t = plain(text)
    d = RE_DECISION.search(t) or re.search(
        r"voted" + SENT + r"{0,80}?to (reduce|increase|raise|cut|maintain)\b(" + SENT + r"{0,120})", t, re.I)
    if not d:
        return None
    verb, rest = d.group(1).lower(), d.group(2).lower()
    if verb in ("maintain", "keep", "leave"):
        return 0
    sign = -1 if verb in ("lower", "reduce", "cut") else 1
    bp = re.search(r"by\s+(\d+)\s+basis points", rest)
    if bp:
        return sign * int(bp.group(1))
    pp = re.search(r"by\s+(1/4|1/2|3/4|one-quarter|one-half|a quarter|\d+(?:\.\d+)?)\s+(?:of a\s+)?percentage points?", rest)
    if pp:
        v = pp.group(1)
        return sign * (FRACTIONS[v] if v in FRACTIONS else int(round(float(v) * 100)))
    return None


def parse_boj_change(text: str) -> int | None:
    t = plain(text)
    if "statement on monetary policy" not in t.lower():
        return None
    mv = re.search(r"from around\s+([\d.]+)\s+percent\s+to around\s+([\d.]+)\s+percent", t, re.I)
    if mv:
        return int(round((float(mv.group(2)) - float(mv.group(1))) * 100))
    if re.search(r"overnight call rate to remain at around\s+[\d.]+\s+percent", t, re.I):
        return 0
    return None


def boe_title_rate(title: str) -> float | None:
    mt = re.search(r"bank rate\s+(?:increased|reduced|cut|raised|maintained|held|unchanged)\s+(?:to|at)\s+([\d.]+)%",
                   title, re.I)
    return float(mt.group(1)) if mt else None


class CentralBankChecker(Checker):
    family = "central_bank"

    def matches(self, m: Market) -> bool:
        return yes_no(m) and bank_of(m) is not None and market_condition(m.question) is not None

    def _rss(self, url: str) -> list[tuple[str, str, datetime | None]]:
        root = ET.fromstring(http.get(url))
        items = []
        for it in root.iter("item"):
            pub = it.findtext("pubDate")
            try:
                when = parsedate_to_datetime(pub) if pub else None
            except (TypeError, ValueError):
                when = None
            items.append(((it.findtext("title") or "").strip(), (it.findtext("link") or "").strip(), when))
        return items

    @staticmethod
    def _on_host(link: str, host: str) -> bool:
        h = urlparse(link).hostname or ""
        return h == host or h.endswith("." + host)

    def check(self, m: Market, now: datetime) -> Verdict:
        bank = bank_of(m)
        cond = market_condition(m.question)
        if bank is None or cond is None or m.end_date is None:
            return Verdict.unknown("unrecognised central-bank question")
        pred, label = cond
        try:
            got = self._boj(m, now) if bank == "boj" else self._from_rss(bank, m, now)
        except (http.HttpError, ET.ParseError) as e:
            return Verdict.unknown(f"{bank} source error: {e}")
        if isinstance(got, Verdict):
            return got
        change, when, link = got
        winner = "Yes" if pred(change) else "No"
        return Verdict.decided(winner, f"{bank.upper()} statement {when:%Y-%m-%d}: change {change:+d} bps; "
                                       f"market '{label}' -> {winner} ({link})")

    def _from_rss(self, bank: str, m: Market, now: datetime):
        b = BANKS[bank]
        url = self.cfg.get(b["rss_key"])
        if not url:
            return Verdict.unknown(f"no feed configured for {bank}")
        items = self._rss(url)
        lo, hi = m.end_date - timedelta(days=4), m.end_date + timedelta(days=2)
        hits = [x for x in items if b["title"].search(x[0]) and x[2] and lo <= x[2] <= hi and x[2] <= now]
        if not hits:
            return Verdict.undecided(f"no {bank} decision published yet")
        title, link, when = max(hits, key=lambda x: x[2])
        if not self._on_host(link, b["host"]):
            return Verdict.unknown(f"statement link not on {b['host']}")
        change = parse_change_bps(http.get(link).decode("utf-8", "replace"))
        if change is None and bank == "boe":
            older = sorted((x for x in items if b["title"].search(x[0]) and x[2] and x[2] < when),
                           key=lambda x: x[2])
            new = boe_title_rate(title)
            prev = boe_title_rate(older[-1][0]) if older else None
            if new is not None and prev is not None:
                change = int(round((new - prev) * 100))
            elif new is not None and re.search(r"maintained|held|unchanged", title, re.I):
                change = 0
        if change is None:
            return Verdict.unknown("could not read the decision sentence")
        return change, when, link

    def _boj(self, m: Market, now: datetime):
        base = self.cfg.get("boj_statement_base", "https://www.boj.or.jp/en/mopo/mpmdeci")
        day0 = m.end_date.astimezone(TOKYO).date()
        for delta in (0, -1, 1, -2):
            d = day0 + timedelta(days=delta)
            published = datetime(d.year, d.month, d.day, 11, 0, tzinfo=TOKYO)  # decisions land ~noon JST
            if published > now:
                continue
            for suffix in ("a", "b"):
                link = f"{base}/state_{d:%Y}/k{d:%y%m%d}{suffix}.htm"
                try:
                    page = http.get(link, retries=1).decode("utf-8", "replace")
                except http.HttpError:
                    continue
                change = parse_boj_change(page)
                if change is not None:
                    return change, published, link
        return Verdict.undecided("no BoJ Statement on Monetary Policy found for the meeting dates yet")
