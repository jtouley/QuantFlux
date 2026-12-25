"""Leveraged funds: read from the listing name, and counted at their real size."""

from datetime import timedelta
from decimal import Decimal

import pytest
from alpaca_fake import Paper
from exec_fixtures import (
    LIMITS,
    build_world,
    context,
    leg,
    order,
    position,
    refusals,
)

from quantflux_exec import gate
from quantflux_exec.leverage import stated_multiple
from quantflux_exec.models import Borrow

EXIT = order(leg("sell"), purpose="exit")


@pytest.mark.parametrize(
    ("name", "times"),
    [
        ("Synthetic Daily Semiconductor Bull 3X ETF", 3),
        ("Synthetic 2x Long ACME Daily ETF", 2),
        ("Synthetic 1.25x Long ACME Daily ETF", "1.25"),
        ("-1x Short VIX Futures ETF", 1),
        ("Synthetic Daily ACME Bear -2X ETF", 2),
        ("MicroSectors U.S. Big Oil -3 Inverse Leveraged ETNs due 2045", 3),
        ("MicroSectors U.S. Big Banks 3 Leveraged ETNs due 2045", 3),
        ("ETF whose name says 2X and 3X", 3),
        ("ProShares UltraPro QQQ", 3),
        ("UltraPro Short Dow30", 3),  # listed without its issuer
        ("ProShares Ultra QQQ", 2),
        ("ProShares UltraShort 20+ Year Treasury", 2),
        ("ProShares Short S&P500", 1),
        ("DB Gold Double Short ETN", 2),
        ("Roundhill ACME WeeklyPay ETF", "1.2"),
        ("ETRACS 1.5X Leveraged Preferred Stock Common Stock ETN", "1.5"),
        ("Synthetic Company Inc. Common Stock", 1),
        ("10x Synthetic Genomics, Inc. - Common Stock", 1),
        ("Build-A-Bear Synthetic, Inc. Common Stock", 1),
        ("Synthetic Ultra-Short Income ETF", 1),
        ("Synthetic S&P 500 ETF", 1),
        ("Synthetic Boosted Income ETF", None),
        ("Synthetic MSOS Daily Leveraged ETF", None),
        ("Leverage Shares Synthetic Group ETF", None),
        ("", None),
        ("  ", None),
        (None, None),
    ],
)
def test_the_name_says_how_leveraged_a_fund_is(name, times) -> None:
    assert stated_multiple(name) == (None if times is None else Decimal(times))


def times(number, **more) -> dict:
    return {"leverage": {"ACME": Decimal(number), "OTHER": Decimal(1)} | more}


def test_a_leveraged_fund_uses_up_a_limit_that_much_faster() -> None:
    check = gate.check_position_size
    assert check(order(quantity=30), context()).status == "pass"
    assert check(order(quantity=33), context(**times(3))).status == "warn"
    over = check(order(quantity=34), context(**times(3)))
    assert over.status == "fail" and "10.20% of equity" in over.detail
    assert "counted 3 times" in over.detail
    held = context(position(20), **times(3))
    assert check(order(quantity=20), held).status == "fail"

    margin = gate.check_margin
    assert margin(order(), context(position(400), **times(1))).status == "pass"
    assert margin(order(), context(position(400), **times(3))).status == "warn"
    assert margin(order(), context(position(500), **times(3))).status == "fail"
    another = position(500, underlying="OTHER")
    three = context(another, leverage={"ACME": Decimal(1), "OTHER": Decimal(3)})
    assert margin(order(), three).status == "fail"


def test_its_maintenance_grows_with_it_up_to_the_whole_price() -> None:
    def cushion(number) -> str:
        found = gate.check_margin(order(quantity=300), context(**times(number)))
        return found.detail.rsplit(" ", 1)[-1]

    # $30,000 of stock at 30%, 60%, and 120% held to 100%, against $100,000.
    assert [cushion(n) for n in (1, 2, 4)] == ["1011%", "456%", "233%"]


def test_a_short_of_one_counts_the_same() -> None:
    check = gate.check_shorts
    borrow = {"ACME": Borrow(shortable=True, easy_to_borrow=True)}
    short = order(leg("sell"), quantity=20, limit_price=100, attached_stop=105)
    assert check(short, context(borrow=borrow)).status == "pass"
    assert check(short, context(borrow=borrow, **times(3))).status == "fail"
    held = position(-90, underlying="OTHER")
    once = context(held, borrow=borrow)
    assert check(short, once).status == "pass"
    thrice = {"leverage": {"ACME": Decimal(1), "OTHER": Decimal(3)}}
    assert check(short, context(held, borrow=borrow, **thrice)).status == "fail"
    for unknown in ({"ACME": Decimal(1)}, {"OTHER": Decimal(1)}):
        ctx = context(held, borrow=borrow, leverage=unknown)
        assert check(short, ctx).status == "fail"


def test_an_entry_waits_until_every_leverage_is_known() -> None:
    check = gate.check_leverage
    assert check(order(), context()).status == "pass"
    warned = check(order(), context(**times(3)))
    assert warned.status == "warn" and "moves 3 times what it follows" in warned.detail

    unknown = check(order(), context(leverage={}))
    assert unknown.status == "fail" and "How leveraged ACME is" in unknown.detail
    held = context(position(5, underlying="OTHER"), leverage={"ACME": Decimal(1)})
    assert "OTHER" in check(order(), held).detail
    assert check(order(), held).status == "fail"
    for other in (gate.check_position_size, gate.check_margin):
        assert other(order(), context(leverage={})).status == "fail"
    assert gate.check_margin(order(), held).status == "fail"


def test_a_position_closes_whatever_is_not_known() -> None:
    ctx = context(position(10), leverage={})
    for check in (gate.check_leverage, gate.check_margin, gate.check_position_size):
        assert check(EXIT, ctx).status == "pass"


def test_the_owners_word_wins_over_the_name() -> None:
    told = LIMITS.model_copy(update={"leverage": {"ACME": Decimal(2)}})
    assert gate.leverage_of("ACME", context(limits=told, leverage={})) == 2
    assert gate.leverage_of("ACME", context(limits=told, **times(3))) == 2
    with pytest.raises(ValueError, match="greater than or equal to 1"):
        type(LIMITS).model_validate(LIMITS.model_dump() | {"leverage": {"ACME": "0.5"}})


def test_the_gateway_asks_the_broker_for_an_entry(tmp_path) -> None:
    gateway, broker, _, regime, _ = build_world(tmp_path)
    broker.multiples["ACME"] = Decimal(3)
    assert refusals(gateway, regime, order(quantity=40)) == {"position_size"}
    broker.leverage = lambda symbol: None
    assert "leverage" in refusals(gateway, regime, order(quantity=1))


def test_a_crypto_position_is_never_looked_up(tmp_path) -> None:
    gateway, broker, _, _, _ = build_world(tmp_path)
    broker.leverage = {"ACME": Decimal(2)}.__getitem__  # any other name is an error
    coin = position(1, underlying="BTC/USD", asset_class="crypto", price="500")
    book = context(coin).portfolio
    found = gateway._leverage(order(), book)
    assert found == {"ACME": Decimal(2), "BTC/USD": Decimal(1)}
    assert gateway._leverage(EXIT, book) == {}


def test_alpacas_name_is_asked_for_once_a_day(tmp_path, monkeypatch) -> None:
    paper = Paper(tmp_path, monkeypatch)
    account = paper.broker
    paper.fake.asset_changes = {"name": "Synthetic 2X Long ACME Daily ETF"}

    def looked_up() -> int:
        return sum("/v2/assets/" in str(r.url) for r in paper.fake.requests)

    before = looked_up()
    assert [account.leverage("ACME") for _ in range(3)] == [2, 2, 2]
    assert looked_up() == before + 1
    paper.clock.now += timedelta(days=1)
    assert account.leverage("ACME") == 2 and looked_up() == before + 2
    assert account.leverage("NOSUCH") is None
    assert account.leverage("BTC/USD") is None
