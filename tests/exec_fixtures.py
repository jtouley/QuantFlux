"""Synthetic limits, quotes, orders and gateways shared by the gateway tests."""

import asyncio
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from mcp.client.client import Client
from mcp.types import ElicitResult
from mcp.types.version import LATEST_MODERN_VERSION

from quantflux_exec.admin import main as admin_main
from quantflux_exec.broker import SimBroker
from quantflux_exec.gate import GateContext
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import (
    Borrow,
    Leg,
    OptionContract,
    Order,
    Portfolio,
    Position,
    Quote,
    ReconciliationState,
    Regime,
    RiskLimits,
    Strategy,
    instrument_key,
)
from quantflux_exec.server import Gateway, Placement, create_server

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
            "max_spread_pct": 10,
        },
        "shorts": {"max_per_name_pct": 5, "max_gross_pct": 25},
        "margin": {
            "max_gross_exposure_ratio": "1.5",
            "min_maintenance_cushion_pct": 15,
            "assumed_maintenance_rate_pct": 30,
        },
        "crypto_max_pct": 15,
        "position_max_per_underlying_pct": 10,
        "leverage": {},
        "order": {
            "max_limit_distance_pct": 1,
            "llm_orders_per_day": 10,
            "proposal_ttl_seconds": 900,
        },
        "loss": {"max_daily_loss_pct": 2, "max_drawdown_pct": 10},
        "cooldown": {"minutes_after_exit": 10},
        "stoploss_guard": {
            "stop_outs": 3,
            "lookback_minutes": 60,
            "lock_minutes": 90,
            "only_per_symbol": False,
        },
        "reconciliation": {"max_age_hours": 30},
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


def quote(
    price: str, delta: str | None = None, age: int = 60, wide: str = "0.02"
) -> Quote:
    """A price, and for an option (it has a delta) a bid and an ask around it."""
    middle, half = Decimal(price), Decimal(price) * Decimal(wide) / 2
    around = {} if delta is None else {"bid": middle - half, "ask": middle + half}
    return Quote(
        price=middle,
        as_of=NOW - timedelta(seconds=age),
        delta=None if delta is None else Decimal(delta),
        **around,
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
        "leverage": dict.fromkeys(("ACME", "OTHER", "BTC/USD"), Decimal(1)),
        "closed_since": None,
        "regime": Regime(state="calm", as_of=NOW - timedelta(hours=1)),
        "orders_today": 0,
        "day_trades_5d": {},
        "loss_sales": (),
        "kill_switch": False,
        "open_orders": (),
        "last_exits": {},
        "stop_outs": (),
        "reconciliation": ReconciliationState(
            unacknowledged=(), last_run_at=None, first_activity_at=None
        ),
    }
    return GateContext(**(defaults | fields))


THESIS = "Synthetic thesis for a test order"
EXIT_PLAN = "Sell at 90 or after 20 days"
YES = ElicitResult(action="accept", content={"place_it": True})
# What a client is told to speak, and the protocol that makes it.
PROTOCOLS = {"legacy": "2025-11-25", LATEST_MODERN_VERSION: LATEST_MODERN_VERSION}


class Clock:
    """A clock that moves a millisecond at each reading, and by hand."""

    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        self.now += timedelta(milliseconds=1)
        return self.now


def result_file(root: Path, tool: str, result: dict) -> str:
    body = json.dumps({"tool": tool, "result": result}, sort_keys=True).encode()
    result_id = hashlib.sha256(body).hexdigest()
    (root / "results").mkdir(exist_ok=True)
    (root / "results" / f"{result_id}.json").write_bytes(body)
    return result_id


def make_gateway(root: Path, broker: SimBroker, clock: Clock, **fields) -> Gateway:
    """A gateway over the ledger at root. Making a second one is a restart."""
    defaults = {
        "limits": LIMITS,
        "limits_sha256": "0" * 64,
        "strategies": {STRATEGY.id: STRATEGY},
        "brokers": {"alpaca": broker},
        "ledger": Ledger(root),
        "results_dir": root / "results",
        "clock": clock,
    }
    return Gateway(**(defaults | fields))


def build_world(root: Path) -> tuple[Gateway, SimBroker, Clock, str, Path]:
    """A gateway on a simulated broker, with a calm regime result to cite."""
    clock = Clock()
    broker = SimBroker(
        Decimal(100_000),
        dict(QUOTES),
        {"ACME": Borrow(shortable=True, easy_to_borrow=True)},
        clock=clock,
    )
    regime = result_file(
        root,
        "get_regime",
        {"state": "calm", "as_of": (NOW - timedelta(hours=1)).isoformat()},
    )
    return make_gateway(root, broker, clock), broker, clock, regime, root


def run(
    gateway: Gateway,
    journey,
    answer: ElicitResult | None = None,
    *,
    mode: str = "legacy",
) -> None:
    """Run a journey as a client of one protocol generation, and check it was that."""
    asked: list[str] = []

    async def on_elicit(context, params) -> ElicitResult:
        asked.append(params.message)
        return answer

    async def main() -> None:
        async with Client(
            create_server(gateway),
            mode=mode,
            elicitation_callback=None if answer is None else on_elicit,
        ) as session:
            assert session.protocol_version == PROTOCOLS[mode]
            await journey(session, asked)

    asyncio.run(main())


def arguments(an_order: Order, regime: str) -> dict:
    return {
        "order": an_order.model_dump(mode="json"),
        "thesis": THESIS,
        "research_result_ids": [regime],
        "exit_plan": EXIT_PLAN,
    }


async def proposed(session, an_order: Order, regime: str) -> dict:
    """Propose as a client does, and return what place_order takes."""
    made = await session.call_tool("propose_order", arguments(an_order, regime))
    return {"proposal_id": made.structured_content["result"]}


async def send(session, an_order: Order, regime: str) -> dict:
    """Propose an order and place it, as a client does."""
    asked = await proposed(session, an_order, regime)
    return (await session.call_tool("place_order", asked)).structured_content


def place(gateway: Gateway, regime: str, an_order: Order) -> Placement:
    report = gateway.check(gateway.propose(an_order, THESIS, [regime], EXIT_PLAN))
    assert report.passed, [c for c in report.checks if c.status == "fail"]
    return gateway.execute(report, gateway.confirmation_text(report), "elicitation")


def refusals(gateway: Gateway, regime: str, an_order: Order) -> set[str]:
    """The checks a proposal of this order fails now."""
    report = gateway.check(gateway.propose(an_order, THESIS, [regime], EXIT_PLAN))
    return {check.name for check in report.checks if check.status == "fail"}


def move_price(broker: SimBroker, price: str, name: str = "ACME") -> None:
    broker.set_quote(name, quote(price), TODAY)


def environment(root: Path, monkeypatch) -> str:
    """Files and variables `gateway_from_environment` reads, on the real clock.

    Returns a calm regime result to cite.
    """
    now = datetime.now(UTC).isoformat()
    (root / "risk.yaml").write_text(LIMITS.model_dump_json())
    (root / "strategies").mkdir()
    (root / "strategies" / "swing.yaml").write_text(STRATEGY.model_dump_json())
    state = {"cash": "100000", "quotes": {"ACME": {"price": "100", "as_of": now}}}
    (root / "sim.json").write_text(json.dumps(state))
    lake = root / "lake"
    lake.mkdir()
    monkeypatch.setenv("QUANTFLUX_LAKE", str(lake))
    monkeypatch.setenv("QUANTFLUX_RISK_CONFIG", str(root / "risk.yaml"))
    monkeypatch.setenv("QUANTFLUX_STRATEGIES", str(root / "strategies"))
    monkeypatch.setenv("QUANTFLUX_SIM_STATE", str(root / "sim.json"))
    return result_file(lake, "get_regime", {"state": "calm", "as_of": now})


def admin(monkeypatch, *arguments: str) -> int:
    """Run the owner's command as the shell does and return its exit code."""
    monkeypatch.setattr("sys.argv", ["quantflux-exec-admin", *arguments])
    try:
        admin_main()
    except SystemExit as stopped:
        return int(stopped.code or 0)
    return 0
