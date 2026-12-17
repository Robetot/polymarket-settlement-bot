"""Tiny JSON/text HTTP client on the standard library, with retries."""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

log = logging.getLogger(__name__)

USER_AGENT = "settlebot/0.1 (+paper-trading research)"


class HttpError(RuntimeError):
    pass


def get(url: str, params: dict | None = None, headers: dict | None = None,
        timeout: float = 15, retries: int = 3) -> bytes:
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        url = f"{url}?{urllib.parse.urlencode(clean, doseq=True)}"
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, text/xml, */*"}
    if headers:
        hdrs.update(headers)
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (400, 401, 403, 404, 451):
                break  # not worth retrying
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
        time.sleep(1.5 * (attempt + 1))
    raise HttpError(f"GET {url} failed: {last}")


def get_json(url: str, params: dict | None = None, **kw: Any) -> Any:
    return json.loads(get(url, params, **kw))
