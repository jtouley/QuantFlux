"""quantflux-backup: what goes to which private dataset, and the whole way there and
back against a made-up store. No network. covenant's tests hold the rest."""

import hashlib
import logging
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest
from covenant.lake import remote
from covenant.lake.remote import NotPrivate, configured
from ingest_fixtures import saved

from quantflux_research import backup
from quantflux_research.project import project
from quantflux_research.registry import load_catalog

HELD = configured(project()).datasets


class Hub:
    """covenant's Store, on dictionaries: one dataset to its files."""

    def __init__(self) -> None:
        self.private, self.held = True, dict[str, dict[str, bytes]]()

    def owner(self) -> str:
        return "owner"

    def exists(self, dataset: str) -> bool:
        return dataset in self.held

    def create_private(self, dataset: str) -> None:
        self.held[dataset] = {}

    def state(self, dataset: str) -> tuple[bool, str]:
        return self.private, "now"

    def files(self, dataset: str, state: str) -> set[str]:
        return set(self.held[dataset])

    def ids(self, dataset: str, state: str) -> dict[str, str]:
        held = self.held[dataset].items()
        return {name: hashlib.sha256(body).hexdigest() for name, body in held}

    def commit(
        self, dataset: str, files: Mapping[str, Path], message: str, after: str
    ) -> str:
        self.held[dataset] |= {name: path.read_bytes() for name, path in files.items()}
        return "now"

    def fetch(self, dataset: str, name: str, state: str, folder: Path) -> Path:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.held[dataset][name])
        return path


def test_the_config_sends_nothing_it_must_not() -> None:
    assert all(name.startswith("quantflux-lake-") for name in HELD)
    # The order ledger is an account record and is never sent.
    assert not any("ledger" in pattern for d in HELD.values() for pattern in d.files)


def test_the_lake_goes_to_its_datasets_and_comes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    hub, lake = Hub(), tmp_path / "lake"
    monkeypatch.setattr(remote, "open_store", lambda config: hub)

    def run(at: Path, *arguments: str) -> None:
        monkeypatch.setenv("QUANTFLUX_LAKE", str(at))
        monkeypatch.setattr(sys, "argv", ["quantflux-backup", *arguments])
        backup.main()

    now = datetime(2026, 1, 1, tzinfo=UTC)
    for source, body in (("massive-splits", b"one"), ("alpaca-stocks-daily", b"two")):
        page = (f"https://example.com/{source}", body, now)
        saved(lake, load_catalog()[source], "p", [page], 1)
    run(lake, "push")
    said = capsys.readouterr().out
    # Alpaca's bytes are listed under no dataset, so they stay here and it says so.
    assert "quantflux-lake-massive: push 2" in said and "alpaca-stocks-daily" in said
    # Every dataset is made, so that a pull finds it, and holds nothing of the others.
    assert set(hub.held) == {f"owner/{name}" for name in HELD}
    assert {name for name, files in hub.held.items() if files} == {
        "owner/quantflux-lake-massive"
    }
    assert b"two" not in hub.held["owner/quantflux-lake-massive"].values()
    run(tmp_path / "new", "pull", "quantflux-lake-massive")
    assert [p.read_bytes() for p in (tmp_path / "new" / "raw").iterdir()] == [b"one"]

    hub.private = False
    with pytest.raises(SystemExit, match="is not private"):
        run(lake, "push")
    assert issubclass(NotPrivate, ValueError)


def test_the_job_never_sends_what_the_owner_wrote() -> None:
    owner, loop = (HELD[f"quantflux-lake-{name}"] for name in ("loop-owner", "loop"))
    assert owner.files == ["loop/owner/**/*"] and not owner.fixed
    assert loop.fixed and not loop.files
    assert not any("owner" in pattern for pattern in loop.fixed)
    text = Path(".github/workflows/refresh.yml").read_text()
    assert "push quantflux-lake-loop\n" in text
    assert "push quantflux-lake-loop-owner" not in text


def test_a_loop_nobody_has_set_up_is_a_quiet_stop(
    tmp_path, monkeypatch, capsys
) -> None:
    """The job of a loop that is off stays green. One whose lake is gone does not."""
    monkeypatch.setattr(remote, "open_store", lambda config: Hub())
    monkeypatch.setenv("QUANTFLUX_LAKE", str(tmp_path / "lake"))
    both = ("quantflux-lake-loop-owner", "quantflux-lake-loop")
    pull = ["quantflux-backup", "pull", *both]
    monkeypatch.setattr(sys, "argv", [*pull, "--if-there"])
    backup.main()
    assert capsys.readouterr().out.count("not there yet") == 2
    assert not (tmp_path / "lake" / "loop").exists()
    monkeypatch.setattr(sys, "argv", pull)
    with pytest.raises(SystemExit, match="quantflux-lake-loop-owner is not there"):
        backup.main()
    steps = Path(".github/workflows/refresh.yml").read_text().splitlines()
    passed_over = [line for line in steps if "--if-there" in line]
    assert len(passed_over) == 1 and passed_over[0].endswith(
        "pull --if-there quantflux-lake-loop-owner quantflux-lake-loop"
    )


def test_a_public_log_never_shows_a_path(tmp_path: Path, monkeypatch) -> None:
    def fails(*args, **more) -> None:
        raise OSError("no route to loop/accounts/secret-idea/x.json")

    monkeypatch.setattr(remote, "open_store", fails)
    monkeypatch.setenv("QUANTFLUX_LAKE", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["quantflux-backup", "push"])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    try:
        with pytest.raises(SystemExit, match="^Backup stopped: OSError$"):
            backup.main()
        # A library that warns of a retry says nothing either.
        assert not logging.getLogger("huggingface_hub").isEnabledFor(logging.ERROR)
    finally:
        logging.disable(logging.NOTSET)
    monkeypatch.delenv("GITHUB_ACTIONS")
    with pytest.raises(SystemExit, match="secret-idea"):
        backup.main()
