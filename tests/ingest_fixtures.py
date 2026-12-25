"""Shared by the ingestion tests: made-up responses, clients and a checkpoint."""

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from quantflux_research import checkpoint, fetch
from quantflux_research.registry import Source
from quantflux_research.store import RawFetch, write_raw

AGENT = "QuantFlux qa@example.com"
SEC_ENV = {"QUANTFLUX_SEC_USER_AGENT": AGENT}
SPLITS_URL = "https://api.massive.com/v3/reference/splits"


def no_pause(patch: pytest.MonkeyPatch) -> None:
    """No pacing and no 429 pause: the tests answer from memory."""
    patch.setattr(fetch, "_wait", lambda source, started: None)
    patch.setattr(fetch, "RATE_LIMIT_PAUSE", 0.0)


def response(url: str) -> RawFetch:
    body = url.encode()
    digest = hashlib.sha256(body).hexdigest()
    return RawFetch(url, body, digest, datetime(2026, 1, 1, tzinfo=UTC))


class Recording:
    """A getter that notes each address it answers, with `answer`'s response.
    Given an `error`, it raises it once, in place of answering after `after`
    responses."""

    def __init__(
        self,
        answer: Callable[[str], RawFetch] = response,
        *,
        error: BaseException | None = None,
        after: int = 0,
    ) -> None:
        self.answer, self.error, self.after = answer, error, after
        self.urls: list[str] = []

    def __call__(self, url: str) -> RawFetch:
        if self.error is not None and len(self.urls) == self.after:
            error, self.error = self.error, None
            raise error
        self.urls.append(url)
        return self.answer(url)


def crawl(
    lake: Path, config: str = "a", scope: str = "latest", **over: Any
) -> checkpoint.Crawl:
    def keep(fetched: RawFetch) -> None:
        write_raw(lake, fetched)

    return checkpoint.Crawl(lake, "one", scope, config, keep, **over)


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
