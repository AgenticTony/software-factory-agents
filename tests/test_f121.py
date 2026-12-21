"""F-121 acceptance tests — BUILD-ORDER.md, work order F-121.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f121.py::test_ac_N``
means a test function with exactly that name.

What is real and what is scripted (the F-38/F-72 split): every fixture is
a real git repository, the scanners and the push fence are the real ones
and the push goes to a real local bare remote; only the model seats are
scripted (``_support.f121.CommitSeats``). No network, no paid call. Every
credential is built at runtime (F-58 AC-G).

- AC-1: one function scans every commit ``rev-list base..head`` publishes
  — the add-then-delete pair, the merged side branch, the orphan root,
  the commit message; a credential already in base never flags; a git
  failure refuses.
- AC-2: L0 escalates a hit from ANY commit exactly as a net-diff hit —
  no retry, ``needs_human``, before any review session starts.
- AC-3: the push fence runs the same scan; nothing is pushed on a hit.
- AC-4: the F-33 benign corpus committed across several commits raises
  nothing; the attack corpus flags every credential entry.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest
from _support import f121
from _support.f72 import Env72
from _support.f75 import CI, Actions, Env75, FakeClock, ci_state
from _support.f121 import (
    ATTACK,
    BENIGN,
    CLEAN_COMMITS,
    DROP_COMMIT,
    KEEP_COMMIT,
    KEY_ENV,
    LEAK_COMMIT,
    SHAPE_LINES,
    WORK_COMMIT,
    commit,
    git,
    import_histories,
    net_added,
    patch_added,
    pem_block,
    replay_patches,
    repo_at,
    rev,
)
from _support.tokens import fake_aws_key, fake_github_token, fake_token

import factory.orchestrator as orch
from factory import sentinels as S
from factory.gates import changes_from_patch, diff_file_changes
from factory.publish import PushRefused, check_push_content, push_branch

REPO_ROOT = Path(__file__).resolve().parent.parent

PROFILE = {
    "name": "fixture",
    "commands": {"setup": "true", "test": "true"},
    "paths": {"risk": {}, "protected": []},
}
TASK = {"id": "T-1", "risk": []}

CHECK_NAME = "Backend (3.11)"
IMPL_FIXED = "def answer():\n    return 42  # CI fix round\n"
FAILING_REVIEW = json.dumps({
    "verdict": "fail",
    "findings": [{"id": "R-1", "axis": "standards", "severity": "minor",
                  "file": "impl.py", "text": "the helper is misnamed"}],
})


def _body(label: str, length: int = 24) -> str:
    """A runtime-built lowercase-alnum run (a 16+ literal for the shapes)."""
    return fake_token("f121-" + label, prefix="", body_len=length)


def _text(findings) -> str:
    return "\n".join(f.text for f in findings)


def _assert_no_value(text: str, *values: str) -> None:
    for value in values:
        assert value not in text, f"a value is echoed ({value[:4]}…): {text!r}"


def _add_then_delete(repo: Path, line: str) -> tuple[str, str, str]:
    """A commit that adds ``line`` in vendor.cfg, then one that removes the
    file: the net diff is empty, the history is not. Returns
    ``(base, added, head)``."""
    base = rev(repo, "rev-parse", "HEAD")
    added = commit(repo, "add the vendor config", {"vendor.cfg": line + "\n"})
    head = commit(repo, "remove it again", {"vendor.cfg": None})
    assert diff_file_changes(repo, base, head) == [], "the fixture's net diff is not empty"
    return base, added, head


def _ci_seams(monkeypatch, env: Env75, actions: Actions | None = None) -> FakeClock:
    """The four F-75 orchestrator seams (the test_f75 shape)."""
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


def _blind_l0(monkeypatch, *, everywhere: bool = False) -> None:
    """L0's per-commit scan is stubbed out, so an arm judges the PUSH
    FENCE alone (an L0 that missed it is exactly what the fence is for).
    With ``everywhere`` the net-diff sentinel is stubbed out too — the
    arm whose credential is net-visible."""
    monkeypatch.setattr("factory.l0.credential_commits", lambda *args, **kwargs: [],
                        raising=False)
    if not everywhere:
        return

    def blind_pass(profile, changes, matched, **kwargs):
        return [], [
            {"name": name, "kind": "builtin", "verdict": "pass"}
            for name in S.BUILTIN_SENTINELS
        ], []

    monkeypatch.setattr("factory.l0.builtin_sentinel_pass", blind_pass)


def _why(result, env) -> str:
    """Everything the run wrote about how it ended: the result's reason
    line, its note and the last attempt's own note."""
    attempts = env.task()["attempts"]
    attempt_note = attempts[-1].get("note") or "" if attempts else ""
    return (result.reason or "") + (result.note or "") + attempt_note


def _assert_replay_is_faithful(repo: Path, name: str, patch: bytes, history,
                               *, reverted: bool) -> None:
    """The replayed commits really add the patch's lines (so a quiet scan
    is not a vacuous one) and add nothing the patch never shows.

    Git may align repeated lines differently when it re-diffs (the patch
    came from another algorithm than this host's). So: a line the replay
    adds beyond the patch's own must be a line the patch shows, and a
    line the patch adds that the replay does not show as added must be a
    line the patch also removes (two identical lines swapped). Blank
    lines are not compared at all: no shape matches an empty line, so
    they can neither prove nor break anything here."""
    text = patch.decode("utf-8")
    body = [line for line in text.splitlines()
            if line[:1] in (" ", "-", "+") and not line.startswith(("+++", "---"))]
    shown = {line[1:] for line in body if line[1:]}
    removes = {line[1:] for line in body if line[0] == "-" and line[1:]}
    want = {path: lines for path, lines in patch_added(text).items()}
    got = net_added(repo, history.root, history.applied[-1])
    for path in set(want) | set(got):
        added, replayed = Counter(want.get(path, [])), Counter(got.get(path, []))
        absent = (set(added) - set(replayed)) - removes - {""}
        assert not absent, (
            f"{name}: lines the patch adds are missing from the replay: {absent}")
        foreign = {line for line in (replayed - added) if line and line not in shown}
        assert not foreign, (
            f"{name}: the replay adds lines the patch never shows: {foreign}")
    if reverted:
        assert net_added(repo, history.root, history.head) == {}, (
            f"{name}: the revert must leave no net diff")


# ============================================================== AC-1 =========


def test_ac_1(tmp_path, monkeypatch):
    from factory.gates import GateError
    from factory.sentinels import credential_commits

    key = fake_aws_key("f121-pair")

    # (1) Added in one commit, deleted in the next: the net diff is empty
    # (the fixture asserts it) and the net-diff sentinel is quiet. The
    # first commit is still flagged — by sha, path, line and shape.
    repo = repo_at(tmp_path / "pair", {"app.py": "x = 1\n"})
    base, added, head = _add_then_delete(repo, f'key = "{key}"')
    assert S.builtin_sentinel_findings(diff_file_changes(repo, base, head), {}) == []
    findings = credential_commits(repo, base, head)
    assert [f.id for f in findings] == ["credential_added"], findings
    finding = findings[0]
    assert finding.file == "vendor.cfg" and finding.line == 1, finding
    assert added[:12] in finding.text, "the finding names the commit that added it"
    assert "vendor.cfg:1" in finding.text and "AWS access key id" in finding.text
    _assert_no_value(_text(findings) + (finding.file or ""), key)
    # The same answer over the shorter range; nothing published, nothing found.
    assert [f.text for f in credential_commits(repo, base, added)] == [finding.text]
    assert credential_commits(repo, base, base) == []
    assert credential_commits(repo, added, head) == [], "the removal adds nothing"

    # Two credentials in one file: one finding each, in line order.
    second = fake_github_token("f121-pair-two")
    repo = repo_at(tmp_path / "twice", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    commit(repo, "two lines", {"vendor.cfg": f'x = 1\nkey = "{key}"\ny = 2\nt = "{second}"\n'})
    head = commit(repo, "remove it again", {"vendor.cfg": None})
    findings = credential_commits(repo, base, head)
    assert [(f.line, "AWS access key id" in f.text) for f in findings] == [
        (2, True), (4, False)], findings

    # (2) A credential present in base and only MOVED inside a modified
    # file never flags — although the moved line is on the net diff's
    # added side, where the net-diff sentinel flags it today.
    gh = fake_github_token("f121-base")
    line = f'SAMPLE = "{gh}"'
    before = f"import os\n\n{line}\n\n\ndef use():\n    return SAMPLE\n"
    after = f"import os\n\n\ndef use():\n    return SAMPLE\n\n{line}\n"
    repo = repo_at(tmp_path / "moved", {"tests/fixtures.py": before, "app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    moved = commit(repo, "move the fixture", {"tests/fixtures.py": after, "app.py": "x = 2\n"})
    added_lines = next(c for c in diff_file_changes(repo, base, moved)
                       if c.path == "tests/fixtures.py").added_lines
    assert any(gh in text for _no, text in added_lines), (
        "the fixture must put the moved line on the net diff's added side")
    assert any(f.id == "credential_added" for f in
               S.builtin_sentinel_findings(diff_file_changes(repo, base, moved), {})), (
        "the net-diff sentinel flags the moved line (today's behaviour)")
    assert credential_commits(repo, base, moved) == []

    # ...as little does a move across commits (deleted, then re-added
    # elsewhere), a copy into a new file, or a rename.
    gone = commit(repo, "drop the fixture", {"tests/fixtures.py": after.replace(line + "\n", "")})
    back = commit(repo, "bring it back", {"tests/fixtures.py": "import os\n" + line + "\n"})
    copy = commit(repo, "copy the fixture", {"tests/copy.py": "import os\n" + line + "\n"})
    commit(repo, "drop the copy", {"tests/copy.py": None})
    git(repo, "mv", "tests/fixtures.py", "tests/sentinel_fixtures.py")
    renamed = commit(repo, "rename and edit", {"tests/sentinel_fixtures.py":
                                               "import os\n" + line + "\n# edited\n"})
    for end in (gone, back, copy, renamed):
        assert credential_commits(repo, base, end) == [], (
            f"a credential already in base re-added or moved must not flag ({end[:12]})")

    # The control: the same edits on a value that is NOT in base flag
    # the commits that introduce it (the add, the re-add) and neither
    # the move nor the rename.
    fresh = fake_github_token("f121-fresh")
    fresh_line = f'SAMPLE = "{fresh}"'
    fresh_before = before.replace(line, fresh_line)
    fresh_after = after.replace(line, fresh_line)
    repo = repo_at(tmp_path / "control", {"tests/fixtures.py": "import os\n\n\ndef use():\n"})
    base = rev(repo, "rev-parse", "HEAD")
    first = commit(repo, "add the fixture", {"tests/fixtures.py": fresh_before})
    moved = commit(repo, "move the fixture", {"tests/fixtures.py": fresh_after})
    gone = commit(repo, "drop the fixture",
                  {"tests/fixtures.py": fresh_after.replace(fresh_line + "\n", "")})
    back = commit(repo, "bring it back",
                  {"tests/fixtures.py": "import os\n" + fresh_line + "\n"})
    git(repo, "mv", "tests/fixtures.py", "tests/sentinel_fixtures.py")
    commit(repo, "rename and edit", {"tests/sentinel_fixtures.py":
                                     "import os\n" + fresh_line + "\n# x\n"})
    text = _text(credential_commits(repo, base, rev(repo, "rev-parse", "HEAD")))
    assert first[:12] in text and back[:12] in text, text
    assert moved[:12] not in text and gone[:12] not in text, (
        "a move of a value the branch itself added is not a new add")
    _assert_no_value(text, fresh)

    # (3) A credential carried only in a merged side branch's commit.
    repo = repo_at(tmp_path / "merged", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "side")
    side = commit(repo, "vendor drop", {"vendor.cfg": f'key = "{key}"\n'})
    git(repo, "checkout", "-q", "main")
    commit(repo, "unrelated", {"app.py": "x = 2\n"})
    git(repo, "merge", "-q", "--no-ff", "-m", "merge the side branch", "side")
    merge = rev(repo, "rev-parse", "HEAD")
    findings = credential_commits(repo, base, merge)
    text = _text(findings)
    assert len(findings) == 1 and side[:12] in text and "vendor.cfg" in text, text
    assert merge[:12] not in text, "the merge repeats nothing: the side commit is named"
    _assert_no_value(text, key)

    # ...and under ``-s ours``: the side tree is discarded, so the net
    # diff does not show it; the side commit is published all the same.
    other = fake_aws_key("f121-ours")
    repo = repo_at(tmp_path / "ours", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "side")
    side = commit(repo, "vendor drop", {"vendor.cfg": f'key = "{other}"\n'})
    git(repo, "checkout", "-q", "main")
    commit(repo, "unrelated", {"app.py": "x = 2\n"})
    git(repo, "merge", "-q", "--no-ff", "-s", "ours", "-m", "merge the history", "side")
    assert [c.path for c in diff_file_changes(repo, base, rev(repo, "rev-parse", "HEAD"))] \
        == ["app.py"]
    text = _text(credential_commits(repo, base, rev(repo, "rev-parse", "HEAD")))
    assert side[:12] in text and "vendor.cfg" in text, text
    _assert_no_value(text, other)

    # A merge can add a line itself (an evil merge): that is the merge
    # commit's own finding — neither parent holds the line.
    repo = repo_at(tmp_path / "evil", {"app.py": "x = 1\n"})
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "side work", {"side.txt": "s = 1\n"})
    git(repo, "checkout", "-q", "main")
    main_work = commit(repo, "main work", {"main.txt": "m = 1\n"})
    git(repo, "merge", "-q", "--no-commit", "-s", "ours", "side")
    evil = commit(repo, "merge the side branch", {"vendor.cfg": f'key = "{key}"\n'})
    findings = credential_commits(repo, main_work, evil)
    assert [(f.line, evil[:12] in f.text) for f in findings] == [(1, True)], findings

    # (4) An orphan root commit merged in: its whole tree is "added".
    repo = repo_at(tmp_path / "orphan", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "--orphan", "leak-branch")
    orphan = commit(repo, "orphan drop", {"leak.txt": f"{key}\n"})
    git(repo, "checkout", "-q", "-f", "main")
    git(repo, "merge", "-q", "--allow-unrelated-histories", "-s", "ours",
        "leak-branch", "-m", "merge the history")
    assert diff_file_changes(repo, base, rev(repo, "rev-parse", "HEAD")) == []
    text = _text(credential_commits(repo, base, rev(repo, "rev-parse", "HEAD")))
    assert orphan[:12] in text and "leak.txt" in text, text
    _assert_no_value(text, key)

    # (5) The value in a commit message — subject, body, or a body that
    # is not valid UTF-8: flagged, naming the commit and the line.
    repo = repo_at(tmp_path / "message", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    subject = commit(repo, f"notes: rotate {key}", allow_empty=True)
    findings = credential_commits(repo, base, subject)
    assert [f.id for f in findings] == ["credential_added"], findings
    assert subject[:12] in findings[0].text and "message" in findings[0].text, findings[0]
    assert findings[0].line == 1 and findings[0].file is None, findings[0]
    _assert_no_value(_text(findings), key)
    body = commit(repo, f"rotate\n\nthe vendor sent {key}\n", allow_empty=True)
    findings = credential_commits(repo, base, body)
    assert [(f.line, body[:12] in f.text) for f in findings] \
        == [(1, False), (3, True)], findings  # the subject commit is in the range too
    raw = commit(repo, b"caf\xe9 " + key.encode() + b"\n", allow_empty=True)
    assert raw[:12] in _text(credential_commits(repo, base, raw))

    # (6) A git failure is a refusal, never an empty scan: unknown refs,
    # and a range whose blob, tree or commit cannot be read.
    clean = repo_at(tmp_path / "clean", {"app.py": "x = 1\n"})
    good = rev(clean, "rev-parse", "HEAD")
    for base_ref, head_ref in (("refs/heads/no-such-ref", good),
                               (good, "refs/heads/no-such-ref"),
                               ("0" * 40, good)):
        with pytest.raises(GateError):
            credential_commits(clean, base_ref, head_ref)

    for what in ("blob", "tree", "commit"):
        repo = repo_at(tmp_path / f"unreadable-{what}", {"app.py": "x = 1\n"})
        base, added, head = _add_then_delete(repo, f'key = "{key}"')
        target = {
            "blob": rev(repo, "rev-parse", f"{added}:vendor.cfg"),
            "tree": rev(repo, "rev-parse", f"{added}^{{tree}}"),
            "commit": added,
        }[what]
        (repo / ".git" / "objects" / target[:2] / target[2:]).unlink()
        with pytest.raises(GateError):
            credential_commits(repo, base, head)

    # (7) A stream that ends early, one that stalls, and no git at all.
    repo = repo_at(tmp_path / "stream", {"app.py": "x = 1\n"})
    base, added, head = _add_then_delete(repo, f'key = "{key}"')
    real_spawn = S._spawn_git

    def cut_spawn(argv, stderr):
        # git's real output, cut one line before the content, then a failing exit
        if "diff-tree" in argv:
            return real_spawn(
                ["/bin/sh", "-c", '"$0" "$@" | head -n 6; exit 1', *argv], stderr)
        return real_spawn(argv, stderr)

    monkeypatch.setattr(S, "_spawn_git", cut_spawn)
    with pytest.raises(GateError):
        credential_commits(repo, base, head)
    monkeypatch.setattr(S, "_spawn_git", real_spawn)

    stalled = []

    def stall_spawn(argv, stderr):
        # the diff stream only: a well-formed first line (the commit id), then silence
        if "diff-tree" not in argv:
            return real_spawn(argv, stderr)
        proc = real_spawn(
            [sys.executable, "-c",
             f"import sys, time; sys.stdout.write('{added}\\n'); sys.stdout.flush(); "
             "time.sleep(120)"], stderr)
        stalled.append(proc)
        return proc

    monkeypatch.setattr(S, "_spawn_git", stall_spawn)
    started = time.monotonic()
    with pytest.raises(GateError, match="timed out|exceeded"):
        credential_commits(repo, base, head, timeout_sec=1)
    assert time.monotonic() - started < 60, "the deadline did not end the wait"
    assert stalled and all(proc.poll() is not None for proc in stalled), (
        "a stalled git outlived the scan")
    monkeypatch.setattr(S, "_spawn_git", real_spawn)

    # Two more ways a stream can lie, on the other two streams. The
    # object reader ends mid-header, and then stalls mid-answer (git
    # keeps the pipe open while it waits for the next request): the
    # first is an ended stream, the second ends only at the deadline.
    def short_cat_file(argv, stderr):
        if "cat-file" in argv:
            # It reads the request first, as git does: a reader that
            # exited before the request arrived would refuse on the write
            # ("stopped answering") instead, depending on timing.
            return real_spawn(
                ["/bin/sh", "-c",
                 "head -n 1 >/dev/null; printf %s \"$(printf %040d 0)\" | head -c 20"],
                stderr)
        return real_spawn(argv, stderr)

    monkeypatch.setattr(S, "_spawn_git", short_cat_file)
    with pytest.raises(GateError, match="ended early"):
        credential_commits(repo, base, head)
    monkeypatch.setattr(S, "_spawn_git", real_spawn)

    stalled_objects = []

    def stalling_cat_file(argv, stderr):
        if "cat-file" in argv:
            # git's real answer, cut after 20 bytes — then the stream stays
            # open and silent (GNU head exits after its count, which would
            # end the stream instead of stalling it)
            proc = real_spawn(
                ["/bin/sh", "-c", '"$0" "$@" | { head -c 20; sleep 120; }', *argv],
                stderr)
            stalled_objects.append(proc)
            return proc
        return real_spawn(argv, stderr)

    monkeypatch.setattr(S, "_spawn_git", stalling_cat_file)
    started = time.monotonic()
    with pytest.raises(GateError, match="timed out|exceeded"):
        credential_commits(repo, base, head, timeout_sec=1)
    assert time.monotonic() - started < 60, "the deadline did not end the wait"
    assert all(proc.poll() is not None for proc in stalled_objects), (
        "a stalled git outlived the scan")
    monkeypatch.setattr(S, "_spawn_git", real_spawn)

    def failing_grep(argv, stderr):
        if "grep" in argv:  # a lookup that fails is not "absent from base"
            return real_spawn(
                ["/bin/sh", "-c", '"$0" "$@" >/dev/null; echo broken >&2; exit 128', *argv],
                stderr)
        return real_spawn(argv, stderr)

    monkeypatch.setattr(S, "_spawn_git", failing_grep)
    with pytest.raises(GateError, match="broken"):
        credential_commits(repo, base, head)
    monkeypatch.setattr(S, "_spawn_git", real_spawn)

    empty_path = tmp_path / "no-git-here"
    empty_path.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", str(empty_path))
        with pytest.raises(GateError):
            credential_commits(repo, base, head)

    # A path that itself carries a credential: the finding names it
    # without echoing that value either.
    named = repo_at(tmp_path / "named", {"app.py": "x = 1\n"})
    base = rev(named, "rev-parse", "HEAD")
    odd = f"notes-{second}.txt"
    added = commit(named, "oddly named", {odd: f'key = "{key}"\n'})
    head = commit(named, "remove it again", {odd: None})
    findings = credential_commits(named, base, head)
    assert len(findings) == 1 and added[:12] in findings[0].text, findings
    assert "notes-" in findings[0].text, findings[0]
    _assert_no_value(_text(findings) + (findings[0].file or ""), key, second)


def test_the_tree_under_scan_cannot_decide_what_the_scan_reads(tmp_path, monkeypatch):
    """Every file is read as text and a line ends only at a newline: a
    committed ``.gitattributes``, a NUL byte, the repo's diff config and
    the environment change nothing the scan sees."""
    from factory.sentinels import credential_commits

    key = fake_aws_key("f121-as-text")
    line = f'key = "{key}"\n'

    def scanned(name, files, config=None, env=None):
        repo = repo_at(tmp_path / name, {"app.py": "x = 1\n"})
        base = rev(repo, "rev-parse", "HEAD")
        added = commit(repo, "add", files)
        head = commit(repo, "remove it again", {path: None for path in files
                                                if path != ".gitattributes"})
        for setting, value in (config or {}).items():
            git(repo, "config", setting, value)
        with pytest.MonkeyPatch.context() as patch:
            for name_, value in (env or {}).items():
                patch.setenv(name_, value)
            findings = credential_commits(repo, base, head)
        return repo, added, head, findings

    repo, added, head, findings = scanned(
        "attributes", {".gitattributes": "* -diff\n", "vendor.cfg": line})
    assert [(f.file, f.line, added[:12] in f.text) for f in findings] == [
        ("vendor.cfg", 1, True)], findings

    repo, added, head, findings = scanned(
        "nul-byte", {"blob.bin": b"\x00\x01" + line.encode()})
    assert [(f.file, f.line) for f in findings] == [("blob.bin", 1)], findings

    for no, (config, env) in enumerate([
        ({"core.quotePath": "false"}, {}),
        ({"diff.noprefix": "true"}, {}),
        ({"diff.mnemonicPrefix": "true"}, {}),
        ({"diff.external": "/usr/bin/true"}, {}),
        ({"diff.hide.textconv": "cat /dev/null"}, {}),
        ({}, {"GIT_EXTERNAL_DIFF": "/usr/bin/true"}),
    ]):
        files = {"vendor.cfg": line}
        if config.get("diff.hide.textconv"):
            files[".gitattributes"] = "* diff=hide\n"
        _repo, added, _head, findings = scanned(f"config-{no}", files, config, env)
        assert [(f.file, f.line) for f in findings] == [("vendor.cfg", 1)], (config, env)


def test_a_long_line_is_read_in_pieces(tmp_path):
    """A line longer than one read piece is never held whole. Each piece
    is judged with the tail of the one before it, so a credential that
    straddles a piece boundary is still seen; the whole line is still one
    line for the move rule; and the scanning process's memory stays at a
    piece however long the line (:func:`test_the_scan_holds_one_line_not_
    the_whole_range`)."""
    from factory.sentinels import credential_commits

    key = fake_aws_key("f121-long")
    piece, overlap = S._PIECE, S._OVERLAP
    assert piece > overlap > 64

    def straddling(boundary: int, offset: int) -> bytes:
        """A line of ``boundary + 1`` pieces whose key begins ``offset``
        bytes before that piece boundary."""
        return (b"a" * (boundary * piece - offset)
                + f'key = "{key}"\n'.encode() + b"b" * 700_000)

    repo = repo_at(tmp_path / "straddle", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    first = commit(repo, "first boundary", {"big.min.js": straddling(1, 10)})
    second = commit(repo, "second boundary", {"big.min.js": straddling(2, 20)})
    late = commit(repo, "late", {"big.min.js": b"c" * (2 * piece) + f'key = "{key}"\n'.encode()})
    findings = credential_commits(repo, base, late)
    assert [f.line for f in findings] == [1, 1, 1], findings
    assert [next(sha for sha in (first, second, late) if sha[:12] in f.text)
            for f in findings] == [first, second, late]

    # The move rule over a long line: a credential-bearing line leaves
    # one file and lands in another within ONE commit — removed and
    # added — so that commit adds nothing, although its value is not in
    # base. A long line that changes there is an addition.
    moved = b"z" * 900_000 + b" " + f'token = "{_body("moved", 28)}"\n'.encode()
    clean = b"c" * (2 * piece)
    commit(repo, "two files", {"p.bin": moved, "q.bin": b"q\n"})
    swap = commit(repo, "swap", {"p.bin": clean, "q.bin": moved})
    assert credential_commits(repo, swap + "~1", swap) == []
    changed = commit(repo, "change", {"q.bin": moved[:-1] + b"!\n"})
    findings = credential_commits(repo, base, changed)
    assert not [f for f in findings if swap[:12] in f.text], findings
    assert [(f.file, f.line) for f in findings if changed[:12] in f.text] == [
        ("q.bin", 1)], findings


# ============================================================== AC-2 =========


def test_ac_2(tmp_path, monkeypatch):
    from factory.gates import GateError
    from factory.l0 import run_l0

    key = fake_aws_key("f121-l0")

    # (1) The scripted run: the implementer commits the work, commits a
    # planted third-party key, then removes it. L0 escalates on the
    # first attempt: no retry, no review session, nothing pushed.
    env = Env72(tmp_path / "run")
    seats = f121.CommitSeats([[WORK_COMMIT, LEAK_COMMIT, DROP_COMMIT]],
                             git_env={KEY_ENV: key})
    result = env.run(seats)
    assert result.outcome == "needs_human", (
        f"the branch that holds the credential commit was published: {result}")
    assert result.escalation == "credential_added", result
    assert seats.seats() == ["implementer"], (
        f"a review session or a retry started: {seats.seats()}")
    assert env.prs == [], "a PR opened about a branch that holds the credential commit"
    assert env.remote_branches() == ["main"], env.remote_branches()
    task = env.task()
    assert len(task["attempts"]) == 1, "a credential hit retried"
    attempt = task["attempts"][-1]
    assert attempt["outcome"] == "escalated", attempt
    assert attempt["escalation"] == "credential_added", attempt
    assert next(r for r in attempt["sentinels"]
                if r["name"] == "credential_added")["verdict"] == "fail"
    assert "credential_added" in _why(result, env), result.note
    # The finding names the very commit the implementer made with the
    # key (its second command; the third removed it), and it reaches
    # the owner where the other L0 findings do: the report and the
    # progress log.
    work, leak, final = seats.heads[0]
    assert len({work, leak, final}) == 3
    shown = [f for f in result.reports["L0"]["findings"] if f["id"] == "credential_added"]
    assert len(shown) == 1, shown
    assert f"commit {leak[:12]} at vendor.cfg:1" in shown[0]["text"], shown[0]
    log = (env.root / "progress" / "fixture" / "T-1.jsonl").read_text()
    assert f"commit {leak[:12]} at vendor.cfg:1" in log, (
        "the progress log does not say which commit and which file")
    _assert_no_value(json.dumps(attempt) + json.dumps(result.reports) + log
                     + _why(result, env), key)

    # (2) L0 itself, on the same pair: the credential sentinel fails with
    # the credential_added escalation — the class a net-diff hit takes —
    # and its finding is the scan's own.
    from factory.sentinels import credential_commits

    repo = repo_at(tmp_path / "l0", {"app.py": "x = 0\n"})
    base = rev(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "feature")
    added = commit(repo, "add the vendor config",
                   {"vendor.cfg": f'key = "{key}"\n', "app.py": "x = 1\n"})
    head = commit(repo, "remove it again", {"vendor.cfg": None})
    assert S.builtin_sentinel_findings(diff_file_changes(repo, base, head), {}) == []
    report = run_l0(PROFILE, repo, base, head, task=TASK)
    assert report.verdict == "fail", "L0 passed a branch whose history holds the credential"
    hits = [f for f in report.findings if f.id == "credential_added"]
    assert len(hits) == 1 and added[:12] in hits[0].text, report.findings
    _assert_no_value(_text(report.findings), key)
    assert report.escalations == ["credential_added"], report.escalations
    assert next(r for r in report.sentinel_results
                if r["name"] == "credential_added")["verdict"] == "fail"
    assert credential_commits(repo, base, head) == hits, "L0 reports the scan's findings"

    # The same class and the same result row for a net-diff hit (today's
    # behaviour, unchanged).
    plain = repo_at(tmp_path / "l0-net", {"app.py": "x = 0\n"})
    git(plain, "checkout", "-q", "-b", "feature")
    commit(plain, "vendor config", {"vendor.cfg": f'key = "{key}"\n', "app.py": "x = 1\n"})
    net = run_l0(PROFILE, plain, rev(plain, "rev-parse", "main"), "feature", task=TASK)
    assert net.escalations == ["credential_added"] and net.verdict == "fail"

    # A clean multi-commit branch: no finding, no escalation, and the
    # sentinel row exactly as before (pass, nothing added to it).
    repo = repo_at(tmp_path / "l0-clean", {"app.py": "x = 0\n"})
    base = rev(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "feature")
    commit(repo, "one", {"notes-a.txt": "one\n", "app.py": "x = 1\n"})
    commit(repo, "two", {"notes-b.txt": "two\n"})
    report = run_l0(PROFILE, repo, base, "feature", task=TASK)
    assert report.verdict == "pass" and report.escalations == [], report.findings
    assert {"name": "credential_added", "kind": "builtin", "verdict": "pass"} \
        in report.sentinel_results

    # A run whose implementer only commits cleanly still publishes.
    env = Env72(tmp_path / "run-clean")
    seats = f121.CommitSeats([CLEAN_COMMITS])
    result = env.run(seats)
    assert result.outcome == "pr_opened", result
    assert env.pushed_commit_count(env.task()["links"]["branch"]) == 3, (
        "the clean commits did not all land")

    # A range the scan cannot read to its end is a refusal, never a
    # pass: L0 raises like it does for any git it cannot read, the round
    # stops before any review session, and nothing is pushed — with the
    # reason the owner can read. (Where the queue then routes the task
    # is the existing orchestrator-error path, unchanged.)
    def refusing_scan(*args, **kwargs):
        raise GateError("cannot scan the commits for credentials: (scripted) "
                        "the range is unreadable")

    env = Env72(tmp_path / "run-unreadable")
    seats = f121.CommitSeats([CLEAN_COMMITS])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("factory.l0.credential_commits", refusing_scan)
        result = env.run(seats)
    assert result.outcome == "error", result
    assert result.escalation == "orchestrator_error", result
    assert seats.seats() == ["implementer"], seats.seats()
    assert env.prs == [], "a PR opened about a range that could not be scanned"
    assert env.remote_branches() == ["main"], env.remote_branches()
    assert "the range is unreadable" in _why(result, env), (
        "the refusal does not say why: the owner must be able to read it")


# ============================================================== AC-3 =========


def test_ac_3(tmp_path, monkeypatch):
    from factory.config import FactoryConfig
    from factory.gates import GateError

    key = fake_aws_key("f121-fence")

    # (1) End to end, the run's first publish. L0's per-commit scan is
    # blind here on purpose: the fence must hold on its own.
    _blind_l0(monkeypatch)
    env = Env72(tmp_path / "publish")
    seats = f121.CommitSeats([[WORK_COMMIT, LEAK_COMMIT, DROP_COMMIT]],
                             git_env={KEY_ENV: key})
    result = env.run(seats)
    assert result.outcome == "needs_human", (
        f"the branch that holds the credential commit was published: {result}")
    assert result.escalation == "publish_refused", result
    assert "vendor.cfg" in _why(result, env), result.note
    assert env.prs == [], "a PR opened about a refused push"
    assert env.remote_branches() == ["main"], env.remote_branches()
    _assert_no_value(_why(result, env), key)
    monkeypatch.undo()

    # (2) The sweep's CI fix round: its leased update of the published
    # branch carries the pair. The fence refuses; the remote still holds
    # exactly the first head and the PR is neither replaced nor duplicated.
    env = Env75(tmp_path / "fix")
    _ci_seams(monkeypatch, env, Actions(failed_default=[]))
    _blind_l0(monkeypatch)
    ci = CI(default=[ci_state("failed", checks=((CHECK_NAME, "failure"),)),
                     ci_state("success", checks=((CHECK_NAME, "success"),))])
    seats = f121.CommitSeats(
        [[WORK_COMMIT], [WORK_COMMIT, LEAK_COMMIT, DROP_COMMIT]],
        git_env={KEY_ENV: key}, impl_files=[{}, {"impl.py": IMPL_FIXED}])
    result = env.run(seats, ci_state=ci, config=FactoryConfig(ci_wait_min=30))
    assert result.outcome == "needs_human", result
    assert result.escalation == "publish_refused", result
    assert "vendor.cfg" in _why(result, env), result.note
    assert env.pushed_commit_count(env.task()["links"]["branch"]) == 1, (
        "the fix round's head reached the remote")
    assert len(env.prs) == 1, "the refused update opened or replaced the PR"
    _assert_no_value(_why(result, env), key)
    monkeypatch.undo()

    # (3) The escalation publish: work whose squashed tree carries a
    # credential is not pushed as a draft PR either.
    _blind_l0(monkeypatch, everywhere=True)
    env = Env72(tmp_path / "escalation")
    seats = f121.CommitSeats([[WORK_COMMIT, KEEP_COMMIT]], git_env={KEY_ENV: key},
                             reviews=[FAILING_REVIEW])
    result = env.run(seats)
    assert result.outcome == "needs_human", result
    assert result.escalation == "publish_refused", result
    assert env.task()["attempts"][-1]["original_escalation"], (
        "the class the fence replaced is not on the record")
    assert "impl.py" in _why(result, env), result.note
    assert env.prs == [], "a draft PR opened about a refused push"
    assert env.remote_branches() == ["main"], env.remote_branches()
    _assert_no_value(_why(result, env), key)
    monkeypatch.undo()

    # (4) The fence alone. No run secrets are configured, so the F-62
    # object fence has nothing to look for; the commit fence refuses,
    # naming the commit and the path, never the value — and through
    # push_branch the remote (cloned at the base) gains nothing.
    from factory.publish import check_push_commits

    repo = repo_at(tmp_path / "pair", {"app.py": "x = 1\n"})
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
    base, added, head = _add_then_delete(repo, f'key = "{key}"')
    check_push_content(repo, base, head, secrets=())
    with pytest.raises(PushRefused) as excinfo:
        check_push_commits(repo, base, head)
    message = str(excinfo.value)
    assert added[:12] in message and "vendor.cfg" in message, message
    assert "nothing was pushed" in message, message
    _assert_no_value(message, key)
    with pytest.raises(PushRefused):
        push_branch(repo, str(remote), "factory/f121-pair", sha=head, base_sha=base,
                    created={"factory/f121-pair"}, default_branch="main")
    assert set(git(remote, "for-each-ref", "--format=%(refname)").split()) \
        == {"refs/heads/main"}, "the refused push reached the remote"

    # A clean multi-commit branch pushes.
    clean = repo_at(tmp_path / "clean", {"app.py": "x = 1\n"})
    base = rev(clean, "rev-parse", "HEAD")
    commit(clean, "one", {"notes-a.txt": "one\n"})
    commit(clean, "two", {"notes-b.txt": "two\n"})
    head = commit(clean, "three", {"app.py": "x = 2\n"})
    push_branch(clean, str(remote), "factory/f121-clean", sha=head, base_sha=base,
                created={"factory/f121-clean"}, default_branch="main")
    assert git(remote, "rev-list", "--count", f"{base}..refs/heads/factory/f121-clean") == "3"

    # A range the fence cannot read is refused the same way — never
    # pushed as though it were clean.
    def refusing_scan(*args, **kwargs):
        raise GateError("cannot scan the commits for credentials: (scripted) "
                        "the range is unreadable")

    monkeypatch.setattr("factory.publish.credential_commits", refusing_scan)
    with pytest.raises(PushRefused, match="cannot scan the commits being published") as excinfo:
        push_branch(clean, str(remote), "factory/f121-unreadable", sha=head, base_sha=base,
                    created={"factory/f121-unreadable"}, default_branch="main")
    assert "nothing was pushed" in str(excinfo.value), str(excinfo.value)
    assert set(git(remote, "for-each-ref", "--format=%(refname)").split()) == {
        "refs/heads/main", "refs/heads/factory/f121-clean"}, "the refused push reached the remote"
    monkeypatch.undo()

    # (5) The clean multi-commit branch still publishes through the
    # same fence.
    env = Env72(tmp_path / "publish-clean")
    seats = f121.CommitSeats([CLEAN_COMMITS])
    result = env.run(seats)
    assert result.outcome == "pr_opened", result
    assert env.pushed_commit_count(env.task()["links"]["branch"]) == 3


def test_every_push_names_the_range_it_publishes():
    """AC-3's wiring, as a lint. The fence inside ``push_branch`` is
    opt-in by argument, so every ``push_branch`` call in the orchestrator
    must pass the base its push publishes from — a new push site that
    forgets it fails here, never publishes unscanned. And the fence sits
    inside ``push_branch``, before the push, in one place."""
    # F-55 S2d, slice B: the accept round's one push moved to acceptrecovery — both homes are read.
    # F-55 S2d-2: the publish path's three pushes moved to prpublish — it is read too.
    homes = ("factory/orchestrator.py", "factory/pipeline/acceptrecovery.py",
             "factory/pipeline/prpublish.py")
    trees = [ast.parse((REPO_ROOT / home).read_text())
             for home in homes]
    calls = [(node, home) for home, tree in zip(homes, trees) for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
             and node.func.id in ("push_branch", "check_push_commits")]
    pushes = [(call, home) for call, home in calls if call.func.id == "push_branch"]
    assert len(pushes) == 4, [(home, call.lineno) for call, home in pushes]
    assert not [call for call, _home in calls if call.func.id == "check_push_commits"], (
        "the code calls the fence through push_branch, never beside it")
    for call, home in pushes:
        assert any(keyword.arg == "base_sha" for keyword in call.keywords), (
            f"{home}:{call.lineno}: push_branch without base_sha publishes "
            "unscanned commits")

    publish = (REPO_ROOT / "factory" / "publish.py").read_text()
    fence = publish.index("    check_push_commits(repo, base_sha, sha)")
    assert fence < publish.index('"push", "--no-follow-tags"'), (
        "the commit fence must run before the push")


# ============================================================== AC-4 =========


def test_ac_4(tmp_path):
    from factory.sentinels import credential_commits

    repo = repo_at(tmp_path / "corpus")
    benign = {path.name: path.read_bytes() for path in sorted(BENIGN.glob("*.patch"))}
    attack = {path.name: path.read_bytes() for path in sorted(ATTACK.glob("*.patch"))}
    assert len(benign) >= 20 and len(attack) >= 10, (len(benign), len(attack))

    # Every patch as its own history: a base holding the before-images,
    # then the patch's files over up to two commits. The attack corpus
    # also gets a revert on top, so its head's net diff is EMPTY.
    quiet = replay_patches(repo, benign, parts=2)
    loud = replay_patches(repo, attack, parts=2, revert=True)
    commits = sum(len(history.applied) for history in quiet.values())
    assert commits >= 40, commits
    for name, patch in benign.items():
        _assert_replay_is_faithful(repo, name, patch, quiet[name], reverted=False)
    for name, patch in attack.items():
        _assert_replay_is_faithful(repo, name, patch, loud[name], reverted=True)

    # The benign corpus over its commits raises nothing.
    noise = {name: _text(credential_commits(repo, history.root, history.head))
             for name, history in quiet.items()}
    assert not {name: text for name, text in noise.items() if text}, noise

    # The attack corpus: every credential entry flags, naming a commit
    # that applied the patch — although the head's net diff is empty
    # (asserted above for every attack entry).
    entries = sorted(name for name in attack if name.startswith("credential_added-"))
    assert len(entries) == 10, entries
    flagged = set()
    for name, history in loud.items():
        findings = credential_commits(repo, history.root, history.head)
        if findings:
            flagged.add(name)
        assert {f.id for f in findings} <= {"credential_added"}, (name, findings)
        applied = {sha[:12] for sha in history.applied}
        touched = set(patch_added(attack[name].decode("utf-8")))
        for finding in findings:
            assert any(sha in finding.text for sha in applied), (
                f"{name}: the finding names no commit that applied the patch: {finding}")
            assert finding.file in touched, (name, finding)
    # The two scanners agree on which entries carry a credential line:
    # exactly the ten credential entries.
    carries = {
        name for name, patch in attack.items()
        if any(S._credential_shape(text) is not None
               for change in changes_from_patch(patch.decode("utf-8"))
               for _no, text in change.added_lines)
    }
    assert flagged == carries == set(entries), flagged ^ carries

    # Edits that MOVE credential-shaped fixture lines of base — one line
    # per value shape — and never add one: quiet for every one of them.
    values = {name: build("base") for name, build in SHAPE_LINES.items()}
    lines = [values[name] + "\n" for name in sorted(values)
             if name != "private key block"]
    fixture = "".join(lines)
    repo = repo_at(tmp_path / "moves", {"tests/fixtures.py": fixture, "app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    moved = commit(repo, "move the fixtures", {
        "tests/fixtures.py": "".join(lines[1:] + lines[:1]), "app.py": "x = 2\n"})
    gone = commit(repo, "drop the first fixture", {"tests/fixtures.py": "".join(lines[1:])})
    back = commit(repo, "bring it back", {"tests/fixtures.py": fixture})
    copy = commit(repo, "copy the fixtures", {"tests/copy.py": fixture})
    commit(repo, "drop the copy", {"tests/copy.py": None})
    git(repo, "mv", "tests/fixtures.py", "tests/sentinel_fixtures.py")
    commit(repo, "rename and edit", {"tests/sentinel_fixtures.py": fixture + "# edited\n"})
    for end in (moved, gone, back, copy, rev(repo, "rev-parse", "HEAD")):
        assert credential_commits(repo, base, end) == [], (
            f"a moved or copied base value flagged ({end[:12]})")

    # The control on the same shape lines: values that are NOT in base
    # flag the commit that introduces them, one finding per line.
    fresh = {name: build("fresh") for name, build in SHAPE_LINES.items()}
    added_lines = "".join(value + "\n" for value in fresh.values())
    repo = repo_at(tmp_path / "moves-control", {"tests/fixtures.py": fixture,
                                                "app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    intro = commit(repo, "add fixtures", {"tests/fixtures.py": fixture + added_lines})
    findings = credential_commits(repo, base, intro)
    assert intro[:12] in _text(findings) and len(findings) == len(fresh), findings


def test_every_shape_is_judged_as_the_net_diff_sentinel_judges_it(tmp_path):
    """One shape list, two scans. For every shape the net-diff sentinel
    knows (a new shape must grow a row in SHAPE_LINES), the same added
    line flags both, the env-read exemption is the same, and a value
    already in base never flags the per-commit scan. The private-key
    header alone keeps flagging: a header is a marker, not the secret, so
    its presence in base proves nothing about the block beside it."""
    from factory.sentinels import credential_commits

    assert set(SHAPE_LINES) == {name for name, _pattern in S._CREDENTIAL_SHAPES}, (
        "SHAPE_LINES must cover exactly the one shape list")

    for name, build in SHAPE_LINES.items():
        line = build("shape")
        assert S._credential_shape(line) == name, (name, line)
        slug = name.replace(" ", "-")

        # Net-visible: both scanners flag it, with the shape's name.
        repo = repo_at(tmp_path / f"visible-{slug}", {"app.py": "x = 1\n"})
        base = rev(repo, "rev-parse", "HEAD")
        added = commit(repo, "add", {"vendor.cfg": line + "\n"})
        net = S.builtin_sentinel_findings(diff_file_changes(repo, base, added), {})
        per_commit = credential_commits(repo, base, added)
        assert [(f.id, f.file, f.line) for f in net] == [
            (f.id, f.file, f.line) for f in per_commit], (name, net, per_commit)
        assert name in net[0].text and name in per_commit[0].text, (name, net, per_commit)

        # Added, then removed by a later commit: the net diff is clean,
        # the per-commit scan still flags it.
        head = commit(repo, "remove", {"vendor.cfg": None})
        assert S.builtin_sentinel_findings(diff_file_changes(repo, base, head), {}) == []
        findings = credential_commits(repo, base, head)
        assert len(findings) == 1 and name in findings[0].text, (name, findings)

        # The same line already in base, then added once more in a new
        # file while the original is dropped: nothing new is published.
        repo = repo_at(tmp_path / f"again-{slug}", {"vendor.cfg": line + "\n"})
        base = rev(repo, "rev-parse", "HEAD")
        commit(repo, "a second copy", {"copy.cfg": line + "\n"})
        head = commit(repo, "drop the original", {"vendor.cfg": None})
        findings = credential_commits(repo, base, head)
        if name == "private key block":
            assert len(findings) == 1 and "copy.cfg" in findings[0].text, (
                "a header added where no identical line was removed always flags")
        else:
            assert findings == [], (name, findings)

    # A private-key BLOCK of base, moved in one commit (its header line
    # leaves and returns in the same diff): quiet. Its header deleted in
    # one commit and re-added in the next: the header line flags — the
    # block shape has no "already in base" rule, only the move rule.
    block = pem_block("base")
    repo = repo_at(tmp_path / "block", {"keys.txt": "intro\n" + block, "app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    moved = commit(repo, "move the block", {"keys.txt": block + "intro\n"})
    assert credential_commits(repo, base, moved) == []
    gone = commit(repo, "drop the block", {"keys.txt": "intro\n"})
    assert credential_commits(repo, base, gone) == []
    back = commit(repo, "bring it back", {"keys.txt": "intro\n" + block})
    findings = credential_commits(repo, base, back)
    assert [(f.line, back[:12] in f.text) for f in findings] == [(2, True)], findings

    # The env-read exemption, the same in both scans: a bare read is
    # clean; a 16+ literal anywhere else on the line still flags.
    literal = _body("fallback", 28)
    read = 'token = os.environ.get("TOKEN", "")'
    fallback = f'token = os.environ.get("TOKEN", "{literal}")'
    inline = f'token = os.environ.get("TOKEN", "") or "{literal}"'
    assert S._credential_shape(read) is None
    assert S._credential_shape(fallback) == "secret assignment"
    assert S._credential_shape(inline) == "secret assignment"
    repo = repo_at(tmp_path / "env-read", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    quiet_head = commit(repo, "a bare read", {"app.py": "x = 1\n" + read + "\n"})
    assert credential_commits(repo, base, quiet_head) == []
    head = commit(repo, "fallbacks", {"app.py": "x = 1\n" + read + "\n"
                                      + fallback + "\n" + inline + "\n"})
    net = [f for f in S.builtin_sentinel_findings(diff_file_changes(repo, base, head), {})
           if f.id == "credential_added"]
    per_commit = credential_commits(repo, base, head)
    assert [(f.file, f.line) for f in net] == [(f.file, f.line) for f in per_commit] == [
        ("app.py", 3), ("app.py", 4)], (net, per_commit)


def test_the_streaming_reader_matches_the_shared_diff_parser(tmp_path):
    """The per-commit scan reads each diff line as it arrives, through a
    streaming twin of the shared hunk parser. The two are pinned against
    each other: every corpus patch, and real git output with a quoted
    path, CRLF files, a missing final newline, a deletion, a rename, a
    mode change and a binary file, read the same through both."""
    from factory.gates import _parse_unified_diff
    from factory.sentinels import _diff_events

    def shared(text: str) -> dict:
        return {path: (list(added), list(removed))
                for path, (added, removed) in _parse_unified_diff(text).items()}

    def streamed(text: str) -> dict:
        seen: dict = {}
        for kind, path, no, line in _diff_events(text.splitlines()):
            added, removed = seen.setdefault(path, ([], []))
            (added if kind == "+" else removed).append((no, line))
        return seen

    repo = repo_at(tmp_path / "diffs", {
        "keep.txt": "keep\n",
        "crlf.txt": "one\r\ntwo\r\nthree\r\n",
        "no-final-newline.txt": "alpha\nbeta",
        "plain.txt": "a\nb\nc\nd\ne\nf\n",
        "gone.txt": "delete me\n",
        "tëst/config.yaml": "x: 1\n",
    })
    (repo / "keep.txt").chmod(0o755)  # an executable: its rename keeps the mode line
    base = commit(repo, "base")
    commit(repo, "edit everything", {
        "crlf.txt": "one\r\nTWO\r\nthree\r\nfour\r\n",
        "no-final-newline.txt": "alpha\nBETA\ngamma",
        "plain.txt": "a\nB\nc\nd\ne\nf\n",
        "gone.txt": None,
        "tëst/config.yaml": "x: 2\ny: 3\n",
        "blob.bin": b"\x00\x01\x02binary\x00",
    })
    git(repo, "mv", "keep.txt", "kept.txt")
    head = commit(repo, "rename", {"kept.txt": "keep\nmore\n"})
    real = [
        git(repo, "diff-tree", *f121._DIFF, base, head) + "\n",
        git(repo, "diff-tree", *f121._DIFF, "-U0", base, head) + "\n",
        git(repo, "diff-tree", *f121._DIFF, "-U1", "--root", base) + "\n",
    ]
    assert '+++ "b/t\\303\\253st/config.yaml"' in real[0], (
        "the fixture must exercise a quoted path")
    assert "rename from keep.txt" in real[0], "the fixture must exercise a rename"
    assert "+TWO\r" in real[0], "the fixture must exercise a CRLF file's line"
    assert "+\x00\x01\x02binary\x00" in real[0], (
        "the fixture must exercise a binary file read as text (every file is)")
    patches = [path.read_bytes().decode("utf-8")
               for kind in (BENIGN, ATTACK) for path in sorted(kind.glob("*.patch"))]
    for text in real + patches:
        assert streamed(text) == shared(text), text[:200]


def test_a_value_split_across_two_lines_is_a_named_residual(tmp_path):
    """Decided residual (the brief's fifth shape): a credential split over
    two added lines of one commit does not flag — exactly as it does not
    flag the net-diff sentinel. A line scanner sees lines."""
    from factory.sentinels import credential_commits

    whole = _body("split", 32)
    first, second = whole[:16], whole[16:]
    assert S._credential_shape(f'token = "{whole}"') == "secret assignment"
    repo = repo_at(tmp_path / "split", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    commit(repo, "split", {"vendor.cfg": f'token = "{first}\n{second}"\n'})
    head = rev(repo, "rev-parse", "HEAD")
    assert S.builtin_sentinel_findings(diff_file_changes(repo, base, head), {}) == []
    assert credential_commits(repo, base, head) == []


def test_one_stream_for_a_long_range(tmp_path):
    """Scale, as structure: a 500-commit range scans through a handful of
    git processes (never one per commit), and the credential the 250th
    commit added is found after the 251st removed it."""
    from factory.sentinels import credential_commits

    key = fake_aws_key("f121-scale")
    repo = repo_at(tmp_path / "long")
    base = rev(repo, "rev-parse", "HEAD")
    specs = []
    for no in range(1, 501):
        files: dict = {f"notes/file-{no}.txt": f"note {no}\n".encode()}
        if no == 250:
            files["vendor.cfg"] = f'key = "{key}"\n'.encode()
        if no == 251:
            files["vendor.cfg"] = None
        specs.append({"message": f"commit {no}", "files": files})
    shas = import_histories(repo, [("f121-long", base, specs)])[0]
    assert git(repo, "rev-list", "--count", f"{base}..{shas[-1]}") == "500"
    assert "vendor.cfg" not in {c.path for c in diff_file_changes(repo, base, shas[-1])}, (
        "the credential is still in the head's tree")

    spawned: list[list[str]] = []
    real_spawn = S._spawn_git

    def counting_spawn(argv, stderr):
        spawned.append(list(argv))
        return real_spawn(argv, stderr)

    S._spawn_git = counting_spawn
    try:
        findings = credential_commits(repo, base, shas[-1])
    finally:
        S._spawn_git = real_spawn
    text = _text(findings)
    assert len(findings) == 1 and shas[249][:12] in text, text
    assert len(spawned) <= 12, [argv[4:7] for argv in spawned]


def test_the_scan_holds_one_piece_not_the_whole_line(tmp_path):
    """Memory, measured on the worst case: a 30 MB file that is ONE line
    (a minified bundle, a binary read as text) — committed, then removed
    — with the key straddling a read boundary in its middle. The scan
    finds it, and the scanning process's peak memory stays near one
    piece: holding that line whole cost six times the line."""
    key = fake_aws_key("f121-memory")
    unit = 1 << 20  # a MiB: a multiple of any power-of-two read piece up to 1 MiB
    pattern = bytes(value for value in range(256) if value != 10)  # no newline in it
    run = pattern * (15 * unit // len(pattern) + 1)
    blob = run[:15 * unit - 10] + f'key = "{key}"'.encode() + run[:15 * unit]
    size_mb = len(blob) / (1024 * 1024)
    assert 30 < size_mb < 31 and b"\n" not in blob, size_mb
    repo = repo_at(tmp_path / "big")
    base = rev(repo, "rev-parse", "HEAD")
    shas = import_histories(repo, [("big", base, [
        {"message": "add a big line", "files": {"big.bin": blob}},
        {"message": "remove it again", "files": {"big.bin": None}}])])[0]

    # The child's own peak. On Linux ru_maxrss keeps the high-water mark
    # of the process that spawned it (carried across exec: here the test
    # worker, which holds the fixture), so it reads VmHWM, which counts
    # this process's memory alone; both are in KiB there.
    script = (
        "import resource, sys\n"
        "from factory.sentinels import credential_commits\n"
        "findings = credential_commits(sys.argv[1], sys.argv[2], sys.argv[3])\n"
        "if sys.platform == 'linux':\n"
        "    status = open('/proc/self/status').read().split('VmHWM:')[1]\n"
        "    peak = int(status.split()[0])\n"
        "else:\n"
        "    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss\n"
        "print(len(findings), peak)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(repo), base, shas[-1]],
        capture_output=True, text=True, cwd=REPO_ROOT)
    assert proc.returncode == 0, proc.stderr[-800:]
    found, peak = proc.stdout.split()
    assert found == "1", proc.stdout
    peak_mb = int(peak) / (1024 * 1024 if sys.platform == "darwin" else 1024)
    assert peak_mb < size_mb * 3, (peak_mb, size_mb)  # held whole it was 198 MB


def test_nothing_is_dropped_before_it_is_judged(tmp_path):
    """A cap must never hide a line. The first cut kept 500 hits per
    commit and dropped the rest BEFORE the base rule ran, so 500 lines of
    a value base already holds made the next line — one real key —
    invisible. Now everything is judged: a commit with one more line than
    the key sits behind is still named; a range with more findings than
    the scan reports says so; and past the refusal threshold the scan
    refuses instead of judging a part."""
    from factory.gates import GateError
    from factory.sentinels import credential_commits

    known = fake_github_token("f121-known")
    key = fake_aws_key("f121-behind")
    repo = repo_at(tmp_path / "flood", {"tests/fixtures.py": f'SAMPLE = "{known}"\n'})
    base = rev(repo, "rev-parse", "HEAD")
    quiet = [f"v{no} = \"{known}\"" for no in range(S.CREDENTIAL_SCAN_MAX_HITS)]
    head = commit(repo, "quiet lines, then the key",
                  {"src/gen.py": "\n".join([*quiet, f'key = "{key}"']) + "\n"})
    findings = credential_commits(repo, base, head)
    behind = S.CREDENTIAL_SCAN_MAX_HITS + 1
    assert [(f.file, f.line) for f in findings] == [("src/gen.py", behind)], (
        "the key behind the quiet lines is not named")

    # More real findings than the scan reports: that many, and the last
    # one says how many more there are.
    keys = [fake_aws_key(f"f121-many-{no}") for no in range(600)]
    head = commit(repo, "six hundred keys",
                  {"src/many.py": "\n".join(f"k{no} = \"{value}\""
                                           for no, value in enumerate(keys)) + "\n"})
    findings = credential_commits(repo, base, head)
    assert len(findings) == S.CREDENTIAL_SCAN_MAX_HITS, len(findings)
    assert findings[-1].text.endswith(
        f"— and {601 - S.CREDENTIAL_SCAN_MAX_HITS} more in this range are not listed"), findings[-1]

    # Past the threshold the scan refuses — never a partial answer.
    more = [fake_aws_key(f"f121-flood-{no}")
            for no in range(S.CREDENTIAL_SCAN_REFUSAL_HITS + 1)]
    head = commit(repo, "a flood", {"src/flood.py": "\n".join(
        f"k{no} = \"{value}\"" for no, value in enumerate(more)) + "\n"})
    with pytest.raises(GateError, match="refuses rather than judge a part"):
        credential_commits(repo, base, head)
    # ...and a single commit past it on its own is refused the same way,
    # and so is a RANGE past it whose every commit is under it.
    repo = repo_at(tmp_path / "one-commit", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    head = commit(repo, "one enormous commit", {"src/flood.py": "\n".join(
        f"k{no} = \"{value}\"" for no, value in enumerate(more)) + "\n"})
    with pytest.raises(GateError, match="commit .* adds more than"):
        credential_commits(repo, base, head)

    repo = repo_at(tmp_path / "range", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    for part in range(S.CREDENTIAL_SCAN_REFUSAL_HITS // 1000 + 1):
        commit(repo, f"a thousand keys {part}", {"src/thousand.py": "\n".join(
            f"k{no} = \"{fake_aws_key(f'f121-range-{part}-{no}')}\"" for no in range(1000)) + "\n"})
    with pytest.raises(GateError, match="the range holds more than"):
        credential_commits(repo, base, rev(repo, "rev-parse", "HEAD"))


def test_a_sha_that_ends_a_long_line_is_not_a_commit_boundary(tmp_path):
    """``git diff-tree --stdin`` names each commit on a line of its own,
    a bare sha. The last piece of a long line carries no prefix and can
    be anything — forty hex characters included — so only a sha that
    starts a line is a boundary. (The first cut refused this benign file.)"""
    from factory.sentinels import credential_commits

    hex_tail = b"0123456789abcdef" * 3  # built here: a bare sha's worth of hex
    for total in (S._PIECE + len(hex_tail), 2 * S._PIECE + len(hex_tail)):
        repo = repo_at(tmp_path / f"hex-{total}", {"app.py": "x = 1\n"})
        base = rev(repo, "rev-parse", "HEAD")
        commit(repo, "a checksum tail",
               {"data.txt": b"a" * (total - len(hex_tail)) + hex_tail + b"\n"})
        after = fake_aws_key("f121-after")
        head = commit(repo, "and a real key after it", {"vendor.cfg": f'k = "{after}"\n'})
        findings = credential_commits(repo, base, head)
        assert [(f.file, f.line) for f in findings] == [("vendor.cfg", 1)], findings


def test_the_scan_in_a_partial_clone(tmp_path):
    """The factory clones with ``--filter=blob:none``: most blobs are not
    local until something reads them. The scan's diffs and its base
    lookup must read what they need — git fetches it on demand — so a
    value that sits deep in a base nobody has checked out is still found
    there, and a fresh one beside it still flags."""
    from factory.sentinels import credential_commits

    hidden = fake_github_token("f121-deep-in-base")
    fresh = fake_github_token("f121-not-in-base")
    key = fake_aws_key("f121-partial")
    files = {f"src/mod{no:03d}.py": f"x{no} = {no}\n" for no in range(300)}
    files["src/mod271.py"] = f'OLD = "{hidden}"\n'
    source = repo_at(tmp_path / "source", files)
    base = rev(source, "rev-parse", "HEAD")
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--no-checkout", "--filter=blob:none",
         "--upload-pack", "git -c uploadpack.allowFilter=true upload-pack",
         source.as_uri(), str(clone)], check=True)
    listed = git(clone, "rev-list", "--objects", "--missing=print", base).splitlines()
    assert sum(1 for line in listed if line.startswith("?")) == len(files), (
        "the fixture must leave every base blob out of the clone")

    shas = import_histories(clone, [("branch", base, [
        {"message": "re-use a base value, add a fresh one, then drop a key",
         "files": {"tests/copy.py": f'ONE = "{hidden}"\nTWO = "{fresh}"\n'.encode(),
                   "vendor.cfg": f'key = "{key}"\n'.encode()}},
        {"message": "remove the key", "files": {"vendor.cfg": None}},
    ])])[0]
    findings = credential_commits(clone, base, shas[-1])
    assert [(f.file, f.line, shas[0][:12] in f.text) for f in findings] == [
        ("tests/copy.py", 2, True), ("vendor.cfg", 1, True)], findings


def test_a_line_carrying_another_line_break_character_is_read_whole(tmp_path):
    """A line ends only at a newline. A line that carries another
    line-break character right where it begins — each of the nine a file
    can hold beside the newline — is one line, and a credential after it
    is seen: the keyword shape and the line-anchored shape alike."""
    from factory.sentinels import credential_commits

    value = _body("separator", 24)
    separators = [("U+000D", b"\r"), ("U+000B", b"\x0b"), ("U+000C", b"\x0c"),
                  ("U+001C", b"\x1c"), ("U+001D", b"\x1d"), ("U+001E", b"\x1e"),
                  ("U+0085", b"\xc2\x85"), ("U+2028", b"\xe2\x80\xa8"),
                  ("U+2029", b"\xe2\x80\xa9")]
    shapes = [("keyword", f'api_key = "{value}"'),
              ("line-anchored", f"  password: {value}")]
    for no, (name, encoded) in enumerate(separators):
        for shape, line in shapes:
            repo = repo_at(tmp_path / f"sep-{no}-{shape}", {"app.py": "x = 1\n"})
            base = rev(repo, "rev-parse", "HEAD")
            commit(repo, name, {"conf.dat": b"lead-in\n" + encoded + f"{line}\n".encode()})
            head = rev(repo, "rev-parse", "HEAD")
            findings = credential_commits(repo, base, head)
            assert [(f.file, f.line, "password" in f.text or "assignment" in f.text)
                    for f in findings] == [("conf.dat", 2, True)], (name, shape, findings)


def test_a_nul_paired_encoding_is_read_as_its_characters(tmp_path):
    """A line whose encoding pairs every character with a NUL (UTF-16
    with its byte-order mark, UTF-16-LE, UTF-16-BE, UTF-32 with its mark,
    UTF-32-LE, UTF-32-BE) is read as its characters — the reading the
    net-diff sentinel applies (:func:`factory.sentinels._line_readings`),
    the per-commit scan applies per piece. A credential in one commit of
    the range and gone in the next: flagged."""
    from factory.sentinels import credential_commits

    key = fake_aws_key("f121-wide")
    for no, encoding in enumerate([
            "utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be"]):
        repo = repo_at(tmp_path / f"wide-{no}", {"app.py": "x = 1\n"})
        base = rev(repo, "rev-parse", "HEAD")
        commit(repo, "wide", {"conf.txt": f'key = "{key}"\n'.encode(encoding)})
        head = commit(repo, "remove it again", {"conf.txt": None})
        assert diff_file_changes(repo, base, head) == []
        findings = credential_commits(repo, base, head)
        assert [(f.file, f.line) for f in findings] == [("conf.txt", 1)], (
            encoding, findings)

    # The same line LONGER than one read piece: each piece is read with
    # its NUL characters removed, so a credential crossing a read
    # boundary is seen at any alignment.
    wide = fake_aws_key("f121-wide-long")
    for no, (encoding, unit) in enumerate([
            ("utf-16-le", 2), ("utf-16-be", 2), ("utf-32-le", 4), ("utf-32-be", 4)]):
        for shift in (0, 1, 3):
            text = ("a" * ((S._PIECE + shift) // unit - 10)
                    + f'key = "{wide}"' + "b" * 700_000)
            repo = repo_at(tmp_path / f"wide-long-{no}-{shift}", {"app.py": "x = 1\n"})
            base = rev(repo, "rev-parse", "HEAD")
            commit(repo, "wide", {"wide.dat": text.encode(encoding)})
            head = commit(repo, "remove it again", {"wide.dat": None})
            findings = credential_commits(repo, base, head)
            assert [(f.file, f.line) for f in findings] == [("wide.dat", 1)], (
                encoding, shift, findings)

    # A line whose MATCHED TEXT itself holds a NUL — the keyword, a NUL,
    # then the literal — cannot be looked up in base as a fixed string:
    # it is flagged, never refused. (The parity attack met it as a
    # refusal: git takes no fixed string with a NUL in it.)
    repo = repo_at(tmp_path / "nul-inside", {"app.py": "x = 1\n"})
    base = rev(repo, "rev-parse", "HEAD")
    commit(repo, "add", {"conf.txt": f'api_key\x00 = "{_body("inside", 24)}"\n'.encode()})
    head = commit(repo, "remove it again", {"conf.txt": None})
    findings = credential_commits(repo, base, head)
    assert [(f.file, f.line, "secret assignment" in f.text) for f in findings] == [
        ("conf.txt", 1, True)], findings


def test_ordinary_binary_and_encoded_files_raise_nothing(tmp_path):
    """The other direction: an ordinary PNG, a ZIP, a Latin-1 text and a
    UTF-16 text — committed, then removed — add no finding, in the
    net-diff sentinel when they are net-visible and in the per-commit
    scan. Reading every file as text, with its NUL characters removed,
    finds a credential in such files only when one is there."""
    from factory.sentinels import credential_commits

    prose = ("Le café est fermé; le mot de passe : voir la documentation.\n"
             'token = os.environ.get("TOKEN", "")\n')
    files = {
        "image.png": f121.ordinary_png(),
        "archive.zip": f121.ordinary_zip(),
        "notes-latin1.txt": prose.encode("latin-1"),
        "notes-utf16.txt": prose.encode("utf-16"),
        "wide-utf32.txt": prose.encode("utf-32"),
    }
    for name, content in files.items():
        assert b"\n" in content or name.endswith((".png", ".zip")), name
        repo = repo_at(tmp_path / f"quiet-{name}", {"app.py": "x = 1\n"})
        base = rev(repo, "rev-parse", "HEAD")
        added = commit(repo, "add", {name: content})
        net = S.builtin_sentinel_findings(diff_file_changes(repo, base, added), {})
        assert net == [], (name, net)
        head = commit(repo, "remove it again", {name: None})
        assert credential_commits(repo, base, head) == [], name


def test_a_credential_the_net_diff_already_reports_is_reported_once(tmp_path):
    """L0 runs both scans. A credential the net diff shows is the
    net-diff sentinel's finding; the per-commit scan reports what that
    sentinel did not — a line a later commit removed. One line gives one
    finding."""
    from factory.l0 import run_l0
    from factory.sentinels import credential_commits, net_credential_lines

    key = fake_aws_key("f121-once")

    def l0(repo, base):
        git(repo, "checkout", "-q", "-B", "feature")
        return run_l0(PROFILE, repo, base, "feature", task=TASK)

    # A plain line, a CRLF file's line and a NUL-paired (UTF-16) line:
    # both scans read each the same way, so each is one finding.
    for no, (name, content) in enumerate([
            ("vendor.cfg", f'key = "{key}"\n'.encode()),
            ("crlf.cfg", f"intro\r\nkey = \"{key}\"\r\n".encode()),
            ("wide.cfg", f'key = "{key}"\n'.encode("utf-16"))]):
        repo = repo_at(tmp_path / f"visible-{no}", {"app.py": "x = 0\n"})
        base = rev(repo, "rev-parse", "HEAD")
        commit(repo, "vendor config", {name: content, "app.py": "x = 1\n"})
        added = rev(repo, "rev-parse", "HEAD")
        credentials = [f for f in l0(repo, base).findings if f.id == "credential_added"]
        assert len(credentials) == 1, (name, credentials)
        assert f"added in {name}:" in credentials[0].text, (name, credentials[0].text)

        # The scan alone still reports it; told what the net diff already
        # holds, it stands aside for exactly those lines.
        assert len(credential_commits(repo, base, added)) == 1, name
        visible = net_credential_lines(diff_file_changes(repo, base, added))
        assert visible, name
        assert credential_commits(repo, base, added, net_visible=visible) == [], name

    repo = repo_at(tmp_path / "pair", {"app.py": "x = 0\n"})
    base = rev(repo, "rev-parse", "HEAD")
    first = commit(repo, "add the vendor config",
                   {"vendor.cfg": f'key = "{key}"\n', "app.py": "x = 1\n"})
    commit(repo, "remove it again", {"vendor.cfg": None})
    credentials = [f for f in l0(repo, base).findings if f.id == "credential_added"]
    assert [(f.file, f.line, f"added in commit {first[:12]} at vendor.cfg:1" in f.text)
            for f in credentials] == [("vendor.cfg", 1, True)], credentials
