"""Append-only local storage for SEC Company Facts responses."""

import hashlib
import os
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl

SOURCE_ID = "sec-companyfacts"
VERSION_PATTERN = r"^[0-9]{20}-[0-9a-f]{32}$"


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cik: str = Field(pattern=r"^[0-9]{10}$")
    source_url: HttpUrl
    retrieved_at: AwareDatetime
    raw_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    dataset_version: str = Field(pattern=VERSION_PATTERN)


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
    root: Path, cik: str, url: HttpUrl, retrieved_at: datetime, raw: bytes
) -> Snapshot:
    version = f"{retrieved_at:%Y%m%d%H%M%S%f}-{uuid4().hex}"
    snapshot = Snapshot(
        cik=cik,
        source_url=url,
        retrieved_at=retrieved_at,
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        dataset_version=version,
    )
    _publish(root / "raw" / snapshot.raw_sha256, raw)
    _publish(
        root / "manifests" / SOURCE_ID / f"{version}.json",
        snapshot.model_dump_json().encode(),
    )
    return snapshot


def latest_snapshot(root: Path) -> Snapshot | None:
    manifests = root / "manifests" / SOURCE_ID
    path = max(manifests.glob("*.json"), default=None)
    if path is None:
        return None
    snapshot = Snapshot.model_validate_json(path.read_bytes())
    if snapshot.dataset_version != path.stem:
        raise ValueError("Snapshot version does not match its manifest filename")
    if not (root / "raw" / snapshot.raw_sha256).is_file():
        raise ValueError("Snapshot manifest refers to a missing raw payload")
    return snapshot
