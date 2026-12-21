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
        "tests/test_a.py": "from tests.test_b import helper\n",
        "tests/test_b.py": "def helper():\n    return 1\n",
    }
    root = make_project(tmp_path, ["test-imports"], files)
    result = sprawl(root)
    assert result.returncode == 1
    assert "+ tests/test_a.py -> test_b" in result.stdout

    (root / "tests/test_a.py").write_text("from tests.support import helper\n")
    assert sprawl(root).returncode == 0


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
    assert "--collect-only failed" in result.stderr


def test_update_lists_changes_and_warns(tmp_path: Path) -> None:
    files = {"tests/test_a.py": "import tests.test_b\n", "tests/test_b.py": ""}
    root = make_project(tmp_path, ["test-imports"], files)
    baseline(root, {"test-imports": ["tests/test_c.py -> test_d"]})
    result = sprawl(root, "--update")
    assert result.returncode == 0
    assert "  + tests/test_a.py -> test_b" in result.stdout
    assert "  - tests/test_c.py -> test_d" in result.stdout
    assert "WARNING" in result.stdout
    assert sprawl(root).returncode == 0


def test_unreachable_findings_get_distinct_keys(tmp_path: Path) -> None:
    body = (
        "def first():\n    return 1\n    print('a')\n\n\n"
        "def second(x):\n    if x:\n        return 2\n        print('b')\n"
        "    return 3\n    print('c')\n"
    )
    root = make_project(tmp_path, ["dead-code"], {"src/mod.py": body})
    with (root / "pyproject.toml").open("a") as settings:
        settings.write('\n[tool.vulture]\npaths = ["src"]\n')
    sprawl(root, "--update")
    keys = json.loads((root / ".sprawl-baseline.json").read_text())["dead-code"]
    assert [k for k in keys if "unreachable" in k] == [
        "src/mod.py: unreachable code after 'return' in first",
        "src/mod.py: unreachable code after 'return' in second",
        "src/mod.py: unreachable code after 'return' in second #2",
    ]
