"""Contract change classes and the contract-version check.

Ported from health-data-registry's tests/test_contract_compatibility.py, without
its owner-decision, hub and kept-history cases. Nothing lists a contract, a
class or a rule by hand: the tests run over every contract in contracts/ and
every class and rule of the change classes covenant ships.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from covenant import changes as contract_changes
from covenant.changes import (
    classify,
    load_config,
    problems,
    smallest_bump,
)
from covenant.project import Project
from covenant.versions import check as versions_check
from release_fixtures import CHECKOUT, repo

from quantflux_research.generate import versions_main
from quantflux_research.project import tables

CONFIG = load_config(CHECKOUT)
CONTRACT_FILES = sorted(
    p.relative_to(CHECKOUT) for p in (CHECKOUT / "contracts").rglob("*.odcs.yaml")
)
RULES = [(r.change_class, r.pattern) for r in CONFIG.rules]


def _doc(path: Path) -> dict[str, Any]:
    return dict(yaml.safe_load((CHECKOUT / path).read_text()))


def test_every_custom_property_in_use_has_a_rule_of_its_own() -> None:
    """Each customProperties key a contract uses is classified by a rule that
    names it, not by the default."""
    named = [r for r in CONFIG.rules if "customProperties[" in r.pattern]
    used = {
        flat
        for path in CONTRACT_FILES
        for flat in contract_changes.flatten(_doc(path))
        if "customProperties[" in flat
    }
    assert used
    for flat in sorted(used):
        assert any(r.regex.fullmatch(flat) for r in named), flat


# Every contract ----------------------------------------------------------------


def _metadata_change(doc: dict[str, Any]) -> dict[str, Any]:
    new = json.loads(json.dumps(doc))
    new["description"]["purpose"] = str(new["description"]["purpose"]) + " (reworded)"
    return new


def _schema_change(doc: dict[str, Any]) -> dict[str, Any]:
    new = json.loads(json.dumps(doc))
    added = {"name": "one_more", "physicalType": "VARCHAR", "logicalType": "string"}
    new["schema"][0]["properties"].append(added)
    return new


def _breaking_change(doc: dict[str, Any]) -> dict[str, Any]:
    new = json.loads(json.dumps(doc))
    del new["schema"][0]["properties"][0]
    return new


@pytest.mark.parametrize("path", CONTRACT_FILES, ids=str)
def test_every_contract_change_needs_a_bump_of_its_class(path: Path) -> None:
    doc = _doc(path)
    old = str(doc["version"])
    meta, schema, breaking = (
        _metadata_change(doc),
        _schema_change(doc),
        _breaking_change(doc),
    )
    assert classify(doc, meta, CONFIG).classes == {"metadata"}
    assert classify(doc, schema, CONFIG).classes == {CONFIG.default}
    assert "breaking" in classify(doc, breaking, CONFIG).classes

    def found(new: dict[str, Any], level: str | None) -> list[str]:
        version = smallest_bump(old, level) if level else old
        return problems(classify(doc, {**new, "version": version}, CONFIG), CONFIG)

    assert f"bump it to {smallest_bump(old, 'patch')}" in found(meta, None)[0]
    assert not found(meta, "patch") and not found(meta, "minor")
    assert f"set version to {smallest_bump(old, 'minor')}" in found(schema, "patch")[0]
    assert not found(schema, "minor") and not found(schema, "major")
    # Before 1.0.0 a minor bump does for a major one.
    enough = "minor" if old.startswith("0.") else "major"
    assert f"set version to {smallest_bump(old, enough)}" in found(breaking, "patch")[0]
    assert not found(breaking, enough)
    assert not found(doc, None)  # no change, no bump


def _check(root: Path, base: str) -> list[str]:
    return versions_check(Project.load(root), base)


def _main(arguments: list[str]) -> int:
    """quantflux-contract-versions, and its exit status."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "argv", ["quantflux-contract-versions", *arguments])
        try:
            versions_main()
        except SystemExit as stopped:
            return 1 if stopped.code else 0
    return 0


# The check ---------------------------------------------------------------------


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
    needed = smallest_bump(str(_doc(path)["version"]), "patch")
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
    new = smallest_bump(old, "patch")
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
