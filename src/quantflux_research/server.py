"""Read-only stdio MCP server for market research."""

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, BaseModel, HttpUrl

from quantflux_research.fred import SeriesSnapshot, latest_series, series_by_version
from quantflux_research.fundamentals import (
    FundamentalsResult,
    Revision,
    query_fundamentals,
)
from quantflux_research.regime import RegimeResult, load_rule, query_regime
from quantflux_research.registry import Source, load_catalog
from quantflux_research.results import record_result
from quantflux_research.store import (
    Snapshot,
    lake_root,
    latest_snapshot,
    snapshot_by_version,
)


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
        if source.adapter == "fred":
            snapshot = latest_series(root, source_id, datetime.now(UTC))
        else:
            snapshot = latest_snapshot(root, source_id)
        if snapshot is None:
            return DatasetDescription(source=source)
        return DatasetDescription(
            source=source,
            loaded=True,
            retrieved_at=snapshot.retrieved_at,
            raw_sha256=snapshot.raw_sha256,
            dataset_version=snapshot.dataset_version,
            snapshot_url=snapshot.source_url,
            cik=getattr(snapshot, "cik", None),
        )

    @server.tool(annotations=read_only)
    def list_caveats(source_id: str) -> DatasetDescription:
        """Show interpretation caveats with their source declaration and load status."""
        return describe_dataset(source_id)

    @server.tool(annotations=read_only)
    def get_provenance(source_id: str, dataset_version: str) -> dict[str, Any]:
        """Look up an immutable manifest by catalog source ID and dataset version."""
        if source_id not in sources:
            raise ValueError("Unknown source ID. Call list_sources for available IDs.")
        manifest: Snapshot | SeriesSnapshot
        if sources[source_id].adapter == "fred":
            manifest = series_by_version(root, source_id, dataset_version)
        else:
            manifest = snapshot_by_version(root, source_id, dataset_version)
        return manifest.model_dump(mode="json")

    @server.tool(annotations=read_only)
    def get_fundamentals(
        cik: str,
        taxonomy: str,
        concept: str,
        unit: str,
        as_of: AwareDatetime,
        period_start: date,
        period_end: date,
        revision: Revision = "first_filed",
        companyfacts_version: str | None = None,
        submissions_version: str | None = None,
    ) -> FundamentalsResult:
        """Read one XBRL concept with a filing acceptance cutoff.

        The period window filters fiscal period end dates, inclusive. first_filed
        selects the earliest covered filing. latest_as_of selects the latest
        covered filing at or before as_of. Archive coverage can be incomplete.
        Supply both dataset versions from an earlier result to replay it.
        The result is recorded in the lake under result_id, which an order
        proposal cites as evidence.
        """
        result = query_fundamentals(
            root,
            cik=cik,
            taxonomy=taxonomy,
            concept=concept,
            unit=unit,
            as_of=as_of,
            period_start=period_start,
            period_end=period_end,
            revision=revision,
            companyfacts_version=companyfacts_version,
            submissions_version=submissions_version,
        )
        result_id = record_result(
            root, "get_fundamentals", result.model_dump(mode="json")
        )
        return result.model_copy(update={"result_id": result_id})

    @server.tool(annotations=read_only)
    def get_regime(as_of: AwareDatetime | None = None) -> RegimeResult:
        """Calm or stressed as of a cutoff (default now), from FRED stress gauges.

        Each component reports its value, percentile within its trailing
        history and provenance. The result is recorded under result_id, which
        an order proposal cites: the risk gate reads the regime from it.
        """
        now = datetime.now(UTC)
        result = query_regime(root, now if as_of is None else as_of, now, load_rule())
        result_id = record_result(root, "get_regime", result.model_dump(mode="json"))
        return result.model_copy(update={"result_id": result_id})

    return server


def main() -> None:
    create_server().run(transport="stdio")


if __name__ == "__main__":
    main()
