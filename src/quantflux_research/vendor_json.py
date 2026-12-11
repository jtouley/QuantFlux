"""Fetch paged JSON from price vendors (Massive, Alpaca) into the raw lake.

Every page is stored as sent, under its SHA-256 (hard rule 5); a manifest
lists one fetch's pages in order with the URL and time each was retrieved.
Keys travel only in request headers and never reach a manifest, a log or an
error message. In a cloud session the network proxy adds them; elsewhere they
come from QUANTFLUX_MASSIVE_API_KEY, or QUANTFLUX_ALPACA_KEY_ID and
QUANTFLUX_ALPACA_SECRET_KEY.

Each manifest has a `period`: a trading date for Massive's whole-market daily
file, "snapshot" for a reference list fetched whole, or a symbol and
adjustment for Alpaca's per-symbol bars. A build reads the newest manifest of
each period.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import httpx
from pydantic import Field, HttpUrl

from quantflux_research.registry import Source, load_catalog
from quantflux_research.store import VERSION_PATTERN, RawPayload, lake_root, publish

MAX_PAGES = 500
RETRIES_ON_429 = 3
RATE_LIMIT_PAUSE = 61.0


class JsonFile(RawPayload):
    """One fetch: its first page's provenance, plus every page in order."""

    period: str = Field(pattern=r"^[0-9A-Za-z._-]{1,64}$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)
    pages: tuple[RawPayload, ...] = Field(min_length=1)
    records: int = Field(ge=0)


def _headers(source: Source) -> dict[str, str]:
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if source.adapter == "massive":
        key = os.environ.get("QUANTFLUX_MASSIVE_API_KEY")
        if key:
            headers["Authorization"] = f"Bearer {key}"
    elif source.adapter == "alpaca":
        key_id = os.environ.get("QUANTFLUX_ALPACA_KEY_ID")
        secret = os.environ.get("QUANTFLUX_ALPACA_SECRET_KEY")
        if key_id and secret:
            headers["APCA-API-KEY-ID"] = key_id
            headers["APCA-API-SECRET-KEY"] = secret
    return headers


def _wait(source: Source, started: float) -> None:
    interval = max(1 / source.requests_per_second, source.min_interval_seconds)
    time.sleep(max(0.0, interval - (time.monotonic() - started)))


def fetch_page(
    root: Path, source: Source, url: str, client: httpx.Client
) -> tuple[bytes, datetime]:
    """One page, size- and time-bounded, paced per host across local workers."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname != source.host or parts.port:
        raise ValueError("Refusing a URL off the catalog host")
    root.mkdir(parents=True, exist_ok=True)
    with (root / f".{source.host}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for _ in range(RETRIES_ON_429 + 1):
            started = time.monotonic()
            try:
                raw = _get(source, url, client, started)
            finally:
                _wait(source, started)
            if raw is not None:
                return raw, datetime.now(UTC)
            time.sleep(RATE_LIMIT_PAUSE)
    raise ValueError(f"{source.host} kept refusing: rate limited")


def _get(
    source: Source, url: str, client: httpx.Client, started: float
) -> bytes | None:
    """The body, or None on 429."""
    with client.stream(
        "GET", url, headers=_headers(source), follow_redirects=False
    ) as res:
        if res.status_code == 429:
            return None
        if res.status_code != 200:
            path = urlsplit(url).path
            raise ValueError(f"{source.host} answered {res.status_code} for {path}")
        raw = bytearray()
        for chunk in res.iter_raw():
            raw.extend(chunk)
            if len(raw) > source.max_bytes:
                raise ValueError("Response exceeded the size limit")
            if time.monotonic() - started > source.max_seconds:
                raise ValueError("Response exceeded the download deadline")
        return bytes(raw)


def _strip_key(url: str) -> str:
    """Drop any apiKey a vendor echoes back in a next-page link."""
    parts = urlsplit(url)
    query = "&".join(
        p for p in parts.query.split("&") if p and not p.lower().startswith("apikey=")
    )
    return parts._replace(query=query).geturl()


def fetch_all(
    root: Path,
    source: Source,
    url: str,
    client: httpx.Client,
    next_link: Callable[[dict, str], str | None],
) -> list[tuple[str, bytes, datetime]]:
    pages = []
    while url:
        if len(pages) >= MAX_PAGES:
            raise ValueError("Too many pages; narrow the request")
        raw, retrieved_at = fetch_page(root, source, url, client)
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError(f"{source.host} sent a page that is not JSON") from None
        if not isinstance(body, dict):
            raise ValueError(f"{source.host} sent an unexpected page")
        pages.append((url, raw, retrieved_at))
        following = next_link(body, url)
        url = _strip_key(following) if following else ""
    return pages


def save(
    root: Path,
    source: Source,
    period: str,
    pages: list[tuple[str, bytes, datetime]],
    records: int,
) -> JsonFile:
    payloads = []
    for url, raw, retrieved_at in pages:
        digest = hashlib.sha256(raw).hexdigest()
        publish(root / "raw" / digest, raw)
        payloads.append(
            RawPayload(
                source_url=HttpUrl(url), retrieved_at=retrieved_at, raw_sha256=digest
            )
        )
    first = payloads[0]
    version = f"{first.retrieved_at:%Y%m%d%H%M%S%f}-{uuid4().hex}"
    entry = JsonFile(
        source_url=first.source_url,
        retrieved_at=first.retrieved_at,
        raw_sha256=first.raw_sha256,
        period=period,
        dataset_version=version,
        pages=tuple(payloads),
        records=records,
    )
    publish(
        root / "manifests" / source.id / f"{version}.json",
        entry.model_dump_json().encode(),
    )
    return entry


def newest_per_period(root: Path, source_id: str) -> list[JsonFile]:
    newest: dict[str, JsonFile] = {}
    for path in sorted((root / "manifests" / source_id).glob("*.json")):
        entry = JsonFile.model_validate_json(path.read_bytes())
        if entry.dataset_version != path.stem:
            raise ValueError("Manifest version does not match its filename")
        newest[entry.period] = entry
    return [newest[period] for period in sorted(newest)]


def file_by_version(root: Path, source_id: str, dataset_version: str) -> JsonFile:
    if not re.fullmatch(VERSION_PATTERN, dataset_version):
        raise ValueError("Not a dataset version")
    path = root / "manifests" / source_id / f"{dataset_version}.json"
    entry = JsonFile.model_validate_json(path.read_bytes())
    if entry.dataset_version != dataset_version:
        raise ValueError("Manifest version does not match its filename")
    return entry


def _results(body: dict, key: str) -> list:
    rows = body.get(key) or []
    if not isinstance(rows, list):
        raise ValueError(f"Page field {key} is not a list")
    return rows


# Massive -----------------------------------------------------------------


def _massive_next(body: dict, _: str) -> str | None:
    link = body.get("next_url")
    return link if isinstance(link, str) else None


def ingest_massive_daily(
    root: Path, source: Source, day: date, client: httpx.Client
) -> JsonFile:
    """Every US stock's unadjusted bar for one trading day."""
    url = source.endpoint_template.replace("{day}", day.isoformat())
    pages = fetch_all(root, source, url, client, lambda body, u: None)
    body = json.loads(pages[0][1])
    if body.get("adjusted") is not False:
        raise ValueError(
            "Massive sent adjusted bars; the raw store keeps them unadjusted"
        )
    return save(root, source, day.isoformat(), pages, len(_results(body, "results")))


def ingest_massive_reference(
    root: Path, source: Source, client: httpx.Client, month: date | None = None
) -> JsonFile:
    """A reference list, every page: whole as "snapshot", or one month's dates.

    A monthly endpoint has {start} and {end}; the file's period is YYYY-MM.
    """
    url = source.endpoint_template
    period = "snapshot"
    if month is not None:
        first, last = month_bounds(month)
        url = url.replace("{start}", first.isoformat()).replace(
            "{end}", last.isoformat()
        )
        period = f"{first:%Y-%m}"
    if "{" in url:
        raise ValueError(f"{source.id} needs a month to fill its endpoint")
    pages = fetch_all(root, source, url, client, _massive_next)
    count = sum(len(_results(json.loads(raw), "results")) for _, raw, _ in pages)
    return save(root, source, period, pages, count)


def month_bounds(day: date) -> tuple[date, date]:
    first = day.replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    return first, following - timedelta(days=1)


def months_due(
    root: Path, source_id: str, since: date, until: date, now: datetime
) -> list[date]:
    """Months from `since` to `until` with no file retrieved a week after they ended.

    Current and future months are always due: dividends are declared ahead.
    """
    settled = {
        e.period
        for e in newest_per_period(root, source_id)
        if e.retrieved_at.date()
        > month_bounds(date.fromisoformat(e.period + "-01"))[1] + timedelta(days=7)
    }
    due = []
    month = since.replace(day=1)
    while month <= until:
        if f"{month:%Y-%m}" not in settled:
            due.append(month)
        month = month_bounds(month)[1] + timedelta(days=1)
    return due


# Alpaca ------------------------------------------------------------------


SYMBOL = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")


def ingest_alpaca_bars(
    root: Path,
    source: Source,
    symbol: str,
    start: date,
    end: date,
    adjustment: str,
    client: httpx.Client,
) -> JsonFile:
    """One symbol's daily bars, every page, as one fetch."""
    if not SYMBOL.fullmatch(symbol):
        raise ValueError("Not a symbol")
    if adjustment not in ("raw", "all"):
        raise ValueError("adjustment is raw or all")
    query = {
        "timeframe": "1Day",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "adjustment": adjustment,
        "feed": "sip",
        "limit": "10000",
    }
    base = source.endpoint_template.replace("{symbol}", symbol)

    def following(body: dict, url: str) -> str | None:
        token = body.get("next_page_token")
        if not isinstance(token, str) or not token:
            return None
        return f"{base}?{urlencode({**query, 'page_token': token})}"

    pages = fetch_all(root, source, f"{base}?{urlencode(query)}", client, following)
    count = 0
    for _, raw, _ in pages:
        body = json.loads(raw)
        if body.get("symbol") != symbol:
            raise ValueError("Alpaca answered for another symbol")
        count += len(_results(body, "bars"))
    return save(root, source, f"{symbol}-{adjustment}", pages, count)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    daily = sub.add_parser("massive-daily", help="Whole-market daily files")
    daily.add_argument("start", type=date.fromisoformat)
    daily.add_argument("end", type=date.fromisoformat)
    reference = sub.add_parser("massive-reference", help="Splits and dividends")
    reference.add_argument("--since", type=date.fromisoformat, default=date(2024, 1, 1))
    bars = sub.add_parser("alpaca-bars", help="Per-symbol daily bars")
    bars.add_argument("symbols", nargs="+")
    bars.add_argument("--start", type=date.fromisoformat, default=date(2016, 1, 1))
    bars.add_argument("--end", type=date.fromisoformat)
    args = parser.parse_args()
    catalog = load_catalog()
    root = lake_root()
    try:
        with httpx.Client(timeout=60) as client:
            if args.command == "massive-daily":
                have = {
                    e.period for e in newest_per_period(root, "massive-stocks-daily")
                }
                day = args.start
                while day <= args.end:
                    if day.weekday() < 5 and day.isoformat() not in have:
                        entry = ingest_massive_daily(
                            root, catalog["massive-stocks-daily"], day, client
                        )
                        print(f"{day} {entry.records} bars")
                    day += timedelta(days=1)
            elif args.command == "massive-reference":
                entry = ingest_massive_reference(
                    root, catalog["massive-splits"], client
                )
                print(
                    f"massive-splits: {entry.records} rows in {len(entry.pages)} pages"
                )
                # Dividends: one ex-date month per file, three months ahead for
                # those already declared; each month is saved as it arrives.
                now = datetime.now(UTC)
                ahead = month_bounds(now.date())[1] + timedelta(days=62)
                source = catalog["massive-dividends"]
                for month in months_due(root, source.id, args.since, ahead, now):
                    entry = ingest_massive_reference(root, source, client, month)
                    print(f"massive-dividends {entry.period}: {entry.records} rows")
            else:
                end = args.end or date.today() - timedelta(days=1)
                for symbol in args.symbols:
                    for adjustment in ("raw", "all"):
                        entry = ingest_alpaca_bars(
                            root,
                            catalog["alpaca-stocks-daily"],
                            symbol.upper(),
                            args.start,
                            end,
                            adjustment,
                            client,
                        )
                        print(f"{symbol} {adjustment}: {entry.records} bars")
    except (httpx.HTTPError, OSError, ValueError) as exc:
        sys.exit(f"Price refresh failed: {exc}")
