"""Orders nobody is asked about: paper only, on the owner's word, and never as a yes."""

import inspect
import json
import types
from pathlib import Path

import pytest
import yaml
from exec_fixtures import (
    LIMITS,
    arguments,
    build_world,
    environment,
    make_gateway,
    move_price,
    order,
    run,
)
from loop_fixtures import OPEN_LIMITS
from paper_weeks import FIRST, WEEKS, Weeks, judge, write_prices
from pydantic import ValidationError

from quantflux_exec import server as exec_server
from quantflux_exec.models import RiskLimits
from quantflux_exec.server import UNATTENDED, create_server
from quantflux_research.scorecard import render

ON = {"unattended_paper_orders": True}
ALLOWED = LIMITS.model_copy(update=ON)


def written(**fields) -> dict:
    return json.loads(LIMITS.model_dump_json()) | fields


# Never with live ------------------------------------------------------------------


def test_the_limits_cannot_hold_both() -> None:
    with pytest.raises(ValidationError, match="Only paper orders"):
        RiskLimits.model_validate(written(mode="live") | ON)


@pytest.mark.parametrize("value", ["true", "yes", 1, "on"])
def test_only_a_plain_true_turns_it_on(value) -> None:
    with pytest.raises(ValidationError):
        RiskLimits.model_validate(written(unattended_paper_orders=value))


def test_left_out_it_is_off() -> None:
    body = written()
    body.pop("unattended_paper_orders")
    assert RiskLimits.model_validate(body).unattended_paper_orders is False
    example = yaml.safe_load(Path("config/risk.example.yaml").read_text())
    assert example["unattended_paper_orders"] is False


@pytest.mark.parametrize("paper", [False, None, "true", 1])
def test_a_broker_not_proven_paper_refuses_the_start(tmp_path, paper) -> None:
    world = build_world(tmp_path)
    _, broker, clock, *_ = world
    broker.paper = paper
    make_gateway(tmp_path, broker, clock, limits=LIMITS)  # with a person: as before
    with pytest.raises(ValueError, match="not proven to be paper"):
        make_gateway(tmp_path, broker, clock, limits=ALLOWED)


def test_a_broker_that_says_nothing_refuses_the_start(tmp_path) -> None:
    world = build_world(tmp_path)
    clock = world[2]
    silent = types.SimpleNamespace(heed=lambda _: None, simulated=False)
    with pytest.raises(ValueError, match="not proven to be paper"):
        make_gateway(tmp_path, silent, clock, limits=ALLOWED)


def test_a_change_after_the_start_is_refused_too(tmp_path) -> None:
    """No check at the start is trusted later: each order asks again."""
    world = build_world(tmp_path)
    _, broker, clock, regime, _ = world
    gateway = make_gateway(tmp_path, broker, clock, limits=ALLOWED)
    report = gateway.check(gateway.propose(order(), "Why", [regime], "Exit"))
    text = gateway.confirmation_text(report)
    live = ALLOWED.model_copy(update={"mode": "live"})
    for name, value in (("limits", live), ("brokers", {})):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(gateway, name, value)
            with pytest.raises(ValueError, match="not proven to be paper"):
                gateway.execute(report, text, UNATTENDED)
    broker.paper = False
    with pytest.raises(ValueError, match="not proven to be paper"):
        gateway.execute(report, text, UNATTENDED)
    assert not broker.holdings and not list(gateway.ledger.events("confirmation"))


# Never by a model -----------------------------------------------------------------


def test_only_the_owners_file_turns_it_on(tmp_path, monkeypatch) -> None:
    environment(tmp_path, monkeypatch)
    for name in ("QUANTFLUX_EXEC_PAPER_AUTOCONFIRM", "UNATTENDED_PAPER_ORDERS"):
        monkeypatch.setenv(name, "1")
    assert not exec_server.gateway_from_environment().unattended
    (tmp_path / "risk.yaml").write_text(ALLOWED.model_dump_json())
    assert exec_server.gateway_from_environment().unattended


def test_no_tool_knows_of_it(tmp_path) -> None:
    world = build_world(tmp_path)

    async def journey(session, asked) -> None:
        for tool in (await session.list_tools()).tools:
            assert "unattended" not in json.dumps(tool.input_schema).lower(), tool.name

    run(world[0], journey)
    assert "environ" not in inspect.getsource(create_server)


def test_execute_takes_the_method_only_where_it_is_allowed(tmp_path) -> None:
    world = build_world(tmp_path)
    gateway, broker, _, regime, _ = world
    report = gateway.check(gateway.propose(order(), "Why", [regime], "Exit"))
    with pytest.raises(ValueError, match="do not allow"):
        gateway.execute(report, gateway.confirmation_text(report), UNATTENDED)
    assert not broker.holdings and not list(gateway.ledger.events("confirmation"))


# Everything else stays ------------------------------------------------------------


@pytest.mark.parametrize("stopped", ["gate", "second gate", "kill switch", None])
def test_only_the_question_goes(tmp_path, monkeypatch, stopped, mode: str) -> None:
    world = build_world(tmp_path)
    _, broker, clock, regime, _ = world
    gateway = make_gateway(tmp_path, broker, clock, limits=ALLOWED)
    asks = arguments(order(quantity=10_000 if stopped == "gate" else 1), regime)
    if stopped == "kill switch":
        gateway.kill("Synthetic")
    if stopped == "second gate":
        text = gateway.confirmation_text

        def moves(report):
            shown = text(report)
            move_price(broker, "50")
            return shown

        monkeypatch.setattr(gateway, "confirmation_text", moves)

    async def journey(session, asked) -> None:
        proposed = await session.call_tool("propose_order", asks)
        found = await session.call_tool(
            "place_order", {"proposal_id": proposed.structured_content["result"]}
        )
        assert found.structured_content["placed"] is (stopped is None)

    run(gateway, journey, mode=mode)
    assert bool(broker.holdings) is (stopped is None)
    answers = [event["payload"] for event in gateway.ledger.events("confirmation")]
    assert {answer["method"] for answer in answers} <= {UNATTENDED}
    checks = len(list(gateway.ledger.events("check")))
    assert checks >= (2 if stopped in (None, "second gate") else 1)


# The evidence ---------------------------------------------------------------------


def weeks(root, monkeypatch, started, sent):
    """Nine weeks whose one entry nobody confirmed, under the limits of each part."""
    play = Weeks.__new__(Weeks)
    play.limits = started
    play.__init__(root, monkeypatch)
    for day in WEEKS:
        play.morning(day)
        if day == FIRST:
            play.gateway.limits = sent
            size = int(98_000 / play.price)
            stop = (play.price / 2).quantize(play.price)
            asked = order(
                quantity=size, limit_price=play.price, attached_stop=round(stop, 2)
            )
            gateway = play.gateway
            proposal = gateway.propose(asked, "Why", [play.regime], "Exit")
            report = gateway.check(proposal)
            text = gateway.confirmation_text(report)
            assert gateway.execute(report, text, UNATTENDED).placed
    write_prices(root)
    return judge(root)


PERSON = Weeks.limits
NOBODY = PERSON.model_copy(update=ON)


def test_what_the_limits_allowed_passes_and_is_said(tmp_path, monkeypatch) -> None:
    card = weeks(tmp_path, monkeypatch, NOBODY, NOBODY)
    assert card.verdict == "passed", render(card)
    assert "Orders sent with nobody asked: 1, as the limits allowed." in render(card)
    assert "no person's confirmation" in render(card)


def test_what_they_did_not_allow_fails(tmp_path, monkeypatch) -> None:
    """The run started under limits that ask, whatever sent the order later."""
    card = weeks(tmp_path, monkeypatch, PERSON, NOBODY)
    assert card.verdict == "failed"
    assert any("no person's confirmation" in line for line in card.failures)


def test_limits_whose_text_was_changed_allow_nothing(tmp_path, monkeypatch) -> None:
    weeks(tmp_path, monkeypatch, PERSON, NOBODY)
    for path in (tmp_path / "ledger").rglob("start/*.json"):
        event = json.loads(path.read_text())
        limits = event["payload"]["limits"]
        limits["text"] = NOBODY.model_dump_json()
        path.write_text(json.dumps(event))
    assert judge(tmp_path).verdict == "failed"


def test_the_loops_limits_are_the_same_kind(tmp_path) -> None:
    world = build_world(tmp_path)
    assert make_gateway(tmp_path, world[1], world[2], limits=OPEN_LIMITS).unattended
