"""Read-only stdio MCP server for market research."""

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from quantflux_research.registry import Source, load_catalog


class DatasetDescription(BaseModel):
    source: Source
    loaded: bool = False
    retrieved_at: None = None
    raw_sha256: None = None
    dataset_version: None = None


def create_server() -> FastMCP:
    sources = load_catalog()
    server = FastMCP("quantflux-research")
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @server.tool(annotations=read_only)
    def list_sources() -> list[DatasetDescription]:
        """List reviewed source declarations and their current load status."""
        return [DatasetDescription(source=source) for source in sources.values()]

    @server.tool(annotations=read_only)
    def describe_dataset(source_id: str) -> DatasetDescription:
        """Show a source's row grain, access rules, and provenance availability."""
        source = sources.get(source_id)
        if source is None:
            raise ValueError("Unknown source ID. Call list_sources for available IDs.")
        return DatasetDescription(source=source)

    @server.tool(annotations=read_only)
    def list_caveats(source_id: str) -> DatasetDescription:
        """Show interpretation caveats with their source declaration and load status."""
        return describe_dataset(source_id)

    return server


def main() -> None:
    create_server().run(transport="stdio")


if __name__ == "__main__":
    main()
