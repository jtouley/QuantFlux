"""fetch.py: only the catalog host, no redirects, bounded, paced, and key-free.

The redaction cases are ported from health-data-registry's test_access_core.py.
"""

import hashlib
import json
from pathlib import Path

import httpx
import pytest
from ingest_fixtures import no_pause, respond

from quantflux_research import fetch, ingest
from quantflux_research.fetch import FetchRefused, redact_url
from quantflux_research.registry import Request, load_catalog

KEY = "0123456789abcdef0123456789abcdef"
PLAIN = Request(headers={})


@pytest.mark.parametrize(
    ("url", "want"),
    [
        ("https://h.gov/a?$$app_token=SECRET&x=1", "https://h.gov/a?x=1"),
        ("https://h.gov/a?api_key=k&Token=t&y=2", "https://h.gov/a?y=2"),
        ("https://h.gov/a?x=1", "https://h.gov/a?x=1"),
        ("https://h.gov/a", "https://h.gov/a"),
        ("https://h.gov/a?api-key=S&x=1", "https://h.gov/a?x=1"),  # names folded
        ("https://h.gov/a?accessToken=S", "https://h.gov/a"),
        ("https://h.gov/a?cursor=c&apiKey=K", "https://h.gov/a?cursor=c"),
        ("https://h.gov/a?page_token=t", "https://h.gov/a?page_token=t"),
        ("https://h.gov/f?X-Amz-Signature=S&X-Amz-Credential=C&v=2", "https://h.gov/f?v=2"),
        ("https://h.gov/f?sig=S&sv=2024", "https://h.gov/f?sv=2024"),
        ("https://u:p@h.gov/a?x=1#frag", "https://h.gov/a?x=1"),
        ("not a url", "not a url"),
    ],
)  # fmt: skip
def test_redact_url(url: str, want: str) -> None:
    assert redact_url(url) == want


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


def test_a_source_whose_terms_refuse_it_is_never_asked(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    source = load_catalog()["alpaca-stocks-daily"]
    url = "https://data.alpaca.markets/v2/stocks/SYNA/bars"
    client = respond({"/": b"{}"}, seen)
    with pytest.raises(FetchRefused, match="do not allow a stored copy") as caught:
        fetch.get(tmp_path, source, url, client, PLAIN)
    assert not caught.value.retry and seen == []
    allowed = source.model_copy(update={"terms": None})
    fetch.get(tmp_path, allowed, url, client, PLAIN)
    assert len(seen) == 1


def test_a_redirect_is_refused_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_pause(monkeypatch)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/"})

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    source = load_catalog()["massive-splits"]
    with pytest.raises(FetchRefused, match="answered 302") as caught:
        fetch.get(tmp_path, source, source.endpoint_template, client, PLAIN)
    assert len(seen) == 1 and caught.value.retry is False


def test_only_a_failure_that_may_pass_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_pause(monkeypatch)
    source = load_catalog()["massive-splits"]

    def answering(status: int) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(status))
        )

    for status, retry in ((403, False), (404, False), (503, True), (429, True)):
        with pytest.raises(FetchRefused) as caught:
            url = source.endpoint_template
            fetch.get(tmp_path, source, url, answering(status), PLAIN)
        assert caught.value.retry is retry, status


@pytest.mark.parametrize(
    ("asked", "waits"),
    [
        (None, 61.0),
        ("5", 61.0),  # never under our own pause
        ("120", 120.0),
        ("Wed, 21 Oct 2026 07:28:00 GMT", 61.0),
        ("3600", None),  # too long to sit through: the load ends and can go on
    ],
)
def test_a_429_waits_as_long_as_the_publisher_asks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    asked: str | None,
    waits: float | None,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(fetch, "_wait", lambda source, started: None)
    monkeypatch.setattr(fetch.time, "sleep", slept.append)
    source = load_catalog()["massive-splits"]
    headers = {} if asked is None else {"Retry-After": asked}
    body = httpx.ByteStream(b"x")
    answers = [
        httpx.Response(429, headers=headers, stream=body),
        httpx.Response(200, stream=body),
    ]
    client = httpx.Client(transport=httpx.MockTransport(lambda _: answers.pop(0)))
    if waits is None:
        with pytest.raises(FetchRefused, match="asked for a wait of 3600 s") as caught:
            fetch.get(tmp_path, source, source.endpoint_template, client, PLAIN)
        assert caught.value.retry and slept == []
        return
    got = fetch.get(tmp_path, source, source.endpoint_template, client, PLAIN)
    assert got.content == b"x" and slept == [waits]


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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(fetch.time, "sleep", slept.append)
    monkeypatch.setattr(fetch.time, "monotonic", lambda: 100.0)
    catalog = load_catalog()
    fetch._wait(catalog["massive-stocks-daily"], 100.0)  # 5 a minute
    fetch._wait(catalog["sec-companyfacts"], 100.0)  # 10 a second
    fast = catalog["sec-companyfacts"].model_copy(update={"requests_per_second": 99})
    fetch._wait(fast, 100.0)  # never faster than the fetcher's own ceiling
    assert slept == [12.0, 0.1, 0.1]


def test_hosts_of_one_site_share_one_lock() -> None:
    assert fetch._site("data.sec.gov") == fetch._site("www.sec.gov") == "sec.gov"
    assert fetch._site("api.massive.com") != fetch._site("data.alpaca.markets")
