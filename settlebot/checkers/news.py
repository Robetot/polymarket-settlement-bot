"""EXPERIMENTAL: news-decided deadline markets (ceasefires, "X by <date>?"). Off by default.

These markets resolve on "a consensus of credible reporting", so no single source proves
the answer. The checker only ever confirms the *status-quo* side after the deadline:

  * "<thing> continues through <date>?"  -> Yes  (nothing broke it)
  * "<event> by <date>?"                 -> No   (it did not happen)

and only when all of these hold:
  1. the deadline (endDate) passed at least `grace_hours` ago,
  2. the GDELT news index shows no article from the allow-listed outlets in the window that
     matches the market's key names plus the topic's "break" terms,
  3. the market has no UMA dispute (checked by the rules filter).

If GDELT finds any matching article, the verdict is UNKNOWN (a person should read it), not
a decision for the other side. Absence of news is weaker evidence than a final score, so
this family gets its own, smaller exposure cap.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .. import http
from ..polymarket import Market
from .base import Checker, Verdict, yes_no

RE_CONTINUES = re.compile(r"\bcontinues?\s+through\b", re.I)
RE_BY = re.compile(r"\bby\s+(january|february|march|april|may|june|july|august|september|october|"
                   r"november|december)\s+\d{1,2}", re.I)
STOP = {"will", "the", "and", "for", "through", "continues", "continue", "effective", "by", "before",
        "after", "end", "january", "february", "march", "april", "may", "june", "july", "august",
        "september", "october", "november", "december", "full", "any", "new", "with", "into", "from"}


def domain_allowed(domain: str, allow: list[str]) -> bool:
    """Exact domain or a real subdomain of it: 'uk.reuters.com' yes, 'evilreuters.com' no."""
    d = domain.lower().strip().strip(".")
    return any(d == a or d.endswith("." + a) for a in allow)


def kind_of(q: str) -> str | None:
    if RE_CONTINUES.search(q):
        return "continues"
    if RE_BY.search(q):
        return "by"
    return None


def key_names(q: str) -> list[str]:
    """Capitalised words / acronyms from the question (e.g. 'US x Iran ceasefire' -> ['Iran'])."""
    words = re.findall(r"\b[A-Z][A-Za-z\-']{2,}\b", q)
    out = []
    for w in words:
        if w.lower() not in STOP and w not in out:
            out.append(w)
    return out[:4]


class NewsChecker(Checker):
    family = "news"

    def _topic(self, q: str) -> dict | None:
        for t in self.cfg.get("topics", []):
            if re.search(t["match"], q, re.I):
                return t
        return None

    def matches(self, m: Market) -> bool:
        return (yes_no(m) and kind_of(m.question) is not None and self._topic(m.question) is not None
                and bool(key_names(m.question)))

    def gdelt_count(self, query: str, start: datetime, end: datetime) -> tuple[int, list[str]]:
        d = http.get_json(self.cfg["gdelt_url"], {
            "query": query, "mode": "artlist", "format": "json", "maxrecords": 75, "sort": "datedesc",
            "startdatetime": start.strftime("%Y%m%d%H%M%S"), "enddatetime": end.strftime("%Y%m%d%H%M%S")})
        if not isinstance(d, dict):
            raise http.HttpError("GDELT: unexpected response shape")
        arts = d.get("articles") or []
        if not isinstance(arts, list):
            raise http.HttpError("GDELT: articles is not a list")
        allow = [x.lower().strip(".") for x in self.cfg.get("allowed_domains", [])]
        hits = [a for a in arts if isinstance(a, dict) and (not allow or domain_allowed(a.get("domain") or "", allow))]
        return len(hits), [str(a.get("title", ""))[:90] for a in hits[:3]]

    def check(self, m: Market, now: datetime) -> Verdict:
        kind, topic = kind_of(m.question), self._topic(m.question)
        if m.end_date is None or kind is None or topic is None:
            return Verdict.unknown("not a recognised deadline question")
        ready = m.end_date + timedelta(hours=self.cfg.get("grace_hours", 12))
        if now < ready:
            return Verdict.undecided(f"deadline not passed by {self.cfg.get('grace_hours', 12)}h yet")
        names = " ".join(key_names(m.question))
        terms = " OR ".join(f'"{t}"' if " " in t else t for t in topic["break_terms"])
        query = f"{names} ({terms})"
        start = m.end_date - timedelta(days=self.cfg.get("lookback_days", 7))
        try:
            n, titles = self.gdelt_count(query, start, min(now, ready))
        except http.HttpError as e:
            return Verdict.unknown(f"GDELT error: {e}")
        if n:
            return Verdict.unknown(f"{n} news hits for [{query}] - needs a human read: {titles}")
        winner = "Yes" if kind == "continues" else "No"
        return Verdict.decided(winner, f"deadline {m.end_date:%Y-%m-%d %H:%M}Z passed; GDELT shows no "
                                       f"allow-listed reports for [{query}] since {start:%m-%d}")
