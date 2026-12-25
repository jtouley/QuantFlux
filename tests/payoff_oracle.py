"""What option positions pay and owe, by brute force and none of the package's maths.

A book is a list of (contract, quantity), and shares are the contract None.
"""

from datetime import date
from decimal import Decimal

from exec_fixtures import QUOTES, contract, key, leg, order, quote

from quantflux_exec.models import Order

FIRST, LAST = date(2026, 4, 17), date(2026, 5, 15)
STRIKES = (80, 90, 100, 110, 120)
FAR = 10_000  # above every strike, where only what is not covered still loses
CHAIN = [
    contract(strike, right, expiry)
    for expiry in (FIRST, LAST)
    for strike in STRIKES
    for right in ("call", "put")
]
Book = list[tuple]


def _price(option) -> str:
    strike, later = int(option.strike), option.expiry == LAST
    inside = 100 - strike if option.right == "call" else strike - 100
    return str(max(0, inside) + (2 if later else 1) * (5 - abs(strike - 100) // 10))


MARKET = {"ACME": QUOTES["ACME"]} | {
    key(option): quote(_price(option), "0.5" if option.right == "call" else "-0.5")
    for option in CHAIN
}


def pays(book: Book, spot: int) -> Decimal:
    """What the options of a book are worth at their end, at one price of the stock."""
    total = Decimal(0)
    for option, quantity in book:
        if option is not None:
            gain = spot - option.strike
            gain = gain if option.right == "call" else -gain
            total += quantity * 100 * max(Decimal(0), gain)
    return total


def naked_calls(book: Book) -> Decimal:
    """Calls sold beyond the calls that live as long and the shares."""
    calls = [(o.expiry, q) for o, q in book if o is not None and o.right == "call"]
    bare = max(-sum(q for ends, q in calls if ends >= since) for since in (FIRST, LAST))
    shares = sum(quantity for option, quantity in book if option is None)
    return max(Decimal(0), bare - Decimal(max(0, shares)) / 100)


def puts_owe(book: Book) -> Decimal:
    """What the puts of a book certainly can take: all together at one price, or the
    later ones once the earlier are gone."""
    puts = [(o, q) for o, q in book if o is not None and o.right == "put"]
    late = [(o, q) for o, q in puts if o.expiry == LAST]
    return max(-pays(some, spot) for some in (puts, late) for spot in (0, *STRIKES))


def cost(legs: Book) -> Decimal:
    """What one unit of an order costs, for each share a contract is for."""
    return sum(
        ((1 if q > 0 else -1) * MARKET[key(option)].price for option, q in legs),
        Decimal(0),
    )


def as_order(legs: Book, limit: Decimal | None = None, **fields) -> Order:
    """An order for these legs at the market's price, or at a limit of its own."""
    quantity = fields.pop("quantity", 1)
    if limit is None:
        limit = cost(legs) if len(legs) > 1 else MARKET[key(legs[0][0])].price
    if len(legs) == 1:
        quantity *= abs(legs[0][1])
    if fields.get("purpose") == "flatten":
        fields["order_type"] = "market"
    else:
        fields["limit_price"] = limit
    sides = [leg("buy" if q > 0 else "sell", option=option) for option, q in legs]
    return order(*sides, quantity=quantity, **fields)
