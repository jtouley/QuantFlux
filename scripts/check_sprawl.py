#!/usr/bin/env python3
"""Ratchet on test and code sprawl: known debt sits in a baseline, new debt fails.

Checks (keys carry no line numbers, so editing a file does not churn the baseline):

  test-imports    a test_*.py module imports from another test_*.py module. Shared
                  setup belongs in conftest.py or tests/support/, not a sibling test.
  fixture-dupes   one fixture name is defined in more than one file (a copy, or a
                  shadow of conftest).
  dead-code       vulture, configured in pyproject.toml [tool.vulture].    (--ci only)
  dead-fixtures   pytest --dead-fixtures (pytest-deadfixtures): fixtures nothing
                  requests. Collection must succeed first.               (--ci only)

The fast checks (the first two) read only the AST of the tests tree and take well
under a second, so pre-commit runs them on every commit that touches tests. --ci
adds the two that need vulture and pytest.

The baseline only shrinks. A key in the baseline that no longer occurs also fails,
so fixing a finding means removing it from the baseline (`--update`) in the same
change; nothing fixed can quietly return.

Usage:
  check_sprawl.py                        fast checks
  check_sprawl.py --ci                   every check
  check_sprawl.py --only dead-fixtures   just the named checks
  check_sprawl.py --update               rewrite the baseline (every check)

Settings (pyproject.toml, all optional):
  [tool.check_sprawl]
  tests = "tests"                 # tests root
  baseline = ".sprawl-baseline.json"
  checks = ["test-imports", "fixture-dupes", "dead-code", "dead-fixtures"]
  pytest_args = []                # extra args for the pytest runs
  dead_code_report = []           # only vulture findings under these path prefixes
                                  # count (default: all)
  dead_code_kinds = []            # only these vulture kinds count, e.g.
                                  # ["unused function"] (default: all)
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path

ROOT = Path.cwd()
FAST = ("test-imports", "fixture-dupes")
ALL = (*FAST, "dead-code", "dead-fixtures")
# Vulture findings about code paths name no symbol (e.g. "unreachable code after
# 'return'"), so their key also names the enclosing function.
UNNAMED_KINDS = ("unreachable", "unsatisfiable", "redundant")


def settings() -> dict[str, object]:
    pyproject = ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text()) if pyproject.exists() else {}
    return dict(data.get("tool", {}).get("check_sprawl", {}))


def setting_list(key: str, default: Iterable[str] = ()) -> list[str]:
    value = settings().get(key, list(default))
    if not isinstance(value, list):
        sys.exit(f"[tool.check_sprawl] {key} must be a list, got {value!r}")
    return [str(v) for v in value]


def test_files(tests: Path) -> list[Path]:
    return sorted(p for p in tests.rglob("*.py") if ".venv" not in p.parts)


def parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return None


def is_fixture(node: ast.AST) -> bool:
    if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return False
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if ast.unparse(target).split(".")[-1] == "fixture":
            return True
    return False


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def imported_modules(node: ast.AST) -> list[str]:
    """Every module name an import can bind, including `from tests import test_x`."""
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    base = node.module or ""
    # `from tests import test_x` and `from . import test_x`
    names = [f"{base}.{a.name}".lstrip(".") for a in node.names]
    return ([base] if base else []) + names


def test_modules_imported(tree: ast.Module, test_stems: set[str]) -> set[str]:
    """The test modules one file imports from (`from tests.test_x import test_y`
    names test_x only: test_y is a function, not a module)."""
    mods = (mod for node in ast.walk(tree) for mod in imported_modules(node))
    return {mod.split(".")[-1] for mod in mods} & test_stems


def check_test_imports(tests: Path) -> set[str]:
    paths = [p for p in test_files(tests) if p.name.startswith("test_")]
    stems = {p.stem for p in paths}
    found: set[str] = set()
    for path in paths:
        if (tree := parse(path)) is not None:
            imported = test_modules_imported(tree, stems - {path.stem})
            found |= {f"{rel(path)} -> {last}" for last in imported}
    return found


def check_fixture_dupes(tests: Path) -> set[str]:
    where: dict[str, set[str]] = defaultdict(set)
    for path in test_files(tests):
        if (tree := parse(path)) is None:
            continue
        for node in ast.walk(tree):
            if is_fixture(node):
                where[node.name].add(rel(path))  # type: ignore[attr-defined]
    dupes = [name for name, files in where.items() if len(files) > 1]
    return {f"{name} @ {f}" for name in dupes for f in where[name]}


VULTURE_LINE = re.compile(
    r"^(?P<file>[^:]+):(?P<line>\d+): (?P<what>.+?) \(\d+% confidence"
)


def enclosing_function(path: Path, line: int) -> str:
    """The innermost function around a line, or <module> when there is none."""
    tree = parse(path)
    nodes = ast.walk(tree) if tree is not None else ()
    funcs = [
        node
        for node in nodes
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.lineno <= line <= (node.end_lineno or node.lineno)
    ]
    return max(funcs, key=lambda f: f.lineno).name if funcs else "<module>"


def vulture_key(match: re.Match[str]) -> str:
    key = f"{match['file']}: {match['what']}"
    if match["what"].startswith(UNNAMED_KINDS):
        func = enclosing_function(ROOT / match["file"], int(match["line"]))
        key += f" in {func}"
    return key


def unique_keys(keys: Iterable[str]) -> set[str]:
    """Number repeats (`key #2`, `key #3`) so equal findings do not collapse."""
    seen: Counter[str] = Counter()
    unique: set[str] = set()
    for key in keys:
        seen[key] += 1
        unique.add(key if seen[key] == 1 else f"{key} #{seen[key]}")
    return unique


def run_module(args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", *args]
    return subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, check=False)


def check_dead_code(_: Path) -> set[str]:
    proc = run_module(["vulture"])
    if proc.returncode not in (0, 3):  # 3 = dead code found
        sys.exit(f"vulture failed ({proc.returncode}):\n{proc.stderr or proc.stdout}")
    # dead_code_report: only findings under these path prefixes count (vulture
    # still reads every [tool.vulture] path, so code used only by tests counts as
    # used). dead_code_kinds: only these kinds count, e.g. to leave out "unused
    # variable" where model fields are a schema rather than code.
    report = tuple(setting_list("dead_code_report"))
    kinds = tuple(setting_list("dead_code_kinds"))
    matches = [
        m
        for line in proc.stdout.splitlines()
        if (m := VULTURE_LINE.match(line))
        and (not report or m["file"].startswith(report))
        and (not kinds or m["what"].startswith(kinds))
    ]
    return unique_keys(vulture_key(m) for m in matches)


FIXTURE_LINE = re.compile(r"^Fixture name: (?P<name>\w+), location: (?P<file>[^:]+):")


def run_pytest(args: list[str], ok: tuple[int, ...]) -> str:
    extra = setting_list("pytest_args")
    proc = run_module(["pytest", *args, "-q", "-p", "no:cacheprovider", *extra])
    if proc.returncode not in ok:
        out = f"{proc.stdout[-4000:]}{proc.stderr[-2000:]}"
        sys.exit(f"pytest {' '.join(args)} failed ({proc.returncode}):\n{out}")
    return proc.stdout


def check_dead_fixtures(_: Path) -> set[str]:
    # pytest-deadfixtures exits 11 even when a module fails to import, and every
    # fixture only that module uses then looks dead. So collect first, strictly.
    run_pytest(["--collect-only"], ok=(0,))
    # 0 = none dead, 11 = some dead; anything else makes the result untrustworthy.
    lines = run_pytest(["--dead-fixtures"], ok=(0, 11)).splitlines()
    matches = (m for line in lines if (m := FIXTURE_LINE.match(line)))
    return {f"{m['file']}::{m['name']}" for m in matches}


CHECKS: dict[str, Callable[[Path], set[str]]] = {
    "test-imports": check_test_imports,
    "fixture-dupes": check_fixture_dupes,
    "dead-code": check_dead_code,
    "dead-fixtures": check_dead_fixtures,
}

HINTS = {
    "test-imports": "move shared names into conftest.py or tests/support/",
    "fixture-dupes": "reuse or extend the existing fixture instead of a copy",
    "dead-code": "delete it; if it is used by name, add it to [tool.vulture]",
    "dead-fixtures": "delete the fixture (and any doc that tells people to use it)",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--ci", action="store_true", help="run every check")
    parser.add_argument("--update", action="store_true", help="rewrite the baseline")
    parser.add_argument("--only", help="comma-separated checks, e.g. dead-fixtures")
    return parser.parse_args()


def enabled_checks() -> list[str]:
    enabled = setting_list("checks", ALL)
    if unknown := [c for c in enabled if c not in CHECKS]:
        sys.exit(f"unknown check(s) in [tool.check_sprawl] checks: {unknown}")
    return enabled


def checks_to_run(args: argparse.Namespace, enabled: list[str]) -> list[str]:
    if args.only:
        wanted = args.only.split(",")
        if unknown := [c for c in wanted if c not in enabled]:
            sys.exit(f"unknown or disabled check(s): {unknown}; enabled: {enabled}")
        return wanted
    return enabled if (args.ci or args.update) else [c for c in enabled if c in FAST]


def print_changes(name: str, old: set[str], new: set[str]) -> None:
    added, removed = sorted(new - old), sorted(old - new)
    print(f"{name}: {len(new)} in baseline (+{len(added)} -{len(removed)})")
    for key in added:
        print(f"  + {key}")
    for key in removed:
        print(f"  - {key}")
    if added:
        print(f"WARNING: {name}: {len(added)} new finding(s) added; fix them instead")


def write_baseline(
    path: Path, enabled: list[str], current: dict[str, set[str]], baseline: dict
) -> None:
    out = {n: sorted(current.get(n, set(baseline.get(n, [])))) for n in enabled}
    path.write_text(json.dumps(out, indent=2) + "\n")
    for name in current:
        print_changes(name, set(baseline.get(name, [])), current[name])


def report(name: str, found: set[str], known: set[str], baseline_name: str) -> bool:
    """Print what changed for one check against its baseline; True on failure."""
    new, fixed = sorted(found - known), sorted(known - found)
    if new:
        print(f"\n{name}: {len(new)} new (fix: {HINTS[name]})")
        print("\n".join(f"  + {k}" for k in new))
    if fixed:
        print(f"\n{name}: {len(fixed)} fixed but still in {baseline_name}; --update")
        print("\n".join(f"  - {k}" for k in fixed))
    if not new and not fixed:
        print(f"{name}: ok ({len(known)} baselined)")
    return bool(new or fixed)


def main() -> int:
    args = parse_args()
    cfg = settings()
    tests = ROOT / str(cfg.get("tests", "tests"))
    baseline_path = ROOT / str(cfg.get("baseline", ".sprawl-baseline.json"))
    enabled = enabled_checks()
    selected = checks_to_run(args, enabled)

    text = baseline_path.read_text() if baseline_path.exists() else "{}"
    baseline: dict[str, list[str]] = json.loads(text)
    current = {name: CHECKS[name](tests) for name in selected}

    if args.update:
        write_baseline(baseline_path, enabled, current, baseline)
        return 0
    failures = [
        report(name, current[name], set(baseline.get(name, [])), baseline_path.name)
        for name in selected
    ]
    return 1 if any(failures) else 0


if __name__ == "__main__":
    sys.exit(main())
