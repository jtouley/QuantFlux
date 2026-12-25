"""What an adversarial review of the Alpaca adapter proved, one test for each finding.

Each failed on the code it was written against.
"""

import json
from decimal import Decimal

import httpx
import pytest
from alpaca_fake import Paper, buy, flatten, sell
from exec_fixtures import YES, arguments, place, refusals
from exec_fixtures import run as run_mcp

from quantflux_exec.broker import BrokerError
from quantflux_exec.reconcile import SETTLE_AFTER, recover_orders, run_reconciliation
from quantflux_exec.server import PROPOSALS_PER_SYMBOL


@pytest.fixture
def paper(tmp_path, monkeypatch) -> Paper:
    return Paper(tmp_path, monkeypatch)


def posts(paper):
    return [json.loads(item.content) for item in paper.fake.sent("POST")]


def reconcile(paper):
    return run_reconciliation(
        paper.ledger, {"alpaca": paper.broker}, paper.clock(), paper.clock
    )[1]


def held(paper):
    return paper.fake._held("ACME")


def test_exit_during_part_filled_entry_leaves_oversized_stop(paper):
    paper.fake.fills_at_once = False
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    entry, stop = paper.fake.orders
    paper.fake.fill(entry, "4")
    paper.fake.prices["ACME"] = Decimal("100.5")
    out = place(paper.gateway, paper.regime, sell("4", limit_price="100.4"))
    if out.placed:
        paper.fake.fill(paper.fake.orders[-1])
    paper.fake.fill(entry)  # the rest of the entry: its stop wakes, for all 10
    if stop["status"] == "new":
        paper.fake.fill(stop, price="94")
    assert held(paper) >= 0, f"short {held(paper)}"


def test_flatten_beside_an_open_buy_does_not_strip_the_stop(paper):
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    stop = paper.fake.orders[1]
    paper.fake.fills_at_once = False
    second = place(
        paper.gateway, paper.regime, buy(limit_price="99.5", attached_stop="95")
    )
    assert second.status == "open"
    out = place(paper.gateway, paper.regime, flatten())
    assert out.placed or stop["status"] == "new"


def test_a_lost_exit_is_not_sent_again_under_another_id(paper):
    place(paper.gateway, paper.regime, buy())
    paper.fake.fail("POST", "/v2/orders", httpx.ReadTimeout, after=True)
    # one read before the POST, then an outage for all of the look-up
    real = paper.broker._look_up

    def look_up(client_order_id):
        paper.fake.fail("GET", "/v2/orders:by_client_order_id", 503, times=12)
        return real(client_order_id)

    paper.broker._look_up = look_up
    with pytest.raises(BrokerError, match="not sent again"):
        place(paper.gateway, paper.regime, sell("4"))
    assert held(paper) == 6
    # the outage is over: Alpaca would now say that the first exit filled
    gateway = paper.gateway
    again = gateway.propose(sell("4"), "same exit", [paper.regime], "plan")
    blocked = gateway.ready(again)
    report = gateway.check(again)
    text = gateway.confirmation_text(report)
    told = blocked is not None or "not known" in text
    if blocked is None and report.passed:
        gateway.execute(report, text, "elicitation")
    assert held(paper) == 6 or told, f"sold twice, {held(paper)} left"


@pytest.mark.parametrize("how", ["lost", "rejected_answer", "slow_cancel"])
def test_a_stop_cancelled_by_a_flatten_is_always_reported(paper, how):
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    stop = paper.fake.orders[1]
    if how == "lost":
        paper.fake.fail("POST", "/v2/orders", httpx.ReadTimeout)
    elif how == "rejected_answer":
        real = paper.fake._post

        def post(body):
            paper.fake.fills_at_once = False
            real(body)
            paper.fake.orders[-1]["status"] = "rejected"
            return httpx.Response(200, json=paper.fake.nested(paper.fake.orders[-1]))

        paper.fake._post = post
    else:
        paper.fake.on_cancel = "wait"
    try:
        answer = place(paper.gateway, paper.regime, flatten()).reason
    except BrokerError as exc:
        answer = str(exc)
    if how == "slow_cancel":
        assert stop["status"] == "pending_cancel"
        stop["status"] = "canceled"
    assert stop["status"] == "canceled" and held(paper) == 10
    assert "stop" in answer.lower() and "NO STOP" in answer, answer


@pytest.mark.parametrize("tool", ["cancel_order", "kill_switch"])
def test_cancelling_a_part_filled_entry_says_its_stop_is_gone(paper, tool):
    paper.fake.fills_at_once = False
    placed = place(paper.gateway, paper.regime, buy(attached_stop="95"))
    paper.fake.fill(paper.fake.orders[0], "4")
    answers = []

    async def journey(session, asked):
        args = (
            {"broker_order_id": placed.broker_order_id}
            if tool == "cancel_order"
            else {"reason": "x"}
        )
        answers.append((await session.call_tool(tool, args)).model_dump_json())

    run_mcp(paper.gateway, journey, YES)
    assert paper.fake.orders[1]["status"] == "canceled" and held(paper) == 4
    paper.fake.fills_at_once = True
    assert "stop" in answers[0].lower(), answers[0]


def test_cancelling_a_sleeping_stop_cannot_kill_a_working_one(paper):
    paper.fake.fills_at_once = False
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    entry, stop = paper.fake.orders
    real = paper.fake._delete

    def delete(item):  # the entry fills after the list was read
        if entry["status"] != "filled":
            paper.fake.fill(entry)
        return real(item)

    paper.fake._delete = delete
    try:
        done = paper.gateway.cancel(stop["id"])
    except BrokerError as exc:
        done = exc
    assert isinstance(done, BrokerError)
    assert stop["status"] == "held"


def test_a_reconciliation_before_the_send_does_not_settle_it(paper):
    real = paper.fake._answer
    state = {"on": False}

    def answer(request):
        if state["on"] and request.url.path == "/v2/clock":
            state["on"] = False
            paper.clock.now += SETTLE_AFTER  # slow reads, each tried three times
            reconcile(paper)  # the owner's command, in another process
        return real(request)

    paper.fake._answer = answer
    gateway = paper.gateway
    proposal = gateway.propose(buy(), "t", [paper.regime], "p")
    report = gateway.check(proposal)
    state["on"] = True
    refused = gateway.execute(report, "shown", "elicitation")
    assert not refused.placed
    assert "too slowly" in refused.reason
    assert posts(paper) == []


def test_verdicts_do_not_give_the_price_away(paper):
    """Each verdict is one bit of the price, so a day's proposals are few."""

    async def journey(session, asked):
        for number in range(PROPOSALS_PER_SYMBOL + 1):
            order = buy("1", limit_price=str(100 + number))
            answer = await session.call_tool(
                "propose_order", arguments(order, paper.regime)
            )
            assert answer.isError == (number == PROPOSALS_PER_SYMBOL)
        answer = await session.call_tool(
            "propose_order", arguments(flatten(), paper.regime)
        )
        assert not answer.isError

    run_mcp(paper.gateway, journey, YES)


def test_an_old_last_equity_does_not_measure_todays_loss(paper):
    # Wednesday 4 March. The snapshot is Friday's; Monday and Tuesday are missing.
    paper.fake.cash = Decimal(95_000)  # Tuesday closed at 100,000: down 5% today
    paper.fake.account_changes = {"last_equity": "95000", "balance_asof": "2026-02-27"}
    try:
        failed = refusals(paper.gateway, paper.regime, buy("5"))
    except BrokerError:
        return
    assert "daily_loss" in failed


def test_two_processes_record_a_recovered_order_once(paper):
    paper.fake.fail("POST", "/v2/orders", httpx.ReadTimeout, after=True)
    real = paper.broker._look_up

    def look_up(client_order_id):  # 4 looks x 3 attempts x 10 s is over two minutes
        paper.clock.now += SETTLE_AFTER
        recover_orders(paper.ledger, {"alpaca": paper.broker}, paper.clock)
        return real(client_order_id)

    paper.broker._look_up = look_up
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    paper.fake.fill(paper.fake.orders[1], price="94")
    paper.gateway.portfolio()
    stops = paper.gateway._ledger_history()["stop_outs"]
    assert len(stops) == 1, f"one stop-out counted {len(stops)} times"


@pytest.mark.parametrize("status", ["rejected", "canceled"])
def test_a_dead_attached_stop_is_not_reported_as_a_stop(paper, status):
    real = paper.fake.add

    def add(**fields):
        item = real(**fields)
        if fields.get("group_role") == "stop_loss":
            item["status"] = status
        return item

    paper.fake.add = add
    placed = place(paper.gateway, paper.regime, buy(attached_stop="95"))
    assert held(paper) == 10
    assert "NO attached stop" in placed.reason, placed.reason


def test_cancelling_a_target_that_takes_its_stop_is_reported(paper):
    group = {"group_id": "g1"}
    entry = paper.fake.add(limit_price="100", group_role="entry", **group)
    leg = {"side": "sell", "parent": entry["id"], "status": "held", **group}
    paper.fake.add(limit_price="120", group_role="take_profit", **leg)
    stop = paper.fake.add(stop_price="95", group_role="stop_loss", **leg)
    paper.fake.fill(entry)
    paper.fake.fail("POST", "/v2/orders", 403)
    refused = place(paper.gateway, paper.regime, flatten())
    assert not refused.placed and held(paper) == 10
    assert "could not be confirmed" in refused.reason
    assert stop["status"] == "new"


def test_a_flatten_cancels_only_what_the_person_was_shown(paper):
    place(paper.gateway, paper.regime, buy())
    gateway = paper.gateway
    report = gateway.check(gateway.propose(flatten(), "t", [paper.regime], "p"))
    text = gateway.confirmation_text(report)
    late = paper.fake.add(side="sell", limit_price="120")  # by hand, while asked
    gateway.execute(report, text, "elicitation")
    assert late["status"] == "new" or late["id"] in text


def test_the_kill_switch_keeps_a_stop_placed_as_an_exit(paper):
    place(paper.gateway, paper.regime, buy())
    place(paper.gateway, paper.regime, sell(order_type="stop", stop_price="95"))
    stop = paper.fake.orders[-1]
    assert stop["type"] == "stop"
    paper.gateway.kill("x")
    assert stop["status"] == "new"
