"""FRED series observations: the adapter type, and the reader of a series.

The API key travels as a query parameter. It is never stored: the fetcher adds
it to the request only, and manifests, landing files and errors hold the
request URL without it.
"""

import json
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pydantic import Field, HttpUrl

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
    manifests,
    new_version,
    read_payload,
    save_manifest,
)

_KEY = re.compile(r"^[a-z0-9]{32}$")


class FredConfig(Strict):
    series_id: str = Field(pattern=r"^[A-Z0-9]{1,32}$")


class SeriesSnapshot(RawPayload):
    series_id: str = Field(pattern=r"^[A-Z0-9]{1,32}$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)


def _request(source: Source, env: Mapping[str, str]) -> Request:
    key = env.get("QUANTFLUX_FRED_API_KEY", "")
    if not _KEY.fullmatch(key):
        raise ValueError("Set QUANTFLUX_FRED_API_KEY to a 32-character FRED API key")
    return Request(headers={"Accept-Encoding": "identity"}, secret={"api_key": key})


def _jobs(source: Source, root: Path, asked: Any) -> list[Scope]:
    return [{}]


def _pages(source: Source, scope: Scope, get: Get) -> list[RawFetch]:
    return [get(source.endpoint_template)]


def _accept(
    root: Path, source: Source, scope: Scope, fetches: list[RawFetch]
) -> SeriesSnapshot:
    (fetch,) = fetches
    observations(fetch.content)  # refuse a payload the regime reader could not use
    snapshot = SeriesSnapshot(
        source_url=HttpUrl(fetch.url),
        retrieved_at=fetch.retrieved_at.astimezone(UTC),
        raw_sha256=fetch.sha256,
        series_id=source.source.series_id,
        dataset_version=new_version(fetch.retrieved_at),
    )
    return save_manifest(root, source.id, snapshot)


register(
    AdapterType(
        name="fred",
        config_model=FredConfig,
        manifest=SeriesSnapshot,
        request=_request,
        jobs=_jobs,
        pages=_pages,
        accept=_accept,
        expected=lambda _source: 1,
    )
)


def observations(raw: bytes) -> list[tuple[date, Decimal]]:
    """Dated values in date order, skipping FRED's "." for a missing value."""
    payload = json.loads(raw)
    rows = payload.get("observations") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("FRED response is missing observations")
    values: dict[date, Decimal] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid FRED observation")
        day, text = row.get("date"), row.get("value")
        if not isinstance(day, str) or not isinstance(text, str):
            raise ValueError("Invalid FRED observation")
        observed = date.fromisoformat(day)
        if observed in values:
            raise ValueError("Duplicate FRED observation date")
        if text == ".":
            continue
        try:
            value = Decimal(text)
        except InvalidOperation:
            raise ValueError("Invalid FRED observation value") from None
        if not value.is_finite():
            raise ValueError("Invalid FRED observation value")
        values[observed] = value
    return sorted(values.items())


def latest_series(
    root: Path, source_id: str, retrieved_by: datetime
) -> SeriesSnapshot | None:
    """The newest snapshot retrieved at or before a cutoff."""
    for snapshot in manifests(root, source_id, SeriesSnapshot, newest_first=True):
        if snapshot.retrieved_at <= retrieved_by:
            return snapshot
    return None


def read_series(root: Path, snapshot: SeriesSnapshot) -> list[tuple[date, Decimal]]:
    return observations(read_payload(root, snapshot))
