"""F-126 — A new gate starts in observe mode.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f126.py::test_ac_N``
means a test function with exactly that name.

Four acceptance criteria (BUILD-ORDER §F-126; .factory/tasks.json F-126):

- AC-1 one registry of observable rules, per-project modes in
  ``gates.modes`` (unknown id refused at load), a registered rule the map
  omits runs in observe, and the credential / sandbox / protected-path /
  scope rules are never observable;
- AC-2 a rule in observe mode records ``would_refuse`` (id, reason, run,
  attempt, head sha) in the stored report and the trace and changes
  nothing else — proven for every registered rule by a fixture the rule
  refuses in enforce mode;
- AC-3 ``factory gates report`` lists each observing rule's would-refuse
  entries beside what then happened to the work, and the enforce-mode
  refusals the owner later overrode;
- AC-4 promotion is a profile change that needs the owner's re-approval;
  no run, session or command changes a mode.

Real vs stubbed: the F-72 split — git, the clone manager, the queue, L0/L1
through the pinned srt sandbox, the profile loader, the approval ledger and
the CLI are real; only the model seats and the gh seams are scripted
(tests/_support/f126.py). No network, no paid session.

The rules here are TEST-ONLY. The shipped registry is empty: this work
order builds the seam and converts no real rule.
"""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from _support import f126
from _support.f63 import ledger_approve
from _support.f72 import (
    IMPL_GOOD,
    OFF_PEAK,
    SEAT_TOKEN,
    Env72,
    GhSeams,
    Seats,
    _verdict,
)
from _support.f126 import same_run as _same_run
from _support.tokens import fake_aws_key

from factory.contract import ContractError, load_tasks
from factory.profile import load_profile

REPO = Path(__file__).resolve().parent.parent
RULE, SECOND = f126.RULE, f126.SECOND_RULE


def _gatemodes():
    """The registry, imported where it is used: on the pre-F-126 tree the
    module does not exist, and the red-first run must fail in a test, not
    at collection."""
    import factory.gatemodes as gatemodes

    return gatemodes


def _rule_sources() -> "list[str]":
    """Every text a refusal id lives in: the package's source and its
    schemas (the escalation classes are an enum there)."""
    files = [*(REPO / "factory").glob("*.py"),
             *(REPO / "factory" / "data" / "schema").glob("*.json")]
    return [path.read_text(encoding="utf-8") for path in files]


def _carries(rule_id: str) -> bool:
    return any(re.search(rf"""["']{re.escape(rule_id)}["']""", text)
               for text in _rule_sources())


def _blocks(*lines: str) -> str:
    """A raw ``gates:`` block for a profile file."""
    return "\n".join(lines) + "\n"


def _load(tmp_path: Path, gates: str | None) -> dict:
    """Load a real profile file whose ``gates`` block is spelled exactly
    as ``gates`` (None: no block at all)."""
    path = tmp_path / "project.yaml"
    path.write_text(f126.profile_text(tmp_path, gates))
    return load_profile(path)


def _record(event: dict) -> dict:
    return {key: event[key] for key in (
        "rule", "reason", "layer", "file", "line", "run_id", "attempt",
        "head_sha") if key in event}


# _same_run (the run-for-run oracle of AC-2) lives in _support/f126.py as
# ``same_run`` so F-128's tests reuse the same one.


# --------------------------------------------------------------------------
# AC-1 — one registry, per-project modes, the safety floor
# --------------------------------------------------------------------------

def test_ac_1(tmp_path: Path, monkeypatch):
    f126.install(monkeypatch)
    import factory.gatemodes as gatemodes
    from factory.gates import Finding

    # One registry, every observable rule by id, each described.
    listed = gatemodes.rules()
    ids = [rule.id for rule in listed]
    assert ids == sorted(set(ids)), ids
    assert {RULE, SECOND} <= set(ids)
    assert all(rule.description.strip() for rule in listed)

    # Per-project modes, per rule. A registered rule the map omits runs in
    # observe: a new rule never blocks before the owner promotes it.
    enforcing = {"gates": {"modes": {RULE: "enforce"}}}
    assert gatemodes.mode_for({}, RULE) == "observe"
    assert gatemodes.mode_for({}, SECOND) == "observe"
    assert gatemodes.mode_for(enforcing, RULE) == "enforce"
    assert gatemodes.mode_for(enforcing, SECOND) == "observe"
    assert gatemodes.mode_for({"gates": {"modes": {}}}, RULE) == "observe"

    # Schema-validated: a real profile file loads and its map is what runs.
    loaded = _load(tmp_path, _blocks(
        "gates:", "  modes:", f"    {RULE}: enforce", f"    {SECOND}: observe"))
    assert gatemodes.mode_for(loaded, RULE) == "enforce"
    assert gatemodes.mode_for(loaded, SECOND) == "observe"

    # An unknown id refuses the profile at load, naming it.
    with pytest.raises(ContractError) as refused:
        _load(tmp_path, _blocks("gates:", "  modes:", "    no_such_rule: enforce"))
    assert "no_such_rule" in str(refused.value)

    # The safety floor, by id: the test's own list, and the ids real.
    assert gatemodes.NEVER_OBSERVABLE == frozenset(f126.FLOOR)
    for rule_id in sorted(f126.FLOOR):
        assert _carries(rule_id), f"{rule_id} is not an id the code carries"

    # Naming one in the map refuses the profile — either mode, each named,
    # and named AS a floor rule: this check stands on its own even though
    # a floor id can never be registered (the refusal below).
    for rule_id in sorted(f126.FLOOR):
        for mode in ("enforce", "observe"):
            with pytest.raises(ContractError) as refused:
                _load(tmp_path, _blocks(
                    "gates:", "  modes:", f"    {rule_id}: {mode}"))
            assert rule_id in str(refused.value), (rule_id, mode)
            assert "never observable" in str(refused.value), (rule_id, mode)

    # A registry entry that tries to register one fails where it registers.
    for rule_id in sorted(f126.FLOOR):
        with pytest.raises(gatemodes.GateModeError) as refused:
            gatemodes.register(gatemodes.Rule(rule_id, "tries the floor"))
        assert rule_id in str(refused.value) and "never observable" in str(refused.value)
    assert not set(f126.FLOOR) & set(gatemodes.RULES)  # none of them landed

    # Config spelling: each refuses at load — never a silent enforce or
    # observe. (The message names the id or the key at fault.)
    for gates, named in (
        (_blocks("gates:", "  modes:", f"    {RULE}: Observe"), RULE),
        (_blocks("gates:", "  modes:", f"    {RULE}: enforced"), RULE),
        (_blocks("gates:", "  modes:", f"    {RULE}: ENFORCE"), RULE),
        (_blocks("gates:", "  modes:", f"    {RULE}:"), RULE),          # null
        (_blocks("gates:", "  modes:", f"    {RULE}: [enforce]"), RULE),
        (_blocks("gates:", "  modes:", f"    - {RULE}"), "modes"),     # a list
        (_blocks("gates:", "  modes:", "    - enforce"), "modes"),
        (_blocks("gates:"), "gates"),                                  # null
        (_blocks("gates:", "  modes:"), "modes"),                      # null
        (_blocks("gates:", "  modes: observe"), "modes"),
        (_blocks("gates: observe"), "gates"),
        (_blocks("gates: []"), "gates"),
        (_blocks("gates: {}"), "modes"),
        (_blocks("gates:", "  modes: {}"), None),                      # stands
        (_blocks("gates:", "  mode: {}"), "mode"),
        (_blocks("gates:", "  modes: {}", "  other: 1"), "other"),
        (_blocks("gates:", "  modes:", f"    {RULE}: enforce",
                 "    1_bad: enforce"), "1_bad"),
        (_blocks("gates:", "  modes:", f"    {RULE}: 1"), RULE),
        (_blocks("gates:", "  modes:", f"    {RULE}: true"), RULE),
    ):
        if named is None:
            assert gatemodes.mode_for(_load(tmp_path, gates), RULE) == "observe"
            continue
        with pytest.raises(ContractError) as refused:
            _load(tmp_path, gates)
        assert named in str(refused.value), (gates, str(refused.value))

    # Without the loader (a hand-built profile): the same refusals where
    # the mode is read — a bad map never answers decide(), for any rule
    # (the map is refused whole, never entry by entry). Each rule of the
    # map is named by its OWN message: a misshapen id is not read as an
    # unregistered one, nor a floor id as either.
    floor_id = sorted(f126.FLOOR)[0]
    spelling = "a mode is exactly 'observe' or 'enforce'"
    for profile, named, phrase in (
        ({"gates": {"modes": {RULE: "enforce", "no_such_rule": "observe"}}},
         "no_such_rule", "not a registered rule"),
        ({"gates": {"modes": {floor_id: "observe"}}}, floor_id, "never observable"),
        ({"gates": {"modes": {RULE: "Observe"}}}, RULE, spelling),
        ({"gates": {"modes": {RULE: None}}}, RULE, spelling),
        ({"gates": {"modes": [RULE]}}, "modes", "must be a mapping"),
        ({"gates": {"modes": {"1_bad": "observe"}}}, "1_bad", "not a rule id"),
        ({"gates": {"modes": {"Bad-Id": "observe"}}}, "Bad-Id", "not a rule id"),
        ({"gates": {"modes": {True: "observe"}}}, "True", "not a rule id"),
        ({"gates": None}, "gates", "gates is null"),
        ({"gates": {RULE: "enforce"}}, RULE, "not a known key"),
        ({"gates": "enforce"}, "gates", "gates must be a mapping"),
        ({"gates": {}}, "gates", "declares no modes"),
    ):
        for rule_id in (RULE, SECOND):
            with pytest.raises(gatemodes.GateModeError) as refused:
                gatemodes.decide(profile, rule_id, "would refuse")
            assert named in str(refused.value) and phrase in str(refused.value), profile
            with pytest.raises(gatemodes.GateModeError,
                               match=re.escape(phrase)):
                gatemodes.mode_for(profile, rule_id)

    # A floor rule smuggled PAST register (the registry is a plain
    # mapping) still cannot act: the decision point itself refuses it.
    with monkeypatch.context() as smuggled:
        smuggled.setattr(gatemodes, "RULES", {
            **gatemodes.RULES, "credential_added": gatemodes.Rule(
                "credential_added", "smuggled", layer="L0",
                scan=lambda profile, changes, task: [Finding("credential_added", "x")])})
        assert "credential_added" in gatemodes.RULES
        with pytest.raises(gatemodes.GateModeError, match="never observable"):
            gatemodes.decide({}, "credential_added", "would refuse")
        with pytest.raises(gatemodes.GateModeError, match="never observable"):
            gatemodes.scan_findings({}, [], {})
        with pytest.raises(gatemodes.GateModeError, match="never observable"):
            gatemodes.decide({"gates": {"modes": {"credential_added": "observe"}}},
                             "credential_added", "would refuse")

    # An unregistered rule — or anything but a rule id — has no mode to ask.
    for asked in ("no_such_rule", ["x"], None, 7):
        with pytest.raises(gatemodes.GateModeError, match="not a registered rule"):
            gatemodes.decide({}, asked, "would refuse")


# --------------------------------------------------------------------------
# AC-2 — observe records would_refuse and changes nothing else
# --------------------------------------------------------------------------

def test_ac_2(tmp_path: Path, monkeypatch):
    f126.install(monkeypatch)
    import factory.gatemodes as gatemodes

    # The table holds a fixture for EVERY registered rule — and the check
    # itself is proven on a rule that has none.
    assert f126.unfixtured(gatemodes.rules()) == []
    with monkeypatch.context() as probe:
        probe.setattr(gatemodes, "RULES", {
            **gatemodes.RULES,
            f126.ORPHAN: gatemodes.Rule(f126.ORPHAN, "registered, no row")})
        assert f126.unfixtured(gatemodes.rules()) == [f126.ORPHAN]

    for rule_id, fixture in f126.RULE_FIXTURES.items():
        runs = f126.in_three_modes(tmp_path, rule_id, monkeypatch, fixture=fixture)
        absent, observe, enforce = (runs[name] for name in
                                    ("absent", "observe", "enforce"))
        for run in runs.values():
            assert run.result.outcome == "pr_opened", (run.name, run.result)
            assert run.pr is not None
        assert absent.outcomes() == [("fail", 1, None), ("pass", 2, None)]

        # Absent and observe are the same run, everywhere a reader looks.
        if fixture.verify is None:
            _same_run(absent, observe, rounds=2)
        else:
            # verify_failed refuses on a verify that fails in round 1 and
            # PASSES in round 2 (the trip's marker is gone). A passing
            # verify adds its evidence to the PR in any mode (F-128 AC-3),
            # so observe's PR carries a Testing section absent's cannot:
            # that section is lifted out and named, and everything else
            # goes through the same oracle, whole.
            testing, rest = f126.split_testing_section(observe.pr.body)
            assert testing is not None and "evidence.txt" in testing
            _same_run(absent, observe, rounds=2, other_pr_body=rest)

        # Only observe has would_refuse: round 1's record names the rule,
        # its reason, the run, the attempt and the head it judged.
        head = observe.head(1)
        run_id = observe.attempts[0]["run_id"]
        record = f126.would_refuse(rule_id, fixture.reason, run_id=run_id,
                                   attempt_no=1, head_sha=head,
                                   layer=fixture.layer, file=fixture.file,
                                   line=fixture.line)
        assert observe.reports[0]["would_refuse"] == [record]
        assert "would_refuse" not in observe.reports[1]  # round 2 trips nothing
        assert observe.would_refuse() == [record]
        assert re.fullmatch(r"[0-9a-f]{40}", head)
        # ...in the trace, the same record as its own event
        traced = [_record(event) for event in observe.trace()
                  if event.get("type") == "would_refuse"]
        assert traced == [record]
        assert not [event for event in absent.trace()
                    if event.get("type") == "would_refuse"]
        # ...and nowhere else: not the PR, not the fix list.
        assert fixture.reason not in observe.pr.body and "would_refuse" not in observe.pr.body
        fix_prompt = observe.seats.prompts("implementer")[1]
        assert rule_id not in fix_prompt and fixture.reason not in fix_prompt
        assert f126.FINDING_TEXT in fix_prompt  # the fix list is the review's

        # Enforce refuses: its layer fails on the rule's own finding, no reviewer
        # runs in round 1, the fix list carries it, and nothing is recorded.
        first = enforce.layer(0, fixture.layer)
        assert first["verdict"] == "fail"
        assert [(f["id"], f["file"], f["line"], f["text"])
                for f in first["findings"]] == [
            (rule_id, fixture.file, fixture.line, fixture.reason)]
        assert enforce.seats.seats().index("reviewer") > 1
        fix_prompt = enforce.seats.prompts("implementer")[1]
        assert f"[{fixture.layer} {rule_id}] {fixture.reason}" in fix_prompt
        if fixture.file is not None:
            assert f"({fixture.file}:{fixture.line})" in fix_prompt
        assert enforce.would_refuse() == []
        assert all("would_refuse" not in report for report in enforce.reports)
        assert not [event for event in enforce.trace()
                    if event.get("type") == "would_refuse"]
        assert absent.would_refuse() == []


def test_modes_are_per_rule(tmp_path: Path, monkeypatch):
    """One map, one mode per rule: the same diff trips both test rules;
    enforced, the first refuses; observing, the second only records."""
    run = f126.script_round(tmp_path, "both", monkeypatch,
                            trip={"impl.py": f126.IMPL_TRIP_BOTH},
                            modes={RULE: "enforce"})
    assert run.result.outcome == "pr_opened"
    assert [f["id"] for f in run.layer(0, "L0")["findings"]] == [RULE]
    assert [(entry["rule"], entry["line"]) for entry in run.reports[0]["would_refuse"]] == [
        (SECOND, f126.MARKER_LINE + 1)]
    # Both fixed in round 2: nothing is recorded, nothing is refused.
    assert "would_refuse" not in run.reports[1]
    assert run.layer(1, "L0")["verdict"] == "pass"

    # The other way round.
    run = f126.script_round(tmp_path, "both-2", monkeypatch,
                            trip={"impl.py": f126.IMPL_TRIP_BOTH},
                            modes={RULE: "observe", SECOND: "enforce"})
    assert [f["id"] for f in run.layer(0, "L0")["findings"]] == [SECOND]
    assert [entry["rule"] for entry in run.reports[0]["would_refuse"]] == [RULE]


def _raising_scan(profile, changes, task):
    raise RuntimeError("the scan exploded")


def test_an_observing_scan_that_raises_changes_nothing(tmp_path: Path, monkeypatch):
    """Inert under failure too: an observing rule whose scan cannot run is
    recorded and the gate goes on; an enforcing one's failure fails the
    gate, as any gate error does."""
    gatemodes = _gatemodes()
    quiet = (RULE, SECOND)  # only the raising rule is registered
    raising = gatemodes.Rule(f126.HEAD_RULE, "a scan that raises",
                             layer="L0", scan=_raising_scan)
    absent = f126.script_round(tmp_path, "raise-absent", monkeypatch, without=quiet)
    observe = f126.script_round(tmp_path, "raise-observe", monkeypatch,
                                without=quiet, extra=[raising])
    _same_run(absent, observe, rounds=2)
    errors = observe.would_refuse()
    assert [error["rule"] for error in errors] == [f126.HEAD_RULE] * 2
    assert all(error["error"] is True and error["layer"] == "L0"
               and "RuntimeError: the scan exploded" in error["reason"]
               for error in errors)
    assert [error["attempt"] for error in errors] == [1, 2]
    # Round 2 rewrote nothing (the stub's plain impl.py was already
    # there), so the branch holds one commit: both passes judged it.
    assert [error["head_sha"] for error in errors] == [observe.head(2)] * 2
    assert not [event for event in absent.trace() if event.get("type") == "would_refuse"]

    enforce = f126.script_round(tmp_path, "raise-enforce", monkeypatch,
                                without=quiet, extra=[raising],
                                modes={f126.HEAD_RULE: "enforce"})
    assert enforce.result.outcome == "error"
    assert enforce.attempts[-1]["escalation"] == "orchestrator_error"
    assert enforce.pr is None and enforce.env.remote_branches() == ["main"]


def test_a_record_carries_no_secret(tmp_path: Path, monkeypatch):
    """A reason is text about a diff a session wrote, and a rule may echo
    the line it objects to. The implementer puts the run's seat token and
    a credential shape on the tripping line; the record — stored by the
    credential escalation's exit — the trace line and the report page
    carry neither. Two layers, each proven alone: the token by the run's
    own scrub, the credential shape by the record's redaction at birth
    (the trace and the page redact again)."""
    import factory.orchestrator as orchestrator
    from factory.trace import trace_path

    key = fake_aws_key("f126-record")
    f126.install(monkeypatch, without=(RULE, SECOND), extra=[f126.echo_rule()])
    monkeypatch.setattr(orchestrator, "run_secrets",
                        lambda profile, config=None: (SEAT_TOKEN,))
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.run_secrets",
                        lambda profile, config=None: (SEAT_TOKEN,))
    monkeypatch.setattr("factory.pipeline.acceptrecovery.run_secrets", orchestrator.run_secrets)

    monkeypatch.setattr("factory.pipeline.runsupport.run_secrets", orchestrator.run_secrets)

    env = Env72(tmp_path / "scrub")
    line = f"# {f126.MARKER} ref {SEAT_TOKEN} key {key}\n"
    seats = Seats(impl_files=[{"impl.py": IMPL_GOOD + line}])
    result = env.run(seats)
    # The credential sentinel escalates: nothing is pushed, the round's
    # report (with its record) is what the owner reads.
    assert result.outcome == "needs_human", result
    assert result.escalation == "credential_added"
    assert env.prs == [] and env.remote_branches() == ["main"]
    task = env.task()
    stored = [Path(a["validator_report"]).read_text()
              for a in task["attempts"] if a.get("validator_report")]
    records = [record for text in stored
               for record in json.loads(text).get("would_refuse") or []]
    assert [record["rule"] for record in records] == [f126.ECHO_RULE]
    reason = records[0]["reason"]
    assert SEAT_TOKEN not in reason and key not in reason
    assert "[redacted]" in reason and "ref " in reason  # redacted, not dropped
    # The record itself redacts at birth — the layer the accept round
    # relies on (it holds no run secrets to scrub with).
    born = _gatemodes().would_refuse(f126.ECHO_RULE, f"line: key {key}")
    assert key not in born["reason"] and "[redacted]" in born["reason"]
    assert all(SEAT_TOKEN not in text and key not in text for text in stored), \
        "the token reached a stored report"
    trace = trace_path(env.root, "fixture", task["attempts"][0]["run_id"]).read_text()
    assert "would_refuse" in trace
    assert SEAT_TOKEN not in trace and key not in trace
    from factory import status

    page = status.render_gates_report(status.gates_report(
        load_tasks(env.queue_path), factory_root=env.root, repo=env.repo,
        profile=load_profile(env.queue_path.parent / "project.yaml")))
    assert "would have refused" in page
    assert SEAT_TOKEN not in page and key not in page


def test_records_survive_every_round_exit(tmp_path: Path, monkeypatch):
    """A round that observes and then escalates parks with its record: the
    report the owner judges from carries it, and the escalation PR does
    not."""
    f126.install(monkeypatch)
    env = Env72(tmp_path / "park", tasks=[f126.dependency_task()])
    seats = Seats(impl_files=[{"impl.py": f126.IMPL_TRIP,
                               "pyproject.toml": f126.PYPROJECT_WITH_DEP}])
    result = env.run(seats)
    assert result.outcome == "needs_human", result
    assert result.escalation == "new_dependency"
    report = json.loads(Path(env.task()["attempts"][0]["validator_report"]).read_text())
    assert [entry["rule"] for entry in report["would_refuse"]] == [RULE]
    assert report["L0"]["verdict"] == "pass"  # observe refused nothing
    assert f126.RULE_FIXTURES[RULE].reason not in env.prs[0].body


def test_every_stored_report_hands_the_records_over():
    """Every place the orchestrator stores a round's report passes the
    would-refuse records beside the layers — except the two that run
    before any gate could observe one (the implementer's quota abort and
    a scope request). A new store site that forgets them is named here."""
    sites: dict = {}
    per_module: dict = {}
    # F-55 S2c-3: the review's six store sites moved out of the orchestrator — the
    # verifier fan-out's starved wave and the too-large park to
    # factory/pipeline/reviewrun.py, and each review's two window stops to
    # factory/pipeline/reviewstops.py. S2d, slice B: the accept round's one store
    # moved to factory/pipeline/acceptrecovery.py. F-55 S2d-3: the L0 escalation's and
    # the arbiter parks' three stores moved to factory/pipeline/gaterun.py. The pin
    # reads each home and holds the count it finds there.
    for relative in ("factory/orchestrator.py", "factory/pipeline/reviewrun.py",
                    "factory/pipeline/reviewstops.py",
                    "factory/pipeline/acceptrecovery.py",
                    "factory/pipeline/gaterun.py"):
        tree = ast.parse((REPO / relative).read_text(encoding="utf-8"))
        per_module[relative] = 0
        for function in (node for node in ast.walk(tree)
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
            for call in ast.walk(function):
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id == "_store"):
                    per_module[relative] += (relative, call.lineno) not in sites
                    sites[relative, call.lineno] = (
                        function.name,
                        any(keyword.arg == "would_refuse" for keyword in call.keywords))
    assert per_module == {"factory/orchestrator.py": 5,
                          "factory/pipeline/reviewrun.py": 2,
                          "factory/pipeline/reviewstops.py": 4,
                          "factory/pipeline/acceptrecovery.py": 1,
                          "factory/pipeline/gaterun.py": 3}, per_module
    assert len(sites) >= 15, sorted(sites)
    exempt = sorted(name for name, hands in sites.values() if not hands)
    assert exempt == ["_phase_implement", "_phase_implement"], sites
    assert sum(hands for _, hands in sites.values()) == len(sites) - 2, sites


def test_an_accept_round_that_fails_keeps_the_records(tmp_path, monkeypatch):
    """The owner's accept round runs L0 too; when it fails later and
    stores its report, the observing rule's record is in it."""
    f126.install(monkeypatch)
    from factory.approve import ApprovalError, recover_task
    from factory.state import TaskQueue

    env = Env72(tmp_path / "accept", tasks=[f126.dependency_task()])
    seats = Seats(impl_files=[{"impl.py": f126.IMPL_TRIP,
                               "pyproject.toml": f126.PYPROJECT_WITH_DEP}])
    result = env.run(seats)
    assert result.outcome == "needs_human" and result.escalation == "new_dependency"
    branch = env.task()["links"]["branch"]
    head = env.remote_branch_sha(branch)
    gh = GhSeams([head])
    with pytest.raises(ApprovalError) as refused:
        recover_task(
            TaskQueue(env.queue_path), "T-1", accept=True, evidence="read the diff",
            factory_root=env.root, pr_head=gh.pr_head, pr_ready=gh.pr_ready,
            session_runner=Seats(reviews=(_verdict({
                "id": "R-1", "axis": "spec", "severity": "major",
                "file": "impl.py", "text": "not what the contract asks"}),)),
            confirm=lambda question: True, echo=lambda text: None)
    path = Path(re.search(r"accept round report: (\S+)", str(refused.value)).group(1))
    report = json.loads(path.read_text())
    run_id = re.fullmatch(r"(.+)-a0\.json", path.name).group(1)
    assert [(entry["rule"], entry["run_id"], entry["attempt"], entry["head_sha"])
            for entry in report["would_refuse"]] == [(RULE, run_id, 0, head)]
    assert report["L0"]["verdict"] == "pass"  # inert on this path too


def test_the_schema_types_the_block_on_its_own():
    """The schema refuses each bad spelling by itself, before any code
    reads the block: it is the first layer and the registry's check the
    second, so each is proven alone. (Which ids exist is the registry's
    to know — the schema admits any well-shaped id.)"""
    from jsonschema.exceptions import best_match

    from factory.contract import _build_validator

    schema = json.loads((REPO / "factory" / "data" / "schema"
                         / "project.schema.json").read_text())
    validator = _build_validator(schema["properties"]["gates"])

    def refusal(gates) -> "str | None":
        error = best_match(validator.iter_errors(gates))
        return None if error is None else error.message

    assert refusal({"modes": {RULE: "enforce"}}) is None
    assert refusal({"modes": {}}) is None
    assert refusal({"modes": {"no_such_rule": "observe"}}) is None
    for gates in (
        {}, None, [], "enforce",
        {"modes": None}, {"modes": []}, {"modes": "observe"},
        {"modes": {RULE: "Observe"}}, {"modes": {RULE: "enforced"}},
        {"modes": {RULE: None}}, {"modes": {RULE: 1}}, {"modes": {RULE: True}},
        {"modes": {RULE: ["enforce"]}},
        {"modes": {"1_bad": "observe"}}, {"modes": {"Bad-Id": "observe"}},
        {"modes": {"bad-id": "observe"}}, {"modes": {"bad id": "observe"}},
        {"modes": {"": "observe"}},
        {"mode": {}}, {"modes": {}, "other": 1},
    ):
        assert refusal(gates) is not None, gates
    error = best_match(validator.iter_errors({"modes": {RULE: "Observe"}}))
    assert list(error.absolute_path) == ["modes", RULE]  # the id is named
    error = best_match(validator.iter_errors({"modes": {"1_bad": "observe"}}))
    assert list(error.absolute_path) == ["modes"] and "1_bad" in error.message


def test_the_l0_report_keeps_the_records_out_of_its_sections():
    """The record never rides a layer: ``L0Report.to_dict()`` — the L0
    section every reader sees — is the same with and without records."""
    from factory.l0 import L0Report

    bare = L0Report(verdict="pass")
    with_records = L0Report(verdict="pass", would_refuse=[
        {"rule": RULE, "reason": "would have refused"}])
    assert bare.to_dict() == with_records.to_dict()
    assert "would_refuse" not in json.dumps(with_records.to_dict())
    assert with_records.would_refuse == [{"rule": RULE, "reason": "would have refused"}]


def test_a_scan_answers_under_its_own_id(monkeypatch):
    """A rule's refusal carries the rule's id: a scan that returns a
    finding under another id is refused, never merged into the findings
    nor recorded as the rule's own."""
    import factory.gatemodes as rules
    f126.install(monkeypatch)
    from factory.gates import Finding

    stray = rules.Rule(f126.HEAD_RULE, "answers under another id", layer="L0",
                       scan=lambda profile, changes, task: [
                           Finding("out_of_scope", "looks like another rule")])
    monkeypatch.setattr(rules, "RULES", {**rules.RULES, f126.HEAD_RULE: stray})
    with pytest.raises(rules.GateModeError, match=f126.HEAD_RULE) as refused:
        rules.scan_findings({}, [], {})
    assert "out_of_scope" in str(refused.value)


def test_register_refuses_what_cannot_stand(monkeypatch):
    rules = _gatemodes()
    f126.install(monkeypatch)

    for bad_id in ("Bad-Id", "1st", "with-dash", "with space", "", "UPPER"):
        with pytest.raises(rules.GateModeError) as refused:
            rules.register(rules.Rule(bad_id, "misshapen"))
        assert bad_id in str(refused.value)
    with pytest.raises(rules.GateModeError, match=RULE):
        rules.register(rules.Rule(RULE, "a second entry"))
    with pytest.raises(rules.GateModeError, match=SECOND):
        rules.register(rules.Rule(SECOND, "   "))
    with pytest.raises(rules.GateModeError, match="not callable"):
        rules.register(rules.Rule("f126_bad_scan", "scan is a string", scan="x"))
    assert {RULE, SECOND} <= {rule.id for rule in rules.rules()}


# --------------------------------------------------------------------------
# AC-3 — the report: would-refuse beside what happened
# --------------------------------------------------------------------------

def _snapshot(root: Path) -> dict:
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _no_sockets(*args, **kwargs):
    raise AssertionError("the report opened a network socket")


def _by_id(report: dict) -> dict:
    return {rule["id"]: rule for rule in report["rules"]}


def _rows(rule: dict) -> dict:
    return {entry["task"]: entry["outcome"] for entry in rule["entries"]}


def _world_report(world: f126.World, **overrides) -> dict:
    """The report over a world, read the way the CLI reads it."""
    from factory import status

    options = {"factory_root": world.root, "repo": world.repo,
               "profile": load_profile(world.queue_path.parent / "project.yaml")}
    return status.gates_report(load_tasks(world.queue_path), **{**options, **overrides})


def test_ac_3(tmp_path: Path, monkeypatch, capsys):
    f126.install(monkeypatch)
    from factory.cli import main

    world = f126.outcome_world(tmp_path)
    before = _snapshot(tmp_path)
    monkeypatch.setattr(socket, "socket", _no_sockets)

    def run_cli(*args: str) -> "tuple[int, str, str]":
        capsys.readouterr()
        code = main(["gates", "report", "--queue", str(world.queue_path),
                     "--factory-root", str(world.root), "--repo", str(world.repo),
                     *args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    code, out, err = run_cli()
    assert code == 0, err
    assert "T-MERGED" in out and "T-OPEN" in out
    report = _world_report(world)
    assert report["notes"] == []
    by_id = _by_id(report)
    assert list(by_id) == sorted(by_id)
    assert by_id[RULE]["mode"] == "observe"
    # Each would-refuse entry beside what then happened to that work.
    assert _rows(by_id[RULE]) == {
        "T-MERGED": "merged",
        "T-FIXED": "fixed in a later round",
        "T-WAIVED": "waived at merge",
        "T-REVERTED": "reverted",
        # reverted outranks a later round that no longer trips the rule
        "T-REVERTED-FIXED": "reverted",
        # ...and a waiver on the entry's head
        "T-WAIVED-REVERTED": "reverted",
        # a rule that names no layer cannot read "fixed in a later round"
        "T-NO-LAYER": "merged",
        # a later round that died before any gate ran is no fix
        "T-STOPPED": "still open",
    }
    assert _rows(by_id[SECOND]) == {"T-OPEN": "still open"}
    assert by_id[RULE]["counts"] == {
        "merged": 2, "fixed in a later round": 1, "waived at merge": 1,
        "reverted": 3, "still open": 1}
    no_layer = next(row for row in by_id[RULE]["entries"]
                    if row["task"] == "T-NO-LAYER")
    assert no_layer["later_status"] == "unknown"
    assert not any(row.get("later_status") for row in by_id[RULE]["entries"]
                   if row["task"] != "T-NO-LAYER")
    assert by_id[SECOND]["counts"]["still open"] == 1
    entry = by_id[RULE]["entries"][0]
    assert (entry["run_id"], entry["attempt"], entry["head_sha"]) == (
        "20261101T100000Z-a00001", 1, "ab12" * 10)
    assert entry["reason"] == f"{RULE}: would have refused" and entry["task"] == "T-MERGED"
    # Merged-then-reverted reads reverted, on a real revert commit.
    assert _rows(by_id[RULE])["T-REVERTED"] == "reverted"
    # The enforce-mode refusals the owner later overrode: the work merged
    # with the refusal standing — by either recorded fact.
    assert [(row["task"], row["why"]) for row in by_id[RULE]["overridden"]] == [
        ("T-OVERRIDE", "merged head's tree")]
    assert [(row["task"], row["why"]) for row in by_id[SECOND]["overridden"]] == [
        ("T-OVERRIDE-2", "last stored report")]
    assert by_id[RULE]["overridden"][0]["refusals"] == 1
    assert all(row["task"] != "T-REFUSED" for rule in report["rules"]
               for row in rule["overridden"])  # never merged: no override

    # Rendered: every outcome in the report's own words, the override too.
    for phrase in ("merged", "fixed in a later round", "waived at merge",
                   "reverted", "still open"):
        assert phrase in out, phrase
    assert "overrode" in out and "T-OVERRIDE" in out and "T-OVERRIDE-2" in out
    assert "whether a later round fixed it unknown" in out
    assert "T-REFUSED" not in out
    lines = out.splitlines()
    assert sum(line.startswith(f"{RULE} ") for line in lines) == 1
    assert any(line.startswith(f"{SECOND} ") for line in lines)

    # --rule: one rule's rows only.
    code, out, _ = run_cli("--rule", RULE)
    assert code == 0
    assert "T-OPEN" not in out and "T-MERGED" in out and "T-OVERRIDE-2" not in out
    code, out, _ = run_cli("--rule", SECOND)
    assert code == 0 and "T-OPEN" in out and "T-MERGED" not in out

    # A rule that is neither registered nor recorded is an error, the
    # known rules named.
    code, out, err = run_cli("--rule", "no_such_rule")
    assert code == 1 and out == ""
    assert "no_such_rule" in err and RULE in err

    # It read: nothing under the fixture changed — queue, reports, ledger,
    # the repository.
    assert _snapshot(tmp_path) == before


def test_report_reads_the_modes_off_the_profile(tmp_path, monkeypatch, capsys):
    f126.install(monkeypatch)
    from factory.cli import main

    world = f126.outcome_world(tmp_path)
    profile_path = world.queue_path.parent / "project.yaml"
    profile_path.write_text(f126.profile_text(
        tmp_path, "gates:\n  modes:\n"
                  f"    {RULE}: enforce\n    {f126.SECOND_RULE}: observe\n"))
    capsys.readouterr()
    code = main(["gates", "report", "--queue", str(world.queue_path),
                 "--factory-root", str(world.root), "--repo", str(world.repo)])
    out = capsys.readouterr().out
    assert code == 0
    report = _by_id(_world_report(world))
    assert (report[RULE]["mode"], report[SECOND]["mode"]) == ("enforce", "observe")
    line = next(line for line in out.splitlines() if line.startswith(f"{RULE} "))
    assert "enforce" in line
    line = next(line for line in out.splitlines() if line.startswith(f"{SECOND} "))
    assert "observe" in line


def test_report_says_what_it_could_not_read(tmp_path, monkeypatch, capsys):
    f126.install(monkeypatch)
    from factory.cli import main

    world = f126.outcome_world(tmp_path)

    # No git history to read: merged stands (links say so), a revert cannot
    # be known — said on the row and in the notes, never guessed.
    report = _world_report(world, repo=tmp_path / "not-a-repo")
    by_id = _by_id(report)
    assert _rows(by_id[RULE])["T-REVERTED"] == "merged"
    assert by_id[RULE]["entries"][3]["revert_status"] == "unknown"
    assert any("revert" in note for note in report["notes"])
    # ...and with the history, the same row reads reverted.
    again = _by_id(_world_report(world))
    assert _rows(again[RULE])["T-REVERTED"] == "reverted"
    assert again[RULE]["entries"][3].get("revert_status", "known") == "known"

    # An unreadable ledger: the waiver cannot be known — said, never guessed.
    ledger = world.root / "approvals" / "fixture.jsonl"
    lines = ledger.read_text().splitlines()
    ledger.write_text("\n".join(lines[:-1]) + "\n" + lines[-1][:-8] + "xxxxxxxx\n")
    report = _world_report(world)
    by_id = _by_id(report)
    assert _rows(by_id[RULE])["T-WAIVED"] == "merged"
    waived = next(entry for entry in by_id[RULE]["entries"] if entry["task"] == "T-WAIVED")
    assert waived["waiver_status"] == "unknown"
    assert any("ledger" in note for note in report["notes"])
    capsys.readouterr()
    code = main(["gates", "report", "--queue", str(world.queue_path),
                 "--factory-root", str(world.root), "--repo", str(world.repo)])
    out = capsys.readouterr().out
    assert code == 0 and "waiver" in out

    # A stored report whose finding id is malformed (an edited file) is
    # no rule and no crash.
    tasks = load_tasks(world.queue_path)["tasks"]
    odd = Path(tasks[0]["attempts"][0]["validator_report"])
    body = json.loads(odd.read_text())
    body["L0"]["findings"] = [{"id": [RULE], "text": "not an id"},
                              {"id": {"x": 1}, "text": "not an id"}]
    odd.write_text(json.dumps(body))
    assert [(row["task"], row["why"]) for row in
            _by_id(_world_report(world))[RULE]["overridden"]] == [
        ("T-OVERRIDE", "merged head's tree")]  # the real one, and nothing else
    capsys.readouterr()
    assert main(["gates", "report", "--queue", str(world.queue_path),
                 "--factory-root", str(world.root), "--repo", str(world.repo)]) == 0
    assert "T-OVERRIDE" in capsys.readouterr().out

    # A stored report the queue points at but that is not there.
    Path(tasks[0]["attempts"][0]["validator_report"]).unlink()
    report = _world_report(world)
    assert "T-MERGED" not in _rows(_by_id(report)[RULE])
    assert any("T-MERGED" in note for note in report["notes"])


def test_report_lists_a_rule_the_registry_dropped(tmp_path):
    """Stored records outlive their rule: a would-refuse entry whose rule
    is no longer registered is still listed, by id, as unregistered."""

    world = f126.outcome_world(tmp_path)  # the shipped registry: empty
    report = _world_report(world)
    by_id = _by_id(report)
    assert (by_id[RULE]["mode"], by_id[RULE]["registered"]) == ("unregistered", False)
    assert _rows(by_id[RULE])["T-REVERTED"] == "reverted"
    assert by_id[SECOND]["entries"][0]["task"] == "T-OPEN"


def test_report_escapes_what_it_prints(tmp_path, monkeypatch, capsys):
    f126.install(monkeypatch)
    """A reason is diff text a session wrote: it reaches the terminal
    escaped, one line, capped — and the queue file is never touched."""
    from factory.cli import main

    world = f126.outcome_world(tmp_path)
    task = load_tasks(world.queue_path)["tasks"][0]
    path = Path(task["attempts"][0]["validator_report"])
    report = json.loads(path.read_text())
    payload = "did a bad thing\r\n\x1b[31m\x1b[2J\x1b]52;c://x.y/z\x07 " + "z" * 600
    report["would_refuse"][0]["reason"] = payload
    path.write_text(json.dumps(report))
    capsys.readouterr()
    code = main(["gates", "report", "--queue", str(world.queue_path),
                 "--factory-root", str(world.root), "--repo", str(world.repo)])
    out = capsys.readouterr().out
    assert code == 0
    line = next(line for line in out.splitlines() if "did a bad thing" in line)
    assert "\x1b" not in out and "\r" not in out
    assert "z" * 600 not in line and "zzzzzzzz" in line  # capped, not dropped
    assert "did a bad thing" in line and "\\x0d\\x0a\\x1b" in line  # controls visible
    assert _by_id(_world_report(world))[RULE]["entries"][0]["outcome"] == "merged"


def test_report_on_a_project_with_nothing_to_show(tmp_path, capsys, monkeypatch):
    """Day one of a project: no rule is registered and no stored report
    holds a record. The page says so and exits 0. (Found on the real
    data: the first run against the owner's own projects, whose registry
    is empty, refused with "no rule None".)"""
    from factory import gatemodes
    from factory.cli import main

    monkeypatch.setattr(gatemodes, "RULES", {})
    monkeypatch.setattr(gatemodes, "RULE_MODULES", ())

    world = f126.outcome_world(tmp_path)
    for task in load_tasks(world.queue_path)["tasks"]:
        for attempt in task["attempts"]:
            path = Path(attempt["validator_report"])
            stored = json.loads(path.read_text())
            stored.pop("would_refuse", None)
            path.write_text(json.dumps(stored))
    argv = ["gates", "report", "--queue", str(world.queue_path),
            "--factory-root", str(world.root), "--repo", str(world.repo)]
    capsys.readouterr()
    code = main(argv)
    out = capsys.readouterr().out
    assert code == 0, out
    assert "No observable rule is registered" in out
    assert "→" not in out and "could not be read" not in out
    report = _world_report(world)
    assert report["rules"] == [] and report["notes"] == []
    # ...and a rule asked for by name is still an error, with none known.
    capsys.readouterr()
    assert main([*argv, "--rule", RULE]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "(rules: none)" in captured.err


def test_report_refuses_an_unreadable_queue(tmp_path, capsys):
    from factory.cli import main

    path = tmp_path / "tasks.json"
    path.write_text("{not json")
    capsys.readouterr()
    code = main(["gates", "report", "--queue", str(path),
                 "--factory-root", str(tmp_path), "--repo", str(tmp_path)])
    captured = capsys.readouterr()
    assert code == 1 and captured.out == ""
    assert captured.err.startswith("factory gates report:")


# --------------------------------------------------------------------------
# AC-4 — promotion is the owner's, by profile re-approval
# --------------------------------------------------------------------------

def _run_unapproved(env: Env72, seats):
    """``run_once`` the way ``Env72.run`` does, minus its recorded
    approvals: the ledger holds exactly what the test put there."""
    from factory.mergeorder import Protection
    from factory.orchestrator import run_once

    return run_once(
        env.queue_path, factory_root=env.root, session_runner=seats,
        open_pr=env.open_pr, now=lambda: OFF_PEAK,
        protection=lambda r, b: Protection(checked=True, strict=True),
        pr_state=lambda url: "open")


class _ProfileSeats(Seats):
    """``Seats`` that also records the profile each session was handed."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.profiles: list = []

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        self.profiles.append((seat, profile))
        return super().__call__(seat, prompt, run_dir, profile, **kwargs)


class _NoSeats:
    def __init__(self):
        self.calls: list = []

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        self.calls.append(seat)
        raise AssertionError(f"a {seat} session started")


def test_ac_4(tmp_path: Path, monkeypatch):
    f126.install(monkeypatch)
    gatemodes = _gatemodes()
    from factory.approvals import require_profile_approval

    # A scripted session edits gates.modes in the profile the run clones.
    env = Env72(tmp_path / "self-promote")
    profile_path = env.repo / ".factory" / "project.yaml"
    original = profile_path.read_bytes()
    owner = load_profile(profile_path)
    edited = copy.deepcopy(owner)
    edited["gates"] = {"modes": {RULE: "enforce"}}
    seats = _ProfileSeats(
        impl_files=[{".factory/project.yaml": yaml.safe_dump(edited)}] * 2,
        reviews=(_verdict(),))
    result = env.run(seats)
    assert result.outcome == "needs_human", result
    assert result.escalation == "protected_path_touched"

    # Refused as a protected-path change, on both rounds.
    task = env.task()
    assert len(task["attempts"]) == 2
    for attempt in task["attempts"]:
        l0 = json.loads(Path(attempt["validator_report"]).read_text())["L0"]
        assert ("protected_path_touched", ".factory/project.yaml") in [
            (finding["id"], finding["file"]) for finding in l0["findings"]]
    assert task["attempts"][0]["outcome"] == "fail"
    # The guarded class keeps no work: nothing pushed, no PR.
    assert env.prs == [] and env.remote_branches() == ["main"]

    # The run's profile is still the owner's: every seat was handed the
    # profile the run loaded, and the owner's file did not change.
    assert [seat for seat, _profile in seats.profiles] == ["implementer"] * 2
    assert all(profile == owner for _seat, profile in seats.profiles)
    assert profile_path.read_bytes() == original
    assert gatemodes.mode_for(owner, RULE) == "observe"

    # Promotion is a profile change: the owner's word is needed again.
    env = Env72(tmp_path / "reapprove")
    profile_path = env.repo / ".factory" / "project.yaml"
    original = profile_path.read_text()
    ledger_approve(env.root, env.queue_path)
    require_profile_approval(load_profile(profile_path), env.root, origin="test")
    profile_path.write_text(original + "gates:\n  modes:\n"
                            f"    {RULE}: enforce\n")
    promoted = load_profile(profile_path)
    assert gatemodes.mode_for(promoted, RULE) == "enforce"
    with pytest.raises(ContractError) as refused:
        require_profile_approval(promoted, env.root, origin="test")
    assert "gates" in str(refused.value)
    # ...and what the owner is asked to approve shows the mode: the
    # approval prompt lists the group and every rule in it.
    from factory.approve import render_profile_security

    shown = render_profile_security(promoted).splitlines()
    block = shown[shown.index("  gates:"):]
    block = block[:next((i for i, line in enumerate(block[1:], 1)
                         if line.startswith("  ") and not line.startswith("    ")),
                        len(block))]
    assert any(RULE in line and "enforce" in line for line in block), shown[-6:]
    # ...so a run under it refuses before any session starts.
    no_seats = _NoSeats()
    with pytest.raises(ContractError, match="gates"):
        _run_unapproved(env, no_seats)
    assert no_seats.calls == []
    # ...and only the owner's own `factory approve --profile` clears it:
    # the real approval shows the group, records it, and the profile runs.
    from factory.approve import approve_profile

    shown = []
    approve_profile(promoted, env.root, approved_by="owner",
                    confirm=lambda question: True, echo=shown.append)
    assert any(line == "  gates:" for line in "\n".join(shown).splitlines())
    require_profile_approval(promoted, env.root, origin="test")
    assert _run_unapproved(env, Seats(impl_files=[{"impl.py": IMPL_GOOD}])).outcome == "pr_opened"
    # A demotion is the same change: the owner's word is needed again.
    profile_path.write_text(original + "gates:\n  modes:\n"
                            f"    {RULE}: observe\n")
    with pytest.raises(ContractError, match="gates"):
        require_profile_approval(load_profile(profile_path), env.root, origin="test")

    # No run, session or command changes a mode: the registry has no
    # writer, and reading a mode leaves the profile as it was.
    writers = [name for name, value in vars(gatemodes).items()
               if callable(value) and re.search(
                   r"^(set_|promote|write_|update_|unregister|remove_|clear_|demote)",
                   name)]
    assert writers == []
    # ...and no command does: the gates group holds the report and nothing
    # that writes.
    import argparse

    from factory.cli import build_parser

    def subparsers(parser: argparse.ArgumentParser) -> dict:
        for action in parser._actions:  # noqa: SLF001 — argparse has no API
            if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
                return dict(action.choices)
        return {}

    assert list(subparsers(subparsers(build_parser())["gates"])) == ["report"]
    frozen = {"gates": {"modes": {RULE: "enforce", SECOND: "observe"}}}
    before = copy.deepcopy(frozen)
    assert gatemodes.decide(frozen, RULE, "x") == "enforce"
    assert gatemodes.decide(frozen, SECOND, "y") == "observed"
    assert gatemodes.scan_findings(frozen, [], {}) == ([], [])
    assert frozen == before


def test_no_rule_that_exists_today_is_observable():
    """No real rule is converted by this work order: the shipped registry
    holds none of the refusal ids the factory carried when observe mode
    was introduced. Making one observable is an owner decision that edits
    the list."""
    gatemodes = _gatemodes()
    for rule_id in sorted(f126.EXISTING_RULES):
        assert _carries(rule_id), f"{rule_id} is not an id the code carries"
    assert not set(f126.EXISTING_RULES) & set(gatemodes.RULES), sorted(
        set(f126.EXISTING_RULES) & set(gatemodes.RULES))


# --------------------------------------------------------------------------
# review round 1 — the registry is whole in every process
# --------------------------------------------------------------------------

# A module that owns one rule and registers it at import: what F-128, F-129
# and F-131 add (and list in RULE_MODULES).
_RULE_OWNER = """\
from factory import gatemodes
from factory.gates import Finding


def scan(profile, changes, task):
    return [Finding("{rule}", "{rule}: refuses", file="impl.py", line=1)
            for change in changes if change.path == "impl.py"]


gatemodes.register(gatemodes.Rule("{rule}", "owned by this module",
                                  layer="L0", scan=scan))
"""

# In a fresh interpreter: list the rule modules, make ONE first read of the
# registry, and report what happened — the rule modules imported, the
# answer, or the refusal. Whichever way a process reads the registry first,
# that read finds it whole.
_FIRST_READ_SCRIPT = """\
import json, sys
from factory import gatemodes
gatemodes.RULE_MODULES = tuple(json.loads(sys.argv[2]))
before = sorted(m for m in sys.modules if m.startswith("f126_"))
entry = sys.argv[3]
out = {"before": before}
try:
    if entry == "loader":
        from factory.profile import load_profile
        out["mode"] = gatemodes.mode_for(load_profile(sys.argv[1]), "f126_owned_a")
    elif entry == "rules":
        out["rules"] = [rule.id for rule in gatemodes.rules()]
    elif entry == "mode_for":
        import yaml
        with open(sys.argv[1], encoding="utf-8") as handle:
            profile = yaml.safe_load(handle)
        out["mode"] = gatemodes.mode_for(profile, "f126_owned_a")
    elif entry == "scan":
        findings, records = gatemodes.scan_findings({}, [], {})
        out["scan"] = [len(findings), len(records)]
    elif entry == "report":
        from factory import status
        out["report"] = [rule["id"] + ":" + rule["mode"]
                         for rule in status.gates_report(
                             {"project": "fixture", "tasks": []},
                             factory_root=sys.argv[4], repo=None,
                             profile={})["rules"]]
except Exception as exc:
    out["error"] = f"{type(exc).__name__}: {exc}"
out["owners"] = sorted(m for m in sys.modules if m.startswith("f126_"))
print(json.dumps(out))
"""

# In a fresh interpreter: what importing the registry module alone brought
# in of the package.
_IMPORTS_ALONE_SCRIPT = """\
import json, sys
import factory.gatemodes
print(json.dumps(sorted(m for m in sys.modules if m.startswith("factory."))))
"""

# How a process can read the registry first: the profile loader (which
# imports nothing else of the package), and each registry entry point.
_FIRST_READS = ("loader", "rules", "mode_for", "scan", "report")


def _write_owner(directory: Path, module: str, rule: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{module}.py").write_text(_RULE_OWNER.format(rule=rule))


def _fresh_interpreter(script: str, *argv: str, pythonpath: Path) -> dict:
    """Run ``script`` in a new interpreter that has imported nothing but
    what the script itself imports, and parse the JSON it prints."""
    env = {**os.environ, "PYTHONPATH": f"{pythonpath}{os.pathsep}{REPO}"}
    proc = subprocess.run([sys.executable, "-c", script, *argv], cwd=REPO,
                          env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-1500:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _owners_world(tmp_path: Path) -> "tuple[Path, Path]":
    """Two rule modules, each owning one rule, and a profile naming both."""
    owners = tmp_path / "owners"
    _write_owner(owners, "f126_owner_a", "f126_owned_a")
    _write_owner(owners, "f126_owner_b", "f126_owned_b")
    profile = tmp_path / "profile.yaml"
    profile.write_text(f126.profile_text(tmp_path, _blocks(
        "gates:", "  modes:", "    f126_owned_a: enforce",
        "    f126_owned_b: observe")))
    return owners, profile


@pytest.mark.parametrize("entry", _FIRST_READS)
def test_the_registry_is_whole_whatever_is_read_first(tmp_path, entry):
    """Review round 1 (A1). A rule registers when the module that owns it is
    imported, and the profile loader imports nothing else of the package:
    left so, the same profile would load in a run and refuse under
    `factory approve --profile` or `factory doctor`. RULE_MODULES names the
    owner modules, and whichever way a process reads the registry first,
    that read imports them — each entry point is proven first in its own
    interpreter, because a later read only sees what an earlier one did."""
    owners, profile = _owners_world(tmp_path)
    out = _fresh_interpreter(_FIRST_READ_SCRIPT, str(profile),
                             '["f126_owner_a", "f126_owner_b"]', entry,
                             str(tmp_path / "root"), pythonpath=owners)
    assert "error" not in out, (entry, out)
    assert out["before"] == [], (entry, out)
    assert out["owners"] == ["f126_owner_a", "f126_owner_b"], (entry, out)
    key, value = {
        "loader": ("mode", "enforce"),
        "rules": ("rules", ["f126_owned_a", "f126_owned_b"]),
        "mode_for": ("mode", "enforce"),
        "scan": ("scan", [0, 0]),
        "report": ("report", ["f126_owned_a:observe", "f126_owned_b:observe"]),
    }[entry]
    assert out.get(key) == value, (entry, out)


@pytest.mark.parametrize("entry", _FIRST_READS)
def test_a_broken_rule_module_fails_closed(tmp_path, entry):
    """Review round 1 (A1). A rule module that cannot be imported is not
    skipped — the registry would be quietly missing a rule — and a missing
    one is the same case: every read of the registry refuses, naming the
    module."""
    owners, profile = _owners_world(tmp_path)
    (owners / "f126_broken_owner.py").write_text(
        "raise ImportError('the rule module is broken')\n")
    (owners / "f126_missing_owner.py").unlink(missing_ok=True)
    for module in ("f126_broken_owner", "f126_missing_owner"):
        out = _fresh_interpreter(_FIRST_READ_SCRIPT, str(profile),
                                 json.dumps([module]), entry,
                                 str(tmp_path / "root"), pythonpath=owners)
        assert module in out["error"], (entry, module, out)
        assert out["owners"] == [], (entry, module, out)
    expected = "ContractError:" if entry == "loader" else "GateModeError:"
    assert out["error"].startswith(expected), (entry, out)
    broken = _fresh_interpreter(_FIRST_READ_SCRIPT, str(profile),
                                '["f126_broken_owner"]', entry,
                                str(tmp_path / "root"), pythonpath=owners)
    assert "the rule module is broken" in broken["error"], (entry, broken)


def test_the_registry_module_imports_no_rule_owner():
    """Review round 1 (A1, the second trap). A module that owns a rule
    imports the registry to register it; that works only if the dependency
    runs one way. The registry module imports nothing else of the package
    at import time."""
    modules = _fresh_interpreter(_IMPORTS_ALONE_SCRIPT, pythonpath=REPO)
    owners = {"factory.sentinels", "factory.l0", "factory.l1", "factory.l2",
              "factory.orchestrator", "factory.contract", "factory.session",
              "factory.approve", "factory.status", "factory.sandbox"}
    assert "factory.gatemodes" in modules, modules
    assert not owners & set(modules), sorted(owners & set(modules))


def test_only_listed_modules_register_rules():
    """Review round 1 (A1). A module that calls register() owns a rule, so
    the registry must import it: an owner missing from RULE_MODULES would
    make the registry depend on import order again. Rules registered from
    the tests are no owner modules."""
    gatemodes = _gatemodes()
    listed = set(gatemodes.RULE_MODULES)
    unlisted = []
    for path in sorted((REPO / "factory").rglob("*.py")):
        if path == REPO / "factory" / "gatemodes.py":
            continue  # the registry itself
        module = ".".join(path.relative_to(REPO).with_suffix("").parts)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            registers = (
                (isinstance(function, ast.Name) and function.id == "register")
                or (isinstance(function, ast.Attribute)
                    and function.attr == "register"))
            if registers and module not in listed:
                unlisted.append(f"{module}:{node.lineno}")
    assert not unlisted, (
        "a module under factory/ calls register() but RULE_MODULES does not "
        f"list it: {unlisted}")
    # ...and every listed module is a real one the registry can import.
    for name in sorted(listed):
        assert importlib.util.find_spec(name) is not None, name


def _own_nodes(func: ast.FunctionDef):
    """Every node of a function's own statements, nested scopes left out
    (their names are theirs)."""
    pending = list(func.body)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef, ast.Lambda)):
            pending.extend(ast.iter_child_nodes(node))


def _first_bound(func: ast.FunctionDef) -> dict:
    """Each name the function itself binds, with the first line it binds
    it on: parameters, then every assignment, loop, with, except or import
    target outside the nested functions."""
    arguments = [*func.args.posonlyargs, *func.args.args,
                 *func.args.kwonlyargs, func.args.vararg, func.args.kwarg]
    bound = {arg.arg: func.lineno for arg in arguments if arg is not None}
    for node in _own_nodes(func):
        names = []
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names = [node.id]
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names = [node.name]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.asname or alias.name.split(".")[0]
                     for alias in node.names]
        for name in names:
            bound[name] = min(bound.get(name, node.lineno), node.lineno)
    return bound


def test_the_accept_round_binds_what_its_failure_report_reads():
    """Review round 1 (B1). The accept round's failure helper writes the
    report when any later step fails; a name it reads that is bound only
    at the L0 step would turn a failure before that into an error — and
    lose the report. Since F-55 S2d the names live on the round's record
    (``_AcceptRound`` in factory/pipeline/acceptrecovery.py): the record
    binds ``reports`` and ``observed`` when it is made, the entry makes
    the record before its first ``try``, the failure helper reads both
    off the record, and no helper unpacks either into a name of its own
    (a copy would not see what L0 stamps)."""
    source = (REPO / "factory" / "pipeline" / "acceptrecovery.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    def _function(name: str):
        return next(node for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == name)

    record = next(node for node in tree.body
                  if isinstance(node, ast.ClassDef) and node.name == "_AcceptRound")
    post = next(node for node in record.body
                if isinstance(node, ast.FunctionDef) and node.name == "__post_init__")

    def _names_bound_on(node) -> set:
        """The attributes of ``self`` an assignment in ``node`` binds."""
        bound = set()
        for stmt in ast.walk(node):
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    for part in ast.walk(target):
                        if (isinstance(part, ast.Attribute) and isinstance(part.value, ast.Name)
                                and part.value.id == "self"):
                            bound.add(part.attr)
        return bound

    bound = _names_bound_on(post)
    assert {"reports", "observed"} <= bound, (
        "the record does not bind both names when it is made: "
        f"{sorted({'reports', 'observed'} - bound)}")
    reads = {node.attr for node in ast.walk(_function("_accept_fail"))
             if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
             and node.value.id == "r"}
    assert {"reports", "observed"} <= reads, (
        "the names this test exists for are no longer read by the failure helper")
    copies = sorted(
        (fn.name, node.id)
        for fn in tree.body if isinstance(fn, ast.FunctionDef)
        for stmt in ast.walk(fn) if isinstance(stmt, ast.Assign)
        for target in stmt.targets
        for node in ast.walk(target)
        if isinstance(node, ast.Name) and node.id in {"reports", "observed", "accept_reports"})
    assert not copies, f"a helper holds a copy of its own: {copies}"
    entry = _function("_recover_accept_leased")
    made = [node.lineno for node in ast.walk(entry)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "_AcceptRound"]
    first_try = min(node.lineno for node in ast.walk(entry) if isinstance(node, ast.Try))
    assert len(made) == 1 and made[0] < first_try, (
        "the record must be made once, before the round's first try")


# --------------------------------------------------------------------------
# what pins the seam in place
# --------------------------------------------------------------------------

def test_the_profile_protects_the_seam():
    """The contract tests, their support module and the registry itself
    are protected: a session cannot weaken what decides whether a rule
    refuses, nor the tests that prove it."""
    import yaml as yaml_module

    from factory.gates import matches

    protected = yaml_module.safe_load(
        (REPO / ".factory" / "project.yaml").read_text())["paths"]["protected"]
    for path in ("tests/test_f126.py", "tests/_support/f126.py", "factory/gatemodes.py"):
        assert matches(path, protected), f"{path} is not protected"


def test_the_schema_and_the_docs_name_the_seam():
    schema = json.loads((REPO / "factory" / "data" / "schema"
                         / "project.schema.json").read_text())
    gates = schema["properties"]["gates"]
    assert gates["required"] == ["modes"]
    assert gates["properties"]["modes"]["additionalProperties"]["enum"] == [
        "observe", "enforce"]
    spec = (REPO / "VALIDATOR-SPEC.md").read_text()
    assert "Observe mode (F-126)" in spec
    for phrase in ("would_refuse", "never observable", "gates report"):
        assert phrase in spec, phrase
