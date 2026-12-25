"""Where the lake is. Private vendor files must not land wherever a command runs."""

from pathlib import Path

import pytest

from quantflux_research.project import lake_root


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
