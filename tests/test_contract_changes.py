"""Contract change classes and the contract-version check.

Ported from health-data-registry's tests/test_contract_compatibility.py, without
its owner-decision, hub and kept-history cases. Nothing lists a contract, a
class or a rule by hand: the tests run over every contract in contracts/ and
every class and rule in contracts/_change_classes.yaml.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from release_fixtures import CHECKOUT, git, repo

from quantflux_research import contract_changes, contract_check
from quantflux_research.contract_changes import (
    ChangeConfigError,
    classify,
    load_config,
    problems,
    smallest_bump,
)
from quantflux_research.contracts import load_contracts

CONFIG = load_config(CHECKOUT)
CONTRACT_FILES = sorted(
    p.relative_to(CHECKOUT) for p in (CHECKOUT / "contracts").rglob("*.odcs.yaml")
)
RULES = [(r.change_class, r.pattern) for r in CONFIG.rules]


def _doc(path: Path) -> dict[str, Any]:
    return dict(yaml.safe_load((CHECKOUT / path).read_text()))


def _concrete(pattern: str) -> str:
    """One path a pattern matches: [*] -> [x], ** -> nothing (or one step after
    a dot), * -> x."""
    p = pattern.replace("**.", "").replace("[*]", "[x]")
    return p.replace(".**", ".leaf").replace("**", "").replace("*", "x")


def _skeleton(path: str, leaf: object) -> dict[str, Any]:
    """The smallest ODCS-shaped document whose only leaf is at `path`."""
    steps = re.findall(r"([^.\[\]]+)|\[([^\]]*)\]", path)
    root: dict[str, Any] = {}
    node: Any = root
    for i, (key, item) in enumerate(steps):
        last = i == len(steps) - 1
        if not key:
            entry: dict[str, Any] = {"name": item}
            node.append(entry)
            node = entry
            if last:
                entry["value"] = leaf
        elif last:
            node[key] = leaf
        else:
            node[key] = [] if steps[i + 1][1] else {}
            node = node[key]
    return root


# The config --------------------------------------------------------------------


def test_the_config_is_strict_and_fails_safe() -> None:
    assert not CONFIG.get(CONFIG.default).compatible
    good = yaml.safe_load((CHECKOUT / contract_changes.CONFIG).read_text())
    first, rest = good["classes"][0], good["classes"][1:]
    for broken in (
        {**good, "version": 2},
        # a default that is compatible would let an unknown path through
        {**good, "default": "metadata"},
        {**good, "rules": [{"class": "nonsense", "paths": ["x"]}]},
        {**good, "rules": [{"class": "metadata", "paths": []}]},
        {**good, "classes": [{**first, "bumps": ["tiny"]}, *rest]},
        {**good, "classes": [{**first, "description": ""}, *rest]},
    ):
        with pytest.raises(ChangeConfigError):
            contract_changes.parse_config(broken)
    with pytest.raises(ChangeConfigError):
        load_config(CHECKOUT / "no-such-root")


@pytest.mark.parametrize(("change_class", "pattern"), RULES)
def test_every_rule_classifies_a_synthetic_change_as_declared(
    change_class: str, pattern: str
) -> None:
    """No rule is dead (shadowed by an earlier rule of another class) and
    flatten reads the path the config means."""
    path = _concrete(pattern)
    change = classify(_skeleton(path, "old"), _skeleton(path, "new"), CONFIG)
    assert list(change.paths) == [path], change.paths
    assert change.paths[path] == change_class


@pytest.mark.parametrize("change_class", [c.name for c in CONFIG.classes])
def test_every_class_has_a_synthetic_change(change_class: str) -> None:
    paths = [_concrete(p) for c, p in RULES if c == change_class]
    if change_class == CONFIG.default:
        paths.append("schema[x].properties[y].notListedAnywhere")
    assert paths and all(CONFIG.classify_path(p) == change_class for p in paths)


def test_only_metadata_needs_no_new_build() -> None:
    assert [c.name for c in CONFIG.classes if c.compatible] == ["metadata"]
    assert [c.bumps for c in CONFIG.classes if c.compatible] == [("patch",)]
    assert all("patch" not in c.bumps for c in CONFIG.classes if not c.compatible)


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


def test_an_empty_list_is_no_list() -> None:
    """The first quality rule of a table changes only that rule's paths."""
    old = {"schema": [{"name": "t", "quality": []}]}
    new = {"schema": [{"name": "t", "quality": [{"name": "q", "mustBe": 0}]}]}
    assert classify(old, new, CONFIG).classes == {"rules"}


def test_flatten_names_list_items_so_reordering_is_no_change() -> None:
    doc = _doc(Path("contracts/massive_splits.odcs.yaml"))
    turned = json.loads(json.dumps(doc))
    turned["schema"][0]["properties"].reverse()
    assert not classify(doc, turned, CONFIG).paths
    flat = contract_changes.flatten(doc)
    column = "schema[massive_splits].properties[symbol]"
    assert flat[f"{column}.customProperties[sourceField].value"] == "ticker"


# Every contract ----------------------------------------------------------------


def _metadata_change(doc: dict[str, Any]) -> dict[str, Any]:
    new = json.loads(json.dumps(doc))
    new["description"]["purpose"] = str(new["description"]["purpose"]) + " (reworded)"
    return new


def _schema_change(doc: dict[str, Any]) -> dict[str, Any]:
    new = json.loads(json.dumps(doc))
    prop = new["schema"][0]["properties"][0]
    prop["required"] = not prop.get("required", False)
    return new


@pytest.mark.parametrize("path", CONTRACT_FILES, ids=str)
def test_every_contract_change_needs_a_bump_of_its_class(path: Path) -> None:
    doc = _doc(path)
    old = str(doc["version"])
    meta, schema = _metadata_change(doc), _schema_change(doc)
    assert classify(doc, meta, CONFIG).classes == {"metadata"}
    assert classify(doc, schema, CONFIG).classes == {CONFIG.default}

    def found(new: dict[str, Any], level: str | None) -> list[str]:
        version = smallest_bump(old, level) if level else old
        return problems(classify(doc, {**new, "version": version}, CONFIG), CONFIG)

    assert f"bump it to {smallest_bump(old, 'patch')}" in found(meta, None)[0]
    assert not found(meta, "patch")
    assert "needs a patch bump" in found(meta, "minor")[0]
    assert f"set version to {smallest_bump(old, 'minor')}" in found(schema, "patch")[0]
    assert not found(schema, "minor") and not found(schema, "major")
    assert not found(doc, None)  # no change, no bump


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
    assert contract_check.check(root, base) == []
    assert contract_check.main(["--base", base, "--root", str(root)]) == 0
    # a base that names no commit: refused, never a pass
    assert contract_check.main(["--base", "no-such-ref", "--root", str(root)]) == 1


def test_the_check_fails_a_change_without_a_bump(tmp_path: Path) -> None:
    root, base = repo(tmp_path)
    path = _contract(root)
    needed = smallest_bump(str(_doc(path)["version"]), "patch")
    _reword(path)
    found = contract_check.check(root, base)
    assert len(found) == 1 and f"bump it to {needed}" in found[0]
    assert contract_check.main(["--base", base, "--root", str(root)]) == 1


def test_the_check_compares_with_the_merge_base_not_the_tip(tmp_path: Path) -> None:
    root, base = repo(tmp_path)
    git(root, "checkout", "-q", "-b", "side")
    _reword(_contract(root))
    git(root, "commit", "-q", "-am", "reworded on the side branch")
    git(root, "checkout", "-q", "main")
    (root / "note.txt").write_text("unrelated\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "main moved on")
    # the side branch's change is not this tree's, whatever the other tip holds
    assert contract_check.check(root, "side") == []


def test_a_stale_product_port_fails_once_the_contract_is_bumped(
    tmp_path: Path,
) -> None:
    root, base = repo(tmp_path)
    path = root / "contracts" / "models" / "fct_daily_bars.odcs.yaml"
    _reword(path)
    old = load_contracts(CHECKOUT / "contracts")["fct_daily_bars"].version
    new = smallest_bump(old, "patch")
    path.write_text(path.read_text().replace(f"version: {old}", f"version: {new}", 1))
    found = contract_check.check(root, base)
    assert len(found) == 1 and "data products do not load" in found[0]
    assert f"fct_daily_bars is version {new}" in found[0]
    for product in (root / "products").glob("*.odps.yaml"):
        document = yaml.safe_load(product.read_text())
        ports = [*document.get("inputPorts", []), *document["outputPorts"]]
        for port in ports:
            if port["contractId"] == "fct_daily_bars":
                port["version"] = new
        product.write_text(yaml.safe_dump(document))
    assert contract_check.check(root, base) == []


def test_a_new_contract_passes_and_a_deleted_or_renamed_one_fails(
    tmp_path: Path,
) -> None:
    root, base = repo(tmp_path)
    path = root / "contracts" / "models" / "int_split_events.odcs.yaml"
    path.unlink()
    assert any("was deleted" in f for f in contract_check.check(root, base))
    git(root, "checkout", "-q", "--", ".")
    # the same id under another file name: not yet tracked, still seen
    moved = path.with_name("int_split_events_v2.odcs.yaml")
    path.rename(moved)
    assert any("was renamed" in f for f in contract_check.check(root, base))
    moved.rename(path)
    # a contract new since the base needs no bump: declared in a repo with no
    # contracts at its base
    empty = tmp_path / "empty"
    (empty / "contracts").mkdir(parents=True)
    (empty / "contracts" / "_change_classes.yaml").write_text(
        (CHECKOUT / contract_changes.CONFIG).read_text()
    )
    git(empty, "init", "-q", "-b", "main")
    git(empty, "add", "-A")
    git(empty, "commit", "-q", "-m", "base")
    start = git(empty, "rev-parse", "HEAD")
    for name in ("contracts", "products"):
        for source in (CHECKOUT / name).rglob("*.yaml"):
            target = empty / source.relative_to(CHECKOUT)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source.read_text())
    assert contract_check.check(empty, start) == []
