"""Synthetic Gamma /markets/keyset server and market generator with known answers.

Offline only: the server is a plain function that stands in for settlebot.http.get_json.

The generator decides every market's end time as an integer (seconds since the epoch) and
whether it is open, BEFORE any JSON is written, so the expected set of markets in a window is
fixed independently of the code under test (ground truth). The server filters and pages from
those integers too, never from the bot's parser.
"""
from __future__ import annotations

import copy
import random
import time
from datetime import datetime, timezone

from settlebot import http

UTC = timezone.utc
CRYPTO_DESC = ("Resolves Yes if the Binance 1 minute candle for BTC/USDT 12:00 in the ET timezone (noon) on the "
               "date specified has a final Close price higher than the price specified.")


def iso(ts: int, style: int = 0) -> str:
    d = datetime.fromtimestamp(ts, UTC)
    if style == 1:  # Gamma also writes '2026-12-17 00:00:00+00'
        return d.strftime("%Y-%m-%d %H:%M:%S+00")
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def row(mid: str, end_ts: int, *, closed: bool = False, volume: float = 1000.0, style: int = 0,
        in_band: bool = False) -> dict:
    ask = 0.992 if in_band else 0.55
    return {
        "id": mid, "question": f"Will synthetic event {mid} happen?", "conditionId": f"0x{mid}",
        "slug": f"synthetic-{mid}", "description": "Synthetic market. " + CRYPTO_DESC,
        "outcomes": "[\"Yes\", \"No\"]", "outcomePrices": f"[\"{ask}\", \"{round(1 - ask, 3)}\"]",
        "clobTokenIds": f"[\"{mid}1\", \"{mid}2\"]", "endDate": iso(end_ts, style),
        "bestBid": round(ask - 0.002, 3), "bestAsk": ask, "liquidityNum": 5000, "volumeNum": volume,
        "acceptingOrders": not closed, "closed": closed, "active": True, "feesEnabled": False,
        "umaResolutionStatuses": "[]", "orderPriceMinTickSize": 0.001, "orderMinSize": 5,
        "events": [{"id": f"e{mid}", "slug": f"ev-{mid}", "title": "synthetic"}],
    }


class Dataset:
    """Markets around a scan window [start, end] with the expected answer worked out up front.

    n_in       open markets that end inside the window (including some exactly on its edges)
    n_out      open markets that end outside it (up to a day either side)
    n_closed   closed markets inside the window (the server must not return them)
    """

    def __init__(self, start: datetime, end: datetime, n_in: int, n_out: int = 0, n_closed: int = 0,
                 seed: int = 7, in_band_every: int = 20):
        rnd = random.Random(seed)
        s, e = int(start.timestamp()), int(end.timestamp())
        self.start, self.end = start, end
        self.rows: list[dict] = []
        self.end_ts: dict[str, int] = {}
        self.open: dict[str, bool] = {}
        self.meta: list[tuple[str, int, bool]] = []  # (id, end, open) per row, kept even if a test breaks the row
        k = 0
        def add(ts: int, closed: bool) -> None:
            nonlocal k
            mid = f"{k:06d}"
            k += 1
            self.end_ts[mid], self.open[mid] = ts, not closed
            self.meta.append((mid, ts, not closed))
            self.rows.append(row(mid, ts, closed=closed, volume=float(rnd.randint(1, 10**7)), style=k % 3 == 0,
                                 in_band=(k % in_band_every == 0)))
        for i in range(n_in):
            ts = s if i == 0 else e if i == 1 else rnd.randint(s, e)  # both edges are inside
            if i % 3 == 2:
                ts = max(s, ts - ts % 3600)  # like live markets, many end exactly on the hour
            add(ts, False)
        for i in range(n_out):
            ts = rnd.randint(s - 86400, s - 1) if i % 2 else rnd.randint(e + 1, e + 86400)
            add(ts, False)
        for _ in range(n_closed):
            add(rnd.randint(s, e), True)
        order = list(range(len(self.rows)))
        rnd.shuffle(order)
        self.rows = [self.rows[i] for i in order]
        self.meta = [self.meta[i] for i in order]
        self.ids_in = {m for m, t in self.end_ts.items() if self.open[m] and s <= t <= e}

    def expected(self, a: datetime, b: datetime) -> set[str]:
        lo, hi = int(a.timestamp()), int(b.timestamp())
        return {m for m, t in self.end_ts.items() if self.open[m] and lo <= t <= hi}


def _ts(v: str) -> int:
    return int(datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())


class Server:
    """Callable that answers like Gamma's /markets/keyset.

    honour_window   apply end_date_min/max (False = a server that ignores the filter)
    refuse_orders   sort fields answered with HTTP 422 (live Gamma refused "volume_num")
    faults          {call number: fn(response dict, request params) -> response}, applied to that
                    call's answer; fn may raise to simulate a failed request
    dup_every       repeat one row from the previous page on every page (duplicates across pages)
    """

    def __init__(self, ds: Dataset, honour_window: bool = True, refuse_orders=("volume_num",),
                 faults: dict | None = None, dup_every: bool = False):
        self.ds, self.honour, self.refuse = ds, honour_window, set(refuse_orders)
        self.faults, self.dup = faults or {}, dup_every
        self.calls = 0
        self.pages = 0
        self.cpu = self.wall = 0.0  # time spent inside the fake server, so benchmarks can leave it out
        self._cache: dict = {}

    def _list(self, p: dict) -> list[dict]:
        key = (p.get("end_date_min"), p.get("end_date_max"), p.get("order"), p.get("closed"))
        if key not in self._cache:
            rows = [(r, m) for r, m in zip(self.ds.rows, self.ds.meta) if not (p.get("closed") == "false" and not m[2])]
            if self.honour:
                lo, hi = _ts(p["end_date_min"]), _ts(p["end_date_max"])
                rows = [(r, m) for r, m in rows if lo <= m[1] <= hi]
            if p.get("order"):
                rows.sort(key=lambda x: (-x[0]["volumeNum"], x[1][0]))
            else:
                rows.sort(key=lambda x: x[1][0])
            rows = [r for r, _ in rows]
            self._cache[key] = rows
        return self._cache[key]

    def __call__(self, url, params=None, timeout=None):
        c0, w0 = time.process_time(), time.perf_counter()
        try:
            return self._answer(url, params)
        finally:
            self.cpu += time.process_time() - c0
            self.wall += time.perf_counter() - w0

    def _answer(self, url, params):
        n = self.calls
        self.calls += 1
        p = dict(params or {})
        if not url.endswith("/markets/keyset") or "offset" in p:
            raise http.HttpError(f"GET {url} failed: HTTP 422")
        if not 1 <= int(p.get("limit", 0)) <= 100:
            raise http.HttpError(f"GET {url} failed: HTTP 422 (limit)")
        if p.get("order") in self.refuse:
            raise http.HttpError(f"GET {url} failed: HTTP 422 (order)")
        lst = self._list(p)
        cur = p.get("after_cursor")
        i = int(cur[1:]) if cur else 0
        lim = int(p["limit"])
        page = lst[i:i + lim]
        if self.dup and i > 0 and page:
            page = [lst[i - 1]] + page  # repeat the previous page's last row
        resp = {"markets": list(page)}
        if i + lim < len(lst):
            resp["next_cursor"] = f"c{i + lim}"
        self.pages += 1
        if n in self.faults:
            resp = self.faults[n](copy.deepcopy(resp), p)
        return resp
