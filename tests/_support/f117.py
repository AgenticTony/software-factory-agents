"""F-117 support: a steppable monotonic clock, the CI seams, a parked
escalation fixture, and body-answer extraction.

Everything here drives the real orchestrator/approve code; only seats,
gh and clocks are scripted (the F-38 split).
"""

import re
import subprocess
from pathlib import Path

from _support.f75 import Actions, FakeClock, ci_state

# The f75 CI fixture constants (local spellings; the shapes the CIActions
# fake answers with).
CHECK_NAME = "Backend (3.11)"
FAILED_RUN = {"id": 101, "name": CHECK_NAME, "conclusion": "failure"}
LOG_TAIL = (
    f"{CHECK_NAME}\tRun tests\t2026-11-12T09:00:00.000Z\t"
    "FAILED tests/test_doc.py::test_ac_2 - AssertionError: boom"
)


class StepClock:
    """A monotonic clock the scripted seat arms: each armed step advances
    the clock exactly once (the next ``monotonic()`` call), so a session's
    parent-measured duration is whatever its runner armed (the
    tests/test_f64.py pattern — copied so test_f117 never edits a
    protected file)."""

    def __init__(self):
        self._now = 1000.0
        self._step = 0.0

    def monotonic(self) -> float:
        self._now += self._step
        self._step = 0.0
        return self._now

    def arm(self, seconds: float) -> None:
        self._step = seconds


def ci_seams(monkeypatch, env, actions: Actions | None = None) -> FakeClock:
    """The F-75 CI seams over the orchestrator (test_f75's ``_seams``
    shape, rebuilt here so no test module is imported): the wait's
    clock+sleep (sleep advances the fake clock, so a window expires in
    microseconds while its ELAPSED time still counts against the wall
    budget), the CIActions fake and the PR-draft recorder."""
    import factory.orchestrator as orch

    clock = FakeClock()
    monkeypatch.setattr("factory.pipeline.prpublish.ci_clock", clock)
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.ci_clock", clock)
    monkeypatch.setattr("factory.pipeline.prpublish.ci_sleep", clock.sleep)
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.ci_sleep", clock.sleep)
    monkeypatch.setattr("factory.pipeline.prpublish.CIActions", lambda: actions or Actions())
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.CIActions", lambda: actions or Actions())
    monkeypatch.setattr(orch, "gh_pr_draft", env.draft)
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.gh_pr_draft", env.draft)
    # F-55 S2d-2 twin: the publish code reads this name in factory.pipeline.prpublish now.
    monkeypatch.setattr("factory.pipeline.prpublish.gh_pr_draft", env.draft)
    return clock


RED = ci_state("failed", checks=((CHECK_NAME, "failure"),))
PENDING = ci_state("pending", checks=((CHECK_NAME, "in_progress"),))
GREEN = ci_state("success", checks=((CHECK_NAME, "success"),))


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True,
        text=True).stdout.strip()


def parked_escalation_task(escalation: str, *, pr: bool = True,
                           escalation_pr: bool = True,
                           original: str | None = None) -> dict:
    """A task shaped exactly as a successful ``_keep_work`` leaves it:
    ``needs_human``, the last attempt escalated ``escalation`` (with
    ``original_escalation`` when a replaced class recorded one), and the
    escalation draft PR links. Schema-valid (the queue validates on
    load)."""
    attempt = {
        "run_id": "20260101T000000Z-f11700",
        "slice_id": "",
        "started": "2026-12-02T10:00:00+01:00",
        "ended": "2026-12-02T10:20:00+01:00",
        "outcome": "escalated",
        "rounds": 1,
        "turns": 3,
        "prompt_versions": {},
        "skills": [],
        "escalation": escalation,
    }
    if original is not None:
        attempt["original_escalation"] = original
    task = {
        "id": "T-1",
        "title": "fixture task",
        "kind": "build",
        "priority": "P1",
        "status": "needs_human",
        "source": "BUILD-ORDER.md#fixture",
        "depends_on": [],
        "risk": [],
        "gates": {"spec_approval": True, "merge": "human", "deploy": "human"},
        "acceptance": [{
            "id": "AC-1",
            "text": "the fixture passes",
            "check": {"type": "test", "ref": "tests/test_feature.py::test_ac_1"},
        }],
        "budget": {"size": "S", "max_attempts": 3, "max_turns": 20,
                   "wall_clock_min": 45},
        "attempts": [attempt],
    }
    links: dict = {"branch": "factory/T-1"}
    if pr:
        links["pr"] = "https://github.com/fixture/fixture/pull/1"
        if escalation_pr:
            links["escalation_pr"] = True
    task["links"] = links
    return task


def write_queue(path: Path, tasks: list) -> Path:
    """A queue file plus the minimal ``project.yaml`` beside it (the
    loader validates both — the Env72 profile shape, dummy repo)."""
    import json

    import yaml

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"version": 1, "project": "fixture", "tasks": tasks},
        indent=2) + "\n")
    profile = {
        "name": "fixture",
        "providers_allowed": ["anthropic"],
        "repo": {"path": str(path.parent / "proj"), "default_branch": "main",
                 "remote": str(path.parent / "remote.git"),
                 "merge_method": "squash"},
        "commands": {"setup": "true", "test": "true"},
        "paths": {"risk": {}, "protected": [".factory/**"]},
        "dependency_manifests": ["pyproject.toml"],
        "deploy": {"mechanism": "none", "auto_on_merge": False},
        "live_checks": {},
        "docs_allowlist": [],
    }
    (path.parent / "project.yaml").write_text(yaml.safe_dump(profile))
    return path


def body_answers(body: str) -> tuple:
    """The one-command answers a body offers: ``(accept_command,
    reject_command)`` — each the backticked ``factory recover ...``
    command its line carries, ``None`` when the line is absent. The
    ``accept does not apply`` line is NOT an accept offer."""
    accept = reject = None
    for line in body.splitlines():
        stripped = line.strip()
        m = re.match(r"- accept: `([^`]+)`", stripped)
        if m:
            accept = m.group(1)
        m = re.match(r"- reject: `([^`]+)`", stripped)
        if m:
            reject = m.group(1)
    return accept, reject
