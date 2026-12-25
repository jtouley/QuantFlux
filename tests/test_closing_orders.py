"""Closing orders end to end: they only ever shrink a held position."""

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from exec_fixtures import (
    EXIT_PLAN,
    NOW,
    THESIS,
    TODAY,
    YES,
    arguments,
    build_world,
    leg,
    move_price,
    order,
    place,
    refusals,
    run,
)

from quantflux_exec.broker import SimBroker, open_orders

TARGET = order(leg("sell"), purpose="exit", limit_price="100.5")
FLATTEN = order(leg("sell"), purpose="flatten", order_type="market")


@pytest.fixture
def world(tmp_path: Path):
    return build_world(tmp_path)


def held(broker: SimBroker) -> Decimal:
    return sum((item.quantity for item in broker.holdings.values()), Decimal(0))


def statuses(broker: SimBroker) -> dict[str, str]:
    return {record.broker_order_id: record.status for record in broker.order_history()}


def refuse(gateway, regime, an_order):
    """Confirm an order that must not be sent."""
    proposal_id = gateway.propose(an_order, THESIS, [regime], EXIT_PLAN)
    report = gateway.check(proposal_id)
    assert report.passed
    text = gateway.confirmation_text(report)
    refused = gateway.execute(report, text, "elicitation")
    assert refused.placed is False
    assert gateway.ledger.read("intent", proposal_id) is None
    return report, text, refused


def test_a_second_full_exit_is_refused_until_the_first_is_cancelled(world) -> None:
    gateway, broker, _, regime, _ = world

    async def journey(session, asked) -> None:
        async def send(an_order) -> dict:
            proposed = await session.call_tool(
                "propose_order", arguments(an_order, regime)
            )
            proposal = {"proposal_id": proposed.structuredContent["result"]}
            return (await session.call_tool("place_order", proposal)).structuredContent

        assert (await send(order()))["placed"]
        first = await send(TARGET)
        assert first["status"] == "open"
        refused = await send(TARGET)
        assert refused["placed"] is False
        (failed,) = [
            check for check in refused["report"]["checks"] if check["status"] == "fail"
        ]
        assert failed["name"] == "closes_position"
        assert f"cancel {first['broker_order_id']} first" in failed["detail"]

        cancelled = {"broker_order_id": first["broker_order_id"]}
        await session.call_tool("cancel_order", cancelled)
        assert (await send(TARGET))["placed"]

    run(gateway, journey, YES)
    move_price(broker, "101")
    assert held(broker) == 0
    move_price(broker, "102")
    assert held(broker) == 0


def test_partial_exits_may_rest_up_to_the_position(world) -> None:
    gateway, broker, _, regime, _ = world
    place(gateway, regime, order())
    place(gateway, regime, TARGET.model_copy(update={"quantity": Decimal(6)}))
    four = TARGET.model_copy(update={"quantity": Decimal(4)})
    five = TARGET.model_copy(update={"quantity": Decimal(5)})
    assert refusals(gateway, regime, five) == {"closes_position"}
    place(gateway, regime, four)
    move_price(broker, "101")
    assert held(broker) == 0


@pytest.mark.parametrize(("first", "then"), [("101", "90"), ("94", "101")])
def test_an_attached_stop_and_a_target_close_a_position_once(
    world, first, then
) -> None:
    gateway, broker, _, regime, _ = world
    entry = place(gateway, regime, order(attached_stop=95))
    target = place(gateway, regime, TARGET)
    move_price(broker, first)
    assert held(broker) == 0
    # Whichever is left has nothing to close, so the broker cancels it.
    assert broker.open_orders == {}
    move_price(broker, then)
    assert held(broker) == 0
    done = statuses(broker)
    pair = {done[target.broker_order_id], done[f"{entry.broker_order_id}-stop"]}
    assert pair == {"filled", "cancelled"}


def test_a_flatten_cancels_resting_exits_and_goes_flat_in_one_step(world) -> None:
    gateway, broker, _, regime, _ = world
    place(gateway, regime, order(attached_stop=95))
    target = place(gateway, regime, TARGET)
    by_hand = broker.submit(order(leg("sell"), limit_price=103), "by-hand", TODAY)
    away = place(gateway, regime, order(limit_price="99.5", quantity=1))

    async def journey(session, asked) -> None:
        proposed = await session.call_tool("propose_order", arguments(FLATTEN, regime))
        proposal = {"proposal_id": proposed.structuredContent["result"]}
        report = await session.call_tool("check_order", proposal)
        ids = [target.broker_order_id, by_hand.broker_order_id]
        assert report.structuredContent["cancels_first"] == ids
        # Checking cancels nothing.
        assert statuses(broker)[target.broker_order_id] == "open"
        placed = await session.call_tool("place_order", proposal)
        assert placed.structuredContent["status"] == "filled"
        assert "cancels first: " + ", ".join(ids) in asked[0]
        again = await session.call_tool("place_order", proposal)
        assert "already sent" in again.structuredContent["reason"]

    run(gateway, journey, YES)
    assert held(broker) == 0
    move_price(broker, "104")
    assert held(broker) == 0
    # The buy that rests lower was never a rival.
    assert statuses(broker)[away.broker_order_id] == "open"
    cancels = [event["payload"] for event in gateway.ledger.events("cancel")]
    assert [item["broker_order_id"] for item in cancels] == [
        target.broker_order_id,
        by_hand.broker_order_id,
    ]
    (sent,) = [
        event["payload"]
        for event in gateway.ledger.events("order")
        if event["payload"]["proposal_id"] == cancels[0]["proposal_id"]
    ]
    assert sent["status"] == "filled"
    assert {item["cancelled"] for item in cancels} == {True}


def test_a_flatten_is_not_sent_while_a_cancel_is_unconfirmed(world) -> None:
    gateway, broker, _, regime, _ = world
    place(gateway, regime, order())
    target = place(gateway, regime, TARGET).broker_order_id
    real = broker.cancel

    def fails(order_id: str) -> bool:
        raise ConnectionError("synthetic outage")

    # Refused, raised, and accepted by a broker that still shows the order open.
    for cancel in (lambda order_id: False, fails, lambda order_id: True):
        broker.cancel = cancel
        report, _, refused = refuse(gateway, regime, FLATTEN)
        assert report.cancels_first == (target,)
        assert "could not be confirmed" in refused.reason
        assert target in refused.reason
        assert held(broker) == 10
    outcomes = [event["payload"] for event in gateway.ledger.events("cancel")]
    assert [item["cancelled"] for item in outcomes] == [False, False, True]
    assert outcomes[1]["error"] == "ConnectionError"
    broker.cancel = real
    assert place(gateway, regime, FLATTEN).status == "filled"
    assert held(broker) == 0


def test_an_exit_that_fills_during_its_cancel_stops_the_flatten(world) -> None:
    gateway, broker, _, regime, _ = world
    place(gateway, regime, order())
    place(gateway, regime, TARGET)
    real = broker.cancel

    def too_late(order_id: str) -> bool:
        move_price(broker, "101")
        return real(order_id)

    broker.cancel = too_late
    _, _, refused = refuse(gateway, regime, FLATTEN)
    assert "could not be confirmed" in refused.reason
    assert held(broker) == 0

    # The same when the broker calls the late cancel a success.
    broker.cancel = real
    move_price(broker, "100")
    broker.submit(order(), "held", date(2026, 2, 2))
    place(gateway, regime, TARGET)
    broker.cancel = lambda order_id: too_late(order_id) or True
    _, _, refused = refuse(gateway, regime, FLATTEN)
    assert "gate no longer passes" in refused.reason
    assert held(broker) == 0


def test_the_kill_switch_leads_to_flat_even_when_its_own_cancels_fail(world) -> None:
    gateway, broker, _, regime, _ = world
    place(gateway, regime, order(attached_stop=95))
    target = place(gateway, regime, TARGET)
    broker.cancel_all = lambda: 0
    gateway.kill("test")
    assert statuses(broker)[target.broker_order_id] == "open"
    assert place(gateway, regime, FLATTEN).status == "filled"
    assert held(broker) == 0
    assert broker.open_orders == {}


def test_open_orders_count_what_is_left_to_fill() -> None:
    broker = SimBroker(Decimal(100_000), clock=lambda: NOW)
    broker.submit(order(), "p-1", TODAY)  # no quote: refused
    move_price(broker, "100")
    broker.submit(order(attached_stop=95), "p-2", TODAY)
    broker.submit(TARGET, "p-3", TODAY)
    stop, target = open_orders("alpaca", broker.order_history(), broker.executions())
    assert (stop.attached, stop.remaining) == (True, {"ACME": -10})
    assert (target.attached, target.remaining) == (False, {"ACME": -10})
    part = broker.executions()[0].model_copy(
        update={
            "broker_order_id": target.broker_order_id,
            "quantity": Decimal(-4),
            "filled_at": NOW + timedelta(seconds=1),
        }
    )
    _, target = open_orders("alpaca", broker.order_history(), (part,))
    assert target.remaining == {"ACME": -6}
