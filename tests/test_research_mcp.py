import asyncio
import hashlib
import sys
from datetime import timedelta
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from quantflux_research.registry import load_catalog
from quantflux_research.sec import ingest
from quantflux_research.store import SOURCE_ID


def test_catalog_over_stdio(tmp_path: Path) -> None:
    async def exercise_server() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "quantflux_research.server"],
            cwd=tmp_path,
            env={"QUANTFLUX_LAKE": str(tmp_path / "lake")},
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(
                reader, writer, read_timeout_seconds=timedelta(seconds=15)
            ) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert {tool.name for tool in tools} == {
                    "list_sources",
                    "describe_dataset",
                    "list_caveats",
                }
                assert all(
                    tool.annotations and tool.annotations.readOnlyHint for tool in tools
                )

                listing = await session.call_tool("list_sources")
                assert not listing.isError
                assert listing.structuredContent is not None
                datasets = listing.structuredContent["result"]
                assert len(datasets) == 1
                dataset = datasets[0]
                assert dataset["source"]["id"] == "sec-companyfacts"
                assert dataset["loaded"] is False
                assert dataset["retrieved_at"] is None
                assert dataset["raw_sha256"] is None
                assert dataset["dataset_version"] is None

                for tool_name in ("describe_dataset", "list_caveats"):
                    result = await session.call_tool(
                        tool_name, {"source_id": "sec-companyfacts"}
                    )
                    assert not result.isError
                    assert result.structuredContent == dataset

                unknown = await session.call_tool(
                    "describe_dataset", {"source_id": "unknown"}
                )
                assert unknown.isError

                raw = b'{ "cik": 123, "facts": {} }\n'
                url = "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000123.json"

                def company_facts(request: httpx.Request) -> httpx.Response:
                    assert str(request.url) == url
                    assert request.headers["User-Agent"] == "QuantFlux qa@example.com"
                    return httpx.Response(200, stream=httpx.ByteStream(raw))

                with httpx.Client(
                    transport=httpx.MockTransport(company_facts)
                ) as client:
                    root = tmp_path / "lake"
                    snapshot = ingest(
                        root,
                        load_catalog()[SOURCE_ID],
                        "123",
                        "QuantFlux qa@example.com",
                        client,
                    )
                    ingest(
                        root,
                        load_catalog()[SOURCE_ID],
                        "123",
                        "QuantFlux qa@example.com",
                        client,
                    )

                digest = hashlib.sha256(raw).hexdigest()
                assert list((root / "raw").iterdir()) == [root / "raw" / digest]
                assert (root / "raw" / digest).read_bytes() == raw
                assert len(list((root / "manifests" / SOURCE_ID).glob("*.json"))) == 2

                refreshed = await session.call_tool(
                    "describe_dataset", {"source_id": SOURCE_ID}
                )
                assert not refreshed.isError
                assert refreshed.structuredContent is not None
                assert refreshed.structuredContent["loaded"] is True
                assert refreshed.structuredContent["snapshot_url"] == url
                assert refreshed.structuredContent["cik"] == "0000000123"
                assert refreshed.structuredContent["raw_sha256"] == digest
                assert refreshed.structuredContent["retrieved_at"].endswith("Z")
                assert (
                    refreshed.structuredContent["dataset_version"]
                    > snapshot.dataset_version
                )

    asyncio.run(exercise_server())
