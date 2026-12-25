"""The contract-version check (`make contract-versions BASE=<ref>`).

Ported from health-data-registry's contract_check.py, without its owner
decisions, hub, go-live and kept-history parts, which QuantFlux does not have.

It compares the working tree with the merge base of HEAD and --base, and fails
when:

  - a contract file changed without a higher version, or with a bump smaller
    than its most severe change class allows (contract_changes.py,
    contracts/_change_classes.yaml);
  - a contract was deleted, or renamed (its id now lives in another file);
  - the contracts or data products no longer load, which is how a product port
    naming a contract's old version shows up (products.load_products).

A contract new since the base passes. Every change is classified with the
working tree's change-class config and the base's, so a change to the config
never relaxes the rules it is judged by.
"""

import argparse
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from quantflux_research.contract_changes import (
    CONFIG,
    ChangeConfig,
    classify,
    load_config,
    parse_config,
    problems,
)

CONTRACTS = "contracts"


class GitError(RuntimeError):
    """git failed; the check fails closed."""


def git(root: Path, *args: str) -> bytes:
    """git's output, without git's own variables: inside a hook GIT_DIR and the
    like would override `git -C <root>`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(  # noqa: S603  (fixed commands)
        ["git", "-C", str(root), *args],  # noqa: S607  (the developer's own git)
        capture_output=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        error = proc.stderr.decode("utf-8", "replace").strip()[:300]
        raise GitError(f"git {args[0]} failed: {error}")
    return proc.stdout


def merge_base(root: Path, ref: str) -> str:
    # The ^{commit} suffix means no ref, whatever it starts with, reads as an option.
    commit = git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    return git(root, "merge-base", "HEAD", commit).decode().strip()


def show(root: Path, commit: str, path: str) -> bytes | None:
    """A file's bytes at a commit; None when the commit has no such file. A git
    failure raises, so an error is never read as 'not there'."""
    if not git(root, "ls-tree", commit, "--", path).strip():
        return None
    return git(root, "show", f"{commit}:{path}")


def changed_files(root: Path, commit: str) -> list[tuple[str, str]]:
    """(status letter, path) for every file that differs between `commit` and
    the working tree, files git does not track yet included (as added)."""
    out = git(root, "diff", "--name-status", "--no-renames", commit).decode()
    found = []
    for line in out.splitlines():
        status, _, name = line.partition("\t")
        if name:
            found.append((status[:1], name))
    untracked = git(root, "ls-files", "--others", "--exclude-standard").decode()
    return found + [("A", name) for name in untracked.splitlines() if name]


def _doc(data: bytes | None) -> dict[str, Any]:
    doc = yaml.safe_load(data.decode("utf-8")) if data else None
    return dict(doc) if isinstance(doc, Mapping) else {}


def _is_contract(path: str) -> bool:
    p = PurePosixPath(path)
    return p.parts[:1] == (CONTRACTS,) and p.name.endswith(".odcs.yaml")


def configs(root: Path, base: str) -> list[ChangeConfig]:
    """The working tree's change-class config, and the base's when it has one."""
    out = [load_config(root)]
    old = show(root, base, CONFIG.as_posix())
    if old is not None:
        out.append(parse_config(yaml.safe_load(old.decode("utf-8"))))
    return out


def _removed(root: Path, base: str, changed: Sequence[tuple[str, str]]) -> list[str]:
    """Each contract file the base has and the working tree does not."""
    added = {
        str(_doc((root / p).read_bytes()).get("id") or ""): p
        for s, p in changed
        if s == "A" and _is_contract(p)
    }
    found = []
    for status, path in changed:
        if status != "D" or not _is_contract(path):
            continue
        cid = str(_doc(show(root, base, path)).get("id") or "")
        if cid and cid in added:
            found.append(
                f"{cid}: the contract was renamed from {path} to {added[cid]}; "
                "a contract keeps its file, so its history and version stay with it"
            )
        else:
            found.append(
                f"{cid or path}: the contract was deleted ({path}); everything "
                "built from it loses its contract"
            )
    return found


def _loading_problems(root: Path) -> list[str]:
    """Why the contracts or products do not load, a stale product port included."""
    from quantflux_research.contracts import load_contracts
    from quantflux_research.products import load_products

    try:
        load_products(load_contracts(root / CONTRACTS), root / "products")
    except (OSError, ValueError, KeyError, yaml.YAMLError) as e:
        return [f"the contracts and data products do not load: {e}"]
    return []


def check(root: Path, base: str) -> list[str]:
    """Every problem with the contract changes since the merge base with `base`."""
    commit = merge_base(root, base)
    rules = configs(root, commit)
    changed = changed_files(root, commit)
    found = _removed(root, commit, changed)
    for status, path in sorted(changed):
        if status != "M" or not _is_contract(path):
            continue
        old, new = _doc(show(root, commit, path)), _doc((root / path).read_bytes())
        for config in rules:
            for line in problems(classify(old, new, config), config):
                if line not in found:
                    found.append(line)
    return found + _loading_problems(root)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--base", required=True, help="the ref to compare with")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    try:
        found = check(args.root.resolve(), args.base)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as e:
        print(
            f"contract versions: the check could not run ({e}). Check that --base "
            "names a commit this checkout has, then run it again.",
            file=sys.stderr,
        )
        return 1
    for line in found:
        print(f"FAIL {line}", file=sys.stderr)
    if not found:
        print("contract versions: every changed contract carries the bump it needs")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
