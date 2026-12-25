"""The gateway end to end over MCP, on the simulated broker."""

import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from exec_fixtures import (
    ALIAS,
    EXIT_PLAN,
    LIMITS,
    LIVE,
    NOW,
    QUOTES,
    STRATEGY,
    THESIS,
    YES,
    admin,
    arguments,
    build_world,
    environment,
    leg,
    order,
    place,
    refusals,
    result_file,
    run,
)
from mcp.types import ElicitResult

from quantflux_exec import server as exec_server
from quantflux_exec.admin import clear_kill_switch
from quantflux_exec.broker import SimBroker
from quantflux_exec.ledger import KINDS, Ledger
from quantflux_exec.redact import REDACTED, redact
from quantflux_exec.server import Gateway


@pytest.fixture
def world(tmp_path: Path):
    return build_world(tmp_path)


def test_confirmed_order_is_placed_once_and_fully_audited(world) -> None:
    gateway, broker, _, regime, _ = world

    async def journey(session, asked) -> None:
        tools = {tool.name for tool in (await session.list_tools()).tools}
        assert tools == {
            "get_portfolio",
            "propose_order",
            "check_order",
            "place_order",
            "cancel_order",
            "kill_switch",
        }
        proposed = await session.call_tool("propose_order", arguments(order(), regime))
        assert not proposed.isError
        proposal_id = proposed.structuredContent["result"]
        assert broker.holdings == {}

        report = await session.call_tool("check_order", {"proposal_id": proposal_id})
        assert report.structuredContent["passed"] is True
        assert report.structuredContent["route"] == "alpaca"
        assert Decimal(report.structuredContent["max_loss"]) == 1000
        assert broker.holdings == {}

        placed = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert placed.structuredContent["placed"] is True
        assert placed.structuredContent["status"] == "filled"
        assert broker.holdings["ACME"].quantity == 10
        (text,) = asked
        for shown in (
            "PAPER",
            "broker: alpaca",
            "max loss: 1000",
            f"account alias: {ALIAS}",
            "underlying: ACME",
            "quantity: 10",
            "limit price: 100",
            "leg 1: buy to open 1 x stock",
            THESIS,
            EXIT_PLAN,
            regime,
        ):
            assert shown in text

        again = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert again.structuredContent["placed"] is False
        assert broker.holdings["ACME"].quantity == 10
        assert len(asked) == 1

        book = await session.call_tool("get_portfolio")
        assert book.structuredContent["positions"][0]["account_alias"] == ALIAS

    run(gateway, journey, YES)
    ledger = gateway.ledger
    (placed,) = ledger.events("order")
    (confirmation,) = ledger.events("confirmation")
    (proposal,) = ledger.events("proposal")
    (fill,) = ledger.events("fill")
    assert placed["payload"]["proposal_id"] == proposal["id"]
    assert placed["payload"]["confirmation_id"] == confirmation["id"]
    assert confirmation["payload"]["method"] == "elicitation"
    assert ledger.read("check", placed["payload"]["check_id"])["payload"]["passed"]
    assert fill["payload"]["quantity"] == "10"
    assert len(list(ledger.events("check"))) == 3
    assert all(
        event["payload"]["limits_sha256"] == "0" * 64
        for event in ledger.events("check")
    )


@pytest.mark.parametrize(
    "answer",
    [
        ElicitResult(action="accept", content={"place_it": False}),
        ElicitResult(action="decline"),
        ElicitResult(action="cancel"),
    ],
)
def test_unconfirmed_order_is_not_placed(world, answer) -> None:
    gateway, broker, _, regime, _ = world

    async def journey(session, asked) -> None:
        proposed = await session.call_tool("propose_order", arguments(order(), regime))
        placed = await session.call_tool(
            "place_order", {"proposal_id": proposed.structuredContent["result"]}
        )
        assert placed.structuredContent["placed"] is False
        assert len(asked) == 1

    run(gateway, journey, answer)
    assert broker.holdings == {}
    assert list(gateway.ledger.events("order")) == []
    (confirmation,) = gateway.ledger.events("confirmation")
    assert confirmation["payload"]["confirmed"] is False


def test_client_that_cannot_ask_is_refused(world) -> None:
    gateway, broker, _, regime, _ = world

    async def journey(session, asked) -> None:
        proposed = await session.call_tool("propose_order", arguments(order(), regime))
        proposal = {"proposal_id": proposed.structuredContent["result"]}
        refused = await session.call_tool("place_order", proposal)
        assert refused.isError
        assert broker.holdings == {}

        gateway.limits = LIMITS.model_copy(update={"unattended_paper_orders": True})
        placed = await session.call_tool("place_order", proposal)
        assert placed.structuredContent["placed"] is True

    run(gateway, journey)
    (confirmation,) = gateway.ledger.events("confirmation")
    assert confirmation["payload"]["method"] == exec_server.UNATTENDED


def test_gate_failure_is_refused_without_asking(world) -> None:
    gateway, broker, _, regime, _ = world

    async def journey(session, asked) -> None:
        too_big = arguments(order(quantity=500), regime)
        proposed = await session.call_tool("propose_order", too_big)
        placed = await session.call_tool(
            "place_order", {"proposal_id": proposed.structuredContent["result"]}
        )
        assert placed.structuredContent["placed"] is False
        failed = {
            check["name"]
            for check in placed.structuredContent["report"]["checks"]
            if check["status"] == "fail"
        }
        assert failed == {"position_size"}
        assert asked == []

    run(gateway, journey, YES)
    assert broker.holdings == {}


def test_proposals_must_cite_recorded_research(world) -> None:
    gateway, _, _, regime, root = world
    with pytest.raises(ValueError, match="at least one"):
        gateway.propose(order(), THESIS, [], EXIT_PLAN)
    with pytest.raises(ValueError, match="not in the ledger"):
        gateway.propose(order(), THESIS, ["a" * 64], EXIT_PLAN)
    with pytest.raises(ValueError, match="64 hex"):
        gateway.propose(order(), THESIS, ["../risk"], EXIT_PLAN)
    with pytest.raises(ValueError, match="Duplicate"):
        gateway.propose(order(), THESIS, [regime, regime], EXIT_PLAN)
    with pytest.raises(ValueError, match="thesis and an exit plan"):
        gateway.propose(order(), " ", [regime], EXIT_PLAN)
    with pytest.raises(ValueError, match="over 500"):
        gateway.propose(order(), "x" * 501, [regime], EXIT_PLAN)
    malformed = hashlib.sha256(b"[]").hexdigest()
    (root / "results" / f"{malformed}.json").write_bytes(b"[]")
    with pytest.raises(ValueError, match="malformed"):
        gateway.propose(order(), THESIS, [malformed], EXIT_PLAN)
    (root / "results" / ("b" * 64 + ".json")).write_bytes(b'{"tool": "x"}')
    with pytest.raises(ValueError, match="does not match"):
        gateway.propose(order(), THESIS, ["b" * 64], EXIT_PLAN)
    with pytest.raises(ValueError, match="Unknown proposal"):
        gateway.check("20260304150000000000-" + "0" * 32)
    assert list(gateway.ledger.events("proposal")) == []


def test_entry_without_a_regime_result_fails_closed(world) -> None:
    gateway, _, _, _, root = world
    other = result_file(root, "get_fundamentals", {"rows": []})
    report = gateway.check(gateway.propose(order(), THESIS, [other], EXIT_PLAN))
    failed = {check.name for check in report.checks if check.status == "fail"}
    assert failed == {"data_freshness", "regime"}


def test_stale_proposal_and_changed_state_are_refused(world) -> None:
    gateway, broker, clock, regime, _ = world
    proposal_id = gateway.propose(order(), THESIS, [regime], EXIT_PLAN)
    report = gateway.check(proposal_id)
    text = gateway.confirmation_text(report)
    assert gateway.ready(proposal_id) is None

    broker.market["ACME"] = QUOTES["ACME"].model_copy(update={"price": Decimal(120)})
    refused = gateway.execute(report, text, "elicitation")
    assert refused.placed is False
    assert "no longer passes" in refused.reason
    assert broker.holdings == {}
    assert list(gateway.ledger.events("intent")) == []

    clock.now += timedelta(seconds=901)
    assert "expired" in gateway.ready(proposal_id).reason


def test_one_proposal_reaches_the_broker_once(world) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = gateway.propose(order(), THESIS, [regime], EXIT_PLAN)
    report = gateway.check(proposal_id)
    text = gateway.confirmation_text(report)
    assert gateway.execute(report, text, "elicitation").placed is True
    assert gateway.execute(report, text, "elicitation").placed is False
    assert "already sent" in gateway.ready(proposal_id).reason
    assert broker.holdings["ACME"].quantity == 10
    assert len(list(gateway.ledger.events("order"))) == 1


def test_broker_error_is_recorded(world) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = gateway.propose(order(), THESIS, [regime], EXIT_PLAN)
    report = gateway.check(proposal_id)

    def fail(*_):
        raise RuntimeError("synthetic outage")

    broker.submit = fail
    with pytest.raises(RuntimeError):
        gateway.execute(report, gateway.confirmation_text(report), "elicitation")
    (placed,) = gateway.ledger.events("order")
    assert placed["payload"]["status"] == "error"
    assert "already sent" in gateway.ready(proposal_id).reason


def test_open_order_cancel_and_kill_switch(world) -> None:
    gateway, broker, _, regime, _ = world
    resting = order(limit_price="99.5")
    report = gateway.check(gateway.propose(resting, THESIS, [regime], EXIT_PLAN))
    placed = gateway.execute(report, gateway.confirmation_text(report), "elicitation")
    assert placed.status == "open"
    assert gateway.cancel(placed.broker_order_id) is True
    assert gateway.cancel(placed.broker_order_id) is False
    with pytest.raises(ValueError):
        gateway.cancel("sim-999")

    report = gateway.check(gateway.propose(resting, THESIS, [regime], EXIT_PLAN))
    gateway.execute(report, gateway.confirmation_text(report), "elicitation")
    assert len(broker.open_orders) == 1

    async def journey(session, asked) -> None:
        result = await session.call_tool("kill_switch", {"reason": "test"})
        assert "Cancelled 1" in result.content[0].text

    run(gateway, journey)
    assert broker.open_orders == {}
    blocked = gateway.check(gateway.propose(order(), THESIS, [regime], EXIT_PLAN))
    assert not blocked.passed

    with pytest.raises(ValueError):
        clear_kill_switch(gateway.ledger, " ", gateway.clock())
    clear_kill_switch(gateway.ledger, "reviewed", gateway.clock())
    with pytest.raises(ValueError):
        clear_kill_switch(gateway.ledger, "again", gateway.clock())
    assert gateway.check(gateway.propose(order(), THESIS, [regime], EXIT_PLAN)).passed


def test_the_owner_clears_a_switch_that_outlives_a_restart(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    regime = environment(tmp_path, monkeypatch)
    clear = ("clear-kill-switch", "--reason")
    exit_order = order(leg("sell"), purpose="exit")
    flatten = order(leg("sell"), purpose="flatten", order_type="market")

    def blocked_on_a_new_run() -> None:
        restarted = exec_server.gateway_from_environment()
        assert restarted.ledger.root != gateway.ledger.root
        assert refusals(restarted, regime, order()) == {"kill_switch"}
        # A position the account still holds can be closed.
        restarted.brokers["alpaca"].submit(order(), "held", date(2026, 2, 2))
        for closing in (exit_order, flatten):
            assert refusals(restarted, regime, closing) == set()

    # An operator turns it on.
    gateway = exec_server.gateway_from_environment()
    gateway.kill("operator")
    blocked_on_a_new_run()
    assert admin(monkeypatch, *clear, " ") == 1
    assert refusals(gateway, regime, order()) == {"kill_switch"}
    assert admin(monkeypatch, *clear, "reviewed") == 0
    assert refusals(gateway, regime, order()) == set()
    assert refusals(exec_server.gateway_from_environment(), regime, order()) == set()
    capsys.readouterr()
    assert admin(monkeypatch, *clear, "again") == 1
    assert "The kill switch is not on" in capsys.readouterr().err

    # The drawdown check turns it on.
    gateway = exec_server.gateway_from_environment()
    gateway.portfolio()
    gateway.brokers["alpaca"].cash = Decimal(89_000)
    assert "drawdown" in refusals(gateway, regime, order())
    blocked_on_a_new_run()
    assert admin(monkeypatch, *clear, "reviewed") == 0
    assert refusals(exec_server.gateway_from_environment(), regime, order()) == set()


def test_only_the_kill_switch_is_shared_between_runs(tmp_path: Path) -> None:
    shared = Ledger(tmp_path)
    first = Ledger(tmp_path, namespace="sim-a")
    second = Ledger(tmp_path, namespace="sim-b")
    for kind in KINDS:
        event_id = first.append(kind, {"on": True}, NOW)
        seen = kind == "kill_switch"
        for other in (shared, second):
            assert (other.read(kind, event_id) is not None) is seen
            assert bool(list(other.events(kind))) is seen
        root = tmp_path / "ledger"
        folder = root / kind if seen else root / "sim-a" / kind
        assert (folder / f"{event_id}.json").is_file()
    assert second.kill_switch_on()


def test_drawdown_trips_the_kill_switch(world) -> None:
    gateway, broker, _, regime, _ = world
    gateway.portfolio()
    broker.cash = Decimal(89_000)
    report = gateway.check(gateway.propose(order(), THESIS, [regime], EXIT_PLAN))
    assert not report.passed
    assert gateway.ledger.kill_switch_on()
    assert len(list(gateway.ledger.events("kill_switch"))) == 1
    gateway.check(report.proposal_id)
    assert len(list(gateway.ledger.events("kill_switch"))) == 1


def test_round_trip_counts_day_trade_and_loss_sale(world) -> None:
    gateway, broker, clock, regime, _ = world

    place(gateway, regime, order())
    broker.market["ACME"] = QUOTES["ACME"].model_copy(update={"price": Decimal(99)})
    place(gateway, regime, order(leg("sell"), purpose="exit", limit_price=99))
    assert broker.holdings == {}
    assert broker.cash == 99_990
    today = NOW.date()
    assert broker.day_trades_5d(today) == 1
    assert [sale.underlying for sale in broker.loss_sales(today)] == ["ACME"]
    rebuy = order(limit_price=99)
    assert refusals(gateway, regime, rebuy) == {"wash_sale", "cooldown"}
    clock.now += timedelta(minutes=10)
    assert refusals(gateway, regime, rebuy) == {"wash_sale"}

    short = order(leg("sell"), quantity=10, limit_price=99, attached_stop=104)
    assert place(gateway, regime, short).status == "filled"
    assert broker.book(ALIAS, today).maintenance_requirement == 297
    assert broker.submit(order(underlying="OTHER"), "x", today).status == "rejected"


def test_gateway_refuses_live_mode_and_mismatched_brokers(tmp_path: Path) -> None:
    for limits, brokers in [(LIVE, {}), (LIMITS, {})]:
        with pytest.raises(ValueError):
            Gateway(
                limits=limits,
                limits_sha256="",
                strategies={},
                brokers=brokers,
                ledger=Ledger(tmp_path),
                results_dir=tmp_path,
            )


def test_ledger_is_append_only_and_strips_account_numbers(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path, {"5QF12345": ALIAS})
    event_id = ledger.append(
        "order",
        {
            "account_alias": ALIAS,
            "account_number": "5QF12345",
            "note": "sent from 5QF12345",
            "nested": [{"rhs_account_number": 987654321, "is_account_open": True}],
        },
        NOW,
    )
    stored = (tmp_path / "ledger" / "order" / f"{event_id}.json").read_text()
    assert "5QF12345" not in stored and "987654321" not in stored
    payload = ledger.read("order", event_id)["payload"]
    assert payload["account_alias"] == payload["account_number"] == ALIAS
    assert payload["note"] == f"sent from {ALIAS}"
    assert payload["nested"] == [
        {"rhs_account_number": REDACTED, "is_account_open": True}
    ]

    with pytest.raises(ValueError, match="already exists"):
        ledger.append("order", {}, NOW, event_id=event_id)
    assert ledger.read("order", event_id)["payload"] == payload
    assert ledger.read("order", "20260304150000000000-" + "0" * 32) is None
    for call in (
        lambda: ledger.append("unknown", {}, NOW),
        lambda: ledger.append("order", {}, NOW.replace(tzinfo=None)),
        lambda: ledger.append("order", {}, NOW, event_id="../escape"),
        lambda: ledger.read("order", "../escape"),
        lambda: list(ledger.events("unknown")),
    ):
        with pytest.raises(ValueError):
            call()
    assert redact({"account": None, "text": "plain"}) == {
        "account": None,
        "text": "plain",
    }


def test_exec_package_does_not_import_research() -> None:
    source = Path(exec_server.__file__).parent
    assert all(
        "quantflux_research"
        not in path.read_text().replace('"""', "", 1).split('"""')[-1]
        for path in source.glob("*.py")
    )


def test_gateway_from_environment(tmp_path: Path, monkeypatch) -> None:
    risk = tmp_path / "risk.yaml"
    risk.write_text(LIMITS.model_dump_json())
    (tmp_path / "strategies").mkdir()
    (tmp_path / "strategies" / "swing.yaml").write_text(STRATEGY.model_dump_json())
    state = tmp_path / "sim.json"
    state.write_text(
        json.dumps(
            {
                "cash": "1000",
                "quotes": {"ACME": {"price": "100", "as_of": NOW.isoformat()}},
                "borrow": {"ACME": {"shortable": True, "easy_to_borrow": False}},
            }
        )
    )
    monkeypatch.setenv("QUANTFLUX_LAKE", str(tmp_path / "lake"))
    monkeypatch.setenv("QUANTFLUX_RISK_CONFIG", str(risk))
    monkeypatch.setenv("QUANTFLUX_STRATEGIES", str(tmp_path / "strategies"))
    monkeypatch.delenv("QUANTFLUX_SIM_STATE", raising=False)
    with pytest.raises(ValueError):
        exec_server.gateway_from_environment()
    monkeypatch.setenv("QUANTFLUX_SIM_STATE", str(state))
    gateway = exec_server.gateway_from_environment()
    again = exec_server.gateway_from_environment()
    assert gateway.ledger.root != again.ledger.root
    assert gateway.ledger.root.parent == tmp_path / "lake" / "ledger"
    assert gateway.limits_sha256 == hashlib.sha256(risk.read_bytes()).hexdigest()
    assert gateway.portfolio().equity == 1000
    (tmp_path / "strategies" / "other.yaml").write_text(STRATEGY.model_dump_json())
    with pytest.raises(ValueError):
        exec_server.gateway_from_environment()


def test_tampered_research_result_breaks_its_proposal(world) -> None:
    gateway, _, _, regime, root = world
    proposal_id = gateway.propose(order(), THESIS, [regime], EXIT_PLAN)
    path = root / "results" / f"{regime}.json"
    path.write_bytes(path.read_bytes().replace(b"calm", b"CALM"))
    with pytest.raises(ValueError, match="does not match"):
        gateway.check(proposal_id)


def test_mcp_callers_cannot_choose_the_runner_budget(world) -> None:
    gateway, broker, _, regime, _ = world

    async def journey(session, asked) -> None:
        runner = arguments(order(source="runner"), regime)
        refused = await session.call_tool("propose_order", runner)
        assert refused.isError
        assert "llm source" in refused.content[0].text

    run(gateway, journey, YES)
    assert list(gateway.ledger.events("proposal")) == []
    with pytest.raises(ValueError, match="lane"):
        gateway.propose(order(source="runner"), THESIS, [regime], EXIT_PLAN)
    with pytest.raises(ValueError, match="lane"):
        gateway.propose(order(), THESIS, [regime], EXIT_PLAN, runner=True)
    gateway.propose(order(source="runner"), THESIS, [regime], EXIT_PLAN, runner=True)


def test_proposal_that_expires_during_confirmation_is_not_sent(world) -> None:
    gateway, broker, clock, regime, _ = world
    proposal_id = gateway.propose(order(), THESIS, [regime], EXIT_PLAN)
    report = gateway.check(proposal_id)
    assert gateway.ready(proposal_id) is None
    clock.now += timedelta(seconds=900)
    broker.market["ACME"] = QUOTES["ACME"].model_copy(update={"as_of": clock.now})
    refused = gateway.execute(report, gateway.confirmation_text(report), "elicitation")
    assert refused.placed is False
    assert "expired" in refused.reason
    assert broker.holdings == {}
    assert list(gateway.ledger.events("intent")) == []
    assert list(gateway.ledger.events("order")) == []


def test_short_rests_a_protective_stop_that_triggers(world) -> None:
    gateway, broker, _, regime, _ = world
    short = order(leg("sell"), quantity=10, limit_price=100, attached_stop=104)
    placed = place(gateway, regime, short)
    assert placed.status == "filled"
    (stop_id,) = broker.protective
    assert stop_id == f"{placed.broker_order_id}-stop"
    assert broker.open_orders[stop_id].stop_price == 104

    assert gateway.kill("test") == 0
    assert stop_id in broker.open_orders
    with pytest.raises(ValueError, match="protective"):
        gateway.cancel(stop_id)

    today = NOW.date()
    broker.set_quote(
        "ACME", QUOTES["ACME"].model_copy(update={"price": Decimal(103)}), today
    )
    assert broker.holdings["ACME"].quantity == -10
    broker.set_quote(
        "ACME", QUOTES["ACME"].model_copy(update={"price": Decimal(105)}), today
    )
    assert broker.holdings == {}
    assert broker.open_orders == {}

    gateway.portfolio()
    fills = list(gateway.ledger.events("fill"))
    assert [f["payload"]["broker_order_id"] for f in fills] == [
        placed.broker_order_id,
        stop_id,
    ]
    assert {f["payload"]["proposal_id"] for f in fills} == {placed.proposal_id}
    assert gateway.sync_fills() == 0


def test_closing_a_position_retires_its_stop_and_resting_orders_fill(world) -> None:
    gateway, broker, _, regime, _ = world
    entry = order(quantity=10, limit_price="99.5", attached_stop=95)
    placed = place(gateway, regime, entry)
    assert placed.status == "open"
    assert broker.protective == set()
    today = NOW.date()
    broker.set_quote(
        "ACME", QUOTES["ACME"].model_copy(update={"price": Decimal("99.4")}), today
    )
    assert broker.holdings["ACME"].quantity == 10
    assert len(broker.protective) == 1

    place(gateway, regime, order(leg("sell"), purpose="exit", limit_price="99.4"))
    assert broker.holdings == {}
    assert broker.open_orders == {} and broker.protective == set()
    assert len(list(gateway.ledger.events("fill"))) == 2

    unplaced = order(underlying="ACME", limit_price=1)
    resting = broker.submit(unplaced, "outside", today)
    broker.cancel(resting.broker_order_id)
    stop_entry = order(leg("sell"), quantity=1, limit_price=200, attached_stop=210)
    pending = broker.submit(stop_entry, "outside", today)
    assert broker.cancel(pending.broker_order_id)
    assert broker.stops_for == {}


def test_simulator_runs_never_share_order_ids_or_ledgers(tmp_path: Path) -> None:
    first, second = SimBroker(Decimal(1)), SimBroker(Decimal(1))
    assert first.run_id != second.run_id
    assert Ledger(tmp_path, namespace="sim-a").root != Ledger(tmp_path).root
    with pytest.raises(ValueError):
        Ledger(tmp_path, namespace="../escape")
