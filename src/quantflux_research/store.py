"""Append-only local storage: raw responses under their SHA-256, and manifests.

RawFetch, raw_problem, verify_raw, write_raw and atomic_write are ported from
health-data-registry's store.py and access.py.
"""

import getpass
import hashlib
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    model_validator,
)

SOURCE_ID = "sec-companyfacts"
SUBMISSIONS_ID = "sec-submissions"
VERSION_PATTERN = r"^[0-9]{20}-[0-9a-f]{32}$"
# What covenant's manifests say more than these. They repeat what the raw bytes show, so
# a lake covenant has written to stays readable here. `by_hand` and `accepted_at` change
# what a load is, and are refused with every other unknown field.
SAID_ELSEWHERE = frozenset({"last_modified", "pages", "records", "rows"})


class RawPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_url: HttpUrl
    retrieved_at: AwareDatetime
    raw_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="before")
    @classmethod
    def read_past_what_covenant_adds(cls, given: Any) -> Any:
        if not isinstance(given, dict):
            return given
        known = cls.model_fields
        return {k: v for k, v in given.items() if k in known or k not in SAID_ELSEWHERE}


class Snapshot(RawPayload):
    cik: str = Field(pattern=r"^[0-9]{10}$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)
    archives: tuple[RawPayload, ...] = ()


@dataclass(frozen=True)
class RawFetch:
    """One response, as fetched. `url` never holds a credential (fetch.redact_url).
    `last_modified` is when the publisher says it last changed the file, if it does."""

    url: str
    content: bytes
    sha256: str
    retrieved_at: datetime
    last_modified: datetime | None = None


class RawObjectCorrupt(ValueError):
    """A stored raw object is missing or does not hash to its name."""


def lake_root() -> Path:
    """$QUANTFLUX_LAKE, a full path, else lake/ in a checkout's root. Anywhere
    else there is no default: a lake would start wherever the command was run,
    and private vendor files land outside .gitignore's reach."""
    set_to = os.environ.get("QUANTFLUX_LAKE")
    if set_to:
        path = Path(set_to).expanduser()
        if not path.is_absolute():
            raise ValueError("QUANTFLUX_LAKE must be a full path")
        return path.resolve()
    here = Path.cwd()
    if not ((here / "catalog").is_dir() and (here / "contracts").is_dir()):
        raise ValueError(
            "Set QUANTFLUX_LAKE to the lake's full path, or run this from the root "
            "of the QuantFlux checkout"
        )
    return here / "lake"


def publish(path: Path, data: bytes) -> None:
    """Make a complete file visible without overwriting an existing entry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent) as temporary:
        temporary.write(data)
        temporary.flush()
        os.fsync(temporary.fileno())
        try:
            os.link(temporary.name, path)
        except FileExistsError:
            if path.read_bytes() != data:
                raise ValueError(
                    "Existing lake entry differs from incoming content"
                ) from None


def atomic_write(path: Path, text: str) -> None:
    """Write `text` whole or not at all: temporary file, fsync, rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def raw_problem(lake: Path, sha256: str) -> str | None:
    """Why raw/<sha256> cannot be trusted, or None when its bytes hash to its name.

    The file is hashed every time: a name is never taken on trust.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        return f"{sha256[:80]!r} is not a sha256"
    path = lake / "raw" / sha256
    if not path.is_file():
        return f"raw/{sha256} is missing from the lake"
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        return f"raw/{sha256} cannot be read ({exc.strerror or 'a read error'})"
    if digest != sha256:
        return f"raw/{sha256} holds other bytes than its name says"
    return None


def verify_raw(lake: Path, sha256s: list[str]) -> None:
    problems = [
        why for sha in dict.fromkeys(sha256s) if (why := raw_problem(lake, sha))
    ]
    if problems:
        raise RawObjectCorrupt("; ".join(problems))


def write_raw(lake: Path, fetch: RawFetch) -> None:
    """Keep one response's bytes at raw/<sha256>; a stored one must still match."""
    if hashlib.sha256(fetch.content).hexdigest() != fetch.sha256:
        raise ValueError(f"sha256 mismatch for {fetch.url}")
    if (lake / "raw" / fetch.sha256).exists():
        verify_raw(lake, [fetch.sha256])
        return
    publish(lake / "raw" / fetch.sha256, fetch.content)


def new_version(retrieved_at: datetime) -> str:
    return f"{retrieved_at.astimezone(UTC):%Y%m%d%H%M%S%f}-{uuid4().hex}"


def save_manifest[M: RawPayload](root: Path, source_id: str, entry: M) -> M:
    """Publish an accepted load's manifest. Only this makes a load readable."""
    version = entry.dataset_version
    path = root / "manifests" / source_id / f"{version}.json"
    publish(path, entry.model_dump_json().encode())
    return entry


def _read_manifest[M: RawPayload](path: Path, model: type[M]) -> M:
    entry = model.model_validate_json(path.read_bytes())
    if entry.dataset_version != path.stem:
        raise ValueError("Manifest version does not match its filename")
    return entry


def decisions(root: Path, source_id: str) -> list[dict[str, str]]:
    """Every reject and restore of a source's files, oldest first."""
    path = root / "rejected" / f"{source_id}.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def rejected(root: Path, source_id: str, by: datetime | None = None) -> dict[str, str]:
    """The versions set aside and why, as decided `by` a moment. The last decision on
    a version stands."""
    last = {
        entry["version"]: entry
        for entry in decisions(root, source_id)
        if by is None or datetime.fromisoformat(entry["at"]) <= by
    }
    return {v: e["reason"] for v, e in last.items() if e["action"] == "reject"}


def decide(
    root: Path,
    source_id: str,
    version: str,
    model: type[RawPayload],
    action: str,
    reason: str,
) -> dict[str, str]:
    """Record the owner's decision to set a file aside, or to take that back.
    The log is only added to, and the file and its manifest stay as they were."""
    if not reason.strip():
        raise ValueError("Say why with --reason")
    manifest_by_version(root, source_id, version, model)
    if (version in rejected(root, source_id)) == (action == "reject"):
        state = "already" if action == "reject" else "not"
        raise ValueError(f"{version} is {state} set aside")
    entry = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "who": getpass.getuser(),
        "action": action,
        "version": version,
        "reason": reason.strip(),
    }
    path = root / "rejected" / f"{source_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry, sort_keys=True) + "\n")
        log.flush()
        os.fsync(log.fileno())
    return entry


def manifests[M: RawPayload](
    root: Path,
    source_id: str,
    model: type[M],
    *,
    newest_first: bool = False,
    decided_by: datetime | None = None,
) -> Iterator[M]:
    """Every accepted manifest of a source that was not set aside, oldest first
    unless asked otherwise."""
    paths = (root / "manifests" / source_id).glob("*.json")
    aside = rejected(root, source_id, decided_by)
    for path in sorted(paths, reverse=newest_first):
        if path.stem not in aside:
            yield _read_manifest(path, model)


def newest_per_period[M: RawPayload](
    root: Path, source_id: str, model: type[M]
) -> list[M]:
    """The newest accepted manifest of each period, in period order."""
    newest = {entry.period: entry for entry in manifests(root, source_id, model)}
    return [newest[period] for period in sorted(newest)]


def manifest_by_version[M: RawPayload](
    root: Path, source_id: str, dataset_version: str, model: type[M]
) -> M:
    if not re.fullmatch(VERSION_PATTERN, dataset_version):
        raise ValueError("Not a dataset version")
    path = root / "manifests" / source_id / f"{dataset_version}.json"
    if not path.is_file():
        raise ValueError(f"{source_id} has no dataset version {dataset_version}")
    return _read_manifest(path, model)


def save_snapshot(
    root: Path,
    cik: str,
    url: HttpUrl,
    retrieved_at: datetime,
    raw: bytes,
    *,
    source_id: str = SOURCE_ID,
    archives: tuple[RawPayload, ...] = (),
) -> Snapshot:
    if retrieved_at.utcoffset() is None:
        raise ValueError("Retrieval timestamp requires a timezone")
    retrieved_at = retrieved_at.astimezone(UTC)
    version = new_version(retrieved_at)
    snapshot = Snapshot(
        cik=cik,
        source_url=url,
        retrieved_at=retrieved_at,
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        dataset_version=version,
        archives=archives,
    )
    publish(root / "raw" / snapshot.raw_sha256, raw)
    return save_manifest(root, source_id, snapshot)


def latest_snapshot(
    root: Path, source_id: str = SOURCE_ID, cik: str | None = None
) -> Snapshot | None:
    for snapshot in manifests(root, source_id, Snapshot, newest_first=True):
        if cik is None or snapshot.cik == cik:
            if not (root / "raw" / snapshot.raw_sha256).is_file():
                raise ValueError("Snapshot manifest refers to a missing raw payload")
            return snapshot
    return None


def get_snapshot(
    root: Path, source_id: str, cik: str, version: str | None
) -> Snapshot | None:
    if version is None:
        return latest_snapshot(root, source_id, cik)
    snapshot = manifest_by_version(root, source_id, version, Snapshot)
    if snapshot.cik != cik:
        raise ValueError("Requested SEC dataset version belongs to another CIK")
    return snapshot


def read_payload(root: Path, snapshot: RawPayload) -> bytes:
    raw = (root / "raw" / snapshot.raw_sha256).read_bytes()
    if hashlib.sha256(raw).hexdigest() != snapshot.raw_sha256:
        raise ValueError("Raw payload does not match its manifest SHA-256")
    return raw
