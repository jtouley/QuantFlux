"""Fetch FRED series observations into the local raw lake.

The API key travels as a query parameter. It is never stored: manifests hold
the request URL without it, and fetch errors are re-raised without the URL.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import time
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

import httpx
from pydantic import Field, HttpUrl

from quantflux_research.registry import Source, load_catalog
from quantflux_research.store import (
    VERSION_PATTERN,
    RawPayload,
    lake_root,
    publish,
    read_payload,
)

MAX_BODY_BYTES = 16 * 1024 * 1024
_KEY = re.compile(r"^[a-z0-9]{32}$")


class SeriesSnapshot(RawPayload):
    series_id: str = Field(pattern=r"^[A-Z0-9]{1,32}$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)


def ingest(
    root: Path, source: Source, api_key: str, client: httpx.Client
) -> SeriesSnapshot:
    if source.adapter != "fred" or source.series_id is None:
        raise ValueError("Not a FRED source")
    if not _KEY.fullmatch(api_key):
        raise ValueError("Set QUANTFLUX_FRED_API_KEY to a 32-character FRED API key")
    url = HttpUrl(source.endpoint_template)
    if url.scheme != "https" or url.host != source.host:
        raise ValueError("FRED endpoint does not match the catalog host")

    root.mkdir(parents=True, exist_ok=True)
    with (root / ".fred-fetch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = time.monotonic()
        try:
            raw = _fetch(str(url), api_key, client, started)
            retrieved_at = datetime.now(UTC)
        finally:
            time.sleep(
                max(0.0, 1 / source.requests_per_second - (time.monotonic() - started))
            )

    observations(raw)  # refuse a payload the regime reader could not use
    version = f"{retrieved_at:%Y%m%d%H%M%S%f}-{uuid4().hex}"
    snapshot = SeriesSnapshot(
        source_url=url,
        retrieved_at=retrieved_at,
        raw_sha256=_digest(raw),
        series_id=source.series_id,
        dataset_version=version,
    )
    publish(root / "raw" / snapshot.raw_sha256, raw)
    publish(
        root / "manifests" / source.id / f"{version}.json",
        snapshot.model_dump_json().encode(),
    )
    return snapshot


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _fetch(url: str, api_key: str, client: httpx.Client, started: float) -> bytes:
    try:
        # Passing params= to httpx would replace the catalog's query string.
        with client.stream(
            "GET",
            httpx.URL(url).copy_add_param("api_key", api_key),
            headers={"Accept-Encoding": "identity"},
            follow_redirects=False,
        ) as res:
            if res.status_code != 200:
                raise ValueError(f"FRED returned HTTP {res.status_code}")
            if res.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("FRED returned an unexpected content encoding")
            raw = bytearray()
            for chunk in res.iter_raw():
                raw.extend(chunk)
                if len(raw) > MAX_BODY_BYTES:
                    raise ValueError("FRED response exceeded the size limit")
                if time.monotonic() - started > 60:
                    raise ValueError("FRED response exceeded the download deadline")
    except httpx.HTTPError as exc:
        # httpx messages include the request URL, and with it the key.
        raise ValueError(f"FRED request failed: {type(exc).__name__}") from None
    return bytes(raw)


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
    for path in sorted((root / "manifests" / source_id).glob("*.json"), reverse=True):
        snapshot = SeriesSnapshot.model_validate_json(path.read_bytes())
        if snapshot.dataset_version != path.stem:
            raise ValueError("Snapshot version does not match its manifest filename")
        if snapshot.retrieved_at <= retrieved_by:
            return snapshot
    return None


def series_by_version(root: Path, source_id: str, version: str) -> SeriesSnapshot:
    if not re.fullmatch(VERSION_PATTERN, version):
        raise ValueError("Invalid FRED dataset version")
    path = root / "manifests" / source_id / f"{version}.json"
    if not path.is_file():
        raise ValueError("Requested FRED dataset version is unavailable")
    return SeriesSnapshot.model_validate_json(path.read_bytes())


def read_series(root: Path, snapshot: SeriesSnapshot) -> list[tuple[date, Decimal]]:
    return observations(read_payload(root, snapshot))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "series",
        nargs="*",
        help="FRED catalog source IDs, such as fred-vixcls. Default: every one.",
    )
    args = parser.parse_args()
    catalog = load_catalog()
    fred = {key: source for key, source in catalog.items() if source.adapter == "fred"}
    chosen = args.series or sorted(fred)
    unknown = [name for name in chosen if name not in fred]
    if unknown:
        parser.exit(1, f"Not FRED catalog sources: {', '.join(unknown)}\n")
    key = os.environ.get("QUANTFLUX_FRED_API_KEY", "")
    try:
        with httpx.Client(timeout=20) as client:
            for name in chosen:
                print(ingest(lake_root(), fred[name], key, client).model_dump_json())
    except (OSError, ValueError) as exc:
        parser.exit(1, f"FRED refresh failed: {exc}\n")
