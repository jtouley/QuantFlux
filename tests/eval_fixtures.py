"""Synthetic daily bars for the signal evaluator: no real symbol or price."""

import random
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pyarrow
from covenant.build.manifest import sha256_file
from covenant.build.run import BuildManifest

from quantflux_research.features import Bar, close_of

BUILD_ID = "20200101T000000Z-0123456789ab"


@dataclass(frozen=True)
class Row:
    symbol: str
    day: date
    close: float
    raw_close: float = 20.0
    volume: float = 1000.0
    available_at: datetime | None = None  # default: the day's close
    series: date = date(2000, 1, 1)
    dollar_volume: float | None = 1e9


def weekdays(start: date, end: date) -> list[date]:
    days, day = [], start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def path(days: list[date], prices: list[float]) -> list[Bar]:
    return [Bar(day=d, close=p) for d, p in zip(days, prices, strict=True)]


def write_mart(lake: Path, rows: list[Row]) -> Path:
    """A build whose warehouse holds only marts.fct_daily_bars, set as LATEST."""
    directory = lake / "builds" / BUILD_ID
    directory.mkdir(parents=True)
    warehouse = directory / "warehouse.duckdb"
    with duckdb.connect(str(warehouse)) as connection:
        connection.execute("CREATE SCHEMA marts")
        connection.execute(
            "CREATE TABLE marts.fct_daily_bars (symbol VARCHAR, day DATE, "
            "close DOUBLE, raw_close DOUBLE, total_return DOUBLE, volume DOUBLE, "
            "dollar_volume_63 DOUBLE, available_at TIMESTAMP WITH TIME ZONE, "
            "series_start DATE, raw_high DOUBLE, raw_low DOUBLE)"
        )
        # One Arrow table, because a row at a time takes minutes.
        incoming = pyarrow.table(  # noqa: F841  (DuckDB reads it by name)
            {
                "symbol": [r.symbol for r in rows],
                "day": pyarrow.array([r.day for r in rows], pyarrow.date32()),
                "close": pyarrow.array([r.close for r in rows], pyarrow.float64()),
                "raw_close": pyarrow.array(
                    [r.raw_close for r in rows], pyarrow.float64()
                ),
                "volume": pyarrow.array([r.volume for r in rows], pyarrow.float64()),
                "dollar_volume_63": pyarrow.array(
                    [r.dollar_volume for r in rows], pyarrow.float64()
                ),
                "series_start": pyarrow.array(
                    [r.series for r in rows], pyarrow.date32()
                ),
                "available_at": pyarrow.array(
                    [(r.available_at or close_of(r.day)).astimezone(UTC) for r in rows],
                    pyarrow.timestamp("us", tz="UTC"),
                ),
            }
        )
        connection.execute(
            "INSERT INTO marts.fct_daily_bars SELECT symbol, day, close, raw_close, "
            "NULL, volume, dollar_volume_63, available_at, series_start, "
            "raw_close, raw_close FROM incoming"
        )
    manifest = BuildManifest(
        build_id=BUILD_ID,
        built_at=datetime(2020, 1, 1, tzinfo=UTC),
        contracts={},
        inputs={},
        warehouse_sha256=sha256_file(warehouse),
    )
    (directory / "manifest.json").write_text(manifest.model_dump_json())
    (lake / "builds" / "LATEST").write_text(BUILD_ID + "\n")
    return warehouse


def market_rows(
    days: list[date], symbols: int, drift_spread: float, seed: int
) -> list[Row]:
    """Random walks. Each symbol keeps one drift drawn with `drift_spread`, so
    past returns say something about later ones only when it is above zero.
    Symbol S000 trades the most, and each later one a little less."""
    rng = random.Random(seed)
    rows = []
    for index in range(symbols):
        drift = rng.gauss(0, drift_spread)
        price = 50.0
        for day in days:
            price *= 1 + drift + rng.gauss(0, 0.01)
            rows.append(
                Row(f"S{index:03d}", day, price, raw_close=20.0, volume=1e6 - index)
            )
    return rows
