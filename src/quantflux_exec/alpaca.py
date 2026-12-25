"""An Alpaca paper account behind the gate: US stocks and ETFs, long and short.

It trades on Alpaca's paper host and nowhere else (`alpaca_http`), and it refuses
an account that does not identify itself as paper. Crypto and borrowed money are
refused, and so is a short of anything that is not easy to borrow. Options are bought,
or sold where shares, cash or a bought option in the same order cover them.
Whatever it cannot read exactly is an error and never a guess, so the gate has nothing
to pass on.

What a real broker does and the simulator does not:

- An answer can be lost. An order is sent once. After that it is only looked for,
  by the client order ID, which is our proposal ID.
- An attached stop starts to work once its entry has filled in full, and then
  reserves the shares. So a flatten first cancels it, and any other exit is
  refused while it rests.
- A cancel is a request. It counts once the order reads as cancelled.
- An order can be open for a while. The gate measures positions, so one entry at
  a time may be open.

Account numbers and order text stop here. Every value passed on is a number, a
time, a symbol, one of our own words or an ID Alpaca made for an order or a fill.
"""

import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import wraps
from typing import Any, NamedTuple
from urllib.parse import quote as url_part
from uuid import uuid4

from quantflux_exec import alpaca_http, alpaca_options, options
from quantflux_exec.alpaca_http import (
    DATA_HOST,
    PAPER_HOST,
    Credentials,
    Line,
    NoAnswer,
    Reply,
)
from quantflux_exec.alpaca_lots import DAY_TRADE_WINDOW_DAYS, Unread, Walk, walk
from quantflux_exec.alpaca_shapes import (
    Account,
    Asset,
    Contract,
    Execution,
    Holding,
    LastTrade,
    LastTrades,
    MarketClock,
    MarketDay,
    OptionSnapshot,
    OptionSnapshots,
    OrderStub,
    OtherActivity,
    PlacedOrder,
    read,
    read_list,
)
from quantflux_exec.broker import (
    Adjustment,
    Book,
    BrokerError,
    BrokerOrder,
    Fill,
    OrderRecord,
    OrderRefused,
    OrderStatus,
)
from quantflux_exec.leverage import stated_multiple
from quantflux_exec.models import (
    EXCHANGE_TIME,
    Alias,
    Borrow,
    BrokerName,
    LossSale,
    OptionContract,
    Order,
    Position,
    Quote,
    key_underlying,
    order_quantities,
)
from quantflux_exec.options import our_key, read_key

STATUSES: dict[str, OrderStatus] = {
    "new": "open",
    "partially_filled": "open",
    "accepted": "open",
    "pending_new": "open",
    "accepted_for_bidding": "open",
    "pending_review": "open",
    "stopped": "open",
    "suspended": "open",
    "held": "open",
    "pending_cancel": "open",
    "pending_replace": "open",
    # Finished for today only: a good-till-cancelled order goes on tomorrow.
    "done_for_day": "open",
    "filled": "filled",
    "canceled": "cancelled",
    "expired": "cancelled",
    # Its replacement is an order of its own, which reconciliation reports.
    "replaced": "cancelled",
    "rejected": "rejected",
}
CANCELLED = frozenset({"canceled", "expired"})
FINISHED = CANCELLED | {"filled", "rejected", "replaced"}
DEAD = CANCELLED | {"rejected"}
# Longer than any run of days the market has been closed in living memory.
CALENDAR_DAYS = 14
# An order must leave this soon after it was asked for. A reconciliation trusts that
# one sent two minutes ago has reached Alpaca.
SEND_WITHIN = timedelta(seconds=45)
ORDER_PAGE = 500
FILL_PAGE = 100
MAX_PAGES = 200
SHARE_DECIMALS = 9
# docs/margin-and-short-selling: "you must have $2,000 or more account equity" to sell
# short. docs/htb-locates: "accounts limited to 1x buying power cannot open short
# positions".
SHORT_EQUITY = Decimal(2000)
SHORT_MULTIPLIER = Decimal(2)
# docs/orders-at-alpaca: an opening short sale counts at its limit price, or at 3% over
# the ask if that is more.
SHORT_MARKUP = Decimal("1.03")
# reference/patchorderbyorderid: an order in one of these states cannot be replaced.
UNMOVABLE = frozenset({"accepted", "pending_new", "pending_cancel", "pending_replace"})
# reference/optionsnapshots: "A comma-separated list of contract symbols with a limit of
# 100."
SNAPSHOTS = 100
LOOK_UP_WAITS = (0.5, 1.0, 2.0, 4.0)
# How long an entry with a stop may take to fill. A part fill has no stop at work, so
# what has not filled by then is cancelled.
ENTRY_WAITS = (1.0,) * 15
FOLLOW_UP = (
    "if only part of it has filled 15 seconds after it was sent, the rest is "
    "cancelled, and a stop order to close the part that filled, at the attached stop "
    "price and good until cancelled, is sent through the gate WITHOUT ASKING YOU AGAIN"
)
# Activities that move shares. Splits and name changes are followed when they add up;
# the reference is not exact enough about the others, so they are only named.
SHARE_ACTIVITIES = "FILL,SPLIT,NC,SPIN,MA,REO,REORG,VOF,CIL,JNLS,ACATS,FOPT,"
SHARE_ACTIVITIES += "OPEXP,OPEXC,OPASN,OPTRD"
SPLITS = {"FSPLIT": 1, "RSPLIT": -1}
NAME_CHANGES = frozenset({"SNC", "CNC", "SCNC"})
SETTLE_WAITS = (0.25, 0.5, 1.0, 1.0, 2.0)
OUR_ORDER_ID = re.compile(r"[0-9]{20}-[0-9a-f]{32}")
ORDER_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
ACTIVITY_ID = re.compile(r"[0-9]{17}::[0-9a-f-]{36}")
SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,14}")
# What a person has to know of a short, whatever its size.
SHORT_TERMS = (
    "you sell shares you do not have. A dividend that goes ex while you are short is "
    "owed by you; Alpaca's paper account does not take it from you, a real one does",
    "the lender can ask for the shares back, and Alpaca can then buy them at any price "
    "without asking you. A stock that turns hard to borrow costs a fee every day, "
    "which the paper account does not charge either",
)
# What Alpaca says when it refuses an order, and what we say. Its own text goes
# nowhere: it is data, and it can hold account values.
REASONS = (
    (
        "wash trade",
        "an open order trades the other side of this stock; cancel it first",
    ),
    ("insufficient buying power", "not enough buying power"),
    ("insufficient qty", "open orders already reserve these shares"),
    ("not fractionable", "this stock trades in whole shares only"),
    ("not allowed to short", "it would open a short"),
    ("sold short", "it would open a short"),
    ("sub-penny", "the price has too many decimals"),
    ("not authorized to trade", "the account may not trade"),
    ("liquidation only", "the account may only close positions"),
    ("stop price", "the stop price does not fit the market price"),
    ("stop_price", "the stop price does not fit the market price"),
    ("not tradable", "this stock cannot be traded"),
    ("not active", "this stock cannot be traded"),
    ("options buying power", "not enough cash for this option"),
    ("uncovered", "an option in it is sold without cover"),
    ("not eligible to trade", "the account's options level does not allow this"),
    ("options trading level", "the account's options level does not allow this"),
)


NOT_THE_ONE_SENT = (
    "Alpaca took an order that is not the one sent. Look at it in its dashboard, then "
    "run quantflux-exec-admin reconcile."
)


def _sealed(method: Callable) -> Callable:
    """Let out our own errors only. Any other one could quote what Alpaca sent."""

    @wraps(method)
    def call(*args: Any, **kwargs: Any) -> Any:
        problem = None
        try:
            return method(*args, **kwargs)
        except BrokerError:
            raise
        except Exception as exc:
            problem = type(exc).__name__
        raise BrokerError(f"The Alpaca adapter failed in {method.__name__}: {problem}")

    return call


def _plain(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _decimals(value: Decimal) -> int:
    return max(0, -value.normalize().as_tuple().exponent)


def _whole(value: Decimal) -> bool:
    return value == value.to_integral_value()


def _too_fine(price: Decimal | None) -> bool:
    """Whether a price has more decimals than US stocks trade in."""
    return price is not None and _decimals(price) > (2 if price >= 1 else 4)


def _families[StubT: OrderStub](
    orders: Sequence[StubT],
) -> list[tuple[StubT, StubT | None, bool]]:
    """Every order once, with its parent, and whether it is an attached stop.

    Alpaca nests a group's orders under the first, and marks each with the group's
    ID and its role. Either is enough: a replaced stop can lose its nesting.
    """
    pairs: dict[str, tuple[StubT, StubT | None]] = {}
    for top in orders:
        pairs.setdefault(top.id, (top, None))
        if top.order_class == "mleg":
            continue  # its legs are parts of it, and fill or end with it
        for leg in top.legs or ():
            pairs[leg.id] = (leg, top)
    entries = {
        order.group_id: order
        for order, _ in pairs.values()
        if order.group_role == "entry"
    }
    found = []
    for order, parent in pairs.values():
        if parent is None and order.group_role in ("stop_loss", "take_profit"):
            parent = entries.get(order.group_id)
        nested_stop = parent is not None and order.stop_price is not None
        stop = order.group_role == "stop_loss" or (
            order.group_role is None and nested_stop
        )
        found.append((order, parent, stop))
    return found


def _asleep(order: OrderStub, parent: OrderStub | None) -> bool:
    """A held leg does nothing until its entry has filled in full.

    The stop of a one-cancels-other pair is held too, but beside a target that works.
    """
    return (
        order.status == "held"
        and parent is not None
        and parent.group_role in ("entry", None)
        and parent.status != "filled"
    )


def _group(order: OrderStub, parent: OrderStub | None) -> str:
    return order.group_id or (parent.id if parent is not None else order.id)


def _guarded(families: Sequence[tuple[OrderStub, OrderStub | None, bool]]) -> set[str]:
    """Groups with a stop at work. Cancelling any order of one cancels its stop."""
    return {
        _group(order, parent)
        for order, parent, stop in families
        if stop and order.status not in FINISHED and not _asleep(order, parent)
    }


def no_stop(stops: Sequence[str]) -> str:
    """What to add to an answer when a sale failed after its stop was cancelled."""
    return (
        f" The cancel of its stop {', '.join(stops)} was asked for first: shares that "
        "are still held have NO STOP."
    )


def _status(order: PlacedOrder) -> OrderStatus:
    if order.status == "calculated":  # filled, or done for the day
        return "filled" if order.filled_qty == order.qty else "open"
    if order.status not in STATUSES:
        raise BrokerError("Alpaca shows an order in a state this adapter does not know")
    return STATUSES[order.status]


def _record(order: PlacedOrder, parent: PlacedOrder | None, stop: bool) -> OrderRecord:
    if order.asset_class == "us_option" or order.order_class == "mleg":
        return _option_record(order)
    if order.asset_class != "us_equity" or not SYMBOL.fullmatch(order.symbol or ""):
        raise BrokerError(
            "The paper account holds an order for something else than US stocks or "
            "their options. "
            "This adapter cannot follow it: use a paper account kept for QuantFlux."
        )
    if order.side not in ("buy", "sell"):
        raise BrokerError("Alpaca shows an order with no side")
    status = _status(order)
    quantity = order.qty
    if quantity is None:
        if status == "open":
            raise BrokerError(
                f"Order {order.id} is open for an amount in dollars, so its size is "
                "not known. Cancel it in Alpaca's dashboard."
            )
        quantity = order.filled_qty
    attached_to = None
    if stop:
        attached_to = parent.id if parent is not None else order.group_id
    ours = OUR_ORDER_ID.fullmatch(order.client_order_id) is not None
    return OrderRecord(
        broker_order_id=order.id,
        client_order_id=order.client_order_id if ours else None,
        status=status,
        quantities={order.symbol: quantity if order.side == "buy" else -quantity},
        limit_price=order.limit_price,
        stop_price=order.stop_price,
        submitted_at=order.submitted_at,
        attached_to=attached_to,
    )


def _option_record(order: PlacedOrder) -> OrderRecord:
    ours = OUR_ORDER_ID.fullmatch(order.client_order_id) is not None
    return OrderRecord(
        broker_order_id=order.id,
        client_order_id=order.client_order_id if ours else None,
        status=_status(order),
        quantities=alpaca_options.ordered(order),
        limit_price=order.limit_price,
        stop_price=order.stop_price,
        submitted_at=order.submitted_at,
    )


def _fill(item: Execution) -> Fill:
    return Fill(
        fill_id=item.id,
        broker_order_id=item.order_id,
        instrument=our_key(item.symbol),
        quantity=item.qty if item.side == "buy" else -item.qty,
        price=item.price,
        filled_at=item.transaction_time,
    )


class _Activity(NamedTuple):
    fills: tuple[Fill, ...]
    # The IDs of those Alpaca calls short sales.
    short_sales: frozenset[str]
    changes: tuple[Adjustment, ...]
    unread: tuple[Unread, ...]


def _change(pair: Sequence[OtherActivity], at: datetime) -> Adjustment | None:
    """A split or a name change, if its two entries are exactly as documented.

    One takes away every share under the old name, one adds the new count, both on the
    same day. Whether that is what was held is for the walk to say.
    """
    if len(pair) != 2 or pair[0].activity_sub_type != pair[1].activity_sub_type:
        return None
    down, up = sorted(pair, key=lambda item: item.qty)
    if not down.qty < 0 < up.qty:
        return None
    kind, same = down.activity_sub_type, down.symbol == up.symbol
    old, new = down, up
    if down.activity_type == "SPLIT":
        # A short is settled by the entry that adds shares, and owes the other's count.
        if SPLITS.get(kind) == (-down.qty > up.qty) - (-down.qty < up.qty):
            old, new = up, down
        grows = (abs(new.qty) > abs(old.qty)) - (abs(new.qty) < abs(old.qty))
        fits = same and SPLITS.get(kind) == grows
    else:
        fits = kind in NAME_CHANGES and up.qty == -down.qty and same == (kind == "CNC")
    if not fits:
        return None
    return Adjustment(
        adjustment_id=down.id,
        kind="split" if down.activity_type == "SPLIT" else "name_change",
        from_instrument=old.symbol,
        to_instrument=new.symbol,
        removed=-old.qty,
        added=new.qty,
        at=at,
    )


def _signed(item: Holding) -> Holding | None:
    """A holding with a short's size and cost below zero. None when it has no side."""
    wrong = item.side == "long" and item.qty < 0
    if item.side not in ("long", "short") or not item.qty or wrong:
        return None
    if item.side == "long":
        return item
    size = {
        "qty": -abs(item.qty),
        "qty_available": abs(item.qty_available),
        "cost_basis": -abs(item.cost_basis),
    }
    return item.model_copy(update=size)


def _measured(item: Holding) -> tuple[str, Holding | None, str | None]:
    """A holding by our key, signed, and what is wrong with it if anything is."""
    key = our_key(item.symbol)
    option = item.asset_class == "us_option" and key != item.symbol
    stock = item.asset_class == "us_equity" and SYMBOL.fullmatch(item.symbol)
    if not option and not stock:
        named = SYMBOL.fullmatch(key) is not None
        return (
            key if named else "an asset with an unusual name",
            None,
            "it is no US stock or option this adapter can measure. Close it in "
            "Alpaca's dashboard",
        )
    if stock and not item.current_price:
        raise BrokerError("Alpaca shows a stock without a price")
    wrong = None
    if item.current_price is None:
        wrong = "Alpaca shows no price for this option"
        item = item.model_copy(update={"current_price": Decimal(0)})
    signed = _signed(item)
    if signed is None:
        wrong = (
            "Alpaca shows it as neither long nor short. Look at it in Alpaca's "
            "dashboard"
        )
    return key, signed, wrong


def _page_ends(items: Sequence[Any]) -> str | None:
    """The ID to go on from, or None when a page does not say.

    The two entries of an exercise can share one ID, and a page can end between them.
    So a page that ends with one is read again from there.
    """
    ids = [item.get("id") if isinstance(item, dict) else None for item in items]
    last = items[-1]
    if (
        isinstance(last, dict)
        and last.get("activity_type") in alpaca_options.OPTION_ACTIVITIES
    ):
        earlier = [found for found in ids if found != ids[-1]]
        ids = earlier or ids
    return ids[-1] if isinstance(ids[-1], str) else None


def _without(items: list[Any], again: list[Any]) -> list[Any]:
    """A page without what is only on it because the page before was cut short."""
    left = list(again)
    found = []
    for item in items:
        if item in left:
            left.remove(item)
        else:
            found.append(item)
    return found


def _day_starts(day: date) -> datetime:
    return datetime.combine(day, time(), EXCHANGE_TIME)


def _named(item: OtherActivity) -> list[Unread]:
    """An entry that cannot be followed, in words, if it says which stock."""
    if not SYMBOL.fullmatch(item.symbol or ""):
        return []
    kind = item.activity_type[:8] if item.activity_type.isalpha() else "unknown"
    what = f"Alpaca posted an entry of type {kind} for it on {item.date or 'no date'}"
    at = (
        alpaca_options.posted_at(item.id)
        if item.date is None
        else _day_starts(item.date)
    )
    return [Unread(item.symbol, what, at)]


def _followable(item: OtherActivity) -> bool:
    return (
        item.activity_type in ("SPLIT", "NC")
        and item.status == "executed"
        and item.date is not None
        and bool(item.qty)
        and SYMBOL.fullmatch(item.symbol or "") is not None
        and ACTIVITY_ID.fullmatch(item.id) is not None
    )


def _changes(
    items: Sequence[OtherActivity],
) -> tuple[tuple[Adjustment, ...], tuple[Unread, ...]]:
    """The corporate actions that can be followed, and those that can only be named."""
    groups: dict[tuple, list[OtherActivity]] = {}
    unread = []
    for item in items:
        if not _followable(item):
            unread += _named(item)
            continue
        # The two entries of a split share a name. Those of a name change share a count.
        shared = item.symbol if item.activity_type == "SPLIT" else abs(item.qty)
        groups.setdefault((item.activity_type, item.date, shared), []).append(item)
    changes = []
    for (_, day, _), pair in groups.items():
        change = _change(pair, _day_starts(day))
        if change is not None:
            changes.append(change)
        else:
            unread += [entry for item in pair for entry in _named(item)]
    return tuple(changes), tuple(unread)


def _check_borrow(asset: Asset | None) -> None:
    """reference/get-v2-assets and docs/margin-and-short-selling, "Check Borrow Status":
    an easy-to-borrow stock can be sold short as it is. Any other needs a locate, which
    a paper account cannot get (docs/idempotency)."""
    if asset is None or not asset.shortable or asset.borrow_status != "easy_to_borrow":
        raise OrderRefused(
            "Refused: Alpaca does not list this stock as shortable and easy to borrow "
            "right now"
        )


def _reason(reply: Reply) -> str:
    text = ""
    if isinstance(reply.body, dict):
        text = str(reply.body.get("message", "")).lower()
    for phrase, ours in REASONS:
        if phrase in text:
            return ours
    return f"HTTP {reply.status}, for a reason this adapter does not know"


class AlpacaPaperBroker:
    """The gateway's broker for one Alpaca paper account."""

    name: BrokerName = "alpaca"
    simulated = False

    @property
    def paper(self) -> bool:
        """Whether this account has identified itself as paper (`_account`)."""
        return self._identity is not None and self._identity[0].startswith("PA")

    def closed_since(self) -> datetime | None:
        return None  # it sends while the market trades, on the last trade's price

    # Alpaca's market data agreement, section 9(i): no prices through an MCP server.
    prices_to_model = False
    follow_up = FOLLOW_UP

    @_sealed
    def __init__(
        self,
        credentials: Credentials,
        account_alias: Alias,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        reviews: Callable[[], Sequence[Adjustment]] = lambda: (),
        indicative_quotes: bool = False,
    ) -> None:
        # docs/historical-option-data: the free feed's "quotes are not actual OPRA
        # quotes". Without the owner's word only the real ones are asked for.
        self._option_feed = "indicative" if indicative_quotes else "opra"
        # Positions the owner has reviewed, from the ledger.
        self._reviews = reviews
        self._trading = Line(
            PAPER_HOST, {"GET", "POST", "PATCH", "DELETE"}, credentials
        )
        self._prices = Line(DATA_HOST, {"GET"}, credentials)
        self._alias = account_alias
        self._clock = clock
        self._multiples: dict[tuple[str, date], Decimal | None] = {}
        self._contracts: dict[tuple[str, date], Contract | None] = {}
        self._waited_for: dict[str, str] = {}
        # Fills whose order was waited for once.
        self._waited_orders: set[str] = set()
        # The order each leg belongs to: fills may name either.
        self._parents: dict[str, str] = {}
        # Every order Alpaca has shown.
        self._shown: set[str] = set()
        self._identity: tuple[str, str] | None = None
        self._kill_switch_on: Callable[[], bool] = lambda: False
        # Shares each order had filled when it was last read.
        self._filled: dict[str, Decimal] = {}
        # The last trading day before a day, once looked up.
        self._sessions: dict[date, date] = {}
        self._account()

    def __repr__(self) -> str:
        return f"AlpacaPaperBroker({self._alias})"

    def account_aliases(self) -> dict[str, str]:
        """Alpaca's names for this account, for the ledger to replace with ours."""
        return dict.fromkeys(self._identity, self._alias)

    # Reading -------------------------------------------------------------

    def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        reply = self._trading.get(path, params)
        if reply.status == 404:
            raise BrokerError(f"Alpaca does not know {path.split('/')[2]}")
        return reply.body

    def _account(self) -> Account:
        """The account, once it has shown that it is the same paper account."""
        account = read(Account, self._get("/v2/account"))
        # Alpaca numbers paper accounts PA..., as in its reference's example. The host
        # already takes paper keys only; this is the second, independent proof.
        if not re.fullmatch(r"PA[A-Z0-9_]+", account.account_number):
            raise BrokerError("Refused: this account does not identify itself as paper")
        identity = (account.account_number, account.id)
        if self._identity not in (None, identity):
            raise BrokerError("Refused: these keys now open another account")
        self._identity = identity
        if account.currency != "USD":
            raise BrokerError("The paper account is not in US dollars")
        return account

    def _pages(self, path: str, size: int, params: dict[str, str], cursor: str):
        """Every item of a list, oldest first. A list cut short raises."""
        seen: set[str] = set()
        after: dict[str, str] = {}
        again: list[Any] = []
        for _ in range(MAX_PAGES):
            items = self._get(path, params | after)
            if not isinstance(items, list):
                raise BrokerError(f"Alpaca's list of {path.split('/')[2]} is no list")
            yield from _without(items, again)
            # Whether a page of orders counts nested ones is not documented, so only
            # an empty page ends that list.
            if not items or (len(items) < size and cursor == "page_token"):
                return
            last = _page_ends(items)
            if last is None or last in seen:
                raise BrokerError("Alpaca's pages do not advance")
            seen.add(last)
            after = {cursor: last}
            ids = [item.get("id") if isinstance(item, dict) else None for item in items]
            again = items[len(ids) - ids[::-1].index(last) :]
        raise BrokerError("The account has more history than this adapter reads")

    def _raw_orders(self) -> list[Any]:
        params = {
            "status": "all",
            "limit": str(ORDER_PAGE),
            "direction": "asc",
            "nested": "true",
        }
        return list(self._pages("/v2/orders", ORDER_PAGE, params, "after_order_id"))

    @_sealed
    def order_history(self) -> tuple[OrderRecord, ...]:
        families = _families(read_list(PlacedOrder, self._raw_orders()))
        guarded = _guarded(families)
        by_id = {order.id: order for order, _, _ in families}
        records = []
        for order, parent, stop in families:
            if _asleep(order, parent):
                continue
            # A target beside a working stop goes with it, so the two are one: neither
            # is a rival a flatten could cancel alone.
            paired = parent is not None and _group(order, parent) in guarded
            records.append(_record(order, parent, stop or paired))
            self._shown.add(order.id)
            if order.order_class == "mleg":
                self._parents |= {leg.id: order.id for leg in order.legs or ()}
                self._filled[order.id] = alpaca_options.filled(order)
                continue
            # A replacement may carry the fills of the first, which are listed there.
            before = by_id.get(order.replaces)
            if order.replaces is None or (before is not None and not before.filled_qty):
                self._filled[order.id] = order.filled_qty
        return tuple(records)

    def _read_activity(self) -> _Activity:
        params = {
            "activity_types": SHARE_ACTIVITIES,
            "page_size": str(FILL_PAGE),
            "direction": "asc",
        }
        raw = list(
            self._pages("/v2/account/activities", FILL_PAGE, params, "page_token")
        )
        others, moved, garbled, short_sales = [], [], [], set()
        fills: dict[str, Fill] = {}
        for value in raw:
            if isinstance(value, dict) and value.get("activity_type") == "FILL":
                item = read(Execution, value)
                fills[item.id] = _fill(item)
                if item.side == "sell_short":
                    short_sales.add(item.id)
                continue
            try:
                entry = read(OtherActivity, value)
            except BrokerError:
                garbled += self._garbled(value)
                continue
            of_options = entry.activity_type in alpaca_options.OPTION_ACTIVITIES
            (moved if of_options else others).append(entry)
        events, unclear = alpaca_options.option_events(moved)
        # A stable sort, so fills of one moment keep Alpaca's order.
        ordered = tuple(
            sorted([*fills.values(), *events], key=lambda fill: fill.filled_at)
        )
        changes, unread = _changes(others)
        unread = (*unread, *unclear, *garbled)
        return _Activity(ordered, frozenset(short_sales), changes, unread)

    def _by_order(self, activity: _Activity) -> _Activity:
        """The same, with the fill of a leg under the order it is a part of."""
        fills = tuple(
            fill.model_copy(
                update={
                    "broker_order_id": self._parents.get(
                        fill.broker_order_id, fill.broker_order_id
                    )
                }
            )
            for fill in activity.fills
        )
        return activity._replace(fills=fills)

    @staticmethod
    def _garbled(value: Any) -> list[Unread]:
        """An entry that cannot be read is about its stock, if it names one."""
        symbol = value.get("symbol") if isinstance(value, dict) else None
        if isinstance(symbol, str):
            symbol = our_key(symbol)
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(key_underlying(symbol)):
            return []  # should it move a share, the positions show it
        what = "Alpaca posted an entry for it that cannot be read"
        return [Unread(symbol, what, alpaca_options.posted_at(value.get("id")))]

    def _activity(self) -> _Activity:
        """Fills and corporate actions, once the fills cover what the orders say."""
        for wait in (*SETTLE_WAITS, None):
            activity = self._read_activity()
            if self._unknown_legs(activity):  # the orders say of which they are
                self.order_history()
            unknown = self._unknown_legs(activity)
            activity = self._by_order(activity)
            listed: dict[str, Decimal] = {}
            for fill in activity.fills:
                so_far = listed.get(fill.broker_order_id, Decimal(0))
                listed[fill.broker_order_id] = so_far + abs(fill.quantity)
            covered = all(listed.get(k, 0) >= size for k, size in self._filled.items())
            ids = {fill.fill_id for fill in unknown}
            if covered and (ids <= self._waited_orders or wait is None):
                self._waited_orders = ids
                return self._timed(self._without_orders(activity))
            if wait is not None:
                alpaca_http._pause(wait)
        raise BrokerError(
            "Alpaca has not listed every fill of an order yet. Try again."
        )

    def _unknown_legs(self, activity: _Activity) -> list[Fill]:
        """Option fills of an order nobody has shown yet: maybe a leg of another."""
        shown = self._shown.union(self._parents, self._parents.values())
        return [
            fill
            for fill in activity.fills
            if fill.event is None
            and ":" in fill.instrument
            and fill.broker_order_id not in shown
        ]

    def _without_orders(self, activity: _Activity) -> _Activity:
        """The same, with a word on every option that such a fill is about."""
        what = "Alpaca posted a fill for it and shows no order it belongs to"
        named = tuple(
            Unread(key, what, None, always=True)
            for key in {fill.instrument for fill in self._unknown_legs(activity)}
        )
        return activity._replace(unread=(*activity.unread, *named))

    @_sealed
    def executions(self) -> tuple[Fill, ...]:
        """Every fill, once it covers what the orders read so far say they filled.

        A fill of an unknown order is held back: the ledger would keep it under an ID
        that can turn out to be a leg's.
        """
        activity = self._activity()
        unknown = self._unknown_legs(activity)
        return tuple(fill for fill in activity.fills if fill not in unknown)

    def _walk(self) -> Walk:
        return self._followed(self._activity())

    def _followed(self, activity: _Activity) -> Walk:
        changes = (*activity.changes, *self._reviews())
        return walk(activity.fills, changes, activity.unread, activity.short_sales)

    def _timed(self, activity: _Activity) -> _Activity:
        """What options did, at the start of their day where only that adds up.

        Alpaca says the day and not the hour. After the close is the rule.
        """
        days = {
            (
                key_underlying(fill.instrument),
                fill.filled_at.astimezone(EXCHANGE_TIME).date(),
            )
            for fill in activity.fills
            if fill.event
        }
        for name, day in sorted(days):
            gaps = self._followed(activity).gaps.keys()
            if not any(key_underlying(key) == name for key in gaps):
                continue
            for moved in alpaca_options.by_day(activity.fills, name, day):
                other = activity._replace(fills=moved)
                if len(self._followed(other).gaps) < len(gaps):
                    activity = other
                    break
        return activity

    @_sealed
    def adjustments(self) -> tuple[tuple[Adjustment, ...], frozenset[str]]:
        _, history, unexplained = self._positions()
        applied = tuple(
            change
            for change in history.applied
            if not {change.from_instrument, change.to_instrument} & unexplained.keys()
        )
        return applied, frozenset(unexplained)

    def heed(self, kill_switch_on: Callable[[], bool]) -> None:
        self._kill_switch_on = kill_switch_on

    def _holdings(self) -> tuple[dict[str, Holding], dict[str, str]]:
        """US stocks, and what else the account holds, in our words.

        A short comes back with its size and its cost below zero. The reference does not
        say which sign Alpaca gives them, so only `side` is believed.
        """
        held, other = {}, {}
        for item in read_list(Holding, self._get("/v2/positions")):
            key, holding, wrong = _measured(item)
            if holding is not None:
                held[key] = holding
            if wrong is not None:
                other[key] = wrong
        return held, other

    def _positions(self) -> tuple[dict[str, Holding], Walk, dict[str, str]]:
        """Positions, the activities behind them, and where the two disagree.

        A disagreement with no known cause may be a fill on its way, so it is looked at
        again before it counts.
        """
        for wait in (*SETTLE_WAITS, None):
            (held, other), history = self._holdings(), self._walk()
            differ = {
                symbol: (
                    f"Alpaca shows {held[symbol].qty if symbol in held else 0:f} "
                    f"{symbol}, and its fills and the actions followed give "
                    f"{history.held(symbol):f}"
                )
                for symbol in sorted(held.keys() | history.lots.keys())
                if history.held(symbol) != (held[symbol].qty if symbol in held else 0)
            }
            known = differ.keys() <= history.gaps.keys() | other.keys()
            # On paper what became of an option is posted the day after. What was waited
            # for once is not waited for again.
            if known or differ == self._waited_for or wait is None:
                break
            alpaca_http._pause(wait)
        self._waited_for = differ
        other |= {
            key: "; ".join(filter(None, (other.get(key), why)))
            for key, why in self._changed_contracts(held).items()
        }
        reasons = {
            symbol: "; ".join(
                part[symbol] for part in (differ, history.gaps, other) if symbol in part
            )
            for symbol in sorted(differ.keys() | history.gaps.keys() | other.keys())
        }
        return held, history, reasons

    def _changed_contracts(self, held: dict[str, Holding]) -> dict[str, str]:
        """Held options that deliver something else than 100 shares, in words."""
        found = {}
        for key in held:
            name, option = read_key(key)
            if option is None:
                continue
            try:
                contract = self._contract(name, option)
            except BrokerError:
                found[key] = "what this option delivers could not be read"
                continue
            if contract is None or not options.standard(contract, name):
                found[key] = (
                    "Alpaca does not show this option as one for 100 shares: a split "
                    "or a special dividend can have changed it. What it is worth and "
                    "what it covers are not known here"
                )
        return found

    @_sealed
    def review(self, symbol: str, quantity: Decimal) -> Adjustment:
        """The position Alpaca shows, as a new starting point the owner accepts.

        `quantity` is what the owner expects to see. The fills must stand still while it
        is read, so that none is counted on both sides.
        """
        before = self._activity().fills
        history = self._walk()
        held, other = self._holdings()
        at = self._clock()
        if self._activity().fills != before:
            raise BrokerError("An order filled while the position was read. Try again.")
        if symbol in other:
            raise BrokerError(f"{symbol} cannot be accepted: {other[symbol]}.")
        shows = held[symbol].qty if symbol in held else Decimal(0)
        if shows != quantity:
            raise BrokerError(f"Alpaca shows {shows:f} {symbol}, not {quantity:f}")
        if symbol not in self._positions()[2]:
            raise BrokerError(
                f"The position in {symbol} already follows from its fills"
            )
        return Adjustment(
            adjustment_id=f"review-{uuid4().hex}",
            kind="review",
            from_instrument=symbol,
            to_instrument=symbol,
            removed=history.held(symbol),
            added=shows,
            at=at,
            cost_basis=held[symbol].cost_basis if symbol in held else Decimal(0),
        )

    def _last_session(self, today: date) -> date:
        """The trading day before today, from Alpaca's own calendar."""
        if today not in self._sessions:
            params = {
                "start": (today - timedelta(days=CALENDAR_DAYS)).isoformat(),
                "end": today.isoformat(),
            }
            days = read_list(MarketDay, self._get("/v2/calendar", params))
            earlier = [item.date for item in days if item.date < today]
            if not earlier:
                raise BrokerError("Alpaca's calendar shows no recent trading day")
            self._sessions[today] = max(earlier)
        return self._sessions[today]

    def _day_start(self, account: Account, today: date) -> Decimal:
        """Equity at the last trading day's close, or 0 when Alpaca does not show it.

        The gate's daily-loss check fails every entry on 0 and lets a close through. An
        error here would stop a flatten too, which has no use for the figure.
        """
        try:
            current = account.balance_asof == self._last_session(today)
        except BrokerError:
            current = False
        return account.last_equity if current and account.last_equity else Decimal(0)

    @_sealed
    def book(self, account_alias: str, today: date) -> Book:
        account = self._account()
        held, history, unexplained = self._positions()
        contracts = {key: read_key(key) for key in held}
        seen = self._option_quotes({key for key, (_, o) in contracts.items() if o})
        return Book(
            unexplained=unexplained,
            equity=account.equity,
            cash=account.cash,
            day_start_equity=self._day_start(account, today),
            maintenance_requirement=account.maintenance_margin,
            positions=tuple(
                Position(
                    account_alias=account_alias,
                    broker=self.name,
                    underlying=contracts[symbol][0],
                    asset_class="option" if contracts[symbol][1] else "stock",
                    option=contracts[symbol][1],
                    quantity=item.qty,
                    cost_basis=item.cost_basis,
                    price=item.current_price,
                    # Without one the gate counts the option as its shares.
                    delta=seen[symbol].delta if symbol in seen else None,
                    # Today when it is not known: the day-trade check then counts it.
                    opened_on=(
                        today
                        if symbol in unexplained
                        else history.last_bought(symbol) or today
                    ),
                )
                for symbol, item in sorted(held.items())
            ),
        )

    @_sealed
    def quotes(self, keys: set[str]) -> dict[str, Quote]:
        """The last trade of each stock, at the time the exchange gave it.

        From IEX, the one feed a paper account may read. A trade that is malformed,
        cancelled or corrected is left out, and the gate then fails.
        """
        symbols = sorted(key for key in keys if SYMBOL.fullmatch(key))
        found = self._option_quotes({key for key in keys if ":" in key})
        if not symbols:
            return found
        reply = self._prices.get(
            "/v2/stocks/trades/latest", {"symbols": ",".join(symbols), "feed": "iex"}
        )
        if reply.status == 404:
            return found
        answer = read(LastTrades, reply.body)
        if answer.currency not in (None, "USD"):
            raise BrokerError("Alpaca's prices are not in US dollars")
        quotes = found
        for symbol in symbols:
            try:
                trade = read(LastTrade, answer.trades.get(symbol))
            except BrokerError:
                continue
            if trade.u in (None, "corrected"):
                quotes[symbol] = Quote(price=trade.p, as_of=trade.t)
        return quotes

    def _option_quotes(self, keys: set[str]) -> dict[str, Quote]:
        """Bid, ask and delta of each contract, from the feed the owner allowed.

        reference/optionsnapshots. One that is malformed, or a feed the account may not
        read, leaves the quote out, and the gate then refuses an entry.
        """
        wanted = {options.occ(*read_key(key)): key for key in keys}
        names, quotes = sorted(wanted), {}
        for start in range(0, len(names), SNAPSHOTS):
            some = names[start : start + SNAPSHOTS]
            params = {"symbols": ",".join(some), "feed": self._option_feed}
            try:
                reply = self._prices.get("/v1beta1/options/snapshots", params)
                shown = read(OptionSnapshots, reply.body).snapshots
            except BrokerError:
                continue
            for name in some:
                try:
                    one = read(OptionSnapshot, shown.get(name))
                except BrokerError:
                    continue
                seen = one.latest_quote
                if seen.ap <= 0:
                    continue
                quotes[wanted[name]] = Quote(
                    price=(seen.bp + seen.ap) / 2,
                    as_of=seen.t,
                    delta=one.greeks.delta if one.greeks else None,
                    bid=seen.bp,
                    ask=seen.ap,
                    indicative=self._option_feed == "indicative",
                )
        return quotes

    def _contract(self, name: str, option: OptionContract) -> Contract | None:
        """What a contract delivers, looked up once a day."""
        symbol = options.occ(name, option)
        key = (symbol, self._clock().astimezone(EXCHANGE_TIME).date())
        if key not in self._contracts:
            reply = self._trading.get(f"/v2/options/contracts/{symbol}")
            found = None if reply.status == 404 else read(Contract, reply.body)
            if found is not None and found.symbol != symbol:
                raise BrokerError("Alpaca answered for another contract")
            self._contracts[key] = found
        return self._contracts[key]

    def _asset(self, symbol: str) -> Asset | None:
        reply = self._trading.get(f"/v2/assets/{url_part(symbol, safe='')}")
        if reply.status == 404:
            return None
        asset = read(Asset, reply.body)
        if asset.symbol != symbol:
            raise BrokerError("Alpaca answered for another symbol")
        return asset

    @_sealed
    def borrow(self, symbol: str) -> Borrow | None:
        asset = self._asset(symbol) if SYMBOL.fullmatch(symbol) else None
        known = ("easy_to_borrow", "hard_to_borrow")
        if asset is None or asset.borrow_status not in known:
            return None
        return Borrow(
            shortable=asset.shortable,
            easy_to_borrow=asset.borrow_status == "easy_to_borrow",
        )

    @_sealed
    def leverage(self, symbol: str) -> Decimal | None:
        """From the name Alpaca lists it under, looked up once a day."""
        key = (symbol, self._clock().astimezone(EXCHANGE_TIME).date())
        if key not in self._multiples:
            asset = self._asset(symbol) if SYMBOL.fullmatch(symbol) else None
            self._multiples[key] = stated_multiple(asset.name if asset else None)
        return self._multiples[key]

    @_sealed
    def day_trades_5d(self, today: date) -> int:
        """Counted from the fills: Alpaca stopped giving a count when the rule ended."""
        days = self._walk().day_trades
        return sum(0 <= (today - day).days <= DAY_TRADE_WINDOW_DAYS for day in days)

    @_sealed
    def loss_sales(self, since: date) -> tuple[LossSale, ...]:
        losses = self._walk().losses
        return tuple(sale for sale in losses if sale.sold_on >= since)

    # What may be sent ------------------------------------------------------

    def refusal(self, order: Order) -> str | None:
        if all(leg.asset_class == "option" for leg in order.legs):
            why = options.refusal(order)
            return why and f"The Alpaca paper adapter does not support {why}."
        leg = order.legs[0]
        entry = order.purpose == "entry"
        kinds = {item.asset_class for item in order.legs}
        prices = (order.limit_price, order.stop_price, order.attached_stop)
        rules = (
            (kinds != {"stock"}, f"{' and '.join(sorted(kinds))} orders"),
            (
                entry and leg.side == "sell" and order.attached_stop is None,
                "a short without a stop",
            ),
            (
                entry and leg.side == "sell" and not _whole(order.quantity),
                "a fraction of a share sold short",
            ),
            (not SYMBOL.fullmatch(order.underlying), "this kind of symbol"),
            (_decimals(order.quantity) > SHARE_DECIMALS, "shares past 9 decimals"),
            (any(_too_fine(price) for price in prices), "prices finer than a cent"),
            (
                not _whole(order.quantity) and order.attached_stop is not None,
                "a stop attached to a fraction of a share: it would lapse at the close",
            ),
        )
        for applies, what in rules:
            if applies:
                return (
                    f"The Alpaca paper adapter does not support {what}. "
                    "It trades US stocks and ETFs, long, or short with a stop, and "
                    "their options."
                )
        return None

    def _time_in_force(self, order: Order) -> str:
        """A stop has to outlive the day. Alpaca takes fractions for the day only."""
        if options.is_option(order):
            return "day"
        if not _whole(order.quantity) or order.order_type == "market":
            return "day"
        if order.purpose == "entry" and order.attached_stop is None:
            return "day"
        return "gtc"

    def terms(self, order: Order) -> tuple[str, ...]:
        day = "time in force: day; what has not filled by the close is cancelled"
        gtc = "time in force: until cancelled; Alpaca cancels it itself after 90 days"
        lines = ["venue: Alpaca PAPER account"]
        lines.append(day if self._time_in_force(order) == "day" else gtc)
        if order.attached_stop is not None:
            lines.append(
                "the attached stop starts to work once the entry has filled in full. "
                "What has not filled 15 seconds after it was sent is cancelled"
            )
            lines.append(self.follow_up)
        if options.is_option(order):
            if self._option_feed == "indicative":
                lines.append(
                    "THE OPTION QUOTES ARE INDICATIVE: Alpaca says that they are not "
                    "the exchanges' own. What it really costs can differ"
                )
            return (*lines, *options.terms(order))
        if order.purpose == "entry" and order.legs[0].side == "sell":
            lines += SHORT_TERMS
        if order.purpose == "flatten":
            lines.append(
                "any stop attached to this position is cancelled first; if the sale "
                "then fails, the shares have no stop"
            )
        return tuple(lines)

    def _body(self, order: Order, client_order_id: str) -> dict[str, Any]:
        if options.is_option(order):
            return alpaca_options.body(order, client_order_id, _plain)
        entry = order.purpose == "entry"
        body: dict[str, Any] = {
            "symbol": order.underlying,
            "qty": _plain(order.quantity),
            "side": order.legs[0].side,
            "type": order.order_type,
            "time_in_force": self._time_in_force(order),
            "client_order_id": client_order_id,
            # Alpaca refuses a close marked so when it would go past flat.
            "position_intent": order.legs[0].side
            + ("_to_open" if entry else "_to_close"),
            "extended_hours": False,
        }
        if order.limit_price is not None:
            body["limit_price"] = _plain(order.limit_price)
        if order.stop_price is not None:
            body["stop_price"] = _plain(order.stop_price)
        if order.attached_stop is not None:
            body["order_class"] = "oto"
            body["stop_loss"] = {"stop_price": _plain(order.attached_stop)}
        return body

    def _check_market(self, order: Order) -> None:
        """Everything that must hold for the account, the stock and the hour."""
        account = self._account()
        if account.status not in ("ACTIVE", "PAPER_ONLY"):
            raise OrderRefused("Refused: the paper account is not active")
        blocks = (
            account.account_blocked,
            account.trading_blocked,
            account.trade_suspended_by_user,
        )
        if any(blocks):
            raise OrderRefused("Refused: trading is blocked on the paper account")
        if order.purpose != "flatten":
            self._check_open()
        if options.is_option(order):
            if order.purpose == "entry":
                self._check_stock(order)
                self._check_option_entry(order, account)
            return  # what is held can be closed, whatever became of its stock
        asset = self._check_stock(order)
        if order.purpose == "entry":
            self._check_entry(order, account, asset)

    def _check_stock(self, order: Order) -> Asset:
        asset = self._asset(order.underlying)
        if asset is None or asset.asset_class != "us_equity":
            raise OrderRefused("Refused: Alpaca lists no such US stock or ETF")
        if asset.status != "active" or not asset.tradable:
            raise OrderRefused("Refused: Alpaca does not trade this stock now")
        if not _whole(order.quantity) and not asset.fractionable:
            raise OrderRefused("Refused: this stock trades in whole shares only")
        return asset

    def _check_open(self) -> None:
        if not read(MarketClock, self._get("/v2/clock")).is_open:
            raise OrderRefused(
                "Refused: the market is closed, and an order sent now would wait for a "
                "price nobody has seen. Only a flatten may wait for the open."
            )

    @staticmethod
    def _opening(
        records: Sequence[OrderRecord], held: dict[str, Holding], symbol: str | None
    ) -> list[str]:
        """Open orders that would open or add to a position, in one stock or in any."""
        found = []
        for record in records:
            if record.status != "open" or record.attached_to is not None:
                continue
            for key, quantity in record.quantities.items():
                size = held[key].qty if key in held else Decimal(0)
                if symbol in (None, key) and size * quantity >= 0:
                    found.append(record.broker_order_id)
        return found

    def _loose_stops(
        self, records: Sequence[OrderRecord], held: dict[str, Holding], symbol: str
    ) -> list[str]:
        """Stops that would trade more than is held, once somebody else closed it.

        A recalled short is bought back by Alpaca itself, and its stop can stay.
        """
        found, sizes = [], {1: Decimal(0), -1: Decimal(0)}
        for record in records:
            if record.status == "open" and record.stop_price is not None:
                quantity = record.quantities.get(symbol, Decimal(0))
                filled = self._filled.get(record.broker_order_id, Decimal(0))
                sizes[1 if quantity > 0 else -1] += max(
                    Decimal(0), abs(quantity) - filled
                )
                found += [record.broker_order_id] if quantity else []
        size = held[symbol].qty if symbol in held else Decimal(0)
        fits = sizes[-1] <= max(size, 0) and sizes[1] <= max(-size, 0)
        return [] if fits else found

    def _check_option_entry(self, order: Order, account: Account) -> None:
        """What an option entry needs of the account, its contracts and the book."""
        needed = options.level(order)
        if (account.options_trading_level or 0) < needed:
            raise OrderRefused(
                f"Refused: this needs options level {needed}, and the account does not "
                "show it. Set it in the account's settings."
            )
        for leg in order.legs:
            contract = self._contract(order.underlying, leg.option)
            if contract is None or not contract.tradable or contract.status != "active":
                raise OrderRefused("Refused: Alpaca does not trade this contract now")
            if not options.standard(contract, order.underlying):
                raise OrderRefused(
                    "Refused: this contract delivers something else than 100 shares"
                )
        records, held = self.order_history(), self._holdings()[0]
        waiting = self._opening(records, held, None)
        if waiting:
            raise self._still_open(waiting[0])
        for key, size in order_quantities(order).items():
            if key in held and held[key].qty * size < 0:
                raise OrderRefused(
                    "Refused: the account holds the other side of one of these "
                    "options. Close that first."
                )
        self._check_option_cash(order, account, held)

    def _check_option_cash(
        self, order: Order, account: Account, held: dict[str, Holding]
    ) -> None:
        """The account's own cash, less all that is promised already, has to do."""
        leg = order.legs[0]
        if len(order.legs) == 1 and leg.side == "sell" and leg.option.right == "call":
            shares = held.get(order.underlying)
            if shares is None or shares.qty_available < 100 * order.quantity:
                raise OrderRefused(
                    "Refused: the shares that would cover this call are not free"
                )
        own = self._own_cash(account, held)
        if options.cash_needed(order) > own:
            raise OrderRefused(
                "Refused: the account's own cash does not cover the most this can come "
                "to owe, beside what is promised already."
            )

    @staticmethod
    def _own_cash(account: Account, held: dict[str, Holding]) -> Decimal:
        """Cash that is neither borrowed, nor owed for a short, nor kept for options."""
        owed = account.short_market_value
        if owed is None:
            raise OrderRefused(
                "Refused: Alpaca does not show what the account is short"
            )
        # What a short was sold for is in the cash, and is owed. As much again is kept
        # for it, as if it had been bought.
        books: dict[str, dict[OptionContract, Decimal]] = {}
        owed = abs(owed)
        for key, item in held.items():
            name, option = read_key(key)
            if option is not None:
                books.setdefault(name, {})[option] = item.qty
                # What a sold option is worth is in that figure too. The most it can
                # come to owe is taken off below.
                sold = min(Decimal(0), item.qty) * item.current_price
                owed += sold * options.OPTION_MULTIPLIER
        free = account.cash - 2 * max(Decimal(0), owed)
        if options.naked_calls({key: item.qty for key, item in held.items()}):
            raise OrderRefused(
                "Refused: a call is sold here without cover. Buy it back first."
            )
        for name, contracts in books.items():
            shares = held[name].qty if name in held else Decimal(0)
            free -= options.worst_payout(options.without_covered(contracts, shares))
        return min(free, account.non_marginable_buying_power)

    @staticmethod
    def _still_open(order_id: str) -> OrderRefused:
        return OrderRefused(
            f"Refused: entry {order_id} is still open. The gate measures "
            "positions, so it cannot see that one: wait for it or cancel it."
        )

    def _check_entry(self, order: Order, account: Account, asset: Asset) -> None:
        short = order.legs[0].side == "sell"
        if short:
            self._check_short(account, asset)
        price = order.limit_price or Decimal(0)
        if short:
            price *= SHORT_MARKUP
        held = self._holdings()[0]
        own = self._own_cash(account, held)
        if not price or order.quantity * price > own:
            raise OrderRefused(
                "Refused: the account's own cash does not cover this order, and this "
                "adapter does not borrow money. A short has to be covered like a buy."
            )
        holding = held.get(order.underlying)
        if holding is not None and (holding.qty < 0) != short:
            raise OrderRefused(
                "Refused: the account holds the other side of this stock, so this "
                "would close it and not open anything. Close it with an exit first."
            )
        records = self.order_history()
        loose = self._loose_stops(records, held, order.underlying)
        if loose:
            raise OrderRefused(
                f"Refused: stop {loose[0]} is for more shares than are held, so it "
                "would open a position. Cancel it, or flatten what is held, first."
            )
        waiting = self._opening(records, held, None)
        if waiting:
            raise self._still_open(waiting[0])

    def _check_short(self, account: Account, asset: Asset) -> None:
        if account.equity < SHORT_EQUITY:
            raise OrderRefused(
                "Refused: Alpaca lets an account sell short from $2,000 of equity"
            )
        if account.shorting_enabled is not True:
            raise OrderRefused("Refused: short selling is turned off for this account")
        if account.multiplier is None or account.multiplier < SHORT_MULTIPLIER:
            raise OrderRefused(
                "Refused: a margin multiplier under 2 cannot sell short. Set it in the "
                "account's settings."
            )
        _check_borrow(asset)

    def _last_look(self, order: Order) -> None:
        """What has to hold when an entry is sent, and not only when it is checked."""
        if order.purpose != "entry":
            return
        if order.legs[0].side == "sell" and not options.is_option(order):
            _check_borrow(self._asset(order.underlying))
        if self._kill_switch_on():
            raise OrderRefused("Refused: the kill switch was turned on")

    # Sending ---------------------------------------------------------------

    @_sealed
    def submit(self, order: Order, client_order_id: str, today: date) -> BrokerOrder:
        """Send an order once, and find out what became of it."""
        cancelled: list[str] = []
        send_by = self._clock() + SEND_WITHIN
        problem: BrokerError | None = None
        try:
            refusal = self.refusal(order)
            if refusal is not None:
                raise OrderRefused(refusal)
            if not OUR_ORDER_ID.fullmatch(client_order_id):
                raise OrderRefused("Refused: that is not a proposal ID")
            earlier = self.find(client_order_id)
            if earlier is not None:
                return earlier
            self._check_market(order)
            if order.purpose != "entry":
                self._free_shares(order, cancelled, send_by)
            self._last_look(order)
            if not cancelled and self._clock() > send_by:
                raise OrderRefused(
                    "Refused: Alpaca answered too slowly, so what was checked is old. "
                    "Nothing was sent."
                )
            result = self._send(order, client_order_id)
            if order.attached_stop is not None:
                result = self._watch(result)
        except BrokerError as exc:
            problem = exc
        if problem is not None:
            if not cancelled:
                raise problem
            left = type(problem)(f"{problem}{no_stop(cancelled)}")
            left.stops_cancelled = tuple(cancelled)
            raise left
        return result.model_copy(update={"stops_cancelled": tuple(cancelled)})

    def _watch(self, result: BrokerOrder) -> BrokerOrder:
        """Give an entry with a stop its time to fill, then cancel what is left.

        It never raises: the order exists, and whoever sent it must record it.
        """
        try:
            for wait in ENTRY_WAITS:
                if result.status != "open":
                    return result
                if self._kill_switch_on():
                    break
                alpaca_http._pause(wait)
                result = self._read_back(result.broker_order_id)
            if result.status == "open":
                self._cancel(result.broker_order_id)
                result = self._read_back(result.broker_order_id)
        except BrokerError:
            pass
        return result

    def _read_back(self, order_id: str) -> BrokerOrder:
        body = self._get(f"/v2/orders/{order_id}", {"nested": "true"})
        return self._result(read(PlacedOrder, body), True)

    def _send(self, order: Order, client_order_id: str) -> BrokerOrder:
        try:
            reply = self._trading.send(
                "POST", "/v2/orders", body=self._body(order, client_order_id)
            )
        except NoAnswer:
            reply = None
        if reply is not None and reply.status == 200:
            return self._confirmed(order, client_order_id, reply.body)
        refused = reply is not None and reply.status in (400, 401, 403, 404, 422)
        if refused and "client_order_id" not in str(reply.body):
            raise OrderRefused(f"Alpaca refused the order: {_reason(reply)}.")
        return self._look_up(client_order_id)

    def _confirmed(self, order: Order, client_order_id: str, body: Any) -> BrokerOrder:
        """The order in Alpaca's answer, if it is the one that was sent."""
        placed = read(PlacedOrder, body)
        if options.is_option(order):
            return self._confirmed_option(order, client_order_id, placed)
        side, prices = order.legs[0].side, (order.limit_price, order.stop_price)
        sent = (client_order_id, order.underlying, side, order.quantity, *prices)
        got = (placed.client_order_id, placed.symbol, placed.side, placed.qty)
        if (*got, placed.limit_price, placed.stop_price) != sent:
            raise BrokerError(NOT_THE_ONE_SENT)
        return self._result(placed, order.attached_stop is not None)

    def _confirmed_option(
        self, order: Order, client_order_id: str, placed: PlacedOrder
    ) -> BrokerOrder:
        sent = (client_order_id, order.limit_price, order_quantities(order))
        got = placed.client_order_id, placed.limit_price
        if (*got, alpaca_options.ordered(placed)) != sent:
            raise BrokerError(NOT_THE_ONE_SENT)
        self._parents |= {part.id: placed.id for part in placed.legs or ()}
        return self._result(placed, False)

    def _look_up(self, client_order_id: str) -> BrokerOrder:
        """Find an order whose answer was lost. It is never sent again."""
        for wait in LOOK_UP_WAITS:
            alpaca_http._pause(wait)
            try:
                found = self.find(client_order_id)
            except BrokerError:
                continue
            if found is not None:
                return found
        raise BrokerError(
            "Alpaca did not say whether it took the order, and does not show it. It "
            "may still appear, so it was not sent again. New entries wait until "
            "quantflux-exec-admin reconcile has run."
        )

    @_sealed
    def find(self, client_order_id: str) -> BrokerOrder | None:
        reply = self._trading.get(
            "/v2/orders:by_client_order_id", {"client_order_id": client_order_id}
        )
        if reply.status == 404:
            return None
        placed = read(PlacedOrder, reply.body)
        if placed.client_order_id != client_order_id:
            raise BrokerError("Alpaca answered for another order")
        return self._result(placed, placed.group_role == "entry")

    def _result(self, placed: PlacedOrder, has_stop: bool) -> BrokerOrder:
        if has_stop and not placed.legs:
            body = self._get(f"/v2/orders/{placed.id}", {"nested": "true"})
            placed = read(PlacedOrder, body)
        stops = [
            leg for leg, _, stop in _families([placed]) if stop and leg.id != placed.id
        ]
        return BrokerOrder(
            broker_order_id=placed.id,
            status=_status(placed),
            stop_order_id=stops[0].id if stops else None,
            stop_works=not has_stop or any(leg.status not in DEAD for leg in stops),
        )

    @staticmethod
    def _attached_stops(records: Sequence[OrderRecord], symbol: str) -> list[str]:
        return [
            record.broker_order_id
            for record in records
            if record.status == "open"
            and record.attached_to is not None
            and symbol in record.quantities
        ]

    def _closable(self, order: Order, held: dict[str, Holding]) -> Holding:
        """What an order closes. A sale closes a long and a buy closes a short."""
        sign = 1 if order.legs[0].side == "sell" else -1
        holding = held.get(order.underlying)
        if holding is None or holding.qty * sign < order.quantity:
            side = "hold" if sign > 0 else "owe"
            raise OrderRefused(f"Refused: the account does not {side} that many shares")
        return holding

    def _refuse_uncovering(
        self, order: Order, records: Sequence[OrderRecord], held: dict[str, Holding]
    ) -> None:
        """No sale of shares that a call still waiting to be sold would stand on.

        The sale of a call that was bought is none of those.
        """

        def opens_a_call(key: str, quantity: Decimal) -> bool:
            name, option = read_key(key)
            if name != order.underlying or option is None or option.right != "call":
                return False
            size = held[key].qty if key in held else Decimal(0)
            return quantity < 0 and size + quantity < 0

        for record in records:
            size = sum(map(abs, record.quantities.values()))
            left = 1 - self._filled.get(record.broker_order_id, Decimal(0)) / size
            calls = any(
                opens_a_call(key, quantity * left)
                for key, quantity in record.quantities.items()
            )
            if record.status == "open" and calls and order.legs[0].side == "sell":
                raise OrderRefused(
                    f"Refused: order {record.broker_order_id} sells calls on this "
                    "stock. Cancel it before the shares go."
                )

    def _check_closable_options(
        self, order: Order, held: dict[str, Holding], records: Sequence[OrderRecord]
    ) -> None:
        """Every leg closes what is held and free. All of them go in one order."""
        for key, size in order_quantities(order).items():
            entries = self._opening(records, held, key)
            if entries:
                raise OrderRefused(
                    f"Refused: entry {entries[0]} is still open in this option. Cancel "
                    "it first, then close what is held."
                )
            item = held.get(key)
            if item is None or item.qty * size >= 0 or abs(item.qty) < abs(size):
                raise OrderRefused(
                    "Refused: the account does not hold that many of one of these "
                    "options, or holds the other side"
                )
            if item.qty_available < abs(size):
                raise OrderRefused(
                    "Refused: open orders reserve these options. Cancel them first."
                )

    def _free_shares(
        self, order: Order, cancelled: list[str], send_by: datetime
    ) -> None:
        """Make sure an order that closes has shares to close, and never passes flat.

        `cancelled` collects each stop as it goes, so that an error on the way out
        still says which ones are gone.
        """
        symbol = order.underlying
        held = self._holdings()[0]
        records = self.order_history()
        if options.is_option(order):
            self._check_closable_options(order, held, records)
            return
        holding = self._closable(order, held)
        self._refuse_uncovering(order, records, held)
        entries = self._opening(records, held, symbol)
        if entries:
            # Its stop would wake for the whole of it, past what this leaves. And Alpaca
            # takes no market order beside one on the other side.
            raise OrderRefused(
                f"Refused: entry {entries[0]} is still open in this stock. Cancel it "
                "first, then close what is held."
            )
        stops = self._attached_stops(records, symbol)
        everything = order.purpose == "flatten" and order.quantity == abs(holding.qty)
        if holding.qty_available >= order.quantity and not (stops and everything):
            return  # no stop needs these shares
        if not stops:
            raise OrderRefused(
                "Refused: open orders reserve these shares. Cancel them first."
            )
        if order.purpose != "flatten":
            raise OrderRefused(
                f"Refused: the attached stop {stops[0]} reserves the shares, and "
                "Alpaca takes no second exit beside it. Only a flatten can replace it."
            )
        if order.order_type != "market" or order.quantity != abs(holding.qty):
            raise OrderRefused(
                "Refused: an attached stop rests, and it must go before Alpaca takes "
                "this order. Flatten the whole position at market, so that nothing is "
                "left without a stop."
            )
        if self._clock() > send_by:
            return  # too late to send, and the stop is still there
        for stop_id in stops:
            cancelled.append(stop_id)  # from here on it may be gone
            if not self._cancel(stop_id):
                raise OrderRefused(
                    f"Refused: the cancel of stop {stop_id} is not confirmed. It may "
                    "have filled. Check the position and try again."
                )
        self._wait_for_shares(order)

    def _wait_for_shares(self, order: Order) -> None:
        for wait in SETTLE_WAITS:
            holding = self._holdings()[0].get(order.underlying)
            if holding is None or abs(holding.qty) != order.quantity:
                break
            if holding.qty_available >= order.quantity:
                return
            alpaca_http._pause(wait)
        raise OrderRefused(
            "Refused: the position changed, or its shares were not released, while its "
            "stop was cancelled. Check it and flatten again."
        )

    # Cancelling --------------------------------------------------------------

    def _cancel(self, order_id: str) -> bool:
        """Ask for a cancel, then wait until the order reads as cancelled."""
        with suppress(NoAnswer):  # it may have arrived: the order itself says
            self._trading.send("DELETE", f"/v2/orders/{order_id}")
        for wait in SETTLE_WAITS:
            reply = self._trading.get(f"/v2/orders/{order_id}")
            if reply.status == 404:
                return False
            status = read(OrderStub, reply.body).status
            if status in FINISHED:
                return status in CANCELLED
            alpaca_http._pause(wait)
        return False

    @_sealed
    def replace_stop(
        self, broker_order_id: str, order: Order, client_order_id: str, today: date
    ) -> BrokerOrder:
        """Move a stop by Alpaca's own replacement, which leaves one of the two at rest.

        reference/patchorderbyorderid: "If the existing open order is filled before the
        replacing (new) order reaches the execution venue, the replacing (new) order is
        rejected."
        """
        refusal = self.refusal(order)
        if refusal is not None:
            raise OrderRefused(refusal)
        known = OUR_ORDER_ID.fullmatch(client_order_id)
        if not known or not ORDER_ID.fullmatch(broker_order_id):
            raise OrderRefused("Refused: that is not an order ID")
        earlier = self.find(client_order_id)
        if earlier is not None:
            return earlier
        self._check_open()
        self._check_movable(broker_order_id, order)
        try:
            reply = self._trading.send(
                "PATCH",
                f"/v2/orders/{broker_order_id}",
                body={
                    "stop_price": _plain(order.stop_price),
                    "client_order_id": client_order_id,
                },
            )
        except NoAnswer:
            reply = None
        if reply is not None and reply.status in (400, 401, 403, 404, 422):
            raise OrderRefused(
                f"Alpaca refused to move the stop: {_reason(reply)}."
                f"{self._old_stop(broker_order_id)}"
            )
        if reply is not None and reply.status == 200:
            placed = self._confirmed(order, client_order_id, reply.body)
        else:
            placed = self._look_up(client_order_id)
        return self._settled(broker_order_id, placed)

    def _check_movable(self, order_id: str, order: Order) -> None:
        old = self._one(order_id)
        if old is None or _status(old) != "open" or old.stop_price is None:
            raise OrderRefused(
                "Refused: that stop no longer rests. Check the position."
            )
        same = (order.underlying, order.legs[0].side, order.quantity)
        if (old.symbol, old.side, old.qty) != same or old.filled_qty:
            raise OrderRefused("Refused: that stop is for other shares. It stays.")
        if old.status in UNMOVABLE or old.status == "held":
            raise OrderRefused(
                "Refused: Alpaca cannot move that stop in the state it is in. It stays."
            )

    def _one(self, order_id: str) -> PlacedOrder | None:
        reply = self._trading.get(f"/v2/orders/{order_id}")
        return None if reply.status == 404 else read(PlacedOrder, reply.body)

    def _old_stop(self, order_id: str) -> str:
        """What became of the stop that was to be moved."""
        try:
            old = self._one(order_id)
        except BrokerError:
            old = None
        if old is not None and _status(old) == "open":
            return " The old stop still rests as it was."
        if old is not None and old.status == "filled":
            return " The old stop has filled."
        return " The old stop may be gone: shares still held may have NO STOP."

    def _settled(self, old_id: str, placed: BrokerOrder) -> BrokerOrder:
        """Wait until it is plain which of the two stops there is.

        It never raises: the replacement exists, and whoever sent it must record it.
        Only an old stop that reads as replaced was replaced.
        """
        new_id = placed.broker_order_id
        for wait in SETTLE_WAITS:
            try:
                new, old = self._one(new_id), self._one(old_id)
                if new is not None and old is not None:
                    if new.status in DEAD:
                        return self._not_moved(new_id, old_id)
                    if old.status == "filled":
                        # What it guarded is closed, so the new one must not rest.
                        self._cancel(new_id)
                        return self._not_moved(new_id, old_id)
                    if old.status in FINISHED:
                        return self._result(new, False)
            except BrokerError:
                pass
            alpaca_http._pause(wait)
        note = (
            ". Alpaca has NOT CONFIRMED the move: until it has, the old stop may be "
            "the one at rest. Look at the portfolio"
        )
        return placed.model_copy(update={"note": note})

    def _not_moved(self, new_id: str, old_id: str) -> BrokerOrder:
        new = self._one(new_id)
        status = "rejected" if new is None else _status(new)
        note = f". Alpaca did not move the stop.{self._old_stop(old_id)}"
        if status == "open":
            note += " The new one may still rest: cancel it."
        if status == "filled":
            note += " The new one HAS FILLED AS WELL: look at the position."
        return BrokerOrder(broker_order_id=new_id, status=status, note=note)

    @_sealed
    def cancel(self, broker_order_id: str) -> bool:
        """Cancel an open order. False when it filled first or is still on its way."""
        if not ORDER_ID.fullmatch(broker_order_id):
            raise BrokerError("That is not an Alpaca order ID")
        families = _families(read_list(OrderStub, self._raw_orders()))
        for order, parent, stop in families:
            if order.id != broker_order_id or order.status in FINISHED:
                continue
            # A stop that sleeps now can be awake when the cancel arrives.
            if stop and (_asleep(order, parent) or not self._opening_stops([order])):
                raise BrokerError(
                    "An attached stop is not cancelled by itself. Cancel its entry "
                    "while that is open, or flatten the position."
                )
            if not stop and _group(order, parent) in _guarded(families):
                raise BrokerError(
                    "Alpaca would cancel this order's stop with it. Cancel it in "
                    "Alpaca's dashboard if you mean to."
                )
            return self._cancel(order.id)
        return False

    def _cancellable(self) -> Iterator[str]:
        """Open orders, whatever they trade, that no position relies on for a stop.

        Alpaca cancels a whole group with any one of its orders, so the target beside
        a working stop stays too. What can still fill comes first; which stops guard
        nothing takes longer to find out.
        """
        families = _families(read_list(OrderStub, self._raw_orders()))
        guarded, stops = _guarded(families), []
        for order, parent, stop in families:
            if order.status in FINISHED or _asleep(order, parent):
                continue
            if stop or order.stop_price is not None:
                stops.append(order)
            elif _group(order, parent) not in guarded:
                yield order.id
        yield from self._opening_stops(stops)

    def _opening_stops(self, stops: Sequence[OrderStub]) -> list[str]:
        """Those stops that would open a position or add to one, and so guard nothing.

        With nothing shown as held that takes proof: the fills cover what every order
        says it filled, they add up to nothing, and the stock never changed its name.
        A position that lags the fill of its entry must not lose its stop.
        """
        if not stops:
            return []
        try:
            self.order_history()  # so that every fill of an order is waited for
            held, history, unexplained = self._positions()
        except BrokerError:
            return []
        renamed = {
            name
            for change in history.applied
            if change.from_instrument != change.to_instrument
            for name in (change.from_instrument, change.to_instrument)
        }
        found = []
        for order in stops:
            symbol = our_key(order.symbol or "")
            holding, buys = held.get(symbol), order.side == "buy"
            if holding is None:
                opens = symbol not in unexplained.keys() | renamed
            else:
                opens = (holding.qty > 0) == buys
            if opens:
                found.append(order.id)
        return found

    @_sealed
    def cancel_all(self) -> int:
        done, unconfirmed = 0, []
        for order_id in self._cancellable():
            try:
                confirmed = self._cancel(order_id)
            except BrokerError:
                confirmed = False
            if confirmed:
                done += 1
            else:
                unconfirmed.append(order_id)
        if unconfirmed:
            raise BrokerError(
                f"Cancelled {done} open orders. The cancel of {', '.join(unconfirmed)} "
                "is not confirmed: check those in Alpaca's dashboard."
            )
        return done


def account_scope(alias: str) -> str:
    """The ledger namespace of a paper account. It lasts across restarts."""
    return f"paper-{alias}"
