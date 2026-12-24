"""Classify a contract change by contracts/_change_classes.yaml.

Ported from health-data-registry's contract_changes.py. The classes and the ODCS
paths that belong to each are config (the file's header explains the format);
this module only applies it and reads no git:

    flatten    an ODCS document as {path: leaf value}; list items are named by
               their name, id or property key, so reordering a list is no change
    classify   the changed paths between two versions of a contract, each with
               the class its first matching rule gives, or the config's default
    problems   what is wrong with one contract's change and its version bump

contract_check.py runs it on every contract changed since a base commit.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

CONFIG = Path("contracts/_change_classes.yaml")
LEVELS = ("patch", "minor", "major")
# The version itself is the bump, never a change to classify.
IGNORED = frozenset({"version"})
_KEYS = ("name", "id", "property")
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class ChangeConfigError(ValueError):
    """The config is missing or malformed; nothing is classified."""


@dataclass(frozen=True)
class ChangeClass:
    name: str
    bumps: tuple[str, ...]
    compatible: bool
    description: str


@dataclass(frozen=True)
class Rule:
    change_class: str
    pattern: str
    regex: re.Pattern[str]


@dataclass(frozen=True)
class ChangeConfig:
    classes: tuple[ChangeClass, ...]  # least severe first
    rules: tuple[Rule, ...]
    default: str

    def get(self, name: str) -> ChangeClass:
        for c in self.classes:
            if c.name == name:
                return c
        known = ", ".join(c.name for c in self.classes)
        raise ChangeConfigError(
            f"unknown change class {name!r}; {CONFIG} declares {known}"
        )

    def severity(self, name: str) -> int:
        return [c.name for c in self.classes].index(self.get(name).name)

    def classify_path(self, path: str) -> str:
        for rule in self.rules:
            if rule.regex.fullmatch(path):
                return rule.change_class
        return self.default


def pattern_regex(pattern: str) -> re.Pattern[str]:
    """`**.` matches any prefix (or none), `**` anything, `*` within one step,
    `[*]` any one list item; everything else is literal."""
    tokens = (
        ("**.", r"(?:.*\.)?"),
        ("**", ".*"),
        ("[*]", r"\[[^\]]*\]"),
        ("*", r"[^.\[\]]*"),
    )
    out: list[str] = []
    i = 0
    while i < len(pattern):
        for token, regex in tokens:
            if pattern.startswith(token, i):
                out.append(regex)
                i += len(token)
                break
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def _parse_class(c: Any) -> ChangeClass:
    name = str(c.get("name") or "")
    bumps = tuple(str(b) for b in c.get("bumps") or [])
    if not name or not bumps or not set(bumps) <= set(LEVELS):
        raise ChangeConfigError(
            f"{CONFIG}: class {name!r} needs a name and bumps from {', '.join(LEVELS)}"
        )
    description = str(c.get("description") or "").strip()
    if not isinstance(c.get("compatible"), bool) or not description:
        raise ChangeConfigError(
            f"{CONFIG}: class {name!r} needs compatible: true|false and a description"
        )
    return ChangeClass(name, bumps, bool(c["compatible"]), description)


def _parse_rules(doc: Mapping[str, Any], names: set[str]) -> list[Rule]:
    rules: list[Rule] = []
    for r in doc.get("rules") or []:
        cls = str(r.get("class") or "")
        if cls not in names:
            raise ChangeConfigError(f"{CONFIG}: a rule names unknown class {cls!r}")
        paths = r.get("paths") or []
        if not paths:
            raise ChangeConfigError(f"{CONFIG}: the {cls} rule lists no paths")
        rules.extend(Rule(cls, str(p), pattern_regex(str(p))) for p in paths)
    return rules


def parse_config(doc: Any) -> ChangeConfig:
    """The config, checked strictly: a malformed file refuses everything."""
    if not isinstance(doc, Mapping) or doc.get("version") != 1:
        raise ChangeConfigError(f"{CONFIG}: expected a mapping with version: 1")
    classes = [_parse_class(c) for c in doc.get("classes") or []]
    names = {c.name for c in classes}
    if len(names) != len(classes) or not classes:
        raise ChangeConfigError(f"{CONFIG}: classes must be listed once each")
    default = str(doc.get("default") or "")
    if default not in names or any(c.compatible for c in classes if c.name == default):
        raise ChangeConfigError(
            f"{CONFIG}: default must name a class that is not compatible (fail safe)"
        )
    return ChangeConfig(tuple(classes), tuple(_parse_rules(doc, names)), default)


def load_config(root: Path) -> ChangeConfig:
    path = root / CONFIG
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise ChangeConfigError(
            f"{CONFIG} can't be read ({e}); nothing is classified"
        ) from e
    return parse_config(doc)


def _item_names(node: list[Any]) -> list[str] | None:
    """The key that names each item of a list of mappings, when all differ."""
    for key in _KEYS:
        names = [i.get(key) for i in node]
        if all(isinstance(n, str) and n for n in names) and len(set(names)) == len(
            names
        ):
            return names
    return None


def flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    """{ODCS path: leaf}. Lists of mappings are keyed by name, id or property
    when each item has a distinct one."""
    out: dict[str, Any] = {}
    if isinstance(node, Mapping):
        for k, v in node.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(node, list) and not node:
        pass  # an empty list is no list: its first item changes only that item
    elif isinstance(node, list) and all(isinstance(i, Mapping) for i in node):
        names = _item_names(node) or range(len(node))
        for item, name in zip(node, names, strict=True):
            out.update(flatten(item, f"{prefix}[{name}]"))
    else:
        out[prefix] = node
    return out


@dataclass(frozen=True)
class Change:
    contract_id: str
    old_version: str
    new_version: str
    paths: Mapping[str, str]  # changed path -> class

    @property
    def classes(self) -> frozenset[str]:
        return frozenset(self.paths.values())


def classify(
    old: Mapping[str, Any], new: Mapping[str, Any], config: ChangeConfig
) -> Change:
    a, b = flatten(old), flatten(new)
    changed = sorted(
        p
        for p in a.keys() | b.keys()
        if p not in IGNORED and a.get(p, ...) != b.get(p, ...)
    )
    return Change(
        contract_id=str(new.get("id") or old.get("id") or ""),
        old_version=str(old.get("version") or ""),
        new_version=str(new.get("version") or ""),
        paths={p: config.classify_path(p) for p in changed},
    )


def semver(version: str) -> tuple[int, int, int]:
    m = _SEMVER.fullmatch(version)
    if not m:
        raise ValueError(f"version {version!r} is not MAJOR.MINOR.PATCH")
    return int(m[1]), int(m[2]), int(m[3])


def bump_level(old: str, new: str) -> str | None:
    """'patch', 'minor' or 'major' for a higher version; None when it did not go up."""
    a, b = semver(old), semver(new)
    if b <= a:
        return None
    if b[0] != a[0]:
        return "major"
    return "minor" if b[1] != a[1] else "patch"


def smallest_bump(old: str, level: str) -> str:
    """The smallest version above `old` with a bump of `level`."""
    major, minor, patch = semver(old)
    return {
        "patch": f"{major}.{minor}.{patch + 1}",
        "minor": f"{major}.{minor + 1}.0",
        "major": f"{major + 1}.0.0",
    }[level]


def most_severe(change: Change, config: ChangeConfig) -> ChangeClass | None:
    if not change.classes:
        return None
    return config.get(max(change.classes, key=config.severity))


def problems(change: Change, config: ChangeConfig) -> list[str]:
    """What is wrong with one contract's change, in plain words; [] when it may
    merge."""
    worst = most_severe(change, config)
    if worst is None:
        return []
    cid, old, new = change.contract_id, change.old_version, change.new_version
    shown = ", ".join(f"{p} ({c})" for p, c in list(change.paths.items())[:8])
    more = f" and {len(change.paths) - 8} more" if len(change.paths) > 8 else ""
    try:
        level = bump_level(old, new)
    except ValueError as e:
        return [f"{cid}: {e}"]
    suggested = smallest_bump(old, worst.bumps[0])
    needs = " or ".join(worst.bumps)
    if level is None:
        state = f"is still {old}" if new == old else f"went down from {old} to {new}"
        return [
            f"{cid}: the contract changed ({shown}{more}) but its version {state}; "
            f"bump it to {suggested} (a {worst.name} change needs a {needs} bump)"
        ]
    if level not in worst.bumps:
        return [
            f"{cid}: a {worst.name} change ({shown}{more}) needs a {needs} bump, "
            f"but {old} -> {new} is a {level} bump; set version to {suggested}"
        ]
    return []
