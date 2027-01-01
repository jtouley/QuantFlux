"""Shared by the ingestion tests: made-up responses, clients and a checkpoint."""

import hashlib
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from covenant.lake import fetch
from covenant.lake.accept import save_load
from covenant.lake.store import Load, RawFetch

from quantflux_research.project import context
from quantflux_research.registry import Source

AGENT = "QuantFlux qa@example.com"
SEC_ENV = {"QUANTFLUX_SEC_USER_AGENT": AGENT}
SPLITS_URL = "https://api.massive.com/v3/reference/splits"


def no_pause(patch: pytest.MonkeyPatch) -> None:
    """No pacing and no 429 pause: the tests answer from memory."""
    patch.setattr(time, "sleep", lambda seconds: None)
    patch.setattr(fetch, "RATE_LIMIT_PAUSE", 0.0)


def answer(pages: dict[str, bytes], request: httpx.Request) -> httpx.Response:
    """The first page whose key starts the request's path and query, else 404."""
    key = request.url.path + ("?" + request.url.query.decode())
    for prefix, body in pages.items():
        if key.startswith(prefix):
            return httpx.Response(200, stream=httpx.ByteStream(body))
    return httpx.Response(404, stream=httpx.ByteStream(b"{}"))


def respond(pages: dict[str, bytes], seen: list[httpx.Request] | None = None):
    """A client that answers from `pages`, noting each request in `seen`."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return answer(pages, request)

    return httpx.Client(transport=httpx.MockTransport(handler))


def split_pages(count: int, bad: dict[int, bytes] | None = None) -> dict[str, bytes]:
    """A splits list of `count` pages linked by cursors; `bad` replaces pages
    (numbered from 1) with other bytes."""
    pages = {}
    for n in range(count, 0, -1):
        body: dict[str, Any] = {"results": [{"id": f"S{n}", "ticker": "SYNA"}]}
        if n < count:
            body["next_url"] = f"{SPLITS_URL}?cursor=p{n + 1}"
        key = "/v3/reference/splits?cursor=p" + str(n) if n > 1 else "/v3/reference/"
        pages[key] = (bad or {}).get(n, json.dumps(body).encode())
    return pages


def landing_docs(lake: Path, source: Source) -> list[dict[str, Any]]:
    found = sorted((lake / "landing" / source.id).glob("*.json"))
    return [json.loads(path.read_text()) for path in found]


def manifests(lake: Path, source: Source) -> list[Path]:
    return sorted((lake / "manifests" / source.id).glob("*.json"))


def saved(
    lake: Path,
    source: Source,
    period: str,
    pages: list[tuple[str, bytes, datetime]],
    records: int,
) -> Load:
    """A load of these pages, written as if it had passed its checks."""
    fetches = [
        RawFetch(url, body, hashlib.sha256(body).hexdigest(), when)
        for url, body, when in pages
    ]
    return save_load(context(source, lake), period, fetches, records=records)
