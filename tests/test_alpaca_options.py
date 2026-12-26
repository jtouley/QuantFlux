"""Options on the Alpaca paper account: opening, closing, expiry and assignment."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from alpaca_fake import Paper, buy, flatten, sell
from exec_fixtures import (
    LIMITS,
    TODAY,
    YES,
    arguments,
    contract,
    key,
    leg,
    order,
    place,
    refusals,
)
from exec_fixtures import run as run_mcp
from paper_desk import KNOWN, findings, next_day, posts

from quantflux_exec import alpaca, evidence
from quantflux_exec.admin import reconcile_paper
from quantflux_exec.alpaca_options import option_events
from quantflux_exec.alpaca_shapes import OtherActivity
from quantflux_exec.broker import BrokerError, OrderRefused
from quantflux_exec.models import EXCHANGE_TIME
from quantflux_exec.options import our_key, without_covered, worst_payout

CALL, FAR = contract(100), contract(110)
PUT, LOW = contract(100, "put"), contract(90, "put")
SOLD = {"C100": "ACME260417C00100000", "C110": "ACME260417C00110000"}


@pytest.fixture(autouse=True)
def chain(paper) -> None:
    paper.fake.list_option(CALL, "4.95", "5.05", "0.5")
    paper.fake.list_option(FAR, "1.98", "2.02", "0.25")
    paper.fake.list_option(PUT, "3.95", "4.05", "-0.5")
    paper.fake.list_option(LOW, "0.98", "1.02", "-0.2")


def go(paper: Paper, asked):
    placed = place(paper.gateway, paper.regime, asked)
    assert placed.placed, placed
    paper.clock.now += timedelta(minutes=11)  # the wait after any exit
    return placed


def held(paper: Paper) -> dict[str, Decimal]:
    return {p.key: p.quantity for p in paper.gateway.portfolio().positions}


def one(side, option, price, **fields):
    return order(leg(side, option=option), quantity=1, limit_price=price, **fields)


def pair(first, second, price, purpose="entry", quantity=2):
    return order(
        leg("buy", option=first),
        leg("sell", option=second),
        quantity=quantity,
        limit_price=price,
        purpose=purpose,
    )


def all_at_market(*legs, quantity=2):
    return order(*legs, quantity=quantity, purpose="flatten", order_type="market")


# Opening and closing ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("asked", "level", "loss"),
    [
        (one("buy", CALL, 5), 2, "max loss: 500"),
        (one("buy", PUT, 4), 2, "max loss: 400"),
        (one("sell", LOW, 1), 1, "max loss: 8900"),
        (pair(CALL, FAR, 3), 3, "max loss: 600"),
        (pair(LOW, PUT, -3), 3, "max loss: 1400"),
    ],
)
def test_each_kind_goes_out_and_says_the_most_it_can_lose(
    paper, asked, level, loss, mode: str
) -> None:
    async def journey(session, questions) -> None:
        made = await session.call_tool("propose_order", arguments(asked, paper.regime))
        placed = await session.call_tool(
            "place_order", {"proposal_id": made.structured_content["result"]}
        )
        assert placed.structured_content["placed"], placed
        (question,) = questions
        assert loss in question
        assert "it expires on 2026-04-17" in question
        assert ("on ANY day" in question) is any(x.side == "sell" for x in asked.legs)

    run_mcp(paper.gateway, journey, YES, mode=mode)
    (sent,) = posts(paper)
    assert sent["time_in_force"] == "day" and "extended_hours" not in sent
    assert sent["limit_price"] == f"{asked.limit_price}"
    if len(asked.legs) > 1:
        assert sent["order_class"] == "mleg" and "symbol" not in sent
        assert [part["position_intent"] for part in sent["legs"]] == [
            "buy_to_open",
            "sell_to_open",
        ]
    else:
        assert "order_class" not in sent
        assert sent["position_intent"] == f"{asked.legs[0].side}_to_open"
    size = asked.quantity
    assert held(paper) == {
        key(part.option): size * (1 if part.side == "buy" else -1)
        for part in asked.legs
    }
    assert paper.gateway.unexplained == {}
    assert findings(paper) == set()
    paper.fake.level = level - 1
    with pytest.raises(OrderRefused, match=f"options level {level}"):
        paper.broker.submit(asked, KNOWN, TODAY)


def test_a_covered_call_is_opened_on_shares_and_closed_call_first(paper) -> None:
    paper.gateway.limits = wide_limits()
    sale = one("sell", FAR, 2)
    assert "options_defined_risk" in refusals(paper.gateway, paper.regime, sale)
    with pytest.raises(OrderRefused, match="would cover this call"):
        paper.broker.submit(sale, KNOWN, TODAY)
    go(paper, buy("100"))
    proposal = paper.gateway.propose(sale, "t", [paper.regime], "p")
    text = paper.gateway.confirmation_text(paper.gateway.check(proposal))
    assert "max loss: what your shares can lose, less the premium" in text
    assert "the day before a dividend" in text
    go(paper, sale)
    # The shares cannot go while the call stands on them.
    assert "options_defined_risk" in refusals(
        paper.gateway, paper.regime, flatten("100")
    )
    go(paper, all_at_market(leg("buy", option=FAR), quantity=1))
    go(paper, flatten("100"))
    assert held(paper) == {}
    assert findings(paper) == set()


def wide_limits(**options):
    """Room for a hundred shares."""
    return LIMITS.model_copy(
        update={
            "position_max_per_underlying_pct": Decimal(60),
            "options": LIMITS.options.model_copy(update=options),
        }
    )


@pytest.mark.parametrize("how", ["exit", "flatten"])
def test_a_spread_is_closed_whole_in_one_order(paper, how) -> None:
    go(paper, pair(CALL, FAR, 3))
    # Its bought leg cannot go alone: that would bare the sold one.
    bare = one("sell", CALL, 5, purpose="exit")
    assert "options_defined_risk" in refusals(paper.gateway, paper.regime, bare)
    if how == "exit":
        go(paper, pair(FAR, CALL, -3, "exit"))
    else:
        go(paper, all_at_market(leg("sell", option=CALL), leg("buy", option=FAR)))
    sent = posts(paper)[-1]
    assert sent["order_class"] == "mleg"
    assert {part["position_intent"] for part in sent["legs"]} == {
        "sell_to_close",
        "buy_to_close",
    }
    assert held(paper) == {}
    assert findings(paper) == set()


def test_a_part_filled_spread_keeps_its_legs_in_step(paper) -> None:
    paper.fake.fills_at_once = False
    placed = go(paper, pair(CALL, FAR, 3, quantity=3))
    assert placed.status == "open"
    paper.fake.fill_options(paper.fake.orders[0], "1")
    assert held(paper) == {key(CALL): 1, key(FAR): -1}
    # One entry at a time, and the kill switch ends the rest of it.
    with pytest.raises(OrderRefused, match="still open"):
        paper.broker.submit(one("buy", PUT, 4), KNOWN, TODAY)
    with pytest.raises(OrderRefused, match="still open"):
        paper.broker.submit(
            all_at_market(leg("sell", option=CALL), leg("buy", option=FAR), quantity=1),
            KNOWN,
            TODAY,
        )
    assert paper.gateway.kill("test") == 1
    paper.fake.fills_at_once = True
    go(
        paper,
        all_at_market(leg("sell", option=CALL), leg("buy", option=FAR), quantity=1),
    )
    assert held(paper) == {}


@pytest.mark.parametrize("sizes", [(1, 2), (3, 1)])
def test_a_close_that_does_not_fit_is_refused(paper, sizes) -> None:
    go(paper, pair(CALL, FAR, 3))
    asked = order(
        leg("sell", option=CALL, ratio=sizes[0]),
        leg("buy", option=FAR, ratio=sizes[1]),
        quantity=2,
        purpose="flatten",
        order_type="market",
    )
    assert "closes_position" in refusals(paper.gateway, paper.regime, asked)
    with pytest.raises(OrderRefused, match="does not hold that many"):
        paper.broker.submit(asked, KNOWN, TODAY)


# What is refused --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("asked", "why"),
    [
        (one("buy", CALL, 5, attached_stop=3), "stop attached to an option"),
        (
            order(
                leg("sell", option=CALL),
                purpose="exit",
                order_type="stop",
                stop_price=3,
            ),
            "stop orders on options",
        ),
        (
            order(
                leg("buy", option=CALL, ratio=2),
                leg("sell", option=FAR, ratio=2),
                limit_price=3,
            ),
            "lowest terms",
        ),
        (
            order(
                leg("buy", option=CALL),
                leg("sell", option=FAR, ratio=2),
                limit_price=1,
            ),
            "sells more than it buys",
        ),
        (
            order(leg("sell", option=CALL), leg("sell", option=PUT), limit_price=-9),
            "sells more than it buys",
        ),
        (
            order(
                leg("buy", option=contract(100, expiry=date(2026, 5, 15))),
                leg("sell", option=CALL),
                limit_price=3,
            ),
            "more than one expiry",
        ),
    ],
)
def test_what_no_broker_here_takes(paper, asked, why) -> None:
    with pytest.raises(ValueError, match=why):
        paper.gateway.propose(asked, "t", [paper.regime], "p")
    with pytest.raises(OrderRefused, match=why):
        paper.broker.submit(asked, KNOWN, TODAY)
    assert posts(paper) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"size": "150"},
        {"multiplier": "10"},
        {"underlying_symbol": "OTHER"},
        {"deliverables": [{"type": "cash", "symbol": "USD", "amount": "100"}]},
        {"deliverables": [{"type": "equity", "symbol": "ACME", "amount": "10"}]},
        {"tradable": False},
        {"status": "inactive"},
    ],
)
def test_only_a_contract_for_a_hundred_shares_is_opened(paper, changes) -> None:
    paper.fake.contract_changes = changes
    with pytest.raises(OrderRefused, match="contract"):
        paper.broker.submit(one("buy", CALL, 5), KNOWN, TODAY)
    assert posts(paper) == []


def test_a_contract_that_changes_while_held_is_named_and_can_be_flattened(
    paper,
) -> None:
    go(paper, one("buy", CALL, 5))
    paper.restart()
    next_day(paper)
    paper.fake.contract_changes = {"size": "150"}
    note = paper.gateway.portfolio_view().note
    assert "a split or a special dividend can have changed it" in note
    assert "reconciliation" in refusals(paper.gateway, paper.regime, buy())
    go(paper, all_at_market(leg("sell", option=CALL), quantity=1))
    assert held(paper) == {}


@pytest.mark.parametrize(
    ("bid", "ask"), [("4", "6"), ("0", "0.05"), ("5.1", "4.9"), ("0", "0")]
)
def test_a_wide_or_senseless_quote_is_no_entry(paper, bid, ask) -> None:
    paper.fake.list_option(CALL, bid, ask, "0.5")
    asked = one("buy", CALL, max(Decimal("0.05"), (Decimal(bid) + Decimal(ask)) / 2))
    assert "option_quotes" in refusals(paper.gateway, paper.regime, asked)


@pytest.mark.parametrize("changes", [{"latestQuote": None}, {"latestQuote": {"bp": 5}}])
def test_a_quote_that_cannot_be_read_is_no_entry(paper, changes) -> None:
    paper.fake.snapshot_changes = changes
    failed = refusals(paper.gateway, paper.regime, one("buy", CALL, 5))
    assert {"option_quotes", "data_freshness"} <= failed


def test_indicative_quotes_need_the_owner_and_are_said_everywhere(paper) -> None:
    paper.fake.real_quotes = False
    asked = one("buy", CALL, 5)
    assert "option_quotes" in refusals(paper.gateway, paper.regime, asked)
    assert set(paper.fake.feeds) == {"opra"}
    paper.gateway.limits = LIMITS.model_copy(
        update={
            "options": LIMITS.options.model_copy(update={"indicative_quotes": True})
        }
    )
    paper.broker._option_feed = "indicative"
    proposal = paper.gateway.propose(asked, "t", [paper.regime], "p")
    report = paper.gateway.check(proposal)
    assert report.passed
    text = paper.gateway.confirmation_text(report)
    assert "THE OPTION QUOTES ARE INDICATIVE" in text
    paper.gateway.portfolio()
    assert paper.gateway.execute(report, text, "elicitation").placed
    assert "INDICATIVE" in paper.gateway.portfolio_view().note
    assert "INDICATIVE" in reconcile_paper(paper.gateway)[1]
    found = evidence.gather(paper.ledger, "swing", paper.clock())
    assert any("INDICATIVE QUOTES" in text for text in found.notes)


def test_cash_promised_to_one_option_is_not_there_for_another(paper) -> None:
    go(paper, one("sell", LOW, 1))
    paper.fake.cash = Decimal(18_600)
    # 18,600 now, of which 9,000 is kept to buy the shares at 90.
    with pytest.raises(OrderRefused, match="promised already"):
        paper.broker.submit(one("sell", PUT, 4), KNOWN, TODAY)
    with pytest.raises(OrderRefused, match="own cash"):
        paper.broker.submit(buy("97"), KNOWN, TODAY)
    assert paper.broker.submit(buy("90"), KNOWN, TODAY).status == "open"


def test_no_price_of_an_option_reaches_the_model(paper) -> None:
    paper.fake.list_option(CALL, "4.93", "5.11", "0.5137")
    go(paper, one("buy", CALL, 5))

    async def journey(session, asked) -> None:
        book = await session.call_tool("get_portfolio")
        shown = book.content[0].text
        assert not any(value in shown for value in ("4.93", "5.11", "5.02", "0.5137"))

    run_mcp(paper.gateway, journey)


# What options do by themselves --------------------------------------------------------


def test_an_option_that_expires_is_gone_at_nothing(paper) -> None:
    go(paper, one("buy", CALL, 5))
    paper.fake.option_event("OPEXP", SOLD["C100"], "1")
    assert held(paper) == {}
    assert paper.gateway.unexplained == {}
    assert [sale.underlying for sale in paper.broker.loss_sales(TODAY)] == ["ACME"]
    last = list(paper.ledger.events("fill"))[-1]["payload"]
    assert (last["event"], last["price"]) == ("expiry", "0")
    assert findings(paper) == set()


def test_until_alpaca_says_what_became_of_it_entries_wait(paper) -> None:
    """On paper the entry shows the day after, and the position is gone at once."""
    go(paper, buy())
    go(paper, one("buy", CALL, 5))
    paper.fake.option_event("OPEXP", SOLD["C100"], "1", late=True)
    assert "reconciliation" in refusals(paper.gateway, paper.regime, buy())
    go(paper, flatten())  # the rest can still be closed
    paper.fake.post_held_back()
    assert held(paper) == {}
    assert paper.gateway.unexplained == {}


def covered_call(paper: Paper) -> None:
    paper.gateway.limits = wide_limits()
    go(paper, buy("100"))
    go(paper, one("sell", FAR, 2))


@pytest.mark.parametrize("late", [False, True])
def test_a_covered_call_assigned_early_takes_the_shares_at_the_strike(
    paper, late
) -> None:
    covered_call(paper)
    before = paper.fake.cash
    paper.fake.option_event("OPASN", SOLD["C110"], "1", late=late)
    assert paper.fake.cash - before == 11_000
    if late:
        assert held(paper) == {}
        assert paper.gateway.unexplained.keys() == {"ACME", key(FAR)}
        paper.fake.post_held_back()
    assert held(paper) == {}
    assert paper.gateway.unexplained == {}
    fills = [event["payload"] for event in paper.ledger.events("fill")]
    assert [(f["instrument"], f["price"]) for f in fills if f["event"]] == [
        (key(FAR), "0"),
        ("ACME", "110"),
    ]
    assert paper.broker.loss_sales(TODAY) == ()
    assert paper.broker.day_trades_5d(TODAY) == 0
    assert findings(paper) == set()


def test_a_sold_put_that_is_assigned_brings_the_shares_at_its_strike(paper) -> None:
    go(paper, one("sell", LOW, 1))
    paper.fake.option_event("OPASN", "ACME260417P00090000", "1")
    (position,) = paper.gateway.portfolio().positions
    assert (position.key, position.quantity) == ("ACME", 100)
    (lot,) = paper.broker._walk().lots["ACME"]
    assert lot.price == 89  # the strike, less what the put brought in


def test_a_spread_assigned_early_leaves_a_short_that_is_said_loudest(paper) -> None:
    go(paper, pair(CALL, FAR, 3, quantity=1))
    paper.fake.option_event("OPASN", SOLD["C110"], "1")
    assert held(paper) == {"ACME": -100, key(CALL): 1}
    assert paper.gateway.unexplained == {}
    note = paper.gateway.portfolio_view().note
    assert "YOU ARE SHORT 100 ACME beside a bought call" in note
    assert "buy the shares back first, then sell the call" in note
    assert "YOU ARE SHORT 100 ACME" in reconcile_paper(paper.gateway)[1]
    go(paper, all_at_market(leg("buy"), quantity=100))
    go(paper, all_at_market(leg("sell", option=CALL), quantity=1))
    assert held(paper) == {}


def test_a_spread_that_ends_in_the_money_comes_out_even(paper) -> None:
    """The bought call brings shares at 100, and the sold one takes them at 110."""
    go(paper, pair(CALL, FAR, 3, quantity=1))
    before = paper.fake.cash
    paper.fake.option_event("OPASN", SOLD["C110"], "1")
    paper.fake.option_event("OPEXC", SOLD["C100"], "1")
    assert paper.fake.cash - before == 1000
    assert held(paper) == {}
    assert paper.gateway.unexplained == {}
    assert findings(paper) == set()


@pytest.mark.parametrize(
    "changes",
    [
        {"net_amount": "0"},
        {"net_amount": "-9000"},
        {"qty": "-50"},
        {"status": "correct"},
        {"date": None},
    ],
)
def test_shares_from_an_option_that_do_not_fit_are_only_named(paper, changes) -> None:
    covered_call(paper)
    paper.fake.option_event("OPASN", SOLD["C110"], "1")
    paper.fake.actions[-1] |= changes
    paper.gateway.portfolio()
    assert "ACME" in paper.gateway.unexplained


def test_an_option_near_its_last_day_is_named(paper) -> None:
    soon = contract(100, expiry=TODAY + timedelta(days=8))
    symbol = paper.fake.list_option(soon, "4.95", "5.05", "0.5")
    go(paper, one("buy", soon, 5))
    assert "EXPIRES SOON" not in paper.gateway.portfolio_view().note
    paper.clock.now += timedelta(days=7)
    assert "EXPIRES SOON: ACME:2026-03-12:C:100" in paper.gateway.portfolio_view().note
    paper.clock.now += timedelta(days=2)
    assert "EXPIRED: ACME:2026-03-12:C:100" in paper.gateway.portfolio_view().note
    assert paper.fake._held(symbol) == 1


def test_no_option_is_opened_on_its_last_day(paper) -> None:
    today = contract(100, expiry=TODAY)
    paper.fake.list_option(today, "4.95", "5.05", "0.5")
    strategy = paper.gateway.strategies["swing"]
    daring = strategy.model_copy(update={"allow_short_expiry": True})
    paper.gateway.strategies = {"swing": daring}
    asked = one("buy", today, 5)
    assert "options_defined_risk" in refusals(paper.gateway, paper.regime, asked)


def test_the_scorecard_asks_no_order_of_an_expiry_and_its_cash_adds_up(paper) -> None:
    paper.gateway.portfolio()
    go(paper, one("buy", CALL, 5))
    paper.fake.option_event("OPEXP", SOLD["C100"], "1")
    reconcile_paper(paper.gateway)
    found = evidence.gather(paper.ledger, "swing", paper.clock())
    assert not [t for t in found.failures if "expiry" in t or "cash" in t], found


def test_an_option_can_be_reviewed(paper) -> None:
    go(paper, one("buy", CALL, 5))
    paper.fake.moved[SOLD["C100"]] = Decimal(1)
    paper.gateway.portfolio()
    assert key(CALL) in paper.gateway.unexplained
    review = paper.broker.review(key(CALL), Decimal(2))
    assert (review.removed, review.added) == (1, 2)


# What a review proved ----------------------------------------------------------------


def rest(paper: Paper, asked):
    """An order that waits for its price."""
    paper.fake.fills_at_once = False
    go(paper, asked)
    paper.fake.fills_at_once = True
    return paper.fake.orders[-1]


@pytest.mark.parametrize("sale", [flatten("100"), sell("100")])
def test_a_call_that_waits_to_be_sold_holds_its_shares(paper, sale) -> None:
    paper.gateway.limits = wide_limits()
    go(paper, buy("100"))
    waiting = rest(paper, one("sell", FAR, 2))
    assert "options_defined_risk" in refusals(paper.gateway, paper.regime, sale)
    with pytest.raises(OrderRefused, match="sells calls on this stock"):
        paper.broker.submit(sale, KNOWN, TODAY)
    assert paper.gateway.cancel(waiting["id"])
    go(paper, flatten("100"))


def test_two_exits_that_rest_do_not_bare_a_call_together(paper) -> None:
    go(paper, pair(CALL, FAR, 3, quantity=1))
    go(paper, one("buy", CALL, 5))
    leave = one("sell", CALL, 5, purpose="exit")
    rest(paper, leave)
    assert "options_defined_risk" in refusals(paper.gateway, paper.regime, leave)


def test_the_call_that_caps_a_short_goes_last(paper) -> None:
    go(paper, pair(CALL, FAR, 3, quantity=1))
    paper.fake.option_event("OPASN", SOLD["C110"], "1")
    for asked in (
        one("sell", CALL, 5, purpose="exit"),
        all_at_market(leg("sell", option=CALL), quantity=1),
    ):
        assert "options_defined_risk" in refusals(paper.gateway, paper.regime, asked)
    go(paper, all_at_market(leg("buy"), quantity=100))
    go(paper, one("sell", CALL, 5, purpose="exit"))
    assert held(paper) == {}


def test_a_naked_call_is_shouted_and_stops_every_entry(paper) -> None:
    go(paper, pair(CALL, FAR, 3, quantity=1))
    by_hand = {"asset_class": "us_option", "symbol": SOLD["C100"]}
    paper.fake.fill(paper.fake.add(side="sell", qty="1", **by_hand))
    assert held(paper) == {key(FAR): -1}
    note = paper.gateway.portfolio_view().note
    assert "NAKED CALLS: 1 on ACME" in note and "NO LIMIT" in note
    assert "options_defined_risk" in refusals(paper.gateway, paper.regime, buy())
    with pytest.raises(OrderRefused, match="without cover"):
        paper.broker.submit(buy(), KNOWN, TODAY)
    go(paper, all_at_market(leg("buy", option=FAR), quantity=1))


@pytest.mark.parametrize("fault", ["500", "shape", "404", "price"])
def test_an_option_that_cannot_be_read_holds_up_nothing_else(paper, fault) -> None:
    go(paper, buy())
    go(paper, one("buy", CALL, 5))
    paper.restart()
    if fault == "price":
        real = paper.fake._positions

        def unpriced():
            empty = {"current_price": None}
            return [i | (empty if ":" in key_of(i) else {}) for i in real()]

        paper.fake._positions = unpriced
    elif fault == "shape":
        paper.fake.contract_changes = {"multiplier": None}
    else:
        paper.fake.fail("GET", "/v2/options/contracts", int(fault), times=99)
    paper.gateway.portfolio()
    assert paper.gateway.unexplained.keys() == {key(CALL)}
    go(paper, flatten())
    go(paper, all_at_market(leg("sell", option=CALL), quantity=1))
    assert held(paper) == {}


def key_of(item: dict) -> str:
    return our_key(item["symbol"])


def test_a_contract_under_a_changed_root_can_be_flattened(paper) -> None:
    go(paper, one("buy", CALL, 5))
    changed = paper.fake.list_option(CALL, "4.95", "5.05", "0.5", name="ACME1")
    paper.fake.moved |= {SOLD["C100"]: Decimal(-1), changed: Decimal(1)}
    paper.fake.contract_changes = {"underlying_symbol": "ACME", "size": "50"}
    assert "ACME1:2026-04-17:C:100" in held(paper)
    asked = all_at_market(leg("sell", option=CALL), quantity=1)
    changed_order = asked.model_copy(update={"underlying": "ACME1"})
    go(paper, changed_order)
    assert posts(paper)[-1]["symbol"] == changed
    entry = one("buy", CALL, 5).model_copy(update={"underlying": "ACME1"})
    assert "this kind of symbol" in paper.broker.refusal(entry)


def test_an_option_closes_when_its_stock_does_not_trade(paper) -> None:
    go(paper, one("buy", CALL, 5))
    paper.fake.asset_changes = {"tradable": False}
    go(paper, all_at_market(leg("sell", option=CALL), quantity=1))
    with pytest.raises(OrderRefused, match="does not trade this stock"):
        paper.broker.submit(one("buy", CALL, 5), KNOWN, TODAY)


def test_an_order_with_shares_in_it_does_not_hide_the_account(paper) -> None:
    go(paper, buy())
    whole = {"order_class": "mleg", "status": "canceled"}
    top = paper.fake.add(asset_class="", symbol="", side="", qty="1", **whole)
    paper.fake.add(symbol="ACME", qty="100", type="", parent=top["id"], **whole)
    paper.fake.add(
        asset_class="us_option",
        symbol=SOLD["C100"],
        side="sell",
        qty="1",
        type="",
        parent=top["id"],
        **whole,
    )
    go(paper, flatten())


def test_an_option_exercised_by_day_lets_its_shares_be_sold_that_day(paper) -> None:
    paper.gateway.limits = wide_limits()
    go(paper, one("buy", CALL, 5))
    paper.fake.option_event("OPEXC", SOLD["C100"], "1", late=True)
    go(paper, flatten("100"))
    next_day(paper)
    paper.fake.post_held_back()
    assert held(paper) == {}
    assert paper.gateway.unexplained == {}


def test_a_put_sold_in_the_last_minutes_can_be_assigned_that_evening(paper) -> None:
    waiting = rest(paper, one("sell", LOW, 1))
    paper.clock.now = datetime(2026, 3, 4, 21, 5, tzinfo=UTC)  # 16:05 in New York
    paper.fake.fill_options(waiting)
    paper.fake.option_event("OPASN", "ACME260417P00090000", "1")
    assert held(paper) == {"ACME": 100}
    assert paper.gateway.unexplained == {}


@pytest.mark.parametrize("turned", [False, True])
def test_a_pair_cut_by_the_end_of_a_page_is_read_whole(
    paper, monkeypatch, turned
) -> None:
    """Which of two entries with one ID comes first is not documented."""
    covered_call(paper)
    paper.fake.option_event("OPASN", SOLD["C110"], "1")
    monkeypatch.setattr(alpaca, "FILL_PAGE", len(paper.fake.fills) + 1)

    def after_the_id(params):
        every = sorted(paper.fake.fills + paper.fake.actions, key=lambda i: i["id"])
        since = params.get("page_token") or ""
        if since and turned:
            every.sort(key=lambda i: (i["id"], i["activity_type"] != "OPTRD"))
        return [i for i in every if i["id"] > since][: int(params["page_size"])]

    paper.fake._activity = after_the_id
    assert held(paper) == {}
    assert paper.gateway.unexplained == {}


def test_a_leg_is_recorded_under_the_order_it_is_part_of(paper) -> None:
    placed = go(paper, pair(CALL, FAR, 3, quantity=1))
    recorded = [e["payload"]["broker_order_id"] for e in paper.ledger.events("fill")]
    assert set(recorded) == {placed.broker_order_id}
    paper.restart()
    real = paper.fake._order_call
    paper.fake._order_call = lambda request: (
        httpx.Response(200, json=[]) if request.method == "GET" else real(request)
    )
    # Under which ID the ledger should keep them is not known yet.
    assert paper.broker.executions() == ()
    paper.gateway.portfolio()
    assert paper.gateway.unexplained.keys() == {key(CALL), key(FAR)}


def test_two_puts_on_one_evening_keep_their_shares_apart(paper) -> None:
    """Under one ID, as in Alpaca's examples of a pair."""
    paper.gateway.limits = wide_limits()
    go(paper, one("sell", LOW, 1))
    paper.clock.now += timedelta(minutes=11)
    go(paper, one("sell", PUT, 4))
    paper.fake.option_event("OPASN", "ACME260417P00090000", "1")
    paper.fake.option_event("OPASN", "ACME260417P00100000", "1")
    for item in paper.fake.actions:
        item["id"] = paper.fake.actions[0]["id"]
    assert held(paper) == {"ACME": 200}
    assert paper.gateway.unexplained == {}
    prices = [lot.price for lot in paper.broker._walk().lots["ACME"]]
    assert sorted(prices) == [89, 96]
    ids = [event["payload"]["fill_id"] for event in paper.ledger.events("fill")]
    assert len(ids) == len(set(ids)) == 6


def test_a_difference_is_waited_for_once(paper) -> None:
    go(paper, one("buy", CALL, 5))
    paper.fake.option_event("OPEXP", SOLD["C100"], "1", late=True)
    paper.gateway.portfolio()
    paper.waits.clear()
    paper.gateway.portfolio()
    assert paper.waits == []


def test_the_kill_switch_holds_back_an_option_too(paper) -> None:
    paper.broker.heed(lambda: True)
    with pytest.raises(OrderRefused, match="kill switch"):
        paper.broker.submit(one("buy", CALL, 5), KNOWN, TODAY)
    assert posts(paper) == []


def test_an_answer_about_other_options_is_not_taken_for_ours(paper) -> None:
    real = paper.fake.nested
    paper.fake.nested = lambda item: (
        real(item) | {"legs": (real(item)["legs"] or [])[:1] or None}
    )
    with pytest.raises(BrokerError, match="not the one sent"):
        paper.broker.submit(pair(CALL, FAR, 3), KNOWN, TODAY)


def test_an_open_order_reserves_its_options(paper) -> None:
    go(paper, one("buy", CALL, 5))
    rest(paper, one("sell", CALL, 5, purpose="exit"))
    asked = all_at_market(leg("sell", option=CALL), quantity=1)
    with pytest.raises(OrderRefused, match="reserve these options"):
        paper.broker.submit(asked, KNOWN, TODAY)


def test_no_entry_against_an_option_that_is_held(paper) -> None:
    go(paper, one("buy", PUT, 4))
    with pytest.raises(OrderRefused, match="other side of one of these"):
        paper.broker.submit(one("sell", PUT, 4), KNOWN, TODAY)


def test_the_answer_to_an_order_says_which_legs_are_its_own(paper) -> None:
    placed = paper.broker.submit(pair(CALL, FAR, 3, quantity=1), KNOWN, TODAY)
    paper.broker._raw_orders = list  # the list is behind
    fills = paper.broker.executions()
    assert [fill.broker_order_id for fill in fills] == [placed.broker_order_id] * 2


def test_an_order_that_was_replaced_is_no_unknown_one(paper) -> None:
    terms = {"asset_class": "us_option", "symbol": SOLD["C100"], "side": "buy"}
    first = paper.fake.add(**terms, qty="3")
    paper.fake.fill(first, "1")
    second = paper.fake.add(**terms, qty="2", replaces=first["id"])
    first["status"] = "replaced"
    paper.fake.fill(second, "1")
    assert held(paper) == {key(CALL): 2}
    assert paper.gateway.unexplained == {}


def test_a_bought_call_that_waits_to_be_sold_holds_no_shares(paper) -> None:
    paper.gateway.limits = wide_limits()
    go(paper, buy("100"))
    go(paper, one("buy", CALL, 5))
    rest(paper, one("sell", CALL, 5, purpose="exit"))
    assert refusals(paper.gateway, paper.regime, flatten("100")) == set()
    paper.broker.submit(flatten("100"), KNOWN, TODAY)
    assert held(paper) == {key(CALL): 1}


def test_an_exercise_between_two_trades_of_one_day_is_followed(paper) -> None:
    """One call of two is exercised, and the shares and the other call are sold."""
    paper.gateway.limits = wide_limits()
    go(paper, order(leg("buy", option=CALL), quantity=2, limit_price=5))
    paper.fake.option_event("OPEXC", SOLD["C100"], "1", late=True)
    go(paper, flatten("100"))
    go(paper, all_at_market(leg("sell", option=CALL), quantity=1))
    next_day(paper)
    paper.fake.post_held_back()
    assert held(paper) == {}
    assert paper.gateway.unexplained == {}


def test_an_exercise_posted_the_same_day_is_not_dated_in_the_future(paper) -> None:
    paper.gateway.limits = wide_limits()
    go(paper, one("buy", CALL, 5))
    paper.fake.option_event("OPEXC", SOLD["C100"], "1")
    assert held(paper) == {"ACME": 100}
    go(paper, flatten("100"))
    assert held(paper) == {}
    assert paper.gateway.unexplained == {}
    fills = paper.broker.executions()
    assert all(fill.filled_at <= paper.clock.now for fill in fills)
    assert [fill.event for fill in fills if fill.event] == ["exercise"] * 2
    assert "cooldown" not in refusals(paper.gateway, paper.regime, buy())


def test_an_hour_that_explains_no_more_is_not_taken(paper) -> None:
    """An event keeps its time when moving it would close no gap."""
    covered_call(paper)
    go(paper, buy("10"))
    before = [fill.filled_at for fill in paper.broker.executions()]
    paper.fake.option_event("OPASN", SOLD["C110"], "1")
    paper.fake.post("JNLS", "", ("ACME", "5"), date=None)
    paper.gateway.portfolio()
    assert "ACME" in paper.gateway.unexplained
    events = [fill for fill in paper.broker.executions() if fill.event]
    assert len(events) == 2
    assert all(event.filled_at > max(before) for event in events)


def test_two_entries_that_read_alike_are_both_counted(paper) -> None:
    paper.gateway.limits = LIMITS.model_copy(
        update={"position_max_per_underlying_pct": Decimal(90)}
    )
    go(paper, buy("200"))
    go(paper, order(leg("sell", option=FAR), quantity=2, limit_price=2))
    for _ in range(2):
        paper.fake.option_event("OPASN", SOLD["C110"], "1")
    for item in paper.fake.actions:
        item["id"] = paper.fake.actions[0]["id"]
    assert held(paper) == {}
    assert paper.gateway.unexplained == {}


def test_shares_belong_to_the_option_of_their_own_day() -> None:
    def entry(kind, day, symbol, qty, amount):
        return OtherActivity(
            id=f"2026030{day}000000000::{kind}",
            activity_type=kind,
            status="executed",
            symbol=symbol,
            qty=qty,
            net_amount=amount,
            date=f"2026-03-0{day}",
        )

    used = entry("OPEXC", 4, SOLD["C100"], "-1", "0")
    shares = entry("OPTRD", 5, "ACME", "100", "-10000")
    events, unread = option_events([used, shares])
    assert [event.instrument for event in events] == [key(CALL)]
    assert [entry.symbol for entry in unread] == ["ACME", "ACME"]


def test_another_difference_is_waited_for_again(paper) -> None:
    go(paper, one("buy", CALL, 5))
    go(paper, one("buy", PUT, 4))
    paper.fake.option_event("OPEXP", SOLD["C100"], "1", late=True)
    paper.gateway.portfolio()
    paper.waits.clear()
    paper.fake.option_event("OPEXP", "ACME260417P00100000", "1", late=True)
    paper.gateway.portfolio()
    assert paper.waits


def test_cash_a_nearer_sold_call_can_cost_is_kept(paper) -> None:
    """The bought call that caps it is struck higher and ends later."""
    late = contract(150, expiry=date(2026, 5, 15))
    paper.fake.list_option(late, "0.99", "1.01", "0.1")
    paper.gateway.limits = LIMITS.model_copy(
        update={"position_max_per_underlying_pct": Decimal(90)}
    )
    go(paper, one("buy", late, 1))
    go(paper, buy("100"))
    go(paper, one("sell", CALL, 5))
    go(paper, flatten("100"))
    broker = paper.broker
    own = broker._own_cash(broker._account(), broker._holdings()[0])
    assert own == paper.fake.cash - 5000

    # The shares cover the one that nothing caps, not the dearest.
    last = contract(120, expiry=date(2026, 6, 19))
    book = {CALL: Decimal(-1), late: Decimal(1), last: Decimal(-1)}
    left = without_covered(book, Decimal(100))
    assert left == book | {last: 0} and worst_payout(left) == 5000


def test_a_part_filled_sale_of_bought_calls_holds_no_shares(paper) -> None:
    paper.gateway.limits = wide_limits()
    go(paper, buy("100"))
    go(paper, order(leg("buy", option=CALL), quantity=2, limit_price=5))
    sale = order(leg("sell", option=CALL), quantity=2, limit_price=5, purpose="exit")
    paper.fake.fill_options(rest(paper, sale), "1")
    assert held(paper) == {"ACME": 100, key(CALL): 1}
    paper.broker.submit(flatten("100"), KNOWN, TODAY)
    assert held(paper) == {key(CALL): 1}


def test_an_unknown_order_that_closed_an_option_is_named(paper) -> None:
    go(paper, one("buy", CALL, 5))
    sale = paper.fake.add(
        asset_class="us_option", symbol=SOLD["C100"], side="sell", qty="1"
    )
    paper.fake.fill(sale)
    paper.fake.orders.remove(sale)
    assert held(paper) == {}
    assert "shows no order" in paper.gateway.unexplained[key(CALL)]
    paper.waits.clear()
    paper.gateway.portfolio()
    assert paper.waits == []


def test_shares_keep_their_premium_when_their_entry_comes_first(paper) -> None:
    go(paper, one("sell", LOW, 1))
    paper.fake.option_event("OPASN", "ACME260417P00090000", "1")
    option, shares = paper.fake.actions
    shares["id"] = option["id"].replace("000::", "001::")
    option["id"] = option["id"].replace("000::", "002::")
    assert held(paper) == {"ACME": 100}
    assert [lot.price for lot in paper.broker._walk().lots["ACME"]] == [89]


def test_what_is_posted_after_the_close_counts_from_the_close(paper) -> None:
    """A review of that evening then stands on it, and nothing is added twice."""
    go(paper, one("sell", LOW, 1))
    paper.clock.now = datetime(2026, 3, 5, 1, tzinfo=UTC)  # 8 PM in New York
    paper.fake.option_event("OPASN", "ACME260417P00090000", "1")
    events = [fill for fill in paper.broker.executions() if fill.event]
    assert {fill.filled_at.astimezone(EXCHANGE_TIME).hour for fill in events} == {16}
