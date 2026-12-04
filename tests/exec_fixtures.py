"""Synthetic limits, quotes and orders shared by the gateway tests."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from quantflux_exec.gate import GateContext
from quantflux_exec.models import (
    Leg,
    OptionContract,
    Order,
    Portfolio,
    Position,
    Quote,
    Regime,
    RiskLimits,
    Strategy,
    instrument_key,
)

NOW = datetime(2026, 3, 4, 15, 0, tzinfo=UTC)
TODAY = date(2026, 3, 4)
EXPIRY = date(2026, 4, 17)
ALIAS = "qf-alpaca-paper"

LIMITS = RiskLimits.model_validate(
    {
        "mode": "paper",
        "accounts": {"alpaca": ALIAS},
        "options": {
            "max_premium_per_trade_pct": 2,
            "max_premium_total_pct": 10,
            "min_days_to_expiry": 7,
        },
        "shorts": {"max_per_name_pct": 5, "max_gross_pct": 25},
        "margin": {
            "max_gross_exposure_ratio": "1.5",
            "min_maintenance_cushion_pct": 15,
            "assumed_maintenance_rate_pct": 30,
        },
        "crypto_max_pct": 15,
        "position_max_per_underlying_pct": 10,
        "order": {
            "max_limit_distance_pct": 1,
            "llm_orders_per_day": 10,
            "proposal_ttl_seconds": 900,
        },
        "loss": {"max_daily_loss_pct": 2, "max_drawdown_pct": 10},
        "day_trades": {"max_per_5_days": 3},
        "freshness": {
            "llm_quote_seconds": 900,
            "runner_quote_seconds": 5,
            "regime_seconds": 86400,
        },
        "wash_sale": {"window_days": 30, "advisory": False},
        "near_limit_fraction": "0.8",
    }
)
LIVE = LIMITS.model_copy(
    update={"mode": "live", "accounts": {"alpaca": ALIAS, "robinhood": "qf-rh-agentic"}}
)

STRATEGY = Strategy(
    id="swing",
    asset_classes={"stock", "option", "crypto", "short"},
    universe={"ACME", "BTC/USD"},
    runner_orders_per_day=2,
)


def contract(strike: int, right: str = "call", expiry: date = EXPIRY) -> OptionContract:
    return OptionContract(expiry=expiry, strike=Decimal(strike), right=right)


def key(option: OptionContract | None = None, underlying: str = "ACME") -> str:
    return instrument_key(underlying, option)


def quote(price: str, delta: str | None = None, age: int = 60) -> Quote:
    return Quote(
        price=Decimal(price),
        as_of=NOW - timedelta(seconds=age),
        delta=None if delta is None else Decimal(delta),
    )


QUOTES = {
    "ACME": quote("100"),
    "BTC/USD": quote("50000"),
    key(contract(100)): quote("5", "0.5"),
    key(contract(110)): quote("2", "0.25"),
    key(contract(100, "put")): quote("4", "-0.5"),
    key(contract(90, "put")): quote("1", "-0.2"),
}


def leg(
    side: str = "buy",
    asset_class: str = "stock",
    option: OptionContract | None = None,
    effect: str = "open",
    ratio: int = 1,
) -> Leg:
    if option is not None:
        asset_class = "option"
    return Leg(
        asset_class=asset_class,
        side=side,
        effect=effect,
        option=option,
        ratio=Decimal(ratio),
    )


def order(*legs: Leg, **fields) -> Order:
    legs = legs or (leg(),)
    purpose = fields.pop("purpose", "entry")
    if purpose != "entry":
        legs = tuple(item.model_copy(update={"effect": "close"}) for item in legs)
    defaults = {
        "strategy_id": "swing",
        "account_alias": ALIAS,
        "underlying": "ACME",
        "quantity": Decimal(10),
        "order_type": "limit",
        "limit_price": Decimal(100),
        "purpose": purpose,
    }
    if fields.get("order_type") in ("stop", "market"):
        del defaults["limit_price"]
    return Order.model_validate(defaults | fields | {"legs": legs})


def position(
    quantity: int,
    option: OptionContract | None = None,
    *,
    underlying: str = "ACME",
    asset_class: str = "stock",
    price: str = "100",
    cost_basis: str = "0",
    delta: str | None = None,
    opened_on: date = date(2026, 2, 2),
    broker: str = "alpaca",
) -> Position:
    return Position(
        account_alias=ALIAS,
        broker=broker,
        underlying=underlying,
        asset_class="option" if option else asset_class,
        option=option,
        quantity=Decimal(quantity),
        cost_basis=Decimal(cost_basis),
        price=Decimal(price),
        delta=None if delta is None else Decimal(delta),
        opened_on=opened_on,
    )


def context(*positions: Position, **fields) -> GateContext:
    book = {
        "as_of": NOW,
        "equity": Decimal(100_000),
        "cash": Decimal(100_000),
        "day_start_equity": Decimal(100_000),
        "peak_equity": Decimal(100_000),
        "maintenance_requirement": Decimal(0),
        "positions": positions,
    }
    for name in list(fields):
        if name in book:
            book[name] = Decimal(fields.pop(name))
    defaults = {
        "now": NOW,
        "limits": LIMITS,
        "strategy": STRATEGY,
        "portfolio": Portfolio(**book),
        "quotes": QUOTES,
        "borrow": {},
        "regime": Regime(state="calm", as_of=NOW - timedelta(hours=1)),
        "orders_today": 0,
        "day_trades_5d": {},
        "loss_sales": (),
        "kill_switch": False,
    }
    return GateContext(**(defaults | fields))
