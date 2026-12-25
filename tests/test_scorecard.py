"""The scorecard on nine synthetic weeks: what passes, and each thing that must not.

Every case starts from a ledger the real gateway wrote. Either the weeks went wrong as
they were played, or one record is changed afterwards, as a bug or a lost file would.
"""

import json
import shutil
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import paper_weeks
import pytest
import yaml
from alpaca_fake import PRIVATE
from eval_fixtures import BUILD_ID
from exec_fixtures import ALIAS
from paper_weeks import (
    FIRST,
    LAST,
    PRICES,
    WEEKS,
    Weeks,
    at,
    judge,
    play,
    write_files,
    write_prices,
)

from quantflux_exec.broker import BrokerError
from quantflux_exec.reconcile import acknowledge
from quantflux_research import scorecard
from quantflux_research.scorecard import DAYS_NEEDED, render
from quantflux_research.tracking import Comparison

LEDGER = Path("ledger") / f"paper-{ALIAS}"


@pytest.fixture(scope="module")
def played(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("weeks")
    with pytest.MonkeyPatch.context() as patch:
        play(root, patch)
    write_prices(root)
    return root


@pytest.fixture
def lake(played, tmp_path) -> Path:
    """A copy of nine good weeks, to break one thing in."""
    return Path(shutil.copytree(played, tmp_path / "lake"))


def files(lake: Path, kind: str) -> list[Path]:
    return sorted((lake / LEDGER / kind).glob("*.json"))


def edit(path: Path, change: Callable[[dict], object]) -> None:
    event = json.loads(path.read_text())
    change(event["payload"])
    path.write_text(json.dumps(event))


def set_to(**fields) -> Callable[[dict], object]:
    return lambda payload: payload.update(fields)


def fails(lake: Path, text: str, **how) -> None:
    card = judge(lake, **how)
    assert card.verdict == "failed", render(card)
    assert any(text in line for line in card.failures), card.failures


def waits(lake: Path, text: str, **how) -> None:
    card = judge(lake, **how)
    assert card.verdict == "not yet", render(card)
    assert any(text in line for line in card.missing), card.missing


# Passing ------------------------------------------------------------------------


def test_nine_good_weeks_pass(lake) -> None:
    card = judge(lake)
    assert card.verdict == "passed", render(card)
    assert card.covered >= DAYS_NEEDED and card.unreconciled == ()
    assert card.evidence.orders == card.evidence.proven == 2  # an entry and its stop
    # Bought where the backtester buys, so the account is within its costs of it.
    assert abs(card.comparison.account - card.comparison.backtest.estimate) < 0.01
    text = render(card)
    assert not any(secret in text for secret in PRIVATE)


def test_it_changes_nothing_in_the_ledger(lake) -> None:
    def held() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in (lake / "ledger").rglob("*.json")}

    before = held()
    judge(lake)
    assert before and before == held()


# A gap in the chain is a bypass -----------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "why"),
    [
        ("proposal", "no proposal"),
        ("intent", "no mark that the gateway sent it"),
        ("confirmation", "no person's confirmation"),
        ("check", "no passed check behind the confirmation"),
        ("order", "no order of ours"),
    ],
)
def test_a_record_that_is_gone_is_a_gap(lake, kind, why) -> None:
    for path in files(lake, kind):
        path.unlink()
    fails(lake, why)


@pytest.mark.parametrize(
    ("kind", "which", "change", "why"),
    [
        ("confirmation", 0, set_to(confirmed=False), "no person's confirmation"),
        ("confirmation", 0, set_to(method="owner_env_paper"), "no person's"),
        ("confirmation", 0, set_to(shown=""), "no person's"),
        ("confirmation", 0, set_to(check_id="x"), "behind the confirmation"),
        ("check", 0, set_to(passed=False), "behind the confirmation"),
        ("check", -1, set_to(passed=False), "between the confirmation and the send"),
        ("check", -1, set_to(checks=[]), "between the confirmation and the send"),
        ("check", -1, set_to(checks=[{"status": "fail"}]), "between the confirmation"),
        ("check", -1, set_to(checks="?"), "cannot be read"),
        ("check", -1, set_to(proposal_id="x"), "between the confirmation"),
        ("order", 0, set_to(check_id="x"), "names another check"),
        ("order", 0, set_to(proposal_id=None), "no order of ours"),
        ("intent", 0, set_to(proposal_id="x"), "no mark that the gateway sent it"),
        ("proposal", 0, lambda p: p["order"].update(strategy_id="other"), "another st"),
        ("proposal", 0, lambda p: p["order"].update(quantity="-1"), "no proposal"),
    ],
)
def test_a_link_that_does_not_hold_is_a_gap(lake, kind, which, change, why) -> None:
    edit(files(lake, kind)[which], change)
    fails(lake, why)


def test_a_confirmation_after_the_send_is_a_gap(lake) -> None:
    (path,) = files(lake, "confirmation")
    event = json.loads(path.read_text())
    event["at"] = at(FIRST, 17).isoformat()
    path.write_text(json.dumps(event))
    fails(lake, "no person's confirmation before it was sent")


def test_one_confirmation_does_not_cover_two_orders(lake) -> None:
    (path,) = files(lake, "order")
    event = json.loads(path.read_text())
    event["id"] = path.stem[:-1] + ("0" if path.stem[-1] != "0" else "1")
    event["payload"]["broker_order_id"] = "a-second-order"
    path.with_name(f"{event['id']}.json").write_text(json.dumps(event))
    fails(lake, "used for more than one order")


def test_an_order_placed_by_hand_fails_even_once_acknowledged(
    tmp_path, monkeypatch
) -> None:
    weeks = play(tmp_path, monkeypatch, WEEKS[:-1])
    weeks.fake.add(limit_price="1")
    weeks.morning(LAST)
    write_prices(tmp_path)
    fails(tmp_path, "at the broker, and not sent by the gateway")
    waiting = json.loads(files(tmp_path, "reconciliation")[-1].read_text())["id"]
    acknowledge(weeks.ledger, waiting, "mine", weeks.clock())
    weeks.fake.orders.pop()
    assert weeks.reconcile()[0]
    fails(tmp_path, "at the broker, and not sent by the gateway")


@pytest.mark.parametrize(
    ("kind", "what", "ours", "why"),
    [
        ("missing_at_broker", "order", "10", "not at the broker"),
        ("quantity_mismatch", "ordered", "10", "quantity or state differs"),
        ("quantity_mismatch", "resting", "open", "a stop that should rest did not"),
        ("price_mismatch", "limit_price", "10", "its price differs"),
        ("unrecorded", "order", "x", "its record is missing here"),
        ("something new", "order", "x", "does not know"),
    ],
)
def test_every_finding_ever_made_counts(lake, kind, what, ours, why) -> None:
    finding = {"kind": kind, "what": what, "ledger": ours, "broker_order_id": "o-1"}
    finding["at_broker"] = "{}"
    edit(files(lake, "reconciliation")[3], set_to(findings=[finding]))
    fails(lake, why)


# Money and stops ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (set_to(cash="-1"), "had borrowed money"),
        (set_to(maintenance_requirement="9999999"), "a margin call"),
        (set_to(equity="0"), "a margin call"),
        (set_to(cash="50000"), "not what the recorded fills leave"),
        (set_to(without_stop={"ACME": "4"}), "without the stop it carried"),
    ],
)
def test_one_bad_reading_fails(lake, change, why) -> None:
    edit(files(lake, "reading")[20], change)
    fails(lake, why)


def test_a_loan_between_two_readings_shows_in_the_fills(lake) -> None:
    """Bought and sold again within the hour, for more than the account had."""
    (path,) = files(lake, "fill")
    for number, (quantity, fill_id) in enumerate((("9000", "a"), ("-9000", "b"))):
        event = json.loads(path.read_text())
        event["id"] = f"2026091015000000000{number}-" + "0" * 32
        event["at"] = (at(date(2026, 9, 10), 11, number)).isoformat()
        event["payload"] |= {
            "quantity": quantity,
            "fill_id": fill_id,
            "filled_at": event["at"],
        }
        path.with_name(f"{event['id']}.json").write_text(json.dumps(event))
    fails(lake, "cost more than the account's own cash")


def test_a_deposit_fails(tmp_path, monkeypatch) -> None:
    weeks = play(tmp_path, monkeypatch, WEEKS[:20])
    weeks.fake.cash += 5_000
    for day in WEEKS[20:]:
        weeks.morning(day)
    write_prices(tmp_path)
    fails(tmp_path, "not what the recorded fills leave")


def test_a_stop_that_went_missing_fails(tmp_path, monkeypatch) -> None:
    weeks = play(tmp_path, monkeypatch, WEEKS[:20])
    weeks.fake.end(weeks.fake.orders[1], "canceled")
    for day in WEEKS[20:]:
        weeks.morning(day)
    write_prices(tmp_path)
    fails(tmp_path, "held without the stop it carried")
    fails(tmp_path, "a stop that should rest did not")


# Against the backtest ---------------------------------------------------------------


def test_an_account_that_sat_in_cash_fails(tmp_path, monkeypatch) -> None:
    play(tmp_path, monkeypatch, share="0.02")
    write_prices(tmp_path)
    card = judge(tmp_path)
    # What it made lies inside the backtest's interval, which is why that is not enough.
    assert card.comparison.backtest.low < card.comparison.account
    fails(tmp_path, "allowed: 40% of an idle account's")


def test_an_account_far_from_the_backtest_fails(lake) -> None:
    """The backtest made far more on the same days than the account did."""
    rising = {day: PRICES[day] * (100 + n) / 100 for n, day in enumerate(WEEKS)}
    shutil.rmtree(lake / "builds")
    write_prices(lake, rising)
    fails(lake, "outside the backtest's interval")


def test_a_bad_day_cannot_go_missing(tmp_path, monkeypatch) -> None:
    """A 30% loss on a day with no reading after it still counts."""
    weeks = Weeks(tmp_path, monkeypatch)
    bad = WEEKS[25]
    for day in WEEKS:
        weeks.morning(day, reconcile=day not in (bad, WEEKS[26]))
        if day == FIRST:
            weeks.buy(int(99_000 / weeks.price))
        if day == bad:
            weeks.fake.cash -= 30_000
            weeks.ledger.append("fill", _loss(weeks), weeks.clock())
    write_prices(tmp_path)
    card = judge(tmp_path)
    assert card.unreconciled == (bad, WEEKS[26])
    assert card.comparison.account < -0.2
    assert card.verdict == "failed"
    assert any("outside the backtest" in line for line in card.failures)


def test_trading_on_until_it_looks_right_does_not_help(tmp_path, monkeypatch) -> None:
    """Idle for the first 40 days, then in step with the backtest for ever after."""
    found = scorecard._judged(
        *(tmp_path, None, "", {}, None),
        date(2026, 11, 3),
        _comparison(date(2026, 11, 3), 0.9),
    )
    assert "over all 40 days" in found[0][0]
    early = _comparison(date(2026, 11, 3), 0.9)
    monkeypatch.setattr(scorecard, "compare", lambda *_: early)
    late = _comparison(date(2027, 2, 1), 0.01)
    found, problems = scorecard._judged(tmp_path, None, "", {}, None, early.end, late)
    assert problems == [] and late.problems == ()
    (text,) = found
    assert "over the first 40 days, a tracking error of 90.0%" in text


def _comparison(end: date, error: float) -> Comparison:
    signal = {"feature": "momentum", "count": 1}
    zero = {"estimate": 0, "low": -1, "high": 1}
    idle = {"estimate": 0.2, "low": 0.1, "high": 0.3}
    fields = {"start": FIRST, "end": end, "days": 40, "signal": signal, "account": 0}
    fields |= {"backtest": zero, "tracking_error": error, "idle": idle}
    fields |= {"held": 40, "locked": 0, "undisturbed": 0}
    return Comparison.model_validate(fields)


def _loss(weeks: Weeks) -> dict:
    """A fill that explains the cash, so that only the return can give it away."""
    (event, *_) = weeks.ledger.events("fill")
    moment = weeks.clock.now.isoformat()
    changes = {"fill_id": "loss", "quantity": "1", "price": "30000"}
    return event["payload"] | changes | {"filled_at": moment}


# Not yet ----------------------------------------------------------------------------


def test_too_few_days_wait(tmp_path, monkeypatch) -> None:
    assert DAYS_NEEDED == 40  # the spec's eight weeks
    play(tmp_path, monkeypatch, WEEKS[:40])
    write_prices(tmp_path)
    # The last day's close is known only from the next day's reading.
    waits(tmp_path, "39 of 40 trading days", now=at(WEEKS[39], 12))


def test_the_fortieth_day_is_enough(tmp_path, monkeypatch) -> None:
    play(tmp_path, monkeypatch, WEEKS[:41])
    write_prices(tmp_path)
    card = judge(tmp_path, now=at(WEEKS[40], 12))
    assert (card.verdict, card.covered) == ("passed", 40), render(card)


def test_a_day_with_a_reading_and_no_reconciliation_does_not_count(lake) -> None:
    """The gateway looks at the stops too, when it finds some missing."""
    before = judge(lake)
    for path in files(lake, "reconciliation")[5:15]:
        path.unlink()
    card = judge(lake)
    assert card.covered == before.covered - 10
    waits(lake, f"{card.covered} of 40 trading days")


def test_the_comparison_spans_every_day_of_a_gap(tmp_path, monkeypatch) -> None:
    """The price jumps on the second of three days nobody reconciled. The backtest made
    that jump as well, so the account still follows it."""
    jumped = {
        d: p * (Decimal("1.2") if d >= WEEKS[21] else 1) for d, p in PRICES.items()
    }
    rounded = {day: price.quantize(Decimal("0.01")) for day, price in jumped.items()}
    monkeypatch.setattr(paper_weeks, "PRICES", rounded)
    weeks = Weeks(tmp_path, monkeypatch)
    for number, day in enumerate(WEEKS):
        weeks.morning(day, reconcile=number not in (20, 21, 22))
        if day == FIRST:
            weeks.buy(int(99_000 / weeks.price))
    write_prices(tmp_path)
    card = judge(tmp_path)
    assert card.verdict == "passed", render(card)
    assert card.comparison.backtest.estimate > 0.15


def test_days_without_a_reconciliation_do_not_count(tmp_path, monkeypatch) -> None:
    weeks = Weeks(tmp_path, monkeypatch)
    for number, day in enumerate(WEEKS):
        weeks.morning(day, reconcile=number % 4 != 1)
        if day == FIRST:
            weeks.buy(int(99_000 / weeks.price))
    write_prices(tmp_path)
    card = judge(tmp_path)
    assert len(card.unreconciled) == len(WEEKS[1::4])
    waits(tmp_path, "trading days are covered")


def test_an_empty_account_waits(tmp_path, monkeypatch) -> None:
    write_files(tmp_path)
    waits(tmp_path, "no order has filled")
    weeks = Weeks(tmp_path, monkeypatch)
    weeks.morning(FIRST)
    waits(tmp_path, "no order has filled")


KINDS = (
    "proposal check confirmation intent order fill reading reconciliation start"
).split()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("body", [b"{", b"[]", b'{"id": 1}', b"\xff"])
def test_a_file_that_cannot_be_read_never_passes(lake, kind, body) -> None:
    files(lake, kind)[-1].write_bytes(body)
    card = judge(lake)
    assert card.verdict != "passed"
    assert any(f"{kind}/" in line for line in card.missing), card.missing


def test_a_record_from_the_future_is_not_believed(lake) -> None:
    waits(lake, "cannot be read", now=at(WEEKS[42], 12))


def test_a_ledger_nobody_reconciled_lately_waits(lake) -> None:
    waits(lake, "nothing was reconciled since", now=at(LAST + timedelta(days=5), 12))


def test_an_order_after_the_last_reconciliation_waits(tmp_path, monkeypatch) -> None:
    weeks = play(tmp_path, monkeypatch)
    weeks.price = weeks.price - 1
    weeks.buy(1)  # rests below the market
    write_prices(tmp_path)
    waits(tmp_path, "newer than the last reconciliation", now=at(LAST, 17))


def test_a_lost_order_waits_until_it_is_settled(tmp_path, monkeypatch) -> None:
    weeks = play(tmp_path, monkeypatch, WEEKS[:-2])
    weeks.fake.fail("POST", "/v2/orders", httpx.ReadTimeout, after=True)
    weeks.fake.fail("GET", "/v2/orders:by_client_order_id", 404, times=5)
    with pytest.raises(BrokerError):
        weeks.buy(1, limit_price=weeks.price)
    write_prices(tmp_path)
    waits(tmp_path, "the outcome of proposal", now=at(WEEKS[-3], 17))
    weeks.fake.faults.clear()
    weeks.clock.now += timedelta(minutes=5)
    assert weeks.reconcile()[0]
    for day in WEEKS[-2:]:
        weeks.morning(day)
    card = judge(tmp_path)
    # Found, recorded, and with a whole chain: no bypass.
    assert card.verdict == "passed", render(card)
    assert (card.evidence.lost, card.evidence.found) == (1, 1)


def test_two_closes_that_disagree_wait(lake) -> None:
    last = json.loads(files(lake, "reading")[-1].read_text())
    last["id"] = last["id"][:-1] + ("0" if last["id"][-1] != "0" else "1")
    last["payload"]["day_start_equity"] = "100001"
    path = lake / LEDGER / "reading" / f"{last['id']}.json"
    path.write_text(json.dumps(last))
    waits(lake, "two readings give its close differently")


def test_an_account_already_trading_before_the_first_reading_fails(lake) -> None:
    for path in files(lake, "reading")[:4]:
        path.unlink()
    card = judge(lake)
    assert card.verdict == "failed"
    assert "there is no reading from before the first fill" in card.missing


def test_missing_prices_wait(lake) -> None:
    shutil.rmtree(lake / "builds")
    waits(lake, "no comparison with the backtest")


def test_a_broken_warehouse_waits(lake) -> None:
    (lake / "builds" / BUILD_ID / "warehouse.duckdb").write_bytes(b"not a database")
    waits(lake, "no comparison with the backtest")


def test_paper_days_inside_the_strategys_own_windows_wait(lake) -> None:
    path = lake / "strategies" / "swing.yaml"
    body = yaml.safe_load(path.read_text())
    body["research"]["split"]["sealed"]["end"] = LAST
    path.write_text(yaml.safe_dump(body))
    waits(lake, "The strategy's own windows run to")


# The strategy file --------------------------------------------------------------------


def test_another_strategy_file_now_waits(lake) -> None:
    with (lake / "strategies" / "swing.yaml").open("a") as file:
        file.write("# a comment\n")
    waits(lake, "the strategy file is not the one that was traded")


def test_a_strategy_changed_halfway_fails(tmp_path, monkeypatch) -> None:
    weeks = play(tmp_path, monkeypatch, WEEKS[:20])
    write_files(tmp_path, rebalance="daily")
    weeks.start()
    for day in WEEKS[20:]:
        weeks.morning(day)
    write_prices(tmp_path)
    fails(tmp_path, "started with another strategy file")


def test_no_record_of_a_start_waits(lake) -> None:
    for path in files(lake, "start"):
        path.unlink()
    waits(lake, "no record of the strategy the gateway started with")


def test_new_limits_are_told(tmp_path, monkeypatch) -> None:
    weeks = play(tmp_path, monkeypatch)
    changed = {"crypto_max_pct": Decimal(1)}
    weeks.limits = weeks.limits.model_copy(update=changed)
    weeks.start()
    write_prices(tmp_path)
    card = judge(tmp_path)
    assert card.verdict == "passed"
    assert card.notes == ("the limits changed after the first order (1 times)",)


def test_the_measured_threshold_and_what_cannot_be_judged() -> None:
    """40% of an idle account's 10%, and a position on half of the 40 days."""
    end = date(2026, 11, 3)
    assert _comparison(end, 0.0399).problems == ()
    assert len(_comparison(end, 0.0401).problems) == 1
    for held, judged in ((19, False), (20, True)):
        found = _comparison(end, 0.9).model_copy(update={"held": held})
        assert (found.can_judge, len(found.problems)) == (judged, int(judged))
