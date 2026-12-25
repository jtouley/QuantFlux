"""The scorecard over part fills, splits, name changes and accepted positions.

Each changes what an order or a position looks like without anybody trading. None may
fail honest weeks, and none may let an order through that nobody agreed to.
"""

import json
import shutil
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alpaca_fake import flatten
from eval_fixtures import Row, write_mart
from exec_fixtures import place
from paper_desk import after_replacing, in_between, lose, send
from paper_weeks import FIRST, PRICES, WEEKS, Weeks, at, judge, write_prices
from test_scorecard import edit, fails, files, set_to, waits
from test_scorecard_review import buy, go, on, passes, review

from quantflux_exec.broker import BrokerError
from quantflux_exec.evidence import gather
from quantflux_exec.reconcile import reconciliation_state
from quantflux_research.scorecard import render

CENT = Decimal("0.01")
CHANGE = 20


# The stop for the part of an entry that filled --------------------------------------


@pytest.fixture(scope="module")
def parted(tmp_path_factory) -> Path:
    """Weeks whose one entry filled for the most part, and got its stop afterwards."""
    root = tmp_path_factory.mktemp("parted")
    with pytest.MonkeyPatch.context() as patch:
        weeks = Weeks(root, patch)
        for day in WEEKS:
            weeks.morning(day)
            if day == FIRST:
                weeks.fake.part = str(int(96_000 / weeks.price))
                buy(weeks)
                weeks.fake.part = None
    write_prices(root)
    return root


@pytest.fixture
def lake(parted, tmp_path) -> Path:
    return Path(shutil.copytree(parted, tmp_path / "lake"))


def test_a_part_fill_passes_with_the_stop_that_followed(lake) -> None:
    passes(lake)
    card = judge(lake)
    # The entry, the stop that never woke, and the one for what filled.
    assert card.evidence.orders == card.evidence.proven == 3
    assert card.evidence.entries == 1


def follow_up(root: Path, kind: str) -> Path:
    """The follow-up's own record of a kind."""
    (proposal,) = [
        json.loads(path.read_text())["id"]
        for path in files(root, "proposal")
        if "follows" in json.loads(path.read_text())["payload"]
    ]
    found = [p for p in files(root, kind) if proposal in p.read_text()]
    return found[-1]


def entry_of(root: Path, kind: str) -> Path:
    other = follow_up(root, "proposal")
    follows = json.loads(other.read_text())["payload"]["follows"]
    found = [
        path
        for path in files(root, kind)
        if json.loads(path.read_text())["payload"].get("proposal_id") == follows
    ]
    return found[-1]


def order_with(**fields):
    return lambda payload: payload["order"].update(fields)


@pytest.mark.parametrize(
    ("kind", "change", "why"),
    [
        ("proposal", order_with(quantity="1"), "not the one its entry carried"),
        ("proposal", order_with(stop_price="1"), "not the one its entry carried"),
        ("proposal", order_with(underlying="OTHER"), "not the one its entry carried"),
        ("proposal", order_with(strategy_id="other"), "not the one its entry carried"),
        ("proposal", order_with(purpose="flatten"), "not the one its entry carried"),
        ("proposal", set_to(follows="x"), "follows no entry"),
        ("proposal", lambda p: p.pop("follows"), "no person's confirmation"),
        ("confirmation", set_to(confirmed=False), "no person's agreement"),
        ("confirmation", set_to(method="elicited"), "no person's agreement"),
        ("confirmation", set_to(agreed_in="x"), "no person's agreement"),
        ("confirmation", set_to(check_id="x"), "no passed check behind it"),
        ("check", set_to(passed=False), "no passed check behind it"),
        ("check", set_to(start=None), "did not say a stop would follow"),
        ("intent", set_to(proposal_id="x"), "no mark that the gateway sent it"),
        ("order", set_to(follows="x"), "names another check or confirmation"),
        ("order", set_to(check_id="x"), "names another check or confirmation"),
    ],
)
def test_a_follow_up_stop_needs_its_own_whole_chain(lake, kind, change, why) -> None:
    edit(follow_up(lake, kind), change)
    fails(lake, why)


def test_a_follow_up_needs_a_prompt_that_said_so(lake) -> None:
    path = entry_of(lake, "confirmation")
    edit(path, lambda p: p.update(shown=p["shown"].replace("WITHOUT ASKING", "")))
    fails(lake, "did not say a stop would follow")


def test_a_follow_up_needs_an_entry_a_person_confirmed(lake) -> None:
    edit(entry_of(lake, "confirmation"), set_to(method="agreed_with_entry"))
    fails(lake, "no person's agreement to a stop that follows")
    fails(lake, "no person's confirmation before it was sent")


def test_an_empty_sentence_agrees_to_nothing(lake) -> None:
    edit(files(lake, "start")[0], set_to(follow_up=""))
    fails(lake, "did not say a stop would follow")


def test_no_other_order_may_use_the_entrys_agreement(lake) -> None:
    """An ordinary entry that borrows the method has nobody behind it."""
    path = entry_of(lake, "confirmation")
    answer = json.loads(path.read_text())["id"]
    edit(path, set_to(method="agreed_with_entry", agreed_in=answer))
    fails(lake, "no person's confirmation before it was sent")


def test_a_stop_that_followed_is_taken_over_like_any_other(
    tmp_path, monkeypatch
) -> None:
    weeks = Weeks(tmp_path, monkeypatch)
    for number, day in enumerate(WEEKS):
        weeks.morning(day)
        if number == 0:
            weeks.fake.part = str(int(96_000 / weeks.price))
            buy(weeks)
            weeks.fake.part = None
        if number == CHANGE:
            weeks.fake.fill(weeks.fake.orders[2])
            weeks.gateway.portfolio()
    write_prices(tmp_path)
    assert len(judge(tmp_path).evidence.stopped) == 1


# Splits and name changes ------------------------------------------------------------


class Changed(Weeks):
    """From one day on, the stock trades in other shares or under another name."""

    ratio, name = Decimal(4), "ACME"
    moved = False

    def stock(self) -> str:
        return self.name if self.moved else "ACME"

    def _worth(self, price: Decimal) -> Decimal:
        return self.fake.cash + self.fake._held(self.stock()) * price

    def dawn(self, number: int, day: date) -> None:
        self.morning(day, reconcile=False)
        if number == CHANGE:
            self.change()
        if self.moved:
            self.price = (PRICES[day] / self.ratio).quantize(CENT)
            self.fake.prices = {self.name: self.price}
            self.gateway.portfolio()

    def change(self) -> None:
        held = self.fake._held("ACME")
        self.moved = True
        kind = "SPLIT" if self.name == "ACME" else "NC"
        sub = ("FSPLIT" if self.ratio > 1 else "RSPLIT") if kind == "SPLIT" else "SNC"
        self.new = (held * self.ratio).normalize()
        after = (self.name, f"{self.new:f}")
        self.fake.post(kind, sub, ("ACME", f"-{held}"), after)
        self.fake.prices = {self.name: PRICES[self.day]}

    def stop(self) -> dict:
        return self.fake.orders[1]


def carried(weeks: Changed) -> None:
    """Alpaca carries the stop over to the new shares."""
    stop = weeks.stop()
    stop["symbol"], stop["qty"] = weeks.name, f"{weeks.new:f}"
    stop["stop_price"] = str((Decimal(stop["stop_price"]) / weeks.ratio).normalize())


def ended(weeks: Changed) -> None:
    weeks.fake.end(weeks.stop(), "canceled")


def left_alone(weeks: Changed) -> None:
    return None


def replaced_by_the_owner(weeks: Changed) -> None:
    """The same day: flatten the new shares, and buy again with a stop."""
    review(weeks)
    weeks.clock.now = at(weeks.day, 11)
    order = flatten(f"{weeks.new:f}").model_copy(update={"underlying": weeks.name})
    assert place(weeks.gateway, weeks.regime, order).placed
    weeks.clock.now += timedelta(minutes=11)
    buy(weeks, underlying=weeks.name)


def played(root: Path, monkeypatch, alpaca, owner=lambda weeks: None, **how) -> Changed:
    for name, value in how.items():
        monkeypatch.setattr(Changed, name, value)
    advisory = Weeks.limits.wash_sale.model_copy(update={"advisory": True})
    limits = Weeks.limits.model_copy(update={"wash_sale": advisory})
    monkeypatch.setattr(Changed, "limits", limits)
    weeks = Changed(root, monkeypatch)
    for number, day in enumerate(WEEKS):
        weeks.dawn(number, day)
        if number == CHANGE:
            alpaca(weeks)
        weeks.reconcile()
        if number == 0:
            stop = (weeks.price * Decimal("0.4")).quantize(Decimal(4) * CENT)
            weeks.buy(int(98_000 / weeks.price) // 4 * 4, attached_stop=stop)
        if number == CHANGE:
            owner(weeks)
    traded(root, weeks)
    return weeks


def traded(root: Path, weeks: Changed) -> None:
    """The lake: total-return closes that run on, and the closes as traded."""
    rows = [Row("MKTX", day, float(p), raw_close=float(p)) for day, p in PRICES.items()]
    for day, price in PRICES.items():
        after = day >= WEEKS[CHANGE]
        name = weeks.name if after else "ACME"
        raw = price / weeks.ratio if after else price
        # A new ticker's index starts at a level of its own.
        level = 7 if name != "ACME" else 1
        rows.append(Row(name, day, float(price) * level, raw_close=float(raw)))
    write_mart(root, rows)


@pytest.mark.parametrize("ratio", ["4", "0.25"])
def test_a_split_with_its_stop_carried_over_passes(
    tmp_path, monkeypatch, ratio
) -> None:
    played(tmp_path, monkeypatch, carried, ratio=Decimal(ratio))
    passes(tmp_path)
    card = judge(tmp_path)
    assert abs(card.comparison.account - card.comparison.backtest.estimate) < 0.01
    assert any("was followed" in note for note in card.notes), card.notes


@pytest.mark.parametrize("alpaca", [ended, left_alone])
def test_a_split_whose_stop_the_owner_replaced_passes(
    tmp_path, monkeypatch, alpaca
) -> None:
    weeks = played(tmp_path, monkeypatch, alpaca, replaced_by_the_owner)
    passes(tmp_path)
    assert reconciliation_state(weeks.ledger).unacknowledged == ()


@pytest.mark.parametrize("alpaca", [ended, left_alone])
def test_shares_left_without_a_stop_after_a_split_fail(
    tmp_path, monkeypatch, alpaca
) -> None:
    played(tmp_path, monkeypatch, alpaca)
    fails(tmp_path, f"{WEEKS[CHANGE + 1]}: ")
    card = judge(tmp_path)
    assert not any(line.startswith(f"{WEEKS[CHANGE]}: ") for line in card.failures)


@pytest.mark.parametrize("field", ["qty", "stop_price"])
def test_a_stop_changed_by_more_than_the_split_fails(
    tmp_path, monkeypatch, field
) -> None:
    def wrongly(weeks: Changed) -> None:
        carried(weeks)
        weeks.stop()[field] = str(Decimal(weeks.stop()[field]) - 4)

    played(tmp_path, monkeypatch, wrongly)
    fails(tmp_path, "differs at the broker")


def test_a_difference_before_the_split_is_not_excused_by_it(
    tmp_path, monkeypatch
) -> None:
    played(tmp_path, monkeypatch, carried)
    run = files(tmp_path, "reconciliation")[CHANGE]
    findings = json.loads(run.read_text())["payload"]["findings"]
    assert findings
    edit(files(tmp_path, "reconciliation")[CHANGE - 1], set_to(findings=findings))
    fails(tmp_path, "differs at the broker")


def test_a_new_name_passes(tmp_path, monkeypatch) -> None:
    played(tmp_path, monkeypatch, carried, ratio=Decimal(1), name="ACMEQ")
    passes(tmp_path)
    card = judge(tmp_path)
    assert abs(card.comparison.account - card.comparison.backtest.estimate) < 0.01


def test_a_stop_out_after_a_split_is_compared_in_new_shares(
    tmp_path, monkeypatch
) -> None:
    def stopped(weeks: Changed) -> None:
        weeks.fake.fill(weeks.stop())
        weeks.gateway.portfolio()
        review(weeks)
        weeks.clock.now = at(weeks.day, 11)
        buy(weeks)

    played(tmp_path, monkeypatch, carried, stopped)
    card = judge(tmp_path)
    assert len(card.evidence.stopped) == 1
    # Sold at the close and not at a quarter of it: the stop itself cost nothing.
    assert card.comparison.backtest.estimate > card.comparison.undisturbed - 0.2


# Positions the owner accepted -------------------------------------------------------


def odd_shares(weeks: Changed) -> None:
    """Alpaca posts something nobody can follow, and one share more is held."""
    weeks.fake.post("SPIN", "", ("ACME", "1"))


class Odd(Weeks):
    def accept(self) -> None:
        shown = self.fake._held("ACME")
        change = self.broker.review("ACME", shown)
        payload = {"broker": "alpaca", "reason": "seen"} | change.model_dump(
            mode="json"
        )
        self.ledger.append("adjustment", payload, self.clock())


@pytest.mark.parametrize("accepted", [True, False])
def test_an_accepted_position_is_told_and_an_open_one_waits(
    tmp_path, monkeypatch, accepted
) -> None:
    weeks = Odd(tmp_path, monkeypatch)
    for number, day in enumerate(WEEKS):
        weeks.morning(day, reconcile=False)
        if number == CHANGE:
            odd_shares(weeks)
        if number == CHANGE + 1 and accepted:
            weeks.accept()
        weeks.reconcile()
        if number == 0:
            weeks.buy(int(98_000 / weeks.price))
    write_prices(tmp_path)
    if not accepted:
        waits(tmp_path, "the position in ACME does not follow from its fills")
        return
    passes(tmp_path)
    (note,) = [n for n in judge(tmp_path).notes if "you accepted" in n]
    assert "Nothing here can check it" in note


def test_an_adjustment_that_cannot_be_read_waits(tmp_path, monkeypatch) -> None:
    weeks = played(tmp_path, monkeypatch, carried)
    files(tmp_path, "adjustment")[0].write_text("{")
    assert judge(tmp_path).verdict != "passed"
    found = gather(weeks.ledger, "swing", at(WEEKS[-1], 12))
    assert any("adjustment" in line for line in found.missing), render(judge(tmp_path))


# A stop that was moved --------------------------------------------------------------


def moving(weeks) -> None:
    weeks.clock.now = max(weeks.clock.now, at(weeks.day, 11))
    stop = weeks.gateway._stops_at_rest()[0]
    price = (weeks.price * Decimal("0.45")).quantize(Decimal("0.01"))
    asked = (stop.instrument, price, "t", [weeks.regime], "p")
    assert send(weeks.gateway, weeks.gateway.propose_stop_move(*asked)).placed


def moved_and_reconciled_in_between(weeks) -> None:
    orders = []

    def note(old, new):
        in_between(old, new)
        orders.extend((old, new))

    after_replacing(weeks.fake, note)
    moving(weeks)
    weeks.reconcile()
    orders[0]["status"], orders[1]["status"] = "replaced", "new"


def moved_and_lost(weeks) -> None:
    found = lose(weeks.fake, "PATCH")
    with pytest.raises(BrokerError):
        moving(weeks)
    found()
    weeks.reconcile()
    weeks.clock.now += timedelta(minutes=3)
    weeks.reconcile()
    review(weeks)


@pytest.mark.parametrize(
    "how", [moving, moved_and_reconciled_in_between, moved_and_lost]
)
def test_a_moved_stop_does_not_fail_honest_weeks(tmp_path, monkeypatch, how) -> None:
    go(tmp_path, monkeypatch, on(5, how))
    write_prices(tmp_path)
    passes(tmp_path)


@pytest.mark.parametrize("ratio", ["4", "0.25"])
def test_a_stop_moved_after_a_split_fails_nothing(tmp_path, monkeypatch, ratio) -> None:
    played(tmp_path, monkeypatch, carried, owner=moving, ratio=Decimal(ratio))
    passes(tmp_path)
