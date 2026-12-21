"""F-54: the validation-pipeline seam — contract tests.

AC-1 (amended by the owner, 2026-12-04): the per-round gate sequence is
a data list of ``(name, callable)``. ``test_ac_1`` registers a dummy
layer WITHOUT editing ``orchestrator.py`` and proves, through a scripted
run: (a) it runs after L1 in sequence order; (b) its report lands in the
stored report file and the attempt record; (c) it renders in the PR body;
(d) a dummy ``fail`` with one finding fails the round, and that finding
is in the next round's implementer prompt; (e) with the dummy absent,
nothing changes.

AC-2: ``factory/eval.py`` reaches only PUBLIC orchestrator names.
``test_ac_2`` parses the real source and catches every reach shape —
``orchestrator._x``, ``from factory.orchestrator import _x [as y]``,
``import factory.orchestrator as o; o._x``, ``getattr(orchestrator,
"_x")`` with a literal, and a private reached through a function-local
import (the whole AST is walked, so nesting is no hiding place) — each
shape proven RED against a scratch copy of the module.

What is real and what is stubbed (AC-1): real git fixture repos, the
real orchestrator and the real gate path — L0/L1 through the pinned srt
sandbox — with scripted seats; no model session, no network. AC-2 is
static over the real source; its parity arm drives the real
``factory.eval.run_l2_review`` over a real git diff with scripted seats.
"""

import ast
import json
import re
from pathlib import Path

from _support.f23 import Env, Scripted, _finding, _verdict

import factory.eval as eval_module
import factory.orchestrator as orch
import factory.pipeline.accounting as accounting
import factory.pipeline.diffwindow as diffwindow
import factory.pipeline.gatelayers as gatelayers
import factory.pipeline.gatesandbox as gatesandbox
import factory.pipeline.reviewrun as reviewrun
import factory.pipeline.seatprompts as seatprompts

# The public names AC-2 gives the five privates eval reached for.
PUBLIC_NAMES = ("review_prompt", "is_quota", "verifier_parallel",
                "outside_diff", "gate_settings")
# …and where eval reads each today: its home under factory/pipeline (F-55 S2a,
# S2b) — never off the orchestrator, which bound them only while its own code
# read them (S2d, slice B: the accept round was the last).
PUBLIC_HOMES = {
    "review_prompt": seatprompts, "is_quota": accounting,
    "verifier_parallel": gatesandbox, "outside_diff": diffwindow,
    "gate_settings": gatesandbox,
}


# ------------------------------------------------------------- AC-1 --------

def _swap_layers(monkeypatch, layers):
    """Put ``layers`` in as the registry, through BOTH bindings of the list:
    the orchestrator's, which its gate loop and unrun-layer refusal read, and
    the registry module's own (``factory.pipeline.gatelayers``), which its
    validator and every reader read. F-55 moved the list there and left the
    orchestrator binding it for its own reads; product code only ever changes
    the list in place, so the two are one list. Always both, always together:
    a seam on one alone reaches only that module's readers, and F-55's seam
    guard (``tests/test_f55.py::test_ac_4``) refuses it as partial."""
    monkeypatch.setattr(orch, "GATE_LAYERS", layers)
    monkeypatch.setattr(gatelayers, "GATE_LAYERS", layers)


def _register(monkeypatch, name, callable_, before="L2"):
    """Register one layer WITHOUT editing orchestrator.py: the module's
    gate-sequence list, swapped through its two bindings by
    ``_swap_layers`` (each read at call time). ``before`` names the built-in
    the new layer precedes; append semantics ("after L2") use before=None."""
    # replace-by-name: a second registration of the same name swaps the
    # entry (the validator refuses true duplicates, and test_ac_1's
    # fail phase re-registers X3 over its pass phase)
    layers = [layer for layer in gatelayers.GATE_LAYERS if layer.name != name]
    if before is None:
        layers.append(gatelayers.GateLayer(name, callable_))
    else:
        names = [layer.name for layer in layers]
        layers.insert(names.index(before),
                      gatelayers.GateLayer(name, callable_))
    _swap_layers(monkeypatch, layers)


def test_ac_1(tmp_path, monkeypatch):
    """A dummy layer registered by a test runs in sequence order,
    records, renders — and a failing one fails the round with its
    finding in the next implementer prompt."""
    # (e) first, as the control: the same scenario with no dummy.
    control_env = Env(tmp_path / "control")
    control = control_env.run(Scripted())
    assert control.outcome == "pr_opened", control
    assert len(control_env.prs) == 1 and not control_env.prs[0].draft
    assert "X3" not in control_env.prs[0].body
    assert set(control_env.report(1)) >= {"L0", "L1", "L2"}
    assert "X3" not in control_env.report(1)

    # (a)-(c): a PASSING dummy, inserted between L1 and L2 — sequence
    # order is list order, so it must see L1's report and not L2's.
    seen: list[dict] = []

    def dummy(ctx, st):
        seen.append({"l1": st.reports.get("L1") is not None,
                     "l2": st.reports.get("L2") is not None})
        st.reports["X3"] = {"verdict": "pass", "findings": []}

    _register(monkeypatch, "X3", dummy, before="L2")
    env = Env(tmp_path / "dummy")
    result = env.run(Scripted())
    # (a) it ran, exactly once, AFTER L1 wrote its report and BEFORE
    # L2 wrote its — the list's order, not a fixed slot.
    assert seen == [{"l1": True, "l2": False}], seen
    # the round still published (every layer passed)
    assert result.outcome == "pr_opened", result
    assert len(env.prs) == 1 and not env.prs[0].draft
    # (b) the stored report file carries the layer's own block…
    stored = env.report(1)
    assert stored["X3"] == {"verdict": "pass", "findings": []}, stored
    # …and the attempt record links exactly that file — the record the
    # owner reads carries the layer's report through its own link
    attempt = env.task()["attempts"][-1]
    linked = json.loads(Path(attempt["validator_report"]).read_text())
    assert linked["X3"] == {"verdict": "pass", "findings": []}
    # (c) the PR body renders the layer's own section — not merely the
    # JSON blob every report rides, the block built for extra layers.
    assert "**X3**: verdict `pass`" in env.prs[0].body, env.prs[0].body

    # (d): a FAILING dummy with one finding — appended after L2, the
    # position F-14/F-15's layers will take. The round must fail on X3
    # alone (L0/L1/L2 all pass), the finding must ride the NEXT round's
    # implementer prompt, and nothing may publish.
    def fail_dummy(ctx, st):
        st.reports["X3"] = {
            "verdict": "fail",
            "findings": [{
                "id": "X3-1", "axis": "seam", "severity": "major",
                "file": "impl.py", "line": 1,
                "text": "the dummy layer rejects this",
            }],
        }

    _register(monkeypatch, "X3", fail_dummy, before=None)
    fail_env = Env(tmp_path / "failing")
    seats = Scripted(impls=Scripted.MOVING)
    fail_result = fail_env.run(seats)
    assert fail_result.outcome == "needs_human", fail_result
    assert fail_result.escalation == "attempts_exhausted", fail_result
    # every round failed on the dummy alone
    task = fail_env.task()
    assert len(task["attempts"]) == 3, task["attempts"]
    assert all(a["outcome"] in ("fail", "escalated")
               for a in task["attempts"])
    # the failing round's stored report carries the layer's verdict
    assert fail_env.report(1)["X3"]["verdict"] == "fail"
    # …its finding is the attempt's recorded reason (the decider layer
    # read the sequence)…
    assert "the dummy layer rejects this" in task["attempts"][0]["reason"]
    # …and it reached the next round's implementer prompt — the fix
    # list, not only the record
    impl_prompts = seats.prompts("implementer")
    assert len(impl_prompts) >= 2, "the failing round never re-ran"
    assert "the dummy layer rejects this" in impl_prompts[1]
    assert "[X3 X3-1]" in impl_prompts[1]
    # nothing published: any PR the run opened is an escalation draft
    assert all(pr.draft for pr in fail_env.prs), fail_env.prs


# ----------------------------------------------- AC-1's hostile arms --------

def test_registered_layer_raise_records_orchestrator_error(
        tmp_path, monkeypatch):
    """A registered layer that raises is recorded like any gate crash:
    the orchestrator_error escalation, one spent attempt, no PR."""

    def boom(ctx, st):
        raise RuntimeError("X3 exploded")

    _register(monkeypatch, "X3", boom, before=None)
    env = Env(tmp_path)
    result = env.run(Scripted())
    # today's gate-crash shape: the error outcome, the class, the
    # exception on the record, the task parked for the owner.
    assert result.outcome == "error", result
    assert result.escalation == "orchestrator_error", result
    assert "X3 exploded" in (result.reason or "")
    task = env.task()
    attempt = task["attempts"][-1]
    assert attempt["escalation"] == "orchestrator_error"
    assert "X3 exploded" in (attempt.get("reason") or "")
    assert not env.prs  # nothing pushed, nothing opened


def test_registered_layer_no_report_blocks_pass(tmp_path, monkeypatch):
    """A registered layer that writes NO report blocks a pass exactly
    the way a missing L2 does today: every round fails, the attempt
    budget spends, nothing publishes."""

    calls: list[int] = []

    def silent(ctx, st):
        calls.append(1)  # runs, writes nothing

    _register(monkeypatch, "X3", silent, before=None)
    env = Env(tmp_path)
    result = env.run(Scripted(impls=Scripted.MOVING))
    assert result.outcome == "needs_human", result
    assert result.escalation == "attempts_exhausted", result
    assert len(calls) == 3, calls  # it ran every round
    assert len(env.task()["attempts"]) == 3
    assert all(pr.draft for pr in env.prs)


def test_builtins_keep_their_preconditions():
    """The seam is not a licence to flatten the built-ins: L1 waits for
    L0's pass and the round review waits for L1's — each layer's own
    precondition, held inside its callable (the mutation that runs L1
    on a failed L0 changes nothing a round's OUTCOME shows; the trace
    phase it would open is the tripwire — found when that mutation
    survived every scripted scenario and suite this file knew of)."""
    import types

    entered: list[str] = []

    class _TripwireTrace:
        def phase(self, name):
            entered.append(name)
            raise AssertionError(
                f"layer started its gate ({name}) behind a failed "
                "predecessor")

    st = types.SimpleNamespace(
        l0=types.SimpleNamespace(verdict="fail"),
        l1=types.SimpleNamespace(verdict="fail"),
        trace=_TripwireTrace(),
        reports={}, final_pending=False, reviewed=False,
        l2=None, delta=None)
    assert orch._layer_l1(object(), st) is None
    assert orch._layer_l2(object(), st) is None
    assert entered == [], entered  # neither layer started its gate


# ------------------------------------------------------------- AC-2 --------

def _orchestrator_module_names(tree: ast.AST) -> set[str]:
    """Every local name an import binds to the orchestrator module —
    ``import factory.orchestrator[ as o]`` and ``from factory import
    orchestrator[ as o]``, at ANY depth (function-local included)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "factory.orchestrator":
                    names.add(alias.asname or "orchestrator")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "factory":
                for alias in node.names:
                    if alias.name == "orchestrator":
                        names.add(alias.asname or "orchestrator")
    return names


def _private_reaches(tree: ast.AST) -> list[str]:
    """Every reach of an orchestrator private in a parsed module:
    from-imports of ``_x`` (aliased or not), attribute reaches through
    any name bound to the module, and getattr with a literal private
    name. Function-local imports are walked like any other node."""
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) \
                and node.module == "factory.orchestrator":
            for alias in node.names:
                if alias.name.startswith("_"):
                    hits.append(
                        f"line {node.lineno}: from-import of "
                        f"{alias.name}" + (f" as {alias.asname}"
                                           if alias.asname else ""))
    mod_names = _orchestrator_module_names(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) \
                and isinstance(node.value, ast.Name) \
                and node.value.id in mod_names \
                and node.attr.startswith("_"):
            hits.append(f"line {node.lineno}: attribute reach "
                        f"{node.value.id}.{node.attr}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "getattr" and len(node.args) >= 2 \
                and isinstance(node.args[0], ast.Name) \
                and node.args[0].id in mod_names \
                and isinstance(node.args[1], ast.Constant) \
                and isinstance(node.args[1].value, str) \
                and node.args[1].value.startswith("_"):
            hits.append(f"line {node.lineno}: getattr literal "
                        f"{node.args[1].value}")
    return hits


def test_ac_2(tmp_path):
    """eval.py reaches only public orchestrator names — every shape."""
    source = Path(eval_module.__file__).read_text()
    tree = ast.parse(source)
    hits = _private_reaches(tree)
    assert not hits, f"eval.py reaches orchestrator privates: {hits}"

    # The five names eval needs exist as PUBLIC callables where eval reads
    # them — the names production itself calls.
    for name, home in PUBLIC_HOMES.items():
        fn = getattr(home, name, None)
        assert callable(fn), f"{home.__name__}.{name} is not a public callable"

    # …and eval defines no copy of its own: no function, class or
    # assignment in eval.py binds those names, so every use resolves to
    # the orchestrator's object at call time (same object, not a fork).
    bound = {
        node.targets[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
    } | {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                             ast.ClassDef))
    }
    shadowed = sorted(set(PUBLIC_NAMES) & bound)
    assert not shadowed, f"eval.py shadows the public names: {shadowed}"

    # The detector catches every evasion shape on a scratch copy of
    # the real module (a private reached each way must be flagged).
    shapes = [
        "orchestrator._review_prompt(task, diff, {}, {})",
        "from factory.orchestrator import _is_quota as quota_ok",
        "import factory.orchestrator as _o\n_o._verifier_parallel(profile)",
        'getattr(orchestrator, "_gate_settings")(profile, run, root)',
        "def _inner():\n"
        "    from factory.orchestrator import _outside_diff\n"
        "    return _outside_diff(repo, base, head)",
    ]
    for i, shape in enumerate(shapes):
        scratched = source + (
            "\n\ndef _f54_probe_%d():\n    %s\n"
            % (i, shape.replace("\n", "\n    ")))
        caught = _private_reaches(ast.parse(scratched))
        assert caught, (f"evasion shape {i} was NOT caught: "
                        f"{shape.splitlines()[0]}")


# ------------------------------------- AC-2's same-object parity arm --------


class _ReviewSeats:
    """One scripted reviewer that reports a single minor finding, and a
    verifier that votes to keep it — enough review machinery to drive
    ``run_l2_review`` through the prompt builder, the quota check, the
    verifier fan-out's parallel setting and the sibling rule."""

    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        from factory.session import SessionRecord
        self.calls.append(seat)
        if seat == "reviewer":
            body = _verdict(_finding(text="parity probe finding",
                                     severity="minor"),
                            declared="pass")
        elif seat == "verifier":
            # F-96: the verifier session sees ONE finding — vote to
            # keep whatever id the merged list gave it
            section = prompt.split("## The finding to verify", 1)[-1]
            ids = re.findall(r'"id": "([^"]+)"', section)
            body = json.dumps({"votes": [
                {"id": fid, "keep": True, "reason": "real"}
                for fid in ids]})
        else:
            raise AssertionError(f"unexpected seat {seat}")
        return SessionRecord(
            seat=seat, status="completed", num_turns=1,
            model="stub-model",
            tokens={"input_tokens": 10, "output_tokens": 5},
            result=body,
        )


def test_eval_calls_the_orchestrator_objects(tmp_path, monkeypatch):
    """The same-object proof, at runtime: patching the orchestrator
    module's public attribute changes what eval does — eval resolves
    the names on the module at call time, so it calls production's
    objects, never a copy."""
    import subprocess

    # run_verifier_fanout derives its settings base from the run dir's
    # own layout, so the repo's parent must be a slug (F-62 AC-3) —
    # exactly the constraint the real eval's fixture layout meets.
    repo = tmp_path / "f54-parity" / "proj"
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email",
                    "fixture@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name",
                    "Fixture"], check=True)
    (repo / "impl.py").write_text("def answer():\n    return 0\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"],
                   check=True)
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          check=True, capture_output=True,
                          text=True).stdout.strip()
    (repo / "impl.py").write_text("def answer():\n    return 42\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "head"],
                   check=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          check=True, capture_output=True,
                          text=True).stdout.strip()

    fired: list[str] = []
    spies = {}
    def spy(name, real):
        def wrapped(*args, **kwargs):
            fired.append(name)
            return real(*args, **kwargs)

        return wrapped

    # Four literal seams (a loop variable is a name the seam guard cannot
    # resolve, and fails closed on).
    import factory.pipeline.seatprompts as seatprompts
    spies["review_prompt"] = spy("review_prompt", seatprompts.review_prompt)
    monkeypatch.setattr(seatprompts, "review_prompt", spies["review_prompt"])
    # F-55 S2d, slice B: the accept round's prompt build moved to acceptrecovery, which
    # reads `review_prompt` through its own binding of seatprompts' — the
    # orchestrator's seam went with it (no reader is left there).
    # F-55 S2c-3: the round's and the final review's prompt build moved to reviewrun
    # and reads `review_prompt` there — the same spy on that home.
    monkeypatch.setattr(reviewrun, "review_prompt", spies["review_prompt"])
    # F-55: `is_quota`, `verifier_parallel`, `outside_diff` and `review_prompt`
    # live in factory.pipeline and eval reads each there, so each spy sits on
    # its module beside reviewrun's seam (S2d, slice B: the accept round reads
    # `verifier_parallel` and `outside_diff` through acceptrecovery — the same
    # spy on that home, below).
    import factory.pipeline.accounting as accounting
    import factory.pipeline.diffwindow as diffwindow
    import factory.pipeline.gatesandbox as gatesandbox
    spies["is_quota"] = spy("is_quota", accounting.is_quota)
    monkeypatch.setattr(accounting, "is_quota", spies["is_quota"])
    spies["verifier_parallel"] = spy("verifier_parallel", gatesandbox.verifier_parallel)
    monkeypatch.setattr(gatesandbox, "verifier_parallel", spies["verifier_parallel"])
    monkeypatch.setattr(
        "factory.pipeline.acceptrecovery.verifier_parallel", spies['verifier_parallel'])

    # F-55 S2c-3: the review's verifier fan-out moved to reviewrun and reads
    # `verifier_parallel` there — the same spy on that home.
    monkeypatch.setattr(reviewrun, "verifier_parallel", spies["verifier_parallel"])
    spies["outside_diff"] = spy("outside_diff", diffwindow.outside_diff)
    monkeypatch.setattr(diffwindow, "outside_diff", spies["outside_diff"])
    monkeypatch.setattr("factory.pipeline.prpublish.outside_diff", spies["outside_diff"])
    monkeypatch.setattr(reviewrun, "outside_diff", spies["outside_diff"])
    monkeypatch.setattr("factory.pipeline.acceptrecovery.outside_diff", spies['outside_diff'])


    seats = _ReviewSeats()
    report, _retries = eval_module.run_l2_review(
        repo, {"name": "parity", "paths": {"protected": []}},
        base, head,
        {"id": "T-1", "title": "parity probe", "acceptance": []},
        session_runner=seats, reviewers=1,
        factory_root=tmp_path / "root",
    )
    assert report is not None and report.verdict, report
    assert {"review_prompt", "is_quota", "verifier_parallel",
            "outside_diff"} <= set(fired), fired


# ------------- new reader scenarios (the 14 equivalence scenarios run the
# -------------
# built-in sequence only; these prove each changed reader follows a
# registered layer's record through paths the 14 never reach).


def test_registered_layer_record_renders_in_lifecycle(tmp_path,
                                                      monkeypatch):
    """The lifecycle readers (and the dashboard chips that read them)
    follow the record's keys: a stored report carrying a registered
    layer's block renders its verdict and findings — an old record
    renders exactly as before."""
    import factory.dashboard as dashboard  # noqa: F401 — read-path anchor
    import factory.lifecycle as lifecycle

    _register(monkeypatch, "X3", lambda ctx, st: None, before=None)

    root = tmp_path / "root"
    reports_dir = root / "reports" / "fixture" / "T-1"
    reports_dir.mkdir(parents=True)
    report = {
        "L0": None, "L1": None, "L2": None,
        "X3": {"verdict": "fail", "findings": [
            {"id": "X3-1", "severity": "major", "file": "impl.py",
             "line": 1, "text": "the dummy layer rejects this"},
        ]},
        "judged_tree": "f" * 40,
    }
    path = reports_dir / "20261204T000000Z-abcdef-a1.json"
    path.write_text(json.dumps(report, indent=2) + "\n")
    attempt = {"validator_report": str(path),
               "run_id": "20261204T000000Z-abcdef"}

    verdicts = lifecycle.layer_verdicts(root, "fixture", attempt)
    assert verdicts["X3"] == "fail", verdicts
    assert verdicts["L0"] is None and verdicts["L2"] is None
    findings = lifecycle.attempt_findings(root, "fixture", attempt)
    assert [("X3 finding", report["X3"]["findings"][0])] == findings, findings
    # the drawer chips follow the same dict: L0..L2 then the record's
    # own extra keys
    chips = [(layer, verdicts.get(layer) or "not recorded")
             for layer in verdicts]
    assert chips[-1] == ("X3", "fail"), chips

    # an old record — no extra keys — renders exactly the built-ins
    old = dict(report)
    del old["X3"]
    old_path = reports_dir / "20261204T000000Z-abcdef-a2.json"
    old_path.write_text(json.dumps(old, indent=2) + "\n")
    old_attempt = {"validator_report": str(old_path),
                   "run_id": "20261204T000000Z-abcdef"}
    old_verdicts = lifecycle.layer_verdicts(root, "fixture", old_attempt)
    assert list(old_verdicts) == ["L0", "L1", "L2"], old_verdicts
    assert lifecycle.attempt_findings(root, "fixture", old_attempt) == []

    # round 2 (A-1): a FINAL-REVIEWED old record carries "L2-delta"
    # (a verdict-carrying dict) — e3f2bf5's lifecycle read exactly
    # L0/L1/L2 from it, so the seam must too: no phantom chip, no
    # delta findings, L2's own verdict and findings unchanged.
    final = {
        "L0": {"layer": "L0", "verdict": "pass", "findings": []},
        "L1": {"layer": "L1", "verdict": "pass", "findings": []},
        "L2": {"layer": "L2", "verdict": "pass", "findings": [
            {"id": "R-9", "axis": "spec", "severity": "minor",
             "file": "impl.py", "text": "a minor left open"},
        ]},
        "L2-delta": {"layer": "L2", "verdict": "pass", "findings": [
            {"id": "R-1", "axis": "spec", "severity": "minor",
             "file": "impl.py", "text": "the delta review's finding"},
        ]},
        "judged_tree": "f" * 40,
    }
    final_path = reports_dir / "20261204T000000Z-abcdef-a3.json"
    final_path.write_text(json.dumps(final, indent=2) + "\n")
    final_attempt = {"validator_report": str(final_path),
                     "run_id": "20261204T000000Z-abcdef"}
    final_verdicts = lifecycle.layer_verdicts(root, "fixture",
                                              final_attempt)
    assert list(final_verdicts) == ["L0", "L1", "L2"], final_verdicts
    findings = lifecycle.attempt_findings(root, "fixture", final_attempt)
    assert findings == [("L2 finding", final["L2"]["findings"][0])], \
        findings  # the delta review's finding stays on the record only


def test_trace_gate_checks_renders_unknown_layers():
    """The trace's gate_check rows render a registered layer's report
    generically — one row per finding, one verdict row — without trace
    knowing the layer's shape."""
    import factory.trace as trace

    rows = trace.gate_checks({
        "verdict": "fail",
        "findings": [
            {"id": "X3-1", "severity": "major", "file": "impl.py",
             "line": 1, "text": "the dummy layer rejects this"},
            "not a dict",  # round 1 nit: skipped, never a crash
        ],
    })
    assert [r["item"] for r in rows] == ["finding:X3-1", "verdict"], rows
    assert rows[0]["ok"] is False
    assert "the dummy layer rejects this" in rows[0]["note"]
    assert "(impl.py:1)" in rows[0]["note"]
    assert rows[1]["ok"] is False and "fail" in rows[1]["note"]
    # the built-in branches are unchanged by the fallback's existence:
    # an L1 report with no commands renders no rows, an L0 report with
    # one passing command renders exactly its command row
    assert trace.gate_checks({"layer": "L1", "verdict": "pass",
                              "commands": []}) == []
    l0_rows = trace.gate_checks({
        "layer": "L0", "verdict": "pass", "findings": [],
        "commands": [{"name": "lint", "command": "ruff check .",
                      "exit_code": 0}],
    })
    assert [r["item"] for r in l0_rows] == ["lint", "diff_policy",
                                            "commit_messages"], l0_rows


def test_store_counts_a_registered_layer_as_content(tmp_path,
                                                    monkeypatch):
    """_store's all-empty refusal follows the registered sequence: a
    report whose built-ins are null but whose registered layer reported
    is content — no ``stopped`` entry demanded — while the built-in-only
    all-null shape still refuses exactly as before (F-118's grammar)."""
    from factory.pipeline.report import _store

    _register(monkeypatch, "X3", lambda ctx, st: None, before=None)

    reports = {"L0": None, "L1": None, "L2": None,
               "X3": {"verdict": "pass", "findings": []}}
    path = _store(tmp_path, "20261204T000000Z-abcdef", 1, reports,
                  builtin_runs=orch.BUILTIN_LAYER_RUNS)
    stored = json.loads(path.read_text())
    assert stored["X3"] == {"verdict": "pass", "findings": []}
    assert "stopped" not in stored
    # the pre-F-54 shape still refuses without a stopped entry
    with_minimal = {"L0": None, "L1": None, "L2": None}
    try:
        _store(tmp_path, "20261204T000000Z-abcdef", 2, with_minimal,
               builtin_runs=orch.BUILTIN_LAYER_RUNS)
    except ValueError as exc:
        assert "all-empty report" in str(exc)
    else:  # pragma: no cover — the refusal is the contract
        raise AssertionError("an all-empty built-in report stored silently")


# ------------- round 1 (A-1): the two gate-runner paths fail closed -------

def test_accept_round_refuses_registered_layer(tmp_path, monkeypatch):
    """The owner's accept round runs the built-ins directly (no run
    state, no sequence): a registered layer beyond L0/L1/L2 makes it
    REFUSE before anything is recorded or any gate runs — the named
    RunError in the path's pre-flight shape (nothing written, the task
    needs_human, the PR draft). Without the registration the round
    behaves exactly as today (the f101 suite, green unchanged)."""
    import pytest
    from _support import f101

    from factory.approve import ApprovalError

    parked = f101.park(tmp_path / "accept-refuses")
    attempts_before = len(parked.env.task()["attempts"])
    _register(monkeypatch, "X3", lambda ctx, st: None, before=None)
    with pytest.raises(ApprovalError) as exc:
        parked.accept()
    assert "registered gate layer X3 is not run on the accept round path" \
        in str(exc.value)
    assert "run the task through a normal round" in str(exc.value)
    assert "the task stays needs_human and the PR stays draft" \
        in str(exc.value)
    task = parked.env.task()
    assert task["status"] == "needs_human", task["status"]
    # pre-flight: no attempt spent, nothing stored under reports/
    assert len(task["attempts"]) == attempts_before
    assert not sorted((parked.env.root / "reports").rglob("*.json")), \
        "a pre-flight refusal writes nothing"


def test_revalidation_refuses_registered_layer(tmp_path, monkeypatch):
    """The stale-base re-validation runs the built-ins directly: a
    registered layer beyond L0/L1/L2 makes it refuse BEFORE any gate
    runs — the named note rides the path's failed-re-validation refusal
    (ApprovalError, task needs_human, nothing stamped), and the
    scripted gates never fire. Without the registration the path
    behaves exactly as today (the f76/f101 suites, green unchanged)."""
    import pytest
    from _support.f76 import Env76, GateScript, l0_fail, l0_pass

    from factory.approve import ApprovalError, recover_task
    from factory.state import TaskQueue

    env = Env76(tmp_path / "revalidate-refuses")
    # park it stale_base the f76 way: the park's own revalidation fails
    # on scripted gates
    GateScript(l0=[l0_fail("merged tests fail"),
                   l0_fail("merged tests fail")]).patch(monkeypatch)
    env.park_stale(conflict=False)
    # fresh passing scripts for the recover --revalidate that must now
    # never reach them
    gates = GateScript(l0=[l0_pass()],
                       l1=[{"verdict": "pass"}]).patch(monkeypatch)
    _register(monkeypatch, "X3", lambda ctx, st: None, before=None)
    with pytest.raises(ApprovalError) as exc:
        recover_task(TaskQueue(env.queue_path), "T-1", revalidate=True,
                     done_by="owner", factory_root=env.root,
                     pr_state=lambda u: "open")
    assert "registered gate layer X3 is not run on the stale-base " \
        "re-validation path" in str(exc.value)
    assert "run the task through a normal round" in str(exc.value)
    assert gates.calls == [], gates.calls  # no gate ran
    task = env.task()
    assert task["status"] == "needs_human", task["status"]
    assert "revalidated" not in (task.get("links") or {})


def test_gate_layer_registration_validates(monkeypatch):
    """Round 2 (nit 2): a bad registration refuses at the first read —
    a duplicate name would silently overwrite another layer's report
    write; a reserved report key ("L2-delta", the F-41 delta report)
    would be filtered out of the PR body and the lifecycle reads while
    still deciding the round. The built-ins' own names are theirs."""
    import pytest

    assert gatelayers.gate_layer_names(orch.BUILTIN_LAYER_RUNS) == ["L0", "L1", "L2"]

    def _noop(ctx, st):
        return None

    _register(monkeypatch, "X3", _noop, before=None)
    # a true duplicate (register-by-name replaces; this appends)
    _swap_layers(monkeypatch,
                 [*gatelayers.GATE_LAYERS, gatelayers.GateLayer("X3", _noop)])
    with pytest.raises(ValueError, match="registered twice"):
        gatelayers.gate_layer_names(orch.BUILTIN_LAYER_RUNS)

    _swap_layers(monkeypatch, [
        *list(gatelayers.GATE_LAYERS)[:-1],
        gatelayers.GateLayer("L2-delta", _noop),
    ])
    with pytest.raises(ValueError, match="built-in report key"):
        gatelayers.gate_layer_names(orch.BUILTIN_LAYER_RUNS)
