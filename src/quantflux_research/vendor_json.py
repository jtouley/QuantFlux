"""Paged JSON from price vendors (Massive, Alpaca): the adapter types.

Every page is stored as sent, under its SHA-256 (hard rule 5), before it is
checked (ingest.py); a manifest lists one accepted load's pages in order with
the URL and time each was retrieved. Keys travel only in request headers and
never reach a manifest, a log or an error message. In a cloud session the
network proxy adds them; elsewhere they come from QUANTFLUX_MASSIVE_API_KEY,
or QUANTFLUX_ALPACA_KEY_ID and QUANTFLUX_ALPACA_SECRET_KEY.

Each manifest has a `period`: a trading date for Massive's whole-market daily
file, "snapshot" for a reference list fetched whole, a month for one fetched
by month, or a symbol and adjustment for Alpaca's per-symbol bars. A build
reads the newest manifest of each period.
"""

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from pydantic import Field, HttpUrl, model_validator

from quantflux_research import store
from quantflux_research.calendar import sessions
from quantflux_research.registry import (
    AdapterType,
    Get,
    Request,
    Scope,
    Source,
    Strict,
    register,
)
from quantflux_research.store import (
    VERSION_PATTERN,
    RawFetch,
    RawPayload,
    new_version,
    publish,
    save_manifest,
)

MAX_PAGES = 500
ACCEPT = {"Accept": "application/json", "Accept-Encoding": "identity"}


class JsonFile(RawPayload):
    """One fetch: its first page's provenance, plus every page in order."""

    period: str = Field(pattern=r"^[0-9A-Za-z._-]{1,64}$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)
    pages: tuple[RawPayload, ...] = Field(min_length=1)
    records: int = Field(ge=0)


def _body(source: Source, raw: bytes) -> dict:
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError(f"{source.host} sent a page that is not JSON") from None
    if not isinstance(body, dict):
        raise ValueError(f"{source.host} sent an unexpected page")
    return body


def fetch_all(
    source: Source, url: str, get: Get, next_link: Callable[[dict], str | None]
) -> list[RawFetch]:
    """Every page from `url` on. Each is saved before it is read for its link."""
    pages: list[RawFetch] = []
    while url:
        if len(pages) >= MAX_PAGES:
            raise ValueError("Too many pages; narrow the request")
        pages.append(get(url))
        url = next_link(_body(source, pages[-1].content)) or ""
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
    entry = JsonFile(
        source_url=first.source_url,
        retrieved_at=first.retrieved_at,
        raw_sha256=first.raw_sha256,
        period=period,
        dataset_version=new_version(first.retrieved_at),
        pages=tuple(payloads),
        records=records,
    )
    return save_manifest(root, source.id, entry)


def _accept(
    root: Path, source: Source, period: str, fetches: list[RawFetch], records: int
) -> JsonFile:
    pages = [(f.url, f.content, f.retrieved_at) for f in fetches]
    return save(root, source, period, pages, records)


def newest_per_period(root: Path, source_id: str) -> list[JsonFile]:
    return store.newest_per_period(root, source_id, JsonFile)


def _results(body: dict, key: str) -> list:
    rows = body.get(key) or []
    if not isinstance(rows, list):
        raise ValueError(f"Page field {key} is not a list")
    return rows


# Massive -----------------------------------------------------------------


class MassiveConfig(Strict):
    """What one load of a Massive source is, and how its endpoint is filled.

    day: one trading date's whole-market file ({day}). month: a reference list
    by month ({start}, {end}), from `since`. snapshot: a reference list whole.
    """

    period: Literal["day", "month", "snapshot"]
    since: date | None = None

    @model_validator(mode="after")
    def month_has_a_start(self) -> "MassiveConfig":
        if (self.period == "month") != (self.since is not None):
            raise ValueError("A monthly source, and only one, declares `since`")
        return self


def _massive_request(source: Source, env: Mapping[str, str]) -> Request:
    key = env.get("QUANTFLUX_MASSIVE_API_KEY")
    auth = {"Authorization": f"Bearer {key}"} if key else {}
    return Request(headers=ACCEPT | auth)


def _massive_next(body: dict) -> str | None:
    link = body.get("next_url")
    return link if isinstance(link, str) else None


def days_due(start: date, end: date, records: Mapping[str, int]) -> list[date]:
    """The trading sessions from `start` to `end` still to fetch.

    `records` is how many bars the newest accepted file of each day holds. A
    session with no file is due, and so is one whose file is empty: it was
    fetched before the vendor had the day. A day the exchange was closed is
    never due.
    """
    return [day for day in sessions(start, end) if not records.get(day.isoformat())]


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


def _massive_jobs(source: Source, root: Path, asked: Any) -> list[Scope]:
    config = source.source
    if config.period == "snapshot":
        return [{"period": "snapshot"}]
    if config.period == "month":
        # Three months ahead, for dividends already declared.
        now = datetime.now(UTC)
        ahead = month_bounds(now.date())[1] + timedelta(days=62)
        since = asked.since or config.since
        months = months_due(root, source.id, since, ahead, now)
        return [{"period": f"{month:%Y-%m}"} for month in months]
    if asked.start is None or asked.end is None:
        raise ValueError(f"{source.id} needs --start and --end")
    have = {e.period: e.records for e in newest_per_period(root, source.id)}
    due = days_due(asked.start, asked.end, have)
    return [{"period": day.isoformat()} for day in due]


def _massive_missing(source: Source, root: Path, until: date) -> list[str]:
    """The sessions since the first day held that have no file, or an empty one."""
    if source.source.period != "day":
        return []
    have = {e.period: e.records for e in newest_per_period(root, source.id)}
    first = date.fromisoformat(min(have, default=until.isoformat()))
    return [day.isoformat() for day in days_due(first, until, have)]


def _massive_url(source: Source, period: str) -> str:
    config = source.source
    url = source.endpoint_template
    if config.period == "day":
        url = url.replace("{day}", date.fromisoformat(period).isoformat())
    elif config.period == "month":
        first, last = month_bounds(date.fromisoformat(period + "-01"))
        url = url.replace("{start}", first.isoformat())
        url = url.replace("{end}", last.isoformat())
    elif period != "snapshot":
        raise ValueError(f"{source.id} is fetched whole, as snapshot")
    if "{" in url:
        raise ValueError(f"{source.id} has an endpoint field its period cannot fill")
    return url


def _massive_pages(source: Source, scope: Scope, get: Get) -> list[RawFetch]:
    url = _massive_url(source, scope["period"])
    if source.source.period == "day":
        return [get(url)]
    return fetch_all(source, url, get, _massive_next)


def _unadjusted(body: dict) -> None:
    if body.get("adjusted") is not False:
        raise ValueError(
            "Massive sent adjusted bars; the raw store keeps them unadjusted"
        )


def _massive_accept(
    root: Path, source: Source, scope: Scope, fetches: list[RawFetch]
) -> JsonFile:
    bodies = [_body(source, f.content) for f in fetches]
    if source.source.period == "day":
        _unadjusted(bodies[0])
    count = sum(len(_results(body, "results")) for body in bodies)
    return _accept(root, source, scope["period"], fetches, count)


register(
    AdapterType(
        name="massive",
        config_model=MassiveConfig,
        manifest=JsonFile,
        request=_massive_request,
        jobs=_massive_jobs,
        pages=_massive_pages,
        accept=_massive_accept,
        expected=lambda source: 1 if source.source.period == "day" else None,
        missing=_massive_missing,
    )
)


# Alpaca ------------------------------------------------------------------


SYMBOL = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")


class AlpacaConfig(Strict):
    """Per-symbol daily bars; `since` is where the history starts."""

    since: date


def _alpaca_request(source: Source, env: Mapping[str, str]) -> Request:
    key_id = env.get("QUANTFLUX_ALPACA_KEY_ID")
    secret = env.get("QUANTFLUX_ALPACA_SECRET_KEY")
    auth = {}
    if key_id and secret:
        auth = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
    return Request(headers=ACCEPT | auth)


def _alpaca_jobs(source: Source, root: Path, asked: Any) -> list[Scope]:
    """Each symbol twice: unadjusted (raw) and adjusted (all)."""
    if not asked.items:
        raise ValueError(f"{source.id} needs symbols")
    start = asked.start or source.source.since
    end = asked.end or date.today() - timedelta(days=1)
    return [
        {
            "symbol": symbol.upper(),
            "adjustment": adjustment,
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
        for symbol in asked.items
        for adjustment in ("raw", "all")
    ]


def _alpaca_pages(source: Source, scope: Scope, get: Get) -> list[RawFetch]:
    """One symbol's daily bars, every page."""
    if not SYMBOL.fullmatch(scope["symbol"]):
        raise ValueError("Not a symbol")
    if scope["adjustment"] not in ("raw", "all"):
        raise ValueError("adjustment is raw or all")
    query = {
        "timeframe": "1Day",
        "start": date.fromisoformat(scope["start"]).isoformat(),
        "end": date.fromisoformat(scope["end"]).isoformat(),
        "adjustment": scope["adjustment"],
        "feed": "sip",
        "limit": "10000",
    }
    base = source.endpoint_template.replace("{symbol}", scope["symbol"])

    def following(body: dict) -> str | None:
        token = body.get("next_page_token")
        if not isinstance(token, str) or not token:
            return None
        return f"{base}?{urlencode({**query, 'page_token': token})}"

    return fetch_all(source, f"{base}?{urlencode(query)}", get, following)


def _alpaca_accept(
    root: Path, source: Source, scope: Scope, fetches: list[RawFetch]
) -> JsonFile:
    count = 0
    for fetch in fetches:
        body = _body(source, fetch.content)
        if body.get("symbol") != scope["symbol"]:
            raise ValueError("Alpaca answered for another symbol")
        count += len(_results(body, "bars"))
    period = f"{scope['symbol']}-{scope['adjustment']}"
    return _accept(root, source, period, fetches, count)


register(
    AdapterType(
        name="alpaca",
        config_model=AlpacaConfig,
        manifest=JsonFile,
        request=_alpaca_request,
        jobs=_alpaca_jobs,
        pages=_alpaca_pages,
        accept=_alpaca_accept,
    )
)
