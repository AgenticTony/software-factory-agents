"""Shared fixture helpers for F-128 (project verify run + PR evidence)."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import tempfile
from pathlib import Path

from factory.approvals import ApprovalLedger
from factory.contract import canonical_json, contract_hash
from factory.gates import CommandResult


def pgkill_runner(name: str, command: str, repo: Path, timeout_sec: int) -> CommandResult:
    """Explicit test runner that kills its process group on exit/timeout."""
    with tempfile.TemporaryFile(mode="w+b") as out_file:
        proc = subprocess.Popen(
            ["/bin/sh", "-c", command],
            cwd=repo,
            stdout=out_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        timed_out = False
        try:
            proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        out_file.seek(0)
        output = out_file.read().decode("utf-8", errors="replace")
    return CommandResult(
        name,
        command,
        None if timed_out else proc.returncode,
        output,
        timed_out=timed_out,
    )


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def init_verify_repo(tmp_path: Path, name: str = "demo") -> tuple[Path, str]:
    """Create a minimal git repo with a passing test and a verify script."""
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Owner")
    git(repo, "config", "user.email", "owner@example.com")
    git(repo, "config", "core.autocrlf", "false")

    (repo / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(
        "from app import greet\n\ndef test_greet():\n    assert greet() == 'hi'\n",
        encoding="utf-8",
    )
    (repo / "scripts").mkdir()
    (repo / "scripts" / "verify.py").write_text(
        "from pathlib import Path\n"
        "Path('evidence.txt').write_text('ok\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (repo / ".factory").mkdir()
    (repo / ".factory" / "tasks.json").write_text(
        json.dumps({"version": 5, "project": name, "tasks": []}, indent=2),
        encoding="utf-8",
    )

    git(repo, "add", "-A")
    git(repo, "commit", "-m", "init")
    sha = git(repo, "rev-parse", "HEAD")
    return repo, sha


def base_profile(repo: Path, *, verify: dict | None = None, gates: dict | None = None) -> dict:
    """Return a valid minimal project profile dict."""
    profile: dict = {
        "name": "demo",
        "data_owner": "self",
        "repo": {
            "path": str(repo),
            "remote": "origin",
            "default_branch": "main",
            "branch_protection": "unavailable",
        },
        "commands": {
            "setup": "true",
            "test": "python3 -m pytest -q",
            "test_ref": "python3 -m pytest -q {ref}",
            "lint": "true",
            "typecheck": "true",
        },
        "paths": {
            "protected": [],
            "risk": {},
            "generated": [],
        },
        "network_allowlist": [],
        "docs_allowlist": [],
        "deploy": {"mechanism": "manual", "auto_on_merge": False},
        "live_checks": {},
    }
    if verify is not None:
        profile["verify"] = verify
    if gates is not None:
        profile["gates"] = gates
    return profile


def approve_profile(factory_root: Path, profile: dict) -> ApprovalLedger:
    ledger = ApprovalLedger.for_project(factory_root, profile["name"])
    ledger.record_profile_for(profile)
    return ledger


def make_task(task_id: str = "T-1") -> dict:
    task = {
        "id": task_id,
        "title": "Demo task",
        "source": "BUILD-ORDER.md#t-1",
        "kind": "build",
        "priority": "P1",
        "status": "approved",
        "depends_on": [],
        "risk": [],
        "gates": {"spec_approval": True, "merge": "human", "deploy": "human"},
        "acceptance": [
            {
                "id": "AC-1",
                "text": "greet works",
                "check": {"type": "test", "ref": "tests/test_app.py::test_greet"},
            }
        ],
        "attempts": [],
        "links": {},
        "budget": {"size": "S", "max_attempts": 2, "max_turns": 20, "wall_clock_min": 30},
        "scope": {"paths": ["app.py", "tests/test_app.py"]},
    }
    task["acceptance_hash"] = contract_hash(task)
    _ = canonical_json(task)
    return task


# ------------------------------------------------- a real scripted round --
# The two verify scenarios the end-to-end round runs, written the way a
# project would write them: ``<this python> -c <body>`` under /bin/sh.

_PASS_BODY = (
    "from pathlib import Path; import json; "
    "Path('evidence').mkdir(exist_ok=True); "
    "Path('evidence.txt').write_text('app answered 42' + chr(10)); "
    "Path('evidence/out.json').write_text(json.dumps({'answer': 42}))"
)
# Fails AND dirties the gate checkout the way a real scenario can: a stray
# file, an edited tracked file staged into the index, and a commit that
# moves HEAD. ``check=True``: a git step that cannot run inside the sandbox
# must fail the scenario with its own error, never quietly pass as a plain
# non-zero exit.
_FAIL_BODY = (
    "import subprocess, sys; from pathlib import Path; "
    "git = ['git', '-c', 'user.name=verify', '-c', 'user.email=verify@fixture']; "
    "Path('stray.pid').write_text('1'); "
    "Path('impl.py').write_text("
    "Path('impl.py').read_text() + '# dirtied by verify' + chr(10)); "
    "subprocess.run([*git, 'add', 'impl.py', 'stray.pid'], check=True); "
    "subprocess.run([*git, 'commit', '-q', '-m', 'moved by verify'], check=True); "
    "print('verify-e2e-fail'); sys.exit(1)"
)


def _scenario(body: str) -> str:
    import shlex
    import sys

    return f"{shlex.quote(sys.executable)} -c {shlex.quote(body)}"


PASSING_VERIFY = {
    "command": _scenario(_PASS_BODY),
    "timeout_sec": 60,
    "health_check": "true",
    "evidence": ["evidence.txt", "evidence/out.json"],
}
FAILING_VERIFY = {
    "command": _scenario(_FAIL_BODY),
    "timeout_sec": 60,
    "health_check": "true",
    "evidence": ["evidence.txt"],
}

# What L1 leaves in the gate checkout besides the tree itself.
_KEPT = frozenset({".git", ".venv", ".home", ".tmp"})


def checkout_state(root: Path, head_sha: "str | None" = None) -> tuple:
    """What a reviewer can read in the gate checkout, in the form two runs
    of the same scripted task can be compared with: every path outside
    L1's kept directories, ``git status --porcelain``, whether HEAD is the
    commit the round judged (a sha names its own run, so it is compared as
    that answer, never as text), the ref HEAD is on, and the index."""
    root = Path(root)
    files: list[str] = []
    for current, dirs, names in os.walk(root, followlinks=False):
        here = Path(current)
        if here == root:
            dirs[:] = sorted(d for d in dirs if d not in _KEPT)
        files += [str((here / name).relative_to(root)) for name in names]
    ref = subprocess.run(
        ["git", "symbolic-ref", "-q", "HEAD"], cwd=root,
        capture_output=True, text=True, check=False,
    )
    head = git(root, "rev-parse", "HEAD")
    return (
        sorted(files),
        git(root, "status", "--porcelain"),
        None if head_sha is None else head == head_sha,
        (ref.returncode, ref.stdout.strip()),
        git(root, "diff", "--cached"),
    )


@contextlib.contextmanager
def review_checkouts(monkeypatch):
    """Yields a list that receives :func:`checkout_state` of the gate
    checkout each time a round's review is about to start — the tree the
    reviewers read, after verify ran."""
    from factory import orchestrator

    snapshots: list[tuple] = []
    original = orchestrator._review_round

    def spy(ctx, st):
        snapshots.append(checkout_state(Path(st.clean.root), st.head_sha))
        return original(ctx, st)

    with monkeypatch.context() as patch:
        patch.setattr(orchestrator, "_review_round", spy)
        yield snapshots


def four_rounds(tmp: Path, monkeypatch) -> dict:
    """The same scripted task run four ways through ``run_once`` (real
    gates in the real sandbox, scripted seats, a fake gh):

    ``absent`` (no ``verify``), ``observing`` (a verify that fails every
    round, observe mode), ``passing`` (a verify that passes every round)
    and ``enforcing`` (the failing verify in enforce mode, admitted by a
    5/5 verify-check record). ``<name>_checkouts`` holds what each run's
    reviewers were handed."""
    from _support import f126

    rounds: dict = {}
    for name, kwargs in (
        ("absent", {}),
        ("observing", {"verify": FAILING_VERIFY}),
        ("passing", {"verify": PASSING_VERIFY}),
        ("enforcing", {"verify": FAILING_VERIFY,
                       "modes": {"verify_failed": "enforce"}}),
    ):
        with review_checkouts(monkeypatch) as snapshots:
            rounds[name] = f126.script_round(
                tmp / "e2e", f"e2e-{name}", monkeypatch, **kwargs)
            rounds[f"{name}_checkouts"] = list(snapshots)
    return rounds
