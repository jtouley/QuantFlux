"""The build pin, the content-derived build id and the output digest.

Ported from the cases of health-data-registry's tests/test_build_manifest.py
that apply here. Every table is a few synthetic rows.
"""

import hashlib
from pathlib import Path

import duckdb
import pytest
import yaml
from release_fixtures import BUILD, git

from quantflux_research import build_manifest as bm
from quantflux_research.contract_check import git as read_git

CHECKOUT = Path(__file__).parents[1]


def _db(path: Path, *statements: str) -> Path:
    with duckdb.connect(str(path)) as con:
        for statement in statements:
            con.execute(statement)
    return path


def test_the_id_is_the_hash_of_the_pin_whatever_the_key_order() -> None:
    pinned = {"inputs": {"a": [1, 2]}, "code": {"commit": None}}
    turned = {"code": {"commit": None}, "inputs": {"a": [1, 2]}}
    expected = hashlib.sha256(bm.canonical(pinned)).hexdigest()
    assert bm.build_id_of(pinned) == bm.build_id_of(turned) == f"build-{expected}"
    assert bm.build_id_of({**pinned, "inputs": {"a": [2, 1]}}) != bm.build_id_of(pinned)


def test_the_pin_covers_each_input_and_holds_no_clock(tmp_path: Path) -> None:
    folders = {}
    for name in ("contracts", "semantic", "transform"):
        folders[name] = tmp_path / name
        folders[name].mkdir()
    contract = folders["contracts"] / "toy.odcs.yaml"
    contract.write_text("id: toy\nversion: 1.0.0\n")
    (folders["semantic"] / "m.yaml").write_text("a: 1\n")
    (folders["transform"] / "dbt_project.yml").write_text("name: t\n")
    # dbt's own output is never an input
    (folders["transform"] / "target").mkdir()
    (folders["transform"] / "target" / "run_results.json").write_text("{}")
    code = {"commit": "c" * 40}

    def pin() -> dict:
        return bm.pin({"source": []}, code=code, engine_versions={"x": "1"}, **folders)

    first = pin()
    assert set(first) == {
        "manifest_version",
        "inputs",
        "contracts",
        "semantic",
        "transform",
        "code",
        "engines",
    }
    assert first["contracts"]["toy"]["version"] == "1.0.0"
    assert list(first["transform"]) == ["dbt_project.yml"]
    assert bm.build_id_of(pin()) == bm.build_id_of(first)  # nothing of the moment
    ids = {bm.build_id_of(first)}
    contract.write_text("id: toy\nversion: 1.0.0\n# reworded\n")
    ids.add(bm.build_id_of(pin()))
    (folders["semantic"] / "m.yaml").write_text("a: 2\n")
    ids.add(bm.build_id_of(pin()))
    (folders["transform"] / "dbt_project.yml").write_text("name: u\n")
    ids.add(bm.build_id_of(pin()))
    code = {"commit": "d" * 40}
    ids.add(bm.build_id_of(pin()))
    assert len(ids) == 5  # each input alone changes the id


def test_the_code_state_is_the_commit_lock_and_any_uncommitted_change(
    tmp_path: Path,
) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "uv.lock").write_text("lock\n")
    (root / "tracked.txt").write_text("a\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    clean = bm.code_state(root, git=read_git)
    assert clean["commit"] == git(root, "rev-parse", "HEAD")
    assert clean["uncommitted_sha256"] is None
    assert clean["uv_lock_sha256"] == hashlib.sha256(b"lock\n").hexdigest()
    assert len(clean["package_sha256"]) == 64
    (root / "tracked.txt").write_text("b\n")
    edited = bm.code_state(root, git=read_git)["uncommitted_sha256"]
    (root / "new.txt").write_text("c\n")
    added = bm.code_state(root, git=read_git)["uncommitted_sha256"]
    assert edited and added and edited != added
    assert bm.code_state(root, git=read_git)["uncommitted_sha256"] == added


def test_without_a_git_checkout_the_commit_is_null_and_the_package_is_hashed(
    tmp_path: Path,
) -> None:
    """An installed wheel: nothing is guessed, and the code still has a hash."""
    for root in (None, tmp_path):  # no folder at all, or one git can't read
        code = bm.code_state(root, git=read_git)
        assert code["commit"] is None and code["uncommitted_sha256"] is None
        assert code["uv_lock_sha256"] is None
        assert len(code["package_sha256"]) == 64


def test_every_step_of_a_build_keeps_to_one_memory_limit() -> None:
    profile = yaml.safe_load((CHECKOUT / "transform" / "profiles.yml").read_text())
    settings = profile["quantflux"]["outputs"]["local"]["settings"]
    assert settings["memory_limit"] == bm.MEMORY_LIMIT


def test_the_output_digest_is_equal_for_equal_data_whatever_the_row_order(
    tmp_path: Path,
) -> None:
    rows = "(1, 'a', NULL), (2, 'b', 1.5), (2, 'b', 1.5), (3, NULL, 0.1)"
    create = "CREATE TABLE t (id INTEGER, name VARCHAR, x DOUBLE)"
    a = _db(tmp_path / "a.duckdb", create, f"INSERT INTO t VALUES {rows}")
    b = _db(
        tmp_path / "b.duckdb",
        create,
        f"INSERT INTO t SELECT * FROM (VALUES {rows}) ORDER BY 1 DESC, 2",
    )
    one, two = bm.output_digest(a, build_id=BUILD), bm.output_digest(b, build_id=BUILD)
    assert one == two
    assert one["tables"]["main.t"]["rows"] == 4
    assert one["tables"]["main.t"]["columns"][0] == ["id", "INTEGER"]
    assert one["sha256"] == hashlib.sha256(bm.canonical(one["tables"])).hexdigest()


@pytest.mark.parametrize(
    "other",
    [
        "CREATE TABLE t AS SELECT 1 AS id, 'b' AS name",  # a value
        "CREATE TABLE t AS SELECT 1 AS id, NULL::VARCHAR AS name",  # NULL, not 'NULL'
        "CREATE TABLE t AS SELECT 1::BIGINT AS id, 'NULL' AS name",  # a type
        "CREATE TABLE t AS SELECT 1 AS id, 'NULL' AS label",  # a column name
        "CREATE TABLE t AS SELECT 1 AS id, 'NULL' AS name FROM range(2)",  # a duplicate
    ],
)
def test_the_digest_reads_whole_rows_types_and_duplicates(
    tmp_path: Path, other: str
) -> None:
    base = _db(
        tmp_path / "a.duckdb", "CREATE TABLE t AS SELECT 1 AS id, 'NULL' AS name"
    )
    changed = _db(tmp_path / "b.duckdb", other)
    one = bm.output_digest(base, build_id=BUILD)
    two = bm.output_digest(changed, build_id=BUILD)
    assert one["tables"]["main.t"]["sha256"] != two["tables"]["main.t"]["sha256"]
    assert one["sha256"] != two["sha256"]


def test_views_are_left_out_and_a_database_that_is_no_build_is_refused(
    tmp_path: Path,
) -> None:
    db = _db(
        tmp_path / "a.duckdb",
        "CREATE TABLE t AS SELECT 1 AS id",
        "CREATE VIEW v AS SELECT * FROM t",
    )
    assert list(bm.output_digest(db, build_id=BUILD)["tables"]) == ["main.t"]
    with pytest.raises(bm.BuildManifestError, match="missing"):
        bm.output_digest(tmp_path / "none.duckdb", build_id=BUILD)
    empty = _db(tmp_path / "empty.duckdb", "CREATE VIEW v AS SELECT 1")
    with pytest.raises(bm.BuildManifestError, match="holds no tables"):
        bm.output_digest(empty, build_id=BUILD)
    (tmp_path / "junk.duckdb").write_bytes(b"not a database")
    with pytest.raises(bm.BuildManifestError, match="can't be opened"):
        bm.output_digest(tmp_path / "junk.duckdb", build_id=BUILD)
    clash = _db(
        tmp_path / "c.duckdb", "CREATE TABLE t AS SELECT 1 AS __qf_digest_row__"
    )
    with pytest.raises(bm.BuildManifestError, match="reads rows by"):
        bm.output_digest(clash, build_id=BUILD)
