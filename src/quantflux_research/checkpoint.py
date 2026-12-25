"""The checkpoint every load shares.

The unit is one saved response. A getter wrapped by `Crawl` answers a unit it
already saved from the saved bytes, with no request, and saves each new one
before the next is asked for: the raw bytes first, then the checkpoint. So a
load that was killed goes on where it stopped and asks for nothing twice.
It stops before a request once the run's time limit has passed (`TimeUp`); the
next run goes on from the checkpoint.

One file per source and scope: `crawl_state/units/<source>/<scope>.json`. A
finished load forgets its units, so the next one reads the publisher afresh.

When a checkpoint is stale. A paged list is read through cursors the vendor
hands out page by page (Massive's next_url), and the list may change between
two runs, so an old page 1 and a new page 3 can belong to two different
snapshots. A resumed load therefore keeps its saved units only when the source
declarations are unchanged and the first saved response is younger than
`resume_within_s` (control_plane/ingestion.yaml): within that window a resume
is the same read as an uninterrupted one, which already spends minutes between
its first and last page. Otherwise every unit is dropped, `stale` says why, and
the load starts again at its first request. The dropped responses stay in
raw/ and in the interrupted load's landing file; they are never part of the
new load. Every page's own `retrieved_at` is in the manifest either way.

Ported from health-data-registry's checkpoint.py, without its flush to an
off-machine store, which this lake does not have.
"""

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quantflux_research.fetch import redact_url
from quantflux_research.store import RawFetch, atomic_write

Getter = Callable[[str], RawFetch]


class TimeUp(Exception):
    """The run's time is spent. Not an error of any one request."""


def fingerprint(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def saved_time(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


@dataclass
class Crawl:
    """One source's load of one scope: its saved units, and when to stop."""

    lake: Path
    source: str
    scope: str
    config: str  # a fingerprint of the source's declarations
    keep: Callable[[RawFetch], None]  # save one response's bytes under raw/
    time_limit_s: float | None = None
    resume_within_s: float | None = None
    clock: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    started: float | None = None  # when the run began, where it has many loads
    units: dict[str, dict[str, str]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    asked: int = 0  # requests sent by this run
    stale: str | None = None  # why a saved checkpoint was not used

    def __post_init__(self) -> None:
        name = f"{fingerprint(self.scope)}.json"
        self.path = self.lake / "crawl_state" / "units" / self.source / name
        held = (
            json.loads(self.path.read_text(encoding="utf-8"))
            if self.path.is_file()
            else {}
        )
        if not held.get("complete", True):
            self.stale = self._stale(held)
            if self.stale is None:
                self.units, self.errors = held["units"], held.get("errors", {})
        self._started = self.clock() if self.started is None else self.started

    def _stale(self, held: dict[str, Any]) -> str | None:
        if held["config"] != self.config:
            return "the source's declarations changed since it was saved"
        if not held["units"]:
            return None
        first = min(u["retrieved_at"] for u in held["units"].values())
        age = (self.now() - datetime.fromisoformat(first)).total_seconds()
        if self.resume_within_s is not None and age > self.resume_within_s:
            return f"its first response is from {first}, too old to go on from"
        return None

    def _write(self, complete: bool = False) -> None:
        doc = {
            "source": self.source,
            "scope": self.scope,
            "config": self.config,
            "complete": complete,
            "units": {} if complete else self.units,
            "errors": {} if complete else self.errors,
        }
        atomic_write(self.path, json.dumps(doc, sort_keys=True) + "\n")

    def complete(self) -> None:
        self._write(complete=True)

    def saved(self, url: str) -> RawFetch | None:
        """A unit's response as saved, when its bytes are here and unchanged."""
        unit = self.units.get(url)
        if unit is None:
            return None
        path = self.lake / "raw" / unit["sha256"]
        if not path.is_file():
            return None
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != unit["sha256"]:
            return None
        return RawFetch(
            url=unit["url"],
            content=content,
            sha256=unit["sha256"],
            retrieved_at=datetime.fromisoformat(unit["retrieved_at"]),
            last_modified=saved_time(unit.get("last_modified")),
        )

    def before_request(self) -> None:
        """Stop when the time is spent: every earlier unit is whole on disk."""
        if self.time_limit_s is None:
            return
        if self.clock() - self._started >= self.time_limit_s:
            raise TimeUp(f"this run's time is spent after {self.asked} requests")

    def wrap(self, get: Getter) -> Getter:
        """`get`, answering a saved unit from disk and saving each new one."""

        def saving(url: str) -> RawFetch:
            url = redact_url(url)  # a key never names a unit or an error
            if (held := self.saved(url)) is not None:
                return held
            self.before_request()
            self.asked += 1
            try:
                got = get(url)
            except Exception as exc:
                self.errors[url] = str(exc)
                self._write()
                raise
            self.keep(got)  # the bytes first ...
            self.units[url] = {
                "url": got.url,
                "sha256": got.sha256,
                "retrieved_at": got.retrieved_at.isoformat(),
            }
            if got.last_modified is not None:
                self.units[url]["last_modified"] = got.last_modified.isoformat()
            self.errors.pop(url, None)
            self._write()  # ... the checkpoint last
            return got

        return saving
