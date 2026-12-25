"""Splits, name changes and part fills on the Alpaca paper account."""

import json
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from alpaca_fake import Paper, buy, flatten, sell
from exec_fixtures import TODAY, place, refusals, result_file

from quantflux_exec.alpaca import FOLLOW_UP
from quantflux_exec.broker import BrokerError
from quantflux_exec.history import recorded_adjustments
from quantflux_exec.reconcile import run_reconciliation


@pytest.fixture
def paper(tmp_path, monkeypatch) -> Paper:
    return Paper(tmp_path, monkeypatch)


def posts(paper: Paper) -> list[dict]:
    return [json.loads(item.content) for item in paper.fake.sent("POST")]


def findings(paper: Paper) -> set[tuple[str, str]]:
    _, result = run_reconciliation(
        paper.ledger, {"alpaca": paper.broker}, paper.clock(), paper.clock
    )
    return {(item.kind, item.what) for item in result.findings}


def next_day(paper: Paper) -> None:
    paper.clock.now += timedelta(days=1)
    at = (paper.clock.now - timedelta(hours=1)).isoformat()
    paper.regime = result_file(paper.root, "get_regime", {"state": "calm", "as_of": at})


def split(paper: Paper, old: str, new: str, price: str, **changes) -> None:
    kind = "FSPLIT" if Decimal(new) > Decimal(old) else "RSPLIT"
    paper.fake.post("SPLIT", kind, ("ACME", f"-{old}"), ("ACME", new), **changes)
    paper.fake.prices["ACME"] = Decimal(price)


# Corporate actions that are followed ----------------------------------------------


@pytest.mark.parametrize(
    ("new", "price"),
    [("40", "25"), ("15", "66.67"), ("3.333333333", "300"), ("1", "1000")],
)
def test_a_split_is_followed(paper, new, price) -> None:
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    split(paper, "10", new, price)
    (position,) = paper.gateway.portfolio().positions
    assert position.quantity == Decimal(new)
    assert position.opened_on == TODAY
    assert paper.gateway.unexplained == {}
    (change,) = recorded_adjustments(paper.ledger)
    assert (change.kind, change.removed, change.added) == ("split", 10, Decimal(new))
    paper.gateway.portfolio()
    assert len(list(paper.ledger.events("adjustment"))) == 1
    assert refusals(paper.gateway, paper.regime, buy("1", limit_price=price)) == set()
    # Sold for what it was bought at, in new shares: no loss, and all of it.
    paper.fake.prices["ACME"] = Decimal(price) + 1
    assert place(paper.gateway, paper.regime, flatten(new)).placed
    assert paper.broker.loss_sales(TODAY) == ()
    assert paper.gateway.portfolio().positions == ()
    assert paper.gateway.unexplained == {}
    (closed,) = paper.gateway._ledger_history()["last_exits"]
    assert closed == "ACME"


def test_a_stop_out_after_a_split_is_judged_in_new_shares(paper) -> None:
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    next_day(paper)
    split(paper, "10", "40", "25")
    stop = paper.fake.orders[1]
    stop["qty"], stop["stop_price"] = "40", "23.75"
    paper.fake.fill(stop, price="23")
    paper.gateway.portfolio()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.realised == Decimal(-80)


def test_a_stop_the_split_left_too_small_is_reported(paper) -> None:
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    next_day(paper)
    split(paper, "10", "40", "25")
    assert "NO STOP works for 30 shares of ACME" in paper.gateway.without_stop()
    paper.fake.orders[1]["status"] = "canceled"
    assert "NO STOP works for 40 shares of ACME" in paper.gateway.without_stop()
    assert ("quantity_mismatch", "resting") in findings(paper)


def test_a_new_name_keeps_the_history_of_the_old(paper) -> None:
    place(paper.gateway, paper.regime, buy())
    paper.fake.prices["ACME"] = Decimal("99.5")
    place(paper.gateway, paper.regime, sell("4", limit_price="99.5"))
    next_day(paper)
    paper.fake.prices["ACMEQ"] = Decimal("99.5")
    paper.fake.post("NC", "SNC", ("ACME", "-6"), ("ACMEQ", "6"))
    (position,) = paper.gateway.portfolio().positions
    assert (position.underlying, position.quantity) == ("ACMEQ", 6)
    assert paper.gateway.unexplained == {}
    assert {s.underlying for s in paper.broker.loss_sales(TODAY)} == {"ACME", "ACMEQ"}
    history = paper.gateway._ledger_history()
    assert history["last_exits"].keys() == {"ACME", "ACMEQ"}


def test_a_new_cusip_changes_nothing(paper) -> None:
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    paper.fake.post("NC", "CNC", ("ACME", "-10"), ("ACME", "10"))
    assert paper.gateway.portfolio().positions[0].quantity == 10
    assert paper.gateway.unexplained == {}


# Corporate actions that are not ------------------------------------------------------


def unfollowed(paper: Paper, how: str) -> None:
    if how == "no quantity":  # as the Trading API's own reference has it
        split(paper, "10", "40", "25")
        for item in paper.fake.actions:
            item["qty"] = None
    elif how == "corrected":
        split(paper, "10", "40", "25", status="correct")
    elif how == "unit split":
        split(paper, "10", "40", "25", activity_sub_type="USPLIT")
    elif how == "other count":
        split(paper, "9", "39", "25")
    elif how == "one entry":
        paper.fake.post("SPLIT", "FSPLIT", ("ACME", "30"))
    elif how == "wrong way":
        split(paper, "10", "40", "25", activity_sub_type="RSPLIT")
    elif how == "stock dividend":
        paper.fake.moved["ACME"] = Decimal("0.5")
    elif how == "spin-off basis":  # same shares, another cost
        paper.fake.post("SPIN", "", ("ACME", "10"), ("ACME", "-10"))
    elif how == "merger":
        paper.fake.post("MA", "CMA", ("ACME", "-10"))
    elif how == "malformed":
        paper.fake.post("SPLIT", "FSPLIT", ("ACME", "30"), date=None)


WAYS = [
    "no quantity",
    "corrected",
    "unit split",
    "other count",
    "one entry",
    "wrong way",
    "stock dividend",
    "spin-off basis",
    "merger",
    "malformed",
]


@pytest.mark.parametrize("how", WAYS)
def test_what_does_not_add_up_stops_all_but_a_flatten(paper, how) -> None:
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    unfollowed(paper, how)
    price = str(paper.fake.prices["ACME"])
    entry = buy("1", limit_price=price)
    assert refusals(paper.gateway, paper.regime, entry) == {"reconciliation"}
    held = paper.fake._held("ACME")
    if held:
        gateway = paper.gateway
        some = gateway.propose(sell("1", limit_price=price), "t", [paper.regime], "p")
        assert "Only a flatten may go on" in gateway.ready(some).reason
        proposal = gateway.propose(flatten(str(held)), "t", [paper.regime], "p")
        assert gateway.ready(proposal) is None
        report = gateway.check(proposal)
        text = gateway.confirmation_text(report)
        assert "NOT KNOWN" in text and "are not known" in text
        assert gateway.execute(report, text, "elicitation").placed
        assert posts(paper)[-1]["position_intent"] == "sell_to_close"
        assert paper.fake._held("ACME") == 0
    # Flat now, and still the owner's to look at.
    if paper.gateway.portfolio() and paper.gateway.unexplained:
        assert "reconciliation" in refusals(paper.gateway, paper.regime, entry)
        accept(paper, "0")
    assert paper.gateway.portfolio().positions == ()
    assert paper.gateway.unexplained == {}
    assert "reconciliation" not in refusals(paper.gateway, paper.regime, entry)


def accept(paper: Paper, quantity: str) -> None:
    review = paper.broker.review("ACME", Decimal(quantity))
    payload = {"broker": "alpaca", "reason": "seen"} | review.model_dump(mode="json")
    paper.ledger.append("adjustment", payload, paper.clock())


def test_the_owner_can_accept_a_position_and_go_on(paper) -> None:
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    unfollowed(paper, "no quantity")
    with pytest.raises(BrokerError, match="shows 40 ACME, not 10"):
        paper.broker.review("ACME", Decimal(10))
    accept(paper, "40")
    with pytest.raises(BrokerError, match="already follows"):
        paper.broker.review("ACME", Decimal(40))
    (position,) = paper.gateway.portfolio().positions
    assert position.quantity == 40
    assert paper.gateway.unexplained == {}
    failed = refusals(paper.gateway, paper.regime, buy("1", limit_price="25"))
    assert failed == {"wash_sale"}  # what went before may have been a loss
    place(paper.gateway, paper.regime, sell("15", limit_price="25"))
    paper.restart()
    assert paper.gateway.portfolio().positions[0].quantity == 25
    assert paper.gateway.unexplained == {}


def test_a_flatten_is_never_for_more_than_alpaca_shows(paper) -> None:
    place(paper.gateway, paper.regime, buy())
    next_day(paper)
    unfollowed(paper, "no quantity")
    assert "closes_position" in refusals(paper.gateway, paper.regime, flatten("41"))
    paper.fake.moved["ACME"] = Decimal(-4)
    assert "closes_position" in refusals(paper.gateway, paper.regime, flatten("10"))


# An entry that fills in part ---------------------------------------------------------


def enter(paper: Paper, **fields):
    return place(paper.gateway, paper.regime, buy(attached_stop="95", **fields))


def test_a_part_fill_gets_the_stop_the_person_agreed_to(paper) -> None:
    paper.fake.part = "4"
    placed = enter(paper)
    assert placed.placed
    entry, attached, stop = paper.fake.orders
    assert entry["status"] == attached["status"] == "canceled"
    assert (stop["side"], stop["qty"], stop["stop_price"]) == ("sell", "4", "95")
    assert stop["status"] == "new"
    sent = posts(paper)[1]
    assert (sent["type"], sent["time_in_force"]) == ("stop", "gtc")
    assert sent["position_intent"] == "sell_to_close"
    assert "A stop for the 4 that filled was sent" in placed.reason
    assert paper.gateway.without_stop() == ""
    assert findings(paper) == set()
    *_, confirmed = paper.ledger.events("confirmation")
    first = next(iter(paper.ledger.events("confirmation")))
    assert confirmed["payload"]["agreed_in"] == first["id"]
    assert len(list(paper.ledger.events("check"))) == 3  # the stop passed the gate too
    for _ in range(3):
        assert paper.gateway.finish_entries() == ""
    paper.restart()
    assert paper.gateway.finish_entries() == ""
    assert len(posts(paper)) == 2
    paper.fake.fill(stop, price="94")
    paper.gateway.portfolio()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.realised == -24


def test_an_entry_with_a_stop_does_not_wait_unwatched(paper) -> None:
    paper.fake.fills_at_once = False
    placed = enter(paper)
    assert not placed.placed
    assert placed.status == "cancelled"
    assert sum(paper.waits) >= 15
    assert len(posts(paper)) == 1
    assert findings(paper) == set()
    assert place(paper.gateway, paper.regime, buy()).status == "open"  # no stop: waits


def test_an_entry_left_behind_by_a_crash_is_finished(paper) -> None:
    paper.leave_entries_open()
    paper.fake.part = "4"
    enter(paper)
    paper.unwatched = False
    assert "A stop for the 4" in paper.restart().finish_entries()
    assert [o["status"] for o in paper.fake.orders] == ["canceled", "canceled", "new"]
    assert findings(paper) == set()


def test_no_stop_is_sent_that_the_person_did_not_agree_to(paper) -> None:
    paper.fake.part = "4"
    gateway = paper.gateway
    order = buy(attached_stop="95")
    report = gateway.check(gateway.propose(order, "t", [paper.regime], "p"))
    text = gateway.confirmation_text(report)
    assert FOLLOW_UP in text
    gateway.execute(report, text.replace(FOLLOW_UP, ""), "elicitation")
    assert len(posts(paper)) == 1
    assert "NO STOP works for 4" in gateway.without_stop()


def test_a_rest_that_may_still_fill_holds_the_stop_back(paper) -> None:
    paper.fake.part = "4"
    paper.fake.on_cancel = "wait"
    placed = enter(paper)
    assert "may still fill" in placed.reason
    assert len(posts(paper)) == 1
    paper.fake.end(paper.fake.orders[0], "canceled")
    assert "A stop for the 4" in paper.gateway.finish_entries()
    assert paper.fake.orders[-1]["qty"] == "4"


def test_a_rest_that_fills_during_its_cancel_wakes_its_own_stop(paper) -> None:
    paper.fake.part = "4"
    paper.fake.on_cancel = "fill"
    placed = enter(paper)
    assert placed.status == "filled"
    assert paper.fake.orders[1]["status"] == "new"
    assert len(posts(paper)) == 1
    assert paper.gateway.without_stop() == ""


def test_the_gate_can_refuse_the_stop_and_a_later_try_sends_one(paper) -> None:
    paper.leave_entries_open()
    paper.fake.part = "4"
    enter(paper)
    paper.fake.trade_age = 5000
    paper.unwatched = False
    gateway = paper.restart()
    assert "gate refused its stop: data_freshness" in gateway.finish_entries()
    assert len(posts(paper)) == 1
    paper.fake.trade_age = 60
    paper.fake.fail("POST", "/v2/orders", 403)
    assert "was not placed" in gateway.finish_entries()
    assert "NO STOP works for 4" in gateway.without_stop()
    assert "A stop for the 4" in gateway.finish_entries()
    assert gateway.finish_entries() == ""
    assert paper.fake._reserved("ACME") == 4


def test_a_stop_whose_answer_was_lost_is_not_sent_again(paper) -> None:
    paper.leave_entries_open()
    paper.fake.part = "4"
    enter(paper)
    paper.unwatched = False
    gateway = paper.restart()
    paper.fake.fail("POST", "/v2/orders", httpx.ReadTimeout)
    assert "not sent again" in gateway.finish_entries()
    assert "not accounted for" in gateway.finish_entries()
    assert len(posts(paper)) == 2


def test_shares_sold_since_get_no_stop(paper) -> None:
    paper.leave_entries_open()
    paper.fake.part = "4"
    placed = enter(paper)
    paper.gateway.cancel(placed.broker_order_id)
    place(paper.gateway, paper.regime, flatten("4"))
    paper.fake.part = None
    paper.unwatched = False
    gateway = paper.restart()
    assert gateway.finish_entries() == ""
    paper.clock.now += timedelta(minutes=11)
    place(gateway, paper.regime, buy("4"))
    assert gateway.finish_entries() == ""
    assert len(posts(paper)) == 3
