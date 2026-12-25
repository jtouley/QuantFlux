"""Cooldown and stoploss guard: what the ledger says, and the gateway end to end."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from exec_fixtures import (
    LIMITS,
    NOW,
    TODAY,
    YES,
    arguments,
    build_world,
    contract,
    leg,
    make_gateway,
    move_price,
    order,
    place,
    refusals,
    run,
)

from quantflux_exec.broker import SimBroker
from quantflux_exec.history import (
    LedgerFill,
    PlacedOrder,
    exits,
    last_exits,
    placed_orders,
    recorded_fills,
    stop_outs,
)
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import key_multiplier, key_underlying

CALL = contract(100)
SHORT = order(leg("sell"), limit_price=100, attached_stop=104)
NO_WAIT = LIMITS.model_copy(
    update={"cooldown": LIMITS.cooldown.model_copy(update={"minutes_after_exit": 0})}
)


@pytest.fixture
def world(tmp_path: Path):
    return build_world(tmp_path)


def history(ledger: Ledger):
    orders, fills = placed_orders(ledger), recorded_fills(ledger)
    closed = exits(orders, fills)
    return last_exits(closed), stop_outs(orders, fills, closed)


def placed(an_order, order_id: str, stop_id: str | None = None) -> PlacedOrder:
    return PlacedOrder(
        proposal_id=f"proposal-{order_id}",
        broker="alpaca",
        status="open",
        broker_order_id=order_id,
        stop_order_id=stop_id,
        recorded_at=NOW,
        order=an_order,
    )


def fill(order_id: str, quantity: int, price: str, minute: int, **fields) -> LedgerFill:
    at = NOW + timedelta(minutes=minute)
    defaults = {
        "fill_id": f"{order_id}-{minute}",
        "broker": "alpaca",
        "broker_order_id": order_id,
        "instrument": "ACME",
        "quantity": Decimal(quantity),
        "price": Decimal(price),
        "filled_at": at,
        "recorded_at": at,
    }
    return LedgerFill(**(defaults | fields))


def test_instrument_keys_give_back_their_underlying_and_multiplier() -> None:
    assert key_underlying("BRK.B:2026-04-17:C:100") == "BRK.B"
    assert key_underlying("BTC/USD") == "BTC/USD"
    assert key_multiplier("BRK.B:2026-04-17:C:100") == 100
    assert key_multiplier("BTC/USD") == 1


def test_every_partial_exit_and_scale_out_restarts_the_wait() -> None:
    entry = placed(order(), "in")
    sell = order(leg("sell"), purpose="exit")
    orders = (entry, placed(sell, "out-1"), placed(sell, "out-2"))
    fills = (
        fill("in", 10, "100", 0),
        fill("out-1", -2, "101", 5),
        fill("out-1", -2, "102", 6),
        fill("out-2", -6, "103", 9),
    )
    assert last_exits(exits(orders, fills[:1])) == {}
    assert last_exits(exits(orders, fills[:2])) == {"ACME": NOW + timedelta(minutes=5)}
    assert last_exits(exits(orders, fills)) == {"ACME": NOW + timedelta(minutes=9)}
    # The average cost of what is left does not move while the position shrinks.
    assert [item.cost for item in exits(orders, fills)] == [100, 100, 100]


def test_an_entry_that_runs_against_a_position_is_an_exit_too() -> None:
    orders = (placed(SHORT, "short"), placed(order(), "buy"), placed(order(), "more"))
    fills = (
        fill("short", -10, "100", 0),
        fill("buy", 15, "90", 5),
        fill("more", 5, "96", 6),
        fill("unknown", -10, "95", 7),
    )
    flipped, unknown = exits(orders, fills)
    assert (flipped.fill.broker_order_id, flipped.cost) == ("buy", None)
    # Five long at 90 after the flip, five more at 96.
    assert (unknown.fill.broker_order_id, unknown.cost) == ("unknown", 93)


def test_a_closing_fill_the_ledger_saw_no_opening_for_has_no_result() -> None:
    sell = order(leg("sell"), purpose="exit", order_type="stop", stop_price=95)
    orders = (placed(sell, "stop"), placed(order(), "in"), placed(sell, "again"))
    fills = (
        fill("stop", -10, "94", 0),
        fill("in", 4, "100", 1),
        fill("again", -10, "94", 2),
        fill("in", 1, "50", 3, fill_id="late"),
        fill("again", -1, "49", 4),
    )
    closed = exits(orders, fills)
    assert [item.cost for item in closed] == [None, None, 50]
    # A closing fill never opens the other way, so the entries stayed entries.
    assert "in" not in {item.fill.broker_order_id for item in closed}
    assert [stop.realised for stop in stop_outs(orders, fills, closed)] == [None, None]


def test_partial_fills_of_one_stop_are_one_stop_out() -> None:
    orders = (placed(order(attached_stop=95), "in", "in-stop"),)
    fills = (
        fill("in", 4, "99", 0),
        fill("in", 6, "100", 1),
        fill("in-stop", -7, "95", 20),
        fill("in-stop", -3, "94", 22),
    )
    (stop,) = stop_outs(orders, fills, exits(orders, fills))
    assert stop.at == NOW + timedelta(minutes=22)
    assert stop.realised == -49  # 947 received for what cost 996
    unseen = fills[2:]
    (stop,) = stop_outs(orders, unseen, exits(orders, unseen))
    assert stop.realised is None


def test_option_stop_out_counts_contracts_at_a_hundred() -> None:
    entry = order(leg(option=CALL), quantity=2, limit_price=5, attached_stop=4)
    key = "ACME:2026-04-17:C:100"
    orders = (placed(entry, "in", "in-stop"),)
    fills = (
        fill("in", 2, "5", 0, instrument=key),
        fill("in-stop", -2, "4", 5, instrument=key),
    )
    closed = exits(orders, fills)
    (stop,) = stop_outs(orders, fills, closed)
    assert (stop.underlying, stop.realised) == ("ACME", -200)
    assert last_exits(closed) == {"ACME": NOW + timedelta(minutes=5)}


def test_a_stop_is_dated_when_it_filled_not_when_it_was_recorded(world) -> None:
    gateway, broker, clock, regime, _ = world
    place(gateway, regime, SHORT)
    clock.now += timedelta(minutes=5)
    filled = clock.now
    move_price(broker, "105")
    clock.now += timedelta(minutes=30)
    gateway.portfolio()
    left, (stop,) = history(gateway.ledger)
    assert filled < stop.at < filled + timedelta(seconds=1)
    assert stop.at == left["ACME"]
    assert stop.realised == -50


def test_an_entry_stop_is_judged_against_its_own_entry(world) -> None:
    gateway, broker, _, regime, _ = world
    place(gateway, regime, order(attached_stop=95))
    move_price(broker, "120")
    place(gateway, regime, order(limit_price=120, attached_stop=115))
    move_price(broker, "114")
    gateway.portfolio()
    _, (stop,) = history(gateway.ledger)
    # Bought at 120, stopped at 114. The average cost of 110 would call it a win.
    assert stop.realised == -60


def test_only_a_losing_stop_out_locks(world) -> None:
    _, broker, clock, regime, root = world
    first = LIMITS.stoploss_guard.model_copy(update={"stop_outs": 1})
    limits = NO_WAIT.model_copy(update={"stoploss_guard": first})
    gateway = make_gateway(root, broker, clock, limits=limits)

    # A trailing stop placed later as an exit, above the cost of the position.
    place(gateway, regime, order())
    move_price(broker, "120")
    trail = order(leg("sell"), purpose="exit", order_type="stop", stop_price=115)
    place(gateway, regime, trail)
    move_price(broker, "114")
    move_price(broker, "100")
    assert refusals(gateway, regime, SHORT) == set()
    (won,) = history(gateway.ledger)[1]
    assert won.realised == 140

    # The same kind of stop at a loss. A plain limit exit at a loss is no stop.
    place(gateway, regime, order())
    move_price(broker, "99")
    place(gateway, regime, order(leg("sell"), purpose="exit", limit_price=99))
    move_price(broker, "100")
    assert refusals(gateway, regime, SHORT) == set()
    place(gateway, regime, SHORT)
    move_price(broker, "104")
    move_price(broker, "100")
    assert refusals(gateway, regime, SHORT) == {"stoploss_guard"}
    assert [stop.realised for stop in history(gateway.ledger)[1]] == [140, -40]


def test_records_from_before_fills_carried_a_time_still_load(world) -> None:
    gateway, broker, clock, regime, root = world
    place(gateway, regime, SHORT)
    move_price(broker, "105")
    gateway.portfolio()
    old = Ledger(root / "old")
    for kind in ("proposal", "intent", "order", "fill"):
        for event in gateway.ledger.events(kind):
            payload = dict(event["payload"])
            payload.pop("filled_at", None)
            at = NOW + timedelta(minutes=2)
            old.append(kind, payload, at, event_id=event["id"])
    left, (stop,) = history(old)
    assert left == {"ACME": NOW + timedelta(minutes=2)}
    assert (stop.at, stop.realised) == (NOW + timedelta(minutes=2), -50)

    clock.now = NOW + timedelta(minutes=11)
    restarted = make_gateway(root, SimBroker(Decimal(100_000), broker.market), clock)
    restarted.ledger = old
    move_price(broker, "100")
    assert refusals(restarted, regime, SHORT) >= {"cooldown"}


def test_a_fill_recorded_twice_counts_once(world) -> None:
    gateway, _, clock, regime, _ = world
    place(gateway, regime, order())
    (event,) = gateway.ledger.events("fill")
    gateway.ledger.append("fill", event["payload"], clock())
    assert [item.quantity for item in recorded_fills(gateway.ledger)] == [10]


def test_an_unreadable_record_refuses_entries_and_not_exits(world) -> None:
    gateway, _, clock, regime, _ = world
    place(gateway, regime, order())
    lost = {"proposal_id": "20260304150000000000-" + "0" * 32, "broker": "alpaca"}
    record = lost | {"status": "open", "source": "llm", "strategy_id": "swing"}
    gateway.ledger.append("order", record, clock())
    blocked = {"cooldown", "stoploss_guard", "reconciliation"}
    assert refusals(gateway, regime, order()) == blocked
    assert refusals(gateway, regime, order(leg("sell"), purpose="exit")) == set()


def test_cooldown_end_to_end(world) -> None:
    gateway, broker, clock, regime, root = world

    async def send(session, an_order) -> dict:
        proposed = await session.call_tool("propose_order", arguments(an_order, regime))
        proposal = {"proposal_id": proposed.structuredContent["result"]}
        return (await session.call_tool("place_order", proposal)).structuredContent

    def failed(placement: dict) -> set[str]:
        checks = placement["report"]["checks"]
        return {check["name"] for check in checks if check["status"] == "fail"}

    async def exit_then_reenter(session, asked) -> None:
        call = order(leg(option=CALL), quantity=2, limit_price=5)
        assert (await send(session, call))["placed"]
        scale_out = order(
            leg("sell", option=CALL), purpose="exit", quantity=1, limit_price=5
        )
        assert (await send(session, scale_out))["placed"]
        # An option exit holds a stock entry in the same underlying.
        refused = await send(session, order())
        assert refused["placed"] is False
        assert failed(refused) == {"cooldown"}
        assert "Refused by the risk gate" in refused["reason"]
        # The rest of the position can still be closed.
        assert (await send(session, scale_out))["placed"]
        assert broker.holdings == {}

    run(gateway, exit_then_reenter, YES)
    left = history(gateway.ledger)[0]["ACME"]

    async def still_waiting(session, asked) -> None:
        clock.now = left + timedelta(minutes=10) - timedelta(milliseconds=50)
        refused = await send(session, order())
        assert failed(refused) == {"cooldown"}
        clock.now = left + timedelta(minutes=10)
        assert (await send(session, order()))["placed"]

    # A restart over the same ledger, on a broker that remembers nothing.
    fresh = SimBroker(Decimal(100_000), broker.market, clock=clock)
    run(make_gateway(root, fresh, clock), still_waiting, YES)


def test_stoploss_guard_end_to_end(world) -> None:
    _, broker, clock, regime, root = world
    gateway = make_gateway(root, broker, clock, limits=NO_WAIT)

    async def send(session, an_order) -> dict:
        proposed = await session.call_tool("propose_order", arguments(an_order, regime))
        proposal = {"proposal_id": proposed.structuredContent["result"]}
        return (await session.call_tool("place_order", proposal)).structuredContent

    async def stop_out(session) -> None:
        assert (await send(session, SHORT))["placed"]
        move_price(broker, "105")
        assert broker.holdings == {}
        move_price(broker, "100")

    async def three_losses(session, asked) -> None:
        await stop_out(session)
        await stop_out(session)
        assert "near limit - stoploss_guard" not in asked[-1]
        await stop_out(session)
        assert "near limit - stoploss_guard: 2 losing stop-outs" in asked[-1]
        await assert_locked(session)

    async def assert_locked(session) -> None:
        refused = await send(session, SHORT)
        assert refused["placed"] is False
        (check,) = [
            check for check in refused["report"]["checks"] if check["status"] == "fail"
        ]
        assert check["name"] == "stoploss_guard"
        assert check["detail"].startswith("3 losing stop-outs in the account")

    async def after_restart(session, asked) -> None:
        await assert_locked(session)

    run(gateway, three_losses, YES)
    assert [stop.realised for stop in history(gateway.ledger)[1]] == [-50, -50, -50]
    restarted = make_gateway(root, broker, clock, limits=NO_WAIT)
    run(restarted, after_restart, YES)

    # A position opened before the lock can still be closed while it holds.
    broker.submit(order(), "held-before", TODAY - timedelta(days=30))
    assert refusals(restarted, regime, order(leg("sell"), purpose="exit")) == set()
    last = history(gateway.ledger)[1][-1].at
    clock.now = last + timedelta(minutes=90) - timedelta(milliseconds=50)
    assert "stoploss_guard" in refusals(restarted, regime, SHORT)
    clock.now = last + timedelta(minutes=90)
    assert "stoploss_guard" not in refusals(restarted, regime, SHORT)
