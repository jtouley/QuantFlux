"""Vendor price connectors (Massive, Alpaca) and the daily bar mart.

Every response here is synthetic: no vendor data is in Git (hard rule 11).
"""

import asyncio
import json
import math
import random
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import httpx
import pytest
from ingest_fixtures import landing_docs, manifests, no_pause, respond
from mcp.shared.memory import create_connected_server_and_client_session
from price_fixtures import bar, save_day

from quantflux_research import ingest, store, vendor_json
from quantflux_research.backtest import load_bars
from quantflux_research.build import build, latest_build
from quantflux_research.calendar import sessions
from quantflux_research.dbt_raw import PinnedLoadRefused, json_rows
from quantflux_research.evaluate import LiquidUniverse, liquid_members
from quantflux_research.features import FEATURES, FeatureContext
from quantflux_research.query import (
    ScreenRank,
    check_licence,
    run_screen,
    upstream_sources,
)
from quantflux_research.registry import load_catalog
from quantflux_research.server import create_server

NEW_YORK = ZoneInfo("America/New_York")
DAYS = [date(2026, 3, 2) + timedelta(days=n) for n in range(5)]
NOW = datetime(2026, 3, 9, tzinfo=UTC)

# symbol -> day index -> (high, low, close)
BARS = {
    "SYNA": {
        0: (101.0, 99.0, 100.0),
        1: (103.0, 100.0, 102.0),
        2: (52.0, 51.0, 51.5),  # 2-for-1 split executes
        3: (52.5, 51.5, 52.0),  # 0.50 dividend goes ex
        4: (53.5, 52.5, 53.0),
    },
    "SYNB": {0: (10.2, 9.8, 10.0), 1: (11.1, 10.9, 11.0), 3: (12.0, 11.8, 12.0)},
}


@pytest.fixture(autouse=True)
def unpaced(monkeypatch: pytest.MonkeyPatch) -> None:
    no_pause(monkeypatch)


def daily(root: Path, source, day: date, client: httpx.Client):
    return ingest.load(root, source, {"period": day.isoformat()}, client, env={})


def reference(root: Path, source, client: httpx.Client, period: str = "snapshot"):
    return ingest.load(root, source, {"period": period}, client, env={})


def bar_start_ms(day: date) -> int:
    return int(datetime.combine(day, time(0), NEW_YORK).timestamp() * 1000)


def grouped(index: int) -> bytes:
    day = DAYS[index]
    results = [
        {
            "T": symbol,
            "v": 1000.5,
            "vw": close,
            "o": close,
            "c": close,
            "h": high,
            "l": low,
            "t": bar_start_ms(day),
            "n": 10,
        }
        for symbol, bars in BARS.items()
        if index in bars
        for high, low, close in [bars[index]]
    ]
    body = {
        "queryCount": len(results),
        "resultsCount": len(results),
        "adjusted": False,
        "results": results,
        "status": "OK",
    }
    return json.dumps(body).encode()


SPLITS = [
    {
        "results": [
            {
                "id": "S1",
                "ticker": "SYNA",
                "execution_date": "2026-03-04",
                "split_from": 1,
                "split_to": 2,
            },
            {
                "id": "S2",
                "ticker": "OTHER",
                "execution_date": "2026-03-03",
                "split_from": 0,
                "split_to": 3,
            },
            {  # SYNB has no bar on the 4th: the split shows in its bar of the 5th
                "id": "S3",
                "ticker": "SYNB",
                "execution_date": "2026-03-04",
                "split_from": 20,
                "split_to": 21,
            },
        ],
        "next_url": "https://api.massive.com/v3/reference/splits?cursor=b",
    },
    {"results": [], "status": "OK"},
]
DIVIDENDS = {
    "results": [
        {
            "id": "D1",
            "ticker": "SYNA",
            "ex_dividend_date": "2026-03-05",
            "cash_amount": 0.5,
            "currency": "USD",
            "dividend_type": "CD",
        },
        {
            "id": "D2",
            "ticker": "SYNB",
            "ex_dividend_date": "2026-03-05",
            "cash_amount": 9.0,
            "currency": "CAD",
            "dividend_type": "CD",
        },
        {
            "id": "D4",
            "ticker": "SYNB",
            "ex_dividend_date": "2026-03-04",
            "cash_amount": 0.1,
            "currency": "USD",
            "dividend_type": "CD",
        },
        {
            "id": "D3",
            "ticker": "SYNA",
            "ex_dividend_date": "2026-06-05",
            "cash_amount": 0.5,
            "currency": "USD",
            "dividend_type": "CD",
        },
    ]
}


def price_lake(root: Path) -> None:
    catalog = load_catalog()
    for index in range(len(DAYS)):
        client = respond({"/v2/aggs/grouped/": grouped(index)})
        daily(root, catalog["massive-stocks-daily"], DAYS[index], client)
    client = respond(
        {
            "/v3/reference/splits?cursor=b": json.dumps(SPLITS[1]).encode(),
            "/v3/reference/splits": json.dumps(SPLITS[0]).encode(),
            "/v3/reference/dividends": json.dumps(DIVIDENDS).encode(),
        }
    )
    reference(root, catalog["massive-splits"], client)
    reference(root, catalog["massive-dividends"], client, "2026-03")


@pytest.fixture(scope="module")
def lake(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("prices")
    with pytest.MonkeyPatch.context() as patch:
        no_pause(patch)
        price_lake(root)
    build(root, NOW)
    return root


def warehouse_rows(root: Path, sql: str) -> list[tuple]:
    import duckdb

    from quantflux_research.build import latest_build

    found = latest_build(root)
    assert found is not None
    with duckdb.connect(str(found[1]), read_only=True) as connection:
        return connection.execute(sql).fetchall()


# Fetching -------------------------------------------------------------------


def test_daily_file_is_stored_as_sent(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    source = load_catalog()["massive-stocks-daily"]
    entry = ingest.load(
        tmp_path,
        source,
        {"period": DAYS[0].isoformat()},
        respond({"/v2/": grouped(0)}, seen),
        env={"QUANTFLUX_MASSIVE_API_KEY": "test-key"},
    )
    assert entry.records == 2
    assert entry.period == "2026-03-02"
    assert (tmp_path / "raw" / entry.raw_sha256).read_bytes() == grouped(0)
    assert seen[0].headers["Authorization"] == "Bearer test-key"
    assert "test-key" not in str(seen[0].url)
    stored = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert b"test-key" not in stored
    assert vendor_json.newest_per_period(tmp_path, source.id) == [entry]
    assert store.manifest_by_version(
        tmp_path, source.id, entry.dataset_version, vendor_json.JsonFile
    )
    (doc,) = landing_docs(tmp_path, source)
    assert (doc["expected"], doc["got"], doc["fetched_all"]) == (1, 1, True)
    assert (doc["problem"], doc["manifest"]) == (None, entry.dataset_version)


def test_adjusted_bars_are_kept_but_never_listed(tmp_path: Path) -> None:
    body = json.dumps(json.loads(grouped(0)) | {"adjusted": True}).encode()
    source = load_catalog()["massive-stocks-daily"]
    with pytest.raises(ingest.Refused, match="adjusted"):
        daily(tmp_path, source, DAYS[0], respond({"/v2/": body}))
    (doc,) = landing_docs(tmp_path, source)
    assert doc["fetched_all"] is True and "adjusted" in doc["problem"]
    assert (tmp_path / "raw" / doc["fetches"][0]["sha256"]).read_bytes() == body
    assert manifests(tmp_path, source) == []
    assert vendor_json.newest_per_period(tmp_path, source.id) == []


def test_next_links_drop_keys_and_stay_on_host(tmp_path: Path) -> None:
    source = load_catalog()["massive-splits"]
    first = {
        "results": [],
        "next_url": "https://api.massive.com/v3/reference/splits?cursor=c&apiKey=K",
    }
    seen: list[httpx.Request] = []
    client = respond(
        {
            "/v3/reference/splits?cursor=c": b'{"results": []}',
            "/v3/reference/splits": json.dumps(first).encode(),
        },
        seen,
    )
    entry = reference(tmp_path, source, client)
    assert len(entry.pages) == 2
    assert "apiKey" not in str(seen[1].url)
    assert "apiKey" not in str(entry.pages[1].source_url)

    first["next_url"] = "https://elsewhere.example/v3/reference/splits?cursor=c"
    client = respond({"/v3/": json.dumps(first).encode()})
    with pytest.raises(ValueError, match="off the catalog host"):
        reference(tmp_path, source, client)


def test_dividends_come_by_month(tmp_path: Path) -> None:
    source = load_catalog()["massive-dividends"]
    seen: list[httpx.Request] = []
    client = respond({"/v3/": json.dumps(DIVIDENDS).encode()}, seen)
    with pytest.raises(ValueError):
        reference(tmp_path, source, client)  # a monthly source has no snapshot
    assert seen == []
    entry = reference(tmp_path, source, client, "2024-02")
    assert entry.period == "2024-02"
    assert "gte=2024-02-01&ex_dividend_date.lte=2024-02-29" in str(seen[0].url)

    # February was fetched today, long after it ended: it is settled.
    span = date(2024, 1, 5), date(2024, 4, 1)
    months = vendor_json.months_due(tmp_path, source.id, *span)
    assert [f"{m:%Y-%m}" for m in months] == ["2024-01", "2024-03", "2024-04"]


def _grouped(index: int, **changed: object) -> dict[str, bytes]:
    return {"/v2/": json.dumps(json.loads(grouped(index)) | changed).encode()}


def test_a_day_is_taken_only_once_it_is_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = load_catalog()["massive-stocks-daily"]
    today = datetime.now(NEW_YORK).date() + timedelta(days=1)
    with pytest.raises(ingest.Refused, match="before 20:00 New York"):
        daily(tmp_path, source, today, respond(_grouped(0)))
    with pytest.raises(ingest.Refused, match="says 2026-03-02 has 9 bars and sent 2"):
        daily(tmp_path, source, DAYS[0], respond(_grouped(0, resultsCount=9)))
    # An error sent as a 200 is not an empty day.
    error = {"/v2/": b'{"status": "ERROR", "adjusted": false}'}
    with pytest.raises(ingest.Refused, match="no results; it says 'ERROR'"):
        daily(tmp_path, source, DAYS[0], respond(error))
    assert manifests(tmp_path, source) == []


def test_a_load_that_lost_most_of_its_rows_waits_for_the_owner(tmp_path: Path) -> None:
    source = load_catalog()["massive-stocks-daily"]
    first = daily(tmp_path, source, DAYS[0], respond(_grouped(0)))
    empty = respond(_grouped(0, results=[], resultsCount=0))
    with pytest.raises(ingest.Refused, match="holds 0 rows and the accepted copy 2"):
        daily(tmp_path, source, DAYS[0], empty)
    assert vendor_json.newest_per_period(tmp_path, source.id) == [first]
    refused = sorted((tmp_path / "landing" / source.id).glob("*.json"))[-1].stem
    taken = ingest.reparse(tmp_path, source, refused, "the exchange was closed")
    assert vendor_json.newest_per_period(tmp_path, source.id) == [taken]


def test_a_file_set_aside_gives_way_to_the_one_before_it(tmp_path: Path) -> None:
    source = load_catalog()["massive-stocks-daily"]
    good = daily(tmp_path, source, DAYS[0], respond(_grouped(0)))
    bad = daily(tmp_path, source, DAYS[0], respond(_grouped(0, status="odd")))
    kind = vendor_json.JsonFile

    def decide(action: str, reason: str = "prices from another day") -> None:
        store.decide(tmp_path, source.id, bad.dataset_version, kind, action, reason)

    with pytest.raises(ValueError, match="Say why"):
        decide("reject", " ")
    with pytest.raises(ValueError, match="is not set aside"):
        decide("restore")
    decide("reject")
    assert vendor_json.newest_per_period(tmp_path, source.id) == [good]
    with pytest.raises(ValueError, match="is already set aside"):
        decide("reject")
    decide("restore", "it was right after all")
    assert vendor_json.newest_per_period(tmp_path, source.id) == [bad]
    # Both decisions stay on record, and the file was never touched.
    log = store.decisions(tmp_path, source.id)
    assert [entry["action"] for entry in log] == ["reject", "restore"]
    assert len(manifests(tmp_path, source)) == 2


def test_an_empty_day_is_due_again_unless_the_exchange_was_closed() -> None:
    monday, friday = date(2026, 3, 2), date(2026, 3, 6)
    sunday = date(2026, 3, 8)
    have = {"2026-03-02": 2, "2026-03-03": 0, "2026-03-05": 0}
    due = vendor_json.days_due(monday, sunday, have)
    # Tuesday and Thursday hold no bars, Wednesday and Friday no file.
    assert due == [monday + timedelta(days=n) for n in (1, 2, 3, 4)]
    # Good Friday: the exchange was closed, so it is never asked for.
    assert vendor_json.days_due(date(2026, 4, 2), date(2026, 4, 3), {}) == [
        date(2026, 4, 2)
    ]
    assert vendor_json.days_due(friday, monday, have) == []


def test_rate_limits_are_retried_then_given_up(tmp_path: Path) -> None:
    source = load_catalog()["massive-stocks-daily"]
    answers = [429, 200]

    def handler(request: httpx.Request) -> httpx.Response:
        status = answers.pop(0) if answers else 429
        return httpx.Response(status, stream=httpx.ByteStream(grouped(0)))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert daily(tmp_path, source, DAYS[0], client)
    with pytest.raises(ValueError, match="kept refusing"):
        daily(tmp_path, source, DAYS[1], client)


def test_errors_and_limits(tmp_path: Path) -> None:
    source = load_catalog()["massive-stocks-daily"]
    with pytest.raises(ValueError, match="answered 404 for /v2/aggs/grouped"):
        daily(tmp_path, source, DAYS[0], respond({}))
    with pytest.raises(ValueError, match="not JSON"):
        daily(tmp_path, source, DAYS[0], respond({"/v2/": b"<html>"}))
    small = source.model_copy(update={"max_bytes": 10})
    with pytest.raises(ValueError, match="size limit"):
        daily(tmp_path, small, DAYS[0], respond({"/v2/": grouped(0)}))
    assert manifests(tmp_path, source) == []


def test_alpaca_pages_and_checks(tmp_path: Path) -> None:
    env = {"QUANTFLUX_ALPACA_KEY_ID": "id", "QUANTFLUX_ALPACA_SECRET_KEY": "secret"}
    source = load_catalog()["alpaca-stocks-daily"].model_copy(
        update={"terms": None}  # the catalog refuses it on its terms
    )
    bar = {"t": "2026-03-02T05:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 5}
    first = {"bars": [bar], "symbol": "SYNA", "next_page_token": "tok"}
    second = {"bars": [bar | {"t": "2026-03-03T05:00:00Z"}], "symbol": "SYNA"}
    seen: list[httpx.Request] = []
    client = respond(
        {
            "/v2/stocks/SYNA/bars?timeframe=1Day&start=2026-03-02&end=2026-03-06"
            "&adjustment=raw&feed=sip&limit=10000&page_token=tok": json.dumps(
                second
            ).encode(),
            "/v2/stocks/SYNA/bars": json.dumps(first).encode(),
        },
        seen,
    )

    def bars(symbol: str, adjustment: str, client: httpx.Client):
        scope = {
            "symbol": symbol,
            "adjustment": adjustment,
            "start": DAYS[0].isoformat(),
            "end": DAYS[-1].isoformat(),
        }
        return ingest.load(tmp_path, source, scope, client, env=env)

    entry = bars("SYNA", "raw", client)
    assert (entry.period, entry.records, len(entry.pages)) == ("SYNA-raw", 2, 2)
    assert seen[0].headers["APCA-API-KEY-ID"] == "id"
    assert seen[0].headers["APCA-API-SECRET-KEY"] == "secret"
    assert "Authorization" not in seen[0].headers

    other = respond({"/v2/": json.dumps(second | {"symbol": "X"}).encode()})
    with pytest.raises(ValueError, match="another symbol"):
        bars("SYNA", "raw", other)
    for symbol, adjustment in (("syna;", "raw"), ("SYNA", "split")):
        with pytest.raises(ValueError):
            bars(symbol, adjustment, client)
    assert len(manifests(tmp_path, source)) == 1


# Loading --------------------------------------------------------------------


def test_json_rows_keep_published_text(tmp_path: Path) -> None:
    source = load_catalog()["alpaca-stocks-daily"]
    page = b'{"symbol": "SYNA", "bars": [{"c": 1.10, "v": 12345678901234567890}]}'
    entry = vendor_json.save(
        tmp_path, source, "SYNA-raw", [("https://data.alpaca.markets/x", page, NOW)], 1
    )
    rows = json_rows(
        tmp_path, entry, "bars", {"close": "c", "v": "v", "s": "page:symbol"}
    )
    assert rows["close"] == ["1.10"]
    assert rows["v"] == ["12345678901234567890"]
    assert rows["s"] == ["SYNA"]
    assert rows["_raw_sha256"] == [entry.raw_sha256]
    (tmp_path / "raw" / entry.raw_sha256).chmod(0o644)
    (tmp_path / "raw" / entry.raw_sha256).write_bytes(page + b" ")
    with pytest.raises(PinnedLoadRefused, match="missing or changed"):
        json_rows(tmp_path, entry, "bars", {"close": "c"})


def test_total_returns_follow_splits_and_dividends(lake: Path) -> None:
    rows = warehouse_rows(
        lake,
        "SELECT symbol, day, close, raw_close, total_return, dollar_volume_63, "
        "available_at FROM marts.fct_daily_bars ORDER BY symbol, day",
    )
    syna = [r for r in rows if r[0] == "SYNA"]
    expected = [None, 102 / 100 - 1, 51.5 * 2 / 102 - 1, 52.5 / 51.5 - 1, 53 / 52 - 1]
    for row, want in zip(syna, expected, strict=True):
        assert row[4] == pytest.approx(want) if want is not None else row[4] is None
    # The index compounds total returns: its ratio over the period is the
    # holder's return, not the 47% the raw prices suggest.
    assert syna[-1][2] / syna[0][2] == pytest.approx(
        math.prod(1 + r for r in expected[1:])
    )
    assert [r[3] for r in syna] == [100.0, 102.0, 51.5, 52.0, 53.0]
    # A CAD dividend is left out; a gap day makes one return across it, and the
    # split and dividend of that day are in it, not lost with the missing bar.
    syna_b = [r for r in rows if r[0] == "SYNB"]
    assert [r[1] for r in syna_b] == [DAYS[0], DAYS[1], DAYS[3]]
    assert syna_b[2][4] == pytest.approx((12 * 21 / 20 + 0.1) / 11 - 1)
    # Bars are known from 4 pm New York time on their day.
    assert syna[0][6] == datetime.combine(DAYS[0], time(16), NEW_YORK)


@pytest.fixture(scope="module")
def broken_series(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list[date]]:
    """Tickers that come back, and events that only the contract declares."""
    root = tmp_path_factory.mktemp("series")
    days = sessions(date(2025, 8, 20), date(2025, 9, 30))
    for n, day in enumerate(days):
        bars = [bar(day, f"SYN{i}") for i in range(4)]
        if n in (0, 1, 23, 24):  # 22 sessions away
            bars.append(bar(day, "BACK", close=1.0 if n < 2 else 50.0 + n))
        if n in (0, 1, 22):  # 21 sessions away: one return across it
            bars.append(bar(day, "THIN", close=10.0 + n))
        new = day >= date(2025, 9, 29)
        bars.append(bar(day, "WOLF", close=100.0 if new else 1.0))
        save_day(root, day, *bars)
    build(root, NOW)
    return root, days


def test_a_return_across_a_long_gap_is_missing(broken_series) -> None:
    root, days = broken_series
    rows = warehouse_rows(
        root,
        "SELECT symbol, day, close, total_return, volatility_63, series_start "
        "FROM marts.fct_daily_bars WHERE symbol IN ('BACK', 'THIN') "
        "ORDER BY symbol, day",
    )
    back, thin = rows[:4], rows[4:]
    assert [r[3] for r in back] == [None, 0, None, pytest.approx(74 / 73 - 1)]
    # The index starts again at 1, so nothing is compounded across the gap.
    assert [r[2] for r in back] == pytest.approx([1, 1, 1, 74 / 73])
    assert [r[5] for r in back] == [days[0], days[0], days[23], days[23]]
    assert [r[3] for r in thin] == [None, *map(pytest.approx, (0.1, 32 / 11 - 1))]
    assert {r[5] for r in thin} == {days[0]}
    (count,) = warehouse_rows(
        root,
        "SELECT count(ret_21) FROM intermediate.int_forward_returns "
        "WHERE symbol = 'BACK'",
    )
    assert count == (0,)
    as_of = datetime.combine(days[-1], time(16), NEW_YORK)
    asked = ScreenRank(measure="price_moves.total_return", days=90, order="highest")
    screen = run_screen(root, (), asked, as_of)
    assert "BACK" not in screen.csv and "SYN0" in screen.csv


def test_a_declared_exchange_is_in_the_return(broken_series) -> None:
    """The ratio is the filing's (int_daily_bar_events); the prices are made up."""
    root, _ = broken_series
    rows = warehouse_rows(
        root,
        "SELECT total_return FROM marts.fct_daily_bars "
        "WHERE symbol = 'WOLF' AND day >= DATE '2025-09-26' ORDER BY day",
    )
    assert [r[0] for r in rows] == pytest.approx([0, 100 * 0.008352 - 1, 0])


GAP = range(200, 225)  # sessions BACK does not trade


def _walk(symbol: str, seed: int, days: list[date]) -> dict[date, dict]:
    """One stock's random bars. AAA splits 2 for 1 on session 290."""
    rng, price, bars = random.Random(seed), 50.0, {}
    for n, day in enumerate(days):
        price *= (1 + rng.gauss(0, 0.02)) / (2 if (symbol, n) == ("AAA", 290) else 1)
        volume = rng.randrange(1000, 9000)
        bars[day] = bar(day, symbol, close=round(price, 4), v=volume)
    if symbol == "BACK":
        return {day: b for day, b in bars.items() if days.index(day) not in GAP}
    return bars


@pytest.fixture(scope="module")
def long_history(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list[date]]:
    root = tmp_path_factory.mktemp("long")
    days = sessions(date(2025, 2, 3), date(2026, 4, 17))
    names = ("AAA", "BBB", "BACK", *"STUV")
    walks = [_walk(symbol, seed, days) for seed, symbol in enumerate(names)]
    for day in days:
        save_day(root, day, *(walk[day] for walk in walks if day in walk))
    split = {"id": "S1", "ticker": "AAA", "split_from": 1, "split_to": 2}
    page = {"results": [split | {"execution_date": days[290].isoformat()}]}
    source = load_catalog()["massive-splits"]
    pages = [("https://api.massive.com/x", json.dumps(page).encode(), NOW)]
    vendor_json.save(root, source, "snapshot", pages, 1)
    build(root, NOW)
    return root, days


def _column(root: Path, name: str) -> dict[tuple[str, date], float | None]:
    sql = f"SELECT symbol, day, {name} FROM marts.fct_daily_bars"  # noqa: S608
    return {(symbol, day): value for symbol, day, value in warehouse_rows(root, sql)}


@pytest.mark.parametrize(
    ("column", "feature", "days", "sign"),
    [
        ("volatility_63", "volatility", 63, -1),
        ("distance_from_high_252", "distance_from_high", 252, 1),
    ],
)
def test_what_a_screen_reads_is_what_a_backtest_feature_says(
    long_history, column: str, feature: str, days: int, sign: int
) -> None:
    root, _ = long_history
    names = {"AAA", "BBB", "BACK"}
    context = FeatureContext(bars=load_bars(root, names))
    value = FEATURES[feature](context, {"days": days})
    stored = {k: v for k, v in _column(root, column).items() if k[0] in names}
    said = {key: value(*key) for key in stored}
    missing = {key for key, found in said.items() if found is None}
    assert missing == {key for key, found in stored.items() if found is None}
    known = stored.keys() - missing
    assert len(known) > 80 and len(missing) > 80
    assert [stored[k] for k in known] == pytest.approx(
        [sign * said[k] for k in known], rel=1e-9
    )


def test_a_trailing_measure_starts_again_with_the_series(long_history) -> None:
    root, days = long_history
    dollars = _column(root, "dollar_volume_63")
    volatility = _column(root, "volatility_63")
    assert dollars["BACK", days[199]] and volatility["BACK", days[199]]
    # 63 bars from session 225 on, and one more for 63 returns.
    assert dollars["BACK", days[286]] is None and dollars["BACK", days[287]]
    assert volatility["BACK", days[287]] is None and volatility["BACK", days[288]]


def test_the_cost_table_and_the_liquid_universe_read_one_dollar_volume(
    long_history,
) -> None:
    root, days = long_history
    dollars = _column(root, "dollar_volume_63")
    rule = LiquidUniverse(top=2, min_price=0)
    asked = [days[61], days[62], days[240], days[-1]]
    with duckdb.connect(str(latest_build(root)[1]), read_only=True) as connection:
        found = liquid_members(connection, asked, rule)
    for day in asked:
        ranked = sorted((-v, s) for (s, d), v in dollars.items() if d == day and v)
        assert found[day].members == tuple(sorted(s for _, s in ranked[:2]))


def test_bars_reach_the_backtester(lake: Path) -> None:
    bars = load_bars(lake, {"SYNA", "SYNB", "NONE"})
    assert bars.symbols() == {"SYNA", "SYNB"}
    assert bars.days("SYNA") == DAYS


def test_licences_decide_what_reaches_the_model(monkeypatch) -> None:
    assert upstream_sources("fct_daily_bars") == [
        "massive-dividends",
        "massive-splits",
        "massive-stocks-daily",
    ]
    catalog = load_catalog()
    # Alpaca's agreement bars MCP servers and AI tools; Massive allows the
    # owner's own tools for personal use.
    assert catalog["alpaca-stocks-daily"].raw_to_model is False
    assert catalog["massive-stocks-daily"].raw_to_model is True
    check_licence("fct_daily_bars")
    barred = dict(catalog)
    barred["massive-splits"] = catalog["massive-splits"].model_copy(
        update={"raw_to_model": False}
    )
    monkeypatch.setattr("quantflux_research.query.load_catalog", lambda: barred)
    with pytest.raises(ValueError, match="massive-splits, which may not be handed"):
        check_licence("fct_daily_bars")
    check_licence("fct_13f_holdings")


def test_price_sources_over_mcp(lake: Path) -> None:
    async def exercise() -> None:
        server = create_server(lake)
        async with create_connected_server_and_client_session(
            server._mcp_server
        ) as session:
            result = await session.call_tool(
                "describe_dataset", {"source_id": "massive-stocks-daily"}
            )
            assert not result.isError
            described = result.structuredContent
            assert described is not None and described["loaded"] is True
            assert described["periods"] == [d.isoformat() for d in DAYS]
            assert described["source"]["raw_to_model"] is True
            version = described["dataset_version"]
            result = await session.call_tool(
                "get_provenance",
                {"source_id": "massive-stocks-daily", "dataset_version": version},
            )
            assert not result.isError
            manifest = result.structuredContent
            assert manifest is not None and manifest["records"] == 1  # SYNA only
            assert "results" not in json.dumps(manifest)

    asyncio.run(exercise())
