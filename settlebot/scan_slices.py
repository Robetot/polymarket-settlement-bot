"""Alternative market scan for comparison only: NOT wired into the bot.

Instead of one cursor walk over the whole [start, end] window with a page cap, this asks Gamma
for short end-date slices (server-side end_date_min/max per slice) and reads the slices nearest
`center` (normally "now") first. Under the same total page budget, a busy window then loses the
markets that end furthest from now, which are the least likely to be decided, rather than
whichever markets the server happens to list last. Each slice ends on a part-full page, so the
same markets cost about one extra request per slice (24 slices of 3 hours over the bot's 72-hour
window): the default budget is 330 pages against the single walk's 300. Slices do not overlap:
each stops one second before the next begins (Gamma's date filter is in whole seconds), so a
market ending exactly on a slice edge is read once.

scripts/verify_scan.py and tests/test_scan_verification.py run it beside Gamma on the same
synthetic data so the two can be compared.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from .polymarket import Gamma, Market

log = logging.getLogger(__name__)


class SlicedGamma(Gamma):
    def __init__(self, base_url: str, timeout: float = 15, page_size: int = 100, max_pages: int = 330,
                 slice_hours: float = 3.0):
        super().__init__(base_url, timeout, page_size, max_pages)
        if slice_hours <= 0:
            raise ValueError("slice_hours must be > 0")
        self.slice = timedelta(hours=slice_hours)
        self.unread: list[tuple[datetime, datetime]] = []  # slices not (fully) read in the last scan
        self.pages = 0

    def slices(self, start: datetime, end: datetime, center: datetime | None) -> list[tuple[datetime, datetime]]:
        out, a = [], start.replace(microsecond=0)
        while a < end:
            b = min(a + self.slice, end)
            # Gamma's end_date_min/max are whole seconds and inclusive: stop each slice one second
            # before the next starts, so a market ending exactly on a slice edge is read once
            out.append((a, b if b >= end else b - timedelta(seconds=1)))
            a = b
        if not out:
            out = [(start, end)]
        c = center or start + (end - start) / 2
        return sorted(out, key=lambda s: (0 if s[0] <= c <= s[1] else 1,
                                          min(abs((s[0] - c).total_seconds()), abs((s[1] - c).total_seconds()))))

    def markets_ending_between(self, start: datetime, end: datetime, center: datetime | None = None
                               ) -> list[Market]:
        self.malformed = self.out_of_window = self.wrong_window = self.pages = 0
        self.unread = []
        seen: set[str] = set()
        out: list[Market] = []
        todo = self.slices(start, end, center)
        while todo:
            if self.wrong_window and todo != [(start, end)]:
                # the server is ignoring end_date_min/max, so every slice would return the whole list:
                # read the full window once with what is left of the budget instead
                log.warning("Gamma ignored the slice's end-date filter; reading the whole window in one walk")
                todo, self.unread = [(start, end)], []
            a, b = todo.pop(0)
            budget = self.max_pages - self.pages
            if budget <= 0:
                self.unread.append((a, b))
                continue
            got, complete, used = self._walk(a, b, budget, seen)
            self.pages += used
            out.extend(got)
            if not complete:
                self.unread.append((a, b))
        self.truncated = bool(self.unread)
        if self.truncated:
            log.warning("sliced scan used its %d-page budget; %d slice(s) not fully read, furthest from now first",
                        self.max_pages, len(self.unread))
        self._warn_out_of_window()
        return out
