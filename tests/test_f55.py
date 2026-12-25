"""F-55 — Module hygiene and the orchestrator split.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f55.py::test_ac_N``
means a test function with exactly that name.

Seven acceptance criteria (``.factory/tasks.json`` F-55):

- AC-4 the guards, first and green on the unsplit code: seam integrity
  (a), fence coverage (b), golden end-to-end runs through each of the six
  functions F-53 froze (c);
- AC-5 the split: ``orchestrator.py`` keeps the run state, the F-54 seam,
  the F-53 phase drivers and the entry points under 3,000 lines; the moved
  code under ``factory/pipeline/``, each module under 1,600; no function
  in the split over 150 lines, so F-53's allowlist ends empty; no
  re-exports, no behaviour change;
- AC-6 every reference follows the code: importers, seams, the tests that
  read source, the goldens, and the collected test ids — none skipped or
  xfailed that a run at the base ran;
- AC-7 current docs name each new home, history stays byte-identical,
  ``factory/pipeline/**`` is fenced;
- AC-1..3 (slice S3, on the split code): the misplaced primitives, the
  ``contract``/``toolkit`` cycle, one git wrapper.

The guards and their evidence live in ``tests/_support/f55.py``; the
goldens in ``tests/_support/f55_golden/`` were recorded on the unsplit
code at the base (``BASE_COMMIT`` in that module: each merge of main moves
it, and they are re-derived there).
"""

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml
from _support import f55

# --------------------------------------------------------------------------
# AC-4: the guards
# --------------------------------------------------------------------------

#: A module the tests plant: it binds a name and never reads it.
PLANTED_LIBRARY = '''
def recorded_repos(factory_root=None):
    """Every repo the ledger records."""
    return []
'''

#: The same name read through a PARAMETER that carries the module's own
#: name. Sharing the text is all it does: it is no import binding, so it
#: is not a read of the module.
PLANTED_PARAMETER_READER = '''
def report(planted_library, root):
    return planted_library.recorded_repos(root)
'''

#: The real shape: the reader imports the module; the attribute load is a
#: call-time read of the module's global.
PLANTED_IMPORT_READER = '''
from factory import planted_library as approvals


def report(root):
    return approvals.recorded_repos(root)
'''

#: A function-local import is as good a binding as a module-level one.
PLANTED_LOCAL_IMPORT_READER = '''
def report(root):
    import factory.planted_library as approvals

    return approvals.recorded_repos(root)
'''

#: Text that only LOOKS like a read: a docstring, a comment, a string and
#: a store. None is a Load of the module's global.
PLANTED_TEXT_ONLY_READER = '''
from factory import planted_library as approvals


def report(root):
    """approvals.recorded_repos(root) belongs in a docstring."""
    # approvals.recorded_repos(root) in a comment reads nothing
    text = "approvals.recorded_repos"
    approvals.recorded_repos = report
    return text
'''

PLANTED_SEAM = (
    'def test_planted(monkeypatch):\n'
    '    monkeypatch.setattr("factory.planted_library.recorded_repos",\n'
    '                        lambda factory_root=None: [])\n'
)

PLANTED_PARAMETER_SEAM = (
    'def test_planted(approvals, monkeypatch):\n'
    '    monkeypatch.setattr(approvals, "recorded_repos", lambda factory_root=None: [])\n'
)

#: A literal, resolvable target whose NAME is held in a variable: fails
#: closed exactly like a variable-held target.
PLANTED_VARIABLE_NAME_SEAM = (
    'def test_planted(monkeypatch):\n'
    '    import factory.planted_library as target\n'
    '\n'
    '    name = "recorded_repos"\n'
    '    monkeypatch.setattr(target, name, lambda factory_root=None: [])\n'
)

#: A module imported at module level and then REASSIGNED there: which one
#: the seam patches cannot be said — unresolved, not "the import".
PLANTED_REASSIGNED_SEAM = (
    'import factory.planted_library as target\n'
    'target = something_else()\n'
    '\n'
    '\n'
    'def test_planted(monkeypatch):\n'
    '    monkeypatch.setattr(target, "recorded_repos", lambda factory_root=None: [])\n'
)

PLANTED_CONTEXT_SEAM = (
    'import pytest\n'
    '\n'
    '\n'
    'def test_planted():\n'
    '    with pytest.MonkeyPatch.context() as mp:\n'
    '        mp.setattr("factory.planted_library.recorded_repos",\n'
    '                   lambda factory_root=None: [])\n'
    '\n'
    '    pytest.MonkeyPatch().setattr("factory.planted_library.recorded_repos",\n'
    '                                 lambda factory_root=None: [])\n'
)


#: A1 (review, round 1): at the base both functions read ``N`` in
#: orchestrator.py.
PLANTED_BASE_ORCHESTRATOR = '''
def N():
    return 1


def caller():
    return N()


def moved():
    return N()
'''

#: Now orchestrator imports N from a planted pipeline module and still
#: calls it — a seam on orchestrator.N reads live — while ``moved`` lives
#: in that module and reads N through ITS global, which the seam never touches.
PLANTED_MOVED = {
    "factory.orchestrator": "from factory.pipeline_planted import N\n\n\n"
                            "def caller():\n    return N()\n",
    "factory.pipeline_planted": "def N():\n    return 1\n\n\n"
                                "def moved():\n    return N()\n",
}

#: Every reader moved together: a seam on the new home reaches them all.
PLANTED_MOVED_TOGETHER = {
    "factory.pipeline_planted": "def N():\n    return 1\n\n\n"
                                "def caller():\n    return N()\n\n\n"
                                "def moved():\n    return N()\n",
}

PLANTED_SEAM_ON_ORCH = (
    "import factory.orchestrator as orch\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(orch, "N", lambda: 2)\n'
)

PLANTED_SEAM_ON_PIPE = (
    "import factory.pipeline_planted as pipe\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(pipe, "N", lambda: 2)\n'
)

#: A reader split into helpers WHERE IT LIVES still reaches the name
#: through them; a helper that moved to another module does not.
PLANTED_SPLIT_AT_HOME = {
    "factory.orchestrator": "def N():\n    return 1\n\n\n"
                            "def caller():\n    return _helper()\n\n\n"
                            "def _helper():\n    return N()\n",
}
PLANTED_SPLIT_AWAY = {
    "factory.orchestrator": "from factory.pipeline_planted import _helper, N\n\n\n"
                            "def caller():\n    return _helper()\n\n\n"
                            "def stay():\n    return N()\n",
    "factory.pipeline_planted": "def N():\n    return 1\n\n\n"
                                "def _helper():\n    return N()\n",
}

#: S2a (a defect in the reach check): ONE helper read by code in two
#: modules. ``caller`` stayed in orchestrator, ``moved`` lives in the
#: pipeline module; each reads ``N`` where it is. A test must patch both,
#: and the pair is judged together: each seam alone reaches only part of
#: what the one seam at the base reached.
PLANTED_SPLIT_READERS = {
    "factory.orchestrator": "from factory.pipeline_planted import N\n\n\n"
                            "def caller():\n    return N()\n",
    "factory.pipeline_planted": "def N():\n    return 1\n\n\n"
                                "def moved():\n    return N()\n",
}
PLANTED_SEAM_ON_BOTH = (
    "import factory.orchestrator as orch\n"
    "import factory.pipeline_planted as pipe\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(orch, "N", lambda: 2)\n'
    '    monkeypatch.setattr(pipe, "N", lambda: 2)\n'
)
PLANTED_SEAM_APART = (
    "import factory.orchestrator as orch\n"
    "import factory.pipeline_planted as pipe\n"
    "\n"
    "\n"
    "def test_old_home(monkeypatch):\n"
    '    monkeypatch.setattr(orch, "N", lambda: 2)\n'
    "\n"
    "\n"
    "def test_new_home(monkeypatch):\n"
    '    monkeypatch.setattr(pipe, "N", lambda: 2)\n'
)
#: A third reader, in a third module: the pair on two modules misses it.
PLANTED_THREE_HOMES = {
    **PLANTED_SPLIT_READERS,
    "factory.third_planted": "from factory.pipeline_planted import N\n\n\n"
                             "def elsewhere():\n    return N()\n",
}
PLANTED_BASE_THREE = '''
def N():
    return 1


def caller():
    return N()


def moved():
    return N()


def elsewhere():
    return N()
'''


#: B2 (review, round 1): a parameter, a local and a function-local import
#: share the patched name. None is a read of the module global.
PLANTED_SHADOWING_LIBRARY = '''
def recorded_repos(factory_root=None):
    """Every repo the ledger records."""
    return [_parameter(1), _local(2)]


def _parameter(recorded_repos):
    recorded_repos()


def _local(x):
    recorded_repos = x
    return recorded_repos


def _imported():
    from pathlib import Path as recorded_repos

    return recorded_repos
'''

#: The genuine read: the patched name is loaded as the module global.
PLANTED_READING_LIBRARY = '''
def recorded_repos(factory_root=None):
    """Every repo the ledger records."""
    return _reader()


def _reader():
    return recorded_repos()
'''


#: Review, round 2 — a defect in the scope-aware read map above. A
#: comprehension target binds in the comprehension's own scope: it must not
#: hide a local of the function that shares its name, and nothing else may
#: it bind. Five shapes, each with its own mutant.
#: (1) A local AND a comprehension target of the same name: every read is local.
PLANTED_LOCAL_AND_TARGET = '''
def recorded_repos(factory_root=None):
    """Every repo the ledger records."""
    recorded_repos = [1, 2]
    return [recorded_repos for recorded_repos in ()], recorded_repos
'''

#: (2) A comprehension target only: outside the comprehension the name is
#: the module's global.
PLANTED_TARGET_ONLY = '''
def recorded_repos(factory_root=None):
    """Every repo the ledger records."""
    return [recorded_repos for recorded_repos in ()], recorded_repos
'''

#: (3) A nested comprehension: its iterable reads the outer comprehension's
#: target, not the module's global of that name.
PLANTED_NESTED_TARGET = '''
def recorded_repos(factory_root=None):
    """Every repo the ledger records."""
    return [[cell for cell in recorded_repos] for recorded_repos in rows()]
'''

#: (4) A module-level comprehension target binds no module name.
PLANTED_MODULE_TARGET = '''
_FOUND = [recorded_repos for recorded_repos in ()]
'''

#: (5) A class body: a comprehension target inside it is no member — the next
#: statement reads the module's global.
PLANTED_CLASS_TARGET = '''
def recorded_repos(factory_root=None):
    """Every repo the ledger records."""
    return []


class Library:
    ROWS = [recorded_repos for recorded_repos in ()]
    COUNT = len(recorded_repos)
'''


#: The resolver's corner (reported in S2a; fixed after part 1). A
#: comprehension is a scope of its own: inside it its targets shadow an
#: import of the same name, so a seam call written there patches the
#: loop's variable — never the module — and must not read live.
PLANTED_SEAM_IN_A_COMPREHENSION = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    '_PATCHED = [monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
    "            for library in [object()]]\n"
)
PLANTED_SEAM_IN_A_NESTED_COMPREHENSION = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    '_PATCHED = [[monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
    "             for _ in row] for library in [object()]]\n"
)
#: A comprehension's first iterable is evaluated outside its own scope: the
#: alias there is still the module.
PLANTED_SEAM_IN_A_FIRST_ITERABLE = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "_SEEN = [library for library\n"
    '          in [monkeypatch.setattr(library, "recorded_repos", lambda: []), object()]]\n'
)
#: Controls: a comprehension elsewhere binds nothing for a seam outside it.
PLANTED_SEAM_BESIDE_A_COMPREHENSION = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "_SEEN = [library for library in [object()]]\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)
#: The same shape without a comprehension: a module-level loop that rebinds
#: the alias leaves it the loop's last value, not the module.
PLANTED_SEAM_AFTER_A_LOOP_REBINDS_THE_ALIAS = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "for library in [object()]:\n"
    "    pass\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)
#: …and a loop that rebinds another name changes nothing.
PLANTED_SEAM_AFTER_ANOTHER_LOOP = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "for other in [object()]:\n"
    "    pass\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)

#: Review, round 1 (B1): a store that reaches a scope's binding from a
#: NESTED scope rebinds it — a function's ``global`` store into the
#: module's alias. Where that function has run, the name is whatever it
#: stored, so the seam resolves to neither.
PLANTED_SEAM_AFTER_A_GLOBAL_REBINDS_THE_ALIAS = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "def _rebind():\n"
    "    global library\n"
    "    library = object()\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    "    _rebind()\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)
#: …from any depth: a function inside a function stores the global the same.
PLANTED_SEAM_AFTER_A_NESTED_GLOBAL_REBINDS_THE_ALIAS = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "def _outer():\n"
    "    def _rebind():\n"
    "        global library\n"
    "        library = object()\n"
    "\n"
    "    return _rebind\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    "    _outer()()\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)
#: …and from a class body: a ``global`` store there is the module's too.
PLANTED_SEAM_AFTER_A_CLASS_BODY_GLOBAL_REBIND = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "class Rebind:\n"
    "    global library\n"
    "    library = object()\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)
#: The sibling, found while planting B1: a nested function's ``nonlocal``
#: store rebinds the ENCLOSING function's own function-local alias.
PLANTED_SEAM_AFTER_A_NONLOCAL_REBINDS_THE_ALIAS = (
    "def test_planted(monkeypatch):\n"
    "    import factory.planted_library as library\n"
    "\n"
    "    def _rebind():\n"
    "        nonlocal library\n"
    "        library = object()\n"
    "\n"
    "    _rebind()\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)
#: …through functions between that do not bind it: the store reaches the
#: one that does.
PLANTED_SEAM_AFTER_A_DEEP_NONLOCAL_REBINDS_THE_ALIAS = (
    "def test_planted(monkeypatch):\n"
    "    import factory.planted_library as library\n"
    "\n"
    "    def _middle():\n"
    "        def _rebind():\n"
    "            nonlocal library\n"
    "            library = object()\n"
    "\n"
    "        _rebind()\n"
    "\n"
    "    _middle()\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)
#: Controls: a ``global`` declaration with no store behind it rebinds
#: nothing, and neither does a store of another name.
PLANTED_SEAM_AFTER_A_BARE_GLOBAL_DECLARATION = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "def _peek():\n"
    "    global library\n"
    "    return library\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    "    _peek()\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)
PLANTED_SEAM_AFTER_A_GLOBAL_STORE_OF_ANOTHER_NAME = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "def _rebind():\n"
    "    global other\n"
    "    other = object()\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    "    _rebind()\n"
    '    monkeypatch.setattr(library, "recorded_repos", lambda: [])\n'
)


def _planted(test_source: str, *readers: str, library: str = PLANTED_LIBRARY,
             modules: dict | None = None, base: dict | None = None,
             probe_only: bool = False) -> list:
    """The probe file's violations for a planted seam world that holds
    nothing of the real tree (2026-12-16): no real factory module, none of
    the real read-through map, none of the real base history. ``modules``
    replaces the planted world's modules whole (a moved orchestrator and a
    pipeline module); ``base`` is what a planted module looked like at the
    base. Only the probe file's own lines are returned (``probe_only`` is
    kept for the callers that pass it; it is always so: with no real module
    every real seam names no module, which is noise).

    Judged with the real tree, what the real tree held decided what a
    planted case showed. The clock worlds showed it first (the same
    evening: three rule plants died at a test that had no case for them,
    through the real orchestrator's context class); for a seam world the
    way in is by name — a real function of a planted reader's name that
    reads the same name turns a planted "lost" case green, and the next
    move can add that name. So the three real inputs are out of every
    world this builds, and each is said here, against its real value read
    outside the patches: the list must not be empty, or nothing is checked.
    """
    real_modules = f55._World().factory_modules()
    real_through = f55._file_read_through()
    real_base = f55.base_module_paths()
    assert real_modules and real_through and real_base, (
        "the real tree has factory modules, a read-through map and a base: "
        "without all three nothing below is checked")
    world = {"factory.planted_library": library}
    world.update({f"factory.planted_reader_{n}": reader
                  for n, reader in enumerate(readers, start=1)})
    world.update(modules or {})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "_FACTORY_FILES", {})
        # it takes a world's own repo and base now (F-55 S2c-4). The read-through map needs no plant
        # under a planted package layout `_file_read_through` answers from the world's own package
        mp.setattr(f55, "base_module_paths", lambda *args, **kwargs: {})
        assert not f55._World().factory_modules(), (
            "a planted seam world holds real modules: "
            f"{sorted(f55._World().factory_modules())[:3]}")
        assert not f55._file_read_through(), (
            "a planted seam world holds the real tree's read-through map: "
            f"{sorted(f55._file_read_through())[:3]}")
        assert not f55.base_module_paths(), (
            "a planted seam world holds the real tree's base history: "
            f"{sorted(f55.base_module_paths())[:3]}")
        found = f55.seam_violations(
            planted_tests={"tests/_planted_f55.py": test_source},
            planted_modules=world, planted_base=base)
    return [line for line in found if line.startswith("tests/_planted_f55.py:")]


def test_ac_4(monkeypatch):
    """AC-4: the guards pass on the unsplit code and fail on each mistake
    a move makes.

    (a) Seam integrity: every ``monkeypatch.setattr`` in ``tests/`` whose
    target is a factory module names an attribute that exists there and is
    read at call time through that module; a target the guard cannot
    resolve fails closed, naming file:line. "Read" is the recorded reading
    (BOOTSTRAP §F-55): the module's own code loads it, or another factory
    module loads it as the module's attribute through that reader's own
    import binding.
    (b) Fence coverage: every module holding the orchestrator's code is
    matched by ``paths.protected`` and by each risk glob that matched
    ``orchestrator.py`` — read from the profile AT THE BASE and from the
    live one.
    (c) Golden runs: recorded on the unsplit code, byte-identical since,
    and together entered each of the six frozen functions.
    """
    # ---- (a) every real seam is live or out of scope --------------------
    report = f55.seam_report()
    dead = [seam.render() for seam in report if seam.status == f55.DEAD]
    assert not dead, "dead or unresolvable test seams:\n" + "\n".join(dead)
    # The reading's first side: the shared-read seam is LIVE. doctor.py,
    # lifecycle.py and escapes.py read `approvals.recorded_repos` at call
    # time through their own import of the module.
    shared = [seam for seam in report if seam.target == "factory.approvals"
              and seam.name == "recorded_repos"]
    assert len(shared) == 1, shared
    assert shared[0].status == f55.LIVE, shared[0].render()
    # The reading's other side: text is not a read.
    assert _planted(PLANTED_SEAM) == [
        "tests/_planted_f55.py:2: violation factory.planted_library.recorded_repos: "
        "`factory.planted_library` binds `recorded_repos` but nothing reads it "
        "through that module"], "a name nobody reads must be flagged"
    same = ("tests/_planted_f55.py:2: violation factory.planted_library.recorded_repos: "
            "`factory.planted_library` binds `recorded_repos` but nothing reads it "
            "through that module")
    assert _planted(PLANTED_SEAM, PLANTED_PARAMETER_READER) == [same], (
        "a parameter that merely shares the alias's text must not count as a read")
    assert _planted(PLANTED_SEAM, PLANTED_TEXT_ONLY_READER) == [same], (
        "a docstring, a comment, a string or a store is not a read")
    # ...and the positive controls pass.
    assert _planted(PLANTED_SEAM, PLANTED_IMPORT_READER) == []
    assert _planted(PLANTED_SEAM, PLANTED_LOCAL_IMPORT_READER) == []
    # Fail closed, naming file:line: a variable-held target...
    assert _planted(PLANTED_PARAMETER_SEAM) == [
        "tests/_planted_f55.py:2: violation .: unresolvable target: `approvals` is a "
        "local variable (a parameter or a reassigned name), not an import"]
    # A resolvable target whose NAME is held in a variable fails closed too.
    assert _planted(PLANTED_VARIABLE_NAME_SEAM) == [
        "tests/_planted_f55.py:5: violation factory.planted_library.: unresolvable: "
        "the patched name is held in a variable (Name)"]
    # Imported and then reassigned in one scope: either could be meant.
    assert _planted(PLANTED_REASSIGNED_SEAM) == [
        "tests/_planted_f55.py:6: violation .: unresolvable target: `target` is imported "
        "and also assigned in this file: either could be meant"]
    # ...on any MonkeyPatch-bound receiver: the context manager's target
    # and a bare instance are seams like the fixture is.
    assert _planted(PLANTED_CONTEXT_SEAM) == [
        "tests/_planted_f55.py:6: violation factory.planted_library.recorded_repos: "
        "`factory.planted_library` binds `recorded_repos` but nothing reads it "
        "through that module",
        "tests/_planted_f55.py:9: violation factory.planted_library.recorded_repos: "
        "`factory.planted_library` binds `recorded_repos` but nothing reads it "
        "through that module"]

    # A1 (review): a seam is LIVE only if it still reaches every reader it
    # reached at the base. Orchestrator imports N and calls it, so the seam
    # on orchestrator.N reads live — but ``moved`` now reads N through the
    # pipeline module's own global.
    # Eleven of the scenarios from here to PLANTED_THREE_HOMES stand a
    # planted module in the REAL orchestrator's place, by name:
    # ``factory.orchestrator`` replaced whole in the world,
    # ``factory.pipeline_planted`` beside it. The name is all they take from
    # the real tree — the world holds no real module, so none of the real
    # orchestrator's read-through map or base history reaches them
    # (2026-12-16).
    at_base = {"factory.orchestrator": PLANTED_BASE_ORCHESTRATOR}
    assert _planted(PLANTED_SEAM_ON_ORCH, modules=PLANTED_MOVED, base=at_base,
                    probe_only=True) == [
        "tests/_planted_f55.py:5: violation factory.orchestrator.N: partial: no "
        "longer reaches factory.pipeline_planted:moved — it read `N` through "
        "factory.orchestrator at the base"]
    # The mirror: the seam follows the name to its new home while a reader
    # stayed behind in the old one.
    assert _planted(PLANTED_SEAM_ON_PIPE, modules=PLANTED_MOVED, base=at_base,
                    probe_only=True) == [
        "tests/_planted_f55.py:5: violation factory.pipeline_planted.N: partial: no "
        "longer reaches factory.orchestrator:caller — it read `N` through "
        "factory.orchestrator at the base"]
    # ...and the controls: nothing moved, or everything moved together.
    assert _planted(PLANTED_SEAM_ON_ORCH, modules=at_base, base=at_base,
                    probe_only=True) == []
    assert _planted(PLANTED_SEAM_ON_PIPE, modules=PLANTED_MOVED_TOGETHER, base=at_base,
                    probe_only=True) == []
    # A reader split into helpers where it lives still reaches the name
    # through them; a helper in another module reads it through THAT module.
    one_reader = {"factory.orchestrator": PLANTED_BASE_ORCHESTRATOR.split("\n\n\ndef moved")[0]}
    assert _planted(PLANTED_SEAM_ON_ORCH, modules=PLANTED_SPLIT_AT_HOME, base=one_reader,
                    probe_only=True) == []
    two_readers = {"factory.orchestrator": PLANTED_BASE_ORCHESTRATOR.replace(
        "def moved", "def stay")}
    assert _planted(PLANTED_SEAM_ON_ORCH, modules=PLANTED_SPLIT_AWAY, base=two_readers,
                    probe_only=True) == [
        "tests/_planted_f55.py:5: violation factory.orchestrator.N: partial: no longer "
        "reaches nothing (gone, or split out of reach):caller — it read `N` through "
        "factory.orchestrator at the base"]

    # S2a (a defect in the reach check): one helper read by code in two
    # modules needs a seam on both, and the pair is judged together.
    old_only = ("tests/_planted_f55.py:6: violation factory.orchestrator.N: partial: no "
                "longer reaches factory.pipeline_planted:moved — it read `N` through "
                "factory.orchestrator at the base")
    new_only = ("tests/_planted_f55.py:7: violation factory.pipeline_planted.N: partial: no "
                "longer reaches factory.orchestrator:caller — it read `N` through "
                "factory.orchestrator at the base")
    assert _planted(PLANTED_SEAM_ON_BOTH, modules=PLANTED_SPLIT_READERS, base=at_base,
                    probe_only=True) == [], "one test's two seams on N reach every reader"
    assert _planted(PLANTED_SEAM_ON_ORCH, modules=PLANTED_SPLIT_READERS, base=at_base,
                    probe_only=True) == [old_only.replace(":6:", ":5:")], \
        "the old home's seam alone does not reach the reader that moved"
    assert _planted(PLANTED_SEAM_ON_PIPE, modules=PLANTED_SPLIT_READERS, base=at_base,
                    probe_only=True) == [new_only.replace(":7:", ":5:")], \
        "the new home's seam alone does not reach the reader that stayed"
    assert _planted(PLANTED_SEAM_APART, modules=PLANTED_SPLIT_READERS, base=at_base,
                    probe_only=True) == [old_only.replace(":6:", ":6:"),
                                         new_only.replace(":7:", ":10:")], \
        "a seam on each module in two different tests: each reaches only part"
    together = ("partial: the seams on `factory.orchestrator.N` and "
                "`factory.pipeline_planted.N` together no longer reach "
                "factory.third_planted:elsewhere — it read `N` through "
                "factory.orchestrator at the base")
    assert _planted(PLANTED_SEAM_ON_BOTH, modules=PLANTED_THREE_HOMES,
                    base={"factory.orchestrator": PLANTED_BASE_THREE},
                    probe_only=True) == [
        "tests/_planted_f55.py:6: violation factory.orchestrator.N: " + together,
        "tests/_planted_f55.py:7: violation factory.pipeline_planted.N: " + together], \
        "a pair that still misses a reader is named, on both of its seams"

    # The resolver's corner (reported in S2a; fixed after part 1): a
    # comprehension is a scope of its own, and an alias that its own file
    # rebinds is no longer trusted to be the import.
    corner = ("tests/_planted_f55.py:4: violation .: unresolvable target: `library` is a "
              "comprehension's own variable here, not the import of that name")
    rebind = ("tests/_planted_f55.py:9: violation .: unresolvable target: `library` is imported "
              "and also rebound in this file (a loop, with, except or match target, or a def of "
              "that name): either could be meant")
    live = dict(library=PLANTED_READING_LIBRARY, probe_only=True)
    assert _planted(PLANTED_SEAM_IN_A_COMPREHENSION, **live) == [corner], \
        "a seam inside a comprehension that binds the alias's name patches the loop's variable"
    assert _planted(PLANTED_SEAM_IN_A_NESTED_COMPREHENSION, **live) == [corner], \
        "the outer comprehension's target shadows inside the inner one"
    assert _planted(PLANTED_SEAM_IN_A_FIRST_ITERABLE, **live) == [], \
        "a comprehension's first iterable is evaluated outside its own scope"
    assert _planted(PLANTED_SEAM_BESIDE_A_COMPREHENSION, **live) == [], \
        "a comprehension elsewhere shadows nothing for a seam outside it"
    assert _planted(PLANTED_SEAM_AFTER_A_LOOP_REBINDS_THE_ALIAS, **live) == [rebind], \
        "a module-level loop that rebinds the alias leaves it the loop's last value"
    assert _planted(PLANTED_SEAM_AFTER_ANOTHER_LOOP, **live) == [], \
        "a loop that rebinds another name changes nothing"

    # B1 (review, round 1): the same from INSIDE a nested scope. A
    # function's `global` store rebinds the module's alias; a nested
    # function's `nonlocal` store rebinds its enclosing function's (the
    # sibling, found while planting B1). Either could be meant.
    def rebind(kind: str, line: int) -> str:
        return (f"tests/_planted_f55.py:{line}: violation .: unresolvable target: `library` is "
                f"imported and also rebound from a nested scope (a `{kind}` store): "
                "either could be meant")

    assert _planted(PLANTED_SEAM_AFTER_A_GLOBAL_REBINDS_THE_ALIAS, **live) == [
        rebind("global", 11)], "a function's global store rebinds the module's alias"
    assert _planted(PLANTED_SEAM_AFTER_A_NESTED_GLOBAL_REBINDS_THE_ALIAS, **live) == [
        rebind("global", 14)], "a function inside a function stores the global the same"
    assert _planted(PLANTED_SEAM_AFTER_A_CLASS_BODY_GLOBAL_REBIND, **live) == [
        rebind("global", 10)], "a global store in a class body is the module's too"
    assert _planted(PLANTED_SEAM_AFTER_A_NONLOCAL_REBINDS_THE_ALIAS, **live) == [
        rebind("nonlocal", 9)], "a nested function's nonlocal store rebinds the local alias"
    assert _planted(PLANTED_SEAM_AFTER_A_DEEP_NONLOCAL_REBINDS_THE_ALIAS, **live) == [
        rebind("nonlocal", 12)], "the store reaches the function that binds the alias"
    # A declaration with no store behind it rebinds nothing; nor does a
    # store of another name.
    assert _planted(PLANTED_SEAM_AFTER_A_BARE_GLOBAL_DECLARATION, **live) == [], \
        "a global declaration that stores nothing leaves the alias the import"
    assert _planted(PLANTED_SEAM_AFTER_A_GLOBAL_STORE_OF_ANOTHER_NAME, **live) == [], \
        "a global store of another name changes nothing"

    # B2 (review): a name that only a parameter, a local or a function-local
    # import shares with the global is not a read of it.
    unread = ("tests/_planted_f55.py:2: violation factory.planted_library.recorded_repos: "
              "`factory.planted_library` binds `recorded_repos` but nothing reads it "
              "through that module")
    assert _planted(PLANTED_SEAM, library=PLANTED_SHADOWING_LIBRARY) == [unread]
    assert _planted(PLANTED_SEAM, library=PLANTED_READING_LIBRARY) == []

    # Review, round 2 — a defect in that map: a comprehension target hid a
    # local of the same name, so reads of the local counted as reads through
    # the module. Five shapes, each with its own mutant.
    unbound = ("tests/_planted_f55.py:2: violation factory.planted_library.recorded_repos: "
               "no attribute `recorded_repos` on `factory.planted_library`")
    assert _planted(PLANTED_SEAM, library=PLANTED_LOCAL_AND_TARGET) == [unread], \
        "a comprehension target must not hide the function's local of the same name"
    assert _planted(PLANTED_SEAM, library=PLANTED_TARGET_ONLY) == [], \
        "outside the comprehension the name is the module's global"
    assert _planted(PLANTED_SEAM, library=PLANTED_NESTED_TARGET) == [unread], \
        "a nested comprehension's iterable reads the outer comprehension's target"
    assert _planted(PLANTED_SEAM, library=PLANTED_MODULE_TARGET) == [unbound], \
        "a module-level comprehension target binds no module name"
    assert _planted(PLANTED_SEAM, library=PLANTED_CLASS_TARGET) == [], \
        "inside a class body a comprehension target is no member: the module's global is read"

    # ---- (b) the fences -------------------------------------------------
    assert f55.risk_globs_matching_orchestrator(f55.base_profile()) == {}, (
        "a paths.risk glob now matches factory/orchestrator.py at the base: the "
        "risk half of this check is no longer empty — read it before changing it")
    assert f55.fence_violations() == []
    split = ["factory/orchestrator.py", "factory/pipeline/review.py"]
    protected = ["factory/**", "tests/**"]
    # A pipeline module outside paths.protected is an unfenced copy.
    unfenced = {"paths": {"protected": ["factory/orchestrator.py", "tests/**"],
                          "risk": {}}}
    assert f55.fence_violations(
        modules=split, protected=unfenced["paths"]["protected"],
        at_base=unfenced, at_live=unfenced) == [
        "factory/pipeline/review.py is not matched by paths.protected"]
    # A risk glob that matched the orchestrator at the base must follow
    # the code, though the LIVE profile no longer carries it.
    glob = ["factory/orchestrator.py", "factory/pipeline/sweep.py"]
    with_risk = {"paths": {"protected": protected,
                           "risk": {"factory_control": glob}}}
    without_risk = {"paths": {"protected": protected, "risk": {}}}
    assert f55.fence_violations(modules=split, protected=protected,
                                at_base=with_risk, at_live=without_risk) == [
        "factory/pipeline/review.py is not matched by the base profile's "
        "`factory_control` risk globs ['factory/orchestrator.py'], "
        "which match factory/orchestrator.py"]
    # ...and one added to the live profile is noticed the day it matches.
    assert f55.fence_violations(modules=split, protected=protected,
                                at_base=without_risk, at_live=with_risk) == [
        "factory/pipeline/review.py is not matched by the live profile's "
        "`factory_control` risk globs ['factory/orchestrator.py'], "
        "which match factory/orchestrator.py"]
    # The same through the DEFAULT readers — the path the real check takes:
    # the base's globs are read by the check's own base reader, whoever
    # supplies it, never borrowed from the live one.
    monkeypatch.setattr(f55, "base_profile", lambda: with_risk)
    monkeypatch.setattr(f55, "live_profile", lambda: without_risk)
    assert f55.fence_violations(modules=split, protected=protected) == [
        "factory/pipeline/review.py is not matched by the base profile's "
        "`factory_control` risk globs ['factory/orchestrator.py'], "
        "which match factory/orchestrator.py"]
    monkeypatch.undo()
    # And the real base reader reads history: the committed base profile,
    # which this work order's live edits do not touch.
    shown = subprocess.run(
        ["git", "-C", str(f55.REPO), "show", f"{f55.BASE_COMMIT}:.factory/project.yaml"],
        check=True, capture_output=True, text=True).stdout
    assert f55.base_profile() == yaml.safe_load(shown)
    assert f55.base_profile() != f55.live_profile(), (
        "the base and the live profile read the same: this check is vacuous "
        "until a work order edits the live file")

    # ---- (c) the goldens ------------------------------------------------
    goldens = f55.recorded_goldens()
    assert sorted(goldens) == sorted(f55.SCENARIOS), (
        "the recorded scenarios and the registered ones differ: a scenario "
        "that reaches a frozen function must never be dropped quietly")
    entered: dict = {}
    kinds = set()
    for name, files in goldens.items():
        assert "entered.json" in files, f"{name}: no entry record"
        counts = json.loads(files["entered.json"])
        _, expected = f55.SCENARIOS[name]
        assert all(counts.get(fn, 0) >= 1 for fn in expected), (
            f"{name}: its recorded run did not enter {sorted(expected)}: {counts}")
        for fn, count in counts.items():
            entered[fn] = max(entered.get(fn, 0), count)
        for artifact in files:
            for kind in ("report-", "trace-", "fix-list-", "pr-"):
                if f"/{kind}" in f"/{artifact}" or artifact.startswith(kind):
                    kinds.add(kind)
    assert all(entered.get(fn, 0) >= 1 for fn in f55.FROZEN), (
        f"no golden run entered: "
        f"{[fn for fn in f55.FROZEN if not entered.get(fn)]}")
    assert kinds == {"report-", "trace-", "fix-list-", "pr-"}, (
        f"the goldens must record a stored report, a trace, a fix list and a "
        f"PR body; they hold {sorted(kinds)}")


@pytest.mark.parametrize("scenario", sorted(f55.SCENARIOS))
def test_golden_run(scenario: str, tmp_path: Path, monkeypatch):
    """AC-4(c): a scripted end-to-end run leaves exactly the bytes it left
    on the unsplit code — the stored report, the trace, the fix list, the
    PR body and the rest — and it enters the frozen functions it exists
    for. Only run ids, timestamps, temp paths, git object ids and pytest's
    own durations are normalised, each by its exact value."""
    stage, not_entered = f55.run_scenario(scenario, tmp_path, monkeypatch)
    assert not not_entered, (
        f"the `{scenario}` run did not enter {not_entered}: {stage.entered}")
    problems = f55.compare_or_record(scenario, stage)
    assert not problems, "\n".join(problems)


#: S2c-2: the run context's clock. At the base ``collect`` read ``time``
#: through the planted library; it now lives in a reader module and reads the
#: clock as ``ctx.monotonic()``, which the library's ``run_once`` binds to a
#: lambda over the library's own ``time``. The seam on the library's ``time``
#: reaches it through that binding — and only through it
#: (:func:`f55._context_clock`). The real orchestrator is left alone: replaced,
#: every function that read ``time`` there at the base would be a violation.
PLANTED_CLOCK_AT_BASE = '''
import time


def collect(ctx, st):
    return time.monotonic()


def phase(ctx):
    return time.monotonic()
'''
PLANTED_CLOCK_HEAD = (
    "import time\n"
    "\n"
    "\n"
    "class _Ctx:\n"
    '    monotonic: "Callable[[], float]"\n'
)
PLANTED_CLOCK_LATE = (
    "def run_once():\n"
    "    ctx = _Ctx(monotonic=lambda: time.monotonic())\n"
    "    return collect(ctx)\n"
)
PLANTED_CLOCK_PHASE = "\n\n\ndef phase(ctx):\n    return time.monotonic()\n"
PLANTED_CLOCK_READER = "def collect(ctx, st):\n    return ctx.monotonic()\n"
PLANTED_CLOCK_SEAM = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(library, "time", _Fake())\n'
)
#: F-55 S2d, slice B: the same test with a seam on a second module's `time` too — a
#: seam GROUP must cover every module that hands a function its clock.
PLANTED_CLOCK_SEAM_ON_BOTH = (
    "import factory.planted_library as library\n"
    "import factory.planted_reader_2 as later\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(library, "time", _Fake())\n'
    '    monkeypatch.setattr(later, "time", _Fake())\n'
)
PLANTED_CLOCK_OWN_TIME_MISSING = (
    "tests/_planted_f55.py:5: violation factory.planted_library.time: partial: the "
    "seams on `factory.planted_library.time` do not cover every module whose clock "
    "a call of fanout hands — `factory.planted_reader_2.time` is missing — it read "
    "`time` through factory.planted_library at the base")
PLANTED_CLOCK_NOTHING = (
    "tests/_planted_f55.py:5: violation factory.planted_library.time: partial: no "
    "longer reaches nothing (gone, or split out of reach):collect — it read `time` "
    "through factory.planted_library at the base")
PLANTED_CLOCK_BUILDER_EAGER = (
    "def run_once():\n    ctx = _Ctx(monotonic=time.monotonic)\n"
    "    return collect(ctx)\n")
PLANTED_CLOCK_BUILDER_LOCAL = (
    "def run_once():\n    clock = time.monotonic\n"
    "    ctx = _Ctx(monotonic=clock)\n    return collect(ctx)\n")
PLANTED_CLOCK_BUILDER_IMPORTED = (
    "from factory.planted_reader_2 import now\n\n\n"
    "def run_once():\n    ctx = _Ctx(monotonic=now)\n    return collect(ctx)\n")
PLANTED_CLOCK_BUILDER_NO_FIELD = (
    "def run_once():\n    ctx = _Ctx(monotonic=lambda: time.monotonic())\n"
    "    return _Ctx() or collect(ctx)\n")
PLANTED_CLOCK_BUILDER_MORE = (
    "def run_once():\n    ctx = _Ctx(monotonic=lambda: time.monotonic() + 1)\n"
    "    return collect(ctx)\n")
PLANTED_CLOCK_BUILDER_PARAMETER = (
    "def run_once(time):\n    ctx = _Ctx(monotonic=lambda: time.monotonic())\n"
    "    return collect(ctx)\n")
PLANTED_CLOCK_BUILDER_NESTED = (
    "def _clock():\n    return time.monotonic()\n\n\n"
    "def run_once():\n    ctx = _Ctx(monotonic=_clock)\n    return collect(ctx)\n")
PLANTED_CLOCK_BUILD_EAGER = (
    "import time\n\n\nimport factory.planted_library as lib\n\n\n"
    "def build_other():\n    return lib._Other(monotonic=time.monotonic)\n")
PLANTED_CLOCK_READER_WITH_ARGUMENT = (
    "def collect(ctx, st):\n    return ctx.monotonic(1)\n")
#: At the base ``collect`` read ``N`` in the library. The context there IS
#: built late-bound — so a rule that fired for every name would credit the
#: reader — but the rule is for ``time`` alone: a seam on the library's ``N``
#: stays partial.
PLANTED_N_AT_BASE = '''
def N():
    return 1


def collect(ctx, st):
    return N()


def phase(ctx):
    return N()
'''
PLANTED_N_SEAM = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(library, "N", lambda: 2)\n'
)
PLANTED_N_LIBRARY = (
    "import time\n"
    "\n"
    "\n"
    "def N():\n"
    "    return 1\n"
    "\n"
    "\n"
    "class _Ctx:\n"
    '    monotonic: "Callable[[], float]"\n'
    "\n"
    "\n"
    "def run_once():\n"
    "    ctx = _Ctx(monotonic=lambda: time.monotonic())\n"
    "    return collect(ctx)\n"
    "\n"
    "\n"
    "def phase(ctx):\n"
    "    return N()\n"
)

#: a module that sorts BEFORE the class's home (``factory.planted_library``)
PLANTED_CLOCK_EAGER_ELSEWHERE = (
    "import time\n\n\nimport factory.planted_library as lib\n\n\n"
    "def build_eager():\n    return lib._Ctx(monotonic=time.monotonic)\n")
PLANTED_CLOCK_BY_IMPORT = (
    "import factory.planted_library as lib\n\n\n"
    "def build():\n    return lib._Ctx(monotonic=lambda: lib.time.monotonic())\n")
PLANTED_CLOCK_BY_IMPORT_OF_ANOTHER = (
    "import factory.planted_reader_2 as other\n"
    "import factory.planted_library as lib\n\n\n"
    "def build():\n    return lib._Ctx(monotonic=lambda: other.time.monotonic())\n")
PLANTED_CLOCK_BY_OWN_TIME_ELSEWHERE = (
    "import time\n\n\nimport factory.planted_library as lib\n\n\n"
    "def build():\n    return lib._Ctx(monotonic=lambda: time.monotonic())\n")
#: a class that only shares the name, without the field
PLANTED_CLOCK_SAME_NAME_ONLY = (
    "class _Ctx:\n    other: int = 0\n\n\n"
    "def build():\n    return _Ctx()\n")
#: a module with a `time` of its own that builds no context, a seam on it alone, and the
#: reader as it read through that module at the base
PLANTED_CLOCK_UNBUILT = "import time\n\n\ndef phase(ctx):\n    return time.monotonic()\n"
PLANTED_CLOCK_READ_THERE_AT_BASE = (
    "import time\n\n\ndef collect(ctx, st):\n    return time.monotonic()\n\n\n"
    "def phase(ctx):\n    return time.monotonic()\n")
PLANTED_CLOCK_SEAM_ON_UNBUILT = (
    "import factory.planted_reader_2 as holder\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(holder, "time", _Fake())\n'
)
PLANTED_CLOCK_SAME_NAME_AND_EAGER = (
    "import time\n\n\nimport factory.planted_library as lib\n\n\n"
    "class _Ctx:\n    other: int = 0\n\n\n"
    "def build():\n    return lib._Ctx(monotonic=time.monotonic)\n")


def _unbuilt_seam_violations() -> list:
    """A seam on the ``time`` of a module that builds no context, where the
    reader read at the base: what it must reach, and does not."""
    return _planted_clock(PLANTED_CLOCK_SEAM_ON_UNBUILT, modules={
        "factory.planted_library": PLANTED_CLOCK_HEAD + PLANTED_CLOCK_LATE + PLANTED_CLOCK_PHASE,
        "factory.planted_reader_1": PLANTED_CLOCK_READER,
        "factory.planted_reader_2": PLANTED_CLOCK_UNBUILT,
    }, base={"factory.planted_library": PLANTED_CLOCK_AT_BASE,
             "factory.planted_reader_2": PLANTED_CLOCK_READ_THERE_AT_BASE})


def _planted_clock(test_source: str, *, modules: dict, base: dict | None) -> list:
    """The probe file's violations for a planted clock world, with the clock
    rules' registry built from the PLANTED modules alone.

    The registry is built over every module the world scans, the real tree's
    among them (``_context_clock``), so what the real tree held decided what a
    planted case showed (2026-12-15). The real orchestrator's ``_Ctx`` had no
    clock field and was built without a clock: the rule rightly ignored those
    constructions, three rule plants judged them and so emptied the registry —
    and the hop test's first assertion failed under plants it has no case for.
    With the field and the clock in the real class nothing differed, and the
    same assertion passed under the same plants. Under the scan-order plant the
    real orchestrator, a home of the name that sorts before every planted
    module, saw to it that no planted construction was skipped at all.

    The rules are not touched. The world is built by :func:`_planted`, which
    holds nothing of the real tree for the call — no real module, none of
    the real read-through map, none of the real base history — the world a
    tree without the real one would give, and what the neighbouring guards
    scan: a planted world scans what it planted.
    """
    return _planted(test_source, modules=modules, base=base)


def _clock_violations(built: str, reader: str = PLANTED_CLOCK_READER, *,
                     head: str = PLANTED_CLOCK_HEAD, seam: str = PLANTED_CLOCK_SEAM,
                     extra: dict | None = None) -> list:
    """The probe file's violations for a planted clock world: the library
    builds the context's clock as ``built`` says, a reader module holds
    ``reader``; at the base the reader's function read ``time`` in the library."""
    world = {"factory.planted_library": head + built + PLANTED_CLOCK_PHASE,
             "factory.planted_reader_1": reader}
    world.update(extra or {})
    return _planted_clock(seam, modules=world,
                          base={"factory.planted_library": PLANTED_CLOCK_AT_BASE})


def test_a_planted_seam_world_holds_nothing_of_the_real_tree(monkeypatch):
    """A planted seam world holds nothing of the real tree (2026-12-16):
    no real factory module, none of the real read-through map, none of the
    real base history. :func:`_planted` puts all three out for the call; this
    holds it to it for every world the seam scenarios judge — test_ac_4's
    own forty, run once more under the same eye, their verdict left to
    their test. (The clock worlds' failure, one registry over: by name, a
    real function of a planted reader's name that read the same name could
    turn a planted "lost" case green, and no verdict would change to show
    it.) The three real values are read outside the patches and must be
    non-empty, or nothing here would be checked.
    """
    real_modules = frozenset(f55._World().factory_modules())
    real_through = frozenset(f55._file_read_through())
    real_base = frozenset(f55.base_module_paths())
    assert real_modules and real_through and real_base, (
        "the real tree has factory modules, a read-through map and a base: "
        "without all three nothing below is checked")
    judged: list = []
    report = f55.seam_report

    def noting(**planted):
        if planted.get("planted_tests") or planted.get("planted_modules"):
            modules = frozenset(f55._World().factory_modules())
            judged.append((modules, frozenset(f55._file_read_through()),
                          frozenset(f55.base_module_paths())))
        return report(**planted)

    with monkeypatch.context() as mp:
        mp.setattr(f55, "seam_report", noting)
        _planted(PLANTED_SEAM)
        try:
            test_ac_4(pytest.MonkeyPatch())       # its verdict is its own row's
        except AssertionError:
            pass
    assert judged, "no planted world was judged"
    for modules, through, base in judged:
        assert not modules & real_modules, (
            f"a planted seam world holds real modules: {sorted(modules & real_modules)[:3]}")
        assert not through & real_through, (
            "a planted seam world holds the real tree's read-through map: "
            f"{sorted(through & real_through)[:3]}")
        assert not base & real_base, (
            "a planted seam world holds the real tree's base history: "
            f"{sorted(base & real_base)[:3]}")


def test_the_seam_guard_follows_the_run_context_clock():
    """AC-4a, the reach check (S2c-2): a function that reads the clock as
    ``ctx.monotonic()`` reads the ``time`` of the module that builds the run
    context's clock late-bound — so a seam on THAT module's ``time`` reaches
    it, and no twin seam is wanted.

    The rule is narrow by name and by shape, and it holds only while the
    builder is verified statically. Each way of building the clock that is
    not a lambda (or a nested function) reading ``time.monotonic()`` through
    its own module's global is not followed, and the seam stays partial: the
    static twin of the behaviour test that an eager capture goes red.
    """
    nothing = PLANTED_CLOCK_NOTHING

    # The rule: the seam on the builder's `time` reaches the moved reader
    # through the context — and without the rule it is partial.
    assert _clock_violations(PLANTED_CLOCK_LATE) == []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "_context_clock", lambda world: ({}, {}))
        assert _clock_violations(PLANTED_CLOCK_LATE) == [nothing], "the rule is what reaches"
    # A nested function builds it as well as a lambda does.
    assert _clock_violations(PLANTED_CLOCK_BUILDER_NESTED) == []
    # …and a `time` the builder cannot vouch for is not the module's global.
    other = {"factory.planted_reader_2": "def now():\n    return 1.0\n"}
    for name, built in [
        ("the function captured", PLANTED_CLOCK_BUILDER_EAGER),
        ("a local that holds it", PLANTED_CLOCK_BUILDER_LOCAL),
        ("a callable from another module", PLANTED_CLOCK_BUILDER_IMPORTED),
        ("a construction without the field", PLANTED_CLOCK_BUILDER_NO_FIELD),
        ("a body that does more than read the clock", PLANTED_CLOCK_BUILDER_MORE),
        ("a `time` that is a parameter there", PLANTED_CLOCK_BUILDER_PARAMETER),
    ]:
        assert _clock_violations(built, extra=other) == [nothing], name
    # …nor is a second context class built the eager way.
    eager = {"factory.planted_reader_2": PLANTED_CLOCK_BUILD_EAGER}
    assert _clock_violations(PLANTED_CLOCK_LATE, extra=eager,
                             head=PLANTED_CLOCK_HEAD + "\n\nclass _Other:\n"
                             '    monotonic: "Callable[[], float]"\n') != [], (
        "one eager context unfits them all")
    # The class's home: a construction anywhere binds the clock through the
    # home module's `time` — its own global when the module is the home, else
    # its import of the home (the bench's shape) — or the class is followed
    # nowhere. The constructing module here sorts BEFORE the home: the order
    # modules are scanned in must not matter.
    assert _clock_violations("def build_there():\n    return 1\n",
                             extra={"factory.planted_a_early": PLANTED_CLOCK_BY_IMPORT}) == [], (
        "a clock bound through an import of the home")
    for name, extra in [
        ("a construction in a module sorting before the home, the function captured",
         {"factory.planted_a_early": PLANTED_CLOCK_EAGER_ELSEWHERE}),
        ("a clock bound through an import of a module that is not the home",
         {"factory.planted_a_early": PLANTED_CLOCK_BY_IMPORT_OF_ANOTHER,
          "factory.planted_reader_2": "import time\n\n\ndef later():\n"
                                      "    return time.monotonic()\n"}),
        ("a clock bound through a module's own `time` when that module is not the home",
         {"factory.planted_a_early": PLANTED_CLOCK_BY_OWN_TIME_ELSEWHERE}),
    ]:
        assert _clock_violations("def build_there():\n    return 1\n",
                                 extra=extra) == [nothing], name
    # A reader that at the base read the builder's `time` and now lives in
    # a reader module, handed the clock — and NEVER CALLED. Nothing credits
    # what nobody calls (a carrier needs at least one call), so the seam on
    # the builder's `time` does not reach it.
    assert _planted_clock(PLANTED_CLOCK_SEAM, modules={
        "factory.planted_library": PLANTED_CLOCK_HEAD + PLANTED_CLOCK_LATE + PLANTED_CLOCK_PHASE,
        "factory.planted_reader_1": PLANTED_CLOCK_READER,
        "factory.planted_reader_2": "def lone(task, *, clock):\n    return clock()\n",
    }, base={"factory.planted_library": PLANTED_CLOCK_AT_BASE
             + "\n\n\ndef lone():\n    return time.monotonic()\n"}) == [
        "tests/_planted_f55.py:5: violation factory.planted_library.time: partial: no longer "
        "reaches nothing (gone, or split out of reach):lone — it read `time` through "
        "factory.planted_library at the base"], "a reader handed the clock that nothing calls"


    # …and a class that merely shares the name, without the field, is no
    # construction of it: defined in the calling module and built by bare name.
    assert _clock_violations(PLANTED_CLOCK_LATE, extra={
        "factory.planted_z_later": PLANTED_CLOCK_SAME_NAME_ONLY}) == [], (
        "a class that only shares the name")
    # …but the home's own class, built by its dotted name from that module, still is.
    assert _clock_violations(PLANTED_CLOCK_LATE, extra={
        "factory.planted_z_later": PLANTED_CLOCK_SAME_NAME_AND_EAGER}) == [nothing], (
        "the home's class by its dotted name, from a module with another of that name")
    # A seam on the `time` of a module that builds no context does not reach a
    # reader through the context: a reader is credited with the builders' `time`,
    # and nothing else's. WHICH modules are the builders is the tree's to say —
    # the planted one here, the orchestrator too once it carries a clock — so
    # what is held is what does not move.
    unbuilt = _unbuilt_seam_violations()
    assert len(unbuilt) == 1, unbuilt
    label, _, where = unbuilt[0].partition("no longer reaches ")
    assert label == ("tests/_planted_f55.py:5: violation factory.planted_reader_2.time: "
                     "partial: "), unbuilt
    where, sep, tail = where.partition(":collect — ")
    assert sep and tail == "it read `time` through factory.planted_reader_2 at the base", unbuilt
    builders = where.split(", ")
    assert "factory.planted_library" in builders, unbuilt
    assert "factory.planted_reader_2" not in builders, "the seam's own module reaches the reader"
    # The reader's shape: the first parameter named `ctx`, the attribute
    # `monotonic`, called with nothing — and no `time` of its own.
    for name, reader in [
        ("another attribute of the context", "def collect(ctx, st):\n    return ctx.other()\n"),
        ("`ctx` not the first parameter", "def collect(st, ctx):\n    return ctx.monotonic()\n"),
        ("the clock called with an argument", PLANTED_CLOCK_READER_WITH_ARGUMENT),
        ("the clock called on anything but the context",
         "def collect(ctx, st):\n    return st.monotonic()\n"),
    ]:
        assert _clock_violations(PLANTED_CLOCK_LATE, reader=reader) == [nothing], name
    # A reader of its own module's `time` is not credited through the context:
    # the seam it needs is on that module, and the builder's stays partial.
    assert _clock_violations(PLANTED_CLOCK_LATE, reader=(
        "import time\n\n\ndef collect(ctx, st):\n"
        "    return time.monotonic() + ctx.monotonic()\n")) == [
        "tests/_planted_f55.py:5: violation factory.planted_library.time: partial: no longer "
        "reaches factory.planted_reader_1:collect — it read `time` through "
        "factory.planted_library at the base"], "a reader of its own module's `time`"
    # The rule is for the clock's name alone: a reader that calls the clock
    # is credited for ``time``, never for a name it no longer reads.
    world = {"factory.planted_library": PLANTED_N_LIBRARY,
             "factory.planted_reader_1": PLANTED_CLOCK_READER}
    assert _planted_clock(PLANTED_N_SEAM, modules=world,
                          base={"factory.planted_library": PLANTED_N_AT_BASE}) == [
        "tests/_planted_f55.py:5: violation factory.planted_library.N: partial: no longer "
        "reaches nothing (gone, or split out of reach):collect — it read `N` through "
        "factory.planted_library at the base"], "the rule credits the clock's name alone"


#: The clock's next hop: the fan-out takes no context — the library hands it the clock as a
#: parameter named `clock` — and hands it on to a pool that calls it. At the base both read
#: the library's `time` themselves.
PLANTED_HOP_AT_BASE = '''
import time


def fanout(task, diff, findings, *, parallel):
    return pool(findings, started=time.monotonic(), parallel=parallel)


def pool(specs, started, *, parallel):
    return time.monotonic() - started


def phase(ctx):
    return time.monotonic()
'''
PLANTED_HOP_HEAD = (
    "import time\n\nfrom factory.planted_reader_1 import fanout\n\n\n"
    "class _Ctx:\n"
    '    monotonic: "Callable[[], float]"\n'
    "\n\n"
    "def run_once():\n"
    "    ctx = _Ctx(monotonic=lambda: time.monotonic())\n"
    "    return round(ctx)\n"
)
PLANTED_HOP_ROUND = (
    "\n\n\ndef round(ctx):\n"
    "    return fanout(task, diff, findings, clock=ctx.monotonic, parallel=2)\n"
)
PLANTED_HOP_LIBRARY = PLANTED_HOP_HEAD + PLANTED_HOP_ROUND + PLANTED_CLOCK_PHASE
#: builds the context and calls nobody: only another module's call is in play
PLANTED_HOP_BUILT_UNCALLED = (
    "import time\n\n\nclass _Ctx:\n"
    '    monotonic: "Callable[[], float]"\n'
    "\n\n"
    "def run_once():\n"
    "    ctx = _Ctx(monotonic=lambda: time.monotonic())\n"
    "    return phase(ctx)\n"
) + PLANTED_CLOCK_PHASE
PLANTED_HOP_MOVED = (
    "def fanout(task, diff, findings, *, clock, parallel):\n"
    "    return pool(findings, parallel=parallel, clock=clock)\n"
    "\n\n\ndef pool(specs, *, clock, parallel):\n"
    "    return clock()\n"
)
PLANTED_HOP_LOST = (
    "tests/_planted_f55.py:5: violation factory.planted_library.time: partial: no "
    "longer reaches nothing (gone, or split out of reach):fanout — it read `time` "
    "through factory.planted_library at the base")
PLANTED_HOP_BY_EVAL = (
    "import factory.planted_library as lib\n"
    "from factory.planted_reader_1 import fanout\n"
    "\n\n"
    "def start():\n"
    "    return fanout(task, diff, findings,\n"
    "                  clock=lambda: lib.time.monotonic(), parallel=2)\n"
    "\n\n"
    "def _clock():\n"
    "    return lib.time.monotonic()\n"
    "\n\n"
    "def start_again():\n"
    "    return fanout(task, diff, findings, clock=_clock, parallel=2)\n"
)
#: a second pass-through between the fan-out and the pool; at the base all three read
PLANTED_HOP_CHAIN_AT_BASE = '''
import time


def fanout(task, diff, findings, *, parallel):
    return middle(findings, started=time.monotonic(), parallel=parallel)


def middle(specs, started, *, parallel):
    return pool(specs, started=time.monotonic() + started, parallel=parallel)


def pool(specs, started, *, parallel):
    return time.monotonic() - started


def phase(ctx):
    return time.monotonic()
'''
PLANTED_HOP_CHAIN = (
    "def fanout(task, diff, findings, *, clock, parallel):\n"
    "    return middle(findings, parallel=parallel, clock=clock)\n"
    "\n\n\ndef middle(specs, *, clock, parallel):\n"
    "    return pool(specs, clock=clock, parallel=parallel)\n"
    "\n\n\ndef pool(specs, *, clock, parallel):\n"
    "    return clock()\n"
)
#: two functions that hand the clock to each other; nothing calls it
PLANTED_HOP_CYCLE = (
    "def fanout(task, diff, findings, *, clock, parallel):\n"
    "    return back(findings, clock=clock)\n"
    "\n\n\ndef back(specs, *, clock):\n"
    "    return forth(specs, clock=clock)\n"
    "\n\n\ndef forth(specs, *, clock):\n"
    "    return back(specs, clock=clock)\n"
)
#: the same three at the base: each read the library's `time` itself
PLANTED_HOP_CYCLE_AT_BASE = '''
import time


def fanout(task, diff, findings, *, parallel):
    return back(findings, started=time.monotonic())


def back(specs, started):
    return forth(specs, started=started + time.monotonic())


def forth(specs, started):
    return time.monotonic() - started


def phase(ctx):
    return time.monotonic()
'''


def _hop_library(hands: str, *, before: str = "", imports: str = "", after: str = "") -> str:
    """The library: it builds the context late-bound and calls the fan-out,
    handing it ``hands`` (the call's clock argument, comma and all)."""
    head = PLANTED_HOP_HEAD.replace("from factory.planted_reader_1 import fanout\n",
                                    imports + "from factory.planted_reader_1 import fanout\n")
    return (head + before + "\n\n\ndef round(ctx):\n"
            f"    return fanout(task, diff, findings, {hands}, parallel=2)\n" + after
            + PLANTED_CLOCK_PHASE)


def _hop_violations(library: str = PLANTED_HOP_LIBRARY, moved: str = PLANTED_HOP_MOVED, *,
                    extra: dict | None = None, base: str = PLANTED_HOP_AT_BASE) -> list:
    """The probe file's violations for a planted clock hop: the library builds
    the context and calls the fan-out; the moved module holds the fan-out and
    what it hands the clock to. At the base they read the library's ``time``."""
    # Beside the library, a module whose class only shares the context's name
    # and is built without a clock (2026-12-15): the real rule ignores it — no
    # clock field, and the module is not the class's home — and the rule plants
    # that judge it empty the registry, so the seam is partial here as well.
    world = {"factory.planted_library": library, "factory.planted_reader_1": moved,
             "factory.planted_z_same_name": PLANTED_CLOCK_SAME_NAME_ONLY}
    world.update(extra or {})
    return _planted_clock(PLANTED_CLOCK_SEAM, modules=world, base={"factory.planted_library": base})


def test_the_seam_guard_follows_the_clock_a_function_is_handed():
    """AC-4a, the reach check (S2c-2): the fan-out takes no context. It is handed
    the clock as a parameter named ``clock`` and hands it on, so the rule follows
    the clock's next hop: a function that calls ``clock()`` reads the ``time`` of
    the module whose clock EVERY call of it in ``factory/`` hands it, and a
    pass-through that hands the clock to such a function is reached the same way.

    A clock is handed in three shapes and no others — the caller's
    ``ctx.monotonic``; a lambda or nested function whose whole body is
    ``time.monotonic()``, through a module that builds the context (its own
    global, or another module's import of it); the caller's own ``clock``
    parameter, the caller verified the same way. One call that hands anything
    else — or that the guard cannot follow at all — leaves the seam partial:
    the static twin of the behaviour test that an eager capture goes red.

    F-55 S2d, slice B: a fourth shape — the same lambda through the CALLING
    module's own ``time``, when the caller builds no context; the function is
    credited with that module too. A function's clock then comes from every
    module a call of it hands it, and a seam GROUP must cover each of them:
    a seam on one alone stays partial, naming the module that is missing.
    """
    lost = PLANTED_HOP_LOST

    # The rule: the seam on the builder's `time` reaches the fan-out and its pool
    # through the clock the library hands it — and without the rule it is partial.
    assert _hop_violations() == []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "_context_clock", lambda world: ({}, {}))
        assert _hop_violations() == [lost], "the rule is what reaches"

    # The three shapes a clock is handed in.
    for name, library in [
        ("the caller's `ctx.monotonic`", PLANTED_HOP_LIBRARY),
        ("a lambda over the module's own `time`",
         _hop_library("clock=lambda: time.monotonic()")),
        ("a function the module defines", _hop_library(
            "clock=_clock", before="def _clock():\n    return time.monotonic()\n")),
    ]:
        assert _hop_violations(library) == [], name
    # …through ANOTHER module's import of the builder's `time` (eval's shape),
    # as a lambda and as a nested function.
    assert _hop_violations(PLANTED_HOP_BUILT_UNCALLED,
                           extra={"factory.planted_reader_2": PLANTED_HOP_BY_EVAL}) == [], (
        "another module's import of the builder's `time`")
    # The pool may take the clock by position.
    assert _hop_violations(moved=(
        "def fanout(task, diff, findings, *, clock, parallel):\n"
        "    return pool(findings, clock, parallel=parallel)\n"
        "\n\n\ndef pool(specs, clock, *, parallel):\n    return clock()\n")) == [], (
        "the clock handed on by position")
    # …and a second pass-through between the fan-out and the pool is reached
    # through the pool, like the first.
    assert _hop_violations(moved=PLANTED_HOP_CHAIN, base=PLANTED_HOP_CHAIN_AT_BASE) == [], (
        "two pass-throughs")

    # …and the fixed point has more than one pass: here the pool comes before the
    # fan-out by name, so the pool is a carrier only after the fan-out is one, and
    # the fan-out a reader only after the pool is one.
    assert _hop_violations(
        PLANTED_HOP_HEAD.replace("import fanout", "import zfanout")
        + PLANTED_HOP_ROUND.replace("fanout(", "zfanout(") + PLANTED_CLOCK_PHASE,
        moved=PLANTED_HOP_MOVED.replace("fanout", "zfanout"),
        base=PLANTED_HOP_AT_BASE.replace("fanout", "zfanout")) == [], (
        "the pool before the fan-out by name")

    # Not followed — each leaves the seam partial.
    for name, library in [
        ("the function itself", _hop_library("clock=time.monotonic")),
        ("a lambda that does more than read the clock",
         _hop_library("clock=lambda: time.monotonic() + 1")),
        ("a lambda that reads another function of `time`",
         _hop_library("clock=lambda: time.time()")),
        ("a nested function that does more than read the clock", _hop_library(
            "clock=_clock", before="def _clock():\n    return time.monotonic() or 1\n")),
        ("a call whose `**kwargs` may carry the clock", _hop_library(
            "clock=ctx.monotonic", after=(
                "\n\ndef start():\n"
                '    handed = {"clock": lambda: time.monotonic()}\n'
                "    return fanout(task, diff, findings, parallel=2, **handed)\n"))),
        ("one compliant caller and one that is not", PLANTED_HOP_LIBRARY + (
            "\n\n\ndef start():\n"
            "    return fanout(task, diff, findings, clock=time.monotonic, parallel=2)\n")),
        ("no call of it anywhere in factory/", PLANTED_HOP_BUILT_UNCALLED),
        ("`ctx` not the caller's first parameter", PLANTED_HOP_HEAD + (
            "\n\n\ndef round(st, ctx):\n"
            "    return fanout(task, diff, findings, clock=ctx.monotonic, parallel=2)\n")
         + PLANTED_CLOCK_PHASE),
    ]:
        assert _hop_violations(library) == [lost], name
    # …the module that builds no context has a `time` of its own.
    assert _hop_violations(_hop_library(
        "clock=lambda: other.time.monotonic()",
        imports="import factory.planted_reader_2 as other\n"),
        extra={"factory.planted_reader_2": "import time\n\n\ndef later():\n"
               "    return time.monotonic()\n"}) == [lost], "a module that builds no context"
    # A call the guard cannot follow at all, beside a compliant one.
    assert _hop_violations(extra={"factory.planted_reader_2": (
        "import factory.planted_library as lib\n"
        "import factory.planted_reader_1 as moved\n"
        "\n\n"
        "def start():\n"
        '    return getattr(moved, "fanout")(task, diff, findings,\n'
        "                                  clock=lambda: lib.time.monotonic(), parallel=2)\n"
    )}) == [lost], "a name taken through getattr"
    # …a bare name no import binds, and a dotted call on something the guard
    # cannot place, beside a compliant caller.
    for name, other in [
        ("a bare name no import binds", (
            "import time\n\n\ndef start():\n"
            "    return fanout(task, diff, findings,\n"
            "                  clock=lambda: time.monotonic(), parallel=2)\n")),
        ("a dotted call on what the guard cannot place", (
            "def start(holder):\n"
            "    return holder.fanout(task, diff, findings, clock=lambda: 1.0, parallel=2)\n")),
    ]:
        assert _hop_violations(extra={"factory.planted_reader_2": other}) == [lost], name
    # …a lambda over a module's own `time` when that module builds no context. F-55
    # S2d, slice B: such a caller is FOLLOWED now, credited with its own module — the
    # fan-out's clock is handed from two modules, and the seam on the library alone
    # stays partial, naming the module it lacks (it is still a refusal).
    own_clock = {"factory.planted_reader_2": (
        "import time\n\nfrom factory.planted_reader_1 import fanout\n\n\ndef start():\n"
        "    return fanout(task, diff, findings, clock=lambda: time.monotonic(), parallel=2)\n"
    )}
    assert _hop_violations(extra=own_clock) == [PLANTED_CLOCK_OWN_TIME_MISSING], (
        "a lambda over the `time` of a module that builds no context")
    # …and a seam on BOTH modules covers every module that hands the clock.
    assert _planted_clock(PLANTED_CLOCK_SEAM_ON_BOTH, modules={
        "factory.planted_library": PLANTED_HOP_LIBRARY,
        "factory.planted_reader_1": PLANTED_HOP_MOVED,
        "factory.planted_z_same_name": PLANTED_CLOCK_SAME_NAME_ONLY,
        **own_clock,
    }, base={"factory.planted_library": PLANTED_HOP_AT_BASE}) == [], (
        "seams on both modules that hand the clock")
    # A parameter that hides the name makes a call of something else: beside a
    # compliant caller, it is no call of the fan-out's.
    assert _hop_violations(extra={"factory.planted_reader_2": (
        "def start(fanout):\n    return fanout(task, diff, findings, parallel=2)\n")}) == [], (
        "a parameter that hides the name")
    # A `clock` parameter that is read but never called is no reader.
    assert _hop_violations(moved=(
        "def fanout(task, diff, findings, *, clock, parallel):\n    return clock\n")) == [
        lost], "read but not called"
    assert _hop_violations(moved=PLANTED_HOP_CYCLE,
                           base=PLANTED_HOP_CYCLE_AT_BASE) == [
        lost.replace(":fanout —", ":back —")], (
        "two functions that hand the clock to each other")
    # A name two modules share is not guessed at — though either module's would
    # be credited on its own: the other module defines the name, and a third
    # module calls it there with a verified clock, as the library calls this one.
    assert _hop_violations(extra={
        "factory.planted_reader_2": (
            "def fanout(task, diff, findings, *, clock, parallel):\n    return clock()\n"),
        "factory.planted_reader_3": (
            "import factory.planted_library as lib\n"
            "import factory.planted_reader_2 as other\n\n\n"
            "def start():\n"
            "    return other.fanout(task, diff, findings,\n"
            "                  clock=lambda: lib.time.monotonic(), parallel=2)\n"),
    }) == [lost], "a name two modules share"
    # A pool that reads its own module's `time` is not credited through the clock:
    # the seam it needs is on that module, and the fan-out stays unreached.
    assert _hop_violations(moved=(
        "import time\n\n\ndef fanout(task, diff, findings, *, clock, parallel):\n"
        "    return pool(findings, parallel=parallel, clock=clock)\n"
        "\n\n\ndef pool(specs, *, clock, parallel):\n"
        "    return clock() + time.monotonic()\n")) == [
        lost.replace("nothing (gone, or split out of reach):fanout",
                     "factory.planted_reader_1:fanout")], "a pool that reads its own `time`"
    # What an unverified caller hands the clock to is not credited either: only
    # the pool read the clock at the base, and the fan-out's one caller is bad.
    assert _hop_violations(_hop_library("clock=time.monotonic"), base='''
import time


def fanout(task, diff, findings, *, parallel):
    return pool(findings)


def pool(specs):
    return time.monotonic()


def phase(ctx):
    return time.monotonic()
''') == [PLANTED_HOP_LOST.replace(":fanout —", ":pool —")], "through an unverified caller"
    # Each world is its own: after a world the rule reaches, an eager builder
    # is not reached — the clock world is not kept from the last one.
    assert _hop_violations() == []
    eager = PLANTED_HOP_HEAD.replace(
        "ctx = _Ctx(monotonic=lambda: time.monotonic())", "ctx = _Ctx(monotonic=time.monotonic)")
    assert _hop_violations(eager + PLANTED_HOP_ROUND + PLANTED_CLOCK_PHASE) == [lost], (
        "the clock world is each world's own")


def test_a_planted_clock_world_holds_no_real_module():
    """The clock rules' planted worlds hold no real module (2026-12-15).

    ``_context_clock`` builds its registry over every module the world scans.
    Judged together with the real tree, a planted case showed what the real
    tree held: three rule plants died at the hop test through the real
    orchestrator's ``_Ctx``, built without a clock — and stopped dying there
    when the real class gained one. The three clock helpers now empty the
    support module's cache of the real factory modules for the call
    (:func:`_planted_clock`). This holds each of them to it, against the real
    list read outside that patch: the list must not be empty, or nothing here
    would be checked. The three tests are then run once more under the same
    eye, their own verdicts left to their own rows, so a world that goes
    round the helpers is seen here as well.
    """
    real = frozenset(f55._World().factory_modules())
    assert real, "the real tree has factory modules: without them nothing below is checked"
    scanned_by: list = []
    rules = f55._context_clock

    def noting(world):
        scanned_by.append(frozenset(f55._scan_order(
            set(world.factory_modules()) | set(world._planted_modules))))
        return rules(world)

    def holds_no_real_module(judged: str, run, *, verdict_is_its_own: bool = False) -> None:
        """Run ``run`` with every registry the clock rules build noted, and
        fail — naming ``judged`` — as soon as one of its worlds holds a real
        module. A test's own verdict is left to its own rows
        (``verdict_is_its_own``): under a rule plant it fails for the plant's
        reason, and here only the worlds it judged are looked at."""
        scanned_by.clear()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(f55, "_context_clock", noting)
            try:
                run()
            except AssertionError:
                if not verdict_is_its_own:
                    raise
        assert scanned_by, f"{judged} never asked the clock rules for a registry"
        for scanned in scanned_by:
            assert scanned.isdisjoint(real), (
                f"a planted clock world holds real modules: {judged} is judged "
                f"with the real tree, among them {sorted(scanned & real)[:3]}")

    for helper, run in [
        ("_clock_violations", lambda: _clock_violations(PLANTED_CLOCK_LATE)),
        ("_hop_violations", _hop_violations),
        ("_unbuilt_seam_violations", _unbuilt_seam_violations),
    ]:
        holds_no_real_module(helper, run)
    # …and every world the three tests judge: a call that goes round the helpers is seen here.
    for name, test in [
        ("test_the_seam_guard_follows_the_run_context_clock",
         test_the_seam_guard_follows_the_run_context_clock),
        ("test_the_seam_guard_follows_the_clock_a_function_is_handed",
         test_the_seam_guard_follows_the_clock_a_function_is_handed),
        ("test_the_clock_rules_do_not_depend_on_the_order_modules_are_scanned_in",
         test_the_clock_rules_do_not_depend_on_the_order_modules_are_scanned_in),
    ]:
        holds_no_real_module(name, test, verdict_is_its_own=True)


def test_the_clock_rules_report_rather_than_raise_for_a_function_nobody_calls():
    """A rule that raises instead of reporting is a false kill (2026-12-16).

    The carriers loop skips a candidate nothing calls
    (``not sites.get(name)``) and only then looks the name up in ``sites``.
    Under a plant that drops that skip, the lookup raised ``KeyError`` on
    the first such name the REAL tree holds — ``factory.ci.settle``, which
    takes a ``clock`` parameter — and the crash read as a failure of every
    test that asked for a report: how two clock tests once "killed" that
    plant. The lookups report now: a name absent from ``sites`` is a
    candidate no call names, the same fact the skip reads.

    The plant's shape is built here from the support module's own source,
    as a module of its own, and asked for the real tree's seam report: what
    the real module reports is required, not an exception — under that shape
    a name absent from ``sites`` makes no carrier either way. The un-edited
    source, built the same way, must report what the real module reports —
    the control that says the copy is live — and the edit must have found
    its one anchor, or nothing was planted.
    """
    import types

    guard = "                if name in carriers or not sites.get(name):\n"
    source = Path(f55.__file__).read_text(encoding="utf-8")
    assert source.count(guard) == 1, (
        f"the carriers loop's skip is not where this test plants it: {source.count(guard)} anchors")

    def built_from(text: str, name: str):
        """The support module's source, built as a module of its own. Registered
        in ``sys.modules`` while it is built: its dataclasses resolve through
        it. It is lent nothing the module computes (F-55 S2c-4): a lent world
        is an instance of the module's own ``_World``, and a plant in any of
        its methods would never run in the copy — so the copy builds its own,
        with its own rules, and the control below says what the copy reports.
        Unregistered when the test ends."""
        module = types.ModuleType(name)
        module.__file__ = f55.__file__
        sys.modules[name] = module
        try:
            exec(compile(text, f55.__file__, "exec"), module.__dict__)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        for cache in ("_FACTORY_FILES",):   # the layout a test plants — the only thing lent (S2c-4)
            setattr(module, cache, getattr(f55, cache))
        return module

    copies: list = []
    try:
        as_it_stands = built_from(source, "f55_as_it_stands")
        copies.append(as_it_stands)
        assert as_it_stands.seam_violations() == f55.seam_violations(), (
            "a copy of the support module does not report what the module reports")
        planted = built_from(source.replace(guard, "                if name in carriers:\n"),
                            "f55_a_function_nobody_calls_credited")
        copies.append(planted)
        assert planted.seam_violations() == f55.seam_violations(), (
            "the clock rules raised, or reported something else, for a function nobody calls")
    finally:
        for module in copies:
            sys.modules.pop(module.__name__, None)


def test_the_clock_rules_do_not_depend_on_the_order_modules_are_scanned_in():
    """AC-4a, the reach check (S2c-2): the clock rules give one verdict
    whatever order modules are scanned in. Every context class is registered
    over every module before any construction is judged.

    Found the day after the rules were committed (2026-12-13): the builder
    loop registered each class as the scan reached it, so a construction in a
    module that sorts before its class's home was never judged — and the
    planted worlds had never met that, their class's module sorting first.
    Here each world has a module that sorts BEFORE the home, and the rules
    run with the scan reversed and with two fixed shuffles.
    """
    early = "factory.planted_a_early"

    def every_other(first: int):
        def order(modules):
            names = sorted(modules)
            return names[first::2] + names[1 - first::2]
        return order

    worlds = [
        ("the context's clock", lambda: _clock_violations(PLANTED_CLOCK_LATE)),
        ("an eager capture", lambda: _clock_violations(PLANTED_CLOCK_BUILDER_EAGER)),
        ("a clock bound through another module's own `time`", lambda: _clock_violations(
            "def build_there():\n    return 1\n",
            extra={"factory.planted_reader_2": PLANTED_CLOCK_BY_OWN_TIME_ELSEWHERE})),
        ("a second context built eagerly, after the home", lambda: _clock_violations(
            PLANTED_CLOCK_LATE, extra={"factory.planted_reader_2": PLANTED_CLOCK_BUILD_EAGER},
            head=PLANTED_CLOCK_HEAD + "\n\nclass _Other:\n"
            '    monotonic: "Callable[[], float]"\n')),
        ("an eager construction in a module sorting before the home", lambda: _clock_violations(
            PLANTED_CLOCK_LATE, extra={early: PLANTED_CLOCK_EAGER_ELSEWHERE})),
        ("a clock bound through an import of the home", lambda: _clock_violations(
            "def build_there():\n    return 1\n", extra={early: PLANTED_CLOCK_BY_IMPORT})),
        ("a class that only shares the name", lambda: _clock_violations(
            PLANTED_CLOCK_LATE,
            extra={"factory.planted_z_later": PLANTED_CLOCK_SAME_NAME_ONLY})),
        ("a seam on a module that builds no context", _unbuilt_seam_violations),
        ("the clock's next hop", _hop_violations),
        ("a name two modules share", lambda: _hop_violations(extra={
            "factory.planted_reader_2": (
                "def fanout(task, diff, findings, *, clock, parallel):\n    return clock()\n"),
            "factory.planted_reader_3": (
                "import factory.planted_library as lib\n"
                "import factory.planted_reader_2 as other\n\n\n"
                "def start():\n"
                "    return other.fanout(task, diff, findings,\n"
                "                  clock=lambda: lib.time.monotonic(), parallel=2)\n")})),
    ]
    for name, run in worlds:
        verdict = run()
        for label, order in (("reversed", lambda modules: sorted(modules, reverse=True)),
                             ("every other module first", every_other(0)),
                             ("the others first", every_other(1))):
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(f55, "_scan_order", order)
                assert run() == verdict, f"{name}, the scan {label}"


def test_the_review_code_reads_the_context_s_clock_at_call_time(tmp_path, monkeypatch):
    """S2c-2: the review code reads no module's ``time``. It reads the run
    context's clock, and the context's clock is the orchestrator's ``time``,
    looked up each time it is called. So a seam put on ``orchestrator.time``
    after the context exists is seen by the moved code, as it was seen when
    that code read ``time`` itself (the wall pin above).

    The context is the one ``run_once`` built for a real round. The
    orchestrator's clock is replaced only once that round is done, and the
    moved fan-out, handed the context's clock, books the replacement's wall.
    With the clock captured when the context is built, it books the real
    clock's, and this goes red.
    """
    from _support import f23

    import factory.orchestrator as orchestrator

    built: list = []

    class _Kept(orchestrator._Ctx):
        """The run context as ``run_once`` builds it — kept."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(orchestrator, "_Ctx", _Kept)
    result = f23.Env(tmp_path / "round").run(f23.Scripted(impls=f23.Scripted.MOVING))
    assert len(built) == 1, (len(built), result)
    [ctx] = built

    class Clock:
        now = 100.0

        @staticmethod
        def monotonic():
            return Clock.now

    sessions: list = []

    def runner(seat, prompt, run_dir, profile, **kwargs):
        Clock.now += 7.5                      # the session's own wall
        sessions.append(seat)
        return _fanout_session(_FANOUT_DROP_VOTE)

    handed: list = []
    monkeypatch.setattr(orchestrator, "time", Clock)     # after the context exists
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", Clock)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.time", Clock)

    _fanout_call(runner, run_dir=tmp_path / "fanout", add_elapsed=handed.append,
                 clock=ctx.monotonic)
    assert len(sessions) >= 2, sessions       # a major finding gets two verifier sessions
    assert len(handed) == 1, handed
    assert abs(handed[0] - 7.5 * len(sessions)) < 1e-6, handed


def test_the_bench_s_run_context_carries_the_late_bound_clock(tmp_path, monkeypatch):
    """S2c-2: the bench builds a run context of its own for each replay,
    and its clock is the orchestrator's ``time``, looked up each time it is
    called — as ``run_once``'s is. So a seam put on ``orchestrator.time``
    after the bench's context exists is seen by the review code the bench
    hands that clock to; with the clock's function taken when the context
    is built, it is not, and this goes red.

    The context is the one the BENCH built, for one bench item replayed on
    f104's scripted seats: nothing here talks to a model or a network, and
    nothing is paid. The commands the item runs go through a plain runner
    (``bench.sandboxed_runner``, replaced as test_f104 replaces it), not
    the sandbox. The bench tests' peak-window seam is stood as well
    (``_no_peak_window`` there): inside the owner's default window the
    bench refuses every replay, whatever the clock carries.
    """
    import dataclasses

    from _support import f104

    import factory.bench as bench
    import factory.orchestrator as orchestrator
    from factory.gates import run_command

    built: list = []

    class _Kept(orchestrator._Ctx):
        """The run context as the bench builds it — kept."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            built.append(self)

    def plain_runner(run_dir, settings_path, **kwargs):
        def _run(name, command, repo, timeout_sec):
            return run_command(name, command, repo, timeout_sec)

        return _run

    # The bench tests' own seam (tests/test_f104.py, ``_no_peak_window``): with
    # the owner's default peak window — weekday mornings, Stockholm — a replay
    # is refused whenever the suite runs inside it, and this proof would go
    # red with the clock, not with the plant.
    monkeypatch.setattr(
        bench, "load_config",
        lambda path, _real=bench.load_config: dataclasses.replace(
            _real(path), peak_window=None))
    monkeypatch.setattr(bench, "sandboxed_runner", plain_runner)
    monkeypatch.setattr(orchestrator, "_Ctx", _Kept)
    env = f104.Env104(tmp_path)
    bench.bench_add(env.factory_root, "fixture", f104.TASK_ID)
    bench.bench_run(env.factory_root, "fixture", session_runner=f104.Seats(mode="good"))
    assert len(built) == 1, len(built)      # one replay: the bench's one context
    [ctx] = built

    class Clock:
        now = 100.0

        @staticmethod
        def monotonic():
            return Clock.now

    sessions: list = []

    def runner(seat, prompt, run_dir, profile, **kwargs):
        Clock.now += 7.5                      # the session's own wall
        sessions.append(seat)
        return _fanout_session(_FANOUT_DROP_VOTE)

    handed: list = []
    monkeypatch.setattr(orchestrator, "time", Clock)     # after the context exists
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", Clock)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.time", Clock)

    _fanout_call(runner, run_dir=tmp_path / "fanout", add_elapsed=handed.append,
                 clock=ctx.monotonic)
    assert len(sessions) >= 2, sessions       # a major finding gets two verifier sessions
    assert len(handed) == 1, handed
    assert abs(handed[0] - 7.5 * len(sessions)) < 1e-6, handed


def test_a_clock_seam_set_while_the_pool_runs_is_seen_by_its_next_read(tmp_path, monkeypatch):
    """S2c-2: a caller that has no context — every test that calls the
    fan-out directly — hands it the orchestrator's clock as a lambda over its
    ``time`` binding, so the pool reads that binding at each of its reads and
    never a function taken once. A seam put on ``orchestrator.time`` WHILE the
    pool runs is seen by the pool's next read: the wall it books is the seam's.

    With the function taken at the call — a bare ``orchestrator.time
    .monotonic`` — the pool keeps the first clock and books none of the
    seam's wall; this goes red.
    """
    import factory.orchestrator as orchestrator

    class Clock:
        def __init__(self, now: float):
            self.now = now

        def monotonic(self) -> float:
            return self.now

    first, seam = Clock(100.0), Clock(100.0)
    monkeypatch.setattr(orchestrator, "time", first)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", first)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.time", first)

    sessions: list = []

    def runner(seat, prompt, run_dir, profile, **kwargs):
        monkeypatch.setattr(orchestrator, "time", seam)     # while the pool runs
        monkeypatch.setattr("factory.pipeline.acceptrecovery.time", seam)
        # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
        monkeypatch.setattr("factory.pipeline.gaterun.time", seam)

        seam.now += 7.5
        sessions.append(seat)
        return _fanout_session(_FANOUT_DROP_VOTE)

    handed: list = []
    _fanout_call(runner, run_dir=tmp_path / "fanout", add_elapsed=handed.append)
    assert len(sessions) >= 2, sessions
    assert len(handed) == 1, handed
    assert abs(handed[0] - 7.5 * len(sessions)) < 1e-6, handed


def test_f43_s_egress_tripwire_watches_the_split():
    """AC-4(b), fence coverage (F-55): F-43's egress tripwire
    (``tests/test_f43.py::test_ac_6``, part 6) watches the modules in ITS
    OWN list. Every module that holds the orchestrator's code —
    ``factory/orchestrator.py`` and each of the package ``factory/pipeline``
    — must be on it, or the session text that code handles is watched by
    nothing; and each name a module is allowed must be one a flow of its
    needs.

    Found on 2026-12-13: the list was written by hand and held no module of
    the package, from the first move on. It is filled by glob there now;
    this holds the two together. The list and the tripwire are read where
    they live, in a child interpreter: no test module imports another
    (F-51, AC-7).
    """
    import json
    import os
    import subprocess
    import sys

    program = (
        "import json, sys, test_f43\n"
        "modules = sorted(test_f43._EGRESS_MODULES)\n"
        "watched = [relative for relative in modules\n"
        "           if relative.startswith(sys.argv[1] + '/')]\n"
        "found = {relative: test_f43._offenders(relative) for relative in watched}\n"
        "unneeded = []\n"
        "for relative in watched:\n"
        "    config = test_f43._EGRESS_MODULES[relative]\n"
        "    for name in sorted(config['allow']):\n"
        "        test_f43._EGRESS_MODULES[relative] = dict(config,\n"
        "                                           allow=config['allow'] - {name})\n"
        "        if not test_f43._offenders(relative):\n"
        "            unneeded.append(f'{relative}: {name}')\n"
        "        test_f43._EGRESS_MODULES[relative] = config\n"
        "print(json.dumps({'modules': modules, 'found': found, 'unneeded': unneeded}))\n"
    )
    clean = {key: value for key, value in os.environ.items()
             if not key.startswith(("ANTHROPIC_", "GIT_AUTHOR_", "GIT_COMMITTER_"))
             and key not in ("API_TIMEOUT_MS", "PYTHONPATH")}
    clean["PYTHONPATH"] = str(f55.REPO)      # this checkout's package, whoever's is installed
    # The two literals are the census's to read: this reader names the whole split.
    orchestrator, package = "factory/orchestrator.py", "factory/pipeline"
    shown = subprocess.run([sys.executable, "-c", program, package], cwd=f55.REPO / "tests",
                           capture_output=True, text=True, env=clean, check=True)
    seen = json.loads(shown.stdout)
    assert orchestrator in seen["modules"], "F-43's egress list does not watch the orchestrator"
    unwatched = [module for module in f55.split_modules() if module not in seen["modules"]]
    assert not unwatched, (
        "modules holding the orchestrator's code that F-43's egress tripwire does not watch "
        f"(tests/test_f43.py, _EGRESS_MODULES): {unwatched}")
    unguarded = {module: offenders for module, offenders in seen["found"].items() if offenders}
    assert not unguarded, f"flows of session text the tripwire reports, unguarded: {unguarded}"
    assert not seen["unneeded"], f"allowed names no flow needs: {seen['unneeded']}"


def _parked_round(tmp_path, monkeypatch):
    """A real round whose review is too large to judge: it parks before any
    seat runs (F-124 AC-5) and the round ends ``needs_human``. The park's
    surfaces are returned as the round left them."""
    import json

    from _support.f72 import _task
    from _support.f75 import CI
    from _support.f76 import Env76
    from _support.f78 import GREEN, ONE_ATTEMPT, seams
    from _support.f124 import BIG8_FILES, ReviewSeats, round_files

    from factory.config import FactoryConfig

    def no_seat(round_no, shape):
        raise AssertionError(f"a seat ran on a diff above the bound (round {round_no}, {shape})")

    def lines_of(path):
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    scope = ["impl.py", "tests/test_feature.py", *BIG8_FILES]
    seats = ReviewSeats([round_files(7)], no_seat)
    task = _task(budget=ONE_ATTEMPT, scope={"paths": scope})
    env = Env76(tmp_path / "too-large", tasks=[task])
    seams(monkeypatch, env)
    result = env.run_once(seats, ci_state=CI(default=GREEN),
                          config=FactoryConfig(reviewers=1))
    assert result.outcome == "needs_human", result
    assert result.escalation == "contract_ambiguous", result
    assert seats.count("reviewer") == 0, "the review ran on a diff above the bound"
    attempt = env.task()["attempts"][-1]
    assert attempt["outcome"] == "escalated", attempt
    link = attempt["validator_report"]
    stored = json.loads(Path(link).read_text()) if link and Path(link).is_file() else None
    run_id = attempt["run_id"]
    trace = env.root / "trace" / "fixture" / f"{run_id}.jsonl"
    progress = env.root / "progress" / "fixture" / f"{result.task_id}.jsonl"
    return env, result, attempt, stored, lines_of(trace), lines_of(progress)


def test_a_review_parked_as_too_large_hands_the_kept_work_s_url_back(tmp_path, monkeypatch):
    """F-124 AC-5, the park's result (F-55, S2c): the review was refused as
    too large and the implementer's work was kept as an escalation draft.
    The result hands that draft's url back to the caller, who reports it.

    Found pinned by nothing on 2026-12-12: with the url dropped from the
    result no test failed. test_f124 asserts the work was kept; nothing
    asserted the run's own answer says where."""
    env, result, _attempt, _stored, _events, _entries = _parked_round(tmp_path, monkeypatch)
    assert len(env.prs) == 1 and env.prs[0].draft, "the work was not kept as a draft PR"
    assert result.pr == "https://github.com/fixture/fixture/pull/1", result.pr


def test_a_review_parked_as_too_large_puts_the_url_on_the_attempt(tmp_path, monkeypatch):
    """F-124 AC-5, the park's attempt record (F-55, S2c): the attempt the park
    lands carries the kept work's url — the human reads the attempt, and the
    draft is where the work is.

    Found pinned by nothing on 2026-12-12: with the url left off the attempt
    record no test failed."""
    _env, result, attempt, _stored, _events, _entries = _parked_round(tmp_path, monkeypatch)
    assert attempt["pr"] == result.pr == "https://github.com/fixture/fixture/pull/1", attempt


def test_a_review_parked_as_too_large_leaves_a_trace_event(tmp_path, monkeypatch):
    """F-124 AC-5, the park's trace (F-55, S2c): the refusal is one event of
    the run's trace, ``review_too_large``, carrying the measured size against
    the bound — the reason no seat ran, for whoever reads the run.

    Found pinned by nothing on 2026-12-12: with the event dropped no test
    failed."""
    _env, _result, attempt, _stored, events, _entries = _parked_round(tmp_path, monkeypatch)
    parked = [event for event in events if event.get("type") == "review_too_large"]
    assert [event["note"] for event in parked] == [attempt["note"]], events[-3:]


def test_a_review_parked_as_too_large_carries_the_sentinels_on_the_attempt(tmp_path, monkeypatch):
    """F-124 AC-5, the park's attempt record (F-55, S2c): L0 ran before the
    review was refused, and its sentinel results ride onto the attempt the park
    lands — the same results the stored report holds for L0.

    Found pinned by nothing on 2026-12-12: with the sentinels left off the
    attempt no test failed."""
    _env, _result, attempt, stored, _events, _entries = _parked_round(tmp_path, monkeypatch)
    assert stored is not None and stored["L0"]["sentinel_results"], (
        "the fixture's L0 ran no sentinel")
    assert attempt["sentinels"] == stored["L0"]["sentinel_results"], attempt["sentinels"]


def test_a_review_parked_as_too_large_stores_its_report_and_links_it(tmp_path, monkeypatch):
    """F-124 AC-5, the park's report (F-55, S2c): the round's validator report
    is stored under the factory root before the park lands, and the attempt
    links it — the L0 and L1 that passed are on record for the human.

    Found pinned by nothing on 2026-12-12: with the report not stored no test
    failed."""
    _env, _result, attempt, stored, _events, _entries = _parked_round(tmp_path, monkeypatch)
    assert stored is not None, attempt.get("validator_report")
    assert stored["L1"]["verdict"] == "pass" and stored["L2"] is None, stored
    assert stored["judged_tree"], stored


def test_a_review_parked_as_too_large_lands_the_note_as_its_finding(tmp_path, monkeypatch):
    """F-124 AC-5, the park's progress entry (F-55, S2c): the attempt the park
    lands enters the task's progress log as escalated, with the measured size
    against the bound as its one finding — ``factory status`` prints it.

    Found pinned by nothing on 2026-12-12: with the finding line dropped no
    test failed."""
    _env, _result, attempt, _stored, _events, entries = _parked_round(tmp_path, monkeypatch)
    landed = [entry for entry in entries if entry.get("outcome") == "escalated"]
    assert len(landed) == 1, entries
    assert landed[0]["findings"] == [f"1. {attempt['note']}"], landed[0]
    assert landed[0]["escalation"] == "contract_ambiguous", landed[0]


#: the repair helpers' inputs, built from their own classes
_PLANTED_FINDING = dict(id="U-1", text="the defect", file="impl.py", line=2, axis="spec")
_MALFORMED_VERDICT = (
    '{"verdict": "fail", "findings": [{"id": "U-1", "severity": "major", '
    '"file": "nowhere.py", "line": 99, "text": "t"}]}')
_VERDICT_WITHOUT_ONE = (
    '{"findings": [{"id": "U-1", "severity": "major", "file": "nowhere.py", '
    '"line": 99, "text": "t"}]}')
_MALFORMED_VOTE = ('{"votes": [{"id": "U-1", "keep": false, "reason": "not real",'
                   ' "tag": "important"}]}')
_DROPPED = [{"finding": {"id": "U-1"}, "reason": "r"}]
_NO_VOTES = "I could not produce a vote."


def test_a_repaired_verdict_that_drops_a_finding_is_not_used():
    """F-85 AC-2, the verdict's repair (F-55, S2c): a repair is told to re-emit
    the verdict and change no finding. A repaired verdict that no longer
    carries a finding the malformed text had is a shrink, and is not used.

    Found pinned by nothing on 2026-12-12: with a dropped finding accepted no
    test failed."""
    from factory import l2
    from factory.pipeline import reviewrun

    major = l2.L2Finding(severity="major", **_PLANTED_FINDING)
    same = l2.L2Report(verdict="fail", findings=[major], declared="fail")
    without = l2.L2Report(verdict="fail", findings=[], declared="fail")
    assert reviewrun._repair_verdict_usable(_MALFORMED_VERDICT, same) == (True, False)
    assert reviewrun._repair_verdict_usable(_MALFORMED_VERDICT, without) == (False, True)


def test_a_repaired_verdict_that_re_rates_a_finding_is_not_used():
    """F-85 AC-2, the verdict's repair (F-55, S2c): every ``(id, severity)``
    mark must survive — a blocking finding softened is a shrink as much as a
    blocker gone.

    Found pinned by nothing on 2026-12-12: with a re-rated finding accepted
    no test failed."""
    from factory import l2
    from factory.pipeline import reviewrun

    minor = l2.L2Finding(severity="minor", **_PLANTED_FINDING)
    re_rated = l2.L2Report(verdict="fail", findings=[minor], declared="fail")
    assert reviewrun._repair_verdict_usable(_MALFORMED_VERDICT, re_rated) == (False, True)


def test_a_malformed_verdict_that_stated_no_verdict_constrains_only_its_findings():
    """F-85 AC-2, the verdict's repair (F-55, S2c): a text that stated no
    verdict imposes none — the repair's verdict is the seat's first parseable
    one — while the finding marks it carried still must survive.

    Found pinned by nothing on 2026-12-12: with such a text made to constrain
    the verdict no test failed."""
    from factory import l2
    from factory.pipeline import reviewrun

    assert l2.extract_verdict_marks(_VERDICT_WITHOUT_ONE) == ({("U-1", "major")}, None)
    major = l2.L2Finding(severity="major", **_PLANTED_FINDING)
    keeps = l2.L2Report(verdict="pass", findings=[major], declared="pass")
    drops = l2.L2Report(verdict="pass", findings=[], declared="pass")
    assert reviewrun._repair_verdict_usable(_VERDICT_WITHOUT_ONE, keeps) == (True, False)
    assert reviewrun._repair_verdict_usable(_VERDICT_WITHOUT_ONE, drops) == (False, True)


def test_a_repaired_vote_that_turns_a_drop_into_a_keep_is_not_used():
    """F-85 AC-2, the vote's repair (F-55, S2c): every ``(id, keep)`` mark must
    be unchanged. A drop that became a keep un-drops a finding the verifier
    had evidence against, and is not used.

    Found pinned by nothing on 2026-12-12: with such a flip accepted no test
    failed."""
    from factory import l2
    from factory.pipeline import reviewrun

    assert l2.extract_vote_marks(_MALFORMED_VOTE) == {"U-1": False}
    finding = l2.L2Finding(severity="major", **_PLANTED_FINDING)
    stays = l2.VerifierOutcome(kept=[], dropped=_DROPPED, error=None)
    flips = l2.VerifierOutcome(kept=[finding], dropped=[], error=None)
    assert reviewrun._repair_vote_usable(_MALFORMED_VOTE, stays) is True
    assert reviewrun._repair_vote_usable(_MALFORMED_VOTE, flips) is False


def test_a_malformed_vote_that_carried_no_votes_constrains_nothing():
    """F-85 AC-2, the vote's repair (F-55, S2c): a vote that carried nothing
    comparable — prose — constrains nothing: the repaired vote is judged by the
    parser alone, whatever it keeps or drops.

    Found pinned by nothing on 2026-12-12: with such a text refused no test
    failed."""
    from factory import l2
    from factory.pipeline import reviewrun

    assert l2.extract_vote_marks(_NO_VOTES) == {}
    finding = l2.L2Finding(severity="major", **_PLANTED_FINDING)
    keeps = l2.VerifierOutcome(kept=[finding], dropped=[], error=None)
    drops = l2.VerifierOutcome(kept=[], dropped=_DROPPED, error=None)
    assert reviewrun._repair_vote_usable(_NO_VOTES, keeps) is True
    assert reviewrun._repair_vote_usable(_NO_VOTES, drops) is True


def _noting(real, seen: list):
    """A wrapper for a binding of the orchestrator: it notes, for every call,
    the modules of the three frames above it, and delegates to the real one.
    (S2c-3: what a seam on the orchestrator still reaches.) The seam itself
    is written at each call site with its literal name — the seam guard
    resolves no other."""
    def wrapper(*args, **kwargs):
        frame, above = sys._getframe(1), []
        for _ in range(3):
            above.append(frame.f_globals.get("__name__", "?") if frame else None)
            frame = frame.f_back if frame else None
        seen.append(tuple(above))
        return real(*args, **kwargs)

    return wrapper


def _from_the_moved_review(seen: list) -> bool:
    """Whether a noted call came through the moved review code: its frame is
    the wrapper's caller, or one below it — the transition's own wrapper in
    the orchestrator stands between the two."""
    return any("factory.pipeline.reviewrun" in above[:3] for above in seen)


def test_the_moved_review_code_calls_finish_through_the_orchestrator_s_binding(
        tmp_path, monkeypatch):
    """S2c-3: the review code that moved to the pipeline calls ``finish``
    through the run transitions it is handed, and a transition's field reads
    the orchestrator's binding at CALL time. So a seam on
    ``orchestrator.finish`` is obeyed by the moved code, as it was when the
    code lived beside it (ruling D2). The round is the too-large park: the
    moved ``_park_review_too_large`` finishes the attempt itself. With the
    field taking the function when the object is built, the moved code calls
    that one and the seam is never reached — this goes red."""
    import factory.orchestrator as orchestrator

    seen: list = []
    monkeypatch.setattr(orchestrator, "finish", _noting(orchestrator.finish, seen))
    _parked_round(tmp_path, monkeypatch)
    assert _from_the_moved_review(seen), (
        "no call of `finish` came through the moved review code", seen)


def test_the_moved_review_code_calls_result_through_the_orchestrator_s_binding(
        tmp_path, monkeypatch):
    """S2c-3, the second transition (``_result``): the same proof on the same
    round — the moved park builds the run's result through the handed
    transition, which reads ``orchestrator._result`` when it is called."""
    import factory.orchestrator as orchestrator

    seen: list = []
    monkeypatch.setattr(orchestrator, "_result", _noting(orchestrator._result, seen))
    _parked_round(tmp_path, monkeypatch)
    assert _from_the_moved_review(seen), (
        "no call of `_result` came through the moved review code", seen)


def test_the_moved_review_code_calls_keep_work_through_the_orchestrator_s_binding(
        tmp_path, monkeypatch):
    """S2c-3, the third transition (``_keep_work``): the same proof on the
    same round — the park keeps the change's work through the handed
    transition."""
    import factory.orchestrator as orchestrator

    seen: list = []
    monkeypatch.setattr(orchestrator, "_keep_work", _noting(orchestrator._keep_work, seen))
    _parked_round(tmp_path, monkeypatch)
    assert _from_the_moved_review(seen), (
        "no call of `_keep_work` came through the moved review code", seen)


def test_the_moved_review_code_calls_quota_exhausted_through_the_orchestrator_s_binding(
        tmp_path, monkeypatch):
    """S2c-3, the fourth transition (``_quota_exhausted``): a reviewer seat
    that dies on the provider's quota stops the round through the handed
    transition — called from the moved ``review_round``, which reads the
    records the seats left. Nothing is patched but the orchestrator's own
    binding: the quota record is a real one (the classifier's own reason),
    so the round ends ``quota_exhausted`` whether or not the seam is
    reached; the note of calls is what the eager field fails."""
    import dataclasses

    from _support import f23

    scripted = f23.Scripted(impls=f23.Scripted.MOVING)

    def quota_on_the_review(seat, prompt, run_dir, profile, **kwargs):
        record = scripted(seat, prompt, run_dir, profile, **kwargs)
        if seat == "reviewer":
            return dataclasses.replace(record, status="failed",
                                       reason="api_error_429: usage quota exceeded")
        return record

    import factory.orchestrator as orchestrator

    seen: list = []
    monkeypatch.setattr(orchestrator, "_quota_exhausted",
                        _noting(orchestrator._quota_exhausted, seen))
    result = f23.Env(tmp_path / "round").run(quota_on_the_review)
    assert result.outcome == "quota_exhausted", result
    assert _from_the_moved_review(seen), (
        "no call of `_quota_exhausted` came through the moved review code", seen)


def test_the_round_review_is_entered_through_the_orchestrator_s_name(
        tmp_path, monkeypatch):
    """S2c-3: ``_layer_l2`` enters the moved round review through the
    module-global ``_review_round`` — the shim that hands the moved code its
    transitions and its registry — so a seam on
    ``orchestrator._review_round`` still wraps it, in its own call shape
    (f128's spy takes ``(ctx, st)``). A call of the moved function from
    ``_layer_l2`` goes round the shim, and the seam is entered by nothing —
    this goes red."""
    import factory.orchestrator as orchestrator

    seen: list = []
    monkeypatch.setattr(orchestrator, "_review_round", _noting(orchestrator._review_round, seen))
    _stage, missed = f55.run_scenario("pass", tmp_path, monkeypatch)
    assert not missed, missed
    assert len(seen) == 1, seen       # one round, one round review


def test_the_final_review_is_entered_through_the_orchestrator_s_name(
        tmp_path, monkeypatch):
    """S2c-3: the same for ``_review_final`` — the fix-round scenario is the
    one that owes a final review (its second round's review is a delta), and
    the final review is entered once, through the orchestrator's name."""
    import factory.orchestrator as orchestrator

    seen: list = []
    monkeypatch.setattr(orchestrator, "_review_final", _noting(orchestrator._review_final, seen))
    _stage, missed = f55.run_scenario("fix_round", tmp_path, monkeypatch)
    assert not missed, missed
    assert len(seen) == 1, seen       # the one delta round owes one final review


def _renamed_reader_faults(table: dict) -> list:
    """Why ``table`` — a base reader's name and the name its move gave it —
    is not true of the tree: one line per fault, none when it is. An entry
    names itself; a name is not a function of exactly one factory module; the
    base function's whole body is not one return of a call to the new name
    (the entry shim a seam keeps its call shape through); or the two do not
    take the context in the same place."""
    import ast

    import factory.orchestrator as orchestrator

    where: dict = {}
    for path in sorted(Path(orchestrator.__file__).parent.rglob("*.py")):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.FunctionDef):
                where.setdefault(node.name, []).append(node)
    faults: list = []
    for base, new in sorted(table.items()):
        if base == new:
            faults.append(f"{base} is mapped to itself")
            continue
        before = len(faults)
        for name in (base, new):
            if len(where.get(name, [])) != 1:
                faults.append(f"{name} is a function of "
                              f"{len(where.get(name, []))} factory modules, not one")
        if len(faults) > before:
            continue
        body = [stmt for stmt in where[base][0].body
                if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))]
        if not (len(body) == 1 and isinstance(body[0], ast.Return)
                and isinstance(body[0].value, ast.Call)
                and isinstance(body[0].value.func, ast.Name)
                and body[0].value.func.id == new):
            faults.append(f"{base} does not hand everything on to {new}")
            continue
        firsts = [[arg.arg for arg in node.args.posonlyargs + node.args.args][:1]
                  for node in (where[base][0], where[new][0])]
        if not firsts[0] or firsts[0] != firsts[1]:
            faults.append(f"{base} and {new} do not take the context in the same place")
    return faults


def test_the_renamed_readers_table_names_real_shims():
    """S2c-3: the reach check follows a base reader by NAME, and a move that
    renames one is told so in ``RENAMED_READERS``. The table is held true
    here, so it cannot drift: every entry's base name is a function of
    exactly one factory module whose whole body is one return of a call to
    the new name — the shim the seam keeps its shape through — and the new
    name is a function of exactly one factory module that takes the context
    where the shim does. A table that maps a name to itself, points an entry
    at a function the shim does not call, or names a function that is not a
    shim (or is nowhere) is refused."""
    assert f55.RENAMED_READERS, "no renamed reader is followed"
    faults = _renamed_reader_faults(f55.RENAMED_READERS)
    assert faults == [], faults
    real = dict(f55.RENAMED_READERS)
    for name, table, fault in [
        ("an entry mapping a base name to itself",
         {"_review_round": "_review_round"}, "is mapped to itself"),
        ("an entry pointing at a function the shim does not call",
         {"_review_round": "review_final"}, "does not hand everything on to"),
        ("an extra entry naming a function that is not a shim",
         {**real, "_layer_l2": "review_round"}, "does not hand everything on to"),
        ("an entry naming a function that is nowhere",
         {"_review_round": "review_round_gone"}, "is a function of 0 factory modules"),
    ]:
        found = _renamed_reader_faults(table)
        assert found and any(fault in line for line in found), (name, found)


PLANTED_ENTRY_LIBRARY = (PLANTED_CLOCK_HEAD
                         + "\n\n\ndef run_once():\n"
                           "    ctx = _Ctx(monotonic=lambda: time.monotonic())\n"
                           "    return _review_round(ctx, None)\n"
                         + "\n\n\ndef _review_round(ctx, st):\n"
                           "    return review_round(ctx, st)\n")
PLANTED_ENTRY_READER = "def review_round(ctx, st):\n    return ctx.monotonic()\n"
PLANTED_ENTRY_AT_BASE = ("import time\n\n\ndef _review_round(ctx, st):\n"
                         "    return time.monotonic()\n")
PLANTED_ENTRY_NOTHING = (
    "tests/_planted_f55.py:5: violation factory.planted_library.time: partial: no "
    "longer reaches nothing (gone, or split out of reach):_review_round — it read "
    "`time` through factory.planted_library at the base")
PLANTED_ENTRY_ELSEWHERE = (
    "tests/_planted_f55.py:5: violation factory.planted_library.time: partial: no "
    "longer reaches factory.planted_reader_1:_review_round — it read `time` through "
    "factory.planted_library at the base")


def test_a_seam_is_followed_through_a_renamed_reader_to_the_context_clock(monkeypatch):
    """S2c-3: the reach check follows a renamed reader through the table to
    the context's clock — and only through the table. The planted world is
    the move in little: the library (the orchestrator's stand-in) builds the
    context late-bound and keeps the entry shim ``_review_round``, which at
    the base read ``time`` itself; the reader module holds the moved
    ``review_round``, which reads ``ctx.monotonic()``. The seam on the
    library's ``time`` reaches it. With the table emptied the seam is
    partial — the table is what follows it; with the moved reader reading a
    module's ``time`` it is partial again, naming where the read went."""
    def violations(reader: str) -> list:
        return _planted_clock(PLANTED_CLOCK_SEAM, modules={
            "factory.planted_library": PLANTED_ENTRY_LIBRARY,
            "factory.planted_reader_1": reader,
        }, base={"factory.planted_library": PLANTED_ENTRY_AT_BASE})

    assert violations(PLANTED_ENTRY_READER) == []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "RENAMED_READERS", {})
        assert violations(PLANTED_ENTRY_READER) == [PLANTED_ENTRY_NOTHING], (
            "the table is what follows the renamed reader")
    reading = violations("import time\n\n\ndef review_round(ctx, st):\n"
                         "    return time.monotonic()\n")
    assert reading == [PLANTED_ENTRY_ELSEWHERE], reading


def _window_stop(env) -> str:
    """The note of the attempt a window stop left, or '' when none did."""
    notes = [str(attempt.get("note", "")) for attempt in env.task()["attempts"]]
    return next((note for note in notes if note.startswith("peak window before the")), "")


def test_the_review_s_window_stops_read_the_run_s_wall_clock(tmp_path, monkeypatch):
    """S2c-3: the two review stops judge the peak window on the run's wall
    clock — ``ctx.now()``, the clock ``run_once`` was handed — read in the
    pipeline module where the stops now live. Four real rounds (the golden
    stage's own scenarios, with the run's clock injected): with the clock
    outside the window the round publishes and nothing stops; with the
    window open once the implementer's session is done, the ROUND review's
    stop aborts the attempt; with it open once the second round's review
    has answered (a fix round owes a final review), the FINAL review's stop
    does. A fix round whose clock stays outside the window publishes too —
    its final review must not stop. The run's clock is the only one any of
    the four sets: a stop reading any other clock fails one of the four
    whichever the hour the suite runs in (inside the real window on a round
    that must publish, outside it on one that must stop)."""
    from datetime import datetime

    from _support.f72 import OFF_PEAK, STOCKHOLM

    from factory.config import DEFAULT_PEAK_WINDOW, in_peak_window

    inside = datetime(2026, 10, 19, 9, 0, tzinfo=STOCKHOLM)      # a Monday morning
    assert in_peak_window(inside, DEFAULT_PEAK_WINDOW), "the default window moved"
    assert not in_peak_window(OFF_PEAK, DEFAULT_PEAK_WINDOW), "the default window moved"
    real_run = f55.Stage.run

    def scenario(name: str, opens_after: str, round_no: int = 1):
        """One golden scenario whose run's clock opens the window once the
        seat ``opens_after`` has answered in round ``round_no`` — or never."""
        clock = {"inside": False}
        answered = {"implementer": 0}

        def run_with_the_run_s_clock(stage, env, seats, **overrides):
            def runner(seat, prompt, run_dir, profile, **kwargs):
                record = seats(seat, prompt, run_dir, profile, **kwargs)
                answered["implementer"] += seat == "implementer"
                if (seat, answered["implementer"]) == (opens_after, round_no):
                    clock["inside"] = True
                return record

            overrides.setdefault("now", lambda: inside if clock["inside"] else OFF_PEAK)
            return real_run(stage, env, runner, **overrides)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(f55.Stage, "run", run_with_the_run_s_clock)
            # the scenario's own list of entries is not asserted here: a run the window
            # stops enters fewer of them by design (its goldens are compared elsewhere)
            stage, _missed = f55.run_scenario(name, tmp_path / f"{name}-{opens_after}", mp)
        return stage.results[-1][2], _window_stop(stage.envs[-1][1])      # (label, run, result)

    result, note = scenario("pass", "never")
    assert result.outcome == "pr_opened" and not note, (result, note)
    result, note = scenario("pass", "implementer")
    assert result.outcome == "peak_window", result
    assert note.startswith("peak window before the L2 review"), note
    result, note = scenario("fix_round", "reviewer", round_no=2)
    assert result.outcome == "peak_window", result
    assert note.startswith("peak window before the final review"), note
    result, note = scenario("fix_round", "never", round_no=2)
    assert result.outcome == "pr_opened" and not note, (result, note)

def test_the_review_stops_module_imports_neither_the_review_code_nor_the_orchestrator():
    """S2c-3: the import direction is a chain. ``factory/pipeline/reviewstops.py``
    imports nothing from ``factory.pipeline.reviewrun`` and nothing from the
    orchestrator, and ``factory/pipeline/reviewrun.py`` nothing from the
    orchestrator — at import time, deferred, or under TYPE_CHECKING: the
    review code may import the stops, never the other way round. (A cycle at
    import time is named by ``test_the_package_stays_below_the_orchestrator``
    too; a deferred import of the review code into the stops is seen here
    only.) The last line is the control: the chain is read on the modules
    that are in use."""
    assert f55.moved(), "no function has moved yet: nothing to judge"
    assert f55.imports_between("factory.pipeline.reviewstops",
                               "factory.pipeline.reviewrun") == []
    assert f55.imports_between("factory.pipeline.reviewstops",
                               "factory.orchestrator") == []
    assert f55.imports_between("factory.pipeline.reviewrun",
                               "factory.orchestrator") == []
    assert f55.imports_between("factory.pipeline.reviewrun",
                               "factory.pipeline.reviewstops"), (
        "the review code does not reach its stops: a module named here is not one in use")

def test_the_reader_registry_follows_a_renamed_reader_through_the_one_table(monkeypatch):
    """S2c-3: the source readers' registry finds a move by NAME, and this
    slice's rename hid two functions from it — their entry shims keep the base
    names in the orchestrator. The registry follows ``RENAMED_READERS``, the
    seam guard's own table (one source): a reader that pins ``_review_round``
    is held to reading reviewrun, where the code lives, and to recording a
    mutant there. An entry hidden from the registry is a problem of the
    registry's own, not only of whichever reader happens to show it; and with
    the table emptied the registry loses the entry with it — it reads that
    table and no other."""
    assert f55.RENAMED_READERS, "no renamed reader is followed"
    assert {base: f55.reader_moved().get(base) for base in f55.RENAMED_READERS} == {
        "_review_round": "factory/pipeline/reviewrun.py",
        "_review_final": "factory/pipeline/reviewrun.py"}, f55.reader_moved()
    assert not [problem for problem in f55.source_reader_violations()
                if "RENAMED_READERS" in problem]
    # the lookup is not cached: a planted table reaches it, and nothing is cleared by hand
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "RENAMED_READERS", {})
        assert "_review_round" not in f55.reader_moved()
    assert f55.reader_moved()["_review_round"] == "factory/pipeline/reviewrun.py"
    # … and so does a planted split — `PIPELINE_DIR`, which `split_modules()` reads:
    # with no pipeline directory the renamed names stand in the orchestrator
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "PIPELINE_DIR", "factory/nowhere")
        assert {base: f55.reader_moved().get(base) for base in f55.RENAMED_READERS} == {
            "_review_round": None, "_review_final": None}, f55.reader_moved()
    assert f55.reader_moved()["_review_round"] == "factory/pipeline/reviewrun.py"

PLANTED_HAND_SEAM = (
    "import factory.planted_library as library\n"
    "\n"
    "\n"
    "def test_planted(monkeypatch):\n"
    '    monkeypatch.setattr(library, "finish", _Fake())\n'
)
PLANTED_HAND_LIBRARY = (
    "class RunTransitions:\n"
    "    finish: object\n"
    "\n"
    "\n"
    "def finish():\n"
    "    return 1\n"
    "\n"
    "\n"
    "RUN_TRANSITIONS = RunTransitions(\n"
    "    finish=lambda *a, **k: finish(*a, **k))\n"
    "\n"
    "\n"
    "def _entry(ctx, st):\n"
    "    return review(ctx, st, transitions=RUN_TRANSITIONS)\n"
)
PLANTED_HAND_AT_BASE = ("def finish():\n    return 1\n\n\n"
                         "def review(ctx, st):\n    return finish()\n")
PLANTED_HAND_READER = "def review(ctx, st, *, transitions):\n    return transitions.finish()\n"
PLANTED_HAND_NOTHING = (
    "tests/_planted_f55.py:5: violation factory.planted_library.finish: partial: no "
    "longer reaches nothing (gone, or split out of reach):review — it read `finish` "
    "through factory.planted_library at the base"
)


def test_the_seam_guard_follows_the_transitions_a_review_is_handed():
    """S2c-3, ruling D2: the moved review code calls the orchestrator's
    transitions through the object it is handed, each field a wrapper that
    reads the orchestrator's binding at call time — so a seam on the
    orchestrator's ``finish`` still reaches a reader that now lives in another
    module and reads ``transitions.finish``. The reach check follows it there
    only while the tree says all three things (:func:`f55._transition_world`),
    and refuses otherwise — fail closed, as the clock seams are judged:

    * (i)   one ``RunTransitions(...)`` built by a module's own top-level
      assignment, every field a lambda whose whole body is one call of a name
      of that module — not the function itself, and no second object built
      inside a function;
    * (ii)  every read of ``transitions.<field>`` inside a function that has
      a ``transitions`` parameter;
    * (iii) every call that passes ``transitions=`` passing that one binding
      or the caller's own parameter.

    The planted world is the move in little: the library keeps ``finish`` and
    the object and an entry that hands the object on; the reader module holds
    the reader that read ``finish`` through the library at the base. The seam
    on the library's ``finish`` reaches it. Each condition broken, the seam
    reads partial again, naming the reader it no longer reaches.
    """
    def violations(library: str = PLANTED_HAND_LIBRARY,
                   reader: str = PLANTED_HAND_READER) -> list:
        return _planted_clock(PLANTED_HAND_SEAM, modules={
            "factory.planted_library": library,
            "factory.planted_reader_1": reader,
        }, base={"factory.planted_library": PLANTED_HAND_AT_BASE})

    assert violations() == []
    for name, library, reader in [
        ("(i) a field that is the function itself, not a wrapper",
         PLANTED_HAND_LIBRARY.replace("finish=lambda *a, **k: finish(*a, **k)",
                                     "finish=finish"), PLANTED_HAND_READER),
        ("(i) a second object built inside a function",
         PLANTED_HAND_LIBRARY + "\n\n\ndef _other():\n"
         "    return RunTransitions(finish=lambda *a, **k: finish(*a, **k))\n",
         PLANTED_HAND_READER),
        ("(ii) a read of transitions.finish in a function without the parameter",
         PLANTED_HAND_LIBRARY,
         PLANTED_HAND_READER + "\n\n\ndef _probe():\n    return transitions.finish()\n"),
        ("(iii) a hand-off passing something else",
         PLANTED_HAND_LIBRARY + "\n\n\ndef _elsewhere(ctx, st):\n"
         "    return review(ctx, st, transitions=None)\n", PLANTED_HAND_READER),
    ]:
        assert violations(library, reader) == [PLANTED_HAND_NOTHING], name


def test_a_cached_read_follows_what_a_test_plants(tmp_path):
    """S2c-3, the reviewer's audit of the caches (2026-12-16): ``moved()``,
    ``moved_bindings()`` and the shared world are read at call time from what
    a test can plant — the repo, the base and the split — and the cache
    behind each is keyed on exactly that. A cache with no key holds the first
    answer the process saw: a call made under a plant fills it for every
    later test in the worker, and whether it does depends on the order xdist
    happens to run them in (the un-planted baseline's sixth failure was one).

    Two plants. The split: with no pipeline directory nothing has moved out
    of the orchestrator; with the real one back, the move is the move again.
    The repo: a package of one module, read in place of this one, and gone
    again. A no-key cache fails one of each pair whether it was warm or cold
    going in — warm, it answers the first assertion with the real tree's;
    cold, it answers the second with the plant's."""
    import ast

    real, bindings = f55.moved(), f55.moved_bindings()
    assert real and bindings, "the tree has moved code"
    # F-55 S2c-4: the registry's lookup is warmed HERE, on the real tree, before anything is
    # planted. A cache of it with no key (row RR8) is then warm when the plant below stands,
    # and this test kills it whether it runs alone or after the whole file.
    followed = f55.reader_moved()
    assert followed, "the registry's lookup follows the move"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "PIPELINE_DIR", "factory/nowhere")
        assert f55.moved() == {} and f55.moved_bindings() == {}, (
            "nothing has moved out of the orchestrator")
        assert "_review_round" not in f55.reader_moved()
    assert f55.moved() == real, "and the move is the move again"
    assert f55.moved_bindings() == bindings

    repo = tmp_path / "repo"
    (repo / "factory").mkdir(parents=True)
    (repo / "factory" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "factory" / "orchestrator.py").write_text(
        "def planted_marker():\n    return 1\n", encoding="utf-8")
    identity = ["-c", "core.autocrlf=false", "-c", "user.name=t", "-c", "user.email=t@t"]

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(repo), *identity, *args],
                              check=True, capture_output=True, text=True)
        return done.stdout.strip()

    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "a package of one module")
    base = git("rev-parse", "HEAD")

    def functions() -> list:
        tree = f55._shared_world()._tree("factory.orchestrator")
        return [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "REPO", repo)
        mp.setattr(f55, "BASE_COMMIT", base)
        assert functions() == ["planted_marker"], "the world reads the planted repo"
    assert "planted_marker" not in functions(), "and this package again, not the one a test planted"
def test_the_base_caches_follow_what_a_test_plants(tmp_path, monkeypatch):
    """S2c-4 "cache keys" (2026-12-17): the base readers' caches are read at
    call time from what a test can plant — the repo and the base — and the
    cache behind each is keyed on exactly that: the shared world (whose own
    tables are filled from whatever stands at their first call), the
    package's read-through map, the base's module paths, a base module's
    tree, and that tree's read map. Before, each held the first answer the
    process saw: a read made in a clone that ``_in_the_clone`` points at
    stood for the worker's.

    The plant is a package of two commits, built here — no commit of this
    branch is pinned, since a squash or a rebase would break that on main.
    Its base signals stand in ``factory/orchestrator.py``, a path the real
    repo has too, so each pair is warm going in; the read-through map comes
    from a reader of ``factory.writer``.
    The real answers are read first, so every cache is warm going in; then
    the repo at its first commit, the same repo at its second, and the real
    answers again. A cache that keeps no key, or keeps a key it should drop,
    fails its own pair: the first, warm; the second, cold. The first commit
    ends on the orchestrator's tree and read map and the second begins on
    them, so a cache of ONE slot keyed by the path alone is caught too —
    a guard's own walk over every module would otherwise evict its answer."""
    import ast

    def functions(tree: ast.AST) -> list:
        return [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]

    def readers_of(module: str, name: str) -> set:
        return {function for function, reads in f55.base_module_read_map(module)[1].items()
                if name in reads}

    def definers(function: str) -> frozenset:
        return f55._shared_world().base_definers(function)

    real_run = subprocess.run

    def asked(*args, **kwargs) -> subprocess.CompletedProcess:
        """git is asked for a revision: never the empty one. A cache that dropped
        its base would ask for it."""
        command = args[0] if args else kwargs["args"]
        revision = command[-1] if command[:1] == ["git"] else "not a git call"
        assert revision not in ("", None) and not revision.startswith(":"), (
            f"git asked for the revision {revision!r}: a cache dropped the base it was keyed on")
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", asked)
    # the real world carries the real base — a commit, never an empty one — before anything asks git
    # for it; and it is the base that stands, not one a cache was first filled with
    real_world_base = f55._shared_world()._base      # read directly: a world without it fails here
    assert real_world_base not in ("", None), (
        "the real world's base is a real commit, never an empty one")
    assert real_world_base == f55.BASE_COMMIT, (
        "the real world carries the base that stands")

    real_paths = f55.base_module_paths()
    real_tree = functions(f55.base_module_tree("factory/orchestrator.py"))
    real_map = readers_of("factory/orchestrator.py", "TOKEN")
    real_through = f55._file_read_through()
    real_definers = definers("second_marker")
    real_readers = f55._shared_world().base_readers_of_name("TOKEN")
    real_world_through = f55._shared_world().read_through()
    assert real_paths and real_through, "the real repo has base modules and a read-through map"
    # … and both wrappers once more with no arguments: what a one-slot cache on a wrapper's raw
    # arguments holds when the plant stands
    assert f55.base_module_paths() == real_paths, (
        "the base's module paths, read last with no arguments")
    assert f55._file_read_through() == real_through, (
        "the read-through map, read last with no arguments")

    files = {"factory/__init__.py": "", "factory/added.py": "",
             "factory/orchestrator.py": "TOKEN = 1\n\n\ndef first_marker():\n    return 1\n",
             "factory/reader.py": "import factory.writer as writer\n\n\ndef reads():\n"
                                  "    return writer.TOKEN\n",
             "factory/writer.py": "TOKEN = 1\n"}
    repo = tmp_path / "repo"
    identity = ["-c", "core.autocrlf=false", "-c", "user.name=t", "-c", "user.email=t@t"]

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(repo), *identity, *args],
                              check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def write(change: dict) -> None:
        for rel, text in change.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    repo.mkdir()
    git("init", "-q")
    write({rel: text for rel, text in files.items() if rel != "factory/added.py"})
    git("add", "-A")
    git("commit", "-q", "-m", "the first commit")
    first = git("rev-parse", "HEAD")
    grown = files["factory/orchestrator.py"] + "\n\ndef second_marker():\n    return TOKEN\n"
    write({"factory/added.py": "", "factory/orchestrator.py": grown})
    git("add", "-A")
    git("commit", "-q", "-m", "the second commit")
    second = git("rev-parse", "HEAD")
    assert first != second

    at_first = {"factory.__init__": "factory/__init__.py",
                "factory.orchestrator": "factory/orchestrator.py",
                "factory.reader": "factory/reader.py", "factory.writer": "factory/writer.py"}
    through = {"factory.writer": frozenset({"TOKEN"})}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "REPO", repo)
        mp.setattr(f55, "BASE_COMMIT", first)
        # the world carries its base — the commit planted, never an empty one — before
        # anything asks git
        assert f55._shared_world()._base == first, (
            "the world built for the first commit carries that commit as its base")
        assert f55.base_module_paths() == at_first, "the base's module paths, at the first commit"
        assert functions(f55.base_module_tree("factory/orchestrator.py")) == ["first_marker"], (
            "a base module's tree, at the first commit")
        assert readers_of("factory/reader.py", "writer") == {"reads"}, (
            "a base module's read map: the function that reads the alias, at the first commit")
        assert readers_of("factory/orchestrator.py", "TOKEN") == set(), (
            "a base module's read map, at the first commit")
        assert f55._file_read_through() == through, "the read-through map, at the first commit"
        assert definers("second_marker") == frozenset(), "the world's definers, at the first commit"
        # … and the orchestrator's tree and read map close the block: what a one-slot cache holds
        assert functions(f55.base_module_tree("factory/orchestrator.py")) == ["first_marker"], (
            "a base module's tree, read last at the first commit")
        assert readers_of("factory/orchestrator.py", "TOKEN") == set(), (
            "a base module's read map, read last at the first commit")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "REPO", repo)
        mp.setattr(f55, "BASE_COMMIT", second)
        assert f55.base_module_paths() == {**at_first, "factory.added": "factory/added.py"}, (
            "the base's module paths, at the second commit")
        assert functions(f55.base_module_tree("factory/orchestrator.py")) == [
            "first_marker", "second_marker"], "a base module's tree, at the second commit"
        assert readers_of("factory/orchestrator.py", "TOKEN") == {"second_marker"}, (
            "a base module's read map, at the second commit")
        assert f55._file_read_through() == through, "the read-through map, at the second commit"
        assert definers("second_marker") == frozenset({"factory.orchestrator"}), (
            "the world's definers, at the second commit")
        assert f55._shared_world().base_readers_of_name("TOKEN") == {
            "second_marker": frozenset({"factory.orchestrator"})}, (
            "the world's readers of a name, at the second commit")
    assert f55.base_module_paths() == real_paths, "the base's module paths, back on the real repo"
    assert functions(f55.base_module_tree("factory/orchestrator.py")) == real_tree, (
        "a base module's tree, back on the real repo")
    assert readers_of("factory/orchestrator.py", "TOKEN") == real_map, (
        "a base module's read map, back on the real repo")
    assert f55._file_read_through() == real_through, "the read-through map, back on the real repo"
    assert definers("second_marker") == real_definers, "the world's definers, back on the real repo"
    assert f55._shared_world().base_readers_of_name("TOKEN") == real_readers, (
        "the world's readers of a name, back on the real repo")
    assert f55._shared_world().read_through() == real_world_through, (
        "the world's read-through map, back on the real repo")


def test_the_module_copy_lends_every_cache_by_name():
    """S2c-4 (2026-12-17; rewritten 2026-12-18), a mechanical rule. A copy of
    the support module is lent BY NAME what no rule, function or method of
    the module fills, and builds the rest for itself. A lent world is an
    instance of the module's own ``_World``: a plant in any of its methods
    never runs in a copy lent one. So every cache the module keeps — every
    function behind an ``lru_cache``, and every module-level table that
    starts empty — is in ``LENT`` or in ``NOT_LENT``, each with its reason,
    and nothing else is; and every lending loop of every copy lends exactly
    ``LENT``. A name that no longer exists would fail a copy outright."""
    import ast
    from pathlib import Path

    def is_empty(value: ast.AST) -> bool:
        """`{}`, `set()`, `[]`, a bare `dict()` / `set()` / `list()`, or `None`."""
        if isinstance(value, (ast.Dict, ast.Set, ast.List)):
            return not (getattr(value, "keys", None) or getattr(value, "elts", None))
        if isinstance(value, ast.Constant):
            return value.value is None
        return (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id in ("dict", "set", "list") and not value.args)

    module = ast.parse(Path(f55.__file__).read_text(encoding="utf-8"))
    cached = {node.name for node in module.body if isinstance(node, ast.FunctionDef)
              and any(isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                      and decorator.func.attr == "lru_cache" for decorator in node.decorator_list)}
    tables: set = set()
    for node in module.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        tables |= {target.id for target in targets
                   if isinstance(target, ast.Name) and target.id.startswith("_")
                   and is_empty(node.value)}
    LENT = {
        "_FACTORY_FILES": "a test's plant of the package layout; the module never computes it",
    }
    NOT_LENT = {
        "_PREFETCHED": "work done, keyed on repo and base: a copy's own only re-checks",
        "_world_of": "the world: an instance of this module's _World, its methods this module's",
        "_through_of": "the read-through map over a world, through its binders",
        "_base_module_paths_of": "the base's module paths, from _base_paths",
        "_base_module_tree_of": "a base module's tree, from base_source",
        "_base_module_read_map_of": "a base module's read map, from _read_map",
        "_renamed_homes": "the renamed readers' homes, from definitions_now",
        "_moved_of": "the moved functions: definitions_at_base against definitions_now",
        "_moved_bindings_of": "the moved bindings, from base_source and _own_bindings",
        "_context_clock": "a rule's result: the clock rules' registry, keyed on the world",
        "_transition_world": "a rule's result: the transitions rule's table, keyed on the world",
        "_FACTORY_FILES_OF": "filled by _World.factory_modules, a method of the module",
        "_TREES": "parsed by _file_tree, a function of the module",
        "_SURFACES": "filled by _World.surface, a method of the module",
        "_BINDERS": "filled by _World.binder, a method of the module",
        "_READ_MAPS": "filled by _read_map_of, a function of the module",
        "_INDEXES": "filled by _index_of_path, a function of the module",
    }
    assert cached and tables, (sorted(cached), sorted(tables))
    lent: set = set()
    loops: list = []
    for node in ast.walk(ast.parse(Path(__file__).read_text(encoding="utf-8"))):
        if (isinstance(node, ast.For) and isinstance(node.target, ast.Name)
                and node.target.id == "cache" and isinstance(node.iter, ast.Tuple)):
            names = {constant.value for constant in node.iter.elts}
            lent |= names
            loops.append(names)
    assert loops, "no copy's lending loop was found"
    unlisted = (cached | tables) - LENT.keys() - NOT_LENT.keys()
    stale = (LENT.keys() | NOT_LENT.keys()) - (cached | tables)
    assert not unlisted and not stale, (
        f"caches that no list names: {sorted(unlisted)}; names that are no cache: {sorted(stale)}")
    assert lent == LENT.keys(), (
        f"pure content a copy is not lent: {sorted(LENT.keys() - lent)}; "
        f"names a copy is lent that the module fills: {sorted(lent - LENT.keys())}")
    short = [sorted(names ^ LENT.keys()) for names in loops if names != LENT.keys()]
    assert not short, f"a copy's lending loop does not lend exactly the pure content: {short}"

def test_the_renamed_homes_follow_the_repo_a_test_plants(tmp_path):
    """S2c-4 "cache keys" (2026-12-17): the renamed readers' homes were
    cached on the table and the split alone. The split is a list of paths,
    and two repos can share it — a clone of this repo at another commit
    does — so the first repo's answer stood for the second's. The repo is
    read at call time and is part of the key.

    Two packages of one split, each a repo of one commit, built here — the
    seam ``_in_the_clone`` opens: the repo and the base both planted. The
    first defines ``review_round`` where the table says it stands, the
    second does not. The real answer is read first, so every cache is warm
    going in."""
    import subprocess

    real = f55.reader_moved()
    assert real, "the real repo has moved and renamed code"
    # the paths sit in the test's own body: the census credits whoever holds the literal
    common = {"factory/__init__.py": "", "factory/orchestrator.py": "",
              "factory/pipeline/__init__.py": ""}
    home = "factory/pipeline/reviewrun.py"

    def package(root: Path, reviewrun: str) -> str:
        files = {**common, home: reviewrun}
        for rel, text in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        identity = ["-c", "user.name=t", "-c", "user.email=t@t"]

        def git(*args: str) -> str:
            done = subprocess.run(["git", "-C", str(root), *identity, *args],
                                  check=True, capture_output=True, text=True)
            return done.stdout.strip()

        git("init", "-q")
        git("add", "-A")
        git("commit", "-q", "-m", "the package")
        return git("rev-parse", "HEAD")

    first, second = tmp_path / "first", tmp_path / "second"
    at_first = package(first, "def review_round():\n    return 1\n")
    at_second = package(second, "def other():\n    return 1\n")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "REPO", first)
        mp.setattr(f55, "BASE_COMMIT", at_first)
        split = f55.split_modules()
        assert f55.reader_moved() == {"_review_round": "factory/pipeline/reviewrun.py"}, (
            "the renamed readers' homes, in the first package")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "REPO", second)
        mp.setattr(f55, "BASE_COMMIT", at_second)
        assert f55.split_modules() == split, "the two packages share the split"
        assert f55.reader_moved() == {}, (
            "the renamed readers' homes, in the second package: "
            "a cache keyed without the repo still holds the first's")
    assert f55.reader_moved() == real, "the renamed readers' homes, back on the real repo"

def test_the_read_through_map_follows_the_repo_and_not_the_base(tmp_path):
    """S2c-4 "cache keys" (2026-12-17): the package's read-through map is a
    fact of the files on disk. Its cache is keyed on the repo alone — the
    base is no part of the key — and this test is the PIN for that choice.
    A reading of the binder and of the read-through pass (neither reads the
    base) would otherwise stand unpinned: the next edit to either could
    start reading the base, and nothing would go red.

    A package of two commits, built here, whose reader and writer differ
    between the commits; its HEAD is the first commit while the files on
    disk are the second's. The real map is read first, so the cache is warm
    going in: under the package's repo, the map is the package's. Then the
    map is built cold — nothing cached — under each commit as the base,
    and the two must be equal. The second commit is not an ancestor of the
    package's HEAD, so a map that quietly asked "is the base in this
    repo's history" would differ here and nowhere else. Last: a package
    layout a test plants whole (``_FACTORY_FILES``) is read as no map and
    leaves nothing in the cache."""
    import subprocess

    real = f55._file_read_through()
    assert real, "the real repo has a read-through map"
    common = {"factory/__init__.py": "", "factory/orchestrator.py": ""}
    reader, writer = "factory/reader.py", "factory/writer.py"

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                               *args], check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def write(reader_text: str, writer_text: str) -> None:
        files = {**common, reader: reader_text, writer: writer_text}
        for rel, text in files.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    reads = "import factory.writer as writer\n\n\ndef reads():\n    return writer.TOKEN\n"
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q")
    write(reads, "TOKEN = 1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "the first commit")
    first = git("rev-parse", "HEAD")
    write(reads + "\n\ndef reads_more():\n    return writer.OTHER\n", "TOKEN = 1\nOTHER = 2\n")
    git("add", "-A")
    git("commit", "-q", "-m", "the second commit")
    second = git("rev-parse", "HEAD")
    git("reset", "-q", "--soft", first)     # HEAD: the first commit; on disk: the second's files
    wanted = {"factory.writer": frozenset({"TOKEN", "OTHER"})}

    def cold() -> dict:
        f55._through_of.cache_clear()      # keyed on the repo alone
        return f55._file_read_through()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "REPO", repo)
        mp.setattr(f55, "BASE_COMMIT", first)
        assert f55._file_read_through() == wanted, "the read-through map, under the planted repo"
        at_first = cold()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "REPO", repo)
        mp.setattr(f55, "BASE_COMMIT", second)
        at_second = cold()
    assert at_first == at_second == wanted, (
        "the map built cold under each base: a fact of the files on disk, the same under both")
    assert f55._file_read_through() == real, "the read-through map, back on the real repo"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "_FACTORY_FILES", {})
        assert f55._file_read_through() == {}, "a planted package layout reads as no map"
    assert f55._file_read_through() == real, "… and nothing of that plant is cached"

def test_the_keyed_caches_read_the_arguments_they_are_keyed_on(tmp_path):
    """S2c-4 (2026-12-17, the reviewer's blocking finding): a cached reader
    is keyed on the repo and the base it is GIVEN — and must read those,
    never the module's globals. ``_base_module_tree_of(repo, base, path)``
    read its source through ``base_source(path)``, which read the globals:
    a call with another base would have cached the global base's tree under
    that base's key. The same hole sat behind every keyed cache, and behind
    the world itself — keyed on the repo and the base, and filling its own
    tables from whatever stood. Nothing broke only because every caller
    passed the globals.

    No name is planted here. First the real repo: each keyed cache is asked
    about the repo's own HEAD, a base that is not ``BASE_COMMIT``, and must
    answer with HEAD's; the wrappers keep answering with the base's. Then a
    package built here, with its base commit and its working files: a world
    built for the two must read the package — its modules, its tests, its
    read-through map, its base's trees — and the keyed caches asked about it
    must answer for it."""
    import ast
    import subprocess

    def functions(tree: ast.AST) -> list:
        return [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(f55.REPO), *args],
                              check=True, capture_output=True, text=True)
        return done.stdout

    def at(commit: str, path: str) -> list:
        return functions(ast.parse(git("show", f"{commit}:{path}")))

    head = git("rev-parse", "HEAD").strip()
    assert head != f55.BASE_COMMIT, "HEAD must not be the base for this test to say anything"
    engine = "factory/orchestrator.py"
    assert at(head, engine) != at(f55.BASE_COMMIT, engine), "the orchestrator differs between them"
    split = tuple(sorted(f55.split_modules()))
    assert functions(f55._base_module_tree_of(f55.REPO, head, engine)) == at(head, engine), (
        "a base module's tree, keyed on a base that is not the global one")
    theirs = f55._read_map(ast.parse(git("show", f"{head}:{engine}")))
    assert f55._base_module_read_map_of(f55.REPO, head, engine) == theirs, (
        "a base module's read map, keyed on a base that is not the global one")
    assert theirs != f55._read_map(ast.parse(git("show", f"{f55.BASE_COMMIT}:{engine}"))), (
        "… and that is not the base's")
    listed = git("ls-tree", "-r", "--name-only", head).split("\n")
    mine = {".".join(p[:-3].split("/")): p for p in listed
            if p.startswith("factory/") and p.endswith(".py")}
    assert f55._base_module_paths_of(f55.REPO, head) == mine, (
        "the base's module paths, keyed on a base that is not the global one")
    assert mine != f55.base_module_paths(), "HEAD's package differs from the base's"
    assert f55._moved_of(f55.REPO, head, split) == {}, (
        "at HEAD the orchestrator defines everything it defines: nothing has moved")
    assert f55._moved_bindings_of(f55.REPO, head, split) == {}, "… and no binding of its has"
    assert functions(f55.base_module_tree(engine)) == at(f55.BASE_COMMIT, engine), (
        "and the wrapper still answers with the base's tree")

    common = {"factory/__init__.py": "", "factory/pipeline/__init__.py": ""}
    home, reader, writer = "factory/pipeline/reviewrun.py", "factory/reader.py", "factory/writer.py"
    reads = "import factory.writer as writer\n\n\ndef reads():\n    return writer.TOKEN\n"
    born = ("TOKEN = 1\n\n\ndef second_marker():\n    return TOKEN\n"
            "\n\ndef local_marker():\n    return 2\n")
    moved = "def review_round():\n    return 1\n\n\ndef local_marker():\n    return 2\n"
    probe = "def test_probe():\n    return 1\n"

    def package(root: Path, reviewrun: str) -> str:
        files = {**common, home: reviewrun, reader: reads, writer: "TOKEN = 1\n",
                 engine: born, "tests/probe.py": probe}
        for rel, text in files.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        identity = ["-c", "user.name=t", "-c", "user.email=t@t"]

        def git2(*args: str) -> str:
            done = subprocess.run(["git", "-C", str(root), *identity, *args],
                                  check=True, capture_output=True, text=True)
            return done.stdout.strip()

        git2("init", "-q")
        git2("add", "-A")
        git2("commit", "-q", "-m", "the base of the package")
        commit = git2("rev-parse", "HEAD")
        # on disk, uncommitted: `local_marker` has left the orchestrator for reviewrun
        left = born.rsplit("\n\n\ndef local_marker", 1)[0] + "\n"
        (root / engine).write_text(left, encoding="utf-8")
        return commit

    first, second = tmp_path / "first", tmp_path / "second"
    at_first = package(first, moved)
    package(second, "def other():\n    return 1\n")
    their_split = (engine, "factory/pipeline/__init__.py", home)
    table = tuple(sorted(f55.RENAMED_READERS.items()))
    world = f55._world_of(first, at_first)
    assert sorted(world.factory_modules()) == [
        "factory", "factory.orchestrator", "factory.pipeline", "factory.pipeline.reviewrun",
        "factory.reader", "factory.writer"], "the package's modules, for the world built for it"
    assert world.test_sources() == {"tests/probe.py": probe}, "the package's tests, for that world"
    assert world._path_of("tests/probe.py") == first / "tests/probe.py", (
        "a test file's path, for that world")
    assert world.read_through() == {"factory.writer": frozenset({"TOKEN"})}, (
        "the package's read-through map, for that world")
    assert list(f55._reads_through("factory.reader", world.binder("factory.reader"))) == [
        ("factory.writer", "TOKEN")], "a binder that knows the package's modules"
    tree = world.base_tree("factory.orchestrator")
    assert functions(tree) == ["second_marker", "local_marker"], (
        "the base's tree of a module, for that world")
    assert world.base_readers("factory.orchestrator", "TOKEN") == frozenset({"second_marker"}), (
        "the base's readers of a name in a module, for that world")
    assert world.base_readers_of_name("TOKEN") == {
        "second_marker": frozenset({"factory.orchestrator"})}, (
        "the base's readers of a name, for that world")
    assert world.base_definers("review_round") == frozenset({"factory.pipeline.reviewrun"}), (
        "the base's definers of a function, for that world")
    assert f55._renamed_homes(second, table, their_split) == {}, (
        "the renamed readers' homes, keyed on a repo that is not the global one")
    assert f55._renamed_homes(first, table, their_split) == {
        "_review_round": home}, "… and for the other"
    assert f55._moved_of(first, at_first, their_split) == {"local_marker": home}, (
        "the moved functions, keyed on a repo and base that are not the global ones")
    assert f55._moved_bindings_of(first, at_first, their_split) == {"local_marker": home}, (
        "the moved bindings, keyed on a repo and base that are not the global ones")
    assert functions(f55.base_module_tree(engine)) == at(f55.BASE_COMMIT, engine), (
        "and the wrappers still answer with the globals'")


def test_a_copy_s_world_is_the_copy_s_own():
    """S2c-4 (2026-12-18): a copy of the support module built from other
    source builds its world, and keeps its rule tables, through its own
    code. The copy was lent the module's cached world until the whole
    battery read CG1 surviving: a world is an instance of the module's own
    class, so a plant in any of its methods never ran in the copy — and the
    clock table a rule kept on that world was read as another module's rules
    had filled it.

    The copy here has one method of its own ``_World`` planted: its worlds
    list no module. Asked for its world, the copy must hand back an instance
    of its own class, and the plant must show in it; its two rule caches
    must be its own — empty while the real module's hold an entry; and the
    real module's world must still list the package."""
    import types

    anchor = "    def factory_modules(self) -> dict[str, Path]:\n"
    source = Path(f55.__file__).read_text(encoding="utf-8")
    assert source.count(anchor) == 1, (
        f"_World.factory_modules is not where this test plants it: {source.count(anchor)} anchors")
    planted = anchor + "        return {}      # planted: no module in this copy's worlds\n"
    module = types.ModuleType("f55_a_copy_with_a_world_of_its_own")
    module.__file__ = f55.__file__
    sys.modules[module.__name__] = module
    try:
        exec(compile(source.replace(anchor, planted), f55.__file__, "exec"), module.__dict__)
        for cache in ("_FACTORY_FILES",):
            setattr(module, cache, getattr(f55, cache))
        world = module._world_of(f55.REPO, f55.BASE_COMMIT)
        assert isinstance(world, module._World), (
            "the copy's world is not built by the copy's own _World")
        assert not isinstance(world, f55._World), (
            "the copy was lent a world of the real module's class")
        assert world.factory_modules() == {}, (
            "a method planted in the copy's _World did not run in its world")
        real_world = f55._world_of(f55.REPO, f55.BASE_COMMIT)
        assert real_world.factory_modules(), "the real module's world lists no module"
        f55._context_clock(real_world)
        f55._transition_world(real_world)
        for rule in ("_context_clock", "_transition_world"):
            assert getattr(module, rule) is not getattr(f55, rule), (
                f"the copy's {rule} is the module's")
            assert getattr(f55, rule).cache_info().currsize >= 1, (
                f"the module's {rule} cache was not filled")
            assert getattr(module, rule).cache_info().currsize == 0, (
                f"the copy's {rule} cache is the module's")
    finally:
        sys.modules.pop(module.__name__, None)


def test_no_rule_fills_an_attribute_of_a_world():
    """S2c-4 (2026-12-18), a mechanical rule: a world holds parsed data only
    and is never written after its constructor. Nothing a rule computes
    lives on it. The clock rules' registry and the transitions rule's table
    were kept on the world, once per world — and a copy of the module lent
    that world read tables another module's rules had filled first (CG1
    survived the whole battery that way). Each is a cache of the module that
    owns the rule now, keyed on the world — which is sound only while the
    world cannot change.

    Three things are read off the module's source, and all must hold:
    (1) the attributes a world carries are exactly ``PARSED``, each with
    what fills it — the constructor's own arguments, or parsing;
    (2) no function but the constructor binds an attribute of a world: a
    method of ``_World`` may fill its tables item by item, never rebind —
    not by assignment, and not through ``setattr``, ``delattr`` or their
    ``object.__setattr__`` / ``__delattr__`` kin;
    (3) no function outside the class writes into a world's tables.
    A world reached through an alias of its parameter is not seen. A new
    field needs its line here, saying what parses it."""
    import ast
    from pathlib import Path

    PARSED = {
        "_repo": "the constructor",
        "_base": "the constructor",
        "_planted_tests": "the constructor",
        "_planted_modules": "the constructor",
        "_planted_base": "the constructor",
        "_base_definers": "the constructor",
        "_trees": "parsed: _World._tree and base_tree",
        "_surfaces": "parsed: _World.surface",
        "_binders": "parsed: _World.binder",
        "_read_maps": "parsed: _World.read_map and base_readers",
        "_base_by_name": "parsed: _World.base_readers_of_name",
        "_defined": "parsed: _World.base_definers",
        "_indexes": "parsed: _World.index",
    }
    module = ast.parse(Path(f55.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in module.body
               if isinstance(node, ast.ClassDef) and node.name == "_World")
    init = next(node for node in cls.body
                if isinstance(node, ast.FunctionDef) and node.name == "__init__")
    own = {leaf.attr for n in ast.walk(init) if isinstance(n, (ast.Assign, ast.AnnAssign))
           for target in (n.targets if isinstance(n, ast.Assign) else [n.target])
           for leaf in ast.walk(target)
           if isinstance(leaf, ast.Attribute) and isinstance(leaf.ctx, ast.Store)}
    assert own == PARSED.keys(), (
        f"fields of a world that no line names: {sorted(own - PARSED.keys())}; "
        f"lines that name no field: {sorted(PARSED.keys() - own)}")

    def worlds_handed(rule: ast.FunctionDef) -> set:
        """The parameters of ``rule`` that are a world: named so, or annotated."""
        return {arg.arg for arg in [*rule.args.args, *rule.args.kwonlyargs]
                if arg.arg == "world" or (arg.annotation is not None
                                          and ast.unparse(arg.annotation).strip('"') == "_World")}

    def stores(node: ast.AST):
        """Every assignment target of ``node``, with the function's own body walked."""
        for n in ast.walk(node):
            if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                for target in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                    yield target

    def writes_by_call(node: ast.AST, names: set) -> str:
        """The callee of a call that writes an attribute of a world by name — `setattr`,
        `delattr`, `object.__setattr__`, `object.__delattr__` — or an empty string."""
        first = node.args[0] if isinstance(node, ast.Call) and node.args else None
        if not (isinstance(first, ast.Name) and first.id in names):
            return ""
        if isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr"):
            return node.func.id
        if (isinstance(node.func, ast.Attribute)
                and node.func.attr in ("__setattr__", "__delattr__")):
            return ast.unparse(node.func)
        return ""

    written: list = []
    for node in [*ast.walk(cls), *module.body]:
        if not isinstance(node, ast.FunctionDef) or node is init:
            continue
        names = worlds_handed(node) | ({"self"} if node in cls.body else set())
        for target in stores(node):
            for leaf in ast.walk(target):
                on_world = (isinstance(leaf, ast.Attribute) and isinstance(leaf.value, ast.Name)
                            and leaf.value.id in names)
                if on_world and isinstance(leaf.ctx, ast.Store):
                    written.append(f"{node.name}: .{leaf.attr} is bound again")
                into = (isinstance(leaf, ast.Subscript) and isinstance(leaf.ctx, ast.Store)
                        and isinstance(leaf.value, ast.Attribute)
                        and isinstance(leaf.value.value, ast.Name)
                        and leaf.value.value.id in names)
                if into and node not in cls.body:
                    written.append(f"{node.name}: .{leaf.value.attr}[…] is filled by a rule")
        for call in (n for n in ast.walk(node) if isinstance(n, ast.Call)):
            callee = writes_by_call(call, names)
            if callee:
                written.append(f"{node.name}: a world is written through {callee}")
    assert not written, f"a world is written after its constructor: {sorted(set(written))}"


def test_the_clock_rules_say_when_they_credit_a_function_nobody_calls():
    """S2c-4 (2026-12-18). The clock rules report their own inconsistency: a
    carrier credited with no call site is named on every seam that depends
    on the registry (S2c-2). The list of those names travelled on the world
    until the world stopped keeping what a rule computes; it is the third
    thing the rule's answer carries now, and a rule stood off with two
    mappings credits nothing.

    A copy of the module is built here with the rule's own registered plant
    — a function nobody calls is credited — and asked for the real tree's
    report: it must name ``factory.ci.settle``, which takes a ``clock`` and
    is called nowhere under factory/. The real module's report must name no
    such thing."""
    import types

    source = Path(f55.__file__).read_text(encoding="utf-8")
    for old, new in (
            ("                if name in carriers or not sites.get(name):\n",
             "                if name in carriers:\n"),
            ("                if modules:\n"
             "                    carriers[name] = frozenset(modules)\n",
             "                if modules is not None:\n"
             "                    carriers[name] = frozenset(modules) or built\n")):
        assert source.count(old) == 1, (source.count(old), old[:60])
        source = source.replace(old, new, 1)
    module = types.ModuleType("f55_a_function_nobody_calls_is_credited")
    module.__file__ = f55.__file__
    sys.modules[module.__name__] = module
    try:
        exec(compile(source, f55.__file__, "exec"), module.__dict__)
        for cache in ("_FACTORY_FILES",):
            setattr(module, cache, getattr(f55, cache))
        said = "the clock rules credited a function no call site names: settle"
        assert any(said in line for line in module.seam_violations()), (
            "the clock rules credited a function no call site names, and the report did not say so")
        assert not any("credited a function no call site names" in line
                       for line in f55.seam_violations()), (
            "the real clock rules credited a function no call site names")
    finally:
        sys.modules.pop(module.__name__, None)


def _planted_repo(tmp_path: Path) -> tuple:
    """A git repository with one committed file under ``factory/``: its
    path and the commit the goldens would call the base."""
    repo = tmp_path / "planted"
    (repo / "factory").mkdir(parents=True)
    (repo / "factory" / "a.py").write_text("x = 1\n")

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        *args], check=True, capture_output=True)

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    return repo, base


def test_the_goldens_may_be_recorded_on_the_unsplit_code_only(tmp_path, monkeypatch):
    """The goldens are the UNSPLIT code's bytes, and ``F55_RECORD_GOLDEN=1``
    is the one way they change. The real check, on real git: true while
    ``factory/`` is the base's, false the moment any of it differs — a
    tracked edit, a committed change, or a new module not yet added. A
    commit that touches only tests leaves it true.

    So it reads true exactly while no function has moved: true through S1,
    false from the first move on — where, on the real tree, the real
    tripwire refuses a re-record before anything is written. (A ``factory/``
    that differs from the base with no function moved would be a change the
    tripwire exists to catch, and fails here first.) A planted repository
    then shows each way ``factory/`` can differ."""
    check = f55.on_unsplit_code
    split = bool(f55.moved())
    assert check() is (not split), (
        f"{len(f55.moved())} functions moved; the real check read {check()}")
    if split:
        monkeypatch.setenv(f55.RECORD_ENV, "1")
        monkeypatch.setattr(f55, "GOLDEN_DIR", tmp_path / "never-written")
        monkeypatch.setattr(f55.Stage, "artifacts", lambda self: {"x.json": b"{}\n"})
        stage = f55.Stage(tmp_path, monkeypatch)
        stage.ended = stage.started
        with pytest.raises(AssertionError, match="refusing to record the `pass` golden"):
            f55.compare_or_record("pass", stage)
        assert not (tmp_path / "never-written").exists()
    repo, base = _planted_repo(tmp_path)
    assert check(repo, base), "an untouched factory/ reads as split"
    (repo / "factory" / "a.py").write_text("x = 2\n")  # an uncommitted edit
    assert not check(repo, base), "an uncommitted edit to factory/ reads as unsplit"
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qam", "moved"], check=True, capture_output=True)
    assert not check(repo, base), \
        "a committed change to factory/ reads as unsplit: the working tree is clean"
    (repo / "factory" / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qam", "put back"], check=True, capture_output=True)
    assert check(repo, base), \
        "factory/ equals the base again, though HEAD moved: HEAD must not be the base"
    (repo / "factory" / "pipeline").mkdir()
    (repo / "factory" / "pipeline" / "review.py").write_text("")  # a new, untracked module
    assert not check(repo, base), \
        "a new module under factory/ that is not yet added reads as unsplit"


def test_golden_normalisation_touches_only_what_it_names(tmp_path):
    """The one keyed pattern beside the exact-value normalisation: pytest's
    duration, only on pytest's own summary line. A seat digest is replaced by
    its own placeholder before any shorter value can match inside it. And
    whoever runs the suite is never a normalised value — not the OS user,
    not the git user: the accept scenarios script the approver instead (the
    ``recover --accept`` command's input), and the recorded bytes carry that
    one name."""
    # F-55 S2d: a Stage's constructor installs the golden counters through the patch it is
    # given, and a hand-made MonkeyPatch is never undone — every later test on this
    # worker ran under them. The context undoes them with this block.
    with pytest.MonkeyPatch.context() as mp:
        stage = f55.Stage(tmp_path, mp)  # no prompts, no fixture
    stage.ended = stage.started
    text = "a run of 3 tests in the runner took 12s; 3 passed in 0.42s"
    assert f55.normalise(text, stage, [text]) == (
        "a run of 3 tests in the runner took 12s; 3 passed in <DURATION>s")
    digest = "ab" * 32
    stage.prompts.append(("x/prompts-1.json", {
        "implementer": {"version": digest, "text": "t " + digest[:12]}}))
    assert f55.normalise(f'{{"v": "{digest}", "s": "{digest[:12]}"}}', stage, []) == (
        f'{{"v": "<PROMPT-VERSION:implementer>", "s": "{digest[:12]}"}}')
    # Whoever runs the suite is not a normalised value, so no recorded byte
    # can depend on it; the scripted approver is, and only where the ledger
    # lines and one progress note record it.
    import getpass

    names = {getpass.getuser()}
    git_user = subprocess.run(["git", "-C", str(f55.REPO), "config", "user.name"],
                              capture_output=True, text=True)
    if git_user.returncode == 0 and git_user.stdout.strip():
        names.add(git_user.stdout.strip())
    recorded = sorted(
        blob.decode("utf-8") for files in f55.recorded_goldens().values()
        for artifact, blob in files.items() if "prompts-" not in artifact)
    for name in names:
        assert name != f55.ACCEPTED_BY, "the scripted approver must not be a real user"
        assert f55.normalise(name, stage, recorded) == name, \
            f"`{name}` runs the suite: a name that is normalised away is a name a golden hid"
    assert sum("fixture-owner" in blob for blob in recorded) == 3, \
        "the scripted approver is recorded by the ledger lines and one progress note"


def _names_the_golden_counters_wrap():
    """The functions and classes the modules :func:`f55._count_entries` patches
    hold, read by identity: a counting wrapper put in place of one of them is
    a different object."""
    import inspect

    import factory.orchestrator as orch
    from factory.pipeline import acceptrecovery, accounting, reviewrun, sweep

    # F-55 S2d-1: revalidate_pr_base's counter is patched on sweep — read back there too.
    return {(mod.__name__, name): value
            for mod in (orch, acceptrecovery, accounting, reviewrun, sweep)
            for name, value in vars(mod).items()
            if inspect.isroutine(value) or inspect.isclass(value)}


def test_the_golden_stage_s_patch_is_undone_with_its_test(tmp_path):
    """F-55 S2d (2026-12-19). The normalisation test built its Stage on a
    hand-made ``MonkeyPatch()``. A Stage's constructor installs the golden
    counters through the patch it is given, and nothing undid a hand-made one:
    for the rest of that xdist worker ``run_once``, ``run_verifier_fanout``,
    ``_sweep_stale_prs``, ``_recover_accept_leased`` and ``revalidate_pr_base``
    were counting wrappers. The tests still passed (the wrappers call through),
    and a recorder logged the later tests' calls under their own ids. The
    normalisation test runs here as a function first — one process, always
    before this reading, wherever xdist puts it — and every name is read back."""
    held = _names_the_golden_counters_wrap()
    assert held, "nothing was read"
    test_golden_normalisation_touches_only_what_it_names(tmp_path / "normalise")
    now = _names_the_golden_counters_wrap()
    changed = sorted(key for key in now if key not in held or now[key] is not held[key])
    gone = sorted(key for key in held if key not in now)
    assert not changed and not gone, (changed, gone)


def test_golden_recording_refuses_on_split_code(tmp_path, monkeypatch):
    """``compare_or_record`` consults that check and refuses to write when
    ``factory/`` is not the base's — before it reads a single artifact."""
    golden_dir = tmp_path / "goldens"
    monkeypatch.setattr(f55, "GOLDEN_DIR", golden_dir)  # never the real one
    monkeypatch.setenv(f55.RECORD_ENV, "1")
    monkeypatch.setattr(f55, "on_unsplit_code", lambda: False)
    with pytest.raises(AssertionError, match="refusing to record the `pass` golden"):
        f55.compare_or_record("pass", stage=None)
    assert not golden_dir.exists(), "a refused record wrote something"
    monkeypatch.setattr(f55, "on_unsplit_code", lambda: True)
    monkeypatch.setattr(f55.Stage, "artifacts", lambda self: {"entered.json": b"{}\n"})
    stage = f55.Stage(tmp_path, monkeypatch)
    stage.ended = stage.started  # the real artifacts() stamps it
    assert f55.compare_or_record("probe", stage) == []
    assert (golden_dir / "probe" / "entered.json").read_bytes() == b"{}\n"


def _missing(clone: Path) -> int:
    """Objects a clone still lacks, counted without fetching any."""
    listed = subprocess.run(
        ["git", "-C", str(clone), "rev-list", "--objects", "--all", "--missing=print"],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}, check=True, capture_output=True,
        text=True).stdout
    return sum(1 for line in listed.splitlines() if line.startswith("?"))


def _blobless_clone(tmp_path: Path) -> tuple:
    """A real ``git clone --filter=blob:none``, as ``factory/runs.py`` makes
    one, of a planted repository whose HEAD has moved past its base in two
    files: the state after the first move. Returns the clone and the base
    commit. Every tree is there; the base's two blobs are not — from a local
    path a clone is silently FULL unless the server allows filters, so this
    is proved, not assumed."""
    source = tmp_path / "moved"
    (source / "factory").mkdir(parents=True)
    (source / "tests").mkdir()
    (source / "factory" / "a.py").write_text("x = 1\n")
    (source / "tests" / "t.py").write_text("t = 1\n")

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(source), "-c", "user.name=t", "-c", "user.email=t@t",
                        *args], check=True, capture_output=True)

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    (source / "factory" / "a.py").write_text("x = 2\n")
    (source / "tests" / "t.py").write_text("t = 2\n")
    git("add", "-A")
    git("commit", "-qm", "moved")
    clone = tmp_path / "blobless"
    subprocess.run(["git", "clone", "-q", "--filter=blob:none",
                    "--upload-pack", "git -c uploadpack.allowFilter=true upload-pack",
                    source.as_uri(), str(clone)], check=True, capture_output=True)
    assert _missing(clone) == 2, "the clone must lack exactly the base's two blobs"
    return clone, base


def _git_launches(trace: Path) -> list:
    """Every lazy fetch git started, as ``GIT_TRACE`` records it — each one a
    round trip to the remote — as ``(the git command that led to it, the
    launch)``."""
    pairs, command = [], ""
    for line in (trace.read_text().splitlines() if trace.exists() else []):
        if "built-in: git " in line:
            command = line.split("built-in: git ", 1)[1]
        if re.search(r"run_command: .*fetch origin", line):
            pairs.append((command, line.rsplit("trace: ", 1)[-1]))
    return pairs


def _in_the_clone(clone: Path, base: str, tmp_path: Path, monkeypatch) -> Path:
    """Point the base readers at ``clone`` and trace every git they start."""
    monkeypatch.setattr(f55, "REPO", clone)
    monkeypatch.setattr(f55, "BASE_COMMIT", base)
    monkeypatch.setattr(f55, "_LOCK_DIR", tmp_path)  # its lock lands in the test's own dir
    trace = tmp_path / "git-trace.log"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    return trace


def test_base_reads_in_a_blobless_clone_are_one_round_trip(tmp_path, monkeypatch):
    """Round 1, B3. The factory's own gate clones are blobless
    (``factory/runs.py``), and there a read of the base whose blob HEAD no
    longer has is a round trip to the remote. In a real such clone — HEAD
    moved past the base in two files, the state after the first move — the
    recording tripwire's ``git diff`` and the base readers together make
    ONE: the first to run brings the whole base tree in with one batched
    ``git archive``, and once per process."""
    clone, base = _blobless_clone(tmp_path)
    trace = _in_the_clone(clone, base, tmp_path, monkeypatch)
    assert f55.on_unsplit_code(clone, base) is False, \
        "HEAD differs from the base under factory/: the tripwire must read it as split"
    assert [led_by for led_by, _ in _git_launches(trace)] == [f"archive --format=tar {base}"], (
        "the tripwire's diff must be preceded by one batched prefetch of the base tree",
        _git_launches(trace))
    assert f55.base_source("tests/t.py") == b"t = 1\n"
    assert f55.base_source("factory/a.py") == b"x = 1\n"
    assert [led_by for led_by, _ in _git_launches(trace)] == [f"archive --format=tar {base}"], (
        "a base read after the first was a round trip of its own", _git_launches(trace))
    assert _missing(clone) == 0, "a blob the readers needed is still missing"
    assert trace.read_text().count("built-in: git archive") == 1, \
        "the prefetch ran more than once in one process: each run walks the whole tree"


def test_one_worker_fetches_the_base_and_the_rest_find_it_local(tmp_path, monkeypatch):
    """The same clone under ``-n auto``: sibling workers start together and
    each wants the base. The prefetch is serialised across them, so one
    fetches and the rest find every blob local. Four readers start at one
    barrier against a remote that takes a second to answer; without the lock
    each reader's archive would still see the blobs missing, and fetch too."""
    clone, base = _blobless_clone(tmp_path)
    slow = tmp_path / "slow-upload-pack"
    slow.write_text("#!/bin/sh\nsleep 1\n"
                    'exec git -c uploadpack.allowFilter=true upload-pack "$@"\n')
    slow.chmod(0o755)
    subprocess.run(["git", "-C", str(clone), "config", "remote.origin.uploadpack", str(slow)],
                   check=True, capture_output=True)
    trace = _in_the_clone(clone, base, tmp_path, monkeypatch)
    gate = threading.Barrier(4, timeout=60)

    def read(_: int) -> bytes:
        gate.wait()
        return f55.base_source("factory/a.py")

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        assert list(pool.map(read, range(4))) == [b"x = 1\n"] * 4
    assert len(_git_launches(trace)) == 1 and _missing(clone) == 0, (
        "sibling readers each fetched the same blobs", _git_launches(trace))


# --------------------------------------------------------------------------
# AC-5: the split
# --------------------------------------------------------------------------


def test_ac_5():
    """AC-5: ``orchestrator.py`` keeps the run state, the F-54 seam, the
    F-53 phase drivers and the entry points and is at most 3,000 lines;
    the moved code lives in ``factory/pipeline/`` modules of at most 1,600
    lines; no function of the split is over 150 lines but ``run_once``, which
    keeps its F-53 ceiling of 331 lines (it may shrink, never grow), so F-53's
    ceiling allowlist ends with that one entry; nothing moved into an
    existing module outside the package;
    no module re-exports a moved name; the import graph is acyclic.

    Per the 2026-12-09 amendment (#232) and the owner's amendment on
    ``run_once``: every function in ``orchestrator.py`` and ``factory/pipeline/``
    is at most 150 lines but ``run_once``, which stays in the orchestrator at
    its F-53 ceiling of 331 lines (it may shrink, never grow), so F-53's
    ceiling allowlist ends with that one entry; every other function in
    ``factory/`` longer than 150 lines at the base is listed by name at its
    base length
    (``PINNED_LONG_FUNCTIONS``, held to history) and may not grow; and
    every function not on that list is at most 150 lines.
    """
    problems = f55.shape_violations()
    assert not problems, "\n".join(problems)
    assert not f55.reexport_violations(), "\n".join(f55.reexport_violations())
    assert not f55.layering_violations(), "\n".join(f55.layering_violations())
    assert not f55.cycle_violations(), "\n".join(f55.cycle_violations())
    # Nothing lost, duplicated, or moved into an existing module outside
    # the package; the pin list a subset of the base's over-cap functions,
    # each at or below its base length (both held by their own green tests
    # below, where a mutant can be told apart from this test's red).
    assert not f55.move_violations(), "\n".join(f55.move_violations())
    assert not f55.pin_list_violations(), "\n".join(f55.pin_list_violations())
    # The registry and the stored-report helpers AC-5 names are moved
    # bindings (their own check, so its red names them and nothing else).
    assert not f55.named_move_violations(), "\n".join(f55.named_move_violations())


def test_ac_5_nothing_moved_outside_the_package():
    """AC-5: every function and class the base orchestrator defined is
    defined exactly once in the split — the orchestrator or a module under
    ``factory/pipeline/`` — so none is lost, renamed, duplicated, or moved
    into an existing module outside the package. Green on the unsplit code;
    the planted shapes of each mistake are caught."""
    assert not f55.move_violations(), "\n".join(f55.move_violations())
    base = {"factory/orchestrator.py": {"a": "function", "B": "class", "c": "function"},
            "factory/runs.py": {"c": "function"}}  # runs.py already had its own `c`
    split = {"factory/orchestrator.py", "factory/pipeline/review.py"}

    def planted(now):
        return f55.move_violations(now, base, split)

    assert planted({"factory/orchestrator.py": {"a": "function", "B": "class", "c": "function"},
                    "factory/runs.py": {"c": "function"}}) == [], "the unsplit shape"
    together = {"factory/pipeline/review.py": dict(base["factory/orchestrator.py"]),
                "factory/runs.py": {"c": "function"}}
    assert planted(together) == [], "everything moved together into the package is the split"
    # Into an existing module outside the package; and defined twice.
    assert planted({"factory/orchestrator.py": {"B": "class", "c": "function"},
                   "factory/runs.py": {"c": "function", "B": "class"},
                   "factory/pipeline/review.py": {"a": "function", "c": "function"}}) == [
        "`B` moved into factory/runs.py, an existing module outside factory/pipeline/",
        "`c` is defined in more than one module of the split: "
        "['factory/orchestrator.py', 'factory/pipeline/review.py']",
    ]
    # Lost, or renamed.
    assert planted({"factory/pipeline/review.py": {"a": "function"}}) == [
        "`B` was in factory/orchestrator.py at the base and is defined nowhere in the "
        "split: lost, or renamed",
        "`c` was in factory/orchestrator.py at the base and is defined nowhere in the "
        "split: lost, or renamed",
    ]


def test_ac_5_pin_list():
    """AC-5 per the 2026-12-09 amendment (#232): every other function in
    ``factory/`` longer than 150 lines at the base is listed by name at its
    base length and may not grow. The list is a SUBSET of the base's over-cap
    functions: a dropped pin is allowed (the function is then held to 150) and
    a lowered one too; an added pin and a raised one are refused. Green on the
    unsplit code."""
    assert not f55.pin_list_violations(), "\n".join(f55.pin_list_violations())
    was = {"factory/cli.py:build_parser": 631, "factory/l0.py:run_l0": 262}
    assert f55.pin_list_violations({"factory/cli.py:build_parser": 631}, was) == [], \
        "a dropped pin is allowed"
    assert f55.pin_list_violations(
        {**was, "factory/l0.py:run_l0": 200, "factory/cli.py:build_parser": 600}, was) == []
    assert f55.pin_list_violations(
        {**was, "factory/l2.py:apply_vote": 196}, was) == [
        "factory/l2.py:apply_vote is pinned at 196 lines but was not over the cap at "
        "the base: a pin may only be dropped or lowered"]
    assert f55.pin_list_violations({**was, "factory/l0.py:run_l0": 263}, was) == [
        "factory/l0.py:run_l0 is pinned at 263 lines; at the base it was 262: "
        "a pin may only be dropped or lowered"]
    # And a dropped pin does not let a long function off the cap.
    functions = {**f55.factory_functions(), "factory/cli.py:build_parser": 631}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "PINNED_LONG_FUNCTIONS", {})
        mp.setattr(f55, "factory_functions", lambda: functions)
        assert any("factory/cli.py:build_parser is 631 lines (cap 150)" in line
                   for line in f55.shape_violations()), \
            "the cap must hold what a pin no longer does"


def test_the_named_registry_and_store_are_moved_bindings():
    """AC-5 names six bindings as moving into ``factory/pipeline/``: the
    F-54 gate-layer registry and the two stored-report helpers. On the tree
    each is a moved binding, read off it by :func:`moved_bindings` — never
    kept by hand — and named by :func:`named_move_violations` when it is
    not. Held by its own green test, as AC-5's other parts are, so a
    mutant dies here and can be told apart from ``test_ac_5``'s by-design
    red; and the check is judged on planted homes, so its own mistakes die
    here too."""
    assert not f55.named_move_violations(), "\n".join(f55.named_move_violations())
    homes = f55.moved_bindings()
    assert set(f55.NAMED_MOVES) <= set(homes), sorted(set(f55.NAMED_MOVES) - set(homes))
    # A name the six count on, gone from the moved bindings: still made by
    # the orchestrator, or made nowhere.
    assert f55.named_move_violations({k: v for k, v in homes.items() if k != "_store"}) == [
        "AC-5 names `_store` as moving into factory/pipeline/, but it is not a moved binding: "
        "the orchestrator still makes it, or nothing does"]
    # A name made outside the package: an existing module, not one of its own.
    assert f55.named_move_violations({**homes, "GateLayer": "factory/runs.py"}) == [
        "AC-5 names `GateLayer` as moving into factory/pipeline/, "
        "but it is made in factory/runs.py"]


def test_the_built_in_layers_are_known_by_their_callables():
    """AC-5, the registry moved (2026-12-11): its validator knows the
    built-in layers by the IDENTITY of their callables, which the
    orchestrator owns and passes in. Pinned as it stood before the move:
    an entry with a foreign name that carries a built-in callable under a
    reserved report key is ACCEPTED — its report write is that built-in's
    own — and an entry with a foreign callable under that key is refused.
    A validator that knew the built-ins by name would refuse the first:
    a verdict the base never gave (AC-5: no refusal differs)."""
    import factory.orchestrator as orch
    import factory.pipeline.gatelayers as gate_layers

    def _foreign(ctx, st):
        return None

    # Added IN PLACE and taken back out, not swapped in: a test that patches the
    # list must patch both of its bindings together (tests/test_f54.py::_swap_layers),
    # and this one needs no patch at all.
    registry = gate_layers.GATE_LAYERS
    before = list(registry)
    registry.append(gate_layers.GateLayer("L2-delta", orch._layer_l0))
    try:
        assert gate_layers.gate_layer_names(orch.BUILTIN_LAYER_RUNS) == [
            "L0", "L1", "L2", "L2-delta"], \
            "a built-in callable under a reserved key is the built-in's own write"
    finally:
        registry.pop()
    registry.append(gate_layers.GateLayer("L2-delta", _foreign))
    try:
        with pytest.raises(ValueError, match="built-in report key"):
            gate_layers.gate_layer_names(orch.BUILTIN_LAYER_RUNS)
    finally:
        registry.pop()
    # Undone, the registry is the built-ins alone, read off the list itself.
    assert registry == before
    assert gate_layers.gate_layer_names(orch.BUILTIN_LAYER_RUNS) == ["L0", "L1", "L2"]


def test_the_registry_is_one_list_under_both_bindings():
    """AC-5, the registry moved (2026-12-11): the orchestrator binds the
    registry's list for its OWN reads — the gate loop and the unrun-layer
    refusal — beside the binding the registry module makes. Product code
    only ever changes the list in place, so the two are one list, which is
    what lets a test swap the registry through both at once.

    Checked through what that means rather than by
    ``orchestrator.GATE_LAYERS is gatelayers.GATE_LAYERS``: a test's read of
    a moved name through the orchestrator is a second-hand read, and AC-6's
    guard refuses it — as it should everywhere else. The orchestrator puts
    its three built-ins in through ITS binding, so the registry's own list
    showing exactly those three says the two were one object at import; and
    an entry added to the registry's list must be seen at once by the
    orchestrator's reader, where a second list would show nothing. This
    outlives the move's scaffolding: when the last slice retires the reach
    check, it is what stays (AC-4(d))."""
    import factory.pipeline.gatelayers as gate_layers

    def _noop(ctx, st):
        return None

    registry = gate_layers.GATE_LAYERS
    assert [layer.name for layer in registry] == ["L0", "L1", "L2"], \
        "the built-ins went in through the orchestrator's binding: a second list would be empty"
    assert gate_layers._unrun_layer_refusal("probe path") is None
    registry.append(gate_layers.GateLayer("X-probe", _noop))
    try:
        refusal = gate_layers._unrun_layer_refusal("probe path")
    finally:
        registry.pop()
    assert refusal == ("registered gate layer X-probe is not run on the probe path"
                       " — run the task through a normal round"), refusal
    assert [layer.name for layer in registry] == ["L0", "L1", "L2"]


def test_the_decider_is_the_deepest_failing_layer():
    """F-54 (VALIDATOR-SPEC, "How a layer registers"): a registered layer
    outranks the built-ins as a failed round's decider — the reason names
    the deepest FAILING layer of the sequence, and a registered layer
    appended after L2 is deeper than L2, so its finding is the reason even
    when L2 also failed.

    Found untested by the move of the decider (S2a, 2026-12-11). Read
    forwards, the sequence still named the registered layer in every test
    there was — in F-54's own, only the registered layer fails — and the
    whole of ``tests/test_f54.py`` passed. This pins what the code did
    before the move and does after it: which layer decides, and the text
    of the reason.
    """
    import factory.orchestrator as orch
    import factory.pipeline.accounting as accounting
    import factory.pipeline.gatelayers as gate_layers

    # Registered in place and taken back out: a test that swaps the registry
    # patches both of its bindings together (tests/test_f54.py::_swap_layers).
    registry = gate_layers.GATE_LAYERS
    registry.append(gate_layers.GateLayer("X3", lambda ctx, st: None))
    try:
        reports = {
            "L0": {"verdict": "pass", "findings": []},
            "L1": {"verdict": "pass", "findings": []},
            "L2": {"verdict": "fail", "findings": [
                {"id": "R-1", "text": "the await dropped from the fetch"}]},
            "X3": {"verdict": "fail", "findings": [
                {"id": "X-1", "text": "the dummy layer rejects this"}]},
        }
        runs = orch.BUILTIN_LAYER_RUNS
        assert accounting._decider_layer(reports, builtin_runs=runs) == "X3"
        reason = accounting._attempt_reason(
            "fail", None, None, [], reports, [], (), builtin_runs=runs)
        # The reason is the registered layer's own finding — its numbered
        # line without the list number — and counts L2's, never quotes it.
        assert reason == ("[X3 X-1] the dummy layer rejects this "
                          "(+1 more in the progress log)"), reason
        # Without the registered layer the deepest failing built-in decides.
        without = {name: block for name, block in reports.items() if name != "X3"}
        assert accounting._decider_layer(without, builtin_runs=runs) == "L2"
        assert accounting._attempt_reason(
            "fail", None, None, [], without, [], (),
            builtin_runs=runs) == "[L2 R-1] the await dropped from the fetch"
    finally:
        registry.pop()
    assert [layer.name for layer in registry] == ["L0", "L1", "L2"]


def test_the_gate_runner_refuses_a_repo_other_than_its_clone(tmp_path, monkeypatch):
    """F-05: the sandboxed gate runner is bound to the run's clone. It refuses
    to run a command anywhere else, before anything is executed — the
    settings it was built with confine it to that one directory.

    Found untested by the move of the runner (S2b, 2026-12-11). With the
    refusal removed no test failed: none quotes it, and no caller passes
    another repo. This pins what the code did before the move and does
    after it: the refusal, by its words, and that nothing ran.
    """
    import factory.pipeline.gatesandbox as gatesandbox

    clone, elsewhere = tmp_path / "clone", tmp_path / "elsewhere"
    clone.mkdir()
    elsewhere.mkdir()
    # The runner's venv is not this test's subject: the clone's settings
    # file need not exist either, the refusal comes before either is read.
    monkeypatch.setattr(gatesandbox, "_create_gate_venv", lambda run_dir: run_dir / ".venv")
    runner = gatesandbox.sandboxed_runner(clone, clone / "settings.json")
    with pytest.raises(RuntimeError, match=re.escape(
            f"sandboxed runner is bound to {clone}, refusing to run in {elsewhere}")):
        runner("probe", "true", elsewhere, 5)
    assert list(elsewhere.iterdir()) == []

def test_the_review_diff_is_forced_colourless(tmp_path):
    """The diff a review reads is ONE hardened-git command, forced
    colourless and raw: the text a seat reads is the text a finding's
    place is counted in. A repository that colours its diffs (``color.ui``
    set to ``always`` colours even a pipe) must not put escape codes into
    it.

    Found untested by the move of the diff window (S2b, 2026-12-12). With
    ``--no-color`` dropped no test failed: no fixture colours its diffs,
    so every one reads the same with and without the flag. This pins what
    the code did before the move and does after it.
    """
    import factory.pipeline.diffwindow as diffwindow

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        *args], check=True, capture_output=True)

    git("init", "-q")
    git("config", "color.ui", "always")
    git("config", "color.diff", "always")
    (repo / "a.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    (repo / "a.py").write_text("x = 2\n")
    git("commit", "-qam", "head")
    diff = diffwindow.review_diff(repo, "HEAD~1", "HEAD")
    assert "-x = 1" in diff and "+x = 2" in diff, "the change itself is missing"
    assert "\x1b[" not in diff, "escape codes in the diff a review reads"


def test_the_line_counter_counts_a_last_line_without_a_newline(tmp_path):
    """F-124: the line counts a finding's place is checked against are read
    off git's own blobs — and a last line with no newline after it is a
    line: a file that ends without one counts that line, as an editor
    would.

    Found untested by the move of the diff window (S2b, 2026-12-12). With
    that last line dropped from the count no test failed: every fixture
    file ends with a newline. This pins what the code did before the move
    and does after it.
    """
    import factory.pipeline.diffwindow as diffwindow

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        *args], check=True, capture_output=True)

    git("init", "-q")
    (repo / "a.py").write_text("one\ntwo\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    (repo / "a.py").write_text("one\ntwo\nthree")          # no newline after the last line
    git("commit", "-qam", "head")
    files = diffwindow.review_files(repo, "HEAD~1", "HEAD")
    assert files.line_counts("a.py") == {"head": 3, "base": 2}


def test_the_diff_cap_is_the_declared_one():
    """F-38: the diff a review reads is cut at 200,000 characters; past the
    cap a seat reads the rest with tool calls, and the file list and the
    coverage check are computed over the kept text. The three bounds above
    which a review is refused are pinned by their numbers (F-124); the cap
    was not.

    Found untested by the move of the diff window (S2b, 2026-12-12). With
    the cap moved by one character no test failed: every test reads the
    constant instead of the number. This pins what the code did before the
    move and does after it.
    """
    import factory.pipeline.diffwindow as diffwindow

    assert diffwindow._REVIEW_DIFF_CAP == 200_000


def test_the_outside_diff_rule_stands_down_when_git_cannot_answer(tmp_path, monkeypatch):
    """F-94 AC-3: when git cannot answer for the parent's sibling rule, the
    rule stands down — it is None: nothing is outside the diff, every
    finding keeps its rules, and a sibling can at worst block, never let a
    real defect slip. The review does not die on it.

    Found untested by the move of the diff window (S2b, 2026-12-12). With
    the stand-down removed (the error raised instead) no test failed:
    every test hands the review a working repository or its own rule.
    This pins what the code did before the move and does after it.
    """
    import factory.pipeline.diffwindow as diffwindow
    from factory.gates import GateError

    def cannot(*args) -> None:
        raise GateError("git could not answer")

    monkeypatch.setattr(diffwindow, "diff_files", cannot)
    assert diffwindow.outside_diff(tmp_path, "base", "head") is None

def test_the_lint_repair_prompt_cuts_a_failing_output_to_its_tail():
    """F-86: a failing command's output rides the repair prompt cut to its
    last 4,000 characters — the diagnostic lines a linter prints last — and
    the prompt says how many it cut.

    Found untested by the move of the prompt builders (S2b, 2026-12-12).
    With the cut removed, and with the tail moved by one character, no test
    failed in the whole suite. This pins what the code did before the move
    and does after it.
    """
    import factory.pipeline.seatprompts as seatprompts
    from factory.gates import CommandResult
    from factory.l0 import L0Report

    output = "HEAD" + "x" * 5000 + "TAIL"             # 5,008 characters
    report = L0Report(
        verdict="fail", findings=[],
        command_results=[CommandResult(name="lint", command="ruff check .", exit_code=1,
                                       output=output, timed_out=False)],
    )
    prompt = seatprompts._lint_repair_prompt({"id": "T-1"}, 1, ["lint"], report, secrets=())
    assert "1008 chars cut" in prompt, "the output rode whole, or the tail moved"
    assert "TAIL" in prompt and "HEAD" not in prompt


def test_a_review_prompt_keeps_each_report_to_its_tail():
    """A review prompt carries each gate report with every command output cut
    to its last 6,000 characters; the full reports stay on disk.

    Found untested by the move of the prompt builders (S2b, 2026-12-12).
    With the tail moved by one character no test failed in the whole suite.
    This pins what the code did before the move and does after it.
    """
    import factory.pipeline.seatprompts as seatprompts

    output = "HEAD" + "y" * 7000 + "TAIL"             # 7,008 characters
    report = {"verdict": "pass", "commands": [{"name": "ruff", "output": output}]}
    prompt = seatprompts.review_prompt({"id": "T-1"}, "x = 1\n", report, {})
    assert "1008 chars cut" in prompt, "the tail moved"
    assert "TAIL" in prompt and "HEAD" not in prompt

def _fanout_session(result, *, status="completed", reason=None):
    """A verifier session's record as the fan-out's pool hands it back."""
    from factory.session import SessionRecord

    return SessionRecord(
        seat="verifier", status=status, reason=reason, num_turns=1,
        session_id="v1", model="stub-model",
        tokens={"input_tokens": 60, "output_tokens": 10},
        usage={"input": 60, "cache_read": 0, "cache_write": 0, "output": 10},
        total_cost_usd=0.0, result=result,
    )


def _fanout_call(runner, **overrides):
    """One finding through the fan-out, on a stub runner: the smallest real call."""
    import factory.orchestrator as orchestrator
    from factory.l2 import L2Finding
    from factory.pipeline import reviewrun

    call = dict(
        runner=runner, profile={}, factory_root=None, protected=[],
        system_prompt="sys", srt_bin_path=None, run_id=None, task_id="T-1",
        toolkit=None, parallel=1, remaining_min=lambda: 30.0,
        clock=lambda: orchestrator.time.monotonic(),
    )
    call.update(overrides)
    return reviewrun.run_verifier_fanout(
        {"id": "T-1"}, "diff",
        [L2Finding(id="U-1", text="the defect", axis="spec", severity="major",
                  file="impl.py", line=2)],
        **call)


_FANOUT_DROP_VOTE = json.dumps({"votes": [{"id": "U-1", "keep": False,
                                           "reason": "not real", "tag": "important"}]})


def test_the_fanout_hands_its_own_wall_back_to_the_caller(tmp_path, monkeypatch):
    """F-96: the fan-out books the wall its own pool spent on the caller's
    budget, through ``add_elapsed``. The caller's ``remaining_min`` reads
    bookkeeping that only updates after the pool, so without this a long pool
    spends wall the caller never sees.

    Found pinned by nothing when the fan-out was split (S2c-1, 2026-12-12):
    with the booking removed no test failed in any file that runs the
    fan-out. This pins what the code did before the split and does after it.
    """
    import factory.orchestrator as orchestrator

    class Clock:
        now = 100.0

        @staticmethod
        def monotonic():
            return Clock.now

    sessions: list = []

    def runner(seat, prompt, run_dir, profile, **kwargs):
        Clock.now += 7.5                      # the session's own wall
        sessions.append(seat)
        return _fanout_session(_FANOUT_DROP_VOTE)

    handed: list = []
    monkeypatch.setattr(orchestrator, "time", Clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", Clock)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.time", Clock)

    _fanout_call(runner, run_dir=tmp_path, add_elapsed=handed.append)
    assert len(sessions) >= 2, sessions       # a major finding gets two verifier sessions
    assert len(handed) == 1, handed
    assert abs(handed[0] - 7.5 * len(sessions)) < 1e-6, handed


def test_a_session_that_did_not_complete_casts_no_vote(tmp_path):
    """F-96: a finding's vote is parsed from its session's text only when that
    session completed. A session that died or ran out of turns casts no vote,
    however vote-shaped its last text is: the finding stands, and the round's
    notes say why nothing dropped for it.

    Found pinned by nothing when the fan-out was split (S2c-1, 2026-12-12):
    with the completed-session check removed no test failed in any file that
    runs the fan-out. This pins what the code did before the split and does
    after it.
    """

    def runner(seat, prompt, run_dir, profile, **kwargs):
        return _fanout_session(_FANOUT_DROP_VOTE, status="failed",
                               reason="error_max_turns")

    out = _fanout_call(runner, run_dir=tmp_path)
    assert [f.id for f in out.vote.kept] == ["U-1"], out.vote
    assert out.vote.dropped == []
    assert any("[session failed] the verifier session for U-1 ended: "
               "error_max_turns" in note for note in out.notes), out.notes


def test_the_fanout_sweeps_its_kept_scratch(tmp_path):
    """F-85: the fan-out keeps each session's scratch so a repair turn can
    resume in it, and sweeps it once every vote is parsed — on every exit
    path.

    Found pinned by nothing when the fan-out was split (S2c-1, 2026-12-12):
    with the sweep removed no test failed in any file that runs the fan-out.
    This pins what the code did before the split and does after it.
    """
    from factory.session import run_settings_base

    factory_root = tmp_path / "root"
    run_dir = factory_root / "runs" / "proj" / "r1"
    base = run_settings_base(run_dir, factory_root)
    base.parent.mkdir(parents=True)
    scratch = base.with_name(f"{base.name}-v1-scratch")
    (scratch / "home").mkdir(parents=True)
    out = _fanout_call(lambda *a, **k: _fanout_session(_FANOUT_DROP_VOTE),
                       run_dir=run_dir, factory_root=factory_root, run_id="r1")
    assert out.starved == 0, out
    assert not scratch.exists(), "the fan-out's kept scratch was left behind"


def test_ac_6():
    """AC-6: every importer in ``factory/`` and ``tests/`` (module-level and
    function-local) imports a name from the module that defines it, and no
    moved name is read through a module that only imports it; every seam
    passes AC-4(a); every test that reads a module's source is
    registered with a mutant its property dies on; the goldens are
    byte-identical; and the collected test ids differ from the base only
    by renames listed in BOOTSTRAP, with none deleted, skipped or xfailed.
    """
    problems = f55.import_violations()
    assert not problems, "\n".join(problems)
    problems = f55.secondhand_read_violations()
    assert not problems, "\n".join(problems)
    assert not f55.seam_violations(), "\n".join(f55.seam_violations())
    problems = f55.source_reader_violations()
    assert not problems, "\n".join(problems)
    assert sorted(f55.recorded_goldens()) == sorted(f55.SCENARIOS)


def test_ac_6_test_ids(tmp_path):
    """AC-6's collected-ids half, against the ids recorded at the base;
    and every recorded mutant's killers are test ids, each one collected
    now — the mutant guard's mode with ids, on the tree's own collection
    (F-55, the merge of main: that mode had raised instead of judging)."""
    live_ids = f55.collected_ids()
    problems = f55.test_id_violations(tmp_path, live_ids)
    assert not problems, "\n".join(problems)
    problems = f55.mutant_violations(live_ids)
    assert not problems, "\n".join(problems)


class _Report:
    """What pytest hands the outcome hook, reduced to what it reads."""

    def __init__(self, nodeid: str, outcome: str, wasxfail: str | None = None):
        self.nodeid, self.outcome, self.wasxfail = nodeid, outcome, wasxfail


def test_ac_6_skip_outcomes(tmp_path):
    """AC-6, the outcome half: what a run left not run — skipped at
    collection, setup or call, or marked xfail — is held against what a run
    at the base left not run. Only tests the base collected are judged, each
    under the name it is collected by now (review, round 2): a test added
    since may skip by its own declared condition. An outcome is compared,
    not a mark: the static census cannot see a skip raised in a helper, and
    this can."""
    base = f55.base_skips("darwin")
    assert base == {"tests/test_f06.py::test_ac_3", "tests/test_f06.py::test_ac_4"}, base
    linux_only = {"tests/test_f05.py::test_nested_suite_skips_instead_of_failing",
                  "tests/test_f40.py::test_flutter_writes_reported_not_built"}
    was = base | linux_only | {"tests/test_f06.py::test_ac_5", "tests/test_f93.py::test_ac_1",
                               "tests/test_f93.py::test_ac_2", "tests/test_zz.py::test_gone"}
    renamed = {"tests/test_zz.py::test_gone": "tests/test_zz.py::test_here"}

    def judged(seen: set, skipped_then=base, collected_then=was, renames=renamed) -> list:
        return f55.outcome_violations(set(seen), skipped_then, collected_then, renames)

    assert judged(base) == [], "the base's own skips are not new"
    # The record is per platform: a run is held against its own platform's
    # section, and a platform with no section against every id recorded.
    assert f55.base_skips("linux") == base | linux_only
    assert judged(base | linux_only, f55.base_skips("linux")) == []
    assert judged(base | linux_only, base) == [
        f"`{nodeid}` is skipped or xfailed now and a run at the base ran it"
        for nodeid in sorted(linux_only)], "a darwin run that skipped them WOULD be new"
    assert f55.base_skips("win32") == base | linux_only, "no section: every recorded id"
    # Only the base's tests are judged. A test added since may skip by its
    # own declared condition — a platform-conditional test of a later work
    # order — and its skip loses nothing the base covered.
    assert judged({"tests/test_zz_newskip.py::test_new_platform_only"}) == [], \
        "a test the base never had is its author's to write"
    assert judged({"tests/test_f93.py::test_ac_1",
                   "tests/test_zz_newskip.py::test_new_platform_only"}) == [
        "`tests/test_f93.py::test_ac_1` is skipped or xfailed now and a run at the base ran it"]
    # Each under the name it is collected by now: BOOTSTRAP lists the rename.
    assert judged({"tests/test_zz.py::test_here"}) == [
        "`tests/test_zz.py::test_here` is skipped or xfailed now and a run at the base ran "
        "it as `tests/test_zz.py::test_gone`"]
    assert judged({"tests/test_zz.py::test_here"}, renames={}) == [], \
        "without the rename mapping a renamed base test reads as a new one"
    # A base test that skipped at the base and was renamed is still known.
    assert judged({"tests/test_f06.py::test_ac_5"}, skipped_then={"tests/test_f06.py::test_old"},
                  renames={"tests/test_f06.py::test_old": "tests/test_f06.py::test_ac_5"}) == []
    # A module skipped at collection is judged by the base tests it hides.
    assert judged({"collect:tests/test_f93.py"}) == [
        "`collect:tests/test_f93.py`: the module is skipped at collection now and a run at "
        "the base ran 2 of its tests"]
    # (The two live halves skipped at the base, so only one test is hidden.)
    assert judged({"collect:tests/test_f06.py"}) == [
        "`collect:tests/test_f06.py`: the module is skipped at collection now and a run at "
        "the base ran 1 of its tests"]
    assert judged({"collect:tests/test_new"}) == [], "a module the base never had"
    seen = set()
    for report in (
        _Report("tests/test_x.py::test_ac_1", "skipped"),  # raised in a helper, at call time
        _Report("tests/test_x.py::test_ac_2[a b]", "skipped", "expected"),  # xfail
        _Report("tests/test_x.py::test_ac_3", "passed", "expected"),  # xpass
        _Report("tests/test_x.py::test_ok", "passed"),
        _Report("tests/test_x.py::test_bad", "failed"),
    ):
        f55.note_outcome(seen, report)
    assert seen == {"tests/test_x.py::test_ac_1", "tests/test_x.py::test_ac_3",
                    f55.opaque_id("tests/test_x.py::test_ac_2[a b]")}
    digested = f55.opaque_id("tests/test_x.py::test_ac_2[a b]")
    assert f55.outcome_violations(seen, base, {
        "tests/test_x.py::test_ac_1", digested, "tests/test_x.py::test_ac_3"}, {}) == [
        "`tests/test_x.py::test_ac_1` is skipped or xfailed now and a run at the base ran it",
        f"`{digested}` is skipped or xfailed now and a run at the base ran it",
        "`tests/test_x.py::test_ac_3` is skipped or xfailed now and a run at the base ran it",
    ]
    # What the static census alone misses (review, round 1): the helper's
    # skip is neither a mark on the test nor a call in its own body.
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_p.py").write_text(
        "import pytest\n\n\n"
        "def _helper():\n"
        "    pytest.skip('raised one call away')\n\n\n"
        "def test_ac_1():\n"
        "    _helper()\n")
    assert f55.static_skips(tmp_path / "tests") == {"tests/test_p.py::test_ac_1": ()}
    # The suite's own records, as its run reads them.
    assert f55.outcome_violations({"tests/test_zz_newskip.py::test_new_platform_only"}) == [], \
        "against the real records too: a test the base never had is not judged"
    assert f55.outcome_violations({"tests/test_f93.py::test_ac_1"}) == [
        "`tests/test_f93.py::test_ac_1` is skipped or xfailed now and a run at the base ran it"]
    # The rename mapping, read as the run reads it: from the ledger entry.
    (tmp_path / "ids.txt").write_text("tests/test_zz.py::test_gone\n")
    (tmp_path / "BOOTSTRAP.md").write_text(
        "## F-55 — a planted entry\n- renamed: `tests/test_zz.py::test_gone` -> "
        "`tests/test_zz.py::test_here`\n")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "IDS_BASE", tmp_path / "ids.txt")
        mp.setattr(f55, "BOOTSTRAP", tmp_path / "BOOTSTRAP.md")
        assert f55.outcome_violations({"tests/test_zz.py::test_here"}) == [
            "`tests/test_zz.py::test_here` is skipped or xfailed now and a run at the base "
            "ran it as `tests/test_zz.py::test_gone`"]
    # No ledger file, or no entry in it yet: no renames (review, round 2).
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "IDS_BASE", tmp_path / "ids.txt")
        mp.setattr(f55, "BOOTSTRAP", tmp_path / "no-such-BOOTSTRAP.md")
        assert f55.recorded_renames() == {}
        assert f55.outcome_violations({"tests/test_zz.py::test_here"}) == [], \
            "with no ledger to list a rename, a renamed base test reads as new"
        assert f55.outcome_violations({"tests/test_zz.py::test_gone"}) == [
            "`tests/test_zz.py::test_gone` is skipped or xfailed now and a run at the base "
            "ran it"], "and an unrenamed base test is still judged"
    # A missing record is itself a problem: with nothing to hold against,
    # every skip would pass.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "SKIPS_BASE",
                   f55.REPO / "tests" / "_support" / "no-such-record.txt")
        assert f55.base_skips() == frozenset()
        assert f55.outcome_violations(set()) == [
            "tests/_support/no-such-record.txt is missing: the base's skipped and "
            "xfailed ids are the record every run is held against"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "IDS_BASE", f55.REPO / "tests" / "_support" / "no-such-ids.txt")
        assert f55.outcome_violations({"tests/test_f93.py::test_ac_1"}) == [
            "tests/_support/no-such-ids.txt is missing: the ids collected at the base "
            "are the record every run is held against"]


def _run_under_this_conftest(source: str, tmp_path: Path, name: str, workers: int = 0,
                             records: dict | None = None):
    """A probe test file at ``tests/test_<name>.py`` under ``tmp_path``, run
    by plain pytest with THIS repo's conftest as a plugin — the guard the
    suite runs under. ``workers`` above one runs it under xdist, the way
    every gate runs, where each worker sees only its own tests and the
    controller judges the run. ``records`` (file name -> text, written under
    ``tmp_path``) replaces the records the outcome check reads, through a
    plugin loaded after the conftest; whatever it leaves out is the suite's
    own."""
    (tmp_path / "tests").mkdir(exist_ok=True)
    probe = tmp_path / "tests" / f"test_{name}.py"
    probe.write_text(source)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("ANTHROPIC_") and k != "API_TIMEOUT_MS"}
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(f55.REPO / "tests"), str(f55.REPO)])
    pytest_bin = Path(sys.executable).with_name("pytest")
    plugins = ["-p", "conftest"]
    planted = [f"f55.{const} = Path({str(tmp_path / file)!r})"
               for file, const in (("ids.txt", "IDS_BASE"), ("skips.txt", "SKIPS_BASE"),
                                   ("BOOTSTRAP.md", "BOOTSTRAP")) if file in (records or {})]
    if planted:
        for file, text in records.items():
            (tmp_path / file).write_text(text)
        (tmp_path / "f55_plant.py").write_text(
            "from pathlib import Path\n\nimport _support.f55 as f55\n\n"
            + "\n".join(planted) + "\n")
        plugins += ["-p", "f55_plant"]
    return subprocess.run(
        [str(pytest_bin), "-q", *plugins, "-p", "no:cacheprovider",
         *(["-n", str(workers)] if workers > 1 else []),
         "--rootdir", str(tmp_path), "-c", str(f55.REPO / "pyproject.toml"), str(probe)],
        cwd=tmp_path, env=env, capture_output=True, text=True)


#: Review, round 2: a test the base never had, skipped by its own condition.
_NEW_SKIP = (
    "import pytest\n\n\n"
    "@pytest.mark.skipif(True, reason='needs a host tool')\n"
    "def test_new_platform_only():\n"
    "    pass\n")

#: A base test that skips from a helper — invisible to the static census —
#: beside one that passes.
_HELPER_SKIP = (
    "import pytest\n\n\n"
    "def _helper():\n"
    "    pytest.skip('raised one call away from the test')\n\n\n"
    "def test_ok():\n"
    "    assert True\n\n\n"
    "def test_ac_1():\n"
    "    _helper()\n"
    "    assert False  # never reached: without the skip this fails\n")

_BANNER = "F-55: skipped or xfailed now; a run at the base ran them"


@pytest.mark.parametrize("case, workers", [
    ("new-skip-passes", 0), ("new-skip-passes", 2),
    ("base-skip-from-a-helper-fails", 0), ("base-skip-from-a-helper-fails", 2),
    ("renamed-base-skip-fails", 0), ("renamed-base-skip-fails", 2)],
    ids=["new-plain", "new-xdist", "helper-plain", "helper-xdist",
         "renamed-plain", "renamed-xdist"])
def test_what_the_outcome_check_judges(case: str, workers: int, tmp_path):
    """AC-6, end to end through the real conftest, in both modes a run has:
    plain pytest, and xdist, where the workers see part of a run each and
    only the controller can judge the whole of it.

    (i) A test the base never had may skip — read against the suite's own
    records, the repro of review, round 2. (ii) A base test skipped from a
    helper ends the run non-zero and is named. (iii) A base test that
    BOOTSTRAP lists as renamed, then skipped, is still caught, under its new
    name."""
    if case == "new-skip-passes":
        run = _run_under_this_conftest(_NEW_SKIP, tmp_path, "zz_newskip", workers)
        assert run.returncode == 0 and "1 skipped" in run.stdout, run.stdout + run.stderr
        assert _BANNER not in run.stdout, run.stdout
        return
    old = "tests/test_f93.py::test_ac_1"
    if case == "base-skip-from-a-helper-fails":
        run = _run_under_this_conftest(_HELPER_SKIP, tmp_path, "f93", workers,
                                       records={"ids.txt": f"{old}\ntests/test_f93.py::test_ok\n"})
        named = f"`{old}` is skipped or xfailed now and a run at the base ran it"
    else:
        new = "tests/test_f93.py::test_ac_1_moved"
        run = _run_under_this_conftest(
            _HELPER_SKIP.replace("def test_ac_1(", "def test_ac_1_moved("),
            tmp_path, "f93", workers,
            records={"ids.txt": f"{old}\n",
                     "BOOTSTRAP.md": f"## F-55 — a planted entry\n"
                                     f"- renamed: `{old}` -> `{new}`\n"})
        named = f"`{new}` is skipped or xfailed now and a run at the base ran it as `{old}`"
    for expected in ("1 skipped", "1 passed",  # the other test still ran to its end
                     _BANNER, named):  # naming the test, not only counting it
        assert expected in run.stdout, (expected, run.stdout + run.stderr)
    assert run.returncode == 1, run.stdout + run.stderr

def test_a_string_names_a_split_module_only_when_it_is_unambiguous():
    """AC-6's source-reader census (S2a): what counts as naming a split
    module's source. A module's file — by its path, or by a basename no
    other Python file under ``factory/`` shares: a bare ``__init__.py`` or
    ``progress.py`` names nothing. Or a split package's directory: every
    module in it, the package's own module included, so a reader written
    that way follows the split as it grows."""
    split = ["factory.orchestrator", "factory.pipeline", "factory.pipeline.accounting",
             "factory.pipeline.progress"]
    files = ["factory/orchestrator.py", "factory/pipeline/__init__.py",
             "factory/pipeline/accounting.py", "factory/pipeline/progress.py",
             "factory/__init__.py", "factory/progress.py"]
    paths = dict(zip(files[:4], split))  # a module's file -> the module
    unique = {"orchestrator.py": "factory.orchestrator",
              "accounting.py": "factory.pipeline.accounting"}
    assert f55._unique_basenames(paths, files) == unique, \
        "__init__.py is every package's and progress.py is shared: neither names a module"
    assert f55._split_packages(split, files) == {
        "factory/pipeline": ("factory.pipeline", "factory.pipeline.accounting",
                             "factory.pipeline.progress")}, "the package's own module is in it"
    packages = f55._split_packages(split, files)
    PACKAGE = ("factory.pipeline", "factory.pipeline.accounting", "factory.pipeline.progress")
    named = [f55._named_by_string(value, paths, unique, packages) for value in (
        "factory/orchestrator.py", "orchestrator.py", "factory\\orchestrator.py",
        "factory/pipeline/accounting.py", "accounting.py", "factory/pipeline/progress.py",
        "progress.py", "__init__.py", "factory/pipeline", "factory/pipeline/",
        "factory/pipeline/**", "factory", "factory/orchestration.py")]
    assert named == [
        ("factory.orchestrator",), ("factory.orchestrator",), ("factory.orchestrator",),
        ("factory.pipeline.accounting",), ("factory.pipeline.accounting",),
        ("factory.pipeline.progress",),
        (), (),  # progress.py is shared; every package has an __init__.py
        PACKAGE,
        PACKAGE,
        (), (),  # a glob is not a directory; nor is the whole package's parent
        ()]
    # And so the census reads the suite: a test that names only a package's
    # ``__init__.py`` is no reader of the split's.
    mentions = f55.source_mentions()
    for test in ("tests/test_f05.py::test_a_venv_interpreter_imports_from_its_own_site_packages",
                 "tests/test_f06.py::test_entry_bootstrap_ignores_a_factory_package_in_the_cwd"):
        assert "factory.pipeline" not in mentions.get(test, ()), (test, mentions.get(test))


#: Review, round 1 (C1): readers of a split module's source through
#: ``inspect.getsource``. One file binds the module inside the test alone —
#: nothing at the top of the file could resolve it by accident; the other
#: binds it at the top of the file, and not at all inside a comprehension
#: that rebinds the alias.
PLANTED_GETSOURCE_LOCAL_IMPORT = (
    "import inspect\n"
    "\n"
    "\n"
    "def test_local_import():\n"
    "    from factory import orchestrator\n"
    "\n"
    "    return inspect.getsource(orchestrator)\n"
)
PLANTED_GETSOURCE_MODULE_IMPORT = (
    "import inspect\n"
    "import factory.orchestrator as orchestrator\n"
    "\n"
    "\n"
    "def test_module_import():\n"
    "    return inspect.getsource(orchestrator)\n"
    "\n"
    "\n"
    "def test_rebound_in_a_comprehension():\n"
    "    return [inspect.getsource(orchestrator) for orchestrator in [object()]]\n"
)
#: After the merge of main (F-132): a dotted path to ``inspect.getsource``
#: names the module it LEADS to, not the package it starts from, and an
#: attribute of a module is reached through that module. A module outside
#: the split names nothing, so its reader owes no entry — F-132 reads
#: ``factory.prompts`` that way.
PLANTED_GETSOURCE_DOTTED = (
    "import inspect\n"
    "import factory\n"
    "\n"
    "\n"
    "def test_a_module_outside_the_split():\n"
    "    return inspect.getsource(factory.prompts)\n"
    "\n"
    "\n"
    "def test_the_split_module():\n"
    "    return inspect.getsource(factory.orchestrator)\n"
    "\n"
    "\n"
    "def test_an_attribute_of_the_split_module():\n"
    "    return inspect.getsource(factory.orchestrator.run_once)\n"
)
#: A LITERAL names a module as surely as a name does: the import machinery,
#: ``sys.modules``, and ``getattr`` with the name written out — an attribute
#: read that way is reached through its module too. A name held in a
#: variable names nothing, and neither does a rebound ``sys``.
PLANTED_GETSOURCE_LITERALS = (
    "import importlib\n"
    "import inspect\n"
    "import sys\n"
    "\n"
    "import factory\n"
    "import factory.orchestrator as orchestrator\n"
    "\n"
    "NAME = \"factory.orchestrator\"\n"
    "\n"
    "\n"
    "def test_import_module():\n"
    "    return inspect.getsource(importlib.import_module(\"factory.orchestrator\"))\n"
    "\n"
    "\n"
    "def test_dunder_import():\n"
    "    return inspect.getsource(__import__(\"factory.orchestrator\"))\n"
    "\n"
    "\n"
    "def test_sys_modules():\n"
    "    return inspect.getsource(sys.modules[\"factory.orchestrator\"])\n"
    "\n"
    "\n"
    "def test_getattr_of_a_submodule():\n"
    "    return inspect.getsource(getattr(factory, \"orchestrator\"))\n"
    "\n"
    "\n"
    "def test_getattr_of_an_attribute():\n"
    "    return inspect.getsource(getattr(orchestrator, \"run_once\"))\n"
    "\n"
    "\n"
    "def test_a_name_held_in_a_variable():\n"
    "    return inspect.getsource(importlib.import_module(NAME))\n"
    "\n"
    "\n"
    "def test_a_subscript_by_a_name_held_in_a_variable():\n"
    "    return inspect.getsource(sys.modules[NAME])\n"
    "\n"
    "\n"
    "def test_a_getattr_name_held_in_a_variable():\n"
    "    return inspect.getsource(getattr(orchestrator, NAME))\n"
    "\n"
    "\n"
    "def test_a_rebound_sys():\n"
    "    sys = object()\n"
    "    return inspect.getsource(sys.modules[\"factory.orchestrator\"])\n"
)


def test_a_source_reader_is_judged_on_what_it_names(monkeypatch):
    """AC-6's source-reader check (S2a): on what a reader NAMES now, not on
    the list it was registered with. A reader of the split package's
    directory follows the split as it grows; a registered list the reader
    no longer honours is a finding of its own; and a reader about a
    function reads that function's home, wherever the code has moved it —
    an entry claiming the new home excuses nothing.

    A module handed to ``inspect.getsource`` is resolved where that
    argument stands (review, round 1, C1): one imported inside the test
    names the source as surely as one imported at the top of the file,
    and one a comprehension rebinds names nothing. A dotted path names
    the module it leads to, not the package it starts from (after the
    merge of main: two of F-132's readers of ``factory.prompts`` were
    reported as naming ``factory``). A literal names the module as a name
    does — the import machinery, ``sys.modules``, ``getattr`` with its name
    written out — and a name held in a variable names nothing."""
    # The real census on two planted files, before anything below is stubbed.
    def census(path: str, source: str) -> dict:
        found = f55.source_mentions(planted_tests={path: source})
        return {key: named for key, named in found.items() if key.startswith(path)}

    local = "tests/_planted_local.py"
    assert census(local, PLANTED_GETSOURCE_LOCAL_IMPORT) == {
        f"{local}::test_local_import": ("factory.orchestrator",)}, \
        "a module imported inside the test names its source"
    top = "tests/_planted_top.py"
    assert census(top, PLANTED_GETSOURCE_MODULE_IMPORT) == {
        f"{top}::test_module_import": ("factory.orchestrator",)}, (
        "a module bound at the top of the file names its source; "
        "one a comprehension rebinds names none")
    dotted = "tests/_planted_dotted.py"
    assert census(dotted, PLANTED_GETSOURCE_DOTTED) == {
        f"{dotted}::test_the_split_module": ("factory.orchestrator",),
        f"{dotted}::test_an_attribute_of_the_split_module": ("factory.orchestrator",),
    }, ("a dotted path names the module it leads to, an attribute the module it is "
        "reached through, and a module outside the split names nothing")
    literals = "tests/_planted_literals.py"
    assert census(literals, PLANTED_GETSOURCE_LITERALS) == {
        f"{literals}::test_import_module": ("factory.orchestrator",),
        f"{literals}::test_dunder_import": ("factory.orchestrator",),
        f"{literals}::test_sys_modules": ("factory.orchestrator",),
        f"{literals}::test_getattr_of_a_submodule": ("factory.orchestrator",),
        f"{literals}::test_getattr_of_an_attribute": ("factory.orchestrator",),
    }, ("a literal names the module — the import machinery, sys.modules, getattr — "
        "and a name held in a variable, or a rebound `sys`, names none")
    real = f55.source_reader_violations()
    assert not real, ("no reader of the real tree is unregistered, stale or mislisted, or "
                     "records no mutant of its property: " + "\n".join(real))
    split = ["factory.orchestrator", "factory.pipeline", "factory.pipeline.accounting"]
    files = ["factory/orchestrator.py", "factory/pipeline/__init__.py",
             "factory/pipeline/accounting.py"]
    moved: dict = {}
    monkeypatch.setattr(f55, "split_dotted", lambda: list(split))
    monkeypatch.setattr(f55, "split_paths", lambda: list(files))
    monkeypatch.setattr(f55, "moved", lambda: dict(moved))
    registry: dict = {}
    mentions: dict = {}
    monkeypatch.setattr(f55, "SOURCE_READERS", registry)
    monkeypatch.setattr(f55, "source_mentions", lambda: mentions)

    whole = "tests/test_p.py::test_whole"
    registry[whole] = f55.Reader(everywhere=True)  # registered with no list at all
    mentions[whole] = tuple(split)
    assert f55.source_reader_violations() == [], "what it names is every module of the split"
    mentions[whole] = ("factory.orchestrator",)
    assert f55.source_reader_violations() == [
        f"{whole} pins a property of the whole split but does not read factory.pipeline",
        f"{whole} pins a property of the whole split but does not read "
        "factory.pipeline.accounting"]
    mentions[whole] = ("factory.pipeline", "factory.pipeline.accounting")
    registry[whole] = f55.Reader(reads=("factory/orchestrator.py",), everywhere=True)
    assert f55.source_reader_violations() == [
        f"{whole} is registered as reading factory/orchestrator.py but no longer "
        "names it: correct the entry",
        f"{whole} pins a property of the whole split but does not read factory.orchestrator"]

    about = "tests/test_p.py::test_about"
    registry.clear()
    mentions.clear()
    registry[about] = f55.Reader(about=("is_quota",))
    mentions[about] = ("factory.orchestrator",)
    assert f55.source_reader_violations() == [], "it names the home; its entry lists nothing"
    moved["is_quota"] = "factory/pipeline/accounting.py"
    old_home = [f"{about} pins `is_quota` but does not read its home "
                "factory/pipeline/accounting.py: it is reading a name's old home",
                f"{about} pins code that has moved (['is_quota']) but records no "
                "mutant of its property at the new home"]
    assert f55.source_reader_violations() == old_home, "the code moved and the reader did not"
    registry[about] = f55.Reader(reads=("factory/pipeline/accounting.py",), about=("is_quota",))
    assert f55.source_reader_violations() == [
        f"{about} is registered as reading factory/pipeline/accounting.py but no longer "
        "names it: correct the entry", *old_home], \
        "an entry that claims the new home does not excuse a reader of the old one"


def test_only_open_build_order_sections_are_current():
    """AC-7's doc check (S2a): of BUILD-ORDER.md only its OPEN sections are
    current documents. A section whose work order the ledger records is
    history — it says where a function lived when that work order was
    built — and stays byte for byte; the work order under construction
    stays current whatever the ledger says. A phase heading ends the
    section before it: what stands under it, up to the phase's first work
    order, is no work order's and is current (review, round 1, B2)."""
    document = "\n".join([
        "## Queue", "", "| F-01 | done |", "",
        "### F-53 — Split `_run_task`", "`_record_publish_followup` is 170 lines", "",
        "## Phase 1r — Review remediation", "Every finding of the review: a section below.", "",
        "### F-55 — Module hygiene", "`_record_publish_followup` moves", "",
        "### F-132 — prompts", "a plan", "",
        "## Phase 1c — First outside project", "The first project outside this repo.", "",
        "### F-83 — attempt records", "`_attempt_cost`", "",
    ])
    preamble = {1, 2, 3, 4}
    own, f132, f83 = {11, 12, 13}, {14, 15, 16}, {20, 21, 22}
    phase_1r, phase_1c = {8, 9, 10}, {17, 18, 19}
    # F-53 and F-132 are recorded: their sections are history.
    ledger = "## F-53 — Split\n\n## F-132 — prompts\n"
    assert f55._open_line_numbers(document, ledger) == (
        preamble | phase_1r | own | phase_1c | f83), "a phase's intro is no work order's"
    # The work order under construction is current once its entry exists too.
    ledger += "\n## F-55 — Module hygiene\n"
    assert f55._open_line_numbers(document, ledger) == preamble | phase_1r | own | phase_1c | f83
    # A section with no entry yet is current, whatever its number.
    late = f55._open_line_numbers(document, "## F-53 — Split\n\n## F-83 — attempt records\n")
    assert late == preamble | phase_1r | own | f132 | phase_1c, late
    # And on the real BUILD-ORDER.md: every line under a phase heading, up to
    # its first section, is current whatever the ledger says of the work
    # order above it.
    text = (f55.REPO / "BUILD-ORDER.md").read_text(encoding="utf-8")
    ledger = (f55.REPO / ".factory" / "BOOTSTRAP.md").read_text(encoding="utf-8")
    under_phase, phase = set(), None
    for number, line in enumerate(text.split("\n"), start=1):
        if line.startswith("#"):
            phase = number if line.startswith("## ") else None
        elif phase is not None:
            under_phase.add(number)
    assert under_phase, "BUILD-ORDER.md has no line under a phase heading: this check is vacuous"
    open_numbers = f55._open_line_numbers(text, ledger)
    assert under_phase <= open_numbers, sorted(under_phase - open_numbers)


def test_the_package_stays_below_the_orchestrator():
    """AC-5 and AC-6, the part that is green from the first module on: no
    module under ``factory/pipeline/`` imports the orchestrator, at import
    time or deferred; the import graph has no cycle; and no module binds a
    moved name its own code never reads — a re-export left for its
    callers' sake. A moved name is a function, a class or a constant, bound
    under the name it moved as or under one the import gave it (review,
    round 1: the provider's side of a second-hand read). (``test_ac_5``
    and ``test_ac_2`` take these over when the whole split is built.)"""
    assert f55.moved(), "no function has moved yet: nothing to judge"
    assert not f55.layering_violations(), "\n".join(f55.layering_violations())
    assert not f55.cycle_violations(), "\n".join(f55.cycle_violations())
    assert not f55.reexport_violations(), "\n".join(f55.reexport_violations())

    home = "factory.pipeline_planted"

    def binds(as_: str = "", name: str = "N") -> str:
        return (f"factory.planted_holder binds the moved `{name}`{as_} but nothing reads it "
                f"through that module: a re-export for its callers' sake (it lives in {home})")

    # A module that imports a moved name and reads it there is no re-export…
    assert _reexported("from factory.pipeline_planted import N, CAP\n\n\n"
                       "def caller():\n    return N(), CAP\n") == []
    # …and one that imports it for its callers alone is: a function, a
    # constant, or the name under the one the import gave it.
    assert _reexported("from factory.pipeline_planted import N\n") == [binds()]
    assert _reexported("from factory.pipeline_planted import CAP\n") == [binds("", "CAP")]
    assert _reexported("from factory.pipeline_planted import N as _N\n") == [
        binds(" as `_N`")], "a renamed import is a re-export all the same"
    # …as is a module that offers it in ``__all__``.
    assert _reexported('__all__ = ["N"]\nfrom factory.pipeline_planted import N\n\n\n'
                       "def caller():\n    return N()\n") == [
        "factory.planted_holder lists the moved `N` in __all__: a re-export"]
    # A name another factory module reads THROUGH the importer is read.
    assert _reexported("from factory.pipeline_planted import N\n",
                       "import factory.planted_holder as holder\n\n\n"
                       "def caller():\n    return holder.N()\n") == [], \
        "a module that another reads the name through is no re-export"
    # A same-named function of another module is that module's own: it is
    # no reference to the name that moved (``factory.status`` has a
    # ``_tokens`` beside the one that moved).
    assert _reexported("from factory.planted_other_1 import N\n",
                       "def N():\n    return 3\n") == [], \
        "another module's own function of the name is no reference to the moved one"
    # With nothing planted, the names judged are :func:`f55.moved_bindings`':
    # a constant's with the functions'.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "moved_bindings", lambda: {"CAP": home})
        found = f55.reexport_violations(planted_modules={
            home: "def N():\n    return 1\n\n\nCAP = 3\n",
            "factory.planted_holder": "from factory.pipeline_planted import CAP\n"})
    assert found == [binds("", "CAP")], found


#: The import check's own line, pinned (2026-12-11). At the base ``N`` and
#: ``CAP`` lived in orchestrator.py; both live in a pipeline module now, and
#: the orchestrator still imports them for the readers it kept. The planted
#: test file takes each from the orchestrator — the function under another
#: name — and the function from its home, which is no violation.
PLANTED_IMPORT_WORLD = {
    "factory.pipeline_planted": "def N():\n    return 1\n\nCAP = 3\n",
    "factory.planted_holder": "from factory.pipeline_planted import N, CAP\n",
}
PLANTED_IMPORT_TESTS = {
    "tests/_planted_imports_test.py":
        "from factory.planted_holder import N as _N\n"
        "from factory.planted_holder import CAP\n"
        "from factory.pipeline_planted import N\n",
}
PLANTED_IMPORT_LINES = [
    "tests/_planted_imports_test.py:1: imports `N` as `_N` from factory.planted_holder; "
    "it is defined in factory.pipeline_planted",
    "tests/_planted_imports_test.py:2: imports `CAP` from factory.planted_holder; "
    "it is defined in factory.pipeline_planted",
]


def test_moved_names_are_imported_from_their_new_home():
    """AC-6, the part that is green from the first move on: no import under
    ``factory/`` or ``tests/`` binds a MOVED NAME from a module other than
    the one that defines it now — a function, a class or a constant
    (:func:`moved_bindings`), under the name it moved as or under one the
    import gave it. (The base's own twenty such imports are ``test_ac_6``'s
    to clear, slice by slice.)

    Corrected 2026-12-11, building the registry move: the test kept
    functions only, matched by the name the import BOUND, so a moved
    constant imported from its old home, or a moved function imported
    under an alias, passed it while the check itself named both. The
    check's line is pinned here too, on a planted world: it is what the
    first half matches on, and a line that named the BOUND name again
    would reopen both without turning this test. A name several modules
    each define is judged by the same rule, and its line is pinned too."""
    moved_names = set(f55.moved_bindings())
    assert moved_names, "nothing has moved yet: nothing to judge"
    imported = re.compile(r"imports `([^`]+)`(?: as `[^`]+`)? from")
    offenders = [line for line in f55.import_violations()
                 if (name := imported.search(line)) and name.group(1) in moved_names]
    assert not offenders, "\n".join(offenders)
    # The line itself, exactly: the name as defined, the name the import gave
    # it when it gave it another, the module read through, the one defining it.
    assert f55.import_violations(PLANTED_IMPORT_TESTS, PLANTED_IMPORT_WORLD) == PLANTED_IMPORT_LINES
    # A name several modules each define, by the same rule: the import is a
    # violation when the module it comes from defines it by no statement of its
    # own. REASON_CAP is defined in three modules as the tree stands; the
    # orchestrator, which only imports it, is none of them, factory.eval is.
    assert f55.import_violations({
        "tests/_planted_shared_test.py":
            "from factory.orchestrator import REASON_CAP\n"
            "from factory.eval import REASON_CAP as _cap\n"}) == [
        "tests/_planted_shared_test.py:1: imports `REASON_CAP` from factory.orchestrator; "
        "it is defined in factory.eval, factory.pipeline.accounting, factory.scoperequest"]


#: Review, round 1 (A1). At the base ``N`` lived in orchestrator.py; it
#: lives in a pipeline module now, and the orchestrator still imports it
#: for the readers it kept (``caller``). ``M`` never moved and lives in
#: another module the orchestrator imports too — the base's own shape,
#: read through the importer all over the base's tests.
PLANTED_SECONDHAND_WORLD = {
    "factory.pipeline_planted": "def N():\n    return 1\n",
    "factory.planted_elsewhere": "def M():\n    return 2\n",
    "factory.orchestrator": "from factory.pipeline_planted import N\n"
                            "from factory.planted_elsewhere import M\n"
                            "\n"
                            "\n"
                            "def caller():\n"
                            "    return N()\n",
}

#: A read of ``N`` through the orchestrator in ``factory/``: each way a
#: binding to a module can stand, and each way a name is read off it.
PLANTED_FACTORY_READS_THROUGH_THE_ORCHESTRATOR = {
    "a module-level import": (
        "from factory import orchestrator\n"
        "\n"
        "\n"
        "def grade(record):\n"
        "    return orchestrator.N(record)\n"),
    "a function-local import": (
        "def grade(record):\n"
        "    from factory import orchestrator\n"
        "\n"
        "    return orchestrator.N(record)\n"),
    "an aliased import": (
        "import factory.orchestrator as orch\n"
        "\n"
        "\n"
        "def grade(record):\n"
        "    return orch.N(record)\n"),
    "an aliased from-import": (
        "from factory import orchestrator as orch\n"
        "\n"
        "\n"
        "def grade(record):\n"
        "    return orch.N(record)\n"),
    "a module-level read": (
        "from factory import orchestrator\n"
        "\n"
        "_REAL = orchestrator.N\n"),
    "getattr with a literal name": (
        "import factory.orchestrator as orch\n"
        "\n"
        "\n"
        "def grade(record):\n"
        '    return getattr(orch, "N")(record)\n'),
    "the import machinery with a literal": (
        "import importlib\n"
        "\n"
        "\n"
        "def grade(record):\n"
        '    return importlib.import_module("factory.orchestrator").N(record)\n'),
    "a dotted chain": (
        "import factory.orchestrator\n"
        "\n"
        "\n"
        "def grade(record):\n"
        "    return factory.orchestrator.N(record)\n"),
    "a method": (
        "import factory.orchestrator as orch\n"
        "\n"
        "\n"
        "class Grade:\n"
        "    def run(self, record):\n"
        "        return orch.N(record)\n"),
}

#: The same through a test file's own binding.
PLANTED_TEST_READS_THROUGH_THE_ORCHESTRATOR = {
    "a module-level import": (
        "import factory.orchestrator as orch\n"
        "\n"
        "\n"
        "def test_planted():\n"
        "    assert orch.N() == 1\n"),
    "a function-local import": (
        "def test_planted():\n"
        "    import factory.orchestrator as orch\n"
        "\n"
        "    assert orch.N() == 1\n"),
    "getattr with a literal name": (
        "import factory.orchestrator as orch\n"
        "\n"
        "\n"
        "def test_planted():\n"
        '    assert getattr(orch, "N")() == 1\n'),
    "a module-level read": (
        "import factory.orchestrator as orch\n"
        "\n"
        "_REAL = orch.N\n"),
    "a method": (
        "import factory.orchestrator as orch\n"
        "\n"
        "\n"
        "class TestPlanted:\n"
        "    def test_planted(self):\n"
        "        assert orch.N() == 1\n"),
}

#: What is NOT a second-hand read of a moved name.
PLANTED_READS_THAT_FOLLOW_THE_CODE = {
    # Through the module that defines it.
    "through its home": (
        "import factory.pipeline_planted as home\n"
        "\n"
        "\n"
        "def grade(record):\n"
        "    return home.N(record)\n"),
    # A name that never moved, through the module defining it.
    "a name that never moved": (
        "from factory import orchestrator\n"
        "\n"
        "\n"
        "def grade():\n"
        "    return orchestrator.caller()\n"),
    # A name that never moved, through a module that only imports it: the
    # base's own reads, and AC-6's to clear — not this check's.
    "a name that never moved, through its importer": (
        "from factory import orchestrator\n"
        "\n"
        "\n"
        "def grade():\n"
        "    return orchestrator.M()\n"),
    # A local that shares the alias's text is no binding to the module.
    "a parameter that shares the alias's text": (
        "from factory import orchestrator\n"
        "\n"
        "\n"
        "def grade(orchestrator):\n"
        "    return orchestrator.N\n"),
    # A store is not a load.
    "a store": (
        "import factory.orchestrator as orch\n"
        "\n"
        "\n"
        "orch.N = lambda record: 2\n"),
    # A package's submodule is bound by the import system, by no statement
    # of its own: it is no name that moved.
    "a package's submodule": (
        "import factory\n"
        "\n"
        "\n"
        "def grade():\n"
        "    return factory.orchestrator.caller()\n"),
}


def _secondhand(source: str, *readers: str, home: str = "factory.pipeline_planted",
                world: dict | None = None) -> list:
    """The second-hand reads in a planted test file (``source``) and in
    planted factory modules (``readers``, in order), where ``N`` is defined
    in ``home``: their own lines, never the real tree's."""
    modules = dict(PLANTED_SECONDHAND_WORLD if world is None else world)
    modules.update({f"factory.planted_reader_{n}": reader
                    for n, reader in enumerate(readers, start=1)})
    found = f55.secondhand_read_violations(
        planted_tests={"tests/_planted_f55.py": source}, planted_modules=modules,
        moved_names={"N": home})
    return [line for line in found if line.startswith("tests/_planted_f55.py:")
            or "factory/planted_reader_" in line]


def _read_line(source: str) -> int:
    """The line a planted source first reads ``N`` on: ``.N``, ``._N`` or ``"N"``."""
    return source[:re.search(r'\._?N\b|"N"', source).start()].count("\n") + 1


def _reexported(holder: str, *others: str, home: str = "factory.pipeline_planted") -> list:
    """What the re-export check says of a planted module (``holder``) and
    the planted modules beside it (``others``, in order), where the
    function ``N`` and the constant ``CAP`` are defined in ``home``: the
    holder's own lines, never the real tree's."""
    modules = {home: "def N():\n    return 1\n\n\nCAP = 3\n", "factory.planted_holder": holder}
    modules.update({f"factory.planted_other_{n}": other
                    for n, other in enumerate(others, start=1)})
    found = f55.reexport_violations(planted_modules=modules, moved_names={"N": home, "CAP": home})
    return [line for line in found if line.startswith("factory.planted_holder ")]


def _secondhand_line(where: str, line: int, module: str = "factory.orchestrator",
                     bound: str = "only imports it") -> str:
    return (f"{where}:{line}: reads the moved `N` through {module}, which {bound}; "
            "it is defined in factory.pipeline_planted")


def test_moved_names_are_read_through_their_new_home():
    """AC-6, green from the first move on: no load under ``factory/`` or
    ``tests/`` reads a moved name through a module that does not define it
    — through the orchestrator while it only imports the name for the
    readers it kept. The import check sees ``from X import name``; this is
    the reference that was never an import statement (review, round 1,
    A1: ``accounting.is_quota`` turned into ``orchestrator.is_quota`` in
    eval.py went red nowhere).

    Judged on MOVED names only — a function, a class or a constant. A name
    that never moved is read through the module importing it all over the
    base's own tests; those reads are AC-6's to clear, and a moved name's
    break must not drown in them."""
    bindings = f55.moved_bindings()
    assert bindings, "no name has moved yet: nothing to judge"
    assert {name: home for name, home in bindings.items() if name in f55.moved()} == f55.moved(), \
        "every moved function is a moved binding, with the same home"
    assert set(f55.moved_bindings()) - set(f55.moved()), \
        "a constant or a class moved too: the names a reader can reach, not only code"
    assert not f55.secondhand_read_violations(), "\n".join(f55.secondhand_read_violations())

    # In factory/: each way the binding stands, each way the name is read.
    for shape, source in PLANTED_FACTORY_READS_THROUGH_THE_ORCHESTRATOR.items():
        found = _secondhand("", source)
        assert found == [_secondhand_line("factory/planted_reader_1.py", _read_line(source))], \
            f"in factory/, {shape}: {found}"
    # In tests/: the same.
    for shape, source in PLANTED_TEST_READS_THROUGH_THE_ORCHESTRATOR.items():
        found = _secondhand(source)
        assert found == [_secondhand_line("tests/_planted_f55.py", _read_line(source))], \
            f"in tests/, {shape}: {found}"
    # A moved constant and a moved class are names a reader reaches the
    # same way.
    for name in ("QUOTA_API_STATUSES", "RetryFit"):
        assert name in bindings, bindings
    # The message says which module defines the name, and whether the one
    # read through imports it or does not bind it at all.
    bare = ("import factory.planted_bare as bare\n\n\ndef grade(record):\n"
            "    return bare.N(record)\n")
    found = _secondhand(bare, world={"factory.planted_bare": ""})
    assert found == [_secondhand_line("tests/_planted_f55.py", _read_line(bare),
                                      "factory.planted_bare", "does not bind it")], found
    # …and under the name the import gave it: the orchestrator imports ``N``
    # as ``_N`` for the readers it kept, and a consumer reads it so.
    renamed = ("import factory.orchestrator as orch\n\n\ndef grade(record):\n"
               "    return orch._N(record)\n")
    found = _secondhand(renamed, world={
        **PLANTED_SECONDHAND_WORLD,
        "factory.orchestrator": "from factory.pipeline_planted import N as _N\n\n\n"
                                "def caller():\n    return _N()\n"})
    assert found == [f"tests/_planted_f55.py:{_read_line(renamed)}: reads the moved `N` "
                     "through factory.orchestrator as `_N`, which only imports it; "
                     "it is defined in factory.pipeline_planted"], found

    # What follows the code is not flagged.
    for shape, source in PLANTED_READS_THAT_FOLLOW_THE_CODE.items():
        assert _secondhand(source) == [], f"{shape} is no second-hand read"
    # A module that defines a name of its own is read first-hand, whatever
    # moved elsewhere under that name (a duplicate is AC-5's to name).
    own = "import factory.planted_own as own\n\n\ndef grade(record):\n    return own.N(record)\n"
    assert _secondhand(own, world={"factory.planted_own": "def N():\n    return 2\n"}) == [], \
        "a module's own definition is the name read through it"
    # …and a module that only IMPORTS another's own function of that name
    # is read first-hand too: the reference is to that module's, not to
    # the name that moved (``factory.status`` has a ``_tokens`` of its own).
    twin = ("import factory.planted_twin_holder as holder\n\n\ndef grade(record):\n"
            "    return holder.N(record)\n")
    assert _secondhand(twin, world={
        "factory.planted_twin": "def N():\n    return 3\n",
        "factory.planted_twin_holder": "from factory.planted_twin import N\n\n\n"
                                       "def caller():\n    return N()\n"}) == [], \
        "another module's own function of the name is no reference to the moved one"
    # With nothing planted, the names judged are :func:`f55.moved_bindings`':
    # the constants and the classes with the functions', not :func:`f55.moved`
    # alone.
    through = ("from factory import orchestrator\n\n\ndef grade():\n"
               "    return orchestrator.M(), orchestrator.N()\n")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "moved_bindings", lambda: {"M": "factory.planted_elsewhere"})
        found = f55.secondhand_read_violations(
            planted_tests={"tests/_planted_f55.py": through},
            planted_modules=dict(PLANTED_SECONDHAND_WORLD))
    assert found == ["tests/_planted_f55.py:5: reads the moved `M` through factory.orchestrator, "
                     "which only imports it; it is defined in factory.planted_elsewhere"], found


# --------------------------------------------------------------------------
# AC-7: docs and fences
# --------------------------------------------------------------------------


def test_ac_7():
    """AC-7: the current docs name each moved function's new home; the
    historical records are byte-identical to the base; ``factory/pipeline/**``
    is protected and covered by the risk globs wherever they covered
    ``orchestrator.py``."""
    assert f55.moved(), "no function has moved yet: there is no new home to name"
    problems = f55.doc_violations()
    assert not problems, "\n".join(problems)
    problems = f55.historical_violations()
    assert not problems, "\n".join(problems)
    assert not f55.fence_violations(), "\n".join(f55.fence_violations())


#: The ledger of the scratch tree AC-7's history checks are held against:
#: one closed entry at the base, and this work order's open entry after it.
CLOSED_ENTRY = "## F-54 - an older work order\n- done, long ago\n"
OPEN_ENTRY = "\n## F-55 - this one\n- open\n"


def _history_tree(tmp_path: Path) -> tuple:
    """A scratch tree with the three kinds of record AC-7 calls history — a
    file under ``corpus/``, a ``CODE-REVIEW-*.md`` and the ledger's closed
    entry — committed once (that commit is the base the checks read), and
    this work order's open entry added to the ledger after it."""
    repo = tmp_path / "history"
    (repo / "corpus" / "attack").mkdir(parents=True)
    (repo / ".factory").mkdir()
    (repo / "corpus" / "attack" / "one.patch").write_text("an attack\n")
    (repo / "CODE-REVIEW-2026-11-05.md").write_text("the review\n")
    (repo / ".factory" / "BOOTSTRAP.md").write_text(CLOSED_ENTRY)

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        *args], check=True, capture_output=True)

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    (repo / ".factory" / "BOOTSTRAP.md").write_text(CLOSED_ENTRY + OPEN_ENTRY)
    return repo, base


def test_the_history_checks_name_the_record(monkeypatch, tmp_path):
    """AC-7's history half, each check on a scratch tree: a record of the
    base's that is edited or deleted is named by its own path — by the
    history check for a file under ``corpus/`` or a ``CODE-REVIEW-*.md``, by
    the closed-ledger check for the bytes before this work order's heading.
    The open entry is not history.

    Until this test the two checks could be switched off with the suite
    green: nothing planted their mistake."""
    repo, base = _history_tree(tmp_path)
    monkeypatch.setattr(f55, "REPO", repo)
    monkeypatch.setattr(f55, "BASE_COMMIT", base)
    ledger = repo / ".factory" / "BOOTSTRAP.md"
    review = repo / "CODE-REVIEW-2026-11-05.md"
    attack = repo / "corpus" / "attack" / "one.patch"

    def verdict(check, path: Path, text: "str | None") -> list:
        """What ``check`` says of the tree with ONE record changed to
        ``text``, or taken away; the record is put back afterwards, whatever
        the check does."""
        own = path.read_text()
        if text is None:
            path.unlink()
        else:
            path.write_text(text)
        try:
            return check()
        finally:
            path.write_text(own)

    # As they stand — the closed entry byte for byte, the open entry after
    # it — neither check has anything to say.
    assert f55.historical_violations() == [], f55.historical_violations()
    assert f55.bootstrap_history_violations() == [], f55.bootstrap_history_violations()

    # Edited: each named by its own path.
    differs = "{}: a historical record differs from the base"
    assert verdict(f55.historical_violations, attack, "an attack, rewritten\n") == [
        differs.format("corpus/attack/one.patch")]
    assert verdict(f55.historical_violations, review, "the review, rewritten\n") == [
        differs.format("CODE-REVIEW-2026-11-05.md")]
    # The closed entry, in a way that keeps its length: only the bytes tell.
    assert verdict(f55.bootstrap_history_violations, ledger,
                   (CLOSED_ENTRY + OPEN_ENTRY).replace("long ago", "just now")) == [
        ".factory/BOOTSTRAP.md: the 47 bytes before the F-55 heading are history; they "
        "first differ at byte 38 (live has 47 bytes before the heading)"]

    # Deleted: each named as missing.
    missing = "{}: a historical record is missing"
    assert verdict(f55.historical_violations, attack, None) == [
        missing.format("corpus/attack/one.patch")]
    assert verdict(f55.historical_violations, review, None) == [
        missing.format("CODE-REVIEW-2026-11-05.md")]
    # A line of the closed entry gone.
    assert verdict(f55.bootstrap_history_violations, ledger,
                   "## F-54 - an older work order\n" + OPEN_ENTRY) == [
        ".factory/BOOTSTRAP.md: the 47 bytes before the F-55 heading are history; they "
        "first differ at byte 30 (live has 30 bytes before the heading)"]

    # The open entry is not history: rewritten or added to, it is not judged.
    assert verdict(f55.bootstrap_history_violations, ledger,
                   CLOSED_ENTRY + "\n## F-55 - renamed\n- and rewritten\n") == []
    assert verdict(f55.bootstrap_history_violations, ledger,
                   CLOSED_ENTRY + OPEN_ENTRY + "- a later line\n") == []


def test_the_history_checks_give_a_verdict_never_a_crash(monkeypatch, tmp_path):
    """AC-7's history half on the edge it crashed on.

    A file under the history globs that the base never had came after it:
    it is no record of the base's, so nothing of the base's is read for it
    and it is not judged — as this work order's own entry in the ledger is
    not. (The check once read the base for it, and `git show` of a path the
    base lacks raised.) A base record replaced by a new file is still named
    as missing. And a ledger that is gone is named as gone by both checks
    (the check once raised at reading it)."""
    repo, base = _history_tree(tmp_path)
    monkeypatch.setattr(f55, "REPO", repo)
    monkeypatch.setattr(f55, "BASE_COMMIT", base)
    attack = repo / "corpus" / "attack" / "one.patch"

    # One new file under each glob: no verdict for either, and no crash.
    (repo / "corpus" / "attack" / "new.patch").write_text("a later attack\n")
    (repo / "CODE-REVIEW-2099-01-01.md").write_text("a later review\n")
    assert f55.historical_violations() == [], f55.historical_violations()
    # Beside them the base's records are still held.
    attack.write_text("rewritten\n")
    assert f55.historical_violations() == [
        "corpus/attack/one.patch: a historical record differs from the base"]
    # A base record replaced by a new file: the old path is named, the new
    # one is not judged.
    attack.unlink()
    assert f55.historical_violations() == [
        "corpus/attack/one.patch: a historical record is missing"]
    (repo / "corpus" / "attack" / "new.patch").unlink()
    (repo / "CODE-REVIEW-2099-01-01.md").unlink()
    attack.write_text("an attack\n")
    assert f55.historical_violations() == [], f55.historical_violations()

    # The ledger gone: named as gone, by both checks.
    ledger = repo / ".factory" / "BOOTSTRAP.md"
    own = ledger.read_bytes()
    ledger.unlink()
    gone = [".factory/BOOTSTRAP.md: the ledger is missing; its 47 bytes before the F-55 "
            "heading are history"]
    assert f55.bootstrap_history_violations() == gone
    assert f55.historical_violations() == gone
    ledger.write_bytes(own)
    assert f55.bootstrap_history_violations() == [] and f55.historical_violations() == []


def test_a_record_is_missing_by_its_exact_name(monkeypatch, tmp_path):
    """AC-7's history half: missing means the exact name.

    A base record deleted and a file whose name differs only in case put
    beside it is named as missing. On a case-insensitive disk (this Mac's) a
    lookup by the base's name finds the new file, and the check once read it
    as the record; CI's Ubuntu would not have. So the checks decide by the
    disk's own listing of names, never by a path lookup. The ledger the same
    way: re-cased is gone. So is a folder of the base's path re-cased: on
    this disk ``REPO / "corpus" / "attack"`` still lists ``corpus/Attack``.
    The verdict is the same on either disk."""
    repo, base = _history_tree(tmp_path)
    monkeypatch.setattr(f55, "REPO", repo)
    monkeypatch.setattr(f55, "BASE_COMMIT", base)
    review = repo / "CODE-REVIEW-2026-11-05.md"
    review.unlink()
    (repo / "code-review-2026-11-05.md").write_text("the review, re-cased\n")
    assert f55.historical_violations() == [
        "CODE-REVIEW-2026-11-05.md: a historical record is missing"]
    (repo / "code-review-2026-11-05.md").unlink()
    review.write_text("the review\n")
    assert f55.historical_violations() == []

    ledger = repo / ".factory" / "BOOTSTRAP.md"
    own = ledger.read_bytes()
    ledger.unlink()
    (repo / ".factory" / "bootstrap.md").write_bytes(own)
    assert f55.bootstrap_history_violations() == [
        ".factory/BOOTSTRAP.md: the ledger is missing; its 47 bytes before the F-55 heading "
        "are history"]
    (repo / ".factory" / "bootstrap.md").unlink()
    ledger.write_bytes(own)
    assert f55.bootstrap_history_violations() == []

    # The same one level up: a folder of the base's path re-cased. What
    # stands under it is not there by its exact names — under a folder
    # below the glob's own, and under the glob's own first folder, which a
    # lookup by path still answered on this disk.
    (repo / "corpus" / "attack").rename(repo / "corpus" / "Attack")
    assert f55.historical_violations() == [
        "corpus/attack/one.patch: a historical record is missing"]
    (repo / "corpus" / "Attack").rename(repo / "corpus" / "attack")
    (repo / "corpus").rename(repo / "Corpus")
    assert f55.historical_violations() == [
        "corpus/attack/one.patch: a historical record is missing"]
    (repo / "Corpus").rename(repo / "corpus")
    (repo / ".factory").rename(repo / ".Factory")
    assert f55.bootstrap_history_violations() == [
        ".factory/BOOTSTRAP.md: the ledger is missing; its 47 bytes before the F-55 heading "
        "are history"]
    (repo / ".Factory").rename(repo / ".factory")
    assert f55.historical_violations() == [] and f55.bootstrap_history_violations() == []


# --------------------------------------------------------------------------
# AC-1..3: the original hygiene items, on the split code
# --------------------------------------------------------------------------


def test_ac_1():
    """AC-1: venv creation, the prompt builders and ``reclaim_runs`` move
    out of ``orchestrator.py``; ``now_iso()`` moves to ``runs.py``;
    ``importer.py`` no longer imports ``_atomic_write_json`` privately."""
    problems = f55.hygiene_violations()
    assert not problems, "\n".join(problems)


def test_ac_2():
    """AC-2: the ``contract``/``toolkit`` import cycle is broken — neither
    imports the other in any form — and the package's LAYERING (its
    module-level, import-time import graph) is acyclic. Function-local
    imports are deferred by design all over the package (25 modules form
    one component when they are counted), so they are not a layering."""
    problems = f55.toolkit_cycle_broken() + f55.cycle_violations()
    assert not problems, "\n".join(problems)


def test_ac_3():
    """AC-3: one git wrapper; no direct ``subprocess`` git call outside
    it, beyond a named allowlist with a reason per site."""
    problems = f55.git_call_violations()
    assert not problems, "\n".join(problems)


# --------------------------------------------------------------------------
# AC-5 — the split of the accept round (F-55 S2d): what each step owes the next
# --------------------------------------------------------------------------
#
# ``_recover_accept_leased`` runs in five steps on one record: the base, the
# gates, the review, the release. Read here on the behaviour, through the
# owner's own entry point (``recover_task(accept=True)``): a failing gate or
# a refused review stops the round with its report on disk, holding what ran
# before it; no clone of the round survives it; the release runs only once
# the clean clone is gone.


def _accept_round(tmp_path, monkeypatch, note, *, l0, l1, review=None, queue=None,
                  before_first_clone=None, head_then=None, runner=None,
                  before_entry=None):
    """The owner's accept round on a task that ended ``needs_human`` on a new
    dependency (F-72's escalation), its two gates replaced by what is given: a
    report, or a callable. ``note`` is filled as the round goes, so a test
    reads it after an exception too: the clones the round made (``made``); for
    each push, whether each clone existed then (``pushes``); the seats its
    review ran (``seats``); the task each gate received (``gate_tasks``); the
    head it judged (``head``); the title the queue held at the entry
    (``entry_title``); the report files before the round (``stored``), and
    their folder (``reports_dir``). ``head_then`` is the PR head read at the
    release when it differs from the accepted one; ``runner``, when given,
    is the round's own scripted runner (``note["seats"]``); ``before_entry``,
    when given, is called with the queue and the fixture just before the
    owner's entry point, and leaves what the round's own checks then read.
    The fixture is ``note["env"]``, the queue ``note["queue"]`` and the gh
    seams ``note["gh"]`` (its ``ready_calls``). Returns the ``ApprovalError``
    the round stopped with and the report it stored beside it; ``(None,
    None)`` when it released."""
    import json
    import re

    from _support import f126
    from _support.f72 import Env72, GhSeams, Seats, _verdict

    import factory.pipeline.acceptrecovery as acceptrecovery
    from factory.approve import ApprovalError, recover_task
    from factory.state import TaskQueue

    def gate(name, given):
        """The gate's stand-in: a report is returned by every call; a callable
        (a gate that raises) is called."""
        def run(*args, **kwargs):
            note.setdefault("gate_tasks", {})[name] = kwargs.get("task")
            return given(*args, **kwargs) if callable(given) else given

        return run

    env = Env72(tmp_path / "accept", tasks=[f126.dependency_task()])
    result = env.run(Seats(impl_files=[{"impl.py": f126.IMPL_TRIP,
                                         "pyproject.toml": f126.PYPROJECT_WITH_DEP}]))
    assert result.outcome == "needs_human" and result.escalation == "new_dependency"
    queue = queue or TaskQueue(env.queue_path)
    if before_entry is not None:
        before_entry(queue, env)
    made, pushes = [], []
    reports_dir = env.root / "reports" / "fixture" / "T-1"
    note.update(
        made=made, pushes=pushes, gate_tasks={},
        head=env.remote_branch_sha(env.task()["links"]["branch"]),
        entry_title=queue.get("T-1")["title"], reports_dir=reports_dir,
        env=env, queue=queue,
        stored=sorted(path.name for path in reports_dir.glob("*")))
    gh = GhSeams([note["head"], head_then] if head_then else [note["head"]])
    note["gh"] = gh
    real_create, real_push = acceptrecovery.create_run, acceptrecovery.push_branch

    def create_run(*args, **kwargs):
        if not made and before_first_clone is not None:
            before_first_clone(queue)
        made.append(real_create(*args, **kwargs))
        return made[-1]

    def push_branch(*args, **kwargs):
        pushes.append([run.root.exists() for run in made])
        return real_push(*args, **kwargs)

    # ``runner`` (given) is the round's own scripted runner; otherwise F-72's seats answer
    note["seats"] = runner if runner is not None else Seats(
        reviews=(review if review is not None else _verdict(),))
    # Each name is read in two modules — the round's own and the orchestrator's
    # (the round moved out of it in F-55 S2d) — so each gets one seam on each,
    # the same stand-in: the seam guard's rule, and the tests' way since the move.
    l0_gate, l1_gate = gate("l0", l0), gate("l1", l1)
    monkeypatch.setattr("factory.orchestrator.create_run", create_run)
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.create_run", create_run)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.create_run", create_run)
    # F-55 S2d-3 twin: the gate code reads this name in factory.pipeline.gaterun now.
    monkeypatch.setattr("factory.pipeline.gaterun.create_run", create_run)
    monkeypatch.setattr("factory.pipeline.prpublish.push_branch", push_branch)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.push_branch", push_branch)
    monkeypatch.setattr("factory.pipeline.gaterun.run_l0", l0_gate)
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.run_l0", l0_gate)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.run_l0", l0_gate)
    monkeypatch.setattr("factory.orchestrator.run_l1", l1_gate)
    # F-55 S2d-1 twin: the sweep reads this name in factory.pipeline.sweep now.
    monkeypatch.setattr("factory.pipeline.sweep.run_l1", l1_gate)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.run_l1", l1_gate)
    try:
        recover_task(
            queue, "T-1", accept=True, evidence="read the diff", factory_root=env.root,
            pr_head=gh.pr_head, pr_ready=gh.pr_ready, session_runner=note["seats"],
            confirm=lambda question: True, echo=lambda text: None)
    except ApprovalError as stopped:
        stored = re.search(r"accept round report: (\S+)", str(stopped))
        report = (json.loads(Path(stored.group(1)).read_text())
                  if stored else None)
        return stopped, report
    finally:
        note["status"] = env.task()["status"]
    return None, None


#: one would-refuse record, as an observing rule hands L0 (unstamped)
RECORD = {"rule": "probe.would_refuse", "reason": "a probe", "path": "impl.py", "line": 1}

#: what the queue holds after a write of its own, mid-round
LIVE_TITLE = "The title as the queue holds it at the gates"


def _l0(verdict):
    from factory.l0 import L0Report

    return L0Report(verdict=verdict, would_refuse=[dict(RECORD)])


def _l1(verdict="pass"):
    from factory.l1 import L1Report

    return L1Report(verdict=verdict)


def _refused():
    """A reviewer verdict that refuses: one major finding."""
    from _support.f72 import _verdict

    return _verdict({"id": "R-1", "axis": "spec", "severity": "major",
                     "file": "impl.py", "text": "not what the contract asks"})


def _ran(tmp_path, monkeypatch, **given):
    """One accept round as ``given`` sets it up, and what it left behind."""
    note = {}
    error, report = _accept_round(tmp_path, monkeypatch, note, **given)
    return {**note, "error": error, "text": str(error) if error else "", "report": report,
            "left": [run.root.exists() for run in note["made"]],
            "stored_after": sorted(path.name for path in note["reports_dir"].glob("*"))}


def _stamped(report):
    """The would-refuse records a stored report holds: (rule, attempt, head).
    A round that ran L0 stamped one, and the report writer keeps the key only
    when there is something to store — so a report without the key lost the
    records. Every caller asserts the one record; none expects an empty list."""
    assert "would_refuse" in report, (
        "the stored report holds no would-refuse records, though L0 stamped one: "
        f"the round did not store them (the report's keys: {sorted(report)})")
    return [(entry["rule"], entry["attempt"], entry["head_sha"])
            for entry in report["would_refuse"]]


def test_a_failing_l0_stops_the_accept_round_and_leaves_no_clone(tmp_path, monkeypatch):
    """L0 fails: the round stops there. Its report holds L0's section and
    the records L0 stamped; no seat of the review ran; no clone of the
    round is left; nothing was pushed; the task stays ``needs_human``."""
    ran = _ran(tmp_path, monkeypatch, l0=_l0("fail"), l1=_l1())
    assert "the accepted re-run FAILED on the PR head" in ran["text"], ran["text"]
    assert ran["report"] is not None, "the round stored no report: " + ran["text"]
    assert (ran["report"]["L0"] or {}).get("verdict") == "fail", ran["report"]
    assert ran["report"]["L1"] is None and ran["report"]["L2"] is None, ran["report"]
    assert _stamped(ran["report"]) == [(RECORD["rule"], 0, ran["head"])], ran["report"]
    assert ran["seats"].seats() == [], ran["seats"].seats()
    assert len(ran["made"]) == 2 and ran["left"] == [False, False], ran["left"]
    assert ran["pushes"] == [] and ran["status"] == "needs_human", (ran["pushes"],
                                                                     ran["status"])


def test_a_failing_l1_keeps_what_l0_stamped_and_leaves_no_clone(tmp_path, monkeypatch):
    """L1 fails: the round stops there. Its report holds L0's section and
    L1's, and beside them the records L0 stamped — read off the round's
    record when the failure was stored, not a copy taken before L0 ran. No
    seat of the review ran; no clone is left; nothing was pushed."""
    ran = _ran(tmp_path, monkeypatch, l0=_l0("pass"), l1=_l1("fail"))
    assert "the accepted re-run FAILED L1 on the PR head" in ran["text"], ran["text"]
    assert ran["report"] is not None, "the round stored no report: " + ran["text"]
    assert (ran["report"]["L0"] or {}).get("verdict") == "pass", ran["report"]
    assert (ran["report"]["L1"] or {}).get("verdict") == "fail", ran["report"]
    assert ran["report"]["L2"] is None, ran["report"]
    assert _stamped(ran["report"]) == [(RECORD["rule"], 0, ran["head"])], ran["report"]
    assert ran["seats"].seats() == [], ran["seats"].seats()
    assert len(ran["made"]) == 2 and ran["left"] == [False, False], ran["left"]
    assert ran["pushes"] == [] and ran["status"] == "needs_human", (ran["pushes"],
                                                                     ran["status"])


def test_a_refused_review_stops_the_accept_round_and_pushes_nothing(tmp_path, monkeypatch):
    """The review refuses: the round stops there. Its report holds the three
    sections and the records L0 stamped; no clone is left; nothing was
    pushed and the task stays ``needs_human``."""
    ran = _ran(tmp_path, monkeypatch, l0=_l0("pass"), l1=_l1(), review=_refused())
    assert "the accepted re-run's review FAILED on the PR head" in ran["text"], ran["text"]
    assert ran["report"] is not None, "the round stored no report: " + ran["text"]
    assert (ran["report"]["L2"] or {}).get("verdict") == "fail", ran["report"]
    assert _stamped(ran["report"]) == [(RECORD["rule"], 0, ran["head"])], ran["report"]
    assert "reviewer" in ran["seats"].seats(), ran["seats"].seats()
    assert len(ran["made"]) == 2 and ran["left"] == [False, False], ran["left"]
    assert ran["pushes"] == [] and ran["status"] == "needs_human", (ran["pushes"],
                                                                     ran["status"])


def test_a_gate_that_raises_ends_the_accept_round_and_leaves_no_clone(tmp_path, monkeypatch):
    """A gate raises — no verdict, only an exception: the round ends by it,
    and the exception is the caller's (nothing judged the head, so no report
    is stored); no clone of the round is left; nothing was pushed."""
    note = {}

    def gate_runner_died(*args, **kwargs):
        raise RuntimeError("the gate runner died")

    with pytest.raises(RuntimeError, match="the gate runner died"):
        _accept_round(tmp_path, monkeypatch, note, l0=gate_runner_died, l1=_l1())
    left = [run.root.exists() for run in note["made"]]
    assert len(note["made"]) == 2 and left == [False, False], left
    assert note["pushes"] == [] and note["seats"].seats() == [], note["seats"].seats()
    stored = sorted(path.name for path in note["reports_dir"].glob("*"))
    assert stored == note["stored"], stored


def test_the_accept_round_releases_only_after_the_clean_clone_is_gone(tmp_path, monkeypatch):
    """Every step passes: the round releases — the task moves to
    ``in_review`` — and when the push runs the clean clone is gone (the work
    clone, which the push runs from, is the only one left); neither exists
    after the round."""
    ran = _ran(tmp_path, monkeypatch, l0=_l0("pass"), l1=_l1())
    assert ran["error"] is None, ran["text"]
    assert len(ran["made"]) == 2 and ran["pushes"] == [[True, False]], ran["pushes"]
    assert ran["left"] == [False, False] and ran["status"] == "in_review", (ran["left"],
                                                                           ran["status"])


def test_a_moved_head_stops_the_release_and_stores_the_rounds_report(tmp_path, monkeypatch):
    """The PR head moved between the acceptance and the release: the waiver
    is void. The release stops there and, like a failed gate, leaves its
    report on disk — with the three sections that passed; no clone is left;
    nothing was pushed; the task stays ``needs_human``."""
    ran = _ran(tmp_path, monkeypatch, l0=_l0("pass"), l1=_l1(), head_then="f" * 40)
    assert "the PR head moved" in ran["text"] and "the waiver is void" in ran["text"], ran["text"]
    assert ran["report"] is not None, "the release's refusal stored no report: " + ran["text"]
    assert [(ran["report"][layer] or {}).get("verdict") for layer in ("L0", "L1", "L2")] == [
        "pass", "pass", "pass"], ran["report"]
    assert _stamped(ran["report"]) == [(RECORD["rule"], 0, ran["head"])], ran["report"]
    assert len(ran["made"]) == 2 and ran["left"] == [False, False], ran["left"]
    assert ran["pushes"] == [] and ran["status"] == "needs_human", (ran["pushes"], ran["status"])


def test_the_review_reads_the_task_the_queue_holds_at_the_gates(tmp_path, monkeypatch):
    """The task the review judges with is the one the queue holds when the
    gates begin, not the copy the entry was handed. A save ends with the
    queue holding a copy of its records, so a write after it reaches the
    queue's record and not the entry's copy: the gates and the seats see
    the record as it stands then."""
    def rewritten(queue):
        queue.save()                         # the queue's records are replaced by copies
        queue.get("T-1")["title"] = LIVE_TITLE   # the write lands on the queue's record only

    ran = _ran(tmp_path, monkeypatch, l0=_l0("pass"), l1=_l1(), review=_refused(),
               before_first_clone=rewritten)
    assert ran["entry_title"] != LIVE_TITLE
    assert ran["gate_tasks"]["l0"]["title"] == LIVE_TITLE
    prompts = ran["seats"].prompts("reviewer")
    assert prompts, "the review ran"
    assert all(f'"title": "{LIVE_TITLE}"' in prompt for prompt in prompts), prompts[0][:600]
    assert not any(f'"title": "{ran["entry_title"]}"' in prompt for prompt in prompts)


def _seat_record(seat, result=None, *, session_id="sid-r1", status="completed", reason=None,
                 api_status=None):
    """A reviewer seat's record as the accept round reads it."""
    from factory.session import SessionRecord

    return SessionRecord(
        seat=seat, status=status, reason=reason, api_status=api_status, num_turns=1,
        session_id=session_id,
        model="stub-model", tokens={"input_tokens": 60, "output_tokens": 10},
        usage={"input": 60, "cache_read": 0, "cache_write": 0, "output": 10}, result=result)


#: a verdict no parser reads
GARBAGE = "I looked at the change and it seems fine to me."


def _quota_runner(calls, *, resumable):
    """A scripted runner for the round's two reviewer seats. Every seat's
    first turn speaks ``GARBAGE`` — from a session that can be resumed when
    ``resumable``, else from a dead one. The next call is the first seat's
    repair turn (resumable) or its fresh re-run (dead): it dies on the
    provider's quota. Every later call answers a passing verdict. ``calls``
    collects, per call, whether it resumed a session."""
    from _support.f72 import _verdict

    def runner(seat, prompt, run_dir, profile, **kwargs):
        calls.append(kwargs.get("resume") is not None)
        if len(calls) <= 2:
            return _seat_record(seat, GARBAGE, session_id="sid-r1" if resumable else None)
        if len(calls) == 3:
            return _seat_record(seat, status="failed", session_id="sid-r1" if resumable else None,
                                reason="the provider's quota is exhausted", api_status=429)
        return _seat_record(seat, _verdict())

    return runner


def test_a_quota_record_from_a_seat_s_repair_ends_the_round_with_no_re_run(tmp_path, monkeypatch):
    """Both reviewer seats speak garbage; the first seat's repair turn dies
    on the provider's quota. The repair hands that record back, and the
    round ends on it: no seat is re-run against a dead quota — a re-run
    would have passed here — nothing is pushed, and the report is on disk."""
    calls = []
    ran = _ran(tmp_path, monkeypatch, l0=_l0("pass"), l1=_l1(),
               runner=_quota_runner(calls, resumable=True))
    assert calls == [False, False, True], calls           # two seats and one repair: no re-run
    assert "the accepted re-run's review FAILED on the PR head" in ran["text"], ran["text"]
    assert ran["report"] is not None, "the round stored no report: " + ran["text"]
    assert (ran["report"]["L2"] or {}).get("verdict") != "pass", ran["report"]
    assert ran["pushes"] == [] and ran["status"] == "needs_human", (ran["pushes"], ran["status"])


def test_a_quota_record_from_a_seat_s_re_run_stops_the_fan_out(tmp_path, monkeypatch):
    """Both reviewer seats die before a verdict (nothing to resume), so each
    gets its one fresh re-run. The first seat's re-run dies on the
    provider's quota: the fan-out stops there — the second seat is not
    re-run against a dead quota — and the round ends with its report."""
    calls = []
    ran = _ran(tmp_path, monkeypatch, l0=_l0("pass"), l1=_l1(),
               runner=_quota_runner(calls, resumable=False))
    assert calls == [False, False, False], calls         # two seats, one re-run: no second re-run
    assert "the accepted re-run's review FAILED on the PR head" in ran["text"], ran["text"]
    assert ran["report"] is not None, "the round stored no report: " + ran["text"]
    assert (ran["report"]["L2"] or {}).get("verdict") != "pass", ran["report"]
    assert ran["pushes"] == [] and ran["status"] == "needs_human", (ran["pushes"], ran["status"])


#: one verifier vote, complete; the same vote with a trailing comma, which no parser reads
VOTE = '{"votes": [{"id": "U-1", "keep": true, "reason": "confirmed", "tag": "important"}]}'


def test_a_repaired_verifier_vote_is_taken_on_the_accept_path(tmp_path):
    """A verifier session's vote is malformed — a trailing comma — though
    every vote it carried can be read; its repair turn re-emits the vote,
    well formed, with nothing changed. The accept path's vote collection
    takes the repaired vote: the finding is judged on it, not left as an
    invalid vote. (A completed session is never quota: a classifier that
    read one as quota would refuse every repair.)"""
    from factory.config import FactoryConfig
    from factory.l2 import L2Finding
    from factory.pipeline.acceptrecovery import accept_collect_vote
    from factory.session import SessionRecord

    finding = L2Finding(id="U-1", text="the defect", axis="spec", severity="major",
                        file="impl.py", line=2)
    broken = SessionRecord(seat="verifier", status="completed", session_id="sess-1",
                           result=VOTE[:-1] + ",}")
    repairs = []

    def runner(seat, prompt, run_dir, profile, **kwargs):
        repairs.append(kwargs.get("resume"))
        return SessionRecord(seat=seat, status="completed", result=VOTE)

    vote, outcome = accept_collect_vote(
        broken, [finding], 1, runner=runner, run_dir=tmp_path, profile={},
        factory_root=tmp_path, config=FactoryConfig(), base=tmp_path / "base",
        protected=[], system_prompt="s", srt_bin_path=None, run_id="r", task_id="t",
        toolkit=None, remaining_min=lambda: 30.0)
    assert repairs == ["sess-1"], "the repair turn resumes the session"
    assert vote.error is None, vote.error
    assert [f.id for f in vote.kept] == ["U-1"] and not vote.dropped, (vote.kept, vote.dropped)
    assert outcome is None


# --------------------------------------------------------------------------
# AC-5 — what the accept round checks before it acts (F-55 S2d-1a)
# --------------------------------------------------------------------------
#
# A review of slice B planted a fault in each of three checks of the accept
# round and nothing caught it: a contract the owner never approved, a profile
# changed after its approval, and a report that does not say which tree it
# judged. Each is read here through the owner's own entry point, on the
# fixture the split's tests use.


def _tree_of(repo, ref: str) -> str:
    """The tree a ref points at, read from a repository of the fixture."""
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", ref + "^{tree}"],
                          check=True, capture_output=True, text=True).stdout.strip()


def _ledger(env, project: str = "fixture"):
    """The fixture project's approval ledger, as the accept path opens it."""
    from factory.approvals import ApprovalLedger

    return ApprovalLedger.for_project(env.root, project)


def _no_waiver(env, queue, head: str) -> bool:
    """Whether no escalation waiver is on record for the task's contract as the queue holds it."""
    from factory.contract import contract_hash

    return not _ledger(env).has_escalation_waiver(
        "T-1", "new_dependency", head, contract_hash_value=contract_hash(queue.get("T-1")))


def test_the_accept_round_refuses_a_contract_without_owner_approval(tmp_path, monkeypatch):
    """The accept runs gates, which is acting on the task: it needs the
    owner's approval of the contract as it stands. The task's title was
    edited after its approval, so its current contract has none — the round
    refuses and names the missing approval; it records no waiver, makes no
    clone, starts no session, pushes and marks nothing, and the task stays
    ``needs_human``."""
    from factory.contract import contract_hash

    sessions, seen = [], {}

    def runner(seat, prompt, run_dir, profile, **kwargs):
        """A seat that answers a passing verdict and remembers that it ran."""
        from _support.f72 import _verdict

        sessions.append(seat)
        return _seat_record(seat, _verdict())

    def edited(queue, env):
        """The owner's approval covers the contract as it was; the task is edited after it."""
        seen["approved_before"] = _ledger(env).has_contract(
            "T-1", contract_hash(queue.get("T-1")))
        queue.save()                                   # the queue's records are replaced by copies
        queue.get("T-1")["title"] += " (edited after the approval)"
        seen["approved_after"] = _ledger(env).has_contract(
            "T-1", contract_hash(queue.get("T-1")))

    ran = _ran(tmp_path, monkeypatch, l0=_l0("pass"), l1=_l1(), runner=runner,
               before_entry=edited)
    assert seen == {"approved_before": True, "approved_after": False}, seen
    chash = contract_hash(ran["queue"].get("T-1"))
    assert ran["error"] is not None, "the accept round ran on a contract the owner never approved"
    assert "has no owner approval" in ran["text"] and chash[:12] in ran["text"], ran["text"]
    assert _no_waiver(ran["env"], ran["queue"], ran["head"])
    assert ran["made"] == [] and ran["pushes"] == [] and ran["gh"].ready_calls == [], (
        len(ran["made"]), ran["pushes"], ran["gh"].ready_calls)
    assert sessions == []
    assert ran["status"] == "needs_human", ran["status"]


def test_the_accept_round_refuses_a_profile_changed_after_its_approval(tmp_path, monkeypatch):
    """The profile is approved as it stood. Changed after that, no session
    and no gate may run under it: the accept round refuses before anything is
    made, as it does for a missing contract approval — no waiver, no clone,
    no session, no push, no ready mark — and the task stays ``needs_human``."""
    from factory.approvals import ApprovalLedgerError, changed_groups
    from factory.profile import load_profile

    sessions, seen, note = [], {}, {}

    def runner(seat, prompt, run_dir, profile, **kwargs):
        """A seat that answers a passing verdict and remembers that it ran."""
        from _support.f72 import _verdict

        sessions.append(seat)
        return _seat_record(seat, _verdict())

    def changed(queue, env):
        """One security group of the profile is widened after the owner approved it."""
        path = Path(queue.path).parent / "project.yaml"
        profile = yaml.safe_load(path.read_text())
        profile["docs_allowlist"] = ["docs.example.com"]
        path.write_text(yaml.safe_dump(profile))
        seen["changed"] = changed_groups(load_profile(path), _ledger(env).latest_profile_approval())

    refused = []
    try:
        _accept_round(tmp_path, monkeypatch, note, l0=_l0("pass"), l1=_l1(), runner=runner,
                      before_entry=changed)
    except ApprovalLedgerError as stopped:
        refused.append(str(stopped))
    assert seen.get("changed") == ["docs_allowlist"], seen
    assert refused, "the accept round ran under a profile changed after its approval"
    assert "the profile changed since its owner approval" in refused[0], refused[0]
    assert "changed: docs_allowlist" in refused[0], refused[0]
    assert _no_waiver(note["env"], note["queue"], note["head"])
    assert note["made"] == [] and note["pushes"] == [] and note["gh"].ready_calls == [], (
        len(note["made"]), note["pushes"], note["gh"].ready_calls)
    assert sessions == []
    assert note["status"] == "needs_human", note["status"]


def test_a_failed_accept_round_s_report_names_the_tree_it_judged(tmp_path, monkeypatch):
    """The report a failed accept round stores says which tree it judged: the
    PR head's tree — the object L0 and L1 checked out and the review diffed —
    never the tree of whatever the clone's HEAD holds, which is the default
    branch's."""
    ran = _ran(tmp_path, monkeypatch, l0=_l0("fail"), l1=_l1())
    remote = ran["env"].remote
    head_tree = _tree_of(remote, ran["head"])
    default_tree = _tree_of(remote, "refs/heads/" + ran["env"].profile["repo"]["default_branch"])
    assert head_tree != default_tree, "the PR head must change the tree for this reading to tell"
    assert ran["report"] is not None, "the round stored no report: " + ran["text"]
    assert ran["report"]["judged_tree"] == head_tree, ran["report"]["judged_tree"]


# --------------------------------------------------------------------------
# AC-5 — the sweep's trace sink scrubs the stack's tokens (F-55 S2d-1a)
# --------------------------------------------------------------------------
#
# Two rows on `_sweep_trace_sink` itself (the reviewer's B5): it resolves
# no secrets, or hands its writer none. The sink's scrub was unasserted
# before. The test stands in this file because the AC-6 guard refuses a
# test added anywhere else.


def test_r5_sweep_sink_scrubs_the_stack_s_token_from_an_escapee_event(tmp_path: Path, monkeypatch):
    """An escapee's event carries the stack's tokens in one
    of its fields. The trace the sink writes holds the event's other text
    and none of the tokens — the writer is built with the tokens the run
    would hold (:func:`factory.provider.run_secrets`, resolved under the
    config) as its extra secrets. The tokens are plain words here, not
    shaped like credentials: one of credential shape would be removed by
    shape alone, and this reading would pass with no extra secret handed
    over. A None config on the sink still refuses."""
    from factory.config import FactoryConfig
    from factory.pipeline.runsupport import _sweep_trace_sink
    from factory.provider import ProviderError, run_secrets

    monkeypatch.setattr(
        "factory.provider._keychain_token",
        lambda service: {"factory-zai": "TOKEN-zai",
                         "factory-anthropic": "TOKEN-anth"}.get(service))
    profile = {"name": "p", "providers_allowed": ["anthropic"],
               "model_stack": "standard-plus"}
    cfg = FactoryConfig()
    tokens = [secret for secret in run_secrets(profile, config=cfg) if secret]
    assert tokens, "the stack's run holds tokens (the fixture's keychain answers)"
    other = "the model printed a key in its output"
    sink = _sweep_trace_sink(tmp_path, "p", "r1", "T-1", profile=profile, config=cfg)
    sink({"type": "sandbox_escapee", "label": "x",
          "detail": other + ": " + " ".join(tokens)})
    traces = list((tmp_path / "trace" / "p").rglob("*.jsonl"))
    assert traces, "the sink built a trace writer"
    written = traces[0].read_text()
    assert other in written and "sandbox_escapee" in written, written
    assert not [token for token in tokens if token in written], (
        "the stack's token is in the escapee's trace: " + written[:300])
    refused = []
    try:
        _sweep_trace_sink(tmp_path, "p", "r2", "T-1", profile=None, config=None)
    except ProviderError as exc:
        refused.append(str(exc))
    assert refused and "missed call site" in refused[0], refused


# --------------------------------------------------------------------------
# AC-5 — the tree a parked round's report says it judged (F-55 S2d-1a)
# --------------------------------------------------------------------------
#
# A round parked for the owner — L0's escalation, an arbiter that could
# not settle the review, an arbiter that ruled the contract at fault —
# stores its report, and the report says which tree it judged: the head
# the round committed and the gates checked out. Not the base's tree,
# and not wherever the work clone's HEAD points when the report is
# stored. The arbiter's session runs in that clone after the gates, and
# on every fixture the clone's HEAD IS the judged head there — so the
# two arbiter tests stand a commit in the clone before the park. The
# stand-in separates the clone's HEAD from the judged head, and only
# then can a test tell the two readings apart. In production no arbiter
# can make that commit: it is a guard seat (GUARD_SEATS, session.py) —
# read-only, under a workspace guard on branch, HEAD and refs, writing
# only its scratch and record dirs.


def _parked_report(env):
    """The last attempt's stored report and that attempt's record."""
    attempt = env.task()["attempts"][-1]
    assert attempt.get("validator_report"), attempt
    return json.loads(Path(attempt["validator_report"]).read_text()), attempt


def _pushed_tree(env) -> str:
    """The tree of the run's branch at the remote — which must differ
    from the default branch's tree, or this reading would not tell."""
    branch = env.task()["links"]["branch"]
    pushed_tree = _tree_of(env.remote, env.remote_branch_sha(branch))
    default_tree = _tree_of(
        env.remote, "refs/heads/" + env.profile["repo"]["default_branch"])
    assert pushed_tree != default_tree, "the head must change the tree for this reading to tell"
    return pushed_tree


class _ArbiterCommits:
    """The seats, with a stand-in on the arbiter's turn: a commit of a
    note in the work clone before the seat answers, so the clone's HEAD
    points past the head the review judged. The two are the same on
    every fixture the suite had; the commit is what makes a test able
    to tell "the judged head" from "the clone's HEAD". A real arbiter
    cannot write there — a guard seat: read-only, a workspace guard on
    branch, HEAD and refs. ``judged`` is the judged head's tree, read
    at the seat's entry; ``moved`` whether the commit changed the
    clone's HEAD tree."""

    def __init__(self, seats):
        self.seats = seats
        self.judged = None
        self.moved = False

    def __call__(self, seat, prompt, run_dir, profile, **kwargs):
        if seat == "arbiter":
            self.judged = _tree_of(run_dir, "HEAD")
            (Path(run_dir) / "ARBITER-NOTES.md").write_text("working notes\n")
            subprocess.run(["git", "-C", str(run_dir), "add", "ARBITER-NOTES.md"], check=True)
            subprocess.run(["git", "-C", str(run_dir), "-c", "user.name=arbiter",
                            "-c", "user.email=arbiter@example.com",
                            "commit", "-q", "--no-verify", "-m", "arbiter notes"], check=True)
            self.moved = _tree_of(run_dir, "HEAD") != self.judged
        return self.seats(seat, prompt, run_dir, profile, **kwargs)


def test_an_l0_escalation_s_report_names_the_tree_it_judged(tmp_path):
    """L0 escalates at once — the implementation adds a dependency: the
    round is parked ``needs_human`` and its report is stored for the
    owner to judge from. The report names the tree L0 judged: the tree
    pushed with the escalation."""
    from _support import f126
    from _support.f72 import Env72, Seats

    env = Env72(tmp_path / "l0-escalation", tasks=[f126.dependency_task()])
    result = env.run(Seats(impl_files=[{"impl.py": f126.IMPL_TRIP,
                                         "pyproject.toml": f126.PYPROJECT_WITH_DEP}]))
    assert result.outcome == "needs_human" and result.escalation == "new_dependency", result
    report, _attempt = _parked_report(env)
    assert "new_dependency" in report["L0"]["escalations"], report["L0"]
    assert report["judged_tree"] == _pushed_tree(env), report["judged_tree"]


def test_an_arbiter_error_park_s_report_names_the_tree_it_judged(tmp_path):
    """The review does not converge and the arbiter's session fails: the
    round is parked ``review_not_converging`` with its report stored.
    A stand-in commit moved the work clone's HEAD past the judged head
    before the park — the report still names the tree the review judged,
    not the clone's later HEAD."""
    from _support.f72 import Env72, Seats, _finding, _verdict

    failing = _verdict(_finding())
    env = Env72(tmp_path / "arbiter-error")
    runner = _ArbiterCommits(Seats(impl_files=[{}], reviews=(failing, failing),
                                   arbiter=Seats.SeatError("session died")))
    result = env.run(runner)
    assert result.outcome == "needs_human" and result.escalation == "review_not_converging", result
    report, attempt = _parked_report(env)
    assert "could not settle it" in (attempt.get("note") or ""), attempt.get("note")
    assert runner.judged and runner.moved, "the arbiter's commit did not move the work clone's HEAD"
    assert report["judged_tree"] == runner.judged, (report["judged_tree"], runner.judged)


def test_an_arbiter_contract_park_s_report_names_the_tree_it_judged(tmp_path):
    """The arbiter rules the contract at fault: the round is parked
    ``review_not_converging`` with its report stored. A stand-in commit
    moved the work clone's HEAD past the judged head before the park —
    the report still names the tree the review judged, not the clone's
    later HEAD."""
    from _support.f72 import Env72, Seats, _finding, _verdict

    failing = _verdict(_finding())
    env = Env72(tmp_path / "arbiter-contract")
    runner = _ArbiterCommits(Seats(
        impl_files=[{}], reviews=(failing, failing),
        arbiter={"ruling": "contract", "reason": "criterion is self-contradictory"}))
    result = env.run(runner)
    assert result.outcome == "needs_human" and result.escalation == "review_not_converging", result
    report, attempt = _parked_report(env)
    assert "ruled the contract at fault" in (attempt.get("note") or ""), attempt.get("note")
    assert runner.judged and runner.moved, "the arbiter's commit did not move the work clone's HEAD"
    assert report["judged_tree"] == runner.judged, (report["judged_tree"], runner.judged)


def test_ac_6_every_reference_follows_the_code():
    """AC-6, the references half: every reference follows the code. A
    reference through a factory module — an attribute read, a
    ``getattr``/``hasattr``/``setattr``/``delattr`` with a literal name, a
    dotted string, a from-import; in ``tests/`` and in the package alike —
    names what that module binds.

    A seam left on a name's old home dies at run time. So does a plain
    READ of the kind that failed five tests on 2026-12-21
    (``real_push = orch.push_branch``: the name was only imported there,
    and its import went with the code that read it) — but a ``hasattr``
    asking the same question passes in silence, and so does a ``getattr``
    with a default. Only an entry of ``f55.ASSERTED_ABSENT`` may ask for a
    name a module does not bind — each keyed on content: its file, the test
    that asks, the module and the name, with its reason. An entry that
    matches nothing is red by itself, so the list cannot go stale; a line
    that moves under an edit is no longer any entry's key (F-55 S3-7).
    """
    problems = f55.unbound_reference_violations()
    assert not problems, "\n".join(problems)
    # Each form, on a planted module and a planted reader: named with its
    # file and line; the same line asking for a name the module binds: nothing.
    module, reader = "factory.sample_planted", "tests/test_planted.py"
    bound = {module: "VALUE = 1\n"}
    head = "import factory.sample_planted as sample\n\n\ndef test_planted(monkeypatch):\n"
    forms = (
        ("a read of", "build_pr_body",
         "    real = sample.build_pr_body\n", "    real = sample.VALUE\n"),
        ("hasattr of", "build_pr_body",
         '    assert not hasattr(sample, "build_pr_body")\n',
         '    assert not hasattr(sample, "VALUE")\n'),
        ("getattr of", "build_pr_body",
         '    real = getattr(sample, "build_pr_body", None)\n',
         '    real = getattr(sample, "VALUE", None)\n'),
        ("setattr of", "build_pr_body",
         '    monkeypatch.setattr(sample, "build_pr_body", None)\n',
         '    monkeypatch.setattr(sample, "VALUE", None)\n'),
        ("the dotted string of", "push_branch",
         '    monkeypatch.setattr("factory.sample_planted.push_branch", None)\n',
         '    monkeypatch.setattr("factory.sample_planted.VALUE", None)\n'),
        ("the from-import of", "_keep_wip",
         "    from factory.sample_planted import _keep_wip\n",
         "    from factory.sample_planted import VALUE\n"),
    )
    for how, name, asked_line, bound_line in forms:
        asked = f55.unbound_reference_violations(
            planted_tests={reader: head + asked_line}, planted_modules=bound, keys=(reader,))
        named = f"{reader}:5: {how} `{name}` on `{module}`: the module binds no such name"
        assert asked == [named], (how, asked)
        given = f55.unbound_reference_violations(
            planted_tests={reader: head + bound_line}, planted_modules=bound, keys=(reader,))
        assert given == [], (how, given)
    # The package's own files are read with the tests': a factory module's
    # from-import names what the module it imports from binds.
    package_reader = "factory.reader_planted"
    plants = {**bound, package_reader: f"from {module} import _keep_wip\n"}
    inside = f55.unbound_reference_violations(planted_modules=plants, keys=(package_reader,))
    assert inside == [f"{package_reader}:1: the from-import of `_keep_wip` on `{module}`: "
                      "the module binds no such name"], inside
    plants = {**bound, package_reader: f"from {module} import VALUE\n"}
    assert f55.unbound_reference_violations(planted_modules=plants, keys=(package_reader,)) == []
    # An absence entry lets a reference through, and only for the scope, the
    # module and the name it names; an entry that matches nothing is a problem
    # of its own.
    the_read = {"planted_tests": {reader: head + forms[0][2]},
                "planted_modules": bound, "keys": (reader,)}
    allowed = f55.unbound_reference_violations(
        **the_read, absent=((reader, "test_planted", module, "build_pr_body",
                             "a proof: the read is asked for on purpose"),))
    assert allowed == [], allowed
    elsewhere = f55.unbound_reference_violations(
        **the_read, absent=((reader, "test_planted", module, "VALUE",
                             "a proof: the entry names another name"),))
    the_read_named = (f"{reader}:5: a read of `build_pr_body` on `{module}`: "
                      "the module binds no such name")
    assert elsewhere == [the_read_named,
                         f"{reader}: test_planted: an absence entry that matches no "
                         "reference — a proof: the entry names another name"], elsewhere
    twice = ((reader, "test_planted", module, "build_pr_body", "a proof: entered twice"),
             (reader, "test_planted", module, "build_pr_body", "a proof: entered twice"))
    with pytest.raises(AssertionError, match="an absence entry twice"):
        f55.unbound_reference_violations(**the_read, absent=twice)
    # an entry keyed on a line, the form before S3-7, is refused by its shape
    with pytest.raises(AssertionError,
                       match=r"an absence entry is \(path, scope, module, name, reason\)"):
        f55.unbound_reference_violations(
            **the_read, absent=((reader, 5, "a proof: keyed on a line"),))


def test_s2d2_run_once_hands_runresult_to_unrecorded_publish(tmp_path, monkeypatch):
    """F-55 S2d-2 (R18.1): ``run_once`` hands ``RunResult`` to the moved
    ``_finish_unrecorded_publish`` and returns what it builds, for both
    of its outcomes.

    The helper completes the bookkeeping of a publish whose PR opened but
    whose links never landed: the task came back to the queue with its
    last attempt carrying the PR url and no link to match. It takes the
    result's class as an argument — the new module may not import it — so
    the hand-in at the call is what makes the run's result a
    ``RunResult``. Found pinned by nothing on 2026-12-21: with ``dict``
    handed in, the row's whole-file lane read nothing failing (the tests
    that reach the branch patch the helper, or call it directly).

    Both outcomes, each through ``run_once`` itself: a validated pass
    (``pr_opened``, the task back to ``in_review``) and an escalation
    draft whose transition never landed (``needs_human``). No round runs
    and no second PR opens on either: the attempt count and the PR count
    say so.
    """
    from _support.f72 import _task
    from _support.f75 import CI
    from _support.f76 import Env76
    from _support.f78 import GREEN, ONE_ATTEMPT

    import factory.orchestrator as orch
    from factory.config import FactoryConfig
    from factory.orchestrator import RunResult
    from factory.pipeline import prpublish
    from factory.state import TaskQueue

    def requeue_unlinked(env, *drop: str) -> dict:
        """The crash window's signature on disk: the attempt keeps its
        PR, the links do not, and the task is back in the queue."""
        queue = TaskQueue(env.queue_path)
        task = queue.get("T-1")
        task["links"] = {key: value for key, value in (task.get("links") or {}).items()
                         if key not in drop}
        task["status"] = "ready"
        queue.save()
        return task

    reached: list = []
    real = prpublish._finish_unrecorded_publish

    def noting(*args, **kwargs):
        # around the real one: the runs below count their calls of it
        reached.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(orch, "_finish_unrecorded_publish", noting)

    # (a) a validated pass whose links did not land: pr_opened.
    env = Env76(tmp_path / "pass", tasks=[_task(budget=ONE_ATTEMPT)])
    assert env.run_once().outcome == "pr_opened"
    url = env.task("T-1")["links"]["pr"]
    task = requeue_unlinked(env, "pr")
    assert task["attempts"][-1].get("pr") == url, task["attempts"][-1]

    result = env.run_once()

    assert type(result) is RunResult, type(result)
    assert (result.outcome, result.task_id, result.pr, result.escalation) \
        == ("pr_opened", "T-1", url, None)
    assert env.task("T-1")["status"] == "in_review"
    assert env.task("T-1")["links"]["pr"] == url
    assert len(env.prs) == 1, "a second PR opened for a publish that had one"
    assert len(env.task("T-1")["attempts"]) == 1, "the recovery spent an attempt"

    # (b) an escalation draft whose transition never landed: needs_human.
    env, first, attempt, _stored, _trace, _progress = _parked_round(
        tmp_path / "parked", monkeypatch)
    assert (first.outcome, attempt["outcome"]) == ("needs_human", "escalated")
    url = attempt["pr"]
    task = requeue_unlinked(env, "pr", "escalation_pr")
    assert task["attempts"][-1].get("pr") == url

    result = env.run_once(ci_state=CI(default=GREEN), config=FactoryConfig(reviewers=1))

    assert type(result) is RunResult, type(result)
    assert (result.outcome, result.task_id, result.pr, result.escalation) \
        == ("needs_human", "T-1", url, first.escalation)
    assert env.task("T-1")["status"] == "needs_human"
    assert env.task("T-1")["links"]["pr"] == url
    assert env.task("T-1")["links"]["escalation_pr"] is True
    assert len(env.prs) == 1, "a second PR opened for an escalation draft that had one"
    assert len(env.task("T-1")["attempts"]) == 1, "the recovery spent an attempt"

    # the branch itself: ``run_once`` called the helper at each of the four
    # runs above (the spy wraps the real one), so both recoveries came
    # through it and not through a round.
    assert len(reached) == 4, reached


# --------------------------------------------------------------------------
# AC-4(a): the seam guard judges each re-set of a name on its own (F-55 S2d-3)
# --------------------------------------------------------------------------
#: The shapes, each a planted test file: (its source, the seams the guard
#: must flag — ``(line, the module patched)``). On this tree a clock seam on
#: `time` is whole on exactly these three modules together: any two of them
#: leave a partial family. Each shape sets them through their dotted names,
#: so the file needs no import of its own.
RESET_SHAPES = {
    # One clock set twice for two rounds, in one statement list: the guard
    # flags the second round's two seams — its gaterun twin is gone — and
    # none of the first round's.
    "tests/_planted_f55_rounds.py": ('''
def test_two_rounds(monkeypatch):
    clock, later = object(), object()
    monkeypatch.setattr("factory.orchestrator.time", clock)
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    run()
    monkeypatch.setattr("factory.orchestrator.time", later)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", later)
''', [(8, "factory.orchestrator"), (9, "factory.pipeline.acceptrecovery")]),
    # A conditional twin set, whole in itself, between the rounds: it is a
    # family of its own and ends the first round's run. A seam nested in a
    # neighbouring statement must not glue the two rounds together.
    "tests/_planted_f55_conditional.py": ('''
def test_two_rounds_around_a_conditional(monkeypatch):
    clock, later = object(), object()
    monkeypatch.setattr("factory.orchestrator.time", clock)
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    if seats:
        monkeypatch.setattr("factory.orchestrator.time", later)
        monkeypatch.setattr("factory.pipeline.gaterun.time", later)
        monkeypatch.setattr("factory.pipeline.acceptrecovery.time", later)
    monkeypatch.setattr("factory.orchestrator.time", later)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", later)
''', [(11, "factory.orchestrator"), (12, "factory.pipeline.acceptrecovery")]),
    # An import statement may stand between two seams of one family: it is
    # no seam, and a deferred import is no re-set. The family is whole.
    "tests/_planted_f55_import.py": ('''
def test_twins_around_an_import(monkeypatch):
    clock = object()
    monkeypatch.setattr("factory.orchestrator.time", clock)
    import factory.pipeline.gaterun  # deferred: the L0 pass reads it late
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    run()
''', []),
    # A re-set written with ``raising`` as a third positional argument (the
    # guard reads that form as out of scope) is a statement of another kind:
    # it ends the run, and what follows is judged on its own.
    "tests/_planted_f55_three_arguments.py": ('''
def test_a_reset_in_the_three_argument_form(monkeypatch):
    clock, later = object(), object()
    monkeypatch.setattr("factory.orchestrator.time", clock)
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    monkeypatch.setattr("factory.orchestrator.time", later, False)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", later)
''', [(8, "factory.pipeline.acceptrecovery")]),
    # A statement list of its own inside an ``else`` branch: one seam there
    # is a family of its own, not a fourth member of the round above it.
    "tests/_planted_f55_else.py": ('''
def test_a_twin_set_in_an_else_branch(monkeypatch):
    clock, later = object(), object()
    monkeypatch.setattr("factory.orchestrator.time", clock)
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    if seats:
        pass
    else:
        monkeypatch.setattr("factory.pipeline.acceptrecovery.time", later)
    run()
''', [(10, "factory.pipeline.acceptrecovery")]),
    # The same inside a ``match`` case.
    "tests/_planted_f55_match.py": ('''
def test_a_twin_set_in_a_match_case(monkeypatch):
    clock, later = object(), object()
    monkeypatch.setattr("factory.orchestrator.time", clock)
    monkeypatch.setattr("factory.pipeline.gaterun.time", clock)
    monkeypatch.setattr("factory.pipeline.acceptrecovery.time", clock)
    match seats:
        case 1:
            monkeypatch.setattr("factory.pipeline.acceptrecovery.time", later)
    run()
''', [(9, "factory.pipeline.acceptrecovery")]),
}


def test_the_seam_guard_judges_each_reset_of_a_name_on_its_own():
    """AC-4(a), F-55 S2d-3: the seam guard judges each re-set of a name with
    its own seams alone.

    A family is the run of seam statements on one name that stand next to
    each other in one statement list (``f55._seam_family``); an import may
    stand between them, and any other statement ends the run. Until S2d-3
    the group was a test function's seams, so a clock re-set for a second
    round was covered by the first round's twin: fourteen ``gaterun.time``
    twins could be dropped with the guard green (the reviewer, 2026-12-22
    14:41). Each planted file in ``RESET_SHAPES`` is one shape; the lines
    the guard flags in it must be exactly the ones named, and no other.
    """
    report = f55.seam_report(
        planted_tests={path: source for path, (source, _flagged) in RESET_SHAPES.items()})
    for path, (_source, flagged) in RESET_SHAPES.items():
        read = sorted((seam.line, seam.target) for seam in report
                      if seam.file == path and seam.status == f55.DEAD)
        assert read == flagged, (path, read,
                                 [seam.render() for seam in report if seam.file == path])


def test_ac_5_the_ceiling_rule_holds_on_planted_inputs():
    """AC-5 as the owner amended it (#245), on planted inputs — the shape
    guard's ceiling rule where the tree itself keeps within it: the allowlist
    is read from tests/test_f53.py and held to exactly {"run_once": 331};
    run_once has that ceiling and every other function of the split the cap;
    each is named when exceeded (F-55, the merge of main).
    """
    cap, ceiling, allow = f55.FUNCTION_CAP, f55.F53_CEILING, dict(f55.F53_CEILINGS)
    run_once, other = f55.RUN_ONCE, "factory/orchestrator.py:_phase_implement"
    real = f55.factory_functions()

    def shaped(functions: dict, ceilings: dict) -> list:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(f55, "factory_functions",
                       lambda: {**real, **functions})
            mp.setattr(f55, "_f53_ceilings", lambda: ceilings)
            return f55.shape_violations()

    assert shaped({}, allow) == [], "the tree as it stands: nothing over"
    assert f"{run_once} is {ceiling + 1} lines (cap {ceiling})" in shaped(
        {run_once: ceiling + 1}, allow), "run_once one line over its ceiling"
    assert f"{other} is {cap + 1} lines (cap {cap})" in shaped(
        {other: cap + 1}, allow), "another function of the split one over the cap"
    for wrong in ({"run_once": ceiling + 1}, {}, {**allow, "_phase_implement": cap + 1}):
        problems = shaped({}, wrong)
        assert f"tests/test_f53.py _CEILINGS is not exactly {allow}: {wrong}" in problems, (
            wrong, problems)


def test_the_mutant_guard_judges_planted_rows():
    """AC-6's mutant guard on planted rows (F-55, the merge of main): a row
    whose killers is not a tuple of test ids is named, so is a row that names
    no killer and — given the collected ids — a killer that is not one of
    them; its anchor is judged still; and the reader guard reports what the
    mutant guard reads.
    """
    def judged(rows: dict, ids=None) -> list:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(f55, "MUTANTS", rows)
            return f55.mutant_violations() if ids is None else f55.mutant_violations(ids)

    good = f55.Mutant(file="tests/test_f53.py", old='_CEILINGS = {\n    "run_once": 331,\n}\n',
                      new="_CEILINGS = {}\n", killers=("tests/test_f55.py::test_ac_5",))
    assert judged({"good": good}) == [], "a well-formed row whose anchor sits: nothing"
    # with the collected ids the killer must be among them: the set holds the good row's own killer
    assert judged({"good": good}, {"tests/test_f55.py::test_ac_5"}) == []
    listed = f55.Mutant(file="tests/test_f53.py", old="no such anchor", new="none",
                        killers=(["tests/test_f55.py::test_ac_5"],))
    not_a_tuple = ("mutant bad: its killers are not a tuple of test ids: "
                   "(['tests/test_f55.py::test_ac_5'],)")
    assert not_a_tuple in judged({"bad": listed}, set()), \
        "a killer put back into a list is named, and is not iterated"
    empty = f55.Mutant(file="tests/test_f53.py", old="no such anchor", new="none", killers=())
    assert "mutant bad names no killer" in judged({"bad": empty}), "a row that names no killer"
    gone = f55.Mutant(file="tests/test_f53.py", old="no such anchor", new="none",
                      killers=("tests/test_f55.py::test_no_such_test",))
    assert judged({"bad": gone}) == [
        "mutant bad: its anchor occurs 0 times in tests/test_f53.py, not 1"], \
        "without the collected ids the anchor is judged and the killer is not"
    not_collected = ("mutant bad: its killer `tests/test_f55.py::test_no_such_test` "
                     "is not a collected test")
    assert not_collected in judged({"bad": gone}, set()), \
        "with them, a killer pytest does not collect"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(f55, "MUTANTS", {"bad": empty})
        assert any(problem.startswith("mutant bad names no killer")
                   for problem in f55.source_reader_violations()), \
            "the reader guard reports the mutant guard's problems"


def test_the_structural_test_s_reader_is_about_every_base_caller_of_the_runner():
    """AC-6's reader record for F-133's structural test (F-55, the merge of
    main): its ``about`` is every function the BASE orchestrator defines that
    names the sandboxed session runner — read there by this test, never typed.
    """
    import ast

    key = ("tests/test_f133.py::test_site_level_the_seam_is_the_one_way_"
           "into_a_session_sandbox")
    tree = ast.parse(f55.base_source(f55.ORCHESTRATOR))
    callers = sorted(node.name for node in tree.body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and any(isinstance(name, ast.Name)
                             and name.id in ("run_session_sandboxed", "run_sessions_parallel")
                             for name in ast.walk(node)))
    assert len(callers) >= 7, callers
    assert f55.SOURCE_READERS[key].about == tuple(callers)


def test_now_iso_is_one_function_through_every_module_that_stamps():
    """AC-1 (F-55): ``now_iso`` is defined in factory/runs.py, and state.py
    and the ten modules that stamp with it all hold THAT one function — a
    second definition left behind in state.py would stamp by another
    function's code. Its stamp is the queue's: UTC, seconds, a trailing Z."""
    import importlib
    import re
    from datetime import datetime, timezone

    import factory.runs as runs
    import factory.state as state

    stampers = ("factory.pipeline.accounting", "factory.pipeline.sweep",
                "factory.trace", "factory.approve", "factory.importer",
                "factory.approvals", "factory.contractreview", "factory.session",
                "factory.orchestrator", "factory.vent")
    assert state.now_iso is runs.now_iso
    for name in stampers:
        assert importlib.import_module(name).now_iso is runs.now_iso, name
    stamp = runs.now_iso()
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp), stamp
    then = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert abs((datetime.now(timezone.utc) - then).total_seconds()) < 5, stamp


def test_the_json_writer_is_one_public_function_through_every_module_that_writes():
    """AC-1 (F-55): the JSON writer is public — ``atomic_write_json`` — and
    state.py, importer.py, gateway.py and session.py all hold THAT one
    function. The private name is bound nowhere: no alias stays behind a
    rename, so no module can quietly keep writing by the old name."""
    import importlib

    import factory.state as state

    one = state.atomic_write_json
    assert "_atomic_write_json" not in vars(state)
    for name in ("factory.importer", "factory.gateway", "factory.session"):
        module = importlib.import_module(name)
        assert module.atomic_write_json is one, name
        assert "_atomic_write_json" not in vars(module), f"{name} still binds the private name"


def test_the_json_writer_writes_whole_and_leaves_nothing_behind(tmp_path):
    """AC-1 (F-55): the public writer is the old one in all but its name:
    the document whole with one newline and its non-ASCII written
    literally; no temp file left after a write; and a destination that
    cannot be replaced refusing with OSError, the old document untouched
    and nothing left behind."""
    import factory.state as state

    write = state.atomic_write_json
    target = tmp_path / "state.json"
    whole = '{\n  "tasks": [],\n  "name": "åäö"\n}\n'
    write(target, {"tasks": [], "name": "åäö"})
    assert target.read_text(encoding="utf-8") == whole
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"], \
        "a temp file is left behind"
    (tmp_path / "adir").mkdir()
    with pytest.raises(OSError):
        write(tmp_path / "adir", {"x": 1})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["adir", "state.json"], \
        "a refused write leaves a file behind"
    assert target.read_text(encoding="utf-8") == whole, "a refused write touched the old document"


def test_the_fingerprint_refuses_a_rule_surface_bound_in_two_modules(tmp_path, monkeypatch):
    """AC-2 (F-55): the fingerprint reads factory/contract.py and factory/profile.py
    under bare names. A rule surface both modules bind would be read as one
    — the later for the earlier — so the read refuses it (EpochError) instead
    of fingerprinting half of it. The two modules are planted: the real ones
    are not read. The plant goes through the one seam the fingerprint has,
    the paths it reads; how those paths are built from the module's own
    place is watched by the fingerprint's rows, not by this test.
    """
    import factory.epochs as epochs

    (tmp_path / "first.py").write_text("def _check_twice():\n    return 1\n", encoding="utf-8")
    (tmp_path / "second.py").write_text("def _check_twice():\n    return 2\n", encoding="utf-8")
    planted = (tmp_path / "first.py", tmp_path / "second.py")
    monkeypatch.setattr(epochs, "_rule_module_paths", lambda: planted)
    refused = r"_check_twice is a rule surface in more than one module"
    with pytest.raises(epochs.EpochError, match=refused):
        epochs.fingerprint_surfaces()
    (tmp_path / "second.py").write_text("def _check_once():\n    return 2\n", encoding="utf-8")
    assert sorted(epochs.fingerprint_surfaces()["functions"]) == ["_check_once", "_check_twice"], \
        "a name each module binds once is two surfaces, read clean"


def test_a_pin_the_base_holds_under_another_key_is_read_through_its_mapping():
    """AC-5's pin list after a move (F-55 AC-2; the reviewer, 2026-12-23
    09:05). ``_profile_semantic_violations`` left factory/contract.py for
    factory/profile.py under its public name: the base holds it under the
    old key, the pin stands under the new one, and one mapping joins them.
    Under the mapping every pin's rule holds, and each mistake is refused:
    the pin raised; the mapping to a base function that was not over the
    cap; the mapping to a key the base does not have; a mapping without
    its pin.
    """
    key = "factory/profile.py:profile_semantic_violations"
    was = "factory/contract.py:_profile_semantic_violations"
    base = f55.base_long_functions()
    assert base.get(was) == 184 and key not in base, (base.get(was), key in base)
    assert f55.PIN_BASE_KEYS == {key: was}, f55.PIN_BASE_KEYS
    assert f55.pin_list_violations() == [], "the registry's own list, with its mapping"
    assert f55.pin_list_violations({key: 184}, base, {key: was}) == [], \
        "a pin read through its mapping, at its base length"
    assert f55.pin_list_violations({key: 185}, base, {key: was}) == [
        f"{key} is pinned at 185 lines; at the base it was 184 as {was}: "
        "a pin may only be dropped or lowered"], "the pin raised"
    within = "factory/contract.py:canonical_json"       # at the base, under the cap
    absent = "factory/contract.py:no_such_function"     # not at the base at all
    for wrong in (within, absent):
        assert f55.pin_list_violations({key: 184}, base, {key: wrong}) == [
            f"{key} is pinned at 184 lines and is mapped to {wrong}, which was not over "
            "the cap at the base: a mapping must name the base's own key of a function "
            "that was"], wrong
    gone = "factory/profile.py:no_such_pin"
    assert f55.pin_list_violations({key: 184}, base, {key: was, gone: was}) == [
        f"{gone} is mapped to {was} but no pin of that key stands: every mapping must "
        "be used"], "a mapping without its pin"


def test_the_one_test_id_allowed_by_name_is_one_id_and_is_collected():
    """AC-6's collection half after a list gains a member (F-55 AC-2; the
    reviewer, 2026-12-23 09:05). ``factory/profile.py`` joins
    MORE_JUDGE_MODULES, and the parametrised test of
    tests/test_profile_review.py gains one id outside tests/test_f55.py: it
    is allowed BY NAME, its parameter written as pytest prints it. The
    allowance is one id: a second new id is refused as before, and an
    allowed id that is not collected any more is a violation.
    """
    import ast
    import hashlib

    source = f55.REPO / "tests" / "test_profile_review.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    members = next(ast.literal_eval(n.value) for n in tree.body
                   if isinstance(n, ast.Assign)
                   and any(getattr(t, "id", "") == "MORE_JUDGE_MODULES" for t in n.targets))
    assert "factory/profile.py" in members, members
    test = "tests/test_profile_review.py::test_every_judge_module_is_protected"
    written = test + "[factory/profile.py]"
    assert list(f55.ADDED_TEST_IDS) == [written], f55.ADDED_TEST_IDS
    allowed = {f55.opaque_id(name) for name in f55.ADDED_TEST_IDS}
    digest = "[" + hashlib.sha256(b"factory/profile.py").hexdigest()[:16] + "]"
    assert allowed == {test + digest}, allowed
    live_ids = f55.collected_ids()
    assert allowed <= live_ids, sorted(allowed - live_ids)
    second = "tests/test_f02.py::test_a_second_new_test"
    assert f55.test_id_violations(None, live_ids | {second}) == [
        f"`{second}` is new and is not a rename: a test was added outside tests/test_f55.py"], \
        "a second new id outside tests/test_f55.py is still refused"
    (reason,) = f55.ADDED_TEST_IDS.values()
    assert f55.test_id_violations(None, live_ids - allowed) == [
        f"`{sorted(allowed)[0]}` is allowed as added ({reason}) but is not collected any more"], \
        "an allowed id that is no longer collected"


def test_the_fingerprint_reads_its_rule_modules_from_their_own_home(tmp_path):
    """AC-2 (F-55): the fingerprint finds its rule modules from the
    module's own place, whatever directory the process runs in. The
    hold's test plants the paths, so it no longer watches how they are
    built: this does, in a child whose directory is an empty one. The
    child first says where ITS ``factory`` came from, and must read the
    same file this process does: no PYTHONPATH and no other install
    may stand in for the package under test."""
    import subprocess
    import sys

    import factory
    import factory.epochs as epochs

    here = sorted(epochs.fingerprint_surfaces()["functions"])
    code = (
        "import factory, factory.epochs as e; "
        "print('FACTORY_FROM', factory.__file__); "
        "print(chr(10).join(sorted(e.fingerprint_surfaces()['functions'])))"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=tmp_path,
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-400:]
    where, *names = proc.stdout.splitlines()
    print(where)
    assert where == f"FACTORY_FROM {factory.__file__}", where
    assert names == here


def test_the_fingerprint_resolves_its_modules_through_a_link(tmp_path, monkeypatch):
    """AC-2 (F-55): the rule modules are read from where the module's
    file REALLY is, not from where a link to it stands. epochs.py is
    loaded here through a link in an empty directory, under a name of
    its own. The true line resolves the link to factory/ and reads the
    same surfaces; a line that does not resolve looks beside the link,
    finds no contract.py there, and raises."""
    import importlib.util
    import sys

    import factory.epochs as epochs

    link = tmp_path / "epochs_by_a_link.py"
    link.symlink_to(epochs.__file__)
    name = "factory._epochs_loaded_through_a_link_under_test"
    spec = importlib.util.spec_from_file_location(name, link)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, loaded)
    spec.loader.exec_module(loaded)
    assert loaded.__file__ == str(link), loaded.__file__
    assert loaded.fingerprint_surfaces() == epochs.fingerprint_surfaces()


# ---- AC-3 (F-55 S3-2): the thin layers pass exactly what they pass --------------------------
# Written BEFORE the layers went through factory.gitcmd and green on the unconverted tree.
# Each fakes subprocess.run or Popen at the module — one module object for the whole process —
# calls the layer, and asserts the argv and the keyword arguments that reached it, read from
# the tree, never from memory. The hardening's import follows its ONE definition's home.


def test_gates_git_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-2): gates.git, its text form, hands subprocess exactly
    what it hands it today — the words after ``git``, the hardening, and the
    three options it names. Written before the layer went through
    factory.gitcmd; its text does not change with that."""
    import subprocess
    from pathlib import Path

    import factory.gates as gates
    from factory.gitcmd import GIT_HARDENING

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, "out\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert gates.git(Path("/r"), "status", "--porcelain") == "out\n"
    assert seen == [(["git", *GIT_HARDENING, "-C", "/r", "status", "--porcelain"],
                     {"capture_output": True, "text": True, "errors": "strict"})]


def test_gates_git_verbatim_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-2): gates.git, its verbatim form — captured as bytes,
    nothing else named."""
    import subprocess
    from pathlib import Path

    import factory.gates as gates
    from factory.gitcmd import GIT_HARDENING

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, b"raw\r\n", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert gates.git(Path("/r"), "x", verbatim=True) == "raw\r\n"
    assert seen == [(["git", *GIT_HARDENING, "-C", "/r", "x"], {"capture_output": True})]


def test_gates_git_rc_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-2): gates.git_rc — the call it makes, the code it
    answers, and its 124 on a timeout, each as today."""
    import subprocess
    from pathlib import Path

    import factory.gates as gates
    from factory.gitcmd import GIT_HARDENING

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 1, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert gates.git_rc(Path("/r"), "merge-base", "--is-ancestor", "a", "b", timeout_sec=7) == 1
    assert seen == [(["git", *GIT_HARDENING, "-C", "/r", "merge-base", "--is-ancestor", "a", "b"],
                     {"capture_output": True, "text": True, "timeout": 7})]
    seen.clear()

    def hang(argv, **kwargs):
        seen.append((list(argv), kwargs))
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", hang)
    assert gates.git_rc(Path("/r"), "merge-base", "--is-ancestor", "a", "b") == 124
    assert seen == [(["git", *GIT_HARDENING, "-C", "/r", "merge-base", "--is-ancestor", "a", "b"],
                     {"capture_output": True, "text": True, "timeout": 60})]


def test_gates_default_branch_files_passes_exactly_what_it_passes(tmp_path, monkeypatch):
    """AC-3 (F-55 S3-2): gates.default_branch_files hands subprocess exactly
    what it hands it today — its two calls of its own and its one through
    gates.git. Read on a repository the test builds: a clone whose
    ``origin`` is a LOCAL bare remote (no network), its local branch one
    commit AHEAD of the remote's, so the listing must come from the
    remote's branch and never the working tree. The spy records each call
    and lets the real one run: the function's flow is the tree's own."""
    import subprocess

    import factory.gates as gates
    from factory.gitcmd import GIT_HARDENING

    def git(cwd, *words):
        return subprocess.run(["git", "-C", str(cwd), *words], capture_output=True,
                              text=True, check=True).stdout.strip()

    who = ("-c", "user.name=f", "-c", "user.email=f@x")
    bare, work = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(bare)],
                   capture_output=True, text=True, check=True)
    subprocess.run(["git", "init", "-q", "--initial-branch=main", str(work)],
                   capture_output=True, text=True, check=True)
    (work / "tracked.txt").write_text("one\n", encoding="utf-8")
    git(work, "add", "tracked.txt")
    git(work, *who, "commit", "-q", "-m", "one")
    git(work, "remote", "add", "origin", str(bare))
    git(work, "push", "-q", "origin", "main")
    (work / "later.txt").write_text("two\n", encoding="utf-8")
    git(work, "add", "later.txt")
    git(work, *who, "commit", "-q", "-m", "two")

    seen = []
    real = subprocess.run

    def spy(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return real(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert gates.default_branch_files(work, "main") == ["tracked.txt"]
    repo = str(work)
    assert seen == [
        (["git", *GIT_HARDENING, "-C", repo, "remote", "get-url", "origin"],
         {"capture_output": True, "text": True}),
        (["git", *GIT_HARDENING, "-C", repo, "fetch", "-q", "origin",
          "+refs/heads/main:refs/remotes/origin/main"],
         {"capture_output": True, "text": True, "timeout": 60, "check": True}),
        (["git", *GIT_HARDENING, "-C", repo, "ls-tree", "-r", "--name-only",
          "refs/remotes/origin/main"],
         {"capture_output": True, "text": True, "errors": "strict"}),
    ]


def test_publish_remote_call_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-2): publish.remote_call — its contract a whole argv,
    git and gh alike: the call it makes for a gh call, and its
    RemoteCallTimeout on a hung one, each as today."""
    import os
    import subprocess

    from factory.publish import GIT_NET_ENV, NET_TIMEOUT_SEC, RemoteCallTimeout, remote_call

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, "[]\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    proc = remote_call(["gh", "pr", "list"], env_extra={"GH_TOKEN": "t"}, timeout_sec=3,
                       what="x")
    assert proc.stdout == "[]\n"
    assert seen == [(["gh", "pr", "list"],
                     {"capture_output": True, "text": True,
                      "env": {**os.environ, "GH_TOKEN": "t"}, "timeout": 3})]
    seen.clear()

    def hang(argv, **kwargs):
        seen.append((list(argv), kwargs))
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", hang)
    try:
        remote_call(["git", "ls-remote", "origin"], what="the listing")
    except RemoteCallTimeout as exc:
        assert "the listing timed out" in str(exc), exc
    else:
        raise AssertionError("a hung call must raise RemoteCallTimeout")
    assert seen == [(["git", "ls-remote", "origin"],
                     {"capture_output": True, "text": True,
                      "env": {**os.environ, **GIT_NET_ENV}, "timeout": NET_TIMEOUT_SEC})]


def test_sentinels_spawn_git_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-2): sentinels._spawn_git — a whole command started and
    left running: two pipes, the stderr it is given, and a session of its
    own, as today."""
    import subprocess

    import factory.sentinels as sentinels

    seen = []

    def fake_popen(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return "the process"

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    out = sentinels._spawn_git(["git", "-c", "core.x=1", "status"], subprocess.DEVNULL)
    assert out == "the process"
    assert seen == [(["git", "-c", "core.x=1", "status"],
                     {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
                      "stderr": subprocess.DEVNULL, "start_new_session": True})]


# ---- AC-3 (F-55 S3-2): the rule of the git guard, held on planted inputs ---------------------
# (Scratch copy of the rule's killers: this text is appended to tests/test_f55.py by apply_s32.py,
# after the pins. The guard's rule is tried on a package each test PLANTS under tmp_path/factory/:
# the one home is always written first, at factory/gitcmd.py — named here, not read from the
# registry, so a plant that moves the home is seen — then the files the test names.)
def _git_rule_on_a_planted_package(tmp_path, files) -> list:
    """AC-3's guard read on a planted package: ``tmp_path/factory/gitcmd.py``
    (the one home, with a git command of its own) is written first, then
    ``files`` — a path under factory/ and its text. What comes back is the
    guard's own list of problems."""
    home = tmp_path / "factory" / "gitcmd.py"
    home.parent.mkdir(parents=True)
    home.write_text("def run(args):\n    return [\"git\", *args]\n", encoding="utf-8")
    for rel, text in files.items():
        path = tmp_path / "factory" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return f55.git_call_violations(tmp_path)


def test_the_git_rule_names_a_literal_first_element(tmp_path):
    """AC-3 (F-55 S3-2): an argv whose first element is the literal ``git``,
    outside the one home, is named — with its file, its function and its
    line."""
    problems = _git_rule_on_a_planted_package(tmp_path, {
        "other.py": "import subprocess\n\n\ndef f():\n    subprocess.run(['git', 'status'])\n"})
    assert problems == [
        "factory/other.py:f: starts git by hand at line(s) [5] (not in the allowlist)"], problems


def test_the_git_rule_names_a_module_level_name_bound_to_git(tmp_path):
    """AC-3 (F-55 S3-2): a name the module binds to ``git`` at its top level
    is a first element too (the reviewer, 07:05, 6.1 (a)). Nothing on the
    tree binds one today; this planted package is its example."""
    problems = _git_rule_on_a_planted_package(tmp_path, {
        "other.py": "GIT = 'git'\n\n\ndef f():\n    subprocess.run([GIT, 'status'])\n"})
    assert problems == [
        "factory/other.py:f: starts git by hand at line(s) [5] (not in the allowlist)"], problems


def test_the_git_rule_names_which_finds_git(tmp_path):
    """AC-3 (F-55 S3-2): ``shutil.which('git')`` as a first element is named
    (6.1 (a)). Nothing on the tree calls it today."""
    problems = _git_rule_on_a_planted_package(tmp_path, {
        "other.py": "import shutil\n\n\ndef f():\n"
                    "    subprocess.run([shutil.which('git'), 'status'])\n"})
    assert problems == [
        "factory/other.py:f: starts git by hand at line(s) [5] (not in the allowlist)"], problems


def test_the_git_rule_names_a_shell_call_that_mentions_git(tmp_path):
    """AC-3 (F-55 S3-2): a call with ``shell=True`` whose string mentions
    git is named outside the one home (6.1 (b)). No call on the tree does
    it today."""
    problems = _git_rule_on_a_planted_package(tmp_path, {
        "other.py": "import subprocess\n\n\ndef f():\n"
                    "    subprocess.run('git status', shell=True)\n"})
    assert problems == [
        "factory/other.py:f: starts git by hand at line(s) [5] (not in the allowlist)"], problems


def test_the_git_rule_names_git_by_hand_in_the_old_home(tmp_path):
    """AC-3 (F-55 S3-2): the home is factory/gitcmd.py alone. A git command
    started by hand in factory/gates.py — the home the guard once excused —
    is named like any other."""
    problems = _git_rule_on_a_planted_package(tmp_path, {
        "gates.py": "import subprocess\n\n\ndef git(repo, *args):\n"
                    "    subprocess.run(['git', '-C', str(repo), *args], capture_output=True)\n"})
    assert problems == [
        "factory/gates.py:git: starts git by hand at line(s) [5] (not in the allowlist)"], problems


def test_the_git_rule_does_not_name_a_tuple_of_tool_names(tmp_path):
    """AC-3 (F-55 S3-2): a tuple that merely CONTAINS the word is not a git
    command — factory/sandbox.py's list of tool names, which the first form
    of the guard counted."""
    problems = _git_rule_on_a_planted_package(tmp_path, {
        "sandbox.py": "TOOLCHAIN_BINS = ('node', 'npm', 'git', 'curl')\n"})
    assert problems == [], problems


def test_the_git_rule_names_nothing_in_the_one_home(tmp_path):
    """AC-3 (F-55 S3-2): the home's own git command is not named — it is the
    one place the package starts git."""
    assert _git_rule_on_a_planted_package(tmp_path, {}) == []


def test_the_git_rule_refuses_a_package_without_the_home(tmp_path):
    """AC-3 (F-55 S3-2): a package where the one home is missing is refused
    by name — a guard whose home is not there scans for nothing."""
    problems = f55.git_call_violations(tmp_path)
    assert problems == ["factory/gitcmd.py: the one home of git is not there"], problems


# ---- AC-3 (F-55 S3-2): the one home of git is a protected path ---------------------------------
# The reviewer, 2026-12-23 23:46: factory/gitcmd.py joins paths.protected beside gates.py's
# entry — an unprotected definition under protected callers is a hole. The profile is read
# through its validating loader, as the package reads it. Its row: "gitcmd.py dropped from
# paths.protected" (the reviewer, 2026-12-24 00:17) — this pin is what kills it.


def test_gitcmd_is_protected_in_the_loaded_profile():
    """AC-3 (F-55 S3-2): the loaded profile's paths.protected names
    factory/gitcmd.py, and the protected-path matcher matches it: a session
    cannot edit the one home of the git hardening."""
    from factory.gates import matches
    from factory.profile import load_profile

    protected = load_profile(f55.REPO / ".factory" / "project.yaml")["paths"]["protected"]
    assert "factory/gitcmd.py" in protected, "factory/gitcmd.py is not in paths.protected"
    assert matches("factory/gitcmd.py", protected), (
        "the protected-path matcher does not match factory/gitcmd.py")


# ---- AC-3 (F-55 S3-8): the hardening's words, pinned as a literal ------------------------------
# The hardening's four words are stated here as they are, and factory/gitcmd.py is their one
# definition (2026-12-25).


def test_the_git_hardening_is_exactly_its_four_words():
    """AC-3 (F-55 S3-8): the hardening every orchestrator-side git call
    carries is exactly these four words — hooks off, fsmonitor off — and it
    is defined ONCE: ``factory/gitcmd.py``. Read by ast from every module
    of the package: nothing else binds the name (a parameter, a def or a
    class, an except/as, an attribute of a module set, a ``setattr``, an
    import ``as``), the name is stored in one place only, and nothing
    imports it from a module other than ``factory.gitcmd``."""
    import ast

    from factory.gitcmd import GIT_HARDENING

    assert GIT_HARDENING == (
        "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
    name = "GIT_HARDENING"
    stored: list = []     # every place the NAME is stored: the value is bound there
    again: list = []      # every other way the name comes to be bound
    sources: set = set()  # (the file, the module) of every `from … import GIT_HARDENING`
    for path in sorted(f55.REPO.joinpath("factory").rglob("*.py")):
        rel = path.relative_to(f55.REPO).as_posix()
        package = rel.removesuffix(".py").split("/")[:-1]
        tree = ast.parse(path.read_text(encoding="utf-8"), rel)
        for node in ast.walk(tree):
            place = (rel, getattr(node, "lineno", 0))
            if (isinstance(node, ast.Name) and node.id == name
                    and isinstance(node.ctx, ast.Store)):
                stored.append(place)
            elif isinstance(node, ast.arg) and node.arg == name:
                again.append(place + ("a parameter",))
            elif (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                    ast.ClassDef)) and node.name == name):
                again.append(place + ("a def or a class",))
            elif isinstance(node, ast.ExceptHandler) and node.name == name:
                again.append(place + ("an except/as",))
            elif (isinstance(node, (ast.Import, ast.ImportFrom))
                    and any(alias.asname == name for alias in node.names)):
                again.append(place + ("an import as",))
            elif (isinstance(node, ast.ImportFrom)
                    and any(alias.name == name for alias in node.names)):
                base = package[:len(package) - node.level + 1] if node.level else []
                sources.add((rel, ".".join([*base, node.module] if node.module
                                           else base)))
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign,
                                   ast.NamedExpr)):
                targets = (node.targets if isinstance(node, ast.Assign)
                           else [node.target])
                if any(isinstance(t, ast.Attribute) and t.attr == name
                       for t in targets):
                    again.append(place + ("an attribute of a module set",))
            elif (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "setattr" and len(node.args) == 3
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value == name):
                again.append(place + ("a setattr",))
    assert again == [], f"the name is bound a second time: {again}"
    elsewhere = sorted(source for source in sources
                       if source[1] != "factory.gitcmd")
    assert elsewhere == [], f"the name is imported from another module: {elsewhere}"
    assert len(stored) == 1 and stored[0][0] == "factory/gitcmd.py", (
        f"the name's definitions: {stored}")


# ---- AC-3 (F-55 S3-3): the sites pass exactly what they pass -------------------------------
# Written BEFORE the sites went through factory.gitcmd and green on S3-2's tree. Each fakes
# subprocess.run at the module — one module object for the whole process — calls the site, and
# asserts the argv and the keyword arguments that reached it, read from the tree, never from
# memory. The hardening's import follows its ONE definition's home.


def test_approve_default_approver_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-3): ``approve.default_approver`` hands subprocess exactly
    what it hands it today."""
    import subprocess

    import factory.approve as approve

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, "Ann\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert approve.default_approver() == "Ann"
    assert seen == [(["git", "config", "user.name"],
                     {"capture_output": True, "text": True, "check": True})]


def test_status_git_out_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-3): ``status._git_out`` — the words after ``git``, and
    the three options it names."""
    import subprocess
    from pathlib import Path

    import factory.status as status

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, "abc\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert status._git_out(Path("/repo/x"), "rev-parse", "HEAD") == "abc"
    assert seen == [(["git", "-C", "/repo/x", "rev-parse", "HEAD"],
                     {"capture_output": True, "text": True, "check": True})]


def test_status_git_commits_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-3): ``status.git_commits`` — its one log call."""
    import subprocess

    import factory.status as status

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        log = "sha\x1fsubj\x1fbody\x1f2026-01-01T00:00:00+01:00\x1e"
        return subprocess.CompletedProcess(argv, 0, log, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(status, "_default_branch_refs", lambda repo: ["main"])
    assert status.git_commits("/repo/x") == [
        {"sha": "sha", "subject": "subj", "body": "body", "at": "2026-01-01T00:00:00+01:00"}]
    assert seen == [(["git", "-C", "/repo/x", "log", "main",
                      "--pretty=format:%H%x1f%s%x1f%b%x1f%cI%x1e", "--"],
                     {"capture_output": True, "text": True, "check": True})]


def test_verify_snapshot_git_passes_exactly_what_it_passes(monkeypatch, tmp_path):
    """AC-3 (F-55 S3-3): ``verify._snapshot_git`` — its two calls, each with
    the repo as its cwd."""
    import subprocess

    import factory.verify as verify

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        out = ["sha\n", "main\n"][len(seen) - 1]
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    (tmp_path / ".git").mkdir()
    assert verify._snapshot_git(tmp_path) == ("sha", "main")
    kw = {"cwd": tmp_path, "capture_output": True, "text": True, "check": False}
    assert seen == [(["git", "rev-parse", "HEAD"], kw),
                    (["git", "symbolic-ref", "--short", "HEAD"], kw)]


def test_verify_restore_tree_passes_exactly_what_it_passes(monkeypatch, tmp_path):
    """AC-3 (F-55 S3-3): ``verify._restore_tree`` — a checkout and a reset,
    for a head on a branch and for one detached."""
    import subprocess

    import factory.verify as verify

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    kw = {"cwd": tmp_path, "capture_output": True, "check": False}
    verify._restore_tree(tmp_path, set(), ("abc", "main"))
    assert seen == [(["git", "checkout", "-f", "main"], kw),
                    (["git", "reset", "--hard", "abc"], kw)]
    seen.clear()
    verify._restore_tree(tmp_path, set(), ("abc", None))
    assert seen == [(["git", "checkout", "-f", "--detach", "abc"], kw),
                    (["git", "reset", "--hard", "abc"], kw)]


def test_verify_run_verify_check_passes_exactly_what_it_passes(monkeypatch, tmp_path):
    """AC-3 (F-55 S3-3): ``verify.run_verify_check`` reads the clean clone's
    head through ONE git call, captured as text and checked. A REAL world,
    with no seam on a factory module (the reviewer, 2026-12-24 01:28): the
    run is really created from a tmp repository under a tmp factory root
    and really cleaned up; the settings, the ledger and the verify passes
    are real; the runner is handed in, so no sandbox starts. The one seam
    is ``subprocess.run``, recorded and PASSED THROUGH: every process the
    world starts is seen, and this pin reads the one the function starts."""
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace

    import factory.verify as verify
    from factory.profile import load_profile

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    git("-c", "core.autocrlf=false", "init", "-q", "-b", "main")
    (repo / "file.txt").write_text("one line\n", encoding="utf-8")
    git("add", "file.txt")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one")
    head = git("rev-parse", "HEAD")
    profile = dict(load_profile(Path(verify.__file__).resolve().parent.parent
                                / ".factory" / "project.yaml"))
    profile["repo"] = {**(profile.get("repo") or {}), "path": str(repo)}
    profile["verify"] = {"command": "true", "health_check": "true",
                         "timeout_sec": 5, "evidence": []}

    real_run = subprocess.run
    seen: list = []

    def recording_run(argv, *args, **kwargs):
        seen.append((list(argv), kwargs))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording_run)
    handed: list = []

    def runner(label, command, cwd, timeout):
        handed.append((label, command, cwd, timeout))
        return SimpleNamespace(timed_out=False, exit_code=1, output="")

    out = verify.run_verify_check(profile, factory_root=tmp_path / "factory",
                                  runs=2, runner=runner)
    checked = [kwargs for argv, kwargs in seen
               if argv == ["git", "rev-parse", "HEAD"] and kwargs.get("check") is True]
    assert len(checked) == 1, seen
    (kwargs,) = checked
    clean = Path(kwargs["cwd"])
    assert kwargs == {"cwd": clean, "capture_output": True, "text": True,
                      "check": True}
    runs_root = tmp_path / "factory" / "runs"
    assert clean != repo and runs_root in clean.parents, clean
    assert out["sha"] == head, (out["sha"], head)
    assert [label for label, _command, _cwd, _timeout in handed] == ["verify:health_check"] * 2
    assert handed[0][2] == clean and out["runs"] == 2 and out["passed"] == 0
    assert out["all_passed"] is False
    assert not clean.exists(), "the real cleanup_run left the clone"
    assert (tmp_path / "factory" / "approvals" / f"{profile['name']}.jsonl").is_file()


def test_l1_file_on_ref_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-3): ``l1._file_on_ref`` — hardened, captured as bytes."""
    import subprocess
    from pathlib import Path

    import factory.l1 as l1
    from factory.gitcmd import GIT_HARDENING

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert l1._file_on_ref(Path("/repo/x"), "HEAD", "a.py") is True
    assert seen == [(["git", *GIT_HARDENING, "-C", "/repo/x", "cat-file", "-e", "HEAD:a.py"],
                     {"capture_output": True})]


def test_gitio_commit_work_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-3): ``gitio._commit_work`` — seven calls: five through
    the gate's layer, and its own two (the staged check and the ancestor
    check), which are this commit's."""
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace

    import factory.pipeline.gitio as gitio
    from factory.gitcmd import GIT_HARDENING

    hardening = list(GIT_HARDENING)
    gates_kw = {"capture_output": True, "text": True, "errors": "strict"}
    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        # the second call is the staged check: 1 says "something is staged", so the commit is made
        return subprocess.CompletedProcess(
            argv, 1 if len(seen) == 2 else 0, "head\n" if len(seen) == 4 else "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    work = SimpleNamespace(root=Path("/work/x"))
    root = str(work.root)
    assert gitio._commit_work(work, "br", "base", "the message") == ("head", None)
    assert seen == [
        (["git", *hardening, "-C", root, "add", "-A"], gates_kw),
        (["git", *hardening, "-C", root, "diff", "--cached", "--quiet"], {"capture_output": True}),
        (["git", *hardening, "-C", root, *gitio._IDENTITY, "commit", "-q", "--no-verify",
          "-m", "the message"], gates_kw),
        (["git", *hardening, "-C", root, "rev-parse", "--verify", "HEAD^{commit}"], gates_kw),
        (["git", *hardening, "-C", root, "merge-base", "--is-ancestor", "base", "head"],
         {"capture_output": True}),
        (["git", *hardening, "-C", root, "update-ref", "refs/heads/br", "head"], gates_kw),
        (["git", *hardening, "-C", root, "checkout", "-q", "--force", "br"], gates_kw),
    ]


def test_gitio_fetch_sha_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-3): ``gitio._fetch_sha`` — its fetch through the remote
    layer (the environment merged at call time), then one call of the gate's."""
    import os
    import subprocess
    from pathlib import Path

    import factory.pipeline.gitio as gitio
    from factory.gitcmd import GIT_HARDENING
    from factory.publish import GIT_NET_ENV, NET_TIMEOUT_SEC

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        out = ["", "sha\n"][len(seen) - 1]
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert gitio._fetch_sha(Path("/repo/x"), "origin", "main") == "sha"
    remote_kw = {"capture_output": True, "text": True,
                 "env": {**os.environ, **GIT_NET_ENV}, "timeout": NET_TIMEOUT_SEC}
    assert seen == [(["git", *GIT_HARDENING, "-C", "/repo/x", "fetch", "--quiet", "--no-tags",
                      "origin", "main"], remote_kw),
                    (["git", *GIT_HARDENING, "-C", "/repo/x", "rev-parse", "--verify",
                      "FETCH_HEAD"], {"capture_output": True, "text": True, "errors": "strict"})]


def test_gitio_ls_remote_heads_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-3): ``gitio._ls_remote_heads`` — one call through the
    remote layer."""
    import os
    import subprocess

    import factory.pipeline.gitio as gitio
    from factory.gitcmd import GIT_HARDENING
    from factory.publish import GIT_NET_ENV, NET_TIMEOUT_SEC

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, "s1\trefs/heads/a\ns2\trefs/heads/b\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert gitio._ls_remote_heads("origin", ("a", "b")) == {"a": "s1", "b": "s2"}
    assert seen == [(["git", *GIT_HARDENING, "ls-remote", "origin", "refs/heads/a", "refs/heads/b"],
                     {"capture_output": True, "text": True,
                      "env": {**os.environ, **GIT_NET_ENV}, "timeout": NET_TIMEOUT_SEC})]


# ---- AC-3 (F-55 S3-4): the sites pass exactly what they pass -------------------------------
# Written BEFORE the sites went through factory.gitcmd and green on S3-3's tree: the hard
# sites (the streaming Popen, the leased push, bench's clones) and bench's four helpers. Each
# fakes the ONE seam its site uses — subprocess.run, subprocess.Popen, or publish.remote_call
# (a live seam: the site calls the name) — and asserts the argv and the keyword arguments that
# reached it, read from the tree, never from memory.


def test_push_branch_leased_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-4): ``publish.push_branch`` with a lease — three calls
    through the remote layer: the lease pre-check, the push (an argv built
    by appends), the readback."""
    import subprocess
    from pathlib import Path

    import factory.publish as publish
    from factory.gitcmd import GIT_HARDENING

    sha, lease, ref = "a" * 40, "b" * 40, "refs/heads/factory/x"
    seen = []

    def fake_remote(argv, *, what):
        seen.append((list(argv), what))
        out = [f"{lease}\t{ref}\n", "", f"{sha}\t{ref}\n"][len(seen) - 1]
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(publish, "remote_call", fake_remote)
    publish.push_branch(Path("/repo/x"), "origin", "factory/x", sha=sha,
                        created={"factory/x"}, default_branch="main", lease_sha=lease)
    hardening = list(GIT_HARDENING)
    assert seen == [
        (["git", *hardening, "-C", "/repo/x", "ls-remote", "origin", ref],
         f"lease pre-check of {ref}"),
        (["git", *hardening, "-C", "/repo/x", "push", "--no-follow-tags", "--porcelain",
          f"--force-with-lease={ref}:{lease}", "origin", f"{sha}:{ref}"], f"git push of {ref}"),
        (["git", *hardening, "-C", "/repo/x", "ls-remote", "origin", ref],
         f"ls-remote readback of {ref}"),
    ]


def test_push_branch_plain_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-4): ``publish.push_branch`` without a lease — the push
    and the readback, nothing before them."""
    import subprocess
    from pathlib import Path

    import factory.publish as publish
    from factory.gitcmd import GIT_HARDENING

    sha, ref = "a" * 40, "refs/heads/factory/x"
    seen = []

    def fake_remote(argv, *, what):
        seen.append((list(argv), what))
        out = ["", f"{sha}\t{ref}\n"][len(seen) - 1]
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(publish, "remote_call", fake_remote)
    publish.push_branch(Path("/repo/x"), "origin", "factory/x", sha=sha,
                        created={"factory/x"}, default_branch="main")
    assert seen == [
        (["git", *GIT_HARDENING, "-C", "/repo/x", "push", "--no-follow-tags", "--porcelain",
          "origin", f"{sha}:{ref}"], f"git push of {ref}"),
        (["git", *GIT_HARDENING, "-C", "/repo/x", "ls-remote", "origin", ref],
         f"ls-remote readback of {ref}"),
    ]


def test_check_push_content_opens_cat_file_with_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-4): ``publish.check_push_content`` — the object listing
    through the remote layer, then the streaming ``cat-file --batch``. Its
    readers need a real pipe, so the fake process is never built: the fake
    Popen records its arguments and stops the site with an exception of its
    own, which the site does not catch — the pin holds what reached Popen and
    that nothing swallowed the stop."""
    import os
    import subprocess
    from pathlib import Path

    import pytest

    import factory.publish as publish
    from factory.gitcmd import GIT_HARDENING
    from factory.publish import GIT_NET_ENV

    class PinStop(Exception):
        """The fake process stops the site at once: what reached Popen is all this pin holds."""

    remote, popen = [], []

    def fake_remote(argv, *, what):
        remote.append((list(argv), what))
        return subprocess.CompletedProcess(argv, 0, f"{'c' * 40} blob.py\n{'d' * 40}\n", "")

    class StopPopen:
        def __new__(cls, argv, **kwargs):
            popen.append((list(argv), kwargs))
            raise PinStop

    monkeypatch.setattr(publish, "remote_call", fake_remote)
    monkeypatch.setattr(subprocess, "Popen", StopPopen)
    base, head = "b" * 40, "c" * 40
    with pytest.raises(PinStop):
        publish.check_push_content(Path("/repo/x"), base, head,
                                   secrets=["fixture-token-not-a-credential"])
    # the range is the two FULL shas (publish.py, the site's own f-string): a
    # first form typed the 12-char form from the refusal's wording, and the
    # tree refused it
    assert remote == [(["git", *GIT_HARDENING, "-C", "/repo/x", "rev-list", "--objects",
                        f"{base}..{head}"],
                       "secret scan object listing of the published range")]
    assert len(popen) == 1, popen
    argv, kwargs = popen[0]
    assert argv == ["git", *GIT_HARDENING, "-C", "/repo/x", "cat-file", "--batch"]
    assert kwargs == {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
                      "env": {**os.environ, **GIT_NET_ENV}}


def test_bench_proof_clone_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-4): ``bench._proof_clone`` — the clone, the fetch by
    sha (the upload-pack override serves the exact commit), and the check
    ``_git_ok`` makes."""
    import subprocess
    from pathlib import Path

    import factory.bench as bench
    from factory.gitcmd import GIT_HARDENING

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    head = "e" * 40
    bench._proof_clone(Path("/proj/repo"), Path("/tmp/dest"), head)
    kw = {"capture_output": True, "text": True}
    assert seen == [
        (["git", *GIT_HARDENING, "clone", "--quiet", "/proj/repo", "/tmp/dest"], kw),
        (["git", *GIT_HARDENING, "-C", "/tmp/dest", "fetch", "--quiet", "--no-tags",
          "--upload-pack", "git -c uploadpack.allowAnySHA1InWant=true upload-pack",
          "/proj/repo", head], kw),
        (["git", *GIT_HARDENING, "-C", "/tmp/dest", "cat-file", "-e", head + "^{commit}"], kw),
    ]


def test_bench_sanitize_origin_passes_exactly_what_it_passes(monkeypatch, tmp_path):
    """AC-3 (F-55 S3-4): ``bench.sanitize_origin`` — every git call the
    construction and its verification make, in order: the three kinds the
    function uses — its own (the clone, the remote removed, the packs
    rebuilt), ``_git_out``, and the hardened wrapper of factory.gates — each
    with the keyword arguments its kind passes today. The clone is a
    directory of the test's with a ``.git`` of its own: the two file-system
    steps run on it."""
    import subprocess
    from pathlib import Path

    import factory.bench as bench
    from factory.gitcmd import GIT_HARDENING

    source = Path("/src/origin")
    dest = tmp_path / "replay" / "origin"
    (dest / ".git" / "refs" / "remotes").mkdir(parents=True)
    (dest / ".git" / "ORIG_HEAD").write_text("old\n", encoding="utf-8")
    base = "f" * 40
    own = {"capture_output": True, "text": True}
    gate = {"capture_output": True, "text": True, "errors": "strict"}
    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        out = ["", "", "", "refs/heads/main\nrefs/heads/dev\nrefs/tags/v1\n", "", "", "", "",
               "", "", "refs/heads/main\n", base, "", "1111 blob 3\n", "1111\n"][len(seen) - 1]
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    bench.sanitize_origin(source, dest, base, "main")

    def call(kind, *args):
        return (["git", *GIT_HARDENING, "-C", str(dest), *args], dict(kind))

    assert seen == [
        (["git", *GIT_HARDENING, "clone", "--quiet", str(source), str(dest)], own),
        call(gate, "checkout", "-q", "--detach", base),
        call(gate, "branch", "-f", "main", base),
        call(own, "for-each-ref", "--format=%(refname)"),
        call(gate, "update-ref", "-d", "refs/heads/dev"),
        call(gate, "update-ref", "-d", "refs/tags/v1"),
        call(own, "remote", "remove", "origin"),
        call(gate, "reflog", "expire", "--expire=now", "--all"),
        call(own, "gc", "--prune=now", "--quiet"),
        call(gate, "checkout", "-q", "main"),
        call(own, "for-each-ref", "--format=%(refname)"),
        call(own, "rev-parse", "refs/heads/main"),
        call(own, "remote"),
        call(own, "cat-file", "--batch-all-objects", "--batch-check"),
        call(own, "rev-list", "--objects", base),
    ], "\n".join(f"{i}: {a} {k}" for i, (a, k) in enumerate(seen))
    assert not (dest / ".git" / "refs" / "remotes").exists()
    assert not (dest / ".git" / "ORIG_HEAD").exists()


def test_bench_git_out_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-4): ``bench._git_out`` — the words after ``git``,
    hardened, and the two options it names."""
    import subprocess
    from pathlib import Path

    import factory.bench as bench
    from factory.gitcmd import GIT_HARDENING

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, " abc \n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert bench._git_out(Path("/repo/x"), "rev-parse", "HEAD") == "abc"
    assert seen == [(["git", *GIT_HARDENING, "-C", "/repo/x", "rev-parse", "HEAD"],
                     {"capture_output": True, "text": True})]


def test_bench_git_raw_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-4): ``bench._git_raw`` — the same call; the text comes
    back WITHOUT the strip (a hidden test is stored verbatim)."""
    import subprocess
    from pathlib import Path

    import factory.bench as bench
    from factory.gitcmd import GIT_HARDENING

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, " x \n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert bench._git_raw(Path("/repo/x"), "show", "HEAD:t.py") == " x \n"
    assert seen == [(["git", *GIT_HARDENING, "-C", "/repo/x", "show", "HEAD:t.py"],
                     {"capture_output": True, "text": True})]


def test_bench_git_ok_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-4): ``bench._git_ok`` — the same call; the answer is
    the exit alone (0 is True, anything else is False)."""
    import subprocess
    from pathlib import Path

    import factory.bench as bench
    from factory.gitcmd import GIT_HARDENING

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, [0, 1][len(seen) - 1], "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert bench._git_ok(Path("/repo/x"), "cat-file", "-e", "HEAD^{commit}") is True
    assert bench._git_ok(Path("/repo/x"), "merge-base", "--is-ancestor", "a", "b") is False
    kw = {"capture_output": True, "text": True}
    assert seen == [(["git", *GIT_HARDENING, "-C", "/repo/x", "cat-file", "-e", "HEAD^{commit}"],
                     kw),
                    (["git", *GIT_HARDENING, "-C", "/repo/x", "merge-base", "--is-ancestor",
                      "a", "b"], kw)]


def test_bench_base_absent_markers_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-4): ``bench._base_absent_markers`` — one fixed-string
    grep a marker, each marker ONE word after ``--`` so it is never an
    option; a grep that finds it drops the marker, one that fails OR ERRORS
    keeps it (fail closed)."""
    import subprocess
    from pathlib import Path

    import factory.bench as bench
    from factory.gitcmd import GIT_HARDENING

    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, [0, 1, 128][len(seen) - 1], "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    markers = ["assert x == 1", "assert --force is refused", "assert y[0] == 2"]
    assert bench._base_absent_markers(Path("/origin"), markers) == markers[1:]
    kw = {"capture_output": True, "text": True}
    assert seen == [(["git", *GIT_HARDENING, "-C", "/origin", "grep", "-q", "-I", "-F", "--",
                      marker], kw) for marker in markers]


# ---- AC-3 (F-55 S3-5): the sites pass exactly what they pass -------------------------------
# Written BEFORE the sites went through factory.gitcmd and green on S3-4's tree: the four sites
# behind the remote layer and the three that call subprocess.run themselves. Each fakes the ONE
# seam its site uses — the name its own module binds (remote_call), or subprocess.run at the
# module object — and asserts the argv, the keyword arguments and the NUMBER of calls that
# reached it, read from the tree, never from memory; the seventh is a real run.


def test_escapes_ask_pull_head_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-5): ``escapes._ask_pull_head`` — ONE read-only
    ls-remote through the remote layer, the two operands after ``--``; a
    failed call answers ``(None, why)`` and asks nothing more."""
    import subprocess
    from pathlib import Path

    import factory.escapes as escapes
    from factory.gitcmd import GIT_HARDENING

    ref = "refs/heads/factory/x"
    seen = []

    def fake_remote(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 128, "", "boom\n")

    monkeypatch.setattr(escapes, "remote_call", fake_remote)
    assert escapes._ask_pull_head(Path("/repo/x"), "origin", ref) == (
        None, f"{ref} (git ls-remote failed on 'origin': boom)")
    assert len(seen) == 1, seen
    argv, kwargs = seen[0]
    assert argv == ["git", *GIT_HARDENING, "-C", "/repo/x", "ls-remote", "--", "origin", ref]
    assert kwargs == {"what": f"ls-remote of {ref} on origin"}


def test_importer_repair_workspace_passes_exactly_what_it_passes(monkeypatch, tmp_path):
    """AC-3 (F-55 S3-5): ``importer._repair_workspace`` — TWO calls (the
    empty repository, then its one commit under the repair identity), each
    with the two options it names; and a call that fails ends the
    construction: None, the workspace gone, the call after it never made."""
    import subprocess

    import factory.importer as importer
    from factory.gitcmd import GIT_HARDENING
    from factory.runs import project_component

    root = tmp_path / "factory-root"
    seen = []
    codes = [0, 0]

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, codes[len(seen) - 1], "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    workspace = importer._repair_workspace(root, "fixture", "r-1")
    place = root / "runs" / project_component("fixture")
    kw = {"capture_output": True, "text": True}
    assert seen == [
        (["git", *GIT_HARDENING, "-C", str(place / "r-1"), "init", "-q", "-b", "main"], kw),
        (["git", *GIT_HARDENING, "-C", str(place / "r-1"), "-c", "user.name=factory-repair",
          "-c", "user.email=repair@factory.invalid", "commit", "-q", "--allow-empty",
          "-m", "repair workspace (empty)"], kw),
    ]
    assert workspace == place / "r-1" and workspace.is_dir()

    seen.clear()
    codes[:] = [128]
    assert importer._repair_workspace(root, "fixture", "r-2") is None
    assert seen == [(["git", *GIT_HARDENING, "-C", str(place / "r-2"), "init", "-q", "-b",
                      "main"], kw)]
    assert not (place / "r-2").exists()


def test_orchestrator_build_on_remote_default_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-5): ``orchestrator._build_on_remote_default`` — ONE
    fetch through the remote layer (quiet, no tags, blobs left behind); a
    failed fetch refuses the run before anything else is asked."""
    import subprocess
    from pathlib import Path

    import pytest

    import factory.orchestrator as orchestrator
    import factory.pipeline.acceptrecovery as acceptrecovery
    import factory.pipeline.gitio as gitio
    import factory.pipeline.sweep as sweep
    from factory.gitcmd import GIT_HARDENING
    from factory.runs import RunDir

    work = RunDir(project="fixture", run_id="r-1", root=Path("/repo/x"),
                  settings_path=Path("/repo/x.srt.json"))
    seen = []

    def fake_remote(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 128, "", "boom\n")

    # THE SEAM IS A FAMILY OF FOUR. F-55's own seam guard (AC-4, AC-6) holds
    # that at the base orchestrator.py read `remote_call` in five functions;
    # four have since moved and read it through their new homes. A seam on
    # orchestrator alone reaches one reader where it reached five, and the
    # guard names that partial (the stand-in proof's run 1, 13:33). The four
    # seams stand next to each other: ONE re-set of the name.
    monkeypatch.setattr(orchestrator, "remote_call", fake_remote)
    monkeypatch.setattr(gitio, "remote_call", fake_remote)
    monkeypatch.setattr(acceptrecovery, "remote_call", fake_remote)
    monkeypatch.setattr(sweep, "remote_call", fake_remote)
    with pytest.raises(orchestrator.RunError) as caught:
        orchestrator._build_on_remote_default(work, "origin", "main")
    assert str(caught.value) == ("cannot fetch 'main' from origin: boom. The run refuses to "
                                 "build on a possibly stale local checkout.")
    assert len(seen) == 1, seen
    argv, kwargs = seen[0]
    assert argv == ["git", *GIT_HARDENING, "-C", "/repo/x", "fetch", "--quiet", "--no-tags",
                    "--filter=blob:none", "origin", "main"]
    assert kwargs == {"what": "fetch of 'main' from origin"}


def test_orchestrator_round_entry_reads_the_branch_tip_with_exactly_what_it_passes(
        tmp_path, monkeypatch):
    """AC-3 (F-55 S3-5): the branch tip read on a FAILED setup —
    ``orchestrator._phase_round_entry`` asks EXACTLY ONE rev-parse of the
    run's branch (verified, quiet) with capture and text, and the run ends
    setup_failed. A real world, the F-73 harness's failing-setup arm: git,
    the clone, the queue and the sandboxed setup command are real; the one
    seam is subprocess.run, every call recorded and passed through."""
    import subprocess
    from pathlib import Path

    from _support.f73 import FAIL_SETUP, Env73, GitSeats

    from factory.gitcmd import GIT_HARDENING
    from factory.mergeorder import CIState

    env = Env73(tmp_path / "fail", profile_extra={"commands": {"setup": FAIL_SETUP}})
    seats = GitSeats()
    seen = []
    real_run = subprocess.run

    def recording_run(*args, **kwargs):
        seen.append((args, kwargs))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording_run)
    result = env.run(seats, ci_state=lambda remote, sha: CIState("success"))
    assert (result.outcome, result.escalation) == ("error", "setup_failed"), result
    assert seats.prompts("implementer") == [], "a failing setup starts no session"

    calls = [(list(a[0]), kwargs) for a, kwargs in seen
             if a and isinstance(a[0], (list, tuple))]
    asks = [(argv, kwargs) for argv, kwargs in calls
            if "rev-parse" in argv and any(word.startswith("refs/heads/") for word in argv)]
    assert len(asks) == 1, [argv for argv, _ in calls if "rev-parse" in argv]
    argv, kwargs = asks[0]
    root = Path(argv[argv.index("-C") + 1])
    # the run's clone (<factory root>/runs/<project>/<run id>) and its branch
    # (``factory/<task id>-<run id>``, the default task T-1)
    assert root.resolve().parent.parent == (env.root / "runs").resolve(), root
    assert argv == ["git", *GIT_HARDENING, "-C", str(root), "rev-parse", "--verify", "--quiet",
                    f"refs/heads/factory/t-1-{root.name.lower()}"]
    assert kwargs == {"capture_output": True, "text": True}


def test_acceptrecovery_accept_fetch_base_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-5): ``acceptrecovery._accept_fetch_base`` — ONE fetch
    through the remote layer, the accepted branch forced into its accept
    ref; a failed fetch refuses before the base is looked for."""
    import subprocess
    from pathlib import Path
    from types import SimpleNamespace

    import pytest

    import factory.pipeline.acceptrecovery as acceptrecovery
    from factory.gitcmd import GIT_HARDENING
    from factory.runs import RunDir

    work = RunDir(project="fixture", run_id="r-1", root=Path("/repo/x"),
                  settings_path=Path("/repo/x.srt.json"))
    # the round as far as this site reads it before it refuses
    r = SimpleNamespace(task={"links": {"branch": "factory/x"}}, sha="a" * 40, work=work,
                        repo_cfg={"remote": "origin"})
    seen = []

    def fake_remote(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 128, "", "boom\n")

    monkeypatch.setattr(acceptrecovery, "remote_call", fake_remote)
    with pytest.raises(acceptrecovery.RunError) as caught:
        acceptrecovery._accept_fetch_base(r)
    assert str(caught.value) == "cannot fetch the escalation branch 'factory/x' from origin: boom"
    assert len(seen) == 1, seen
    argv, kwargs = seen[0]
    assert argv == ["git", *GIT_HARDENING, "-C", "/repo/x", "fetch", "--quiet", "--no-tags",
                    "origin", "+refs/heads/factory/x:refs/factory/accept/factory/x"]
    assert kwargs == {"what": "fetch of the escalation branch 'factory/x'"}


def test_sweep_revalidate_merge_passes_exactly_what_it_passes(monkeypatch, tmp_path):
    """AC-3 (F-55 S3-5): ``sweep._revalidate_merge`` — the checkout of the
    PR's head runs FIRST, by real git on a real one-commit repository (its
    line endings and its identity set in its OWN config, never the ambient
    one); then ONE merge through the remote layer: the commit identity, no
    editor, the locale and the network setting, its own timeout and name.
    The clone is detached at the PR's head when the merge is asked."""
    import subprocess

    import factory.pipeline.sweep as sweep
    from factory.gitcmd import GIT_HARDENING
    from factory.pipeline.gitio import _IDENTITY
    from factory.publish import GIT_NET_ENV
    from factory.runs import RunDir

    repo = tmp_path / "work"
    repo.mkdir()

    def fixture(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    fixture("init", "-q", "-b", "main")
    for key, value in (("core.autocrlf", "false"), ("commit.gpgsign", "false"),
                       ("user.name", "fixture"), ("user.email", "fixture@example.com")):
        fixture("config", key, value)
    (repo / "f.txt").write_text("one\n", encoding="utf-8")
    fixture("add", "f.txt")
    fixture("commit", "-q", "-m", "one")
    sha = fixture("rev-parse", "HEAD")
    work = RunDir(project="fixture", run_id="r-1", root=repo,
                  settings_path=tmp_path / "work.srt.json")
    seen = []

    def fake_remote(argv, **kwargs):
        # the clone's HEAD as the merge is asked, read by real git
        head = fixture("rev-parse", "HEAD")
        seen.append((list(argv), kwargs, head))
        return subprocess.CompletedProcess(argv, 0, "Already up to date.\n", "")

    monkeypatch.setattr(sweep, "remote_call", fake_remote)
    merge = sweep._revalidate_merge(work, branch="factory/x", default_branch="main",
                                    default_sha=sha, pr_sha=sha)
    assert (merge.returncode, merge.stdout) == (0, "Already up to date.\n")
    assert len(seen) == 1, seen
    argv, kwargs, head = seen[0]
    assert argv == ["git", *GIT_HARDENING, "-C", str(repo), *_IDENTITY, "merge", "--no-edit", sha]
    assert kwargs == {"env_extra": {"LC_ALL": "C", "LANG": "C", **GIT_NET_ENV},
                      "timeout_sec": sweep._MERGE_TIMEOUT_SEC,
                      "what": f"git merge of factory/x onto main@{sha[:12]}"}
    assert head == sha, "the checkout of the PR's head must run before the merge is asked"
    detached = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "-q", "HEAD"],
                              capture_output=True, text=True)
    assert detached.returncode != 0, detached.stdout


def test_session_git_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-5): ``session._git`` — the words after ``git``, with
    capture and text; a failed call raises unless its caller reads the exit
    itself (``check_exit=False``)."""
    import subprocess
    from pathlib import Path

    import pytest

    import factory.session as session
    from factory.gitcmd import GIT_HARDENING

    seen = []
    codes = [0, 128]

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, codes[min(len(seen), len(codes)) - 1], "out\n",
                                           " boom \n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    proc = session._git(Path("/repo/x"), "rev-parse", "HEAD")
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "out\n", " boom \n")
    want = (["git", *GIT_HARDENING, "-C", "/repo/x", "rev-parse", "HEAD"],
            {"capture_output": True, "text": True})
    assert seen == [want]
    with pytest.raises(session.SessionConfigError) as caught:
        session._git(Path("/repo/x"), "rev-parse", "HEAD")
    assert str(caught.value) == "git rev-parse failed in the run dir: boom"
    assert seen == [want, want]
    proc = session._git(Path("/repo/x"), "rev-parse", "HEAD", check_exit=False)
    assert proc.returncode == 128
    assert seen == [want, want, want]


# ---- AC-3 (F-55 S3-6): the sites pass exactly what they pass -------------------------------
# Written BEFORE the sites went through factory.gitcmd and green on S3-5's tree: the seven sites
# of the run-state files and the rest, each a call of subprocess.run itself. Six fake the ONE
# seam at the module object, with the helper names the function reads faked where the flow needs
# them, and assert the argv (create_run's clone after every append, on both branches), the
# keyword arguments and the NUMBER of calls that reached it, read from the tree, never from
# memory; the seventh is a real fixture with the run faked and the call passed through.


def test_runs_create_run_passes_exactly_what_it_passes(tmp_path, monkeypatch):
    """AC-3 (F-55 S3-6): ``runs.create_run`` — the clone it builds, its
    whole argv after every append on both branches that reach the call;
    the local fetch; the detached checkout; and, in the same flow, the
    rev-parse of ``_resolve_commit`` and the ls-files of
    ``_refuse_tracked_collisions``."""
    import subprocess
    from pathlib import Path

    import pytest

    import factory.runs as runs
    from factory.gitcmd import GIT_HARDENING

    commit = "c" * 40
    source = tmp_path / "src"
    (source / ".git").mkdir(parents=True)
    fetch_src = tmp_path / "other"
    root, cache = tmp_path / "factory", tmp_path / "cache"
    cache.mkdir()
    (cache / "tool.txt").write_text("x")
    seen = []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        words = argv[5:]
        if words[0] == "clone":
            Path(words[-1]).mkdir(parents=True)
        elif "rev-parse" in words:
            code = 1 if words[-1].startswith("main^") else 0
            return subprocess.CompletedProcess(argv, code, commit + "\n" if not code else "", "")
        elif "ls-files" in words:
            return subprocess.CompletedProcess(argv, 0, "tools/x.py\nREADME.md\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    run = runs.create_run(
        "proj", source, factory_root=root, ref="main", warm_cache=cache,
        local_fetch=[(fetch_src, "+refs/heads/x:refs/heads/y")])
    dest, git_words = run.root, ["git", *GIT_HARDENING]
    captured = {"capture_output": True, "text": True}
    assert seen == [
        (git_words + ["clone", "--filter=blob:none",
                      "--upload-pack", "git -c uploadpack.allowFilter=true upload-pack",
                      source.resolve().as_uri(), str(dest)], captured),
        (git_words + ["-C", str(dest), "fetch", "--quiet", "--no-tags",
                      str(fetch_src.resolve()), "+refs/heads/x:refs/heads/y"], captured),
        (git_words + ["-C", str(dest), "rev-parse", "--verify", "--quiet", "main^{commit}"],
         captured),
        (git_words + ["-C", str(dest), "rev-parse", "--verify", "--quiet",
                      "origin/main^{commit}"], captured),
        (git_words + ["-C", str(dest), "checkout", "--detach", commit], captured),
        (git_words + ["-C", str(dest), "ls-files"],
         {"check": True, "capture_output": True, "text": True}),
    ]
    assert run.run_id == dest.name and dest.parent == root / "runs" / "proj"
    assert runs.RUN_ID_RE.fullmatch(dest.name)
    assert (dest / "tool.txt").read_text() == "x"
    assert "/tool.txt" in (dest / ".git" / "info" / "exclude").read_text()
    seen.clear()
    whole = runs.create_run("proj2", source, factory_root=root, full=True)
    assert seen == [(git_words + ["clone", source.resolve().as_uri(), str(whole.root)],
                     captured)]
    seen.clear()
    with pytest.raises(runs.RunError) as caught:
        runs.create_run("proj3", tmp_path / "not-a-repo", factory_root=root)
    assert "is not a git repository" in str(caught.value) and seen == []


def test_runs_resolve_commit_passes_exactly_what_it_passes(monkeypatch):
    """AC-3 (F-55 S3-6): ``runs._resolve_commit`` — one quiet rev-parse
    per candidate, capture and text and no ``check``: the exit is the
    answer; the first candidate that resolves wins."""
    import subprocess
    from pathlib import Path

    import factory.runs as runs
    from factory.gitcmd import GIT_HARDENING

    repo, sha = Path("/repo/x"), "d" * 40
    seen, answers = [], []

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        code, out = answers[len(seen) - 1]
        return subprocess.CompletedProcess(argv, code, out, "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    head = ["git", *GIT_HARDENING, "-C", "/repo/x", "rev-parse", "--verify", "--quiet"]
    captured = {"capture_output": True, "text": True}
    answers[:] = [(1, ""), (0, sha + "\n")]
    assert runs._resolve_commit(repo, "feature") == sha
    assert seen == [(head + ["feature^{commit}"], captured),
                    (head + ["origin/feature^{commit}"], captured)]
    seen.clear()
    answers[:] = [(0, sha + "\n")]
    assert runs._resolve_commit(repo, "main") == sha
    assert seen == [(head + ["main^{commit}"], captured)]
    seen.clear()
    answers[:] = [(1, ""), (1, "")]
    assert runs._resolve_commit(repo, "gone") is None
    assert seen == [(head + ["gone^{commit}"], captured),
                    (head + ["origin/gone^{commit}"], captured)]


def test_runs_refuse_tracked_collisions_passes_exactly_what_it_passes(tmp_path, monkeypatch):
    """AC-3 (F-55 S3-6): ``runs._refuse_tracked_collisions`` — one
    ls-files with ``check``, capture and text; a cache entry whose name is
    a tracked top-level name is refused; a failed call raises."""
    import subprocess
    from pathlib import Path

    import pytest

    import factory.runs as runs
    from factory.gitcmd import GIT_HARDENING

    cache = tmp_path / "cache"
    (cache / "node_modules").mkdir(parents=True)
    seen, failing = [], [False]

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        if failing[0]:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(128, argv)
            return subprocess.CompletedProcess(argv, 128, "", "boom")
        return subprocess.CompletedProcess(argv, 0, "tools/x.py\nREADME.md\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    options = {"check": True, "capture_output": True, "text": True}

    def want(run: str) -> list:
        return ["git", *GIT_HARDENING, "-C", run, "ls-files"]

    assert runs._refuse_tracked_collisions(Path("/run/x"), cache) is None
    assert seen == [(want("/run/x"), options)]
    seen.clear()
    (cache / "README.md").write_text("stray")
    with pytest.raises(runs.RunError) as caught:
        runs._refuse_tracked_collisions(Path("/run/x"), cache)
    assert seen == [(want("/run/x"), options)] and "README.md" in str(caught.value)
    seen.clear()
    failing[0] = True
    with pytest.raises(subprocess.CalledProcessError):
        runs._refuse_tracked_collisions(Path("/run/y"), cache)
    assert seen == [(want("/run/y"), options)]


def test_wip_preserve_passes_exactly_what_it_passes(tmp_path, monkeypatch):
    """AC-3 (F-55 S3-6): ``wip.preserve`` — the ancestor test and the
    ref's removal, capture alone and no ``check``: the exit is the answer.
    The calls the function makes through the module's hardened git are not
    this site's: that name is faked on its FAMILY — wip's and checklist's,
    which both bind it and both define ``_git``, so F-55's seam guard reads
    a fake on wip alone as partial."""
    import subprocess

    import pytest

    import factory.checklist as checklist
    import factory.wip as wip
    from factory.gitcmd import GIT_HARDENING

    repo, head, parent, sha = tmp_path / "repo", "a" * 40, "b" * 40, "c" * 40
    identity = ("-c", "user.name=Factory", "-c", "user.email=f@example.invalid")
    seen, helper, descendant = [], [], [True]

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0 if descendant[0] else 1, "", "")

    def fake_git(_repo, *args):
        helper.append(args)
        if "commit-tree" in args:
            return sha
        if args[0] == "rev-parse":
            return "t1" if args[-1].startswith(head) else "t2"
        if args[0] == "bundle":
            from pathlib import Path
            Path(args[3]).write_text("bundle")
        return ""

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(wip, "hardened_git", fake_git)
    monkeypatch.setattr(checklist, "hardened_git", fake_git)

    def keep() -> str:
        return wip.preserve(repo, factory_root=tmp_path / "factory", project="proj",
                            task_id="T-1", run_id="20260101T000000Z-abcdef", head=head,
                            parent=parent, identity=identity)

    ancestor = ["git", *GIT_HARDENING, "-C", str(repo), "merge-base", "--is-ancestor",
                parent, head]
    removal = ["git", *GIT_HARDENING, "-C", str(repo), "update-ref", "-d", wip.WIP_REF]
    assert keep() == sha
    assert seen == [(ancestor, {"capture_output": True}), (removal, {"capture_output": True})]
    bundle = tmp_path / "factory" / "wip" / "proj" / "T-1" / "20260101T000000Z-abcdef.bundle"
    assert bundle.read_text() == "bundle"
    assert helper[0][0] == "rev-parse" and helper[-1][0] == "bundle"
    assert [a[0] for a in helper].count("update-ref") == 1
    descendant[0] = False
    seen.clear()
    with pytest.raises(wip.WipError) as caught:
        keep()
    assert "does not descend from" in str(caught.value)
    assert seen == [(ancestor, {"capture_output": True})]


def test_eval_case_clone_passes_exactly_what_it_passes(tmp_path, monkeypatch):
    """AC-3 (F-55 S3-6): ``eval._case_clone`` — one shared, quiet,
    no-checkout clone behind ``--``, capture and text and no ``check``;
    the two cat-file checks go through ``git_rc``, which is not this
    site: that name is faked on the module."""
    import subprocess

    import pytest

    import factory.eval as ev
    from factory.gitcmd import GIT_HARDENING

    repo, dest = tmp_path / "checkout", tmp_path / "cases" / "ctl-x"
    base, head = "e" * 40, "f" * 40
    case = {"id": "ctl-x", "base": base, "head": head}
    seen, checks, code = [], [], [0]

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, code[0], "", "cannot clone: boom")

    def fake_rc(*args):
        checks.append(args)
        return 0

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(ev, "git_rc", fake_rc)
    want = (["git", *GIT_HARDENING, "clone", "--quiet", "--no-checkout", "--shared", "--",
             str(repo), str(dest)], {"capture_output": True, "text": True})
    ev._case_clone(repo, dest, case)
    assert seen == [want]
    assert checks == [(dest, "cat-file", "-e", "--", base + "^{commit}"),
                      (dest, "cat-file", "-e", "--", head + "^{commit}")]
    code[0] = 128
    checks.clear()
    with pytest.raises(ev.EvalError) as caught:
        ev._case_clone(repo, dest, case)
    assert seen == [want, want] and "cannot be cloned" in str(caught.value)
    assert checks == [] and "ctl-x" in str(caught.value)


def test_rehearsal_build_fixture_passes_exactly_what_it_passes(tmp_path, monkeypatch):
    """AC-3 (F-55 S3-6): ``rehearsal.build_rehearsal_fixture`` — the bare
    remote and the scratch clone, each with ``check`` and nothing else: a
    failed clone is a build failure, not a verdict. The fixture's own git
    calls go through the module's hardened git and its guard script asks
    the interpreter, none of them this site: both names are faked."""
    import subprocess
    from pathlib import Path

    import pytest

    import factory.rehearsal as rehearsal
    from factory.gitcmd import GIT_HARDENING

    seen, failing = [], [False]

    def fake_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        if failing[0]:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(128, argv)
            return subprocess.CompletedProcess(argv, 128, "", "boom")
        Path(argv[-1]).mkdir(parents=True)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def fake_git(_repo, *args):
        return "9" * 40 if args[0] == "rev-parse" else ""

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(rehearsal, "hardened_git", fake_git)
    # the guard script's source asks the interpreter: not this site's call
    monkeypatch.setattr(rehearsal, "_env_guard_source", lambda: "#!/bin/sh\n")
    dest = tmp_path / "template" / "proj"
    fixture = rehearsal.build_rehearsal_fixture(dest)
    bare = ["git", *GIT_HARDENING, "clone", "--bare", "-q", str(dest),
            str(tmp_path / "template" / "proj-remote.git")]
    copy = ["git", *GIT_HARDENING, "clone", "-q", str(tmp_path / "template" / "proj-remote.git"),
            str(tmp_path / "template" / "proj-scratch")]
    assert seen == [(bare, {"check": True}), (copy, {"check": True})]
    assert fixture.repo == dest and not (dest.parent / "proj-scratch").exists()
    assert fixture.local_main == fixture.remote_main == "9" * 40
    seen.clear()
    failing[0] = True
    with pytest.raises(subprocess.CalledProcessError):
        rehearsal.build_rehearsal_fixture(tmp_path / "template2" / "proj")
    assert seen == [(["git", *GIT_HARDENING, "clone", "--bare", "-q",
                      str(tmp_path / "template2" / "proj"),
                      str(tmp_path / "template2" / "proj-remote.git")], {"check": True})]


def test_rehearsal_run_reads_the_ancestor_with_exactly_what_it_passes(tmp_path, monkeypatch):
    """AC-3 (F-55 S3-6): ``rehearsal.run_rehearsal`` — ONE ancestor test
    of the PR head against the remote's default branch, capture and text,
    the exit is the answer. A REAL fixture: the run is faked, and
    subprocess.run is recorded and passed through."""
    import subprocess
    from types import SimpleNamespace

    import pytest

    import factory.rehearsal as rehearsal
    from factory.gitcmd import GIT_HARDENING
    from factory.publish import PullRequest

    real_run = subprocess.run
    fixture = rehearsal.build_rehearsal_fixture(tmp_path / "template" / "proj")
    ready, stale = "pr-ready", "pr-stale"
    for name, sha in ((ready, fixture.remote_main), (stale, fixture.local_main)):
        real_run(["git", "-C", fixture.remote, "update-ref", f"refs/heads/{name}", sha],
                 check=True, capture_output=True)
    head, seen = [ready], []

    def fake_run_once(*args, **kwargs):
        kwargs["open_pr"](PullRequest(remote="origin", base="main", head=head[0],
                                       title="t", body="b"))
        return SimpleNamespace(outcome="pr_opened", escalation=None, reports={})

    def recording_run(argv, **kwargs):
        seen.append((list(argv), kwargs))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(rehearsal, "run_once", fake_run_once)
    monkeypatch.setattr(subprocess, "run", recording_run)
    result, prs = rehearsal.run_rehearsal(fixture, tmp_path / "factory-ready")
    assert result.outcome == "pr_opened" and [pr.head for pr in prs] == [ready]

    def ancestor(branch: str) -> list:
        return ["git", *GIT_HARDENING, "-C", str(fixture.remote), "merge-base",
                "--is-ancestor", fixture.remote_main, f"refs/heads/{branch}"]

    assert seen == [(ancestor(ready), {"capture_output": True, "text": True})]
    seen.clear()
    head[0] = stale
    with pytest.raises(rehearsal.RehearsalError) as caught:
        rehearsal.run_rehearsal(fixture, tmp_path / "factory-stale")
    assert seen == [(ancestor(stale), {"capture_output": True, "text": True})]
    assert "does not contain the remote's default-branch commit" in str(caught.value)


# ---- AC-4a and AC-6 (F-55 S3-7): two guards read by content, and a plain assignment seen ---------
# Two proofs of the list's items 1 and 7, appended on S3-6's tree, where each reads RED — the
# guards do not yet see what it asserts — and GREEN from this cut on. The first: an entry of
# ASSERTED_ABSENT is keyed on (path, scope, module, name), so a reference that moves under an
# edit above it keeps its entry, and a reference gone from its scope leaves the entry matching
# nothing. The second: a plain assignment of a factory module's attribute is a seam, judged as
# a setattr call is — live, dead, or no seam at all — and its family whole or partial.


def test_an_absence_entry_is_keyed_on_content_not_on_its_line():
    """F-55 S3-7 (the list's item 1): an entry of ``f55.ASSERTED_ABSENT`` is
    ``(path, scope, module, name, reason)`` — the file, the test that asks,
    the module asked and the name asked for — never a line. A reference
    that moves under an edit above it is still allowed by its entry; a
    reference gone from its scope leaves the entry matching nothing, which
    is red; a reference under another scope, or on another module, is not
    the entry's.
    """
    assert all(len(entry) == 5 for entry in f55.ASSERTED_ABSENT), (
        "an absence entry is keyed on content: (path, scope, module, name, reason)")
    module, other = "factory.sample_planted", "factory.sample_other"
    reader = "tests/test_planted.py"
    bound = {module: "VALUE = 1\n", other: "VALUE = 1\n"}
    head = "import factory.sample_planted as sample\n\n\ndef test_planted(monkeypatch):\n"
    the_line = '    assert not hasattr(sample, "build_pr_body")\n'
    stale = (f"{reader}: test_planted: an absence entry that matches no reference — "
             "a proof: asked for on purpose")
    entry = ((reader, "test_planted", module, "build_pr_body", "a proof: asked for on purpose"),)
    moved = {"planted_tests": {reader: head + "    \n" + the_line},
             "planted_modules": bound, "keys": (reader,)}
    # the reference on line 6, wherever the entry was first written for: allowed
    assert f55.unbound_reference_violations(**moved, absent=entry) == []
    # the reference gone from the scope: the entry matches nothing
    gone = {**moved, "planted_tests": {reader: head + '    assert not hasattr(sample, "VALUE")\n'}}
    assert f55.unbound_reference_violations(**gone, absent=entry) == [stale]
    # the same reference under another scope: the entry is not its
    helper = {**moved, "planted_tests": {
        reader: "import factory.sample_planted as sample\n\n\ndef helper():\n" + the_line}}
    named = (f"{reader}:5: hasattr of `build_pr_body` on `{module}`: "
             "the module binds no such name")
    assert f55.unbound_reference_violations(**helper, absent=entry) == [named, stale]
    # a from-import inside a function: its scope is the function's own, not the module's
    from_reader = "tests/test_planted_from.py"
    from_entry = ((from_reader, "helper", module, "_keep_wip",
                   "a proof: asked for on purpose"),)
    inside = {**moved, "keys": (from_reader,),
              "planted_tests": {from_reader: "def helper():\n"
                                        "    from factory.sample_planted import _keep_wip\n"}}
    assert f55.unbound_reference_violations(**inside, absent=from_entry) == []
    assert f55.unbound_reference_violations(**inside, absent=(
        (from_reader, "<module>", module, "_keep_wip", "a proof: asked for on purpose"),)) == [
        f"{from_reader}:2: the from-import of `_keep_wip` on `{module}`: "
        "the module binds no such name",
        f"{from_reader}: <module>: an absence entry that matches no reference — "
        "a proof: asked for on purpose"]
    # the same reference in the same scope, on another module: not its either
    elsewhere = {**moved, "planted_tests": {
        reader: head.replace("sample_planted", "sample_other") + "    \n" + the_line}}
    named = (f"{reader}:6: hasattr of `build_pr_body` on `{other}`: "
             "the module binds no such name")
    assert f55.unbound_reference_violations(**elsewhere, absent=entry) == [named, stale]


def test_a_name_set_on_a_module_by_plain_assignment_is_a_seam():
    """F-55 S3-7 (the list's item 7): a plain assignment of a factory
    module's attribute — ``mod.name = value``, an unpacked, an annotated or
    an augmented one — is a seam, judged as a ``setattr`` call is: the
    module binds the name and something reads it through that module, and
    the family it stands in still reaches every reader it reached at the
    base. An attribute of anything else is no seam.
    """
    read, unread = "factory.sample_planted", "factory.sample_unread"
    shapes, dead, objects = ("tests/_planted_f55_assign_shapes.py",
                             "tests/_planted_f55_assign_dead.py",
                             "tests/_planted_f55_assign_objects.py")
    rounds, whole = "tests/_planted_f55_assign_rounds.py", "tests/_planted_f55_assign_whole.py"
    mixed = "tests/_planted_f55_assign_mixed.py"
    head = "import factory.sample_planted as sample\n\n\ndef test_planted():\n"
    clock = ("import factory.orchestrator as orch\n"
             "from factory.pipeline import acceptrecovery, gaterun\n\n\n"
             "def test_two_rounds():\n    clock, later = object(), object()\n"
             "    orch.time = clock\n    gaterun.time = clock\n    acceptrecovery.time = clock\n"
             "    run()\n    orch.time = later\n    acceptrecovery.time = later\n")
    report = f55.seam_report(
        planted_tests={
            shapes: head + "    sample.VALUE = 2\n"
                          "    sample.VALUE, sample.LOAD = 2, 3\n"
                          "    sample.VALUE: int = 2\n"
                          "    sample.LOAD += 1\n"
                          "    sample.VALUE: int\n",
            dead: head.replace("sample_planted", "sample_unread")
                      + "    sample.VALUE = 2\n    sample.LOAD = 3\n    sample.OTHER = 4\n",
            objects: "import json\n\n\nclass Helper:\n    def set(self):\n"
                     "        self.calls = 1\n        json.dumps = 2\n",
            rounds: clock,
            whole: clock.replace("    orch.time = later\n    acceptrecovery.time = later\n",
                                 "    orch.time = later\n    gaterun.time = later\n"
                                 "    acceptrecovery.time = later\n"),
            mixed: "import factory.pipeline.gaterun as gaterun\n"
                   "from factory.pipeline import acceptrecovery\n\n\n"
                   "def test_mixed(monkeypatch):\n    clock = object()\n"
                   "    monkeypatch.setattr(\"factory.orchestrator.time\", clock)\n"
                   "    gaterun.time = clock\n    acceptrecovery.time = clock\n"},
        planted_modules={read: "VALUE = 1\nLOAD = 1\ndef reads():\n    return VALUE, LOAD\n",
                         unread: "VALUE = 1\nLOAD = 1\n"})

    def of(path: str, status: str | None = None) -> list:
        """The rendered seams of one planted file — of one status when asked."""
        return sorted(seam.render() for seam in report
                      if seam.file == path and (status is None or seam.status == status))

    # every shape is a seam with its line, its module and its name; an annotation alone is none
    listed = sorted(((seam.line, seam.target, seam.name) for seam in report if seam.file == shapes),
                    key=lambda row: (row[0], row[2]))
    assert listed == [(5, read, "VALUE"), (6, read, "LOAD"), (6, read, "VALUE"),
                      (7, read, "VALUE"), (8, read, "LOAD")], of(shapes)
    assert of(shapes, f55.DEAD) == [], of(shapes, f55.DEAD)
    # a setattr seam's rule: dead when nothing reads the name through the module, or it is unbound
    binds = (f"`{unread}` binds `VALUE` but nothing reads it through that module",
             f"`{unread}` binds `LOAD` but nothing reads it through that module",
             f"no attribute `OTHER` on `{unread}`")
    expected = [f"{dead}:{line}: violation {unread}.{name}: {reason}"
                for line, name, reason in ((5, "VALUE", binds[0]), (6, "LOAD", binds[1]),
                                           (7, "OTHER", binds[2]))]
    assert of(dead, f55.DEAD) == expected, of(dead, f55.DEAD)
    # an attribute of something that is not a factory module is no seam
    assert of(objects) == [], of(objects)
    # a family set by plain assignments is judged as the setattr form beside it is: the clock's
    # second round without its gaterun twin is a partial family, and both its seams are named
    flagged = sorted((seam.line, seam.target) for seam in report
                     if seam.file == rounds and seam.status == f55.DEAD)
    assert flagged == [(11, "factory.orchestrator"),
                       (12, "factory.pipeline.acceptrecovery")], of(rounds, f55.DEAD)
    assert of(whole, f55.DEAD) == [], of(whole, f55.DEAD)
    # a setattr seam and plain assignments on one name, next to each other: ONE family, judged whole
    family = sorted(((seam.line, seam.target) for seam in report
                     if seam.file == mixed and seam.name == "time"))
    assert family == [(7, "factory.orchestrator"), (8, "factory.pipeline.gaterun"),
                      (9, "factory.pipeline.acceptrecovery")], of(mixed)
    assert of(mixed, f55.DEAD) == [], of(mixed, f55.DEAD)



# ================================================ S4: the docs guard reads the package ============


def test_a_docstring_or_a_comment_naming_a_moved_name_at_its_old_home_is_a_violation(tmp_path):
    """F-55 S4, AC-7 (the reviewer, 2026-12-25 09:36): the docs guard also
    reads the package's own text — docstrings by ast, comments by tokenize —
    and a dotted reference ``factory.<old>.<name>`` to a moved name is a
    violation. Each kind and each half, named by its file and its line; the
    new home, a bare name, a longer name and a string that is no docstring
    are no violation; a file outside the two roots is not read; a module
    that bound a name of its own at the base is no old home (the reviewer,
    10:02: ``factory.eval.REASON_CAP`` is no violation,
    ``factory.orchestrator.REASON_CAP`` is one)."""
    old_fn = "factory.orchestrator.run_verifier_fanout"
    new_fn = "factory.pipeline.reviewrun.run_verifier_fanout"
    functions = {"run_verifier_fanout": "factory/pipeline/reviewrun.py"}
    constants = {("factory/runs.py", "GIT_HARDENING"): ["factory/gitcmd.py"]}
    (tmp_path / "factory").mkdir()
    (tmp_path / "tests" / "_support").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    a = tmp_path / "factory" / "a.py"
    a.write_text(
        f'"""The queue\'s own reviews run {old_fn}."""\n'
        "# the hardening was factory.runs.GIT_HARDENING\n"
        "VALUE = 1\n"
        "\n"
        "\n"
        "class Holder:\n"
        '    """A class docstring naming factory.runs.GIT_HARDENING."""\n'
        "\n"
        "    def one(self):\n"
        f'        """A function docstring naming {old_fn}."""\n'
        "        return None\n"
        "\n"
        "    def two(self):\n"
        f'        """The new home, {new_fn}, and the bare name run_verifier_fanout."""\n'
        f'        return "{old_fn}"  # a string that is no docstring\n', encoding="utf-8")
    (tmp_path / "factory" / "b.py").write_text(
        "# a longer name is another name: factory.orchestrator.run_verifier_fanout_x\n"
        "# the constant under its new home: factory.gitcmd.GIT_HARDENING\n", encoding="utf-8")
    support = tmp_path / "tests" / "_support" / "c.py"
    support.write_text(f'"""Tests name {old_fn} too."""\n', encoding="utf-8")
    (tmp_path / "scripts" / "d.py").write_text(
        f'"""{old_fn}: outside the two roots."""\n', encoding="utf-8")
    tail = "` at its old home; its home is "
    named_fn = f"`{old_fn}{tail}factory/pipeline/reviewrun.py"
    named_const = "`factory.runs.GIT_HARDENING" + tail + "factory/gitcmd.py"
    assert f55.code_doc_violations(repo=tmp_path, functions=functions, constants=constants) == [
        "factory/a.py:1: a docstring names " + named_fn,
        "factory/a.py:2: a comment names " + named_const,
        "factory/a.py:7: a docstring names " + named_const,
        "factory/a.py:10: a docstring names " + named_fn,
        "tests/_support/c.py:1: a docstring names " + named_fn,
    ]
    # the pair: with the old homes gone from the files that named them, nothing is named
    a.write_text(
        f'"""The queue\'s own reviews run {new_fn}."""\n'
        "# the hardening is factory.gitcmd.GIT_HARDENING\n"
        "VALUE = 1\n", encoding="utf-8")
    support.write_text(f'"""Tests name {new_fn} too."""\n', encoding="utf-8")
    assert f55.code_doc_violations(repo=tmp_path, functions=functions, constants=constants) == []
    # a module that bound a name of its own at the base is no old home; the module the name left is
    old_cap, new_cap = "factory.orchestrator.REASON_CAP", "factory/pipeline/accounting.py"
    own = tmp_path / "factory" / "own.py"
    own.write_text('"""factory.eval.REASON_CAP and factory.scoperequest.REASON_CAP are their\n'
                   "own modules' constants.\n"
                   '"""\n'
                   "\n"
                   "def g():\n"
                   f'    """But {old_cap} is the home it left."""\n', encoding="utf-8")
    caps = {("factory/orchestrator.py", "REASON_CAP"): [new_cap]}
    assert f55.code_doc_violations(repo=tmp_path, functions={}, constants=caps) == [
        f"factory/own.py:6: a docstring names `{old_cap}` at its old home; its home is {new_cap}"]
    own.unlink()
    # a file that is no Python is named, never skipped: the guard read it and could not
    (tmp_path / "factory" / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    named = f55.code_doc_violations(repo=tmp_path, functions=functions, constants=constants)
    assert len(named) == 1, named
    assert named[0].startswith("factory/broken.py:0: not read as Python: "), named


def test_a_constant_still_bound_at_its_base_home_is_not_moved():
    """F-55 S4 (the reviewer, 2026-12-25 09:44 and 10:02): a constant is moved
    when it LEFT its base home — bound there no longer — and its homes are
    the NEW ones only, the modules that did not bind it at the base. One
    planted at a new module while still bound at its base home is not moved
    and is not listed; one that left is listed with its new homes; a name
    bound in two modules at the base that left one of them is listed for
    that one and not for the other; a name that left and is bound nowhere
    new is gone, not moved."""
    at_base = {"factory/runs.py": {"GIT_HARDENING", "RUN_ID_RE", "STAYS"},
               "factory/orchestrator.py": {"_IDENTITY", "RUN_ID_RE", "REASON_CAP"},
               "factory/eval.py": {"REASON_CAP"}, "factory/scoperequest.py": {"REASON_CAP"}}
    planted = {"factory/runs.py": {"GIT_HARDENING", "RUN_ID_RE", "STAYS"},
               "factory/gitcmd.py": {"GIT_HARDENING"},
               "factory/orchestrator.py": {"_IDENTITY", "RUN_ID_RE", "REASON_CAP"},
               "factory/eval.py": {"REASON_CAP"}, "factory/scoperequest.py": {"REASON_CAP"}}
    assert f55._moved_constants_of(at_base, planted) == {}
    left = {"factory/runs.py": {"STAYS"},
            "factory/gitcmd.py": {"GIT_HARDENING"},
            "factory/pipeline/sweep.py": {"_IDENTITY"},
            "factory/pipeline/acceptrecovery.py": {"RUN_ID_RE"},
            "factory/pipeline/accounting.py": {"REASON_CAP"},
            "factory/eval.py": {"REASON_CAP"}, "factory/scoperequest.py": {"REASON_CAP"}}
    assert f55._moved_constants_of(at_base, left) == {
        ("factory/orchestrator.py", "REASON_CAP"): ["factory/pipeline/accounting.py"],
        ("factory/orchestrator.py", "RUN_ID_RE"): ["factory/pipeline/acceptrecovery.py"],
        ("factory/orchestrator.py", "_IDENTITY"): ["factory/pipeline/sweep.py"],
        ("factory/runs.py", "GIT_HARDENING"): ["factory/gitcmd.py"],
        ("factory/runs.py", "RUN_ID_RE"): ["factory/pipeline/acceptrecovery.py"],
    }
    assert f55._moved_constants_of({"factory/runs.py": {"GONE"}}, {"factory/runs.py": set()}) == {}
    # gone into another module's own name only: no new home, so no move
    only_own = {"factory/orchestrator.py": set(), "factory/eval.py": {"REASON_CAP"}}
    kept = f55._moved_constants_of(at_base, only_own)
    assert ("factory/orchestrator.py", "REASON_CAP") not in kept


def test_module_level_assignments_are_read_by_ast():
    """F-55 S4: what counts as a constant's binding — a plain assignment, the
    plain names of a tuple target at any depth, a starred name among them, an
    annotated name with a value, a name bound to a callable (the reviewer,
    10:02: ``ci_clock`` and ``ci_sleep`` count); not an annotated name
    without one, an import, a function, a class, a name bound inside a
    function or a class, a dotted path or a subscript."""
    import ast

    tree = ast.parse("import os\n"
                     "PLAIN = 1\n"
                     "TUPLE_A, TUPLE_B = 2, 3\n"
                     "NESTED_A, (NESTED_B, *REST) = 1, (2, 3, 4)\n"
                     "ANNOTATED: int = 4\n"
                     "NOTHING: int\n"
                     "BOUND_CALLABLE = time.monotonic\n"
                     "obj.ATTR = 7\n"
                     "holder[0] = 8\n"
                     "def function():\n    INNER = 5\n"
                     "class Klass:\n    MEMBER = 6\n")
    assert f55._module_level_assignments(tree) == {
        "PLAIN", "TUPLE_A", "TUPLE_B", "NESTED_A", "NESTED_B", "REST",
        "ANNOTATED", "BOUND_CALLABLE"}


def test_the_package_s_own_text_names_no_moved_name_at_its_old_home():
    """F-55 S4, AC-7: on the tree as it stands, no docstring and no comment
    under ``factory/`` or ``tests/_support/`` names a moved name at its old
    home. Red on the text before the sweep — a function's home, a constant's
    in a docstring and a constant's in a comment — and green after it."""
    assert not f55.code_doc_violations(), "\n".join(f55.code_doc_violations())


# ================================================ S4: the scope of a reference is pinned ==========


def test_the_scope_of_a_reference_is_what_an_absence_entry_names():
    """F-55 S3-7 (the list's item 1), the scope's own form: a reference's
    scope is ``<module>`` at a file's top level, and elsewhere the names of
    the functions enclosing it, outermost first, joined by ``.`` — the scope
    an absence entry names. So an entry scoped ``<module>`` lets a top-level
    reference through and an entry of another scope does not, and a
    reference in a nested function is let through by ``outer.inner``, not by
    ``inner.outer``. The scope is read through the guard's own tuples too,
    so that a wrong one is named as the scope it got. (Pinned in S4: at
    S3-8's head no test told the scope's fallback — a plant renaming it
    survived the battery.)"""
    module, reader = "factory.sample_planted", "tests/test_planted_scope.py"
    bound = {module: "VALUE = 1\n"}
    top = f"import {module} as sample\nassert not hasattr(sample, \"build_pr_body\")\n"
    nested = (f"import {module} as sample\n\n\ndef outer():\n    def inner():\n"
              "        assert not hasattr(sample, \"build_pr_body\")\n")

    def scopes(text: str) -> list:
        """(line, scope) of every reference the guard finds in the planted file."""
        world = f55._World(planted_tests={reader: text}, planted_modules=bound)
        return [(line, scope) for line, scope, *_ in f55._unbound_in(world, reader)]

    def entry(scope: str) -> tuple:
        return ((reader, scope, module, "build_pr_body", "a proof: asked for on purpose"),)

    def stale(scope: str) -> str:
        return (f"{reader}: {scope}: an absence entry that matches no reference — "
                "a proof: asked for on purpose")

    # the scope AS THE GUARD READS IT: "<module>" at a file's top level; the enclosing
    # functions outermost first, joined by "."
    got = scopes(top)
    assert got == [(2, "<module>")], (
        f"a reference at a file's top level is scoped {got!r}, not [(2, '<module>')]")
    got = scopes(nested)
    assert got == [(6, "outer.inner")], (
        f"a reference in a nested function is scoped {got!r}, not [(6, 'outer.inner')]")
    # and what that keys: an absence entry lets a reference through only in its scope
    the_read = {"planted_tests": {reader: top}, "planted_modules": bound, "keys": (reader,)}
    named = (f"{reader}:2: hasattr of `build_pr_body` on `{module}`: "
             "the module binds no such name")
    assert f55.unbound_reference_violations(**the_read) == [named]
    let_through = f55.unbound_reference_violations(**the_read, absent=entry("<module>"))
    assert let_through == [], "an entry scoped <module> lets a top-level reference through"
    assert f55.unbound_reference_violations(**the_read, absent=entry("test_planted")) == [
        named, stale("test_planted")]
    the_nested = {**the_read, "planted_tests": {reader: nested}}
    nested_named = (f"{reader}:6: hasattr of `build_pr_body` on `{module}`: "
                    "the module binds no such name")
    let_through = f55.unbound_reference_violations(**the_nested, absent=entry("outer.inner"))
    assert let_through == [], (
        "an entry scoped outer.inner lets a nested function's reference through")
    assert f55.unbound_reference_violations(**the_nested, absent=entry("inner.outer")) == [
        nested_named, stale("inner.outer")]


# ================================================ S4: the guard's readers are told ===============


def test_what_the_package_s_text_names_is_carried_by_doc_violations(monkeypatch):
    """F-55 S4: ``test_ac_7`` reads the package's own text through
    ``doc_violations()``: what ``code_doc_violations()`` names is in its
    list. The reader is replaced by its name in the guard's module, so that
    the line which carries its result into the list is what this test tells
    — dropped, the list is empty and this is red. The documents half reads
    clean on the tree, as ``test_ac_7`` reads."""
    named = "planted:1: a docstring names a moved name at its old home"
    monkeypatch.setattr(f55, "code_doc_violations", lambda *args, **kwargs: [named])
    assert f55.doc_violations() == [named]


def test_the_moved_constants_are_read_off_the_base_and_the_tree():
    """F-55 S4: ``moved_constants()`` reads the base by history and the tree
    as it sits — the three readers no test had called on the real repository
    (``assignments_at_base``, ``assignments_now``, ``moved_constants``). The
    facts were read off the base and the tree by a tool before this test was
    written, and its lines were written from that reading: a constant that
    left its module has its new home alone, and eval.py and scoperequest.py
    keep their own REASON_CAP, so neither is a key for it."""
    moved_constants = f55.moved_constants()
    assert moved_constants[("factory/runs.py", "GIT_HARDENING")] == ["factory/gitcmd.py"]
    cap_homes = ["factory/pipeline/accounting.py"]
    assert moved_constants[("factory/orchestrator.py", "REASON_CAP")] == cap_homes
    assert ("factory/eval.py", "REASON_CAP") not in moved_constants, (
        "factory/eval.py keeps its own REASON_CAP")
    assert ("factory/scoperequest.py", "REASON_CAP") not in moved_constants, (
        "factory/scoperequest.py keeps its own REASON_CAP")
