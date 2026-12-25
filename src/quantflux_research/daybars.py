"""Sessions as the day book settles them, from the warehouse.

A session holds each stock's prices as traded, and the split and dividend that took
effect before its open. They come from the build LATEST names, once, on the evening the
session is settled. After that the ledger holds them. Splits and payments are the
warehouse's own, those declared by hand included.

What a trade costs is the declared half-spread for the stock's dollar volume, at the
level results are judged under (`trading_costs`), plus slippage, as in the backtester.
"""

from collections.abc import Collection, Iterator
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

import duckdb

from quantflux_exec.daybook import DayBar, Session
from quantflux_research.build import latest_build
from quantflux_research.calendar import EXCHANGE, close_time, sessions
from quantflux_research.trading_costs import trading_costs

OPENS = time(9, 30)
ROWS = """
WITH bars AS (
    SELECT symbol, day, raw_close, series_start, dollar_volume_63,
           lag(dollar_volume_63) OVER earlier AS volume_before,
           lag(raw_close) OVER earlier AS close_before
    FROM marts.fct_daily_bars
    WHERE list_contains(?, symbol)
    WINDOW earlier AS (PARTITION BY symbol, series_start ORDER BY day)
)
SELECT b.symbol, b.day, s.open, s.high, s.low, b.raw_close,
       coalesce(e.split_ratio, e.declared_ratio, 1),
       coalesce(e.dividend, e.declared_cash, 0), b.series_start = b.day,
       b.volume_before,
       b.close_before / coalesce(e.split_ratio, e.declared_ratio, 1), b.dollar_volume_63
FROM bars b
JOIN staging.stg_massive_daily_bars s ON s.symbol = b.symbol
 AND CAST(timezone('America/New_York', to_timestamp(s.bar_start_ms / 1000)) AS DATE)
     = b.day
JOIN intermediate.int_daily_bar_events e ON e.symbol = b.symbol AND e.day = b.day
WHERE b.day BETWEEN ? AND ?
ORDER BY b.day, b.symbol
"""


def opens_at(day: date) -> datetime:
    return datetime.combine(day, OPENS, EXCHANGE)


def closes_at(day: date) -> datetime:
    return datetime.combine(day, close_time(day), EXCHANGE)


def _cost(
    volume: float | None, close: float | None, slippage: Decimal
) -> Decimal | None:
    table = trading_costs()
    spread = table.half_spread(volume, close, table.judge_under)
    return None if spread is None else _money(spread) + slippage


def _money(value: float) -> Decimal:
    return Decimal(f"{value:.6f}").normalize()


class DayPrices:
    """The traded prices of some stocks over some sessions, from one build."""

    def __init__(
        self,
        lake: Path,
        symbols: Collection[str],
        first: date,
        last: date,
        slippage_bps: Decimal,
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
        for symbol, day, opened, high, low, close, *more in rows:
            split, dividend, starts, volume_before, close_before, volume = more
            self.bars.setdefault(day, {})[symbol] = DayBar(
                open=_money(opened),
                high=_money(max(high, opened, close)),
                low=_money(min(low, opened, close)),
                close=_money(close),
                split=Decimal(str(round(split, 9))).normalize(),
                dividend=_money(dividend),
                cost_bps=_cost(volume_before, close_before, slippage_bps),
                next_cost_bps=_cost(volume, close, slippage_bps),
                new_series=starts,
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
