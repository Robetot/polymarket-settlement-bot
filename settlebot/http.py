"""Tiny read-only JSON/text HTTP client on the standard library, with retries.

Safety rules (all requests):
* HTTPS only, including every redirect hop; anything else is refused.
* Response bodies are capped at MAX_BYTES; a bigger body is an error, not a partial read.
* Error messages never include query strings (they can carry tokens or keys).
* Bad JSON becomes HttpError, so callers handle one error type.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

log = logging.getLogger(__name__)

USER_AGENT = "settlebot/0.2 (+paper-trading research)"
MAX_BYTES = 20 * 1024 * 1024  # 20 MB; the largest real response (Gamma page / BoJ page) is far smaller


class HttpError(RuntimeError):
    pass


def redact(url: str) -> str:
    """scheme://host/path with the query string and any user:pass removed."""
    p = urllib.parse.urlsplit(url)
    host = p.hostname or ""
    if p.port:
        host += f":{p.port}"
    return urllib.parse.urlunsplit((p.scheme, host, p.path, "", "")) + ("?…" if p.query else "")


def require_https(url: str) -> None:
    p = urllib.parse.urlsplit(url)
    if p.scheme != "https" or not p.hostname:
        raise HttpError(f"refused non-HTTPS URL {redact(url)}")


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require_https(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        # never forward credentials to another host
        if new is not None and urllib.parse.urlsplit(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
            new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_HttpsOnlyRedirect())


def _read_capped(resp, limit: int) -> bytes:
    n = resp.headers.get("Content-Length")
    if n and n.isdigit() and int(n) > limit:
        raise HttpError(f"response too large ({n} bytes > {limit})")
    body = resp.read(limit + 1)
    if len(body) > limit:
        raise HttpError(f"response too large (> {limit} bytes)")
    return body


def get(url: str, params: dict | None = None, headers: dict | None = None,
        timeout: float = 15, retries: int = 3, max_bytes: int | None = None) -> bytes:
    require_https(url)
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        url = f"{url}?{urllib.parse.urlencode(clean, doseq=True)}"
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, text/xml, */*"}
    if headers:
        hdrs.update(headers)
    limit = max_bytes or MAX_BYTES
    last: str = "no attempt"
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with _OPENER.open(req, timeout=timeout) as resp:
                return _read_capped(resp, limit)
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (400, 401, 403, 404, 451):
                break  # not worth retrying
        except HttpError:
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = type(e).__name__ + (f": {e.reason}" if isinstance(e, urllib.error.URLError) else "")
        if attempt + 1 < retries:
            time.sleep(1.5 * (attempt + 1))
    raise HttpError(f"GET {redact(url)} failed: {last}")


def get_json(url: str, params: dict | None = None, **kw: Any) -> Any:
    body = get(url, params, **kw)
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError) as e:
        raise HttpError(f"GET {redact(url)}: invalid JSON ({type(e).__name__})") from None
