"""Shared fixtures and helpers for F-127 (diff-triggered reliability checklist).

The fixture project here is the F-72/F-76 one (``_support.f76.Env76``): a git
repo with a bare remote, a profile, a queue and a factory root. What F-127
adds on top is a checklist item in the profile and the "past PR" in the
project's history that the item cites, so the source check has something
true to find.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import yaml

#: One checklist item whose trigger matches whatever the fixture's
#: implementer writes (``impl.py`` is in every scripted change).
CHECK_ITEM = {
    "id": "impl-answer",
    "trigger": {"paths": ["impl.py"]},
    "check": "answer() returns the contracted value.",
    "sources": [1],
}

#: An item whose trigger can never match the PR it cites: a dead trigger.
DEAD_ITEM = {
    "id": "dead-item",
    "trigger": {"paths": ["nope/*.py"]},
    "check": "never fires.",
    "sources": [1],
}

ONE_ATTEMPT = {"size": "S", "max_attempts": 1, "max_turns": 20, "wall_clock_min": 30}
TWO_ATTEMPTS = {"size": "S", "max_attempts": 2, "max_turns": 20, "wall_clock_min": 30}
PYPROJECT_WITH_DEP = ("[project]\nname = 'fixture'\nversion = '0.1'\n"
                      "dependencies = ['requests']\n")

UNANSWERED = json.dumps({"verdict": "pass", "findings": []})
ROUND_ONE_FINDING = [{
    "id": "R-1", "axis": "spec", "severity": "major", "file": "impl.py", "line": 1,
    "text": "round one: the answer needs a fix"}]


def answered(declared: str = "pass", findings=()) -> str:
    """A verdict that answers the one matched item."""
    return json.dumps({"verdict": declared, "findings": list(findings),
                       "checklist": {"impl-answer": "held"}})


# ------------------------------------------------------------ plain repos --

def init_git_repo(repo: Path) -> None:
    """Create a minimal git repo with a deterministic identity."""
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in (("user.name", "Test Owner"),
                       ("user.email", "owner@example.test"),
                       ("core.autocrlf", "false")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)


def commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    """Write files, stage everything, commit; the commit's sha."""
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", message], check=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def minimal_profile(
    repo: Path,
    *,
    name: str = "demo-proj",
    checklist: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A minimal schema-valid project.yaml mapping."""
    profile: dict[str, Any] = {
        "name": name,
        "repo": {"path": str(repo), "remote": "origin", "default_branch": "main"},
        "commands": {"setup": "true", "lint": "true", "typecheck": "true",
                     "test": "true"},
        "paths": {"protected": [".factory/project.yaml"], "risk": {}},
        "deploy": {"mechanism": "none", "auto_on_merge": False},
        "live_checks": {},
        "docs_allowlist": [],
    }
    if checklist is not None:
        profile["checklist"] = checklist
    return profile


def write_profile(repo: Path, profile: dict[str, Any]) -> Path:
    """Write the profile to ``<repo>/.factory/project.yaml``; its path."""
    path = repo / ".factory" / "project.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")
    return path


def write_report(
    factory_root: Path,
    project: str,
    task_id: str,
    name: str,
    payload: Any,
) -> Path:
    """Write one stored report where the factory stores it:
    ``<factory_root>/reports/<project>/<task_id>/<name>.json``. ``name`` is a
    real report's — ``<run_id>-a<N>``."""
    target = (factory_root / "reports" / project / task_id / f"{name}.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        target.write_text(payload, encoding="utf-8")  # a corrupt report
    else:
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target


def report_payload(*, l0_findings=(), l2_findings=(), verdict: str = "pass") -> dict:
    """A stored report in the shape the factory really writes: L0, L1, L2
    and the tree they judged — nothing else (no run id, no PR)."""
    return {
        "L0": {"verdict": "pass", "findings": list(l0_findings)},
        "L1": {"verdict": "pass", "findings": []},
        "L2": {"verdict": verdict, "findings": list(l2_findings)},
        "judged_tree": "a" * 40,
    }


# ------------------------------------------------ the checklist fixture --

def checklist_world(tmp: Path, *, item: dict[str, Any] = CHECK_ITEM,
                    budget: dict = ONE_ATTEMPT,
                    scope: tuple[str, ...] = ("impl.py", "tests/test_feature.py")):
    """The fixture project with ``item`` in its profile and the PR the item
    cites in its history: commit "(#1)" changed ``impl.py`` on main, in the
    repo and on its remote. Every later scripted change touches ``impl.py``
    too, so the item matches in each review."""
    from _support.f72 import _task
    from _support.f76 import Env76

    env = Env76(tmp, tasks=[_task(budget=budget, scope={"paths": list(scope)})],
                profile_extra={"checklist": [item]})
    commit_files(env.repo, {"impl.py": "def answer():\n    return 0  # the past miss\n"},
                 "feat: a past miss the checklist remembers (#1)")
    subprocess.run(["git", "-C", str(env.repo), "push", "-q", str(env.remote), "main"],
                   check=True, capture_output=True)
    return env


def stored_reports(env) -> list[tuple[Path, dict]]:
    """Every stored report of the fixture's factory root, parsed."""
    root = env.root / "reports"
    return [(path, json.loads(path.read_text(encoding="utf-8")))
            for path in sorted(root.rglob("*.json"))]


def attempt_l2(env, attempt_no: int = 1) -> dict:
    """The stored validator report's L2 of one attempt, read off the queue's
    own link (the report the factory wrote for that attempt)."""
    link = env.task()["attempts"][attempt_no - 1]["validator_report"]
    return json.loads(Path(link).read_text(encoding="utf-8"))["L2"]


def answers(l2_report: dict) -> list[tuple[str, Any]]:
    """``(item id, answer)`` for every checklist record an L2 report holds."""
    return [(rec["id"], rec["answer"])
            for rec in l2_report.get("checklist_records") or []]
