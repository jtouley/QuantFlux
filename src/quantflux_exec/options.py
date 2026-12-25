"""What holds for an option order whoever fills it: its shape, its risk, its dates.

Pure. The simulator and the Alpaca adapter refuse the same orders for the same reasons,
and say the same of them. The gate judges size, cash and cover.
"""

import re
from collections.abc import Iterable, Mapping
from datetime import date, time, timedelta
from decimal import Decimal
from math import gcd
from typing import Any

from quantflux_exec.models import (
    OPTION_MULTIPLIER,
    Leg,
    OptionContract,
    Order,
    instrument_key,
)

# A contract as the exchanges write it. A digit after the root marks a contract that a
# split or a special dividend has changed: it delivers something else.
OCC = re.compile(r"([A-Z]{1,6}[0-9]?)([0-9]{6})([CP])([0-9]{8})")
ROOT = re.compile(r"[A-Z]{1,6}")
CHANGED_ROOT = re.compile(r"[A-Z]{1,6}[0-9]?")
MILLS = Decimal(1000)
# docs/options-orders names no hour. Options on some broad ETFs trade until 16:15, so
# what options do by themselves is booked after that.
LAST_TRADE = time(16, 20)


def occ(underlying: str, option: OptionContract) -> str:
    strike = int(option.strike * MILLS)
    return f"{underlying}{option.expiry:%y%m%d}{option.right[0].upper()}{strike:08d}"


def read_occ(symbol: str) -> tuple[str, OptionContract] | None:
    """The root and the contract a symbol names, or None when it names no option."""
    match = OCC.fullmatch(symbol)
    if match is None:
        return None
    root, day, right, strike = match.groups()
    try:
        expiry = date(2000 + int(day[:2]), int(day[2:4]), int(day[4:]))
    except ValueError:
        return None
    price = Decimal(strike) / MILLS
    if price <= 0:
        return None
    kind = "call" if right == "C" else "put"
    return root, OptionContract(expiry=expiry, strike=price, right=kind)


def our_key(symbol: str) -> str:
    """A symbol as this gateway writes it. Only options get a form of their own."""
    found = read_occ(symbol)
    return symbol if found is None else instrument_key(*found)


def read_key(key: str) -> tuple[str, OptionContract | None]:
    """An instrument key taken apart again."""
    name, colon, rest = key.partition(":")
    if not colon:
        return name, None
    expiry, right, strike = rest.split(":")
    kind = "call" if right == "C" else "put"
    contract = OptionContract(
        expiry=date.fromisoformat(expiry), strike=Decimal(strike), right=kind
    )
    return name, contract


def is_option(order: Order) -> bool:
    return order.legs[0].option is not None


def _uncapped(legs: Iterable[Leg]) -> set[str]:
    """Rights of which an order sells more than it buys."""
    net: dict[str, Decimal] = {}
    for leg in legs:
        right = leg.option.right
        net[right] = net.get(right, Decimal(0)) + leg.sign * leg.ratio
    return {right for right, ratio in net.items() if ratio < 0}


def refusal(order: Order) -> str | None:
    """Why no broker here takes such an option order, in words, or None.

    docs/options-trading: whole contracts, no attached stop. docs/options-level-3-
    trading: up to four legs, ratios in lowest terms, each sold leg covered within the
    order.
    """
    entry, several = order.purpose == "entry", len(order.legs) > 1
    root = ROOT if entry else CHANGED_ROOT
    sizes = [order.quantity, *(leg.ratio for leg in order.legs)]
    whole = all(size == size.to_integral_value() for size in sizes)
    expiries = {leg.option.expiry for leg in order.legs}
    rules = (
        (not root.fullmatch(order.underlying), "options on this kind of symbol"),
        (not whole, "a fraction of a contract"),
        (
            whole and several and gcd(*(int(leg.ratio) for leg in order.legs)) != 1,
            "leg ratios that are not in their lowest terms",
        ),
        (order.attached_stop is not None, "a stop attached to an option"),
        (order.order_type not in ("limit", "market"), "stop orders on options"),
        (entry and order.order_type != "limit", "an option entry without a limit"),
        (entry and len(expiries) > 1, "an entry with more than one expiry"),
        (
            entry and several and bool(_uncapped(order.legs)),
            "a spread that sells more than it buys",
        ),
    )
    return next((what for applies, what in rules if applies), None)


def level(order: Order) -> int:
    """The options level an entry needs, by docs/options-trading, "Trading Levels"."""
    if len(order.legs) > 1:
        return 3
    return 2 if order.legs[0].side == "buy" else 1


def intrinsic(option: OptionContract, spot: Decimal) -> Decimal:
    gain = spot - option.strike if option.right == "call" else option.strike - spot
    return max(Decimal(0), gain)


Cap = tuple[OptionContract, OptionContract, Decimal]


def capped(
    net: dict[OptionContract, Decimal],
) -> tuple[list[Cap], list[tuple[OptionContract, Decimal]]]:
    """Which long option caps which short one, among options of one right.

    A long option caps a short one when it expires no earlier. Returns the
    (short, long, contracts) pairs, then the (short, contracts) left uncapped.
    """
    longs = sorted(
        ([option, quantity] for option, quantity in net.items() if quantity > 0),
        key=lambda item: item[0].expiry,
    )
    shorts = sorted(
        ((option, -quantity) for option, quantity in net.items() if quantity < 0),
        key=lambda item: item[0].expiry,
        reverse=True,
    )
    caps, left = [], []
    for option, short in shorts:
        for long in longs:
            used = min(long[1], short)
            if long[0].expiry >= option.expiry and used > 0:
                caps.append((option, long[0], used))
                long[1] -= used
                short -= used
        if short > 0:
            left.append((option, short))
    return caps, left


def worst_payout(options: Mapping[OptionContract, Decimal]) -> Decimal:
    """The most a set of options can cost at expiry, whatever was paid for them.

    docs/options-level-3-trading, "How do we calculate maintenance margin
    requirements?": the worst of the payoffs at every strike and at zero, for each
    expiry by itself. Here the expiries are added up, which is never less.

    Where a call is capped only by one that ends later, the calls are counted in pairs
    instead, each at what lies between its strikes: a bought call then caps one sold
    call and is worth nothing more. A sold call that nothing caps has no such figure:
    the covered ones are taken out before.
    """
    calls = {option: size for option, size in options.items() if option.right == "call"}
    ends = {option.expiry for option in options}
    total = Decimal(0)
    if any(sum(n for o, n in calls.items() if o.expiry == end) < 0 for end in ends):
        options = {o: size for o, size in options.items() if o not in calls}
        for short, long, size in capped(calls)[0]:
            total += intrinsic(short, long.strike) * size
    for expiry in ends:
        group = {o: size for o, size in options.items() if o.expiry == expiry}
        spots = [Decimal(0), *(option.strike for option in group)]
        worst = min(
            sum(size * intrinsic(option, spot) for option, size in group.items())
            for spot in spots
        )
        total -= min(Decimal(0), worst)
    return total * OPTION_MULTIPLIER


def share_basis(option: OptionContract, premium: Decimal) -> Decimal:
    """What shares an option moved count at: the strike, with what the option cost or
    brought in."""
    return option.strike + (premium if option.right == "call" else -premium)


def without_covered(
    options: Mapping[OptionContract, Decimal], shares: Decimal
) -> dict[OptionContract, Decimal]:
    """A book of one stock without the sold calls its shares cover: first those that no
    bought call caps, then the dearest."""
    left, free = dict(options), max(Decimal(0), shares) // OPTION_MULTIPLIER
    calls = {option: size for option, size in options.items() if option.right == "call"}
    sold = [(option, -size) for option, size in calls.items() if size < 0]
    dearest = sorted(sold, key=lambda item: item[0].strike)
    for option, size in [*capped(calls)[1], *dearest]:
        used = min(free, size, -left[option])
        left[option] += used
        free -= used
    return left


def _by_stock(sizes: Mapping[str, Decimal]) -> dict[str, dict[OptionContract, Decimal]]:
    """The options of an account, by their stock."""
    books: dict[str, dict[OptionContract, Decimal]] = {}
    for key, size in sizes.items():
        name, option = read_key(key)
        if option is not None:
            books.setdefault(name, {})[option] = size
    return books


def cash_kept(sizes: Mapping[str, Decimal]) -> Decimal:
    """The most the options an account holds can come to owe, beside its shares."""
    return sum(
        (
            worst_payout(without_covered(book, sizes.get(name, Decimal(0))))
            for name, book in _by_stock(sizes).items()
        ),
        Decimal(0),
    )


def cash_needed(order: Order) -> Decimal:
    """The cash an option entry ties up: what it costs, and what it can come to owe.

    Nothing for a covered call, which the shares cover.
    """
    legs = {leg.option: leg.sign * leg.ratio * order.quantity for leg in order.legs}
    paid = order.limit_price * order.quantity * OPTION_MULTIPLIER
    if len(order.legs) > 1:
        return max(Decimal(0), worst_payout(legs) + paid)
    leg = order.legs[0]
    if leg.side == "buy":
        return paid
    return worst_payout(legs) if leg.option.right == "put" else Decimal(0)


def terms(order: Order) -> tuple[str, ...]:
    """What a person has to know of an option order beside its fields."""
    lines = []
    last = min(leg.option.expiry for leg in order.legs)
    sells = any(leg.side == "sell" for leg in order.legs)
    if order.purpose != "entry":
        return ()
    lines.append(
        f"it expires on {last}. An option worth a cent or more then is exercised by "
        "itself, and Alpaca can close it on that day from 3:30 PM New York time, at "
        "any price, when the account cannot carry what follows. Close it before"
    )
    if not sells:
        return tuple(lines)
    lines.append(
        "whoever holds the option you sell can exercise it on ANY day, not only on "
        "the last"
    )
    if len(order.legs) > 1:
        lines.append(
            "if only the leg you sold is exercised, you are left with stock: SHORT it "
            "for a call, or with the shares and their price to pay for a put. Your "
            "bought leg still limits the loss, until it is sold or expires"
        )
    elif order.legs[0].option.right == "call":
        lines.append(
            "your shares are then sold at the strike, whatever they are worth. That is "
            "most likely the day before a dividend, and you then do not get it"
        )
    else:
        lines.append("you then buy the shares at the strike, whatever they are worth")
    return tuple(lines)


def next_weekday(day: date) -> date:
    """Holidays are not known here, so whoever warns looks two of these ahead."""
    return day + timedelta(days={4: 3, 5: 2}.get(day.weekday(), 1))


def naked_calls(sizes: Mapping[str, Decimal]) -> dict[str, Decimal]:
    """Calls sold beyond what bought calls and shares cover, by stock."""
    books = {
        name: {option: size for option, size in book.items() if option.right == "call"}
        for name, book in _by_stock(sizes).items()
    }
    left = {
        name: sum((size for _, size in capped(calls)[1]), Decimal(0))
        - max(Decimal(0), sizes.get(name, Decimal(0))) / OPTION_MULTIPLIER
        for name, calls in books.items()
    }
    return {name: size for name, size in left.items() if size > 0}


def _naked(sizes: Mapping[str, Decimal]) -> str:
    found = naked_calls(sizes)
    if not found:
        return ""
    which = ", ".join(f"{size:f} on {name}" for name, size in sorted(found.items()))
    return (
        f" NAKED CALLS: {which}. They are sold and nothing covers them, so the "
        "loss has NO LIMIT. Buy them back now."
    )


def watch(sizes: Mapping[str, Decimal], today: date) -> str:
    """What the holder of options has to see to now, in words, or nothing.

    `sizes` holds every position by its key.
    """
    texts, soon, over = [_naked(sizes)], [], []
    for key in sorted(sizes):
        name, option = read_key(key)
        if option is None:
            continue
        if option.expiry < today:
            over.append(key)
        elif option.expiry <= next_weekday(next_weekday(today)):
            soon.append(f"{key} on {option.expiry}")
        left_short = sizes.get(name, Decimal(0)) < 0
        if left_short and option.right == "call" and sizes[key] > 0:
            texts.append(
                f" YOU ARE SHORT {-sizes[name]:f} {name} beside a bought call {key}. "
                "If a sold call was exercised, that is why. The loss is limited only "
                "while the bought call lives: buy the shares back first, "
                "then sell the call."
            )
    if soon:
        texts.append(
            f" EXPIRES SOON: {', '.join(soon)}. Close it before 3:30 PM New York time "
            "of that day. After that the broker can close it at any price, a spread's "
            "sold leg alone, and what is worth a cent or more is exercised."
        )
    if over:
        texts.append(
            f" EXPIRED: {', '.join(over)}. The broker still shows it, or has not said "
            "what became of it."
        )
    return "".join(dict.fromkeys(texts))


def standard(contract: Any, underlying: str) -> bool:
    """Whether a contract delivers 100 shares of its stock, and nothing else.

    reference/get-options-contracts: `size` is what is delivered and `multiplier` what
    the premium counts for. Both are always 100 in a standard contract.
    """
    if contract.size != 100 or contract.multiplier != 100:
        return False
    if contract.underlying_symbol != underlying or contract.root_symbol != underlying:
        return False
    delivers = contract.deliverables
    return delivers is None or (
        len(delivers) == 1
        and delivers[0].type == "equity"
        and delivers[0].symbol == underlying
        and delivers[0].amount == 100
    )
