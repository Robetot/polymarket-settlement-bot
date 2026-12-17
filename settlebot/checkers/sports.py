"""Finished-game moneyline markets, confirmed on ESPN's public scoreboard.

Only two-team moneyline markets (no draw) in leagues mapped below. Decided when ESPN
marks the game completed (state 'post') and flags one competitor as winner, and both
Polymarket outcomes match the two ESPN teams.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .. import http
from ..polymarket import Market, parse_ts
from .base import Checker, Verdict

ET = ZoneInfo("America/New_York")

LEAGUES = {
    "nba": "basketball/nba",
    "wnba": "basketball/wnba",
    "nfl": "football/nfl",
    "nhl": "hockey/nhl",
    "mlb": "baseball/mlb",
    "cbb": "basketball/mens-college-basketball",
    "ncaab": "basketball/mens-college-basketball",
    "cfb": "football/college-football",
    "ncaaf": "football/college-football",
}


def league_of(m: Market) -> str | None:
    for slug in (m.series_slug, m.event_slug, m.slug):
        if slug:
            key = slug.split("-")[0].lower()
            if key in LEAGUES:
                return key
    return None


def _norm(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


def team_matches(outcome: str, team: dict) -> bool:
    o = _norm(outcome)
    if not o:
        return False
    names = [team.get(k) or "" for k in ("displayName", "shortDisplayName", "name", "location",
                                          "abbreviation", "nickname")]
    norm = [_norm(n) for n in names if n]
    return any(o == n for n in norm) or any(o in n and len(o) >= 4 for n in norm)


class SportsChecker(Checker):
    family = "sports"

    def matches(self, m: Market) -> bool:
        return (m.sports_market_type == "moneyline" and len(m.outcomes) == 2
                and not any(o.lower() in ("yes", "no", "draw", "tie") for o in m.outcomes)
                and league_of(m) is not None)

    def check(self, m: Market, now: datetime) -> Verdict:
        league = league_of(m)
        start = m.game_start or m.end_date
        if start is None:
            return Verdict.unknown("no game time")
        if now < start:
            return Verdict.undecided("game has not started")
        day = start.astimezone(ET).strftime("%Y%m%d")
        url = f"{self.cfg['espn_url']}/{LEAGUES[league]}/scoreboard"
        try:
            data = http.get_json(url, {"dates": day, "limit": 300})
        except http.HttpError as e:
            return Verdict.unknown(f"ESPN error: {e}")
        for ev in data.get("events", []):
            comp = (ev.get("competitions") or [{}])[0]
            teams = comp.get("competitors") or []
            if len(teams) != 2:
                continue
            idx = []
            for out in m.outcomes:
                hit = [i for i, c in enumerate(teams) if team_matches(out, c.get("team") or {})]
                idx.append(hit[0] if len(hit) == 1 else None)
            if None in idx or idx[0] == idx[1]:
                continue
            ev_date = ev.get("date")
            if ev_date:
                t = parse_ts(ev_date)
                if t and abs(t - start) > timedelta(hours=12):
                    continue
            st = (comp.get("status") or ev.get("status") or {}).get("type") or {}
            if not (st.get("completed") and st.get("state") == "post"):
                return Verdict.undecided(f"ESPN status {st.get('name')}")
            winners = [i for i, c in enumerate(teams) if c.get("winner") is True]
            if len(winners) != 1:
                return Verdict.unknown("ESPN shows no single winner")
            w = winners[0]
            outcome = m.outcomes[idx.index(w)]
            score = " - ".join(f"{c.get('team', {}).get('abbreviation', '?')} {c.get('score', '?')}" for c in teams)
            return Verdict.decided(outcome, f"ESPN {league.upper()} final ({st.get('name')}): {score}; winner {outcome}")
        return Verdict.unknown(f"game not found on ESPN {league} scoreboard for {day}")
