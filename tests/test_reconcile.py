"""Reconciliation: the comparison, its records, and the gate that waits on them."""

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from exec_fixtures import (
    LIMITS,
    NOW,
    TODAY,
    YES,
    admin,
    arguments,
    contract,
    environment,
    leg,
    make_gateway,
    move_price,
    order,
    place,
    refusals,
    run,
)

from quantflux_exec.broker import SIM_HISTORY, Fill, OrderRecord, SimBroker, SimHistory
from quantflux_exec.history import LedgerFill, PlacedOrder
from quantflux_exec.models import order_quantities
from quantflux_exec.reconcile import (
    BrokerSide,
    LedgerSide,
    acknowledge,
    reconcile,
    reconciliation_state,
    run_reconciliation,
)
from quantflux_exec.server import gateway_from_environment

EXIT = order(leg("sell"), purpose="exit")
OUTSIDE = order(quantity=3)


def sent(order_id: str | None, an_order=None, **fields) -> PlacedOrder:
    defaults = {
        "proposal_id": "p-1",
        "broker": "alpaca",
        "status": "open",
        "broker_order_id": order_id,
        "stop_order_id": None,
        "recorded_at": NOW,
        "order": an_order or order(),
    }
    return PlacedOrder(**(defaults | fields))


def held(order_id: str, an_order=None, **fields) -> OrderRecord:
    an_order = an_order or order()
    defaults = {
        "broker_order_id": order_id,
        "client_order_id": "p-1",
        "status": "open",
        "quantities": order_quantities(an_order),
        "limit_price": an_order.limit_price,
        "stop_price": an_order.stop_price,
        "submitted_at": NOW,
    }
    return OrderRecord(**(defaults | fields))


def filled(order_id: str = "a", quantity: int = 10, price: int = 100, **fields) -> Fill:
    defaults = {
        "fill_id": f"{order_id}-fill",
        "broker_order_id": order_id,
        "instrument": "ACME",
        "quantity": Decimal(quantity),
        "price": Decimal(price),
        "filled_at": NOW,
    }
    return Fill(**(defaults | fields))


def recorded(fill: Fill, broker: str = "alpaca", at=NOW) -> LedgerFill:
    return LedgerFill(**fill.model_dump(), broker=broker, recorded_at=at)


def compare(orders=(), fills=(), records=(), executions=(), sent_ids=("p-1",)):
    """The matched IDs and (kind, order, what) of each finding."""
    result = reconcile(
        LedgerSide(
            orders=tuple(orders),
            fills=tuple(recorded(fill) for fill in fills),
            sent=frozenset(sent_ids),
        ),
        {"alpaca": BrokerSide(orders=tuple(records), fills=tuple(executions))},
        NOW,
    )
    return result.matched, [
        (item.kind, item.broker_order_id, item.what) for item in result.findings
    ]


def test_both_sides_agree() -> None:
    assert compare() == ((), [])
    assert compare([sent("a")], [], [held("a")]) == (("a",), [])
    done = held("a", status="filled")
    assert compare([sent("a")], [filled()], [done], [filled()]) == (("a",), [])
    spread = order(
        leg(option=contract(100)),
        leg("sell", option=contract(110), ratio=2),
        limit_price="1.50",
    )
    same = held("a", spread, limit_price=Decimal("1.5"))
    assert compare([sent("a", spread)], [], [same]) == (("a",), [])


def test_an_order_we_never_placed_is_unknown() -> None:
    for client_order_id in (None, "manual-1"):
        record = held("x", client_order_id=client_order_id)
        assert compare([sent("a")], [], [held("a"), record]) == (
            ("a",),
            [("unknown_to_us", "x", "order")],
        )


def test_an_order_whose_answer_was_lost_is_unrecorded() -> None:
    failed = sent(None, status="error")
    assert compare([failed], [], []) == ((), [])
    # The call failed here and the broker took the order all the same.
    assert compare([failed], [], [held("a")]) == ((), [("unrecorded", "a", "order")])
    # The gateway stopped after the intent and wrote no order record at all.
    assert compare([], [], [held("a")]) == ((), [("unrecorded", "a", "order")])


def test_an_order_or_fill_the_broker_does_not_hold_is_missing() -> None:
    assert compare([sent("a")]) == ((), [("missing_at_broker", "a", "order")])
    assert compare([sent("a", status="rejected")]) == ((), [])
    # Recorded after the broker was read: the next run looks for it.
    later = sent("a", recorded_at=NOW + timedelta(seconds=1))
    assert compare([later]) == ((), [])
    assert compare([sent("a")], [filled()], [held("a")]) == (
        (),
        [("missing_at_broker", "a", "fill a-fill")],
    )
    after = recorded(filled(), at=NOW + timedelta(seconds=1))
    side = LedgerSide(orders=(), fills=(after,), sent=frozenset())
    assert reconcile(side, {}, NOW).findings == ()
    # A broker the ledger used and nobody read holds nothing we can match.
    elsewhere = LedgerSide(
        orders=(), fills=(recorded(filled(), "robinhood"),), sent=frozenset()
    )
    (finding,) = reconcile(elsewhere, {}, NOW).findings
    assert (finding.kind, finding.broker) == ("missing_at_broker", "robinhood")


def test_quantity_and_price_mismatches() -> None:
    def kinds(record: OrderRecord, ours=(), theirs=()) -> list[tuple[str, str]]:
        matched, findings = compare([sent("a")], ours, [record], theirs)
        assert matched == ()
        return [(kind, what) for kind, _, what in findings]

    more = held("a", quantities={"ACME": Decimal(11)})
    assert kinds(more) == [("quantity_mismatch", "ordered")]
    other = held("a", quantities={"OTHER": Decimal(10)})
    assert kinds(other) == [("quantity_mismatch", "ordered")]
    dearer = held("a", limit_price=Decimal("100.01"))
    assert kinds(dearer) == [("price_mismatch", "limit_price")]
    stopped = held("a", stop_price=Decimal(90))
    assert kinds(stopped) == [("price_mismatch", "stop_price")]

    short, over = (filled(quantity=9),), (filled(quantity=11),)
    done = held("a", status="filled")
    assert kinds(done, short, short) == [("quantity_mismatch", "filled")]
    assert kinds(held("a"), over, over) == [("quantity_mismatch", "filled")]
    assert compare([sent("a")], short, [held("a")], short) == (("a",), [])

    # The broker corrected a fill after we recorded it, or holds one we lack.
    ours = (filled(),)
    assert kinds(done, ours, (filled(price=101),)) == [
        ("price_mismatch", "fill a-fill")
    ]
    changed = kinds(held("a"), ours, short)
    assert changed == [("quantity_mismatch", "fill a-fill")]
    assert kinds(done, (), ours) == [("unrecorded", "fill a-fill")]


def test_an_entry_stop_must_exist_once_its_entry_has_filled() -> None:
    entry = order(attached_stop=95)
    ours = [sent("a", entry, stop_order_id="a-stop")]
    fills = [filled()]
    done = held("a", entry, status="filled")
    stop = held("a-stop", EXIT, limit_price=None, stop_price=Decimal(95))
    assert compare(ours, [], [held("a", entry)]) == (("a",), [])
    assert compare(ours, [], [held("a", entry, status="cancelled")]) == (("a",), [])
    assert compare(ours, fills, [done, stop], fills) == (("a", "a-stop"), [])
    assert compare(ours, fills, [done], fills) == (
        ("a",),
        [("missing_at_broker", "a-stop", "order")],
    )
    moved = stop.model_copy(update={"stop_price": Decimal(80)})
    assert compare(ours, fills, [done, moved], fills) == (
        ("a",),
        [("price_mismatch", "a-stop", "stop_price")],
    )


def reconcile_now(gateway, broker):
    as_of = gateway.clock()
    return run_reconciliation(gateway.ledger, {"alpaca": broker}, as_of, gateway.clock)


def test_the_simulator_reconciles_with_everything_it_can_do(world) -> None:
    gateway, broker, clock, regime, root = world
    calm = LIMITS.cooldown.model_copy(update={"minutes_after_exit": 0})
    limits = LIMITS.model_copy(update={"cooldown": calm})
    gateway = make_gateway(root, broker, clock, limits=limits)
    short = order(leg("sell"), attached_stop=104)
    place(gateway, regime, short)
    move_price(broker, "105")
    move_price(broker, "100")
    place(gateway, regime, short)
    place(gateway, regime, order(leg("buy"), purpose="exit"))
    away = order(leg("sell"), limit_price=101, attached_stop=104)
    resting = place(gateway, regime, away)
    gateway.cancel(resting.broker_order_id)
    place(gateway, regime, away)
    place(gateway, regime, short)
    gateway.kill("test")
    statuses = {record.status for record in broker.order_history()}
    assert statuses == {"open", "filled", "cancelled"}
    _, result = reconcile_now(gateway, broker)
    assert result.findings == ()
    assert set(result.matched) == {
        record.broker_order_id for record in broker.order_history()
    }


def test_a_shrunk_stop_and_a_cancelled_exit_are_no_findings(world) -> None:
    gateway, broker, _, regime, _ = world
    entry = place(gateway, regime, order(attached_stop=95))
    place(gateway, regime, order(leg("sell"), purpose="exit", quantity=4))
    away = order(leg("sell"), purpose="exit", quantity=6, limit_price="100.5")
    target = place(gateway, regime, away)
    assert reconcile_now(gateway, broker)[1].findings == ()

    flatten = order(leg("sell"), purpose="flatten", quantity=1, order_type="market")
    place(gateway, regime, flatten)
    statuses = {item.broker_order_id: item for item in broker.order_history()}
    assert statuses[target.broker_order_id].status == "cancelled"
    stop_id = f"{entry.broker_order_id}-stop"
    assert statuses[stop_id].quantities == {"ACME": -5}
    _, result = reconcile_now(gateway, broker)
    assert result.findings == ()
    assert {stop_id, target.broker_order_id} <= set(result.matched)

    move_price(broker, "94")
    assert broker.holdings == {}
    assert reconcile_now(gateway, broker)[1].findings == ()

    # The same history with the stop at any other size.
    for size in (-10, -6, -4):
        broker.records[stop_id] = statuses[stop_id].model_copy(
            update={"quantities": {"ACME": Decimal(size)}, "status": "filled"}
        )
        found = reconcile_now(gateway, broker)[1].findings
        assert ("quantity_mismatch", stop_id, "ordered") in [
            (item.kind, item.broker_order_id, item.what) for item in found
        ]


def test_an_attached_stop_is_as_large_as_the_recorded_exits_leave_it() -> None:
    entry = order(attached_stop=95)
    ours = [sent("a", entry, stop_order_id="a-stop"), sent("x", EXIT)]
    done = held("a", entry, status="filled")
    bought, sold = filled(), filled("x", -4)

    def verdict(size: int, status: str = "open", fills=(bought, sold), known=None):
        stop = held(
            "a-stop",
            quantities={"ACME": Decimal(size)},
            limit_price=None,
            stop_price=Decimal(95),
            status=status,
        )
        amounts = {"x": sum(abs(f.quantity) for f in fills if f.broker_order_id == "x")}
        exited = held("x", quantities={"ACME": -(amounts["x"] or Decimal(10))})
        records = [done, stop, exited.model_copy(update={"limit_price": 100})]
        orders = [
            ours[0],
            sent("x", EXIT.model_copy(update={"quantity": amounts["x"]})),
        ]
        known = fills if known is None else known
        _, findings = compare(orders if amounts["x"] else ours, known, records, fills)
        return [item[2] for item in findings if item[1] == "a-stop"]

    assert verdict(-6) == []
    # Larger than the position, or smaller than the exits explain.
    assert verdict(-10) == ["ordered"]
    assert verdict(-7) == ["ordered"]
    assert verdict(-5) == ["ordered"]
    assert verdict(6) == ["ordered"]
    # An exit the ledger did not record explains nothing.
    assert verdict(-6, known=(bought,)) == ["ordered"]
    assert verdict(-10, known=(bought,)) == []
    # A stop that is gone while its position is held protects nothing.
    assert verdict(-6, "cancelled") == ["resting"]
    assert verdict(-6, "rejected") == ["resting"]
    # With the position closed the stop is cancelled, at the size it last had.
    flat = (bought, sold, filled("x", -6, fill_id="x-2"))
    assert verdict(-6, "cancelled", flat) == []
    assert verdict(-6, "open", flat) == ["resting"]
    # Nothing it could protect: the entry only closed an opposite position.
    covered = (filled("x", -30, fill_id="x-0"), bought)
    assert verdict(-10, "cancelled", covered) == []
    assert verdict(-10, "open", covered) == ["resting"]


def test_an_unreconciled_result_blocks_entries_until_acknowledged(world) -> None:
    gateway, broker, clock, regime, root = world

    async def send(session, an_order) -> dict:
        proposed = await session.call_tool("propose_order", arguments(an_order, regime))
        proposal = {"proposal_id": proposed.structuredContent["result"]}
        return (await session.call_tool("place_order", proposal)).structuredContent

    async def blocked(session, asked) -> None:
        refused = await send(session, order())
        assert refused["placed"] is False
        failed = [
            check for check in refused["report"]["checks"] if check["status"] == "fail"
        ]
        assert [check["name"] for check in failed] == ["reconciliation"]
        assert "The owner must review" in failed[0]["detail"]
        assert asked == []
        tools = {tool.name for tool in (await session.list_tools()).tools}
        assert not any("reconcil" in name for name in tools)

    async def journey(session, asked) -> None:
        assert (await send(session, order()))["placed"]
        asked.clear()
        assert reconcile_now(gateway, broker)[1].findings == ()
        broker.submit(OUTSIDE, "placed-by-hand", TODAY)
        first, result = reconcile_now(gateway, broker)
        assert [finding.kind for finding in result.findings] == ["unknown_to_us"]
        found.append(first)
        await blocked(session, asked)
        # Exits stay open while entries wait.
        assert (await send(session, EXIT))["placed"]

    found: list[str] = []
    run(gateway, journey, YES)
    no_wait = LIMITS.cooldown.model_copy(update={"minutes_after_exit": 0})
    limits = LIMITS.model_copy(update={"cooldown": no_wait})
    restarted = make_gateway(root, broker, clock, limits=limits)
    run(restarted, blocked, YES)

    ledger = gateway.ledger
    with pytest.raises(ValueError, match="needs a reason"):
        acknowledge(ledger, found[0], " ", clock())
    with pytest.raises(ValueError, match="Unknown reconciliation"):
        acknowledge(ledger, "20260304150000000000-" + "0" * 32, "seen", clock())
    acknowledge(ledger, found[0], "placed by hand in the app", clock())
    assert refusals(restarted, regime, order()) == set()
    with pytest.raises(ValueError, match="nothing left"):
        acknowledge(ledger, found[0], "again", clock())
    assert len(list(ledger.events("reconciliation"))) == 2


def test_an_acknowledged_finding_stays_so_until_it_changes(world) -> None:
    gateway, broker, clock, regime, _ = world
    ledger = gateway.ledger
    resting = broker.submit(order(limit_price=99), "by-hand", TODAY)
    first, _ = reconcile_now(gateway, broker)
    second, result = reconcile_now(gateway, broker)
    assert len(result.findings) == 1
    assert reconciliation_state(ledger).unacknowledged == (first, second)
    # One review covers the same finding on both days, and on the next.
    acknowledge(ledger, second, "mine", clock())
    reconcile_now(gateway, broker)
    assert reconciliation_state(ledger).unacknowledged == ()

    # The unknown order fills: that is news.
    move_price(broker, "99")
    changed, _ = reconcile_now(gateway, broker)
    assert reconciliation_state(ledger).unacknowledged == (changed,)
    # A later run that no longer finds it does not clear it.
    del broker.records[resting.broker_order_id]
    broker.fills.clear()
    reconcile_now(gateway, broker)
    waiting = reconciliation_state(ledger).unacknowledged
    assert changed in waiting
    assert "reconciliation" in refusals(gateway, regime, order())


def test_reconciliation_falls_due_from_the_first_order(world) -> None:
    gateway, broker, clock, regime, _ = world

    def due() -> bool:
        return "reconciliation" in refusals(gateway, regime, order())

    # A new ledger trades. Without an order there is nothing to fall due.
    clock.now += timedelta(days=9)
    assert not due()
    clock.now = NOW
    place(gateway, regime, order())
    clock.now = NOW + timedelta(hours=30)
    assert not due()
    clock.now = NOW + timedelta(hours=30, minutes=1)
    assert due()
    assert "reconciliation" not in refusals(gateway, regime, EXIT)
    reconcile_now(gateway, broker)
    assert not due()
    clock.now += timedelta(hours=30, minutes=1)
    assert due()


def test_reconciling_records_the_fills_the_gateway_has_not_seen(world) -> None:
    gateway, broker, _, regime, _ = world
    place(gateway, regime, order(leg("sell"), attached_stop=104))
    move_price(broker, "105")
    _, result = reconcile_now(gateway, broker)
    assert result.findings == ()
    assert len(list(gateway.ledger.events("fill"))) == 2
    assert gateway.sync_fills() == 0


def test_an_order_placed_while_reconciling_waits_for_the_next_run(world) -> None:
    gateway, broker, clock, regime, _ = world
    as_of = clock()
    before = SimHistory(name="alpaca", run_id="r", started_at=NOW, orders=(), fills=())
    place(gateway, regime, order())
    brokers = {"alpaca": before}
    _, result = run_reconciliation(gateway.ledger, brokers, as_of, clock)
    assert (result.matched, result.findings) == ((), ())
    _, result = run_reconciliation(gateway.ledger, brokers, clock(), clock)
    assert [finding.what[:5] for finding in result.findings] == ["order", "fill "]


def test_admin_reconciles_and_acknowledges_the_running_gateway(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    regime = environment(tmp_path, monkeypatch)
    assert admin(monkeypatch, "reconcile") == 1
    assert "No simulator run" in capsys.readouterr().err

    older = gateway_from_environment()
    gateway = gateway_from_environment()
    broker = gateway.brokers["alpaca"]
    place(gateway, regime, order())
    assert admin(monkeypatch, "reconcile") == 0
    shown = capsys.readouterr().out
    assert f"simulator run {broker.run_id}" in shown
    assert "matched: 1, findings: 0" in shown

    broker.submit(OUTSIDE, "by-hand\x1b[2J", TODAY)
    assert admin(monkeypatch, "reconcile") == 1
    shown = capsys.readouterr().out
    assert "unknown_to_us" in shown and "\x1b" not in shown
    assert "reconciliation" in refusals(gateway, regime, order())
    (waiting,) = reconciliation_state(gateway.ledger).unacknowledged
    assert waiting in shown

    review = ("acknowledge-reconciliation", "--id", waiting, "--reason")
    other_run = ("--run", older.brokers["alpaca"].run_id)
    assert admin(monkeypatch, *review, "mine", *other_run) == 1
    assert "Unknown reconciliation" in capsys.readouterr().err
    assert admin(monkeypatch, *review, " ") == 1
    assert "reconciliation" in refusals(gateway, regime, order())
    assert admin(monkeypatch, *review, "mine") == 0
    assert "reconciliation" not in refusals(gateway, regime, order())
    capsys.readouterr()
    assert admin(monkeypatch, "reconcile") == 0
    assert "acknowledged every finding before" in capsys.readouterr().out
    assert admin(monkeypatch, "reconcile", *other_run) == 0
    assert admin(monkeypatch, "reconcile", "--run", "missing") == 1


def test_the_simulator_keeps_its_own_history_outside_the_ledger(tmp_path) -> None:
    folder = tmp_path / SIM_HISTORY
    broker = SimBroker(Decimal(100_000), history_dir=folder)
    path = folder / f"sim-{broker.run_id}.json"
    assert SimHistory.read(path).orders == ()

    def on_file() -> list[str]:
        kept = SimHistory.read(path)
        assert kept.order_history() == broker.order_history()
        assert kept.executions() == broker.executions()
        return [record.status for record in kept.orders]

    assert broker.submit(order(), "p-1", TODAY).status == "rejected"
    assert on_file() == ["rejected"]
    move_price(broker, "100")
    broker.submit(order(limit_price=99), "p-2", TODAY)
    assert on_file() == ["rejected", "open"]
    move_price(broker, "98")
    assert on_file() == ["rejected", "filled"]
    resting = broker.submit(order(limit_price=90), "p-3", TODAY)
    assert broker.cancel(resting.broker_order_id)
    assert not broker.cancel(resting.broker_order_id)
    assert on_file() == ["rejected", "filled", "cancelled"]
    broker.submit(order(limit_price=90), "p-4", TODAY)
    assert broker.cancel_all() == 1
    assert on_file()[-1] == "cancelled"
    assert [item.name for item in folder.iterdir()] == [path.name]
    assert "account" not in json.loads(path.read_bytes())


def test_a_stop_bought_after_a_split_must_rest() -> None:
    """The shares of before the split are gone, and count for nothing afterwards."""
    from quantflux_exec.history import LedgerAdjustment, LedgerFill
    from quantflux_exec.reconcile import _steps, _stop_after

    def fill(number: int, quantity: str) -> LedgerFill:
        at = f"2026-03-0{number}T15:00:00Z"
        times = {"filled_at": at, "recorded_at": at}
        named = {"fill_id": str(number), "broker_order_id": f"o{number}"}
        what = {"instrument": "ACME", "quantity": quantity, "price": "1"}
        return LedgerFill.model_validate({"broker": "alpaca"} | times | named | what)

    split = LedgerAdjustment(
        broker="alpaca",
        adjustment_id="s",
        kind="split",
        from_instrument="ACME",
        to_instrument="ACME",
        removed=10,
        added=40,
        at="2026-03-02T00:00:00Z",
    )
    fills = [fill(1, "10"), fill(3, "-40"), fill(4, "5")]
    for size, entry, expected in ((-5, "o4", (-5, True)), (-10, "o1", (-10, False))):
        steps = _steps(entry, fills, [split])
        assert _stop_after(Decimal(size), entry, ["stop"], steps) == expected


def test_a_reviewed_position_takes_the_place_of_the_sum() -> None:
    """Shares arrived that no fill shows, and were sold: the fills add up to -4.

    The owner accepted that nothing is held. The next entry of 5 keeps its whole stop.
    """
    from quantflux_exec.reconcile import _Step, _stop_after

    steps = [_Step("o1", Decimal(10), NOW), _Step("exit", Decimal(-14), NOW)]
    steps += [_Step(None, Decimal(0), NOW, Decimal(0)), _Step("o2", Decimal(5), NOW)]
    assert _stop_after(Decimal(-5), "o2", ["stop"], steps) == (-5, True)
