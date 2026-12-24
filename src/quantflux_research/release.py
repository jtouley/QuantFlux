"""Which build is served, and why: the gate, the serving log, the build diff.

The gate (`judge`) is ported from health-data-registry's release_gate.py. It
reads dbt's own record of the run, never only its exit code, and sorts every
result into:

    model error   a model failed to build, or one the project declares has no
                  result
    rule error    a test could not run: it errored, has no result, or a contract
                  rule has no test in the dbt project at all
    rule failed   a test ran and its data broke it
    skipped       a model or test dbt skipped because something before it failed
                  (kept apart, so one failed rule is not read as failed models)
    warning       a warning-severity rule failed: served, and recorded

A build passes only when every model built and every test passed or warned. The
expected tests are the ones dbt's manifest.json declares, plus one per contract
quality rule, so a test that was skipped, renamed or never ran holds the build.
Unlike the registry, a failed error rule is never served (hard rule: a build
that fails a test never becomes LATEST).

The serving log, rollback and build diff are ported from coffee-data-tracker's
quality.py (serve, rollback, build_diff, compare_hashes). builds/LATEST moves
only through `serve`, which first appends who, what, when, from, to and why to
builds/serving_log.jsonl. That file is only ever appended to.
"""

import getpass
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from quantflux_research.build_manifest import BUILD_ID_ENV

LATEST = "LATEST"
SERVING_LOG = "serving_log.jsonl"
ACTIONS = ("serve", "rollback", "accept_shrink", "hold")
# The shrink guard: a mart that loses more than this share of its rows against
# the build LATEST names holds LATEST until the owner accepts it.
SHRINK_LIMIT = 0.01
MART_SCHEMA = "marts."
BUILT_TYPES = ("model", "seed", "snapshot")
TEST_TYPES = ("test", "unit_test")


# -------------------------------------------------------------------- the gate


@dataclass
class Verdict:
    """One dbt run, sorted. Each item is {node, status, message}."""

    model_errors: list[dict[str, str]] = field(default_factory=list)
    rule_errors: list[dict[str, str]] = field(default_factory=list)
    rule_failures: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    warnings: list[dict[str, str]] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    models_built: int = 0
    tests_passed: int = 0

    @property
    def passed(self) -> bool:
        return not (
            self.incomplete
            or self.model_errors
            or self.rule_errors
            or self.rule_failures
            or self.skipped
        )

    def reason(self) -> str:
        """Why the build is held, in plain words; empty when it passed."""
        parts = list(self.incomplete)
        for items, what in (
            (self.model_errors, "model(s) failed to build"),
            (self.rule_errors, "rule(s) could not run"),
            (self.rule_failures, "rule(s) failed"),
            (self.skipped, "model(s) or rule(s) skipped after a failure"),
        ):
            if items:
                names = ", ".join(i["node"] for i in items)
                parts.append(f"{len(items)} {what} ({names})")
        return "; ".join(parts)

    def record(self) -> dict[str, Any]:
        return {**asdict(self), "status": "pass" if self.passed else "hold"}


def _read(path: Path) -> Mapping[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, Mapping) else None


def _kind(uid: str, node: Mapping[str, Any]) -> str:
    return str(node.get("resource_type") or uid.split(".", 1)[0])


def _name(uid: str, node: Mapping[str, Any]) -> str:
    parts = uid.split(".")
    return str(node.get("name") or (parts[2] if len(parts) > 2 else uid))


def _sort_result(
    verdict: Verdict, result: Mapping[str, Any], node: Mapping[str, Any]
) -> None:
    uid = str(result.get("unique_id", ""))
    kind, status = _kind(uid, node), str(result.get("status", ""))
    item = {
        "node": _name(uid, node),
        "status": status,
        "message": str(result.get("message") or "")[:500],
    }
    if status == "skipped":
        verdict.skipped.append(item)
    elif kind in TEST_TYPES:
        if status == "pass":
            verdict.tests_passed += 1
            return
        sorted_to = {"warn": verdict.warnings, "fail": verdict.rule_failures}
        # error, or a status this gate does not know: it did not run
        sorted_to.get(status, verdict.rule_errors).append(item)
    elif kind in BUILT_TYPES and status == "success":
        verdict.models_built += 1
    elif kind in BUILT_TYPES or status != "success":  # anything else fails closed
        verdict.model_errors.append(item)


def _unreached(
    verdict: Verdict, nodes: Mapping[str, Any], seen: set[str], expected: set[str]
) -> None:
    """Each node the project declares that the run never reached, and each
    contract rule the project has no test for."""
    declared = set()
    for uid, node in nodes.items():
        kind, name = _kind(uid, node), _name(uid, node)
        if kind in TEST_TYPES:
            declared.add(name)
        if uid in seen:
            continue
        if kind in BUILT_TYPES:
            item = {"node": name, "status": "no result", "message": "not built"}
            verdict.model_errors.append(item)
        elif kind in TEST_TYPES:
            item = {"node": name, "status": "no result", "message": "never ran"}
            verdict.rule_errors.append(item)
    for name in sorted(expected - declared):
        message = "a contract rule with no test in the dbt project"
        item = {"node": name, "status": "no result", "message": message}
        verdict.rule_errors.append(item)


def judge(target: Path, expected: Iterable[str], build_id: str) -> Verdict:
    """Sort one dbt build (run_results.json and manifest.json in `target`).

    `expected` names the test of every contract quality rule; the other tests
    come from dbt's manifest. `build_id` must be the one the run record names.
    """
    verdict = Verdict()
    results, manifest = (
        _read(target / "run_results.json"),
        _read(target / "manifest.json"),
    )
    if results is None or manifest is None:
        verdict.incomplete.append(
            "dbt's run record could not be read, so nothing was judged"
        )
        return verdict
    nodes = {**(manifest.get("nodes") or {}), **(manifest.get("unit_tests") or {})}
    rows = results.get("results") or []
    seen: set[str] = set()
    for result in rows:
        uid = str(result.get("unique_id", ""))
        seen.add(uid)
        _sort_result(verdict, result, nodes.get(uid) or {})
    _unreached(verdict, nodes, seen, set(expected))
    if not rows:
        verdict.incomplete.append("dbt's run record lists nothing built or tested")
    meta = results.get("metadata") or {}
    invocation = str(meta.get("invocation_id") or "")
    if invocation != str((manifest.get("metadata") or {}).get("invocation_id") or "?"):
        verdict.incomplete.append(
            "dbt's run record and its manifest come from different runs"
        )
    if (meta.get("env") or {}).get(BUILD_ID_ENV) != build_id:
        verdict.incomplete.append("dbt's run record does not name this build")
    return verdict


# ------------------------------------------------------------- the serving log


def latest_id(builds: Path) -> str | None:
    """The build id builds/LATEST names; None before the first build."""
    pointer = builds / LATEST
    return pointer.read_text().strip() if pointer.is_file() else None


def serving_log(builds: Path) -> list[dict[str, Any]]:
    path = builds / SERVING_LOG
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def _append(builds: Path, entry: Mapping[str, Any]) -> None:
    builds.mkdir(parents=True, exist_ok=True)
    with (builds / SERVING_LOG).open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry, sort_keys=True) + "\n")
        log.flush()
        os.fsync(log.fileno())


def _entry(
    builds: Path, build_id: str, action: str, reason: str, to: str | None
) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    if not reason.strip():
        raise ValueError("a serving log entry needs a reason")
    return {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "who": getpass.getuser(),
        "action": action,
        "build_id": build_id,
        "from": latest_id(builds),
        "to": to,
        "reason": reason.strip(),
    }


def serve(builds: Path, build_id: str, *, action: str = "serve", reason: str) -> None:
    """Point builds/LATEST at a build. The one place LATEST moves; the move is
    logged first, so no move is ever unrecorded. The caller has checked that the
    build passed."""
    if not (builds / build_id / "manifest.json").is_file():
        raise ValueError(f"no build {build_id} that passed its tests")
    _append(builds, _entry(builds, build_id, action, reason, build_id))
    with NamedTemporaryFile("w", dir=builds, delete=False) as temporary:
        temporary.write(build_id + "\n")
        temporary.flush()
        os.fsync(temporary.fileno())
    os.replace(temporary.name, builds / LATEST)


def hold(builds: Path, build_id: str, reason: str) -> None:
    """Record that a build passed its tests but LATEST stayed where it was."""
    _append(builds, _entry(builds, build_id, "hold", reason, latest_id(builds)))


def replaced_by(builds: Path, build_id: str) -> str | None:
    """The build LATEST named before it last moved to `build_id`."""
    for entry in reversed(serving_log(builds)):
        if entry["to"] == build_id and entry["from"] not in (None, build_id):
            return str(entry["from"])
    return None


def rolled_back(builds: Path, build_id: str) -> str | None:
    """Why the owner last moved LATEST off this build, unless a later decision
    served it again."""
    for entry in reversed(serving_log(builds)):
        if entry["action"] == "hold":
            continue
        if entry["to"] == build_id:
            return None
        if entry["action"] == "rollback" and entry["from"] == build_id:
            return str(entry["reason"])
    return None


# -------------------------------------------------------------- the build diff


def _contract_changes(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict:
    """`old` and `new` map contract id -> {version, sha256}; sha256 is None for a
    build from before contract hashes were pinned."""

    def differs(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
        hashed = a.get("sha256") and b.get("sha256")
        return a["version"] != b["version"] or bool(
            hashed and a["sha256"] != b["sha256"]
        )

    return {
        "added": {k: new[k]["version"] for k in sorted(new.keys() - old.keys())},
        "removed": {k: old[k]["version"] for k in sorted(old.keys() - new.keys())},
        "changed": {
            k: {"old": old[k]["version"], "new": new[k]["version"]}
            for k in sorted(old.keys() & new.keys())
            if differs(old[k], new[k])
        },
    }


def _input_changes(old: Mapping[str, list], new: Mapping[str, list]) -> dict:
    """Per source whose pinned files differ: how many files each build read, and
    how many periods were added, removed or read from another file."""
    out = {}
    for source in sorted(old.keys() | new.keys()):
        a = {e["period"]: e for e in old.get(source, [])}
        b = {e["period"]: e for e in new.get(source, [])}
        if a == b:
            continue
        out[source] = {
            "old": len(a),
            "new": len(b),
            "added": len(b.keys() - a.keys()),
            "removed": len(a.keys() - b.keys()),
            "changed": sum(1 for k in a.keys() & b.keys() if a[k] != b[k]),
        }
    return out


def _column_changes(old: list[list[str]], new: list[list[str]]) -> dict[str, list]:
    a, b = dict(map(tuple, old)), dict(map(tuple, new))
    return {
        "added": sorted(b.keys() - a.keys()),
        "removed": sorted(a.keys() - b.keys()),
        "retyped": sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
    }


def compare_tables(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, dict]:
    """Per table in either build: whether it is the same (rows, columns and
    content hash all equal), its rows before and after, and its changed columns."""
    out: dict[str, dict] = {}
    for table in sorted(old.keys() | new.keys()):
        a, z = old.get(table), new.get(table)
        if a is None or z is None:
            side = "old" if a is None else "new"
            rows = {"old": a and a["rows"], "new": z and z["rows"]}
            out[table] = {"same": False, "missing_from": side, "rows": rows}
            continue
        out[table] = {
            "same": a == z,
            "rows": {"old": a["rows"], "new": z["rows"]},
            "columns": _column_changes(a["columns"], z["columns"]),
        }
    return out


def diff(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """What changed between two builds. Each side is {build_id, contracts,
    inputs, tables}: the contracts as _contract_changes reads them, the inputs
    as pinned, the tables as build_manifest.output_digest records them."""
    return {
        "old": old["build_id"],
        "new": new["build_id"],
        "contracts": _contract_changes(old["contracts"], new["contracts"]),
        "inputs": _input_changes(old["inputs"], new["inputs"]),
        "tables": compare_tables(old["tables"], new["tables"]),
    }


def _lost(change: Mapping[str, Any]) -> int:
    """Rows the table had that are gone. New rows never make up for them, where
    the rows were matched by key."""
    if "past" in change:
        return change["past"]["gone"]
    return change["rows"]["old"] - (change["rows"]["new"] or 0)


def shrunk(changes: Mapping[str, Any], limit: float = SHRINK_LIMIT) -> list[str]:
    """Each mart where more than `limit` of the rows it had are gone, or hold
    other values though no contract changed, in plain words. A mart whose
    contract was removed is not a shrink: the contract-version check judges that."""
    contracts = changes["contracts"]
    gone = {MART_SCHEMA + c for c in contracts["removed"]}
    same_rules = not any(contracts.values())
    out = []
    for table, change in changes["tables"].items():
        before = change["rows"]["old"]
        if not table.startswith(MART_SCHEMA) or table in gone or not before:
            continue
        found = [("lost", _lost(change))]
        if same_rules and "past" in change and not change["past"]["pooled"]:
            found.append(("changed", change["past"]["changed"]))
        out += [
            f"{table} {what} {n:,} of {before:,} rows ({n / before:.1%})"
            for what, n in found
            if n > limit * before
        ]
    return out


def _counts(found: Mapping[str, Any]) -> str:
    return ", ".join(f"{len(v)} {k}" for k, v in found.items() if v) or "none"


def describe(changes: Mapping[str, Any]) -> list[str]:
    """The diff as lines for a person."""
    contracts = changes["contracts"]
    lines = [
        f"build diff: {changes['old']} -> {changes['new']}",
        f"contracts changed: {_counts(contracts)}",
    ]
    lines += [
        f"  {k}: {v['old']} -> {v['new']}" for k, v in contracts["changed"].items()
    ]
    lines.append(f"inputs changed: {len(changes['inputs']) or 'none'}")
    lines += [
        f"  {source}: {c['old']} -> {c['new']} files "
        f"({c['added']} added, {c['removed']} removed, {c['changed']} changed)"
        for source, c in changes["inputs"].items()
    ]
    for table, change in changes["tables"].items():
        rows = change["rows"]
        if "missing_from" in change:
            lines.append(f"{table}: not in the {change['missing_from']} build")
            continue
        columns = _counts(change["columns"])
        same = "same content" if change["same"] else "content differs"
        lines.append(
            f"{table}: rows {rows['old']:,} -> {rows['new']:,}, {same}"
            + ("" if columns == "none" else f", columns: {columns}")
        )
        if past := change.get("past"):
            gone, changed = f"{past['gone']:,} gone", f"{past['changed']:,} changed"
            lines.append(f"  of the rows it had: {gone}, {changed}")
    return lines
