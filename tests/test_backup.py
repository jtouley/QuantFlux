"""quantflux-backup against a made-up Hugging Face: private or nothing. No network."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from quantflux_research.backup import (
    Backup,
    Dataset,
    NotPrivate,
    backup,
    pull,
    push,
)

PRICES = Dataset(sources=("massive-splits",))
RECORDS = Dataset(files=("eval/**/*", "builds/serving_log.jsonl"))
REPO = "owner/quantflux-lake-prices"


class Hub:
    """The calls backup.py makes, on dictionaries: one repo to its files."""

    def __init__(self, cache: Path, private: bool = True) -> None:
        self.cache, self.private = cache, private
        self.repos: dict[str, dict[str, bytes]] = {}
        self.commits: list[list[str]] = []

    def repo_exists(self, repo: str, repo_type: str) -> bool:
        return repo in self.repos

    def create_repo(self, repo: str, repo_type: str, private: bool) -> None:
        assert private is True
        self.repos[repo] = {}

    def repo_info(self, repo: str, repo_type: str) -> SimpleNamespace:
        return SimpleNamespace(private=self.private)

    def list_repo_files(self, repo: str, repo_type: str) -> list[str]:
        return sorted(self.repos[repo])

    def create_commit(self, repo: str, operations: list[Any], **more: Any) -> None:
        self.commits.append([op.path_in_repo for op in operations])
        for op in operations:
            self.repos[repo][op.path_in_repo] = Path(op.path_or_fileobj).read_bytes()

    def hf_hub_download(
        self, repo: str, name: str, repo_type: str, local_dir: str | None = None
    ) -> str:
        path = Path(local_dir or self.cache) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.repos[repo][name])
        return str(path)


@pytest.fixture
def hub(tmp_path: Path) -> Hub:
    return Hub(tmp_path / "cache")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _load(lake: Path, source: str, body: str) -> str:
    """One made-up accepted load; the name of its raw file."""
    sha = hashlib.sha256(body.encode()).hexdigest()
    _write(lake / "raw" / sha, body)
    _write(
        lake / "manifests" / source / f"{body}.json", json.dumps({"raw_sha256": sha})
    )
    fetches = json.dumps({"fetches": [{"sha256": sha}]})
    _write(lake / "landing" / source / f"{body}.json", fetches)
    return f"raw/{sha}"


def test_what_is_pushed_comes_back_whole_and_only_the_new_is_sent(
    tmp_path: Path, hub: Hub
) -> None:
    lake = tmp_path / "lake"
    raw = _load(lake, "massive-splits", "one")
    other = _load(lake, "sec-form13f", "filing")
    _write(lake / "rejected" / "massive-splits.jsonl", "a\n")
    assert push(hub, lake, REPO, PRICES) == 4
    held = hub.repos[REPO]
    assert raw in held and other not in held  # another source's bytes stay out
    # The bytes went before the manifest that names them.
    assert hub.commits[0] == [raw]

    second = _load(lake, "massive-splits", "two")
    hub.commits.clear()
    push(hub, lake, REPO, PRICES)
    sent = [name for commit in hub.commits for name in commit]
    assert second in sent and raw not in sent

    fresh = tmp_path / "fresh"
    assert pull(hub, fresh, REPO, PRICES) == len(held)
    for name, body in held.items():
        assert (fresh / name).read_bytes() == body
    assert sorted(p.name for p in fresh.iterdir()) == [
        "landing",
        "manifests",
        "raw",
        "rejected",
    ]
    assert pull(hub, fresh, REPO, PRICES) == 0


def test_a_public_dataset_gets_and_gives_nothing(tmp_path: Path, hub: Hub) -> None:
    lake = tmp_path / "lake"
    _load(lake, "massive-splits", "one")
    hub.private = False
    hub.repos[REPO] = {"raw/" + "0" * 64: b"x"}
    for run in (push, pull):
        with pytest.raises(NotPrivate, match="is not private"):
            run(hub, lake, REPO, PRICES)
    assert hub.commits == [] and not (lake / "raw" / ("0" * 64)).exists()


def test_nothing_is_overwritten_or_lost(tmp_path: Path, hub: Hub) -> None:
    lake = tmp_path / "lake"
    log = lake / "builds" / "serving_log.jsonl"
    _write(log, "first\n")
    _write(lake / "eval" / "trials" / "s" / "a.json", "{}")
    assert push(hub, lake, REPO, RECORDS) == 2
    hub.repos[REPO]["builds/serving_log.jsonl"] = b"first\nsecond\n"
    with pytest.raises(ValueError, match="lines of builds/serving_log.jsonl"):
        push(hub, lake, REPO, RECORDS)
    assert pull(hub, lake, REPO, RECORDS) == 0  # its own copy stays as it is
    assert log.read_text() == "first\n"

    raw = lake / "gone"
    _load(raw, "massive-splits", "one")
    next((raw / "raw").iterdir()).unlink()
    with pytest.raises(ValueError, match="raw files are missing here"):
        push(hub, raw, "owner/other", PRICES)


def test_a_rejection_reaches_a_lake_that_already_holds_the_log(
    tmp_path: Path, hub: Hub
) -> None:
    here, server = tmp_path / "here", tmp_path / "server"
    name = "rejected/massive-splits.jsonl"
    _load(here, "massive-splits", "one")
    _write(here / name, "first\n")
    push(hub, here, REPO, PRICES)
    pull(hub, server, REPO, PRICES)
    _write(here / name, "first\nsecond\n")
    push(hub, here, REPO, PRICES)
    assert pull(hub, server, REPO, PRICES) == 1
    assert (server / name).read_text() == "first\nsecond\n"
    assert pull(hub, server, REPO, PRICES) == 0
    _write(server / name, "first\nsecond\nits own\n")  # not sent yet: it stays
    assert pull(hub, server, REPO, PRICES) == 0
    _write(server / name, "another\n")
    with pytest.raises(ValueError, match="disagree on rejected/massive-splits"):
        pull(hub, server, REPO, PRICES)


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "raw/../../outside",
        "/etc/passwd",
        "raw/short",
        "manifests/sec-form13f/a.json",
        "eval/trials/s/a.json",
        "builds/LATEST",
        "README.md",
    ],
)
def test_a_file_that_does_not_belong_is_not_pulled(
    tmp_path: Path, hub: Hub, name: str
) -> None:
    hub.repos[REPO] = {name: b"x"}
    assert pull(hub, tmp_path / "lake", REPO, PRICES) == 0


def test_the_config_names_each_source_once() -> None:
    held = backup().datasets
    assert all(name.startswith("quantflux-lake-") for name in held)
    # The order ledger is an account record and is never sent.
    assert not any("ledger" in p for d in held.values() for p in d.files)
    twice = {"a": {"sources": ["massive-splits"]}, "b": {"sources": ["massive-splits"]}}
    with pytest.raises(ValueError, match="one dataset only"):
        Backup.model_validate({"datasets": twice})
    # A source whose terms bar a stored copy is refused, whoever lists it.
    with pytest.raises(ValueError, match="fred-nfci: .* do not allow a stored copy"):
        Backup.model_validate({"datasets": {"a": {"sources": ["fred-nfci"]}}})
    with pytest.raises(ValueError, match="one of the two"):
        Dataset()
