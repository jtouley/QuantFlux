"""What a third review proved about splits, part fills and earlier fixes."""

import json
import time
from datetime import timedelta
from decimal import Decimal

import anyio
import httpx
import pytest
from alpaca_fake import Paper, buy, flatten, sell
from exec_fixtures import TODAY, YES, place, refusals, result_file
from mcp.shared.memory import create_connected_server_and_client_session

from quantflux_exec import alpaca_http
from quantflux_exec.alpaca import FOLLOW_UP, _changes
from quantflux_exec.alpaca_shapes import OtherActivity
from quantflux_exec.broker import BrokerError
from quantflux_exec.reconcile import run_reconciliation
from quantflux_exec.server import create_server


@pytest.fixture
def paper(tmp_path, monkeypatch) -> Paper:
    return Paper(tmp_path, monkeypatch)


def posts(paper):
    return [json.loads(item.content) for item in paper.fake.sent("POST")]


def next_day(paper):
    paper.clock.now += timedelta(days=1)
    at = (paper.clock.now - timedelta(hours=1)).isoformat()
    paper.regime = result_file(paper.root, "get_regime", {"state": "calm", "as_of": at})


def enter(paper, quantity="10", stop="95", **fields):
    return place(
        paper.gateway, paper.regime, buy(quantity, attached_stop=stop, **fields)
    )


def unguarded_part(paper, part="4"):
    """An entry that filled in part and whose stop the gate refused: an old price."""
    paper.leave_entries_open()
    paper.fake.part = part
    enter(paper)
    paper.unwatched = False
    paper.fake.trade_age = 5000
    assert "gate refused its stop" in paper.restart().finish_entries()
    paper.fake.trade_age = 60


def test_a_crash_while_an_entry_is_watched_is_finished(paper, monkeypatch):
    paper.fake.part = "4"

    def die(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(alpaca_http, "_pause", die)
    with pytest.raises(KeyboardInterrupt):
        enter(paper)
    monkeypatch.setattr(alpaca_http, "_pause", paper.waits.append)
    paper.clock.now += timedelta(minutes=5)
    gateway = paper.restart()
    said = gateway.finish_entries() + (gateway.portfolio_view().note)
    assert paper.fake.orders[0]["status"] == "canceled", said
    assert paper.fake.orders[-1]["qty"] == "4"


def test_a_stop_is_not_sent_at_another_entrys_price(paper):
    unguarded_part(paper)
    assert place(paper.gateway, paper.regime, flatten("4")).placed
    paper.clock.now += timedelta(minutes=11)
    paper.fake.part = "4"
    enter(paper, stop="90")
    assert [p["stop_price"] for p in posts(paper) if p["type"] == "stop"] == ["90"]


def test_no_old_stop_for_a_later_full_entry(paper):
    unguarded_part(paper)
    assert place(paper.gateway, paper.regime, flatten("4")).placed
    paper.clock.now += timedelta(minutes=11)
    paper.fake.part = None
    enter(paper, "4", stop="90")
    paper.fake.orders[-1]["status"] = "canceled"  # by hand, or by Alpaca
    paper.gateway.finish_entries()
    assert [p for p in posts(paper) if p["type"] == "stop"] == []


def test_no_presplit_stop_after_an_accepted_split(paper):
    unguarded_part(paper)
    next_day(paper)
    paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-4"), ("ACME", "16"))
    for item in paper.fake.actions:
        item["qty"] = None
    paper.fake.prices["ACME"] = Decimal(25)
    review = paper.broker.review("ACME", Decimal(16))
    payload = {"broker": "alpaca", "reason": "seen"} | review.model_dump(mode="json")
    paper.ledger.append("adjustment", payload, paper.clock())
    paper.gateway.finish_entries()
    assert [p for p in posts(paper) if p["type"] == "stop"] == []


def test_no_presplit_stop_after_a_followed_split_and_a_sale(paper):
    unguarded_part(paper)
    next_day(paper)
    paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-4"), ("ACME", "16"))
    paper.fake.prices["ACME"] = Decimal(25)
    paper.fake.part = None
    # The sale's own answer calls finish_entries.
    assert place(paper.gateway, paper.regime, sell("12", limit_price="25")).placed
    assert [p for p in posts(paper) if p["type"] == "stop"] == []


@pytest.mark.parametrize("how", ["refused", "gate"])
def test_a_flatten_that_fails_says_the_follow_up_stop_is_gone(paper, how):
    paper.fake.part = "4"
    enter(paper)
    stop = paper.fake.orders[-1]
    assert (stop["type"], stop["status"]) == ("stop", "new")
    if how == "refused":
        paper.fake.fail("POST", "/v2/orders", 403)
    else:  # the position shrinks while the stop is cancelled
        end = paper.fake.end

        def shrink(item, status):
            end(item, status)
            paper.fake.moved["ACME"] = Decimal(-1)

        paper.fake.end = shrink
    placed = place(paper.gateway, paper.regime, flatten("4"))
    assert not placed.placed
    assert stop["status"] == "canceled"
    if how == "refused":  # the promised stop comes straight back
        assert "A stop for the 4 that filled was sent" in placed.reason
        assert paper.gateway.without_stop() == ""
    else:
        assert "NO STOP" in placed.reason, placed.reason


def test_a_part_fill_on_top_of_a_guarded_position_gets_its_stop(paper):
    enter(paper)
    paper.fake.part = "4"
    placed = enter(paper)
    assert sum(p["type"] == "stop" for p in posts(paper)) == 1, placed.reason


def test_a_stop_placed_as_an_exit_does_not_hide_a_part_fill(paper):
    place(paper.gateway, paper.regime, buy())
    stop = sell("10", order_type="stop", stop_price="90")
    assert place(paper.gateway, paper.regime, stop).placed
    paper.fake.part = "4"
    placed = enter(paper)
    guards = [p for p in posts(paper) if p["type"] == "stop" and p["qty"] == "4"]
    said = placed.reason + paper.gateway.without_stop()
    assert guards or "NO STOP" in said, said


def test_a_second_part_fill_beside_a_bare_one_is_not_left_silently(paper):
    unguarded_part(paper)
    paper.fake.part = "3"
    placed = enter(paper, stop="90")
    guards = [p for p in posts(paper) if p["type"] == "stop"]
    assert guards or "NO STOP" in placed.reason, placed.reason


def test_the_follow_up_covers_what_filled_during_the_cancel(paper):
    """Alpaca lists the last fill a few reads after the order reads canceled."""
    paper.leave_entries_open()
    paper.fake.part = "4"
    enter(paper)
    paper.unwatched = False
    gateway = paper.restart()
    fake, hidden, left = paper.fake, [], [5]
    end, activity, positions = fake.end, fake._activity, fake._positions

    def race(item, status):
        fake.fill(item, "2")
        hidden.append(fake.fills[-1])
        end(item, status)

    def late(answer, *args):
        if hidden and left[0] > 0:
            left[0] -= 1
            fake.fills.remove(hidden[0])
            try:
                return answer(*args)
            finally:
                fake.fills.append(hidden[0])
        return answer(*args)

    fake.end = race
    fake._activity = lambda params: late(activity, params)
    fake._positions = lambda: late(positions)
    said = gateway.finish_entries()
    said += gateway.finish_entries()
    covered = sum(int(p["qty"]) for p in posts(paper) if p["type"] == "stop")
    assert covered == 6, said


def test_the_model_cannot_cancel_the_follow_up_stop(paper):
    paper.fake.part = "4"
    enter(paper)
    stop = paper.fake.orders[-1]
    try:
        paper.gateway.cancel_answer(stop["id"])
    except Exception:
        pass
    assert stop["status"] == "new"


def test_a_stop_out_carries_over_to_the_new_name(paper):
    enter(paper)
    paper.fake.part = None
    paper.fake.fill(paper.fake.orders[1], "6", price="94")
    paper.gateway.portfolio()
    next_day(paper)
    paper.fake.prices["ACMEQ"] = Decimal(94)
    paper.fake.post("NC", "SNC", ("ACME", "-4"), ("ACMEQ", "4"))
    paper.gateway.portfolio()
    history = paper.gateway._ledger_history()
    assert "ACMEQ" in history["last_exits"]
    assert "ACMEQ" in {item.underlying for item in history["stop_outs"]}


@pytest.mark.parametrize("how", ["never applied", "withdrawn"])
def test_a_split_alpaca_takes_back_does_not_stay_in_the_ledger(paper, how):
    """docs: followed only when "the result is what Alpaca shows"."""
    enter(paper)
    next_day(paper)
    paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-10"), ("ACME", "40"))
    if how == "never applied":
        paper.fake.moved.clear()
    paper.gateway.portfolio()
    if how == "never applied":
        assert paper.gateway.unexplained
    paper.fake.moved.clear()
    for item in paper.fake.actions:
        item["status"] = "canceled"
    paper.fake.actions.clear()
    paper.gateway.portfolio()
    assert paper.gateway.unexplained == {}
    paper.fake.fill(paper.fake.orders[1], price="94")
    paper.gateway.portfolio()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.realised == -60


def test_shares_no_stop_covers_after_an_unfollowed_split_are_named(paper):
    enter(paper)
    next_day(paper)
    paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-10"), ("ACME", "40"))
    for item in paper.fake.actions:
        item["qty"] = None
    paper.fake.prices["ACME"] = Decimal(25)
    note = paper.gateway.portfolio_view().note
    review = paper.broker.review("ACME", Decimal(40))
    payload = {"broker": "alpaca", "reason": "seen"} | review.model_dump(mode="json")
    paper.ledger.append("adjustment", payload, paper.clock())
    after = paper.gateway.portfolio_view().note
    assert "NO STOP" in after, (note, after)


def test_a_closed_short_does_not_block_a_flatten(paper):
    place(paper.gateway, paper.regime, buy())
    # A short in another stock, opened and closed by hand on the dashboard.
    paper.fake.prices["OTHR"] = Decimal(10)
    short = paper.fake.add(symbol="OTHR", side="sell", qty="1", type="market")
    paper.fake.fill(short)
    paper.fake.fills[-1]["side"] = "sell_short"
    cover = paper.fake.add(symbol="OTHR", side="buy", qty="1", type="market")
    paper.fake.fill(cover)
    paper.fake.prices.pop("OTHR")
    assert place(paper.gateway, paper.regime, flatten()).placed


def test_refused_follow_ups_do_not_use_up_the_order_budget(paper):
    unguarded_part(paper)
    for _ in range(10):
        paper.fake.fail("POST", "/v2/orders", 403)
        paper.gateway.finish_entries()
    failed = refusals(paper.gateway, paper.regime, buy("1"))
    assert "order_budget" not in failed


def test_a_date_with_a_time_does_not_stop_a_flatten(paper):
    """getaccountactivities-2 gives `date` as format date-time."""
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    paper.fake.post(
        "SPLIT", "FSPLIT", ("OTHR", "-1"), ("OTHR", "2"), date="2026-03-05T05:00:00Z"
    )
    assert place(paper.gateway, paper.regime, flatten()).placed


def test_the_kill_switch_is_not_held_up_by_a_waiting_entry(paper, monkeypatch):
    paper.fake.fills_at_once = False
    monkeypatch.setattr(alpaca_http, "_pause", lambda s: time.sleep(0.2))
    order = buy(attached_stop="95")
    proposal = paper.gateway.propose(order, "t", [paper.regime], "p")
    done = {}

    async def run():
        async def confirm(context, params):
            return YES

        async with create_connected_server_and_client_session(
            create_server(paper.gateway), elicitation_callback=confirm
        ) as client:

            async def entry():
                await client.call_tool("place_order", {"proposal_id": proposal})
                done["entry"] = time.monotonic()

            async with anyio.create_task_group() as group:
                group.start_soon(entry)
                while not paper.fake.sent("POST"):
                    await anyio.sleep(0.01)
                await client.call_tool("kill_switch", {"reason": "stop"})
                done["kill"] = time.monotonic()

    anyio.run(run)
    kill = next(iter(paper.ledger.events("kill_switch")))["at"]
    sent = next(iter(paper.ledger.events("order")))["at"]
    assert kill < sent


# Safeguards the review could remove without a test noticing ----------------------


def entry(kind="SPLIT", sub="FSPLIT", symbol="ACME", qty="1", number=1, **changes):
    fields = {
        "activity_type": kind,
        "activity_sub_type": sub,
        "symbol": symbol,
        "qty": qty,
        "id": f"20260305000000000::{number:08d}-0000-0000-0000-000000000000",
        "status": "executed",
        "date": "2026-03-05",
    }
    return OtherActivity.model_validate(fields | changes)


@pytest.mark.parametrize(
    "pair",
    [
        [entry(qty="-10"), entry(qty="40", sub="RSPLIT")],
        [entry(qty="10"), entry(qty="40")],
        [entry(qty="-10"), entry(qty="-40")],
        [entry(qty="-10", id="not an id"), entry(qty="40")],
        [entry("NC", "SNC", qty="-10"), entry("NC", "SNC", "ACMEQ", "11")],
        [entry("NC", "SNC", qty="-10"), entry("NC", "SNC", "ACME", "10")],
        [entry("NC", "CNC", qty="-10"), entry("NC", "CNC", "ACMEQ", "10")],
        [entry("NC", "OTHER", qty="-10"), entry("NC", "OTHER", "ACMEQ", "10")],
        [entry("NC", "SNC", s, q) for s in ("ACME", "OTHR") for q in ("-10", "10")],
    ],
)
def test_entries_not_as_documented_are_only_named(pair) -> None:
    changes, unread = _changes(pair)
    assert changes == ()
    assert {item.symbol for item in unread} >= {"ACME"}


def test_two_changes_on_one_day_are_told_apart() -> None:
    first = [entry("NC", "SNC", "AAA", "-3"), entry("NC", "SNC", "BBB", "3")]
    second = [entry("NC", "SNC", "CCC", "-5"), entry("NC", "SNC", "DDD", "5")]
    changes, unread = _changes([*first, *second])
    assert [(c.from_instrument, c.to_instrument) for c in changes] == [
        ("AAA", "BBB"),
        ("CCC", "DDD"),
    ]
    assert unread == ()


@pytest.mark.parametrize("how", ["declined", "another order's"])
def test_only_this_entrys_own_yes_counts(paper, how):
    paper.fake.part = "4"
    gateway = paper.gateway
    order = buy(attached_stop="95")
    report = gateway.check(gateway.propose(order, "t", [paper.regime], "p"))
    proposal = report.proposal_id if how == "declined" else "another"
    payload = {"proposal_id": proposal, "confirmed": how != "declined"}
    gateway.ledger.append("confirmation", payload | {"shown": FOLLOW_UP}, paper.clock())
    gateway.execute(report, "shown without the sentence", "elicitation")
    assert len(posts(paper)) == 1
    assert "NO STOP works for 4" in gateway.without_stop()


def left_open(paper, part="4"):
    paper.leave_entries_open()
    paper.fake.part = part
    placed = enter(paper)
    paper.unwatched = False
    return paper.restart(), placed.broker_order_id


def test_an_unexplained_position_gets_no_stop_by_itself(paper):
    gateway, _ = left_open(paper)
    paper.fake.moved["ACME"] = Decimal(1)
    assert "not accounted for" in gateway.finish_entries()
    assert len(posts(paper)) == 1


@pytest.mark.parametrize("how", ["cancel", "kill"])
def test_a_cancel_of_an_entry_leaves_its_part_guarded(paper, how):
    gateway, entry_id = left_open(paper)
    if how == "cancel":
        said = gateway.cancel_answer(entry_id)
    else:
        gateway.switch_on("test")
        said = gateway.cancel_everything()
    assert "A stop for the 4 that filled was sent" in said
    assert "NO STOP" not in said
    assert paper.fake.orders[-1]["status"] == "new"


def test_a_failed_look_during_the_wait_does_not_lose_the_order(paper):
    paper.fake.fills_at_once = False
    paper.fake.fail("GET", "/v2/orders/", 500, times=3)
    placed = enter(paper)
    assert placed.broker_order_id == paper.fake.orders[0]["id"]
    assert [e["payload"]["status"] for e in paper.ledger.events("order")] == ["open"]
    assert paper.fake.orders[0]["status"] == "canceled"  # by finish_entries


def test_a_review_needs_fills_that_stand_still_and_a_long_position(paper):
    place(paper.gateway, paper.regime, buy())
    paper.fake.moved["ACME"] = Decimal(5)
    positions = paper.fake._positions

    def selling():
        paper.fake.fill(paper.fake.add(side="sell", qty="1"))
        return positions()

    paper.fake._positions = selling
    with pytest.raises(BrokerError, match="filled while the position was read"):
        paper.broker.review("ACME", Decimal(14))
    paper.fake._positions = positions
    paper.fake.position_changes = {"side": "short"}
    with pytest.raises(BrokerError, match="cannot be accepted"):
        paper.broker.review("ACME", Decimal(14))


def test_a_position_that_lags_its_fill_is_looked_at_again(paper):
    place(paper.gateway, paper.regime, buy())
    real, calls = paper.fake._positions, []

    def late():
        calls.append(1)
        return [] if len(calls) == 1 else real()

    paper.fake._positions = late
    assert paper.gateway.portfolio().positions[0].quantity == 10
    assert paper.gateway.unexplained == {}


def test_an_unexplained_position_counts_as_opened_today(paper):
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    assert paper.gateway.portfolio().positions[0].opened_on == TODAY
    paper.fake.moved["ACME"] = Decimal(1)
    opened = paper.gateway.portfolio().positions[0].opened_on
    assert opened == TODAY + timedelta(days=1)


def test_a_replacement_may_carry_the_fills_of_the_first(paper):
    first = paper.fake.add(status="new")
    paper.fake.fill(first, "4")
    first["status"] = "replaced"
    paper.fake.add(replaces=first["id"], filled_qty="4", status="partially_filled")
    paper.broker.order_history()
    assert len(paper.broker.executions()) == 1


def test_a_split_shares_out_over_every_lot(paper):
    for quantity in ("3", "3", "4"):
        place(paper.gateway, paper.regime, buy(quantity))
    next_day(paper)
    paper.fake.post("SPLIT", "RSPLIT", ("ACME", "-10"), ("ACME", "3.333333333"))
    history = paper.broker._walk()
    assert history.held("ACME") == Decimal("3.333333333")
    assert [lot.quantity for lot in history.lots["ACME"]] == [
        1,
        1,
        Decimal("1.333333333"),
    ]


def test_a_new_name_already_held_is_not_followed(paper):
    paper.fake.prices["ACMEQ"] = Decimal(100)
    place(paper.gateway, paper.regime, buy())
    paper.fake.fill(paper.fake.add(symbol="ACMEQ", qty="1"))
    next_day(paper)
    paper.fake.post("NC", "SNC", ("ACME", "-10"), ("ACMEQ", "10"))
    paper.gateway.portfolio()
    assert paper.gateway.unexplained.keys() == {"ACME", "ACMEQ"}


def test_a_sale_nobody_can_follow_counts_as_a_loss(paper):
    paper.fake.fill(paper.fake.add(side="sell", qty="1"))
    assert [sale.underlying for sale in paper.broker.loss_sales(TODAY)] == ["ACME"]


def test_an_action_in_a_stock_not_held_is_nothing(paper):
    paper.fake.post("SPIN", "", ("OTHR", "1"), ("OTHR", "-1"))
    place(paper.gateway, paper.regime, buy())
    assert paper.gateway.unexplained == {}


def test_a_split_before_an_entry_does_not_change_its_cost(paper):
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-10"), ("ACME", "40"))
    paper.fake.prices["ACME"] = Decimal(25)
    enter(paper, "4", stop="24", limit_price="25")
    paper.fake.fill(paper.fake.orders[-1], price="23")
    paper.gateway.portfolio()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.realised == -8


def test_a_refused_follow_up_leaves_the_finding(paper):
    gateway, _ = left_open(paper)
    paper.fake.fail("POST", "/v2/orders", 403)
    assert "was not placed" in gateway.finish_entries()
    _, result = run_reconciliation(
        paper.ledger, {"alpaca": paper.broker}, paper.clock(), paper.clock
    )
    assert "resting" in {item.what for item in result.findings}


def test_an_entry_is_not_sent_once_the_kill_switch_is_on(paper):
    gateway = paper.gateway
    report = gateway.check(gateway.propose(buy(), "t", [paper.regime], "p"))
    real = gateway._last_check

    def checked(asked):
        answer = real(asked)
        gateway.switch_on("while it was checked")
        return answer

    gateway._last_check = checked
    refused = gateway.execute(report, "shown", "elicitation")
    assert "kill switch" in refused.reason
    assert posts(paper) == []


def test_one_bad_entry_does_not_hide_the_next(paper):
    gateway, _ = left_open(paper)
    real, calls = gateway._finish_entry, []

    def first_fails(*args):
        calls.append(1)
        if len(calls) == 1:
            raise BrokerError("no answer")
        return real(*args)

    gateway._finish_entry = first_fails
    assert "could not be seen to: no answer" in gateway.finish_entries()


def test_a_lost_flatten_says_that_its_stop_is_gone(paper):
    paper.fake.part = "4"
    enter(paper)
    paper.fake.fail("POST", "/v2/orders", httpx.ReadTimeout)
    with pytest.raises(BrokerError, match="not accounted for.*NO STOP works for 4"):
        place(paper.gateway, paper.regime, flatten("4"))
