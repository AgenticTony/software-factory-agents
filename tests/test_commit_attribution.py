"""The CI commit-attribution check, run against real git commits."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "check_commit_attribution.py"
OWNER = ("AgenticTony", "owner@example.com")
CLAUDE = ("Claude", "noreply@anthropic.com")


def _env(author=OWNER, committer=OWNER) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME=author[0], GIT_AUTHOR_EMAIL=author[1],
        GIT_COMMITTER_NAME=committer[0], GIT_COMMITTER_EMAIL=committer[1],
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
    )
    return env


def _git(repo: Path, *args: str, env=None, stdin: bytes | None = None) -> str:
    done = subprocess.run(["git", *args], cwd=repo, env=env or _env(), input=stdin,
                          check=True, capture_output=True)
    return done.stdout.decode().strip()


def _commit(repo: Path, message: str = "fix: a thing", **who) -> str:
    tree = _git(repo, "write-tree")
    head = _git(repo, "rev-parse", "HEAD")
    sha = _git(repo, "commit-tree", tree, "-p", head, env=_env(**who), stdin=message.encode())
    _git(repo, "update-ref", "HEAD", sha)
    return sha


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    _git(tmp_path, "tag", "base")
    return tmp_path


def _check(repo: Path, rev_range: str = "base..HEAD") -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), rev_range], cwd=repo, env=_env(),
                          capture_output=True, text=True)


def _assert_refused(repo: Path, sha: str, field: str) -> None:
    done = _check(repo)
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"{sha[:12]}: {field}" in done.stdout


def test_owner_commits_pass(repo):
    _commit(repo)
    _commit(repo, committer=("GitHub", "noreply@github.com"))
    done = _check(repo)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "2 commit(s) checked" in done.stdout


@pytest.mark.parametrize("who", [
    CLAUDE,
    ("Claude", "owner@example.com"),
    ("Claude Opus 5.5", "owner@example.com"),
    ("claude[bot]", "owner@example.com"),
    ("Anthony", "NoReply@Anthropic.com"),
    ("Anthony", "x@mail.anthropic.com"),
    ("Anthony", "81847+claude@users.noreply.github.com"),
    ("Anthony", "209825114+claude[bot]@users.noreply.github.com"),
    ("Cl​aude", "owner@example.com"),
])
@pytest.mark.parametrize("field", ["author", "committer"])
def test_claude_identity_is_refused(repo, who, field):
    _assert_refused(repo, _commit(repo, **{field: who}), field)


@pytest.mark.parametrize("who", [
    ("Claudette", "owner@example.com"),
    ("Jean-Claude", "owner@example.com"),
    ("Anthony", "claude@example.com"),
    ("Anthony", "x@notanthropic.com"),
    ("Anthony", "x@anthropic.com.example.com"),
])
def test_other_identities_pass(repo, who):
    _commit(repo, author=who)
    assert _check(repo).returncode == 0


@pytest.mark.parametrize("message", [
    "fix: x\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>",
    "fix: x\n\nco-authored-by: claude <x@example.com>",
    "fix: x\n\nCo-authored-by: Tony <noreply@anthropic.com>",
    "fix: x\n\nCo-authored-by: Tony <81847+claude@users.noreply.github.com>",
    "fix: x\n\nCo-authored-by : Claude <x@example.com>",
    "fix: x\n\nCo-authored-by:\n Claude <x@example.com>",
    "fix: x\n\n* part\n\n  Co-authored-by: Claude <x@example.com>",
    "fix: x\n\nCo-authored-by: Claude <x@example.com>\n\nmore text after it",
    "fix: x\r\n\r\nCo-authored-by: Claude <x@example.com>\r\n",
    "fix: x\n\nAssisted-by: Claude Code",
    "fix: x\n\nClaude-Session: https://claude.ai/code/session_1",
    "fix: x\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)",
    "Co-authored-by: Claude <x@example.com>",
])
def test_claude_trailer_is_refused(repo, message):
    _assert_refused(repo, _commit(repo, message), "trailer")


@pytest.mark.parametrize("message", [
    "docs: CLAUDE.md gate wording",
    "feat: session runner — Claude Agent SDK on Z.ai (F-06)",
    "fix: x\n\nclaude-agent-sdk: pinned at 0.2.168",
    "fix: x\n\nnode_modules/@anthropic-ai/sandbox-runtime\nAnthropic's published numbers",
    "fix: x\n\nReviewed-by: CLAUDE.md rules",
    "fix: x\n\nCo-authored-by: Someone <s@example.com>",
    "fix: x\n\nThe rule forbids `Co-Authored-By: Claude` lines.",
    "fix: x\n\nCo-authored-by: Someone <s@example.com>\n\nRuns on Claude.",
])
def test_ordinary_mentions_pass(repo, message):
    _commit(repo, message)
    done = _check(repo)
    assert done.returncode == 0, done.stdout


def test_every_commit_is_checked_including_merged_side_branches(repo):
    _git(repo, "checkout", "-q", "-b", "side")
    bad = _commit(repo, author=CLAUDE)
    _git(repo, "checkout", "-q", "main")
    _commit(repo)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    _commit(repo)
    _assert_refused(repo, bad, "author")


def test_mailmap_replace_refs_and_log_config_cannot_hide_an_author(repo):
    bad = _commit(repo, author=CLAUDE)
    clean = _git(repo, "commit-tree", "HEAD^{tree}", "-p", "base", "-m", "clean")
    _git(repo, "replace", bad, clean)
    (repo / ".mailmap").write_text("AgenticTony <owner@example.com> <noreply@anthropic.com>\n")
    _git(repo, "config", "log.mailmap", "true")
    _assert_refused(repo, bad, "author")


def test_a_non_utf8_message_does_not_crash_the_check(repo):
    tree = _git(repo, "write-tree")
    # hash-object, not commit-tree: commit-tree re-encodes the message as UTF-8.
    ident = b"A <a@example.com> 1700000000 +0000"
    sha = _git(repo, "hash-object", "-t", "commit", "-w", "--stdin", stdin=(
        b"tree " + tree.encode() + b"\nparent " + _git(repo, "rev-parse", "base").encode()
        + b"\nauthor " + ident + b"\ncommitter " + ident
        + b"\n\nfix: \xff\xfe\n\nCo-authored-by: Claude <x@example.com>"))
    _git(repo, "update-ref", "HEAD", sha)
    _assert_refused(repo, sha, "trailer")


@pytest.mark.parametrize("rev_range", ["base..base", "nope..HEAD", "--all", "HEAD"])
def test_a_range_that_checks_nothing_fails_closed(repo, rev_range):
    _commit(repo)
    done = _check(repo, rev_range)
    assert done.returncode == 2 and "refusing:" in done.stderr, done.stderr


def test_ci_runs_the_check_on_every_pr_over_the_full_branch():
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text())
    job = workflow["jobs"]["attribution-ubuntu-2404"]
    assert "if" not in job and "continue-on-error" not in job
    checkout, run = job["steps"]
    assert checkout["with"]["fetch-depth"] == 0
    assert "if" not in run and "continue-on-error" not in run
    assert "scripts/check_commit_attribution.py" in run["run"]
    assert "${{" not in run["run"], "event values reach the shell through env only"


def _ci_step(repo: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """Execute the shipped run step itself, not a reimplementation of it."""
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text())
    run = workflow["jobs"]["attribution-ubuntu-2404"]["steps"][1]["run"]
    run = run.replace("scripts/check_commit_attribution.py", str(SCRIPT))
    return subprocess.run(["bash", "-e", "-c", run], cwd=repo, env={**_env(), **env},
                          capture_output=True, text=True)


def test_ci_step_on_a_pr_checks_the_head_against_the_base_branch(repo):
    _git(repo, "update-ref", "refs/remotes/origin/main", "base")
    good = _commit(repo)
    env = {"BASE_REF": "main", "BEFORE_SHA": ""}
    assert _ci_step(repo, HEAD_SHA=good, **env).returncode == 0
    bad = _commit(repo, author=CLAUDE)
    _git(repo, "checkout", "-q", "--detach", good)  # CI's HEAD is not the PR head
    done = _ci_step(repo, HEAD_SHA=bad, **env)
    assert done.returncode == 1 and f"{bad[:12]}: author" in done.stdout


def test_ci_step_on_a_push_checks_only_the_pushed_commits(repo):
    old_bad = _commit(repo, author=CLAUDE)
    new = _commit(repo)
    env = {"BASE_REF": "", "HEAD_SHA": new}
    assert _ci_step(repo, BEFORE_SHA=old_bad, **env).returncode == 0
    assert _ci_step(repo, BEFORE_SHA=_git(repo, "rev-parse", "base"), **env).returncode == 1
