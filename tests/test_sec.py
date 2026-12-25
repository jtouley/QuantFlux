from pathlib import Path

import httpx
import pytest
from covenant.lake.fetch import FetchRefused
from covenant.lake.ingest import Refused
from ingest_fixtures import SEC_ENV, landing_docs, no_pause

from quantflux_research import ingest
from quantflux_research.registry import load_catalog
from quantflux_research.sec import filing_acceptances
from quantflux_research.store import SOURCE_ID, latest_snapshot


@pytest.fixture(autouse=True)
def unpaced(monkeypatch: pytest.MonkeyPatch) -> None:
    no_pause(monkeypatch)


def fetch_facts(tmp_path: Path, status: int, headers: dict, body: bytes) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.sec.gov"
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))

    with httpx.Client(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        source = load_catalog()[SOURCE_ID]
        ingest.load(tmp_path, source, {"cik": "123"}, client, env=SEC_ENV)


@pytest.mark.parametrize(
    ("status", "headers"),
    [(302, {"Location": "https://example.com/"}), (429, {})],
)
def test_refused_requests_store_nothing(
    tmp_path: Path, status: int, headers: dict[str, str]
) -> None:
    with pytest.raises(FetchRefused):
        fetch_facts(tmp_path, status, headers, b"")
    assert latest_snapshot(tmp_path) is None
    assert not (tmp_path / "raw").exists()
    (doc,) = landing_docs(tmp_path, load_catalog()[SOURCE_ID])
    assert doc["got"] == 0 and doc["problem"]


@pytest.mark.parametrize(
    "body", [b'{"cik": 456, "facts": {}}', b"<html>Blocked</html>"]
)
def test_a_response_that_fails_its_check_is_kept_and_never_a_snapshot(
    tmp_path: Path, body: bytes
) -> None:
    with pytest.raises(Refused):
        fetch_facts(tmp_path, 200, {}, body)
    assert latest_snapshot(tmp_path) is None
    assert not (tmp_path / "manifests").exists()
    (doc,) = landing_docs(tmp_path, load_catalog()[SOURCE_ID])
    assert doc["fetched_all"] is True and doc["problem"] and doc["manifest"] is None
    assert (tmp_path / "raw" / doc["fetches"][0]["sha256"]).read_bytes() == body


def test_a_missing_contact_is_refused_before_any_request(tmp_path: Path) -> None:
    with (
        httpx.Client() as client,
        pytest.raises(ValueError, match="QUANTFLUX_SEC_USER_AGENT"),
    ):
        source = load_catalog()[SOURCE_ID]
        ingest.load(tmp_path, source, {"cik": "123"}, client, env={})
    assert not tmp_path.exists() or not any(tmp_path.iterdir())


@pytest.mark.parametrize(
    "recent",
    [
        {"accessionNumber": ["x"], "acceptanceDateTime": []},
        {"accessionNumber": ["x"], "acceptanceDateTime": ["2025-01-01T12:00:00"]},
        {
            "accessionNumber": ["x", "x"],
            "acceptanceDateTime": ["2025-01-01T12:00:00Z", "2025-01-02T12:00:00Z"],
        },
    ],
)
def test_invalid_acceptance_metadata_is_rejected(recent: dict) -> None:
    with pytest.raises(ValueError):
        filing_acceptances({"filings": {"recent": recent}})
