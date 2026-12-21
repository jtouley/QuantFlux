#!/usr/bin/env python3
"""Ratchet on test and code sprawl: known debt sits in a baseline, new debt fails.

Checks (keys carry no line numbers, so editing a file does not churn the baseline):

  test-imports    any module under the tests root imports a test_*.py module (by
                  `import`, `from`, or importlib.import_module). Shared setup
                  belongs in conftest.py or a helper module.
  fixture-dupes   one fixture name is defined in more than one file (a copy, or a
                  shadow of conftest).
  dead-code       vulture, configured in pyproject.toml [tool.vulture]. (--ci only)
  dead-fixtures   pytest --dead-fixtures (pytest-deadfixtures): fixtures nothing
                  requests. (--ci only) Any collection error fails the check: a
                  module that cannot import makes every fixture only it uses
                  look dead.

The fast checks (the first two) read only the AST of the tests tree, so pre-commit
runs them on every commit that touches tests. --ci adds the two that need vulture
and pytest.

The baseline only shrinks:
  - a key in the baseline that no longer occurs fails, so a fix must drop it in
    the same change;
  - --update only drops fixed keys; it never adds one. Adding debt takes
    --accept-new, which prints every key it adds, so the baseline diff in review
    shows exactly what was let in;
  - the baseline records a digest of the settings that decide what counts
    ([tool.check_sprawl], [tool.vulture], .jscpd.json). Changing them fails until
    --accept-new records the new digest, so a loosened setting is never silent.

Usage:
  check_sprawl.py                 fast checks
  check_sprawl.py --ci            every check
  check_sprawl.py --only a,b      just the named checks
  check_sprawl.py --update        drop fixed keys from the baseline (never adds)
  check_sprawl.py --accept-new    also add new keys and record the settings digest

Settings (pyproject.toml, all optional):
  [tool.check_sprawl]
  tests = "tests"                 # tests root
  baseline = ".sprawl-baseline.json"
  checks = ["test-imports", "fixture-dupes", "dead-code", "dead-fixtures"]
  pytest_args = []                # extra args for the pytest --dead-fixtures run
  dead_code_report = []           # only vulture findings under these path
                                  # prefixes count (default: all)
  dead_code_kinds = []            # only these vulture kinds count, e.g.
                                  # ["unused function"] (default: all)
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import TypeGuard

ROOT = Path.cwd()
FAST = ("test-imports", "fixture-dupes")
ALL = (*FAST, "dead-code", "dead-fixtures")


def settings() -> dict[str, object]:
    pyproject = ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text()) if pyproject.exists() else {}
    return dict(data.get("tool", {}).get("check_sprawl", {}))


def str_list(value: object) -> list[str]:
    """A list-of-strings setting or baseline entry; None means empty.

    Anything else is a config error.
    """
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        sys.exit(f"check_sprawl: expected a list of strings, got {value!r}")
    return list(value)


def test_files(tests: Path) -> list[Path]:
    return sorted(p for p in tests.rglob("*.py") if ".venv" not in p.parts)


def parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError:
        return None


def is_fixture(node: ast.AST) -> TypeGuard[ast.FunctionDef | ast.AsyncFunctionDef]:
    if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return False
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if ast.unparse(target).split(".")[-1] == "fixture":
            return True
    return False


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def module_name(path: Path) -> str:
    return ".".join(path.relative_to(ROOT).with_suffix("").parts)


def test_module_suffixes(tests: Path) -> dict[str, set[Path]]:
    """Every dotted name a test_*.py module can be imported as, mapped to the files
    it can name.

    sys.path may sit at any level above it.
    """
    out: dict[str, set[Path]] = defaultdict(set)
    for path in test_files(tests):
        if path.name.startswith("test_"):
            parts = module_name(path).split(".")
            for i in range(len(parts)):
                out[".".join(parts[i:])].add(path)
    return out


def resolve_relative(path: Path, node: ast.ImportFrom) -> str:
    package = module_name(path).split(".")[:-1]
    if node.level > 1:
        package = package[: len(package) - (node.level - 1)]
    return ".".join([*package, *([node.module] if node.module else [])])


def import_candidates(path: Path, node: ast.AST) -> list[str]:
    """Dotted names an import statement could resolve to.

    That is the module, and for `from` each module.name.
    """
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    if isinstance(node, ast.ImportFrom):
        base = resolve_relative(path, node) if node.level else (node.module or "")
        return ([base] if base else []) + [
            f"{base}.{a.name}".lstrip(".") for a in node.names
        ]
    if (
        isinstance(node, ast.Call)
        and ast.unparse(node.func).split(".")[-1] == "import_module"
        and node.args
    ):
        arg = node.args[0]
        return (
            [arg.value]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            else []
        )
    return []


def test_modules_imported(
    path: Path, tree: ast.Module, suffixes: dict[str, set[Path]]
) -> set[str]:
    """The test_* modules one file under the tests root imports.

    A name only counts when it resolves to a real test module other than the file
    itself, so `from pkg.health import test_connection` (a function) is not a
    finding, while `import test_app` from tests/smoke_test_app.py, or from
    tests/sub/test_app.py, is.
    """
    hits = (c for node in ast.walk(tree) for c in import_candidates(path, node))
    return {c.split(".")[-1] for c in hits if suffixes.get(c, set()) - {path}}


def check_test_imports(tests: Path) -> set[str]:
    suffixes = test_module_suffixes(tests)
    found: set[str] = set()
    for path in test_files(tests):
        if (tree := parse(path)) is not None:
            found |= {
                f"{rel(path)} -> {last}"
                for last in test_modules_imported(path, tree, suffixes)
            }
    return found


def check_fixture_dupes(tests: Path) -> set[str]:
    where: dict[str, set[str]] = defaultdict(set)
    for path in test_files(tests):
        if (tree := parse(path)) is None:
            continue
        for node in ast.walk(tree):
            if is_fixture(node):
                where[node.name].add(rel(path))
    return {
        f"{name} @ {f}"
        for name, files in where.items()
        if len(files) > 1
        for f in files
    }


VULTURE_LINE = re.compile(r"^(?P<file>[^:]+):\d+: (?P<what>.+?) \(\d+% confidence")


def check_dead_code(_: Path) -> set[str]:
    proc = subprocess.run(
        [sys.executable, "-m", "vulture"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    if proc.returncode not in (0, 3):  # 3 = dead code found
        sys.exit(f"vulture failed ({proc.returncode}):\n{proc.stderr or proc.stdout}")
    cfg = settings()
    # Optional filters. dead_code_report: only findings under these path prefixes
    # count (vulture still reads every [tool.vulture] path, so code used only by
    # tests counts as used). dead_code_kinds: only these kinds count, e.g. to
    # leave out "unused variable" where dataclass fields are a schema rather than code.
    report = tuple(str_list(cfg.get("dead_code_report")))
    kinds = tuple(str_list(cfg.get("dead_code_kinds")))
    keys = [
        f"{m['file']}: {m['what']}"
        for line in proc.stdout.splitlines()
        if (m := VULTURE_LINE.match(line))
        and (not report or m["file"].startswith(report))
        and (not kinds or m["what"].startswith(kinds))
    ]
    return numbered(keys)


def numbered(keys: list[str]) -> set[str]:
    """Make repeated keys distinct without line numbers.

    A second "unreachable code after 'return'" in one file becomes "... #2", so it
    cannot hide behind the first one's baseline entry.
    """
    seen: Counter[str] = Counter()
    out: set[str] = set()
    for key in keys:
        seen[key] += 1
        out.add(key if seen[key] == 1 else f"{key} #{seen[key]}")
    return out


COLLECTION_ERROR = re.compile(
    r"^ERROR collecting|^(=+ )?.*\b\d+ errors? in [\d.]+s", re.MULTILINE
)
FIXTURE_LINE = re.compile(
    r"^Fixture name: (?P<name>\w+), location: (?P<file>[^:]+):\d+"
)


def check_dead_fixtures(_: Path) -> set[str]:
    extra = str_list(settings().get("pytest_args"))
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--dead-fixtures",
            "-p",
            "no:cacheprovider",
            "-q",
            *extra,
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    # 0 = none dead, 11 = some dead. pytest-deadfixtures returns those even when
    # collection fails, so collection errors are read from the output too: a test
    # that fails to import makes every fixture only it uses look dead.
    if proc.returncode not in (0, 11) or COLLECTION_ERROR.search(proc.stdout):
        sys.exit(
            f"pytest --dead-fixtures failed ({proc.returncode}):\n"
            f"{proc.stdout[-4000:]}{proc.stderr[-2000:]}"
        )
    return {
        f"{m['file']}::{m['name']}"
        for line in proc.stdout.splitlines()
        if (m := FIXTURE_LINE.match(line))
    }


CHECKS: dict[str, Callable[[Path], set[str]]] = {
    "test-imports": check_test_imports,
    "fixture-dupes": check_fixture_dupes,
    "dead-code": check_dead_code,
    "dead-fixtures": check_dead_fixtures,
}

HINTS = {
    "test-imports": "move the shared names into conftest.py or tests/support/",
    "fixture-dupes": "reuse or extend the existing fixture instead of a copy",
    "dead-code": "delete it; if called by name, add it to [tool.vulture]",
    "dead-fixtures": "delete the fixture (and any doc that tells people to use it)",
}


SETTINGS_KEY = "_settings_sha256"


def settings_digest() -> str:
    """Digest of everything that decides what counts, so loosening it fails."""
    pyproject = ROOT / "pyproject.toml"
    tool = (
        tomllib.loads(pyproject.read_text()).get("tool", {})
        if pyproject.exists()
        else {}
    )
    jscpd = ROOT / ".jscpd.json"
    blob = {
        "check_sprawl": tool.get("check_sprawl", {}),
        "vulture": tool.get("vulture", {}),
        "jscpd": json.loads(jscpd.read_text()) if jscpd.exists() else None,
    }
    return hashlib.sha256(
        json.dumps(blob, sort_keys=True, default=str).encode()
    ).hexdigest()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="run every check, including vulture and pytest",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="drop fixed keys from the baseline (never adds)",
    )
    parser.add_argument(
        "--accept-new",
        action="store_true",
        help="also add new keys and record the settings digest (shows each)",
    )
    parser.add_argument(
        "--only", help="comma-separated checks to run, e.g. dead-fixtures"
    )
    return parser.parse_args()


def checks_to_run(args: argparse.Namespace, enabled: list[str]) -> list[str]:
    if args.only:
        wanted = [str(c) for c in str(args.only).split(",")]
        if unknown := [c for c in wanted if c not in enabled]:
            sys.exit(f"unknown or disabled check(s): {unknown}; enabled: {enabled}")
        return wanted
    return (
        enabled
        if (args.ci or args.update or args.accept_new)
        else [c for c in enabled if c in FAST]
    )


def write_baseline(
    path: Path,
    enabled: list[str],
    current: dict[str, set[str]],
    baseline: dict[str, object],
    accept_new: bool,
) -> None:
    out: dict[str, object] = {}
    for name in enabled:
        known = set(str_list(baseline.get(name)))
        found = current.get(name, known)
        kept = found if accept_new else found & known
        for key in sorted(known - kept):
            print(f"{name}: - {key}")
        for key in sorted(kept - known):
            print(f"{name}: + {key}   <-- NEW DEBT ACCEPTED")
        if not accept_new and (skipped := found - known):
            print(
                f"{name}: {len(skipped)} new finding(s) NOT added; "
                "fix them, or rerun with --accept-new"
            )
        out[name] = sorted(kept)
    digest = settings_digest()
    if accept_new or baseline.get(SETTINGS_KEY) == digest:
        out[SETTINGS_KEY] = digest
    else:
        # Missing or changed: keep what was recorded (or nothing), so the check
        # still fails until --accept-new.
        if SETTINGS_KEY in baseline:
            out[SETTINGS_KEY] = baseline[SETTINGS_KEY]
        print(
            "settings digest missing or changed; "
            "review the settings, then rerun with --accept-new"
        )
    path.write_text(json.dumps(out, indent=2) + "\n")


def report(name: str, found: set[str], known: set[str], baseline_name: str) -> bool:
    """Print what changed for one check against its baseline; True on failure."""
    new, fixed = sorted(found - known), sorted(known - found)
    if new:
        print(f"\n{name}: {len(new)} new (fix: {HINTS[name]})")
        print("\n".join(f"  + {k}" for k in new))
    if fixed:
        print(
            f"\n{name}: {len(fixed)} fixed but still in {baseline_name}; "
            "run with --update to drop it"
        )
        print("\n".join(f"  - {k}" for k in fixed))
    if not new and not fixed:
        print(f"{name}: ok ({len(known)} baselined)")
    return bool(new or fixed)


def enabled_checks(cfg: dict[str, object]) -> list[str]:
    names = str_list(cfg.get("checks", list(ALL)))
    if unknown := [c for c in names if c not in CHECKS]:
        sys.exit(
            f"[tool.check_sprawl] checks has unknown name(s) {unknown}; "
            f"known: {list(CHECKS)}"
        )
    return names


def settings_changed(baseline: dict[str, object], baseline_name: str) -> bool:
    recorded = baseline.get(SETTINGS_KEY)
    if recorded == settings_digest():
        return False
    what = "is missing from" if recorded is None else "does not match"
    print(
        "\nsettings: the digest of [tool.check_sprawl], [tool.vulture] and "
        f".jscpd.json {what} {baseline_name}.\n  If the change loosens what "
        "counts, revert it; otherwise rerun with --accept-new to record it."
    )
    return True


def main() -> int:
    args = parse_args()
    cfg = settings()
    tests = ROOT / str(cfg.get("tests", "tests"))
    baseline_path = ROOT / str(cfg.get("baseline", ".sprawl-baseline.json"))
    enabled = enabled_checks(cfg)
    run = checks_to_run(args, enabled)

    baseline: dict[str, object] = (
        json.loads(baseline_path.read_text()) if baseline_path.exists() else {}
    )
    current = {name: CHECKS[name](tests) for name in run}

    if args.update or args.accept_new:
        write_baseline(baseline_path, enabled, current, baseline, args.accept_new)
        return 0
    failures = [
        report(
            name, current[name], set(str_list(baseline.get(name))), baseline_path.name
        )
        for name in run
    ]
    failures.append(settings_changed(baseline, baseline_path.name))
    return 1 if any(failures) else 0


if __name__ == "__main__":
    sys.exit(main())
