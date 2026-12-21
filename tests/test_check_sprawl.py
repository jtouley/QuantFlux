import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_sprawl.py"


def make_project(root: Path, checks: list[str], files: dict[str, str]) -> Path:
    settings = f"[tool.check_sprawl]\nchecks = {json.dumps(checks)}\n"
    (root / "pyproject.toml").write_text(settings)
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    return root


def sprawl(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(SCRIPT), *args]
    return subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=False)


def baseline(root: Path, entries: dict[str, list[str]]) -> None:
    (root / ".sprawl-baseline.json").write_text(json.dumps(entries))


def test_planted_test_import_fails(tmp_path: Path) -> None:
    files = {
        "tests/test_a.py": "from tests.support import helper\n",
        "tests/test_b.py": "def helper():\n    return 1\n",
    }
    root = make_project(tmp_path, ["test-imports"], files)
    sprawl(root, "--accept-new")
    assert sprawl(root).returncode == 0

    (root / "tests/test_a.py").write_text("from tests.test_b import helper\n")
    result = sprawl(root)
    assert result.returncode == 1
    assert "+ tests/test_a.py -> test_b" in result.stdout

    (root / "tests/test_a.py").write_text("from tests.support import helper\n")
    assert sprawl(root).returncode == 0


def test_import_of_a_same_named_test_module_is_a_finding(tmp_path: Path) -> None:
    files = {
        "tests/test_app.py": "",
        "tests/smoke_test_app.py": "import test_app\n",
        "tests/test_self.py": "import test_self\n",
    }
    root = make_project(tmp_path, ["test-imports"], files)
    result = sprawl(root)
    assert result.returncode == 1
    assert "+ tests/smoke_test_app.py -> test_app" in result.stdout
    assert "test_self" not in result.stdout


def test_stale_baseline_entry_fails(tmp_path: Path) -> None:
    root = make_project(tmp_path, ["test-imports"], {"tests/test_a.py": ""})
    baseline(root, {"test-imports": ["tests/test_a.py -> test_b"]})
    result = sprawl(root)
    assert result.returncode == 1
    assert "fixed but still in" in result.stdout


def test_unknown_check_name_fails(tmp_path: Path) -> None:
    root = make_project(tmp_path, ["test-imports", "no-such-check"], {})
    result = sprawl(root)
    assert result.returncode != 0
    assert "no-such-check" in result.stderr


def test_collection_error_fails(tmp_path: Path) -> None:
    files = {"tests/test_broken.py": "import no_such_module_anywhere\n"}
    root = make_project(tmp_path, ["dead-fixtures"], files)
    result = sprawl(root, "--ci")
    assert result.returncode != 0
    assert "pytest --dead-fixtures failed" in result.stderr
    assert "no_such_module_anywhere" in result.stderr


def test_import_of_a_function_named_test_is_not_a_finding(tmp_path: Path) -> None:
    files = {
        "tests/test_a.py": "from pkg.health import test_connection\n",
        "tests/support.py": "import importlib\n"
        "importlib.import_module('tests.test_a')\n",
    }
    root = make_project(tmp_path, ["test-imports"], files)
    result = sprawl(root)
    assert result.returncode == 1
    assert "+ tests/support.py -> test_a" in result.stdout
    assert "test_connection" not in result.stdout


def test_update_only_drops_and_accept_new_adds_loudly(tmp_path: Path) -> None:
    files = {"tests/test_a.py": "import tests.test_b\n", "tests/test_b.py": ""}
    root = make_project(tmp_path, ["test-imports"], files)
    baseline(root, {"test-imports": ["tests/test_c.py -> test_d"]})

    result = sprawl(root, "--update")
    assert "test-imports: - tests/test_c.py -> test_d" in result.stdout
    assert "1 new finding(s) NOT added" in result.stdout
    assert sprawl(root).returncode == 1

    result = sprawl(root, "--accept-new")
    assert "+ tests/test_a.py -> test_b   <-- NEW DEBT ACCEPTED" in result.stdout
    assert sprawl(root).returncode == 0


def test_settings_change_fails_until_accepted(tmp_path: Path) -> None:
    root = make_project(tmp_path, ["test-imports"], {"tests/test_a.py": ""})
    sprawl(root, "--accept-new")
    assert sprawl(root).returncode == 0
    make_project(root, ["test-imports", "fixture-dupes"], {})
    assert "settings:" in sprawl(root).stdout
    assert sprawl(root).returncode == 1
    sprawl(root, "--accept-new")
    assert sprawl(root).returncode == 0


def test_missing_settings_digest_fails(tmp_path: Path) -> None:
    root = make_project(tmp_path, ["test-imports", "fixture-dupes"], {})
    sprawl(root, "--accept-new")
    assert sprawl(root).returncode == 0
    path = root / ".sprawl-baseline.json"
    entries = json.loads(path.read_text())
    del entries["_settings_sha256"]
    path.write_text(json.dumps(entries))
    make_project(root, ["test-imports"], {})
    assert sprawl(root).returncode == 1

    sprawl(root, "--update")
    assert "_settings_sha256" not in json.loads(path.read_text())
    result = sprawl(root)
    assert result.returncode == 1
    assert "is missing from .sprawl-baseline.json" in result.stdout


def test_repeated_vulture_findings_get_distinct_keys(tmp_path: Path) -> None:
    body = (
        "def first():\n    return 1\n    print('a')\n\n\n"
        "def second(x):\n    if x:\n        return 2\n        print('b')\n"
        "    return 3\n    print('c')\n"
    )
    root = make_project(tmp_path, ["dead-code"], {"src/mod.py": body})
    with (root / "pyproject.toml").open("a") as settings:
        settings.write('\n[tool.vulture]\npaths = ["src"]\n')
    sprawl(root, "--accept-new")
    keys = json.loads((root / ".sprawl-baseline.json").read_text())["dead-code"]
    unreachable = "src/mod.py: unreachable code after 'return'"
    assert [k for k in keys if "unreachable" in k] == [
        unreachable,
        f"{unreachable} #2",
        f"{unreachable} #3",
    ]
