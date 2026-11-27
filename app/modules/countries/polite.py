"""
app/modules/countries/polite.py
===============================
Polite, browser-like page fetching so universities do not block the reader.

  * Looks like a normal browser: full, consistent header sets (Chrome / Firefox /
    Safari); one site always sees the same "browser", a retry uses another one.
    Cookies are kept across redirects (one client per run).
  * One page at a time per website, with a random 4–9 s gap between two pages of the
    same site (READER_MIN_DELAY / READER_MAX_DELAY). Different universities are read
    in parallel.
  * When a site answers "too many requests" (429 / 503) or shows a robot check
    (Cloudflare "Just a moment", captcha …) the site is rested — Retry-After is
    honoured, otherwise 1, 2, 4 … minutes, up to 1 hour — and the page is tried
    again later. Such a page is NOT reported as a broken link.
  * Only public web addresses are fetched (no localhost / private network), so a
    pasted link can't be used to reach internal services.
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import random
import re
import socket
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from app.core.config import settings

MIN_DELAY = max(0.0, float(settings.READER_MIN_DELAY))
MAX_DELAY = max(MIN_DELAY, float(settings.READER_MAX_DELAY))
MAX_REST = 3600.0                       # longest pause for one site, seconds
_ALLOW_PRIVATE = os.getenv("READER_ALLOW_PRIVATE", "") == "1"   # local testing only — never in production

_PROFILES = [
    {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36",
     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,"
               "image/apng,*/*;q=0.8",
     "Accept-Language": "en-US,en;q=0.9",
     "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
     "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"',
     "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none",
     "Sec-Fetch-User": "?1", "Upgrade-Insecure-Requests": "1"},
    {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
     "Accept-Language": "en-US,en;q=0.5",
     "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none",
     "Sec-Fetch-User": "?1", "Upgrade-Insecure-Requests": "1"},
    {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                   "Version/18.1 Safari/605.1.15",
     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
     "Accept-Language": "en-GB,en;q=0.9",
     "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none"},
]

_BLOCK_RE = re.compile(
    r"cf-chl|challenge-platform|just a moment|attention required|captcha|are you a robot|"
    r"verify you are human|access denied|request blocked|ddos protection|incapsula|perimeterx", re.I)


def site_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def root_domain(host: str) -> str:
    """'unipd.it' from 'apply.unipd.it'; keeps 3 parts for co.uk, ac.at, edu.pl …"""
    parts = (host or "").lower().removeprefix("www.").split(".")
    if len(parts) <= 2:
        return ".".join(parts)
    keep = 3 if parts[-2] in ("co", "ac", "edu", "gov", "org", "com", "net") else 2
    return ".".join(parts[-keep:])


def _headers(site: str, attempt: int) -> dict:
    return dict(_PROFILES[(sum(map(ord, site)) + attempt) % len(_PROFILES)])


async def is_public_url(url: str) -> bool:
    """True when the URL is http(s) on a public address (not localhost / private / link-local)."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return False
    if _ALLOW_PRIVATE:
        return True
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(parts.hostname, parts.port or 443,
                                                             type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return True             # can't resolve: let the request fail normally (= broken link)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            return False
    return True


@dataclass
class FetchResult:
    status: int | None = None
    alive: bool = False
    blocked: bool = False         # the site asked us to slow down — try later, NOT broken
    wait: float = 0.0             # seconds until the site may be tried again
    html: str = ""
    url: str = ""                 # final URL after redirects
    error: str = ""


@dataclass
class _Site:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_ok: float = 0.0
    rest_until: float = 0.0
    strikes: int = 0


# site state lives for the whole process, so a site that asked us to slow down is
# still respected by the next run / the next "read now"
_SITES: dict[str, _Site] = {}


def site_rest_left(url: str) -> float:
    s = _SITES.get(site_of(url))
    return max(0.0, s.rest_until - time.monotonic()) if s else 0.0


class PoliteFetcher:
    """Use one per run: `async with PoliteFetcher() as f: r = await f.get(url)`."""

    def __init__(self, timeout: float = 25.0, concurrency: int = 6, max_wait: float = 120.0):
        self.timeout = timeout
        self.max_wait = max_wait            # wait in-line for a resting site up to this long
        self._sem = asyncio.Semaphore(concurrency)
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(timeout=self.timeout, verify=False, follow_redirects=True,
                                         http2=False, limits=httpx.Limits(max_connections=20))
        return self

    async def __aexit__(self, *exc):
        if self._client:
            await self._client.aclose()

    @property
    def client(self) -> httpx.AsyncClient:
        assert self._client is not None
        return self._client

    async def get(self, url: str, referer: str | None = None, data: dict | None = None,
                  max_wait: float | None = None) -> FetchResult:
        url = (url or "").strip()
        if not await is_public_url(url):
            return FetchResult(url=url, error="not a public web address")
        site = site_of(url)
        st = _SITES.setdefault(site, _Site())
        limit = self.max_wait if max_wait is None else max_wait
        async with st.lock:                                  # one page at a time per website
            for attempt in range(3):
                now = time.monotonic()
                wait = max(st.next_ok - now, st.rest_until - now, 0.0)
                if wait > limit:
                    return FetchResult(url=url, blocked=True, wait=wait, error="site is resting")
                if wait:
                    await asyncio.sleep(wait)
                headers = _headers(site, attempt)
                if referer:
                    headers["Referer"] = referer
                    headers["Sec-Fetch-Site"] = "same-origin"
                async with self._sem:                        # a few sites at the same time
                    try:
                        if data is not None:
                            r = await self.client.post(url, data=data, headers=headers)
                        else:
                            r = await self.client.get(url, headers=headers)
                        code, body, final, err = r.status_code, r.text, str(r.url), ""
                    except httpx.HTTPError as exc:
                        code, body, final, err = None, "", url, type(exc).__name__
                st.next_ok = time.monotonic() + random.uniform(MIN_DELAY, MAX_DELAY)
                if code is None:
                    return FetchResult(url=url, error=err or "no answer")
                challenge = code in (401, 403, 202) and bool(_BLOCK_RE.search(body[:60000]))
                if code in (429, 503) or challenge or code == 403:
                    if code == 403 and not challenge and attempt == 0:
                        continue                             # once more, as another browser
                    st.strikes += 1
                    ra = r.headers.get("Retry-After", "")
                    rest = float(ra) if ra.isdigit() else 60.0 * (2 ** min(st.strikes - 1, 6))
                    st.rest_until = time.monotonic() + min(MAX_REST, rest)
                    if rest <= min(limit, 30.0) and attempt < 2:
                        continue                             # a short pause only: wait and try again
                    return FetchResult(status=code, url=final, blocked=True, wait=min(MAX_REST, rest),
                                       error=f"the site asked us to slow down (HTTP {code})")
                st.strikes = 0
                alive = 200 <= code < 400
                return FetchResult(status=code, alive=alive, html=body if alive else "", url=final,
                                   error="" if alive else f"HTTP {code}")
        return FetchResult(url=url, error="no answer")
