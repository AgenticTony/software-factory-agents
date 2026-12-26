"""F-117 — a spent run stops early and its PR says what is true.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f117.py::test_ac_N``
means a test function with exactly that name.

Three acceptance criteria (docs/briefs/f117-brief.md):

- AC-1 a fix round needs a usable window: from the second round of a
  run on, an implementer window under ``FIX_ROUND_MIN_WALL_MIN`` (5.0)
  parks ``budget_exhausted`` before any session starts; round 1 keeps
  F-64's rule; the CI fix round's wall check promises only windows this
  loop would run.
- AC-2 the escalation body offers only commands that work: the accept
  line appears exactly for the classes ``escalation_accept_eligible``
  will accept; every other body says accept does not apply and offers
  the reject line with what reject does.
- AC-3 the body points at reports that say something: every report
  this run stored with content, newest first, labelled by attempt and
  by whether it judged the pushed tree; an empty report is never
  presented as the attempt's evidence; no content means "no report",
  never ``{}``.

Real vs stubbed (the F-38 split): the git fixtures, the queue, the
clone manager, the L0/L1 sandboxes and the recover writers are real;
only the model seats, the gh seams and the clocks are scripted
(tests/_support/f117.py and the f38/f72/f75/f79 harnesses).
"""

import json
import shlex
import subprocess
import sys
import threading
import zoneinfo
from datetime import datetime
from pathlib import Path

import pytest
from _support.f23 import _finding
from _support.f38 import Env, Fanout, _verdict
from _support.f63 import ledger_approve
from _support.f72 import SEAT_TOKEN, Env72, Seats, _task
from _support.f75 import CI, Actions, Env75
from _support.f117 import (
    FAILED_RUN,
    GREEN,
    LOG_TAIL,
    PENDING,
    RED,
    StepClock,
    body_answers,
    ci_seams,
    parked_escalation_task,
    write_queue,
)

import factory.orchestrator as orch
from factory.approve import ApprovalError, recover_task
from factory.config import FactoryConfig
from factory.pipeline import prpublish
from factory.pipeline.accounting import KEEP_WORK_REPLACED
from factory.publish import PublishError
from factory.session import SessionRecord
from factory.state import ACCEPT_RECOVERY_ESCALATIONS, TaskQueue

STOCKHOLM = zoneinfo.ZoneInfo("Europe/Stockholm")

BUDGET45 = {"size": "S", "max_attempts": 3, "max_turns": 20,
            "wall_clock_min": 45}
FAIL_VERDICT = _verdict(
    _finding("wrong value returned", severity="major"), declared="fail")
PASS_VERDICT = _verdict(
    _finding("rename helper _render", severity="minor"), declared="pass")
PYPROJECT_WITH_DEP = (
    "[project]\nname = 'fixture'\nversion = '0.1'\ndependencies = ['requests']\n"
)
IMPL_FIXED = "def answer():\n    return 42  # CI fix round\n"
QUOTA_REASON = "api_error_429: usage quota exceeded"
SCHEMA = Path(__file__).parents[1] / "factory" / "data" / "schema" / "tasks.schema.json"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True,
        text=True).stdout.strip()


def _burn_runner(seats, clock, impl_burn_minutes: list):
    """Wrap a scripted harness so each implementer call arms the clock
    with the given minutes (parent-measured session time); every other
    seat reports ~0. The F-64 _StepClock pattern."""
    base = seats.__call__
    state = {"n": 0}
    lock = threading.Lock()

    def runner(seat, prompt, run_dir, profile, **kwargs):
        if seat == "implementer":
            with lock:
                state["n"] += 1
                n = state["n"]
            minutes = impl_burn_minutes[min(n - 1, len(impl_burn_minutes) - 1)]
            if minutes:
                clock.arm(minutes * 60.0)
        return base(seat, prompt, run_dir, profile, **kwargs)

    return runner


def _fail_round1_reviews(seats):
    """A per-call review script: round 1's two reviewer seats FAIL the
    round (a major finding), every later review returns the default."""
    state = {"n": 0}

    def pick():
        with seats.lock:
            state["n"] += 1
            n = state["n"]
        return FAIL_VERDICT if n <= 2 else None

    return pick


def _abort_impl_after(seats, calls: int, reason: str):
    """Wrap a harness so implementer call N+1 returns a non-completed
    record (the wo19a round-2 shape: aborted on its wall clock, nothing
    committed)."""
    base = seats.__call__
    state = {"n": 0}
    lock = threading.Lock()

    def runner(seat, prompt, run_dir, profile, **kwargs):
        if seat == "implementer":
            with lock:
                state["n"] += 1
                n = state["n"]
            if n > calls:
                return SessionRecord(
                    seat=seat, status="aborted", num_turns=0,
                    model="stub-model", reason=reason)
        return base(seat, prompt, run_dir, profile, **kwargs)

    return runner


def _reports_dir(env) -> Path:
    return env.root / "reports" / "fixture" / "T-1"


def _dependency_task(task_id: str = "T-1") -> dict:
    """A task whose scope lets the implementer edit pyproject.toml —
    the new_dependency shape (test_f72's fixture, local copy so no
    test module is imported)."""
    return _task(task_id, scope={"paths": ["impl.py", "tests/test_feature.py",
                                           "pyproject.toml"]})


# ============================================================= AC-1 =========


def test_ac_1(tmp_path: Path, monkeypatch):
    """A fix round needs a usable window. The floor is 5.0 minutes;
    round 1 keeps F-64's rule; the CI fix round's wall check promises
    only what the loop would run; the quota and peak paths keep their
    order; nothing is spent on the refused round."""

    # (1) THE PHENOMENON (wo19a, 4.99-min edition): round 2's window is
    # 4.99 min — under the floor. Today the implementer STARTS; F-117
    # parks budget_exhausted before any session, with the note naming
    # the window and the floor.
    env = Env(tmp_path / "refused", tasks=[_task(budget=BUDGET45)])
    clock = StepClock()
    monkeypatch.setattr(orch, "time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)

    seats = Fanout(reviews=PASS_VERDICT)
    seats.on_reviewer = _fail_round1_reviews(seats)
    runner = _burn_runner(seats, clock, [45 - 19.9])
    result = env.run(runner)
    assert result.outcome == "needs_human", result
    assert result.escalation == "budget_exhausted", result
    assert seats.seats().count("implementer") == 1, (
        "a 4.9-min fix-round window started an implementer session")
    last = env.task()["attempts"][-1]
    assert last["escalation"] == "budget_exhausted"
    assert last["outcome"] == "escalated"
    assert last["rounds"] == 2 and last["turns"] == 0
    assert last["turns_by_seat"] == {}
    assert "validator_report" not in last  # the refused round stored nothing
    note = last["note"]
    assert "4.9 min remain beyond" in note, note
    assert "minimum a fix round needs" in note, note
    # no wasted slot: round 2 left no report behind
    assert not (_reports_dir(env) / f"{last['run_id']}-a2.json").exists()
    assert (_reports_dir(env) / f"{last['run_id']}-a1.json").is_file()
    # the work round 1 produced is still kept: the escalation PR exists
    assert len(env.prs) == 1 and env.prs[0].draft is True

    # (2) exactly the floor runs: windows of 5.0 and 5.01 minutes both
    # start round 2, granted exactly their window.
    for extra in (0.0, 0.01):
        env = Env(tmp_path / f"runs-{extra}", tasks=[_task(budget=BUDGET45)])
        clock = StepClock()
        monkeypatch.setattr(orch, "time", clock)
        monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
        # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
        monkeypatch.setattr("factory.pipeline.gaterun.time", clock)

        seats = Fanout(reviews=PASS_VERDICT)
        seats.on_reviewer = _fail_round1_reviews(seats)
        runner = _burn_runner(seats, clock, [45 - (20.0 + extra), 0])
        result = env.run(runner)
        assert result.outcome == "pr_opened", result
        timeouts = [kw["timeout_min"] for kw in seats.kwargs("implementer")]
        assert len(timeouts) == 2
        assert timeouts[1] == pytest.approx(5.0 + extra, abs=0.01), timeouts

    # (3) round 1 keeps today's rule: a 16- and an 18-minute budget (a
    # 1.0- and a 3.0-min window — both under the floor) still run their
    # FIRST round.
    for wall, window in ((16, 1.0), (18, 3.0)):
        env = Env(tmp_path / f"round1-{wall}",
                  tasks=[_task(budget={**BUDGET45, "wall_clock_min": wall})])
        seats = Fanout(reviews=PASS_VERDICT)
        result = env.run(seats)
        assert result.outcome == "pr_opened", result
        assert seats.kwargs("implementer")[0]["timeout_min"] == \
            pytest.approx(window, abs=0.05)

    # (4) a resumed run with kept work is still round 1: the F-79
    # keep-PR resume with an 18-minute wall (a 3.0-min window) runs its
    # first round; the floor never counts a previous run's attempts.
    from _support.f79 import fix_round, kept_park, recover_open

    p = kept_park(tmp_path / "resumed", monkeypatch)
    queue = TaskQueue(p.env.queue_path)
    task = queue.get("T-1")
    task["budget"]["wall_clock_min"] = 18
    queue.save()
    assert recover_open(p) == "in_review"
    result = fix_round(p, monkeypatch)
    assert result.outcome == "pr_opened", result
    assert "## Continuing kept work" in p.seats.prompts("implementer")[-1]

    # (5) the CI fix round's wall check uses the same rule: a red PR
    # whose remaining window (≈2 min here) cannot fund a fix round parks
    # ci_failed naming it — never promises a round the loop refuses.
    env = Env75(tmp_path / "ci-refused", tasks=[_task(budget=BUDGET45)])
    step = StepClock()
    monkeypatch.setattr(orch, "time", step)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", step)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.time", step)

    fake = ci_seams(monkeypatch, env,
                    Actions(failed_default=[FAILED_RUN], logs={101: LOG_TAIL}))
    ci = CI(default=[RED, PENDING, RED])
    seats = Seats()
    runner = _burn_runner(seats, step, [45 - 18.5])
    result = env.run(runner, ci_state=ci,
                     config=FactoryConfig(ci_wait_min=30))
    assert result.outcome == "needs_human", result
    assert result.escalation == "ci_failed", result
    assert len(seats.prompts("implementer")) == 1, (
        "an unfundable fix round was promised and then refused")
    ci_note = env.task()["attempts"][-1]["note"]
    assert "no fix round can run" in ci_note, ci_note
    assert "cannot fund another round" in ci_note, ci_note
    # self-check: the wall really sat in the floor band, not under the
    # reserve (which would refuse under any rule)
    remaining = 45 - 26.5 - sum(fake.sleeps) / 60.0
    assert 16.2 < remaining < 19.8, remaining
    assert env.draft_calls == [env.task()["links"]["pr"]]

    # (6) the fundable side: red CI with wall to spare still runs its
    # fix round and publishes.
    env = Env75(tmp_path / "ci-runs", tasks=[_task(budget=BUDGET45)])
    ci_seams(monkeypatch, env,
             Actions(failed_default=[FAILED_RUN], logs={101: LOG_TAIL}))
    ci = CI(default=[RED, PENDING, RED, GREEN])
    seats = Seats(impl_files=[{}, {"impl.py": IMPL_FIXED}])
    result = env.run(seats, ci_state=ci,
                     config=FactoryConfig(ci_wait_min=30))
    assert result.outcome == "pr_opened", result
    assert len(seats.prompts("implementer")) == 2

    # (7) the quota and peak-window paths are unchanged and keep their
    # order (the budget check neither swallows nor reorders them).
    env = Env(tmp_path / "peak", tasks=[_task(budget=BUDGET45)])
    seats = Fanout(reviews=PASS_VERDICT)
    in_peak = datetime(2026, 10, 19, 9, 0, tzinfo=STOCKHOLM)
    result = env.run(seats, now=lambda: in_peak)
    assert result.outcome == "peak_window", result
    assert seats.seats() == []

    env = Env(tmp_path / "quota", tasks=[_task(budget=BUDGET45)])
    seats = Fanout(reviews=PASS_VERDICT)
    base = seats.__call__

    def quota_runner(seat, prompt, run_dir, profile, **kwargs):
        if seat == "implementer":
            return SessionRecord(seat=seat, status="failed", num_turns=1,
                                 model="stub-model", reason=QUOTA_REASON)
        return base(seat, prompt, run_dir, profile, **kwargs)

    result = env.run(quota_runner)
    assert result.outcome == "quota_exhausted", result
    assert env.task()["attempts"][-1]["escalation"] == "quota_exhausted"

    # (8) the pinned values (the owner-confirmed F-64 pins stay).
    from factory.orchestrator import _MIN_IMPLEMENTER_WALL_MIN
    from factory.pipeline.runsupport import FIX_ROUND_MIN_WALL_MIN, REVIEW_WALL_RESERVE_MIN

    assert FIX_ROUND_MIN_WALL_MIN == 5.0
    assert REVIEW_WALL_RESERVE_MIN == 15.0
    assert _MIN_IMPLEMENTER_WALL_MIN == 1.0


# ============================================================= AC-2 =========


def test_ac_2(tmp_path: Path, monkeypatch):
    """The body offers only commands that work: the accept line exactly
    for the accept-eligible classes, the reject line with what reject
    does everywhere else, and the recover refusals agree with the body.
    A class replaced on the way out (publish_refused /
    pr_create_failed) never publishes a body — its exit is --redraft."""

    # (1) THE PHENOMENON: a budget_exhausted park (the full run, the
    # kept-work PR) — its body must NOT offer `factory recover --accept`
    # (the command refuses this class) and must offer the reject line.
    env = Env(tmp_path / "budget-body", tasks=[_task(budget=BUDGET45)])
    clock = StepClock()
    monkeypatch.setattr(orch, "time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)

    seats = Fanout(reviews=PASS_VERDICT)
    seats.on_reviewer = _fail_round1_reviews(seats)
    runner = _burn_runner(seats, clock, [45 - 18.2])
    result = env.run(runner)
    assert result.outcome == "needs_human", result
    assert result.escalation == "budget_exhausted", result
    body = env.prs[-1].body
    accept, reject = body_answers(body)
    assert accept is None, "budget_exhausted was offered --accept"
    assert reject == "factory recover T-1 --reject", body
    assert "accept does not apply" in body
    assert "new_dependency" in body and "risk_path_touched" in body
    assert "closes this PR" in body and "returns to draft" in body
    assert "branch stays on the remote" in body
    # the CI-suppression sentence never promises an accept that refuses
    assert "until `factory recover --accept`" not in body
    # the squashed commit's message follows the same rule
    branch = env.task()["links"]["branch"]
    msg = _git(env.remote, "log", "-1", "--format=%B", f"refs/heads/{branch}")
    assert "[skip ci]" in msg, msg
    assert "accept does not apply" in msg, msg

    # (2) the accept side, end to end: a new_dependency park offers the
    # accept line, and the printed command actually works against the
    # real recover.
    from _support.f72 import GhSeams

    dep_env = Env72(tmp_path / "dep", tasks=[_dependency_task()])
    dep_seats = Seats(impl_files=[{"pyproject.toml": PYPROJECT_WITH_DEP}])
    dep_result = dep_env.run(dep_seats)
    assert dep_result.outcome == "needs_human", dep_result
    assert dep_result.escalation == "new_dependency", dep_result
    dep_body = dep_env.prs[-1].body
    accept, reject = body_answers(dep_body)
    assert accept == ('factory recover T-1 --accept --evidence '
                      '"<what you checked>"'), dep_body
    assert reject == "factory recover T-1 --reject", dep_body
    assert "until `factory recover --accept`" in dep_body
    dep_branch = dep_env.task()["links"]["branch"]
    dep_msg = _git(dep_env.remote, "log", "-1", "--format=%B",
                   f"refs/heads/{dep_branch}")
    assert "[skip ci]" in dep_msg and "recover --accept" in dep_msg, dep_msg
    # the printed accept command runs (the f72 e2e, flags from the body)
    head = dep_env.remote_branch_sha(dep_branch)
    gh = GhSeams([head])
    status = recover_task(
        TaskQueue(dep_env.queue_path), "T-1", accept=True,
        evidence="read the diff; requests is the documented client",
        factory_root=dep_env.root, pr_head=gh.pr_head, pr_ready=gh.pr_ready,
        session_runner=Seats(), confirm=lambda q: True, echo=lambda t: None,
    )
    assert status == "in_review"

    # (3) the property over classes: for EVERY escalation class the body
    # could ever be built for (the schema enum, minus the classes that
    # never publish a body), the accept line appears exactly when the
    # park will satisfy escalation_accept_eligible.
    enum = json.loads(SCHEMA.read_text())["$defs"]["escalation"]["enum"]
    body_classes = [c for c in enum
                    if c not in orch._ESCALATION_PR_NEVER
                    and c not in KEEP_WORK_REPLACED]
    assert {"scope_change_needed", "attempts_exhausted", "budget_exhausted",
            "new_dependency", "risk_path_touched"} <= set(body_classes)
    empty_dir = tmp_path / "empty-reports"
    empty_dir.mkdir()
    for cls in body_classes:
        task = parked_escalation_task(cls)
        body = prpublish._escalation_pr_body(
            task, cls, "note", reports_dir=empty_dir, run_id="run-x",
            pushed_tree=None, secrets=(),
            builtin_runs=orch.BUILTIN_LAYER_RUNS)
        accept, reject = body_answers(body)
        assert reject == "factory recover T-1 --reject", (cls, body)
        if cls in ACCEPT_RECOVERY_ESCALATIONS:
            assert accept is not None, cls
            assert "T-1 --accept --evidence" in accept, cls
            assert "until `factory recover --accept`" in body, cls
        else:
            assert accept is None, (cls, body)
            assert "accept does not apply" in body, cls
            assert "until `factory recover --accept`" not in body, cls

    # (3b) A1 (round 2): the rule sentence is built from the SAME list
    # the gate reads, never a hardcoded second list — patch a third
    # member into the name the body reads and the sentence names it.
    monkeypatch.setattr(
        "factory.pipeline.prpublish.ACCEPT_RECOVERY_ESCALATIONS",
        ("new_dependency", "risk_path_touched", "attempts_resumed"))
    body = prpublish._escalation_pr_body(
        parked_escalation_task("budget_exhausted"), "budget_exhausted",
        "note", reports_dir=empty_dir, run_id="run-x",
        pushed_tree=None, secrets=(),
        builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert "accept does not apply" in body
    assert "`attempts_resumed`" in body, body
    monkeypatch.undo()
    body = prpublish._escalation_pr_body(
        parked_escalation_task("budget_exhausted"), "budget_exhausted",
        "note", reports_dir=empty_dir, run_id="run-x",
        pushed_tree=None, secrets=(),
        builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert "`new_dependency` and `risk_path_touched`" in body, body

    # (4) the commands the body prints run against the REAL recover:
    # reject works for every class, accept opens the gate exactly for
    # the two classes (a sentinel after the gate proves the pass), and
    # the class refusal the owner sees names the same rule the body
    # stated.
    for cls in body_classes:
        root = tmp_path / f"probe-{cls}"
        task = parked_escalation_task(cls)
        queue_path = write_queue(root / "q" / "tasks.json", [task])
        ledger_approve(root, queue_path)
        queue = TaskQueue(queue_path)
        body = prpublish._escalation_pr_body(
            task, cls, "note", reports_dir=empty_dir, run_id="run-x",
            pushed_tree=None, secrets=(),
            builtin_runs=orch.BUILTIN_LAYER_RUNS)
        accept, _ = body_answers(body)
        if accept is not None:
            def boom(url):
                raise RuntimeError("PAST-THE-GATE")

            with pytest.raises(RuntimeError, match="PAST-THE-GATE"):
                recover_task(queue, "T-1", accept=True, evidence="checked",
                             factory_root=root, pr_head=boom,
                             confirm=lambda q: True, echo=lambda t: None)
        else:
            with pytest.raises(ApprovalError) as caught:
                recover_task(queue, "T-1", accept=True, evidence="checked",
                             factory_root=root,
                             confirm=lambda q: True, echo=lambda t: None)
            assert "exactly those two" in str(caught.value), cls
        closed: list[str] = []
        status = recover_task(queue, "T-1", reject=True, factory_root=root,
                              pr_close=closed.append,
                              confirm=lambda q: True, echo=lambda t: None)
        assert status == "draft", cls
        assert closed == [task["links"]["pr"]], cls

    # (5) a class replaced on the way out never publishes a body: the
    # PR create fails → pr_create_failed with the original class, the
    # branch recorded, and --redraft is the exit that works.
    env = Env72(tmp_path / "pr-failed", tasks=[_task(budget=BUDGET45)])
    env.open_pr_error = PublishError("gh refused the PR")
    clock = StepClock()
    monkeypatch.setattr(orch, "time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)

    seats = Fanout(reviews=PASS_VERDICT)
    seats.on_reviewer = _fail_round1_reviews(seats)
    runner = _burn_runner(seats, clock, [45 - 18.2])
    result = env.run(runner)
    assert result.outcome == "needs_human", result
    assert result.escalation == "pr_create_failed", result
    assert env.prs == []
    replaced = env.task()["attempts"][-1]
    assert replaced["original_escalation"] == "budget_exhausted"
    assert (env.task().get("links") or {}).get("branch")
    assert not (env.task().get("links") or {}).get("pr")
    status = recover_task(TaskQueue(env.queue_path), "T-1", redraft=True,
                          evidence="branch inspected by hand",
                          factory_root=env.root, confirm=lambda q: True,
                          echo=lambda t: None)
    assert status == "draft"

    # (6) the workflow-file refusal inside _keep_work: publish_refused
    # with the original class, no PR, no body — --redraft again.
    wf_env = Env72(tmp_path / "wf", tasks=[_dependency_task()])
    wf_dir = wf_env.repo / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "deploy.yml").write_text(
        "name: deploy\non:\n  pull_request_target:\n    branches: [main]\n"
        "jobs:\n  deploy:\n    uses: ./.github/actions/deploy.yml\n")
    _git(wf_env.repo, "add", "-A")
    _git(wf_env.repo, "commit", "-qm", "add workflow")
    subprocess.run(["git", "-C", str(wf_env.repo), "push", "-q",
                    str(wf_env.remote), "main"], check=True)
    wf_env.base_sha = _git(wf_env.repo, "rev-parse", "HEAD")
    wf_result = wf_env.run(
        Seats(impl_files=[{"pyproject.toml": PYPROJECT_WITH_DEP}]))
    assert wf_result.outcome == "needs_human", wf_result
    assert wf_result.escalation == "publish_refused", wf_result
    assert wf_env.prs == []
    wf_last = wf_env.task()["attempts"][-1]
    assert wf_last["original_escalation"] == "new_dependency"
    assert "pull_request_target" in (wf_last.get("note") or "")
    status = recover_task(TaskQueue(wf_env.queue_path), "T-1", redraft=True,
                          evidence="nothing pushed; workflow inspected",
                          factory_root=wf_env.root, confirm=lambda q: True,
                          echo=lambda t: None)
    assert status == "draft"


# ============================================================= AC-3 =========


def _store_report(reports_dir: Path, run_id: str, attempt: int,
                  payload: dict) -> Path:
    path = reports_dir / f"{run_id}-a{attempt}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n")
    return path


def test_ac_3(tmp_path: Path, monkeypatch):
    """The body points at reports that say something: content reports
    listed newest-first with attempt numbers and the tree verdict,
    empty reports named as empty, another run's files never listed, and
    no content means "no report" — never ``{}``."""

    # (1) THE PHENOMENON (the wo19a shape): round 1 stores a full report
    # (a1), round 2's implementer aborts before committing anything —
    # its stored report (a2) is empty. The body lists BOTH, links a1 as
    # the evidence with its attempt number, names a2 as empty, and never
    # prints `{}` as a summary.
    env = Env72(tmp_path / "wo19a", tasks=[_task(budget={
        "size": "S", "max_attempts": 2, "max_turns": 20, "wall_clock_min": 45})])
    seats = Seats(reviews=(FAIL_VERDICT,))
    runner = _abort_impl_after(
        seats, 1, "session exceeded its wall-clock window")
    result = env.run(runner)
    assert result.outcome == "needs_human", result
    assert result.escalation == "attempts_exhausted", result
    body = env.prs[-1].body
    run_id = env.task()["attempts"][-1]["run_id"]
    reports_dir = _reports_dir(env)
    a1 = reports_dir / f"{run_id}-a1.json"
    a2 = reports_dir / f"{run_id}-a2.json"
    assert a1.is_file() and a2.is_file()
    # a2 is never presented as this attempt's evidence
    assert f"- this attempt: `{a2}`" not in body
    assert "attempt 2 produced no report content" in body, body
    assert f"`{a2}`" in body  # the empty report is still named, once
    # a1 is linked as the evidence, newest-first ordering
    assert f"- attempt 1: `{a1}`" in body, body
    assert body.index("attempt 2 produced no report content") < \
        body.index(f"- attempt 1: `{a1}`")
    # the L0 summary comes from a1, labelled with its attempt and the
    # tree verdict (round 2 committed nothing, so a1 judged the push)
    assert "## L0 summary (attempt 1 — judged the tree being pushed)" in body
    assert '"verdict": "pass"' in body
    # `{}` is never a summary
    assert "```json\n{}\n```" not in body
    # the tree verdict is honest: a1's judged tree IS the pushed tree
    branch = env.task()["links"]["branch"]
    pushed_tree = _git(env.remote, "rev-parse", f"refs/heads/{branch}^{{tree}}")
    assert json.loads(a1.read_text())["judged_tree"] == pushed_tree

    # (2) the stale-report label (unit, real files + real trees): a
    # report that judged tree A while tree B is pushed says so in those
    # words; a report with no recorded tree says it cannot be known.
    repo = tmp_path / "trees"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "fixture@example.com")
    _git(repo, "config", "user.name", "Fixture")
    (repo / "f.txt").write_text("A\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "a")
    tree_a = _git(repo, "rev-parse", "HEAD^{tree}")
    (repo / "f.txt").write_text("B\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "b")
    tree_b = _git(repo, "rev-parse", "HEAD^{tree}")
    reports_dir = tmp_path / "labels"
    run_id = "20261202T120000Z-f117aa"
    l0 = {"verdict": "pass", "commands": [{"command": "pytest", "output": "1 passed"}]}
    _store_report(reports_dir, run_id, 1,
                  {"L0": l0, "L1": None, "L2": None, "judged_tree": tree_a})
    _store_report(reports_dir, run_id, 2,
                  {"L0": None, "L1": None, "L2": None, "judged_tree": tree_b})
    task = parked_escalation_task("budget_exhausted")

    def build(pushed_tree, tail=None):
        kwargs = {}
        if tail is not None:
            kwargs["tail"] = tail
        return prpublish._escalation_pr_body(
            task, "budget_exhausted", "note", reports_dir=reports_dir,
            run_id=run_id, pushed_tree=pushed_tree, secrets=(), **kwargs,
            builtin_runs=orch.BUILTIN_LAYER_RUNS)

    stale = build(tree_b)
    assert "## L0 summary (attempt 1 — did not judge the tree being pushed)" \
        in stale, stale
    assert '"verdict": "pass"' in stale  # the report is still shown
    same = build(tree_a)
    assert "## L0 summary (attempt 1 — judged the tree being pushed)" in same
    # a report without a recorded tree (older writer) says so
    _store_report(reports_dir, run_id, 1,
                  {"L0": l0, "L1": None, "L2": None})
    unknown = build(tree_a)
    assert ("## L0 summary (attempt 1 — cannot be known whether it judged "
            "the tree being pushed)") in unknown, unknown

    # (3) another run's reports are never listed: a foreign run's -a1
    # with content and a marker stays out of this run's body.
    _store_report(reports_dir, "20260101T000000Z-otherrun", 1,
                  {"L0": {"verdict": "fail",
                          "commands": [{"command": "x",
                                        "output": "OTHERRUN-MARKER"}]},
                   "L1": None, "L2": None, "judged_tree": tree_a})
    foreign = build(tree_a)
    assert "OTHERRUN-MARKER" not in foreign
    assert "20260101T000000Z-otherrun" not in foreign
    assert foreign.count("- attempt") == 2  # attempts 1 and 2 only

    # (4) no content at all: "no report", never `{}` — and no summary
    # sections.
    empty_dir = tmp_path / "no-reports"
    empty_dir.mkdir()
    task = parked_escalation_task("attempts_exhausted")
    none_body = prpublish._escalation_pr_body(
        task, "attempts_exhausted", "note", reports_dir=empty_dir,
        run_id="run-x", pushed_tree=None, secrets=(),
        builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert "no report" in none_body, none_body
    assert "```json" not in none_body, none_body
    assert "{}" not in none_body, none_body
    # and a run whose every stored report is empty says the same
    empty_run = tmp_path / "empty-run"
    _store_report(empty_run, "run-x", 1,
                  {"L0": None, "L1": None, "L2": None})
    empty_body = prpublish._escalation_pr_body(
        task, "attempts_exhausted", "note", reports_dir=empty_run,
        run_id="run-x", pushed_tree=None, secrets=(),
        builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert "no report" in empty_body
    assert "```json" not in empty_body
    assert "attempt 1 produced no report content" in empty_body

    # (5) the answers and the reports list survive every tail step
    # (the body builder's own length cuts) — and a pathological note
    # is capped for the body, so the caller's final hard cut can never
    # drop them either (the attempt record keeps the note whole).
    for tail in (1500, 200, 0):
        cut = build(tree_a, tail=tail)
        assert "- attempt 1: `" in cut, (tail, cut)
        assert "- reject: `factory recover T-1 --reject`" in cut, tail
        assert "- accept does not apply" in cut, tail
    dep_task = parked_escalation_task("new_dependency")
    for tail in (1500, 200, 0):
        cut = prpublish._escalation_pr_body(
            dep_task, "new_dependency", "note", reports_dir=reports_dir,
            run_id=run_id, pushed_tree=tree_a, secrets=(), tail=tail,
            builtin_runs=orch.BUILTIN_LAYER_RUNS)
        assert ('- accept: `factory recover T-1 --accept --evidence '
                '"<what you checked>"`') in cut, tail
        assert "- attempt 1: `" in cut, tail
    from factory.pipeline.prpublish import _PR_BODY_LIMIT

    huge = prpublish._escalation_pr_body(
        task, "budget_exhausted", "N" * (_PR_BODY_LIMIT + 5000),
        reports_dir=reports_dir, run_id=run_id, pushed_tree=tree_a,
        secrets=(), tail=0,
        builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert len(huge) <= _PR_BODY_LIMIT, len(huge)
    assert huge.count("note truncated") == 1
    assert "- reject: `factory recover T-1 --reject`" in huge
    assert "- accept does not apply" in huge
    assert "- attempt 1: `" in huge

    # (6) the session-written side: hostile L0 output (ANSI, a run
    # secret, triple backticks) rides the SAME scrub+compact+fence
    # today's body used — the file-based list adds no unscrubbed path.
    # The profile TEXT stays control-free (the loader refuses controls,
    # F-43): a python one-liner builds them at runtime, so the controls
    # enter as gate OUTPUT, the channel that really carries them.
    hostile_code = (
        "import sys; sys.stdout.write(chr(27)+'[2J'+chr(27)+']0;pwned'"
        "+chr(7)+' rerun ```tricky '+" + repr(SEAT_TOKEN) + ")")
    test_cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(hostile_code)}"
    hostile_env = Env72(
        tmp_path / "hostile", tasks=[_task(budget=BUDGET45)],
        profile_extra={"commands": {"test": test_cmd}})
    monkeypatch.setattr(orch, "run_secrets",
                        lambda profile, config=None: (SEAT_TOKEN,))
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.run_secrets",
                        lambda profile, config=None: (SEAT_TOKEN,))
    monkeypatch.setattr("factory.pipeline.acceptrecovery.run_secrets", orch.run_secrets)

    monkeypatch.setattr("factory.pipeline.runsupport.run_secrets", orch.run_secrets)

    clock = StepClock()
    monkeypatch.setattr(orch, "time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)

    seats = Fanout(reviews=PASS_VERDICT)
    seats.on_reviewer = _fail_round1_reviews(seats)
    runner = _burn_runner(seats, clock, [45 - 18.2])
    result = hostile_env.run(runner)
    assert result.outcome == "needs_human", result
    h_body = hostile_env.prs[-1].body
    h_run = hostile_env.task()["attempts"][-1]["run_id"]
    h_a1 = _reports_dir(hostile_env) / f"{h_run}-a1.json"
    loaded = json.loads(h_a1.read_text())
    from factory.egress import scrub_session_value
    from factory.pipeline.diffwindow import _compact
    from factory.pipeline.prpublish import _PR_OUTPUT_TAIL
    expected = json.dumps(
        _compact(scrub_session_value(loaded["L0"], (SEAT_TOKEN,)),
                 _PR_OUTPUT_TAIL),
        indent=2, ensure_ascii=False)
    assert expected in h_body, "the stored-report render changed treatment"
    assert SEAT_TOKEN not in h_body
    assert "\x1b" not in h_body
