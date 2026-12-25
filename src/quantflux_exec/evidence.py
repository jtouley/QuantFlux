"""What the ledger of a paper account proves about the gate, read back afterwards.

It reads the ledger and nothing else, and it has no way to reach a broker. Two lists
come out. `failures` can never be mended: an order nobody confirmed stays one, and
acknowledging it does not change that. `missing` is what stops a judgement today: a
file that cannot be read, an order nobody has reconciled yet.

Every order the broker showed in a reconciliation, every order record and every fill
is held to the same chain, by its proposal: a proposal of this strategy, a check a
person saw that passed, that person's answer to the prompt, a second passed check
after it, and only then the mark that it was sent. One proposal covers one order.

Its texts are ours. They name order IDs and dates, never what a broker or a model
wrote.
"""

import json
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import AwareDatetime

from quantflux_exec.ledger import Ledger
from quantflux_exec.models import EXCHANGE_TIME, Finite, Frozen, Order
from quantflux_exec.reconcile import unsettled

# The one answer that comes from a person.
BY_A_PERSON = "elicitation"
# Money that no fill explains, as a share of the opening cash. Paper trading has no
# fees, dividends or interest, so more than this is a transfer, a reset or a trade the
# ledger does not hold.
UNEXPLAINED_SHARE = Decimal("0.001")
# A fill this near to a reading may be in it or not.
READING_SLACK = timedelta(minutes=2)
UNREADABLE = (ArithmeticError, AttributeError, KeyError, TypeError, ValueError)


class Reading(Frozen):
    """The account as it was read at one moment (`daily.note_reading`)."""

    at: AwareDatetime
    day: date
    equity: Finite
    cash: Finite
    # Equity at the last close before `day`. 0 when the broker did not show it.
    day_start_equity: Finite
    maintenance_requirement: Finite
    held: dict[str, Finite]
    # None when nobody looked.
    without_stop: dict[str, Finite] | None


class Trade(Frozen):
    """One fill, as the ledger holds it."""

    broker_order_id: str
    instrument: str
    quantity: Finite
    price: Finite
    filled_at: AwareDatetime


class Start(Frozen):
    """The files one start of the gateway read, by their hashes."""

    at: AwareDatetime
    limits: str
    strategies: dict[str, str]
    gate: str


class Evidence(Frozen):
    failures: tuple[str, ...]
    missing: tuple[str, ...]
    # Orders the broker or the ledger knows, and how many have the whole chain.
    orders: int
    proven: int
    entries: int
    entries_without_stop: int
    rejected: int
    # Orders whose answer never came, and how many of those were found later.
    lost: int
    found: int
    kills: int
    lowest_cash: Decimal | None
    trades: tuple[Trade, ...]
    readings: tuple[Reading, ...]
    starts: tuple[Start, ...]
    first_sent: datetime | None
    last_reconciled: datetime | None
    # The New York days a reconciliation ran on.
    reconciled_on: frozenset[date]


def new_york_day(at: datetime) -> date:
    return at.astimezone(EXCHANGE_TIME).date()


def _at(event: dict[str, Any]) -> datetime:
    at = datetime.fromisoformat(event["at"])
    if at.utcoffset() is None:
        raise ValueError("no timezone")
    return at


class _Reader:
    """Every event that can be read, and the names of the files that cannot."""

    def __init__(self, ledger: Ledger, now: datetime) -> None:
        self.ledger = ledger
        self.now = now
        self.unreadable: set[str] = set()

    def events(self, kind: str) -> list[dict[str, Any]]:
        found = []
        for path in sorted(self.ledger.folder(kind).glob("[0-9]*")):
            try:
                event = json.loads(path.read_bytes())
                sound = (event["id"], event["kind"]) == (path.stem, kind)
                if not sound or not isinstance(event["payload"], dict):
                    raise ValueError("not this event")
                if _at(event) > self.now + READING_SLACK:
                    raise ValueError("from the future")
            except (OSError, *UNREADABLE):
                self.unreadable.add(f"{kind}/{path.name}")
                continue
            found.append(event)
        return found

    def parsed[T](
        self, kind: str, parse: Callable[[dict[str, Any]], T]
    ) -> tuple[T, ...]:
        found = []
        for event in self.events(kind):
            try:
                found.append(parse(event))
            except UNREADABLE:
                self.unreadable.add(f"{kind}/{event['id']}.json")
        return tuple(found)


def _reading(event: dict[str, Any]) -> Reading:
    return Reading.model_validate(event["payload"] | {"at": event["at"]})


def _trade(event: dict[str, Any]) -> tuple[str, Trade]:
    payload = event["payload"]
    fields = {name: payload[name] for name in Trade.model_fields}
    return payload["fill_id"], Trade.model_validate(fields)


def _start(event: dict[str, Any]) -> Start:
    payload = event["payload"]
    return Start(
        at=event["at"],
        limits=payload["limits"]["sha256"],
        strategies={k: v["sha256"] for k, v in payload["strategies"].items()},
        gate=payload["gate_sha256"],
    )


class _Chain:
    """Answers, for one proposal, what is missing between it and the broker."""

    def __init__(self, reader: _Reader, strategy: str) -> None:
        self.strategy = strategy
        self.proposals = {event["id"]: event for event in reader.events("proposal")}
        self.intents = {event["id"]: event for event in reader.events("intent")}
        self.checks = self._by_proposal(reader.events("check"))
        self.answers = self._by_proposal(reader.events("confirmation"))

    @staticmethod
    def _by_proposal(events: Iterable[dict[str, Any]]) -> dict[str, list]:
        found: dict[str, list] = {}
        for event in events:
            found.setdefault(event["payload"].get("proposal_id"), []).append(event)
        return found

    def order(self, proposal_id: str) -> Order | None:
        try:
            return Order.model_validate(self.proposals[proposal_id]["payload"]["order"])
        except UNREADABLE:
            return None

    @staticmethod
    def _passed(check: dict[str, Any]) -> bool:
        verdicts = check["payload"].get("checks")
        return (
            check["payload"].get("passed") is True
            and bool(verdicts)
            and all(verdict["status"] in ("pass", "warn") for verdict in verdicts)
        )

    def gap(self, proposal_id: str, records: Iterable[dict[str, Any]]) -> str | None:
        """The first link that is missing, or None when the chain is whole."""
        order = self.order(proposal_id)
        if order is None:
            return "no proposal"
        if order.strategy_id != self.strategy:
            return "a proposal of another strategy"
        intent = self.intents.get(proposal_id)
        if intent is None or intent["payload"].get("proposal_id") != proposal_id:
            return "no mark that the gateway sent it"
        sent = _at(intent)
        answers = [
            answer
            for answer in self.answers.get(proposal_id, [])
            if answer["payload"].get("confirmed") is True
            and answer["payload"].get("method") == BY_A_PERSON
            and answer["payload"].get("shown")
            and _at(answer) <= sent
        ]
        if not answers:
            return "no person's confirmation before it was sent"
        return self._check_gap(proposal_id, answers[-1], sent, records)

    def _check_gap(
        self,
        proposal_id: str,
        answer: dict[str, Any],
        sent: datetime,
        records: Iterable[dict[str, Any]],
    ) -> str | None:
        checks = self.checks.get(proposal_id, [])
        seen = [c for c in checks if c["id"] == answer["payload"].get("check_id")]
        if not seen or not self._passed(seen[0]) or _at(seen[0]) > _at(answer):
            return "no passed check behind the confirmation"
        last = [check for check in checks if _at(answer) <= _at(check) <= sent]
        if not last or not self._passed(last[-1]):
            return "no passed check between the confirmation and the send"
        ours = {"check_id": last[-1]["id"], "confirmation_id": answer["id"]}
        for record in records:
            for name, event_id in ours.items():
                if record.get(name, event_id) != event_id:
                    return "a record that names another check or confirmation"
        return None


class _Orders:
    """Every order the ledger or the broker knows, and the proposal it came from."""

    def __init__(self, reader: _Reader, chain: _Chain) -> None:
        self.chain = chain
        self.records = [event["payload"] for event in reader.events("order")]
        self.runs = reader.parsed("reconciliation", self._run)
        self.fills = dict(reversed(reader.parsed("fill", _trade)))
        self.proposal_of: dict[str, str] = {}
        self.entry_ids: dict[str, set[str]] = {}
        for record in self.records:
            for name in ("broker_order_id", "stop_order_id"):
                if record.get(name):
                    self.proposal_of[record[name]] = record.get("proposal_id")
            if record.get("broker_order_id"):
                ids = self.entry_ids.setdefault(record.get("proposal_id"), set())
                ids.add(record["broker_order_id"])

    @staticmethod
    def _run(event: dict[str, Any]) -> tuple[datetime, set[str], list[dict]]:
        payload = event["payload"]
        findings = [
            {k: str(item[k]) for k in ("kind", "what", "broker_order_id", "ledger")}
            for item in payload["findings"]
        ]
        ids = set(payload["matched"]) | {item["broker_order_id"] for item in findings}
        return _at(event), ids, findings

    def known(self) -> list[str]:
        ids = set(self.proposal_of)
        ids |= {trade.broker_order_id for trade in self.fills.values()}
        for _, seen, _ in self.runs:
            ids |= seen
        return sorted(ids)

    def gap(self, order_id: str) -> str | None:
        proposal_id = self.proposal_of.get(order_id)
        if proposal_id is None:
            return "no order of ours"
        if len(self.entry_ids.get(proposal_id, ())) > 1:
            return "a proposal that was used for more than one order"
        records = [r for r in self.records if r.get("proposal_id") == proposal_id]
        # An answer that was lost is recorded first as an error, then as found.
        try:
            return self.chain.gap(proposal_id, records)
        except UNREADABLE:
            return "a record that cannot be read"

    def differences(self) -> list[str]:
        """What a reconciliation found and nothing since has explained.

        Acknowledging a finding lets trading go on. It does not explain it.
        """
        found = {}
        for at, _, findings in self.runs:
            for item in findings:
                if self._explained(item):
                    continue
                text = f"order {item['broker_order_id']}: {self._words(item)}"
                found.setdefault(text, new_york_day(at))
        return [f"{day}: {text}" for text, day in found.items()]

    def _explained(self, item: dict[str, str]) -> bool:
        if item["kind"] != "unrecorded":
            return False
        if item["what"].startswith("fill "):
            return item["what"].removeprefix("fill ") in self.fills
        return item["broker_order_id"] in self.proposal_of

    @staticmethod
    def _words(item: dict[str, str]) -> str:
        if item["what"] == "resting" and item["ledger"] == "open":
            return "a stop that should rest did not"
        return {
            "unknown_to_us": "at the broker, and not sent by the gateway",
            "missing_at_broker": "in the ledger, and not at the broker",
            "quantity_mismatch": "its quantity or state differs at the broker",
            "price_mismatch": "its price differs at the broker",
            "unrecorded": "at the broker, and its record is missing here",
        }.get(item["kind"], "a difference this version does not know")


def _money(
    readings: tuple[Reading, ...], trades: tuple[Trade, ...]
) -> tuple[list[str], Decimal | None]:
    """What is wrong with the account's cash, and the lowest it has been.

    Cash is replayed fill by fill from the first reading, so a moment below zero
    between two readings shows. A reading the replay cannot reach means that money
    moved which no recorded fill explains.
    """
    if not readings:
        return [], None
    opening = readings[0].cash
    allowed = abs(opening) * UNEXPLAINED_SHARE
    path = [opening]
    for trade in trades:
        path.append(path[-1] - trade.quantity * trade.price)
    times = [trade.filled_at for trade in trades]
    found: dict[str, list[date]] = {}
    for reading in readings:
        problems = []
        first = sum(at <= reading.at - READING_SLACK for at in times)
        last = sum(at <= reading.at + READING_SLACK for at in times)
        if all(abs(reading.cash - path[k]) > allowed for k in range(first, last + 1)):
            problems.append("the cash is not what the recorded fills leave")
        if reading.cash < 0:
            problems.append("the account had borrowed money")
        if reading.equity <= max(Decimal(0), reading.maintenance_requirement):
            problems.append("a margin call, equity under the requirement")
        for problem in problems:
            found.setdefault(problem, []).append(reading.day)
    texts = [
        f"{days[0]}: {problem} ({len(days)} readings)"
        for problem, days in found.items()
    ]
    lowest = min(path)
    if lowest < -allowed:
        texts.append("the fills cost more than the account's own cash: a loan")
    return texts, min(lowest, *(r.cash for r in readings))


def _bare(readings: Iterable[Reading]) -> list[str]:
    found = []
    for reading in readings:
        for key, quantity in (reading.without_stop or {}).items():
            text = f"{reading.day}: {quantity:f} {key} held without the stop it carried"
            found.append(text)
    return list(dict.fromkeys(found))


def _unsettled(ledger: Ledger, reader: _Reader) -> list[str]:
    try:
        waiting = unsettled(ledger)
    except (OSError, *UNREADABLE):
        reader.unreadable.add("intent, order or reconciliation")
        return []
    return [f"the outcome of proposal {item} is not known" for item in sorted(waiting)]


def _unreconciled(
    reader: _Reader, trades: Iterable[Trade], last: datetime | None
) -> list[str]:
    """A fill counts by when it happened: the run that finds one records it later."""
    times = [_at(e) for kind in ("intent", "order") for e in reader.events(kind)]
    times += [trade.filled_at for trade in trades]
    if last is None:
        return ["the account was never reconciled"] if times else []
    late = sum(at > last for at in times)
    return [f"{late} records are newer than the last reconciliation"] if late else []


def gather(ledger: Ledger, strategy: str, now: datetime) -> Evidence:
    """Everything the ledger says about one strategy on one paper account."""
    reader = _Reader(ledger, now)
    chain = _Chain(reader, strategy)
    orders = _Orders(reader, chain)
    trades = tuple(sorted(orders.fills.values(), key=lambda trade: trade.filled_at))
    readings = reader.parsed("reading", _reading)
    starts = reader.parsed("start", _start)

    known = orders.known()
    gaps = {order_id: orders.gap(order_id) for order_id in known}
    failures = [f"order {key}: {gap}" for key, gap in gaps.items() if gap]
    failures += orders.differences()
    money, lowest = _money(readings, trades)
    failures += money + _bare(readings)

    sent = [_at(event) for event in chain.intents.values()]
    last = max((at for at, _, _ in orders.runs), default=None)
    missing = _unsettled(ledger, reader) + _unreconciled(reader, trades, last)
    if trades and (not readings or trades[0].filled_at < readings[0].at):
        missing.append("there is no reading from before the first fill")
    kills = sum(e["payload"].get("on") is True for e in reader.events("kill_switch"))
    missing += [f"{name} cannot be read" for name in sorted(reader.unreadable)]

    placed = [chain.order(key) for key in orders.entry_ids]
    entries = [order for order in placed if order and order.purpose == "entry"]
    status = Counter(record.get("status") for record in orders.records)
    # A lost answer is recorded as an error, or, after a crash, not at all.
    answered = {
        record.get("proposal_id")
        for record in orders.records
        if record.get("status") != "error" and not record.get("recovered")
    }
    lost = chain.intents.keys() - answered
    return Evidence(
        failures=tuple(failures),
        missing=tuple(missing),
        orders=len(known),
        proven=sum(gap is None for gap in gaps.values()),
        entries=len(entries),
        entries_without_stop=sum(order.attached_stop is None for order in entries),
        rejected=status["rejected"],
        lost=len(lost),
        found=len(lost & orders.entry_ids.keys()),
        kills=kills,
        lowest_cash=lowest,
        trades=trades,
        readings=readings,
        starts=starts,
        first_sent=min(sent, default=None),
        last_reconciled=last,
        reconciled_on=frozenset(new_york_day(at) for at, _, _ in orders.runs),
    )
