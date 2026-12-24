"""Read-only stdio MCP server for market research."""

import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, BaseModel, HttpUrl

from quantflux_research import vendor_json
from quantflux_research.backtest import (
    Backtester,
    BacktestReport,
    load_bars,
    load_strategy,
    strategies_dir,
)
from quantflux_research.evaluate import EvaluationReport, Request
from quantflux_research.evaluate import run as run_evaluation
from quantflux_research.fred import SeriesSnapshot, latest_series, series_by_version
from quantflux_research.fundamentals import (
    FundamentalsResult,
    Revision,
    query_fundamentals,
)
from quantflux_research.query import MetricResult, load_metrics, run_metric
from quantflux_research.regime import RegimeResult, load_rule, query_regime
from quantflux_research.registry import Source, load_catalog
from quantflux_research.results import record_result
from quantflux_research.sec_datasets import (
    DatasetFile,
    file_by_version,
    newest_per_period,
)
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
    periods: list[str] | None = None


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
        if source.adapter in ("sec_dataset", "massive", "alpaca"):
            files: list[DatasetFile] | list[vendor_json.JsonFile]
            if source.adapter == "sec_dataset":
                files = newest_per_period(root, source_id)
            else:
                files = vendor_json.newest_per_period(root, source_id)
            if not files:
                return DatasetDescription(source=source)
            newest = max(files, key=lambda f: f.dataset_version)
            return DatasetDescription(
                source=source,
                loaded=True,
                retrieved_at=newest.retrieved_at,
                raw_sha256=newest.raw_sha256,
                dataset_version=newest.dataset_version,
                snapshot_url=newest.source_url,
                periods=[f.period for f in files],
            )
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
        manifest: Snapshot | SeriesSnapshot | DatasetFile | vendor_json.JsonFile
        adapter = sources[source_id].adapter
        if adapter == "sec_dataset":
            manifest = file_by_version(root, source_id, dataset_version)
        elif adapter in ("massive", "alpaca"):
            # A manifest names URLs, times and hashes only, never the prices.
            manifest = vendor_json.file_by_version(root, source_id, dataset_version)
        elif adapter == "fred":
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

    def metric_tool(
        metric_id: str,
        entity: str,
        as_of: datetime | None,
        window: int | None,
        group_by: list[str] | None,
    ) -> MetricResult:
        now = datetime.now(UTC)
        if as_of is not None and as_of > now:
            raise ValueError("as_of cannot be in the future")
        result = run_metric(
            root,
            metric_id,
            entity,
            now if as_of is None else as_of,
            window,
            tuple(group_by or ()),
        )
        metric = load_metrics()[metric_id]
        result_id = record_result(root, metric.tool, result.model_dump(mode="json"))
        return result.model_copy(update={"result_id": result_id})

    @server.tool(annotations=read_only)
    def get_insider_activity(
        symbol: str,
        as_of: AwareDatetime | None = None,
        days: int | None = None,
        group_by: list[str] | None = None,
    ) -> MetricResult:
        """Form 4 open-market insider buying and selling in one issuer.

        Counts filings available in the `days` (default 90) before as_of
        (default now). group_by takes owner_role, transaction_code and
        is_10b5_1. The answer is CSV with the SQL that ran, the method, caveats
        and each raw file's hash; it is recorded under result_id.
        """
        return metric_tool(
            "insider_activity", symbol.strip().upper(), as_of, days, group_by
        )

    @server.tool(annotations=read_only)
    def get_crowding(
        cusip: str,
        as_of: AwareDatetime | None = None,
        periods: int | None = None,
    ) -> MetricResult:
        """13F holder count, shares and value in one CUSIP, per report quarter.

        Covers the latest `periods` (default 4) quarters with filings available
        by as_of (default now), with the change from the quarter before. The
        answer is CSV with the SQL that ran, the method, caveats and each raw
        file's hash; it is recorded under result_id.
        """
        return metric_tool("crowding", cusip.strip().upper(), as_of, periods, None)

    @server.tool(annotations=read_only)
    def get_insider_event_returns(
        direction: Literal["buy", "sell"],
        as_of: AwareDatetime | None = None,
        days: int | None = None,
        group_by: list[str] | None = None,
    ) -> MetricResult:
        """Abnormal returns after insider open-market buys or sells, pooled.

        Mean and standard error over 5, 21 and 63 trading days, entered at the
        next close after the filing was public, against the median stock.
        Pools cells of 30 or more events whose outcomes were known in the
        `days` (default 7300) before as_of (default now). group_by takes
        owner_role, size_bucket, plan and filing_year. Gross of costs; events
        cluster, so the error is understated. Recorded under result_id.
        """
        return metric_tool("insider_event_returns", direction, as_of, days, group_by)

    @server.tool(annotations=read_only)
    def backtest(
        strategy_id: str, window: Literal["train", "validation"]
    ) -> BacktestReport:
        """Run a registered strategy over its train or validation window.

        Net of half-spread plus slippage and taxes, against buy-and-hold of the
        strategy's benchmark, with block-bootstrap intervals and a Sharpe ratio
        deflated for every variant ever run. The sealed window is never run
        here: the owner freezes the strategy and scores it once from the CLI.
        """
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,63}", strategy_id):
            raise ValueError("Not a strategy id")
        strategy, sha = load_strategy(strategies_dir() / f"{strategy_id}.yaml")
        symbols = set(strategy.universe) | {strategy.research.benchmark}
        tester = Backtester(root, strategy, sha, load_bars(root, symbols))
        report = tester.train() if window == "train" else tester.validation()
        record_result(root, "backtest", report.model_dump(mode="json"))
        return report

    @server.tool(annotations=read_only)
    def evaluate_signal(
        feature: str | None = None,
        params: dict[str, Any] | None = None,
        strategy_id: str | None = None,
        start: date | None = None,
        end: date | None = None,
        universe_top: int | None = None,
        min_price: float = 5.0,
        symbols: list[str] | None = None,
        rebalance: Literal["daily", "weekly", "monthly"] | None = None,
        horizons: list[int] | None = None,
        quantiles: int = 5,
    ) -> EvaluationReport:
        """Judge a feature's ranking before any portfolio is built.

        On each rebalance close, ranks a point-in-time universe by the feature
        and reports, per horizon in trading days (default 5, 21, 63): the mean
        rank IC against forward returns entered at the next close, each
        quantile's mean return less the universe's, the top-minus-bottom
        spread, turnover and rank autocorrelation, with block-bootstrap
        intervals. The universe is the universe_top symbols by trailing dollar
        volume at min_price or more, recomputed each rebalance, or a fixed
        list of symbols. Give a feature with start and end, or a strategy_id
        to evaluate its variants (default its train window; its sealed period
        is refused). Gross of costs. Every test run is counted, and each
        verdict is Bonferroni adjusted for that count. Returns statistics
        only, never prices; recorded under result_id.
        """
        report = run_evaluation(
            root,
            Request(
                strategy_id=strategy_id,
                feature=feature,
                params=params,
                start=start,
                end=end,
                universe_top=universe_top,
                min_price=min_price,
                symbols=symbols,
                rebalance=rebalance,
                horizons=horizons,
                quantiles=quantiles,
            ),
        )
        result_id = record_result(
            root, "evaluate_signal", report.model_dump(mode="json")
        )
        return report.model_copy(update={"result_id": result_id})

    return server


def main() -> None:
    create_server().run(transport="stdio")


if __name__ == "__main__":
    main()
