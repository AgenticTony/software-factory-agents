"""F-137: a merge stamped before F-136 marks its slice on every profile.

F-136's close pass (``_close_merged_tasks``) is the only code that marks the
slice of a merge stamped before F-136, and it returned at once on a profile
with a deploy target. JobFinderOS has one: three merged tasks there kept a
``todo`` slice, and a dependent stayed blocked — the case F-136 was opened
for. The pass now marks on every profile; only the close and the continuation
stay behind the deploy check (F-14's).

The fixtures here have a deploy target, except the one case that says it
has none. The rest of the no-deploy behaviour is F-136's own:
``tests/test_f136.py`` is unchanged and must pass as it is.
"""

from __future__ import annotations

import copy
import inspect
from pathlib import Path

import pytest
from _support.f63 import ledger_approve
from _support.f72 import Env72, Seats, _task
from _support.f75 import CI

from factory.approvals import ApprovalLedger
from factory.config import FactoryConfig
from factory.contract import contract_hash
from factory.mergeorder import CIState
from factory.pipeline.sweep import _close_merged_tasks
from factory.profile import load_profile
from factory.progress import ProgressLog
from factory.state import TaskQueue, unmet_dependencies

PR = "https://github.com/fixture/fixture/pull/175"
OLDER = "https://github.com/fixture/fixture/pull/174"
# A deploy target: not the none-form, so a merged task there waits for F-14.
DEPLOY = {"deploy": {"mechanism": "render (fixture api)"}}
# The progress entry the close pass writes for a slice it marks (AC-1).
MARKED = "slice_merged"
# AC-3: "no peak window" — the run never stops at its pick.
NO_PEAK = FactoryConfig(peak_window=None)
GREEN = CIState("success")


def _slice(sid: str) -> dict:
    return {"id": sid, "text": f"slice {sid}", "status": "todo",
            "acceptance_ids": ["AC-1"]}


def _attempt(slice_id: str, task_id: str) -> dict:
    """The attempt that published the task's PR, naming the slice it built."""
    return {"run_id": f"run-{task_id}", "slice_id": slice_id,
            "started": "2026-10-18T10:00:00Z", "outcome": "pass",
            "prompt_versions": {}, "skills": []}


def _stamped(task_id: str = "T-1", *, slices=("S-1",), attempt: str | None = "S-1",
             merged: str | None = PR, **overrides) -> dict:
    """A sliced task as JobFinderOS held it on 2026-12-30: ``in_review``,
    its PR recorded merged by a write that predates F-136, so the slice its
    attempt names is still ``todo``. ``attempt=None`` leaves no attempt;
    ``merged=None`` leaves the stamp out."""
    links = {"pr": PR, "branch": f"factory/{task_id}"}
    if merged is not None:
        links["merged"] = merged
    task = _task(task_id, status="in_review", links=links,
                 slices=[_slice(sid) for sid in slices],
                 attempts=[] if attempt is None else [_attempt(attempt, task_id)])
    task.update(overrides)
    return task


def _unsliced() -> dict:
    """A merged ``in_review`` task with no slices: most of JobFinderOS's."""
    return _task("T-1", status="in_review",
                 links={"pr": PR, "branch": "factory/T-1", "merged": PR})


def _child() -> dict:
    """An approved build task that depends on T-1 and sits blocked."""
    return _task("T-2", status="blocked", depends_on=["T-1"])


def _slices_of(task: dict) -> dict:
    return {s["id"]: s["status"] for s in task.get("slices") or []}


def _entries(root: Path, task_id: str) -> list[dict]:
    return ProgressLog.for_task(root, "fixture", task_id).entries()


def _outcomes(root: Path, task_id: str) -> list[str]:
    return [e.get("outcome", "") for e in _entries(root, task_id)]


class Fix:
    """A deploy-target project with a hand-minted, approved queue: the
    loaded profile, the queue, a factory root and the owner's ledger."""

    def __init__(self, tmp_path: Path, tasks: list[dict], *,
                 approve_tasks: bool = True, deploy: bool = True):
        self.env = Env72(tmp_path, tasks=tasks,
                         profile_extra=DEPLOY if deploy else None)
        self.root = self.env.root
        self.queue_path = self.env.queue_path
        # The profile as a run loads it: what the sweep hands the pass.
        self.profile = load_profile(self.queue_path.parent / "project.yaml")
        ledger_approve(self.root, self.queue_path, tasks=approve_tasks)
        self.ledger = ApprovalLedger.for_project(self.root, "fixture")

    def task(self, task_id: str) -> dict:
        return TaskQueue(self.queue_path).get(task_id)

    def tasks(self) -> list[dict]:
        return TaskQueue(self.queue_path).doc["tasks"]

    def outcomes(self, task_id: str) -> list[str]:
        return _outcomes(self.root, task_id)


def _sweep_form(fix: Fix) -> list:
    """The close pass in the sweep's own call form (sweep.py: after a
    recovery stamp, and again after a fresh one) — the run's queue, the
    loaded profile, the factory root and the run's ledger. A direct call:
    on a real run the sweep reaches it only after the pre-pick pass."""
    return _close_merged_tasks(TaskQueue(fix.queue_path), fix.profile, fix.root,
                               ledger=fix.ledger)


def _open_slice(tmp_path: Path) -> Env72:
    """The JobFinderOS shape by a real run: a one-slice task whose slice S-1
    holds an open PR, and an approved build task blocked on it."""
    env = Env72(tmp_path, tasks=[_task("T-1", slices=[_slice("S-1")]), _child()],
                profile_extra=DEPLOY)
    assert env.run(Seats(), config=NO_PEAK).outcome == "pr_opened"
    assert env.task("T-2")["status"] == "blocked"
    return env


def _stamp_before_f136(env: Env72) -> dict:
    """The one queue write that stands for a stamp written before F-136:
    the PR is recorded merged and the slice is left ``todo``. Returns the
    task as it then stands; nothing is edited after this."""
    queue = TaskQueue(env.queue_path)
    queue.get("T-1")["links"]["merged"] = env.task("T-1")["links"]["pr"]
    queue.save()
    task = env.task("T-1")
    assert (task["status"], _slices_of(task)) == ("in_review", {"S-1": "todo"})
    assert task["attempts"][-1]["slice_id"] == "S-1"
    return task


@pytest.fixture
def writes(monkeypatch) -> list[dict]:
    """Every queue save of the test, as the tasks each save would write."""
    seen: list[dict] = []
    real = TaskQueue.save

    def spy(self, *args, **kwargs):
        seen.append({t["id"]: copy.deepcopy(t) for t in self.doc["tasks"]})
        return real(self, *args, **kwargs)

    monkeypatch.setattr(TaskQueue, "save", spy)
    return seen


@pytest.fixture
def syncs(monkeypatch) -> list[tuple[bool, list]]:
    """Every readiness sync of the test: whether it ran INSIDE the close
    pass, and the task ids it moved."""
    seen: list[tuple[bool, list]] = []
    real = TaskQueue.sync_readiness

    def spy(self):
        inside = any(f.function == "_close_merged_tasks" for f in inspect.stack())
        moved = real(self)
        seen.append((inside, moved))
        return moved

    monkeypatch.setattr(TaskQueue, "sync_readiness", spy)
    return seen


# ------------------------------------------------------------------ AC-1 ---


def test_ac_1(tmp_path: Path, writes):
    """The close pass marks on every profile. On a deploy target a merged,
    approved, sliced ``in_review`` task gets its slice marked — saved with
    no status change, one progress entry naming the PR and the slice — and
    is neither closed nor moved on. A second pass saves nothing and logs
    nothing."""
    fix = Fix(tmp_path, [_stamped()])
    assert _slices_of(fix.task("T-1")) == {"S-1": "todo"}  # the shape this WO is for
    links = fix.task("T-1")["links"]

    assert _sweep_form(fix) == []                         # nothing closed, nothing continued

    task = fix.task("T-1")                                # read back from disk
    assert _slices_of(task) == {"S-1": "merged"}
    assert task["status"] == "in_review"
    assert task["links"] == links
    assert [w["T-1"] for w in writes] == [task]           # one save, and it held the mark
    assert fix.outcomes("T-1") == [MARKED]
    note = _entries(fix.root, "T-1")[0]["note"]
    assert PR in note and "S-1" in note

    # Already merged: nothing changes, nothing is saved, nothing is logged.
    before = fix.queue_path.read_bytes()
    del writes[:]
    assert _sweep_form(fix) == []
    assert writes == []
    assert fix.queue_path.read_bytes() == before
    assert fix.outcomes("T-1") == [MARKED]


def test_ac_1_every_stamped_task_is_marked(tmp_path: Path, writes):
    """JobFinderOS on 2026-12-30 held three such tasks. Each is marked, each
    gets one entry, and the pass's last save holds all three marks."""
    fix = Fix(tmp_path, [_stamped("T-1"), _stamped("T-2"), _stamped("T-3")])

    assert _sweep_form(fix) == []

    for task_id in ("T-1", "T-2", "T-3"):
        assert _slices_of(fix.task(task_id)) == {"S-1": "merged"}
        assert fix.outcomes(task_id) == [MARKED]
    assert writes and all(_slices_of(t) == {"S-1": "merged"} for t in writes[-1].values())


def test_ac_1_two_stamps_close_cleanly_on_a_no_deploy_profile(tmp_path: Path):
    """The same loop on a no-deploy profile, where F-136's behaviour stays.
    Two pre-F-136 stamps in one queue used to end the pass in a
    TransitionError on the second task: the first save replaces the queue's
    document, and a task read before that save is a stale copy, so the
    second mark never reached the queue its own close then read. Both are
    now marked and closed in one pass, as F-136 meant."""
    fix = Fix(tmp_path, [_stamped("T-1"), _stamped("T-2")], deploy=False)

    assert _sweep_form(fix) == [("T-1", "done"), ("T-2", "done")]

    for task_id in ("T-1", "T-2"):
        task = fix.task(task_id)
        assert (task["status"], _slices_of(task)) == ("done", {"S-1": "merged"})


# Every shape that must mark nothing on a deploy target.
WRONG = {
    "a stamp naming an older PR": dict(merged=OLDER),
    "no attempts": dict(attempt=None),
    "an attempt naming no slice": dict(attempt=""),
    "an attempt naming a slice the task lacks": dict(attempt="S-9"),
    "the same slice id twice": dict(slices=("S-1", "S-1")),
    "ready, an old stamp": dict(status="ready"),
    "blocked, an old stamp": dict(status="blocked"),
    "draft, an old stamp": dict(status="draft"),
}


@pytest.mark.parametrize("case", sorted(WRONG) + ["unsliced"])
def test_ac_1_wrong_marks_mark_nothing(tmp_path: Path, writes, case):
    """A stamp that is not this PR's, an attempt that names no slice of the
    task, a task that left ``in_review``, a task with no slices: nothing is
    marked, saved or logged, and the queue file stays byte for byte."""
    task = _unsliced() if case == "unsliced" else _stamped(**WRONG[case])
    fix = Fix(tmp_path, [task])
    before = fix.queue_path.read_bytes()

    assert _sweep_form(fix) == []

    assert writes == []
    assert fix.queue_path.read_bytes() == before
    assert fix.outcomes("T-1") == []


def test_ac_1_an_unapproved_task_is_not_marked(tmp_path: Path, writes):
    """The ledger check stays before the mark: a task whose contract the
    ledger does not cover is left exactly as it is."""
    fix = Fix(tmp_path, [_stamped()], approve_tasks=False)
    assert not fix.ledger.has_contract("T-1", contract_hash(fix.task("T-1")))
    before = fix.queue_path.read_bytes()

    assert _sweep_form(fix) == []

    assert writes == []
    assert fix.queue_path.read_bytes() == before
    assert fix.outcomes("T-1") == []


def test_ac_1_the_ledger_check_comes_before_the_mark(tmp_path: Path):
    """The ledger check is not only there; it comes first. An unapproved task
    sits ahead of an approved one: the approved task's mark is saved, and
    that save must not carry a mark of the unapproved task with it — so
    nothing of that task may be marked even in memory before the check."""
    fix = Fix(tmp_path, [_stamped("T-1"), _stamped("T-2")], approve_tasks=False)
    ApprovalLedger.for_project(fix.root, "fixture").record_task_for(fix.task("T-2"))
    ledger = ApprovalLedger.for_project(fix.root, "fixture")
    assert not ledger.has_contract("T-1", contract_hash(fix.task("T-1")))
    assert ledger.has_contract("T-2", contract_hash(fix.task("T-2")))

    assert _sweep_form(fix) == []

    assert _slices_of(fix.task("T-1")) == {"S-1": "todo"}
    assert _slices_of(fix.task("T-2")) == {"S-1": "merged"}
    assert (fix.outcomes("T-1"), fix.outcomes("T-2")) == ([], [MARKED])


def test_ac_1_two_slices_mark_the_merged_one_and_move_nothing(tmp_path: Path):
    """The multi-slice shape on a deploy target: the merge marks s1 and the
    pass stops there. The task stays ``in_review``, s2 stays ``todo``, and
    no entry claims a continuation or a close (both are F-14's here)."""
    fix = Fix(tmp_path, [_stamped(slices=("S-1", "S-2")), _child()])

    assert _sweep_form(fix) == []

    task = fix.task("T-1")
    assert task["status"] == "in_review"
    assert _slices_of(task) == {"S-1": "merged", "S-2": "todo"}
    assert fix.outcomes("T-1") == [MARKED]
    assert "S-1" in _entries(fix.root, "T-1")[0]["note"]


def test_ac_1_a_fresh_stamp_gets_no_mark_entry(tmp_path: Path):
    """A merge the sweep stamps today marks its slice in the stamp's own
    write (F-136), and the sweep then runs the close pass. That pass finds
    the slice already merged: it writes no entry of its own (only the
    close pass writes one with this outcome)."""
    env = Env72(tmp_path, tasks=[_task("T-1", slices=[_slice("S-1")])],
                profile_extra=DEPLOY)
    assert env.run(Seats(), config=NO_PEAK).outcome == "pr_opened"

    env.run(Seats(), config=NO_PEAK, pr_state=lambda url: "merged")

    task = env.task("T-1")
    assert task["status"] == "in_review"
    assert _slices_of(task) == {"S-1": "merged"}
    assert MARKED not in _outcomes(env.root, "T-1")


# ------------------------------------------------------------------ AC-2 ---


def test_ac_2(tmp_path: Path, syncs):
    """A dependent meets the marked task. Called the way the sweep calls it,
    the pass that marks the last slice runs the readiness sync itself: when
    it returns, the dependent is met and sits ``ready`` on disk."""
    fix = Fix(tmp_path, [_stamped(), _child()])
    assert unmet_dependencies(fix.task("T-2"), fix.tasks()) == ["T-1"]

    assert _sweep_form(fix) == []

    assert unmet_dependencies(fix.task("T-2"), fix.tasks()) == []
    assert fix.task("T-2")["status"] == "ready"
    assert syncs == [(True, ["T-2"])]             # one sync, from inside the pass


def test_ac_2_a_slice_still_unmerged_meets_nothing(tmp_path: Path, syncs):
    """Two slices and one merged: the pass marks it and runs the sync, and
    the dependent is still unmet and still ``blocked``."""
    fix = Fix(tmp_path, [_stamped(slices=("S-1", "S-2")), _child()])

    assert _sweep_form(fix) == []

    assert unmet_dependencies(fix.task("T-2"), fix.tasks()) == ["T-1"]
    assert fix.task("T-2")["status"] == "blocked"
    assert syncs == [(True, [])]


def test_ac_2_before_the_pick_the_pass_syncs_itself(tmp_path: Path, syncs):
    """The other call site: ``run_once`` runs the pass before its own sync.
    The dependent's move to ``ready`` is the pass's own doing — its sync
    runs inside it — and the run then picks the dependent."""
    env = _open_slice(tmp_path)
    _stamp_before_f136(env)

    result = env.run(Seats(), config=NO_PEAK, ci_state=CI(default=GREEN))

    assert (result.outcome, result.task_id) == ("pr_opened", "T-2")
    assert env.task("T-2")["attempts"][-1]["slice_id"] == "T-2"
    assert (True, ["T-2"]) in syncs
    assert env.task("T-1")["status"] == "in_review"


# ------------------------------------------------------------------ AC-3 ---


def test_ac_3(tmp_path: Path, writes):
    """End to end, the JobFinderOS shape: a deploy target and no peak
    window. One ``factory run`` marks the slice, leaves the task
    ``in_review`` with its links unchanged, and picks the dependent in that
    same run. A second run does not mark it again."""
    env = _open_slice(tmp_path)
    stamped = _stamp_before_f136(env)
    n0 = len(_entries(env.root, "T-1"))

    result = env.run(Seats(), config=NO_PEAK, ci_state=CI(default=GREEN))

    task = env.task("T-1")
    assert task["status"] == "in_review"
    assert _slices_of(task) == {"S-1": "merged"}
    assert task["links"] == stamped["links"]
    assert (result.outcome, result.task_id) == ("pr_opened", "T-2")
    assert len(env.task("T-2")["attempts"]) == 1           # its first attempt
    entries = _entries(env.root, "T-1")
    assert [e["outcome"] for e in entries[n0:]] == [MARKED]
    merged = stamped["links"]["merged"]
    assert merged in entries[n0]["note"] and "S-1" in entries[n0]["note"]

    # The second run: the slice stays merged, the task stays ``in_review``,
    # no entry is added, and no save of that run touches the task.
    del writes[:]
    env.run(Seats(), config=NO_PEAK, ci_state=CI(default=GREEN))

    assert env.task("T-1") == task
    assert writes and all(w["T-1"] == task for w in writes)
    assert _entries(env.root, "T-1") == entries


@pytest.mark.parametrize("name", ["test_ac_1", "test_ac_2", "test_ac_3"])
def test_contract_refs_exist(name):
    """The three refs F-137's acceptance names are real functions here."""
    assert callable(globals()[name])
