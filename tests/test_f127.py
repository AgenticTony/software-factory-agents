"""Acceptance tests for F-127 — a diff-triggered reliability checklist.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f127.py::test_ac_N``
means a test function with exactly that name.

What is real and what is scripted: the fixture projects (git repos, a bare
remote, a profile, a queue, a factory root), the clone manager, L0/L1 through
the pinned srt sandbox, the review prompts, the verdict parser, the reports
the factory stores, the approval ledger, ``factory approve --profile``,
``factory doctor`` and the run's own preflight are real; every model seat and
the CI/gh seams are scripted (``_support.f124.ReviewSeats``). No network, no
paid session.

The sites are proven by BEHAVIOUR — one matched item through the round, the
final review, the accept round and the eval, each reading the prompt the seat
received and the report the factory stored — not only by the source pin in
``test_ac_2``. Every report fixture has the shape of a real stored report
(L0, L1, L2, judged_tree; file name ``<run_id>-a<N>.json``).
"""
from __future__ import annotations

import ast
import asyncio
import copy
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from _support.f72 import IMPL_GOOD, GhSeams, _task
from _support.f75 import CI
from _support.f78 import GREEN, seams
from _support.f124 import ReviewSeats, repo_with
from _support.f127 import (
    CHECK_ITEM,
    DEAD_ITEM,
    PYPROJECT_WITH_DEP,
    ROUND_ONE_FINDING,
    TWO_ATTEMPTS,
    UNANSWERED,
    answered,
    attempt_l2,
    checklist_world,
    commit_files,
    init_git_repo,
    minimal_profile,
    report_payload,
    stored_reports,
    write_profile,
    write_report,
)
from _support.f127 import (
    answers as record_answers,
)

from factory import approvals, cli, doctor, l2, prompts
from factory.approve import ApprovalError, recover_task
from factory.checklist import (
    DEFAULT_STALE_DAYS,
    build_checklist_records,
    changes_from_diff,
    check_sources,
    checklist_semantic_violations,
    matched_items,
    unreadable_reports,
)
from factory.config import FactoryConfig
from factory.contract import ContractError
from factory.gitcmd import GIT_HARDENING
from factory.pipeline import reviewrun, seatprompts
from factory.profile import load_profile
from factory.state import TaskQueue

REPO = Path(__file__).resolve().parents[1]
HEADING = "## Reliability checklist"
TASK = {"id": "T-1", "title": "t", "acceptance": [], "out_of_scope": [], "risk": []}


def _run(env, seats):
    """One task through the fixture's real ``run_once``: CI green, ONE
    reviewer seat (so a seat's re-run is simply its second call)."""
    return env.run_once(seats, ci_state=CI(default=GREEN),
                        config=FactoryConfig(reviewers=1))


def _listed(seats) -> tuple[int, int]:
    """``(reviewer calls, prompts carrying the checklist heading)``."""
    prompts = seats.prompts("reviewer")
    return len(prompts), sum(HEADING in prompt for prompt in prompts)


# ================================================================ AC-1 ====

def test_ac_1(tmp_path, monkeypatch, capsys):
    """AC-1: ``load_profile`` checks shape, globs, regexes and source shapes
    with no git call; ``check_sources`` refuses a dead trigger, a source git
    cannot resolve and a shallow checkout, naming the item; and the three
    callers refuse through their real entry points — ``factory approve
    --profile`` before recording, ``factory doctor`` as a named finding, and
    run start before any session."""
    repo = tmp_path / "repo"
    init_git_repo(repo)
    sha1 = commit_files(repo, {"src/app.py": "def run():\n    old_call()\n    return 1\n",
                               "docs/readme.md": "# Hello\n"},
                        "chore: initial commit (#1)")
    sha2 = commit_files(repo, {"src/app.py": "def run():\n    new_call()\n    return 2\n"},
                        "feat: switch to new_call (#2)")

    def item(item_id, trigger, sources, check="one sentence"):
        return minimal_profile(repo, checklist=[
            {"id": item_id, "trigger": trigger, "check": check, "sources": sources}])

    live = item("check-new-call", {"paths": ["src/*.py"], "added": ["new_call"]}, [2])
    live["checklist"].append({"id": "check-by-sha", "trigger": {"added": ["new_call"]},
                              "check": "one sentence", "sources": [sha2[:12]]})

    # --- load: shape, globs, regexes, source shapes — and no git call
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "project.yaml").write_text(yaml.safe_dump(live, sort_keys=False))
    assert len(load_profile(outside / "project.yaml")["checklist"]) == 2
    assert check_sources(live, repo) == []
    # the commit cache follows the branch: a PR merged after an earlier
    # check, in this same process, is found
    commit_files(repo, {"src/app.py": "def run():\n    return 3\n"}, "feat: third (#3)")
    assert check_sources(item("check-third", {"paths": ["src/*.py"]}, [3]), repo) == []
    from factory import status
    from factory.checklist import _commits

    assert _commits(repo) == status.git_commits(repo)      # the hardened twin agrees
    for bad, named in (
        (item("bad-glob-item", {"paths": ["../escape/*.py"]}, [2]), "bad-glob-item"),
        (item("bad-regex-item", {"added": ["[unclosed"]}, [2]), "bad-regex-item"),
        (item("bad-source-item", {"paths": ["src/*.py"]}, ["a-run-id"]), "bad-source-item"),
    ):
        with pytest.raises(ContractError, match=named):
            load_profile(write_profile(repo, bad))
    duplicated = item("dup", {"paths": ["src/*.py"]}, [2])
    duplicated["checklist"].append(dict(duplicated["checklist"][0]))
    assert any("duplicated" in e for e in checklist_semantic_violations(duplicated, "p"))

    # --- the source check, against the project's own history
    dead = item("dead-paths-item", {"paths": ["other/*.py"]}, [2], "never matches PR 2")
    assert any("dead-paths-item" in e for e in check_sources(dead, repo))
    removed_only = item("removed-only-item", {"added": ["old_call"]}, [2])
    assert any("removed-only-item" in e for e in check_sources(removed_only, repo))
    missing = item("missing-pr-item", {"paths": ["src/*.py"]}, [99999])
    assert any("missing-pr-item" in e and "99999" in e for e in check_sources(missing, repo))
    bogus_sha = item("bogus-sha-item", {"paths": ["src/*.py"]}, ["0" * 12])
    assert any("bogus-sha-item" in e for e in check_sources(bogus_sha, repo))
    no_repo = check_sources(live, None)
    assert len(no_repo) == 1 and "not inside a git checkout" in no_repo[0]

    thin = tmp_path / "thin-clone"      # deliberately not named "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(thin)],
                   check=True)
    shallow_item = item("shallow-pr1", {"paths": ["docs/*.md"]}, [1])
    reasons = check_sources(shallow_item, thin)
    assert any("the checkout is shallow" in e and "shallow-pr1" in e for e in reasons), reasons
    shallow_sha = item("shallow-sha", {"paths": ["docs/*.md"]}, [sha1[:12]])
    reasons = check_sources(shallow_sha, thin)
    assert any("the checkout is shallow" in e and "shallow-sha" in e for e in reasons), reasons
    # a full checkout says "not found", never "shallow"
    assert all("shallow" not in e for e in check_sources(missing, repo))

    # --- caller 1: `factory approve --profile`, before anything is recorded
    root = tmp_path / "factory-root"
    approver = "--approved-by", "owner"

    def approve_cli(path):
        return cli.main(["approve", "--profile", str(path),
                         "--factory-root", str(root), *approver])

    def ledger_kinds():
        path = root / "approvals" / "demo-proj.jsonl"
        if not path.exists():
            return []
        return [json.loads(line).get("kind")
                for line in path.read_text().splitlines() if line.strip()]

    monkeypatch.setattr("builtins.input",
                        lambda *_a, **_k: pytest.fail("the prompt ran before the check"))
    dead_path = write_profile(repo, dead)
    assert approve_cli(dead_path) == 1
    err = capsys.readouterr().err
    assert "dead-paths-item" in err and "dead trigger" in err
    assert "profile" not in ledger_kinds(), "a refused profile was recorded"

    # a profile outside every checkout cannot be checked, so is not approved
    assert approve_cli(outside / "project.yaml") == 1
    assert "not inside a git checkout" in capsys.readouterr().err
    assert "profile" not in ledger_kinds()

    monkeypatch.setattr("builtins.input", lambda *_a, **_k: "y")
    assert approve_cli(write_profile(repo, live)) == 0
    assert "profile approved" in capsys.readouterr().out
    assert "profile" in ledger_kinds()

    # --- caller 2: `factory doctor`, a named fatal finding with its fix
    dead_path = write_profile(repo, dead)
    report = doctor.project_report(dead_path, repo / ".factory" / "tasks.json",
                                   factory_root=root, queue_required=False,
                                   approval_check=False)
    [finding] = [f for f in report.findings if f.check == "profile-checklist"]
    assert finding.fatal and finding.wo == "F-127" and finding.fix == doctor.CHECKLIST_FIX
    assert "dead-paths-item" in finding.message
    clean = doctor.project_report(write_profile(repo, live), repo / ".factory" / "tasks.json",
                                  factory_root=root, queue_required=False,
                                  approval_check=False)
    assert not [f for f in clean.findings if f.check == "profile-checklist"]


def test_run_start_refuses_a_dead_trigger_before_any_session(tmp_path, monkeypatch):
    """The third caller: every run's preflight. A dead trigger that reached
    `ready` without the approval's check (here: approved straight into the
    ledger) refuses the run with doctor's report — the item named — before
    any session spends; the task is back to `ready` with no attempt."""
    env = checklist_world(tmp_path, item=DEAD_ITEM)
    seams(monkeypatch, env)
    seats = ReviewSeats([], lambda round_no, shape: answered())
    with pytest.raises(ContractError) as caught:
        _run(env, seats)
    text = str(caught.value)
    assert "does not meet the current contract rules" in text
    assert "[profile-checklist]" in text and "dead-item" in text, text
    task = TaskQueue(env.queue_path).get("T-1")
    assert task["status"] == "ready" and not task.get("attempts")
    assert seats.count("implementer") == 0 and seats.count("reviewer") == 0
    assert stored_reports(env) == []


# ================================================================ AC-2 ====

def _review_files():
    return l2.ReviewFiles(changed=frozenset({"src/a.py"}), renamed={},
                          tracked=frozenset({"src/a.py", "src/other.py"}),
                          line_count=lambda path, at: 10)


def _unit_half(tmp_path):
    from factory.checklist import trigger_matches

    profile = {"checklist": [
        {"id": "top-level-py", "trigger": {"paths": ["src/*.py"]},
         "check": "c", "sources": [1]},
        {"id": "added-danger", "trigger": {"added": ["danger_call"]},
         "check": "c", "sources": [1]},
    ]}
    # the scope matcher, not fnmatch: src/*.py does not reach src/sub/x.py;
    # `added` sees added lines only — never context, never removed lines
    deep = ("diff --git a/src/sub/x.py b/src/sub/x.py\n@@ -1,3 +1,3 @@\n"
            " danger_call()\n-danger_call()\n+safe_call()\n")
    assert matched_items(profile, changes_from_diff(deep)) == []

    hit = ("diff --git a/src/a.py b/src/a.py\n@@ -1,2 +1,3 @@\n"
           " def f():\n+    danger_call()\n     return 1\n")
    matched = matched_items(profile, changes_from_diff(hit))
    assert [m["id"] for m in matched] == ["top-level-py", "added-danger"]

    # a removed `-- comment` (--- …) or an added `++` line (+++ …) inside a
    # hunk is content, not a file header (review round 2, A1)
    sql = ("diff --git a/src/q.sql b/src/q.sql\n@@ -1,2 +1,3 @@\n"
           "--- old sql comment\n+++ counter\n+danger_call()\n")
    view = changes_from_diff(sql)
    assert view.changed_files == ("src/q.sql",)
    assert "++ counter" in view.added_lines
    assert [m["id"] for m in matched_items(profile, view)] == ["added-danger"]

    # with both `paths` and `added`, the regex runs inside the matched
    # files only (review round 2, N3)
    scoped = {"checklist": [{"id": "scoped-added",
                             "trigger": {"paths": ["src/*.py"], "added": ["danger_call"]},
                             "check": "c", "sources": [1]}]}
    cross = ("diff --git a/src/clean.py b/src/clean.py\n@@ -1 +1 @@\n+safe = 1\n"
             "diff --git a/docs/note.md b/docs/note.md\n@@ -1 +1 @@\n+danger_call()\n")
    assert matched_items(scoped, changes_from_diff(cross)) == []
    assert trigger_matches({"added": ["danger_call"]}, changes_from_diff(cross))

    # the prompt lists matched items by id under their own heading
    task = {"id": "T-1", "title": "Test", "acceptance": []}
    with_items = seatprompts.review_prompt(task, hit, {}, {}, checklist=matched)
    assert HEADING in with_items
    assert "`top-level-py`" in with_items and "`added-danger`" in with_items
    assert HEADING not in seatprompts.review_prompt(task, hit, {}, {}, checklist=[])

    files = _review_files()
    answer = {"top-level-py": "held", "added-danger": "n/a"}

    def verdict(payload):
        return json.dumps(payload)

    ok = verdict({"verdict": "pass", "findings": [], "checklist": answer})
    report = l2.parse_verdict(ok, files=files, checklist=matched)
    assert report.parse_error is None and report.checklist == answer

    def finding(**extra):
        return {"id": "R-1", "axis": "spec", "severity": "major", "file": "src/a.py",
                "line": 2, "text": "the call is unsafe", **extra}

    backed = verdict({"verdict": "fail", "findings": [finding(checklist="added-danger")],
                      "checklist": {"top-level-py": "held", "added-danger": "broken"}})
    assert l2.parse_verdict(backed, files=files, checklist=matched).parse_error is None
    # one finding may back two items when it names both
    both = ["top-level-py", "added-danger"]
    two = verdict({"verdict": "fail", "findings": [finding(checklist=both)],
                   "checklist": {"top-level-py": "broken", "added-danger": "broken"}})
    assert l2.parse_verdict(two, files=files, checklist=matched).parse_error is None

    invalid = {
        # broken without a finding
        "no-finding": verdict({"verdict": "fail", "findings": [],
                               "checklist": {"top-level-py": "held", "added-danger": "broken"}}),
        # broken backed by a finding on an unchanged file, or without a line
        "unchanged-file": verdict({"verdict": "fail", "findings": [
            finding(file="src/other.py", checklist="added-danger")],
            "checklist": {"top-level-py": "held", "added-danger": "broken"}}),
        "no-line": verdict({"verdict": "fail", "findings": [
            {"id": "R-1", "axis": "spec", "severity": "major", "file": "src/a.py",
             "text": "t", "checklist": "added-danger"}],
            "checklist": {"top-level-py": "held", "added-danger": "broken"}}),
        # broken backed by a finding naming a different item
        "other-item": verdict({"verdict": "fail", "findings": [
            finding(checklist="top-level-py")],
            "checklist": {"top-level-py": "held", "added-danger": "broken"}}),
        # a missing answer, an extra answer, a value outside the three
        "missing": verdict({"verdict": "pass", "findings": [],
                            "checklist": {"top-level-py": "held"}}),
        "extra": verdict({"verdict": "pass", "findings": [],
                          "checklist": {**answer, "unknown-id": "n/a"}}),
        "not-an-answer": verdict({"verdict": "pass", "findings": [],
                                  "checklist": {**answer, "added-danger": "fine"}}),
        "not-an-object": verdict({"verdict": "pass", "findings": [], "checklist": "held"}),
        # a finding naming an id that was not matched (review round 1, B3)
        "unmatched-id": verdict({"verdict": "fail", "findings": [
            finding(checklist="invented-item-id")], "checklist": answer}),
    }
    for name, text in invalid.items():
        report = l2.parse_verdict(text, files=files, checklist=matched)
        assert report.parse_error is not None, f"accepted {name}"
        assert report.verdict == "fail"

    # (review round 1, B2) matched items with no ReviewFiles is invalid
    assert l2.parse_verdict(ok, files=None, checklist=matched).parse_error is not None

    # the invalid-verdict rule: re-run once, then fail closed
    calls = []

    def rerun(seat_no, session, error):
        calls.append(seat_no)
        return SimpleNamespace(status="completed", result=invalid["missing"])

    done = SimpleNamespace(status="completed", result=invalid["missing"])
    reports, retries = l2.parse_reviews_with_retry([done], rerun, files=files,
                                                   checklist=matched)
    assert retries == 1 and calls == [1]
    assert reports[0].parse_error is not None and "top-level-py" not in reports[0].parse_error
    assert "added-danger" in reports[0].parse_error
    fixed = SimpleNamespace(status="completed", result=ok)
    reports, retries = l2.parse_reviews_with_retry(
        [done], lambda *_a: fixed, files=files, checklist=matched)
    assert retries == 1 and reports[0].parse_error is None

    # no matched items: the field is optional and unchecked — every
    # pre-F-127 verdict stays valid
    for old in (verdict({"verdict": "pass", "findings": []}),
                verdict({"verdict": "pass", "findings": [],
                         "reviewed_files": "anything"})):
        assert l2.parse_verdict(old, files=files, checklist=[]).parse_error is None

    # (review round 4) a record for an item nobody answered carries null
    assert build_checklist_records([{"id": "x"}], {})[0]["answer"] is None
    assert build_checklist_records([{"id": "x"}], {"x": "held"})[0]["answer"] == "held"


def test_ac_2(tmp_path):
    """AC-2: one matcher; every review site passes the matched items to the
    prompt and to the parse; the verdict answers exactly those ids; `broken`
    needs a finding; a missing or extra answer is invalid, re-run once, then
    fail-closed; with no matched items nothing new is required."""
    _unit_half(tmp_path)

    # the prompt states its rule in prose and invites no placeholder: an
    # example value a seat could echo back is an invalid verdict when an
    # item matched (review round 4)
    system_prompt = prompts.load_prompt(prompts.REVIEWER_FILE)
    assert "Reliability checklist" in system_prompt
    for placeholder in ('"checklist": "optional', '"item-id"', "held, broken or n/a"):
        assert placeholder not in system_prompt, placeholder
    files, matched = _review_files(), matched_items(
        {"checklist": [{"id": "impl-answer", "trigger": {"paths": ["src/a.py"]},
                        "check": "c", "sources": [1]}]},
        changes_from_diff("diff --git a/src/a.py b/src/a.py\n@@ -1 +1 @@\n+x\n"))
    echoed = json.dumps({"verdict": "pass", "findings": [{
        "id": "R-1", "axis": "spec", "severity": "note", "file": "src/a.py", "line": 1,
        "text": "a note", "checklist": "optional: checklist item id this finding backs "
                                       "when answered broken"}],
        "checklist": {"impl-answer": "held"}})
    report = l2.parse_verdict(echoed, files=files, checklist=matched)
    assert report.parse_error is not None and "unmatched checklist item" in report.parse_error
    echoed = json.dumps({"verdict": "pass", "findings": [],
                         "checklist": {"item-id": "held, broken or n/a"}})
    report = l2.parse_verdict(echoed, files=files, checklist=matched)
    assert report.parse_error is not None and "impl-answer" in report.parse_error

    # a source pin: every site that builds a review prompt or parses a seat's
    # verdict passes the matched items (a site that forgets is a review that
    # asks nothing and checks nothing)
    def callee(node):
        func = node.func
        return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")

    sites = {"review_prompt": 0, "parse_reviews_with_retry": 0, "parse_verdict": 0}
    prompts_per_module: dict = {}
    # F-55: _missed_the_cut moved to factory/pipeline/diffwindow.py with its one
    # parse; the orchestrator keeps the other two. S2c-3: the round's and the final
    # review's sites moved to factory/pipeline/reviewrun.py; the pin follows them.
    # S2d, slice B: the accept round's to factory/pipeline/acceptrecovery.py.
    for relative, expected in (("factory/orchestrator.py", 2),
                               ("factory/pipeline/diffwindow.py", 1),
                               ("factory/pipeline/reviewrun.py", 2),
                               ("factory/pipeline/acceptrecovery.py", 1),
                               ("factory/eval.py", 1)):
        tree = ast.parse((REPO / relative).read_text(encoding="utf-8"))
        # the one parse that accepts nothing: F-124's probe of a seat's
        # ``.uncovered`` (did it read the files the cut hid?)
        probed = {id(node.value) for node in ast.walk(tree)
                  if isinstance(node, ast.Attribute) and node.attr == "uncovered"
                  and isinstance(node.value, ast.Call)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = callee(node)
            if name not in sites or id(node) in probed:
                continue
            keywords = {kw.arg: kw.value for kw in node.keywords}
            assert "files" in keywords, f"{relative}:{node.lineno}: {name} without files="
            if name == "parse_verdict":
                # the repair turns: behind parse_reviews_with_retry's own
                # strict parse, so behaviour cannot isolate them — pinned
                assert "checklist" in keywords, (
                    f"{relative}:{node.lineno}: parse_verdict without checklist=")
            if name == "parse_reviews_with_retry":
                # F-55 S2c-3 (a thin oracle, found 2026-12-16): the parse judged a
                # seat's verdict without the matched items and nothing failed — the
                # ids it was to answer were asked by nobody. The files alone were
                # pinned. The keyword, and not a literal [].
                assert "checklist" in keywords, (
                    f"{relative}:{node.lineno}: parse_reviews_with_retry without checklist=")
                assert not (isinstance(keywords["checklist"], ast.List)
                           and not keywords["checklist"].elts), (
                    f"{relative}:{node.lineno}: parse_reviews_with_retry passed []")
            if name == "review_prompt":
                assert "checklist" in keywords, f"{relative}:{node.lineno}: no checklist="
                value = keywords["checklist"]
                assert not (isinstance(value, ast.List) and not value.elts), (
                    f"{relative}:{node.lineno}: review_prompt passed []")
                sites[name] += 1
                prompts_per_module[relative] = prompts_per_module.get(relative, 0) + 1
    assert sites["review_prompt"] == 4, sites      # round, final, accept, eval
    assert prompts_per_module.get("factory/pipeline/reviewrun.py") == 2, prompts_per_module
    assert prompts_per_module.get("factory/pipeline/acceptrecovery.py") == 1, prompts_per_module
    # …and the probe itself stays the one parse that accepts nothing: F-124's
    # check of a seat's ``.uncovered`` passes the files and no checklist.
    probe_tree = ast.parse((REPO / "factory/pipeline/diffwindow.py").read_text(encoding="utf-8"))
    probes = [node.value for node in ast.walk(probe_tree)
             if isinstance(node, ast.Attribute) and node.attr == "uncovered"
             and isinstance(node.value, ast.Call)]
    assert len(probes) == 1, probes
    assert {kw.arg for kw in probes[0].keywords} == {"files"}

    # --- the eval site, through its real function
    from factory.eval import run_l2_review

    repo, base, head = repo_with(
        tmp_path / "parity", "fixture",
        base_files={"impl.py": "def answer():\n    return 0\n"},
        head_files={"impl.py": IMPL_GOOD})
    profile = {"name": "parity", "paths": {"protected": []}, "checklist": [CHECK_ITEM]}

    seats = ReviewSeats([], lambda round_no, shape: answered())
    report, retries = run_l2_review(repo, profile, base, head, TASK,
                                    session_runner=seats, reviewers=1,
                                    factory_root=tmp_path / "root")
    assert retries == 0 and report is not None
    assert report.parse_error is None and report.checklist == {"impl-answer": "held"}
    assert _listed(seats) == (1, 1)

    seats = ReviewSeats([], lambda round_no, shape: UNANSWERED)
    report, retries = run_l2_review(repo, profile, base, head, TASK,
                                    session_runner=seats, reviewers=1,
                                    factory_root=tmp_path / "root")
    assert retries == 1, "an unanswered item was not re-run"
    assert report is not None and "impl-answer" in (report.parse_error or "")
    assert _listed(seats) == (2, 2)


def test_the_round_site_answers_the_checklist(tmp_path, monkeypatch):
    """The round review through the real run: the seat's prompt lists the
    matched item; a verdict that does not answer it is re-run once and then
    fails closed, the item named; a verdict that answers it passes — and the
    report the factory stores carries the real answer for each."""
    # unanswered: fail closed, and the record says so (null, not "n/a")
    env = checklist_world(tmp_path / "unanswered")
    seams(monkeypatch, env)
    seats = ReviewSeats([], lambda round_no, shape: UNANSWERED)
    result = _run(env, seats)
    assert result.outcome == "needs_human", result
    assert _listed(seats) == (2, 2)
    report = attempt_l2(env)
    assert "impl-answer" in (report["parse_error"] or "")
    assert record_answers(report) == [("impl-answer", None)]

    # a repair turn that still does not answer is no way round the rule:
    # it is not the seat's retry, the seat earns its one fresh re-run, and
    # only that re-run's answer counts
    env = checklist_world(tmp_path / "repair")
    seams(monkeypatch, env)
    seats = ReviewSeats(
        [], lambda round_no, shape: answered() if shape == "rerun" else UNANSWERED,
        resumable=True, repair=lambda round_no, call: UNANSWERED)
    assert _run(env, seats).outcome == "pr_opened"
    assert len(seats.repair_calls) == 1 and seats.count("reviewer") == 2
    assert record_answers(attempt_l2(env)) == [("impl-answer", "held")]

    # answered: the round passes and the stored record carries the answer.
    # With a checklist in the profile the preflight starts git of its own
    # (the checkout, the branch's history, a source's diff): every git
    # process the run starts still carries GIT_HARDENING (F-10 AC-13).
    env = checklist_world(tmp_path / "answered")
    seams(monkeypatch, env)
    seats = ReviewSeats([], lambda round_no, shape: answered())
    spawned: list = []
    real_popen = subprocess.Popen

    class Record(real_popen):
        def __init__(self, *args, **kwargs):
            spawned.append(args[0] if args else kwargs.get("args"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Record)
    assert _run(env, seats).outcome == "pr_opened"
    monkeypatch.undo()
    gits = [argv for argv in spawned if isinstance(argv, (list, tuple))
            and Path(str(argv[0])).name == "git"]
    assert gits, "the run started no git process"
    assert [argv for argv in gits if list(argv[1:5]) != list(GIT_HARDENING)] == []
    assert _listed(seats)[1] == seats.count("reviewer") >= 1
    report = attempt_l2(env)
    assert report["verdict"] == "pass" and report["checklist"] == {"impl-answer": "held"}
    assert record_answers(report) == [("impl-answer", "held")]
    [(path, doc)] = [(p, d) for p, d in stored_reports(env)]
    assert sorted(doc) == ["L0", "L1", "L2", "judged_tree"]


def test_the_final_site_answers_the_checklist(tmp_path, monkeypatch):
    """After a fix round the final full review runs with the same rule: its
    prompt lists the item; a final verdict that does not answer it is re-run
    once and fails the review, the item named, while the rounds that answered
    keep their own records."""
    env = checklist_world(tmp_path, budget=TWO_ATTEMPTS)
    seams(monkeypatch, env)
    shapes = []

    def answer(round_no, shape):
        shapes.append(shape)
        if shape == "final":
            return UNANSWERED
        return answered("fail", ROUND_ONE_FINDING) if round_no == 1 else answered()

    seats = ReviewSeats([{"impl.py": "def answer():\n    return 42  # first\n"}, {}],
                        answer)
    result = _run(env, seats)
    assert result.outcome != "pr_opened", result
    assert "final" in shapes, shapes
    assert _listed(seats)[1] == seats.count("reviewer")
    assert record_answers(attempt_l2(env, 1)) == [("impl-answer", "held")]
    final = attempt_l2(env, 2)
    assert "impl-answer" in (final["parse_error"] or "")
    assert record_answers(final) == [("impl-answer", None)]


def test_the_accept_site_answers_the_checklist(tmp_path, monkeypatch):
    """The owner's accept round re-reviews the PR's head with the same rule:
    a seat that does not answer the matched item makes the accept round fail
    closed — the item named, the task still needs_human, its report stored
    with a null answer; one that answers is accepted."""
    env = checklist_world(
        tmp_path, scope=("impl.py", "tests/test_feature.py", "pyproject.toml"))
    seams(monkeypatch, env)
    park = ReviewSeats([{"pyproject.toml": PYPROJECT_WITH_DEP}],
                       lambda round_no, shape: answered())
    parked = _run(env, park)
    assert parked.outcome == "needs_human" and parked.escalation == "new_dependency"
    assert park.count("reviewer") == 0          # the park never reached a review
    gh = GhSeams([env.remote_branch_sha(env.task()["links"]["branch"])])

    def accept(seats):
        return recover_task(
            TaskQueue(env.queue_path), "T-1", accept=True,
            evidence="read the change by hand", factory_root=env.root,
            pr_head=gh.pr_head, pr_ready=gh.pr_ready, session_runner=seats,
            confirm=lambda question: True, echo=lambda text: None)

    seats = ReviewSeats([{}], lambda round_no, shape: UNANSWERED)
    with pytest.raises(ApprovalError) as caught:
        accept(seats)
    assert "impl-answer" in str(caught.value)
    assert _listed(seats)[1] == seats.count("reviewer") == 4   # 2 seats, each re-run once
    assert TaskQueue(env.queue_path).get("T-1")["status"] == "needs_human"
    [failed] = [doc for path, doc in stored_reports(env) if path.name.endswith("-a0.json")]
    assert "impl-answer" in (failed["L2"]["parse_error"] or "")
    assert record_answers(failed["L2"]) == [("impl-answer", None)]

    # a repair turn that still does not answer is not the seat's retry:
    # the seat earns its one fresh re-run, and only that answer counts.
    # (The harness tells a re-run from a second seat by its prompt alone,
    # so the second seat's first call reads as a re-run and answers.)
    seats = ReviewSeats(
        [{}], lambda round_no, shape: answered() if shape == "rerun" else UNANSWERED,
        resumable=True, repair=lambda round_no, call: UNANSWERED)
    assert accept(seats) == "in_review"
    assert 1 <= len(seats.repair_calls) < seats.count("reviewer")
    assert _listed(seats)[1] == seats.count("reviewer")
    assert TaskQueue(env.queue_path).get("T-1")["status"] == "in_review"


# ================================================================ AC-3 ====

def test_drafts_are_never_a_read_path():
    """A source pin: inside ``factory/checklist.py`` only the proposer may
    touch a drafts directory, and no other module joins ``checklist`` to
    ``drafts``. A draft becomes an item only through the owner's profile."""
    tree = ast.parse((REPO / "factory" / "checklist.py").read_text(encoding="utf-8"))
    offenders = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef) or function.name == "propose_drafts":
            continue
        body = function.body[1:] if (
            function.body and isinstance(function.body[0], ast.Expr)
            and isinstance(function.body[0].value, ast.Constant)
            and isinstance(function.body[0].value.value, str)) else function.body
        for node in ast.walk(ast.Module(body=body, type_ignores=[])):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and "drafts" in node.value):
                offenders.append((function.name, node.lineno))
    assert not offenders, offenders
    # …and no module on the review path joins the two. (``cli.py`` is left
    # out on purpose: it names the drafts directory in the propose help.)
    import re

    # F-55: the orchestrator's moved code reads under factory/pipeline too.
    paths = [REPO / "factory" / name
             for name in ("orchestrator.py", "eval.py", "l2.py", "prompts.py")]
    paths += sorted((REPO / "factory/pipeline").glob("*.py"))
    joined = [f"{path.relative_to(REPO / 'factory').as_posix()}:{m.start()}"
              for path in paths
              for m in re.finditer(r"checklist.{0,60}drafts|drafts.{0,60}checklist",
                                   path.read_text(encoding="utf-8"), re.S)]
    assert not joined, joined


def test_ac_3(tmp_path, capsys, monkeypatch):
    """AC-3: `factory checklist propose` drafts items from findings and owner
    waivers that recur in at least two different PRs, reading only what the
    factory really stores; every attempt of one PR counts once; a draft cites
    PR numbers and is written only when its trigger matches those sources;
    what is dropped is said. Drafts are never served, and a checklist change
    needs the owner's re-approval."""
    from _support.f76 import Env76

    project = "fixture"
    env = Env76(tmp_path, tasks=[_task(task_id) for task_id in ("T-1", "T-2", "T-3", "T-4")])
    # four merged PRs in the project's history, two per recurring subject
    commit_files(env.repo, {"src/a.py": "a = 1\n"}, "feat: first (#10)")
    commit_files(env.repo, {"src/a.py": "a = 2\n"}, "feat: second (#11)")
    commit_files(env.repo, {"pyproject.toml": PYPROJECT_WITH_DEP}, "feat: third (#12)")
    commit_files(env.repo, {"pyproject.toml": "[project]\nname = 'x'\n"},
                 "feat: fourth (#13)")
    doc = json.loads(env.queue_path.read_text())
    for task in doc["tasks"]:
        number = {"T-1": 10, "T-2": 11, "T-3": 12, "T-4": 13}[task["id"]]
        task["links"] = {"pr": f"https://github.com/fixture/fixture/pull/{number}",
                         "branch": f"feat/{task['id']}"}
    env.queue_path.write_text(json.dumps(doc, indent=2) + "\n")

    recurring = {"id": "U-1", "axis": "spec", "severity": "major", "file": "src/a.py",
                 "line": 10, "text": "Missing null check on config load. It crashes."}
    once = {"id": "U-2", "axis": "standards", "severity": "minor", "file": "src/a.py",
            "line": 5, "text": "Seen in one PR only."}
    sibling = {"id": "U-3", "axis": "spec", "severity": "major", "file": "src/other.py",
               "line": 3, "text": "Recurs on a file the PRs never changed."}
    gate_finding = {"id": "new_dependency", "file": "pyproject.toml", "line": 3,
                    "text": "pyproject.toml adds a dependency the task did not declare"}
    reports = [
        ("T-1", "20261204T211347Z-094f5e-a1",
         report_payload(l2_findings=[recurring, once, sibling], verdict="fail")),
        ("T-1", "20261204T211347Z-094f5e-a2",      # the same run, second attempt
         report_payload(l2_findings=[recurring, once, sibling], verdict="fail")),
        ("T-2", "20261205T100000Z-112233-a1",
         report_payload(l2_findings=[recurring, sibling], verdict="fail")),
        ("T-3", "20261205T110000Z-223344-a1", report_payload(l0_findings=[gate_finding])),
        ("T-4", "20261205T120000Z-334455-a1", report_payload(l0_findings=[gate_finding])),
    ]
    for task_id, name, payload in reports:
        write_report(env.root, project, task_id, name, payload)
    write_report(env.root, project, "T-2", "20261205T100500Z-5a5a5a-a1", "{not json")

    # the owner's waivers, as the ledger really holds them: the same class
    # on two PRs, worded differently each time
    ledger = approvals.ApprovalLedger.for_project(env.root, project)
    for task_id, escalation, evidence in (("T-3", "new_dependency", "read it by hand"),
                                          ("T-4", "new_dependency", "asked the author"),
                                          ("T-1", "risk_path_touched", "once only")):
        ledger.record_escalation_waiver(
            {"id": task_id}, escalation=escalation, sha=task_id[-1] * 40,
            evidence=evidence, approved_by="owner", contract_hash_value="f" * 64)

    rc = cli.main(["checklist", "propose", project, "--factory-root", str(env.root),
                   "--repo", str(env.repo)])
    assert rc == 0
    out = capsys.readouterr().out
    drafts_dir = env.root / "checklist" / project / "drafts"
    drafts = {path.stem: yaml.safe_load(path.read_text(encoding="utf-8"))
              for path in sorted(drafts_dir.glob("*.yaml"))}
    assert len(drafts) == 2, sorted(drafts)
    [finding_draft] = [d for d in drafts.values() if d["trigger"] == {"paths": ["src/a.py"]}]
    assert finding_draft["check"] == "Missing null check on config load."
    assert finding_draft["sources"] == [10, 11]
    [waiver_draft] = [d for d in drafts.values() if d["trigger"] == {"paths": ["pyproject.toml"]}]
    assert "new_dependency" in waiver_draft["check"] and waiver_draft["sources"] == [12, 13]
    assert not any("Seen in one PR only" in d["check"] for d in drafts.values())
    # what recurred but could not be drafted is said, with why
    assert "dropped: draft-" in out and "dead trigger refused" in out
    assert "Recurs on a file" not in "".join(d["check"] for d in drafts.values())
    assert "2 draft(s) written, 1 recurring candidate(s) dropped" in out
    # a stored report that cannot be read is reported, not skipped silently
    assert "warning: 1 stored record(s)" in out and "5a5a5a-a1.json" in out
    assert unreadable_reports(env.root, project) == [
        "T-2/20261205T100500Z-5a5a5a-a1.json"]

    # an approval ledger that cannot be read is said too — never skipped
    (env.root / "approvals" / f"{project}.jsonl").open("a").write("not a ledger entry\n")
    assert cli.main(["checklist", "propose", project, "--factory-root", str(env.root),
                     "--repo", str(env.repo)]) == 0
    out = capsys.readouterr().out
    assert "approvals/" + project + ".jsonl" in out and "no owner waiver was counted" in out
    (env.root / "approvals" / f"{project}.jsonl").unlink()

    # never served: nothing a review builds reads the drafts
    home = tmp_path / "home"
    (home / "factory" / "checklist" / project / "drafts").mkdir(parents=True)
    (home / "factory" / "checklist" / project / "drafts" / "d.yaml").write_text(
        yaml.safe_dump(finding_draft), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    view = changes_from_diff("diff --git a/src/a.py b/src/a.py\n@@ -1 +1 @@\n+a = 2\n")
    served = matched_items({"name": project, "checklist": []}, view)
    assert served == []
    prompt = seatprompts.review_prompt(TASK, "", {}, {}, checklist=served)
    assert HEADING not in prompt and "Missing null check" not in prompt
    monkeypatch.undo()

    # items enter only through the owner's profile: an item is owner-approved
    # content (its group hash moves with it) behind a protected path
    assert "checklist" in approvals.PROFILE_SECURITY_GROUPS
    groups = approvals.profile_group_hashes
    assert groups({"checklist": [CHECK_ITEM]})["checklist"] != groups(
        {"checklist": [{**CHECK_ITEM, "check": "changed"}]})["checklist"]
    from factory.session import protected_path_hook

    [hook] = protected_path_hook(load_profile(
        REPO / ".factory" / "project.yaml")["paths"]["protected"]).hooks
    checkout = tmp_path / "owner-checkout"      # where a session would edit
    checkout.mkdir()

    def edit(path: Path) -> dict:
        return {"tool_name": "Edit", "cwd": str(checkout),
                "tool_input": {"file_path": str(path), "old_string": "a",
                               "new_string": "b"}}

    denied = asyncio.run(hook(edit(checkout / ".factory" / "project.yaml"), "t1", {}))
    assert denied and "protected path" in json.dumps(denied)
    assert asyncio.run(hook(edit(checkout / "src" / "a.py"), "t2", {})) == {}


# ================================================================ AC-4 ====

def test_ac_4(tmp_path, capsys):
    """AC-4: a stored report records, per item, that it matched, the answer
    accepted and when; `factory checklist stale` lists the items with no
    match in the window (default 90 days, pinned one hour either side), says
    `unknown` when it could read nothing, and warns about what it could not
    read."""
    repo = tmp_path / "repo"
    init_git_repo(repo)
    commit_files(repo, {"src/a.py": "x = 1\n"}, "init (#1)")
    now = datetime.now(timezone.utc)

    def entry(item_id, check):
        return {"id": item_id, "trigger": {"paths": ["src/*.py"]}, "check": check,
                "sources": [1]}

    ids = ("stale-91d", "edge-90d-plus-1h", "edge-89d-23h", "fresh-89d",
           "unanswered-today", "never-matched")
    prof_path = write_profile(repo, minimal_profile(
        repo, checklist=[entry(i, f"{i} check") for i in ids]))
    root = tmp_path / "factory"
    match = lambda item_id, answer, age: {"id": item_id, "matched": True,   # noqa: E731
                                          "answer": answer, "at": (now - age).isoformat()}
    for task, name, records in (
        ("T-1", "20261101T120000Z-0a0a0a-a1",
         [match("stale-91d", "broken", timedelta(days=91))]),
        ("T-2", "20261201T120000Z-1b1b1b-a1",
         [match("fresh-89d", "held", timedelta(days=89)),
          match("unanswered-today", None, timedelta(0))]),
        ("T-3", "20261202T120000Z-2c2c2c-a1",
         [match("edge-90d-plus-1h", "n/a", timedelta(days=90, hours=1))]),
        ("T-4", "20261203T120000Z-3d3d3d-a1",
         [match("edge-89d-23h", "held", timedelta(days=89, hours=23))]),
    ):
        payload = report_payload()
        payload["L2"]["checklist_records"] = records
        write_report(root, "demo-proj", task, name, payload)

    def stale(*args, project="demo-proj", profile=prof_path, factory_root=root):
        """``(exit code, captured output)`` of one `factory checklist stale`."""
        capsys.readouterr()
        rc = cli.main(["checklist", "stale", project, "--profile", str(profile),
                       "--factory-root", str(factory_root), *args])
        return rc, capsys.readouterr()

    rc, captured = stale()                # the default: 90 days
    assert rc == 0
    out = captured.out
    for item_id in ("stale-91d", "edge-90d-plus-1h", "never-matched"):
        assert item_id in out, item_id
    for item_id in ("fresh-89d", "edge-89d-23h", "unanswered-today"):
        assert item_id not in out, item_id
    assert out.count("last_matched=never") == 1      # only the item never recorded

    rc, captured = stale("--days", "30")  # the window moves with --days
    assert rc == 0 and DEFAULT_STALE_DAYS == 90
    assert "fresh-89d" in captured.out and "edge-89d-23h" in captured.out
    assert "unanswered-today" not in captured.out

    # the profile must belong to the project asked about
    rc, captured = stale(project="other-proj")
    assert rc == 1 and "not 'other-proj'" in captured.err

    # nothing to read is unknown — never "never"
    rc, captured = stale(factory_root=tmp_path / "empty-factory")
    assert rc == 0 and "unknown: no reports under" in captured.out
    assert "never" not in captured.out

    # a report that cannot be read is said, and a list built without it
    # says it may be too old
    write_report(root, "demo-proj", "T-9", "20261205T090000Z-4e4e4e-a1", "{corrupt")
    rc, captured = stale()
    assert rc == 0
    assert "warning: 1 stored record(s)" in captured.out
    assert "4e4e4e-a1.json" in captured.out and "may be too old" in captured.out

    # the records ride the ONE settle chain every review stores through
    union = l2.L2Report(verdict="fail", findings=[], declared="fail",
                        checklist={"fresh-89d": "held"})
    reviewrun._attach_checklist_records(union, [{"id": "fresh-89d"}])
    settled = l2.settle_review_verdict(union, {}, frozenset(), delta_mode=False)
    assert record_answers(settled.to_dict()) == [("fresh-89d", "held")]


# ================================================================ AC-5 ====

def test_the_source_check_starts_hardened_git_only():
    """F-10 AC-13: every git process a run starts carries GIT_HARDENING, and
    the source check runs inside every run's preflight. checklist.py starts
    git only through the hardened wrapper (no subprocess of its own), reads
    the default branch exactly as ``status.git_commits`` does, and builds a
    source's diff with the review's own command — so the source check and
    the review parse identical text."""
    from factory import status
    from factory.checklist import _commits, _diff_for_commit
    from factory.pipeline import diffwindow
    from factory.status import _merge_commit_for

    assert "subprocess" not in (REPO / "factory" / "checklist.py").read_text(
        encoding="utf-8")
    assert _commits(REPO) == status.git_commits(REPO)
    for item in load_profile(REPO / ".factory" / "project.yaml")["checklist"]:
        for source in item["sources"]:
            commit = _merge_commit_for(_commits(REPO), str(source))
            assert commit is not None
            sha = commit["sha"]
            assert _diff_for_commit(REPO, sha) == diffwindow.review_diff(
                REPO, f"{sha}^1", sha)


def test_the_ledger_entry_is_an_entry():
    """This work order's record in `.factory/BOOTSTRAP.md` is one the
    reconcile parser reads: an entry starts with a level-two ``##`` heading,
    so a lower heading would fold its criteria into the work order above
    and the owner's reconcile would never see F-127."""
    from factory.approve import parse_bootstrap_ledger

    entries = parse_bootstrap_ledger(
        (REPO / ".factory" / "BOOTSTRAP.md").read_text(encoding="utf-8"))
    [entry] = [e for e in entries if e["id"] == "F-127"]
    assert entry["criteria"] == {f"AC-{n}": "proven" for n in range(1, 6)}
    assert entry["status"] == "done"


def test_ac_5():
    """AC-5: this repository's profile is seeded with the diff-visible lessons
    it already records, and each item's trigger matches its own sources
    through AC-1's check, run against this repository."""
    loaded = load_profile(REPO / ".factory" / "project.yaml")
    items = loaded["checklist"]
    assert [item["id"] for item in items] == [
        "prompt-hash-pin", "schema-epoch-entry", "linux-memory-vmhwm",
        "git-show-empty-ref", "gatemodes-rule-registry"]
    for item in items:
        # PR numbers: history every full clone and CI's fetch-depth-0 checkout has
        assert all(isinstance(source, int) for source in item["sources"]), item
        assert item["check"].endswith(".") and "\n" not in item["check"]
        assert len(item["check"].split(". ")) == 1, item["check"]      # one sentence
    assert check_sources(loaded, REPO) == []

    # the lessons are this repository's own: each source is the PR that
    # recorded it, and each trigger matches a line that PR added or a file
    # it changed — not a guess that happens to match
    for item_id, source in (("prompt-hash-pin", 215), ("schema-epoch-entry", 218),
                            ("linux-memory-vmhwm", 212), ("git-show-empty-ref", 215),
                            ("gatemodes-rule-registry", 218)):
        [item] = [i for i in items if i["id"] == item_id]
        assert source in item["sources"], item
        swapped = copy.deepcopy(loaded)
        [target] = [i for i in swapped["checklist"] if i["id"] == item_id]
        target["sources"] = [219]          # a reconcile that touched no code
        assert any(f"{item_id!r}" in e and "dead trigger" in e
                   for e in check_sources(swapped, REPO)), item_id
