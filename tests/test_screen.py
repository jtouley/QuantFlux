"""get_prices, screen_stocks and non-additive measures, on synthetic data only."""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from dataset_fixtures import NONDERIV, OWNER, SUBMISSION, store, tsv, zipped
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import ValidationError

from quantflux_research import vendor_json
from quantflux_research.build import build
from quantflux_research.contracts import load_contracts
from quantflux_research.features import FEATURES, Bars, FeatureContext
from quantflux_research.query import (
    Metric,
    MetricResult,
    ScreenCondition,
    ScreenRank,
    ScreenResult,
    SeveralEntities,
    _cell,
    check_one_declaration,
    load_metrics,
    measure_by_entity,
    run_metric,
    run_screen,
    unpinned_non_additive,
)
from quantflux_research.registry import load_catalog
from quantflux_research.server import create_server

CHECKOUT = Path(__file__).resolve().parents[1]
NEW_YORK = ZoneInfo("America/New_York")
NOW = datetime(2026, 7, 1, tzinfo=UTC)
DAYS = [date(2026, 3, 2) + timedelta(days=n) for n in range(12)]
DAYS = [day for day in DAYS if day.weekday() < 5]  # ten trading days
KNOWN = 6  # as_of is just after this day's close; later days are the future
AS_OF = datetime.combine(DAYS[KNOWN], time(16), NEW_YORK)


# Non-additive measures ---------------------------------------------------------


def _metric(metric_id: str, change: Callable[[dict], None] | None = None) -> Metric:
    path = CHECKOUT / "semantic" / "metrics" / f"{metric_id}.yaml"
    document = yaml.safe_load(path.read_text())
    if change is not None:
        change(document)
    return Metric.model_validate(document)


def _check(metric: Metric) -> None:
    metric.check(load_contracts()[metric.model])


def _trailing_days(document: dict) -> None:
    """The deliberate mistake: holdings filed in the last year, added together."""
    document["window"] = {"kind": "days", "default": 365, "maximum": 365}
    document.pop("compare_previous")
    # Following a security across CUSIPs needs quarters, and is not what this is about.
    document["entity"].pop("linked_cusips")
    document["measures"]["shares"].pop("per_share_basis")


def _filtered(op: str) -> Callable[[dict], None]:
    def change(document: dict) -> None:
        _trailing_days(document)
        document["filters"].append(
            {"column": "period_of_report", "op": op, "value": "2026-06-30"}
        )

    return change


def _optional_period(document: dict) -> None:
    _trailing_days(document)
    document["dimensions"] = ["period_of_report"]


@pytest.mark.parametrize(
    "change", [_trailing_days, _optional_period, _filtered(">="), _filtered("!=")]
)
def test_a_balance_is_never_added_across_quarters(change) -> None:
    wrong = _metric("crowding", change)
    assert unpinned_non_additive(wrong) == ["shares", "value_usd"]
    with pytest.raises(
        ValueError, match="crowding.shares would be added up across period_of_report"
    ):
        _check(wrong)


def test_a_balance_adds_up_within_one_quarter() -> None:
    _check(_metric("crowding"))
    _check(_metric("crowding", _filtered("=")))


def test_every_sum_says_whether_it_adds_up() -> None:
    def silent(document: dict) -> None:
        for key in ("non_additive", "non_additive_reason"):
            document["measures"]["shares"].pop(key)

    with pytest.raises(ValueError, match="crowding.shares adds rows up, so it says"):
        _check(_metric("crowding", silent))

    def denied(document: dict) -> None:
        _trailing_days(document)
        for name in ("shares", "value_usd"):
            document["measures"][name].pop("non_additive_reason")
            document["measures"][name]["non_additive"] = False

    denying = _metric("crowding", denied)
    _check(denying)  # alone it is consistent; beside the real metric it is not
    with pytest.raises(ValueError, match="another metric declares shares"):
        check_one_declaration({**load_metrics(), "zz_denying": denying})


@pytest.mark.parametrize(
    "said",
    [
        {"non_additive": "period_of_report"},
        {"non_additive": False, "non_additive_reason": "why"},
        {"non_additive": True, "non_additive_reason": "why"},
        {"non_additive": "", "non_additive_reason": "why"},
    ],
)
def test_a_declaration_names_a_column_and_a_reason(said: dict) -> None:
    def change(document: dict) -> None:
        document["measures"]["shares"] = {
            "agg": "sum",
            "column": "shares",
            "description": "x",
            **said,
        }

    with pytest.raises(ValidationError):
        _metric("crowding", change)


def test_a_declaration_names_a_real_column() -> None:
    def change(document: dict) -> None:
        document["measures"]["shares"]["non_additive"] = "quarter"

    with pytest.raises(ValueError, match="no column quarter"):
        _check(_metric("crowding", change))


@pytest.mark.parametrize(
    ("metric_id", "change", "message"),
    [
        (
            "price_history",
            lambda d: d["measures"]["unadjusted_close"].update(agg="max"),
            "reads every measure as stored",
        ),
        (
            "price_history",
            lambda d: d["window"].update(column="volume"),
            "one row per date",
        ),
        (
            "price_moves",
            lambda d: d.update(model="fct_insider_transactions"),
            "no column",
        ),
        (
            "crowding",
            lambda d: d["measures"]["shares"].update(agg="latest"),
            "a days window over one row per day",
        ),
        ("crowding", lambda d: d.update(screen=True), "a days window per symbol"),
    ],
)
def test_new_shapes_are_checked(metric_id: str, change, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _check(_metric(metric_id, change))


# Lakes -------------------------------------------------------------------------

# symbol -> close per day index; AAAA splits 2 for 1 on day 2.
CLOSES = {
    "AAAA": {i: (10.0 if i < 2 else 5.0) + 0.1 * i for i in range(10)},
    "BBBB": {i: 20.0 - i for i in range(10)},
    "CCCC": {i: 30.0 for i in range(10) if i != KNOWN},  # halted on the last day
    "DDDD": {i: 40.0 + i for i in range(3, 10)},  # listed on day 3
    "EEpA": {i: 25.0 for i in range(10)},
}
# (day filed, issuer CIK, symbol, code, shares, price)
TRADES = [
    (1, 1, "AAAA", "P", 1000, "10"),
    (1, 2, "BBBB", "S", 500, "20"),
    (1, 3, "CCCC", "P", 100, "30"),
    (2, 3, "CCCC", "P", 100, ""),  # no price reported: net_value is unknown
    (1, 4, "ZZZZ", "P", 10, "1"),  # no bars
    (1, 5, "NONE", "P", 900, "9"),
    (1, 6, "NONE", "P", 900, "9"),
    (1, 7, "NYSE: QQQQ", "P", 900, "9"),
    (KNOWN, 1, "AAAA", "S", 99_000, "10"),  # available at midnight, after AS_OF
    (KNOWN, 8, "YYYY", "P", 5, "1"),
    (KNOWN, 9, "XXXX", "P", 5, ""),  # its only trade has no price
]


def _bars(lake: Path, days: int) -> None:
    catalog = load_catalog()
    for index, day in enumerate(DAYS[:days]):
        opened = datetime.combine(day, time(0), NEW_YORK)
        results = [
            {
                "T": symbol,
                "o": closes[index],
                "h": closes[index] * 1.01,
                "l": closes[index] * 0.99,
                "c": closes[index],
                "v": 1000,
                "t": int(opened.timestamp() * 1000),
            }
            for symbol, closes in CLOSES.items()
            if index in closes
        ]
        page = json.dumps({"adjusted": False, "results": results}).encode()
        url = f"https://api.massive.com/v2/aggs/grouped/locale/us/market/stocks/{day}"
        vendor_json.save(
            lake,
            catalog["massive-stocks-daily"],
            day.isoformat(),
            [(url, page, NOW)],
            len(results),
        )
    split = {
        "id": "S1",
        "ticker": "AAAA",
        "execution_date": DAYS[2].isoformat(),
        "split_from": 1,
        "split_to": 2,
    }
    vendor_json.save(
        lake,
        catalog["massive-splits"],
        "snapshot",
        [
            (
                "https://api.massive.com/v3/reference/splits",
                json.dumps({"results": [split]}).encode(),
                NOW,
            )
        ],
        1,
    )


def _filings(lake: Path, trades: list[tuple]) -> None:
    subs, owners, lines = [], [], []
    for n, (index, cik, symbol, code, shares, price) in enumerate(trades):
        accession = f"0000000009-26-{n:06}"
        filed = DAYS[index].strftime("%d-%b-%Y").upper()
        subs.append([accession, filed, filed, "4", f"{cik:010}", "Co", symbol, "0"])
        owners.append([accession, f"{9000 + n:010}", "Owner", "Officer", ""])
        sign = "A" if code == "P" else "D"
        lines.append(
            [accession, str(n), "Common Stock", filed, "4", code, str(shares)]
            + [price, sign, str(shares), "D"]
        )
    archive = zipped(
        {
            "SUBMISSION.tsv": tsv(SUBMISSION, subs),
            "REPORTINGOWNER.tsv": tsv(OWNER, owners),
            "NONDERIV_TRANS.tsv": tsv(NONDERIV, lines),
        }
    )
    store(lake, "sec-insider-transactions", "2026q1_form345.zip", archive)


@pytest.fixture(scope="module")
def lake(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("screen")
    _bars(root, len(DAYS))
    _filings(root, TRADES)
    build(root, NOW)
    return root


@pytest.fixture(scope="module")
def past(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The same lake as it stood at AS_OF: nothing later was ever fetched."""
    root = tmp_path_factory.mktemp("past")
    _bars(root, KNOWN + 1)
    _filings(root, [t for t in TRADES if t[0] < KNOWN])
    build(root, NOW)
    return root


# get_prices --------------------------------------------------------------------


def _prices(lake: Path, symbol: str = "AAAA", **kwargs: Any) -> MetricResult:
    as_of = kwargs.pop("as_of", AS_OF)
    kwargs.setdefault("dates", (DAYS[0], DAYS[-1]))
    return run_metric(lake, "price_history", symbol, as_of, **kwargs)


def test_prices_are_point_in_time(lake: Path, past: Path) -> None:
    result = _prices(lake)
    rows = [line.split(",") for line in result.csv.splitlines()]
    assert rows[0] == ["day", "unadjusted_close", "total_return_index", "series_start"]
    assert [r[0] for r in rows[1:]] == [d.isoformat() for d in DAYS[: KNOWN + 1]]
    assert float(rows[3][1]) == pytest.approx(5.2)  # as traded, after the split
    # The holder's return across the split, from the index's ratio.
    assert float(rows[3][2]) / float(rows[1][2]) == pytest.approx(5.2 * 2 / 10)
    # Bars, and anything else, that came later change nothing.
    assert result.csv == _prices(past).csv
    # The last bar is final at 4 pm New York time, not a second before.
    before = _prices(lake, as_of=AS_OF - timedelta(seconds=1))
    assert before.row_count == KNOWN
    assert result.csv.startswith(before.csv)
    assert result.next is None and result.total_rows == result.row_count
    assert result.provenance.model == "fct_daily_bars"
    assert "AAAA" not in result.sql


def test_a_long_range_comes_in_parts(lake: Path, past: Path) -> None:
    whole = _prices(lake)
    first = _prices(lake, window=3)
    assert (first.row_count, first.total_rows) == (3, KNOWN + 1)
    build_id = first.provenance.build_id
    assert first.next is not None
    for part in (f"start_date={DAYS[2] + timedelta(days=1)}", build_id):
        assert part in first.next
    assert AS_OF.isoformat() in first.next
    rest = _prices(
        lake, dates=(DAYS[2] + timedelta(days=1), DAYS[-1]), build_id=build_id
    )
    assert first.csv + rest.csv.split("\n", 1)[1] == whole.csv
    # Another build's index has another level, so its rows never join this one's.
    with pytest.raises(ValueError, match="rebuilt since"):
        _prices(past, build_id=build_id)


@pytest.mark.parametrize(
    "bad",
    [
        {"symbol": "AAAA'; drop"},
        {"dates": (DAYS[3], DAYS[1])},
        {"dates": None},
        {"window": 0},
        {"window": 2001},
        {"group_by": ("volume",)},
        {"as_of": datetime(2026, 3, 9)},
    ],
)
def test_price_questions_are_checked(lake: Path, bad: dict) -> None:
    with pytest.raises(ValueError):
        _prices(lake, **bad)


def test_other_metrics_take_no_dates(lake: Path) -> None:
    with pytest.raises(ValueError, match="takes no dates"):
        run_metric(lake, "insider_activity", "AAAA", AS_OF, dates=(DAYS[0], DAYS[1]))


def test_small_numbers_keep_their_exponent() -> None:
    assert _cell(1.5e-10) == "1.5e-10"
    assert _cell(2.50) == "2.5"
    assert _cell(100) == "100"


# screen_stocks -----------------------------------------------------------------


def _condition(measure: str, op: str, value: float, **kwargs: Any) -> ScreenCondition:
    return ScreenCondition.model_validate(
        {"measure": measure, "op": op, "value": value, **kwargs}
    )


def _screen(lake: Path, *conditions: ScreenCondition, **kwargs: Any) -> ScreenResult:
    as_of = kwargs.pop("as_of", AS_OF)
    return run_screen(lake, conditions, kwargs.pop("rank_by", None), as_of, **kwargs)


def _symbols(result: ScreenResult) -> list[str]:
    return [line.split(",")[0] for line in result.csv.splitlines()[1:]]


def test_a_missing_value_never_passes(lake: Path) -> None:
    # CCCC has a line without a price, so its net value is not known: it passes
    # neither a condition nor its opposite.
    for op, passed in ((">", ["AAAA", "ZZZZ"]), ("<=", ["BBBB"])):
        result = _screen(lake, _condition("insider_activity.net_value", op, 0))
        assert _symbols(result) == passed
        assert result.considered == 6
        assert result.passed == len(passed)
        assert result.failed == 3 - len(passed)
        assert result.left_out == {"missing_value": 1, "not_one_stock": 2}
        assert result.missing_by_measure == {"insider_activity.net_value_90d": 1}
    # Its share count is complete.
    shares = _screen(lake, _condition("insider_activity.net_shares", ">", 0))
    assert _symbols(shares) == ["AAAA", "CCCC", "ZZZZ"]


def test_a_buyer_has_sold_nothing(lake: Path) -> None:
    result = _screen(lake, _condition("insider_activity.shares_sold", "=", 0))
    assert result.csv.splitlines()[1:] == ["AAAA,0", "CCCC,0", "ZZZZ,0"]
    assert result.left_out["missing_value"] == 0


def test_price_measures_are_read_at_the_market_days(lake: Path) -> None:
    result = _screen(lake, _condition("price_moves.total_return", ">", -1))
    rows = {
        line.split(",")[0]: float(line.split(",")[1])
        for line in result.csv.splitlines()[1:]
    }
    # The split is not a loss. CCCC has no bar on the last day and DDDD none on
    # the first, so neither has a return.
    assert rows == {
        "AAAA": pytest.approx(5.6 * 2 / 10 - 1),
        "BBBB": pytest.approx(14 / 20 - 1),
        "EEpA": pytest.approx(0),
    }
    assert result.left_out == {"missing_value": 2, "not_one_stock": 0}
    close = _screen(lake, _condition("price_moves.last_close", ">", 0))
    assert _symbols(close) == ["AAAA", "BBBB", "DDDD", "EEpA"]
    # One trading day in the window has no return, rather than a return of zero.
    one_day = _screen(lake, _condition("price_moves.total_return", "=", 0, days=1))
    assert (one_day.passed, one_day.considered) == (0, 4)


def test_conditions_join_and_rank(lake: Path) -> None:
    rank = ScreenRank(measure="price_moves.last_close")
    both = (
        _condition("insider_activity.net_shares", "!=", 0, days=30),
        _condition("price_moves.last_close", ">", 1),
    )
    result = _screen(lake, *both, rank_by=rank)
    assert result.columns == [
        "symbol",
        "insider_activity.net_shares_30d",
        "price_moves.last_close_90d",
    ]
    assert _symbols(result) == ["BBBB", "AAAA"]
    # Considered: every symbol either metric has a row for.
    assert result.considered == 8
    assert result.left_out == {"missing_value": 4, "not_one_stock": 2}
    assert result.missing_by_measure == {
        "insider_activity.net_shares_30d": 2,  # DDDD, EEpA
        "price_moves.last_close_90d": 2,  # CCCC, ZZZZ
    }
    lowest = ScreenRank(measure="price_moves.last_close", order="lowest")
    assert _symbols(_screen(lake, *both, rank_by=lowest)) == ["AAAA", "BBBB"]
    assert _symbols(_screen(lake, rank_by=rank)) == ["DDDD", "EEpA", "BBBB", "AAAA"]
    assert set(result.caveats) == set(result.method) - {"screen"}
    assert result.caveats["price_moves"] and result.caveats["insider_activity"]
    assert [p.model for p in result.provenance] == [
        "fct_insider_transactions",
        "fct_daily_bars",
    ]


def test_screens_are_point_in_time(lake: Path, past: Path) -> None:
    conditions = (
        _condition("insider_activity.net_shares", ">", 0),
        _condition("price_moves.total_return", ">", -1),
    )
    now, then = _screen(lake, *conditions), _screen(past, *conditions)
    skip = {"provenance"}
    assert now.model_dump(exclude=skip) == then.model_dump(exclude=skip)
    assert _symbols(now) == ["AAAA"]
    assert now.newest_row["price_moves_90d"] == AS_OF
    # Once the later sale is public, AAAA no longer passes.
    later = datetime.combine(DAYS[KNOWN] + timedelta(days=1), time(0), NEW_YORK)
    before = _screen(lake, *conditions, as_of=later - timedelta(seconds=1))
    after = _screen(lake, *conditions, as_of=later)
    assert (_symbols(before), _symbols(after)) == (["AAAA"], [])


def test_a_cut_screen_says_so(lake: Path) -> None:
    rank = ScreenRank(measure="price_moves.last_close")
    cut = _screen(lake, rank_by=rank, limit=2)
    assert (cut.row_count, cut.passed) == (2, 4)
    assert cut.next is not None and "first 2 of 4" in cut.next
    assert _screen(lake, rank_by=rank).next is None
    for limit in (0, 501):
        with pytest.raises(ValueError, match="limit must be"):
            _screen(lake, rank_by=rank, limit=limit)


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "OR 1=1"},
        {"value": float("nan")},
        {"value": True},
        {"value": "0; drop table x"},
        {"column": "signed_value"},
    ],
)
def test_conditions_are_typed(bad: dict) -> None:
    good = {"measure": "insider_activity.net_value", "op": ">", "value": 0}
    ScreenCondition.model_validate(good)
    with pytest.raises(ValidationError):
        ScreenCondition.model_validate({**good, **bad})


@pytest.mark.parametrize(
    "measure",
    [
        "net_value",
        "insider_activity.signed_value",
        'insider_activity.net_value" OR 1=1',
        "crowding.holders",  # counted per report quarter, not per trailing window
        "price_history.unadjusted_close",
    ],
)
def test_only_declared_measures_screen(lake: Path, measure: str) -> None:
    with pytest.raises(ValueError, match="not a measure a screen may use"):
        _screen(lake, _condition(measure, ">", 0))


def test_screen_windows_are_bounded(lake: Path) -> None:
    for days in (0, 731):
        with pytest.raises(ValueError, match="days must be"):
            _screen(lake, _condition("insider_activity.filings", ">", 0, days=days))
    with pytest.raises(ValueError, match="at least one condition"):
        _screen(lake)


# The tools ---------------------------------------------------------------------


def _call(lake: Path, tool: str, arguments: dict) -> Any:
    async def exercise() -> Any:
        async with create_connected_server_and_client_session(
            create_server(lake)._mcp_server
        ) as session:
            return await session.call_tool(tool, arguments)

    return asyncio.run(exercise())


PRICES = {
    "symbol": "aaaa",
    "start_date": DAYS[0].isoformat(),
    "end_date": DAYS[-1].isoformat(),
}
SCREEN = {
    "conditions": [{"measure": "insider_activity.net_value", "op": ">", "value": 0}],
    "rank_by": {"measure": "insider_activity.net_value"},
    "as_of": AS_OF.isoformat(),
}


def test_both_tools_over_mcp(lake: Path) -> None:
    prices = _call(lake, "get_prices", PRICES)
    assert not prices.isError
    body = prices.structuredContent
    assert body["row_count"] == len(DAYS)
    # The answer shows each source's newest file and counts the rest; the
    # recorded result lists every one.
    assert body["provenance"]["files_not_shown"] == {
        "massive-stocks-daily": len(DAYS) - 1
    }
    shown = body["provenance"]["sources"]["massive-stocks-daily"]
    assert len(shown) == 1
    assert {"source_url", "retrieved_at", "raw_sha256", "dataset_version"} <= set(
        shown[0]
    )
    recorded = json.loads((lake / "results" / f"{body['result_id']}.json").read_text())
    listed = recorded["result"]["provenance"]["sources"]["massive-stocks-daily"]
    assert len(listed) == len(DAYS)
    lower = _call(lake, "get_prices", {**PRICES, "symbol": "EEpA"})
    assert lower.structuredContent["row_count"] == len(DAYS)

    screen = _call(lake, "screen_stocks", SCREEN)
    assert not screen.isError
    assert screen.structuredContent["csv"].splitlines()[1:] == [
        "AAAA,10000",
        "ZZZZ,10",
    ]
    assert len(screen.structuredContent["result_id"]) == 64
    for tool, arguments in (("get_prices", PRICES), ("screen_stocks", SCREEN)):
        future = _call(lake, tool, {**arguments, "as_of": "2999-01-01T00:00:00Z"})
        assert future.isError and "future" in future.content[0].text


def test_the_licence_decides_on_every_call(lake: Path, monkeypatch) -> None:
    catalog = dict(load_catalog())
    catalog["massive-stocks-daily"] = catalog["massive-stocks-daily"].model_copy(
        update={"raw_to_model": False}
    )
    monkeypatch.setattr("quantflux_research.query.load_catalog", lambda: catalog)
    refused = _call(lake, "get_prices", PRICES)
    assert refused.isError
    assert "massive-stocks-daily, which may not be handed" in refused.content[0].text
    price = {"measure": "price_moves.last_close", "op": ">", "value": 0}
    screened = {**SCREEN, "conditions": [*SCREEN["conditions"], price]}
    assert _call(lake, "screen_stocks", screened).isError
    # Metrics on SEC data still answer.
    assert not _call(lake, "screen_stocks", SCREEN).isError
    assert not _call(lake, "get_insider_activity", {"symbol": "AAAA"}).isError


def test_a_symbol_of_several_issuers_has_no_answer(lake: Path) -> None:
    asked = {"symbol": "NONE", "as_of": AS_OF.isoformat()}
    refused = _call(lake, "get_insider_activity", asked)
    assert refused.isError and "not about one company" in refused.content[0].text


def test_insider_flow_never_reads_a_missing_value_as_zero(lake: Path) -> None:
    context = FeatureContext(bars=Bars({}), lake=lake)
    flow = FEATURES["insider_flow"](context, {"days": 90})
    last = DAYS[-1]
    assert flow("AAAA", DAYS[KNOWN]) == 10_000
    assert flow("EEEE", last) == 0  # nobody traded
    assert flow("XXXX", last) is None  # no price reported
    assert flow("NONE", last) is None  # two companies


@pytest.mark.parametrize("measure", ["net_value", "shares_bought", "filings"])
def test_every_entity_at_once_agrees_with_one_at_a_time(
    lake: Path, measure: str
) -> None:
    several = 0
    for day in (DAYS[0], DAYS[KNOWN], DAYS[-1]):
        as_of = datetime.combine(day, time(16), NEW_YORK)
        at_once = measure_by_entity(lake, "insider_activity", measure, as_of, 90)
        for symbol in ("AAAA", "EEEE", "XXXX", "ZZZZ", "NONE"):
            try:
                one = run_metric(lake, "insider_activity", symbol, as_of, 90)
            except SeveralEntities:
                several += 1
                assert at_once[symbol] is None
                continue
            row = one.csv.splitlines()[1].split(",")
            cell = dict(zip(one.columns, row, strict=True))
            if cell["transactions"] == "0":
                assert symbol not in at_once
            else:
                assert _cell(at_once[symbol]) == cell[measure]
    assert several
    with pytest.raises(ValueError, match="no measure"):
        measure_by_entity(lake, "insider_activity", "nope", AS_OF, 90)
    with pytest.raises(ValueError, match="days must be"):
        measure_by_entity(lake, "insider_activity", measure, AS_OF, 9999)


def test_measures_agree_with_the_single_symbol_tool(lake: Path) -> None:
    result = _screen(
        lake,
        _condition("insider_activity.net_shares", "!=", 0),
        _condition("insider_activity.filings", ">", 0),
    )
    for line in result.csv.splitlines()[1:]:
        symbol, net_shares, filings = line.split(",")
        one = run_metric(lake, "insider_activity", symbol, AS_OF)
        values = dict(zip(one.columns, one.csv.splitlines()[1].split(","), strict=True))
        assert (values["net_shares"], values["filings"]) == (net_shares, filings)
