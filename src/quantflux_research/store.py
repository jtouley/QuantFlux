"""SEC documents in the lake: one manifest a snapshot of one company's document.

covenant.lake.store keeps the raw bytes and the manifests. No contract reads these
documents; fundamentals.py does, so their manifest has fields of its own.
"""

import hashlib
from pathlib import Path

from covenant.lake.store import (
    Accepted,
    RawPayload,
    manifest_by_version,
    manifests,
)
from pydantic import Field

SOURCE_ID = "sec-companyfacts"
SUBMISSIONS_ID = "sec-submissions"


class Snapshot(Accepted):
    cik: str = Field(pattern=r"^[0-9]{10}$")
    archives: tuple[RawPayload, ...] = ()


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
