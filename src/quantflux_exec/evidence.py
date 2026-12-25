"""What the ledger of a paper account proves about the gate, read back afterwards.

It reads the ledger and nothing else, and it has no way to reach a broker. Two lists
come out. `failures` can never be mended: an order nobody confirmed stays one, and
acknowledging it does not change that. `missing` is what stops a judgement today: a
file that cannot be read, an order nobody has reconciled yet.

Every order the broker showed in a reconciliation, every order record and every fill
is held to the same chain, by its proposal: a proposal of this strategy, a check a
person saw that passed, that person's answer to the prompt, a second passed check
after it, and only then the mark that it was sent. One proposal covers one order.

One order has another chain: the stop for the part of an entry that filled, which goes
out without a second prompt (`_Chain._follow_gap`). It has to be exactly the stop its
entry carried, for exactly what filled, and lead back to a person's answer to a prompt
that said so.

Its texts are ours. They name order IDs and dates, never what a broker or a model
wrote.
"""

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import accumulate, groupby
from typing import Any, Literal

import yaml
from pydantic import AwareDatetime

from quantflux_exec.history import LedgerAdjustment, recorded_adjustments
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import (
    EXCHANGE_TIME,
    Finite,
    Frozen,
    Order,
    key_multiplier,
)
from quantflux_exec.reconcile import unsettled

# The one answer that comes from a person.
BY_A_PERSON = "elicitation"
# Nobody was asked. It counts only where the owner's limits, as recorded at that start
# of the gateway, said that paper orders go without a question.
UNATTENDED = "unattended"
# The one that follows from it: the entry's own prompt said a stop would be sent.
WITH_THE_ENTRY = "agreed_with_entry"
# Money that no fill explains, as a share of the opening cash. Paper trading has no
# fees, dividends or interest, so more than this is a transfer, a reset or a trade the
# ledger does not hold.
UNEXPLAINED_SHARE = Decimal("0.001")
# A fill this near to a reading may be in it or not.
READING_SLACK = timedelta(minutes=2)
EVENT_SLACK = timedelta(hours=36)
LOSS_CHECKS = frozenset({"daily_loss", "drawdown", "stoploss_guard"})
CENT = Decimal("0.01")
UNREADABLE = (
    ArithmeticError,
    AttributeError,
    KeyError,
    TypeError,
    ValueError,
    yaml.YAMLError,
)


class Reading(Frozen):
    """The account as it was read at one moment (`daily.note_reading`)."""

    at: AwareDatetime
    by: Literal["gateway", "reconcile"]
    day: date
    equity: Finite
    cash: Finite
    # Equity at the last close before `day`. 0 when the broker did not show it.
    day_start_equity: Finite
    maintenance_requirement: Finite
    held: dict[str, Finite]
    # None when nobody looked.
    without_stop: dict[str, Finite] | None
    # Positions that do not follow from the fills, and what is not known of each.
    unexplained: dict[str, str]


class Trade(Frozen):
    """One fill, as the ledger holds it."""

    broker_order_id: str
    instrument: str
    quantity: Finite
    price: Finite
    filled_at: AwareDatetime
    # What became of an option, when no order made this.
    event: str | None = None


class Start(Frozen):
    """The files one start of the gateway read, by their hashes."""

    at: AwareDatetime
    id: str
    limits: str
    strategies: dict[str, str]
    code: str
    follow_up: str
    # Whether its limits let paper orders go without a question to a person.
    unattended: bool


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
    # Orders that went out with nobody asked.
    unattended: int
    # Facts that change no verdict.
    notes: tuple[str, ...]
    lowest_cash: Decimal | None
    trades: tuple[Trade, ...]
    # Splits, name changes and positions the owner accepted, as they stand.
    changes: tuple[LedgerAdjustment, ...]
    # Fills of the stops that entries carried.
    stopped: tuple[Trade, ...]
    # Days the gate refused an entry for a loss limit, or had stopped all entries for
    # the drawdown.
    locked: frozenset[date]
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
    fields = {name: payload.get(name) for name in Trade.model_fields}
    return payload["fill_id"], Trade.model_validate(fields)


def _allowed_unattended(limits: dict[str, str]) -> bool:
    """What the limits said, read from their own recorded text."""
    if hashlib.sha256(limits["text"].encode()).hexdigest() != limits["sha256"]:
        raise ValueError("the text is not the one that was hashed")
    said = yaml.safe_load(limits["text"])
    allowed = said.get("unattended_paper_orders", False) is True
    return allowed and said.get("mode") == "paper"


def _start(event: dict[str, Any]) -> Start:
    payload = event["payload"]
    return Start(
        at=event["at"],
        id=event["id"],
        limits=payload["limits"]["sha256"],
        strategies={k: v["sha256"] for k, v in payload["strategies"].items()},
        code=payload["code_sha256"],
        follow_up=payload["follow_up"],
        unattended=_allowed_unattended(payload["limits"]),
    )


class _Chain:
    """Answers, for one proposal, what is missing between it and the broker."""

    def __init__(self, reader: _Reader, strategy: str, starts: Iterable[Start]) -> None:
        self.strategy = strategy
        starts = tuple(starts)
        self.sentences = {start.id: start.follow_up for start in starts}
        self.unattended = {start.id for start in starts if start.unattended}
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

    def follows(self, proposal_id: str | None) -> str | None:
        """The entry whose filled part an order guards, by proposal."""
        proposal = self.proposals.get(proposal_id)
        return None if proposal is None else proposal["payload"].get("follows")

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
        sent = self.sent(proposal_id)
        if sent is None:
            return "no mark that the gateway sent it"
        answers = self._agreed(proposal_id, sent)
        if not answers:
            return "no person's confirmation before it was sent"
        return self._check_gap(proposal_id, answers[-1], sent, records)

    def sent(self, proposal_id: str) -> datetime | None:
        intent = self.intents.get(proposal_id)
        if intent is None or intent["payload"].get("proposal_id") != proposal_id:
            return None
        return _at(intent)

    def _allowed(self, proposal_id: str, answer: dict[str, Any]) -> bool:
        """Whether a person said yes, or the limits in force needed nobody to."""
        method = answer["payload"].get("method")
        if method != UNATTENDED:
            return method == BY_A_PERSON
        named = answer["payload"].get("check_id")
        ran = [c for c in self.checks.get(proposal_id, []) if c["id"] == named]
        return bool(ran) and ran[0]["payload"].get("start") in self.unattended

    def went_unasked(self) -> int:
        """Orders sent on no person's word."""
        return sum(
            any(answer["payload"].get("method") == UNATTENDED for answer in answers)
            for proposal_id, answers in self.answers.items()
            if proposal_id in self.intents
        )

    def _agreed(self, proposal_id: str, sent: datetime) -> list[dict[str, Any]]:
        """Every yes to a text as it was shown, before the send."""
        return [
            answer
            for answer in self.answers.get(proposal_id, [])
            if answer["payload"].get("confirmed") is True
            and self._allowed(proposal_id, answer)
            and answer["payload"].get("shown")
            and _at(answer) <= sent
        ]

    def follow_gap(
        self,
        proposal_id: str,
        records: Iterable[dict[str, Any]],
        filled: Decimal,
        moves: Mapping[str, Decimal],
    ) -> str | None:
        """What is missing between a follow-up stop and the prompt that promised it.

        The entry's own chain is judged apart. `filled` is what the entry bought, and
        `moves` are the prices a person has moved its stop to. The follow-up names the
        one it took, so that a move the broker turned down counts for nothing.
        """
        entry_id = self.follows(proposal_id)
        stop, entry = self.order(proposal_id), self.order(entry_id)
        if stop is None or entry is None or self.follows(entry_id) is not None:
            return "a stop that follows no entry"
        sent, entered = self.sent(proposal_id), self.sent(entry_id)
        source = self.proposals[proposal_id]["payload"].get("price_from")
        price = entry.attached_stop if source is None else moves.get(source)
        if not _is_the_stop_of(stop, entry, filled, price):
            return "a stop that is not the one its entry carried, for what filled"
        if sent is None or entered is None:
            return "no mark that the gateway sent it"
        promised = {a["id"]: a for a in self._agreed(entry_id, entered)}
        for answer in reversed(self.answers.get(proposal_id, [])):
            said = answer["payload"]
            agreed = promised.get(said.get("agreed_in"))
            if (
                said.get("confirmed") is True
                and said.get("method") == WITH_THE_ENTRY
                and agreed is not None
                and _at(agreed) <= _at(answer) <= sent
            ):
                break
        else:
            return "no person's agreement to a stop that follows"
        checks = self.checks.get(proposal_id, [])
        seen = [check for check in checks if check["id"] == said.get("check_id")]
        if not seen or not self._passed(seen[0]) or _at(seen[0]) > _at(answer):
            return "no passed check behind it"
        sentence = self.sentences.get(seen[0]["payload"].get("start"))
        if not sentence or sentence not in agreed["payload"]["shown"]:
            return "a prompt that did not say a stop would follow"
        ours = {"check_id": seen[0]["id"], "confirmation_id": answer["id"]}
        return self._named_otherwise(ours | {"follows": entry_id}, records)

    @staticmethod
    def _named_otherwise(
        ours: dict[str, Any], records: Iterable[dict[str, Any]]
    ) -> str | None:
        for record in records:
            for name, event_id in ours.items():
                if record.get(name, event_id) != event_id:
                    return "a record that names another check or confirmation"
        return None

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
        return self._named_otherwise(ours | {"follows": None}, records)


def _is_the_stop_of(
    stop: Order, entry: Order, filled: Decimal, price: Decimal | None
) -> bool:
    """Whether an order is the stop an entry carried, for the part that filled."""
    if entry.purpose != "entry" or entry.attached_stop is None or filled == 0:
        return False
    (leg,) = entry.legs
    side = "sell" if leg.side == "buy" else "buy"
    expected = {
        "legs": (leg.model_copy(update={"side": side, "effect": "close"}),),
        "quantity": abs(filled),
        "order_type": "stop",
        "limit_price": None,
        "stop_price": price,
        "purpose": "exit",
        "attached_stop": None,
    }
    return stop == entry.model_copy(update=expected)


class _Orders:
    """Every order the ledger or the broker knows, and the proposal it came from."""

    def __init__(
        self, reader: _Reader, chain: _Chain, changes: Iterable[LedgerAdjustment]
    ) -> None:
        self.chain = chain
        self.changes = [change for change in changes if change.kind != "review"]
        self.records = [event["payload"] for event in reader.events("order")]
        self.runs = reader.parsed("reconciliation", self._run)
        self.fills: dict[str, Trade] = {}
        for fill_id, trade in reader.parsed("fill", _trade):
            self.fills.setdefault(fill_id, trade)
        self.stops = {item.get("stop_order_id") for item in self.records} | {
            item.get("broker_order_id")
            for item in self.records
            if chain.follows(item.get("proposal_id")) or item.get("moves")
        }
        self.stops.discard(None)
        # Stops the gateway cancelled itself to send a flatten.
        self.stood_down = {
            stop for item in self.records for stop in item.get("stops_cancelled", ())
        }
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
            {
                key: str(item[key])
                for key in ("kind", "what", "broker_order_id", "ledger", "at_broker")
            }
            for item in payload["findings"]
        ]
        ids = set(payload["matched"]) | {item["broker_order_id"] for item in findings}
        return _at(event), ids, findings

    def known(self) -> list[str]:
        ids = set(self.proposal_of)
        # An option that expires or is exercised has no order to be judged by.
        traded = [trade for trade in self.fills.values() if trade.event is None]
        ids |= {trade.broker_order_id for trade in traded}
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
        return self._chain_gap(proposal_id, records)

    def _chain_gap(self, proposal_id: str, records: list[dict]) -> str | None:
        try:
            entry_id = self.chain.follows(proposal_id)
            if entry_id is None:
                return self.chain.gap(proposal_id, records)
            filled = self._filled(self.entry_ids.get(entry_id, ()))
            moves = self._moves_of(entry_id)
            return self.chain.follow_gap(proposal_id, records, filled, moves)
        except UNREADABLE:
            return "a record that cannot be read"

    def _moves_of(self, entry_id: str) -> dict[str, Decimal]:
        """Proposals that moved an entry's stop with a person's yes, and to what."""
        ids, found = set(), {}
        for record in self.records:
            proposal_id = record.get("proposal_id")
            if self.chain.follows(proposal_id) == entry_id:
                ids.add(record.get("broker_order_id"))
            elif record.get("moves") in ids - {None} and record.get("broker_order_id"):
                order = self.chain.order(proposal_id)
                own = [r for r in self.records if r.get("proposal_id") == proposal_id]
                if order is not None and self.chain.gap(proposal_id, own) is None:
                    ids.add(record.get("broker_order_id"))
                    found[proposal_id] = order.stop_price
        return found

    def _filled(self, order_ids: Iterable[str]) -> Decimal:
        wanted = set(order_ids)
        fills = self.fills.values()
        return sum(
            (t.quantity for t in fills if t.broker_order_id in wanted), Decimal(0)
        )

    def unsent_gaps(self) -> list[str]:
        """Sends that left no order at the broker. A refusal does not excuse one."""
        sent = self.chain.intents.keys() | {r.get("proposal_id") for r in self.records}
        found = []
        for proposal_id in sorted(sent - self.entry_ids.keys(), key=str):
            records = [r for r in self.records if r.get("proposal_id") == proposal_id]
            gap = self._chain_gap(proposal_id, records)
            if gap:
                found.append(f"proposal {proposal_id}: {gap}")
        return found

    def differences(self) -> list[str]:
        """What a reconciliation found and nothing since has explained.

        Acknowledging a finding lets trading go on. It does not explain it.
        """
        found = {}
        for at, _, findings in self.runs:
            for item in findings:
                if self._explained(item) or self._followed(item, at):
                    continue
                text = f"order {item['broker_order_id']}: {self._words(item)}"
                found.setdefault(text, new_york_day(at))
        return [f"{day}: {text}" for text, day in found.items()]

    def _explained(self, item: dict[str, str]) -> bool:
        if item["what"] == "resting":
            # Shares a failed flatten left without a stop show in the readings.
            return item["broker_order_id"] in self.stood_down
        if item["what"] == "ordered":
            return self._never_woke(item)
        if item["kind"] not in ("unrecorded", "unknown_to_us"):
            return False
        # An order of ours can be seen before its record is written, and its stop
        # carries no ID of ours. Once recorded, both are held to the chain.
        if item["what"].startswith("fill "):
            return item["what"].removeprefix("fill ") in self.fills
        return item["broker_order_id"] in self.proposal_of

    def _followed(self, item: dict[str, str], seen: datetime) -> bool:
        """Whether a split or a name change that was followed accounts for it.

        Alpaca may carry an order over to the new shares, or end it. The size and the
        price then have to be the confirmed ones, carried over exactly.
        """
        order_id = item["broker_order_id"]
        proposal_id = self.proposal_of.get(order_id)
        order = self.chain.order(proposal_id)
        if order is None or item["kind"] == "missing_at_broker":
            return False
        sent = _at(self.chain.proposals[proposal_id])
        name, ratio, changed = order.underlying, Decimal(1), False
        for change in self.changes:
            if sent < change.at <= seen and change.from_instrument == name:
                name, changed = change.to_instrument, True
                ratio *= change.added / change.removed
        if not changed:
            return False
        if item["what"] == "resting":
            # Whether its shares are left without a stop shows in the readings.
            return item["ledger"] == "open" and order_id in self.stops
        if item["what"] in ("limit_price", "stop_price"):
            carried = Decimal(item["ledger"]) / ratio
            return abs(Decimal(item["at_broker"]) - carried) <= CENT
        if item["what"] in ("ordered", "filled"):
            ours, theirs = json.loads(item["ledger"]), json.loads(item["at_broker"])
            # One size: a stock's. An option order's sizes match nothing under `name`.
            sizes = [Decimal(size) * ratio for size in ours.values()]
            carried = dict.fromkeys([name], sizes[-1]) if sizes else {}
            return carried == {key: Decimal(size) for key, size in theirs.items()}
        return False

    def _never_woke(self, item: dict[str, str]) -> bool:
        """Whether this is the stop of an entry that filled in part and no further.

        Such a stop never works. The broker keeps it at the size it was confirmed with,
        while a reconciliation expects it at the size of what filled.
        """
        order_id = item["broker_order_id"]
        order = self.chain.order(self.proposal_of.get(order_id, ""))
        parents = [
            record["broker_order_id"]
            for record in self.records
            if record.get("stop_order_id") == order_id and record.get("broker_order_id")
        ]
        if order is None or not parents:
            return False
        filled = self._filled(parents[:1])
        size = order.quantity if order.legs[0].side == "buy" else -order.quantity
        confirmed = {order.underlying: f"{-size.normalize():f}"}
        whole = json.loads(item["at_broker"]) == confirmed
        return whole and filled * size > 0 and abs(filled) < order.quantity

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


def _cash_of(trade: Trade) -> Decimal:
    return -trade.quantity * trade.price * key_multiplier(trade.instrument)


# More of them than this around one reading are taken to have happened together.
EVENTS_APART = 10


def _sums(parts: Sequence[Decimal]) -> list[Decimal]:
    """What some of these can come to, whichever they are."""
    parts = [part for part in parts if part]
    apart, rest = parts[:EVENTS_APART], parts[EVENTS_APART:]
    found = [Decimal(0)]
    for cash in [*apart, sum(rest, Decimal(0))]:
        found += [some + cash for some in found]
    return sorted(set(found))


class _EventCash:
    """What options by themselves can have moved by a reading, after the first one.

    An exercise is dated by its day. Alpaca posts it that evening, on paper the day
    after, and the cash can move before either. So the first reading may hold the cash
    of its own day already, or not. Which it was is the same for every later one.
    """

    def __init__(self, events: Iterable[Trade], opening: datetime) -> None:
        moved = [(event.filled_at, _cash_of(event)) for event in events]
        day = new_york_day(opening)
        self.early = [item for item in moved if new_york_day(item[0]) <= day]
        self.later = [item for item in moved if new_york_day(item[0]) > day]
        self.missing = _sums([cash for _, cash in self.early])

    def explains(self, at: datetime, differences: Sequence[Decimal], allowed) -> bool:
        """Whether one of these differences is what options can have moved by then."""

        def near(when: datetime) -> bool:
            return abs(when - at) <= EVENT_SLACK

        sure = [cash for when, cash in self.later if when < at and not near(when)]
        maybe = _sums([cash for when, cash in self.later if near(when)])
        done = sum(sure, Decimal(0))
        fits = [
            early
            for early in self.missing
            if any(
                abs(difference - done - some - early) <= allowed
                for difference in differences
                for some in maybe
            )
        ]
        if fits and not any(near(when) for when, _ in self.early):
            self.missing = fits
        return bool(fits)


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
    # What options move in one day is settled together: a spread is no loan.
    moments = groupby(trades, lambda t: new_york_day(t.filled_at) if t.event else t)
    steps = [sum(map(_cash_of, moment), Decimal(0)) for _, moment in moments]
    path = list(accumulate(steps, initial=opening))
    # What options did by themselves is dated by the day alone, and shows in the cash
    # some time around that.
    events = [trade for trade in trades if trade.event]
    trades = tuple(trade for trade in trades if not trade.event)
    plain = list(accumulate(map(_cash_of, trades), initial=opening))
    times = [trade.filled_at for trade in trades]
    moved = _EventCash(events, readings[0].at)
    found: dict[str, list[date]] = {}
    for reading in readings:
        problems = []
        first = sum(at <= reading.at - READING_SLACK for at in times)
        last = sum(at <= reading.at + READING_SLACK for at in times)
        differences = [reading.cash - plain[k] for k in range(first, last + 1)]
        if not moved.explains(reading.at, differences, allowed):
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


def _settling(
    readings: Iterable[Reading], changes: Iterable[LedgerAdjustment]
) -> set[tuple[str, date]]:
    """The first day looked at after each split or name change, by instrument.

    Alpaca can end a stop or leave it at its old size then, and nobody can act before
    having seen it. From the next day on, bare shares are the owner's doing.
    """
    readings, found = list(readings), set()
    for change in changes:
        after = [r.day for r in readings if r.by == "reconcile" and r.at >= change.at]
        if after and change.kind != "review":
            found.add((change.to_instrument, min(after)))
    return found


def _bare(
    readings: Iterable[Reading], by: str, settling: set[tuple[str, date]]
) -> list[str]:
    found = []
    for reading in readings:
        if reading.by != by:
            continue
        for key, quantity in (reading.without_stop or {}).items():
            if (key, reading.day) in settling:
                continue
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


def _loss_refused(check: dict[str, Any]) -> bool:
    try:
        return any(
            verdict["name"] in LOSS_CHECKS and verdict["status"] == "fail"
            for verdict in check["payload"]["checks"]
        )
    except UNREADABLE:  # the chain says what such a check is worth
        return False


def _locked(reader: _Reader, chain: _Chain) -> frozenset[date]:
    """The days the gate's own loss limits kept entries out. Nobody chose those.

    A drawdown turns the kill switch on. One turned on by a person or a model is a
    choice, and does not count.
    """
    days = {
        new_york_day(_at(check))
        for checks in chain.checks.values()
        for check in checks
        if _loss_refused(check)
    }
    since: date | None = None
    for event in reader.events("kill_switch"):
        on, day = event["payload"].get("on") is True, new_york_day(_at(event))
        if on and event["payload"].get("by") == "gate" and since is None:
            since = day
        elif not on and since is not None:
            days |= _days(since, day)
            since = None
    if since is not None:
        days |= _days(since, new_york_day(reader.now))
    return frozenset(days)


def _days(first: date, last: date) -> set[date]:
    return {first + timedelta(days=n) for n in range((last - first).days + 1)}


def _lost_files(reader: _Reader, chain: _Chain, starts: Iterable[Start]) -> list[str]:
    """Records that another record names and that are not there."""
    for kind in ("cancel", "equity_mark"):  # nothing here uses them but as evidence
        reader.events(kind)
    runs = {event["id"] for event in reader.events("reconciliation")}
    reviewed = reader.events("reconciliation_ack")
    named = {event["payload"].get("reconciliation_id") for event in reviewed}
    checks = [check for found in chain.checks.values() for check in found]
    ran = {check["payload"].get("start") for check in checks}
    lost = sorted(named - runs, key=str)
    unknown = sorted(ran - {start.id for start in starts}, key=str)
    return [f"reconciliation {item} was reviewed, and is gone" for item in lost] + [
        f"start {item} is gone, and checks ran under it" for item in unknown
    ]


def _changes(reader: _Reader) -> tuple[LedgerAdjustment, ...]:
    reader.events("adjustment")
    try:
        return recorded_adjustments(reader.ledger)
    except (OSError, *UNREADABLE):
        reader.unreadable.add("adjustment")
        return ()


def _told(change: LedgerAdjustment) -> str:
    day, name = new_york_day(change.at), change.from_instrument
    if change.kind == "review":
        return (
            f"{day}: you accepted {change.added:f} {name} as Alpaca showed it, which "
            "its fills do not explain. Nothing here can check it"
        )
    what = change.kind.replace("_", " ")
    return (
        f"{day}: a {what} of {change.removed:f} {name} into {change.added:f} "
        f"{change.to_instrument} was followed"
    )


def _open_questions(readings: tuple[Reading, ...]) -> list[str]:
    """Positions nobody can follow, as the last daily run left them."""
    daily = [reading for reading in readings if reading.by == "reconcile"]
    return [
        f"the position in {name} does not follow from its fills: accept it or close it"
        for name in sorted(daily[-1].unexplained if daily else ())
    ]


def _short_costs(orders: _Orders, readings: Iterable[Reading]) -> list[str]:
    """What a paper account leaves out of a short's result, when there was one."""
    names = {
        key
        for reading in readings
        for key, size in reading.held.items()
        if size < 0 and key_multiplier(key) == 1
    }
    for proposal_id in orders.entry_ids:
        order = orders.chain.order(proposal_id)
        if order is not None and order.purpose == "entry":
            sold = any(
                leg.side == "sell" and leg.asset_class == "stock" for leg in order.legs
            )
            names |= {order.underlying} if sold else set()
    if not names:
        return []
    return [
        f"SHORTS WERE HELD OR SENT ({', '.join(sorted(names))}). The paper account "
        "charges no borrowing fee and no dividend that went ex, so their profit here "
        "is higher than a real account's would have been",
    ]


def _indicative(orders: _Orders) -> list[str]:
    """Whether an option was ever judged on quotes that were not the exchanges' own."""
    checks = [check for found in orders.chain.checks.values() for check in found]
    seen = any(
        quote.get("indicative")
        for check in checks
        for quote in (check["payload"].get("quotes") or {}).values()
    )
    if not seen:
        return []
    return [
        "OPTIONS WERE TRADED ON INDICATIVE QUOTES, not the exchanges' own: what they "
        "cost and brought here is not what they would have in a real account"
    ]


def _notes(
    orders: _Orders,
    readings: tuple[Reading, ...],
    changes: Iterable[LedgerAdjustment],
) -> list[str]:
    looks = [reading.at for reading in readings if reading.by == "reconcile"]
    runs = [at for at, _, _ in orders.runs]
    blind = [
        new_york_day(at)
        for at, after in zip(runs, [*runs[1:], None], strict=False)
        if not any(at <= look and (after is None or look < after) for look in looks)
    ]
    found = [_told(change) for change in changes]
    found += _short_costs(orders, readings)
    found += _indicative(orders)
    seen = _bare(readings, "gateway", set())
    found += [f"{text} (seen between two runs)" for text in seen]
    if blind:
        found.append(f"{len(blind)} reconciliations have no reading, first {blind[0]}")
    return found


def gather(ledger: Ledger, strategy: str, now: datetime) -> Evidence:
    """Everything the ledger says about one strategy on one paper account."""
    reader = _Reader(ledger, now)
    starts = reader.parsed("start", _start)
    changes = _changes(reader)
    chain = _Chain(reader, strategy, starts)
    orders = _Orders(reader, chain, changes)
    trades = tuple(sorted(orders.fills.values(), key=lambda trade: trade.filled_at))
    readings = reader.parsed("reading", _reading)

    known = orders.known()
    gaps = {order_id: orders.gap(order_id) for order_id in known}
    failures = [f"order {key}: {gap}" for key, gap in gaps.items() if gap]
    failures += orders.unsent_gaps() + orders.differences()
    money, lowest = _money(readings, trades)
    failures += money + _bare(readings, "reconcile", _settling(readings, changes))

    sent = [_at(event) for event in chain.intents.values()]
    last = max((at for at, _, _ in orders.runs), default=None)
    missing = _unsettled(ledger, reader) + _unreconciled(reader, trades, last)
    if trades and (not readings or trades[0].filled_at < readings[0].at):
        missing.append("there is no reading from before the first fill")
    missing += _lost_files(reader, chain, starts) + _open_questions(readings)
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
        unattended=chain.went_unasked(),
        notes=tuple(_notes(orders, readings, changes)),
        lowest_cash=lowest,
        trades=trades,
        changes=changes,
        stopped=tuple(t for t in trades if t.broker_order_id in orders.stops),
        locked=_locked(reader, chain),
        readings=readings,
        starts=starts,
        first_sent=min(sent, default=None),
        last_reconciled=last,
        reconciled_on=frozenset(new_york_day(at) for at, _, _ in orders.runs),
    )
