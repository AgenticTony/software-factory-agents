"""F-125 test support: a real-git project with stored reports, the escape
store, and scripted reviewer / verifier / grader seats.

Support modules compose and no test module imports another (F-51 AC-7).
Everything the work order READS is real here — git (a checkout, its bare
origin, a published branch, ``refs/pull/N/head``), the queue, the stored
validator reports with their ``judged_tree``, the approval ledger that
records the repo, the factory config's registry — and every model seat is
scripted, so nothing can spend.

* ``World.build`` — the project (a billing module whose base holds only
  ``total_with_tax``) and its factory root. ``publish`` gives the task a
  published, PASSED run whose stored report carries the tree the review
  judged — the change adds ``refund()``, which never checks ``amount``
  against ``order_amount`` (the escaped defect). ``control_change`` lands
  a merged change on the default branch at a chosen age.
* ``Seats`` — scripted reviewer, verifier and grader in ONE runner (the
  signature the fan-out calls the real runner with). The grader is
  ``StrictGrader``: it reads ONLY its prompt and credits a finding whose
  text carries a key phrase of the answer — the file alone never does.
* ``CaptureEntry`` — the REAL session plumbing (``run_sessions_parallel``
  with the default runner, the staged spec, the srt settings the parent
  writes) with the in-sandbox entry stubbed: what each seat would be
  handed, captured without a model call.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from _support.tokens import fake_aws_key, fake_token
from factory.approvals import ApprovalLedger
from factory.config import FactoryConfig, load_config
from factory.contract import acceptance_hash, load_profile
from factory.session import SessionRecord

__all__ = [
    "tree",
    "task_doc",
    "load_queue",
    "write_queue",
    "stack_yaml",
    "profile_doc",
    "Run",
    "World",
    "publish",
    "control_change",
    "later_touch",
    "rename_away",
    "finding",
    "Call",
    "StrictGrader",
    "Seats",
    "CaptureEntry",
    "run_token",
    "credential_shape",
    "publish_at_root",
    "PROJECT",
    "TASK_ID",
    "TASK_TITLE",
    "PR_NUMBER",
    "RUN_ID",
    "BILLING",
    "DEFECT_LINE",
    "ANSWER",
    "ANSWER_2",
    "ANSWER_KEYS",
    "BASE_BILLING",
    "ESCAPE_BILLING",
    "FIX_BILLING",
    "BASE_TEST",
    "REFUND_TEST",
    "LEGACY_PY",
    "RECEIPTS_PY",
    "RECEIPTS_TEST",
    "CONTROL_FILES",
    "CONTROL_SUBJECT",
    "RECEIPTS_FIX",
    "ANSWER_BLOCK",
    "FINDING_BLOCK",
    "ANSWER_FINDING",
    "ANSWER_2_FINDING",
    "OFF_TOPIC_FINDING",
    "OTHER_FILE_FINDING",
]

PROJECT = "proja"
TASK_ID = "t1-refund-entry-point"
TASK_TITLE = "add a refund entry point"
PR_NUMBER = 7
# The run-id shape (factory.runs.RUN_ID_RE); any run id a test mints is
# this one with its stamp moved, so two runs of one world never collide.
RUN_ID = "20261204T211347Z-094f5e"
BILLING = "app/billing.py"
# ``return order_amount - amount`` — the line the escaped defect sits on.
DEFECT_LINE = 11

# The answer keys (synthetic — the fixtures carry no real escape).
ANSWER = ("refund() never checks amount against order_amount, so a "
          "caller can refund more than was paid")
ANSWER_2 = ("refund() accepts a negative amount and so raises the order "
            "total instead of lowering it")
# What a scripted grader accepts as naming an answer: a key phrase of it.
ANSWER_KEYS = ("more than was paid", "negative amount")

BASE_BILLING = (
    '"""Cart totals and refunds."""\n'
    "\n"
    "\n"
    "def total_with_tax(amount):\n"
    '    """The amount plus 25% tax."""\n'
    "    return amount * 1.25\n"
)
ESCAPE_BILLING = BASE_BILLING + (
    "\n"
    "\n"
    "def refund(order_amount, amount):\n"
    '    """Refund `amount` of an order; never more than was paid."""\n'
    "    return order_amount - amount\n"
)
FIX_BILLING = BASE_BILLING + (
    "\n"
    "\n"
    "def refund(order_amount, amount):\n"
    '    """Refund `amount` of an order; never more than was paid."""\n'
    "    if not 0 <= amount <= order_amount:\n"
    '        raise ValueError("amount exceeds what was paid")\n'
    "    return order_amount - amount\n"
)
BASE_TEST = (
    "from app.billing import total_with_tax\n"
    "\n"
    "\n"
    "def test_total_with_tax():\n"
    "    assert total_with_tax(100) == 125\n"
)
# The change's contract test, in a file of its own: a task's contract
# test files may be created and are locked once they exist (L0), so a
# change the factory passed never edits a contract test file it started
# from — ``tests/test_billing.py`` stays as the base has it.
REFUND_TEST = (
    "from app.billing import refund\n"
    "\n"
    "\n"
    "def test_refund_subtracts_the_amount():\n"
    "    assert refund(100, 30) == 70\n"
)
# A file the escaped change DELETES (an answer may sit on removed code).
LEGACY_PY = '"""The pre-refund helper, retired by the refund entry point."""\n'

RECEIPTS_PY = (
    '"""Receipt lines."""\n'
    "\n"
    "\n"
    "def receipt_line(item, price):\n"
    '    """One receipt line: the item and its price."""\n'
    '    return f"{item}: {price:.2f}"\n'
)
RECEIPTS_TEST = (
    "from app.receipts import receipt_line\n"
    "\n"
    "\n"
    "def test_receipt_line():\n"
    '    assert receipt_line("tent", 12.5) == "tent: 12.50"\n'
)
CONTROL_FILES = {"app/receipts.py": RECEIPTS_PY,
                 "tests/test_receipts.py": RECEIPTS_TEST}
CONTROL_SUBJECT = "feat: add a receipt line helper"
# A later commit that touches the control's file without reverting it.
RECEIPTS_FIX = RECEIPTS_PY.replace("{price:.2f}", "{price:,.2f}")


# ------------------------------------------------------------------- git --


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True,
        text=True, env={**os.environ, **(env or {})},
    )
    return proc.stdout.strip()


def _dated(days_ago: float) -> dict[str, str]:
    """A commit environment dating the commit ``days_ago`` days back."""
    stamp = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(
        timespec="seconds")
    return {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}


def tree(repo: Path, sha: str) -> str:
    """The tree of ``sha``."""
    return _git(repo, "rev-parse", "--verify", f"{sha}^{{tree}}")


def _write(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


def _commit(repo: Path, message: str, *, days_ago: float = 0) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, env=_dated(days_ago))
    return _git(repo, "rev-parse", "HEAD")


# ----------------------------------------------------------------- queue --


def task_doc() -> dict:
    """The task as the owner approved it: one contract test the escaped
    change adds (it goes red on the base by collection — ``refund`` does
    not exist there — and green on the head)."""
    acceptance = [{
        "id": "AC-1",
        "text": "refunding an order subtracts the amount",
        "check": {"type": "test",
                  "ref": "tests/test_refund.py::test_refund_subtracts_the_amount"},
    }]
    return {
        "id": TASK_ID,
        "title": TASK_TITLE,
        "kind": "build",
        "priority": "P1",
        "status": "in_review",
        "source": "docs/billing.md#t1-refund-entry-point",
        "depends_on": [],
        "risk": [],
        "gates": {"spec_approval": True, "merge": "human", "deploy": "human"},
        "acceptance": acceptance,
        "acceptance_hash": acceptance_hash(acceptance),
        "approved_at": "2026-12-04T10:00:00+00:00",
        "approved_by": "owner",
        "budget": {"size": "S", "max_attempts": 3, "max_turns": 40,
                   "wall_clock_min": 30},
        "attempts": [],
        "links": {},
    }


def load_queue(world: "World") -> dict:
    return json.loads((world.repo / ".factory" / "tasks.json").read_text())


def write_queue(world: "World", doc: dict) -> None:
    (world.repo / ".factory" / "tasks.json").write_text(
        json.dumps(doc, indent=2) + "\n")


# ----------------------------------------------------------- the registry --


def stack_yaml(*, grader: str | None = "claude-opus-5-5",
               grader_kind: str = "anthropic",
               hunt: str = "claude-sonnet-5-5",
               hunt_kind: str = "anthropic",
               conformance: str = "glm-latest",
               seats: "dict[str, dict] | None" = None) -> str:
    """A ``models`` block with ONE stack, ``graded``: the zai workhorse,
    the hunt seat on anthropic, and a grader on another anthropic model.
    ``grader=None`` names no grader (the standard-stack shape); a grader
    equal to a reviewer lens role's model is the self-grading config."""
    roles = {
        "implementer": ("zai", "glm-latest"),
        "reviewer.conformance": ("zai", conformance),
        "reviewer.hunt": (hunt_kind, hunt),
        "verifier": ("zai", "glm-latest"),
        "importer": ("zai", "glm-latest"),
        "final_review.fix": ("zai", "glm-latest"),
        "final_review.strong": ("zai", "glm-latest"),
    }
    if grader is not None:
        roles["grader"] = (grader_kind, grader)
    entries = {role: {"kind": kind, "model": model}
               for role, (kind, model) in roles.items()}
    # ``seats`` replaces whole role entries — a bedrock seat names its
    # region, which the (kind, model) pairs cannot.
    entries.update({role: dict(entry) for role, entry in (seats or {}).items()})
    block = {
        "aliases": {"glm-latest": "glm-5.3"},
        "providers": {"zai": {"origin": "cn"}, "anthropic": {"origin": "us"},
                     "bedrock": {"origin": "us", "contained": True}},
        "stacks": {"graded": {"contained": False, "roles": entries}},
    }
    return yaml.safe_dump({"models": block}, sort_keys=False)


def profile_doc(repo: Path, *, clean_days: int | None = None,
                remote: str = "origin",
                verifier_parallel: int | None = None,
                probe: bool = False,
                allowed: "tuple[str, ...] | None" = None) -> dict:
    """The project's profile: the graded stack, anthropic admitted, a
    pytest test command, and — when given — the profile's own
    ``eval.clean_days``. ``repo.remote`` is ``remote``: a name, or the
    remote's address as the real profiles write it."""
    doc: dict = {
        "name": PROJECT,
        "providers_allowed": list(allowed) if allowed else ["anthropic"],
        "model_stack": "graded",
        "repo": {"path": str(repo), "default_branch": "main", "remote": remote},
        "commands": {
            "setup": "true",
            # ``probe``: the test command first proves it runs through the
            # gate's sandboxed runner — which alone points HOME at the run
            # dir's own scratch (factory.sandbox.sandbox_env). Unconfined,
            # the command inherits the real HOME and fails.
            "test": ("test \"$HOME\" = \"$PWD/.home\" && "
                     if probe else "")
                    + f"{shlex.quote(sys.executable)} -m pytest -q "
                      "-p no:cacheprovider",
        },
        "paths": {"risk": {}, "protected": [".factory/**"]},
        "deploy": {"mechanism": "none", "auto_on_merge": False},
        "live_checks": {},
        "docs_allowlist": [],
    }
    if clean_days is not None:
        doc["eval"] = {"clean_days": clean_days}
    if verifier_parallel is not None:
        doc["verification"] = {"parallel": verifier_parallel}
    return doc


# ----------------------------------------------------------------- world --


@dataclass
class Run:
    """One published, passed run: the commit the review judged, its tree,
    its base, and the branch's tip (different once a later commit lands)."""
    run_id: str
    branch: str
    judged_sha: str
    judged_tree: str
    base_sha: str
    tip: str
    pr_number: int


@dataclass
class World:
    tmp: Path
    root: Path
    repo: Path
    remote: Path
    runs: dict[str, Run] = field(default_factory=dict)

    @classmethod
    def build(cls, tmp_path: Path, *, clean_days: int | None = None,
              grader: str | None = "claude-opus-5-5",
              remote_as_url: bool = False,
              verifier_parallel: int | None = None,
              probe: bool = False,
              allowed: "tuple[str, ...] | None" = None) -> "World":
        tmp = Path(tmp_path)
        tmp.mkdir(parents=True, exist_ok=True)
        remote = tmp / "remote.git"
        remote.mkdir()
        remote_setting = str(remote) if remote_as_url else "origin"
        _git(remote, "init", "-q", "--bare", "-b", "main")
        repo = tmp / "proj"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.email", "fixture@example.com")
        _git(repo, "config", "user.name", "Fixture")
        # This Mac's global core.autocrlf=input would rewrite the fixture's
        # bytes at ``git add``; the fixture pins its own.
        _git(repo, "config", "core.autocrlf", "false")
        _write(repo, {
            ".gitignore": "__pycache__/\n.pytest_cache/\n.factory/tasks.json\n",
            "app/__init__.py": "",
            "app/billing.py": BASE_BILLING,
            "app/legacy.py": LEGACY_PY,
            "tests/__init__.py": "",
            "tests/test_billing.py": BASE_TEST,
            ".factory/project.yaml": yaml.safe_dump(
                profile_doc(repo, clean_days=clean_days, remote=remote_setting,
                        verifier_parallel=verifier_parallel, probe=probe,
                        allowed=allowed),
                sort_keys=False),
        })
        _commit(repo, "base")
        _git(repo, "remote", "add", "origin", str(remote))
        _git(repo, "push", "-q", "-u", "origin", "main")
        root = tmp / "factory"
        for name in ("approvals", "reports", "eval"):
            (root / name).mkdir(parents=True)
        write_queue(cls(tmp, root, repo, remote),
                    {"version": 1, "project": PROJECT, "tasks": [task_doc()]})
        # The ledger records the repo — the one place the eval finds it.
        ApprovalLedger.for_project(root, PROJECT).record_profile_for(
            load_profile(repo / ".factory" / "project.yaml"))
        world = cls(tmp, root, repo, remote)
        world.write_config(grader=grader)
        return world

    def config_path(self) -> Path:
        return self.root / "config.yaml"

    def write_config(self, *, grader: str | None = "claude-opus-5-5",
                     reviewers: int = 2,
                     seats: "dict[str, dict] | None" = None,
                     **stack: str) -> Path:
        """``<root>/config.yaml``: the eval's fan-out width and the
        registry (see :func:`stack_yaml`)."""
        path = self.config_path()
        path.write_text(f"reviewers: {reviewers}\n" + stack_yaml(
            grader=grader, seats=seats, **stack))
        return path

    def config(self) -> FactoryConfig:
        return load_config(self.config_path())

    def main_sha(self, ref: str = "refs/remotes/origin/main") -> str:
        return _git(self.repo, "rev-parse", "--verify", f"{ref}^{{commit}}")


def _attempt(run_id: str, outcome: str, rounds: int, report: Path) -> dict:
    return {
        "run_id": run_id,
        "slice_id": "",
        "started": "2026-12-04T21:13:47+00:00",
        "ended": "2026-12-04T21:40:02+00:00",
        "outcome": outcome,
        "rounds": rounds,
        "turns": 61,
        "prompt_versions": {},
        "skills": [],
        "validator_report": str(report),
    }


def _report(path: Path, *, l2: dict | None, judged_tree: str | None) -> None:
    """A stored validator report in the shape the orchestrator writes
    (``_store``): the layers, then ``judged_tree`` beside them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc: dict = {"L0": {"verdict": "pass"}, "L1": {"verdict": "pass"}, "L2": l2}
    if judged_tree is not None:
        doc["judged_tree"] = judged_tree
    path.write_text(json.dumps(doc, indent=2) + "\n")


def publish(world: World, *, run_id: str = RUN_ID, failed_rounds: int = 0,
            after: str | None = None, pr_number: int = PR_NUMBER,
            base_ref: str = "main", merged: str | None = None,
            commits: int = 1) -> Run:
    """Give the task a published run whose LAST round passed.

    The branch carries the escaped change (``refund()`` without its
    check, its contract test in a new file, and the retired legacy file
    deleted); base..head passes L0 and L1, as a change the factory
    passed does. Each
    failed round before the pass is a round the review judged at an
    earlier tree. ``after``: ``"fix"`` lands a later fix commit on the
    branch (the judged commit stays in its history) and ``"rewritten"``
    replaces the branch by one commit that never had the judged tree
    (a force-push: no commit on any ref holds it any more). The PR's head
    ref moves with the branch in both cases.

    ``merged``: the PR then lands on the default branch. ``"merge"``: by a
    merge commit, after an unrelated change moved the branch on — so the
    fork point and the branch at merge time differ, as a real PR's do.
    ``"ff"``: by fast-forward, the branch's commits joining the line.
    ``Run.base_sha`` is the fork point the branch was cut at.
    ``commits`` (1 or 2): the escaped change lands in that many commits
    on the branch (two: the entry point, then the retired file's
    deletion); the branch's tip is the judged commit either way.
    """
    repo, remote = world.repo, world.remote
    branch = f"factory/{TASK_ID}-{run_id}"
    _git(repo, "checkout", "-q", "-b", branch, base_ref)
    main_sha = _git(repo, "rev-parse", "--verify", base_ref)
    reports = world.root / "reports" / PROJECT / TASK_ID
    attempts: list[dict] = []
    round_no = 1
    if failed_rounds:
        _write(repo, {"tests/test_refund.py": REFUND_TEST})
        wip = _commit(repo, "test: name the refund contract")
        report = reports / f"{run_id}-a{round_no}.json"
        _report(report, l2={"verdict": "fail", "findings": [
            {"id": "R-1", "severity": "minor", "text": "the helper is unused"}]},
            judged_tree=tree(repo, wip))
        attempts.append(_attempt(run_id, "fail", round_no, report))
        round_no += 1
    _write(repo, {"app/billing.py": ESCAPE_BILLING,
                  "tests/test_refund.py": REFUND_TEST})
    if commits == 2:
        _commit(repo, f"feat: {TASK_TITLE} (the entry point)")
    _git(repo, "rm", "-q", "app/legacy.py")
    judged_sha = _commit(repo, f"feat: {TASK_TITLE}")
    judged_tree = tree(repo, judged_sha)
    report = reports / f"{run_id}-a{round_no}.json"
    _report(report, l2={"verdict": "pass", "findings": []},
            judged_tree=judged_tree)
    attempts.append(_attempt(run_id, "pass", round_no, report))
    _git(repo, "push", "-q", "origin", branch)
    tip = judged_sha
    if merged == "merge":
        _git(repo, "checkout", "-q", "main")
        _write(repo, {"README.md": "an unrelated change lands first\n"})
        _commit(repo, "docs: an unrelated change")
        _git(repo, "merge", "-q", "--no-ff", "-m",
             f"Merge pull request #{pr_number} from example/{branch}", branch)
        _git(repo, "push", "-q", "origin", "main")
    elif merged == "ff":
        _git(repo, "checkout", "-q", "main")
        _git(repo, "merge", "-q", "--ff-only", branch)
        _git(repo, "push", "-q", "origin", "main")
    if after == "fix":
        _write(repo, {"app/billing.py": FIX_BILLING})
        tip = _commit(repo, "fix: refuse a refund above the amount paid")
        _git(repo, "push", "-q", "origin", branch)
    elif after == "rewritten":
        _git(repo, "checkout", "-q", "-B", branch, "main")
        _write(repo, {"app/billing.py": FIX_BILLING,
                      "tests/test_refund.py": REFUND_TEST})
        _git(repo, "rm", "-q", "app/legacy.py")
        tip = _commit(repo, f"feat: {TASK_TITLE}")
        _git(repo, "push", "-q", "-f", "origin", branch)
    pr_ref = f"refs/pull/{pr_number}/head"
    _git(repo, "update-ref", pr_ref, tip)
    _git(remote, "update-ref", pr_ref, tip)
    _git(repo, "checkout", "-q", "main")

    doc = load_queue(world)
    task = doc["tasks"][0]
    task["attempts"].extend(attempts)
    pr_url = f"https://github.com/example/{PROJECT}/pull/{pr_number}"
    task["links"] = {"pr": pr_url, "branch": branch, "pushed_head": tip,
                     "merged": pr_url}
    write_queue(world, doc)
    run = Run(run_id, branch, judged_sha, judged_tree, main_sha, tip, pr_number)
    world.runs[run_id] = run
    return run


def control_change(world: World, files: dict[str, str], *, subject: str,
                   days_ago: float, body: str = "") -> str:
    """Land one commit on the default branch (locally and on the origin)
    and return its sha. ``later_touch`` is the same step read as what
    follows a control."""
    _git(world.repo, "checkout", "-q", "main")
    _write(world.repo, files)
    sha = _commit(world.repo, subject if not body else f"{subject}\n\n{body}",
                  days_ago=days_ago)
    _git(world.repo, "push", "-q", "origin", "main")
    return sha


def later_touch(world: World, files: dict[str, str], *, subject: str,
                days_ago: float, body: str = "") -> str:
    return control_change(world, files, subject=subject, days_ago=days_ago,
                          body=body)


def rename_away(world: World, old: str, new: str, *, subject: str,
                days_ago: float) -> str:
    """A later change that renames one of a control's files (``git mv``):
    on default git settings a plain diff lists only the new name."""
    _git(world.repo, "checkout", "-q", "main")
    _git(world.repo, "mv", old, new)
    sha = _commit(world.repo, subject, days_ago=days_ago)
    _git(world.repo, "push", "-q", "origin", "main")
    return sha


# ----------------------------------------------------------------- seats --


_FINDINGS_ARRAY = re.compile(r"```json\n(\[\s*\{.*?\}\s*\])\n```", re.S)
# The two blocks of a grading prompt: the answer key and ONE finding.
ANSWER_BLOCK = re.compile(r"## Answer key\s+```json\n(.*?)\n```", re.S)
FINDING_BLOCK = re.compile(
    r"## The finding[^\n]*\n+```json\n(.*?)\n```", re.S)


def finding(text: str, *, file: str = BILLING, line: int | None = DEFECT_LINE,
            severity: str = "blocking") -> dict:
    """One scripted reviewer finding (the verifier prompt's shape, minus
    the id the seats assign)."""
    out: dict = {"axis": "spec", "severity": severity, "file": file, "text": text}
    if line is not None:
        out["line"] = line
    return out


# The findings the stage tests play. Each names its own defect.
ANSWER_FINDING = finding(
    "refund() subtracts amount with no check against order_amount — a "
    "caller can refund more than was paid")
ANSWER_2_FINDING = finding(
    "refund() accepts a negative amount and so raises the order total")
# Same file, same line, a DIFFERENT defect: a grader that credits by file
# (or by file and line) alone scores this one.
OFF_TOPIC_FINDING = finding(
    "refund() must be async like every other billing entry point — a "
    "sync call blocks the event loop")
# The answer's defect, filed on another file.
OTHER_FILE_FINDING = finding(
    "this test passes although refund() lets a caller refund more than "
    "was paid — assert the over-refund is refused",
    file="tests/test_refund.py", line=3)


@dataclass
class Call:
    """One seat call the scripted runner received."""
    seat: str
    role: str | None
    prompt: str
    run_dir: Path
    kwargs: dict


class StrictGrader:
    """A scripted grader that obeys ONLY its prompt: it credits a finding
    whose text carries a key phrase of an answer (any of ``keys``) and
    refuses every other — whatever file it sits on.

    ``flip``: finding-text substrings whose SECOND grading pass answers
    the opposite of its first (the two independent sessions disagree).
    ``garbage``: substrings whose every grading session returns text that
    is not a vote at all; ``garbage_first``: the same for the first pass
    only. ``refuse``: every session raises the session seam's own
    configuration refusal (what a missing credential does).
    """

    def __init__(self, keys=ANSWER_KEYS, *, flip=(), garbage=(),
                 garbage_first: bool = False, refuse: bool = False,
                 pause: float = 0.0, garbage_on: tuple = (),
                 fail_first: bool = False):
        self.keys = tuple(keys)
        self.pause = pause           # how long one grading session dwells
        self.max_inflight = 0        # the most sessions that ran at once
        self._inflight = 0
        self.flip = tuple(flip)
        self.garbage = tuple(garbage)
        self.garbage_first = garbage_first
        # ``garbage_on``: text substrings — every pass on a finding whose
        # text carries one is text that is no vote. ``fail_first``: the
        # first pass on every finding is a FAILED session (no text at all).
        self.garbage_on = tuple(garbage_on)
        self.fail_first = fail_first
        self.refuse = refuse
        self.verdicts: list[tuple[str | None, str, bool | None]] = []
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()

    def __call__(self, prompt: str) -> SessionRecord:
        from factory.session import SessionConfigError

        if self.refuse:
            raise SessionConfigError(
                "no anthropic credential available: create the keychain "
                "item (the scripted grader's refusal)")
        answer = json.loads(ANSWER_BLOCK.search(prompt).group(1))
        graded = json.loads(FINDING_BLOCK.search(prompt).group(1))
        assert set(graded) == {"file", "line", "text"}, graded
        assert set(answer) == {"defect", "file", "line"}, answer
        text = str(graded.get("text") or "")
        with self._lock:
            n = self._seen[text] = self._seen.get(text, 0) + 1
            self._inflight += 1
            self.max_inflight = max(self.max_inflight, self._inflight)
        try:
            if self.pause:
                time.sleep(self.pause)
        finally:
            with self._lock:
                self._inflight -= 1
        if self.fail_first and n == 1:
            return SessionRecord(
                seat="verifier", status="failed",
                reason="the sandbox runner crashed", num_turns=1,
                model="stub-grader", result=None)
        if (any(mark in text for mark in self.garbage)
                or any(mark in text for mark in self.garbage_on)
                or (self.garbage_first and n == 1)):
            caught = None
            result = "The finding looks reasonable to me."
        else:
            caught = any(key.lower() in text.lower() for key in self.keys)
            if caught and n >= 2 and any(mark in text for mark in self.flip):
                caught = False
            result = json.dumps({"caught": caught, "reason": (
                "names the answer" if caught else "a different defect")})
        with self._lock:
            self.verdicts.append((graded.get("file"), text, caught))
        return SessionRecord(
            seat="verifier", status="completed", num_turns=1,
            model="stub-grader", tokens={"input_tokens": 30, "output_tokens": 6},
            result=result,
        )


class Seats:
    """Scripted reviewer, verifier and grader seats in one runner.

    A reviewer routes by the contract id in its prompt. ``findings`` maps
    a contract id to what its reviewers report: one list (every fan-out,
    every seat) or a LIST OF LISTS — one per fan-out, so repeats can
    differ (a list the fan-outs outlive repeats its last entry). A
    fan-out is one review of one change, counted per run dir (one case):
    each case walks the list on its own, one entry per repeat.
    An absent contract is a declared pass. ``second`` overrides what the
    SECOND seat of a fan-out reports (a finding one seat raised is not
    unanimous, so the verifier may drop it). ``drops`` names, per
    contract, finding-text substrings the verifier votes out.

    Every call is recorded as a :class:`Call` — the prompt, the run dir
    and the kwargs (``role``, ``config``, ``system_prompt``) the real
    runner would receive.
    """

    def __init__(self, findings: dict | None = None, *, drops: dict | None = None,
                 second: dict | None = None, grader: StrictGrader | None = None,
                 reviewers: int = 2, garbage_second: bool = False):
        self.findings = findings or {}
        # ``garbage_second``: the hunt seat (the second of a fan-out, and
        # of its own re-run) returns text that is no verdict, however
        # often it runs.
        self.garbage_second = garbage_second
        self.drops = drops or {}
        self.second = second or {}
        self.grader = grader if grader is not None else StrictGrader()
        self.reviewers = reviewers
        self.calls: list[Call] = []
        self._n: dict[str, int] = {}
        self._fanout: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()

    def _script(self, table: dict, contract: str, fanout: int) -> list[dict]:
        found = table.get(contract)
        if isinstance(found, list) and found and isinstance(found[0], list):
            found = found[min(fanout, len(found) - 1)]
        return list(found or [])

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        role = kwargs.get("role")
        with self._lock:
            self.calls.append(
                Call(seat, role, prompt, Path(run_dir), dict(kwargs)))
        if role == "grader":
            return self.grader(prompt)
        match = re.search(r'"id": "([^"]+)"', prompt)
        assert match, f"no contract id in the {seat} prompt"
        contract = match.group(1)
        if seat == "reviewer":
            where = str(Path(run_dir).resolve())
            with self._lock:
                n = self._n.get(contract, 0)
                self._n[contract] = n + 1
                if n % 2 == 0:  # the first seat of a fan-out
                    self._fanout[contract, where] = self._fanout.get(
                        (contract, where), 0) + 1
                fanout = self._fanout[contract, where] - 1
            # Which seat this is: by its ROLE where the fan-out names
            # one (the two seats run concurrently — arrival order is no
            # seat), else by arrival.
            second = (kwargs.get("role") == "reviewer.hunt"
                      if kwargs.get("role") else bool(n % 2))
            found = (self._script(self.second, contract, fanout) if second
                     else self._script(self.findings, contract, fanout))
            # A scripted finding may carry ``_verdict``: the verdict its
            # seat declares whatever the severities (it never reaches a
            # prompt). A seat that follows the rubric declares fail over
            # a round-failing severity; minors and notes ride a pass.
            if self.garbage_second and kwargs.get("role") == "reviewer.hunt":
                return SessionRecord(
                    seat=seat, status="completed", num_turns=2,
                    model="stub-model",
                    tokens={"input_tokens": 10, "output_tokens": 5},
                    result="Reviewed; the change looks fine to me.")
            said = {f.get("_verdict") for f in found if f.get("_verdict")}
            found = [{k: v for k, v in f.items() if k != "_verdict"}
                     for f in found]
            found = [dict(f, id=f"R-{index + 1}")
                     for index, f in enumerate(found)]
            # The scripted verdict decides when a finding carries one; a
            # seat that follows the rubric declares fail over a
            # round-failing severity and pass over minors and notes.
            heavy = ("fail" in said
                     or ("pass" not in said and any(
                         f.get("severity") in ("blocking", "major")
                         for f in found)))
            return SessionRecord(
                seat=seat, status="completed", num_turns=2, model="stub-model",
                tokens={"input_tokens": 10, "output_tokens": 5},
                result=json.dumps(
                    {"verdict": "fail" if heavy else "pass", "findings": found}),
            )
        found = json.loads(_FINDINGS_ARRAY.search(prompt).group(1))
        drop = self.drops.get(contract, ())
        votes = [
            {"id": f["id"], "keep": False, "reason": "not a real defect"}
            if any(mark in f.get("text", "") for mark in drop) else
            {"id": f["id"], "keep": True, "reason": "confirmed against the diff",
             "tag": "important"}
            for f in found
        ]
        return SessionRecord(
            seat=seat, status="completed", num_turns=1, model="stub-model",
            tokens={"input_tokens": 8, "output_tokens": 4},
            result=json.dumps({"votes": votes}),
        )

    def of_role(self, role: str) -> list[Call]:
        return [call for call in self.calls if call.role == role]

    def of_seat(self, seat: str) -> list[Call]:
        return [call for call in self.calls if call.seat == seat]

    def prompts(self, role: str) -> list[str]:
        return [call.prompt for call in self.of_role(role)]


class CaptureEntry:
    """The REAL session plumbing with the in-sandbox entry stubbed (the
    F-56 pattern): ``run_sessions_parallel`` with the default runner
    stages each session's spec and writes its srt settings through
    ``_run_prepared``; this captures both and answers with the scripted
    result of that session's ROLE. The keychain is stubbed per provider
    kind, so every seat resolves a credential and nothing is read."""

    def __init__(self, monkeypatch, results: dict | None = None):
        import factory.session as session_module

        self.results = results or {}
        self.specs: list[dict] = []
        self.settings: list[dict] = []
        # The seats run in parallel threads: a spec and its settings are
        # appended as ONE step, so specs[i] and settings[i] always belong
        # to the same session (two bare appends could interleave).
        self._lock = threading.Lock()
        self.token = fake_token("f125-seat")
        monkeypatch.setattr(
            "factory.provider._keychain_token",
            lambda service: self.token if service.startswith("factory-")
            else None)
        monkeypatch.setattr(
            session_module, "_keychain_token",
            lambda service=None: self.token if service.startswith("factory-")
            else None)

        def fake_entry(cmd, run_dir, settings_path, **kwargs):
            spec = json.loads(Path(cmd[-1]).read_text())
            settings = json.loads(Path(settings_path).read_text())
            with self._lock:
                self.specs.append(spec)
                self.settings.append(settings)
            record_path = session_module.record_path_for(Path(settings_path))
            record_path.parent.mkdir(parents=True, exist_ok=True)
            record_path.write_text(json.dumps(SessionRecord(
                seat=spec["seat"], status="completed",
                model="reported-by-api",
                result=self.results.get(spec.get("role") or spec["seat"]),
            ).to_dict()))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(session_module, "run_sandboxed", fake_entry)

    def of_role(self, role: str) -> list[dict]:
        return [spec for spec in self.specs if spec.get("role") == role]


def run_token() -> str:
    """The run's seat token for a scrub test (built at runtime)."""
    return fake_token("f125-seat")


def credential_shape() -> str:
    """A credential-shaped string for a scrub test (built at runtime)."""
    return fake_aws_key("f125-finding")


def publish_at_root(world: World, *, run_id: str,
                   pr_number: int = PR_NUMBER) -> Run:
    """A run whose published branch IS the repository's first commit: the
    change is the whole history, so it has no base. (The report says the
    review judged the first commit's tree.)"""
    repo, remote = world.repo, world.remote
    branch = f"factory/{TASK_ID}-{run_id}"
    first = _git(repo, "rev-list", "--max-parents=0", "main").splitlines()[-1]
    _git(repo, "branch", branch, first)
    _git(repo, "push", "-q", "origin", branch)
    pr_ref = f"refs/pull/{pr_number}/head"
    _git(repo, "update-ref", pr_ref, first)
    _git(remote, "update-ref", pr_ref, first)
    report = world.root / "reports" / PROJECT / TASK_ID / f"{run_id}-a1.json"
    _report(report, l2={"verdict": "pass", "findings": []},
            judged_tree=tree(repo, first))
    doc = load_queue(world)
    task = doc["tasks"][0]
    task["attempts"].append(_attempt(run_id, "pass", 1, report))
    pr_url = f"https://github.com/example/{PROJECT}/pull/{pr_number}"
    task["links"] = {"pr": pr_url, "branch": branch, "pushed_head": first,
                     "merged": pr_url}
    write_queue(world, doc)
    run = Run(run_id, branch, first, tree(repo, first), first, first, pr_number)
    world.runs[run_id] = run
    return run
