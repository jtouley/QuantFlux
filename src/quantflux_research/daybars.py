"""Sessions as the day book settles them, from the warehouse.

A session holds each stock's prices as traded, and the split and dividend that took
effect before its open. They come from the build LATEST names, once, on the evening the
session is settled. After that the ledger holds them.
"""

from collections.abc import Collection, Iterator
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

import duckdb

from quantflux_exec.daybook import DayBar, Session
from quantflux_research.build import latest_build
from quantflux_research.calendar import EXCHANGE, close_time, sessions

OPENS = time(9, 30)
ROWS = """
SELECT b.symbol, b.day, s.open, s.high, s.low, b.raw_close,
       coalesce(x.split_ratio, 1), coalesce(d.dividend, 0), b.series_start
FROM marts.fct_daily_bars b
JOIN staging.stg_massive_daily_bars s ON s.symbol = b.symbol
 AND CAST(timezone('America/New_York', to_timestamp(s.bar_start_ms / 1000)) AS DATE)
     = b.day
LEFT JOIN intermediate.int_split_events x ON x.symbol = b.symbol AND x.day = b.day
LEFT JOIN intermediate.int_dividend_events d ON d.symbol = b.symbol AND d.day = b.day
WHERE list_contains(?, b.symbol) AND b.day BETWEEN ? AND ?
ORDER BY b.day, b.symbol
"""


def opens_at(day: date) -> datetime:
    return datetime.combine(day, OPENS, EXCHANGE)


def closes_at(day: date) -> datetime:
    return datetime.combine(day, close_time(day), EXCHANGE)


def _money(value: float) -> Decimal:
    return Decimal(f"{value:.6f}").normalize()


class DayPrices:
    """The traded prices of some stocks over some sessions, from one build."""

    def __init__(
        self, lake: Path, symbols: Collection[str], first: date, last: date
    ) -> None:
        found = latest_build(lake)
        if found is None:
            raise ValueError("No warehouse has been built; run quantflux-build")
        self.build_id = found[0].build_id
        with duckdb.connect(str(found[1]), read_only=True) as connection:
            newest = connection.execute("SELECT max(day) FROM marts.fct_daily_bars")
            self.newest: date | None = newest.fetchone()[0]
            rows = connection.execute(ROWS, [sorted(symbols), first, last]).fetchall()
        self.bars: dict[date, dict[str, DayBar]] = {}
        # Where the unbroken series of each bar starts. Between two there is no return.
        self.series: dict[tuple[date, str], date] = {}
        for symbol, day, opened, high, low, close, split, dividend, start in rows:
            self.series[day, symbol] = start
            self.bars.setdefault(day, {})[symbol] = DayBar(
                open=_money(opened),
                high=_money(max(high, opened, close)),
                low=_money(min(low, opened, close)),
                close=_money(close),
                split=Decimal(str(round(split, 9))).normalize(),
                dividend=_money(dividend),
            )

    def session(self, day: date, symbols: Collection[str]) -> Session:
        traded = self.bars.get(day, {})
        return Session(
            session=day,
            opens_at=opens_at(day),
            closes_at=closes_at(day),
            build_id=self.build_id,
            bars={name: traded[name] for name in sorted(symbols) if name in traded},
        )

    def over(self, first: date, last: date) -> Iterator[Session]:
        for day in sessions(first, last):
            yield self.session(day, self.bars.get(day, {}).keys())
