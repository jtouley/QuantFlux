"""fetch.py: only the catalog host, no redirects, bounded, paced, and key-free.

The redaction cases are ported from health-data-registry's test_access_core.py.
"""

import hashlib
import json
import time
from pathlib import Path

import httpx
import pytest
from covenant.lake import fetch
from covenant.lake.fetch import FetchRefused
from covenant.lake.sources import Request
from ingest_fixtures import no_pause, respond

from quantflux_research import ingest
from quantflux_research.registry import load_catalog

KEY = "0123456789abcdef0123456789abcdef"
PLAIN = Request(headers={})


@pytest.mark.parametrize(
    "url",
    [
        "http://api.massive.com/v3/reference/splits",
        "https://elsewhere.example/v3/reference/splits",
        "https://api.massive.com.elsewhere.example/v3/reference/splits",
        "https://api.massive.com:8443/v3/reference/splits",
        "https://api.massive.com@elsewhere.example/v3/reference/splits",
        "https://user:pw@api.massive.com/v3/reference/splits",
    ],
)
def test_only_the_catalog_host_over_https_is_asked(tmp_path: Path, url: str) -> None:
    seen: list[httpx.Request] = []
    source = load_catalog()["massive-splits"]
    with pytest.raises(FetchRefused, match="off the catalog host"):
        fetch.get(tmp_path, source, url, respond({"/": b"{}"}, seen), PLAIN)
    assert seen == []


def test_a_secret_in_a_url_never_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """Not in a manifest, a landing file, a checkpoint, a log or an error:
    neither the vendor's key echoed in a next link nor our own in the query."""
    no_pause(monkeypatch)
    source = load_catalog()["massive-splits"]
    echoed = f"https://api.massive.com/v3/reference/splits?cursor=c&apiKey={KEY}"
    first = json.dumps({"results": [], "next_url": echoed}).encode()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if b"cursor=c" in request.url.query:
            raise httpx.ConnectError(f"cannot reach {request.url}?apiKey={KEY}")
        return httpx.Response(200, stream=httpx.ByteStream(first))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(FetchRefused) as caught:
        ingest.load(tmp_path, source, {"period": "snapshot"}, client, env={})
    assert KEY not in str(seen[1].url)  # the echoed key is not sent back either
    assert KEY not in str(caught.value)
    names = [path for path in tmp_path.rglob("*") if path.is_file()]
    page = tmp_path / "raw" / hashlib.sha256(first).hexdigest()
    assert page in names  # the page is kept as sent, the vendor's echo included
    for path in names:
        if path != page:
            assert KEY.encode() not in path.read_bytes(), path
    printed = capsys.readouterr()
    assert KEY not in printed.out + printed.err


def test_our_own_key_is_sent_but_never_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_pause(monkeypatch)
    # The catalog bars it on its terms; here only the key matters.
    source = load_catalog()["fred-vixcls"].model_copy(update={"terms": None})
    seen: list[httpx.Request] = []
    body = b'{"observations": []}'
    client = respond({"/fred/": body}, seen)
    env = {"QUANTFLUX_FRED_API_KEY": KEY}
    snapshot = ingest.load(tmp_path, source, {}, client, env=env)
    assert seen[0].url.params["api_key"] == KEY
    assert seen[0].url.params["series_id"] == "VIXCLS"
    assert "api_key" not in str(snapshot.source_url)
    stored = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert KEY.encode() not in stored


def test_the_pace_is_the_slowest_of_what_the_catalog_asks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    catalog = load_catalog()
    fast = catalog["sec-companyfacts"].model_copy(update={"requests_per_second": 99})
    for source in (
        catalog["massive-stocks-daily"],  # 5 a minute
        catalog["sec-companyfacts"],  # 10 a second
        fast,  # never faster than the fetcher's own ceiling
    ):
        client = respond({"/": b"{}"})
        fetch.get(tmp_path, source, f"https://{source.host}/x", client, PLAIN)
    assert slept == [12.0, 0.1, 0.1]
