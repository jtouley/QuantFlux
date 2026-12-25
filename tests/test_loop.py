"""The daily loop: an evening is run once, in time, and gives the backtest's trades."""

import itertools
import re
import shutil
import types
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from daybook_fixtures import flat, session
from loop_fixtures import (
    DAYS,
    NAMES,
    OPEN_LIMITS,
    START,
    Bar,
    House,
    Market,
    market,
    ranked,
    shorts,
    threshold,
    trades,
    write_market,
)

from quantflux_exec.daybook import DayBook
from quantflux_exec.daybroker import book_of, fingerprint
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import load_strategies
from quantflux_exec.server import Gateway, Placement
from quantflux_research import compete, daybars, dayrun, loop, loop_cli
from quantflux_research.backtest import Research, load_bars, rebalance_days
from quantflux_research.decide import Plan, Ranked, load_rule

CORRECTED = "20260925T000000Z-" + "0" * 12
KINDS = {
    "threshold": threshold(),
    "ranked": ranked(),
    "hold": {"kind": "hold", "symbols": ["ACME", "BOLT"]},
    "short": shorts(),
    "every-third": ranked(rebalance=3),
}


@pytest.fixture
def house(tmp_path, monkeypatch):
    def make(prices=None, **rules) -> House:
        return House(tmp_path / "lake", monkeypatch, prices or market(), **rules)

    return make


def replay(house: House, name: str, days):
    """The same days through the backtest, on the whole build at once."""
    write_market(house.lake, house.prices, **house.breaks)
    rule = load_rule(house.folder.strategies / f"{name}.yaml").rule
    prices = daybars.DayPrices(house.lake, NAMES, days[0], days[-1], Decimal(5))
    over = {item.session: item for item in prices.over(days[0], days[-1])}
    room = OPEN_LIMITS.order.max_limit_distance_pct
    return dayrun.backtest(
        rule,
        load_bars(house.lake, set(NAMES)),
        over,
        Decimal(100000),
        dayrun.Terms(name, "loop-paper", room),
    )


@pytest.mark.parametrize("kind", KINDS)
def test_the_loop_makes_the_trades_of_the_backtest(house, kind) -> None:
    """Every evening from a build that ends that evening: no later price can help."""
    home, days = house(**{kind: KINDS[kind]}), DAYS[START:]
    for day in days:
        (found,) = home.evening(day)
        assert found.state in ("traded", "idle"), (day, found, home.why())
        assert found.refused == found.skipped == 0, (day, found)
    looped, tested = book_of(home.ledger(kind)), replay(home, kind, days)
    assert trades(looped) == trades(tested)
    assert looped.marks == tested.marks
    assert len(trades(looped)) >= (2 if kind == "hold" else 10)


def same_as_the_backtest(home: House, days):
    """Run the evenings, with nothing refused, and compare. The loop's book."""
    for day in days:
        (found,) = home.evening(day)
        assert found.state in ("traded", "idle") and not found.refused, home.why()
    looped, tested = book_of(home.ledger("swing")), replay(home, "swing", days)
    assert trades(looped) == trades(tested)
    assert looped.marks == tested.marks
    return looped


def eventful() -> Market:
    """A split of each kind, a dividend, and a stock that stops trading."""
    prices, days = market(seed=11), DAYS
    for name, on, ratio in (("ACME", 45, 4.0), ("BOLT", 52, 0.1), ("CORK", 48, 1.5)):
        for day in days[on:]:
            bar = prices[name][day]
            new = [round(value / ratio, 2) for value in bar[:4]]
            prices[name][day] = Bar(*new, split=ratio if day == days[on] else 1.0)
    bar = prices["CORK"][days[55]]
    prices["CORK"][days[55]] = bar._replace(dividend=1.25)
    for day in days[60:]:
        del prices["DUNE"][day]
    return prices


@pytest.mark.parametrize("kind", ["threshold", "all"])
def test_splits_dividends_and_a_stock_that_goes(house, kind) -> None:
    rule = threshold(max_days=None, target_pct=9, max_held=4)
    if kind == "all":
        rule = {"kind": "hold", "symbols": list(NAMES)}
    home, days = house(eventful(), swing=rule), DAYS[START:]
    looped = same_as_the_backtest(home, days)
    assert "DUNE" not in looped.held
    assert looped.changes


@pytest.mark.parametrize("kind", ["threshold", "hold"])
def test_a_ticker_that_passes_to_another_company(house, kind) -> None:
    prices, on = market(), DAYS[START + 12]
    for day in DAYS[START + 12 :]:
        bar = prices["BOLT"][day]
        prices["BOLT"][day] = Bar(*(round(value / 20, 2) for value in bar[:4]))
    rule = threshold(max_held=4)
    if kind == "hold":
        rule = {"kind": "hold", "symbols": ["ACME", "BOLT"]}
    home, days = house(prices, swing=rule), DAYS[START:]
    home.breaks["BOLT"] = on
    looped = same_as_the_backtest(home, days)
    if kind == "hold":
        (left,) = [f for f in looped.fills if f.broker_order_id == "gone-BOLT"]
        assert left.filled_at.date() == on and left.price > 20


def test_a_target_passed_before_it_was_set_still_sells(house) -> None:
    prices, day = market(move=0.001), DAYS[START]
    flat = {on: Bar(50, 50, 50, 50) for on in DAYS}
    flat[day] = Bar(50, 50, 40, 40)
    flat |= {on: Bar(40, 60, 40, 60) for on in DAYS[START + 1 : START + 2]}
    flat |= {on: Bar(58, 60, 57, 57) for on in DAYS[START + 2 :]}
    prices["ACME"] = flat
    home = house(
        prices, swing=threshold(symbols=["ACME"], max_adds=0, add_fall_pct=None)
    )
    assert [found.refused for found in few(home, START, 3)] == [0, 0, 0]
    bought, sold = book_of(home.ledger("swing")).fills
    assert (bought.quantity, sold.quantity) == (-sold.quantity, -bought.quantity)
    assert sold.filled_at.date() == DAYS[START + 2]


def few(home: House, start: int, count: int) -> list:
    return [home.evening(day)[0] for day in DAYS[start : start + count]]


def test_a_second_run_changes_nothing(house) -> None:
    home = house(swing=threshold())
    sent = 0
    for day in DAYS[START : START + 12]:
        first = home.evening(day)[0]
        before = book_of(home.ledger("swing"))
        orders = len(list(home.ledger("swing").events("order")))
        home.clock.now += timedelta(hours=2)
        second = home.run()[0]
        assert (second.sent, second.settled, second.skipped) == (0, 0, 0)
        assert second.state in ("idle",) and first.state in ("idle", "traded")
        assert fingerprint(book_of(home.ledger("swing"))) == fingerprint(before)
        assert len(list(home.ledger("swing").events("order"))) == orders
        sent += first.sent
    assert sent > 2


def test_evenings_nobody_ran_are_settled_and_never_decided(house) -> None:
    home = house(swing=threshold())
    few(home, START, 6)
    ledger = home.ledger("swing")
    asked = {e["payload"].get("for_session") for e in ledger.events("proposal")}
    (found,) = home.evening(DAYS[START + 10])
    assert (found.settled, found.skipped) == (5, 4)
    decided = [e["payload"]["session"] for e in ledger.events("decision")]
    missed = {day.isoformat() for day in DAYS[START + 6 : START + 10]}
    assert not missed & set(decided)
    later = {e["payload"].get("for_session") for e in ledger.events("proposal")} - asked
    assert later <= {DAYS[START + 11].isoformat()}
    assert "Evenings missed before: 4." in loop.public([found])


def test_a_minute_before_the_open_is_in_time(house) -> None:
    home = house(swing={"kind": "hold", "symbols": ["ACME"]})
    write_market(home.lake, home.prices, DAYS[START])
    home.at(DAYS[START + 1], 9, 29)
    assert home.run()[0].state == "traded"


def test_after_the_open_it_is_too_late(house) -> None:
    home = house(swing={"kind": "hold", "symbols": ["ACME"]})
    write_market(home.lake, home.prices, DAYS[START])
    home.at(DAYS[START + 1], 9, 30)
    (found,) = home.run()
    assert (found.state, found.sent, found.settled) == ("missed", 0, 1)
    ledger = home.ledger("swing")
    assert not list(ledger.events("decision")) and not list(ledger.events("proposal"))


def test_an_order_recorded_after_the_open_never_fills(house, monkeypatch) -> None:
    """The clock passes the open between the gate's look and the record of the order."""
    home = house(swing={"kind": "hold", "symbols": ["ACME"]})
    write_market(home.lake, home.prices, DAYS[START])
    home.at(DAYS[START + 1], 9, 29)
    real = Ledger.append

    def slow(self, kind, *args, **more):
        if kind == "order":
            home.at(DAYS[START + 1], 9, 31)
            args = (args[0], home.clock())
        return real(self, kind, *args, **more)

    monkeypatch.setattr(Ledger, "append", slow)
    home.run()
    monkeypatch.setattr(Ledger, "append", real)
    assert [found.sent for found in few(home, START + 1, 2)] == [1, 0]
    book = book_of(home.ledger("swing"))
    assert [fill.filled_at.date() for fill in book.fills] == [DAYS[START + 2]]


def test_a_corrected_price_rewrites_nothing(house) -> None:
    home = house(swing=threshold())
    few(home, START, 15)
    before = book_of(home.ledger("swing"))
    assert before.fills
    for bars in home.prices.values():
        for day in DAYS[: START + 15]:
            bar = bars[day]
            bars[day] = Bar(*(round(value * 1.1, 2) for value in bar[:4]))
    write_market(home.lake, home.prices, DAYS[START + 14], build=CORRECTED)
    assert home.run()[0].settled == 0
    after = book_of(home.ledger("swing"))
    assert after.marks == before.marks and trades(after) == trades(before)


def test_another_machine_works_out_the_same_account(house, tmp_path) -> None:
    home = house(swing=threshold())
    few(home, START, 15)
    there = tmp_path / "there"
    files = home.files("swing")
    for name in sorted(files, reverse=True):
        path = there / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(files[name])
    here = fingerprint(book_of(home.ledger("swing")))
    assert fingerprint(book_of(Ledger(there))) == here


def test_one_that_halts_stops_no_other(house) -> None:
    home = house(one=threshold(), two=threshold())
    few(home, START, 2)
    home.strategy("one", threshold(fall_pct=6))
    one, two = home.evening(DAYS[START + 2])
    assert (one.state, two.settled) == ("halted", 1) and two.state != "halted"
    assert home.why()[0] == "its file has changed: give the new one an ID of its own"


def test_what_it_cannot_settle_it_does_not_guess(house) -> None:
    home = house(swing={"kind": "hold", "symbols": ["ACME"]})
    few(home, START, 3)
    home.at(DAYS[START + 3])
    before = home.files("swing")
    assert home.run()[0].state == "halted"  # that evening's prices are not there
    assert "do not reach" in home.why()[0]
    assert home.files("swing") == before


def test_limits_that_do_not_allow_it_send_nothing(house) -> None:
    home = house(swing={"kind": "hold", "symbols": ["ACME"]})
    home.limits(OPEN_LIMITS.model_copy(update={"unattended_paper_orders": False}))
    (found,) = home.evening(DAYS[START])
    assert found.state == "halted" and "without a person" in found.why
    assert not list(home.ledger("swing").events("proposal"))


def test_without_a_regime_nothing_enters_and_what_is_held_still_leaves(house) -> None:
    home = house(swing=threshold(max_days=3))
    ledger = home.ledger("swing")
    for day in DAYS[START:]:
        home.evening(day)
        if book_of(ledger).held:
            break
    home.regime = None
    entries = len(book_of(ledger).fills)
    rest = DAYS[DAYS.index(day) + 1 :][:8]
    refused = sum(home.evening(day)[0].refused for day in rest)
    book = book_of(ledger)
    assert refused and not book.held
    assert all(fill.quantity < 0 for fill in book.fills[entries:][1:])


def test_a_loss_locks_the_account_and_no_other(house) -> None:
    prices = market()
    for day in DAYS[START:]:
        if day < DAYS[START + 3]:
            del prices["DUNE"][day]
            continue
        bar = prices["ACME"][day]
        prices["ACME"][day] = Bar(*(round(value * 0.65, 2) for value in bar[:4]))
        if day < DAYS[START + 4]:
            del prices["DUNE"][day]  # so that there is an order to judge
    home = house(
        prices,
        falls={"kind": "hold", "symbols": ["ACME", "DUNE"]},
        steady={"kind": "hold", "symbols": ["BOLT"]},
    )
    loss = OPEN_LIMITS.loss.model_copy(update={"max_drawdown_pct": Decimal(12)})
    home.limits(OPEN_LIMITS.model_copy(update={"loss": loss}))
    for day in DAYS[START : START + 5]:
        falls, steady = home.evening(day)
    assert falls.state == "locked" and steady.state == "idle"
    assert home.evening(DAYS[START + 5])[0].state == "still locked"


def test_a_dropped_strategy_sells_and_never_buys_again(house) -> None:
    home = house(swing={"kind": "hold", "symbols": ["ACME", "BOLT"]})
    few(home, START, 3)
    home.dropped["swing"] = "it reached the declared loss"
    (found,) = home.evening(DAYS[START + 3])
    assert (found.state, found.sent) == ("dropped", 2)
    home.dropped.clear()
    found = few(home, START + 4, 3)
    assert {item.state for item in found} == {"dropped"}
    book = book_of(home.ledger("swing"))
    assert not book.held and len(book.fills) == 4


def test_ranked_decides_on_the_backtesters_days(house) -> None:
    home = house(swing=ranked())
    days = DAYS[START : START + 15]
    few(home, START, 15)
    write_market(home.lake, home.prices)
    due = rebalance_days(days, "weekly")
    events = home.ledger("swing").events("decision")
    made = [event["payload"] for event in events]
    changed = {
        date.fromisoformat(two["session"])
        for one, two in itertools.pairwise(made)
        if one["memory"] != two["memory"]
    }
    assert changed and changed <= set(due)


def test_what_it_says_in_public_names_nothing(house, capsys, monkeypatch) -> None:
    home = house(swing=threshold(), other={"kind": "hold", "symbols": ["ACME"]})
    monkeypatch.setattr(loop_cli, "lake_root", lambda: home.lake)
    monkeypatch.setattr(loop_cli, "datetime", types.SimpleNamespace(now=home.now))
    monkeypatch.setattr("sys.argv", ["quantflux-loop", "evening"])
    texts = []
    for day in DAYS[START : START + 10]:
        write_market(home.lake, home.prices, day)
        home.at(day)
        with pytest.raises(SystemExit) as code:
            loop_cli.main()
        assert code.value.code == 0
        texts.append(capsys.readouterr())
    home.strategy("swing", threshold(fall_pct=6))
    for broken in (lambda: None, (home.folder.owner / "settings.yaml").unlink):
        broken()
        with pytest.raises(SystemExit) as code:
            loop_cli.main()
        assert code.value.code == 1
        texts.append(capsys.readouterr())
    said = " ".join(text.out + text.err for text in texts)
    words = set(re.findall(r"[A-Za-z_]+", said))
    assert not words & {*NAMES, "swing", "other", "threshold", "hold"}
    assert re.search(r"2 strategies: 1 halted, 1 idle", said)
    assert not re.search(r"\d{3}|\$|%|\d\.\d", said)


def test_the_examples_load(tmp_path) -> None:
    folder = Path("examples/loop")
    settings = yaml.safe_load((folder / "settings.yaml").read_text())
    loop.Settings.model_validate(settings["account"])
    contest = compete.Contest.model_validate(settings["compete"])
    ids = {load_rule(p).id for p in (folder / "strategies").glob("*.yaml")}
    assert ids == {contest.index, contest.bar}
    assert load_strategies(folder / "strategies").keys() == ids


@pytest.mark.parametrize("every", ["5", "yearly", None, 0, -2, True])
def test_a_rebalance_it_does_not_know_is_refused_and_not_monthly(every) -> None:
    research = Research.model_validate(ranked()).model_copy(update={"rebalance": every})
    with pytest.raises(ValueError, match="daily, weekly, monthly"):
        Ranked(frozenset(NAMES), research)


def test_a_short_strategy_without_a_stop_is_refused() -> None:
    signal = {"feature": "reversal", "params": {"days": 5}, "count": 1}
    signal["short"] = [{"select": "bottom", "count": 1, "share": 0.5}]
    research = Research.model_validate(ranked(rebalance="daily", signal=signal))
    with pytest.raises(ValueError, match="goes with short legs"):
        Ranked(frozenset(NAMES), research)


@pytest.mark.parametrize(
    ("research", "why"),
    [
        (ranked(grid=[{"count": 1}]), "one variant"),
        (
            ranked(signal={"feature": "insider_flow", "params": {}, "count": 1}),
            "from prices only",
        ),
        (ranked(loop={"short_stop_pct": 5}), "goes with short legs"),
        ({"kind": "short"}, "ranked, threshold or hold"),
        (threshold(symbols=["ACME", "ELSE"]), "knows only the symbols"),
        (threshold(add_fall_pct=None), "come together"),
    ],
)
def test_a_file_the_loop_cannot_trade_as_written_is_refused(
    house, research, why
) -> None:
    home = house(swing=research)
    with pytest.raises(ValueError, match=why):
        load_rule(home.folder.strategies / "swing.yaml")
    assert home.evening(DAYS[START])[0].state == "halted"
    assert not home.files("swing")


def test_a_swap_waits_for_its_money_and_then_buys_whole(house) -> None:
    signal = {"feature": "reversal", "params": {"days": 5}, "count": 2}
    home, sizes = house(swing=ranked(rebalance="daily", signal=signal)), []
    for day in DAYS[START : START + 25]:
        assert home.evening(day)[0].refused == 0
        book = book_of(home.ledger("swing"))
        worth = book.equity
        sizes += [h.quantity * book.closes[n] / worth for n, h in book.held.items()]
    assert len(sizes) > 20 and min(sizes) > 0.35


def tenth() -> Market:
    """One stock opens at a tenth of its price, and nothing says why."""
    prices = market()
    for day in DAYS[START + 2 :]:
        bar = prices["ACME"][day]
        prices["ACME"][day] = Bar(*(round(value / 10, 2) for value in bar[:4]))
    return prices


def test_a_split_listed_late_is_waited_for(house) -> None:
    prices = tenth()
    home = house(prices, swing={"kind": "hold", "symbols": ["ACME"]})
    few(home, START, 2)
    before = book_of(home.ledger("swing")).equity
    (found,) = home.evening(DAYS[START + 2])
    assert found.state == "halted" and "no split is listed" in found.why
    on = DAYS[START + 2]
    unlisted = prices["ACME"][on]
    prices["ACME"][on] = unlisted._replace(split=10.0)
    (found,) = home.evening(DAYS[START + 3])
    assert found.settled == 2
    assert abs(book_of(home.ledger("swing")).equity / before - 1) < Decimal("0.2")


ONE = {"kind": "hold", "symbols": ["ACME"]}


def halts(home: House) -> None:
    """On the third evening, and on every one after it."""
    found = few(home, START, 8)
    assert [item.state for item in found[2:]] == ["halted"] * 6


@pytest.mark.parametrize("ratio", [2.0, 1.5, 0.1])
def test_a_split_the_price_does_not_show_is_never_settled(house, ratio) -> None:
    """It is wrong, or listed a day early. Applied, it would make money of nothing."""
    prices, on = market(), DAYS[START + 2]
    prices["ACME"][on] = prices["ACME"][on]._replace(split=ratio)
    home = house(prices, swing=ONE)
    halts(home)
    assert "does not fit its price" in home.why()[0]
    prices["ACME"][on] = prices["ACME"][on]._replace(split=1.0)
    (again,) = home.evening(DAYS[START + 8])
    assert again.settled == 7


@pytest.mark.parametrize("research", [threshold(), ranked(rebalance="daily")])
def test_a_fall_that_may_be_a_split_is_no_reason_to_buy(house, research) -> None:
    prices = tenth()
    home = house(prices, swing=research)
    for day in DAYS[START : START + 5]:
        home.evening(day)
        book = book_of(home.ledger("swing"))
        if "ACME" in book.held:
            pytest.skip("held before the fall: the account halts instead")
        if day >= DAYS[START + 2]:
            assert not [i for i in book.open("entry") if i.symbol == "ACME"]


def test_the_cost_on_a_splits_morning_is_of_the_new_price(tmp_path) -> None:
    prices, on = market(), DAYS[START]
    for day in DAYS:
        prices["ACME"][day] = Bar(*[0.5] * 4) if day < on else Bar(*[10.0] * 4)
    prices["ACME"][on] = Bar(*[10.0] * 4, split=0.05)
    write_market(tmp_path, prices)
    bars = daybars.DayPrices(tmp_path, NAMES, on, on, Decimal(5)).bars
    assert bars[on]["ACME"].cost_bps == bars[on]["ACME"].next_cost_bps < 20


def split_market(true: float, listed: float, move: float = 1.0, late: int = 0):
    """ACME splits and moves on the third day. The list may be wrong, or late."""
    prices = market(move=0.002)
    for number, day in enumerate(DAYS):
        price = 50.0 if number < START + 2 else 50.0 * move / true
        ratio = listed if number == START + 2 + late else 1.0
        prices["ACME"][day] = Bar(*[round(price, 2)] * 4, split=ratio)
    return prices


@pytest.mark.parametrize(
    ("true", "listed", "late"),
    [(2, 3, 0), (2, 4, 0), (10, 3, 0), (1, 1.25, 0), (10, 10, 1)],
)
def test_a_split_listed_wrong_or_late_is_not_settled(house, true, listed, late) -> None:
    halts(house(split_market(true, listed, late=late), swing=ONE))


def test_the_owner_can_say_that_an_odd_split_is_right(house) -> None:
    home = house(
        split_market(1.25, 1.25, 1.13), swing={"kind": "hold", "symbols": ["ACME"]}
    )
    assert few(home, START, 6)[-1].state == "halted"
    path = home.folder.owner / "settings.yaml"
    settings = yaml.safe_load(path.read_text())
    settings["account"]["looked_up"] = {"ACME": DAYS[START + 2]}
    path.write_text(yaml.safe_dump(settings))
    (found,) = home.evening(DAYS[START + 6])
    assert (found.state, found.settled) == ("idle", 5)
    assert 1.11 < book_of(home.ledger("swing")).equity / 100_000 < 1.14


def test_a_real_crash_is_taken_once_nobody_lists_a_split(house) -> None:
    prices = tenth()
    home = house(prices, swing={"kind": "hold", "symbols": ["ACME"]})
    states = [found.state for found in few(home, START, 7)]
    assert states[2:5] == ["halted"] * 3 and states[5] == "idle"
    assert book_of(home.ledger("swing")).equity < 20000


def test_a_broken_file_or_ledger_stops_no_other(house) -> None:
    home = house(good=threshold(), torn=threshold())
    few(home, START, 2)
    (home.folder.strategies / "bad.yaml").write_text("id: bad\nresearch: {}\n")
    (home.folder.account("empty") / "ledger" / "opening").mkdir(parents=True)
    path = min((home.folder.account("torn") / "ledger" / "session").glob("*.json"))
    path.with_name("20990101" + "0" * 12 + path.name[20:]).write_bytes(
        path.read_bytes()
    )
    settings = home.folder.owner / "settings.yaml"
    body = "compete: {index: good, bar: torn, drop_loss_pct: 30}\n"
    settings.write_text(settings.read_text() + body)
    home.dropped = loop_cli._drops(home.folder)
    found = home.evening(DAYS[START + 2])
    assert [item.state for item in found if item.strategy_id != "good"] == [
        "halted"
    ] * 2
    assert next(i for i in found if i.strategy_id == "good").settled == 1


def test_limits_that_refuse_everything_are_told(house) -> None:
    home = house(swing={"kind": "hold", "symbols": ["ACME"]})
    home.limits(OPEN_LIMITS.model_copy(update={"leverage": {}}))
    (found,) = home.evening(DAYS[START])
    assert (found.state, found.refused) == ("blocked", 1) and "leverage" in found.why
    assert "blocked" in loop_cli.NEEDS_THE_OWNER


def fails(*_: object) -> None:
    raise ValueError("ACME at 123.45")


def not_placed(self, *_: object) -> Placement:
    return Placement(placed=False, reason="The reason it gave", proposal_id="x")


@pytest.mark.parametrize(
    ("step", "does", "why", "refused", "code"),
    [
        ("ready", not_placed, "The reason it gave", 1, 0),
        ("execute", not_placed, "The reason it gave", 1, 0),
        ("ready", fails, "ValueError", 0, 1),
        ("execute", fails, "ValueError", 0, 1),
    ],
)
def test_every_order_that_does_not_go_leaves_its_reason(
    house, monkeypatch, capsys, step, does, why, refused, code
) -> None:
    home = house(swing=threshold())
    ledger = home.ledger("swing")
    for day in DAYS[START:]:
        home.evening(day)
        if list(ledger.events("order")):
            break  # an order went once, so a refusal alone is not `blocked`
    monkeypatch.setattr(Gateway, step, does)
    for later in DAYS[DAYS.index(day) + 1 :]:
        (found,) = home.evening(later)
        if found.refused or found.failed:
            break
    assert (found.why, found.sent) == (why, 0)
    assert (found.refused > 0, found.failed > 0) == (bool(refused), not refused)
    assert home.why() == [why]
    monkeypatch.setattr(loop_cli.loop, "evening", lambda *_: [found])
    assert loop_cli._evening(home.lake) == code
    said = capsys.readouterr().out
    assert why not in said and "ACME" not in said
    assert ("met an error: 0" in said) == bool(refused)


def test_a_stock_without_a_price_is_not_ordered_at_its_old_one(house) -> None:
    prices = market()
    for day in DAYS[START + 3 :]:
        del prices["ACME"][day]
    home = house(prices, swing={"kind": "hold", "symbols": ["ACME", "BOLT"]})
    found = few(home, START, 14)
    assert sum(item.sent for item in found) == 2 and not sum(i.refused for i in found)


def test_a_run_at_noon_after_a_good_evening_is_no_missed_one(house) -> None:
    home = house(swing=threshold())
    few(home, START, 1)
    home.at(DAYS[START + 1], 12)
    assert home.run()[0].state == "idle"


def test_the_readmes_setup_trades(house) -> None:
    """The examples as they are, copied into the lake, on a made-up market."""
    names = ("SPY", "QQQ", "IWM")
    home = house(market(names=names))
    shutil.copytree("examples/loop", home.folder.owner, dirs_exist_ok=True)
    sent = {"index-fund": 0, "my-dip": 0}
    for day in DAYS[START:]:
        home.dropped = loop_cli._drops(home.folder)
        for found in home.evening(day):
            assert found.state in ("traded", "idle"), (day, found)
            # The limits do their work: no way back in on the day after an exit.
            assert found.why in ("", "cooldown") and not found.failed, (day, found)
            sent[found.strategy_id] += found.sent
    assert sent["index-fund"] == 1 and sent["my-dip"] > 2


def until_short(home: House) -> tuple[str, list[date]]:
    """Run evenings until something is held short: what, and the days after."""
    for day in DAYS[START:]:
        home.evening(day)
        book = book_of(home.ledger("swing"))
        short = [name for name, held in book.held.items() if held.quantity < 0]
        if short:
            return short[0], DAYS[DAYS.index(day) + 1 :]
    raise AssertionError("nothing was ever short")


def test_a_short_that_doubles_is_stopped_and_the_loop_goes_on(house) -> None:
    home = house(swing=shorts(rebalance=30))
    ledger = home.ledger("swing")
    name, left = until_short(home)
    for later in left:
        bar = home.prices[name][later]
        home.prices[name][later] = Bar(*(round(v * 1.5, 2) for v in bar[:4]))
    (found,) = home.evening(left[0])
    assert found.state != "halted", home.why()
    book = book_of(ledger)
    assert name not in book.held or book.held[name].quantity > 0
    last = [f for f in book.fills if f.instrument == name and f.quantity > 0][-1]
    # The stop bought at the open, half as high again, and not at its own price.
    assert last.price >= Decimal(str(home.prices[name][left[0]].open))
    assert "simulated: assumes the shares can be borrowed" in " ".join(
        event["payload"]["shown"] for event in ledger.events("confirmation")
    )


def test_an_account_a_short_has_emptied_halts_for_good(house) -> None:
    home = house(swing=shorts(rebalance=30, loop={"short_stop_pct": 1000}))
    ledger = home.ledger("swing")
    name, left = until_short(home)
    bar = home.prices[name][left[0]]
    home.prices[name][left[0]] = bar._replace(high=bar.high * 5)
    found = [home.evening(day)[0] for day in left[:3]]
    assert [item.state for item in found] == ["halted"] * 3
    assert home.run()[0].state == "halted"  # a second run says so too
    assert "worth nothing" in home.why()[0]
    assert book_of(ledger).equity == 0


def test_a_dropped_strategy_buys_its_shorts_back(house) -> None:
    home = house(swing=shorts())
    _, left = until_short(home)
    home.dropped["swing"] = "it reached the declared loss"
    assert home.evening(left[0])[0].state == "dropped"
    home.evening(left[1])
    assert not book_of(home.ledger("swing")).held


def test_a_short_bought_back_by_force_waits_for_the_next_rebalance(house) -> None:
    both = shorts(rebalance=30, loop={"short_stop_pct": 1000})
    home = house(swing=both)
    name, left = until_short(home)
    bar = home.prices[name][left[0]]
    home.prices[name][left[0]] = bar._replace(high=round(bar.high * 1.9, 2))
    for day in left[:5]:
        assert home.evening(day)[0].state != "halted", home.why()
    book = book_of(home.ledger("swing"))
    assert book.forced == [left[0]] and name not in book.held
    assert not [i for i in book.open("entry") if i.symbol == name]


def test_a_short_margin_makes_every_entry_smaller_alike() -> None:
    """Two dollars need all of a stock's value, and the others half of it or more."""
    prices = {"ACME": 2, "BOLT": 100, "CORK": 4}
    book = DayBook(cash=Decimal(100_000), margin=dayrun.margin_rules())
    book.settle(session(0, **{name: flat(price) for name, price in prices.items()}))
    plan = Plan((), (("ACME", 0.9), ("BOLT", -0.55), ("CORK", -0.55)), ())
    rule = Ranked(
        frozenset(prices), Research.model_validate(without_loop(shorts())), 25.0
    )
    terms = dayrun.Terms("swing", "loop-paper", Decimal(1))
    orders = dayrun.evening_orders(plan, rule, book, terms).orders
    worth = [float(o.quantity) * prices[o.underlying] / 1000 for o in orders]
    parts = [worth[0] / 90, worth[1] / 55, worth[2] / 55]
    assert min(parts) > 0.5 and max(parts) - min(parts) < 0.03


def without_loop(research: dict) -> dict:
    return {key: value for key, value in research.items() if key != "loop"}
