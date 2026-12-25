"""Weeks of synthetic paper trading through the real gateway, on the fake account.

Each trading day the owner reconciles in the morning and the model's order goes
through the gate, the confirmation text and the broker adapter, as on any day. Only the
clock, the prices and Alpaca's answers are made up. The scorecard's tests then take
the ledger that leaves, whole or with one thing broken.
"""

import random
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

import yaml
from alpaca_fake import Paper
from eval_fixtures import Row, write_mart
from exec_fixtures import ALIAS, LIMITS, order, place, result_file
from rehearsal_fixtures import strategy_file

from quantflux_exec.admin import reconcile_paper
from quantflux_exec.alpaca import account_scope
from quantflux_exec.daily import note_start
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import EXCHANGE_TIME, RiskLimits
from quantflux_research.backtest import load_strategy
from quantflux_research.calendar import sessions
from quantflux_research.scorecard import Scorecard, scorecard

# No exchange holiday falls between these two days.
FIRST, LAST = date(2026, 9, 8), date(2026, 11, 13)
WEEKS = sessions(FIRST, LAST)
HISTORY = sessions(date(2026, 1, 5), date(2026, 9, 4))
STOCKS = ("ACME", "MKTX")


def prices(seed: int = 1) -> dict[date, Decimal]:
    rng, price, found = random.Random(seed), 100.0, {}
    for day in sessions(HISTORY[0], LAST):
        price *= 1 + rng.gauss(0.0005, 0.01)
        found[day] = Decimal(f"{price:.2f}")
    return found


PRICES = prices()


def at(day: date, hour: int, minute: int = 0) -> datetime:
    """A New York time, in UTC."""
    return datetime.combine(day, time(hour, minute), EXCHANGE_TIME).astimezone(UTC)


def write_files(root: Path, **research) -> Path:
    """The strategy, whose own windows end before the paper days, and the limits."""
    folder = root / "strategies"
    folder.mkdir(exist_ok=True)
    windows = strategy_file(HISTORY[10], HISTORY[-10], STOCKS[:1], **research)
    (folder / "swing.yaml").write_text(yaml.safe_dump(windows))
    return folder


def write_prices(lake: Path, changed: dict[date, Decimal] | None = None) -> None:
    closes = PRICES | (changed or {})
    rows = [
        Row(name, day, float(closes[day]), raw_close=float(closes[day]))
        for name in STOCKS
        for day in closes
    ]
    write_mart(lake, rows)


class Weeks(Paper):
    """A paper account whose limits let one stock be the whole account."""

    limits: RiskLimits = LIMITS.model_copy(
        update={"position_max_per_underlying_pct": Decimal(100)}
    )

    def __init__(self, root: Path, monkeypatch) -> None:
        self.day = FIRST
        super().__init__(root, monkeypatch)
        self.strategies = write_files(root)
        self.start()

    def restart(self):
        gateway = super().restart()
        gateway.limits = self.limits
        return gateway

    def start(self) -> None:
        """What `gateway_from_environment` records when the gateway starts."""
        text = self.limits.model_dump_json().encode()
        self.gateway.limits = self.limits
        self.gateway.start_id = note_start(
            self.ledger, text, self.strategies, self.broker.follow_up, self.clock()
        )

    def _worth(self, price: Decimal) -> Decimal:
        return self.fake.cash + self.fake._held("ACME") * price

    def morning(self, day: date, reconcile: bool = True) -> None:
        """Alpaca shows yesterday's close. The owner reconciles at half past nine."""
        if day > FIRST:
            self.fake.account_changes["last_equity"] = str(self._worth(self.price))
        self.day = day
        self.clock.now = at(day, 9, 30)
        self.price = PRICES[day]
        self.fake.prices["ACME"] = self.price
        reading = {"state": "calm", "as_of": self.clock.now.isoformat()}
        self.regime = result_file(self.root, "get_regime", reading)
        if reconcile:
            self.reconcile()

    def reconcile(self) -> tuple[bool, str]:
        return reconcile_paper(self.gateway)

    def buy(self, quantity: int, **fields) -> None:
        self.clock.now = max(self.clock.now, at(self.day, 15, 59))
        limit = {"limit_price": self.price, "quantity": Decimal(quantity)}
        answer = place(self.gateway, self.regime, order(**(limit | fields)))
        assert answer.placed, answer.reason


def play(root: Path, monkeypatch, days: list[date] = WEEKS, share: str = "0.99"):
    """Buy on the first day, hold, and reconcile every morning."""
    weeks = Weeks(root, monkeypatch)
    for day in days:
        weeks.morning(day)
        if day == days[0]:
            stop = (weeks.price * Decimal("0.5")).quantize(Decimal("0.01"))
            weeks.buy(int(100_000 * Decimal(share) / weeks.price), attached_stop=stop)
    return weeks


def judge(root: Path, now: datetime | None = None) -> Scorecard:
    """The scorecard as the owner's command makes it, from the files alone."""
    ledger = Ledger(root, namespace=account_scope(ALIAS))
    strategy, sha = load_strategy(root / "strategies" / "swing.yaml")
    return scorecard(root, ledger, ALIAS, strategy, sha, now or at(LAST, 12))
