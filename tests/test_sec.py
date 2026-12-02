from pathlib import Path

import httpx
import pytest

from quantflux_research.registry import load_catalog
from quantflux_research.sec import filing_acceptances, ingest
from quantflux_research.store import SOURCE_ID, latest_snapshot


@pytest.mark.parametrize(
    ("status", "headers", "body", "error"),
    [
        (302, {"Location": "https://example.com/"}, b"", httpx.HTTPStatusError),
        (429, {}, b"", httpx.HTTPStatusError),
        (200, {}, b'{"cik": 456, "facts": {}}', ValueError),
        (200, {}, b"<html>Blocked</html>", ValueError),
    ],
)
def test_rejected_responses_leave_no_snapshot(
    tmp_path: Path,
    status: int,
    headers: dict[str, str],
    body: bytes,
    error: type[Exception],
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.sec.gov"
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))

    with httpx.Client(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        with pytest.raises(error):
            ingest(
                tmp_path,
                load_catalog()[SOURCE_ID],
                "123",
                "QuantFlux qa@example.com",
                client,
            )
    assert latest_snapshot(tmp_path) is None
    assert not (tmp_path / "raw").exists()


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
