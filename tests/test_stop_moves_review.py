"""What a review proved about moving a stop: races, lost answers, splits, evidence."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from alpaca_fake import buy, flatten
from exec_fixtures import TODAY, build_world, leg, move_price, order, place
from paper_desk import (
    KNOWN,
    after_replacing,
    enter,
    findings,
    in_between,
    lose,
    move,
    next_day,
    rename_overnight,
    resting,
    send,
    split,
)

from quantflux_exec import evidence
from quantflux_exec.broker import BrokerError, OrderRefused
from quantflux_exec.history import LedgerAdjustment, LedgerFill
from quantflux_exec.reconcile import _steps, _stop_after, run_reconciliation


def refused_flatten(paper):
    """Alpaca refuses it once its stop is gone, so the promised stop comes back."""
    paper.fake.part = None
    paper.fake.fail("POST", "/v2/orders", 403)
    return place(paper.gateway, paper.regime, flatten("4"))


def wrong_stops(paper) -> list[str]:
    found = evidence.gather(paper.ledger, "swing", paper.clock())
    return [text for text in found.failures if "not the one its entry" in text]


# Races ------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("state", ["accepted", "pending_new"])
def test_an_old_stop_that_filled_first_is_no_move(paper, side, state) -> None:
    stop, to = ("95", "97") if side == "buy" else ("105", "103")
    enter(paper, order(leg(side), attached_stop=stop))

    def race(old, new):
        old["status"] = "new"
        paper.fake.fill(old, price=stop)
        new["status"] = state

    after_replacing(paper.fake, race)
    placed = move(paper, to)
    assert not placed.placed
    assert "The old stop has filled" in placed.reason
    assert resting(paper) == []
    assert paper.fake._held("ACME") == 0
    assert findings(paper) == set()


@pytest.mark.parametrize("then", ["made", "refused", "refused, and filled"])
def test_a_move_still_on_its_way_is_not_called_done(paper, then) -> None:
    old = enter(paper)
    after_replacing(paper.fake, in_between)
    assert "NOT CONFIRMED" in move(paper, "97").reason
    assert findings(paper) == set()
    new = paper.fake.orders[-1]
    if then == "made":
        old["status"], new["status"] = "replaced", "new"
    else:
        old["status"], new["status"] = "new", "rejected"
    if then == "refused, and filled":
        paper.fake.fill(old, price="95")
    assert findings(paper) == set()
    assert paper.gateway.without_stop() == ""


def test_a_move_that_cannot_be_read_back_is_recorded(paper) -> None:
    enter(paper)
    settled = paper.broker._settled

    def blind(*args):
        paper.fake.fail("GET", "/v2/orders/", 500, times=50)
        try:
            return settled(*args)
        finally:
            paper.fake.faults.clear()

    paper.broker._settled = blind
    assert "NOT CONFIRMED" in move(paper, "97").reason
    assert findings(paper) == set()


@pytest.mark.parametrize("moved", [False, True])
def test_a_fill_listed_late_is_waited_for(paper, moved) -> None:
    enter(paper)
    if moved:
        assert move(paper, "97").placed
    stop, listed, left = paper.fake.orders[-1], paper.fake._activity, [2]
    paper.fake.fill(stop, price="95")

    def late(params):
        left[0] -= 1
        found = listed(params)
        hidden = stop["id"] if left[0] >= 0 else None
        return [item for item in found if item.get("order_id") != hidden]

    paper.fake._activity = late
    assert findings(paper) == set()


# Lost answers -----------------------------------------------------------------


@pytest.mark.parametrize("minutes", [0, 5])
def test_a_lost_move_that_did_arrive_is_found(paper, minutes) -> None:
    enter(paper)
    found = lose(paper.fake, "PATCH")
    with pytest.raises(BrokerError):
        move(paper, "97")
    assert len(paper.fake.sent("PATCH")) == 1
    found()
    paper.clock.now += timedelta(minutes=minutes)
    if minutes:
        paper.gateway.finish_entries()
        assert findings(paper) == set()
    else:  # too soon to call it lost: it is named, and its old stop is not missed
        assert findings(paper) == {("unrecorded", "order")}
    (stop,) = paper.gateway.portfolio_view().stops
    assert stop.stop_price == 97
    record = list(paper.ledger.events("order"))[-1]["payload"]
    assert record["recovered"] and record["moves"] == paper.fake.orders[1]["id"]
    assert findings(paper) == set()
    assert paper.gateway.without_stop() == ""


def test_the_portfolio_still_answers_while_an_order_is_lost(paper) -> None:
    enter(paper)
    lose(paper.fake, "PATCH")
    with pytest.raises(BrokerError):
        move(paper, "97")
    assert paper.gateway.portfolio_view().positions


# Prices and agreements --------------------------------------------------------


def test_a_verdict_is_not_given_again_and_again(paper) -> None:
    enter(paper)
    proposal = paper.gateway.propose_stop_move(
        "ACME", Decimal(97), "t", [paper.regime], "p"
    )
    for _ in range(6):
        paper.gateway.look(proposal)
    with pytest.raises(ValueError, match="checked 6 times"):
        paper.gateway.look(proposal)
    assert paper.gateway.ready(proposal, True) is None  # it can still be placed
    for _ in range(3):
        paper.gateway.check(proposal)
    with pytest.raises(ValueError, match="checked 9 times"):
        paper.gateway.ready(proposal, True)
    assert paper.gateway.ready(proposal) is None  # and is, once the person said yes
    paper.clock.now += timedelta(hours=1)
    with pytest.raises(ValueError, match="expired"):
        paper.gateway.look(proposal)


def test_a_moved_stop_comes_back_where_it_was_moved_to(paper) -> None:
    paper.fake.part = "4"
    enter(paper)
    assert move(paper, "97").placed
    placed = refused_flatten(paper)
    assert "was sent at 97" in placed.reason
    assert resting(paper) == [("97", "4")]


def test_a_stop_that_is_filling_is_not_moved(paper) -> None:
    old = enter(paper)
    paper.fake.fill(old, "3", price="95")
    assert move(paper, "97") == ["stop_move"]


def test_no_stop_is_moved_while_the_market_is_closed(paper) -> None:
    enter(paper)
    paper.fake.is_open = False
    placed = move(paper, "97")
    assert not placed.placed and "market is closed" in placed.reason
    assert paper.fake.sent("PATCH") == []


def test_a_stop_placed_by_hand_is_not_ours_to_move(paper) -> None:
    assert place(paper.gateway, paper.regime, buy()).placed
    paper.fake.add(side="sell", type="stop", stop_price="95")
    with pytest.raises(ValueError, match="none"):
        move(paper, "97")


def test_a_move_sent_twice_is_sent_once(paper) -> None:
    old = enter(paper)
    asked = order(leg("sell"), purpose="exit", order_type="stop", stop_price="97")
    first = paper.broker.replace_stop(old["id"], asked, KNOWN, TODAY)
    again = paper.broker.replace_stop(old["id"], asked, KNOWN, TODAY)
    assert first.broker_order_id == again.broker_order_id
    assert len(paper.fake.sent("PATCH")) == 1


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
def test_every_refusal_keeps_the_old_stop(paper, code) -> None:
    enter(paper)
    paper.fake.fail("PATCH", "/v2/orders", code)
    assert "still rests as it was" in move(paper, "97").reason
    assert resting(paper) == [("95", "10")]


def test_a_moved_stop_that_lost_its_group_stays_guarded(paper) -> None:
    enter(paper)

    def alone(old, new):
        new |= {"parent": None, "group_id": None, "group_role": None}

    after_replacing(paper.fake, alone)
    assert move(paper, "97").placed
    assert paper.gateway.without_stop() == ""
    with pytest.raises(ValueError, match="flattened"):
        paper.gateway.cancel(paper.fake.orders[-1]["id"])
    assert paper.gateway.kill("test") == 0
    assert findings(paper) == set()


# The walk through fills, splits and names -------------------------------------


def fill(day: int, order_id: str, quantity: int, name: str) -> LedgerFill:
    moment = datetime(2026, 3, day, 15, tzinfo=UTC)
    return LedgerFill(
        fill_id=str(day),
        broker="alpaca",
        broker_order_id=order_id,
        instrument=name,
        quantity=Decimal(quantity),
        price=Decimal(1),
        filled_at=moment,
        recorded_at=moment,
    )


def renamed(day: int, old: str, new: str, quantity: int) -> LedgerAdjustment:
    return LedgerAdjustment(
        broker="alpaca",
        adjustment_id=f"n{day}",
        kind="name_change",
        from_instrument=old,
        to_instrument=new,
        removed=Decimal(quantity),
        added=Decimal(quantity),
        at=datetime(2026, 3, day, tzinfo=UTC),
    )


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize(
    ("fills", "names", "entry", "size", "left"),
    [
        # Shares held under the old name are part of the position under the new.
        ([(1, "a", 10, "A"), (3, "b", 5, "B"), (4, "x", -10, "B")], "AB", "b", 5, 5),
        # The old name can come to belong to another company.
        ([(1, "a", 10, "A"), (3, "y", -10, "A"), (4, "z", 10, "A")], "AB", "a", 10, 10),
        # There and back.
        ([(1, "a", 10, "A"), (6, "x", -4, "A")], "ABA", "a", 10, 6),
        # Two holdings that a change makes one.
        ([(1, "a", 10, "A"), (1, "b", 5, "B"), (6, "x", -12, "B")], "AB", "a", 10, 3),
    ],
)
def test_a_position_is_followed_and_not_its_name(
    sign, fills, names, entry, size, left
) -> None:
    made = [fill(day, key, sign * shares, name) for day, key, shares, name in fills]
    pairs = zip(names, names[1:], strict=False)
    moves = [renamed(2 + i, a, b, sign * 10) for i, (a, b) in enumerate(pairs)]
    steps = _steps(entry, made, moves)
    asked = Decimal(-size * sign)
    assert _stop_after(asked, entry, ["stop"], steps) == (-left * sign, True)


def test_a_stop_moved_after_a_split_is_for_the_new_shares(paper) -> None:
    old = enter(paper)
    next_day(paper)
    split(paper, "10", "20", "50")
    old["qty"], old["stop_price"] = "20", "47.5"
    assert move(paper, "48").placed
    _, result = run_reconciliation(
        paper.ledger, {"alpaca": paper.broker}, paper.clock(), paper.clock
    )
    new = paper.fake.orders[-1]["id"]
    assert [f for f in result.findings if f.broker_order_id == new] == []


@pytest.mark.parametrize("moved", [False, True])
def test_a_moved_stop_is_judged_against_its_own_entry(tmp_path, moved) -> None:
    """Bought at 100 and at 96, the first stopped at 98.50: a loss, not a gain."""
    gateway, broker, _, regime, _ = build_world(tmp_path)
    first = "95" if moved else "98.5"
    assert place(gateway, regime, order(attached_stop=first)).placed
    if moved:
        move_price(broker, "96")
        second = order(limit_price="96", attached_stop="90")
        assert place(gateway, regime, second).placed
        move_price(broker, "99.5")
        (stop,) = [s for s in gateway._stops_at_rest() if s.stop_price == 95]
        asked = ("ACME", Decimal("98.5"), "t", [regime], "p", stop.broker_order_id)
        assert send(gateway, gateway.propose_stop_move(*asked)).placed
        assert gateway.kill("test") == 0  # a moved stop is still a protective one
    move_price(broker, "98.5")
    gateway.portfolio()
    (out,) = gateway._ledger_history()["stop_outs"]
    assert out.realised == Decimal(-15)


def test_the_simulator_moves_only_stops(tmp_path) -> None:
    gateway, broker, _, regime, _ = build_world(tmp_path)
    assert place(gateway, regime, order(limit_price="99.5")).placed
    (entry,) = broker.open_orders
    asked = order(leg("sell"), purpose="exit", order_type="stop", stop_price="97")
    with pytest.raises(OrderRefused, match="no longer rests"):
        broker.replace_stop(entry, asked, "x", TODAY)


def test_a_follow_up_sent_again_at_a_moved_price_is_proven(paper) -> None:
    paper.gateway.portfolio()
    paper.fake.part = "4"
    enter(paper)
    assert move(paper, "97").placed
    refused_flatten(paper)
    assert wrong_stops(paper) == []


# What a review of these fixes proved ------------------------------------------------


@pytest.mark.parametrize("how", ["kill", "cancel"])
def test_a_stop_stays_when_positions_and_fills_both_lag(paper, how) -> None:
    """Both agree that nothing is held, and the entry itself says that it filled."""
    paper.leave_entries_open()
    paper.fake.fills_at_once = False
    stop = enter(paper)
    entry = paper.fake.orders[0]
    paper.broker.order_history()
    paper.fake.fill(entry)
    paper.fake._positions = list
    paper.fake._activity = lambda params: []
    if how == "kill":
        paper.gateway.kill("test")
    else:
        with pytest.raises(BrokerError):
            paper.broker.cancel(stop["id"])
    assert stop["status"] == "new"


@pytest.mark.parametrize("how", ["kill", "cancel"])
def test_the_stop_of_a_renamed_stock_stays(paper, how) -> None:
    stop = enter(paper)
    rename_overnight(paper)
    if how == "kill":
        paper.gateway.kill("test")
    else:
        with pytest.raises(BrokerError):
            paper.gateway.cancel(stop["id"])
    assert stop["status"] == "new"


def test_the_kill_switch_cancels_what_can_fill_before_it_looks(paper) -> None:
    enter(paper)
    paper.fake.moved["ACME"] = Decimal(1)  # not explained, so the look takes long
    paper.fake.add(limit_price="50")
    waited = []
    delete = paper.fake._delete
    paper.fake._delete = lambda item: waited.append(len(paper.waits)) or delete(item)
    paper.waits.clear()
    paper.gateway.kill("test")
    assert waited == [0]


@pytest.mark.parametrize("ended", ["canceled", "expired"])
def test_the_new_stop_stays_when_the_old_one_ended_otherwise(paper, ended) -> None:
    enter(paper)
    after_replacing(paper.fake, lambda old, new: old.update(status=ended))
    assert move(paper, "97").placed
    assert resting(paper) == [("97", "10")]


def test_a_new_stop_that_filled_too_is_said(paper) -> None:
    enter(paper)

    def both(old, new):
        old["status"] = "new"
        paper.fake.fill(old, price="95")
        paper.fake.fill(new, price="97")

    after_replacing(paper.fake, both)
    assert "HAS FILLED AS WELL" in move(paper, "97").reason


def test_a_yes_is_not_lost_to_the_count_of_looks(paper) -> None:
    proposal = paper.gateway.propose(buy(), "t", [paper.regime], "p")
    for _ in range(6):
        report = paper.gateway.look(proposal)
    assert paper.gateway.ready(proposal, True) is None
    text = paper.gateway.confirmation_text(report)
    assert paper.gateway.execute(report, text, "elicitation").placed


@pytest.mark.parametrize("how", ["refused", "rejected later"])
def test_a_move_turned_down_does_not_price_the_next_stop(paper, how) -> None:
    paper.gateway.portfolio()
    paper.fake.part = "4"
    follow_up = enter(paper)
    if how == "refused":
        paper.fake.fail("PATCH", "/v2/orders", 422)
        assert not move(paper, "97").placed
    else:
        after_replacing(paper.fake, in_between)
        move(paper, "97")
        paper.fake.orders[-1]["status"], follow_up["status"] = "rejected", "new"
    placed = refused_flatten(paper)
    assert "was sent at 95" in placed.reason
    assert wrong_stops(paper) == []


def test_a_follow_up_priced_by_a_move_nobody_confirmed_is_not_proven(paper) -> None:
    paper.gateway.portfolio()
    paper.fake.part = "4"
    enter(paper)
    assert move(paper, "97").placed
    (yes,) = [
        event
        for event in paper.ledger.events("confirmation")
        if "moves stop" in event["payload"].get("shown", "")
    ]
    refused_flatten(paper)
    for path in paper.root.rglob(f"{yes['id']}.json"):
        path.unlink()
    assert wrong_stops(paper) != []


def test_a_stop_that_is_filling_is_not_larger_than_what_is_held(paper) -> None:
    stop = enter(paper)
    paper.fake.fill(stop, "4", price="95")
    assert "A STOP" not in paper.gateway.loose_stops()
    result = paper.broker.submit(buy(attached_stop="90"), KNOWN, TODAY)
    assert result.status == "filled"


@pytest.mark.parametrize("kind", ["attached", "plain"])
def test_a_long_closed_elsewhere_leaves_a_loose_stop(paper, kind) -> None:
    if kind == "attached":
        enter(paper)
    else:
        assert place(paper.gateway, paper.regime, buy()).placed
        exit_stop = order(
            leg("sell"), purpose="exit", order_type="stop", stop_price="95"
        )
        assert place(paper.gateway, paper.regime, exit_stop).placed
    paper.fake.fill(paper.fake.add(side="sell", type="market"))
    warning = "A STOP IS LARGER THAN WHAT IS HELD, by 10 shares of ACME"
    assert warning in paper.gateway.portfolio_view().note
    with pytest.raises(OrderRefused, match="more shares than are held"):
        paper.broker.submit(buy(), KNOWN, TODAY)


def test_the_person_sees_that_a_flatten_was_not_measured(paper) -> None:
    assert place(paper.gateway, paper.regime, buy()).placed
    paper.fake.trade_changes = {"u": "canceled"}
    asked = paper.gateway.propose(flatten(), "t", [paper.regime], "p")
    report = paper.gateway.check(asked)
    assert report.passed
    assert "NOT MEASURED" in paper.gateway.confirmation_text(report)
