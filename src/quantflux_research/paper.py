"""The owner's two commands for the paper account: `morning` and `scorecard`.

They run in a shell, never through an MCP server: what they print follows from
Alpaca's prices, which its terms keep from a model. They reach no broker, need no keys
and change nothing in the ledger.
"""

import argparse
import os
from datetime import UTC, datetime
from pathlib import Path

from quantflux_exec.alpaca import account_scope
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import load_limits
from quantflux_research import morning, scorecard
from quantflux_research.backtest import load_strategy, strategies_dir
from quantflux_research.project import lake_root


def _run(command: str, strategy_id: str, now: datetime) -> tuple[bool, str]:
    lake = lake_root()
    limits_path = Path(os.environ.get("QUANTFLUX_RISK_CONFIG", "config/risk.yaml"))
    alias = load_limits(limits_path)[0].accounts["alpaca"]
    ledger = Ledger(lake, namespace=account_scope(alias))
    if command == "morning":
        desk = morning.Desk(
            lake, ledger, limits_path, strategies_dir(), strategy_id, now
        )
        items = morning.morning(desk)
        ready = all(item.state != "NOT READY" for item in items)
        return ready, morning.render(items)
    strategy, sha = load_strategy(strategies_dir() / f"{strategy_id}.yaml")
    card = scorecard.scorecard(lake, ledger, alias, strategy, sha, now)
    return card.verdict == "passed", scorecard.render(card)


def main() -> None:
    """Exit 0 when ready, or passed. Anything else, an error included, exits 1."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("morning", "Is everything ready for today?"),
        ("scorecard", "Did the paper trading pass?"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("strategy", help="The strategy's ID")
    args = parser.parse_args()
    try:
        good, text = _run(args.command, args.strategy, datetime.now(UTC))
    except Exception as exc:  # whatever it is, it is not a pass
        # Our own words, or a file's name. Any other error can quote what a file holds.
        ours = type(exc) in (ValueError, FileNotFoundError)
        why = str(exc) if ours else type(exc).__name__
        parser.exit(1, f"Cannot say, so not a pass: {why}\n")
    print(text)
    parser.exit(0 if good else 1)
