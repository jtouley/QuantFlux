"""One evening of every strategy, with nobody there (`quantflux-loop evening`).

Run once the day's prices are built. For each strategy it

1. settles every session since the last evening from the prices of this build, and
   writes them to the ledger with the account's value;
2. reconciles the account against its own ledger;
3. decides on the newest close and writes the decision down;
4. sends the orders through the gateway: the gate, the limits, the kill switch and the
   ledger are the ones of any other order. Only the question to a person is left out,
   and only because the owner's limits say so;
5. works the account out again from the ledger alone, and stops if that gives another.

Every step is written before the next begins, so an evening that broke off goes on where
it was, and a second run changes nothing. An evening nobody ran is settled later, and
takes no decision: orders are only ever for a session that has not opened.

No language model runs here, and nothing it prints names a stock, a strategy, a price or
a result: the job that runs it writes to a public log.
"""

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

import yaml
from pydantic import Field

from quantflux_exec.broker import BrokerError
from quantflux_exec.daily import note_start
from quantflux_exec.daybook import DayBook
from quantflux_exec.daybroker import DayBroker, book_of, fingerprint
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import Order, load_limits, load_strategy
from quantflux_exec.reconcile import reconciliation_state, run_reconciliation
from quantflux_exec.server import UNATTENDED, Gateway
from quantflux_research.backtest import load_bars
from quantflux_research.calendar import sessions
from quantflux_research.daybars import DayPrices, closes_at, opens_at
from quantflux_research.dayrun import Terms, evening_orders, margin_rules, view_of
from quantflux_research.decide import (
    JUMP,
    WAIT_FOR_A_SPLIT,
    Loaded,
    Plan,
    Strict,
    load_rule,
    next_session,
)
from quantflux_research.regime import load_rule as regime_rule
from quantflux_research.regime import query_regime
from quantflux_research.results import record_result
from quantflux_research.store import publish

EVENT_DIGITS = 20
# A split of at least this much, either way, must show in the price it is listed for:
# with it the stock opens near its last close, and nearer than without it.
SHOWS = Decimal("1.2")
NEAR = (Decimal("0.75"), Decimal("1.35"))


class Settings(Strict):
    """loop/settings.yaml: the owner's, private, the same for every strategy."""

    cash: Decimal = Field(gt=0)
    # Paid on each side on top of the declared half-spread (`trading_costs`).
    slippage_bps: Decimal = Field(default=Decimal(5), ge=5, le=1000)
    # Stocks whose move and listed split on a session the owner has looked up and found
    # right, though they look wrong. The way out of a halt that says so.
    looked_up: dict[str, date] = {}


class Halt(ValueError):
    """The strategy cannot go on, and no later step of this evening may run."""


class Folder(NamedTuple):
    """Where the loop keeps what is the owner's and what is its own."""

    lake: Path

    @property
    def owner(self) -> Path:
        return self.lake / "loop" / "owner"

    @property
    def own(self) -> Path:
        """Results and evenings. Every file here is written once."""
        return self.lake / "loop"

    @property
    def strategies(self) -> Path:
        return self.owner / "strategies"

    def account(self, strategy_id: str) -> Path:
        return self.lake / "loop" / "accounts" / strategy_id


class Outcome(NamedTuple):
    strategy_id: str
    # traded, idle, missed, dropped, locked, still locked, halted, or blocked: every
    # order it ever wanted was refused, so its limits or its file are not right yet.
    state: str
    settled: int = 0
    # Evenings since the last decision that nobody ran. They are settled, not traded.
    skipped: int = 0
    sent: int = 0
    refused: int = 0
    # Orders that met an error, which is no refusal: the job fails on one.
    failed: int = 0
    why: str = ""


def event_id(day: date, *names: str) -> str:
    """An ID that says what it is for, so that nothing is written twice."""
    digest = hashlib.sha256("\n".join(names).encode()).hexdigest()[:32]
    return f"{day:%Y%m%d}".ljust(EVENT_DIGITS, "0") + f"-{digest}"


def _refuse_an_ended(book: DayBook) -> None:
    if book.ended_on is not None:
        raise Halt("its account is worth nothing, and ended")


def _shown(raw: Decimal, worth: Decimal) -> bool:
    """Whether an overnight move fits a listed split: `worth` counts it, `raw` not."""
    return NEAR[0] < worth < NEAR[1] and abs(worth.ln()) <= abs(raw.ln())


class Account:
    """One strategy's account, for one evening."""

    def __init__(
        self,
        folder: Folder,
        rule: Loaded,
        settings: Settings,
        clock: Callable[[], datetime],
    ) -> None:
        self.folder, self.rule, self.settings = folder, rule, settings
        self.clock = clock
        # A root of its own, so that one strategy's kill switch stops no other.
        self.ledger = Ledger(folder.account(rule.id))
        self.alias = "loop-paper"

    # Opening ------------------------------------------------------------------

    def open(self, day: date) -> None:
        """Start the account, or see that it is the one that was started."""
        first = next(self.ledger.events("opening"), None)
        if first is None:
            payload = {
                "cash": str(self.settings.cash),
                "slippage_bps": str(self.settings.slippage_bps),
                "margin": margin_rules().model_dump(mode="json"),
                "strategy_id": self.rule.id,
                "strategy_sha256": self.rule.sha256,
                "session": day.isoformat(),
            }
            once = event_id(date(2000, 1, 1), "opening")
            self.ledger.append("opening", payload, self.clock(), event_id=once)
            return
        if first["payload"]["strategy_sha256"] != self.rule.sha256:
            raise Halt("its file has changed: give the new one an ID of its own")

    @property
    def first_day(self) -> date:
        (opening,) = self.ledger.events("opening")
        return date.fromisoformat(opening["payload"]["session"])

    def prices(self, names: set[str], first: date, last: date) -> DayPrices:
        (opening,) = self.ledger.events("opening")
        slippage = Decimal(opening["payload"]["slippage_bps"])
        return DayPrices(self.folder.lake, names, first, last, slippage)

    # Settling -----------------------------------------------------------------

    def settle(self, last: date) -> int:
        """Every session up to `last` that the ledger lacks, oldest first."""
        book = book_of(self.ledger)
        _refuse_an_ended(book)
        after = book.last.session if book.last else None
        due = sessions(self.first_day, last)
        due = [day for day in due if after is None or day > after]
        if not due:
            return 0
        known = {item.symbol for item in book.orders.values()} | book.held.keys()
        prices = self.prices(known, due[0], last)
        if prices.newest is None or prices.newest < last:
            raise Halt(f"the prices do not reach {last} yet")
        for day in due:
            self._settle(book, day, prices)
            book = book_of(self.ledger)
            _refuse_an_ended(book)
        return len(due)

    def _settle(self, book: DayBook, day: date, prices: DayPrices) -> None:
        names = book.held.keys() | {item.symbol for item in book.open()}
        self._refuse_a_jump(book, day, prices)
        session = prices.session(day, names)
        payload = session.model_dump(mode="json")
        self.ledger.append(
            "session", payload, self.clock(), event_id=event_id(day, "session")
        )

    def _refuse_a_jump(self, book: DayBook, day: date, prices: DayPrices) -> None:
        """Halt where prices and listed splits disagree: once settled it is settled."""
        before = {item.symbol: item.price for item in book.open("entry")}
        before |= {name: book.closes[name] for name in book.held}
        for name, last in before.items():
            bar = prices.bars.get(day, {}).get(name)
            if (
                bar is None
                or bar.new_series
                or self.settings.looked_up.get(name) == day
            ):
                continue
            worth = (bar.open * bar.split + bar.dividend) / last
            if not 1 / SHOWS < bar.split < SHOWS:
                if not _shown(bar.open / last, worth):
                    raise Halt(f"the split of {name} on {day} does not fit its price")
            elif name in book.held and not JUMP[0] < worth < JUMP[1]:
                self._wait_for_a_split(name, day, prices)

    def _wait_for_a_split(self, name: str, day: date, prices: DayPrices) -> None:
        """Until nobody has listed one for some sessions: then the price did that."""
        since = {on: bars[name] for on, bars in prices.bars.items() if name in bars}
        late = any(on > day and bar.split != 1 for on, bar in since.items())
        if late or len(sessions(day, prices.newest)) <= WAIT_FOR_A_SPLIT:
            raise Halt(f"{name} jumped on {day}, and no split is listed for it")

    # Deciding -----------------------------------------------------------------

    def _decisions(self) -> list[dict[str, Any]]:
        return [event["payload"] for event in self.ledger.events("decision")]

    def decided(self, day: date) -> bool:
        return self.ledger.read("decision", event_id(day, "decision")) is not None

    def skipped(self, day: date) -> int:
        """How many evenings passed since the last decision without one."""
        made = [date.fromisoformat(item["session"]) for item in self._decisions()]
        since = max(
            (d.toordinal() + 1 for d in made), default=self.first_day.toordinal()
        )
        return sum(d < day for d in sessions(date.fromordinal(since), day))

    def decide(self, day: date, book: DayBook, dropped: str | None) -> dict[str, Any]:
        """The decision of an evening, from the ledger when it was made before."""
        made = self.ledger.read("decision", event_id(day, "decision"))
        if made is not None:
            return made["payload"]
        before = self._decisions()
        memory = tuple(before[-1]["memory"]) if before else None
        since = date.fromisoformat(before[-1]["session"]) if before else None
        if dropped or (before and before[-1].get("dropped")):
            why = dropped or before[-1]["dropped"]
            plan = Plan(tuple(sorted(book.held)), (), ())
        else:
            why = None
            bars = load_bars(self.folder.lake, set(self.rule.rule.symbols))
            plan = self.rule.rule.plan(view_of(book, bars, day, memory, since))
        payload = {
            "session": day.isoformat(),
            "build_id": book.last.build_id if book.last else None,
            "sell": list(plan.sell),
            "buy": [[name, share] for name, share in plan.buy],
            "memory": list(plan.memory),
            "dropped": why,
        }
        self.ledger.append(
            "decision", payload, self.clock(), event_id=event_id(day, "decision")
        )
        return payload


class Desk:
    """The gateway of one account for one evening, and what it sends."""

    def __init__(self, account: Account, day: date) -> None:
        self.account, self.day = account, day
        self.refusals: set[str] = set()
        self.following = next_session(day)
        folder, clock = account.folder, account.clock
        limits_path = folder.owner / "risk.yaml"
        limits, raw = load_limits(limits_path)
        if not limits.unattended_paper_orders:
            raise Halt("the limits do not allow orders without a person")
        self.broker = DayBroker(
            account.ledger, opens_at(self.following), self.following, clock
        )
        account.alias = limits.accounts["alpaca"]
        self.gateway = Gateway(
            limits=limits,
            limits_sha256=hashlib.sha256(raw).hexdigest(),
            strategies={account.rule.id: load_strategy(account.rule.path)},
            brokers={"alpaca": self.broker},
            ledger=account.ledger,
            results_dir=folder.own / "results",
            clock=clock,
        )
        self.gateway.start_id = note_start(
            account.ledger, raw, folder.strategies, "", clock()
        )
        self.terms = Terms(
            account.rule.id, account.alias, limits.order.max_limit_distance_pct
        )

    def why(self) -> str:
        """What kept an order from going tonight, for the owner alone: the checks that
        failed, the gateway's own words, or the kind of error."""
        return "; ".join(sorted(self.refusals))

    def reconcile(self) -> None:
        ledger, clock = self.account.ledger, self.account.clock
        self.gateway.sync_fills()
        fresh = DayBroker(ledger, self.broker.next_open, self.broker.for_session, clock)
        run_reconciliation(ledger, {"alpaca": fresh}, clock(), clock)
        if reconciliation_state(ledger).unacknowledged:
            raise Halt("its orders and its fills do not agree")
        self.gateway.note_day()

    def _evidence(self, decision: dict[str, Any]) -> list[str]:
        """What the orders rest on: the decision, and the regime where one is known."""
        lake, now = self.account.folder.lake, self.account.clock()
        own = self.account.folder.own
        found = [record_result(own, "loop_decision", decision)]
        try:
            regime = query_regime(lake, now, now, regime_rule())
        except (OSError, ValueError):
            return found  # the gate refuses entries without one, and lets exits go
        body = regime.model_dump(mode="json")
        return [*found, record_result(own, "get_regime", body)]

    def _attempt(self, order: Order, evidence: list[str]) -> bool | None:
        """Send one order. None when this evening has sent it before."""
        # The ledger is the broker here: without an order in it, nothing was sent.
        ordered = {
            event["payload"]["proposal_id"]
            for event in self.account.ledger.events("order")
        }
        same = [
            event["id"]
            for event in self.account.ledger.events("proposal")
            if event["payload"].get("for_session") == self.following.isoformat()
            and Order.model_validate(event["payload"]["order"]).underlying
            == order.underlying
            and event["payload"]["order"]["purpose"] == order.purpose
        ]
        if ordered.intersection(same):
            return None
        proposal = self.gateway.propose(
            order,
            f"The strategy's decision on the {self.day} close",
            evidence,
            "As the strategy's file says",
            runner=True,
            for_session=self.following,
        )
        waits = self.gateway.ready(proposal)
        if waits is not None:
            self.refusals.add(waits.reason)
            return False
        report = self.gateway.check(proposal)
        if not report.passed:
            self.refusals |= {c.name for c in report.checks if c.status == "fail"}
            return False
        text = self.gateway.confirmation_text(report)
        placed = self.gateway.execute(report, text, UNATTENDED)
        if not placed.placed:
            self.refusals.add(placed.reason)
        return placed.placed

    def trade(self, decision: dict[str, Any]) -> Counter:
        """Send what the evening's decision asks for, and count what became of it."""
        book = self.broker.book_now
        buy = tuple((name, share) for name, share in decision["buy"])
        plan = Plan(tuple(decision["sell"]), buy, ())
        evening = evening_orders(plan, self.account.rule.rule, book, self.terms)
        evidence = self._evidence(decision)
        self.broker.committed_counts = True
        for order_id in evening.cancel:
            self.gateway.cancel(order_id)
        count: Counter = Counter()
        for order in evening.orders:
            try:
                sent = self._attempt(order, evidence)
            except (BrokerError, ValueError) as exc:  # nobody refused it: a fault
                self.refusals.add(type(exc).__name__)
                count["failed"] += 1
                continue
            count["before" if sent is None else "sent" if sent else "refused"] += 1
        return count

    def price(self, names: Iterable[str]) -> None:
        names = set(names)
        prices = self.account.prices(names, self.day, self.day)
        for name, bar in prices.bars.get(self.day, {}).items():
            self.broker.price(name, bar)


def last_closed(now: datetime) -> date:
    """The newest session whose close has passed."""
    today = now.astimezone(opens_at(date(2026, 1, 2)).tzinfo).date()
    recent = sessions(date.fromordinal(today.toordinal() - 10), today)
    return [day for day in recent if closes_at(day) <= now][-1]


def _evening(account: Account, day: date, dropped: str | None) -> Outcome:
    name = account.rule.id
    account.open(day)
    locked = account.ledger.kill_switch_on()
    settled = account.settle(day)
    desk = Desk(account, day)
    desk.reconcile()
    if account.clock() >= desk.broker.next_open:
        state = "idle" if account.decided(day) else "missed"
        return Outcome(name, state, settled)
    desk.price(account.rule.rule.symbols)
    skipped = account.skipped(day)
    decision = account.decide(day, desk.broker.book_now, dropped)
    count = desk.trade(decision)
    if fingerprint(book_of(account.ledger)) != fingerprint(desk.broker.book_now):
        raise Halt("its ledger does not give the account it traded")
    state = "traded" if count["sent"] else "idle"
    if count["refused"] and not any(True for _ in account.ledger.events("order")):
        state = "blocked"
    if account.ledger.kill_switch_on():
        state = "still locked" if locked else "locked"
    if decision["dropped"]:
        state = "dropped"
    return Outcome(
        strategy_id=name,
        state=state,
        settled=settled,
        skipped=skipped,
        sent=count["sent"],
        refused=count["refused"],
        failed=count["failed"],
        why=desk.why(),
    )


def evening(
    lake: Path, now: Callable[[], datetime], drop: Callable[[str], str | None]
) -> list[Outcome]:
    """Run every strategy. One that halts stops no other."""
    folder = Folder(lake)
    raw = yaml.safe_load((folder.owner / "settings.yaml").read_text())
    settings = Settings.model_validate(raw["account"])
    day = last_closed(now())
    found = []
    for path in sorted(folder.strategies.glob("*.yaml")):
        try:
            account = Account(folder, load_rule(path), settings, now)
            found.append(_evening(account, day, drop(path.stem)))
        except Exception as exc:  # whatever it is, the others go on and the job fails
            why = str(exc) if isinstance(exc, Halt) else type(exc).__name__
            found.append(Outcome(path.stem, "halted", why=why))
    _keep(folder, day, found, now())
    return found


def _keep(folder: Folder, day: date, found: list[Outcome], at: datetime) -> None:
    """What happened, by name, for the owner alone."""
    body = {"session": day.isoformat(), "strategies": [o._asdict() for o in found]}
    name = f"{at.astimezone(UTC):%Y%m%dT%H%M%S%fZ}.json"
    publish(folder.own / "evenings" / name, json.dumps(body, indent=2).encode())


def public(found: list[Outcome]) -> str:
    """Counts and states only: this goes to a public log."""
    states = Counter(item.state for item in found)
    parts = [f"{states[name]} {name}" for name in sorted(states)]
    return (
        f"{len(found)} strategies: {', '.join(parts) or 'none'}. "
        f"Sessions settled: {sum(item.settled for item in found)}. "
        f"Evenings missed before: {sum(item.skipped for item in found)}. "
        f"Orders sent: {sum(item.sent for item in found)}, "
        f"refused: {sum(item.refused for item in found)}, "
        f"met an error: {sum(item.failed for item in found)}."
    )
