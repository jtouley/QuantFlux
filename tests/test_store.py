"""Where the lake is, and which manifests are read from it."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from quantflux_research.csv_file import CsvFile
from quantflux_research.sec_datasets import DatasetFile
from quantflux_research.store import RawPayload, lake_root
from quantflux_research.vendor_json import JsonFile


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
MORE = {"last_modified": "2026-12-24T15:00:15Z"}
VERSION = "20261225120000000000-" + "b" * 32


@pytest.mark.parametrize(
    ("kind", "own"),
    [
        (CsvFile, {"period": "snapshot", "records": 3}),
        (DatasetFile, {"period": "2026q3_form345.zip", "members": {"A.tsv": 9}}),
        (JsonFile, {"period": "2026-03-02", "records": 3, "pages": [PAGE]}),
    ],
)
def test_a_manifest_covenant_wrote_is_read(kind: type[RawPayload], own: dict) -> None:
    """So that going back from covenant leaves the lake readable."""
    plain = PAGE | own | {"dataset_version": VERSION}
    theirs = plain | MORE | {"pages": [PAGE | MORE], "records": 3, "rows": {"t": 3}}
    found, before = kind.model_validate(theirs), kind.model_validate(plain)
    assert found.model_dump(exclude=set(MORE)) == before.model_dump(exclude=set(MORE))
    for changes_it in ("by_hand", "accepted_at", "anything_else"):
        with pytest.raises(ValidationError, match="Extra inputs"):
            kind.model_validate(theirs | {changes_it: "2026-12-25T12:00:00Z"})
