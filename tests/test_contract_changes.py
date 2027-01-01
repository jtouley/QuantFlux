"""The contract-version check on QuantFlux's own contracts.

covenant's tests hold its change classes and their rules. Here: every contract
needs the bump its change asks for, and our command fails a change without a
bump. Nothing lists a contract by hand: the tests run over every one in
contracts/.
"""

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from covenant import versions
from covenant.project import Project
from release_fixtures import CHECKOUT, repo

from quantflux_research.generate import versions_main
from quantflux_research.project import tables

CONTRACT_FILES = sorted(
    p.relative_to(CHECKOUT) for p in (CHECKOUT / "contracts").rglob("*.odcs.yaml")
)


def _doc(path: Path) -> dict[str, Any]:
    return dict(yaml.safe_load((CHECKOUT / path).read_text()))


def _bump(version: str, level: str) -> str:
    major, minor, patch = map(int, version.split("."))
    raised = {
        "major": (major + 1, 0, 0),
        "minor": (major, minor + 1, 0),
        "patch": (major, minor, patch + 1),
    }
    return ".".join(map(str, raised[level]))


def _check(root: Path, base: str) -> list[str]:
    return versions.check(Project.load(root), base)


def _write(path: Path, document: object) -> None:
    path.write_text(yaml.safe_dump(document, sort_keys=False))


# Every contract ----------------------------------------------------------------


def _metadata_change(doc: dict[str, Any]) -> None:
    doc["description"]["purpose"] = str(doc["description"]["purpose"]) + " (reworded)"


def _schema_change(doc: dict[str, Any]) -> None:
    added = {"name": "one_more", "physicalType": "VARCHAR", "logicalType": "string"}
    doc["schema"][0]["properties"].append(added)


def _breaking_change(doc: dict[str, Any]) -> None:
    del doc["schema"][0]["properties"][0]


@pytest.mark.parametrize(
    ("change", "worst", "level", "too_small"),
    [
        (_metadata_change, "metadata", "patch", None),
        (_schema_change, "schema", "minor", "patch"),
        (_breaking_change, "breaking", "major", "patch"),
    ],
)
def test_every_contract_change_needs_a_bump_of_its_class(
    tmp_path: Path,
    change: Callable[[dict[str, Any]], None],
    worst: str,
    level: str,
    too_small: str | None,
) -> None:
    root, base = repo(tmp_path)
    ids = {str(_doc(p)["id"]): str(_doc(p)["version"]) for p in CONTRACT_FILES}

    def enough(name: str) -> str:
        """Before 1.0.0 a minor bump does for a major one."""
        return "minor" if level == "major" and ids[name].startswith("0.") else level

    def changed(bump: Callable[[str], str] | None) -> dict[str, str]:
        """Every contract changed and bumped so: what the check says of each."""
        for path in CONTRACT_FILES:
            document = json.loads(json.dumps(_doc(path)))
            change(document)
            if bump:
                name = str(document["id"])
                document["version"] = _bump(ids[name], bump(name))
            _write(root / path, document)
        lines = (line.partition(": ") for line in _check(root, base))
        return {name: said for name, colon, said in lines if name in ids}

    found = changed((lambda _: too_small) if too_small else None)
    assert set(found) == set(ids)
    for name, said in found.items():
        needed = _bump(ids[name], enough(name))
        if too_small:
            assert said.startswith(f"a {worst} change (")
            assert f"needs a {enough(name)} bump" in said
            assert f"set version to {needed} or higher" in said
        else:
            assert f"bump it to {needed} or higher (a {worst} change" in said
    assert changed(enough) == {}


# The check ---------------------------------------------------------------------


def _main(arguments: list[str]) -> int:
    """quantflux-contract-versions, and its exit status."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "argv", ["quantflux-contract-versions", *arguments])
        try:
            versions_main()
        except SystemExit as stopped:
            return 1 if stopped.code else 0
    return 0


def _reword(path: Path) -> None:
    text = path.read_text()
    changed = re.sub(r"(\n  purpose: ['\"]?)", r"\1Reworded. ", text, count=1)
    assert changed != text
    path.write_text(changed)


def _contract(root: Path) -> Path:
    return root / "contracts" / "massive_splits.odcs.yaml"


def test_the_check_on_an_unchanged_tree_passes(tmp_path: Path) -> None:
    root, base = repo(tmp_path)
    assert _check(root, base) == []
    assert _main(["--base", base, "--root", str(root)]) == 0
    # a base that names no commit: refused, never a pass
    assert _main(["--base", "no-such-ref", "--root", str(root)]) == 1


def test_the_check_fails_a_change_without_a_bump(tmp_path: Path) -> None:
    root, base = repo(tmp_path)
    path = _contract(root)
    needed = _bump(str(_doc(path)["version"]), "patch")
    _reword(path)
    found = _check(root, base)
    assert len(found) == 1 and f"bump it to {needed}" in found[0]
    assert _main(["--base", base, "--root", str(root)]) == 1


def test_a_stale_product_port_fails_once_the_contract_is_bumped(
    tmp_path: Path,
) -> None:
    root, base = repo(tmp_path)
    path = root / "contracts" / "models" / "fct_daily_bars.odcs.yaml"
    _reword(path)
    old = tables()["fct_daily_bars"].version
    new = _bump(old, "patch")
    path.write_text(path.read_text().replace(f"version: {old}", f"version: {new}", 1))
    found = _check(root, base)
    assert len(found) == 1 and "data products do not load" in found[0]
    assert f"fct_daily_bars is version {new}" in found[0]
    for product in (root / "products").glob("*.odps.yaml"):
        document = yaml.safe_load(product.read_text())
        ports = [*document.get("inputPorts", []), *document["outputPorts"]]
        for port in ports:
            if port["contractId"] == "fct_daily_bars":
                port["version"] = new
        product.write_text(yaml.safe_dump(document))
    assert _check(root, base) == []
