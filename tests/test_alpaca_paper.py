"""The Alpaca paper adapter behind the gate, against a local fake of Alpaca."""

import json
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from alpaca_fake import PRIVATE, Paper, buy, flatten, sell
from exec_fixtures import TODAY, YES, arguments, contract, leg, order, place, refusals
from exec_fixtures import run as run_mcp
from paper_desk import posts

from quantflux_exec.broker import BrokerError, OrderRefused
from quantflux_exec.reconcile import SETTLE_AFTER, run_reconciliation
from quantflux_exec.server import WITHHELD

PROPOSAL = "20260304150000000000-" + "a" * 32
OTHER = "20260304150000000000-" + "b" * 32


def reconcile(paper: Paper):
    _, result = run_reconciliation(
        paper.ledger, {"alpaca": paper.broker}, paper.clock(), paper.clock
    )
    return result


def kinds(paper: Paper) -> set[tuple[str, str]]:
    return {(item.kind, item.what) for item in reconcile(paper).findings}


# The whole way through ---------------------------------------------------------


def test_a_confirmed_order_reaches_the_paper_account_once(paper, mode: str) -> None:
    async def journey(session, asked) -> None:
        proposed = await session.call_tool(
            "propose_order", arguments(buy(attached_stop=Decimal(95)), paper.regime)
        )
        proposal_id = proposed.structured_content["result"]
        placed = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert placed.structured_content["placed"], placed
        again = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert not again.structured_content["placed"]
        (question,) = asked
        assert "Alpaca PAPER account" in question
        assert "time in force: until cancelled" in question
        assert "WITHOUT ASKING YOU AGAIN" in question

    run_mcp(paper.gateway, journey, YES, mode=mode)
    (sent,) = posts(paper)
    assert sent == {
        "symbol": "ACME",
        "qty": "10",
        "side": "buy",
        "type": "limit",
        "time_in_force": "gtc",
        "client_order_id": sent["client_order_id"],
        "position_intent": "buy_to_open",
        "extended_hours": False,
        "limit_price": "100",
        "order_class": "oto",
        "stop_loss": {"stop_price": "95"},
    }
    (recorded,) = paper.ledger.events("order")
    entry, stop = paper.fake.orders
    assert recorded["payload"]["broker_order_id"] == entry["id"]
    assert recorded["payload"]["stop_order_id"] == stop["id"]
    result = reconcile(paper)
    assert result.findings == ()
    assert set(result.matched) == {entry["id"], stop["id"]}


def test_no_variable_skips_the_confirmation_on_the_paper_account(
    paper, monkeypatch, mode: str
) -> None:
    monkeypatch.setenv("QUANTFLUX_EXEC_PAPER_AUTOCONFIRM", "1")
    monkeypatch.setenv("QUANTFLUX_UNATTENDED_PAPER_ORDERS", "true")

    async def journey(session, asked) -> None:
        proposed = await session.call_tool(
            "propose_order", arguments(buy(), paper.regime)
        )
        proposal_id = proposed.structured_content["result"]
        placed = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert placed.is_error
        assert "cannot ask" in placed.content[0].text

    run_mcp(paper.gateway, journey, mode=mode)
    assert posts(paper) == []


def test_no_price_reaches_the_model(paper, mode: str) -> None:
    place(paper.gateway, paper.regime, buy())
    paper.fake.prices["ACME"] = Decimal("101.37")
    paper.clock.now += timedelta(minutes=11)

    async def journey(session, asked) -> None:
        book = (await session.call_tool("get_portfolio")).structured_content
        assert book["equity"] is None and book["peak_equity"] is None
        assert book["positions"][0]["price"] is None
        assert book["positions"][0]["quantity"] == "10"
        proposed = await session.call_tool(
            "propose_order", arguments(sell("4", limit_price="101"), paper.regime)
        )
        proposal_id = proposed.structured_content["result"]
        report = await session.call_tool("check_order", {"proposal_id": proposal_id})
        details = {c["name"]: c["detail"] for c in report.structured_content["checks"]}
        assert details["order_type"] == details["position_size"] == WITHHELD
        assert "Reduces" not in json.dumps(report.structured_content)
        assert details["kill_switch"] != WITHHELD
        placed = await session.call_tool("place_order", {"proposal_id": proposal_id})
        for answer in (book, report.structured_content, placed.structured_content):
            assert "101.37" not in json.dumps(answer)

    run_mcp(paper.gateway, journey, YES, mode=mode)


# What the gate reads ---------------------------------------------------------


def test_the_book_quotes_and_borrow_come_from_the_broker(paper) -> None:
    place(paper.gateway, paper.regime, buy("10.5"))
    book = paper.broker.book("qf-alpaca-paper", TODAY)
    (position,) = book.positions
    assert (position.quantity, position.price) == (Decimal("10.5"), Decimal(100))
    assert position.opened_on == TODAY
    assert book.equity == Decimal(100_000)
    quote = paper.broker.quotes({"ACME"})["ACME"]
    assert quote.price == Decimal(100)
    age = paper.clock.now - quote.as_of
    assert timedelta(seconds=59) < age < timedelta(seconds=61)
    assert paper.broker.borrow("ACME").easy_to_borrow
    assert paper.broker.borrow("NONE") is None
    assert paper.broker.quotes({"NONE", "BTC/USD", "ACME:2026-04-17:C:100"}) == {}


@pytest.mark.parametrize(
    "changes",
    [
        {"p": None},
        {"p": 0},
        {"p": "NaN"},
        {"t": None},
        {"t": "2026-03-04T15:00:00"},
        {"u": "canceled"},
        {"u": "incorrect"},
        {"u": "something new"},
    ],
)
def test_a_bad_price_fails_the_gate(paper, changes) -> None:
    paper.fake.trade_changes = changes
    failed = refusals(paper.gateway, paper.regime, buy())
    assert {"data_freshness", "order_type", "margin"} <= failed


def test_an_old_price_fails_the_gate(paper) -> None:
    paper.fake.trade_age = 1000
    assert refusals(paper.gateway, paper.regime, buy()) == {"data_freshness"}


@pytest.mark.parametrize(
    "field",
    [
        "equity",
        "cash",
        "last_equity",
        "maintenance_margin",
        "balance_asof",
        "status",
        "currency",
        "account_number",
        "trading_blocked",
    ],
)
@pytest.mark.parametrize("value", [None, "", "unknown", "NaN"])
def test_an_unreadable_account_stops_every_order(paper, field, value) -> None:
    paper.fake.account_changes = {field: value}
    try:
        answer = place(paper.gateway, paper.regime, buy()).reason
        assert paper.outcomes() == ["rejected"]
    except (AssertionError, BrokerError) as exc:  # a failed check, or no reading
        answer = str(exc)
    assert posts(paper) == []
    assert not any(secret in answer for secret in PRIVATE)


@pytest.mark.parametrize(
    "changes",
    [
        {"qty": None},
        {"qty": "abc"},
        {"asset_class": None},
        {"cost_basis": None},
        {"current_price": "0"},
        {"qty_available": None},
    ],
)
def test_a_position_that_cannot_be_measured_stops_every_order(paper, changes) -> None:
    place(paper.gateway, paper.regime, buy())
    paper.fake.position_changes = changes
    with pytest.raises(BrokerError):
        refusals(paper.gateway, paper.regime, flatten())


def test_an_old_equity_snapshot_fails_entries_only(paper) -> None:
    for day in ("2026-02-27", "2026-03-02", "2026-03-09"):
        paper.fake.account_changes = {"balance_asof": day}
        failed = refusals(paper.gateway, paper.regime, buy())
        assert failed == {"daily_loss"}


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "a new state"},
        {"asset_class": "crypto", "symbol": "BTC/USD"},
        {"asset_class": "us_option", "symbol": "ACME260417X00100000"},
        {"side": None},
        {"qty": None, "notional": "500"},
        {"filled_qty": None},
        {"submitted_at": None},
    ],
)
def test_an_order_that_cannot_be_read_stops_the_gate_not_the_kill_switch(
    paper, changes
) -> None:
    item = paper.fake.add(**changes)
    with pytest.raises(BrokerError) as caught:
        refusals(paper.gateway, paper.regime, buy())
    assert not any(secret in str(caught.value) for secret in PRIVATE)
    assert paper.gateway.kill("test") == 1
    assert item["status"] == "canceled"


def test_an_unknown_borrow_status_is_no_answer(paper) -> None:
    for value in (None, "maybe"):
        paper.fake.asset_changes = {"borrow_status": value}
        assert paper.broker.borrow("ACME") is None
    paper.fake.asset_changes = {"borrow_status": "hard_to_borrow"}
    assert not paper.broker.borrow("ACME").easy_to_borrow


def test_day_trades_and_loss_sales_follow_from_the_fills(paper) -> None:
    place(paper.gateway, paper.regime, buy())
    paper.fake.prices["ACME"] = Decimal("99.5")
    place(paper.gateway, paper.regime, sell("4", limit_price="99.5"))
    place(paper.gateway, paper.regime, flatten("6"))
    assert paper.broker.day_trades_5d(TODAY) == 2
    assert paper.broker.day_trades_5d(TODAY + timedelta(days=8)) == 0
    sales = paper.broker.loss_sales(TODAY)
    assert {(sale.underlying, sale.sold_on) for sale in sales} == {("ACME", TODAY)}
    assert paper.broker.loss_sales(TODAY + timedelta(days=1)) == ()
    paper.clock.now += timedelta(minutes=11)
    failed = refusals(paper.gateway, paper.regime, buy(limit_price="99.5"))
    assert failed == {"wash_sale"}


@pytest.mark.parametrize(
    "changes",
    [{"side": "short"}, {"asset_class": "us_option"}, {"qty": "11"}, {"symbol": "8X"}],
)
def test_a_position_nobody_can_follow_stops_entries(paper, changes) -> None:
    place(paper.gateway, paper.regime, buy())
    paper.fake.position_changes = changes
    paper.clock.now += timedelta(minutes=11)
    assert refusals(paper.gateway, paper.regime, buy()) == {"reconciliation"}


def test_fills_that_sell_more_than_was_bought_stop_entries(paper) -> None:
    paper.fake.fill(paper.fake.add(side="sell"))
    paper.fake.fills[-1]["side"] = "sell"  # not what Alpaca calls a short sale
    assert "reconciliation" in refusals(paper.gateway, paper.regime, buy())
    assert "close more than" in paper.gateway.unexplained["ACME"]


def test_long_histories_are_read_to_the_end(paper, monkeypatch) -> None:
    monkeypatch.setattr("quantflux_exec.alpaca.ORDER_PAGE", 2)
    monkeypatch.setattr("quantflux_exec.alpaca.FILL_PAGE", 2)
    for _ in range(5):
        paper.fake.fill(paper.fake.add(qty="1"))
    assert len(paper.broker.order_history()) == len(paper.broker.executions()) == 5
    monkeypatch.setattr("quantflux_exec.alpaca.MAX_PAGES", 2)
    with pytest.raises(BrokerError, match="more history"):
        paper.broker.executions()


def test_a_fill_that_is_not_listed_yet_is_waited_for(paper) -> None:
    place(paper.gateway, paper.regime, buy())
    hidden, paper.fake.fills = paper.fake.fills, []
    paper.broker.order_history()
    with pytest.raises(BrokerError, match="not listed every fill"):
        paper.broker.executions()
    paper.fake.fills = hidden
    assert len(paper.broker.executions()) == 1


# What is refused --------------------------------------------------------------


@pytest.mark.parametrize(
    ("asked", "why"),
    [
        (
            order(leg(option=contract(100)), limit_price="5", quantity="1.5"),
            "a fraction of a contract",
        ),
        (order(leg(asset_class="crypto"), underlying="BTC/USD"), "crypto orders"),
        (order(leg("sell")), "a short without a stop"),
        (order(leg("sell"), quantity="1.5", attached_stop="105"), "sold short"),
        (buy("1.0000000001"), "9 decimals"),
        (buy(limit_price="100.001"), "finer than a cent"),
        (buy(attached_stop="95.001"), "finer than a cent"),
        (buy("1.5", attached_stop="95"), "fraction of a share"),
    ],
)
def test_what_is_not_supported_is_refused_with_a_reason(paper, asked, why) -> None:
    with pytest.raises(ValueError, match=why):
        paper.gateway.propose(asked, "thesis", [paper.regime], "plan")
    with pytest.raises(OrderRefused, match=why):
        paper.broker.submit(asked, PROPOSAL, TODAY)
    assert posts(paper) == []


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"asset_changes": {"tradable": False}}, "does not trade"),
        ({"asset_changes": {"status": "inactive"}}, "does not trade"),
        ({"asset_changes": {"class": "crypto"}}, "no such US stock"),
        ({"asset_changes": {"fractionable": False}}, "whole shares only"),
        ({"is_open": False}, "market is closed"),
        ({"account_changes": {"trading_blocked": True}}, "blocked"),
        ({"account_changes": {"account_blocked": True}}, "blocked"),
        ({"account_changes": {"trade_suspended_by_user": True}}, "blocked"),
        ({"account_changes": {"status": "ACCOUNT_CLOSED"}}, "not active"),
        ({"account_changes": {"non_marginable_buying_power": "9"}}, "not borrow"),
        ({"cash": Decimal(9)}, "not borrow"),
    ],
)
def test_an_entry_is_refused_before_it_is_sent(paper, changes, why) -> None:
    for name, value in changes.items():
        setattr(paper.fake, name, value)
    with pytest.raises(OrderRefused, match=why):
        paper.broker.submit(buy("10.5"), PROPOSAL, TODAY)
    assert posts(paper) == []


def test_one_entry_at_a_time_may_be_open(paper) -> None:
    paper.fake.fills_at_once = False
    assert place(paper.gateway, paper.regime, buy()).status == "open"
    second = place(paper.gateway, paper.regime, buy())
    assert not second.placed
    assert "still open" in second.reason
    assert paper.outcomes() == ["open", "rejected"]
    assert len(posts(paper)) == 1


@pytest.mark.parametrize("number", ["010203ABCD", "XPA123", "pa123"])
def test_an_account_that_is_not_paper_is_refused(paper, number) -> None:
    paper.fake.account_changes = {"account_number": number}
    with pytest.raises(BrokerError, match="as paper"):
        paper.restart()
    with pytest.raises(BrokerError, match="as paper"):
        paper.broker.submit(buy(), PROPOSAL, TODAY)
    assert posts(paper) == []


def test_keys_that_open_another_account_are_refused(paper) -> None:
    paper.fake.account_changes = {"account_number": "PA0SYNTHETIC2"}
    with pytest.raises(BrokerError, match="another account"):
        paper.gateway.portfolio()


# Lost answers --------------------------------------------------------------------


@pytest.mark.parametrize(
    "how",
    [
        httpx.ReadTimeout,
        httpx.RemoteProtocolError,
        500,
        504,
        429,
        b"not json",
        b"{}",
        302,
    ],
)
def test_an_order_whose_answer_was_lost_is_found_and_not_sent_again(paper, how) -> None:
    paper.fake.fail("POST", "/v2/orders", how, after=True)
    if how == b"{}":  # an answer that names no order: the next look finds it
        with pytest.raises(BrokerError):
            place(paper.gateway, paper.regime, buy(attached_stop="95"))
        assert paper.outcomes() == ["error"]
        paper.gateway._lost_orders()
        assert paper.outcomes() == ["error", "filled"]
    else:
        placed = place(paper.gateway, paper.regime, buy(attached_stop="95"))
        assert placed.placed and placed.status == "filled"
    assert len(posts(paper)) == 1
    assert reconcile(paper).findings == ()


def test_an_order_that_may_exist_blocks_entries_until_reconciled(paper) -> None:
    paper.fake.fail("POST", "/v2/orders", httpx.ReadTimeout)
    with pytest.raises(BrokerError, match="not sent again"):
        place(paper.gateway, paper.regime, buy())
    assert len(posts(paper)) == 1
    assert paper.outcomes() == ["error"]

    def attempt():
        gateway = paper.gateway
        proposal = gateway.propose(buy(), "thesis", [paper.regime], "plan")
        return gateway.ready(proposal)

    assert "outcome is not known" in attempt().reason
    reconcile(paper)  # too soon: the order may still show up
    assert "outcome is not known" in attempt().reason
    paper.clock.now += SETTLE_AFTER
    assert "outcome is not known" in attempt().reason
    assert reconcile(paper).findings == ()
    assert attempt() is None
    late = paper.gateway.propose(sell(), "thesis", [paper.regime], "plan")
    assert paper.gateway.ready(late) is None


def test_a_crash_between_sending_and_recording_is_recovered(paper, monkeypatch) -> None:
    def crash(*_args) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(paper.gateway, "_record_result", crash)
    with pytest.raises(KeyboardInterrupt):
        place(paper.gateway, paper.regime, buy(attached_stop="95"))
    assert paper.outcomes() == []

    gateway = paper.restart()
    late = gateway.propose(buy(), "thesis", [paper.regime], "plan")
    assert "found at the broker" in gateway.ready(late).reason
    again = gateway.propose(buy(), "thesis", [paper.regime], "plan")
    assert gateway.ready(again) is None
    (recorded,) = paper.ledger.events("order")
    assert recorded["payload"]["recovered"]
    assert recorded["payload"]["stop_order_id"] == paper.fake.orders[1]["id"]
    assert len(posts(paper)) == 1
    assert reconcile(paper).findings == ()
    (sent,) = paper.ledger.events("intent")
    assert "already sent" in gateway.ready(sent["payload"]["proposal_id"]).reason


def test_the_same_id_is_never_sent_twice(paper) -> None:
    first = paper.broker.submit(buy(), PROPOSAL, TODAY)
    again = paper.broker.submit(buy(), PROPOSAL, TODAY)
    assert again.broker_order_id == first.broker_order_id
    assert len(posts(paper)) == 1


def test_a_duplicate_refusal_finds_the_order(paper) -> None:
    paper.fake.moved["ACME"] = Decimal(10)
    paper.fake.fail("GET", "/v2/orders:by_client_order_id", 404)
    held = paper.fake.add(client_order_id=PROPOSAL, side="sell", limit_price="101")
    paper.fake.fail("GET", "/v2/orders:by_client_order_id", 500, times=3)
    result = paper.broker.submit(buy(), PROPOSAL, TODAY)
    assert result.broker_order_id == held["id"]


def test_an_answer_about_another_order_is_not_trusted(paper) -> None:
    paper.fake.fail("POST", "/v2/orders", json.dumps(_other_order(paper)).encode())
    with pytest.raises(BrokerError, match="not the one sent"):
        place(paper.gateway, paper.regime, buy())
    assert paper.outcomes() == ["error"]


def _other_order(paper: Paper) -> dict:
    item = paper.fake.nested(paper.fake.add(client_order_id=OTHER))
    paper.fake.orders.clear()
    return item


# Rejects, limits and outages ------------------------------------------------------


def test_a_reject_is_recorded_without_alpacas_words(paper) -> None:
    paper.fake.fail("POST", "/v2/orders", 403)
    placed = place(paper.gateway, paper.regime, buy())
    assert not placed.placed
    assert placed.status == "rejected"
    assert "HTTP 403" in placed.reason
    assert not any(secret in placed.model_dump_json() for secret in PRIVATE)
    (recorded,) = paper.ledger.events("order")
    assert recorded["payload"]["status"] == "rejected"
    assert not any(secret in json.dumps(recorded) for secret in PRIVATE)
    assert reconcile(paper).findings == ()
    paper.clock.now += timedelta(minutes=1)
    assert place(paper.gateway, paper.regime, buy()).placed


def test_an_order_the_exchange_rejects_is_not_placed(paper) -> None:
    paper.fake.fills_at_once = False
    placed = place(paper.gateway, paper.regime, buy())
    paper.fake.end(paper.fake.orders[0], "rejected")
    assert placed.status == "open"
    assert paper.broker.find(placed.proposal_id).status == "rejected"
    assert reconcile(paper).findings == ()


def test_reads_wait_out_a_rate_limit_and_an_outage(paper) -> None:
    paper.fake.fail("GET", "/v2/account", 429, x_ratelimit_reset="99999999999")
    paper.fake.fail("GET", "/v2/positions", 503, times=2)
    paper.gateway.portfolio()
    assert max(paper.waits) == 5.0
    paper.fake.fail("GET", "/v2/positions", 429, times=3)
    with pytest.raises(BrokerError, match="limit of requests") as caught:
        paper.gateway.portfolio()
    assert not any(secret in str(caught.value) for secret in PRIVATE)
    paper.fake.fail("GET", "/v2/clock", httpx.ConnectTimeout, times=3)
    with pytest.raises(BrokerError, match="did not answer"):
        paper.broker.submit(buy(), PROPOSAL, TODAY)
    assert posts(paper) == []


def test_refused_keys_are_not_tried_again(paper) -> None:
    before = len(paper.fake.requests)
    paper.fake.fail("GET", "/v2/positions", 401, times=9)
    with pytest.raises(BrokerError, match="refuses these keys"):
        paper.gateway.portfolio()
    paths = [request.url.path for request in paper.fake.requests[before:]]
    assert paths.count("/v2/positions") == 1


def test_fills_that_cannot_be_read_do_not_hide_a_placed_order(paper) -> None:
    proposal = paper.gateway.propose(buy(), "thesis", [paper.regime], "plan")
    report = paper.gateway.check(proposal)
    real = paper.broker.submit

    def submit(*args):
        result = real(*args)
        paper.fake.fail("GET", "/v2/account/activities", 500, times=3)
        return result

    paper.broker.submit = submit
    placed = paper.gateway.execute(report, "shown", "elicitation")
    assert placed.placed
    assert "recorded later" in placed.reason


# Fills, cancels, stops and replacements -------------------------------------------


def test_a_part_fill_counts_and_leaves_the_rest_open(paper) -> None:
    paper.leave_entries_open()
    paper.fake.fills_at_once = False
    placed = place(paper.gateway, paper.regime, buy(attached_stop="95"))
    entry, stop = paper.fake.orders
    paper.fake.fill(entry, "4")
    assert paper.gateway.portfolio().positions[0].quantity == 4
    (resting,) = paper.gateway._open_orders()
    assert resting.remaining == {"ACME": Decimal(6)}
    assert reconcile(paper).findings == ()  # its stop sleeps, and is not missing
    # The day ends, or a person cancels it: the filled part never gets its stop.
    assert paper.gateway.cancel(placed.broker_order_id)
    assert stop["status"] == "canceled"
    assert ("quantity_mismatch", "resting") in kinds(paper)
    assert refusals(paper.gateway, paper.regime, buy()) == {"reconciliation"}
    assert place(paper.gateway, paper.regime, flatten("4")).placed


def test_a_cancel_counts_only_once_it_is_confirmed(paper) -> None:
    paper.fake.fills_at_once = False
    entry_id = place(paper.gateway, paper.regime, buy()).broker_order_id
    paper.fake.on_cancel = "wait"
    assert not paper.gateway.cancel(entry_id)
    with pytest.raises(BrokerError, match="is not confirmed"):
        paper.gateway.kill("test")
    assert paper.ledger.kill_switch_on()
    paper.fake.orders[0]["status"] = "canceled"
    assert not paper.gateway.cancel(entry_id)  # nothing open to cancel
    assert reconcile(paper).findings == ()


def test_a_fill_that_wins_the_race_with_a_cancel_is_recorded(paper) -> None:
    paper.fake.fills_at_once = False
    entry_id = place(paper.gateway, paper.regime, buy()).broker_order_id
    paper.fake.on_cancel = "fill"
    assert not paper.gateway.cancel(entry_id)
    assert paper.gateway.portfolio().positions[0].quantity == 10
    assert len(list(paper.ledger.events("fill"))) == 1
    assert reconcile(paper).findings == ()


def test_a_cancel_whose_answer_was_lost_is_checked(paper) -> None:
    paper.fake.fills_at_once = False
    entry_id = place(paper.gateway, paper.regime, buy()).broker_order_id
    paper.fake.fail("DELETE", "/v2/orders", httpx.ReadTimeout, after=True)
    assert paper.gateway.cancel(entry_id)


def test_the_kill_switch_leaves_a_working_stop_and_its_target(paper) -> None:
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    entry, stop = paper.fake.orders
    target = paper.fake.add(
        side="sell",
        limit_price="120",
        group_id=stop["group_id"],
        group_role="take_profit",
        parent=entry["id"],
    )
    by_hand = paper.fake.add(limit_price="50")
    assert paper.gateway.kill("test") == 1
    assert by_hand["status"] == "canceled"
    assert stop["status"] == target["status"] == "new"
    with pytest.raises(BrokerError, match="flatten the position"):
        paper.gateway.cancel(stop["id"])


def test_a_flatten_takes_the_attached_stop_away_first(paper) -> None:
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    stop = paper.fake.orders[1]
    for asked, why in (
        (sell("4", limit_price="100"), "no second exit"),
        (sell(purpose="flatten", limit_price="100"), "at market"),
        (flatten("4"), "whole position"),
    ):
        refused = place(paper.gateway, paper.regime, asked)
        assert not refused.placed
        assert why in refused.reason
    assert stop["status"] == "new"
    assert place(paper.gateway, paper.regime, flatten()).status in ("open", "filled")
    assert stop["status"] == "canceled"
    *_, recorded = paper.ledger.events("order")
    assert recorded["payload"]["stops_cancelled"] == [stop["id"]]
    assert posts(paper)[-1]["position_intent"] == "sell_to_close"
    assert paper.gateway.portfolio().positions == ()
    assert reconcile(paper).findings == ()


def test_a_flatten_says_when_it_left_a_position_without_a_stop(paper) -> None:
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    stop = paper.fake.orders[1]
    paper.fake.fail("POST", "/v2/orders", 403)
    refused = place(paper.gateway, paper.regime, flatten())
    assert not refused.placed
    assert stop["id"] in refused.reason
    assert "NO STOP" in refused.reason
    assert ("quantity_mismatch", "resting") in kinds(paper)


def test_a_stop_that_fills_while_it_is_cancelled_stops_the_flatten(paper) -> None:
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    paper.fake.on_cancel = "fill"
    refused = place(paper.gateway, paper.regime, flatten())
    assert not refused.placed
    assert "may have filled" in refused.reason
    assert len(posts(paper)) == 1
    assert paper.gateway.portfolio().positions == ()
    assert reconcile(paper).findings == ()


def test_a_stop_that_triggers_is_a_stop_out(paper) -> None:
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    paper.fake.fill(paper.fake.orders[1], price="94")
    paper.gateway.portfolio()
    (stopped,) = paper.gateway._ledger_history()["stop_outs"]
    assert stopped.realised == Decimal(-60)
    assert reconcile(paper).findings == ()


def test_a_replaced_order_is_a_finding_for_the_owner(paper) -> None:
    paper.fake.fills_at_once = False
    place(paper.gateway, paper.regime, buy())
    ours = paper.fake.orders[0]
    ours["status"] = "replaced"
    paper.fake.add(limit_price="101", replaces=ours["id"])
    assert kinds(paper) == {("unknown_to_us", "order")}
    assert refusals(paper.gateway, paper.regime, buy()) == {"reconciliation"}


def test_a_stop_replaced_by_hand_still_counts_as_the_stop(paper) -> None:
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    _, stop = paper.fake.orders
    stop["status"] = "replaced"
    paper.fake.add(
        side="sell",
        stop_price="96",
        group_id=stop["group_id"],
        group_role="stop_loss",
        replaces=stop["id"],
    )
    (resting,) = paper.gateway._open_orders()
    assert resting.attached
    assert place(paper.gateway, paper.regime, flatten()).placed


def test_orders_expire_with_the_day(paper) -> None:
    paper.fake.fills_at_once = False
    place(paper.gateway, paper.regime, buy())
    assert posts(paper)[0]["time_in_force"] == "day"
    paper.fake.end(paper.fake.orders[0], "expired")
    assert paper.gateway._open_orders() == ()
    assert reconcile(paper).findings == ()


def test_a_closed_market_lets_only_a_flatten_wait(paper) -> None:
    place(paper.gateway, paper.regime, buy())
    paper.fake.is_open = False
    refused = place(paper.gateway, paper.regime, sell("4"))
    assert "market is closed" in refused.reason
    waiting = place(paper.gateway, paper.regime, flatten())
    assert waiting.status == "open"
    # It reserves the shares, so no second one can be sent beside it.
    paper.fake.on_cancel = "wait"
    second = paper.gateway.propose(flatten(), "again", [paper.regime], "plan")
    report = paper.gateway.check(second)
    assert not paper.gateway.execute(report, "shown", "elicitation").placed
    assert len(posts(paper)) == 2
    paper.fake.fill(paper.fake.orders[-1])
    assert reconcile(paper).findings == ()


def test_fractions_are_exact(paper) -> None:
    place(paper.gateway, paper.regime, buy("0.123456789"))
    assert posts(paper)[0]["qty"] == "0.123456789"
    assert posts(paper)[0]["time_in_force"] == "day"
    assert place(paper.gateway, paper.regime, flatten("0.123456789")).placed
    assert paper.gateway.portfolio().positions == ()
    assert reconcile(paper).findings == ()


def test_an_order_placed_by_hand_is_found_without_its_text(paper) -> None:
    paper.fake.fill(paper.fake.add(limit_price="100"))
    assert ("unknown_to_us", "order") in kinds(paper)
    for path in paper.root.rglob("*.json"):
        assert not any(secret in path.read_text() for secret in PRIVATE)
