import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_catalog_over_stdio(tmp_path: Path) -> None:
    async def exercise_server() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "quantflux_research.server"],
            cwd=tmp_path,
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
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

    asyncio.run(exercise_server())
