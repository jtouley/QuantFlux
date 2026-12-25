"""A made-up OFR stress index file, in the publisher's layout. No real value."""

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from ingest_fixtures import respond

from quantflux_research import ingest
from quantflux_research.calendar import EXCHANGE
from quantflux_research.csv_file import CsvFile
from quantflux_research.registry import load_catalog

HEADER = (
    "Date,OFR FSI,Credit,Equity valuation,Safe assets,Funding,Volatility,"
    "United States,Other advanced economies,Emerging markets"
)


def today() -> date:
    return datetime.now(EXCHANGE).date()


def weekdays_back(last: date, count: int) -> list[date]:
    days = [last - timedelta(days=n) for n in range(count * 7 // 5 + 7)]
    return sorted(sorted((d for d in days if d.weekday() < 5), reverse=True)[:count])


def wave(n: int) -> float:
    """1 to 5 and back, by a tenth a day."""
    return 1 + abs(n % 80 - 40) / 10


def fsi_csv(
    today: date,
    latest: float = 3.0,
    count: int = 2600,
    last: date | None = None,
    value: Callable[[int], float] = wave,
) -> bytes:
    """`count` weekdays up to `last`, or two weekdays before today; the newest value as
    given."""
    days = weekdays_back(last, count) if last else weekdays_back(today, count + 2)
    days = days[:count]
    lines = [HEADER]
    for n, day in enumerate(days, 1):
        index = latest if n == len(days) else value(n)
        lines.append(f"{day},{index:.3f},{index:.3f},0,0,0,0,{index:.3f},0,0")
    return ("\n".join(lines) + "\n").encode()


def load_fsi(root: Path, body: bytes) -> CsvFile:
    """Accept one file through the real ingest, fetched now."""
    source = load_catalog()["ofr-fsi"]
    with respond({"/financial-stress-index/": body}) as client:
        return ingest.load(root, source, {"period": "snapshot"}, client, env={})


def held_since(root: Path, entry: CsvFile, moment: datetime) -> CsvFile:
    """The same accepted load as if it had been fetched at `moment`."""
    from quantflux_research.store import new_version, save_manifest

    folder = root / "manifests" / "ofr-fsi"
    (folder / f"{entry.dataset_version}.json").unlink()
    moved = entry.model_copy(
        update={
            "retrieved_at": moment.astimezone(UTC),
            "dataset_version": new_version(moment.astimezone(UTC)),
        }
    )
    return save_manifest(root, "ofr-fsi", moved)
