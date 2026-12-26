"""Selling short on the Alpaca paper account, and getting out again."""

from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from alpaca_fake import Paper, buy, flatten, sell
from exec_fixtures import (
    TODAY,
    YES,
    arguments,
    leg,
    order,
    place,
    refusals,
)
from exec_fixtures import run as run_mcp
from paper_desk import findings, next_day, posts

from quantflux_exec import evidence
from quantflux_exec.admin import reconcile_paper
from quantflux_exec.broker import BrokerError, OrderRefused

PROPOSAL = "20260304150000000000-" + "a" * 32


def short(quantity="10", stop="105", **fields):
    return order(leg("sell"), quantity=Decimal(quantity), attached_stop=stop, **fields)


def cover(quantity="10", purpose="exit", **fields):
    return order(leg("buy"), quantity=Decimal(quantity), purpose=purpose, **fields)


def flat(quantity="10"):
    return cover(quantity, purpose="flatten", order_type="market")


def go(paper: Paper, asked):
    placed = place(paper.gateway, paper.regime, asked)
    assert placed.placed, placed
    return placed


def held(paper: Paper) -> Decimal:
    return paper.fake._held("ACME")


# Opening ---------------------------------------------------------------------


def test_a_short_goes_out_with_its_stop_and_the_person_sees_what_it_is(
    paper, mode: str
) -> None:
    async def journey(session, asked) -> None:
        proposed = await session.call_tool(
            "propose_order", arguments(short(), paper.regime)
        )
        proposal_id = proposed.structured_content["result"]
        report = await session.call_tool("check_order", {"proposal_id": proposal_id})
        assert report.structured_content["borrow"] == "shortable and easy to borrow"
        assert report.structured_content["max_loss"] is None
        placed = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert placed.structured_content["placed"], placed
        (question,) = asked
        for shown in (
            "max loss: NO LIMIT",
            "If the stop fills at its price it loses 50.",
            "jumps past the stop loses more",
            "borrowing: shortable and easy to borrow",
            "A dividend that goes ex while you are short is owed by you",
            "the lender can ask for the shares back",
            "WITHOUT ASKING YOU AGAIN",
        ):
            assert shown in question, shown
        book = await session.call_tool("get_portfolio")
        note = book.structured_content["note"]
        assert "its profit is not what a real short would have made" in note
        assert "BORROWING HAS CHANGED" not in note

    run_mcp(paper.gateway, journey, YES, mode=mode)
    (sent,) = posts(paper)
    assert sent == {
        "symbol": "ACME",
        "qty": "10",
        "side": "sell",
        "type": "limit",
        "time_in_force": "gtc",
        "client_order_id": sent["client_order_id"],
        "position_intent": "sell_to_open",
        "extended_hours": False,
        "limit_price": "100",
        "order_class": "oto",
        "stop_loss": {"stop_price": "105"},
    }
    entry, stop = paper.fake.orders
    assert (stop["side"], stop["status"]) == ("buy", "new")
    (position,) = paper.gateway.portfolio().positions
    assert (position.quantity, position.cost_basis) == (-10, -1000)
    assert paper.gateway.unexplained == {}
    assert paper.gateway.without_stop() == ""
    assert findings(paper) == set()


@pytest.mark.parametrize("sign", ["", "-"])
def test_a_short_reads_the_same_whichever_sign_alpaca_gives_it(paper, sign) -> None:
    go(paper, short())
    paper.fake.position_changes = {
        "qty": f"{sign}10",
        "qty_available": "0",
        "cost_basis": f"{sign}1000",
    }
    (position,) = paper.gateway.portfolio().positions
    assert (position.quantity, position.cost_basis) == (-10, -1000)


@pytest.mark.parametrize(
    ("where", "change", "why"),
    [
        ("asset", {"shortable": False}, "easy to borrow"),
        ("asset", {"borrow_status": "hard_to_borrow"}, "easy to borrow"),
        ("asset", {"borrow_status": "not_shortable"}, "easy to borrow"),
        ("asset", {"borrow_status": None}, "easy to borrow"),
        ("account", {"equity": "1999.99"}, "2,000"),
        ("account", {"shorting_enabled": False}, "turned off"),
        ("account", {"shorting_enabled": None}, "turned off"),
        ("account", {"multiplier": "1"}, "multiplier"),
        ("account", {"multiplier": None}, "multiplier"),
        ("account", {"short_market_value": None}, "what the account is short"),
        ("account", {"cash": "1029"}, "cash does not cover"),
        ("account", {"cash": "3029", "short_market_value": "-1000"}, "cash does not"),
        ("account", {"cash": "3029", "short_market_value": "1000"}, "cash does not"),
    ],
)
def test_what_a_short_needs_is_looked_at_when_it_is_sent(
    paper, where, change, why
) -> None:
    changes = getattr(paper.fake, f"{where}_changes")
    changes |= change
    with pytest.raises(OrderRefused, match=why):
        paper.broker.submit(short(), PROPOSAL, TODAY)
    assert posts(paper) == []


def test_the_least_that_allows_a_short(paper) -> None:
    paper.fake.account_changes = {"equity": "2000", "cash": "1030"}
    assert paper.broker.submit(short(), PROPOSAL, TODAY).status == "filled"


def test_borrowing_that_changes_after_the_yes_stops_the_order(paper) -> None:
    """The gate and the first look see an easy borrow; the last look does not."""
    opening = paper.broker._opening

    def last_check(*args):
        paper.fake.asset_changes = {"borrow_status": "hard_to_borrow"}
        return opening(*args)

    paper.broker._opening = last_check
    placed = place(paper.gateway, paper.regime, short())
    assert not placed.placed
    assert "easy to borrow right now" in placed.reason
    assert posts(paper) == []


def test_the_gate_refuses_what_is_hard_to_borrow(paper) -> None:
    paper.fake.asset_changes = {"borrow_status": "hard_to_borrow"}
    assert "shorts" in refusals(paper.gateway, paper.regime, short())


@pytest.mark.parametrize(
    ("first", "second"), [(buy(), short()), (short(), buy()), (buy("1"), short())]
)
def test_an_entry_never_works_against_what_is_held(paper, first, second) -> None:
    """A short sale would sell the long first, and a buy would cover the short."""
    go(paper, first)
    paper.clock.now += timedelta(minutes=11)
    placed = place(paper.gateway, paper.regime, second)
    assert not placed.placed
    assert "holds the other side" in placed.reason
    assert len(posts(paper)) == 1


# Getting out -------------------------------------------------------------------


def test_a_flatten_takes_the_buy_stop_away_and_ends_flat(paper) -> None:
    go(paper, short())
    stop = paper.fake.orders[1]
    go(paper, flat())
    record = list(paper.ledger.events("order"))[-1]["payload"]
    assert record["stops_cancelled"] == [stop["id"]]
    assert stop["status"] == "canceled"
    assert posts(paper)[-1]["position_intent"] == "buy_to_close"
    assert held(paper) == 0
    assert paper.gateway.portfolio().positions == ()
    assert findings(paper) == set()


@pytest.mark.parametrize("asked", [cover("11"), flat("11"), cover("1"), flat("1")])
def test_a_cover_never_passes_flat_and_never_strands_the_rest(paper, asked) -> None:
    """More than is owed is refused, and so is a part while the stop reserves it all."""
    go(paper, short())
    with pytest.raises(OrderRefused):
        paper.broker.submit(asked, PROPOSAL, TODAY)
    if asked.quantity > 10:
        assert "closes_position" in refusals(paper.gateway, paper.regime, asked)
    assert held(paper) == -10
    assert paper.fake.orders[1]["status"] == "new"
    assert len(posts(paper)) == 1


@pytest.mark.parametrize("asked", [cover(), flat()])
def test_a_cover_with_nothing_short_opens_no_long(paper, asked) -> None:
    for owned in (0, 10):
        paper.fake.moved["ACME"] = Decimal(owned)
        with pytest.raises(OrderRefused, match="does not owe"):
            paper.broker.submit(asked, PROPOSAL, TODAY)
    assert posts(paper) == []


@pytest.mark.parametrize("asked", [sell(), flatten()])
def test_the_exit_of_a_long_never_opens_a_short(paper, asked) -> None:
    for owned in (0, -10, 9):
        paper.fake.moved["ACME"] = Decimal(owned)
        with pytest.raises(OrderRefused, match="does not hold"):
            paper.broker.submit(asked, PROPOSAL, TODAY)
    assert posts(paper) == []


def test_a_stop_that_fills_while_a_cover_is_sent_leaves_no_long(paper) -> None:
    go(paper, short())
    paper.fake.on_cancel = "fill"
    placed = place(paper.gateway, paper.regime, flat())
    assert not placed.placed
    assert held(paper) == 0
    assert len(posts(paper)) == 1


def test_a_stop_can_fill_far_past_its_price(paper) -> None:
    go(paper, short())
    next_day(paper)
    paper.fake.prices["ACME"] = Decimal(140)
    paper.fake.fill(paper.fake.orders[1])
    assert paper.gateway.portfolio().positions == ()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.realised == Decimal(-400)
    assert [sale.underlying for sale in paper.broker.loss_sales(TODAY)] == ["ACME"]
    assert findings(paper) == set()


def test_a_short_covered_lower_is_no_loss_and_the_same_day_is_a_day_trade(
    paper,
) -> None:
    go(paper, short())
    paper.fake.prices["ACME"] = Decimal(95)
    go(paper, flat())
    assert paper.broker.loss_sales(TODAY) == ()
    assert paper.broker.day_trades_5d(TODAY) == 1


# A part fill -------------------------------------------------------------------


def test_the_part_of_a_short_that_filled_gets_a_buy_stop(paper) -> None:
    paper.fake.part = "4"
    go(paper, short())
    entry, own, follow_up = paper.fake.orders
    assert entry["status"] == own["status"] == "canceled"
    sent = posts(paper)[-1]
    assert (sent["side"], sent["qty"], sent["stop_price"]) == ("buy", "4", "105")
    assert sent["position_intent"] == "buy_to_close"
    assert follow_up["status"] == "new"
    assert paper.gateway.without_stop() == ""
    assert findings(paper) == set()
    with pytest.raises(ValueError, match="flattened"):
        paper.gateway.cancel(follow_up["id"])
    go(paper, flat("4"))
    assert held(paper) == 0


def test_the_kill_switch_ends_a_short_entry_and_keeps_the_buy_stop(paper) -> None:
    go(paper, short("4"))
    paper.leave_entries_open()
    paper.fake.fills_at_once = False
    paper.clock.now += timedelta(minutes=11)
    go(paper, short("3"))
    _, stop, entry, _ = paper.fake.orders
    assert paper.gateway.kill("test") == 1
    assert (stop["status"], entry["status"]) == ("new", "canceled")
    assert "kill_switch" in refusals(paper.gateway, paper.regime, short("1"))
    paper.fake.fills_at_once = True
    go(paper, flat("4"))
    assert held(paper) == 0


def test_the_kill_switch_keeps_a_buy_stop_placed_by_hand(paper) -> None:
    go(paper, short())
    paper.fake.orders[1]["status"] = "canceled"
    by_hand = paper.fake.add(side="buy", type="stop", stop_price="103")
    adds = paper.fake.add(side="sell", type="stop", stop_price="90")
    paper.gateway.kill("test")
    assert (by_hand["status"], adds["status"]) == ("new", "canceled")


def test_a_short_entry_blocks_any_other_entry_and_a_cover(paper) -> None:
    paper.leave_entries_open()
    paper.fake.part = "4"
    paper.broker.submit(short(), PROPOSAL, TODAY)
    paper.fake.part = None
    with pytest.raises(OrderRefused, match="still open"):
        paper.broker.submit(short("1"), PROPOSAL.replace("a", "b"), TODAY)
    with pytest.raises(OrderRefused, match="still open"):
        paper.broker.submit(flat("4"), PROPOSAL.replace("a", "b"), TODAY)


# Splits and new names -------------------------------------------------------------


@pytest.mark.parametrize("settles_first", [True, False])
@pytest.mark.parametrize(("new", "kind"), [("40", "FSPLIT"), ("1", "RSPLIT")])
def test_a_split_of_a_short_is_followed_whichever_sign_it_has(
    paper, new, kind, settles_first
) -> None:
    go(paper, short())
    next_day(paper)
    entries = [("ACME", "10"), ("ACME", f"-{new}")]
    paper.fake.post("SPLIT", kind, *(entries if settles_first else entries[::-1]))
    paper.fake.prices["ACME"] = Decimal(1000) / Decimal(new)
    paper.fake.position_changes = {"cost_basis": "-1000"}
    (position,) = paper.gateway.portfolio().positions
    assert position.quantity == -Decimal(new)
    assert position.opened_on == TODAY
    assert paper.gateway.unexplained == {}
    paper.fake.orders[1]["status"] = "canceled"
    assert f"NO STOP works for {new} shares" in paper.gateway.without_stop()
    go(paper, flat(new))
    assert paper.broker.loss_sales(TODAY) == ()


def test_a_split_that_does_not_fit_a_short_stops_entries(paper) -> None:
    go(paper, short())
    next_day(paper)
    paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-10"), ("ACME", "40"))
    assert "ACME" in paper.gateway.portfolio().model_dump()["positions"][0].values()
    assert "ACME" in paper.gateway.unexplained


def test_a_new_name_keeps_a_shorts_history(paper) -> None:
    go(paper, short())
    next_day(paper)
    paper.fake.prices["ACMEQ"] = Decimal(100)
    paper.fake.post("NC", "SNC", ("ACME", "10"), ("ACMEQ", "-10"))
    (position,) = paper.gateway.portfolio().positions
    assert (position.underlying, position.quantity) == ("ACMEQ", -10)
    assert position.opened_on == TODAY
    assert paper.gateway.unexplained == {}


def test_a_short_can_be_reviewed(paper) -> None:
    go(paper, short())
    paper.fake.moved["ACME"] = Decimal(4)  # a recall, bought in by nobody's order
    assert "ACME" in (paper.gateway.portfolio() and paper.gateway.unexplained)
    review = paper.broker.review("ACME", Decimal(-6))
    assert (review.removed, review.added, review.cost_basis) == (-10, -6, -600)


# While it is held --------------------------------------------------------------------


@pytest.mark.parametrize(
    "change", [{"borrow_status": "hard_to_borrow"}, {"shortable": False}]
)
def test_borrowing_that_turns_hard_is_said_and_blocks_no_cover(paper, change) -> None:
    go(paper, short())
    paper.fake.asset_changes = change
    assert "BORROWING HAS CHANGED for ACME" in paper.gateway.portfolio_view().note
    _, text = reconcile_paper(paper.gateway)
    assert "BORROWING HAS CHANGED for ACME" in text
    go(paper, flat())
    assert "SHORT" not in paper.gateway.portfolio_view().note


def test_a_borrow_that_cannot_be_read_is_said(paper) -> None:
    go(paper, short())
    paper.gateway.portfolio()
    paper.fake.fail("GET", "/v2/assets", httpx.ReadTimeout, times=20)
    assert "could not be checked" in paper.gateway.shorts_note()


def test_a_forced_buy_in_is_seen_as_what_it_is(paper) -> None:
    """Alpaca closes a recalled short with an order that is not ours."""
    go(paper, short())
    next_day(paper)
    paper.fake.orders[1]["status"] = "canceled"
    paper.fake.prices["ACME"] = Decimal(120)
    paper.fake.fill(paper.fake.add(side="buy", type="market"))
    assert paper.gateway.portfolio().positions == ()
    assert ("unknown_to_us", "order") in findings(paper)


def test_a_plain_sale_from_flat_is_not_taken_for_a_short(paper) -> None:
    paper.fake.fill(paper.fake.add(side="sell"))
    paper.fake.fills[-1]["side"] = "sell"
    paper.gateway.portfolio()
    assert "ACME" in paper.gateway.unexplained


def test_a_short_sale_while_long_is_a_gap(paper) -> None:
    go(paper, buy())
    paper.fake.fill(paper.fake.add(side="sell", qty="4"))
    paper.fake.fills[-1]["side"] = "sell_short"
    paper.gateway.portfolio()
    assert "ACME" in paper.gateway.unexplained


def test_a_side_alpaca_does_not_name_is_no_position(paper) -> None:
    go(paper, short())
    paper.fake.position_changes = {"side": "other"}
    paper.gateway.portfolio()
    assert "neither long nor short" in paper.gateway.unexplained["ACME"]
    with pytest.raises(BrokerError):
        paper.broker.review("ACME", Decimal(-10))


# What a review proved ----------------------------------------------------------------


def bought_in(paper: Paper, quantity: str) -> None:
    """Alpaca buys back a recalled short, and leaves our stop where it is."""
    go(paper, short())
    next_day(paper)
    paper.fake.fill(paper.fake.add(side="buy", type="market", qty=quantity))


@pytest.mark.parametrize(("quantity", "over"), [("10", "10"), ("4", "4")])
def test_a_stop_that_outlived_its_short_is_said_and_blocks_entries(
    paper, quantity, over
) -> None:
    bought_in(paper, quantity)
    warning = f"A STOP IS LARGER THAN WHAT IS HELD, by {over} shares of ACME"
    assert warning in paper.gateway.portfolio_view().note
    assert warning in reconcile_paper(paper.gateway)[1]
    with pytest.raises(OrderRefused, match="more shares than are held"):
        paper.broker.submit(short(), PROPOSAL, TODAY)


@pytest.mark.parametrize("how", ["cancel", "kill"])
@pytest.mark.parametrize("part", [None, "4"])
def test_a_stop_with_nothing_left_to_close_can_go(paper, how, part) -> None:
    paper.fake.part = part
    go(paper, short())
    paper.fake.part = None
    stop = paper.fake.orders[-1]
    held_back = paper.gateway.cancel if how == "cancel" else None
    if held_back:
        with pytest.raises((BrokerError, ValueError)):
            held_back(stop["id"])
    paper.fake.fill(paper.fake.add(side="buy", type="market", qty=part or "10"))
    if how == "cancel":
        assert paper.gateway.cancel(stop["id"])
    elif part is None:
        assert paper.gateway.kill("test") == 1
    else:  # a stop by itself, with nothing held
        paper.gateway.kill("test")
    assert stop["status"] == "canceled"
    assert "A STOP" not in paper.gateway.portfolio_view().note


@pytest.mark.parametrize("lag", ["position", "error"])
def test_a_stop_stays_while_its_position_is_not_certain(paper, lag) -> None:
    go(paper, short())
    if lag == "position":
        paper.fake._positions = list
    else:
        paper.fake.fail("GET", "/v2/positions", 500, times=50)
    paper.gateway.kill("test")
    assert paper.fake.orders[1]["status"] == "new"


def test_a_fraction_a_split_left_short_can_be_covered(paper) -> None:
    go(paper, short())
    next_day(paper)
    paper.fake.post("SPLIT", "RSPLIT", ("ACME", "10"), ("ACME", "-2.5"))
    paper.fake.prices["ACME"] = Decimal(400)
    paper.fake.orders[1]["status"] = "canceled"
    go(paper, flat("2.5"))
    assert held(paper) == 0


@pytest.mark.parametrize("kind", ["SPLIT", "NC"])
def test_entries_that_count_shares_and_not_whose_they_are(paper, kind) -> None:
    """Both signs as for a long, while Alpaca shows the short as it is."""
    go(paper, short())
    next_day(paper)
    if kind == "SPLIT":
        paper.fake.post("SPLIT", "FSPLIT", ("ACME", "-10"), ("ACME", "40"))
        name, size = "ACME", 40
        paper.fake.moved["ACME"] = Decimal(-30)
    else:
        paper.fake.prices["ACMEQ"] = Decimal(100)
        paper.fake.post("NC", "SNC", ("ACME", "-10"), ("ACMEQ", "10"))
        name, size = "ACMEQ", 10
        paper.fake.moved |= {"ACME": Decimal(10), "ACMEQ": Decimal(-10)}
    (position,) = paper.gateway.portfolio().positions
    assert (position.underlying, position.quantity) == (name, -size)
    assert paper.gateway.unexplained == {}


def test_what_is_short_is_kept_out_of_the_own_cash_twice(paper) -> None:
    changes = {"cash": "3030", "short_market_value": "-1000"}
    paper.fake.account_changes = changes
    assert paper.broker.submit(short(), PROPOSAL, TODAY).status == "filled"


def test_a_slow_last_look_at_borrowing_sends_nothing(paper) -> None:
    looks, asset = [], paper.fake._asset

    def slow(symbol):
        looks.append(symbol)
        if len(looks) == 2:
            paper.clock.now += timedelta(minutes=5)
        return asset(symbol)

    paper.fake._asset = slow
    with pytest.raises(OrderRefused, match="too slowly"):
        paper.broker.submit(short(), PROPOSAL, TODAY)
    assert posts(paper) == []


@pytest.mark.parametrize("asked", [short(), buy(attached_stop="95")])
def test_a_part_fill_found_later_is_no_difference(paper, asked) -> None:
    paper.leave_entries_open()
    paper.fake.part = "4"
    go(paper, asked)
    paper.clock.now += timedelta(minutes=5)
    paper.fake.end(paper.fake.orders[0], "canceled")
    paper.clock.now += timedelta(minutes=5)
    reconcile_paper(paper.gateway)
    found = evidence.gather(paper.ledger, "swing", paper.clock())
    assert not [text for text in found.failures if "quantity" in text]


def test_the_scorecard_says_what_a_paper_short_leaves_out(paper) -> None:
    paper.gateway.portfolio()
    go(paper, short())
    go(paper, flat())
    found = evidence.gather(paper.ledger, "swing", paper.clock())
    (note,) = [text for text in found.notes if "SHORTS WERE HELD" in text]
    assert "ACME" in note and "no borrowing fee and no dividend" in note


def test_borrowing_nobody_knows_of_is_not_called_hard(paper) -> None:
    go(paper, short())
    paper.fake.asset_changes = {"borrow_status": None}
    note = paper.gateway.shorts_note()
    assert "NOT KNOWN" in note and "BORROWING HAS CHANGED" not in note


def test_a_part_cover_leaves_the_rest_short_at_its_price(paper) -> None:
    """Two lots, sold at 100 and 90: covered at 95 both ways to count a loss are off."""
    go(paper, order(leg("sell"), quantity=4, attached_stop="105"))
    paper.fake.orders[1]["status"] = "canceled"
    paper.fake.fill(paper.fake.add(side="buy", qty="1"), price="95")
    walk = paper.broker._walk()
    assert walk.held("ACME") == -3
    assert [(lot.quantity, lot.price) for lot in walk.lots["ACME"]] == [(-3, 100)]
    assert walk.losses == ()


@pytest.mark.parametrize("price", ["95", "105"])
def test_a_loss_against_either_way_to_count_is_a_loss(price) -> None:
    """Lots at 100 and 90, or 100 and 120: one way shows a loss, the other none."""
    from datetime import date

    from quantflux_exec.alpaca_lots import Lot, _close

    second = Decimal(80) if price == "95" else Decimal(120)
    lots = [
        Lot(Decimal(-5), Decimal(100), date(2026, 3, 4)),
        Lot(Decimal(-5), second, date(2026, 3, 4)),
    ]
    left, loss = _close(lots, Decimal(5), Decimal(price))
    assert loss
    assert [lot.quantity for lot in left] == [-5]


@pytest.mark.parametrize("carried", [False, True])
@pytest.mark.parametrize(
    ("side", "stop", "new", "price", "belongs"),
    [("sell", "105", "20", "50", "52.5"), ("buy", "95", "5", "200", "190")],
)
def test_a_stop_a_split_left_behind_guards_nothing(
    paper, side, stop, new, price, belongs, carried
) -> None:
    """Two for one under a short, one for two under a long: the old price is far off."""
    go(paper, order(leg(side), attached_stop=stop))
    next_day(paper)
    sign = 1 if side == "buy" else -1
    kind = "FSPLIT" if side == "sell" else "RSPLIT"
    entries = ("ACME", str(-10 * sign)), ("ACME", str(int(new) * sign))
    paper.fake.post("SPLIT", kind, *entries)
    paper.fake.prices["ACME"] = Decimal(price)
    resting = paper.fake.orders[1]
    resting["qty"] = new
    resting["stop_price"] = belongs if carried else stop
    note = paper.gateway.portfolio_view().note
    text = reconcile_paper(paper.gateway)[1]
    for said in (note, text):
        assert (f"NO STOP works for {new} shares of ACME" in said) is not carried
        assert (f"stands at {stop}, a price of before a split" in said) is not carried
    if not carried and side == "buy":
        # Moved to where it belongs, it guards again.
        asked = ("ACME", Decimal(belongs), "t", [paper.regime], "p")
        moved = paper.gateway.propose_stop_move(*asked)
        report = paper.gateway.check(moved)
        assert report.passed
        shown = paper.gateway.confirmation_text(report)
        assert paper.gateway.execute(report, shown, "elicitation").placed
        assert paper.gateway.without_stop() == ""
