"""What an adversarial review of the scorecard proved: false passes, and honest weeks
that failed for good. Each case is one of its reproductions on the real gateway."""

import json
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import paper_weeks
import pytest
from alpaca_fake import flatten
from eval_fixtures import Row, write_mart
from exec_fixtures import place
from paper_weeks import FIRST, LAST, PRICES, STOCKS, WEEKS, Weeks, at, judge
from test_scorecard import edit, fails, files, set_to, waits

from quantflux_exec.broker import BrokerError
from quantflux_exec.reconcile import acknowledge, reconciliation_state
from quantflux_research.scorecard import last_close, render

Hook = Callable[[Weeks, int], object]


@pytest.fixture(autouse=True)
def room_to_trade(monkeypatch) -> None:
    """A loss sale only warns, so that the weeks can buy again."""
    advisory = Weeks.limits.wash_sale.model_copy(update={"advisory": True})
    limits = Weeks.limits.model_copy(update={"wash_sale": advisory})
    monkeypatch.setattr(Weeks, "limits", limits)


def quantity(weeks: Weeks, share: str = "0.98") -> int:
    return int(weeks.fake.cash * Decimal(share) / weeks.price)


def buy(weeks: Weeks, share: str = "0.98", **fields) -> None:
    stop = (weeks.price * Decimal("0.4")).quantize(Decimal("0.01"))
    weeks.buy(quantity(weeks, share), attached_stop=stop, **fields)


def more(weeks: Weeks) -> None:
    weeks.buy(1, attached_stop=Decimal(50))


def sell_all(weeks: Weeks) -> None:
    order = flatten(str(weeks.fake._held("ACME")))
    assert place(weeks.gateway, weeks.regime, order).placed


def review(weeks: Weeks) -> None:
    for item in reconciliation_state(weeks.ledger).unacknowledged:
        acknowledge(weeks.ledger, item, "seen", weeks.clock())


def go(root: Path, monkeypatch, hook: Hook = lambda *_: None, share="0.98") -> Weeks:
    """Buy on the first day and reconcile every morning. `hook` runs after each."""
    weeks = Weeks(root, monkeypatch)
    for number, day in enumerate(WEEKS):
        weeks.morning(day)
        if day == FIRST and share != "0":
            buy(weeks, share)
        hook(weeks, number)
    return weeks


def on(day: int, act: Callable[[Weeks], object]) -> Hook:
    return lambda weeks, number: act(weeks) if number == day else None


def write_prices(root: Path, through: dict[str, int] | None = None) -> None:
    """The lake's prices, those of a stock up to one of the weeks' days."""
    until = {name: WEEKS[at] for name, at in (through or {}).items()}
    write_mart(
        root,
        [
            Row(name, day, float(price), raw_close=float(price))
            for name in STOCKS
            for day, price in paper_weeks.PRICES.items()
            if day <= until.get(name, LAST)
        ],
    )


def passes(root: Path) -> None:
    card = judge(root)
    assert card.verdict == "passed", render(card)


# It said passed, and should not have ------------------------------------------------


@pytest.mark.parametrize("old", [STOCKS, STOCKS[:1], STOCKS[1:]])
def test_old_prices_do_not_hide_what_came_after(tmp_path, monkeypatch, old) -> None:
    crash = {
        day: (price * Decimal("0.55")).quantize(Decimal("0.01"))
        if day >= WEEKS[45]
        else price
        for day, price in PRICES.items()
    }
    monkeypatch.setattr(paper_weeks, "PRICES", crash)
    go(tmp_path, monkeypatch)
    write_prices(tmp_path, dict.fromkeys(old, 43))
    waits(tmp_path, f"prices reach {WEEKS[43]} only")


@pytest.mark.parametrize("share", ["0.15", "0.3", "0.4"])
def test_a_mostly_idle_account_fails(tmp_path, monkeypatch, share) -> None:
    go(tmp_path, monkeypatch, share=share)
    write_prices(tmp_path)
    fails(tmp_path, "allowed: 40% of an idle account's")


@pytest.mark.parametrize("day", [15, 25])
def test_leaving_the_market_early_fails(tmp_path, monkeypatch, day) -> None:
    go(tmp_path, monkeypatch, on(day, sell_all))
    write_prices(tmp_path)
    fails(tmp_path, "allowed: 40% of an idle account's")


def test_the_last_session_is_judged_too(tmp_path, monkeypatch) -> None:
    weeks = go(tmp_path, monkeypatch)
    write_prices(tmp_path)
    passes(tmp_path)
    evening, weekend = at(LAST, 17), at(LAST + timedelta(days=1), 12)
    for now in (evening, weekend):
        waits(tmp_path, f"nothing was reconciled since the {LAST} close", now=now)
    # A run on the Saturday brings Friday's close.
    weeks.fake.account_changes["last_equity"] = str(weeks._worth(weeks.price))
    weeks.fake.account_changes["balance_asof"] = LAST.isoformat()
    weeks.clock.now = weekend
    weeks.reconcile()
    assert judge(tmp_path, now=weekend).verdict == "passed"


def test_the_last_close_follows_the_exchange() -> None:
    assert last_close(at(LAST, 15, 59)).date() == WEEKS[-2]
    assert last_close(at(LAST, 16)).date() == LAST
    assert last_close(at(LAST + timedelta(days=2), 12)).date() == LAST


def test_a_stop_cancelled_by_hand_between_two_runs_is_told(
    tmp_path, monkeypatch
) -> None:
    def day_twenty(weeks: Weeks) -> None:
        weeks.fake.end(weeks.fake.orders[1], "canceled")
        weeks.gateway.portfolio_view()
        sell_all(weeks)
        weeks.clock.now += timedelta(minutes=11)
        buy(weeks)

    go(tmp_path, monkeypatch, on(20, day_twenty))
    write_prices(tmp_path)
    card = judge(tmp_path)
    assert any("without the stop it carried" in note for note in card.notes), card.notes


def test_a_reviewed_reconciliation_that_is_gone_waits(tmp_path, monkeypatch) -> None:
    def by_hand(weeks: Weeks) -> None:
        weeks.fake.add(limit_price="1")
        weeks.reconcile()
        (item,) = reconciliation_state(weeks.ledger).unacknowledged
        review(weeks)
        weeks.fake.orders.pop()
        (weeks.ledger.folder("reconciliation") / f"{item}.json").unlink()

    go(tmp_path, monkeypatch, on(20, by_hand))
    write_prices(tmp_path)
    waits(tmp_path, "was reviewed, and is gone")


def test_a_reconciliation_without_its_reading_is_told(tmp_path, monkeypatch) -> None:
    go(tmp_path, monkeypatch, on(20, lambda weeks: weeks.reconcile()))
    write_prices(tmp_path)
    day = WEEKS[20].isoformat()
    lost = [p for p in files(tmp_path, "reading") if day in p.read_text()][-1]
    lost.unlink()
    card = judge(tmp_path)
    assert any("have no reading" in note for note in card.notes), card.notes


def test_an_order_the_broker_refused_needs_its_chain(tmp_path, monkeypatch) -> None:
    def refused(weeks: Weeks) -> None:
        weeks.fake.fail("POST", "/v2/orders", 422)
        with pytest.raises(AssertionError, match="Alpaca refused"):
            weeks.buy(1, attached_stop=Decimal(50))

    go(tmp_path, monkeypatch, on(20, refused))
    write_prices(tmp_path)
    passes(tmp_path)
    files(tmp_path, "confirmation")[-1].unlink()
    fails(tmp_path, "no person's confirmation before it was sent")


def test_a_start_that_is_gone_waits(tmp_path, monkeypatch) -> None:
    go(tmp_path, monkeypatch, on(20, lambda weeks: (weeks.start(), more(weeks))))
    write_prices(tmp_path)
    passes(tmp_path)
    files(tmp_path, "start")[-1].unlink()
    waits(tmp_path, "is gone, and checks ran under it")


@pytest.mark.parametrize("kind", ["cancel", "equity_mark", "reconciliation_ack"])
def test_no_kind_of_record_may_be_unreadable(tmp_path, monkeypatch, kind) -> None:
    weeks = go(tmp_path, monkeypatch)
    write_prices(tmp_path)
    event_id = weeks.ledger.append("cancel", {}, at(LAST, 10))
    folder = weeks.ledger.folder(kind)
    folder.mkdir(exist_ok=True)
    (folder / f"{event_id}.json").write_text("{")
    waits(tmp_path, f"{kind}/")


def test_another_paper_account_is_told(tmp_path, monkeypatch) -> None:
    weeks = go(tmp_path, monkeypatch)
    write_prices(tmp_path)
    (weeks.ledger.root.parent / "paper-an-earlier-one").mkdir()
    assert any("2 paper accounts" in note for note in judge(tmp_path).notes)


def switched(weeks: Weeks, on: bool, by: str | None, day: int) -> None:
    payload = {"on": on, "reason": "x"} | ({"by": by} if by else {})
    weeks.ledger.append("kill_switch", payload, at(WEEKS[day], 12))


def test_only_the_gates_own_lock_days_are_taken_over(tmp_path, monkeypatch) -> None:
    weeks = go(tmp_path, monkeypatch)
    write_prices(tmp_path)
    switched(weeks, True, "request", 3)
    switched(weeks, False, None, 8)
    assert judge(tmp_path).comparison.locked == 0
    switched(weeks, True, "gate", 10)
    switched(weeks, False, None, 14)
    assert judge(tmp_path).comparison.locked == 5
    check = files(tmp_path, "check")[0]
    event = json.loads(check.read_text())
    event["id"] = f"2026100115000000000{0}-" + "0" * 32
    event["at"] = at(WEEKS[17], 11).isoformat()
    event["payload"]["checks"] = [{"name": "daily_loss", "status": "fail"}]
    check.with_name(f"{event['id']}.json").write_text(json.dumps(event))
    assert judge(tmp_path).comparison.locked == 6


def test_the_gate_marks_its_own_stop(tmp_path, monkeypatch) -> None:
    """A request that borrows the gate's words is still a request."""
    weeks = Weeks(tmp_path, monkeypatch)
    weeks.gateway.switch_on("Drawdown limit reached: x")
    weeks.gateway.kill("Drawdown limit reached: x", by="gate")
    marks = [event["payload"]["by"] for event in weeks.ledger.events("kill_switch")]
    assert marks == ["request", "gate"]


# It failed honest weeks for good ------------------------------------------------------


def test_a_lost_answer_reconciled_at_once(tmp_path, monkeypatch) -> None:
    """The order's stop carries no ID of ours, so it first looks like a stranger's."""
    weeks = Weeks(tmp_path, monkeypatch)
    for number, day in enumerate(WEEKS):
        weeks.morning(day)
        if number:
            continue
        weeks.fake.fail("POST", "/v2/orders", httpx.ReadTimeout, after=True)
        weeks.fake.fail("GET", "/v2/orders:by_client_order_id", 404, times=5)
        with pytest.raises(BrokerError):
            buy(weeks)
        weeks.fake.faults.clear()
        weeks.clock.now += timedelta(minutes=1)
        assert not weeks.reconcile()[0]
        review(weeks)
    write_prices(tmp_path)
    passes(tmp_path)


def test_a_flatten_that_waits_for_the_open(tmp_path, monkeypatch) -> None:
    def hook(weeks: Weeks, number: int) -> None:
        if number == 20:
            weeks.clock.now, weeks.fake.is_open = at(weeks.day, 18), False
            sell_all(weeks)
        if number == 21:  # the morning's run came before the open
            weeks.fake.is_open = True
            weeks.fake.fill(weeks.fake.orders[-1])
            weeks.clock.now = at(weeks.day, 10)
            weeks.reconcile()
            review(weeks)
            buy(weeks)

    go(tmp_path, monkeypatch, hook)
    write_prices(tmp_path)
    passes(tmp_path)


def test_a_part_fill_without_its_stop_and_flattened(tmp_path, monkeypatch) -> None:
    """The gateway stopped before it could send the stop, and the owner flattens."""

    def part(weeks: Weeks) -> None:
        weeks.leave_entries_open()
        weeks.fake.part = "400"
        buy(weeks)
        weeks.gateway.cancel(weeks.fake.orders[0]["id"])
        weeks.fake.part = None
        sell_all(weeks)
        weeks.clock.now += timedelta(minutes=11)
        buy(weeks)

    go(tmp_path, monkeypatch, on(0, part), share="0")
    write_prices(tmp_path)
    passes(tmp_path)


def test_a_stock_nobody_traded_may_miss_a_price(tmp_path, monkeypatch) -> None:
    from paper_weeks import write_files

    go(tmp_path, monkeypatch)
    write_prices(tmp_path)
    path = tmp_path / "strategies" / "swing.yaml"
    # The file has to be the traded one, so the weeks are told that it always was.
    body = path.read_text().replace("- ACME\n", "- ACME\n- OTHER\n")
    write_files(tmp_path)
    path.write_text(body)
    import hashlib

    sha = hashlib.sha256(body.encode()).hexdigest()
    for start in files(tmp_path, "start"):
        edit(start, lambda p: p["strategies"]["swing"].update(sha256=sha))
    passes(tmp_path)
    assert any("lack a price" in note for note in judge(tmp_path).notes)


def test_a_backtest_that_hardly_trades_cannot_judge(tmp_path, monkeypatch) -> None:
    """Flat prices: the backtest moves on its first day, when it pays its costs."""
    flat = {day: Decimal(100) for day in PRICES}
    monkeypatch.setattr(paper_weeks, "PRICES", flat)
    go(tmp_path, monkeypatch)
    write_prices(tmp_path)
    waits(tmp_path, "following it cannot be told from doing nothing")


def test_a_close_corrected_by_a_cent_or_two(tmp_path, monkeypatch) -> None:
    def again(weeks: Weeks) -> None:
        equity = Decimal(weeks.fake.account_changes["last_equity"])
        weeks.fake.account_changes["last_equity"] = str(equity + Decimal("0.02"))
        weeks.reconcile()

    go(tmp_path, monkeypatch, on(20, again))
    write_prices(tmp_path)
    passes(tmp_path)


def test_a_sale_and_a_purchase_in_the_same_moment(tmp_path, monkeypatch) -> None:
    def turn(weeks: Weeks) -> None:
        sell_all(weeks)
        weeks.clock.now += timedelta(minutes=11)
        buy(weeks)

    go(tmp_path, monkeypatch, on(20, turn))
    write_prices(tmp_path)
    sale, bought = files(tmp_path, "fill")[-2:]
    moment = json.loads(sale.read_text())["payload"]["filled_at"]
    edit(bought, set_to(filled_at=moment))
    passes(tmp_path)


def test_a_stop_that_fills_while_the_day_is_read(tmp_path, monkeypatch) -> None:
    """The first read still shows the shares, and the stop is already gone."""

    def fires(weeks: Weeks) -> None:
        gateway, real = weeks.gateway, weeks.gateway._working_stops
        stop = weeks.fake.orders[1]

        def between(*but) -> dict:
            if stop["status"] == "new":
                weeks.fake.fill(stop)
            return real(*but)

        monkeypatch.setattr(gateway, "_working_stops", between)
        assert weeks.reconcile()[0]
        weeks.clock.now += timedelta(minutes=11)
        buy(weeks)

    go(tmp_path, monkeypatch, on(20, fires))
    write_prices(tmp_path)
    assert not any("stop it carried" in line for line in judge(tmp_path).failures)
