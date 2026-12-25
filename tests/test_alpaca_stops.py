"""What a third review proved about splits, part fills and earlier fixes."""

import json
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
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
from quantflux_exec.history import LedgerAdjustment, _name_since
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
    with suppress(Exception):
        paper.gateway.cancel_answer(stop["id"])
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
    assert list(paper.ledger.events("intent")) == []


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


# What the same review proved about the fixes -----------------------------------


def stops(paper):
    return [p for p in posts(paper) if p["type"] == "stop"]


def accept(paper, quantity, symbol="ACME"):
    review = paper.broker.review(symbol, Decimal(quantity))
    payload = {"broker": "alpaca", "reason": "seen"} | review.model_dump(mode="json")
    paper.ledger.append("adjustment", payload, paper.clock())


def during(paper, path, act):
    """Run `act` once, when the adapter next reads `path`."""
    answer, done = paper.fake._answer, []

    def hooked(request):
        if request.url.path.startswith(path) and not done:
            done.append(1)
            act()
        return answer(request)

    paper.fake._answer = hooked


def test_an_entry_is_not_sent_when_the_switch_goes_on_inside_submit(paper):
    gateway = paper.gateway
    report = gateway.check(gateway.propose(buy(), "t", [paper.regime], "p"))
    # The adapter reads the clock after the gateway's last look at the switch.
    during(paper, "/v2/clock", lambda: gateway.switch_on("stop"))
    gateway.execute(report, "shown", "elicitation")
    assert gateway.ledger.kill_switch_on()
    assert posts(paper) == []


def test_a_split_is_recorded_while_another_stock_is_unexplained(paper):
    unguarded_part(paper)
    next_day(paper)
    paper.fake.prices["OTHR"] = Decimal(10)
    paper.fake.moved["OTHR"] = Decimal(1)  # nobody can follow this one
    paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-4"), ("ACME", "16"))
    paper.fake.prices["ACME"] = Decimal(25)
    said = paper.gateway.finish_entries()
    paper.gateway.portfolio()
    assert paper.gateway.unexplained.keys() == {"OTHR"}
    assert stops(paper) == [], said


@pytest.mark.parametrize("how", ["no date", "garbled"])
def test_an_accepted_position_stays_accepted(paper, how):
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    changes = {"date": None} if how == "no date" else {"date": "yesterday"}
    paper.fake.post("SPIN", "", ("ACME", "1"), **changes)
    paper.gateway.portfolio()
    assert paper.gateway.unexplained
    accept(paper, "11")
    paper.clock.now += timedelta(hours=1)
    paper.gateway.portfolio()
    assert paper.gateway.unexplained == {}


def test_a_refused_flatten_says_that_an_exit_stop_is_gone(paper):
    place(paper.gateway, paper.regime, buy())
    guard = sell("10", order_type="stop", stop_price="90")
    assert place(paper.gateway, paper.regime, guard).placed
    paper.fake.fail("POST", "/v2/orders", 403)
    placed = place(paper.gateway, paper.regime, flatten())
    assert not placed.placed
    assert paper.fake.orders[-1]["status"] == "canceled"
    assert "stop" in placed.reason.lower(), placed.reason


def test_a_recovered_follow_up_stop_cannot_be_cancelled(paper):
    unguarded_part(paper)
    paper.fake.fail("POST", "/v2/orders", httpx.ReadTimeout, after=True)
    paper.fake.fail("GET", "/v2/orders:by_client_order_id", 404, times=1)
    find, calls = paper.broker.find, []

    def lost(client_order_id):
        calls.append(1)
        return find(client_order_id) if len(calls) > 5 else None

    paper.broker.find = lost
    paper.gateway.finish_entries()
    paper.broker.find = find
    paper.gateway.finish_entries()  # finds it
    stop = paper.fake.orders[-1]
    assert (stop["type"], stop["status"]) == ("stop", "new")
    assert any(e["payload"].get("recovered") for e in paper.ledger.events("order"))
    with suppress(ValueError):
        paper.gateway.cancel_answer(stop["id"])
    assert stop["status"] == "new"


def test_a_follow_up_lost_in_a_crash_is_sent_after_a_reconciliation(paper):
    unguarded_part(paper)

    class Died(BaseException):
        pass

    answer = paper.fake._answer

    def die(request):
        if request.method == "POST":
            raise Died
        return answer(request)

    paper.fake._answer = die
    with pytest.raises(Died):
        paper.gateway.finish_entries()
    paper.fake._answer = answer
    paper.clock.now += timedelta(minutes=5)
    gateway = paper.restart()
    run_reconciliation(
        paper.ledger, {"alpaca": paper.broker}, paper.clock(), paper.clock
    )
    said = gateway.finish_entries()
    assert gateway.without_stop() == "", said


def test_a_stop_out_after_a_name_change_is_under_the_new_name(paper):
    enter(paper)
    next_day(paper)
    paper.fake.prices["ACMEQ"] = Decimal(100)
    paper.fake.post("NC", "SNC", ("ACME", "-10"), ("ACMEQ", "10"))
    paper.gateway.portfolio()
    stop = paper.fake.orders[1]
    stop["symbol"] = "ACMEQ"
    paper.fake.fill(stop, price="94")
    paper.gateway.portfolio()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.underlying == "ACMEQ"


def test_a_follow_up_the_owner_cancelled_by_hand_does_not_come_back(paper):
    paper.fake.part = "4"
    enter(paper)
    paper.fake.end(paper.fake.orders[-1], "canceled")  # on Alpaca's dashboard
    next_day(paper)
    paper.gateway.finish_entries()
    assert len(stops(paper)) == 1


def test_refused_flattens_never_double_the_stop(paper):
    paper.fake.part = "4"
    enter(paper)
    for _ in range(3):
        paper.fake.fail("POST", "/v2/orders", 403)
        assert not place(paper.gateway, paper.regime, flatten("4")).placed
        assert paper.fake._reserved("ACME") == 4
    assert place(paper.gateway, paper.regime, flatten("4")).placed
    assert paper.gateway.finish_entries() == ""
    assert paper.fake._held("ACME") == paper.fake._reserved("ACME") == 0


def test_a_waiting_flatten_is_not_doubled(paper):
    paper.fake.part = "4"
    enter(paper)
    paper.fake.is_open = False
    placed = place(paper.gateway, paper.regime, flatten("4"))
    assert placed.status == "open"
    paper.gateway.finish_entries()
    assert paper.fake._reserved("ACME") == 4


@pytest.mark.parametrize("how", ["error", "cancelled"])
def test_the_turn_is_given_back(paper, how):
    server = create_server(paper.gateway)

    async def run():
        if how == "error":
            with pytest.raises(Exception, match="Unknown"):
                await server.call_tool(
                    "check_order", {"proposal_id": f"{0:020d}-{0:032d}"}
                )
        else:
            with anyio.move_on_after(0.001):
                await server.call_tool("get_portfolio", {})
        with anyio.fail_after(5):
            await server.call_tool("get_portfolio", {})

    anyio.run(run)


def test_the_kill_switch_ends_an_entrys_wait(paper, monkeypatch):
    paper.fake.fills_at_once = False
    waits = []

    def pause(seconds):
        waits.append(seconds)
        paper.gateway.switch_on("stop")

    monkeypatch.setattr(alpaca_http, "_pause", pause)
    assert enter(paper).status == "cancelled"
    assert waits == [1.0]


def test_a_long_reason_does_not_keep_the_kill_switch_off(paper):
    paper.gateway.kill("x" * 5000)
    assert paper.ledger.kill_switch_on()


def test_tools_take_turns(paper, monkeypatch):
    """Two orders at once would both pass the gate on the same position."""
    inside, most = [], []

    def slow(*args):
        inside.append(1)
        most.append(len(inside))
        time.sleep(0.02)
        inside.pop()
        return real(*args)

    real = paper.gateway.cancel_answer
    monkeypatch.setattr(paper.gateway, "cancel_answer", slow)
    server = create_server(paper.gateway)

    async def call():
        with pytest.raises(Exception, match="Unknown order"):
            await server.call_tool("cancel_order", {"broker_order_id": "x"})

    async def run():
        async with anyio.create_task_group() as group:
            for _ in range(4):
                group.start_soon(call)

    anyio.run(run)
    assert most == [1, 1, 1, 1]


def test_a_split_dated_with_a_time_is_followed(paper):
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    entries = ("ACME", "-10"), ("ACME", "40")
    paper.fake.post("SPLIT", "FSPLIT", *entries, date="2026-03-05T00:00:00Z")
    assert paper.gateway.portfolio().positions[0].quantity == 40
    assert paper.gateway.unexplained == {}


def test_a_split_is_neither_recorded_nor_taken_back_while_in_doubt(paper):
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-10"), ("ACME", "40"))
    paper.gateway.portfolio()
    paper.fake.moved["ACME"] += 1
    paper.gateway.portfolio()
    assert paper.gateway.unexplained
    assert len(list(paper.ledger.events("adjustment"))) == 1


def test_an_exit_before_a_name_change_moves_to_the_new_name_only(paper):
    enter(paper)
    paper.fake.fill(paper.fake.orders[1], "6", price="94")
    next_day(paper)
    paper.fake.prices["ACMEQ"] = Decimal(94)
    paper.fake.post("NC", "SNC", ("ACME", "-4"), ("ACMEQ", "4"))
    paper.gateway.portfolio()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.underlying == "ACMEQ"


def test_a_sale_of_another_stock_does_not_end_the_agreement(paper):
    unguarded_part(paper)
    paper.fake.prices["OTHR"] = Decimal(10)
    other = {"symbol": "OTHR", "qty": "1"}
    paper.fake.fill(paper.fake.add(side="buy", **other))
    paper.fake.fill(paper.fake.add(side="sell", **other))
    assert "A stop for the 4" in paper.gateway.finish_entries()


@pytest.mark.parametrize("how", ["not listed", "filled"])
def test_a_stop_that_is_missing_or_done_is_not_sent_again(paper, how):
    paper.fake.part = "4"
    enter(paper)
    if how == "filled":
        paper.fake.fill(paper.fake.orders[-1], price="94")
    else:
        paper.fake.orders.pop()
    assert paper.gateway.finish_entries() == ""
    assert len(stops(paper)) == 1


def test_an_unsent_stop_keeps_its_id(paper):
    unguarded_part(paper)
    paper.fake.trade_age = 5000
    before = len(list(paper.ledger.events("proposal")))
    assert "gate refused its stop" in paper.gateway.finish_entries()
    assert len(list(paper.ledger.events("proposal"))) == before


def test_other_stops_cover_shares_without_one_first(paper):
    place(paper.gateway, paper.regime, buy("6"))
    paper.leave_entries_open()
    paper.fake.part = "4"
    placed = enter(paper)
    paper.fake.end(paper.fake.orders[1], "canceled")
    by_hand = paper.fake.add(side="sell", qty="6", stop_price="90")
    assert "NO STOP works for 4" in paper.gateway.without_stop()
    by_hand["qty"] = "8"
    assert "NO STOP works for 2" in paper.gateway.without_stop()
    by_hand["qty"] = "10"
    assert paper.gateway.without_stop() == ""
    assert placed.broker_order_id


def test_a_stop_cancelled_by_nobody_known_is_only_warned_about(paper):
    paper.fake.part = "4"
    enter(paper)
    paper.fake.end(paper.fake.orders[-1], "canceled")
    assert paper.gateway.finish_entries() == ""
    assert "NO STOP works for 4" in paper.gateway.without_stop()


def test_an_outage_is_said_when_entries_are_looked_at(paper):
    paper.fake.part = "4"
    enter(paper)
    paper.fake.fail("GET", "/v2/orders", 500, times=9)
    assert "is not known" in paper.gateway.finish_entries()


def test_a_review_between_an_entry_and_its_stop_hides_the_result(paper):
    enter(paper)
    paper.fake.moved["ACME"] = Decimal(5)
    accept(paper, "15")
    paper.fake.fill(paper.fake.orders[1], price="94")
    paper.gateway.portfolio()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.realised is None


@pytest.mark.parametrize("known", [True, False])
def test_a_review_covers_what_was_posted_before_it(paper, known):
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    changes = {"date": None} | ({} if known else {"id": "unreadable"})
    paper.fake.post("SPIN", "", ("ACME", "1"), **changes)
    accept(paper, "11")
    paper.clock.now += timedelta(hours=1)
    paper.gateway.portfolio()
    assert paper.gateway.unexplained == {}
    paper.fake.post("SPIN", "", ("ACME", "0"), date=None)
    paper.gateway.portfolio()
    assert paper.gateway.unexplained  # this one came after


def test_a_flatten_goes_for_the_stop_even_when_shares_read_as_free(paper):
    enter(paper)
    paper.fake.position_changes = {"qty_available": "10"}
    assert place(paper.gateway, paper.regime, flatten()).placed
    assert paper.fake.orders[1]["status"] == "canceled"


def test_only_a_later_name_change_renames():
    at = datetime(2026, 3, 5, tzinfo=UTC)
    change = LedgerAdjustment(
        adjustment_id="1",
        kind="name_change",
        from_instrument="ACME",
        to_instrument="ACMEQ",
        removed=1,
        added=1,
        at=at,
        broker="alpaca",
    )
    assert _name_since("ACME", at - timedelta(days=1), [change]) == "ACMEQ"
    assert _name_since("ACME", at + timedelta(days=1), [change]) == "ACME"


def test_a_stop_whose_cancel_for_a_flatten_was_slow_comes_back(paper):
    paper.fake.part = "4"
    enter(paper)
    paper.fake.on_cancel = "wait"
    placed = place(paper.gateway, paper.regime, flatten("4"))
    assert "could not be confirmed" in placed.reason
    paper.fake.on_cancel = "cancel"
    paper.fake.end(paper.fake.orders[-1], "canceled")  # Alpaca gets to it
    said = paper.gateway.finish_entries()
    assert paper.gateway.without_stop() == "", said


def test_a_split_that_lands_during_the_look_sends_no_old_stop(paper):
    unguarded_part(paper)
    next_day(paper)
    real = paper.gateway.portfolio
    looks = []

    def then_split():
        looks.append(1)
        if len(looks) > 1:  # the gate's own reading, the last before the stop is sent
            return real()
        answer = real()
        paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-4"), ("ACME", "16"))
        paper.fake.prices["ACME"] = Decimal(25)
        return answer

    paper.gateway.portfolio = then_split
    said = paper.gateway.finish_entries()
    assert stops(paper) == [], said
