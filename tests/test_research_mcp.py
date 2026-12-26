import asyncio
import hashlib
import json
import sys
from pathlib import Path

import httpx
from ingest_fixtures import SEC_ENV
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from quantflux_research import ingest
from quantflux_research.registry import load_catalog
from quantflux_research.store import SOURCE_ID, SUBMISSIONS_ID


def test_catalog_over_stdio(tmp_path: Path) -> None:
    async def exercise_server() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "quantflux_research.server"],
            cwd=tmp_path,
            env={"QUANTFLUX_LAKE": str(tmp_path / "lake")},
        )
        async with stdio_client(params) as (reader, writer):  # noqa: SIM117
            async with ClientSession(
                reader, writer, read_timeout_seconds=15
            ) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert {tool.name for tool in tools} == {
                    "list_sources",
                    "describe_dataset",
                    "list_caveats",
                    "get_fundamentals",
                    "get_provenance",
                    "get_regime",
                    "get_insider_activity",
                    "get_crowding",
                    "get_insider_event_returns",
                    "get_prices",
                    "screen_stocks",
                    "backtest",
                    "evaluate_signal",
                }
                assert all(
                    tool.annotations and tool.annotations.read_only_hint
                    for tool in tools
                )

                listing = await session.call_tool("list_sources")
                assert not listing.is_error
                assert listing.structured_content is not None
                datasets = listing.structured_content["result"]
                assert [item["source"]["id"] for item in datasets] == [
                    "alpaca-stocks-daily",
                    "fred-baa10y",
                    "fred-nfci",
                    "fred-vixcls",
                    "massive-dividends",
                    "massive-splits",
                    "massive-stocks-daily",
                    "ofr-fsi",
                    SOURCE_ID,
                    "sec-fails-to-deliver",
                    "sec-form13f",
                    "sec-insider-transactions",
                    SUBMISSIONS_ID,
                ]
                dataset = datasets[8]
                assert dataset["source"]["id"] == "sec-companyfacts"
                assert dataset["loaded"] is False
                assert dataset["retrieved_at"] is None
                assert dataset["raw_sha256"] is None
                assert dataset["dataset_version"] is None

                for tool_name in ("describe_dataset", "list_caveats"):
                    result = await session.call_tool(
                        tool_name, {"source_id": "sec-companyfacts"}
                    )
                    assert not result.is_error
                    assert result.structured_content == dataset

                unknown = await session.call_tool(
                    "describe_dataset", {"source_id": "unknown"}
                )
                assert unknown.is_error

                accessions = [f"0000000123-25-00000{n}" for n in range(1, 4)]
                facts = [
                    {"accn": accession, "val": value, "end": "2024-12-31"}
                    for accession, value in zip(
                        accessions, [100, 120, 999], strict=True
                    )
                ]
                old_accession = "0000000123-24-000001"
                facts.append({"accn": old_accession, "val": 80, "end": "2023-12-31"})
                archive_name = "CIK0000000123-submissions-001.json"
                archive_raw = json.dumps(
                    {
                        "accessionNumber": [old_accession],
                        "acceptanceDateTime": ["2024-02-01T14:00:00Z"],
                    }
                ).encode()
                units = {"USD": facts}
                companyfacts = {
                    "cik": 123,
                    "facts": {"us-gaap": {"Assets": {"units": units}}},
                }
                raw = (json.dumps(companyfacts, indent=2) + "\n").encode()
                submissions = json.dumps(
                    {
                        "cik": "0000000123",
                        "filings": {
                            "files": [{"name": archive_name}],
                            "recent": {
                                "accessionNumber": accessions[:2],
                                "acceptanceDateTime": [
                                    "2025-02-01T09:00:00-05:00",
                                    "2025-03-01T14:00:00Z",
                                ],
                            },
                        },
                    }
                ).encode()
                url = "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000123.json"

                def respond(request: httpx.Request) -> httpx.Response:
                    assert request.headers["User-Agent"] == "QuantFlux qa@example.com"
                    if str(request.url) == url:
                        return httpx.Response(200, stream=httpx.ByteStream(raw))
                    if request.url.path == f"/submissions/{archive_name}":
                        return httpx.Response(200, stream=httpx.ByteStream(archive_raw))
                    assert request.url.path == "/submissions/CIK0000000123.json"
                    return httpx.Response(200, stream=httpx.ByteStream(submissions))

                with httpx.Client(transport=httpx.MockTransport(respond)) as client:
                    root = tmp_path / "lake"
                    snapshot = ingest.load(
                        root,
                        load_catalog()[SOURCE_ID],
                        {"cik": "123"},
                        client,
                        env=SEC_ENV,
                    )
                    ingest.load(
                        root,
                        load_catalog()[SOURCE_ID],
                        {"cik": "123"},
                        client,
                        env=SEC_ENV,
                    )

                digest = hashlib.sha256(raw).hexdigest()
                assert list((root / "raw").iterdir()) == [root / "raw" / digest]
                assert (root / "raw" / digest).read_bytes() == raw
                assert len(list((root / "manifests" / SOURCE_ID).glob("*.json"))) == 2

                refreshed = await session.call_tool(
                    "describe_dataset", {"source_id": SOURCE_ID}
                )
                assert not refreshed.is_error
                assert refreshed.structured_content is not None
                assert refreshed.structured_content["loaded"] is True
                assert refreshed.structured_content["snapshot_url"] == url
                assert refreshed.structured_content["cik"] == "0000000123"
                assert refreshed.structured_content["raw_sha256"] == digest
                assert refreshed.structured_content["retrieved_at"].endswith("Z")
                assert (
                    refreshed.structured_content["dataset_version"]
                    > snapshot.dataset_version
                )

                request = {
                    "cik": "123",
                    "taxonomy": "us-gaap",
                    "concept": "Assets",
                    "unit": "USD",
                    "period_start": "2024-01-01",
                    "period_end": "2024-12-31",
                    "as_of": "2025-02-01T14:00:00Z",
                    "revision": "latest_as_of",
                }
                missing = await session.call_tool("get_fundamentals", request)
                assert missing.is_error

                with httpx.Client(transport=httpx.MockTransport(respond)) as client:
                    filing_snapshot = ingest.load(
                        root,
                        load_catalog()[SUBMISSIONS_ID],
                        {"cik": "123"},
                        client,
                        env=SEC_ENV,
                    )

                result = await session.call_tool("get_fundamentals", request)
                assert not result.is_error
                assert result.structured_content is not None
                data = result.structured_content
                assert data["rows"] == [
                    {
                        "accession": accessions[0],
                        "period_start": None,
                        "period_end": "2024-12-31",
                        "value": "100",
                        "available_at": "2025-02-01T14:00:00Z",
                    }
                ]
                assert data["excluded_without_acceptance"] == 1
                assert data["companyfacts"]["raw_sha256"] == digest
                assert (
                    data["submissions"]["dataset_version"]
                    == filing_snapshot.dataset_version
                )

                pinned = {
                    **request,
                    "companyfacts_version": snapshot.dataset_version,
                    "submissions_version": filing_snapshot.dataset_version,
                }
                replayed = await session.call_tool("get_fundamentals", pinned)
                assert not replayed.is_error
                assert replayed.structured_content is not None
                assert replayed.structured_content["rows"] == data["rows"]
                result_id = data["result_id"]
                assert replayed.structured_content["result_id"] != result_id
                recorded = json.loads(
                    (root / "results" / f"{result_id}.json").read_bytes()
                )
                assert recorded["tool"] == "get_fundamentals"
                assert recorded["result"]["rows"] == data["rows"]
                assert recorded["result"]["companyfacts"]["raw_sha256"] == digest
                same = await session.call_tool("get_fundamentals", request)
                assert same.structured_content["result_id"] == result_id
                assert (
                    replayed.structured_content["companyfacts"]["dataset_version"]
                    == snapshot.dataset_version
                )

                archive_query = await session.call_tool(
                    "get_fundamentals", {**pinned, "period_start": "2023-01-01"}
                )
                assert not archive_query.is_error
                assert archive_query.structured_content is not None
                assert (
                    archive_query.structured_content["rows"][0]["accession"]
                    == old_accession
                )
                archive = archive_query.structured_content["submissions"]["archives"][0]
                assert archive["source_url"].endswith(archive_name)
                assert archive["raw_sha256"] == hashlib.sha256(archive_raw).hexdigest()
                assert (
                    root / "raw" / archive["raw_sha256"]
                ).read_bytes() == archive_raw

                provenance = await session.call_tool(
                    "get_provenance",
                    {
                        "source_id": SUBMISSIONS_ID,
                        "dataset_version": filing_snapshot.dataset_version,
                    },
                )
                assert not provenance.is_error
                assert provenance.structured_content == data["submissions"]

                wrong_source = await session.call_tool(
                    "get_provenance",
                    {
                        "source_id": SOURCE_ID,
                        "dataset_version": filing_snapshot.dataset_version,
                    },
                )
                assert wrong_source.is_error

                wrong_cik = await session.call_tool(
                    "get_fundamentals", {**pinned, "cik": "456"}
                )
                assert wrong_cik.is_error

                for revision, value in [
                    ("first_filed", "100"),
                    ("latest_as_of", "120"),
                ]:
                    result = await session.call_tool(
                        "get_fundamentals",
                        {
                            **request,
                            "as_of": "2025-03-01T14:00:00Z",
                            "revision": revision,
                        },
                    )
                    assert not result.is_error
                    assert result.structured_content is not None
                    assert result.structured_content["rows"][0]["value"] == value

                result = await session.call_tool(
                    "get_fundamentals", {**request, "as_of": "2025-02-01T13:59:59Z"}
                )
                assert not result.is_error
                assert result.structured_content is not None
                assert result.structured_content["rows"] == []

                result = await session.call_tool(
                    "get_fundamentals", {**request, "as_of": "2025-02-01T14:00:00"}
                )
                assert result.is_error

    asyncio.run(exercise_server())
