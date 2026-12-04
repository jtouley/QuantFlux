"""Owner commands that no MCP tool can reach."""

import argparse
import os
from datetime import UTC, datetime
from pathlib import Path

from quantflux_exec.ledger import Ledger


def clear_kill_switch(ledger: Ledger, reason: str, now: datetime) -> str:
    if not reason.strip():
        raise ValueError("Clearing the kill switch needs a reason")
    if not ledger.kill_switch_on():
        raise ValueError("The kill switch is not on")
    return ledger.append("kill_switch", {"on": False, "reason": reason}, now)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    clear = commands.add_parser("clear-kill-switch", help="Allow new risk again")
    clear.add_argument("--reason", required=True)
    args = parser.parse_args()
    lake = Path(os.environ.get("QUANTFLUX_LAKE", "lake")).resolve()
    try:
        event_id = clear_kill_switch(Ledger(lake), args.reason, datetime.now(UTC))
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Kill switch cleared: {event_id}")
