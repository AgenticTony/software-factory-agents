"""F-118 — Every failure says why, where the owner looks.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f118.py::test_ac_N``
means a test function with exactly that name.

Five acceptance criteria (BUILD-ORDER §F-118), each from the 2026-12-02
audit of JobFinderOS's live queue: 21 non-pass attempts whose reason
lives only in the progress log, 5 stored reports that are
``{"L0": null, "L1": null, "L2": null}``, 3 attempts that ran sessions
and link no report, 7 cut-off sessions with no cost, and a contract
review that timed out keeping nothing.

- AC-1 every non-pass attempt carries its ``reason`` — one line, at
  most 300 characters, built from the SAME ``_numbered_findings`` lines
  the progress log gets, from the record that decided the outcome (the
  failing gate, the session that ended, or the escalation's class and
  note);
- AC-2 the owner sees the reason without opening a file — the
  ``factory run``/``factory loop`` line, ``factory status <task>``'s
  attempt rows, the project page and the dashboard; a pre-F-118 attempt
  renders ``reason: not recorded (before F-118)``, never blank;
- AC-3 no stored report is empty (``_store`` refuses all-null layers
  without a ``stopped`` entry) and every attempt that started a session
  links a ``validator_report``;
- AC-4 a cut-off session keeps its turns and an estimated cost (the
  stream's observed usage priced from the registry's table,
  ``cost_estimated`` on the attempt; a model with no price stays
  unknown);
- AC-5 a contract review that fails leaves a failure record beside the
  store, quoted by the CLI's refusal and shown by ``factory approve``
  when no review exists for the current hash.

Real vs stubbed: git, the clone manager, the queue, the gates, the
stores and the renders are real; only the model seats and the SDK
stream are scripted (tests/_support/f72.py, f76.py, f80.py, f83.py,
f118.py).
"""

import asyncio
import json
from pathlib import Path

import pytest
from _support.f72 import Seats, _finding, _task, _verdict
from _support.f76 import Env76
from _support.f80 import OFF_PEAK, Env80
from _support.f83 import TelemetrySeats
from _support.f118 import (
    FailingReviewSeat,
    aborting_query,
    attempt_fixture,
    cli_loop_line,
    cli_run_line,
    message,
    write_queue_pair,
)

from factory.config import FactoryConfig
from factory.contract import contract_hash
from factory.orchestrator import RunResult
from factory.session import SessionRecord, run_session

# A price table with exactly one priced model: the estimate is
# arithmetic, the unpriced-model arm is a lookup miss.
PRICES = {"zai": {"glm-5.3": {
    "input": 1.0, "cache_read": 0.1, "cache_write": 1.2, "output": 2.0}}}

USAGE = {"input": 900, "cache_read": 100, "cache_write": 0, "output": 120}
# (900*1.0 + 100*0.1 + 0*1.2 + 120*2.0) / 1e6 = 0.00115
PRICED_COST = 0.00115


def _quota_env(tmp_path: Path, **task_overrides) -> Env76:
    return Env76(tmp_path / "q", tasks=[_task(**task_overrides)])


def test_ac_1(tmp_path: Path, monkeypatch):
    """AC-1 — every non-pass attempt carries its reason, from the
    record that decided the outcome."""

    # (1) an L2 failure: the reason is the L2 finding line, with the
    # count of what else the progress log holds. Round 2 passes, so the
    # failed attempt is recorded (a spent budget escalates without one)
    # and each attempt holds its own verdict: attempt 1 fail with the
    # L2 reason, attempt 2 pass with none.
    env = _quota_env(tmp_path, budget={"size": "S", "max_attempts": 2,
                                       "max_turns": 20, "wall_clock_min": 30})
    fail_round = _verdict(
        _finding(severity="major"),
        _finding(text="the sibling fetch lost its await", severity="major"),
    )
    seats = Seats(reviews=(fail_round, _verdict()))
    result = env.run(seats, config=FactoryConfig(ci_wait_min=0))
    assert result.outcome == "pr_opened", result
    attempts = env.task()["attempts"]
    assert [a["outcome"] for a in attempts] == ["fail", "pass"], attempts
    reason = attempts[0].get("reason")
    assert isinstance(reason, str) and reason, "the fail attempt has no reason"
    assert reason.startswith("[L2 "), reason
    assert "the helper is misnamed" in reason
    assert "+1 more in the progress log" in reason  # 2 findings, one named
    assert "\n" not in reason and len(reason) <= 300
    assert "reason" not in attempts[1]

    # The escalated shape: the class and the first line of the note —
    # never the round's finding.
    env_b = _quota_env(tmp_path / "b", budget={
        "size": "S", "max_attempts": 1, "max_turns": 20,
        "wall_clock_min": 30})
    result_b = env_b.run(Seats(reviews=(fail_round,)),
                         config=FactoryConfig(ci_wait_min=0))
    assert result_b.outcome == "needs_human", result_b
    attempt_b = env_b.task()["attempts"][-1]
    assert attempt_b["reason"] == (
        "attempts_exhausted: attempt budget spent without a passing round"), \
        attempt_b.get("reason")

    # (2) a session that ended decided the outcome: the implementer
    # aborted on wall clock before any gate ran (attempt budget 2 so
    # the failed round records its attempt before the park).
    env2 = _quota_env(tmp_path / "abort", budget={
        "size": "S", "max_attempts": 2, "max_turns": 20,
        "wall_clock_min": 30})
    seats2 = TelemetrySeats(impl_failed=("aborted", "wall_clock"))
    seats2.reviews = []  # never reached
    result2 = env2.run(seats2, config=FactoryConfig(ci_wait_min=0))
    assert result2.outcome == "needs_human", result2
    attempts2 = env2.task()["attempts"]
    assert attempts2[0]["outcome"] == "fail"
    assert attempts2[0]["reason"].startswith(
        "implementer session aborted: wall_clock"), \
        attempts2[0]["reason"]

    # (3) quota: the abort's reason names the class and the session's
    # own reason.
    env3 = _quota_env(tmp_path / "quota")
    seats3 = TelemetrySeats(
        impl_failed=("failed", "API error: 429 rate limit reached"))
    seats3.reviews = []
    result3 = env3.run(seats3, config=FactoryConfig(ci_wait_min=0))
    assert result3.outcome == "quota_exhausted", result3
    attempt3 = env3.task()["attempts"][-1]
    assert attempt3["reason"].startswith("quota_exhausted: API error: 429"), \
        attempt3["reason"]

    # (3b) round 1 failed on L0, round 2 failed on L2: attempt 2's
    # reason is L2's — each attempt its own decider, never the earlier
    # round's gate. (Budget 3: a failed round records its attempt only
    # while another can follow.)
    env3b = _quota_env(tmp_path / "l0thenl2", budget={
        "size": "S", "max_attempts": 3, "max_turns": 20,
        "wall_clock_min": 30})
    seats3b = Seats(
        impl_files=[{"tests/test_feature.py":
                     "def test_feature():\n    assert False\n"}, {}],
        reviews=(fail_round,))
    env3b.run(seats3b, config=FactoryConfig(ci_wait_min=0))
    attempts3b = env3b.task()["attempts"]
    assert [a["outcome"] for a in attempts3b] == \
        ["fail", "fail", "escalated"], attempts3b
    assert "[L0 " in attempts3b[0]["reason"], attempts3b[0]["reason"]
    assert attempts3b[1]["reason"].startswith("[L2 "), \
        attempts3b[1]["reason"]

    # (3c) the error path's classes carry their reason too: a push
    # fence refusal mid-publish escalates publish_refused with the
    # exception in the note — the reason says the class, not the
    # round's (passing) findings.
    import factory.orchestrator as orch
    from factory.pipeline.accounting import _attempt_reason
    from factory.publish import PushRefused

    env3c = _quota_env(tmp_path / "fence")
    monkeypatch.setattr("factory.pipeline.prpublish.check_push_content",
                        lambda *a, **k: (_ for _ in ()).throw(
                            PushRefused("the fence refused this range")))
    result3c = env3c.run(Seats(), config=FactoryConfig(ci_wait_min=0))
    assert result3c.outcome == "needs_human", result3c
    attempt3c = env3c.task()["attempts"][-1]
    assert attempt3c["escalation"] == "publish_refused", attempt3c
    assert attempt3c["reason"].startswith("publish_refused: PushRefused"), \
        attempt3c["reason"]
    # the same builder answers for every error-path class
    blank_reports = {"L0": None, "L1": None, "L2": None}
    assert _attempt_reason(
        "escalated", "orchestrator_error", "ValueError: boom", [],
        blank_reports, [], (),
        builtin_runs=orch.BUILTIN_LAYER_RUNS).startswith("orchestrator_error: ValueError")
    assert _attempt_reason(
        "escalated", "pr_create_failed", "gh refused", [],
        blank_reports, [], (),
        builtin_runs=orch.BUILTIN_LAYER_RUNS).startswith("pr_create_failed: gh refused")

    # (4) the decider is the FAILING gate, not the first finding: L0
    # passed with its own findings on the record and L2 failed — the
    # reason names L2. (Driven on the builder with the exact report
    # shape the gates store.)
    from factory.pipeline.report import _numbered_findings

    reports = {
        "L0": {"verdict": "pass", "findings": [
            {"id": "dep-1", "text": "a near-miss dependency warning"}]},
        "L1": {"verdict": "pass", "findings": []},
        "L2": {"verdict": "fail", "findings": [
            {"id": "R-9", "text": "the await dropped from the fetch"}]},
    }
    built = _attempt_reason("fail", None, None, [], reports, [], (),
                            builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert built.startswith("[L2 R-9]"), built
    # L0 failed and nothing else ran: L0's finding decides.
    reports_l0 = {"L0": {"verdict": "fail", "findings": [
                      {"id": "cmd-1", "text": "lint: exited 1"}]},
                  "L1": None, "L2": None}
    built_l0 = _attempt_reason("fail", None, None, [], reports_l0,
                               ["[session completed] noise"], (),
                               builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert built_l0.startswith("[L0 cmd-1]"), built_l0
    # The SAME scrubbed lines the progress log gets: the decider line is
    # one of _numbered_findings' own lines for that layer (minus its
    # list number — a reason is one line, not a list item).
    raw = _numbered_findings({"L2": reports["L2"]}, [], secrets=(),
                            builtin_runs=orch.BUILTIN_LAYER_RUNS)[0]
    assert built.startswith(raw[len("1. "):]), (built, raw)
    # The F-86 shape: lint repair fixed L0 (pass), then L1 failed —
    # L1's finding decides, not L0's record.
    reports_l1 = {"L0": {"verdict": "pass", "findings": [
                      {"id": "cmd-1", "text": "lint: exited 1 (repaired)"}]},
                  "L1": {"verdict": "fail", "findings": [
                      {"id": "t-1", "text": "the contract test stayed red"}]},
                  "L2": None}
    built_l1 = _attempt_reason("fail", None, None, [], reports_l1, [], (),
                              builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert built_l1.startswith("[L1 t-1]"), built_l1
    # An escalation says the class, not the round's finding.
    escalated = _attempt_reason(
        "escalated", "budget_exhausted",
        "wall-clock budget spent before the L2 review\nsecond line",
        [], reports, [], (),
        builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert escalated == ("budget_exhausted: wall-clock budget spent "
                         "before the L2 review"), escalated

    # (5) a session-walled reason stays one line, capped, scrubbed and
    # reloadable: ANSI, bidi, a newline, a token, a 10 KB finding and
    # backticks in the finding text.
    env5 = _quota_env(tmp_path / "hostile",
                      budget={"size": "S", "max_attempts": 1,
                              "max_turns": 20, "wall_clock_min": 30})
    monkeypatch.setattr(orch, "run_secrets",
                        lambda *a, **k: ("seat-token-f118",))
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.run_secrets", lambda *a, **k: ("seat-token-f118",))
    monkeypatch.setattr("factory.pipeline.acceptrecovery.run_secrets", orch.run_secrets)

    monkeypatch.setattr("factory.pipeline.runsupport.run_secrets", orch.run_secrets)

    hostile = (
        "\x1b[2Jwipe\b‮" + "x" * 10_000 + " `code` seat-token-f118\n"
        "second line")
    seats5 = Seats(reviews=(_verdict(_finding(text=hostile,
                                              severity="major")),))
    result5 = env5.run(seats5, config=FactoryConfig(ci_wait_min=0))
    assert result5.outcome == "needs_human", result5
    attempt5 = env5.task()["attempts"][0]
    reason5 = attempt5["reason"]
    assert "\n" not in reason5 and "\x1b" not in reason5
    assert "seat-token-f118" not in reason5
    assert len(reason5) <= 300
    from factory.state import TaskQueue

    TaskQueue(env5.queue_path)  # the queue reloads clean (F-109)

    # (5b) R1-B1: the cap never cuts inside an escape — a control
    # character at the cap boundary ends whole or not at all, never a
    # dangling `\x0`.
    import re as _re

    from factory.pipeline.accounting import REASON_CAP, _reason_flat

    for pad in range(0, 6):
        boundary = "A" * (REASON_CAP - 2 - pad) + "\nB" + "tail"
        capped = _reason_flat(boundary)
        assert capped.endswith("…"), (pad, capped[-12:])
        assert len(capped) <= REASON_CAP, (pad, len(capped))
        # a PARTIAL escape before the ellipsis: \x with 0-1 hex, \u
        # with 0-3 hex, or a lone backslash — a whole \xNN/\uNNNN is
        # fine (that is "a whole escape").
        assert not _re.search(
            r"\\x[0-9a-fA-F]?$|\\u[0-9a-fA-F]{0,3}$|\\$",
            capped[:-1]), (pad, capped[-12:])
    # an escape that completes before the cut stays whole
    whole = _reason_flat("A" * (REASON_CAP - 8) + "\n" + "B" * 20)
    assert "\\x0a" in whole and whole.endswith("…")

    # (6) an attempt with no decider at all still says something.
    assert _attempt_reason("fail", None, None, [], {"L0": None, "L1": None,
                                                    "L2": None}, [], (),
                                                    builtin_runs=orch.BUILTIN_LAYER_RUNS
                           ) is not None

    # (7) the hand-built escalation attempts — the pre-run refusals and
    # the sweep's parks — carry their reason too, never the pre-F-118
    # gap marker.
    task7 = _task()
    task7.pop("scope", None)  # schema: absent, not null
    env7 = Env76(tmp_path / "scopeless", tasks=[task7])
    result7 = env7.run(Seats(), config=FactoryConfig(ci_wait_min=0))
    assert result7.outcome == "needs_human", result7
    assert result7.escalation == "scope_missing", result7
    attempt7 = env7.task()["attempts"][-1]
    assert attempt7["reason"].startswith(
        "scope_missing: T-1 declares no file scope"), attempt7["reason"]

    from factory.pipeline.sweep import _sweep_escalation
    from factory.state import TaskQueue

    sweep_queue = write_queue_pair(
        tmp_path / "sw" / ".factory" / "tasks.json",
        [{**_task(), "status": "in_review", "attempts": [],
          "links": {}}])
    import yaml

    profile = yaml.safe_load((sweep_queue.parent / "project.yaml")
                             .read_text())
    result_s = _sweep_escalation(
        TaskQueue(sweep_queue), tmp_path / "sw", profile, "T-1",
        escalation="stale_base",
        note="the re-validation failed on the new base\nsecond line",
        run_id="20260101T000000Z-f11802",
        builtin_runs=orch.BUILTIN_LAYER_RUNS, result_class=RunResult)
    assert result_s.outcome == "needs_human", result_s
    attempt_s = TaskQueue(sweep_queue).get("T-1")["attempts"][-1]
    assert attempt_s["reason"] == (
        "stale_base: the re-validation failed on the new base"), \
        attempt_s["reason"]


def test_ac_2(tmp_path: Path, monkeypatch, capsys):
    """AC-2 — the owner sees the reason without opening a file."""
    from factory.dashboard import make_server
    from factory.status import render_status, render_task_status

    reason = ("[L2 R-1] the await dropped from the checkin-count fetch "
              "(app/jobs.py:41) (+1 more in the progress log)")
    task = {
        "id": "T-1", "title": "fixture task", "kind": "build",
        "priority": "P1", "status": "needs_human",
        "source": "BUILD-ORDER.md#fixture", "depends_on": [], "risk": [],
        "gates": {"spec_approval": True, "merge": "human", "deploy": "human"},
        "acceptance": [], "budget": {"size": "S", "max_attempts": 3,
                                     "max_turns": 20, "wall_clock_min": 45},
        "attempts": [
            attempt_fixture("fail"),
            attempt_fixture("escalated", escalation="budget_exhausted",
                            reason="budget_exhausted: wall-clock spent"),
        ],
    }
    # The `task` fixture's queue (unused by the CLI arms since R2-A2 —
    # the reason rides the result — but the render arms below read it
    # through their own fixtures).
    write_queue_pair(tmp_path / "q" / ".factory" / "tasks.json", [task])

    # (1) R2-A2: the run line ends with the reason of the attempt THIS
    # run recorded — carried on the result, never read off the queue.
    # The queue beside this run holds an OLDER failed attempt; its
    # reason must not print as this run's.
    old_reason = "implementer session aborted: wall_clock after 3.3 min"
    task_old = {**task, "attempts": [attempt_fixture("fail",
                                                     reason=old_reason)]}
    queue_old = write_queue_pair(
        tmp_path / "old" / ".factory" / "tasks.json", [task_old])
    result = RunResult("needs_human", "T-1", escalation="budget_exhausted",
                       reason="budget_exhausted: wall-clock spent")
    line = cli_run_line(monkeypatch, capsys, queue_old, result)
    assert line.rstrip().endswith("budget_exhausted: wall-clock spent"), line
    assert old_reason not in line

    # the outcomes that record no attempt print no reason at all — the
    # queue's old failure stays silent (the peak-window stops, a
    # concurrency wait).
    for bare in (RunResult("peak_window", "T-1"),
                 RunResult("concurrency_wait", "T-1", open_prs=["u"])):
        out_bare = cli_run_line(monkeypatch, capsys, queue_old, bare)
        assert old_reason not in out_bare, out_bare

    # (1b) the in-run peak stop, driven on a real run: a ready task
    # whose only attempt is an old failure, picked inside the window —
    # the result carries no reason and the line none either.
    from _support.f80 import IN_PEAK

    env_pk = Env76(tmp_path / "peak", tasks=[
        {**_task(), "attempts": [attempt_fixture("fail",
                                                 reason=old_reason)]}])
    result_pk = env_pk.run(Seats(), now=lambda: IN_PEAK,
                           config=FactoryConfig(ci_wait_min=0))
    assert result_pk.outcome == "peak_window", result_pk
    assert result_pk.reason is None, result_pk.reason
    from factory.cli import _run_extra

    assert old_reason not in _run_extra(result_pk)

    # (1c) a run that DID record an attempt carries its reason on the
    # result (stamped by the run's own builder).
    env_did = _quota_env(tmp_path / "did", budget={
        "size": "S", "max_attempts": 1, "max_turns": 20,
        "wall_clock_min": 30})
    result_did = env_did.run(
        Seats(reviews=(_verdict(_finding(severity="major")),)),
        config=FactoryConfig(ci_wait_min=0))
    assert result_did.outcome == "needs_human", result_did
    assert result_did.reason == env_did.task()["attempts"][-1]["reason"]

    # (2) the loop's per-task line too.
    from factory.orchestrator import LoopResult

    out = cli_loop_line(monkeypatch, capsys, queue_old,
                        LoopResult("queue_empty", [result], parked=[]))
    assert "budget_exhausted: wall-clock spent" in out
    assert old_reason not in out

    # (3) an opened PR never carries a reason line.
    out_pass = cli_run_line(
        monkeypatch, capsys, queue_old,
        RunResult("pr_opened", "T-1", pr="https://github.com/x/pull/1"))
    assert "wall-clock spent" not in out_pass

    # (3b) R2-B2: a detail that appears INSIDE the reason is still
    # appended beside it — never silently dropped.
    ci = RunResult("needs_human", "T-1", escalation="ci_failed")
    extra = _run_extra(ci, "needs owner: ci_failed after 2 rounds")
    assert "ci_failed" in extra and extra.endswith(
        "needs owner: ci_failed after 2 rounds"), extra

    # (4) a pre-F-118 attempt renders the marker where attempts render
    # (status/dashboard surfaces); the run line shows only what THIS
    # run recorded, so the marker never rides a run line (a run that
    # recorded an attempt always has a reason post-F-118).
    from factory.status import attempt_reason, newest_attempt_reason

    assert attempt_reason(attempt_fixture("fail")) == \
        "not recorded (before F-118)"
    assert attempt_reason(attempt_fixture("pass")) is None
    # R2-A3: the NEWEST attempt only — a task whose last attempt passed
    # shows no reason; one whose newest failed shows that failure's.
    assert newest_attempt_reason(
        {"attempts": [attempt_fixture("fail"), attempt_fixture("pass")]}) \
        is None
    assert newest_attempt_reason(
        {"attempts": [attempt_fixture("pass"),
                      attempt_fixture("fail", reason=reason)]}) == reason
    assert newest_attempt_reason({"attempts": []}) is None

    # (5) factory status <task>: each non-pass attempt's reason under
    # its row; a pass attempt renders none.
    page = render_task_status({"tasks": [task]}, "T-1", project="fixture")
    assert "budget_exhausted: wall-clock spent" in page
    mixed = {**task, "attempts": [attempt_fixture("pass"),
                                  attempt_fixture("fail", reason=reason)]}
    page_mixed = render_task_status({"tasks": [mixed]}, "T-1",
                                    project="fixture")
    assert reason in page_mixed
    assert page_mixed.count("reason:") == 1, page_mixed  # the pass row: none

    # (6) the project page shows the newest attempt's reason for a
    # parked task (its newest attempt is the escalation).
    project = render_status({"tasks": [task]}, project="fixture",
                            factory_root=tmp_path, config=FactoryConfig(),
                            profile=None)
    assert "budget_exhausted: wall-clock spent" in project

    # (7) the dashboard shows it on the parked card and the task page —
    # newest attempt only (R2-A3): [fail, pass] renders no reason row,
    # a newest failure renders its reason.
    import http.client
    import threading

    def _serve_and_get(queue_file: Path, root: Path, paths: list) -> dict:
        server = make_server(factory_root=root, queue=queue_file, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            out = {}
            for path in paths:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", server.server_address[1], timeout=10)
                conn.request("GET", path)
                out[path] = conn.getresponse().read().decode()
                conn.close()
            return out
        finally:
            server.shutdown()
            server.server_close()

    parked_queue = write_queue_pair(
        tmp_path / "parked" / ".factory" / "tasks.json",
        [task, {**_task(), "id": "T-2", "status": "in_review",
                "attempts": [attempt_fixture("fail", reason=old_reason),
                             attempt_fixture("pass")]}])
    pages = _serve_and_get(parked_queue, tmp_path / "parked",
                           ["/queue", "/tasks/T-1", "/tasks/T-2"])
    assert "budget_exhausted: wall-clock spent" in pages["/queue"]
    assert "budget_exhausted: wall-clock spent" in pages["/tasks/T-1"]
    assert old_reason not in pages["/tasks/T-2"]  # newest attempt passed
    failed_newest = write_queue_pair(
        tmp_path / "fn" / ".factory" / "tasks.json",
        [{**task, "attempts": [attempt_fixture("pass"),
                               attempt_fixture("fail", reason=old_reason)]}])
    pages2 = _serve_and_get(failed_newest, tmp_path / "fn", ["/tasks/T-1"])
    assert old_reason in pages2["/tasks/T-1"]  # the newest attempt failed


def test_ac_3(tmp_path: Path, monkeypatch):
    """AC-3 — no stored report is empty; every session-bearing attempt
    links one."""
    import factory.orchestrator as orch
    from factory.pipeline.prpublish import _escalation_pr_body
    from factory.pipeline.report import _store

    empty = {"L0": None, "L1": None, "L2": None}
    # (1) the refusal.
    with pytest.raises(Exception, match="stopped"):
        _store(tmp_path, "20260101T000000Z-f11800", 1, empty,
               builtin_runs=orch.BUILTIN_LAYER_RUNS)
    # (2) a stopped entry makes the empty report honest.
    stopped = {"seat": "implementer", "status": "aborted",
               "reason": "quota", "gates": "none ran"}
    path = _store(tmp_path, "20260101T000000Z-f11800", 2, empty,
                  builtin_runs=orch.BUILTIN_LAYER_RUNS,
                  stopped=stopped)
    stored = json.loads(path.read_text())
    assert stored["stopped"]["seat"] == "implementer"
    # (3) a report with gate content needs no stopped entry.
    layered = {"L0": {"verdict": "fail", "findings": []}, "L1": None,
               "L2": None}
    _store(tmp_path, "20260101T000000Z-f11800", 3, layered,
           builtin_runs=orch.BUILTIN_LAYER_RUNS)

    # (4) a quota abort mid-run links its report: the implementer-quota
    # arm (all-null layers, a stopped entry) …
    env = _quota_env(tmp_path / "implquota")
    seats = TelemetrySeats(
        impl_failed=("failed", "API error: 429 rate limit reached"))
    seats.reviews = []
    result = env.run(seats, config=FactoryConfig(ci_wait_min=0))
    assert result.outcome == "quota_exhausted", result
    attempt = env.task()["attempts"][-1]
    assert attempt.get("validator_report"), attempt
    stored = json.loads(Path(attempt["validator_report"]).read_text())
    assert stored["stopped"]["seat"] == "implementer"
    assert stored["stopped"]["status"] == "failed"

    # (4b) the audit's exact shape: an implementer aborted at minute
    # 3.3 — the report has `stopped`, and the attempt links it.
    env_w = _quota_env(tmp_path / "abort3")
    seats_w = TelemetrySeats(impl_failed=("aborted", "wall_clock"))
    seats_w.reviews = []
    result_w = env_w.run(seats_w, config=FactoryConfig(ci_wait_min=0))
    assert result_w.outcome == "needs_human", result_w
    attempt_w = env_w.task()["attempts"][0]
    assert attempt_w["outcome"] == "fail"
    assert attempt_w.get("validator_report"), attempt_w
    stored_w = json.loads(Path(attempt_w["validator_report"]).read_text())
    assert stored_w["stopped"]["seat"] == "implementer"
    assert stored_w["stopped"]["status"] == "aborted"

    # … and the reviewer-fanout quota arm (L0 content, no stopped lie).
    class ReviewQuotaSeats(TelemetrySeats):
        def __call__(self, seat, prompt, run_dir, profile, **kwargs):
            record = super().__call__(seat, prompt, Path(run_dir), profile,
                                      **kwargs)
            if seat == "reviewer":
                record.status = "failed"
                record.reason = "API error: 429 rate limit reached"
                record.result = None
            return record

    env2 = _quota_env(tmp_path / "reviewquota")
    result2 = env2.run(ReviewQuotaSeats(),
                       config=FactoryConfig(ci_wait_min=0))
    assert result2.outcome == "quota_exhausted", result2
    attempt2 = env2.task()["attempts"][-1]
    assert attempt2.get("validator_report"), attempt2
    stored2 = json.loads(Path(attempt2["validator_report"]).read_text())
    assert stored2["L0"] is not None and "stopped" not in stored2

    # (5) F-117's body: a stopped-only report is never linked as
    # content, and its line quotes stopped.
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    _store(reports_dir, "20260101T000000Z-f11800", 1, empty,
           stopped=stopped, builtin_runs=orch.BUILTIN_LAYER_RUNS)
    task = {"id": "T-1", "title": "t"}
    body = _escalation_pr_body(
        task, "budget_exhausted", "note", reports_dir=reports_dir,
        run_id="20260101T000000Z-f11800", pushed_tree=None,
        builtin_runs=orch.BUILTIN_LAYER_RUNS)
    assert "produced no report content" in body
    assert "implementer" in body and "quota" in body, body
    assert "## L0 summary" not in body  # no gate result rendered from it
    # the entry itself says no gate ran
    assert "none ran" in stored["stopped"]["gates"]


def test_ac_4(tmp_path: Path):
    """AC-4 — a cut-off session keeps its turns and an estimated
    cost."""

    # (1) the abort record carries what the stream observed: summed
    # per-message usage, the model, the vent-counted turns.
    from factory.provider import ZAI_BASE_URL

    async def drive(**kwargs):
        kwargs.setdefault("base_url", ZAI_BASE_URL)
        return await run_session(
            "reviewer", "prompt", tmp_path, max_turns=10, **kwargs)

    record = asyncio.run(drive(
        timeout_min=0.001,
        query_fn=aborting_query([
            message(usage={"input_tokens": 500, "output_tokens": 60,
                           "cache_read_input_tokens": 40,
                           "cache_creation_input_tokens": 0},
                    message_id="m1"),
            message(usage={"input_tokens": 400, "output_tokens": 60},
                    message_id="m2"),
        ], hang_sec=0.5)))
    assert record.status == "aborted" and record.reason == "wall_clock"
    assert record.num_turns == 2, record
    assert record.usage == {"input": 900, "cache_read": 40, "cache_write": 0,
                            "output": 120}, record.usage
    assert record.model == "glm-5.3"

    # (1b) R1-A1: one API reply arrives as SEVERAL stream events
    # repeating the same message_id with identical usage — the id
    # counts ONCE (a real GLM transcript: 579 assistant entries, 333
    # distinct ids, 246 identical repeats; per-event summation
    # overcounted ~1.7x). Per key the max across the id's events; a
    # message with no id counts once as itself; distinct ids sum.
    repeated = asyncio.run(drive(
        timeout_min=0.001,
        query_fn=aborting_query([
            message(usage={"input_tokens": 300, "output_tokens": 30},
                    message_id="same"),
            message(usage={"input_tokens": 300, "output_tokens": 30},
                    message_id="same"),
            message(usage={"input_tokens": 300, "output_tokens": 30},
                    message_id="same"),
            # a partial update for the same id: per key the max
            message(usage={"input_tokens": 400, "output_tokens": 30},
                    message_id="same"),
            # no id: its own bucket, counted once
            message(usage={"input_tokens": 50, "output_tokens": 5},
                    message_id=None),
        ], hang_sec=0.5)))
    assert repeated.usage == {"input": 450, "output": 35}, repeated.usage

    # (2) abort before any assistant message: unknown, never 0.
    bare = asyncio.run(drive(timeout_min=0, query_fn=aborting_query([])))
    assert bare.status == "aborted"
    assert bare.usage is None and bare.model is None

    # (3) a forged count renders unknown: a negative value poisons its
    # column instead of feeding the price.
    forged = asyncio.run(drive(
        timeout_min=0.001,
        query_fn=aborting_query([
            message(usage={"input_tokens": 500, "output_tokens": -3},
                    message_id="m1"),
        ], hang_sec=0.5)))
    assert forged.usage is None or forged.usage.get("output") is None

    # (4) the price table lookup.
    from factory.models import price_usage

    assert price_usage("zai", "glm-5.3", USAGE, PRICES) == PRICED_COST
    assert price_usage("zai", "unpriced-model", USAGE, PRICES) is None
    assert price_usage("zai", "glm-5.3", {"input": -1}, PRICES) is None
    assert price_usage("zai", "glm-5.3",
                       {"input": True, "output": 1}, PRICES) is None

    # (5) the attempt: an aborted session with observed usage is priced
    # and marked estimated; a completed session's reported cost is
    # never replaced; one unknown poisons the total.
    from factory.pipeline.accounting import _attempt_cost_estimated

    aborted = SessionRecord(
        seat="implementer", status="aborted", reason="wall_clock",
        num_turns=3, model="glm-5.3", usage=dict(USAGE),
        provider={"kind": "zai", "model": "glm-5.3"})
    primary = {"kind": "zai", "model": "glm-5.3"}
    assert _attempt_cost_estimated([aborted], primary, PRICES) == \
        (PRICED_COST, True)
    reported = SessionRecord(
        seat="implementer", status="completed", total_cost_usd=0.5,
        usage=dict(USAGE), provider={"kind": "zai", "model": "glm-5.3"})
    assert _attempt_cost_estimated([reported], primary, PRICES) == \
        (0.5, False)
    both = _attempt_cost_estimated([reported, aborted], primary, PRICES)
    assert both == (round(0.5 + PRICED_COST, 6), True)
    unknown = SessionRecord(seat="implementer", status="aborted",
                            reason="wall_clock", model="mystery",
                            usage=dict(USAGE),
                            provider={"kind": "zai", "model": "mystery"})
    assert _attempt_cost_estimated([unknown], primary, PRICES) == \
        (None, False)

    # (6) the run records it: cost_usd with cost_estimated on the
    # attempt, and the status page says est.
    env = _quota_env(tmp_path / "run")
    seats = TelemetrySeats(
        impl_failed=("aborted", "wall_clock"),
        seat_usage={"implementer": dict(USAGE)},
        seat_providers={"implementer": {"kind": "zai", "model": "glm-5.3"}})
    seats.reviews = []
    result = env.run(seats, config=FactoryConfig(
        ci_wait_min=0, peak_window=None, prices=PRICES))
    assert result.outcome == "needs_human", result
    attempt = env.task()["attempts"][-1]
    assert attempt["cost_usd"] == PRICED_COST, attempt
    assert attempt.get("cost_estimated") is True, attempt

    from factory.status import render_task_status

    page = render_task_status(
        {"tasks": [env.task()]}, "T-1", project="fixture")
    assert "est." in page, page


def test_ac_5(tmp_path: Path, monkeypatch):
    """AC-5 — a contract review that fails leaves a record."""
    from factory.contractreview import (
        ContractReviewError,
        approval_lines,
        load_stored_review,
        review_contract,
    )

    env = Env80(tmp_path / "cr", task=None)
    chash = contract_hash(env.task())

    def review(seat, **kwargs):
        kwargs.setdefault("now", lambda: OFF_PEAK)
        kwargs.setdefault("config", FactoryConfig(peak_window=None,
                                                  prices=PRICES))
        return review_contract(
            env.queue_path, "T-1", factory_root=env.root, session_runner=seat,
            **kwargs)

    # (1) a wall-clock abort leaves a failure record; the refusal names
    # its path and quotes turns, minutes and cost.
    tool_events = [
        {"type": "tool_call", "seat": "contract_reviewer", "tool": "Read",
         "args": "{\"file_path\": \"docs/spec.md\"}", "ok": True},
        {"type": "tool_call", "seat": "contract_reviewer", "tool": "Bash",
         "args": "{\"command\": \"grep -rn TODO docs/ seat-token-f118\"}",
         "ok": True},
    ]
    import factory.contractreview as cr

    monkeypatch.setattr(cr, "run_secrets",
                        lambda *a, **k: ("seat-token-f118",))
    seat = FailingReviewSeat(
        status="aborted", reason="wall_clock", turns=6,
        duration_ms=int(3.3 * 60_000), usage=dict(USAGE),
        provider={"kind": "zai", "model": "glm-5.3"},
        tool_events=tool_events)
    with pytest.raises(ContractReviewError) as excinfo:
        review(seat)
    message = str(excinfo.value)
    records = sorted(env.review_dir().glob("*.failed.json"))
    assert len(records) == 1, records
    assert str(records[0]) in message
    assert "6 turns" in message and "3.3 min" in message, message
    assert "$" in message, message  # the cost is quoted
    data = json.loads(records[0].read_text())
    assert data["task_id"] == "T-1" and data["contract_hash"] == chash
    assert data["status"] == "aborted"
    assert data["reason"].startswith("the session ended aborted")
    assert data["turns"] == 6
    assert data["cost_usd"] == PRICED_COST  # AC-4's estimate applies
    assert data.get("cost_estimated") is True
    assert [call["tool"] for call in data["tool_calls"]] == ["Read", "Bash"]
    dumped = json.dumps(data)
    assert "seat-token-f118" not in dumped
    assert "grep -rn TODO docs/" in dumped

    # The failure record is never a review, and no review was stored.
    assert load_stored_review(env.root, "fixture",
                              env.task()).state == "none"
    assert list(env.review_dir().glob("*.json")) == records

    # (2) a parse failure after the repair turn leaves one too.
    env2 = Env80(tmp_path / "parse", task=None)
    seat2 = FailingReviewSeat(status="completed", result="{not json",
                              session_id="s-1", turns=9, duration_ms=600_000)
    with pytest.raises(ContractReviewError, match="valid"):
        review_contract(
            env2.queue_path, "T-1", factory_root=env2.root,
            session_runner=seat2, now=lambda: OFF_PEAK,
            config=FactoryConfig(peak_window=None, prices=PRICES))
    failed2 = sorted(env2.review_dir().glob("*.failed.json"))
    assert len(failed2) == 1, failed2
    data2 = json.loads(failed2[0].read_text())
    assert data2["status"] == "parse_failure"
    assert len(seat2.calls) == 2  # the session and its repair turn

    # (3) a success leaves none.
    from _support.f80 import ReviewSeat

    # (2b) a FAILED session (not an abort) leaves one too — the same
    # path, the record's own status on it.
    env2b = Env80(tmp_path / "failed", task=None)
    seat2b = FailingReviewSeat(status="failed",
                               reason="API error 500 after 4 turns",
                               turns=4, duration_ms=240_000)
    with pytest.raises(ContractReviewError):
        review_contract(
            env2b.queue_path, "T-1", factory_root=env2b.root,
            session_runner=seat2b, now=lambda: OFF_PEAK,
            config=FactoryConfig(peak_window=None, prices=PRICES))
    failed2b = sorted(env2b.review_dir().glob("*.failed.json"))
    assert len(failed2b) == 1, failed2b
    assert json.loads(failed2b[0].read_text())["status"] == "failed"

    env3 = Env80(tmp_path / "ok", task=None)
    review3 = review_contract(
        env3.queue_path, "T-1", factory_root=env3.root,
        session_runner=ReviewSeat(), now=lambda: OFF_PEAK,
        config=FactoryConfig(peak_window=None))
    assert review3.path.exists()
    assert not list(env3.review_dir().glob("*.failed.json"))

    # (4) factory approve shows the newest failure record when no
    # review exists for the current hash — and never one for an old
    # hash.
    lines = approval_lines(env.root, "fixture", env.task())
    joined = "\n".join(lines)
    assert "wall_clock" in joined and "6 turns" in joined, joined
    assert str(records[0]) in joined
    # a current review outranks the failure record
    lines3 = approval_lines(env3.root, "fixture", env3.task())
    assert any("contract review (F-80) of this contract" in line
               for line in lines3), lines3
    # an old-hash failure record is not shown for a new contract
    env4 = Env80(tmp_path / "newhash", task=None)
    env4.edit_task(lambda task: task["acceptance"][0].__setitem__(
        "text", "a different criterion entirely"))
    lines4 = approval_lines(env.root, "fixture", env4.task())
    assert "wall_clock" not in "\n".join(lines4)
