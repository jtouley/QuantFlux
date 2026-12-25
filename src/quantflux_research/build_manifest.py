"""What a build read and what it wrote, as hashes that repeat.

Ported from health-data-registry's build_manifest.py (the pinned part, the build
id and the output digest), with the row hash of coffee-data-tracker's
quality.table_hash, which needs no sort of millions of rows.

The pinned part alone decides the build id ("build-" + the sha256 of its
canonical JSON):

    manifest_version  the layout of the pinned part
    inputs            per catalog source, each pinned file with its raw sha256
    contracts         each contract's version and file sha256, by id
    semantic          path -> sha256 of every semantic file
    transform         path -> sha256 of every file of the dbt project
    code              the git commit, a hash of any uncommitted change, uv.lock's
                      hash, and the hash of the installed package, which is the
                      code that runs. With no git checkout (an installed wheel)
                      the first three are null and the package hash stands alone
    engines           Python, dbt-core, dbt-duckdb and DuckDB versions

No clock, host, path or random value is in it, so the same inputs give the same
id whenever and wherever the build runs. The output digest is a content hash of
every table the build wrote, equal for equal rows in any order.
"""

import hashlib
import json
import platform
from collections.abc import Callable, Mapping
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

MANIFEST_VERSION = 1
OUTPUTS_VERSION = 1
# What each step of a build may hold in memory; the rest goes to disk. DuckDB's own
# limit is 80% of the machine, which got a build killed. transform/profiles.yml says
# the same to dbt.
MEMORY_LIMIT = "6GB"
DISTRIBUTION = "quantflux-research"
ENGINES = ("dbt-core", "dbt-duckdb", "duckdb")
# dbt's own output and per-user files in transform/: never an input.
TRANSFORM_SKIP = frozenset({"target", "dbt_packages", "logs", ".user.yml"})
# dbt writes every DBT_ENV_CUSTOM_ENV_<name> variable into its run record's
# metadata.env as <name>: the run's own evidence of the build it belongs to.
BUILD_ID_ENV = "QUANTFLUX_BUILD_ID"


class BuildManifestError(ValueError):
    """A pin or digest can't be made or read; the message says why."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical(doc: Any) -> bytes:
    """The bytes a hash reads: JSON with sorted keys and no spaces."""
    return json.dumps(
        doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode()


def build_id_of(pinned: Mapping[str, Any]) -> str:
    """The same pinned inputs always give the same id."""
    return "build-" + hashlib.sha256(canonical(pinned)).hexdigest()


# ------------------------------------------------------------- the pinned part


def tree_files(base: Path, skip: frozenset[str] = frozenset()) -> dict[str, str]:
    """path -> sha256 of every file under `base`, compiled Python left out."""
    out: dict[str, str] = {}
    for path in sorted(base.rglob("*")):
        relative = path.relative_to(base)
        if (
            path.is_file()
            and relative.parts[0] not in skip
            and "__pycache__" not in relative.parts
        ):
            out[relative.as_posix()] = sha256_file(path)
    return out


def contract_files(directory: Path) -> dict[str, dict[str, str]]:
    """Each contract's version and file hash, by id (the file is <id>.odcs.yaml)."""
    import yaml

    out = {}
    for path in sorted(directory.rglob("*.odcs.yaml")):
        version = str(yaml.safe_load(path.read_text())["version"])
        out[path.name.removesuffix(".odcs.yaml")] = {
            "version": version,
            "sha256": sha256_file(path),
        }
    return out


def checkout() -> Path | None:
    """The checkout this code came from: the one it runs in, else the folder the
    installed package was built from; None for a wheel from anywhere else."""
    here = Path(__file__).resolve().parents[2]
    if (here / "pyproject.toml").is_file():
        return here
    try:
        origin = metadata.distribution(DISTRIBUTION).read_text("direct_url.json")
        url = urlsplit(str(json.loads(origin or "{}").get("url") or ""))
    except (metadata.PackageNotFoundError, ValueError):
        return None
    folder = Path(unquote(url.path))
    return folder if url.scheme == "file" and folder.is_dir() else None


def _git_state(root: Path, git: Callable[..., bytes]) -> tuple[str | None, str | None]:
    """(commit, hash of uncommitted changes or None); (None, None) without git."""
    try:
        head = git(root, "rev-parse", "HEAD").decode().strip()
        diff = git(root, "diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv")
        listed = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    except (OSError, RuntimeError):
        return None, None
    untracked = sorted(p for p in listed.split(b"\0") if p)
    if not diff and not untracked:
        return head, None
    digest = hashlib.sha256(diff)
    for relative in untracked:
        path = root / relative.decode()
        content = sha256_file(path).encode() if path.is_file() else b"-"
        digest.update(b"\0" + relative + b"\0" + content)
    return head, digest.hexdigest()


def code_state(root: Path | None, *, git: Callable[..., bytes]) -> dict[str, Any]:
    """The code a build ran. `git(root, *args)` returns git's output and raises on
    failure. A null commit means there was no git checkout to read."""
    commit, uncommitted = _git_state(root, git) if root else (None, None)
    lock = root / "uv.lock" if root else None
    package = tree_files(Path(__file__).resolve().parent)
    return {
        "commit": commit,
        "uncommitted_sha256": uncommitted,
        "uv_lock_sha256": sha256_file(lock) if lock and lock.is_file() else None,
        "package_sha256": hashlib.sha256(canonical(package)).hexdigest(),
    }


def engines() -> dict[str, str | None]:
    """The versions installed here; a package that isn't installed is null."""
    out: dict[str, str | None] = {"python": platform.python_version()}
    for name in ENGINES:
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    return out


def pin(
    inputs: Mapping[str, list[Any]],
    *,
    contracts: Path,
    semantic: Path,
    transform: Path,
    code: Mapping[str, Any],
    engine_versions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The build's pinned part. `inputs` are dbt_raw.pin_inputs' files; the three
    folders are the ones the build reads; `code` is code_state's record."""
    return {
        "manifest_version": MANIFEST_VERSION,
        "inputs": {
            source: [entry.model_dump(mode="json") for entry in entries]
            for source, entries in inputs.items()
        },
        "contracts": contract_files(contracts),
        "semantic": tree_files(semantic),
        "transform": tree_files(transform, TRANSFORM_SKIP),
        "code": dict(code),
        "engines": dict(engine_versions or engines()),
    }


# ----------------------------------------------------------------- the outputs

# The alias each row is read under; a table with a column of this name is
# refused, since DuckDB would read the column instead of the row.
_ROW = "__qf_digest_row__"
# Named in every table hash, so a change of method is never read as other data.
HASH_METHOD = "md5-of-row-json-summed-v1"


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _table_digest(con: Any, schema: str, table: str) -> dict[str, Any]:
    """One table's row count, its columns, and a hash of its rows that ignores
    their order. Each row is hashed as its JSON (so NULL and the text 'NULL'
    differ) and the hashes are summed, as two 64-bit halves, so every row counts,
    duplicates included."""
    columns = con.execute(
        "SELECT column_name, data_type FROM duckdb_columns() "
        "WHERE database_name = current_database() "
        "AND schema_name = $1 AND table_name = $2 ORDER BY column_index",
        [schema, table],
    ).fetchall()
    if any(name == _ROW for name, _ in columns):
        raise BuildManifestError(
            f"the build's table {schema}.{table} has a column named {_ROW}, "
            "which the digest reads rows by"
        )
    rows, high, low = con.execute(
        "SELECT count(*), "
        "coalesce(sum(('0x' || h[1:16])::UBIGINT::HUGEINT), 0), "
        "coalesce(sum(('0x' || h[17:32])::UBIGINT::HUGEINT), 0) "
        f"FROM (SELECT md5(CAST(to_json({_ROW}) AS VARCHAR)) AS h "
        f"FROM query_table($1) AS {_ROW})",
        [f"{_quoted(schema)}.{_quoted(table)}"],
    ).fetchone()
    shape = [[str(name), str(kind)] for name, kind in columns]
    content = canonical([HASH_METHOD, shape, int(rows), str(high), str(low)])
    return {
        "rows": int(rows),
        "columns": shape,
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def output_digest(db: Path, *, build_id: str) -> dict[str, Any]:
    """A content digest of every table in a build's DuckDB file, and one sha256
    over them all. Views are left out: each is a query over the tables, pinned
    with the transform code."""
    import duckdb

    if not db.is_file():
        raise BuildManifestError(
            f"the build's database {db} is missing, so what it wrote can't be digested"
        )
    try:
        con = duckdb.connect(str(db), read_only=True)
    except duckdb.Error as e:
        raise BuildManifestError(
            f"the build's database {db} can't be opened ({type(e).__name__})"
        ) from e
    try:
        # Timestamps with a time zone are written out in UTC, wherever this runs.
        con.execute("SET TimeZone = 'UTC'")
        con.execute(f"SET memory_limit = '{MEMORY_LIMIT}'")
        names = con.execute(
            "SELECT schema_name, table_name FROM duckdb_tables() "
            "WHERE database_name = current_database() "
            "AND NOT internal AND NOT temporary ORDER BY schema_name, table_name"
        ).fetchall()
        tables = {
            f"{schema}.{table}": _table_digest(con, schema, table)
            for schema, table in names
        }
    except duckdb.Error as e:
        raise BuildManifestError(
            f"the build's database {db} can't be read ({type(e).__name__})"
        ) from e
    finally:
        con.close()
    if not tables:
        raise BuildManifestError(
            f"the build's database {db} holds no tables, so no build wrote it"
        )
    return {
        "outputs_version": OUTPUTS_VERSION,
        "build_id": build_id,
        "tables": tables,
        "sha256": hashlib.sha256(canonical(tables)).hexdigest(),
    }
