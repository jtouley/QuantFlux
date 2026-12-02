"""Read-only stdio MCP server for market research."""

from datetime import datetime
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, HttpUrl

from quantflux_research.registry import Source, load_catalog
from quantflux_research.store import SOURCE_ID, lake_root, latest_snapshot


class DatasetDescription(BaseModel):
    source: Source
    loaded: bool = False
    retrieved_at: datetime | None = None
    raw_sha256: str | None = None
    dataset_version: str | None = None
    snapshot_url: HttpUrl | None = None
    cik: str | None = None


def create_server(root: Path | None = None) -> FastMCP:
    root = lake_root() if root is None else root
    sources = load_catalog()
    server = FastMCP("quantflux-research")
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @server.tool(annotations=read_only)
    def list_sources() -> list[DatasetDescription]:
        """List reviewed source declarations and their current load status."""
        return [describe_dataset(source_id) for source_id in sources]

    @server.tool(annotations=read_only)
    def describe_dataset(source_id: str) -> DatasetDescription:
        """Show a source's row grain, access rules, and provenance availability."""
        source = sources.get(source_id)
        if source is None:
            raise ValueError("Unknown source ID. Call list_sources for available IDs.")
        snapshot = latest_snapshot(root) if source_id == SOURCE_ID else None
        if snapshot is None:
            return DatasetDescription(source=source)
        return DatasetDescription(
            source=source,
            loaded=True,
            retrieved_at=snapshot.retrieved_at,
            raw_sha256=snapshot.raw_sha256,
            dataset_version=snapshot.dataset_version,
            snapshot_url=snapshot.source_url,
            cik=snapshot.cik,
        )

    @server.tool(annotations=read_only)
    def list_caveats(source_id: str) -> DatasetDescription:
        """Show interpretation caveats with their source declaration and load status."""
        return describe_dataset(source_id)

    return server


def main() -> None:
    create_server().run(transport="stdio")


if __name__ == "__main__":
    main()
