"""Keep the lake in private Hugging Face datasets (`quantflux-backup push|pull`).

A lost disk would take what no publisher sends again: files as they were on the day,
and the record of which tests were spent. control_plane/backup.yaml says which
dataset holds what.

- Every read and write first checks that Hugging Face calls the dataset private; a
  public one is refused, and a missing one is created private.
- Push sends the raw bytes first and the manifests that name them after, so a
  dataset never lists a file it does not hold. Raw files and manifests never
  change, so only those missing there are sent.
- Pull adds what this lake lacks and overwrites nothing. A log of files set aside is
  brought up to date by its new lines, so a rejection reaches every machine. A build
  checks each raw file against its manifest's hash, wherever the file came from.
- A log that only grows is refused when the copy there holds lines this one lacks:
  pull on a fresh lake first. So is a ledger of files that never change (`fixed`),
  when a file there is missing here or is another one. Its new files go in one commit,
  so a push that breaks off never leaves half an evening.

Ported from health-data-registry (naming.assert_private and ingest.Storage).
"""

import argparse
import hashlib
import json
import logging
import os
import sys
import warnings
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatch
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from quantflux_research.registry import load_catalog, refuse_barred
from quantflux_research.store import lake_root

PER_COMMIT = 500


class Refused(ValueError):
    """Nothing was done, for a reason of ours that names no file of the owner's."""


class NotPrivate(Refused):
    """The dataset could not be shown to be private, so nothing was sent or read."""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Dataset(Strict):
    sources: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    # Files that are written once and never changed or lost, such as a ledger's.
    fixed: tuple[str, ...] = ()

    @model_validator(mode="after")
    def one_kind(self) -> "Dataset":
        if bool(self.sources) == bool(self.files or self.fixed):
            raise ValueError("A dataset holds sources or files, one of the two")
        return self


class Backup(Strict):
    """control_plane/backup.yaml."""

    datasets: dict[str, Dataset]

    @model_validator(mode="after")
    def each_source_once(self) -> "Backup":
        listed = [source for held in self.datasets.values() for source in held.sources]
        catalog = load_catalog()
        unknown = set(listed) - catalog.keys()
        if unknown or len(set(listed)) != len(listed):
            raise ValueError("Each source is in the catalog and in one dataset only")
        refuse_barred(catalog[source] for source in listed)
        return self


def backup() -> Backup:
    path = files("quantflux_research").joinpath("control_plane", "backup.yaml")
    return Backup.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def assert_private(api: Any, repo: str) -> str:
    """The dataset's name, once Hugging Face says it is private."""
    if not api.repo_exists(repo, repo_type="dataset"):
        api.create_repo(repo, repo_type="dataset", private=True)
    if api.repo_info(repo, repo_type="dataset").private is not True:
        raise NotPrivate(f"{repo} is not private on Hugging Face; nothing was sent")
    return repo


# What a dataset holds ----------------------------------------------------------


def _raw_named(lake: Path, sources: Iterable[str]) -> set[str]:
    """The raw files these sources' manifests and landing files name. raw/ is shared
    by every source, and one source's bytes never go to another's dataset."""
    found: set[str] = set()
    for source in sources:
        for path in (lake / "manifests" / source).glob("*.json"):
            doc = json.loads(path.read_text())
            found |= {page["raw_sha256"] for page in doc.get("pages", [doc])}
        for path in (lake / "landing" / source).glob("*.json"):
            found |= {f["sha256"] for f in json.loads(path.read_text())["fetches"]}
    return {f"raw/{sha}" for sha in found}


def _under(lake: Path, patterns: Iterable[str]) -> set[str]:
    return {
        path.relative_to(lake).as_posix()
        for pattern in patterns
        for path in lake.glob(pattern)
        if path.is_file()
    }


def kept(lake: Path, dataset: Dataset) -> tuple[set[str], set[str]]:
    """The files of this lake the dataset keeps: those that never change, and those
    that grow."""
    manifests = _under(lake, (f"manifests/{s}/*.json" for s in dataset.sources))
    growing = [f"landing/{s}/*.json" for s in dataset.sources]
    growing += [f"rejected/{s}.jsonl" for s in dataset.sources]
    fixed = _raw_named(lake, dataset.sources) | manifests
    fixed |= _under(lake, dataset.fixed)
    return fixed, _under(lake, [*growing, *dataset.files])


# Push and pull -----------------------------------------------------------------


def _refuse_lost_lines(
    api: Any, repo: str, lake: Path, names: Iterable[str], there: set[str]
) -> None:
    for name in sorted(n for n in names if n.endswith(".jsonl") and n in there):
        copy = Path(api.hf_hub_download(repo, name, repo_type="dataset"))
        if not (lake / name).read_bytes().startswith(copy.read_bytes()):
            raise Refused(
                f"{repo} holds lines of {name} that this lake lacks; nothing was sent"
            )


def _git_id(body: bytes) -> str:
    """The ID Git, and so Hugging Face, gives a small file."""
    head = f"blob {len(body)}\0".encode()
    return hashlib.sha1(head + body, usedforsecurity=False).hexdigest()


def _refuse_another_ledger(api: Any, repo: str, lake: Path, dataset: Dataset) -> None:
    """Two runs that did not know of each other wrote two ledgers. One stays."""
    if not dataset.fixed:
        return
    for item in api.list_repo_tree(repo, recursive=True, repo_type="dataset"):
        if not hasattr(item, "blob_id") or not _matches(item.path, dataset.fixed):
            continue
        path = lake / item.path
        if not path.is_file() or _git_id(path.read_bytes()) != item.blob_id:
            raise Refused(
                f"{repo} holds records that this lake lacks; nothing was sent"
            )


def _batches(names: set[str]) -> Iterator[list[str]]:
    """Raw bytes first, then the files that name them."""
    raw = {name for name in names if name.startswith("raw/")}
    for group in (sorted(raw), sorted(names - raw)):
        for start in range(0, len(group), PER_COMMIT):
            yield group[start : start + PER_COMMIT]


def push(api: Any, lake: Path, repo: str, dataset: Dataset) -> int:
    """Send what the dataset lacks; how many files were sent."""
    from huggingface_hub import CommitOperationAdd

    fixed, growing = kept(lake, dataset)
    if not fixed | growing:
        return 0
    assert_private(api, repo)
    # A ledger goes on from the very state it was compared with, or not at all.
    seen = api.repo_info(repo, repo_type="dataset").sha if dataset.fixed else None
    there = set(api.list_repo_files(repo, repo_type="dataset"))
    gone = [name for name in fixed - there if not (lake / name).is_file()]
    if gone:
        raise Refused(f"{len(gone)} raw files are missing here, such as {gone[0]}")
    _refuse_lost_lines(api, repo, lake, growing, there)
    _refuse_another_ledger(api, repo, lake, dataset)
    sending = (fixed - there) | growing
    whole = [sorted(sending)] if dataset.fixed and sending else _batches(sending)
    for batch in whole:
        api.create_commit(
            repo,
            [CommitOperationAdd(name, str(lake / name)) for name in batch],
            repo_type="dataset",
            commit_message=f"Lake backup: {len(batch)} files",
            parent_commit=seen,
        )
    return len(sending)


def _matches(name: str, patterns: Iterable[str]) -> bool:
    # fnmatch's * also crosses folders, as ** does for Path.glob.
    return any(fnmatch(name, pattern.replace("**/", "")) for pattern in patterns)


def _belongs(name: str, dataset: Dataset) -> bool:
    """Whether a file there is one this dataset keeps, so nothing else lands here."""
    if Path(name).is_absolute() or ".." in Path(name).parts:
        return False
    if dataset.files or dataset.fixed:
        return _matches(name, (*dataset.files, *dataset.fixed))
    folder, _, rest = name.partition("/")
    if folder == "raw":
        return len(rest) == 64 and rest.isalnum()
    owned = rest.removesuffix(".jsonl") if folder == "rejected" else rest.split("/")[0]
    return folder in ("manifests", "landing", "rejected") and owned in dataset.sources


def pull(api: Any, lake: Path, repo: str, dataset: Dataset) -> int:
    """Add the dataset's files this lake lacks; how many were added."""
    if not api.repo_exists(repo, repo_type="dataset"):
        return 0
    assert_private(api, repo)
    there = api.list_repo_files(repo, repo_type="dataset")
    names = {n for n in there if _belongs(n, dataset) and not (lake / n).exists()}
    lake.mkdir(parents=True, exist_ok=True)
    with (
        TemporaryDirectory(dir=lake, prefix=".pull-") as staging,
        ThreadPoolExecutor(8) as pool,
    ):

        def fetch(name: str) -> None:
            got = api.hf_hub_download(
                repo, name, repo_type="dataset", local_dir=staging
            )
            (lake / name).parent.mkdir(parents=True, exist_ok=True)
            os.replace(got, lake / name)

        for batch in _batches(names):  # a manifest lands only after its bytes
            list(pool.map(fetch, batch))
    return len(names) + _grow_rejections(api, repo, lake, set(there) - names, dataset)


def _grow_rejections(
    api: Any, repo: str, lake: Path, there: set[str], dataset: Dataset
) -> int:
    """Take the lines the dataset's logs of files set aside have and these lack. A log
    with lines the dataset lacks stays; one that differs stops the pull."""
    grown = 0
    for name in sorted(f"rejected/{s}.jsonl" for s in dataset.sources):
        if name not in there:
            continue
        copy = Path(api.hf_hub_download(repo, name, repo_type="dataset")).read_bytes()
        own = (lake / name).read_bytes()
        if own.startswith(copy):
            continue
        if not copy.startswith(own):
            raise Refused(f"{repo} and this lake disagree on {name}")
        with (lake / name).open("ab") as log:
            log.write(copy[len(own) :])
        grown += 1
    return grown


def _elsewhere(lake: Path, config: Backup) -> list[str]:
    listed = {source for held in config.datasets.values() for source in held.sources}
    found = {path.name for path in (lake / "manifests").glob("*") if path.is_dir()}
    return sorted(found - listed)


def public_log() -> bool:
    """Whether what is printed can be read by anyone: this repository is public."""
    return os.environ.get("GITHUB_ACTIONS") == "true"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("push", "pull"))
    config = backup()
    parser.add_argument(
        "datasets", nargs="*", help=f"Default: all of {', '.join(config.datasets)}"
    )
    args = parser.parse_args()
    try:
        from huggingface_hub import HfApi
    except ImportError:
        sys.exit("Install the backup extra first: uv sync --extra backup")
    if public_log():  # a retry's warning would show the address of a file
        logging.disable(logging.CRITICAL)
        warnings.simplefilter("ignore")
    try:
        lake = lake_root()
        unknown = set(args.datasets) - config.datasets.keys()
        if unknown:
            raise Refused(f"No such dataset in backup.yaml: {sorted(unknown)}")
        api = HfApi()
        owner = api.whoami()["name"]
        run = push if args.action == "push" else pull
        for name in args.datasets or config.datasets:
            done = run(api, lake, f"{owner}/{name}", config.datasets[name])
            print(f"{name}: {args.action} {done} file(s)")
        if args.action == "push" and (left := _elsewhere(lake, config)):
            print(f"Not backed up, as backup.yaml lists no dataset: {', '.join(left)}")
    except Exception as exc:
        if isinstance(exc, Refused) or not public_log():
            sys.exit(f"Backup stopped: {exc}")
        # Its text can hold a file's path, and so a strategy's name.
        sys.exit(f"Backup stopped: {type(exc).__name__}")


if __name__ == "__main__":
    main()
