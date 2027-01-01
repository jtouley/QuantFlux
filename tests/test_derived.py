"""Derived-output marts and the insider event study, on synthetic data only."""

import copy
import json
import statistics
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import pytest
import yaml
from contract_fixtures import table
from covenant.build.run import latest_build
from covenant.generate import Resolver, model_sql
from dataset_fixtures import NONDERIV, OWNER, SUBMISSION, store, tsv, zipped
from ingest_fixtures import saved
from pydantic import ValidationError

from quantflux_research.build import build
from quantflux_research.calendar import sessions
from quantflux_research.project import tables
from quantflux_research.query import (
    Measure,
    _measure,
    check_licence,
    run_metric,
)
from quantflux_research.registry import load_catalog

CHECKOUT = Path(__file__).resolve().parents[1]
NEW_YORK = ZoneInfo("America/New_York")
DAYS = sessions(date(2026, 3, 2), date(2026, 7, 31))[:80]
EVENTS = 35  # officer buys, one per symbol E00..E34: enough for a cell
SMALL = 29  # director buys on F00..F28: too few, so left out
LATE = 30  # ten percent owner buys on F00..F29, filed too late for a 63-bar outcome
JUMP = [0.05 + 0.01 * (i % 5) for i in range(EVENTS)]


def _mart() -> dict:
    path = CHECKOUT / "contracts" / "models" / "fct_insider_event_returns.odcs.yaml"
    return yaml.safe_load(path.read_text())


def _props(document: dict) -> list[dict]:
    return document["schema"][0]["properties"]


def _custom(document: dict, name: str) -> dict:
    return next(c for c in document["customProperties"] if c["property"] == name)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda d: _custom(d, "derivedOutput")["value"].update(minimumRows=5),
            "minimumRows of at least 10",
        ),
        (
            lambda d: _custom(d, "derivedOutput")["value"].pop("reviewed"),
            "reviewed date",
        ),
        (
            lambda d: d["customProperties"].remove(_custom(d, "grain")),
            "a served table with a grain",
        ),
        (
            lambda d: _props(d)[5]["customProperties"].clear(),
            "may be a single row's",
        ),
        (
            lambda d: _props(d)[5].update(
                customProperties=[
                    {"property": "from", "value": "int_abnormal_returns.abn_5"}
                ]
            ),
            "takes nothing",
        ),
        (
            lambda d: _props(d)[4].update(physicalType="DOUBLE", logicalType="number"),
            "not grouped by a number",
        ),
    ],
)
def test_derived_output_is_checked(change, message: str) -> None:
    document = _mart()
    table(document)
    broken = copy.deepcopy(document)
    change(broken)
    with pytest.raises(ValueError, match=message):
        table(broken)


def test_asof_join_is_checked() -> None:
    path = CHECKOUT / "contracts" / "models" / "int_insider_event_outcomes.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    contracts = tables()
    assert "asof left join" in model_sql(table(document), Resolver(contracts))
    broken = copy.deepcopy(document)
    broken["customProperties"][2]["value"].pop("key")
    with pytest.raises(ValueError, match="asofJoin is"):
        table(broken)
    broken = copy.deepcopy(document)
    broken["customProperties"][2]["value"]["after"] = "no_such_column"
    with pytest.raises(ValueError, match="no column no_such_column"):
        model_sql(table(broken), Resolver(contracts))


def test_licence_stops_at_derived_output(monkeypatch) -> None:
    catalog = dict(load_catalog())
    for source_id in ("massive-stocks-daily", "massive-splits", "massive-dividends"):
        catalog[source_id] = catalog[source_id].model_copy(
            update={"raw_to_model": False}
        )
    monkeypatch.setattr("quantflux_research.query.load_catalog", lambda: catalog)
    check_licence("fct_insider_event_returns")
    for model in ("int_insider_event_outcomes", "fct_daily_bars"):
        with pytest.raises(ValueError, match="may not be handed"):
            check_licence(model)


def test_pooled_measures_match_the_textbook() -> None:
    cells = [[0.1, -0.2, 0.05], [0.3, 0.0], [-0.1]]
    values = [v for cell in cells for v in cell]
    rows = [(sum(c), sum(v * v for v in c), len(c)) for c in cells]
    mean = Measure(agg="pooled_mean", column="s", count="n", description="m")
    error = Measure(
        agg="pooled_stderr", column="s", squares="q", count="n", description="e"
    )
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t (s DOUBLE, q DOUBLE, n BIGINT)")
        connection.executemany("INSERT INTO t VALUES (?, ?, ?)", rows)
        got = connection.execute(
            f"SELECT {_measure(mean, [])}, {_measure(error, [])} FROM t"  # noqa: S608
        ).fetchone()
    assert got is not None
    assert got[0] == pytest.approx(statistics.fmean(values))
    assert got[1] == pytest.approx(statistics.stdev(values) / len(values) ** 0.5)
    for bad in (
        {"agg": "pooled_mean", "column": "s", "description": "x"},
        {"agg": "pooled_stderr", "column": "s", "count": "n", "description": "x"},
        {"agg": "sum", "column": "s", "count": "n", "description": "x"},
        {
            "agg": "pooled_mean",
            "column": "s",
            "count": "n",
            "when": {"column": "n", "op": ">", "value": 1},
            "description": "x",
        },
    ):
        with pytest.raises(ValidationError):
            Measure.model_validate(bad)


# The event study, end to end ---------------------------------------------------


def _close(symbol: str, index: int) -> float:
    if symbol.startswith("E") and index >= 10:
        return 10 * (1 + JUMP[int(symbol[1:])])
    return 10.0


def _bars(lake: Path) -> None:
    source = load_catalog()["massive-stocks-daily"]
    symbols = [f"E{i:02}" for i in range(EVENTS)] + [f"F{i:02}" for i in range(40)]
    for index, day in enumerate(DAYS):
        start = datetime.combine(day, time(0), NEW_YORK)
        results = [
            {
                "T": s,
                "o": _close(s, index),
                "h": _close(s, index) * 1.01,
                "l": _close(s, index) * 0.99,
                "c": _close(s, index),
                "v": 1000,
                "vw": _close(s, index),
                "n": 10,
                "t": int(start.timestamp() * 1000),
            }
            for s in symbols
        ]
        page = json.dumps({"adjusted": False, "results": results}).encode()
        url = f"https://api.massive.com/v2/aggs/grouped/locale/us/market/stocks/{day}"
        saved(lake, source, day.isoformat(), [(url, page, NOW)], len(results))


def _filings(lake: Path) -> None:
    subs, owners, lines = [], [], []
    plan = [(f"E{i:02}", "Officer", 100_000) for i in range(EVENTS)]
    plan += [(f"F{i:02}", "Director", 1_000) for i in range(SMALL)]
    plan += [(f"F{i:02}", "TenPercentOwner", 1_000) for i in range(LATE)]
    for n, (symbol, role, shares) in enumerate(plan):
        day = DAYS[30 if role == "TenPercentOwner" else 3]
        filed = day.strftime("%d-%b-%Y").upper()
        accession = f"0000000009-26-{n:06}"
        subs.append([accession, filed, filed, "4", f"{n:010}", "Co", symbol, "0"])
        owners.append([accession, f"{9000 + n:010}", "Owner", role, "Title"])
        lines.append(
            [accession, str(n), "Common Stock", filed, "4", "P", str(shares)]
            + ["11", "A", str(shares), "D"]
        )
    archive = zipped(
        {
            "SUBMISSION.tsv": tsv(SUBMISSION, subs),
            "REPORTINGOWNER.tsv": tsv(OWNER, owners),
            "NONDERIV_TRANS.tsv": tsv(NONDERIV, lines),
        }
    )
    store(lake, "sec-insider-transactions", "2026q1_form345.zip", archive)


NOW = datetime(2026, 7, 1, tzinfo=UTC)


@pytest.fixture(scope="module")
def lake(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("events")
    _bars(root)
    _filings(root)
    build(root, NOW)
    return root


def test_event_returns_pool_only_large_cells(lake: Path) -> None:
    result = run_metric(
        lake, "insider_event_returns", "buy", NOW, group_by=("owner_role",)
    )
    assert result.columns[:3] == ["owner_role", "events", "mean_abn_5"]
    rows = [line.split(",") for line in result.csv.splitlines()[1:]]
    # 29 director buys make too small a cell: they are not in the mart at all. Nor
    # are the 30 late ones, whose 63 bars have not all traded.
    assert [r[0] for r in rows] == ["officer"]
    officer = dict(zip(result.columns, rows[0], strict=True))
    assert int(officer["events"]) == EVENTS
    # Entered at the close after the first trading day after the filing,
    # the jump at bar 10 is inside every horizon; the median stock is flat.
    for horizon in (5, 21, 63):
        assert float(officer[f"mean_abn_{horizon}"]) == pytest.approx(
            statistics.fmean(JUMP)
        )
        assert float(officer[f"se_abn_{horizon}"]) == pytest.approx(
            statistics.stdev(JUMP) / EVENTS**0.5
        )
    assert result.provenance.model == "fct_insider_event_returns"


def test_no_abnormal_return_without_a_forward_return(lake: Path) -> None:
    built = latest_build(lake)
    assert built is not None
    horizons = (5, 21, 63)
    counts = ", ".join(
        f"count(*) FILTER (WHERE r.ret_{n} IS NULL), "
        f"count(*) FILTER (WHERE (a.abn_{n} IS NULL) <> (r.ret_{n} IS NULL))"
        for n in horizons
    )
    with duckdb.connect(str(built[1]), read_only=True) as connection:
        got = connection.execute(
            f"SELECT {counts} FROM intermediate.int_abnormal_returns AS a "  # noqa: S608
            "JOIN intermediate.int_forward_returns AS r USING (symbol, day)"
        ).fetchone()
    assert got is not None
    # Every symbol's last 6, 22 and 64 bars have no outcome yet.
    symbols = EVENTS + 40
    assert got[0::2] == tuple(symbols * (n + 1) for n in horizons)
    assert got[1::2] == (0, 0, 0)


def test_outcomes_wait_until_known(lake: Path) -> None:
    # The 63-bar outcome of an entry at bar 5 is known at bar 68's close.
    known = datetime.combine(DAYS[68], time(16), NEW_YORK)

    def events(as_of: datetime) -> str:
        result = run_metric(lake, "insider_event_returns", "buy", as_of)
        return result.csv.splitlines()[1].split(",")[0]

    assert events(known - timedelta(seconds=1)) == ""  # nothing pooled yet
    assert events(known) == str(EVENTS)


def test_insider_dollar_values_are_added_as_exact_decimals(lake: Path) -> None:
    # A sum of doubles depends on the order of the rows, so the event's value would
    # change from one build of the same files to the next.
    built = latest_build(lake)
    assert built is not None
    with duckdb.connect(str(built[1]), read_only=True) as connection:
        got = connection.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = 'intermediate' "
            "AND table_name = 'int_insider_lines' AND column_name = 'traded_usd'"
        ).fetchall()
    assert got == [("DECIMAL(38,6)",)]
