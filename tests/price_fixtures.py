"""A synthetic price lake written straight to the store (hard rule 11)."""

import json
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from quantflux_research import vendor_json
from quantflux_research.registry import load_catalog

NEW_YORK = ZoneInfo("America/New_York")
NOW = datetime(2026, 4, 20, tzinfo=UTC)
# The five sessions round Good Friday 2026, when the exchange was closed.
DAYS = [
    date(2026, 4, 1),
    date(2026, 4, 2),
    date(2026, 4, 6),
    date(2026, 4, 7),
    date(2026, 4, 8),
]


def bar(day: date, symbol: str = "SYNA", close: float = 10.0, **changes) -> dict:
    start = int(datetime.combine(day, time(0), NEW_YORK).timestamp() * 1000)
    prices = {"o": close, "h": close * 1.01, "l": close * 0.99, "c": close}
    return {"T": symbol, "v": 1000, "vw": close, "n": 10, "t": start} | prices | changes


def _save(
    root: Path, source_id: str, period: str, body: dict, fetched: datetime = NOW
) -> None:
    source = load_catalog()[source_id]
    url = f"https://api.massive.com/test/{source_id}/{period}"
    page = (url, json.dumps(body).encode(), fetched)
    vendor_json.save(root, source, period, [page], len(body["results"]))


def save_day(root: Path, day: date, *bars: dict, fetched: datetime = NOW) -> None:
    """One day's file; a later `fetched` replaces an earlier file of that day."""
    body = {"adjusted": False, "results": list(bars or [bar(day)])}
    _save(root, "massive-stocks-daily", day.isoformat(), body, fetched)


def save_dividends(root: Path, *rows: dict) -> None:
    base = {
        "ticker": "SYNA",
        "ex_dividend_date": "2026-04-02",
        "cash_amount": 0.1,
        "currency": "USD",
        "dividend_type": "CD",
    }
    listed = [base | {"id": f"D{n}"} | row for n, row in enumerate(rows)]
    _save(root, "massive-dividends", "2026-04", {"results": listed})


def price_lake(root: Path, days: list[date] = DAYS) -> None:
    for day in days:
        save_day(root, day)
