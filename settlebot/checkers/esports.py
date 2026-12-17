"""Finished esports match-winner markets, confirmed on PandaScore.

Needs a PandaScore API token (free tier) in the env var named by
checkers.esports.pandascore_token_env. Without a token every esports market is UNKNOWN,
so the bot never trades one on Polymarket's price alone.
Only series winner markets: questions about a single game/map, totals or handicaps are skipped.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta

from .. import http
from ..polymarket import Market, parse_ts
from .base import Checker, Verdict

GAMES = {
    "cs2": "csgo", "csgo": "csgo", "counter": "csgo",
    "lol": "lol", "league": "lol",
    "dota2": "dota2", "dota": "dota2",
    "val": "valorant", "valorant": "valorant",
}
SUBMARKET = re.compile(r"\b(game|map)\s*\d|\bo/u\b|over/under|handicap|total|\+\d|-\d\.\d", re.I)


def game_of(m: Market) -> str | None:
    for slug in (m.series_slug, m.event_slug, m.slug):
        if slug:
            key = slug.split("-")[0].lower()
            if key in GAMES:
                return GAMES[key]
    return None


def _norm(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


class EsportsChecker(Checker):
    family = "esports"

    def matches(self, m: Market) -> bool:
        return (game_of(m) is not None and len(m.outcomes) == 2
                and not any(o.lower() in ("yes", "no", "over", "under") for o in m.outcomes)
                and m.sports_market_type in (None, "", "moneyline")
                and not SUBMARKET.search(m.question))

    def check(self, m: Market, now: datetime) -> Verdict:
        token = os.environ.get(self.cfg.get("pandascore_token_env", "PANDASCORE_TOKEN"))
        if not token:
            return Verdict.unknown("PandaScore token not set; esports results unchecked")
        start = m.game_start or m.end_date
        if start is None:
            return Verdict.unknown("no match time")
        if now < start:
            return Verdict.undecided("match has not started")
        game = game_of(m)
        lo = (start - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        hi = (now + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            rows = http.get_json(f"{self.cfg['pandascore_url']}/{game}/matches", {
                "range[begin_at]": f"{lo},{hi}", "per_page": 100, "sort": "-begin_at"},
                headers={"Authorization": f"Bearer {token}"})
        except http.HttpError as e:
            return Verdict.unknown(f"PandaScore error: {e}")
        want = [_norm(o) for o in m.outcomes]
        for r in rows or []:
            names = [_norm(((x or {}).get("opponent") or {}).get("name") or "") for x in r.get("opponents") or []]
            acr = [_norm(((x or {}).get("opponent") or {}).get("acronym") or "") for x in r.get("opponents") or []]
            if len(names) != 2:
                continue
            idx = []
            for w in want:
                hit = [i for i in range(2) if w and (w == names[i] or w == acr[i])]
                idx.append(hit[0] if len(hit) == 1 else None)
            if None in idx or idx[0] == idx[1]:
                continue
            b = parse_ts(r.get("begin_at"))
            if b and abs(b - start) > timedelta(hours=8):
                continue
            if r.get("status") != "finished" or r.get("forfeit") or r.get("draw"):
                return Verdict.undecided(f"PandaScore status {r.get('status')}"
                                         f"{' (forfeit)' if r.get('forfeit') else ''}")
            win = (r.get("winner") or {}).get("name") or ""
            wi = [i for i in range(2) if _norm(win) == names[i]]
            if len(wi) != 1:
                return Verdict.unknown("PandaScore winner does not match a team")
            outcome = m.outcomes[idx.index(wi[0])]
            res = ", ".join(f"{x.get('score')}" for x in r.get("results") or [])
            return Verdict.decided(outcome, f"PandaScore {game} match {r.get('id')} finished ({res}); winner {win}")
        return Verdict.unknown("match not found on PandaScore")
