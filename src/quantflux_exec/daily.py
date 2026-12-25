"""What the owner needs at the end of eight weeks and cannot get back later.

Alpaca tells what an account is worth now and at the last close, and no more. A
position that lacked its stop last Tuesday leaves no trace, and neither does the
strategy file as it read before an edit. So the ledger keeps two kinds of event from
the first day on:

- `reading`: the account's money, what it held, and which shares lacked the stop
  their entry carried. The gateway writes one on the first look of each New York day,
  and `quantflux-exec-admin reconcile` one at every run.
- `start`: the limits, the strategies and the gate a gateway started with.

Both hold what the gateway already read. Neither is shown to a model.
"""

import hashlib
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from quantflux_exec import gate
from quantflux_exec.ledger import Ledger
from quantflux_exec.models import EXCHANGE_TIME, Portfolio


def note_reading(
    ledger: Ledger, portfolio: Portfolio, without_stop: Mapping[str, Decimal] | None
) -> str:
    """Record the account as it was read. `without_stop` is None when nobody looked.

    `day_start_equity` is the equity at the last close before `day`, and 0 when the
    broker does not show it.
    """
    held: dict[str, Decimal] = {}
    for position in portfolio.positions:
        held[position.key] = held.get(position.key, Decimal(0)) + position.quantity
    payload = {
        "day": portfolio.as_of.astimezone(EXCHANGE_TIME).date().isoformat(),
        "equity": str(portfolio.equity),
        "cash": str(portfolio.cash),
        "day_start_equity": str(portfolio.day_start_equity),
        "maintenance_requirement": str(portfolio.maintenance_requirement),
        "held": _texts(held),
        "without_stop": None if without_stop is None else _texts(without_stop),
    }
    return ledger.append("reading", payload, portfolio.as_of)


def _texts(quantities: Mapping[str, Decimal]) -> dict[str, str]:
    return {key: str(quantities[key]) for key in sorted(quantities)}


def _file(raw: bytes) -> dict[str, str]:
    return {"sha256": hashlib.sha256(raw).hexdigest(), "text": raw.decode()}


def note_start(ledger: Ledger, limits: bytes, strategies: Path, now: datetime) -> str:
    """Record the files a gateway starts with, whole: they are in no repository."""
    payload = {
        "limits": _file(limits),
        "strategies": {
            path.stem: _file(path.read_bytes())
            for path in sorted(strategies.glob("*.yaml"))
        },
        "gate_sha256": hashlib.sha256(Path(gate.__file__).read_bytes()).hexdigest(),
    }
    return ledger.append("start", payload, now)
