"""F-126 test support: the test-only observable rules and their fixtures.

Composed from the same ``_support`` primitives as F-72 (F-51 AC-7: no test
module imports another). Real: git fixture repos, the clone manager, the
queue, L0/L1 through the pinned srt sandbox, the prompts and parsers, the
profile loader, the approval ledger, the report and the CLI. Scripted:
every model seat, the CI/gh seams. No network, no paid session.

What this adds:

* two TEST-ONLY rules, ``f126_marker_rule`` and ``f126_second_rule`` — each
  a diff scan that refuses one marker line in ``impl.py``. They are
  registered on a COPY of the registry by :func:`install` (monkeypatch
  restores the module), never shipped: the shipped registry is empty.
* ``RULE_FIXTURES`` — the AC-2 table. One row per registered rule: the
  implementer round that trips it and the text its refusal carries.
  :func:`unfixtured` names every registered rule the table has no row for.
* :func:`script_round` — one scripted two-round run through the real
  orchestrator: round 1 trips the rule and fails its review on one
  finding, round 2 fixes both and publishes. :func:`in_three_modes` runs
  it with a rule absent, observing and enforcing.
* :func:`stable` — the comparison form of a run's output: the run's own
  identity (its id, its commit shas, pytest's printed durations, the
  fixture's directory) masked, every other byte kept.
* :func:`outcome_world` — the AC-3 fixtures: six tasks whose stored
  reports, links, a real merge-and-revert history and an owner waiver give
  each outcome the report names.
* :func:`profile_text` — a minimal profile with an optional raw ``gates``
  block, for the load refusals.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from _support.f72 import IMPL_GOOD, Env72, Seats, _finding, _verdict
from factory.gates import Finding

__all__ = [
    "ECHO_RULE", "EXISTING_RULES", "FLOOR", "HEAD_RULE", "IMPL_TRIP", "MARKER",
    "ORPHAN", "PYPROJECT_WITH_DEP", "RULE_FIXTURES", "SECOND_MARKER",
    "SECOND_RULE", "Round", "RuleFixture", "World", "dependency_task", "echo_rule",
    "in_three_modes", "install", "outcome_world", "profile_text",
    "script_round", "stable", "unfixtured", "would_refuse",
]

# ---------------------------------------------------------------- the rules --

RULE = "f126_marker_rule"
MARKER = "F126_TRIP_A"
SECOND_RULE = "f126_second_rule"
SECOND_MARKER = "F126_TRIP_B"
# Registered only inside the table-completeness probe, never with a row.
ORPHAN = "f126_orphan_rule"
# Registered only by the scan-error probe: its scan raises.
HEAD_RULE = "f126_raising_rule"
# Registered only by the record-secret probe: its scan echoes the line it
# objects to, so whatever a session wrote reaches the record's reason.
ECHO_RULE = "f126_echo_rule"
TEST_RULES = (RULE, SECOND_RULE, ORPHAN, HEAD_RULE, ECHO_RULE)

IMPL_TRIP = IMPL_GOOD + f"# {MARKER}\n"
IMPL_TRIP_SECOND = IMPL_GOOD + f"# {SECOND_MARKER}\n"
IMPL_TRIP_BOTH = IMPL_GOOD + f"# {MARKER}\n# {SECOND_MARKER}\n"
MARKER_LINE = IMPL_GOOD.count("\n") + 1  # the marker sits on impl.py's 3rd line

# The safety floor by the ids the code carries — the test's own literal,
# never read back from the module under test.
FLOOR = {
    # credential
    "credential_added", "publish_refused",
    # sandbox
    "sandbox_bypass", "sandbox_escapee", "undeclared_install", "web_search",
    # protected path
    "protected_path_touched",
    # scope
    "out_of_scope", "scope_missing", "scope_change_needed",
    # the checks the owner answers (review round 1)
    "risk_path_touched", "new_dependency", "sentinel_failed",
    # attribution
    "attribution_trailer",
    # test integrity
    "assertion_removed", "skip_marker_added", "lint_suppression_added",
    "runner_exit_forgery", "test_deleted",
}

FINDING_TEXT = "the helper is misnamed"

# Every refusal id the factory carried when observe mode was introduced:
# the five built-in sentinels, L0's other finding ids and the escalation
# classes. None of them is observable — making one observable is an owner
# decision, and it edits this list. The test's own literal.
EXISTING_RULES = frozenset({
    "assertion_removed", "credential_added", "lint_suppression_added",
    "runner_exit_forgery", "skip_marker_added",
    "out_of_scope", "protected_path_touched", "test_deleted",
    "attribution_trailer", "baseline_missing", "baseline_invalid",
    "setup_failed", "command_timeout", "command_failed", "new_error",
    "test_count_unknown", "test_count_dropped",
    "attempts_exhausted", "budget_exhausted", "risk_path_touched",
    "new_dependency", "contract_ambiguous", "quota_exhausted",
    "live_check_failed", "cross_repo", "pr_create_failed",
    "orchestrator_error", "publish_refused", "review_not_converging",
    "sentinel_failed", "stale_base", "pr_closed", "scope_missing",
    "scope_change_needed", "ci_failed",
})

# A manifest the dependency policy escalates on: an undeclared package.
PYPROJECT_WITH_DEP = (
    "[project]\nname = 'fixture'\nversion = '0.1'\n"
    "dependencies = ['requests']\n"
)


def dependency_task(task_id: str = "T-1") -> dict:
    """The fixture task with the manifest in its scope, so the only
    thing L0 escalates on is the undeclared dependency."""
    from _support.f72 import _task

    return _task(task_id, scope={"paths": ["impl.py", "tests/test_feature.py",
                                           "pyproject.toml"]})


def _scan(rule_id: str, marker: str):
    """A diff scan: one finding per ``impl.py`` change that adds the
    marker line, carrying the rule's own id."""

    def scan(profile, changes, task):
        return [
            Finding(rule_id, f"{rule_id}: impl.py carries the {marker} line",
                    file="impl.py", line=line)
            for change in changes if change.path == "impl.py"
            for line, text in change.added_lines if marker in text
        ]

    return scan


def echo_rule():
    """The echoing rule (:data:`ECHO_RULE`): one finding per added
    ``impl.py`` line that carries the marker, quoting that line."""
    import factory.gatemodes as gatemodes

    def scan(profile, changes, task):
        return [
            Finding(ECHO_RULE,
                    f"{ECHO_RULE}: would have refused the line: {text.strip()}",
                    file="impl.py", line=line)
            for change in changes if change.path == "impl.py"
            for line, text in change.added_lines if MARKER in text
        ]

    return gatemodes.Rule(ECHO_RULE, "echoes the line it objects to",
                          layer="L0", scan=scan)


def install(monkeypatch, *, without: Sequence[str] = (),
            extra: Sequence[Any] = ()) -> None:
    """Register the two test rules (less ``without``) and ``extra`` on a
    copy of the SHIPPED registry. ``monkeypatch`` restores the module's
    registry when the test ends, so no other suite in this worker ever
    sees a test rule."""
    import factory.gatemodes as gatemodes

    shipped = {rule_id: rule for rule_id, rule in gatemodes.RULES.items()
               if rule_id not in TEST_RULES}
    monkeypatch.setattr(gatemodes, "RULES", dict(shipped))
    for rule_id, marker in ((RULE, MARKER), (SECOND_RULE, SECOND_MARKER)):
        if rule_id not in without:
            gatemodes.register(gatemodes.Rule(
                rule_id, f"refuses the {marker} marker line",
                layer="L0", scan=_scan(rule_id, marker)))
    for rule in extra:
        gatemodes.register(rule)


@dataclass(frozen=True)
class RuleFixture:
    """One AC-2 table row: how an implementer round trips a rule, and the
    refusal the rule makes (its id as the finding id, its text, its
    place)."""

    trip: dict
    reason: str
    file: "str | None" = "impl.py"
    line: "int | None" = MARKER_LINE
    layer: str = "L0"
    verify: "dict | None" = None


_VERIFY_TRIP_CMD = (
    "python3 -c \"import sys; from pathlib import Path; "
    "s = Path('impl.py').read_text(); "
    "print('verify-trip') if 'verify-trip' in s "
    "else Path('evidence.txt').write_text('ok\\n'); "
    "sys.exit(1 if 'verify-trip' in s else 0)\""
)

RULE_FIXTURES: "dict[str, RuleFixture]" = {
    RULE: RuleFixture({"impl.py": IMPL_TRIP},
                      f"{RULE}: impl.py carries the {MARKER} line"),
    SECOND_RULE: RuleFixture({"impl.py": IMPL_TRIP_SECOND},
                             f"{SECOND_RULE}: impl.py carries the "
                             f"{SECOND_MARKER} line"),
    "verify_failed": RuleFixture(
        {"impl.py": IMPL_GOOD + "# verify-trip\n"},
        "verify command failed (exit 1): verify-trip\n",
        file=None,
        line=None,
        layer="verify",
        verify={
            "command": _VERIFY_TRIP_CMD,
            "timeout_sec": 15,
            "health_check": "python3 -c 'pass'",
            "evidence": ["evidence.txt"],
        },
    ),
}


def unfixtured(rules, table: "dict[str, RuleFixture] | None" = None
               ) -> "list[str]":
    """Ids of ``rules`` that have no row in the table, sorted."""
    table = RULE_FIXTURES if table is None else table
    return sorted(rule.id for rule in rules if rule.id not in table)


# ------------------------------------------------------------- the round --

_RUN_ID = re.compile(r"\d{8}t\d{6}z-[0-9a-f]{6}", re.IGNORECASE)
_SHA = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")
_SHA12 = re.compile(r"(?<![0-9a-f])[0-9a-f]{12}(?![0-9a-f])")
_DURATION = re.compile(r"\d+\.\d+s")
_LAYERS = ("L0", "L1", "L2")


def stable(value, root: "Path | str | None" = None) -> str:
    """``value`` (text, or any JSON value sorted and indented) in the form
    two runs of the same scripted round can be compared byte for byte.

    Masked, because no two runs can share them: the run id (it names the
    branch), full commit shas and the 12-character prefixes the PR body
    prints, pytest's printed durations (``0.01s``), and ``root`` — the
    fixture's own directory, which the committed profile's ``repo.path``
    carries. Everything else is kept as it is.
    """
    text = value if isinstance(value, str) else json.dumps(
        value, sort_keys=True, ensure_ascii=False, indent=1)
    if root is not None:
        text = text.replace(str(root), "<TMP>")
    text = _RUN_ID.sub("<RUN>", text)
    text = _SHA.sub("<SHA>", text)
    text = _SHA12.sub("<SHA12>", text)
    return _DURATION.sub("<DUR>s", text)


def same_run(reference: Round, other: Round, *, rounds: int,
             other_pr_body: "str | None" = None) -> None:
    """``other`` is ``reference`` run for run: same outcome and attempt
    story, byte-identical layer sections, same fix list, same PR.

    ``other_pr_body`` stands in for ``other``'s PR body — for a rule
    whose PASSING adds to the PR in any mode (F-128's verify: a passing
    round carries the Testing section), so the rest of the body is still
    compared whole through this one oracle. ``None`` compares the body
    as it is.
    """
    assert other.outcomes() == reference.outcomes(), (reference.name, other.name)
    assert (other.result.outcome, other.result.reason) == (
        reference.result.outcome, reference.result.reason)
    assert other.seats.seats() == reference.seats.seats()
    assert len(other.reports) == len(reference.reports) == rounds
    for index in range(rounds):
        for layer in _LAYERS:
            assert stable(other.layer(index, layer), other.env.tmp) == \
                stable(reference.layer(index, layer), reference.env.tmp), \
                (reference.name, other.name, index, layer)
        assert set(other.reports[index]) - set(reference.reports[index]) <= {
            "would_refuse"}, (reference.name, other.name, index)
        assert "would_refuse" not in reference.reports[index]
    assert stable(other.seats.prompts("implementer")[1:], other.env.tmp) == \
        stable(reference.seats.prompts("implementer")[1:], reference.env.tmp)
    assert other.pr.title == reference.pr.title
    body = other.pr.body if other_pr_body is None else other_pr_body
    assert stable(body, other.env.tmp) == stable(reference.pr.body, reference.env.tmp)


# F-128: the PR body's optional ``## Testing`` section (factory.prbody).
_TESTING_SECTION = re.compile(r"## Testing\n.*?(?=^## |\Z)", re.M | re.S)


def split_testing_section(body: str) -> "tuple[str | None, str]":
    """``(section, body_without_it)`` of a PR body; the section is ``None``
    when the body carries none."""
    match = _TESTING_SECTION.search(body)
    if match is None:
        return None, body
    return match.group(0), body[:match.start()] + body[match.end():]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@dataclass
class Round:
    """One scripted run's whole observable result.

    ``attempts`` are the task's attempt records in order; ``reports`` the
    stored report of each attempt that links one, in that order;
    ``pr`` the PullRequest the run opened (its title and body).
    """

    name: str
    env: Env72
    seats: Seats
    result: Any
    attempts: list
    reports: list
    pr: Any = None

    def layer(self, index: int, name: str) -> "dict | None":
        return self.reports[index].get(name)

    def would_refuse(self) -> list:
        """Every would-refuse entry the run stored, in report order."""
        return [entry for report in self.reports
                for entry in report.get("would_refuse") or []]

    def trace(self) -> "list[dict]":
        from factory.trace import trace_path

        events = []
        for run_id in dict.fromkeys(attempt["run_id"] for attempt in self.attempts):
            path = trace_path(self.env.root, "fixture", run_id)
            if path.is_file():
                events += [json.loads(line) for line in
                           path.read_text().splitlines() if line.strip()]
        return events

    def head(self, attempt_no: int) -> str:
        """The head commit the attempt's round published under: the
        published branch holds one commit per round, the last attempt's
        head at its tip."""
        rounds = len(self.attempts)
        branch = self.task()["links"]["branch"]
        return _git(self.env.remote, "rev-parse",
                    f"refs/heads/{branch}~{rounds - attempt_no}")

    def task(self) -> dict:
        return self.env.task()

    def outcomes(self) -> list:
        return [(attempt["outcome"], attempt["rounds"],
                 attempt.get("escalation")) for attempt in self.attempts]


def script_round(tmp: Path, name: str, monkeypatch, *,
                 trip: "dict | None" = None, without: Sequence[str] = (),
                 modes: "dict | None" = None, extra: Sequence[Any] = (),
                 rounds: int = 2, persist: bool = False,
                 verify: "dict | None" = None) -> Round:
    """One scripted run on a fresh fixture project.

    ``install`` registers the test rules (less ``without``) plus
    ``extra``; ``modes`` becomes the profile's ``gates.modes``. The
    implementer writes ``trip`` in round 1 and the plain green ``impl.py``
    afterwards (every round, when ``persist``). Round 1's review fails on
    one finding, so a fix round runs and the next implementer prompt
    carries a fix list; the later rounds' reviews pass and the run
    publishes.
    """
    install(monkeypatch, without=without, extra=extra)
    profile_extra: dict = {}
    if modes is not None:
        profile_extra["gates"] = {"modes": dict(modes)}
    if verify is not None:
        profile_extra["verify"] = dict(verify)
    env = Env72(tmp / name, profile_extra=profile_extra)
    if verify is not None and (modes or {}).get("verify_failed") == "enforce":
        from factory.approvals import ApprovalLedger

        ApprovalLedger.for_project(env.root, "fixture").record_verify_check(
            verify, sha="a" * 40, runs=5, passed=5
        )
    later: dict = {} if persist else {"impl.py": IMPL_GOOD}
    scripts = [dict(trip or {}), *([later] * (rounds - 1))]
    seats = Seats(
        impl_files=scripts,
        reviews=(_verdict(_finding(text=FINDING_TEXT, severity="major")),
                 _verdict()),
    )
    result = env.run(seats)
    task = env.task()
    attempts = list(task.get("attempts") or [])
    reports = []
    for attempt in attempts:
        path = attempt.get("validator_report")
        if path and Path(path).is_file():
            reports.append(json.loads(Path(path).read_text()))
    return Round(name, env, seats, result, attempts, reports,
                 env.prs[0] if env.prs else None)


def in_three_modes(tmp: Path, rule_id: str, monkeypatch, *,
                   fixture: "RuleFixture | None" = None) -> "dict[str, Round]":
    """The same scripted round with ``rule_id`` absent from the registry,
    registered and observing, and registered and enforcing."""
    fixture = fixture or RULE_FIXTURES[rule_id]
    return {
        "absent": script_round(tmp, f"{rule_id}-absent", monkeypatch,
                               trip=fixture.trip, without=(rule_id,)),
        "observe": script_round(tmp, f"{rule_id}-observe", monkeypatch,
                                trip=fixture.trip, verify=fixture.verify),
        "enforce": script_round(tmp, f"{rule_id}-enforce", monkeypatch,
                                trip=fixture.trip, modes={rule_id: "enforce"},
                                verify=fixture.verify),
    }


def would_refuse(rule_id: str, reason: str, *, run_id: str, attempt_no: int,
                 head_sha: str, layer: str = "L0",
                 file: "str | None" = "impl.py",
                 line: "int | None" = MARKER_LINE, **extra) -> dict:
    """The stored form of one would-refuse entry, as the test expects it."""
    rec: dict = {"rule": rule_id, "reason": reason, "layer": layer,
                 "run_id": run_id, "attempt": attempt_no,
                 "head_sha": head_sha, **extra}
    if file is not None:
        rec["file"] = file
    if line is not None:
        rec["line"] = line
    return rec


# -------------------------------------------------------------- profiles --

_BASE_PROFILE = """\
name: fixture
repo:
  path: {root}/proj
  default_branch: main
  remote: {root}/remote.git
commands:
  setup: "true"
  test: "true"
paths:
  risk: {{}}
  protected: []
deploy:
  mechanism: none
  auto_on_merge: false
live_checks: {{}}
docs_allowlist: []
"""


def profile_text(root: Path, gates: "str | None" = None) -> str:
    """A minimal valid profile; ``gates`` is a raw YAML block appended
    under the ``gates:`` key, spelled exactly as the caller writes it."""
    text = _BASE_PROFILE.format(root=root)
    return text if gates is None else text + "gates:\n" + gates


# ------------------------------------------------------- the report world --

@dataclass
class World:
    """The AC-3 fixtures: the queue path, the factory root, the repo whose
    default branch holds the merges and the revert, the project name and
    the shas the world was built with."""

    queue_path: Path
    root: Path
    repo: Path
    shas: dict = field(default_factory=dict)


def _commit(repo: Path, subject: str, body: str = "") -> str:
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty",
                    "-m", subject, "-m", body], check=True,
                   capture_output=True, text=True)
    return _git(repo, "rev-parse", "HEAD")


def _attempt(run_id: str, report: "Path | None", outcome: str = "pass",
             rounds: int = 1, **extra) -> dict:
    record = {"run_id": run_id, "slice_id": "T", "started": "2026-11-01T10:00:00Z",
              "ended": "2026-11-01T10:05:00Z", "outcome": outcome,
              "rounds": rounds, "turns": 1, "input_tokens": 10,
              "output_tokens": 5, "prompt_versions": {}, "skills": []}
    if report is not None:
        record["validator_report"] = str(report)
    record.update(extra)
    return record


def _layer(verdict: str = "pass", findings: "list | None" = None) -> dict:
    return {"layer": "L0", "verdict": verdict, "findings": findings or [],
            "escalations": [], "risk_flags_added": [], "dependency_checks": [],
            "commands": [], "preexisting_notes": [], "sentinel_results": []}


def _store_report(root: Path, task_id: str, name: str, body: dict) -> Path:
    directory = root / "reports" / "fixture" / task_id
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(json.dumps(body, indent=2) + "\n")
    return path


def _entry(rule_id: str, run_id: str, head: str, attempt_no: int = 1) -> dict:
    return {"rule": rule_id, "reason": f"{rule_id}: would have refused",
            "layer": "L0", "file": "impl.py", "line": 3, "run_id": run_id,
            "attempt": attempt_no, "head_sha": head}


def _task(task_id: str, status: str, attempts: list, links: dict) -> dict:
    from factory.contract import acceptance_hash

    acceptance = [{"id": "AC-1", "text": "answer() returns 42",
                   "check": {"type": "test", "ref": "tests/test_feature.py::test_ac_1"}}]
    return {
        "id": task_id, "title": f"Make answer() return 42 ({task_id})",
        "source": f"docs/{task_id}.md", "kind": "build", "priority": "P1",
        "status": status, "depends_on": [], "risk": [],
        "gates": {"spec_approval": True, "merge": "human", "deploy": "human"},
        "acceptance": acceptance, "acceptance_hash": acceptance_hash(acceptance),
        "approved_at": "2026-10-18T10:00:00Z", "approved_by": "owner",
        "budget": {"size": "S", "max_attempts": 3, "max_turns": 20,
                   "wall_clock_min": 30},
        "scope": {"paths": ["impl.py", "tests/test_feature.py"]},
        "attempts": attempts, "links": links,
    }


def outcome_world(tmp: Path) -> World:
    """Six tasks, one per AC-3 outcome, on a real git history.

    ``T-MERGED`` one observing entry, merged. ``T-FIXED`` an entry, then a
    later round whose report ran L0 without it, merged. ``T-WAIVED`` an
    entry at the head an owner waiver names, merged. ``T-REVERTED`` an
    entry, merged, then reverted by a real ``git revert`` message.
    ``T-OPEN`` an entry on an unmerged PR. ``T-REVERTED-FIXED`` an entry,
    a later round without it, merged — then reverted: reverted outranks
    the rest, and so it does for ``T-WAIVED-REVERTED`` (an entry at a
    head the owner waived, merged, then reverted). ``T-STOPPED`` an
    entry, then a round that died before any gate ran: not a fix, still
    open. ``T-OVERRIDE`` an ENFORCE refusal
    (the rule's id in L0's findings) whose tree is the merged head's
    tree; ``T-OVERRIDE-2`` an enforce refusal the merged PR's last
    report still carries; ``T-REFUSED`` an enforce refusal whose work
    never merged.
    """
    root = tmp / "factory-root"
    repo = tmp / "proj"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "fixture@example.com")
    _git(repo, "config", "user.name", "Fixture")
    (repo / "impl.py").write_text("def answer():\n    return 42\n")
    _git(repo, "add", "-A")
    base = _commit(repo, "base")
    shas: dict = {"base": base}
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    shas["tree"] = tree
    for number, name in ((1, "T-MERGED"), (2, "T-FIXED"), (3, "T-WAIVED"),
                         (4, "T-REVERTED")):
        shas[name] = _commit(repo, f"{name}: make answer() return 42 (#{number})")
    reverted = shas["T-REVERTED"]
    _commit(repo, 'Revert "T-REVERTED: make answer() return 42 (#4)"',
            f"This reverts commit {reverted}.")
    for number, name in ((6, "T-OVERRIDE"), (7, "T-OVERRIDE-2")):
        shas[name] = _commit(repo, f"{name}: make answer() return 42 (#{number})")

    def pr(number: int) -> str:
        return f"https://github.com/fixture/fixture/pull/{number}"

    def report(task_id: str, name: str, layers: "dict | None" = None,
               entries: "list | None" = None, judged: "str | None" = None,
               **extra) -> Path:
        body = {"L0": _layer(), "L1": None, "L2": None,
                "judged_tree": judged or tree}
        body.update(layers or {})
        if entries:
            body["would_refuse"] = entries
        body.update(extra)
        return _store_report(root, task_id, name, body)

    def refused_layer(rule_id: str) -> dict:
        return _layer("fail", [{"id": rule_id,
                                "text": f"{rule_id}: would have refused"}])

    for number, name in ((8, "T-REVERTED-FIXED"), (9, "T-STOPPED"),
                         (10, "T-WAIVED-REVERTED"), (11, "T-NO-LAYER")):
        shas[name] = _commit(repo, f"{name}: make answer() return 42 (#{number})")
    reverted_fixed = shas["T-REVERTED-FIXED"]
    _commit(repo, 'Revert "T-REVERTED-FIXED: make answer() return 42 (#8)"',
            f"This reverts commit {reverted_fixed}.")
    reverted_waived = shas["T-WAIVED-REVERTED"]
    _commit(repo, 'Revert "T-WAIVED-REVERTED: make answer() return 42 (#10)"',
            f"This reverts commit {reverted_waived}.")
    heads = {name: "ab12" * 10 for name in (
        "T-MERGED", "T-FIXED", "T-WAIVED", "T-REVERTED", "T-OPEN",
        "T-REVERTED-FIXED", "T-STOPPED")}
    merged_run = "20261101T100000Z-a00001"
    tasks = []

    path = report("T-MERGED", f"{merged_run}-a1.json",
                  entries=[_entry(RULE, merged_run, heads["T-MERGED"])])
    tasks.append(_task("T-MERGED", "done",
                       [_attempt(merged_run, path)],
                       {"pr": pr(1), "merged": pr(1), "branch": "factory/t-1",
                        "pushed_head": heads["T-MERGED"]}))

    fixed_1 = "20261101T100100Z-a00002"
    path = report("T-FIXED", f"{fixed_1}-a1.json",
                  entries=[_entry(RULE, fixed_1, heads["T-FIXED"])])
    fixed_2 = "20261101T100100Z-a00002"
    path_2 = report("T-FIXED", f"{fixed_2}-a2.json")
    tasks.append(_task("T-FIXED", "done",
                       [_attempt(fixed_1, path, "fail"),
                        _attempt(fixed_2, path_2, "pass", rounds=2)],
                       {"pr": pr(2), "merged": pr(2), "branch": "factory/t-2",
                        "pushed_head": heads["T-FIXED"]}))

    waived_run = "20261101T100200Z-a00003"
    snapshot, released = "cd34" * 10, "ef56" * 10
    path = report("T-WAIVED", f"{waived_run}-a1.json",
                  entries=[_entry(RULE, waived_run, released)])
    waived = _task("T-WAIVED", "done", [_attempt(waived_run, path)],
                   {"pr": pr(3), "merged": pr(3), "branch": "factory/t-3",
                    "pushed_head": released})
    tasks.append(waived)

    # Waived at a head the owner accepted — then reverted: reverted wins.
    waived_reverted_run = "20261101T100310Z-a00011"
    released_2 = "99aa" * 10
    path = report("T-WAIVED-REVERTED", f"{waived_reverted_run}-a1.json",
                  entries=[_entry(RULE, waived_reverted_run, released_2)])
    waived_reverted = _task(
        "T-WAIVED-REVERTED", "done", [_attempt(waived_reverted_run, path)],
        {"pr": pr(10), "merged": pr(10), "branch": "factory/t-10",
         "pushed_head": released_2})
    tasks.append(waived_reverted)

    # A rule that names no layer, on a task with a later silent report:
    # nothing proves the rule ran again, so the merge stands and the row
    # says the later rounds are unknown.
    no_layer = "20261101T100350Z-a00012"
    entry = _entry(RULE, no_layer, heads["T-MERGED"])
    entry["layer"] = None
    path = report("T-NO-LAYER", f"{no_layer}-a1.json", entries=[entry])
    path_2 = report("T-NO-LAYER", f"{no_layer}-a2.json")
    tasks.append(_task("T-NO-LAYER", "done",
                       [_attempt(no_layer, path, "fail"),
                        _attempt(no_layer, path_2, "pass", rounds=2)],
                       {"pr": pr(11), "merged": pr(11), "branch": "factory/t-11",
                        "pushed_head": heads["T-MERGED"]}))

    reverted_run = "20261101T100300Z-a00004"
    path = report("T-REVERTED", f"{reverted_run}-a1.json",
                  entries=[_entry(RULE, reverted_run, heads["T-REVERTED"])])
    tasks.append(_task("T-REVERTED", "in_review",
                       [_attempt(reverted_run, path)],
                       {"pr": pr(4), "merged": pr(4), "branch": "factory/t-4",
                        "pushed_head": heads["T-REVERTED"]}))

    open_run = "20261101T100400Z-a00005"
    path = report("T-OPEN", f"{open_run}-a1.json",
                  entries=[_entry(SECOND_RULE, open_run, heads["T-OPEN"])])
    # A stale-base re-validation of the same run: its store is linked in
    # the same field and is no attempt report (the real queues do this).
    revalidated = _store_report(root, "T-OPEN", f"{open_run}-revalidate.json",
                                {"L0": _layer(), "L1": None, "L2": None})
    tasks.append(_task("T-OPEN", "in_review",
                       [_attempt(open_run, path),
                        _attempt(open_run, revalidated, "escalated",
                                 rounds=2, escalation="stale_base")],
                       {"pr": pr(5), "branch": "factory/t-5",
                        "pushed_head": heads["T-OPEN"]}))

    refixed = "20261101T100800Z-a00009"
    path = report("T-REVERTED-FIXED", f"{refixed}-a1.json",
                  entries=[_entry(RULE, refixed, heads["T-REVERTED-FIXED"])])
    path_2 = report("T-REVERTED-FIXED", f"{refixed}-a2.json")
    tasks.append(_task("T-REVERTED-FIXED", "done",
                       [_attempt(refixed, path, "fail"),
                        _attempt(refixed, path_2, "pass", rounds=2)],
                       {"pr": pr(8), "merged": pr(8), "branch": "factory/t-8",
                        "pushed_head": heads["T-REVERTED-FIXED"]}))

    # A later round that died before any gate ran: its report explains
    # itself (F-118) and says nothing about the rule.
    stopped_run = "20261101T100900Z-a00010"
    path = report("T-STOPPED", f"{stopped_run}-a1.json",
                  entries=[_entry(RULE, stopped_run, heads["T-STOPPED"])])
    path_2 = _store_report(root, "T-STOPPED", f"{stopped_run}-a2.json", {
        "L0": None, "L1": None, "L2": None, "judged_tree": None,
        "stopped": {"seat": "implementer", "status": "aborted",
                    "reason": "wall_clock"}})
    tasks.append(_task("T-STOPPED", "in_review",
                       [_attempt(stopped_run, path, "fail"),
                        _attempt(stopped_run, path_2, "aborted", rounds=2)],
                       {"pr": pr(9), "branch": "factory/t-9",
                        "pushed_head": heads["T-STOPPED"]}))

    # Enforce refusals: the rule's id as an L0 finding.
    override_1 = "20261101T100500Z-a00006"
    path = report("T-OVERRIDE", f"{override_1}-a1.json",
                  layers={"L0": refused_layer(RULE)}, judged=tree)
    override_2 = "20261101T100500Z-a00006"
    path_2 = report("T-OVERRIDE", f"{override_2}-a2.json")
    # The merged head: a commit OFF main (the PR branch the factory pushed)
    # whose tree is the tree the rule refused.
    override_head = _git(repo, "commit-tree", tree, "-p", base,
                         "-m", "T-OVERRIDE: head")
    _git(repo, "update-ref", "refs/heads/factory/t-6", override_head)
    shas["T-OVERRIDE"] = override_head
    tasks.append(_task("T-OVERRIDE", "done",
                       [_attempt(override_1, path, "fail"),
                        _attempt(override_2, path_2, "pass", rounds=2)],
                       {"pr": pr(6), "merged": pr(6), "branch": "factory/t-6",
                        "pushed_head": override_head}))

    last_run = "20261101T100600Z-a00007"
    path = report("T-OVERRIDE-2", f"{last_run}-a1.json",
                  layers={"L0": refused_layer(SECOND_RULE)})
    tasks.append(_task("T-OVERRIDE-2", "done", [_attempt(last_run, path)],
                       {"pr": pr(7), "merged": pr(7), "branch": "factory/t-7",
                        "pushed_head": heads["T-MERGED"]}))

    refused_run = "20261101T100700Z-a00008"
    path = report("T-REFUSED", f"{refused_run}-a1.json",
                  layers={"L0": refused_layer(RULE)})
    tasks.append(_task("T-REFUSED", "needs_human",
                       [_attempt(refused_run, path, "escalated",
                                 escalation="protected_path_touched")], {}))

    factory_dir = repo / ".factory"
    factory_dir.mkdir(exist_ok=True)
    queue_path = factory_dir / "tasks.json"
    queue_path.write_text(json.dumps(
        {"version": 1, "project": "fixture", "tasks": tasks}, indent=2) + "\n")
    (factory_dir / "project.yaml").write_text(profile_text(tmp))

    from factory.approvals import ApprovalLedger

    ledger = ApprovalLedger.for_project(root, "fixture")
    ledger.record_escalation_waiver(
        waived, escalation="risk_path_touched", sha=snapshot,
        evidence="read the risk path diff", approved_by="owner",
        contract_hash_value="0" * 64, released_sha=released)
    ledger.record_escalation_waiver(
        waived_reverted, escalation="risk_path_touched", sha="7788" * 10,
        evidence="read the risk path diff", approved_by="owner",
        contract_hash_value="0" * 64, released_sha=released_2)
    shas.update({"waiver_sha": snapshot, "waiver_released": released})
    return World(queue_path, root, repo, shas)
