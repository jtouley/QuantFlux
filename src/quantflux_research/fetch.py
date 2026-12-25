"""The one fetcher: a catalogued host over HTTPS, bounded, paced and key-free.

Every adapter sends its requests through `get`. It refuses any URL that is not
https on the source's own catalog host, follows no redirect, caps the size and
time of a response, and paces requests per site across every local worker that
shares the lake (a lock file per site, so data.sec.gov and www.sec.gov share
the SEC's one limit). A 429 pauses, for as long as the publisher asks within
MAX_RETRY_AFTER, and tries again a few times.

A credential in a URL never leaves this module: the URL requested and recorded
is `redact_url(url)`, and an adapter's own key (FRED's api_key) is added to the
request only. Errors name the host and path, never a query string.

redact_url and SECRET_PARAMS are ported from health-data-registry's access.py.
httpx stays the transport because cloud sessions add vendor keys through
HTTPS_PROXY, which httpx honours.
"""

import fcntl
import hashlib
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from quantflux_research.registry import Request, Source, barred
from quantflux_research.store import RawFetch

RETRIES_ON_429 = 3
RATE_LIMIT_PAUSE = 61.0
MAX_RETRY_AFTER = 300.0  # a longer wait asked for ends the load; it can go on later
MAX_REQUESTS_PER_SECOND = 10  # whatever a catalog entry says

# Query parameters that carry a credential. Names are compared folded (lower
# case, without "$", "-" and "_"), so api-key, apiKey and API_KEY are one name;
# a name that starts with one of SECRET_PREFIXES (pre-signed URLs) is one too.
SECRET_PARAMS: Final = frozenset(
    {"key", "apikey", "apptoken", "token", "accesstoken", "auth", "authorization",
     "signature", "sig", "password", "passwd", "pwd", "secret", "clientsecret",
     "subscriptionkey", "credential", "sessiontoken", "securitytoken", "idtoken",
     "refreshtoken", "bearer", "jwt"}
)  # fmt: skip
SECRET_PREFIXES: Final = ("xamz", "xgoog", "xms", "awsaccesskey")


class FetchRefused(ValueError):
    """A request was refused or failed. `retry` says a later try may succeed;
    `status` is the publisher's answer, where there was one."""

    def __init__(
        self, message: str, *, retry: bool = False, status: int | None = None
    ) -> None:
        super().__init__(message)
        self.retry, self.status = retry, status


class _RateLimited(Exception):
    """A 429, and how long to wait before asking again."""

    def __init__(self, wait: float) -> None:
        super().__init__(wait)
        self.wait = wait


def _asked_wait(retry_after: str | None) -> float:
    """The publisher's Retry-After in seconds, never under our own pause. One
    given as a date, or not at all, is our own pause."""
    asked = float(retry_after) if (retry_after or "").strip().isdigit() else 0.0
    return max(asked, RATE_LIMIT_PAUSE)


def _secret(name: str) -> bool:
    folded = name.lower().lstrip("$").replace("-", "").replace("_", "")
    return folded in SECRET_PARAMS or folded.startswith(SECRET_PREFIXES)


def redact_url(url: str) -> str:
    """`url` without credential-like query parameters, user name, password or
    fragment. Anything that is not a URL is returned as it is."""
    try:
        parts = urlsplit(url)
        netloc = parts.hostname or ""
        if parts.port is not None:
            netloc += f":{parts.port}"
    except ValueError:
        return url
    if not parts.netloc:
        return url
    if "@" not in parts.netloc and not parts.fragment and not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if not _secret(k)]
    query = parts.query if len(kept) == len(pairs) else urlencode(kept)
    host = netloc if "@" in parts.netloc else parts.netloc
    return urlunsplit((parts.scheme, host, parts.path, query, ""))


def _wait(source: Source, started: float) -> None:
    rate = min(MAX_REQUESTS_PER_SECOND, source.requests_per_second)
    interval = max(1 / rate, source.min_interval_seconds)
    time.sleep(max(0.0, interval - (time.monotonic() - started)))


def _site(host: str) -> str:
    return ".".join(host.split(".")[-2:])


def get(
    root: Path, source: Source, url: str, client: httpx.Client, request: Request
) -> RawFetch:
    """One response from the source's host, or FetchRefused."""
    why = barred(source)
    if why:
        raise FetchRefused(why)
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != source.host
        or parts.port
        or "@" in parts.netloc
    ):
        raise FetchRefused(f"Refusing a URL off the catalog host {source.host}")
    url = redact_url(url)
    root.mkdir(parents=True, exist_ok=True)
    with (root / f".{_site(source.host)}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for _ in range(RETRIES_ON_429 + 1):
            started = time.monotonic()
            try:
                raw, changed = _send(source, url, client, request, started)
                digest = hashlib.sha256(raw).hexdigest()
                return RawFetch(url, raw, digest, datetime.now(UTC), changed)
            except _RateLimited as limited:
                wait = limited.wait
            except httpx.HTTPError as exc:
                # httpx messages include the request URL, and with it any key.
                raise FetchRefused(
                    f"{source.host} request failed: {type(exc).__name__}", retry=True
                ) from None
            finally:
                # Failed requests count against the pace too.
                _wait(source, started)
            if wait > MAX_RETRY_AFTER:
                raise FetchRefused(
                    f"{source.host} asked for a wait of {wait:.0f} s", retry=True
                )
            time.sleep(wait)
    raise FetchRefused(
        f"{source.host} kept refusing: rate limited", retry=True, status=429
    )


def _last_modified(header: str | None) -> datetime | None:
    """The publisher's Last-Modified time, or None where it sent none we can read."""
    try:
        moment = parsedate_to_datetime(header or "")
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo else None


def _send(
    source: Source, url: str, client: httpx.Client, request: Request, started: float
) -> tuple[bytes, datetime | None]:
    """The body of a 200, and when the publisher says it last changed it."""
    # Passing params= to httpx would replace the catalog's query string.
    target = httpx.URL(url)
    for name, value in request.secret.items():
        target = target.copy_add_param(name, value)
    with client.stream(
        "GET", target, headers=request.headers, follow_redirects=False
    ) as res:
        if res.status_code == 429:
            raise _RateLimited(_asked_wait(res.headers.get("Retry-After")))
        if res.status_code != 200:
            raise FetchRefused(
                f"{source.host} answered {res.status_code} for {urlsplit(url).path}",
                retry=res.status_code >= 500,
                status=res.status_code,
            )
        if res.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise FetchRefused(f"{source.host} sent an unexpected content encoding")
        raw = bytearray()
        for chunk in res.iter_raw():
            raw.extend(chunk)
            if len(raw) > source.max_bytes:
                raise FetchRefused("Response exceeded the size limit")
            if time.monotonic() - started > source.max_seconds:
                raise FetchRefused("Response exceeded the download deadline")
        return bytes(raw), _last_modified(res.headers.get("Last-Modified"))
