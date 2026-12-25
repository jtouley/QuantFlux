"""What an adversarial review of the Alpaca adapter proved, one test for each finding.

Each failed on the code it was written against.
"""

import json
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from alpaca_fake import Paper, buy, flatten, sell
from exec_fixtures import YES, arguments, place, refusals
from exec_fixtures import run as run_mcp

from quantflux_exec.broker import BrokerError
from quantflux_exec.ledger import Ledger
from quantflux_exec.reconcile import SETTLE_AFTER, recover_orders, run_reconciliation
from quantflux_exec.server import PROPOSALS_PER_SYMBOL, _lock_folder, _only_gateway


@pytest.fixture
def paper(tmp_path, monkeypatch) -> Paper:
    """Most findings were about entries left open, as after a crash."""
    paper = Paper(tmp_path, monkeypatch)
    paper.leave_entries_open()
    return paper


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
    assert "NO STOP" in refused.reason
    assert stop["status"] == "canceled"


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


def call(paper, tool, **args) -> str:
    out = []

    async def journey(session, asked):
        out.append((await session.call_tool(tool, args)).model_dump_json())

    run_mcp(paper.gateway, journey, YES)
    return out[0]


@pytest.mark.parametrize("seconds", [5, 9, 20])
def test_a_slow_flatten_does_not_strip_the_stop_and_stay(paper, seconds):
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    stop = paper.fake.orders[1]
    proposal = paper.gateway.propose(flatten(), "t", [paper.regime], "p")
    report = paper.gateway.check(proposal)
    real_submit, real = paper.broker.submit, paper.fake._answer
    slow = {"on": False}

    def answer(request):
        if slow["on"]:
            paper.clock.now += timedelta(seconds=seconds)
        return real(request)

    def submit(*args):
        slow["on"] = True
        return real_submit(*args)

    paper.fake._answer, paper.broker.submit = answer, submit
    out = paper.gateway.execute(report, "shown", "elicitation")
    assert out.placed or stop["status"] == "new", out.reason
    assert out.placed == (seconds == 5)


@pytest.mark.parametrize("how", ["late snapshot", "calendar down"])
def test_a_flatten_does_not_need_yesterdays_equity(paper, how):
    place(paper.gateway, paper.regime, buy())
    if how == "late snapshot":  # Wednesday; Tuesday's close is not in yet
        paper.fake.account_changes = {"balance_asof": "2026-03-02"}
    else:
        paper.restart()
        paper.fake.fail("GET", "/v2/calendar", 503, times=99)
    try:
        out = place(paper.gateway, paper.regime, flatten())
        assert out.placed
    except BrokerError as exc:
        pytest.fail(f"flatten impossible: {exc}")


def test_flatten_limits_do_not_give_the_price_away(paper):
    secret = Decimal("103.37")
    paper.fake.prices["ACME"] = secret
    found = []

    async def journey(session, asked):
        low, high = 10290, 10600
        while high - low > 1:
            middle = (low + high) // 2
            order = sell("1", purpose="flatten", limit_price=str(Decimal(middle) / 100))
            r = await session.call_tool("propose_order", arguments(order, paper.regime))
            if r.isError:
                return
            r = await session.call_tool(
                "check_order", {"proposal_id": r.structuredContent["result"]}
            )
            checks = {c["name"]: c["status"] for c in r.structuredContent["checks"]}
            if checks["order_type"] == "pass":
                low = middle
            else:
                high = middle
        found.append((Decimal(low) / 100 / Decimal("1.01")).quantize(Decimal("0.01")))

    run_mcp(paper.gateway, journey, YES)  # nothing is even held
    assert found != [secret], f"model worked out {found[0]}"


def test_a_lost_part_flatten_is_not_repeated_untold(paper):
    place(paper.gateway, paper.regime, buy())
    paper.fake.fail("POST", "/v2/orders", httpx.ReadTimeout, after=True)
    real = paper.broker._look_up

    def look_up(client_order_id):
        paper.fake.fail("GET", "/v2/orders:by_client_order_id", 503, times=12)
        return real(client_order_id)

    paper.broker._look_up = look_up
    with pytest.raises(BrokerError, match="not sent again"):
        place(paper.gateway, paper.regime, flatten("4"))
    assert held(paper) == 6
    gateway, asked_text = paper.gateway, []
    proposal = gateway.propose(flatten("4"), "same", [paper.regime], "p")

    async def journey(session, asked):
        await session.call_tool("place_order", {"proposal_id": proposal})
        asked_text.extend(asked)

    run_mcp(gateway, journey, YES)
    told = any("earlier order" in text for text in asked_text)
    assert held(paper) == 6 or told, f"{held(paper)} left, and the person was not told"


@pytest.mark.parametrize("tool", ["cancel_order", "kill_switch"])
def test_another_stop_does_not_hide_shares_without_one(paper, tool):
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    paper.fake.fills_at_once = False
    second = place(paper.gateway, paper.regime, buy(attached_stop="95"))
    entry, stop = paper.fake.orders[2:]
    paper.fake.fill(entry, "4")
    args = (
        {"broker_order_id": second.broker_order_id}
        if tool == "cancel_order"
        else {"reason": "x"}
    )
    answer = call(paper, tool, **args)
    assert stop["status"] == "canceled" and held(paper) == 14  # one stop, for 10
    assert "NO STOP" in answer, answer


@pytest.mark.parametrize("tool", ["cancel_order", "kill_switch"])
def test_a_slow_cancel_of_a_part_filled_entry_warns(paper, tool):
    paper.fake.fills_at_once = False
    placed = place(paper.gateway, paper.regime, buy(attached_stop="95"))
    paper.fake.fill(paper.fake.orders[0], "4")
    paper.fake.on_cancel = "wait"
    args = (
        {"broker_order_id": placed.broker_order_id}
        if tool == "cancel_order"
        else {"reason": "x"}
    )
    answer = call(paper, tool, **args)
    paper.fake.end(paper.fake.orders[0], "canceled")
    assert paper.fake.orders[1]["status"] == "canceled"
    assert "stop" in answer.lower(), answer


def test_a_drawdown_kill_says_what_it_left_without_a_stop(paper):
    paper.fake.fills_at_once = False
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    paper.fake.fill(paper.fake.orders[0], "4")
    paper.fake.cash -= 15_000
    proposal = paper.gateway.propose(buy("1"), "t", [paper.regime], "p")
    answer = call(paper, "check_order", proposal_id=proposal)
    assert paper.gateway.ledger.kill_switch_on()
    assert paper.fake.orders[1]["status"] == "canceled" and held(paper) == 4
    assert "stop" in answer.lower().replace("stoploss_guard", "").replace(
        "stop-outs", ""
    )


def test_the_kill_switch_cancels_a_stop_that_would_open_a_short(paper):
    order = paper.fake.add(side="sell", type="stop", stop_price="95")  # none held
    paper.gateway.kill("x")
    assert order["status"] == "canceled"


def test_a_position_with_a_bracket_can_be_flattened(paper):
    group = {"group_id": "g1"}
    entry = paper.fake.add(limit_price="100", group_role="entry", **group)
    leg = {"side": "sell", "parent": entry["id"], "status": "held", **group}
    paper.fake.add(limit_price="120", group_role="take_profit", **leg)
    paper.fake.add(stop_price="95", group_role="stop_loss", **leg)
    paper.fake.fill(entry)
    out = place(paper.gateway, paper.regime, flatten())
    assert out.placed, out.reason


def test_no_false_alarm_for_a_later_position_without_a_stop(paper):
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    place(paper.gateway, paper.regime, flatten())
    paper.clock.now += timedelta(minutes=11)
    place(paper.gateway, paper.regime, buy())  # the owner confirmed: no stop
    assert "NO STOP" not in paper.gateway.without_stop()


def test_one_account_has_one_gateway(paper, tmp_path, monkeypatch):
    folder = tmp_path / "home"
    monkeypatch.setattr("quantflux_exec.server._lock_folder", lambda: folder)
    locks = _only_gateway(paper.broker, Ledger(tmp_path / "a", namespace="x"))
    with pytest.raises(ValueError, match="already runs"):
        _only_gateway(paper.broker, Ledger(tmp_path / "b", namespace="y"))
    for path in folder.iterdir():
        path.unlink()  # the ledger's own lock still holds
    with pytest.raises(ValueError, match="already runs"):
        _only_gateway(paper.broker, Ledger(tmp_path / "a", namespace="x"))
    for lock in locks:
        lock.close()


def test_the_lock_folder_follows_no_variable(monkeypatch):
    before = _lock_folder()
    for name in ("HOME", "TMPDIR", "XDG_RUNTIME_DIR"):
        monkeypatch.setenv(name, "/elsewhere")
    assert _lock_folder() == before


@pytest.mark.parametrize("field", ["limit_price", "stop_price"])
def test_an_answer_with_another_price_is_not_trusted(paper, field):
    real = paper.fake._post

    def post(body):
        answer = json.loads(real(body).content)
        return httpx.Response(200, json=answer | {field: "150"})

    paper.fake._post = post
    with pytest.raises(BrokerError, match="not the one sent"):
        place(paper.gateway, paper.regime, buy())


def test_a_short_page_of_orders_is_not_the_last(paper, monkeypatch):
    for _ in range(5):
        paper.fake.add(status="canceled")
    real = paper.fake._order_call

    def short(request):  # nested orders counted against the limit
        response = real(request)
        if request.url.path == "/v2/orders":
            return httpx.Response(200, json=response.json()[:2])
        return response

    paper.fake._order_call = short
    assert len(paper.broker.order_history()) == 5


@pytest.mark.parametrize(
    "changes",
    [{"balance_asof": "2026-03-04"}, {"last_equity": None}, {"balance_asof": None}],
)
def test_an_entry_needs_yesterdays_equity(paper, changes):
    paper.fake.account_changes = changes
    assert refusals(paper.gateway, paper.regime, buy()) == {"daily_loss"}


def test_a_recovered_order_counts_once_in_the_budget(paper):
    paper.fake.fail("POST", "/v2/orders", b"{}", after=True)
    with pytest.raises(BrokerError):
        place(paper.gateway, paper.regime, buy())
    recover_orders(paper.ledger, {"alpaca": paper.broker}, paper.clock, timedelta(0))
    assert len(list(paper.ledger.events("order"))) == 2
    proposal = paper.gateway.propose(buy(), "t", [paper.regime], "p")
    checks = {c.name: c for c in paper.gateway.check(proposal).checks}
    assert checks["order_budget"].detail.startswith("1 of")


def test_an_order_never_found_holds_exits_and_warns_a_flatten(paper):
    place(paper.gateway, paper.regime, buy())
    paper.fake.fail("POST", "/v2/orders", httpx.ReadTimeout)
    with pytest.raises(BrokerError, match="not sent again"):
        place(paper.gateway, paper.regime, sell("4"))
    gateway = paper.gateway
    again = gateway.propose(sell("4"), "t", [paper.regime], "p")
    assert "outcome is not known" in gateway.ready(again).reason
    close = gateway.propose(flatten(), "t", [paper.regime], "p")
    assert gateway.ready(close) is None
    assert "outcome is not known" in gateway.confirmation_text(gateway.check(close))


def test_the_portfolio_and_the_kill_switch_say_what_is_wrong(paper):
    paper.fake.fills_at_once = False
    place(paper.gateway, paper.regime, buy(attached_stop="95"))
    paper.fake.fill(paper.fake.orders[0], "4")
    assert "NO STOP works for 4 shares of ACME" in call(paper, "get_portfolio")
    paper.fake.on_cancel = "wait"
    answer = call(paper, "kill_switch", reason="x")
    assert "Kill switch is on" in answer and "is not confirmed" in answer
