"""Append-only local storage for SEC API responses."""

import hashlib
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl

SOURCE_ID = "sec-companyfacts"
SUBMISSIONS_ID = "sec-submissions"
VERSION_PATTERN = r"^[0-9]{20}-[0-9a-f]{32}$"


class RawPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_url: HttpUrl
    retrieved_at: AwareDatetime
    raw_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Snapshot(RawPayload):
    cik: str = Field(pattern=r"^[0-9]{10}$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)
    archives: tuple[RawPayload, ...] = ()


def lake_root() -> Path:
    return Path(os.environ.get("QUANTFLUX_LAKE", "lake")).resolve()


def _publish(path: Path, data: bytes) -> None:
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
    version = f"{retrieved_at:%Y%m%d%H%M%S%f}-{uuid4().hex}"
    snapshot = Snapshot(
        cik=cik,
        source_url=url,
        retrieved_at=retrieved_at,
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        dataset_version=version,
        archives=archives,
    )
    _publish(root / "raw" / snapshot.raw_sha256, raw)
    _publish(
        root / "manifests" / source_id / f"{version}.json",
        snapshot.model_dump_json().encode(),
    )
    return snapshot


def latest_snapshot(
    root: Path, source_id: str = SOURCE_ID, cik: str | None = None
) -> Snapshot | None:
    manifests = root / "manifests" / source_id
    for path in sorted(manifests.glob("*.json"), reverse=True):
        snapshot = _read_manifest(path)
        if cik is None or snapshot.cik == cik:
            if not (root / "raw" / snapshot.raw_sha256).is_file():
                raise ValueError("Snapshot manifest refers to a missing raw payload")
            return snapshot
    return None


def _read_manifest(path: Path) -> Snapshot:
    snapshot = Snapshot.model_validate_json(path.read_bytes())
    if snapshot.dataset_version != path.stem:
        raise ValueError("Snapshot version does not match its manifest filename")
    return snapshot


def snapshot_by_version(root: Path, source_id: str, version: str) -> Snapshot:
    if not re.fullmatch(VERSION_PATTERN, version):
        raise ValueError("Invalid SEC dataset version")
    path = root / "manifests" / source_id / f"{version}.json"
    if not path.is_file():
        raise ValueError("Requested SEC dataset version is unavailable")
    return _read_manifest(path)


def get_snapshot(
    root: Path, source_id: str, cik: str, version: str | None
) -> Snapshot | None:
    if version is None:
        return latest_snapshot(root, source_id, cik)
    snapshot = snapshot_by_version(root, source_id, version)
    if snapshot.cik != cik:
        raise ValueError("Requested SEC dataset version belongs to another CIK")
    return snapshot


def read_payload(root: Path, snapshot: RawPayload) -> bytes:
    raw = (root / "raw" / snapshot.raw_sha256).read_bytes()
    if hashlib.sha256(raw).hexdigest() != snapshot.raw_sha256:
        raise ValueError("Raw payload does not match its manifest SHA-256")
    return raw


def save_archive(
    root: Path, url: HttpUrl, retrieved_at: datetime, raw: bytes
) -> RawPayload:
    digest = hashlib.sha256(raw).hexdigest()
    _publish(root / "raw" / digest, raw)
    return RawPayload(source_url=url, retrieved_at=retrieved_at, raw_sha256=digest)
