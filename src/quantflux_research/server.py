"""Read-only stdio MCP server for market research."""

import functools
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from covenant.lake.sources import adapter_type, refuse_barred
from covenant.lake.store import manifest_by_version, manifests
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import AwareDatetime, BaseModel, Field, HttpUrl

from quantflux_research.backtest import BacktestReport, load_tester, strategies_dir
from quantflux_research.evaluate import EvaluationReport, Request
from quantflux_research.evaluate import run as run_evaluation
from quantflux_research.features import feature_list
from quantflux_research.fundamentals import (
    FundamentalsResult,
    Revision,
    query_fundamentals,
)
from quantflux_research.project import lake_root
from quantflux_research.query import (
    MetricResult,
    ScreenCondition,
    ScreenRank,
    ScreenResult,
    load_metrics,
    run_metric,
    run_screen,
    screen_measures,
)
from quantflux_research.regime import RegimeResult, load_rule, query_regime
from quantflux_research.registry import Source, load_catalog
from quantflux_research.results import record_result
from quantflux_research.status import source_status

SCREEN_STOCKS = """Find or rank tickers by point-in-time measures.

Each condition is a measure from the list below, an operator (=, !=, <, >, <=,
>=) and a number, over the trailing `days` before as_of (default 90, at most
730); a symbol passes when all hold. rank_by orders the symbols that passed by
one measure, highest or lowest first; without it they come in symbol order.
Give conditions, rank_by or both. limit is 50 unless given, at most 500.

The answer counts the symbols considered, passed, failed and left out. One with
a missing value is left out and counted, never passed. Read newest_row: data
that stops well before as_of leaves most of the window empty. 13F crowding is
not here: it is counted per report quarter, so ask get_crowding, one ticker at a time.
A passing symbol is a place to look, not a signal. Recorded under result_id.

Measures:
"""


EVALUATE_SIGNAL = """Judge a feature's ranking before any portfolio is built.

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

Features, with their params:
"""


class DatasetDescription(BaseModel):
    source: Source
    loaded: bool = False
    retrieved_at: datetime | None = None
    raw_sha256: str | None = None
    dataset_version: str | None = None
    snapshot_url: HttpUrl | None = None
    cik: str | None = None
    periods: list[str] | None = None
    overdue: str | None = Field(
        default=None,
        description="Why this copy is older than the source's refresh allows. Say so "
        "when you use it. It judges the copy, not the publisher.",
    )
    load_problems: list[str] = Field(
        default_factory=list,
        description="Loads that were refused or did not finish; none of them is used.",
    )


def _not_future(as_of: datetime | None) -> datetime:
    now = datetime.now(UTC)
    if as_of is not None and as_of > now:
        raise ValueError("as_of cannot be in the future")
    return now if as_of is None else as_of


def _ticker(symbol: str) -> str:
    """Upper case, unless the case is mixed: BACpK is a preferred share's ticker."""
    symbol = symbol.strip()
    return symbol.upper() if symbol.islower() else symbol


def _read_regime(
    root: Path, sources: dict[str, Source], as_of: datetime | None
) -> RegimeResult:
    rule = load_rule()
    refuse_barred(sources[c.source_id] for c in rule.components)
    now = datetime.now(UTC)
    result = query_regime(root, as_of or now, now, rule)
    # The gate reads records named get_regime. A reading of the past, chosen by the
    # caller, would let a calm yesterday stand in for a stressed today.
    name = "get_regime" if as_of is None else "get_regime_history"
    result_id = record_result(root, name, result.model_dump(mode="json"))
    return result.model_copy(update={"result_id": result_id})


def _one_security(cusip: str | None, ticker: str | None) -> tuple[str, bool]:
    """What was asked about, and whether it is a ticker."""
    if cusip is not None and ticker is None:
        return cusip.strip().upper(), False
    if ticker is not None and cusip is None:
        return ticker, True
    raise ValueError("Give a ticker or a CUSIP, one of the two")


def _guarded(
    lock: AbstractContextManager[Any],
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """What every tool here is wrapped in.

    Tools run one at a time: the SDK gives each call a thread of its own, and they
    share memory, DuckDB and the result files. A refusal's own words reach the
    assistant: the SDK masks all but ToolError.
    """

    def wrap(tool: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(tool)
        def run(*args: Any, **kwargs: Any) -> Any:
            try:
                with lock:
                    return tool(*args, **kwargs)
            except (ValueError, OSError) as exc:
                raise ToolError(str(exc)) from exc

        return run

    return wrap


def create_server(root: Path | None = None) -> MCPServer:
    root = lake_root() if root is None else root
    sources = load_catalog()
    server = MCPServer("quantflux-research")
    # Reentrant: a tool may call another of them.
    guarded = _guarded(threading.RLock())
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @server.tool(annotations=read_only)
    @guarded
    def list_sources() -> list[DatasetDescription]:
        """List reviewed source declarations and their current load status."""
        return [describe_dataset(source_id) for source_id in sources]

    @server.tool(annotations=read_only)
    @guarded
    def describe_dataset(source_id: str) -> DatasetDescription:
        """Show a source's row grain, access rules, and provenance availability."""
        source = sources.get(source_id)
        if source is None:
            raise ValueError("Unknown source ID. Call list_sources for available IDs.")
        loads = list(manifests(root, source_id, adapter_type(source).manifest))
        if not loads:
            return DatasetDescription(source=source)
        newest = loads[-1]
        state = source_status(root, source, datetime.now(UTC))
        periods = {load.period for load in loads if hasattr(load, "period")}
        return DatasetDescription(
            source=source,
            loaded=True,
            retrieved_at=newest.retrieved_at,
            raw_sha256=newest.raw_sha256,
            dataset_version=newest.dataset_version,
            snapshot_url=newest.source_url,
            cik=getattr(newest, "cik", None),
            periods=sorted(periods) or None,
            overdue=state.overdue,
            load_problems=list(state.problems),
        )

    @server.tool(annotations=read_only)
    @guarded
    def list_caveats(source_id: str) -> DatasetDescription:
        """Show interpretation caveats with their source declaration and load status."""
        return describe_dataset(source_id)

    @server.tool(annotations=read_only)
    @guarded
    def get_provenance(source_id: str, dataset_version: str) -> dict[str, Any]:
        """Look up an immutable manifest by catalog source ID and dataset version."""
        source = sources.get(source_id)
        if source is None:
            raise ValueError("Unknown source ID. Call list_sources for available IDs.")
        # A manifest names URLs, times and hashes only, never the data.
        model = adapter_type(source).manifest
        manifest = manifest_by_version(root, source_id, dataset_version, model)
        return manifest.model_dump(mode="json")

    @server.tool(annotations=read_only)
    @guarded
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
    @guarded
    def get_regime(as_of: AwareDatetime | None = None) -> RegimeResult:
        """Calm or stressed as of a cutoff (default now), from OFR's stress index.

        The index runs two business days behind; sessions_behind says how far. A
        label is a limit on risk, not a tested signal.
        Each component reports its value, percentile within its trailing
        history and provenance. The result is recorded under result_id, which
        an order proposal cites: the risk gate reads the regime from it. An answer
        about an as_of you give is history: the gate does not take it.
        """
        return _read_regime(root, sources, as_of)

    def metric_tool(
        metric_id: str,
        entity: str,
        as_of: datetime | None,
        window: int | None,
        group_by: list[str] | None,
    ) -> MetricResult:
        result = run_metric(
            root,
            metric_id,
            entity,
            _not_future(as_of),
            window,
            tuple(group_by or ()),
        )
        metric = load_metrics()[metric_id]
        result_id = record_result(root, metric.tool, result.model_dump(mode="json"))
        return result.model_copy(update={"result_id": result_id})

    @server.tool(annotations=read_only)
    @guarded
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
    @guarded
    def get_crowding(
        cusip: str | None = None,
        as_of: AwareDatetime | None = None,
        periods: int | None = None,
        ticker: str | None = None,
    ) -> MetricResult:
        """13F holder count, shares and value in one security, per report quarter.

        Ask by ticker or by CUSIP, one of the two. A company's CUSIP can change, and
        its holders then vanish from the old one without selling, so the answer combines
        every CUSIP proven to be the same security. `security` says which and why, and
        which others had the ticker and are left out: name both when you use the answer.
        Shares are blank where two CUSIPs' share counts cannot be compared.

        Covers the latest `periods` (default 4) quarters with filings available
        by as_of (default now), with the change from the quarter before. The
        answer is CSV with the SQL that ran, the method and caveats. provenance
        shows each source's newest file; the full answer is recorded under
        result_id.
        """
        asked, by_ticker = _one_security(cusip, ticker)
        now = _not_future(as_of)
        result = run_metric(root, "crowding", asked, now, periods, by_ticker=by_ticker)
        result_id = record_result(root, "get_crowding", result.model_dump(mode="json"))
        return result.model_copy(
            update={"result_id": result_id, "provenance": result.provenance.brief()}
        )

    @server.tool(annotations=read_only)
    @guarded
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
    @guarded
    def get_prices(
        symbol: str,
        start_date: date,
        end_date: date,
        as_of: AwareDatetime | None = None,
        limit: int | None = None,
        build_id: str | None = None,
    ) -> MetricResult:
        """Daily unadjusted close and total-return index of one symbol.

        Bars from start_date to end_date, both included, that were final by
        as_of (default now). Take returns from total_return_index; its level
        means nothing. At most `limit` rows (500 unless given, at most 2000):
        when `next` is set the answer is cut, and it gives the call for the
        rest, with the build_id that keeps every part on one version of the
        data. provenance shows each source's newest file; the full answer is
        recorded under result_id. Vendor data for the owner's private use.
        """
        result = run_metric(
            root,
            "price_history",
            _ticker(symbol),
            _not_future(as_of),
            limit,
            dates=(start_date, end_date),
            build_id=build_id,
        )
        result_id = record_result(root, "get_prices", result.model_dump(mode="json"))
        return result.model_copy(
            update={"result_id": result_id, "provenance": result.provenance.brief()}
        )

    @server.tool(
        annotations=read_only,
        description=SCREEN_STOCKS
        + "\n".join(f"- {name}: {text}" for name, text in screen_measures().items()),
    )
    @guarded
    def screen_stocks(
        conditions: list[ScreenCondition] | None = None,
        rank_by: ScreenRank | None = None,
        as_of: AwareDatetime | None = None,
        limit: int | None = None,
    ) -> ScreenResult:
        result = run_screen(
            root, tuple(conditions or ()), rank_by, _not_future(as_of), limit
        )
        result_id = record_result(root, "screen_stocks", result.model_dump(mode="json"))
        return result.model_copy(
            update={
                "result_id": result_id,
                "provenance": [p.brief() for p in result.provenance],
            }
        )

    @server.tool(annotations=read_only)
    @guarded
    def backtest(
        strategy_id: str,
        window: Literal["train", "validation"],
        against: str | None = None,
    ) -> BacktestReport:
        """Run a registered strategy over its train or validation window.

        Net of an assumed half-spread, slippage and taxes, against buy-and-hold of the
        strategy's benchmark, with block-bootstrap intervals and a Sharpe ratio
        deflated for every variant ever run. The sealed window is never run
        here: the owner freezes the strategy and scores it once from the CLI.
        `against` names a second registered strategy, such as the owner's own rule:
        rival then says whether this one beat it on the same days, and both bars.
        Recorded under result_id, which an order proposal cites.
        """
        tester = load_tester(root, strategies_dir(), strategy_id, against)
        report = tester.train() if window == "train" else tester.validation()
        result_id = record_result(root, "backtest", report.model_dump(mode="json"))
        return report.model_copy(update={"result_id": result_id})

    @server.tool(annotations=read_only, description=EVALUATE_SIGNAL + feature_list())
    @guarded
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
