"""F-136: a merged PR marks its slice merged and moves the task on.

Before F-136 nothing wrote a slice's status: a sliced task never left its
first slice, never closed, and never met its dependents (F-93 needs every
slice merged). Found on JobFinderOS wo19c (2026-12-28).

The fixture project here has no deploy target (``deploy.mechanism none``,
no live checks), so a merge is the whole story for a task, as in the
F-26 close tests. Approval is recorded ONCE per test (unlike the F-26
harness, which re-records before every run): a slice marked merged after
approval must never make the task unledgered (AC-3), and re-recording
would hide that.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import textwrap
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from _support.f63 import ledger_approve

from factory.approvals import ApprovalLedger
from factory.contract import (
    SLICE_HASH_EXCLUDED_FIELDS,
    acceptance_hash,
    contract_hash,
    contract_view,
)
from factory.epochs import fingerprint_surfaces, load_register
from factory.mergeorder import Protection
from factory.orchestrator import run_once
from factory.progress import ProgressLog
from factory.publish import PullRequest
from factory.session import SessionRecord
from factory.state import TaskQueue, mark_merged_slice, pick_next

REPO_ROOT = Path(__file__).resolve().parents[1]
OFF_PEAK = datetime(2026, 10, 18, 15, 0, tzinfo=ZoneInfo("Europe/Stockholm"))
REF = "tests/test_feature.py::test_ac_1"
TEST_SOURCE = textwrap.dedent(
    """
    from impl import answer


    def test_ac_1():
        assert answer() == 42
    """
)
REVIEW_PASS = json.dumps({"verdict": "pass", "findings": []})
STRICT = Protection(checked=True, strict=True)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _slices(*ids: str) -> list[dict]:
    return [{"id": sid, "text": f"slice {sid}", "status": "todo",
             "acceptance_ids": ["AC-1"]} for sid in ids]


def _task(task_id: str = "T-1", **overrides) -> dict:
    acceptance = [
        {"id": "AC-1", "text": "answer() returns 42",
         "check": {"type": "test", "ref": REF}}
    ]
    task = {
        "id": task_id,
        "title": f"Make answer() return 42 ({task_id})",
        "source": f"docs/{task_id}.md",
        "kind": "build",
        "priority": "P1",
        "status": "ready",
        "depends_on": [],
        "risk": [],
        "gates": {"spec_approval": True, "merge": "human", "deploy": "human"},
        "acceptance": acceptance,
        "acceptance_hash": acceptance_hash(acceptance),
        "approved_at": "2026-10-18T10:00:00Z",
        "approved_by": "owner",
        "budget": {"size": "S", "max_attempts": 3, "max_turns": 20,
                   "wall_clock_min": 30},
        "scope": {"paths": ["impl.py", "tests/test_feature.py"]},
        "attempts": [],
    }
    task.update(overrides)
    return task


class Seats:
    """Stub seats: the implementer makes answer() return 42; review passes."""

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        run_dir = Path(run_dir)
        if seat == "implementer":
            (run_dir / "impl.py").write_text("def answer():\n    return 42\n")
            (run_dir / "tests").mkdir(exist_ok=True)
            (run_dir / "tests" / "test_feature.py").write_text(TEST_SOURCE)
            return SessionRecord(seat=seat, status="completed", num_turns=3,
                                 model="stub-model", result="Implemented answer().")
        return SessionRecord(seat=seat, status="completed", num_turns=1,
                             model="stub-model", result=REVIEW_PASS)


class Env:
    """One fixture project with no deploy target: repo, bare remote, root."""

    def __init__(self, tmp_path: Path, tasks: list, *, mechanism: str = "none"):
        self.tmp = tmp_path
        self.root = tmp_path / "factory-root"
        (self.root / "holdouts" / "fixture").mkdir(parents=True)
        self.repo = tmp_path / "proj"
        self.remote = tmp_path / "remote.git"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "fixture@example.com")
        _git(self.repo, "config", "user.name", "Fixture")
        _git(self.repo, "config", "core.autocrlf", "false")
        (self.repo / "impl.py").write_text("def answer():\n    return 0\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_base.py").write_text(
            "def test_base():\n    assert True\n")
        self.profile = {
            "name": "fixture",
            "providers_allowed": ["anthropic"],
            "repo": {"path": str(self.repo), "default_branch": "main",
                     "remote": str(self.remote), "merge_method": "squash"},
            "commands": {
                "setup": "true",
                "test": f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider",
            },
            "paths": {"risk": {"payments": ["src/pay/**"]},
                      "protected": [".factory/**"]},
            "dependency_manifests": ["pyproject.toml"],
            "deploy": {"mechanism": mechanism, "auto_on_merge": False},
            "live_checks": {},
            "docs_allowlist": [],
        }
        factory_dir = self.repo / ".factory"
        factory_dir.mkdir()
        (factory_dir / "project.yaml").write_text(yaml.safe_dump(self.profile))
        self.queue_path = factory_dir / "tasks.json"
        doc = {"version": 1, "project": "fixture", "tasks": tasks}
        self.queue_path.write_text(json.dumps(doc, indent=2) + "\n")
        (self.repo / ".gitignore").write_text(".factory/*.lock\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "base")
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo),
                        str(self.remote)], check=True)
        self.prs: list[PullRequest] = []
        ledger_approve(self.root, self.queue_path)  # once: the owner's approval

    def open_pr(self, pr: PullRequest) -> str:
        self.prs.append(pr)
        return f"https://github.com/fixture/fixture/pull/{len(self.prs)}"

    def task(self, task_id: str = "T-1") -> dict:
        return TaskQueue(self.queue_path).get(task_id)

    def notes(self, task_id: str = "T-1") -> list[str]:
        log = ProgressLog.for_task(self.root, "fixture", task_id)
        return [e.get("note", "") for e in log.entries()]

    def approved(self, task_id: str = "T-1") -> bool:
        ledger = ApprovalLedger.for_project(self.root, "fixture")
        return ledger.has_contract(task_id, contract_hash(self.task(task_id)))

    def run(self, pr_state: str = "open"):
        return run_once(
            self.queue_path, factory_root=self.root, session_runner=Seats(),
            open_pr=self.open_pr, now=lambda: OFF_PEAK,
            protection=lambda remote, branch: STRICT,
            pr_state=lambda url: pr_state,
        )

    def advance_remote_main(self, impl_body: str) -> None:
        """Commit a conflicting impl.py to the remote's main."""
        scratch = self.tmp / "advance"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(scratch)],
                       check=True)
        (scratch / "impl.py").write_text(impl_body)
        ident = ("-c", "user.email=x@x", "-c", "user.name=x")
        _git(scratch, *ident, "add", "-A")
        _git(scratch, *ident, "commit", "-qm", "remote moves on")
        _git(scratch, "push", "-q", "origin", "HEAD:main")

    def edit(self, task_id: str, fn) -> None:
        """Apply ``fn`` to one task and save (test set-up only)."""
        q = TaskQueue(self.queue_path)
        fn(q.get(task_id))
        q.save()


def _status_of_slices(task: dict) -> dict:
    return {s["id"]: s["status"] for s in task["slices"]}


# ------------------------------------------------------------------ AC-1 ---


def test_ac_1():
    """The writer: the latest attempt's slice is marked merged; unsliced is
    unchanged; no attempt or an unknown slice id marks nothing and says
    why; a second call changes nothing."""
    unsliced = _task(attempts=[{"slice_id": "T-1"}])
    before = json.dumps(unsliced, sort_keys=True)
    mark = mark_merged_slice(unsliced)
    assert mark.outcome == "unsliced"
    assert json.dumps(unsliced, sort_keys=True) == before

    sliced = _task(slices=_slices("S-1", "S-2"),
                   attempts=[{"slice_id": "S-1"}, {"slice_id": "S-2"}])
    mark = mark_merged_slice(sliced)
    assert (mark.outcome, mark.slice_id) == ("marked", "S-2")
    assert _status_of_slices(sliced) == {"S-1": "todo", "S-2": "merged"}
    snapshot = json.dumps(sliced, sort_keys=True)
    again = mark_merged_slice(sliced)                      # idempotent
    assert (again.outcome, again.slice_id) == ("already_merged", "S-2")
    assert json.dumps(sliced, sort_keys=True) == snapshot

    for attempts, named in (([], "no attempts"),
                            ([{"slice_id": "S-9"}], "S-9"),
                            ([{"run_id": "r"}], "names no slice")):
        task = _task(slices=_slices("S-1", "S-2"), attempts=attempts)
        before = json.dumps(task, sort_keys=True)
        mark = mark_merged_slice(task)
        assert mark.outcome == "unmatched" and mark.slice_id is None
        assert named in mark.detail and "never guessed" in mark.detail
        assert json.dumps(task, sort_keys=True) == before   # nothing marked

    twins = _task(slices=_slices("S-1", "S-1"), attempts=[{"slice_id": "S-1"}])
    assert mark_merged_slice(twins).outcome == "unmatched"  # ambiguous: no guess
    assert [s["status"] for s in twins["slices"]] == ["todo", "todo"]


def test_ac_1_the_sweep_stamp_marks_the_slice_in_the_same_write(
        tmp_path: Path, monkeypatch):
    """The open-PR loop's merged stamp carries the slice mark: no save
    ever holds the stamp without the slice merged."""
    env = Env(tmp_path, [_task(slices=_slices("S-1", "S-2"))])
    assert env.run().outcome == "pr_opened"
    assert env.task()["attempts"][-1]["slice_id"] == "S-1"

    saves: list[tuple[bool, str]] = []
    real_save = TaskQueue.save

    def spy(self, *a, **k):
        task = next((t for t in self.doc["tasks"] if t["id"] == "T-1"), None)
        if task is not None:
            links = task.get("links") or {}
            stamped = bool(links.get("pr")) and links.get("merged") == links["pr"]
            saves.append((stamped, task["slices"][0]["status"]))
        return real_save(self, *a, **k)

    monkeypatch.setattr(TaskQueue, "save", spy)
    env.run(pr_state="merged")
    assert (True, "merged") in saves
    assert (True, "todo") not in saves
    assert _status_of_slices(env.task())["S-1"] == "merged"


def test_ac_1_the_recovery_writer_marks_the_slice(tmp_path: Path):
    """``recover_pr_merged`` (a parked task whose PR you merged on GitHub)
    marks the slice in its own write, and the recovery note names it."""
    env = Env(tmp_path, [_task(slices=_slices("S-1", "S-2"))])
    assert env.run().outcome == "pr_opened"
    env.advance_remote_main("def answer():\n    return 99\n")
    assert env.run().outcome == "needs_human"             # parked: stale_base
    pr = env.task()["links"]["pr"]
    q = TaskQueue(env.queue_path)
    assert q.recover_pr_merged("T-1", merged_url=pr) == "in_review"
    task = TaskQueue(env.queue_path).get("T-1")           # what reached disk
    assert task["links"]["merged"] == pr
    assert _status_of_slices(task) == {"S-1": "merged", "S-2": "todo"}


def test_ac_1_an_unmatched_slice_is_logged_not_guessed(tmp_path: Path):
    """A merged PR whose latest attempt names no slice of the task marks
    nothing; the progress log says why; the task is not moved on."""
    env = Env(tmp_path, [_task(slices=_slices("S-1", "S-2"))])
    assert env.run().outcome == "pr_opened"
    # The owner renames the open slice and re-approves: the latest attempt
    # now names a slice the task no longer has.
    env.edit("T-1", lambda t: t["slices"][0].update(id="S-9"))
    ledger_approve(env.root, env.queue_path)

    env.run(pr_state="merged")

    task = env.task()
    assert task["links"]["merged"] == task["links"]["pr"]
    assert _status_of_slices(task) == {"S-9": "todo", "S-2": "todo"}
    assert task["status"] == "in_review"
    assert any("S-1" in n and "never guessed" in n for n in env.notes())


# ------------------------------------------------------------------ AC-2 ---


def test_ac_2(tmp_path: Path):
    """No deploy target: the first slice's merge takes the task
    in_review -> deploying -> ready in the same run, the log names both
    slices, and the next pick is the next slice."""
    env = Env(tmp_path, [_task(slices=_slices("S-1", "S-2"))])
    assert env.run().outcome == "pr_opened"

    env.run(pr_state="merged")

    task = env.task()
    assert task["status"] == "ready"
    assert _status_of_slices(task) == {"S-1": "merged", "S-2": "todo"}
    assert any("S-1" in n and "S-2" in n and "ready" in n for n in env.notes())
    pick = pick_next(TaskQueue(env.queue_path).doc["tasks"])
    assert pick is not None and pick.slice is not None
    assert (pick.task["id"], pick.slice["id"]) == ("T-1", "S-2")


def test_ac_2_the_old_merged_pr_never_marks_the_next_slice(tmp_path: Path):
    """After continuation the task still holds the merged PR's link. If the
    next slice's run parks with no PR of its own, the sweep must not read
    that old, already-merged link as the next slice's merge."""
    env = Env(tmp_path, [_task(slices=_slices("S-1", "S-2"))])
    assert env.run().outcome == "pr_opened"
    env.run(pr_state="merged")
    assert env.task()["status"] == "ready"
    q = TaskQueue(env.queue_path)
    q.transition("T-1", "in_progress")
    q.append_attempt("T-1", {
        "run_id": "run-t1-s2", "slice_id": "S-2",
        "started": "2026-10-18T10:00:00Z", "outcome": "escalated",
        "prompt_versions": {}, "skills": [],
        "escalation": "attempts_exhausted", "note": "fixture park",
    })
    q.transition("T-1", "needs_human")

    env.run(pr_state="merged")

    task = env.task()
    assert task["status"] == "needs_human"
    assert _status_of_slices(task) == {"S-1": "merged", "S-2": "todo"}


def test_ac_2_a_stamp_written_before_f136_moves_on(tmp_path: Path):
    """The wo19c shape: a merge stamped before F-136 left its slice todo
    and the task stuck in in_review. The close pass marks the slice (the
    one writer, idempotent) and moves the task on, with no gh round-trip."""
    env = Env(tmp_path, [_task(slices=_slices("S-1", "S-2"))])
    assert env.run().outcome == "pr_opened"
    env.edit("T-1", lambda t: t["links"].update(merged=t["links"]["pr"]))
    assert _status_of_slices(env.task())["S-1"] == "todo"

    # The close pass runs before the pick, so this same run moves the task
    # on and then builds slice 2.
    result = env.run(pr_state="open")  # never asked: a stamped link is terminal

    task = env.task()
    assert _status_of_slices(task) == {"S-1": "merged", "S-2": "todo"}
    assert result.outcome == "pr_opened"
    assert task["attempts"][-1]["slice_id"] == "S-2"
    assert any("slice S-1 is merged" in n and "S-2" in n for n in env.notes())


def test_ac_2_continuation_respects_dependencies(tmp_path: Path):
    """The readiness sync runs after the continuation in the same run: a
    task whose dependency is not met lands blocked, never a ready that
    cannot be picked."""
    env = Env(tmp_path, [_task("T-0", status="done"),
                         _task(slices=_slices("S-1", "S-2"), depends_on=["T-0"])])
    # A done task keeps the ledger entry it was approved under (the
    # fixture helper records none for done).
    ApprovalLedger.for_project(env.root, "fixture").record_task_for(env.task("T-0"))
    assert env.run().outcome == "pr_opened"
    # The dependency is reopened by hand (an owner act); the merge then
    # arrives with T-0 no longer done.
    env.edit("T-0", lambda t: t.update(status="draft"))

    env.run(pr_state="merged")

    task = env.task()
    assert _status_of_slices(task)["S-1"] == "merged"
    assert task["status"] == "blocked"


def test_ac_2_deploy_target_profiles_are_unchanged(tmp_path: Path):
    """A deploy target keeps the merged task in in_review (F-14's), though
    the slice is still marked merged (AC-1 is every profile's)."""
    env = Env(tmp_path, [_task(slices=_slices("S-1", "S-2"))], mechanism="vercel")
    assert env.run().outcome == "pr_opened"

    env.run(pr_state="merged")

    task = env.task()
    assert task["status"] == "in_review"
    assert _status_of_slices(task) == {"S-1": "merged", "S-2": "todo"}


def test_ac_2_the_last_slice_awaits_open_owner_steps(tmp_path: Path):
    """The last slice's merge closes exactly as today: awaiting_owner
    while an owner step is open."""
    env = Env(tmp_path, [_task(
        slices=_slices("S-1"),
        owner_steps=[{"text": "check the dashboard", "done": False}])])
    assert env.run().outcome == "pr_opened"
    env.run(pr_state="merged")
    task = env.task()
    assert _status_of_slices(task) == {"S-1": "merged"}
    assert task["status"] == "awaiting_owner"


# ------------------------------------------------------------------ AC-3 ---


def test_ac_3():
    """A slice's status is outside the contract hash; its id, text and
    acceptance_ids are in; the epoch is declared and fingerprinted."""
    assert SLICE_HASH_EXCLUDED_FIELDS == ("status",)

    base = _task(slices=_slices("S-1", "S-2"))
    h = contract_hash(base)
    moved = json.loads(json.dumps(base))
    moved["slices"][0]["status"] = "merged"
    assert contract_hash(moved) == h
    assert all("status" not in s for s in contract_view(moved)["slices"])
    assert contract_view(moved)["slices"][0]["id"] == "S-1"
    for key, value in (("id", "S-7"), ("text", "another slice"),
                       ("acceptance_ids", ["AC-2"])):
        edited = json.loads(json.dumps(base))
        edited["slices"][0][key] = value
        assert contract_hash(edited) != h, key
    dropped = json.loads(json.dumps(base))
    del dropped["slices"][1]
    assert contract_hash(dropped) != h

    entries = [e for e in load_register().entries if e.wo == "F-136"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry.migration.kind == "owner_action"
    assert entry.migration.command == "factory approve --adopt"
    assert "SLICE_HASH_EXCLUDED_FIELDS" in fingerprint_surfaces()["functions"]

    ledger = (REPO_ROOT / ".factory" / "BOOTSTRAP.md").read_text(encoding="utf-8")
    section = ledger.split("## F-136", 1)[1].split("\n## ", 1)[0]
    for task_id in JFO_AFFECTED:
        assert task_id in section, task_id


def test_ac_3_a_done_sliced_task_still_meets_its_dependents(tmp_path: Path):
    """A done task's approval was recorded over the old hash (slice status
    in), so after F-136 its ledger entry no longer matches. Done work needs
    no entry (adopt skips it): the pick must still read it as a met
    dependency, or every dependent idles forever (SFA's F-55 and F-129,
    F-130, F-131)."""
    done = _task("T-0", status="done", slices=_slices("S-1"))
    done["slices"][0]["status"] = "merged"
    env = Env(tmp_path, [done, _task(depends_on=["T-0"])])
    # No ledger entry matches T-0's current hash (ledger_approve skips done).
    assert not env.approved("T-0")

    assert env.run().outcome == "pr_opened"
    assert env.task()["attempts"][-1]["run_id"]


# The JobFinderOS tasks with slices past draft and not done, in the live
# queue of its working checkout on 2026-12-29 (all in_review): each holds
# a ledger approval over the old hash and needs `factory approve --adopt`
# once (AC-3).
JFO_AFFECTED = (
    "wo19a-tailor-judge-trust-boundary",
    "wo19c-language-requirement-flag",
    "wo21-pdf-text-layer-verification",
    "wo22-apply-link-recovery",
    "wo19c-language-requirement-flag-followup",
)


# ------------------------------------------------------------------ AC-4 ---


def test_ac_4(tmp_path: Path):
    """End to end, no hand edits: two scripted merges of a two-slice task
    with a dependent."""
    env = Env(tmp_path, [_task(slices=_slices("S-1", "S-2")),
                         _task("T-2", status="blocked", depends_on=["T-1"])])

    assert env.run().outcome == "pr_opened"                  # slice 1
    env.run(pr_state="merged")                               # merge 1
    task = env.task()
    assert _status_of_slices(task) == {"S-1": "merged", "S-2": "todo"}
    assert task["status"] == "ready"
    assert env.approved("T-1")                               # never unledgered
    assert env.task("T-2")["status"] == "blocked"

    assert env.run().outcome == "pr_opened"                  # slice 2
    assert env.task()["attempts"][-1]["slice_id"] == "S-2"
    env.run(pr_state="merged")                               # merge 2
    task = env.task()
    assert _status_of_slices(task) == {"S-1": "merged", "S-2": "merged"}
    assert task["status"] == "done"
    assert env.task("T-2")["status"] == "ready"


@pytest.mark.parametrize("name", ["test_ac_1", "test_ac_2", "test_ac_3", "test_ac_4"])
def test_contract_refs_exist(name):
    """The four refs F-136's acceptance names are real functions here."""
    assert callable(globals()[name])
