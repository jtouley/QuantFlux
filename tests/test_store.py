"""Where the lake is, and which manifests are read from it."""

from pathlib import Path

import pytest
from covenant.lake.store import Accepted, Load
from pydantic import ValidationError

from quantflux_research.project import lake_root
from quantflux_research.store import Snapshot


def test_the_lake_is_named_in_full_or_in_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("QUANTFLUX_LAKE", str(tmp_path / "elsewhere"))
    assert lake_root() == tmp_path / "elsewhere"
    monkeypatch.setenv("QUANTFLUX_LAKE", "lake")
    with pytest.raises(ValueError, match="full path"):
        lake_root()
    monkeypatch.delenv("QUANTFLUX_LAKE")
    with pytest.raises(ValueError, match="Set QUANTFLUX_LAKE"):
        lake_root()
    for name in ("catalog", "contracts"):
        (tmp_path / name).mkdir()
    assert lake_root() == tmp_path / "lake"


PAGE = {
    "source_url": "https://example.com/file",
    "retrieved_at": "2026-12-25T12:00:00Z",
    "raw_sha256": "a" * 64,
}
VERSION = "20261225120000000000-" + "b" * 32
# What a manifest says since covenant writes it.
MORE = {"last_modified": "2026-12-24T15:00:15Z"}


@pytest.mark.parametrize(
    ("kind", "own"),
    [
        (Load, {"period": "snapshot", "records": 3}),
        (Load, {"period": "2026q3_form345.zip", "members": {"A.tsv": 9}}),
        (Load, {"period": "2026-03-02", "records": 3, "pages": [PAGE]}),
        (Snapshot, {"cik": "0000000001"}),
    ],
)
def test_a_manifest_from_before_covenant_is_read(kind: type[Accepted], own) -> None:
    before = PAGE | own | {"dataset_version": VERSION}
    since = before | MORE
    if kind is Load:
        since |= {"pages": [PAGE | MORE], "records": 3, "rows": {"t": 3}}
    old, new = kind.model_validate(before), kind.model_validate(since)
    assert (old.dataset_version, old.raw_sha256) == (VERSION, "a" * 64)
    assert old.last_modified is None and new.last_modified is not None
    with pytest.raises(ValidationError, match="Extra inputs"):
        kind.model_validate(before | {"anything_else": 1})
