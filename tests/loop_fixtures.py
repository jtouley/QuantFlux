"""A synthetic market with highs and lows, and the owner's folder for the loop."""

import json
import random
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

import duckdb
import yaml
from covenant.build.manifest import sha256_file
from covenant.build.run import BuildManifest
from eval_fixtures import BUILD_ID
from exec_fixtures import LIMITS

from quantflux_exec.ledger import Ledger
from quantflux_research import loop
from quantflux_research.calendar import EXCHANGE, sessions

NAMES = ("ACME", "BOLT", "CORK", "DUNE")
FIRST, LAST = date(2026, 6, 1), date(2026, 9, 25)
DAYS = sessions(FIRST, LAST)
# The evenings the loop runs; what comes before is history for the signals.
START = 30


class Bar(NamedTuple):
    open: float
    high: float
    low: float
    close: float
    split: float = 1.0
    dividend: float = 0.0


Market = dict[str, dict[date, Bar]]


def market(seed: int = 3, names: tuple[str, ...] = NAMES, move: float = 0.02) -> Market:
    """Random walks, as traded: opens gap, and days have a range."""
    rng, found = random.Random(seed), {}
    for name in names:
        last, found[name] = 50.0, {}
        for day in DAYS:
            opened = last * (1 + rng.gauss(0, move / 3))
            close = opened * (1 + rng.gauss(0, move))
            high = max(opened, close) * (1 + abs(rng.gauss(0, move / 3)))
            low = min(opened, close) * (1 - abs(rng.gauss(0, move / 3)))
            found[name][day] = Bar(*(round(x, 2) for x in (opened, high, low, close)))
            last = close
    return found


def total_return(bars: dict[date, Bar]) -> dict[date, float]:
    level, found, last = 1.0, {}, None
    for day, bar in sorted(bars.items()):
        if last is not None:
            level *= (bar.close * bar.split + bar.dividend) / last.close
        found[day], last = level, bar
    return found


def _sql(value: object) -> str:
    if value is None:
        return "NULL"
    return repr(value) if isinstance(value, float | int) else f"'{value}'"


TABLES = {
    "marts.fct_daily_bars": "symbol VARCHAR, day DATE, close DOUBLE, "
    "raw_close DOUBLE, raw_high DOUBLE, raw_low DOUBLE, dollar_volume_63 DOUBLE, "
    "series_start DATE",
    "staging.stg_massive_daily_bars": "symbol VARCHAR, bar_start_ms BIGINT, "
    "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE",
    "intermediate.int_daily_bar_events": "symbol VARCHAR, day DATE, "
    "split_ratio DOUBLE, dividend DOUBLE, declared_ratio DOUBLE, declared_cash DOUBLE",
}


def _rows(name: str, bars: dict[date, Bar], through: date, since: date | None):
    """Each table's rows of one stock, up to a day."""
    index = total_return(bars)
    for day, bar in bars.items():
        if day > through:
            continue
        # Each stock costs something else, and a little more as time passes.
        volume = (
            1e6 * (1 + sum(name > other for other in NAMES)) * (100 - DAYS.index(day))
        )
        start = since if since and day >= since else FIRST
        midnight = datetime.combine(day, time(0), EXCHANGE)
        ms = int(midnight.timestamp() * 1000)
        yield 0, (name, day, index[day], bar.close, bar.high, bar.low, volume, start)
        yield 1, (name, ms, bar.open, bar.high, bar.low, bar.close)
        split = bar.split if bar.split != 1 else None
        listed = (split, bar.dividend or None)
        # What the vendor lacks is declared by hand, in columns of its own.
        both = (None, None, *listed) if name == "BOLT" else (*listed, None, None)
        yield 2, (name, day, *both)


def write_market(
    lake: Path, prices: Market, through: date = LAST, build: str = BUILD_ID, **breaks
) -> None:
    """A build that knows the market up to a day. `breaks` starts a new series."""
    folder = lake / "builds" / build
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "warehouse.duckdb"
    path.unlink(missing_ok=True)
    held: list[list[str]] = [[], [], []]
    for name, bars in prices.items():
        for place, row in _rows(name, bars, through, breaks.get(name)):
            held[place].append(f"({', '.join(map(_sql, row))})")
    with duckdb.connect(str(path)) as con:
        for name in ("marts", "staging", "intermediate"):
            con.execute(f"CREATE SCHEMA {name}")
        for (table, columns), rows in zip(TABLES.items(), held, strict=True):
            con.execute(f"CREATE TABLE {table} ({columns})")
            if rows:
                con.execute(f"INSERT INTO {table} VALUES {', '.join(rows)}")
    manifest = BuildManifest(
        build_id=build,
        built_at=datetime(2020, 1, 1, tzinfo=UTC),
        contracts={},
        inputs={},
        warehouse_sha256=sha256_file(path),
    )
    (folder / "manifest.json").write_text(manifest.model_dump_json())
    (lake / "builds" / "LATEST").write_text(build + "\n")


def threshold(**changes) -> dict:
    """An invented rule of the kind the owner's is."""
    rule = {
        "kind": "threshold",
        "symbols": list(NAMES),
        "fall_pct": 5,
        "high_days": 10,
        "target_pct": 4,
        "stop_pct": 8,
        "max_days": 12,
        "max_adds": 1,
        "add_fall_pct": 4,
        "max_held": 2,
    }
    return rule | changes


def ranked(**changes) -> dict:
    rule = {
        "hypothesis": "Synthetic.",
        "benchmark": "ACME",
        "signal": {"feature": "reversal", "params": {"days": 5}, "count": 2},
        "rebalance": "weekly",
        "costs": {"slippage_bps": 5, "default_half_spread_bps": 5},
        "taxes": {"short_term_rate": 0, "long_term_rate": 0},
        "split": {
            name: {"start": date(2020, month, 1), "end": date(2020, month, 20)}
            for name, month in (("train", 1), ("validation", 2), ("sealed", 3))
        },
    }
    return rule | changes


def shorts(**changes) -> dict:
    """Long the losers of a week and short its winners. `loop` goes beside research."""
    signal = {
        "feature": "reversal",
        "params": {"days": 5},
        "count": 1,
        "long_share": 0.6,
        "short": [{"select": "bottom", "count": 1, "share": 0.6}],
    }
    rule = ranked(rebalance="daily", signal=signal, loop={"short_stop_pct": 6})
    return rule | changes


OPEN_LIMITS = LIMITS.model_copy(
    update={
        "shorts": LIMITS.shorts.model_copy(
            update={"max_per_name_pct": Decimal(200), "max_gross_pct": Decimal(200)}
        ),
        "margin": LIMITS.margin.model_copy(
            update={
                "max_gross_exposure_ratio": Decimal(3),
                "min_maintenance_cushion_pct": Decimal(0),
            }
        ),
        "unattended_paper_orders": True,
        "position_max_per_underlying_pct": Decimal(100),
        "leverage": dict.fromkeys(NAMES, Decimal(1)),
        "loss": LIMITS.loss.model_copy(
            update={"max_daily_loss_pct": Decimal(90), "max_drawdown_pct": Decimal(90)}
        ),
        "cooldown": LIMITS.cooldown.model_copy(update={"minutes_after_exit": 0}),
        "stoploss_guard": LIMITS.stoploss_guard.model_copy(update={"stop_outs": 999}),
        "day_trades": LIMITS.day_trades.model_copy(update={"max_per_5_days": 999}),
        "wash_sale": LIMITS.wash_sale.model_copy(update={"advisory": True}),
        "reconciliation": LIMITS.reconciliation.model_copy(
            update={"max_age_hours": 30}
        ),
    }
)


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(milliseconds=1)
        return self.now


class House:
    """The lake, the owner's files, and one evening after another."""

    def __init__(self, lake: Path, monkeypatch, prices: Market, **rules) -> None:
        self.lake, self.prices, self.clock = lake, prices, Clock()
        self.folder = loop.Folder(lake)
        self.folder.strategies.mkdir(parents=True)
        settings = {"account": {"cash": 100000, "slippage_bps": 5}}
        (self.folder.owner / "settings.yaml").write_text(yaml.safe_dump(settings))
        self.limits(OPEN_LIMITS)
        for name, research in rules.items():
            self.strategy(name, research)
        self.regime = "calm"
        monkeypatch.setattr(loop, "query_regime", self._regime)
        self.dropped: dict[str, str] = {}
        self.breaks: dict[str, date] = {}

    def limits(self, limits) -> None:
        (self.folder.owner / "risk.yaml").write_text(limits.model_dump_json())

    def strategy(self, name: str, research: dict) -> None:
        research = dict(research)
        own = research.pop("loop", None)
        body = {
            "id": name,
            "asset_classes": ["stock", "short"] if own else ["stock"],
            "loop": own,
            "universe": list(NAMES),
            "runner_orders_per_day": 50,
            "research": research,
        }
        (self.folder.strategies / f"{name}.yaml").write_text(yaml.safe_dump(body))

    def _regime(self, lake, as_of, now, rule):
        if self.regime is None:
            raise ValueError("no reading")
        state = self.regime

        class Answer:
            def model_dump(self, mode: str) -> dict:
                return {"state": state, "as_of": now.isoformat()}

        return Answer()

    def at(self, day: date, hour: int = 21, minute: int = 45) -> None:
        self.clock.now = datetime.combine(day, time(hour, minute), EXCHANGE)

    def now(self, zone: object) -> datetime:
        return self.clock()

    def evening(self, day: date, build: bool = True) -> list[loop.Outcome]:
        if build:
            write_market(self.lake, self.prices, day, **self.breaks)
        self.at(day)
        return self.run()

    def run(self) -> list[loop.Outcome]:
        return loop.evening(self.lake, self.clock, self.dropped.get)

    def ledger(self, name: str) -> Ledger:
        return Ledger(self.folder.account(name))

    def files(self, name: str) -> dict[str, bytes]:
        root = self.folder.account(name)
        return {
            str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*.json")
        }

    def why(self) -> list[str]:
        newest = max((self.folder.own / "evenings").glob("*.json"))
        body = json.loads(newest.read_text())
        return [item["why"] for item in body["strategies"]]


def trades(book) -> list[tuple]:
    return [(f.filled_at, f.instrument, f.quantity, f.price) for f in book.fills]
