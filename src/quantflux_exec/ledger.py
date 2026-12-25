"""Append-only audit ledger: one immutable JSON file per event.

A namespace keeps one run's events apart from another's. The kill switch is the
exception: it belongs to the account, so every run reads and writes the same
one, and a restart cannot turn it off.
"""

import json
import os
import re
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

from quantflux_exec.redact import redact

KINDS = frozenset(
    {
        "proposal",
        "check",
        "confirmation",
        "intent",
        "order",
        "fill",
        "adjustment",
        "cancel",
        "kill_switch",
        "equity_mark",
        "reconciliation",
        "reconciliation_ack",
        "reading",
        "start",
        "opening",
        "session",
        "decision",
    }
)
SHARED_KINDS = frozenset({"kill_switch"})
_EVENT_ID = re.compile(r"^[0-9]{20}-[0-9a-f]{32}$")


class Ledger:
    """Events are written once and never changed. Account numbers never land."""

    def __init__(
        self,
        root: Path,
        aliases: Mapping[str, str] | None = None,
        *,
        namespace: str | None = None,
    ) -> None:
        self._shared_root = root / "ledger"
        self.root = self._shared_root
        if namespace is not None:
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", namespace):
                raise ValueError("Invalid ledger namespace")
            self.root = self.root / namespace
        self._aliases = dict(aliases or {})

    def folder(self, kind: str) -> Path:
        """Where one kind of event is kept."""
        return (self._shared_root if kind in SHARED_KINDS else self.root) / kind

    def append(
        self,
        kind: str,
        payload: Mapping[str, Any],
        now: datetime,
        *,
        event_id: str | None = None,
    ) -> str:
        """Write one event and return its ID. An existing ID is never replaced."""
        if kind not in KINDS:
            raise ValueError(f"Unknown ledger event kind: {kind}")
        if now.utcoffset() is None:
            raise ValueError("Ledger timestamps require a timezone")
        now = now.astimezone(UTC)
        if event_id is None:
            event_id = f"{now:%Y%m%d%H%M%S%f}-{uuid4().hex}"
        elif not _EVENT_ID.fullmatch(event_id):
            raise ValueError("Invalid ledger event ID")
        event = {
            "id": event_id,
            "kind": kind,
            "at": now.isoformat().replace("+00:00", "Z"),
            "payload": redact(payload, self._aliases),
        }
        data = json.dumps(event, sort_keys=True, allow_nan=False).encode()
        directory = self.folder(kind)
        directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=directory, prefix=".tmp-") as temporary:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
            try:
                os.link(temporary.name, directory / f"{event_id}.json")
            except FileExistsError:
                raise ValueError(f"Ledger event already exists: {event_id}") from None
        return event_id

    def read(self, kind: str, event_id: str) -> dict[str, Any] | None:
        if kind not in KINDS or not _EVENT_ID.fullmatch(event_id):
            raise ValueError("Invalid ledger reference")
        path = self.folder(kind) / f"{event_id}.json"
        if not path.is_file():
            return None
        return json.loads(path.read_bytes())

    def events(self, kind: str) -> Iterator[dict[str, Any]]:
        """Events of one kind, oldest first."""
        if kind not in KINDS:
            raise ValueError(f"Unknown ledger event kind: {kind}")
        for path in sorted(self.folder(kind).glob("[0-9]*.json")):
            yield json.loads(path.read_bytes())

    def kill_switch_on(self) -> bool:
        state = False
        for event in self.events("kill_switch"):
            state = event["payload"]["on"] is True
        return state

    def peak_equity(self) -> Decimal | None:
        marks = [
            Decimal(event["payload"]["equity"]) for event in self.events("equity_mark")
        ]
        return max(marks) if marks else None
