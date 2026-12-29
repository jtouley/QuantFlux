"""CI skips the tests for a docs-only pull request. These run the scripts in ci.yml that
decide it, as GitHub does."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parents[1] / ".github" / "workflows" / "ci.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text())["jobs"]


def step(job, name):
    return next(s for s in JOBS[job]["steps"] if s.get("name") == name)


def run(script, cwd, **env):
    clean = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    command = ["bash", "-e", "-c", script]
    return subprocess.run(
        command, cwd=cwd, env=clean | env, capture_output=True, text=True
    )


def commit(repo, *names, move=None):
    for name in names:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{name}\n")
    if move:
        (repo / move[1]).parent.mkdir(parents=True, exist_ok=True)
        (repo / move[0]).rename(repo / move[1])
    done = run("git add -A && git commit -q --allow-empty -m c", repo)
    assert done.returncode == 0, done.stderr


def docs_only(repo, event):
    """The changes script's run, and what it wrote as its output."""
    diff = step("changes", "Whether only documentation changed")
    output = repo.parent / "output"
    env = diff["env"] | {"EVENT": event, "GITHUB_OUTPUT": str(output)}
    done = run(diff["run"], repo, **env)
    return done, output.read_text() if output.exists() else ""


def pull_request(repo, *names, move=None):
    """A repository whose HEAD merges a change into a main that has since moved."""
    repo.mkdir()
    run("git init -q -b main", repo)
    commit(repo, "src/a.py")
    run("git checkout -q -b change", repo)
    commit(repo, *names, move=move)
    run("git checkout -q main", repo)
    commit(repo, "elsewhere/meanwhile.py")
    merged = run("git merge -q --no-ff -m m change", repo)
    assert merged.returncode == 0, merged.stderr


LISTED = [
    "AGENTS.md",
    "CLAUDE.md",
    "README.md",
    "SECURITY.md",
    "docs/prior-art.md",
    ".github/pull_request_template.md",
]


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (LISTED, "true"),
        (["README.md", "src/b.py"], "false"),
        (["docs/x.md.py"], "false"),
        (["docs/data.yaml"], "false"),
        (["docs/deeper/x.md"], "false"),
        ([".claude/skills/x/SKILL.md"], "false"),
        (["src/README.md"], "false"),
        (["docs/two words.md"], "false"),
        (["docs/x.md\nREADME.md"], "false"),
        ([], "false"),
    ],
)
def test_only_listed_documentation_skips_the_tests(tmp_path, names, expected):
    pull_request(tmp_path / "repo", *names)
    done, output = docs_only(tmp_path / "repo", "pull_request")
    assert (done.returncode, output) == (0, f"docs_only={expected}\n"), done.stderr


def test_a_file_moved_into_docs_still_needs_the_tests(tmp_path):
    pull_request(tmp_path / "repo", move=("src/a.py", "docs/a.md"))
    assert docs_only(tmp_path / "repo", "pull_request")[1] == "docs_only=false\n"


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_only_a_pull_request_skips_the_tests(tmp_path, event):
    pull_request(tmp_path / "repo", "README.md")
    assert docs_only(tmp_path / "repo", event)[1] == "docs_only=false\n"


def test_a_change_that_cannot_be_read_fails_the_job(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run("git init -q -b main", repo)
    commit(repo, "README.md")
    done, output = docs_only(repo, "pull_request")
    assert done.returncode != 0
    assert "true" not in output


PASSED = {
    "CHANGES": "success",
    "CHECKS": "success",
    "TEST": "success",
    "AUDIT": "success",
}


@pytest.mark.parametrize(
    ("changed", "only_docs", "passes"),
    [
        ({}, "false", True),
        ({}, "true", True),
        ({"TEST": "skipped"}, "true", True),
        ({"TEST": "skipped"}, "false", False),
        ({"TEST": "skipped"}, "", False),
        ({"TEST": "failure"}, "true", False),
        ({"TEST": "cancelled"}, "true", False),
        *[
            ({job: ended}, "true", False)
            for job in ("CHANGES", "CHECKS", "AUDIT")
            for ended in ("failure", "cancelled", "skipped")
        ],
    ],
)
def test_the_result_every_change_must_pass(tmp_path, changed, only_docs, passes):
    script = step("result", "Every job passed")["run"]
    done = run(script, tmp_path, **PASSED | changed, DOCS_ONLY=only_docs)
    assert (done.returncode == 0) is passes, done.stdout + done.stderr


def test_the_jobs_and_steps_follow_the_answer():
    unless_docs = "needs.changes.outputs.docs_only != 'true'"
    assert JOBS["test"]["needs"] == "changes"
    assert JOBS["test"]["if"] == unless_docs
    assert set(JOBS["result"]["needs"]) == {"changes", "checks", "test", "audit"}
    assert JOBS["result"]["if"] == "always()"
    coverage = JOBS["result"]["steps"][1:]
    assert [s.get("if") for s in coverage] == [unless_docs] * 4
    assert not {"needs", "if"} & (JOBS["checks"].keys() | JOBS["audit"].keys())


def test_the_scripts_are_given_what_the_workflow_knows():
    changes = JOBS["changes"]
    assert changes["outputs"] == {"docs_only": "${{ steps.diff.outputs.docs_only }}"}
    diff = step("changes", "Whether only documentation changed")
    assert diff["id"] == "diff"
    assert diff["env"]["EVENT"] == "${{ github.event_name }}"
    assert step("result", "Every job passed")["env"] == {
        "CHANGES": "${{ needs.changes.result }}",
        "CHECKS": "${{ needs.checks.result }}",
        "TEST": "${{ needs.test.result }}",
        "AUDIT": "${{ needs.audit.result }}",
        "DOCS_ONLY": "${{ needs.changes.outputs.docs_only }}",
    }
