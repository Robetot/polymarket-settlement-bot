"""Fed / ECB rate-decision markets, confirmed from the bank's own press release.

Reads the bank's official RSS feed, takes the policy statement published around the
market's end date, and reads the decision sentence ("decided to lower ... by 25 basis
points", "decided to maintain ..."). Other banks (BoJ, BoE, ...) return UNKNOWN for now.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

from .. import http
from ..polymarket import Market
from .base import Checker, Verdict, yes_no

BANKS = {
    "fed": {"pattern": re.compile(r"\bfed\b|federal reserve|\bfomc\b", re.I),
            "title": re.compile(r"fomc statement", re.I),
            "host": "federalreserve.gov", "rss_key": "fed_rss"},
    "ecb": {"pattern": re.compile(r"\becb\b|european central bank", re.I),
            "title": re.compile(r"monetary policy decisions", re.I),
            "host": "ecb.europa.eu", "rss_key": "ecb_rss"},
}
RE_NOCHANGE = re.compile(r"\bno change\b", re.I)
RE_MOVE = re.compile(r"\b(increase|raise|hike|decrease|cut|lower|reduce)s?\b.*?(\d+)\s*(\+)?\s*bps", re.I)
RE_DECISION = re.compile(
    r"decided to (lower|reduce|cut|raise|increase|maintain|keep|leave)\b([^.]{0,200})", re.I)
FRACTIONS = {"1/4": 25, "1/2": 50, "3/4": 75, "one-quarter": 25, "one-half": 50, "a quarter": 25}


def bank_of(m: Market) -> str | None:
    for name, b in BANKS.items():
        if b["pattern"].search(m.question):
            return name
    return None


def market_condition(q: str):
    """Return a predicate on the actual change in bps, or None if the question isn't recognised."""
    if RE_NOCHANGE.search(q):
        return lambda c: c == 0, "no change"
    mv = RE_MOVE.search(q)
    if not mv:
        return None
    sign = 1 if mv.group(1).lower() in ("increase", "raise", "hike") else -1
    n, plus = int(mv.group(2)) * sign, bool(mv.group(3))
    if plus:
        return (lambda c: c >= n) if sign > 0 else (lambda c: c <= n), f"{n:+d}+ bps"
    return lambda c: c == n, f"{n:+d} bps"


def parse_change_bps(text: str) -> int | None:
    t = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())
    d = RE_DECISION.search(t)
    if not d:
        return None
    verb, rest = d.group(1).lower(), d.group(2).lower()
    if verb in ("maintain", "keep", "leave"):
        return 0
    sign = -1 if verb in ("lower", "reduce", "cut") else 1
    bp = re.search(r"by\s+(\d+)\s+basis points", rest)
    if bp:
        return sign * int(bp.group(1))
    pp = re.search(r"by\s+(1/4|1/2|3/4|one-quarter|one-half|a quarter|\d+(?:\.\d+)?)\s+(?:of a\s+)?percentage point", rest)
    if pp:
        v = pp.group(1)
        return sign * (FRACTIONS[v] if v in FRACTIONS else int(round(float(v) * 100)))
    return None


class CentralBankChecker(Checker):
    family = "central_bank"

    def matches(self, m: Market) -> bool:
        return yes_no(m) and bank_of(m) is not None and market_condition(m.question) is not None

    def _rss(self, url: str) -> list[tuple[str, str, datetime | None]]:
        root = ET.fromstring(http.get(url))
        items = []
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub = it.findtext("pubDate")
            try:
                when = parsedate_to_datetime(pub) if pub else None
            except (TypeError, ValueError):
                when = None
            items.append((title, link, when))
        return items

    def check(self, m: Market, now: datetime) -> Verdict:
        bank = bank_of(m)
        cond = market_condition(m.question)
        if bank is None or cond is None or m.end_date is None:
            return Verdict.unknown("unrecognised central-bank question")
        pred, label = cond
        b = BANKS[bank]
        try:
            items = self._rss(self.cfg[b["rss_key"]])
        except (http.HttpError, ET.ParseError) as e:
            return Verdict.unknown(f"{bank} feed error: {e}")
        lo, hi = m.end_date - timedelta(days=4), m.end_date + timedelta(days=2)
        hits = [(t, l, w) for t, l, w in items
                if b["title"].search(t) and w and lo <= w <= hi and w <= now]
        if not hits:
            return Verdict.undecided(f"no {bank} decision statement published yet")
        title, link, when = max(hits, key=lambda x: x[2])
        host = urlparse(link).hostname or ""
        if not (host == b["host"] or host.endswith("." + b["host"])):
            return Verdict.unknown(f"statement link not on {b['host']}")
        try:
            change = parse_change_bps(http.get(link).decode("utf-8", "replace"))
        except http.HttpError as e:
            return Verdict.unknown(f"statement fetch error: {e}")
        if change is None:
            return Verdict.unknown("could not read the decision sentence")
        winner = "Yes" if pred(change) else "No"
        return Verdict.decided(winner, f"{bank.upper()} statement {when:%Y-%m-%d}: change {change:+d} bps; "
                                       f"market '{label}' -> {winner} ({link})")
