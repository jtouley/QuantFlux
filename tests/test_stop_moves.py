"""Moving a stop that rests: the simulator and the Alpaca paper account."""

import json
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from alpaca_fake import flatten
from exec_fixtures import TODAY, YES, leg, move_price, order, place
from exec_fixtures import run as run_mcp
from paper_desk import KNOWN, enter, findings, move, resting, send

from quantflux_exec.broker import BrokerError, OrderRefused
from quantflux_exec.reconcile import run_reconciliation


def test_a_stop_moves_up_after_a_yes(paper, mode: str) -> None:
    old = enter(paper)

    async def journey(session, asked) -> None:
        book = (await session.call_tool("get_portfolio")).structured_content
        assert book["stops"] == [
            {
                "broker_order_id": old["id"],
                "instrument": "ACME",
                "quantity": "-10",
                "stop_price": "95",
                "part_filled": False,
            }
        ]
        fields = {
            "underlying": "ACME",
            "stop_price": "97",
            "thesis": "it rose",
            "research_result_ids": [paper.regime],
            "exit_plan": "the stop",
        }
        made = await session.call_tool("propose_stop_move", fields)
        proposal_id = made.structured_content["result"]
        assert paper.fake.sent("PATCH") == []
        placed = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert placed.structured_content["placed"], placed
        (question,) = asked
        assert f"moves stop {old['id']} from 95 to 97" in question
        again = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert not again.structured_content["placed"]

    run_mcp(paper.gateway, journey, YES, mode=mode)
    (sent,) = paper.fake.sent("PATCH")
    body = json.loads(sent.content)
    assert sent.url.path == f"/v2/orders/{old['id']}"
    assert body == {"stop_price": "97", "client_order_id": body["client_order_id"]}
    assert resting(paper) == [("97", "10")]
    assert paper.gateway.without_stop() == ""
    assert findings(paper) == set()
    record = list(paper.ledger.events("order"))[-1]["payload"]
    assert record["moves"] == old["id"]


def test_a_shorts_stop_moves_down(paper) -> None:
    enter(paper, order(leg("sell"), attached_stop="105"))
    assert move(paper, "106") == ["stop_move"]
    assert move(paper, "99") == ["stop_move"]
    assert move(paper, "103").placed
    assert resting(paper) == [("103", "10")]
    assert findings(paper) == set()


@pytest.mark.parametrize("price", ["94", "95", "100", "101"])
def test_a_stop_never_moves_the_wrong_way_or_past_the_price(paper, price) -> None:
    enter(paper)
    assert move(paper, price) == ["stop_move"]
    assert resting(paper) == [("95", "10")]
    assert paper.fake.sent("PATCH") == []


def test_a_stop_moves_twice_and_then_fills(paper) -> None:
    enter(paper)
    assert move(paper, "96").placed
    assert move(paper, "97").placed
    assert resting(paper) == [("97", "10")]
    assert findings(paper) == set()
    paper.clock.now += timedelta(minutes=11)
    paper.fake.fill(paper.fake.orders[-1], price="97")
    assert paper.gateway.portfolio().positions == ()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.realised == Decimal(-30)
    assert findings(paper) == set()


def test_a_flatten_takes_a_moved_stop_away(paper) -> None:
    enter(paper)
    move(paper, "97")
    assert place(paper.gateway, paper.regime, flatten()).placed
    assert resting(paper) == []
    assert paper.fake._held("ACME") == 0
    assert findings(paper) == set()


def test_the_stop_of_a_part_fill_moves_too(paper) -> None:
    paper.fake.part = "4"
    enter(paper)
    assert move(paper, "97").placed
    assert resting(paper) == [("97", "4")]
    assert paper.gateway.without_stop() == ""
    assert paper.gateway.finish_entries() == ""
    assert findings(paper) == set()
    assert paper.gateway.kill("test") == 0
    assert resting(paper) == [("97", "4")]
    with pytest.raises(ValueError, match="flattened"):
        paper.gateway.cancel(paper.fake.orders[-1]["id"])


@pytest.mark.parametrize("how", ["refuse", "drop", "fill"])
def test_a_move_alpaca_does_not_make_says_what_stands(paper, how) -> None:
    """A 200 does not mean that the replacement was made."""
    old = enter(paper)
    paper.fake.on_replace = how
    placed = move(paper, "97")
    assert not placed.placed
    if how == "fill":
        assert "The old stop has filled" in placed.reason
        assert paper.fake._held("ACME") == 0
    else:
        assert "still rests as it was" in placed.reason
        assert resting(paper) == [("95", "10")]
        assert old["status"] == "new"
    assert findings(paper) == set()


@pytest.mark.parametrize("arrived", [True, False])
def test_a_lost_answer_is_looked_up_and_never_sent_again(paper, arrived) -> None:
    enter(paper)
    paper.fake.fail("PATCH", "/v2/orders", httpx.ReadTimeout, after=arrived)
    if arrived:
        assert move(paper, "97").placed
    else:
        with pytest.raises(BrokerError, match="not sent again"):
            move(paper, "97")
    assert len(paper.fake.sent("PATCH")) == 1
    assert resting(paper) == [("97" if arrived else "95", "10")]
    assert paper.gateway.without_stop() == ""


@pytest.mark.parametrize(
    "state", ["accepted", "pending_new", "pending_cancel", "pending_replace", "held"]
)
def test_a_stop_in_between_is_left_alone(paper, state) -> None:
    old = enter(paper)
    old["status"] = state
    target = order(leg("sell"), purpose="exit", order_type="stop", stop_price="97")
    with pytest.raises(OrderRefused):
        paper.broker.replace_stop(old["id"], target, KNOWN, TODAY)
    assert paper.fake.sent("PATCH") == []


def test_the_adapter_moves_only_a_stop_for_the_same_shares(paper) -> None:
    old = enter(paper)

    def ask(target="97", quantity=10, side="sell", stop=old["id"], sent=KNOWN):
        asked = order(
            leg(side),
            purpose="exit",
            order_type="stop",
            stop_price=target,
            quantity=quantity,
        )
        return paper.broker.replace_stop(stop, asked, sent, TODAY)

    entry = paper.fake.orders[0]["id"]
    for wrong in (
        {"quantity": 9},
        {"side": "buy"},
        {"target": "97.001"},
        {"stop": entry},
        {"stop": "00000000-0000-0000-0000-0000000000ff"},
        {"stop": "../account"},
        {"sent": "x"},
    ):
        with pytest.raises(OrderRefused):
            ask(**wrong)
    old["filled_qty"] = "3"
    with pytest.raises(OrderRefused):
        ask()
    assert paper.fake.sent("PATCH") == []


def test_a_move_names_one_stop(paper) -> None:
    with pytest.raises(ValueError, match="none"):
        move(paper, "97")
    old = enter(paper)
    with pytest.raises(ValueError, match="none"):
        move(paper, "97", "another")
    assert move(paper, "97", old["id"]).placed


def test_a_stop_that_goes_between_check_and_send_is_not_moved(paper) -> None:
    old = enter(paper)
    proposal = paper.gateway.propose_stop_move(
        "ACME", Decimal(97), "it rose", [paper.regime], "the stop"
    )
    report = paper.gateway.check(proposal)
    assert report.passed
    text = paper.gateway.confirmation_text(report)
    paper.fake.fill(old, price="95")
    assert not paper.gateway.execute(report, text, "elicitation").placed
    assert paper.fake.sent("PATCH") == []


def test_moves_are_counted_with_the_limits_that_show_a_price(paper) -> None:
    enter(paper)
    with pytest.raises(ValueError, match="today"):
        for cents in range(20):
            paper.gateway.propose_stop_move(
                "ACME", Decimal(96) + cents, "t", [paper.regime], "p"
            )


def test_a_broker_error_is_not_a_refusal(paper) -> None:
    old = enter(paper)
    paper.fake.fail("PATCH", "/v2/orders", httpx.ReadTimeout)
    target = order(leg("sell"), purpose="exit", order_type="stop", stop_price="97")
    with pytest.raises(BrokerError) as raised:
        paper.broker.replace_stop(old["id"], target, KNOWN, TODAY)
    assert not isinstance(raised.value, OrderRefused)


# The simulator -----------------------------------------------------------------------


def stops(broker) -> list[Decimal]:
    return [o.stop_price for o in broker.open_orders.values() if o.stop_price]


@pytest.mark.parametrize(
    ("side", "first", "better", "worse", "through"),
    [("buy", "95", "97", "94", "96"), ("sell", "105", "103", "106", "104")],
)
def test_the_simulator_moves_a_stop_the_same_way(
    world, side, first, better, worse, through
) -> None:
    gateway, broker, _, regime, _ = world

    def move_to(price):
        return gateway.propose_stop_move("ACME", Decimal(price), "t", [regime], "p")

    assert place(gateway, regime, order(leg(side), attached_stop=first)).placed
    report = gateway.check(move_to(worse))
    assert [c.name for c in report.checks if c.status == "fail"] == ["stop_move"]
    assert send(gateway, move_to(better)).placed
    assert stops(broker) == [Decimal(better)]
    _, result = run_reconciliation(
        gateway.ledger, {"alpaca": broker}, gateway.clock(), gateway.clock
    )
    assert result.findings == ()
    move_price(broker, through)
    assert broker.holdings == {} and broker.open_orders == {}


def test_the_simulator_takes_no_second_stop_for_the_same_shares(world) -> None:
    gateway, broker, _, regime, _ = world
    second = order(leg("sell"), purpose="exit", order_type="stop", stop_price="97")
    assert place(gateway, regime, order(attached_stop=95)).placed
    placed = place(gateway, regime, second)
    assert not placed.placed
    assert "already rests" in placed.reason
    assert stops(broker) == [95]
    assert gateway.kill("test") == 0
    assert stops(broker) == [95]


def test_the_simulator_takes_stops_up_to_what_is_held(world) -> None:
    gateway, broker, _, regime, _ = world
    half = order(
        leg("sell"), purpose="exit", order_type="stop", stop_price="97", quantity=5
    )
    assert place(gateway, regime, order()).placed
    assert place(gateway, regime, half).placed
    assert place(gateway, regime, half).placed
    assert stops(broker) == [97, 97]
    with pytest.raises(ValueError, match="Name one stop"):
        gateway.propose_stop_move("ACME", Decimal(98), "t", [regime], "p")


def test_the_simulator_moves_only_a_stop_at_rest_for_the_same_shares(world) -> None:
    gateway, broker, _, regime, _ = world
    asked = order(leg("sell"), purpose="exit", order_type="stop", stop_price="97")
    with pytest.raises(OrderRefused, match="no longer rests"):
        broker.replace_stop("sim-none", asked, "x", TODAY)
    assert place(gateway, regime, order(attached_stop=95)).placed
    (stop_id,) = broker.protective
    fewer = asked.model_copy(update={"quantity": Decimal(9)})
    with pytest.raises(OrderRefused, match="other shares"):
        broker.replace_stop(stop_id, fewer, "x", TODAY)
    assert stops(broker) == [95]
