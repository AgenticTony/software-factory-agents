"""F-53: ``_run_task`` becomes a short driver over phase functions.

Pure extraction (CODE-REVIEW-2026-11-05 §5.2 A-1): every observable
effect stays the same, in the same order; the existing suite is the
behaviour oracle (AC-2). This file pins the extraction's own shape.

Owner-approved amendment (2026-12-04): AC-1's original "no function in
orchestrator.py exceeds 150 lines" becomes a ratchet — the six functions
that exceeded 150 lines at 049a3aa are allowlisted with that day's
length as a ceiling (they may shrink, never grow); they are F-55's to
split. Everything else, ``_run_task`` included, must be within 150.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ORCH = REPO / "factory" / "orchestrator.py"

#: The pre-existing over-150 functions at 049a3aa, with that day's
#: measured length as their ceiling (BUILD-ORDER §F-53, amended). Six that
#: day; two leave as F-55 moves their functions under the cap (`_run_task`
#: when it became the driver, `run_verifier_fanout` when F-55 split it); one leaves
#: with its move out of the file (F-55 S2d: `_recover_accept_leased`), and two more
#: with theirs (F-55 S2d-1: `_sweep_stale_prs` and `revalidate_pr_base` are
#: factory/pipeline/sweep.py's, under the cap since their split).
_CEILINGS = {
    "run_once": 331,
}

#: The five phases the driver runs over (F-54 builds its validator
#: seam on these names).
_PHASES = (
    "_phase_prepare",
    "_phase_implement",
    "_phase_gates",
    "_phase_review",
    "_phase_publish",
)


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=REPO, check=True, capture_output=True, text=True
    ).stdout


def test_ac_1():
    """AC-1 (amended): ``_run_task`` is a driver over module-level phase
    functions taking ``ctx`` and one run-state object, defines no nested
    function, and no function in ``orchestrator.py`` (nested functions
    included) exceeds its ceiling: 150 lines, or the 049a3aa length for
    the six allowlisted functions."""
    tree = ast.parse(ORCH.read_text())
    module_fns: dict[str, ast.FunctionDef] = {}
    run_task = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            module_fns.setdefault(node.name, node)
            if node.name == "_run_task":
                run_task = node
    assert run_task is not None, "_run_task is gone from orchestrator.py"
    run_task_len = run_task.end_lineno - run_task.lineno + 1
    assert run_task_len <= 150, (
        f"_run_task is {run_task_len} lines — it must be a short driver "
        "over the phase functions, not the round loop itself"
    )
    # The five phases exist, module-level, over (ctx, st, …).
    for name in _PHASES:
        fn = module_fns.get(name)
        assert fn is not None, f"{name} is not a module-level function"
        args = [a.arg for a in fn.args.args]
        assert args[:2] == ["ctx", "st"], (
            f"{name} must take (ctx, st, …) — _Ctx plus the run state; "
            f"got {args}"
        )
        length = fn.end_lineno - fn.lineno + 1
        assert length <= 150, f"{name} is {length} lines"
    # The driver runs them.
    called = {
        node.func.id
        for node in ast.walk(run_task)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    for name in _PHASES:
        assert name in called, f"_run_task never calls {name}"
    # …and defines nothing nested — the 17 closures are module level now.
    nested = [
        getattr(node, "name", "<lambda>")
        for node in ast.walk(run_task)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        and node is not run_task
    ]
    assert not nested, f"_run_task still defines: {sorted(nested)}"
    # The ratchet: every function in the module (nested included) is
    # within its ceiling.
    over = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            length = node.end_lineno - node.lineno + 1
            ceiling = _CEILINGS.get(node.name, 150)
            if length > ceiling:
                over.append((node.name, length, ceiling))
    assert not over, f"functions over their ceiling (name, lines, ceiling): {over}"
    # Every allowlisted name still exists at module level, so a stale
    # entry fails loudly here rather than passing vacuously.
    for name in _CEILINGS:
        assert name in module_fns, (
            f"allowlisted {name} no longer exists at module level — "
            "remove it from the ratchet in the same change"
        )


#: A commit whose subject ends ``(F-53)`` — or ``(F-53) (#N)`` once
#: GitHub squash-merges it — is THE F-53 commit whose diff AC-2 judges.
_F53_SUBJECT = re.compile(r"\(F-53\)( \(#\d+\))?$")


def test_ac_2():
    """AC-2 (amended): the F-53 commit exists and touches no file under
    ``tests/`` except this file and its support module. With no F-53
    commit in history this fails naming that reason; it never skips
    (CI checks out with ``fetch-depth: 0``, so history is there)."""
    commits = []
    for line in _git("log", "--format=%H%x1f%s").splitlines():
        if not line:
            continue
        sha, _, subject = line.partition("\x1f")
        if _F53_SUBJECT.search(subject):
            commits.append(sha)
    assert commits, (
        "no F-53 commit in history — the work must land as commits whose "
        "subject ends '(F-53)' (a squash-merge may append '(#N)')"
    )
    allowed = {"tests/test_f53.py", "tests/_support/f53.py"}
    offenders = []
    for sha in commits:
        for path in _git("show", "--name-only", "--format=", sha).splitlines():
            if path.startswith("tests/") and path not in allowed:
                offenders.append((sha[:12], path))
    assert not offenders, (
        f"an F-53 commit edits existing test files: {offenders} — the "
        "suite as it stands is the behaviour oracle and must not move"
    )
