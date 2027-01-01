"""The contract-version check on QuantFlux's own contracts.

covenant's tests hold its change classes and their rules. Here: every contract
needs the bump its change asks for, every customProperties key in use has a
rule of its own, and our command fails a change without a bump. Nothing lists a
contract by hand: the tests run over every one in contracts/.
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
from release_fixtures import CHECKOUT, git, repo

from quantflux_research.generate import versions_main
from quantflux_research.project import tables

CONTRACT_FILES = sorted(
    p.relative_to(CHECKOUT) for p in (CHECKOUT / "contracts").rglob("*.odcs.yaml")
)
# covenant ships its change classes as a file, which a project may keep a copy of.
CLASSES = Path(versions.__file__).with_name("change_classes.yaml")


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


# Every custom property --------------------------------------------------------


def _without_custom_properties(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_custom_properties(inner)
            for key, inner in value.items()
            if key != "customProperties"
        }
    if isinstance(value, list):
        return [_without_custom_properties(inner) for inner in value]
    return value


def _only_named_rules() -> dict[str, Any]:
    """covenant's classes with no rules but those that name a customProperties
    key, then a class of its own for each such key that none of them matches."""
    config = yaml.safe_load(CLASSES.read_text())
    config["classes"].append(
        {
            "name": "unnamed",
            "bumps": ["major"],
            "compatible": False,
            "description": "No rule names it.",
        }
    )
    named = (
        {
            "class": rule["class"],
            "paths": [p for p in rule["paths"] if "customProperties[" in p],
        }
        for rule in config["rules"]
    )
    config["rules"] = [rule for rule in named if rule["paths"]] + [
        {"class": "unnamed", "paths": ["**customProperties[*]**"]},
        {"class": "metadata", "paths": ["**"]},
    ]
    return config


def test_every_custom_property_in_use_has_a_rule_of_its_own(tmp_path: Path) -> None:
    """Each customProperties key a contract uses is classified by a rule that
    names it, not by the default."""
    # The check shows the most severe paths first, and "unnamed" is the last class.
    root, _ = repo(tmp_path)
    _write(root / "contracts" / "_change_classes.yaml", _only_named_rules())
    used = [p for p in CONTRACT_FILES if "customProperties" in (root / p).read_text()]
    assert used
    # The base has none, so every key in use is a change since it.
    for path in used:
        _write(root / path, _without_custom_properties(_doc(path)))
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "no custom properties")
    base = git(root, "rev-parse", "HEAD")
    for path in used:
        (root / path).write_text((CHECKOUT / path).read_text())
    found = _check(root, base)
    assert {str(_doc(p)["id"]) for p in used} <= {line.split(":")[0] for line in found}
    assert [line for line in found if "(unnamed)" in line] == []
    # One that no rule names is told apart.
    document = _doc(used[0])
    document.setdefault("customProperties", []).append(
        {"property": "namedByNoRule", "value": 1}
    )
    _write(root / used[0], document)
    said = [line for line in _check(root, base) if "(unnamed)" in line]
    assert any("customProperties[namedByNoRule].value (unnamed)" in s for s in said)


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
