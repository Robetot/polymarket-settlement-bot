"""Read-only Polymarket clients (Gamma for market metadata, CLOB for live order books)."""
from __future__ import annotations

import json
import math
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from . import http

log = logging.getLogger(__name__)


def _loads(v: Any, default: Any) -> Any:
    if v is None:
        return default
    if isinstance(v, str):
        try:
            return json.loads(v)
        except json.JSONDecodeError:
            return default
    return v


def parse_ts(v: Any) -> datetime | None:
    """Parse Gamma timestamps: '2026-12-17T00:00:00Z' or '2026-12-17 00:00:00+00'."""
    if not v or not isinstance(v, str):
        return None
    s = v.strip().replace(" ", "T", 1)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    elif len(s) >= 3 and s[-3] in "+-" and s[-2:].isdigit():  # '+00' -> '+00:00'
        s = s + ":00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _f(v: Any) -> float | None:
    """Finite float or None (rejects NaN/Infinity, which float() would accept)."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _prices(v: Any) -> list[float]:
    out = [_f(x) for x in _loads(v, [])]
    if any(x is None or not 0 <= x <= 1 for x in out):
        raise ValueError("outcomePrices not all finite numbers in [0, 1]")
    return out


@dataclass
class Market:
    id: str
    question: str
    condition_id: str
    slug: str
    description: str
    outcomes: list[str]
    outcome_prices: list[float]
    token_ids: list[str]
    end_date: datetime | None
    game_start: datetime | None
    best_bid: float | None
    best_ask: float | None
    liquidity: float
    volume: float
    accepting_orders: bool
    closed: bool
    active: bool
    fees_enabled: bool
    fee_schedule: dict | None
    uma_statuses: list[str]
    sports_market_type: str | None
    resolution_source: str
    event_id: str | None
    event_slug: str | None
    event_title: str | None
    series_slug: str | None
    neg_risk: bool
    tick_size: float | None
    min_size: float | None
    raw: dict = field(repr=False, default_factory=dict)

    @classmethod
    def from_gamma(cls, d: dict) -> "Market":
        events = d.get("events") or []
        ev = events[0] if events else {}
        series_slug = ev.get("seriesSlug")
        if not series_slug and isinstance(ev.get("series"), list) and ev["series"]:
            series_slug = ev["series"][0].get("slug")
        if d.get("id") is None or str(d.get("id")).strip() == "":
            raise ValueError("market has no id")
        return cls(
            id=str(d.get("id")),
            question=d.get("question") or "",
            condition_id=d.get("conditionId") or "",
            slug=d.get("slug") or "",
            description=d.get("description") or "",
            outcomes=[str(x) for x in _loads(d.get("outcomes"), [])],
            outcome_prices=_prices(d.get("outcomePrices")),
            token_ids=[str(x) for x in _loads(d.get("clobTokenIds"), [])],
            end_date=parse_ts(d.get("endDate")),
            game_start=parse_ts(d.get("gameStartTime")),
            best_bid=_f(d.get("bestBid")),
            best_ask=_f(d.get("bestAsk")),
            liquidity=_f(d.get("liquidityNum") or d.get("liquidity")) or 0.0,
            volume=_f(d.get("volumeNum") or d.get("volume")) or 0.0,
            accepting_orders=bool(d.get("acceptingOrders")),
            closed=bool(d.get("closed")),
            active=bool(d.get("active")),
            fees_enabled=bool(d.get("feesEnabled")),
            fee_schedule=_loads(d.get("feeSchedule"), None),
            uma_statuses=[str(x).lower() for x in _loads(d.get("umaResolutionStatuses"), [])],
            sports_market_type=d.get("sportsMarketType"),
            resolution_source=d.get("resolutionSource") or ev.get("resolutionSource") or "",
            event_id=str(ev["id"]) if ev.get("id") is not None else None,
            event_slug=ev.get("slug"),
            event_title=ev.get("title"),
            series_slug=series_slug,
            neg_risk=bool(ev.get("negRisk") or d.get("negRisk")),
            tick_size=_f(d.get("orderPriceMinTickSize")),
            min_size=_f(d.get("orderMinSize")),
            raw=d,
        )

    @property
    def resolved_outcome(self) -> str | None:
        """Winning outcome once the market is closed, '50-50' for a split, else None."""
        if not self.closed or len(self.outcome_prices) != len(self.outcomes):
            return None
        for name, p in zip(self.outcomes, self.outcome_prices):
            if p >= 0.999:
                return name
        if all(abs(p - 0.5) < 1e-6 for p in self.outcome_prices):
            return "50-50"
        return None

    def token_for(self, outcome: str) -> str | None:
        for name, tok in zip(self.outcomes, self.token_ids):
            if name.lower() == outcome.lower():
                return tok
        return None


@dataclass
class Level:
    price: float
    size: float


@dataclass
class OrderBook:
    token_id: str
    asks: list[Level]  # ascending price (best first)
    bids: list[Level]  # descending price (best first)
    timestamp: str | None = None

    @classmethod
    def from_clob(cls, token_id: str, d: dict) -> "OrderBook":
        if not isinstance(d, dict):
            raise ValueError("order book is not an object")

        def levels(rows) -> list[Level]:
            out = []
            for x in rows or []:
                p = _f(x.get("price")) if isinstance(x, dict) else None
                s = _f(x.get("size")) if isinstance(x, dict) else None
                if p is None or s is None or not 0 < p < 1 or s < 0:
                    continue  # drop malformed levels rather than trade on them
                out.append(Level(p, s))
            return out
        asks = sorted(levels(d.get("asks")), key=lambda l: l.price)
        bids = sorted(levels(d.get("bids")), key=lambda l: -l.price)
        ts = d.get("timestamp")
        return cls(token_id, asks, bids, str(ts) if ts is not None else None)

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    def depth_upto(self, max_price: float) -> tuple[float, float]:
        """(shares, usd) available at or below max_price."""
        sh = usd = 0.0
        for l in self.asks:
            if l.price > max_price + 1e-9:
                break
            sh += l.size
            usd += l.size * l.price
        return sh, usd


# Gamma's keyset list documents snake_case sort fields but live run #3 refused "volume_num";
# the market JSON itself says "volumeNum". Try each once, remember the first that works,
# and read unsorted if none does.
SORT_FIELDS = ("volumeNum", "volume_num")


class Gamma:
    def __init__(self, base_url: str, timeout: float = 15, page_size: int = 500, max_pages: int = 10):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.page_size = page_size
        self.max_pages = max_pages
        self.malformed = 0      # rows skipped in the last scan because they didn't parse
        self.sort: str | None = None  # sort field Gamma accepted, found on the first scan
        self._sorts = list(SORT_FIELDS)
        self.truncated = False  # True if the last scan hit max_pages before an empty page
        self.out_of_window = 0  # rows dropped in the last scan: endDate missing or outside the window
        self.wrong_window = 0   # ... of which had a valid endDate outside it (server ignored the filter)

    def markets_ending_between(self, start: datetime, end: datetime) -> list[Market]:
        """Every open market ending in [start, end], read with Gamma's cursor pages.

        Gamma's plain /markets refuses offsets of 2100 and more (HTTP 422, "use /markets/keyset"),
        so a busy day could never be read in full that way. /markets/keyset returns
        {"markets": [...], "next_cursor": "..."} and the cursor goes back as after_cursor;
        the last page has no next_cursor. A failed page, an unexpected response shape, a cursor
        that is not a string or does not advance all raise, so a scan is never silently short;
        an empty page that still carries a cursor is followed, not taken as the end.
        """
        self.malformed = self.out_of_window = self.wrong_window = 0
        seen: set[str] = set()
        out, complete, _ = self._walk(start, end, self.max_pages, seen)
        self.truncated = not complete
        if self.truncated:
            log.warning("market scan stopped at max_pages=%d; some markets were not read", self.max_pages)
        self._warn_out_of_window()
        return out

    def _warn_out_of_window(self) -> None:
        if self.out_of_window:
            log.warning("Gamma returned %d markets outside the requested end-date window; dropped them "
                        "(the server may be ignoring end_date_min/max)", self.out_of_window)

    def _walk(self, start: datetime, end: datetime, max_pages: int, seen: set[str]
              ) -> tuple[list[Market], bool, int]:
        """One keyset walk over [start, end]: (new markets, read to the last page?, pages read).

        Rows whose endDate is missing or outside [start, end] are dropped and counted in
        out_of_window, so a server that ignores the date filter cannot flood the scan.
        """
        lo, hi = start.replace(microsecond=0), end.replace(microsecond=0)  # what the query asks for
        out: list[Market] = []
        cursor: str | None = None
        params: dict = {
            "closed": "false",
            "end_date_min": lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_date_max": hi.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "limit": min(self.page_size, 100),  # keyset allows 1-100
        }
        if self._sorts:                  # busiest first, so a page cap drops the quietest markets
            params.update(order=self._sorts[0], ascending="false")
        for page in range(max_pages):
            q = dict(params, after_cursor=cursor) if cursor else params
            while True:
                try:
                    d = http.get_json(f"{self.base}/markets/keyset", q, timeout=self.timeout)
                    break
                except http.HttpError as e:
                    if not (page == 0 and "order" in params and "HTTP 422" in str(e)):
                        raise
                    # sort field not accepted: try the next one, then read unsorted rather than not at all
                    refused = self._sorts.pop(0)
                    if self._sorts:
                        params["order"] = self._sorts[0]
                    else:
                        params.pop("order"); params.pop("ascending")
                    log.warning("Gamma refused sort field %r; %s", refused,
                                f"trying {params['order']!r}" if "order" in params else "reading markets unsorted")
                    q = params
            if page == 0:
                self.sort = params.get("order")
            if not isinstance(d, dict) or not isinstance(d.get("markets"), list):
                raise http.HttpError(f"Gamma keyset page {page + 1}: unexpected response shape")
            for r in d["markets"]:
                try:
                    m = Market.from_gamma(r)
                except Exception as e:  # malformed row: skip, keep scanning, but count it
                    self.malformed += 1
                    log.warning("skipped malformed market %s: %s", r.get("id") if isinstance(r, dict) else "?", e)
                    continue
                if m.end_date is None or not lo <= m.end_date <= hi:
                    self.out_of_window += 1
                    self.wrong_window += m.end_date is not None  # dated, but not what was asked for
                    continue
                if m.id not in seen:
                    seen.add(m.id)
                    out.append(m)
            nxt = d.get("next_cursor")
            if nxt is None or nxt == "":  # the last page has no cursor
                return out, True, page + 1
            if not isinstance(nxt, str):
                raise http.HttpError(f"Gamma keyset page {page + 1}: next_cursor is not a string")
            if nxt == cursor:
                raise http.HttpError(f"Gamma keyset page {page + 1}: cursor did not advance")
            cursor = nxt
        return out, False, max_pages

    def market(self, market_id: str) -> Market | None:
        d = http.get_json(f"{self.base}/markets/{market_id}", timeout=self.timeout)
        if not isinstance(d, dict) or d.get("id") is None:
            return None
        try:
            return Market.from_gamma(d)
        except Exception as e:
            raise http.HttpError(f"market {market_id}: malformed data ({e})") from None

    def event(self, event_id: str) -> dict | None:
        d = http.get_json(f"{self.base}/events/{event_id}", timeout=self.timeout)
        return d if isinstance(d, dict) else None


class Clob:
    def __init__(self, base_url: str, timeout: float = 15):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def book(self, token_id: str) -> OrderBook:
        d = http.get_json(f"{self.base}/book", {"token_id": token_id}, timeout=self.timeout)
        try:
            return OrderBook.from_clob(token_id, d)
        except Exception as e:
            raise http.HttpError(f"book {token_id[:12]}…: malformed data ({e})") from None


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def window(now: datetime, lookback_h: float, horizon_h: float) -> tuple[datetime, datetime]:
    return now - timedelta(hours=lookback_h), now + timedelta(hours=horizon_h)
