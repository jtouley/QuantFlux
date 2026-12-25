"""What the owner needs at the end of eight weeks and cannot get back later.

Alpaca tells what an account is worth now and at the last close, and no more. A
position that lacked its stop last Tuesday leaves no trace, and neither does the
strategy file as it read before an edit. So the ledger keeps two kinds of event from
the first day on:

- `reading`: the account's money, what it held, and which shares lacked the stop
  their entry carried. `quantflux-exec-admin reconcile` writes one at every run. The
  gateway writes one on the first look of each New York day, and one when it finds
  shares without their stop.
- `start`: the limits, the strategies and the code a gateway started with. Every check
  names the start it ran under, so one that is lost shows.

Both hold what the gateway already read. Neither is shown to a model.
"""

import hashlib
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal

from quantflux_exec.ledger import Ledger
from quantflux_exec.models import EXCHANGE_TIME, Portfolio


def note_reading(
    ledger: Ledger,
    portfolio: Portfolio,
    without_stop: Mapping[str, Decimal] | None,
    unexplained: Mapping[str, str],
    by: Literal["gateway", "reconcile"] = "gateway",
) -> str:
    """Record the account as it was read. `without_stop` is None when nobody looked.

    `day_start_equity` is the equity at the last close before `day`, and 0 when the
    broker does not show it. `unexplained` names the positions that do not follow from
    the fills, and what is not known of each.
    """
    held: dict[str, Decimal] = {}
    for position in portfolio.positions:
        held[position.key] = held.get(position.key, Decimal(0)) + position.quantity
    payload = {
        "by": by,
        "day": portfolio.as_of.astimezone(EXCHANGE_TIME).date().isoformat(),
        "equity": str(portfolio.equity),
        "cash": str(portfolio.cash),
        "day_start_equity": str(portfolio.day_start_equity),
        "maintenance_requirement": str(portfolio.maintenance_requirement),
        "held": _texts(held),
        "without_stop": None if without_stop is None else _texts(without_stop),
        "unexplained": dict(unexplained),
    }
    return ledger.append("reading", payload, portfolio.as_of)


def _texts(quantities: Mapping[str, Decimal]) -> dict[str, str]:
    return {key: str(quantities[key]) for key in sorted(quantities)}


def _file(raw: bytes) -> dict[str, str]:
    return {"sha256": hashlib.sha256(raw).hexdigest(), "text": raw.decode()}


def code_sha256() -> str:
    """One hash over every module of the gateway, whichever of them changes."""
    folder, digest = Path(__file__).parent, hashlib.sha256()
    for path in sorted(folder.glob("*.py")):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def note_start(
    ledger: Ledger, limits: bytes, strategies: Path, follow_up: str, now: datetime
) -> str:
    """Record the files a gateway starts with, whole: they are in no repository.

    `follow_up` is the sentence by which a person agrees to a later stop for the part of
    an entry that fills. Its wording may change; what was agreed to under it may not.
    """
    payload = {
        "limits": _file(limits),
        "strategies": {
            path.stem: _file(path.read_bytes())
            for path in sorted(strategies.glob("*.yaml"))
        },
        "code_sha256": code_sha256(),
        "follow_up": follow_up,
    }
    return ledger.append("start", payload, now)
