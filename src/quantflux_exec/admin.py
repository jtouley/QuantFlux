"""Owner commands that no MCP tool can reach."""

import argparse
import hashlib
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from quantflux_exec.alpaca import AlpacaPaperBroker
from quantflux_exec.broker import SIM_HISTORY, BrokerError, OrderHistory, SimHistory
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import load_limits
from quantflux_exec.reconcile import (
    acknowledge,
    reconciliation_state,
    record_adjustments,
    recover_orders,
    run_reconciliation,
)
from quantflux_exec.server import ALPACA_PAPER, BROKER_VAR, Gateway, paper_account


def clear_kill_switch(ledger: Ledger, reason: str, now: datetime) -> str:
    if not reason.strip():
        raise ValueError("Clearing the kill switch needs a reason")
    if not ledger.kill_switch_on():
        raise ValueError("The kill switch is not on")
    return ledger.append("kill_switch", {"on": False, "reason": reason}, now)


def sim_run(lake: Path, run_id: str | None) -> tuple[Ledger, SimHistory]:
    """A simulator run's ledger and the broker's own history of it.

    Without a run ID, the run that started last.
    """
    runs = [SimHistory.read(path) for path in (lake / SIM_HISTORY).glob("sim-*.json")]
    if run_id is not None:
        runs = [run for run in runs if run.run_id == run_id]
    if not runs:
        raise ValueError("No simulator run has an order history here")
    run = max(runs, key=lambda item: item.started_at)
    return Ledger(lake, namespace=f"sim-{run.run_id}"), run


def reconcile_run(
    ledger: Ledger,
    history: OrderHistory,
    as_of: datetime,
    clock: Callable[[], datetime],
    of: str | None = None,
) -> tuple[bool, str]:
    """Reconcile one run and record it. Returns whether entries may go on, and a report.

    `as_of` is a time before the history was read.

    Findings are printed as JSON, which escapes control characters: broker text
    is data, and must not reach a terminal as anything else.
    """
    brokers = {history.name: history}
    event_id, result = run_reconciliation(ledger, brokers, as_of, clock)
    lines = [
        f"Reconciliation {event_id} of {of or f'simulator run {history.run_id}'}",
        f"matched: {len(result.matched)}, findings: {len(result.findings)}",
    ]
    lines += [json.dumps(finding.model_dump()) for finding in result.findings]
    waiting = reconciliation_state(ledger).unacknowledged
    if waiting:
        lines.append(
            "New entries are refused until you review and acknowledge: "
            + ", ".join(waiting)
        )
    elif result.findings:
        lines.append("You have acknowledged every finding before.")
    return not waiting, "\n".join(lines)


def reconcile_paper(gateway: Gateway) -> tuple[bool, str]:
    """Reconcile the paper account, then record the account's day.

    The gateway given here never trades, so it holds no lock.
    """
    (history,), clock = gateway.brokers.values(), gateway.clock
    record_adjustments(gateway.ledger, gateway.brokers, clock)
    recover_orders(gateway.ledger, gateway.brokers, clock)
    # Read now: an order recovered just now counts as recorded.
    of = f"paper account {gateway.limits.accounts[history.name]}"
    ok, text = reconcile_run(gateway.ledger, history, clock(), clock, of)
    try:
        day = gateway.note_day()
    except BrokerError as exc:
        return False, f"{text}\nToday's reading is NOT recorded, run this again: {exc}"
    if day.day_start_equity <= 0:
        text += (
            "\nAlpaca does not show the last close yet. Run this again later today: "
            "without it that day does not count."
        )
    notes = (
        gateway.bare_note(),
        gateway.loose_stops(),
        gateway.shorts_note(),
        gateway.options_note(),
    )
    return ok, "\n".join([text, *(note.strip() for note in notes if note)])


def accept_position(
    ledger: Ledger, account: AlpacaPaperBroker, args: argparse.Namespace, now: datetime
) -> str:
    """Take what the broker shows of a position nobody could follow as reviewed."""
    if not args.reason.strip():
        raise ValueError("Accepting a position needs a reason")
    if not re.fullmatch(r"-?[0-9]{1,12}(\.[0-9]{1,9})?", args.quantity):
        raise ValueError(
            "--quantity is the number of shares Alpaca shows, below 0 for a short, or 0"
        )
    review = account.review(args.symbol, Decimal(args.quantity))
    payload = {"broker": account.name} | review.model_dump(mode="json")
    event_id = ledger.append("adjustment", payload | {"reason": args.reason}, now)
    return (
        f"Accepted {review.added:f} {args.symbol} as the new starting point: "
        f"{event_id}. It counts as a possible loss sale today. Check that it has "
        "the stop you want."
    )


def _run(args: argparse.Namespace, lake: Path) -> tuple[bool, str]:
    now = datetime.now(UTC)  # read before the broker's history is
    if args.command == "clear-kill-switch":
        event_id = clear_kill_switch(Ledger(lake), args.reason, now)
        return True, f"Kill switch cleared: {event_id}"
    if os.environ.get(BROKER_VAR) == ALPACA_PAPER:
        if args.run is not None:
            raise ValueError(
                "--run names a simulator run; the paper account has one ledger"
            )
        limits, raw = load_limits(
            Path(os.environ.get("QUANTFLUX_RISK_CONFIG", "config/risk.yaml"))
        )
        ledger, history = paper_account(lake, limits)
        if args.command == "reconcile":
            gateway = Gateway(
                limits=limits,
                limits_sha256=hashlib.sha256(raw).hexdigest(),
                strategies={},
                brokers={history.name: history},
                ledger=ledger,
                results_dir=lake / "results",
            )
            return reconcile_paper(gateway)
    else:
        ledger, history = sim_run(lake, args.run)
    if args.command == "accept-position":
        if not isinstance(history, AlpacaPaperBroker):
            raise ValueError("Only a paper account has positions to accept")
        return True, accept_position(ledger, history, args, now)
    if args.command == "reconcile":
        return reconcile_run(ledger, history, now, lambda: datetime.now(UTC))
    event_id = acknowledge(ledger, args.id, args.reason, now)
    return True, f"Reconciliation acknowledged: {event_id}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    clear = commands.add_parser("clear-kill-switch", help="Allow new risk again")
    clear.add_argument("--reason", required=True)
    compare = commands.add_parser(
        "reconcile", help="Compare the order log with the broker's order history"
    )
    review = commands.add_parser(
        "acknowledge-reconciliation", help="Accept a reconciliation's findings"
    )
    review.add_argument("--id", required=True, help="The reconciliation you reviewed")
    review.add_argument("--reason", required=True)
    accept = commands.add_parser(
        "accept-position",
        help="Accept what Alpaca shows of a position its fills do not explain",
    )
    accept.add_argument("--symbol", required=True)
    accept.add_argument(
        "--quantity", required=True, help="Shares Alpaca shows (-6 for 6 short), or 0"
    )
    accept.add_argument("--reason", required=True)
    accept.set_defaults(run=None)
    for command in (compare, review):
        command.add_argument("--run", help="Simulator run ID (default: the latest)")
    return parser


def main() -> None:
    """Exit 0 when done, 1 on an error or while a reconciliation blocks entries."""
    parser = _parser()
    args = parser.parse_args()
    lake = Path(os.environ.get("QUANTFLUX_LAKE", "lake")).resolve()
    try:
        ok, text = _run(args, lake)
    except (BrokerError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(text)
    if not ok:
        parser.exit(1)
