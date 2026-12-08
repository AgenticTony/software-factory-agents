"""Acceptance tests for F-127 — a diff-triggered reliability checklist."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from factory import approvals, cli, l2, orchestrator
from factory.contract import ContractError, load_profile
from tests._support.f127 import (
    commit_files,
    init_git_repo,
    minimal_profile,
    write_profile,
    write_report,
)


def test_ac_1(tmp_path: Path) -> None:
    """AC-1: load_profile checks shape/globs/regexes with no git call; check_sources
    refuses dead triggers/unresolvable/shallow at approve --profile, doctor, and run start."""
    import subprocess

    from factory import approve, doctor
    from factory.checklist import check_sources

    repo = tmp_path / "repo"
    init_git_repo(repo)
    commit_files(
        repo,
        {
            "src/app.py": "def run():\n    old_call()\n    return 1\n",
            "docs/readme.md": "# Hello\n",
        },
        "chore: initial commit (#1)",
    )
    sha2 = commit_files(
        repo,
        {
            "src/app.py": "def run():\n    new_call()\n    return 2\n",
        },
        "feat: switch to new_call (#2)",
    )

    # Valid PR-number source and commit-sha source load cleanly (no git call)
    good = minimal_profile(
        repo,
        checklist=[
            {
                "id": "check-new-call",
                "trigger": {"paths": ["src/*.py"], "added": ["new_call"]},
                "check": "Verify new_call handles errors.",
                "sources": [2],
            },
            {
                "id": "check-sha-source",
                "trigger": {"paths": ["src/*.py"], "added": ["new_call"]},
                "check": "Verify by commit sha.",
                "sources": [sha2[:12]],
            },
        ],
    )
    prof_path = write_profile(repo, good)
    loaded = load_profile(prof_path)
    assert len(loaded["checklist"]) == 2
    assert check_sources(loaded, repo) == []

    # load_profile makes NO git call: works even outside a git checkout
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_prof = outside_dir / "project.yaml"
    outside_prof.write_text(yaml.safe_dump(good, sort_keys=False), encoding="utf-8")
    assert len(load_profile(outside_prof)["checklist"]) == 2

    # Bad glob in trigger.paths refused at load
    bad_glob = minimal_profile(
        repo,
        checklist=[
            {
                "id": "bad-glob-item",
                "trigger": {"paths": ["../escape/*.py"]},
                "check": "Bad glob.",
                "sources": [2],
            }
        ],
    )
    with pytest.raises(ContractError, match="bad-glob-item"):
        load_profile(write_profile(repo, bad_glob))

    # Invalid regex in trigger.added refused at load
    bad_regex = minimal_profile(
        repo,
        checklist=[
            {
                "id": "bad-regex-item",
                "trigger": {"added": ["[unclosed"]},
                "check": "Bad regex.",
                "sources": [2],
            }
        ],
    )
    with pytest.raises(ContractError, match="bad-regex-item"):
        load_profile(write_profile(repo, bad_regex))

    # Non-PR/non-SHA source refused at load
    bad_src = minimal_profile(
        repo,
        checklist=[
            {
                "id": "bad-source-item",
                "trigger": {"paths": ["src/*.py"]},
                "check": "Invalid source.",
                "sources": ["not-a-pr-or-sha"],
            }
        ],
    )
    with pytest.raises(ContractError, match="bad-source-item"):
        load_profile(write_profile(repo, bad_src))

    # Dead trigger: paths matches none of its sources
    dead_path = minimal_profile(
        repo,
        checklist=[
            {
                "id": "dead-paths-item",
                "trigger": {"paths": ["other/*.py"]},
                "check": "Never matches PR 2.",
                "sources": [2],
            }
        ],
    )
    errs = check_sources(dead_path, repo)
    assert any("dead-paths-item" in e for e in errs)

    # Dead trigger: added regex only matches a REMOVED line (old_call)
    removed_only = minimal_profile(
        repo,
        checklist=[
            {
                "id": "removed-only-item",
                "trigger": {"added": ["old_call"]},
                "check": "Only appeared in removed lines.",
                "sources": [2],
            }
        ],
    )
    errs_rm = check_sources(removed_only, repo)
    assert any("removed-only-item" in e for e in errs_rm)

    # Unresolvable PR source -> refused naming item and source
    missing_pr = minimal_profile(
        repo,
        checklist=[
            {
                "id": "missing-pr-item",
                "trigger": {"paths": ["src/*.py"]},
                "check": "Source PR does not exist.",
                "sources": [99999],
            }
        ],
    )
    errs_pr = check_sources(missing_pr, repo)
    assert any("missing-pr-item" in e and "99999" in e for e in errs_pr)

    # Shallow checkout refusal names shallow and the source PR
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow)],
        check=True,
    )
    shallow_prof = minimal_profile(
        shallow,
        checklist=[
            {
                "id": "shallow-pr1",
                "trigger": {"paths": ["docs/*.md"]},
                "check": "PR 1 is before shallow depth.",
                "sources": [1],
            }
        ],
    )
    sh_errs = check_sources(shallow_prof, shallow)
    assert any("shallow" in e and "1" in e for e in sh_errs)

    # Call site 1: factory approve --profile refuses dead trigger before recording
    factory_root = tmp_path / "factory"
    with pytest.raises(approve.ApprovalError, match="dead-paths-item"):
        approve.approve_profile(
            dead_path,
            factory_root,
            approved_by="owner",
            confirm=lambda _q: True,
            echo=lambda _t: None,
            repo=repo,
        )

    # Call site 2: factory doctor reports dead trigger as a failing check
    dead_prof_path = write_profile(repo, dead_path)
    doc_rep = doctor.project_report(
        dead_prof_path,
        repo / ".factory" / "tasks.json",
        factory_root=factory_root,
        approval_check=False,
    )
    assert any(
        f.check == "profile-checklist" and "dead-paths-item" in f.message
        for f in doc_rep.findings
    )

    # Call site 3: orchestrator run start (_phase_prepare) refuses before any session
    fake_ctx = SimpleNamespace(
        profile=dead_path,
        queue=SimpleNamespace(get=lambda _tid: {}),
        task_id="T-1",
        factory_root=factory_root,
        config=SimpleNamespace(reviewers=1),
    )
    fake_st = SimpleNamespace(slice_=None)
    with pytest.raises(orchestrator.RunError, match="dead-paths-item"):
        orchestrator._phase_prepare(fake_ctx, fake_st)  # type: ignore[arg-type]


def test_ac_2(tmp_path: Path) -> None:
    """AC-2: one matcher, all 4 review sites, exact verdict answer enforcement."""
    from factory.checklist import changes_from_diff, matched_items

    profile = {
        "checklist": [
            {
                "id": "top-level-py",
                "trigger": {"paths": ["src/*.py"]},
                "check": "Check top-level src python files.",
                "sources": [1],
            },
            {
                "id": "added-danger",
                "trigger": {"added": ["danger_call"]},
                "check": "Check danger_call usage.",
                "sources": [1],
            },
        ]
    }

    # Scope matcher semantics: src/*.py does NOT match src/sub/x.py (fnmatch would!)
    diff_sub = (
        "diff --git a/src/sub/x.py b/src/sub/x.py\n"
        "--- a/src/sub/x.py\n"
        "+++ b/src/sub/x.py\n"
        "@@ -1,3 +1,3 @@\n"
        " danger_call()  # context line must NOT match added\n"
        "-danger_call()  # removed line must NOT match added\n"
        "+safe_call()\n"
    )
    changes_sub = changes_from_diff(diff_sub, ["src/sub/x.py"])
    assert matched_items(profile, changes_sub) == []

    # Matching both items
    diff_hit = (
        "diff --git a/src/a.py b/src/a.py\n"
        "--- a/src/a.py\n"
        "+++ b/src/a.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def f():\n"
        "+    danger_call()\n"
        "     return 1\n"
    )
    changes_hit = changes_from_diff(diff_hit, ["src/a.py"])
    matched = matched_items(profile, changes_hit)
    assert [m["id"] for m in matched] == ["top-level-py", "added-danger"]

    # R2 A1: removed `-- comment` (--- comment) and added `++ x` (+++ x) inside a hunk
    # must NOT break hunk parsing or create bogus changed files
    diff_sql_comment = (
        "diff --git a/src/q.sql b/src/q.sql\n"
        "--- a/src/q.sql\n"
        "+++ b/src/q.sql\n"
        "@@ -1,3 +1,4 @@\n"
        "--- old sql comment\n"
        "+++ counter\n"
        "+danger_call()\n"
    )
    ch_sql = changes_from_diff(diff_sql_comment)
    assert ch_sql.changed_files == ("src/q.sql",)
    assert "++ counter" in ch_sql.added_lines
    assert "danger_call()" in ch_sql.added_lines
    assert [m["id"] for m in matched_items(profile, ch_sql)] == ["added-danger"]

    # R2 N3: with both paths and added, added must match inside path-matched files only
    both_prof = {
        "checklist": [
            {
                "id": "scoped-added",
                "trigger": {"paths": ["src/*.py"], "added": ["danger_call"]},
                "check": "Scoped added check.",
                "sources": [1],
            }
        ]
    }
    diff_cross = (
        "diff --git a/src/clean.py b/src/clean.py\n"
        "--- a/src/clean.py\n"
        "+++ b/src/clean.py\n"
        "@@ -1 +1 @@\n"
        "+safe = 1\n"
        "diff --git a/docs/note.md b/docs/note.md\n"
        "--- a/docs/note.md\n"
        "+++ b/docs/note.md\n"
        "@@ -1 +1 @@\n"
        "+danger_call()\n"
    )
    assert matched_items(both_prof, changes_from_diff(diff_cross)) == []

    # Prompt includes matched items by id under their own heading
    task = {"id": "T-1", "title": "Test", "acceptance": []}
    prompt_with = orchestrator.review_prompt(
        task, diff_hit, {}, {}, checklist=matched
    )
    assert "top-level-py" in prompt_with
    assert "added-danger" in prompt_with
    assert "Reliability checklist" in prompt_with

    prompt_without = orchestrator.review_prompt(task, diff_hit, {}, {}, checklist=[])
    assert "Reliability checklist" not in prompt_without

    # Verdict parsing rules
    files = l2.ReviewFiles(
        changed=frozenset({"src/a.py"}),
        renamed={},
        tracked=frozenset({"src/a.py", "src/other.py"}),
        line_count=lambda path, at: 10,
    )

    # Valid: all matched answered held/n/a
    ok_verdict = json.dumps({
        "verdict": "pass",
        "findings": [],
        "checklist": {"top-level-py": "held", "added-danger": "n/a"},
    })
    rep_ok = l2.parse_verdict(ok_verdict, files=files, checklist=matched)
    assert rep_ok.parse_error is None
    assert rep_ok.verdict == "pass"
    assert rep_ok.checklist == {"top-level-py": "held", "added-danger": "n/a"}

    # Valid: broken backed by finding naming that item id + changed file + line
    broken_ok = json.dumps({
        "verdict": "fail",
        "findings": [
            {
                "id": "R-1",
                "axis": "spec",
                "severity": "major",
                "file": "src/a.py",
                "line": 2,
                "text": "danger_call is unsafe",
                "checklist": "added-danger",
            }
        ],
        "checklist": {"top-level-py": "held", "added-danger": "broken"},
    })
    rep_broken_ok = l2.parse_verdict(broken_ok, files=files, checklist=matched)
    assert rep_broken_ok.parse_error is None

    # Invalid: broken without a finding
    broken_no_finding = json.dumps({
        "verdict": "fail",
        "findings": [],
        "checklist": {"top-level-py": "held", "added-danger": "broken"},
    })
    assert (
        l2.parse_verdict(broken_no_finding, files=files, checklist=matched).parse_error
        is not None
    )

    # Invalid: broken backed by finding on unchanged file
    broken_unchanged = json.dumps({
        "verdict": "fail",
        "findings": [
            {
                "id": "R-1",
                "axis": "spec",
                "severity": "major",
                "file": "src/other.py",
                "line": 2,
                "text": "on unchanged file",
                "checklist": "added-danger",
            }
        ],
        "checklist": {"top-level-py": "held", "added-danger": "broken"},
    })
    assert (
        l2.parse_verdict(broken_unchanged, files=files, checklist=matched).parse_error
        is not None
    )

    # Invalid: broken backed by finding naming a DIFFERENT item id
    broken_wrong_id = json.dumps({
        "verdict": "fail",
        "findings": [
            {
                "id": "R-1",
                "axis": "spec",
                "severity": "major",
                "file": "src/a.py",
                "line": 2,
                "text": "wrong checklist id",
                "checklist": "top-level-py",
            }
        ],
        "checklist": {"top-level-py": "held", "added-danger": "broken"},
    })
    assert l2.parse_verdict(broken_wrong_id, files=files, checklist=matched).parse_error is not None

    # Invalid: missing answer -> re-run once, then fail-closed
    missing_ans = json.dumps({
        "verdict": "pass",
        "findings": [],
        "checklist": {"top-level-py": "held"},
    })
    assert l2.parse_verdict(missing_ans, files=files, checklist=matched).parse_error is not None

    # Invalid: extra answer
    extra_ans = json.dumps({
        "verdict": "pass",
        "findings": [],
        "checklist": {
            "top-level-py": "held",
            "added-danger": "held",
            "unknown-id": "n/a",
        },
    })
    assert l2.parse_verdict(extra_ans, files=files, checklist=matched).parse_error is not None

    # parse_reviews_with_retry re-runs once on missing/extra and fails closed if still invalid
    calls: list[int] = []

    def rerun(seat_no, session, err):
        calls.append(seat_no)
        return SimpleNamespace(status="completed", result=missing_ans)

    reports, retries = l2.parse_reviews_with_retry(
        [SimpleNamespace(status="completed", result=missing_ans)],
        rerun=rerun,
        files=files,
        checklist=matched,
    )
    assert retries == 1
    assert calls == [1]
    assert reports[0].parse_error is not None
    assert reports[0].verdict == "fail"

    # No matched items: checklist field optional and unchecked (old fixtures stay valid)
    old_fixture = json.dumps({"verdict": "pass", "findings": []})
    rep_old = l2.parse_verdict(old_fixture, files=files, checklist=[])
    assert rep_old.parse_error is None
    assert rep_old.verdict == "pass"

    # B2: matched checklist with files=None fails closed (never unchecked)
    assert l2.parse_verdict(ok_verdict, files=None, checklist=matched).parse_error is not None

    # B3: finding naming an unmatched/invented checklist id is invalid
    invented_cl = json.dumps({
        "verdict": "fail",
        "findings": [
            {
                "id": "R-1",
                "axis": "spec",
                "severity": "major",
                "file": "src/a.py",
                "line": 2,
                "text": "stale id",
                "checklist": "invented-item-id",
            }
        ],
        "checklist": {"top-level-py": "held", "added-danger": "held"},
    })
    rep_inv = l2.parse_verdict(invented_cl, files=files, checklist=matched)
    assert rep_inv.parse_error is not None
    assert "invented-item-id" in rep_inv.parse_error

    # A2: every review site (round, final, accept, eval) passes matched checklist
    # items (not []) to review_prompt and to parse_reviews_with_retry / parse_verdict
    import ast

    repo_root = Path(__file__).resolve().parents[1]
    for rel, expected_prompts in (
        ("factory/orchestrator.py", 3),
        ("factory/eval.py", 1),
    ):
        tree = ast.parse((repo_root / rel).read_text(encoding="utf-8"))
        prompt_calls = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
            if name == "review_prompt":
                kw = {k.arg: k.value for k in node.keywords}
                assert "checklist" in kw, f"{rel}:{node.lineno} review_prompt missing checklist="
                assert not (
                    isinstance(kw["checklist"], ast.List) and len(kw["checklist"].elts) == 0
                ), f"{rel}:{node.lineno} review_prompt passed []"
                prompt_calls.append(node.lineno)
        assert len(prompt_calls) == expected_prompts, (rel, prompt_calls)


def test_ac_3(tmp_path: Path) -> None:
    """AC-3: factory checklist propose drafts from repeats in >=2 PRs/runs, never served."""
    from factory.checklist import changes_from_diff, matched_items

    factory_root = tmp_path / "factory"
    project = "demo-proj"

    finding_a = {
        "id": "R-1",
        "axis": "spec",
        "severity": "major",
        "file": "src/a.py",
        "line": 10,
        "text": "Missing null check on config load",
    }
    finding_once = {
        "id": "R-2",
        "axis": "standards",
        "severity": "minor",
        "file": "src/b.py",
        "line": 5,
        "text": "Repeated twice in same PR only",
    }

    # R2 A2: real-shaped reports (<run_id>-a1.json and <run_id>-a2.json with only
    # L0/L1/L2/judged_tree, no pr/run_id keys) repeating one finding = ONE source -> no draft
    write_report(
        factory_root,
        project,
        "T-1",
        "20261204T211347Z-094f5e-a1",
        {
            "L0": {"verdict": "pass"},
            "L1": {"verdict": "pass"},
            "L2": {"verdict": "fail", "findings": [finding_a, finding_once]},
            "judged_tree": "a" * 40,
        },
    )
    write_report(
        factory_root,
        project,
        "T-1",
        "20261204T211347Z-094f5e-a2",
        {
            "L0": {"verdict": "pass"},
            "L1": {"verdict": "pass"},
            "L2": {"verdict": "fail", "findings": [finding_once]},
            "judged_tree": "b" * 40,
        },
    )
    # Run 2 (different run id): finding_a again -> 2 different runs!
    write_report(
        factory_root,
        project,
        "T-2",
        "20261205T100000Z-112233-a1",
        {
            "L0": {"verdict": "pass"},
            "L1": {"verdict": "pass"},
            "L2": {"verdict": "fail", "findings": [finding_a]},
            "judged_tree": "c" * 40,
        },
    )
    # R2 A3: real escalation_waiver entries in ApprovalLedger across 2 different SHAs
    ledger = approvals.ApprovalLedger.for_project(factory_root, project)
    ledger.record_escalation_waiver(
        {"id": "T-3"},
        escalation="new_dependency",
        sha="1" * 40,
        evidence="Waived timeout check on helper",
        approved_by="owner",
        contract_hash_value="f" * 64,
    )
    ledger.record_escalation_waiver(
        {"id": "T-4"},
        escalation="new_dependency",
        sha="2" * 40,
        evidence="Waived timeout check on helper",
        approved_by="owner",
        contract_hash_value="e" * 64,
    )

    rc = cli.main([
        "checklist", "propose", project,
        "--factory-root", str(factory_root),
    ])
    assert rc == 0

    drafts_dir = factory_root / "checklist" / project / "drafts"
    draft_files = sorted(drafts_dir.glob("*.yaml"))
    assert len(draft_files) == 2

    drafts = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in draft_files]
    all_texts = [d["check"] for d in drafts]
    assert any("Missing null check" in t for t in all_texts)
    assert any("Waived timeout check" in t for t in all_texts)
    assert not any("Repeated twice in same PR only" in t for t in all_texts)
    for d in drafts:
        assert len(d["sources"]) >= 2

    # Drafts are NEVER served into prompts
    profile_without_checklist = {"name": project}
    changes = changes_from_diff(
        "diff --git a/src/a.py b/src/a.py\n@@ -1 +1 @@\n+x\n",
        ["src/a.py"],
    )
    assert matched_items(profile_without_checklist, changes) == []

    # checklist is in PROFILE_SECURITY_GROUPS (owner re-approval required)
    assert "checklist" in approvals.PROFILE_SECURITY_GROUPS


def test_ac_4(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """AC-4: per-item match/broken records in stored report; factory checklist stale."""
    repo = tmp_path / "repo"
    init_git_repo(repo)
    commit_files(repo, {"src/a.py": "x = 1\n"}, "init (#1)")

    profile = minimal_profile(
        repo,
        name="demo-proj",
        checklist=[
            {
                "id": "stale-91d",
                "trigger": {"paths": ["src/*.py"]},
                "check": "Matched 91 days ago.",
                "sources": [1],
            },
            {
                "id": "edge-90d-plus-1h",
                "trigger": {"paths": ["src/*.py"]},
                "check": "Matched 90 days and 1 hour ago.",
                "sources": [1],
            },
            {
                "id": "edge-89d-23h",
                "trigger": {"paths": ["src/*.py"]},
                "check": "Matched 89 days and 23 hours ago.",
                "sources": [1],
            },
            {
                "id": "fresh-89d",
                "trigger": {"paths": ["src/*.py"]},
                "check": "Matched 89 days ago.",
                "sources": [1],
            },
            {
                "id": "never-matched",
                "trigger": {"paths": ["src/*.py"]},
                "check": "Never matched.",
                "sources": [1],
            },
        ],
    )
    prof_path = write_profile(repo, profile)
    factory_root = tmp_path / "factory"
    now = datetime.now(timezone.utc)

    write_report(
        factory_root,
        "demo-proj",
        "T-1",
        "run-old",
        {
            "run_id": "run-old",
            "L2": {
                "verdict": "fail",
                "findings": [],
                "checklist_records": [
                    {
                        "id": "stale-91d",
                        "matched": True,
                        "answer": "broken",
                        "at": (now - timedelta(days=91)).isoformat(),
                    }
                ],
            },
        },
    )
    # Final sweep: one hour either side of the default, pinned with no --days
    for item_id, age in (
        ("edge-90d-plus-1h", timedelta(days=90, hours=1)),
        ("edge-89d-23h", timedelta(days=89, hours=23)),
    ):
        write_report(
            factory_root,
            "demo-proj",
            f"T-{item_id}",
            f"run-{item_id}",
            {
                "run_id": f"run-{item_id}",
                "L2": {
                    "verdict": "pass",
                    "findings": [],
                    "checklist_records": [
                        {
                            "id": item_id,
                            "matched": True,
                            "answer": "held",
                            "at": (now - age).isoformat(),
                        }
                    ],
                },
            },
        )
    write_report(
        factory_root,
        "demo-proj",
        "T-2",
        "run-recent",
        {
            "run_id": "run-recent",
            "L2": {
                "verdict": "pass",
                "findings": [],
                "checklist_records": [
                    {
                        "id": "fresh-89d",
                        "matched": True,
                        "answer": "held",
                        "at": (now - timedelta(days=89)).isoformat(),
                    }
                ],
            },
        },
    )

    # Default 90 days: stale-91d and never-matched appear; fresh-89d does not
    rc = cli.main([
        "checklist", "stale", "demo-proj",
        "--profile", str(prof_path),
        "--factory-root", str(factory_root),
    ])
    assert rc == 0
    out_default = capsys.readouterr().out
    assert "stale-91d" in out_default
    assert "never-matched" in out_default
    assert "fresh-89d" not in out_default
    # the default's own boundary, with no --days: 90 days + 1 hour is stale,
    # 89 days 23 hours is not
    assert "edge-90d-plus-1h" in out_default, (
        "an item last matched 90 days + 1 hour ago must be stale at the default"
    )
    assert "edge-89d-23h" not in out_default, (
        "an item last matched 89 days 23 hours ago must not be stale at the default"
    )

    # --days 30 moves the line: fresh-89d now appears too
    rc2 = cli.main([
        "checklist", "stale", "demo-proj",
        "--days", "30",
        "--profile", str(prof_path),
        "--factory-root", str(factory_root),
    ])
    assert rc2 == 0
    out_30 = capsys.readouterr().out
    assert "fresh-89d" in out_30
    assert "stale-91d" in out_30

    # R2 A4: round-only settle preserves checklist_records in L2.to_dict()
    union = l2.L2Report(
        verdict="fail",
        findings=[],
        declared="fail",
        checklist={"fresh-89d": "held"},
    )
    orchestrator._attach_checklist_records(
        union, [item for item in profile["checklist"] if item["id"] == "fresh-89d"])
    settled = l2.settle_review_verdict(union, {}, frozenset(), delta_mode=False)
    assert settled.to_dict().get("checklist_records")
    assert settled.to_dict()["checklist_records"][0]["id"] == "fresh-89d"

    # R2 N1: stale refuses when profile name != project argument
    rc_bad = cli.main([
        "checklist", "stale", "other-proj",
        "--profile", str(prof_path),
        "--factory-root", str(factory_root),
    ])
    assert rc_bad == 1

    # R2 N1: stale prints "unknown: no reports under ..." when reports dir is missing
    empty_root = tmp_path / "empty-factory"
    rc_empty = cli.main([
        "checklist", "stale", "demo-proj",
        "--profile", str(prof_path),
        "--factory-root", str(empty_root),
    ])
    assert rc_empty == 0
    out_empty = capsys.readouterr().out
    assert "unknown: no reports under" in out_empty
    assert "never" not in out_empty


def test_ac_5() -> None:
    """AC-5: this repo's profile is seeded with diff-visible lessons matching their sources."""
    from factory.checklist import check_sources

    repo_root = Path(__file__).resolve().parents[1]
    profile_path = repo_root / ".factory" / "project.yaml"
    loaded = load_profile(profile_path)
    items = loaded.get("checklist") or []
    assert len(items) >= 3, "expected seeded checklist items in .factory/project.yaml"
    for item in items:
        assert item["sources"], f"{item['id']} has no sources"
        assert all(isinstance(s, int) for s in item["sources"]), (
            f"{item['id']} must use PR-number sources for offline CI loading"
        )
    assert check_sources(loaded, repo_root) == []

    # Swapping a seeded item's source for an unrelated PR refuses via check_sources
    mutated = copy.deepcopy(loaded)
    # PR 219 is a chore reconcile touching only .factory/tasks.json
    mutated["checklist"][0]["sources"] = [219]
    errs = check_sources(mutated, repo_root)
    assert any(mutated["checklist"][0]["id"] in e for e in errs)
