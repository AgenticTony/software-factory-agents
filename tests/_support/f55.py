"""F-55 test support: the guards that prove the orchestrator split is a move.

The guards land in slice S1, before any code moves, and pass on the
unsplit code (BUILD-ORDER §F-55, AC-4). Each one names, at ``file:line``,
the mistake a move makes:

* :func:`seam_report` — seam integrity (AC-4a). Every ``*.setattr(...)``
  call in ``tests/`` — and every plain assignment of a factory module's
  attribute, judged as the call is (F-55 S3-7) — is resolved; a seam whose
  target is a factory module must name an attribute that exists on that
  module AND that is read at call time through that module's namespace —
  by every reader it reached at the F-55 base (:func:`_partial_seam`).
* :func:`fence_violations` — fence coverage (AC-4b). Every module holding
  the orchestrator's code is matched by ``paths.protected`` and by each
  risk glob that matched ``orchestrator.py`` at the F-55 base.
* :func:`golden_artifacts` and :func:`normalise` — the golden runs
  (AC-4c): scripted end-to-end runs recording the stored report, the
  trace, the fix list and the PR body, byte for byte.

Reading of AC-4a's "the module's own code reads it" (recorded in
``.factory/BOOTSTRAP.md`` §F-55): a name is read when the module's own
code loads it, OR when another factory module loads it as an attribute of
that module — ``approvals.recorded_repos(root)`` — where the alias
resolves through the READER'S OWN import binding to the module, never by
the identifier's text. Both are call-time reads of the module's global.
A from-import copy in another module is not: it reads the importer's own
global, so a patch on the defining module never reaches it. That is the
AC's stated purpose — "so a patch left on a name's old home fails instead
of silently patching nothing".

Followed through a move (review, round 1): read is not enough. After a
move ``orchestrator.py`` may import ``N`` and still call it — a seam on
``orchestrator.N`` reads live — while the functions that moved read ``N``
through their new module's own global, which that patch never touches. So
a seam on ``module.name`` is live only while every function that read
``name`` through a module at the base still reads it through ``module``
(a function split into helpers where it lives reaches it through them).

* :func:`note_outcome` and :func:`outcome_violations` — AC-6: no test
  the base collected is skipped or xfailed that a run at the base ran. The
  hooks in ``tests/conftest.py`` record every such outcome of a run — a
  skip raised in a helper included, where the static census is blind — and
  the xdist controller holds them against ``tests/_support/f55_skips_base.txt``.
  A test added since the base is not judged.

Nothing here imports a test module.
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import difflib
import errno
import fcntl
import fnmatch
import functools
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tokenize
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from _support.f72 import IMPL_GOOD, OFF_PEAK, Env72, Seats, _finding, _verdict
from _support.f76 import Env76

REPO = Path(__file__).resolve().parents[2]

#: The commit the split is measured from: the ``main`` commit this branch
#: last merged. Every "at the base" in this work order means this commit.
#: Owner's amendment of 2026-12-10 (#236): each merge of main moves it, and
#: the pin list and every recorded baseline are re-derived from that commit
#: in the same merge. It was ca4350c, main after the F-128 reconcile, until
#: 9f09a68 was merged, 9f09a68 until 74d94e9 was, and 74d94e9 until 36b5d7e was.
BASE_COMMIT = "36b5d7e7d21a79b5f95c120efe9eb15caf2f69fb"

ORCHESTRATOR = "factory/orchestrator.py"
DIFFWINDOW = "factory/pipeline/diffwindow.py"
PIPELINE_DIR = "factory/pipeline"
FACTORY = "factory"

DEAD = "violation"
LIVE = "ok"
IRRELEVANT = "skipped"


# --------------------------------------------------------------------------
# AC-4(a): seam integrity
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Seam:
    """One seam in ``tests/`` — a ``*.setattr(...)`` call, or a plain assignment
    of a factory module's attribute — as the guard resolved it."""

    file: str
    line: int
    target: str  # the factory module patched, or "" when unresolvable
    name: str  # the attribute patched, or "" when held in a variable
    status: str  # LIVE, IRRELEVANT or DEAD
    reason: str

    def render(self) -> str:
        return f"{self.file}:{self.line}: {self.status} {self.target}.{self.name}: {self.reason}"


@dataclass(frozen=True)
class _Surface:
    """What a factory module's own source says about its module-level names."""

    bound: frozenset[str]  # exists on the module
    read: frozenset[str]  # loaded by the module's own code
    imports: dict[str, str]  # module-level import bindings: name -> origin
    classes: frozenset[str]  # module-level class statements


def _import_bindings(node: ast.Import | ast.ImportFrom) -> list[tuple[str, str]]:
    """``(bound name, dotted origin)`` for each name an import binds.

    ``import a.b`` binds ``a`` to the package ``a``; ``import a.b as c``
    binds ``c`` to ``a.b``; ``from a.b import x`` binds ``x`` to ``a.b.x``
    (a module or an object — the caller tells them apart). A relative
    import binds an origin no resolver here follows (``.``).
    """
    if isinstance(node, ast.Import):
        return [(a.asname or a.name.split(".")[0], a.name if a.asname else a.name.split(".")[0])
                for a in node.names]
    base = (("." * node.level) if node.level else "") + (node.module or "")
    return [((a.asname or a.name), f"{base}.{a.name}" if base else a.name)
            for a in node.names]


def _own_nodes(node: ast.AST) -> Iterable[ast.AST]:
    """Every descendant of ``node`` that shares its variable scope.

    A nested def, lambda or class is yielded itself (it binds a name in
    the enclosing scope) but the walk does not enter it: its locals and
    its class body belong to another scope.
    """
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        yield child
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(child))


class _Scope:
    """The names one variable scope (a function's, or the module's) binds."""

    def __init__(self, node: ast.AST) -> None:
        self.imports: dict[str, set[str]] = {}
        self.aliases: dict[str, list[ast.expr]] = {}
        self.stores: set[str] = set()  # every name stored here, comprehension targets too
        # … bound in THIS scope: a comprehension target is not, it binds in the
        # comprehension's own scope — and one that shares its name with a local
        # of this scope does not unbind that local (F-55 review, round 2).
        self.own_stores: set[str] = set()
        self.classes: set[str] = set()
        self.globals: set[str] = set()  # declared global or nonlocal: not this scope's own
        self.global_names: set[str] = set()
        self.nonlocal_names: set[str] = set()
        self.comprehension_targets: set[str] = set()  # bound in the comprehension's own scope
        # Filled by :func:`_scopes_of` once every scope exists — ``name ->
        # "global" | "nonlocal"`` — for a binding of THIS scope that a
        # nested scope rebinds: a function's ``global`` store into the
        # module's, a nested function's ``nonlocal`` store into its
        # enclosing function's. Either could be meant where the alias stands.
        self.rebound: dict[str, str] = {}
        args = getattr(node, "args", None)
        if args is not None:  # a function or lambda: its parameters are locals
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg,
                        args.kwarg):
                if arg is not None:
                    self.stores.add(arg.arg)
                    self.own_stores.add(arg.arg)
        comprehension_ids = set()
        for child in _own_nodes(node):
            if isinstance(child, ast.comprehension):
                comprehension_ids.update(id(n) for n in ast.walk(child.target))
        for child in _own_nodes(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                for name, origin in _import_bindings(child):
                    self.imports.setdefault(name, set()).add(origin)
            elif isinstance(child, ast.Assign):
                for target in child.targets:
                    if isinstance(target, ast.Name):
                        self.aliases.setdefault(target.id, []).append(child.value)
                    else:
                        self.stores.update(
                            n.id for n in ast.walk(target)
                            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
            elif isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                if child.value is None:
                    self.stores.add(child.target.id)
                    self.own_stores.add(child.target.id)
                else:
                    self.aliases.setdefault(child.target.id, []).append(child.value)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.stores.add(child.name)  # a nested def binds its name here
                self.own_stores.add(child.name)
            elif isinstance(child, ast.ClassDef):
                self.classes.add(child.name)
                self.stores.add(child.name)
                self.own_stores.add(child.name)
            elif isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del)):
                self.stores.add(child.id)
                if id(child) in comprehension_ids:
                    self.comprehension_targets.add(child.id)
                else:
                    self.own_stores.add(child.id)
            elif isinstance(child, ast.ExceptHandler) and child.name:
                self.stores.add(child.name)
                self.own_stores.add(child.name)
            elif isinstance(child, (ast.MatchAs, ast.MatchStar)) and child.name:
                self.stores.add(child.name)
                self.own_stores.add(child.name)
            elif isinstance(child, ast.MatchMapping) and child.rest:
                self.stores.add(child.rest)
                self.own_stores.add(child.rest)
            elif isinstance(child, ast.Global):
                self.globals.update(child.names)
                self.global_names.update(child.names)
            elif isinstance(child, ast.Nonlocal):
                self.globals.update(child.names)
                self.nonlocal_names.update(child.names)


def _dotted(node: ast.expr) -> str | None:
    """``a.b.c`` for a chain of Names and Attributes, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _scopes_of(tree: ast.Module) -> dict:
    """``node -> _Scope`` for the module, every function and lambda in it
    and every class — built once per tree and kept ON the tree, so the
    scopes live exactly as long as it and can never alias another's."""
    scopes = getattr(tree, "_f55_scopes", None)
    if scopes is None:
        scopes = {tree: _Scope(tree)}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda,
                                 ast.ClassDef)):
                scopes[node] = _Scope(node)
        _note_rebinds(tree, scopes)
        tree._f55_scopes = scopes
    return scopes


def _scope_bindings(scope: _Scope) -> frozenset:
    """Every name a scope binds, however it does: a store, an alias, an
    import, a class."""
    return frozenset(scope.own_stores | scope.aliases.keys() | scope.imports.keys()
                     | scope.classes)


def _note_rebinds(tree: ast.Module, scopes: dict) -> None:
    """Tell each scope which of its bindings a NESTED scope rebinds.

    A function that declares ``global X`` and binds ``X`` rebinds the
    MODULE's ``X``; one that declares ``nonlocal X`` and binds it rebinds
    the nearest enclosing function's that binds ``X``. Where that function
    has run, the name is no longer what it was imported as — so the scope
    holding the binding is told, and resolves the name to neither (review,
    round 1, B1; the ``nonlocal`` side is its sibling). A declaration with
    no binding behind it rebinds nothing.
    """
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def enclosing_function(node: ast.AST) -> ast.AST | None:
        node = parents.get(node)
        while node is not None and not isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            node = parents.get(node)
        return node

    for node, scope in scopes.items():
        if node is tree:
            continue  # the module binds its own names; nothing is nested in it
        bound = _scope_bindings(scope)
        for name in sorted(scope.global_names & bound):
            scopes[tree].rebound.setdefault(name, "global")
        for name in sorted(scope.nonlocal_names & bound):
            holder = enclosing_function(node)
            while holder is not None and name not in _scope_bindings(scopes[holder]):
                holder = enclosing_function(holder)
            if holder is not None:
                scopes[holder].rebound.setdefault(name, "nonlocal")


_OUTER_SCOPE = ("annotation", "returns")  # never evaluated under PEP 563


def _function_bindings(node: ast.AST, scopes: dict) -> frozenset:
    """The names a function binds for the code inside it: parameters,
    assignments, augmented assignments and walruses, for/with/except/match
    targets, function-local imports, nested def and class names — except
    comprehension targets (they bind in the comprehension's own scope, and
    the comprehension's own reads are resolved there) and what it declares
    ``global``. A load of one of these inside the function is not a read of
    the module global. A comprehension target that shares its name with a
    local of the function does not hide that local: outside the
    comprehension the name is still the function's."""
    scope = scopes[node]
    return frozenset((scope.own_stores | scope.aliases.keys() | scope.imports.keys()
                      | scope.classes) - scope.global_names)


def _comprehension_targets(generator: ast.comprehension) -> frozenset:
    return frozenset(n.id for n in ast.walk(generator.target)
                     if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))


def _items(value) -> list:
    """The AST nodes in a field's value (a node, a list, or a plain constant)."""
    if isinstance(value, ast.AST):
        return [value]
    if not isinstance(value, list):
        return []
    return [child for child in value if isinstance(child, ast.AST)]


def _read_map(tree: ast.Module) -> tuple:
    """``(module_reads, by_function, calls)`` for one module.

    ``module_reads``: the names the module's own code loads as MODULE
    globals. ``by_function[function]``: the same for a top-level function
    and everything nested in it — for a method the key is ``Class.method``
    (a class moves with its methods). ``calls[function]``: the names it
    calls by bare name.

    Scope-aware (review B2): a load inside a function of a name that
    function binds — a parameter, a local, a function-local import — is
    not a read of the module global (``def _f(N): N()`` reads no global
    ``N``); the same holds inside a class body and a comprehension. Default
    values and decorators are evaluated in the ENCLOSING scope; annotations
    are never evaluated (``from __future__ import annotations``).
    """
    module_reads: set = set()
    by_function: dict = {}
    by_calls: dict = {}
    scopes = _scopes_of(tree)

    def load(name: str, shadow: tuple, owner) -> None:
        if any(name in bound for bound in shadow):
            return
        module_reads.add(name)
        if owner is not None:
            by_function.setdefault(owner, set()).add(name)

    def visit(node: ast.AST, shadow: tuple, owner, cls: "str | None") -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # A nested read is the outer function's. At module level the
            # reader is the function itself, or ``Class.method`` inside a class.
            inner = owner if owner is not None else (
                f"{cls}.{node.name}" if cls is not None else node.name)
            for field, value in ast.iter_fields(node):
                if field == "body":
                    nested = shadow + (_function_bindings(node, scopes),)
                    for child in value:
                        visit(child, nested, inner, cls)
                elif field != "returns":  # args, decorators: the enclosing scope
                    for child in _items(value):
                        visit(child, shadow, owner, cls)
            return
        if isinstance(node, ast.Lambda):
            for field, value in ast.iter_fields(node):
                if field == "body":
                    nested = shadow + (_function_bindings(node, scopes),)
                    for child in _items(value):
                        visit(child, nested, owner, cls)
                elif field != "returns":
                    for child in _items(value):
                        visit(child, shadow, owner, cls)
            return
        if isinstance(node, ast.ClassDef):
            scope = scopes[node]
            bound = frozenset(scope.own_stores | scope.aliases.keys()
                              | scope.imports.keys() | scope.classes)
            inside = None if owner is not None else (
                node.name if cls is None else f"{cls}.{node.name}")
            for field, value in ast.iter_fields(node):
                if field == "body":
                    for child in value:
                        visit(child, shadow + (bound,), owner, inside)
                else:  # bases, keywords, decorators: the enclosing scope
                    for child in _items(value):
                        visit(child, shadow, owner, cls)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            first, *rest = node.generators
            visit(first.iter, shadow, owner, cls)  # evaluated outside its scope
            nested = shadow + (_comprehension_targets(first),)
            for condition in first.ifs:
                visit(condition, nested, owner, cls)
            for generator in rest:
                visit(generator.iter, nested, owner, cls)
                nested += (_comprehension_targets(generator),)
                for condition in generator.ifs:
                    visit(condition, nested, owner, cls)
            for field in ("elt", "key", "value"):
                if hasattr(node, field):
                    visit(getattr(node, field), nested, owner, cls)
            return
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and owner is not None:
            by_calls.setdefault(owner, set()).add(node.func.id)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            load(node.id, shadow, owner)
            return
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            load(node.target.id, shadow, owner)  # ``x += 1`` reads x
        for field, value in ast.iter_fields(node):
            if field in _OUTER_SCOPE:
                continue
            if isinstance(value, ast.AST):
                visit(value, shadow, owner, cls)
            elif isinstance(value, list):
                for child in value:
                    if isinstance(child, ast.AST):
                        visit(child, shadow, owner, cls)

    visit(tree, (), None, None)
    return module_reads, by_function, by_calls


def _top_level_functions(tree: ast.Module) -> frozenset:
    """Every key ``by_function`` can hold for the module: its top-level
    functions, and the methods of its top-level classes as ``Class.method``
    (``Outer.Inner.method`` for a nested class)."""
    keys: set = set()

    def visit_class(node: ast.ClassDef, prefix: str) -> None:
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                keys.add(f"{prefix}.{child.name}")
            elif isinstance(child, ast.ClassDef):
                visit_class(child, f"{prefix}.{child.name}")

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            keys.add(node.name)
        elif isinstance(node, ast.ClassDef):
            visit_class(node, node.name)
    return frozenset(keys)


# What a process never sees change mid-run: the parsed tree, the surface
# and the binder of every file on disk. A mutation run is a fresh process, and
# so is each xdist worker. Only PLANTED sources are held per world. What a
# test CAN plant — REPO and BASE_COMMIT — is never cached without its key
# (F-55 S2c-4): the package's files per repo (`_FACTORY_FILES_OF`), the world,
# the read-through map, the base's module paths, trees and read maps per repo
# and base (`_world_of`, `_through_of`, `_base_module_paths_of`,
# `_base_module_tree_of`, `_base_module_read_map_of`).
_TREES: dict = {}
_SURFACES: dict = {}
_BINDERS: dict = {}
_READ_MAPS: dict = {}
_INDEXES: dict = {}
_FACTORY_FILES: dict | None = None
_FACTORY_FILES_OF: dict = {}   # each repo's package, by repo (a test plants REPO; S2c-3)


def _read_map_of(path: Path) -> tuple:
    if path not in _READ_MAPS:
        _READ_MAPS[path] = _read_map(_file_tree(path))
    return _READ_MAPS[path]


def _index_of(tree: ast.Module) -> dict:
    """One module's readers-by-name and each function's reachable reads."""
    _, by_function, by_calls = _read_map(tree)
    reachable: dict = {}

    def closure(function: str, seen: frozenset) -> frozenset:
        if function in seen:
            return frozenset()
        total = set(by_function.get(function, ()))
        for callee in by_calls.get(function, ()):
            total |= closure(callee, seen | {function})
        return frozenset(total)

    for function in set(by_function) | set(by_calls):
        reachable[function] = closure(function, frozenset())
    readers: dict = {}
    for function, reads in by_function.items():
        for name in reads:
            readers.setdefault(name, set()).add(function)
    return {"readers": readers, "reachable": reachable}


def _index_of_path(path: Path) -> dict:
    if path not in _INDEXES:
        _INDEXES[path] = _index_of(_file_tree(path))
    return _INDEXES[path]


def _file_tree(path: Path) -> ast.Module:
    if path not in _TREES:
        _TREES[path] = ast.parse(path.read_text(encoding="utf-8"))
    return _TREES[path]


def _surface_of(tree: ast.Module) -> _Surface:
    """What a module's own source says about its module-level names."""
    scope = _Scope(tree)
    bound = (set(scope.imports) | scope.own_stores | scope.classes | set(scope.aliases))
    read, _, _ = _read_map(tree)
    return _Surface(
        bound=frozenset(bound), read=frozenset(read),
        imports={name: next(iter(origins)) for name, origins in scope.imports.items()
                 if len(origins) == 1},
        classes=frozenset(scope.classes))


def _reads_through(source: str, binder: _Binder) -> list:
    """``(module, name)`` for every attribute load in one module's source
    whose object is a factory module — resolved through THIS reader's own
    import bindings (the binder's), never by the identifier's text."""
    pairs = []
    for node in ast.walk(binder.tree):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            ref = binder.chain(node.value, node)
            if ref.kind == "module" and ref.module != source:
                pairs.append((ref.module, node.attr))
    return pairs


def _now(repo: Path | None, base: str | None) -> tuple:
    """The repo and the base a reader is for: those it was given, else the
    globals AS THEY STAND NOW (F-55 S2c-4: a test plants them — never a
    default bound at import)."""
    return (REPO if repo is None else repo), (BASE_COMMIT if base is None else base)


def _file_read_through(repo: Path | None = None, base: str | None = None) -> dict:
    """The read-through map of the package as it sits on disk — of the repo
    that are ``REPO`` and ``BASE_COMMIT`` now unless a world hands its own
    (F-55 S2c-4: a test plants them); :func:`_through_of` holds the answer
    per repo and base, and a planted package layout is never cached."""
    repo, base = _now(repo, base)
    if _FACTORY_FILES is not None:      # a planted package layout: nothing of a plant is cached
        return _read_through_over(_world_of(repo, base))
    return _through_of(repo, base)


def _read_through_over(world: _World) -> dict:
    """The map itself, read now — of the package the world lists, through the
    world's binders. Not cached: the caches either side of it are keyed on
    what the world is keyed on, or nothing (a planted layout)."""
    through: dict = {}
    for dotted in sorted(world.factory_modules()):
        for module, name in _reads_through(dotted, world.binder(dotted)):
            through.setdefault(module, set()).add(name)
    return {name: frozenset(names) for name, names in through.items()}


@functools.lru_cache(maxsize=4)
def _through_of(repo: Path, base: str) -> dict:
    """The map is a fact of the files on disk — the base is in the key only
    because the world it is read through is keyed on both (S2c-4); that the
    base changes nothing here is pinned by
    ``test_the_read_through_map_follows_the_repo_and_not_the_base``."""
    return _read_through_over(_world_of(repo, base))


class _World:
    """The sources the guard reads: every ``tests/**/*.py`` file and every
    module of the ``factory`` package, plus whatever a test plants."""

    def __init__(self, planted_tests: dict[str, str] | None = None,
                 planted_modules: dict[str, str] | None = None,
                 planted_base: dict[str, str] | None = None,
                 repo: Path | None = None, base: str | None = None) -> None:
        # The repo and the base this world reads: the globals as they stand now,
        # unless the caller names them (F-55 S2c-4: a world is keyed on the two,
        # and what it is keyed on is what it reads).
        self._repo = REPO if repo is None else repo
        self._base = BASE_COMMIT if base is None else base
        self._planted_tests = dict(planted_tests or {})
        self._planted_modules = dict(planted_modules or {})
        self._planted_base = dict(planted_base or {})  # a planted module's source AT THE BASE
        self._trees: dict = {}
        self._binders: dict = {}
        self._surfaces: dict = {}
        self._read_maps: dict = {}
        self._base_by_name: dict = {}
        self._base_definers: dict = {}
        self._indexes: dict = {}
        self._defined: dict = {}
        # Nothing a rule computes is kept on a world (F-55 S2c-4): the clock rules' registry and the
        # transitions rule's table are caches of the module that owns the rule, keyed on the world.

    def _planted(self, key: str) -> bool:
        return key in self._planted_tests or key in self._planted_modules

    # ------------------------------------------------------------ sources --
    def factory_modules(self) -> dict[str, Path]:
        if _FACTORY_FILES is not None:      # planted whole: a test's own package layout
            return _FACTORY_FILES
        if self._repo not in _FACTORY_FILES_OF:
            package = sorted((self._repo / FACTORY).rglob("*.py"))
            _FACTORY_FILES_OF[self._repo] = {_dotted_name(path, self._repo): path
                                             for path in package}
        return _FACTORY_FILES_OF[self._repo]

    def is_factory_module(self, dotted_name: str) -> bool:
        return (dotted_name in self.factory_modules()
                or dotted_name in self._planted_modules)

    def _path_of(self, key: str) -> Path:
        """The file a key names: a factory module's, or a test file's."""
        path = self.factory_modules().get(key, self._repo / key)
        assert path.is_file(), f"{key} is neither a factory module nor a test file"
        return path

    def test_sources(self) -> dict[str, str]:
        texts = {path.relative_to(self._repo).as_posix(): path.read_text(encoding="utf-8")
                 for path in sorted((self._repo / "tests").rglob("*.py"))}
        texts.update(self._planted_tests)
        return texts

    # ------------------------------------------------------------- parsing --
    def _tree(self, key: str) -> ast.Module:
        if self._planted(key):
            if key not in self._trees:
                source = (self._planted_modules | self._planted_tests)[key]
                self._trees[key] = ast.parse(source)
            return self._trees[key]
        return _file_tree(self._path_of(key))

    def binder(self, key: str) -> _Binder:
        """Scoped name resolution for one file. A file on disk never names a
        planted module, so its binder is every world's; a planted source
        resolves against the world that planted it."""
        if self._planted(key):
            if key not in self._binders:
                self._binders[key] = _Binder(self, self._tree(key))
            return self._binders[key]
        path = self._path_of(key)
        if path not in _BINDERS:
            _BINDERS[path] = _Binder(_world_of(self._repo, self._base), _file_tree(path))
        return _BINDERS[path]

    def surface(self, dotted_name: str) -> _Surface:
        if dotted_name in self._planted_modules:
            if dotted_name not in self._surfaces:
                self._surfaces[dotted_name] = _surface_of(self._tree(dotted_name))
            return self._surfaces[dotted_name]
        path = self._path_of(dotted_name)
        if path not in _SURFACES:
            _SURFACES[path] = _surface_of(_file_tree(path))
        return _SURFACES[path]

    def read_through(self) -> dict:
        """For each factory module, the names ANOTHER factory module loads
        as ``<alias>.<name>`` where the alias is that module (AC-4a's
        reading, module docstring). On disk it is one pass over the
        package; a planted reader adds to it, and nothing on disk can read
        through a module that was not there when it was written. Computed on
        each call: a world is never written after its constructor (F-55 S2c-4)."""
        if not self._planted_modules:
            return _file_read_through(self._repo, self._base)
        through = {name: set(names)
                   for name, names in _file_read_through(self._repo, self._base).items()}
        for other in sorted(self._planted_modules):
            for module, name in _reads_through(other, self.binder(other)):
                through.setdefault(module, set()).add(name)
        return {name: frozenset(names) for name, names in through.items()}

    # ------------------------------------------------------- what reads what --
    def read_map(self, dotted_name: str) -> tuple:
        """``(module_reads, by_function, calls)`` of the module as it sits
        now (:func:`_read_map`)."""
        if self._planted(dotted_name):
            if dotted_name not in self._read_maps:
                self._read_maps[dotted_name] = _read_map(self._tree(dotted_name))
            return self._read_maps[dotted_name]
        return _read_map_of(self._path_of(dotted_name))

    def base_tree(self, dotted_name: str) -> ast.Module | None:
        """The module's tree AT THE BASE — history for a real module, the
        source a test planted for a planted one, None when it did not
        exist then (every ``factory.pipeline`` module today)."""
        if dotted_name in self._planted_base:
            key = ("base", dotted_name)
            if key not in self._trees:
                self._trees[key] = ast.parse(self._planted_base[dotted_name])
            return self._trees[key]
        if dotted_name in self._planted_modules:
            return None
        path = base_module_paths(self._repo, self._base).get(dotted_name)
        return None if path is None else base_module_tree(path, self._repo, self._base)

    def base_readers(self, dotted_name: str, name: str) -> frozenset:
        """The functions of the module AT THE BASE whose code reads ``name``
        as a module global (``Class.method`` for a method)."""
        if dotted_name in self._planted_base:
            if name in self._base_by_name:  # already indexed over every base module
                return frozenset(f for f, homes in self._base_by_name[name].items()
                                 if dotted_name in homes)
        tree = self.base_tree(dotted_name)
        if tree is None:
            return frozenset()
        if dotted_name in self._planted_base:
            if dotted_name not in self._read_maps:
                self._read_maps[("base", dotted_name)] = _read_map(tree)
            by_function = self._read_maps[("base", dotted_name)][1]
        else:
            paths = base_module_paths(self._repo, self._base)
            by_function = base_module_read_map(paths[dotted_name], self._repo, self._base)[1]
        return frozenset(f for f, reads in by_function.items() if name in reads)

    def base_readers_of_name(self, name: str) -> dict:
        """``function -> the base modules in which it read ``name`` as a
        module global``, over every module at the base."""
        if name not in self._base_by_name:
            found: dict = {}
            for dotted, path in base_module_paths(self._repo, self._base).items():
                read_map = base_module_read_map(path, self._repo, self._base)[1]
                for function, reads in read_map.items():
                    if name in reads:
                        found.setdefault(function, set()).add(dotted)
            for dotted in sorted(self._planted_base):
                for function, reads in _read_map(self.base_tree(dotted))[1].items():
                    if name in reads:
                        found.setdefault(function, set()).add(dotted)
            self._base_by_name[name] = {f: frozenset(h) for f, h in found.items()}
        return self._base_by_name[name]

    def base_definers(self, function: str) -> frozenset:
        """The base modules that defined ``function`` (a top-level function,
        or ``Class.method``). Filled on its first call and kept. When the
        base defines nothing the table stays empty, so each call reads it
        again — time only, and never a wrong answer (F-55 S2c-4)."""
        if not self._defined:
            for dotted, path in base_module_paths(self._repo, self._base).items():
                for key in _top_level_functions(base_module_tree(path, self._repo, self._base)):
                    self._defined.setdefault(key, set()).add(dotted)
            for dotted in sorted(self._planted_base):
                for key in _top_level_functions(self.base_tree(dotted)):
                    self._defined.setdefault(key, set()).add(dotted)
        return frozenset(self._defined.get(function, ()))

    def index(self, dotted_name: str) -> dict:
        """``readers``: for every module-global name, the function keys that
        read it directly; ``reachable``: for every function key, the names
        it reads through the module-level functions of the same module it
        calls, transitively (a function split into helpers where it lives
        still reaches the name)."""
        if self._planted(dotted_name):
            if dotted_name not in self._indexes:
                self._indexes[dotted_name] = _index_of(self._tree(dotted_name))
            return self._indexes[dotted_name]
        return _index_of_path(self._path_of(dotted_name))

    def reading_modules(self, function: str, name: str) -> frozenset:
        """The modules where ``function`` is defined now AND reads ``name``
        as a module global, itself or through same-module helpers."""
        return frozenset(
            dotted for dotted in sorted(set(self.factory_modules()) | set(self._planted_modules))
            if name in self.index(dotted)["reachable"].get(function, ()))

    def walk(self, origin: str, parts: list[str]) -> str | None:
        """The factory module a dotted chain names, walking submodules and
        the import bindings of each module it crosses; None where the
        chain leaves the package or names an object that is not a module."""
        current = origin
        for index, part in enumerate(parts):
            if self.is_factory_module(f"{current}.{part}"):
                current = f"{current}.{part}"
                continue
            if not self.is_factory_module(current):
                return None
            bound = self.surface(current).imports.get(part)
            if bound is not None and self.is_factory_module(bound):
                return self.walk(bound, parts[index + 1:])
            return None
        return current if self.is_factory_module(current) else None


def base_module_paths(repo: Path | None = None, base: str | None = None) -> dict:
    """``dotted name -> repo-relative path`` for every factory module at the
    base — of the repo and the base that stand now (F-55 S2c-4: a test
    plants both); :func:`_base_module_paths_of` holds the answer per repo
    and base."""
    repo, base = _now(repo, base)
    return _base_module_paths_of(repo, base)


@functools.lru_cache(maxsize=4)
def _base_module_paths_of(repo: Path, base: str) -> dict:
    return {".".join(path[:-3].split("/")): path
            for path in _base_paths(repo, base)
            if path.startswith(FACTORY + "/") and path.endswith(".py")}


def _shared_world() -> _World:
    """One parsed view of the package for every read-only check (a fresh
    process sees fresh files; a mutation run is a fresh process). Not
    cached here: a test plants ``REPO`` and ``BASE_COMMIT`` (F-55 S2c-4),
    and the world's own tables — the read-through map, the base's definers
    and readers — are filled from whatever stands at their first call.
    :func:`_world_of` holds one world per repo and base."""
    return _world_of(REPO, BASE_COMMIT)


@functools.lru_cache(maxsize=4)
def _world_of(repo: Path, base: str) -> _World:
    """One world per repo and base, built to read exactly those (F-55 S2c-4):
    the package, the tests, the read-through map and the base's trees are
    the arguments', never the globals."""
    return _World(repo=repo, base=base)


def _dotted_name(path: Path, repo: Path | None = None) -> str:
    """The module's dotted name — relative to ``repo`` (the globals' ``REPO``
    unless a world names its own; F-55 S2c-4)."""
    parts = list(path.relative_to(REPO if repo is None else repo).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


@dataclass(frozen=True)
class _Ref:
    """What a dotted chain refers to, as far as static analysis can say."""

    kind: str  # "module" | "object" | "unresolved"
    module: str = ""
    why: str = ""
    is_class: bool = False  # the object is a class statement the guard saw


class _Binder:
    """Scoped name resolution for one Python file: whether a dotted chain
    names a factory module, names something else, or cannot be resolved."""

    _IMPORT_MACHINERY = frozenset({"importlib.import_module", "__import__", "import_module"})

    def __init__(self, world: _World, tree: ast.Module) -> None:
        self.world = world
        self.tree = tree
        self.parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[child] = parent
        self.scopes = _scopes_of(tree)

    def _scopes(self, at: ast.AST) -> list[_Scope]:
        """The scopes a name at ``at`` is resolved against, innermost first."""
        node = at
        found = []
        while node in self.parents:
            node = self.parents[node]
            if node in self.scopes:
                found.append(self.scopes[node])
        return found or [self.scopes[self.tree]]

    def _comprehension_bound(self, at: ast.AST) -> frozenset:
        """The names the generators of a comprehension bind around ``at``,
        in every comprehension that encloses it. A comprehension is a scope
        of its own: its targets shadow an import of the same name inside
        it, and its first iterable is evaluated outside it."""
        bound: set = set()
        node, child = at, None
        while node in self.parents:
            parent = self.parents[node]
            if isinstance(parent, (ast.ListComp, ast.SetComp, ast.GeneratorExp,
                                   ast.DictComp)):
                first = parent.generators[0]
                if not (node is first and child is first.iter):
                    # Entered through the first iterable: evaluated outside the scope.
                    for generator in parent.generators:
                        bound.update(n.id for n in ast.walk(generator.target)
                                     if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
            node, child = parent, node
        return frozenset(bound)

    def _root(self, name: str, at: ast.AST, depth: int = 0) -> _Ref:
        if depth > 16:
            return _Ref("unresolved", why=f"`{name}` is an alias cycle")
        if name in self._comprehension_bound(at):
            return _Ref("unresolved", why=f"`{name}` is a comprehension's own variable "
                                          "here, not the import of that name")
        for scope in self._scopes(at):
            if name in scope.globals:
                continue
            if name in scope.stores and name not in scope.imports:
                return _Ref("unresolved", why=f"`{name}` is a local variable (a parameter "
                                              "or a reassigned name), not an import")
            if name in scope.imports and name in scope.aliases:
                return _Ref("unresolved", why=f"`{name}` is imported and also assigned "
                                              "in this file: either could be meant")
            if name in scope.imports and name in scope.own_stores:
                return _Ref("unresolved", why=f"`{name}` is imported and also rebound in "
                                              "this file (a loop, with, except or match "
                                              "target, or a def of that name): either "
                                              "could be meant")
            if name in scope.imports and name in scope.rebound:
                return _Ref("unresolved", why=f"`{name}` is imported and also rebound from a "
                                              f"nested scope (a `{scope.rebound[name]}` store): "
                                              "either could be meant")
            if name in scope.imports:
                origins = scope.imports[name]
                if len(origins) > 1:
                    return _Ref("unresolved", why=f"`{name}` is imported from several modules")
                return self._from_import(next(iter(origins)), at)
            if name in scope.aliases:
                refs = [self.value(rhs, at, depth + 1) for rhs in scope.aliases[name]]
                modules = {r.module for r in refs if r.kind == "module"}
                if len(modules) > 1:
                    return _Ref("unresolved", why=f"`{name}` is assigned from several modules")
                for ref in refs:
                    if ref.kind != "object":
                        return ref
                return refs[0]
            if name in scope.classes:
                return _Ref("object", why=f"`{name}` is a class defined in this file",
                            is_class=True)
        return _Ref("unresolved", why=f"`{name}` is not bound by any import in this file")

    def _from_import(self, origin: str, at: ast.AST) -> _Ref:
        root = origin.split(".")[0]
        if root != FACTORY or origin.startswith("."):
            return _Ref("object", why=f"`{origin}` is not a factory module")
        parts = origin.split(".")[1:]
        module = self.world.walk(FACTORY, parts)
        if module is not None:
            return _Ref("module", module=module)
        # ``from factory.x import Name``: Name is a class, function or
        # constant of a factory module — an object, never the module.
        owner = self.world.walk(FACTORY, parts[:-1])
        is_class = bool(owner) and parts[-1] in self.world.surface(owner).classes
        return _Ref("object", is_class=is_class,
                    why=f"`{origin}` is an object imported from a factory module")

    def value(self, expr: ast.expr, at: ast.AST, depth: int = 0) -> _Ref:
        """What a non-dotted expression assigned to a name refers to.

        Strict on purpose: a module object can come from an import
        statement, a dotted chain through modules, or the import machinery
        with a literal name — anything else is unresolved unless it is
        provably not a module (a literal, or an instance of a class the
        guard can see).

        The source census reads one shape more, with a literal
        (:func:`literal_module`): there an unresolved shape would read as
        no reader at all.
        """
        if isinstance(expr, ast.Call):
            callee = _dotted(expr.func)
            if callee is not None and callee.split(".")[-1] in self._IMPORT_MACHINERY:
                if (expr.args and isinstance(expr.args[0], ast.Constant)
                        and isinstance(expr.args[0].value, str)):
                    return self._import_name(expr.args[0].value)
                return _Ref("unresolved", why="an import of a name held in a variable")
            if callee is not None:
                called = self.chain(expr.func, at, depth + 1)
                if called.kind == "module":
                    return _Ref("unresolved", why="a module called as a function")
                if called.kind == "object" and called.is_class:
                    return _Ref("object", why="an instance constructed in this file")
            return _Ref("unresolved", why="a call the guard cannot resolve")
        if isinstance(expr, (ast.Subscript, ast.Starred, ast.Await, ast.NamedExpr,
                             ast.Yield, ast.YieldFrom, ast.Lambda)):
            return _Ref("unresolved", why="a value the guard cannot resolve statically")
        return _Ref("object", why="a literal or comprehension built in this file")

    def _import_name(self, dotted_name: str) -> _Ref:
        if dotted_name.split(".")[0] != FACTORY:
            return _Ref("object", why=f"`{dotted_name}` is not a factory module")
        module = self.world.walk(FACTORY, dotted_name.split(".")[1:])
        return (_Ref("module", module=module) if module is not None
                else _Ref("unresolved", why=f"`{dotted_name}` names no module in this repo"))

    def imported_from(self, name: str, at: ast.AST) -> str | None:
        """The one module an import binds ``name`` to in the scope where
        ``at`` stands — ``import sys`` binds ``sys`` to ``sys`` — when that
        is all that binds it there; None otherwise: a parameter, an
        assignment, a def, imports from several modules, or no import."""
        for scope in self._scopes(at):
            if name in scope.globals:
                continue
            origins = scope.imports.get(name, frozenset())
            if not origins and name not in scope.stores \
                    and name not in scope.aliases and name not in scope.classes:
                continue  # not this scope's: an outer one may bind it
            if len(origins) == 1 and name not in scope.stores \
                    and name not in scope.aliases and name not in scope.rebound:
                return next(iter(origins))
            return None
        return None

    def literal_module(self, expr: ast.expr, at: ast.AST) -> str | None:
        """The factory module a non-dotted expression names with a LITERAL:
        ``sys.modules["factory.…"]``, or the import machinery with a string
        — ``importlib.import_module("factory.…")``, ``__import__("factory.…")``
        — which :func:`value` answers. None for anything else, a name held in
        a variable included.

        Only the source census uses this. A seam is not written in these
        shapes: :func:`value` refuses them and the seam guard fails closed.
        A reader the census cannot name is a reader no check holds."""
        if (isinstance(expr, ast.Subscript) and _dotted(expr.value) == "sys.modules"
                and self.imported_from("sys", at) == "sys"
                and isinstance(expr.slice, ast.Constant)
                and isinstance(expr.slice.value, str)):
            named = self._import_name(expr.slice.value)
            return named.module if named.kind == "module" else None
        ref = self.value(expr, at)
        return ref.module if ref.kind == "module" else None

    def chain(self, expr: ast.expr, at: ast.AST, depth: int = 0) -> _Ref:
        """What the dotted chain ``expr`` names."""
        chain = _dotted(expr)
        if chain is None:
            return self.value(expr, at, depth)
        if depth > 16:
            return _Ref("unresolved", why="an alias cycle")
        root, _, rest = chain.partition(".")
        # Resolved where the chain stands: ``at`` is the chain's node or the
        # one holding it, so a comprehension around the chain is seen, and a
        # name standing for an argument is resolved where that argument is.
        ref = self._root(root, at, depth)
        if ref.kind != "module":
            return ref
        module = self.world.walk(ref.module, rest.split(".") if rest else [])
        return (_Ref("module", module=module) if module is not None
                else _Ref("object", why=f"`{chain}` names an object, not a factory module"))


def _setattr_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
        and node.func.attr == "setattr"


def _check(world: _World, binder: _Binder, rel: str, call: ast.Call) -> Seam:
    args, keywords = call.args, call.keywords
    if any(k.arg in (None, "target", "name") for k in keywords) or any(
            isinstance(a, ast.Starred) for a in args):
        return Seam(rel, call.lineno, "", "", DEAD,
                    "the target or the name is passed by *args/**kwargs")
    if not args:
        return Seam(rel, call.lineno, "", "", DEAD, "no positional target")
    if isinstance(args[0], ast.Constant):
        if isinstance(args[0].value, str) and len(args) == 2:
            return _check_dotted(world, rel, call)
        return Seam(rel, call.lineno, "", "", IRRELEVANT, "the target is a constant")
    if len(args) < 3:
        return Seam(rel, call.lineno, "", "", DEAD,
                    "unresolvable target: the dotted string is built at run time")
    ref = binder.chain(args[0], call)
    if ref.kind == "object":
        return Seam(rel, call.lineno, "", "", IRRELEVANT, ref.why)
    if ref.kind == "unresolved":
        return Seam(rel, call.lineno, "", "", DEAD, f"unresolvable target: {ref.why}")
    if not (isinstance(args[1], ast.Constant) and isinstance(args[1].value, str)):
        return Seam(rel, call.lineno, ref.module, "", DEAD,
                    "unresolvable: the patched name is held in a variable "
                    f"({type(args[1]).__name__})")
    return _check_name(world, rel, call, ref.module, args[1].value)


def _check_dotted(world: _World, rel: str, call: ast.Call) -> Seam:
    dotted_name = call.args[0].value
    parts = dotted_name.split(".")
    if parts[0] != FACTORY:
        return Seam(rel, call.lineno, "", "", IRRELEVANT,
                    f"`{dotted_name}` is not a factory module")
    module, rest = None, ""
    for cut in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:cut])
        if world.is_factory_module(prefix):
            module, rest = prefix, ".".join(parts[cut:])
            break
    if module is None:
        return Seam(rel, call.lineno, "", "", DEAD,
                    f"unresolvable target: `{dotted_name}` names no module in this repo")
    while "." in rest:  # ``factory.x.<imported module>.<name>``
        head, rest = rest.split(".", 1)
        bound = world.surface(module).imports.get(head)
        if bound is None or not world.is_factory_module(bound):
            return Seam(rel, call.lineno, "", "", IRRELEVANT,
                        f"`{dotted_name}` patches an attribute of an object, not a module")
        module = bound
    return _check_name(world, rel, call, module, rest)


#: The run context's clock field (S2c-2): the one attribute of a context the
#: reach check follows, and only as :func:`_context_clock` says.
_CLOCK_FIELD = "monotonic"
_CLOCK_PARAMETER = "ctx"


def _clock_bodies(world: "_World", dotted: str, value: ast.expr, at: ast.AST) -> list:
    """The bodies the clock ``value`` stands for: a lambda's, or the one
    ``return`` of a function this module defines where ``at`` stands — one
    definition only, else nothing is guessed at. Shared by the builder rule
    (``_bound_through``, which asks :func:`_through_time`) and the clock's
    next hop (:func:`_through_time`)."""
    tree = world._tree(dotted)
    if isinstance(value, ast.Lambda):
        bodies = [value.body]
    elif isinstance(value, ast.Name):
        enclosing = [node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.lineno <= at.lineno <= node.end_lineno]
        innermost = min(enclosing, key=lambda n: n.lineno) if enclosing else None
        bodies = [node.body[0].value for node in ast.walk(tree)
                  if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and node.name == value.id and not node.decorator_list
                  and len(node.body) == 1 and isinstance(node.body[0], ast.Return)
                  and (node in tree.body
                       or (innermost is not None
                           and any(node is child for child in ast.walk(innermost))))]
    else:
        return []
    return bodies


#: The clock's next hop (S2c-2): the parameter a function is handed the clock
#: by, and how many passes each fixed point may take — a chain that long is
#: no chain.
_CLOCK_HOP = "clock"
_CLOCK_DEPTH = 16


def _enclosing_function(world: "_World", dotted: str, at: ast.AST) -> ast.FunctionDef | None:
    """The innermost function of the module whose span holds ``at``."""
    holding = [node for node in ast.walk(world._tree(dotted))
               if isinstance(node, ast.FunctionDef)
               and node.lineno <= at.lineno <= node.end_lineno]
    return min(holding, key=lambda n: n.lineno) if holding else None


def _first_parameter(function: ast.FunctionDef | None, name: str) -> bool:
    first = bool(function) and (function.args.posonlyargs[:1] or function.args.args[:1])
    return bool(first) and (function.args.posonlyargs[:1] or function.args.args[:1])[0].arg == name


def _parameters(function: ast.FunctionDef) -> list:
    return function.args.posonlyargs + function.args.args + function.args.kwonlyargs


def _shadowed(world: "_World", dotted: str, at: ast.AST, name: str) -> bool:
    """Whether a function enclosing ``at`` in the module binds ``name`` itself —
    a parameter, an assignment, a def, a class or an import of its own — so
    that a bare ``name(...)`` there is a call of something else."""
    holding = [node for node in ast.walk(world._tree(dotted))
               if isinstance(node, ast.FunctionDef)
               and node.lineno <= at.lineno <= node.end_lineno]
    for node in holding:
        bound = {a.arg for a in _parameters(node)}
        for item in _own_nodes(node):
            if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                bound.add(item.id)
            elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(item.name)
            elif isinstance(item, (ast.Import, ast.ImportFrom)):
                bound |= {a.asname or a.name.split(".")[0] for a in item.names}
        if name in bound:
            return True
    return False


def _callee(call: ast.Call) -> tuple:
    """``(name, shape)`` of what a call invokes: a bare name, an attribute,
    or a name held in a literal ``getattr(x, "name")`` — the shape the guard
    cannot follow. ``(None, "")`` for anything else."""
    if isinstance(call.func, ast.Name):
        return call.func.id, "name"
    if isinstance(call.func, ast.Attribute):
        return call.func.attr, "attribute"
    literal = (isinstance(call.func, ast.Call) and len(call.func.args) == 2
              and isinstance(call.func.args[1], ast.Constant)
              and isinstance(call.func.args[1].value, str))
    if literal and _dotted(call.func.func) == "getattr":
        return call.func.args[1].value, "unfollowable"
    return None, ""


def _through_time(world: "_World", dotted: str, call: ast.expr,
                  built: frozenset) -> frozenset | None:
    """Whether ``call`` reads ``monotonic`` with nothing, through the ``time``
    of a module in ``built`` — and which module: this module's own global
    (the module itself in ``built``), or another's, reached by an import
    (``orchestrator.time.monotonic()``). The builder rule asks it with the
    class's homes; the clock's next hop asks it with the modules that build
    the context. Strict on purpose: a ``time`` that is a parameter or a
    reassigned name there is not the module's global."""
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr == _CLOCK_FIELD and not call.args and not call.keywords):
        return None
    chain = _dotted(call.func.value)
    if chain is None:
        return None
    root, _, rest = chain.partition(".")
    origin = world.binder(dotted).imported_from(root, call)
    if rest == "time" and origin in built:
        return frozenset([origin])
    if chain == "time" and origin == "time" and dotted in built:
        return frozenset([dotted])
    return None


def _scan_order(modules) -> list:
    """The order the clock rules scan modules in. The rules' verdict must not
    depend on it: every context class is registered over every module before
    any construction is judged. (2026-12-13: one sorted pass registered each
    class as it went, so a construction in a module that sorts before its
    class's home was never judged. ``tests/test_f55.py`` runs the rules with
    this reversed and shuffled, and holds them to one verdict.)"""
    return sorted(modules)


def _bound_through(world: "_World", dotted: str, value: ast.expr, at: ast.AST,
                   class_homes: frozenset) -> frozenset | None:
    """The home module whose ``time`` the clock ``value`` of a construction in
    ``dotted`` reads at each call — ``dotted``'s own global when ``dotted``
    is the home, else ``dotted``'s import of a home — or None: the function
    captured, a local that holds it, a callable from elsewhere, a body that
    does more, a ``time`` that is a parameter or a reassigned name there, or
    a clock read through any module but a home."""
    bodies = _clock_bodies(world, dotted, value, at)
    if len(bodies) != 1:
        return None        # two functions of that name in reach: not guessed at
    return _through_time(world, dotted, bodies[0], class_homes)


def _handed_clock(world: "_World", carriers: dict, built: frozenset, dotted: str,
                 value: ast.expr, at: ast.AST) -> frozenset | None:
    """The factory modules whose ``time`` the clock ``value`` hands a function
    read through — the verified shapes of the clock's next hop — or None for
    anything else.

    (a) ``ctx.monotonic``: the caller's FIRST parameter is the context.
    (b) a lambda, or a function the module defines, whose whole body is
        ``time.monotonic()``, read through a module that builds the context
        (:func:`_through_time`).
    (b′) F-55 S2d, slice B: the same shape read through the CALLING module's
        own ``time``, when the caller is no context builder — credited to that
        module alone. The accept round's fan-out, moved to acceptrecovery, hands
        such a clock: the fan-out then reads two modules' ``time``, by the call
        it is called from, and the reach check asks a seam group for every
        module that hands it the clock (:func:`_partial_seam`).
    (c) the caller's own ``clock`` parameter, the caller being a carrier
    already (verified the same way).
    """
    caller = _enclosing_function(world, dotted, at)
    if (isinstance(value, ast.Attribute) and value.attr == _CLOCK_FIELD
            and isinstance(value.value, ast.Name) and value.value.id == _CLOCK_PARAMETER):
        return built if _first_parameter(caller, _CLOCK_PARAMETER) else None
    bodies = _clock_bodies(world, dotted, value, at)
    if len(bodies) == 1:
        through = _through_time(world, dotted, bodies[0], built)
        if through:
            return through
        # F-55 S2d, slice B: the calling module's own ``time``, by the same strict
        # shape (nothing but ``time.monotonic()``, through a ``time`` the module
        # imports and never rebinds) — asked with that module alone in ``built``.
        own_time = _through_time(world, dotted, bodies[0], frozenset([dotted]))
        if own_time:
            return own_time
    own = caller is not None and any(a.arg == _CLOCK_HOP for a in _parameters(caller))
    if isinstance(value, ast.Name) and value.id == _CLOCK_HOP and own:
        return carriers.get(caller.name)
    return None


def _constructed_class(world: "_World", dotted: str, node: ast.Call,
                       homes: set) -> frozenset | None:
    """The homes of the registered class a call constructs — or None when it
    constructs something else that merely shares the name: by a bare name, a
    local or parameter of that name, another module's binding of it, or a
    class of that name the calling module defines without the field; by a
    dotted name, an attribute of any module but a home."""
    binder = world.binder(dotted)
    if isinstance(node.func, ast.Name):
        if _shadowed(world, dotted, node, node.func.id):
            return None
        origin = binder.imported_from(node.func.id, node)
        if origin is not None:
            return frozenset(homes) if origin in {f"{h}.{node.func.id}" for h in homes} else None
        own = [item for item in world._tree(dotted).body
               if isinstance(item, ast.ClassDef) and item.name == node.func.id]
        return frozenset(homes) if own and dotted in homes else None
    chain = _dotted(node.func.value)
    if chain is None:
        return None
    root = chain.partition(".")[0]
    origin = binder.imported_from(root, node)
    place = chain.replace(root, origin, 1) if origin else None
    return frozenset(homes) if place in homes else None


@functools.lru_cache(maxsize=None)
def _context_clock(world: "_World") -> tuple:
    """``(classes, readers, uncalled)`` for the run context's clock (S2c-2).
    Computed once per world — the reach check asks at every seam — and kept
    by the module that owns the rule, keyed on the world (F-55 S2c-4): never
    on the world, which holds parsed data only and is never written after its
    constructor, so a copy of this module built from other source computes
    its own with its own rules. One entry per world, for the process's life:
    a world is made for a repo and base, or for a plant. A rule that stands
    this one off hands back two mappings, and credits nothing.

    ``classes``: every factory class with a ``monotonic`` field, and the
    modules whose ``time`` its clock is bound through. The class is one of
    those only when EVERY construction of it, wherever the construction
    stands, passes a clock that is a lambda — or a function the constructing
    module defines where the construction can see it — whose whole body is
    ``time.monotonic()``, read through the class's HOME module's ``time``:
    the constructing module's own global when it is the home, else its
    import of the home (:func:`_bound_through`). One construction any other
    way — the function captured, a local, a callable from elsewhere, a body
    that does more, a ``time`` that is a parameter there, no clock passed —
    and the class is followed nowhere. A call that constructs a class which
    merely shares the name, without the field, is no construction of it
    (:func:`_constructed_class`).

    Every class is registered over every module BEFORE any construction is
    judged, so none of this depends on the order modules are scanned in
    (:func:`_scan_order`).

    ``readers``: ``function -> the factory modules whose ``time`` it reads
    through the clock``, so that a seam on one of THOSE modules' ``time``
    reaches it and a seam on any other module's does not. Two ways:

    * by the context: its FIRST parameter is named ``ctx`` and it calls
      ``ctx.monotonic()`` — that attribute, with no argument — while
      reading no module's ``time`` itself;
    * by a parameter named exactly ``clock``: EVERY call of the function
      in ``factory/`` hands it a verified clock (:func:`_handed_clock`), and
      there is at least one such call — a carrier; and it USES the clock —
      calls ``clock()`` with no argument, or hands it to a function
      already credited. (A pass-through, the fan-out handing the pool its own
      parameter, is credited through the pool; a function that merely holds the
      clock, returns it or hands it to one that does not read it is not.) The
      function must be defined at the top level of exactly one factory module —
      a name two modules share is not guessed at. Resolved to a fixed point
      in at most ``_CLOCK_DEPTH`` passes: a chain of callers that never
      grounds (a cycle) credits nothing. The modules a carrier reads are every
      module whose clock a call of it hands, one call's among them (F-55 S2d,
      slice B: shape (b′) of :func:`_handed_clock`); the reach check holds a
      seam group to all of them (:func:`_partial_seam`).

    Nothing else on the context is followed. This is the reach check's one
    way through a callable carried on a parameter. It retires with the check
    (S4); the late binding itself is held by its own behaviour test in
    ``tests/test_f55.py``.
    """
    everywhere = _scan_order(set(world.factory_modules()) | set(world._planted_modules))
    # every context class first, over every module: a construction is judged wherever it stands
    class_homes: dict = {}
    for dotted in everywhere:
        for node in world._tree(dotted).body:
            if isinstance(node, ast.ClassDef) and any(
                    isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
                    and item.target.id == _CLOCK_FIELD for item in node.body):
                class_homes.setdefault(node.name, set()).add(dotted)
    # then every construction of them, in every module
    classes: dict = {name: set() for name in class_homes}
    for dotted in everywhere:
        for node in ast.walk(world._tree(dotted)):
            if not isinstance(node, ast.Call):
                continue
            called = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else None)
            if called not in classes:
                continue
            homes_of = _constructed_class(world, dotted, node, class_homes[called])
            if not homes_of:
                continue              # another class that merely shares the name
            field = next((kw for kw in node.keywords if kw.arg == _CLOCK_FIELD), None)
            through = (_bound_through(world, dotted, field.value, node, homes_of)
                       if field is not None else None)
            # built some other way: followed nowhere
            classes[called].add(next(iter(through)) if through else "")
    joined = frozenset().union(*classes.values()) if classes else frozenset()
    built = frozenset() if "" in joined else joined
    readers: dict = {}
    uncalled: list = []
    if built:
        functions: dict = {}      # (module, name) -> the function
        homes: dict = {}         # name -> the modules defining it at top level
        for dotted in everywhere:
            for node in world._tree(dotted).body:
                if isinstance(node, ast.FunctionDef):
                    functions[(dotted, node.name)] = node
                    homes.setdefault(node.name, set()).add(dotted)

        def calls(node: ast.FunctionDef, callee: str) -> bool:
            return any(isinstance(x, ast.Call) and isinstance(x.func, ast.Name)
                       and x.func.id == callee and not x.args and not x.keywords
                       for x in ast.walk(node))

        candidates: dict = {}     # name -> its one home: a function with a `clock` parameter
        for (dotted, name), node in sorted(functions.items()):
            takes_clock = any(a.arg == _CLOCK_HOP for a in _parameters(node))
            if world.reading_modules(name, "time"):
                continue          # a reader through the clock reads no module's `time`
            by_context = any(
                isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute)
                and x.func.attr == _CLOCK_FIELD and _dotted(x.func.value) == _CLOCK_PARAMETER
                and not x.args and not x.keywords for x in ast.walk(node))
            if by_context and _first_parameter(node, _CLOCK_PARAMETER) and not takes_clock:
                readers[name] = built
            elif takes_clock and len(homes[name]) == 1:
                candidates[name] = dotted

        # every call of a candidate anywhere under factory/: how the guard can take it
        sites: dict = {}
        for dotted in everywhere:
            binder = world.binder(dotted)
            for node in ast.walk(world._tree(dotted)):
                if not isinstance(node, ast.Call):
                    continue
                callee, shape = _callee(node)
                if callee not in candidates:
                    continue
                home = candidates[callee]
                if shape == "unfollowable":
                    how = "unfollowable"
                elif shape == "attribute":
                    chain = _dotted(node.func.value)
                    root = chain.partition(".")[0] if chain else None
                    origin = binder.imported_from(root, node) if root else None
                    # where the chain stands: the root's module, then the rest of the chain
                    place = chain.replace(root, origin, 1) if origin else None
                    known = place is not None and world.is_factory_module(place)
                    how = ("call" if place == home
                           else "other" if known
                           else "unfollowable")
                else:
                    # a from-import's origin runs through the name it binds
                    origin = binder.imported_from(callee, node)
                    hidden = _shadowed(world, dotted, node, callee)
                    own = dotted == home and homes[callee] == {home} and not hidden
                    how = ("call" if origin == f"{home}.{callee}"
                           else "other" if origin is not None or hidden
                           else "call" if own
                           else "unfollowable")
                sites.setdefault(callee, []).append((dotted, node, how))

        def handed(node: ast.Call, callee: str) -> ast.expr | None:
            """The clock a call hands ``callee`` — by name, or in the parameter's
            place — or None when it hands none, when ``**kwargs`` may carry one,
            or it is given twice over."""
            explicit = [kw.value for kw in node.keywords if kw.arg == _CLOCK_HOP]
            if len(explicit) == 1:
                return explicit[0]
            if explicit or any(kw.arg is None for kw in node.keywords):
                return None
            function = functions[(candidates[callee], callee)]
            order = [a.arg for a in function.args.posonlyargs + function.args.args]
            if _CLOCK_HOP in order and len(node.args) > order.index(_CLOCK_HOP):
                return node.args[order.index(_CLOCK_HOP)]
            return None

        # carriers: every factory call hands the function a verified clock, and there is
        # at least one such call. A pass-through (the fan-out, which hands the pool its
        # own parameter) becomes one only once its callers have — hence the fixed point.
        carriers: dict = {}
        for _pass in range(_CLOCK_DEPTH):
            grew = False
            for name, home in sorted(candidates.items()):
                if name in carriers or not sites.get(name):
                    continue
                # Looked up, not indexed. A name absent from ``sites`` is a candidate no
                # call the guard can name (the one pass above records every call whose
                # callee it can read) — the fact the skip above reads; here there is then
                # nothing to look at and no carrier is made. Under a plant that drops the
                # skip, the index raised KeyError on the first such name the real tree
                # holds, and the crash read as a failure of every test asking for a report
                # (2026-12-16).
                if any(how == "unfollowable" for _, _, how in sites.get(name, ())):
                    continue
                modules: set = set()
                for dotted, node, how in sites.get(name, ()):
                    if how != "call":
                        continue          # a call of some other function of that name
                    value = handed(node, name)
                    verified = None
                    if value is not None:
                        verified = _handed_clock(world, carriers, built, dotted, value, node)
                    if not verified:
                        modules = None
                        break
                    modules |= verified
                if modules:
                    carriers[name] = frozenset(modules)
                    grew = True
                    if name not in sites:
                        # Credited with no call site: this rule's own registry is out of
                        # joint. The skip above keeps the real rule from ever getting here;
                        # reported on every seam it judges (_partial_seam), never raised —
                        # a rule that raises instead of reporting is a false kill.
                        uncalled.append(name)
            if not grew:
                break

        # readers among the carriers: those that USE the clock — call it with nothing, or
        # hand it to a function already credited. One that merely holds it, returns it
        # or hands it to a function that does not read it is no reader.
        for _pass in range(_CLOCK_DEPTH):
            grew = False
            for name, home in sorted(candidates.items()):
                if name in readers or name not in carriers:
                    continue
                node = functions[(home, name)]
                uses = calls(node, _CLOCK_HOP)
                for call in ast.walk(node):
                    if isinstance(call, ast.Call):
                        callee, _ = _callee(call)
                        value = handed(call, callee) if callee in candidates else None
                        uses = uses or (callee in readers and isinstance(value, ast.Name)
                                       and value.id == _CLOCK_HOP)
                if uses:
                    readers[name] = carriers[name]
                    grew = True
            if not grew:
                break
    return classes, readers, tuple(sorted(set(uncalled)))


#: Base readers a move RENAMED (F-55 S2c-3): the name a function read under at the
#: base -> the name the same function carries now. The reach check below follows a
#: base reader by name; for a reader in this table the name it reads is looked up
#: under both. Each entry is held true by test_the_renamed_readers_table_names_real_shims
#: (tests/test_f55.py): the base name is still a function of exactly one factory module
#: and that function's whole body is one return of a call to the new name — the entry
#: shim through which a seam keeps its call shape. An entry that maps a name to itself,
#: or one whose base name is not such a shim, is refused there. Retires with the reach
#: check (S4).
RENAMED_READERS: dict = {"_review_round": "review_round", "_review_final": "review_final"}


_TRANSITION_PARAMETER = "transitions"


def _scope_nodes(scope) -> "Iterable[ast.AST]":
    """What a function (or a module) holds that is not inside a nested scope."""
    stack = list(scope.body)
    while stack:
        node = stack.pop()
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            yield node
            stack.extend(ast.iter_child_nodes(node))


def _is_a_handoff(node) -> bool:
    """A read of ``transitions.<field>`` — the name, then the attribute."""
    return (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == _TRANSITION_PARAMETER)


@functools.lru_cache(maxsize=None)
def _transition_world(world: _World) -> tuple:
    """``(target by field, the target's module by reader and target name)``
    for the run-outcome transitions the review code is handed (F-55 S2c-3,
    ruling D2) — two empty mappings unless the tree holds all of it:
    (i) one ``RunTransitions(...)`` built by a module's own top-level
    assignment, the class's own fields each a lambda whose whole body is one
    call of a name of that module; (ii) every read of ``transitions.<field>``
    under ``factory/`` inside a function that has a ``transitions``
    parameter; (iii) every call that passes ``transitions=`` passing that one
    binding or the caller's own parameter. Fail closed: a seam on a
    transition's name reaches the moved readers only while all three are read
    off the tree. Retires with the reach check (S4). Kept by the module that
    owns the rule, keyed on the world (F-55 S2c-4) — never on the world."""
    builds: list = []
    hands: list = []
    stray: list = []
    reads: list = []
    fields_of: dict = {}
    for dotted in _scan_order(set(world.factory_modules()) | set(world._planted_modules)):
        tree = world._tree(dotted)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "RunTransitions":
                fields_of[dotted] = sorted(t.target.id for t in node.body
                                          if isinstance(t, ast.AnnAssign))
            if not isinstance(node, ast.Call):
                continue
            if _callee(node)[0] == "RunTransitions":
                top = next((s for s in tree.body if isinstance(s, ast.Assign)
                            and s.value is node), None)
                builds.append((dotted, node, top if isinstance(top, ast.Assign)
                               and top.value is node else None))
            hands += [kw.value for kw in node.keywords if kw.arg == _TRANSITION_PARAMETER]
        scopes = [fn for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)]
        for scope in [*scopes, tree]:
            held = [n for n in _scope_nodes(scope) if _is_a_handoff(n)]
            takes = scope is not tree and any(
                a.arg == _TRANSITION_PARAMETER for a in _parameters(scope))
            stray += held if held and not takes else []
            reads += [(scope.name, n.attr) for n in held] if takes else []
    targets: dict = {}
    if len(builds) == 1 and builds[0][2] is not None and len(fields_of) == 1 and not stray:
        dotted, call, assign = builds[0]
        binding = assign.targets[0].id if len(assign.targets) == 1 and isinstance(
            assign.targets[0], ast.Name) else ""
        for kw in call.keywords:
            body = kw.value.body if isinstance(kw.value, ast.Lambda) else None
            if (isinstance(body, ast.Call) and isinstance(body.func, ast.Name)
                    and len(body.args) == 1 and isinstance(body.args[0], ast.Starred)
                    and len(body.keywords) == 1 and body.keywords[0].arg is None):
                targets[kw.arg] = f"{dotted}.{body.func.id}"
        if sorted(targets) != next(iter(fields_of.values())) or not all(
                isinstance(h, ast.Name) and h.id in (binding, _TRANSITION_PARAMETER)
                for h in hands):
            targets = {}
    through: dict = {}
    for function, field in reads:
        if field in targets:
            through[function, targets[field].rsplit(".", 1)[1]] = {
                targets[field].rsplit(".", 1)[0]}
    return targets, through


def _partial_seam(world: _World, modules: "frozenset[str]", name: str) -> "str | None":
    """Why the seams of one FAMILY on ``name`` — on every module in
    ``modules`` — no longer reach every reader they reached at the base,
    or None when together they do.

    A patch reaches a read only through the module global the reader looks
    up at call time. After a move ``orchestrator.py`` may still import and
    call ``N`` — the seam on it reads live — while the functions that moved
    read ``N`` through their new module's own global, which the patch never
    touches. So every function that read ``name`` through a module at the
    base, and that reads it in one of ``modules`` now or read it there
    then, must still read it in ONE of them; each one that does not is
    named. (A function defined at the base in exactly one module is
    followed from that home; one that shares its name with another
    module's is not guessed at.)

    A helper read by code in two modules needs a seam on both, in the same
    test: judged one at a time each would be flagged for the readers the
    other reaches, and the second seam could never clear the first. The
    group is one family's seams — one re-set of the name in one test
    (`_seam_family`) — never a whole file's, or a test that patches one
    module would be excused by an unrelated test.

    One read is not through a module global the reader looks up itself: the
    run context's clock (S2c-2). A function that calls ``ctx.monotonic()``
    reads the ``time`` of the module that builds the context's clock
    late-bound, each time it is called — so a seam on THAT module's ``time``
    reaches it, and only while the builder is verified statically
    (:func:`_context_clock`). It is the one callable carried on a parameter
    the check follows.

    A clock seam group must cover EVERY module that hands the clock (F-55
    S2d, slice B). The clock comes from the builder's context and — when a
    caller that is no builder hands its own module's clock, shape (b′) of
    :func:`_handed_clock` — from that module too. A seam on one of them alone
    leaves the seam partial, naming the module that is missing: one module's
    seam must never be held to reach a function that another call reads
    another module's ``time`` through.
    """
    need: dict = {}  # function -> the base module it read the name in
    for module in sorted(modules):
        for function in world.base_readers(module, name):
            need.setdefault(function, module)
        for function in world.index(module)["readers"].get(name, ()):
            for home in world.base_definers(function) & world.base_readers_of_name(
                    name).get(function, frozenset()):
                for other in world.base_readers(home, name):
                    need.setdefault(other, home)
    if name == "time":
        noted = _context_clock(world)[2:]
        if noted and noted[0]:
            # the rule's own inconsistency, on every seam that depends on its registry
            return (f"the clock rules credited a function no call site names: "
                    f"{', '.join(noted[0])}")
    clock = _context_clock(world)[1] if name == "time" else {}
    # a seam on a transition's name reaches the moved readers through the object they hold
    handed = _transition_world(world)[1]
    for function, home in sorted(need.items()):
        homes = (world.reading_modules(function, name) | clock.get(function, frozenset())
                 | handed.get((function, name), frozenset()))
        if function in RENAMED_READERS:
            # the same reader under the name its move gave it (F-55 S2c-3)
            moved = RENAMED_READERS[function]
            homes = (homes | world.reading_modules(moved, name) | clock.get(moved, frozenset())
                      | handed.get((moved, name), frozenset()))
        if not homes & modules:
            where = ", ".join(sorted(homes)) or "nothing (gone, or split out of reach)"
            if len(modules) == 1:
                return (f"partial: no longer reaches {where}:{function} — it read `{name}` "
                        f"through {home} at the base")
            seams = " and ".join(f"`{m}.{name}`" for m in sorted(modules))
            return (f"partial: the seams on {seams} together no longer reach "
                    f"{where}:{function} — it read `{name}` through {home} at the base")
        # F-55 S2d, slice B: a clock reaches the function through EVERY module whose
        # clock a call of it hands — the builder's, and (shape (b′) of _handed_clock)
        # a caller's own. The seams must cover each of them: one module's seam alone
        # would be held to reach a function that another call reads another module's
        # `time` through. The missing module is named; the older refusals above keep
        # their text.
        handing = (clock.get(function, frozenset())
                   | clock.get(RENAMED_READERS.get(function, ""), frozenset()))
        missing = sorted(handing - modules)
        if missing:
            gaps = " and ".join(f"`{m}.{name}`" for m in missing)
            seams = " and ".join(f"`{m}.{name}`" for m in sorted(modules))
            return (f"partial: the seams on {seams} do not cover every module whose "
                    f"clock a call of {function} hands — {gaps} is missing — it read "
                    f"`{name}` through {home} at the base")
    return None


def _enclosing_scope(binder: "_Binder", at: ast.AST) -> tuple:
    """The names of the functions enclosing ``at``, outermost first: the
    test, or the helper, whose body holds it. ``()`` at a module's top level."""
    names = []
    node = at
    while node in binder.parents:
        node = binder.parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            names.append(getattr(node, "name", "<lambda>"))
    return tuple(reversed(names))


def _check_name(world: _World, rel: str, node: ast.Call | ast.Attribute, module: str,
               name: str) -> Seam:
    surface = world.surface(module)
    if name not in surface.bound:
        return Seam(rel, node.lineno, module, name, DEAD,
                    f"no attribute `{name}` on `{module}`")
    if name not in surface.read and name not in world.read_through().get(module, frozenset()):
        return Seam(rel, node.lineno, module, name, DEAD,
                    f"`{module}` binds `{name}` but nothing reads it through that module")
    return Seam(rel, node.lineno, module, name, LIVE, "read at call time")
    # Whether it still reaches every reader it reached at the base is judged
    # with the test's other seams on that name: :func:`seam_report`.


def _assignment_targets(stmt: ast.AST) -> list:
    """The attribute TARGETS of an assignment statement: ``mod.name = value``
    (each target of an unpacking its own), ``mod.name: T = value``,
    ``mod.name += value``; ``[]`` for anything else, an annotation that sets
    nothing included. A plain assignment is a seam's shape as much as a
    ``setattr`` call (F-55 S3-7, the list's item 7: a hand-made patch that
    saves and re-sets a module's binding was never listed)."""
    if isinstance(stmt, ast.Assign):
        out = []
        for target in stmt.targets:
            if isinstance(target, (ast.Tuple, ast.List)):
                for element in target.elts:
                    if isinstance(element, ast.Starred):
                        element = element.value
                    if isinstance(element, ast.Attribute):
                        out.append(element)
            elif isinstance(target, ast.Attribute):
                out.append(target)
        return out
    if isinstance(stmt, ast.AnnAssign) and stmt.value is not None \
            and isinstance(stmt.target, ast.Attribute):
        return [stmt.target]
    if isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Attribute):
        return [stmt.target]
    return []


def _check_assignment(world: _World, binder: _Binder, rel: str,
                      target: ast.Attribute, stmt: ast.AST) -> "Seam | None":
    """The seam a plain assignment sets on a FACTORY module, judged as a
    ``setattr`` call's is (:func:`_check_name`); None when the target is an
    attribute of anything else — no seam: the guard reads what it reads for
    ``setattr``, a name set on a module."""
    ref = binder.chain(target.value, stmt)
    if ref.kind != "module" or not world.is_factory_module(ref.module):
        return None
    return _check_name(world, rel, target, ref.module, target.attr)


def _patched_name(node: ast.AST) -> "str | None":
    """The name a seam patches: a ``setattr`` call's, written as a constant
    (``setattr(module, "name", value)`` or ``setattr("dotted.name", value)``),
    or an assignment target's own attribute; None otherwise."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if not isinstance(node, ast.Call):
        return None
    args = node.args
    if len(args) >= 2 and isinstance(args[1], ast.Constant) and isinstance(args[1].value, str):
        return args[1].value
    if (args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str)
            and len(args) == 2):
        return args[0].value.rsplit(".", 1)[-1]
    return None


def _statement_lists(tree: ast.AST) -> dict:
    """``id(statement) -> (the statement list holding it, its index in it)`` for
    every statement that is an element of a statement list of ``tree``: a
    module's, a function's, a class's, a with's, a loop's, an else, a finally,
    a handler's, a match case's."""
    holders: dict = {}
    for parent in ast.walk(tree):
        for _field, value in ast.iter_fields(parent):
            if isinstance(value, list) and value and isinstance(value[0], ast.stmt):
                for index, statement in enumerate(value):
                    holders[id(statement)] = (value, index)
    return holders


def _seam_family(binder: "_Binder", seam: ast.Call | ast.Attribute, holders: dict) -> int:
    """The first line of the family ``seam``'s belongs to: the run of
    seam statements on its name that stand next to each other in one
    statement list. ``seam`` is a ``setattr`` call or an assignment target.

    A family is ONE re-set of a name — a with's, a loop's or a try's body as
    much as a function's. (Blank lines and comments are no statement; an
    import statement may stand between two seams: it is no seam, and a
    deferred import is no re-set.) A statement of any other kind ends the
    run: a seam nested in one, a conditional twin for instance, belongs to a
    family of its own. A scope that sets the same name twice — a clock
    re-set for a second round — holds two families, each judged with its own
    seams alone. Until F-55 S2d-3 the group was the whole test function's
    seams, and the first round's twin covered the second's (the reviewer,
    2026-12-22 14:41: fourteen `gaterun.time` twins could be dropped with the
    guard green). An assignment of the name is a seam statement as a
    ``setattr`` call is (F-55 S3-7)."""
    name = _patched_name(seam)
    statement = seam
    while statement is not None and id(statement) not in holders:
        statement = binder.parents.get(statement)
    if statement is None or name is None:
        return seam.lineno   # nothing stands with it: a family of its own
    block, index = holders[id(statement)]

    def joins(item: ast.stmt) -> bool:
        if isinstance(item, (ast.Import, ast.ImportFrom)):
            return True
        if isinstance(item, ast.Expr) and _setattr_call(item.value) \
                and _patched_name(item.value) == name:
            return True
        return isinstance(item, (ast.Assign, ast.AnnAssign, ast.AugAssign)) \
            and any(_patched_name(target) == name for target in _assignment_targets(item))

    first = index
    while first > 0 and joins(block[first - 1]):
        first -= 1
    return block[first].lineno


def seam_report(planted_tests: dict[str, str] | None = None,
                planted_modules: dict[str, str] | None = None,
                planted_base: dict[str, str] | None = None) -> list[Seam]:
    """Every seam under ``tests/``, resolved: a ``*.setattr(...)`` call, and a
    plain assignment of a factory module's attribute, judged as the call is
    (F-55 S3-7).

    The receiver is not examined: a seam is a seam whether it is the
    ``monkeypatch`` fixture, a ``MonkeyPatch.context()`` target or a
    ``pytest.MonkeyPatch()`` instance. ``planted_tests`` (repo-relative
    path -> source) and ``planted_modules`` (dotted name -> source) add
    files that do not exist, so a test can plant a mistake;
    ``planted_base`` (dotted name -> source) is what a planted module
    looked like at the base, for the reach check.
    """
    world = (_World(planted_tests, planted_modules, planted_base)
             if (planted_tests or planted_modules or planted_base)
             else _shared_world())
    checked = []
    for rel in world.test_sources():
        binder = world.binder(rel)
        holders = _statement_lists(binder.tree)
        for node in ast.walk(binder.tree):
            if _setattr_call(node):
                seam = _check(world, binder, rel, node)
                checked.append((seam, _seam_family(binder, node, holders)))
            if isinstance(node, ast.stmt):
                for target in _assignment_targets(node):
                    seam = _check_assignment(world, binder, rel, target, node)
                    if seam is not None:
                        checked.append((seam, _seam_family(binder, target, holders)))
    # The modules each FAMILY of seams patches its name on: its live seams, together. A family is
    # one re-set of the name (`_seam_family`): the seam statements next to each other in one
    # statement list. Until F-55 S2d-3 the group was a test function's seams, and a function
    # that re-set a clock for a second round let the first round's twin cover the second's:
    # fourteen `gaterun.time` twins could be dropped with the guard green (the reviewer,
    # 2026-12-22 14:41).
    groups: dict = {}
    for seam, family in checked:
        if seam.status == LIVE:
            groups.setdefault((seam.file, family, seam.name), set()).add(seam.target)
    seams = []
    for seam, family in checked:
        partial = (_partial_seam(world, frozenset(groups[(seam.file, family, seam.name)]),
                                 seam.name) if seam.status == LIVE else None)
        seams.append(seam if partial is None
                     else dataclasses.replace(seam, status=DEAD, reason=partial))
    return sorted(seams, key=lambda s: (s.file, s.line))


def seam_violations(**planted) -> list[str]:
    """The dead and unresolvable seams, each rendered ``file:line: reason``."""
    return [seam.render() for seam in seam_report(**planted) if seam.status == DEAD]


# --------------------------------------------------------------------------
# AC-4(b): fence coverage
# --------------------------------------------------------------------------


def split_modules() -> list[str]:
    """Every module holding the orchestrator's code: the orchestrator and
    each module of the package the split moves code into."""
    modules = [ORCHESTRATOR]
    directory = REPO / PIPELINE_DIR
    if directory.is_dir():
        modules.extend(path.relative_to(REPO).as_posix()
                       for path in sorted(directory.rglob("*.py")))
    return modules


def base_profile() -> dict:
    """The project profile as committed at the F-55 base (``git show``:
    the live file can be edited inside this work order, history cannot)."""
    import yaml

    return yaml.safe_load(base_source(".factory/project.yaml"))


def live_profile() -> dict:
    """The project profile as it sits in the working tree."""
    import yaml

    return yaml.safe_load((REPO / ".factory" / "project.yaml").read_text(encoding="utf-8"))


def risk_globs_matching_orchestrator(profile: dict) -> dict[str, list[str]]:
    """``flag -> globs`` for every risk group whose globs match
    ``factory/orchestrator.py``, by the factory's own matcher
    (:func:`factory.gates.matches`) — the guard cannot disagree with it."""
    from factory.gates import matches

    matching = {}
    for flag, globs in ((profile.get("paths") or {}).get("risk") or {}).items():
        hits = [glob for glob in (globs or []) if matches(ORCHESTRATOR, [glob])]
        if hits:
            matching[flag] = hits
    return matching


def fence_violations(*, modules: list[str] | None = None, protected: list[str] | None = None,
                     at_base: dict | None = None, at_live: dict | None = None) -> list[str]:
    """Where the fences leave a module holding the orchestrator's code
    uncovered.

    ``paths.protected`` is read from the LIVE profile — it is the thing
    under test. The risk globs are read from the profile AT THE BASE, so a
    profile edit inside this work order cannot hide a glob, and from the
    live one too, so the day a glob starts matching the test notices.
    ``at_base``/``at_live``/``protected``/``modules`` let a test plant a
    mistake instead of editing the real files.
    """
    from factory.gates import matches

    profiles = (("base", at_base if at_base is not None else base_profile()),
                ("live", at_live if at_live is not None else live_profile()))
    protected = list(protected if protected is not None
                     else (profiles[1][1].get("paths") or {}).get("protected") or [])
    problems = []
    for module in (modules if modules is not None else split_modules()):
        if not matches(module, protected):
            problems.append(f"{module} is not matched by paths.protected")
        for source, profile in profiles:
            for flag, globs in risk_globs_matching_orchestrator(profile).items():
                if not matches(module, globs):
                    problems.append(
                        f"{module} is not matched by the {source} profile's `{flag}` risk "
                        f"globs {globs}, which match {ORCHESTRATOR}")
    return problems


# --------------------------------------------------------------------------
# AC-4(c): golden runs
# --------------------------------------------------------------------------

#: The six functions F-53 froze at a ceiling (``tests/test_f53.py``
#: ``_CEILINGS`` at the base). A move of each is proven by a golden run
#: that went through it: every scenario's ``entered.json`` records how
#: often each one was entered.
FROZEN = (
    "run_once",
    "run_verifier_fanout",
    "_sweep_stale_prs",
    "_recover_accept_leased",
    "revalidate_pr_base",
    "_record_publish_followup",
)

#: Each scenario's golden: ``tests/_support/f55_golden/<scenario>/``.
GOLDEN_DIR = Path(__file__).with_name("f55_golden")

#: Set it and the golden tests WRITE their goldens instead of comparing.
#: Never set in CI: the goldens are compared against the bytes recorded on
#: the unsplit code.
RECORD_ENV = "F55_RECORD_GOLDEN"

_RUN_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{6}")

# pytest's own summary line inside a recorded command output: the only
# durations the scripted runs print. Anchored to pytest's words, so no
# message the factory writes can match it.
_PYTEST_DURATION = re.compile(
    r"(\d+ (?:passed|failed|skipped|xfailed|xpassed|deselected|errors?|warnings?|no tests ran)"
    r"(?:, \d+ (?:passed|failed|skipped|xfailed|xpassed|deselected|errors?|warnings?))*?)"
    r" in \d+(?:\.\d+)?s\b")


def _count_entries(monkeypatch, entered: dict) -> None:
    """Count every entry into the six frozen functions.

    Each counter wraps the MODULE GLOBAL its callers read at call time —
    the seam a move can leave behind. These six lines are themselves
    seams under AC-4(a): when a function moves and nothing in
    ``orchestrator.py`` reads the name any more, the guard fails here
    first, and the counter follows its reader in the same slice.

    The patch goes where the readers are; the function it wraps is read
    where it is DEFINED, through its own home — never through a module
    that only imports it (AC-6's second-hand read check). One of the six
    has moved already: ``_record_publish_followup`` lives in the pipeline
    package, and the callers it still has in the orchestrator read it
    there.

    F-55 S2d-1 moved two more: ``_sweep_stale_prs`` is the sweep module's, and its
    one caller, ``run_once``, reads it in the orchestrator — patched there, the
    function wrapped through its own home; ``revalidate_pr_base`` is read in the
    sweep module alone, so its counter is patched there.
    """
    import factory.orchestrator as orch
    from factory.pipeline import acceptrecovery, accounting, reviewrun, sweep

    def counted(key: str, real):
        def wrapper(*args, **kwargs):
            entered[key] += 1
            return real(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(orch, "run_once", counted("run_once", orch.run_once))
    # F-55 S2c-3: the round's and the final review's verifier fan-out moved to reviewrun;
    # S2d, slice B: the accept round moved to acceptrecovery. Each reads the fan-out
    # through ITS binding. One count, on both.
    fanout_count = counted("run_verifier_fanout", reviewrun.run_verifier_fanout)
    monkeypatch.setattr(reviewrun, "run_verifier_fanout", fanout_count)
    monkeypatch.setattr(acceptrecovery, "run_verifier_fanout", fanout_count)
    monkeypatch.setattr(orch, "_sweep_stale_prs",
                        counted("_sweep_stale_prs", sweep._sweep_stale_prs))
    monkeypatch.setattr(acceptrecovery, "_recover_accept_leased",
                        counted("_recover_accept_leased", acceptrecovery._recover_accept_leased))
    monkeypatch.setattr(sweep, "revalidate_pr_base",
                        counted("revalidate_pr_base", sweep.revalidate_pr_base))
    monkeypatch.setattr("factory.pipeline.prpublish._record_publish_followup",
                        counted("_record_publish_followup", accounting._record_publish_followup))


def _json_bytes(value) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _git_out(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True,
                          text=True).stdout


def _remote_refs(remote: Path) -> bytes:
    """What the scenario left on the bare remote: every branch, its object
    type and the commit's message — the push is behaviour too."""
    text = _git_out(
        "--git-dir", str(remote), "for-each-ref",
        "--format=%(refname) %(objecttype) %(contents:subject)%00%(contents:body)",
        "refs/heads/")
    return text.replace("\x00", " | ").encode("utf-8")


class Stage:
    """One golden scenario's world: the fixture projects it built, the
    runs it drove through the real ``run_once``, and the bytes they left
    behind (collected by :meth:`artifacts`)."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.tmp = Path(tmp_path)
        self.started = datetime.now(timezone.utc)
        self.entered: dict = dict.fromkeys(FROZEN, 0)
        _count_entries(monkeypatch, self.entered)
        self.envs: list = []
        self.results: list = []
        self.extra: list = []
        self.prompts: list = []  # (artifact name, seat -> {version, text})
        self._runs: dict = {}

    def env(self, label: str, env_class=None, **kwargs):
        env_class = env_class if env_class is not None else Env72
        env = env_class(self.tmp / label, **kwargs)
        self.envs.append((label, env))
        return env

    def adopt(self, label: str, env) -> None:
        """Collect a fixture built elsewhere (``_support.f101.park``)."""
        self.envs.append((label, env))

    def run(self, env, seats, **overrides):
        """``run_once`` on the real code: real git, clone manager, queue and
        L0/L1 sandboxes; scripted seats and the gh/CI seams the existing
        fixtures script. Called through the module attribute, so the
        ``run_once`` entry counter sees it."""
        import factory.orchestrator as orch
        from _support.f63 import ledger_approve
        from factory.mergeorder import CIState, Protection

        ledger_approve(env.root, env.queue_path)
        label = next(name for name, held in self.envs if held is env)
        number = self._runs[id(env)] = self._runs.get(id(env), 0) + 1
        kwargs = dict(
            now=lambda: OFF_PEAK,
            protection=lambda remote, branch: Protection(checked=True, strict=True),
            pr_state=lambda url: "open",
            ci_state=lambda remote, sha: CIState("success"),
        )
        kwargs.update(overrides)
        result = orch.run_once(env.queue_path, factory_root=env.root,
                               session_runner=seats, open_pr=env.open_pr, **kwargs)
        self.results.append((label, number, result))
        self.prompts.append((f"{label}/prompts-{number}.json", _seat_prompts(env)))
        return result

    def fix_lists(self, env, seats) -> None:
        """The fix list: every implementer prompt after the first round's
        (it carries the numbered findings the round must fix)."""
        label = next(name for name, held in self.envs if held is env)
        for round_no, prompt in enumerate(seats.prompts("implementer")[1:], start=2):
            self.extra.append((f"{label}/fix-list-round-{round_no}.md", prompt))

    def note(self, name: str, text: str) -> None:
        self.extra.append((name, text))

    def artifacts(self) -> dict:
        """Everything the scenario left behind, raw (not yet normalised):
        results, stored reports, traces, progress logs, the PR bodies, the
        queue, the remote's refs, the fix lists and the entry counters."""
        self.ended = datetime.now(timezone.utc)
        out: dict = {}
        for label, env in self.envs:
            for result_label, number, result in self.results:
                if result_label == label:
                    out[f"{label}/result-{number}.json"] = _json_bytes(dataclasses.asdict(result))
            for folder_name, prefix in (("reports", "report"), ("trace", "trace"),
                                        ("progress", "progress")):
                folder = env.root / folder_name
                files = sorted(p for p in folder.rglob("*") if p.is_file()) \
                    if folder.is_dir() else []
                for path in files:
                    if path.suffix == ".lock":
                        continue
                    name = _RUN_ID.sub("run-id", path.relative_to(folder).as_posix())
                    out[f"{label}/{prefix}-{name}"] = path.read_bytes()
            for number, pr in enumerate(env.prs, start=1):
                out[f"{label}/pr-{number}.json"] = _json_bytes(dataclasses.asdict(pr))
            out[f"{label}/tasks.json"] = env.queue_path.read_bytes()
            out[f"{label}/remote-refs.txt"] = _remote_refs(env.remote)
        for name, text in self.extra:
            out[name] = text.encode("utf-8")
        for name, seats in self.prompts:
            out[name] = _json_bytes(seats)
        out["entered.json"] = _json_bytes(self.entered)
        return out


def _seat_prompts(env) -> dict:
    """The assembled system prompt of every seat the run records a version
    for — the same assembly ``factory.prompts.prompt_versions`` hashes — as
    ``seat -> {version, text}``. A version is the hash of this text, so the
    golden holds the text (platform-independent once the interpreter path is
    normalised) where the hash alone would hold only this machine's venv
    location."""
    from factory.profile import load_profile
    from factory.prompts import (
        assemble_implementer_prompt,
        assemble_verifier_prompt,
        prompt_hash,
        reviewer_seat_prompts,
    )

    profile = load_profile(env.queue_path.parent / "project.yaml")
    seats = {"implementer": assemble_implementer_prompt(profile)}
    seats.update({f"reviewer-{n}": text for n, text in enumerate(
        reviewer_seat_prompts(profile, 2), start=1)})
    seats["verifier"] = assemble_verifier_prompt(profile)
    return {seat: {"version": prompt_hash(text), "text": text}
            for seat, text in seats.items()}


def _volatile(stage: Stage, texts: list) -> dict:
    """Every exact value a scenario cannot reproduce, each with its
    placeholder: the temp root, this interpreter, the checkout, every git
    object the fixture repos hold, every run id, every second of the run's
    own wall-clock window in the factory's timestamp style, and the hash
    chain links of a JSON-lines record.

    Exact values only — never a pattern — so nothing a message, a record
    field or an ordering says can be normalised away. (One keyed pattern
    sits beside them in :func:`normalise`: pytest's own summary durations.)
    Whoever runs the suite is NOT normalised: the accept scenarios script
    ``done_by`` (the ``recover --accept`` command's input) like the clock, so
    the recorded approver is the same on every machine.
    """
    values: dict = {}

    def put(value: str, placeholder: str) -> None:
        if value:
            values[value] = placeholder

    put(sys.executable, "<PY>")
    put(str(stage.tmp.resolve()), "<TMP>")
    put(str(stage.tmp), "<TMP>")
    put(str(REPO), "<REPO>")
    for _, env in stage.envs:
        for repo in (env.repo, env.remote):
            if Path(repo).is_dir():
                listed = _git_out("-C", str(repo), "cat-file", "--batch-all-objects",
                                  "--batch-check=%(objectname)")
                for sha in listed.split():
                    put(sha, "<SHA>")
    for sha in [value for value, mark in values.items() if mark == "<SHA>"]:
        put(sha[:12], "<SHA>")
    for text in texts:
        for run_id in _RUN_ID.findall(text):
            put(run_id, "<RUN-ID>")
            put(run_id.lower(), "<RUN-ID>")
    for text in texts:
        for link in _chain_links(text):
            put(link, "<CHAIN>")
    second = timedelta(seconds=1)
    moment = stage.started - timedelta(seconds=3)
    while moment <= stage.ended + timedelta(seconds=3):
        put(moment.strftime("%Y-%m-%dT%H:%M:%SZ"), "<TS>")
        moment += second
    return values


_GENESIS = "0" * 64


def _chain_links(text: str) -> set:
    """The hash-chain links of a JSON-lines record (the progress log, the
    approval ledger): each entry's ``prev`` is the hash of the entry
    before it, so it is a function of other fields — the run id and the
    timestamps among them — and carries nothing of its own. The genesis
    link (all zeros) is content and stays."""
    links = set()
    for line in text.splitlines():
        if '"prev"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        link = record.get("prev") if isinstance(record, dict) else None
        if isinstance(link, str) and re.fullmatch(r"[0-9a-f]{64}", link) and link != _GENESIS:
            links.add(link)
    return links


def normalise(text: str, stage: Stage, texts: list) -> str:
    """Replace the volatile values by their placeholders: first the seat
    prompt digests (64 hex characters each — replaced before any shorter
    value, a 12-character SHA prefix included, can match inside one), then
    every other value longest first (so a path inside another is never cut
    short), then pytest's own summary durations."""
    for _, seats in stage.prompts:
        for seat, block in seats.items():
            text = text.replace(block["version"], f"<PROMPT-VERSION:{seat}>")
    values = _volatile(stage, texts)
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, values[value])
    return _PYTEST_DURATION.sub(lambda m: f"{m.group(1)} in <DURATION>s", text)


def recorded_goldens() -> dict:
    """``scenario -> {artifact: bytes}`` for every golden on disk."""
    out: dict = {}
    for folder in sorted(p for p in GOLDEN_DIR.iterdir() if p.is_dir()) \
            if GOLDEN_DIR.is_dir() else []:
        out[folder.name] = {
            path.relative_to(folder).as_posix(): path.read_bytes()
            for path in sorted(folder.rglob("*")) if path.is_file()}
    return out


def on_unsplit_code(repo: Path = REPO, base: str = BASE_COMMIT) -> bool:
    """True while ``factory/`` under ``repo`` is exactly ``base``'s: no
    tracked change, committed or not, and no new file. The goldens are the
    unsplit code's bytes, so this is the only state they may be recorded
    in. The arguments let a test plant a repository; the real check takes
    the real ones."""
    _prefetch_base(repo, base)  # the diff below reads the base's blobs: one batch, not a lazy fetch
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--", "factory/"],
        check=True, capture_output=True, text=True).stdout
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", "--quiet", base, "--", "factory/"],
        capture_output=True)
    return status == "" and diff.returncode == 0


def compare_or_record(scenario: str, stage: Stage) -> list:
    """The differences between a scenario's run and its golden, as readable
    lines (empty when byte-identical). With ``F55_RECORD_GOLDEN=1`` the
    golden is (re)written instead — the only way the bytes change, and only
    on the unsplit code: once any of ``factory/`` differs from the base, a
    re-record would be the drift this guard exists to catch."""
    if os.environ.get(RECORD_ENV) == "1":
        assert on_unsplit_code(), (
            f"refusing to record the `{scenario}` golden: factory/ is not the base's "
            f"({BASE_COMMIT[:12]}). The goldens hold the UNSPLIT code's bytes; a run "
            "that differs on split code is a behaviour change, not a new golden.")
    raw = stage.artifacts()
    texts = [blob.decode("utf-8", errors="replace") for blob in raw.values()]
    live = {name: normalise(blob.decode("utf-8"), stage, texts)
            for name, blob in raw.items()}
    folder = GOLDEN_DIR / scenario
    if os.environ.get(RECORD_ENV) == "1":
        shutil.rmtree(folder, ignore_errors=True)
        for name, text in live.items():
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")
        return []
    if not folder.is_dir():
        return [f"no golden recorded for the `{scenario}` scenario "
                f"({folder.relative_to(REPO).as_posix()} is missing)"]
    recorded = {path.relative_to(folder).as_posix(): path.read_bytes()
                for path in sorted(folder.rglob("*")) if path.is_file()}
    problems = []
    for name in sorted(set(recorded) - set(live)):
        problems.append(f"{name}: recorded, but this run produced nothing")
    for name in sorted(set(live) - set(recorded)):
        problems.append(f"{name}: produced, but the golden has no such artifact")
    for name in sorted(set(live) & set(recorded)):
        if live[name].encode("utf-8") != recorded[name]:
            diff = difflib.unified_diff(
                recorded[name].decode("utf-8", errors="replace").splitlines(),
                live[name].splitlines(), f"golden/{name}", f"live/{name}",
                lineterm="", n=1)
            shown = list(itertools.islice(diff, 80))
            problems.append(f"{name} differs from the golden:\n" + "\n".join(shown))
    return problems


def _failing(severity: str = "major") -> str:
    """A failing review verdict with TWO findings, in this order (the
    verifiers vote on each, and the fix list carries both — so its order
    is something a golden can see)."""
    return _verdict(
        _finding(id="R-1", text="the helper is misnamed", severity=severity),
        _finding(id="R-2", text="the magic number is unexplained", severity=severity),
    )


def _scenario_pass(stage: Stage) -> None:
    """A clean pass: one round, green gates, a passing review, a PR."""
    env = stage.env("pass")
    stage.run(env, Seats())


def _scenario_fix_round(stage: Stage) -> None:
    """A fix round: round 1's review fails with findings, round 2 fixes
    them from the fix list and publishes."""
    env = stage.env("fix-round")
    seats = Seats(
        impl_files=[{}, {"impl.py": IMPL_GOOD.replace("42", "42  # fix round")}],
        reviews=(_failing(), _verdict()))
    stage.run(env, seats)
    stage.fix_lists(env, seats)


def _scenario_park(stage: Stage) -> None:
    """A park: two failing rounds, the arbiter rules the finding valid, the
    third round repeats it — review_not_converging, the work kept as a
    draft escalation PR."""
    env = stage.env("park")
    failing = _failing()
    seats = Seats(impl_files=[{}], reviews=(failing, failing),
                  arbiter={"ruling": "valid", "reason": "real defect"})
    stage.run(env, seats)
    stage.fix_lists(env, seats)


def _scenario_sweep(stage: Stage) -> None:
    """The stale-base sweep: a PR is published, main moves on without a
    conflict, and the next run's sweep re-validates the PR on the new base."""
    env = stage.env("sweep", Env76)
    stage.run(env, Seats())
    env.advance_remote_main(None, extra_file="remote_only.txt")
    stage.run(env, Seats())


#: Who the accept scenarios act as. ``recover --accept`` takes the approver
#: as input (the CLI passes the signed-in user) and writes it into the ledger
#: and the progress note; scripted like the clock, so the recorded bytes do
#: not depend on who runs the suite.
ACCEPTED_BY = "fixture-owner"


def _scenario_accept_pass(stage: Stage) -> None:
    """A successful ``recover --accept`` on a new_dependency park."""
    from _support.f101 import park

    parked = park(stage.tmp / "accept-pass")
    stage.adopt("accept-pass", parked.env)
    stage.note("accept/status.txt", f"{parked.accept(done_by=ACCEPTED_BY)}\n")
    stage.note("accept/ready-calls.txt", "\n".join(parked.ready) + "\n")
    stage.note("accept/waivers.jsonl", _waivers(parked.env))


def _scenario_accept_fail(stage: Stage) -> None:
    """A refused ``recover --accept``: the review of the accepted head
    fails, so the round stores its report and the task stays parked."""
    from _support.f101 import park
    from factory.approve import ApprovalError

    parked = park(stage.tmp / "accept-fail")
    stage.adopt("accept-fail", parked.env)
    try:
        parked.accept(session_runner=Seats(reviews=(_failing(),)), done_by=ACCEPTED_BY)
    except ApprovalError as exc:  # recover_task wraps the round's RunError
        stage.note("accept/error.txt", f"{exc}\n")
    else:
        stage.note("accept/error.txt", "NO ERROR RAISED\n")
    stage.note("accept/waivers.jsonl", _waivers(parked.env))


def _waivers(env) -> str:
    """The escalation waivers the ledger holds for the fixture project: the
    round records one (idempotent) before it validates, and the released
    SHA beside it on a pass."""
    lines = []
    for path in sorted((env.root / "approvals").glob("*.jsonl")):
        lines += [line for line in path.read_text(encoding="utf-8").splitlines()
                  if "waiver" in line]
    return "".join(line + "\n" for line in lines)


def _expected(*names: str) -> tuple:
    return names


#: scenario -> (its runner, the frozen functions the run must enter).
#: ``test_f55.test_ac_4`` checks that together they enter every one of
#: ``FROZEN``; each golden's ``entered.json`` is the recorded proof.
SCENARIOS = {
    "pass": (_scenario_pass,
             _expected("run_once", "_sweep_stale_prs", "_record_publish_followup")),
    "fix_round": (_scenario_fix_round,
                  _expected("run_once", "run_verifier_fanout", "_sweep_stale_prs",
                            "_record_publish_followup")),
    "park": (_scenario_park,
             _expected("run_once", "run_verifier_fanout", "_sweep_stale_prs")),
    "sweep": (_scenario_sweep,
              _expected("run_once", "_sweep_stale_prs", "revalidate_pr_base",
                        "_record_publish_followup")),
    "accept_pass": (_scenario_accept_pass, _expected("_recover_accept_leased")),
    "accept_fail": (_scenario_accept_fail,
                    _expected("_recover_accept_leased", "run_verifier_fanout")),
}


def run_scenario(name: str, tmp_path: Path, monkeypatch) -> tuple:
    """Drive one scenario; ``(stage, the declared functions it did not enter)``."""
    scenario, expected = SCENARIOS[name]
    stage = Stage(tmp_path / name, monkeypatch)
    scenario(stage)
    return stage, sorted(fn for fn in expected if stage.entered.get(fn, 0) < 1)


# --------------------------------------------------------------------------
# The split's shape: function lengths (AC-5)
# --------------------------------------------------------------------------

#: AC-5's line cap for a function.
FUNCTION_CAP = 150

#: The module and pipeline caps.
ORCHESTRATOR_CAP = 3_000
PIPELINE_MODULE_CAP = 1_600

#: The owner's amendment of 2026-12-19 (#245), met by the merge of main:
#: ``run_once`` stays in the orchestrator at its F-53 ceiling of 331 lines
#: (it may shrink, never grow), and F-53's ceiling allowlist is exactly
#: that entry: the shape guard reads no other ceiling from it.
F53_CEILING = 331
F53_CEILINGS = {"run_once": F53_CEILING}
RUN_ONCE = ORCHESTRATOR + ":run_once"

#: Every function elsewhere in ``factory/`` longer than the cap at the base,
#: listed by name at its base length: a ceiling it may shrink under and
#: never grow past. AC-5 per the 2026-12-09 amendment (#232): the cap covers
#: ``factory/orchestrator.py`` and ``factory/pipeline/``; every other
#: function over 150 lines at the F-55 base is listed here at that length;
#: every function not listed is within the cap. ``pin_list_violations``
#: holds this list to a subset of what the base actually contained, so an
#: entry may be dropped (its function is then held to 150) or lowered, never
#: added or raised.
#:
#: The list is DERIVED from the base and never hand-edited: on each merge of
#: main (:data:`BASE_COMMIT`) it is generated again from that commit's
#: ``factory/`` — what :func:`base_long_functions` reads — modules in path
#: order and, within a module, longest first (owner's amendment of
#: 2026-12-10, #236).
PINNED_LONG_FUNCTIONS = {
    "factory/approve.py:recover_task": 291,
    "factory/approve.py:_recover_escalation_pr": 222,
    "factory/approve.py:_recover_attempts_task": 215,
    "factory/approve.py:_recover_scope_task": 163,
    "factory/approve.py:_recover_revalidate_task": 159,
    "factory/approve.py:_recover_credential_task": 151,
    "factory/bench.py:bench_run": 467,
    "factory/bench.py:bench_add": 331,
    "factory/bench.py:_hidden_pins": 227,
    "factory/bench.py:_replay_one": 175,
    "factory/cli.py:build_parser": 668,
    "factory/contract.py:resolve_test_ref": 161,
    "factory/contractreview.py:review_contract": 348,
    "factory/doctor.py:project_report": 234,
    "factory/eval.py:grade_case": 176,
    "factory/eval.py:run_seed": 166,
    "factory/eval.py:render_report": 159,
    "factory/eval.py:_l2_review": 154,
    "factory/importer.py:run_import": 450,
    "factory/importer.py:plan_import": 309,
    "factory/importer.py:_repair_refused_proposal": 295,
    "factory/importer.py:sdk_import_session": 265,
    "factory/importer.py:build_import_prompt": 205,
    "factory/importer.py:render_summary": 189,
    "factory/importer.py:_account_reference": 167,
    "factory/l0.py:run_l0": 262,
    "factory/l0.py:check_diff_policy": 208,
    "factory/l1.py:run_l1": 179,
    "factory/l2.py:_validated_report": 239,
    "factory/l2.py:apply_convergence": 196,
    "factory/l2.py:apply_vote": 196,
    "factory/l2.py:combine_finding_votes": 194,
    "factory/l2.py:_extract_json": 168,
    "factory/profile.py:profile_semantic_violations": 184,
    "factory/publish.py:check_push_content": 186,
    "factory/sandbox.py:build_settings": 359,
    "factory/sandbox.py:run_sandboxed": 260,
    "factory/sandbox.py:_toolchain_allowread": 167,
    "factory/session.py:run_session": 450,
    "factory/session.py:_run_prepared": 359,
    "factory/session.py:run_session_sandboxed": 256,
    "factory/session.py:run_sessions_parallel": 199,
    "factory/session.py:build_options": 169,
    "factory/session.py:_fanout_sandboxed": 154,
    "factory/state.py:TaskQueue.recover_attempts": 151,
    "factory/status.py:gates_report": 222,
    "factory/status.py:render_status": 219,
    "factory/status.py:render_task_status": 197,
}


#: Pins whose function the base holds under ANOTHER key: pin key -> the base's key. Read by
#: :func:`pin_list_violations` only when a pin's own key is not the base's (F-55 AC-2:
#: ``_profile_semantic_violations`` left factory/contract.py for factory/profile.py under its
#: public name). Under a mapping every pin's rule holds — the base function was over the cap,
#: and the pin is at or below its base length — and a mapping whose pin is gone is a
#: violation: nothing stands here unused.
PIN_BASE_KEYS = {
    "factory/profile.py:profile_semantic_violations":
        "factory/contract.py:_profile_semantic_violations",
}


def function_lengths(source: str) -> dict:
    """``qualified name -> lines`` for every function in a module's source,
    nested functions included, measured as F-53 measures them
    (``end_lineno - lineno + 1``)."""
    lengths: dict = {}

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{scope}.{child.name}" if scope else child.name
                lengths[qual] = child.end_lineno - child.lineno + 1
                visit(child, qual)
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{scope}.{child.name}" if scope else child.name)

    visit(ast.parse(source), "")
    return lengths


def factory_functions() -> dict:
    """``path:qualified name -> lines`` for every function in the package."""
    out: dict = {}
    for path in sorted((REPO / FACTORY).rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        for qual, lines in function_lengths(path.read_text(encoding="utf-8")).items():
            out[f"{rel}:{qual}"] = lines
    return out


def base_long_functions() -> dict:
    """``path:qualified name -> lines`` for every function the BASE held
    outside ``orchestrator.py`` that was over the cap: the list AC-5's
    amendment names, read from history."""
    out = {}
    for path in _base_paths():
        if path.startswith(FACTORY + "/") and path.endswith(".py") and path != ORCHESTRATOR:
            for qual, lines in function_lengths(base_source(path).decode("utf-8")).items():
                if lines > FUNCTION_CAP:
                    out[f"{path}:{qual}"] = lines
    return out


def pin_list_violations(pins: dict | None = None, base: dict | None = None,
                        moved: dict | None = None) -> list:
    """The pin list is a SUBSET of the base's over-cap functions, each pinned
    at or below its base length. A dropped pin is allowed (``shape_violations``
    then holds the function to 150, so a pin cannot be dropped to dodge it);
    an added pin and a raised one are refused — a pin may only ever drop or
    lower. A pin the base holds under another key is read through ``moved``
    (:data:`PIN_BASE_KEYS` when the lists are the registry's own), under the
    same two rules; a mapping without its pin is refused. ``pins``, ``base``
    and ``moved`` are the three records; a test plants a mistake by passing
    others."""
    own = pins is None
    pins = PINNED_LONG_FUNCTIONS if own else pins
    base = base_long_functions() if base is None else base
    moved = (PIN_BASE_KEYS if own else {}) if moved is None else moved
    problems = []
    for key in sorted(pins):
        was = key if key in base else moved.get(key)
        if was is None:
            problems.append(f"{key} is pinned at {pins[key]} lines but was not over the "
                            "cap at the base: a pin may only be dropped or lowered")
        elif was not in base:
            problems.append(f"{key} is pinned at {pins[key]} lines and is mapped to {was}, "
                            "which was not over the cap at the base: a mapping must name "
                            "the base's own key of a function that was")
        elif pins[key] > base[was]:
            as_ = "" if was == key else f" as {was}"
            problems.append(f"{key} is pinned at {pins[key]} lines; at the base it "
                            f"was {base[was]}{as_}: a pin may only be dropped or lowered")
    for key in sorted(moved):
        if key not in pins:
            problems.append(f"{key} is mapped to {moved[key]} but no pin of that key "
                            "stands: every mapping must be used")
    return problems


def shape_violations() -> list:
    """AC-5 per the 2026-12-09 amendment (#232) and the owner's amendment on
    ``run_once`` (#245), three parts: (1) no function in
    ``orchestrator.py`` or ``factory/pipeline/**`` over the cap but
    ``run_once``, at its F-53 ceiling (it may shrink, never grow), and F-53's
    ceiling allowlist exactly that entry; (2) the listed functions no longer
    than
    their base length, the list a subset of the base's over-cap functions;
    (3) every other function in ``factory/`` within the cap. Then the module
    caps. (That nothing moved outside the package: ``move_violations``.)
    """
    problems = []
    functions = factory_functions()
    pinned = dict(PINNED_LONG_FUNCTIONS)
    ceilings = _f53_ceilings()
    for key, lines in sorted(functions.items()):
        path = key.split(":")[0]
        in_split = path == ORCHESTRATOR or path.startswith(PIPELINE_DIR + "/")
        if in_split:
            cap = ceilings.get("run_once", F53_CEILING) if key == RUN_ONCE else FUNCTION_CAP
            if lines > cap:
                problems.append(f"{key} is {lines} lines (cap {cap})")
        elif key in pinned:
            if lines > pinned.pop(key):
                problems.append(f"{key} grew to {lines} lines (pinned at "
                                f"{PINNED_LONG_FUNCTIONS[key]})")
        elif lines > FUNCTION_CAP:
            problems.append(f"{key} is {lines} lines (cap {FUNCTION_CAP})")
    for key in sorted(pinned):
        problems.append(f"{key} is pinned at {pinned[key]} lines but no longer exists "
                        "(a split or a rename: drop the pin in the same change)")
    problems += pin_list_violations()
    if ceilings != F53_CEILINGS:
        problems.append(f"tests/test_f53.py _CEILINGS is not exactly {F53_CEILINGS}: "
                        f"{ceilings}")
    for path in split_modules():
        lines = len((REPO / path).read_text(encoding="utf-8").splitlines())
        cap = ORCHESTRATOR_CAP if path == ORCHESTRATOR else PIPELINE_MODULE_CAP
        if lines > cap:
            problems.append(f"{path} is {lines} lines (cap {cap})")
    return problems


def _f53_ceilings() -> dict:
    """F-53's ratchet allowlist, read from ``tests/test_f53.py`` (no test
    module imports another; the dict is read as source)."""
    for node in ast.parse((REPO / "tests" / "test_f53.py").read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_CEILINGS" for t in node.targets):
            return dict(ast.literal_eval(node.value))
    raise AssertionError("tests/test_f53.py no longer defines _CEILINGS")


# --------------------------------------------------------------------------
# AC-6: every reference follows the code
# --------------------------------------------------------------------------


def base_source(path: str, repo: Path | None = None, base: str | None = None) -> bytes:
    """A file as committed at the F-55 base."""
    repo, base = _now(repo, base)
    _prefetch_base(repo, base)
    return subprocess.run(["git", "-C", str(repo), "show", f"{base}:{path}"],
                          check=True, capture_output=True).stdout


def base_module_tree(path: str, repo: Path | None = None, base: str | None = None) -> ast.Module:
    """A base module's tree: parsed once per process from its base source —
    or, when the file on disk is still byte for byte the base's (every
    module until the first move), that file's tree, already parsed — for
    the repo and the base that stand now (F-55 S2c-4: a test plants both).
    :func:`_base_module_tree_of` holds it per repo, base and path."""
    repo, base = _now(repo, base)
    return _base_module_tree_of(repo, base, path)


@functools.lru_cache(maxsize=None)
def _base_module_tree_of(repo: Path, base: str, path: str) -> ast.Module:
    source = base_source(path, repo, base)
    live = repo / path
    return (_file_tree(live) if live.is_file()
            and live.read_bytes() == source else ast.parse(source))


def base_module_read_map(path: str, repo: Path | None = None, base: str | None = None) -> tuple:
    """:func:`_read_map` of a base module, once per process (F-55 S2c-4: per
    repo, base and path — :func:`_base_module_read_map_of`)."""
    repo, base = _now(repo, base)
    return _base_module_read_map_of(repo, base, path)


@functools.lru_cache(maxsize=None)
def _base_module_read_map_of(repo: Path, base: str, path: str) -> tuple:
    return _read_map(_base_module_tree_of(repo, base, path))


def _is_partial_clone(repo: Path = REPO) -> bool:
    out = subprocess.run(
        ["git", "-C", str(repo), "config", "--get-regexp",
         r"^(remote\..*\.promisor|extensions\.partialclone)$"],
        capture_output=True, text=True).stdout
    return "true" in out


_LOCK_DIR = Path(tempfile.gettempdir())
_PREFETCHED: set = set()
_PREFETCH_WAIT = 120.0  # seconds a worker waits for another's prefetch before it goes on alone


def _serialised(lock: Path):
    """Hold ``lock`` alone while the caller uses what it protects. An advisory
    ``flock`` on an open descriptor: released when the holder finishes, or
    when it dies however it dies (the kernel closes the descriptor), so a run
    that is killed leaves nothing for the next one to wait on. A holder that
    hangs must not wedge the run — after ``_PREFETCH_WAIT`` seconds the caller
    goes on unserialised, as it does where the filesystem refuses locks."""
    handle = lock.open("a")
    deadline = time.monotonic() + _PREFETCH_WAIT
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError as exc:
            if (exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK)
                    or time.monotonic() >= deadline):
                break
            time.sleep(0.05)
    return contextlib.closing(handle)


def _prefetch_base(repo: Path = REPO, base: str = BASE_COMMIT) -> None:
    """Bring a partial clone every blob the base tree lacks, in one round trip.

    The factory's own gate clones are ``git clone --filter=blob:none``
    (``factory/runs.py``): every commit and tree is there, and a blob arrives
    when something reads it. Traced on such a clone: a read whose blob is
    still missing is one round trip to the remote (a ``fetch ... --stdin``
    launch, a few git processes), and only the FIRST read of each blob pays
    it — later readers find the blob in the object store. One ``git archive``
    of the whole base tree makes git ask for every blob it lacks in a single
    batched fetch, so the reads behind it — a ``git show`` per file, more
    than a hundred in this module — find everything local. Called before each
    base read: the first call in a process pays, the rest return at once.

    Under ``-n auto`` the workers start together and each wants the base. The
    lock serialises the prefetch across processes, so one worker fetches and
    the rest find the blobs local; without it each worker's archive, started
    before the first fetch lands, fetches the same blobs again. In a full
    clone this does nothing.

    A failure here is not reported: the read behind it raises its own, truer
    error, and fetches its blob its own way, as it would without this.
    """
    if (repo, base) in _PREFETCHED or not _is_partial_clone(repo):
        return
    key = hashlib.sha256(f"{repo.resolve()}:{base}".encode()).hexdigest()[:16]
    try:
        held = _serialised(_LOCK_DIR / f"f55-base-prefetch-{key}.lock")
    except OSError:
        held = contextlib.nullcontext()  # no lock file can be made here: go on alone
    with held:
        subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", base],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _PREFETCHED.add((repo, base))


def base_orchestrator_functions(pattern: str) -> list:
    """The module-level functions of the BASE orchestrator whose name
    matches ``pattern`` (``fnmatch``) — the split's own record of what
    moved, read from history rather than from a hand-kept list."""
    tree = ast.parse(base_source(ORCHESTRATOR))
    return sorted(node.name for node in tree.body
                  if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and fnmatch.fnmatchcase(node.name, pattern))


def module_level_defs(source: str) -> set:
    """Names a module defines itself (def / class), at module level."""
    return {node.name for node in ast.parse(source).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}


def _walk_imports(tree: ast.AST):
    """``(line, bound name, origin module or None, imported name)`` for
    every name every import statement binds, module-level and local."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.asname or alias.name.split(".")[0], \
                    alias.name if alias.asname else None, None
        elif isinstance(node, ast.ImportFrom) and not node.level:
            for alias in node.names:
                origin = f"{node.module}.{alias.name}"
                yield node.lineno, alias.asname or alias.name, origin, alias.name


def _defining_modules(name: str, world: _World) -> frozenset:
    """Every factory module that DEFINES ``name`` (a def, a class or an
    assignment of its own — not an import of it) in ``world``."""
    homes = set()
    for dotted in sorted(set(world.factory_modules()) | set(world._planted_modules)):
        surface = world.surface(dotted)
        if name in surface.bound and name not in surface.imports:
            homes.add(dotted)
    return frozenset(homes)


def defining_module(name: str) -> str | None:
    """The factory module that DEFINES ``name`` (a def, a class or an
    assignment of its own — not an import of it), when exactly one does."""
    homes = _defining_modules(name, _shared_world())
    return next(iter(homes)) if len(homes) == 1 else None


def import_violations(planted_tests: dict | None = None,
                      planted_modules: dict | None = None) -> list:
    """Every import under ``factory/`` and ``tests/`` that binds a name
    from a module that does not define it (module-level and
    function-local alike): the rule is "import a name from a module that
    defines it", and it holds for a name several modules each define as
    well — the import is a violation when the module it comes from is not
    one of them, and the line then names each. A name no module defines by
    its own statement (a submodule) is not judged here.
    Each line names the name as it is defined — under the name the import
    gave it, when it gave it another (``from x import N as _N``: "imports
    `N` as `_N`") — so a reader can match on the name itself.

    ``planted_tests`` (repo-relative path -> source) and ``planted_modules``
    (dotted name -> source) add files that do not exist, so a test can pin
    what the check says of one import without putting it on disk. A
    planted world judges what it planted: the files on disk are the same
    in every world, and are the unplanted run's to judge."""
    problems = []
    planted = bool(planted_tests or planted_modules)
    world = _World(planted_tests, planted_modules) if planted else _shared_world()
    modules = set(world.factory_modules()) | set(world._planted_modules)
    if planted:
        sources = sorted((planted_tests or {}).items())
        sources += [(_module_path(world, dotted), source)
                    for dotted, source in sorted((planted_modules or {}).items())]
    else:
        sources = [(path.relative_to(REPO).as_posix(), path.read_text(encoding="utf-8"))
                   for root in ("factory", "tests") for path in sorted((REPO / root).rglob("*.py"))]
    definers: dict = {}
    for rel, source in sources:
        for line, bound, origin, imported in _walk_imports(ast.parse(source)):
            if origin is None or origin.split(".")[0] != FACTORY:
                continue
            if origin in modules:
                continue  # the submodule itself
            holder, _, name = origin.rpartition(".")
            if name not in definers:
                definers[name] = _defining_modules(name, world)
            homes = definers[name]
            if homes and holder not in homes:
                renamed = f" as `{bound}`" if bound != name else ""
                problems.append(f"{rel}:{line}: imports `{name}`{renamed} from {holder}; "
                                f"it is defined in {', '.join(sorted(homes))}")
    return sorted(set(problems))


# --------------------------------------------------------------------------
# AC-7: docs and fences
# --------------------------------------------------------------------------

#: The current documents AC-7 names. (BUILD-ORDER's closed sections and
#: every closed BOOTSTRAP entry are history, not current documents.)
CURRENT_DOCS = (
    "BUILD-ORDER.md",
    "VALIDATOR-SPEC.md",
    "TASK-CONTRACT.md",
    "DESIGN-LOCAL-FACTORY.md",
    "README.md",
    "CLAUDE.md",
    "docs/run-loop.md",
)

#: Historical records: byte-identical to the base, always.
HISTORICAL_GLOBS = ("CODE-REVIEW-*.md", "corpus/**")

def _module_level_defs(tree: ast.Module) -> dict:
    """``name -> "function" | "class"`` for a module's own top-level defs."""
    return {node.name: ("class" if isinstance(node, ast.ClassDef) else "function")
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}


def definitions_at_base(repo: Path | None = None, base: str | None = None) -> dict:
    """``module path -> {name: kind}`` for every factory module at the base,
    read from history."""
    out = {}
    for path in _base_paths(repo, base):
        if path.startswith(FACTORY + "/") and path.endswith(".py"):
            out[path] = _module_level_defs(ast.parse(base_source(path, repo, base)))
    return out


def definitions_now(repo: Path | None = None) -> dict:
    """``module path -> {name: kind}`` for every factory module as it sits."""
    out = {}
    repo = REPO if repo is None else repo
    for path in sorted((repo / FACTORY).rglob("*.py")):
        out[path.relative_to(repo).as_posix()] = _module_level_defs(_file_tree(path))
    return out


def move_violations(now: dict | None = None, at_base: dict | None = None,
                   split: "set[str] | None" = None) -> list:
    """AC-5: every function and class the BASE orchestrator defined is
    defined exactly once in the split — the orchestrator or a module under
    ``factory/pipeline/`` — so none is lost, renamed or duplicated, and none
    moved into an existing module outside the package. A name another module
    already defined at the base is its own and is not judged.

    ``now`` and ``at_base`` are the two definition maps and ``split`` the
    modules that count as the split; a test plants a mistake by passing
    others.
    """
    now = definitions_now() if now is None else now
    at_base = definitions_at_base() if at_base is None else at_base
    split = set(split_modules()) if split is None else set(split)
    problems = []
    for name in sorted(at_base.get(ORCHESTRATOR, {})):
        homes = sorted(path for path, names in now.items() if name in names)
        kept = [path for path in homes if path in split]
        if not kept:
            problems.append(f"`{name}` was in {ORCHESTRATOR} at the base and is defined "
                            "nowhere in the split: lost, or renamed")
        elif len(kept) > 1:
            problems.append(f"`{name}` is defined in more than one module of the split: "
                            f"{kept}")
        for path in homes:
            if path not in split and name not in at_base.get(path, {}):
                problems.append(f"`{name}` moved into {path}, an existing module outside "
                                "factory/pipeline/")
    return problems


def moved() -> dict:
    """``function -> its module path`` for every BASE-orchestrator function
    that now lives outside ``orchestrator.py`` — read off history and the
    tree, never kept by hand. Empty until S2a moves the first function. The
    docs check and the source readers follow it; the re-export check and
    the second-hand read check are held against :func:`moved_bindings`,
    which has these functions with the classes and the constants. Not
    cached here: ``REPO``, ``BASE_COMMIT`` and the split are read at call
    time — a test plants the first two (F-55 S2c-3) — and :func:`_moved_of`
    holds the answer per repo, base and split."""
    return _moved_of(REPO, BASE_COMMIT, tuple(sorted(split_modules())))


@functools.lru_cache(maxsize=4)
def _moved_of(repo: Path, base: str, split: tuple) -> dict:
    born = definitions_at_base(repo, base).get(ORCHESTRATOR, {})
    now = definitions_now(repo)
    split = set(split)
    homes = {}
    for name, kind in born.items():
        if kind != "function":
            continue
        kept = sorted(path for path, names in now.items() if path in split and name in names)
        if kept and kept[0] != ORCHESTRATOR:
            homes[name] = kept[0]
    return homes


# The package's own text the docs guard reads (F-55 S4): its modules, and the tests' support modules
CODE_DOCS = (FACTORY, "tests/_support")


def _bound_names(target: ast.expr) -> set[str]:
    """The plain names one assignment target binds: the name itself; inside a
    tuple or a list target, the names it holds, a starred one among them, at
    any depth; a dotted path, a subscript or an attribute binds none."""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Starred):
        return _bound_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(_bound_names(item) for item in target.elts)) if target.elts else set()
    return set()


def _module_level_assignments(tree: ast.Module) -> set[str]:
    """The names a module's own top-level statements bind by an assignment
    (``NAME = …``, annotated or not): every plain name among the targets, a
    tuple's names among them at any depth. A dotted path binds no name of the
    module's, and an annotated name with no value binds nothing (F-55 S4: a
    tuple target was no name in the first form; its own test read so)."""
    bound: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            bound |= set().union(*(_bound_names(target) for target in node.targets))
        elif (isinstance(node, ast.AnnAssign) and node.value is not None
              and isinstance(node.target, ast.Name)):
            bound.add(node.target.id)
    return bound


def assignments_at_base(repo: Path | None = None, base: str | None = None) -> dict:
    """``module path -> {the names its own top-level assignments bind}`` for
    every factory module at the base, read from history."""
    out = {}
    for path in _base_paths(repo, base):
        if path.startswith(FACTORY + "/") and path.endswith(".py"):
            source = base_source(path, repo, base)
            out[path] = _module_level_assignments(ast.parse(source))
    return out


def assignments_now(repo: Path | None = None) -> dict:
    """The same for every factory module as it sits."""
    out = {}
    repo = REPO if repo is None else repo
    for path in sorted((repo / FACTORY).rglob("*.py")):
        key = path.relative_to(repo).as_posix()
        out[key] = _module_level_assignments(_file_tree(path))
    return out


def _moved_constants_of(at_base: dict, now: dict) -> dict:
    """``(the module a name was bound in at the base, the name) -> its NEW
    homes`` for every name that LEFT its base home: bound there at the base,
    bound there no longer, bound by a module now that did not bind it at the
    base — those are the new homes. A module that bound a name of its own at
    the base is no new home of it (``REASON_CAP``: the orchestrator's went to
    ``factory/pipeline/accounting.py``; ``eval.py`` and ``scoperequest.py``
    keep their own). A name still bound at its base home is not moved,
    wherever else it is bound (F-55 S4: the forced failure the reviewer
    ordered on 2026-12-25)."""
    out = {}
    for path, names in sorted(at_base.items()):
        for name in sorted(names):
            if name in now.get(path, set()):
                continue
            homes = sorted(module for module, bound in now.items()
                           if name in bound and name not in at_base.get(module, set()))
            if homes:
                out[(path, name)] = homes
    return out


def moved_constants() -> dict:
    """The MOVED constants with their NEW homes, read off the base and the
    tree the way :func:`moved` reads functions — never kept by hand, and not
    limited to the split modules: ``factory/gitcmd.py`` is outside them. A
    name bound to a callable by an assignment counts (F-55 S4, the reviewer:
    a doc naming it at its old module is stale). Read at call time, never
    cached: a test plants the tree (the lesson of :func:`reader_moved`)."""
    return _moved_constants_of(assignments_at_base(), assignments_now())


def _module_dotted(path: str) -> str:
    """A module path as a dotted reference reads it: ``factory/runs.py`` is
    ``factory.runs``."""
    return path.removesuffix(".py").replace("/", ".")


def _is_docstring(statement: ast.stmt) -> bool:
    """Whether a statement is a string constant: as the FIRST statement of a
    module, a class or a function, it is that body's docstring."""
    value = statement.value if isinstance(statement, ast.Expr) else None
    return isinstance(value, ast.Constant) and isinstance(value.value, str)


def _docstrings(tree: ast.AST) -> list:
    """``(the first line, the text)`` of every docstring of a tree: a string
    that is the first statement of a module, a class or a function."""
    bodies = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, bodies) and node.body and _is_docstring(node.body[0]):
            first = node.body[0]
            assert isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
            out.append((first.lineno, first.value.value))
    return out


def _comments(raw: bytes) -> list:
    """``(the line, the text)`` of every comment of a file, by tokenize."""
    tokens = tokenize.tokenize(io.BytesIO(raw).readline)
    return [(t.start[0], t.string) for t in tokens if t.type == tokenize.COMMENT]


def _old_home(old: str, names: Iterable) -> "re.Pattern[str] | None":
    """The pattern of a dotted reference ``<old>.<name>`` to one of ``names``,
    the name ending where an identifier ends; None when there is no name."""
    words = sorted(re.escape(name) for name in names)
    if not words:
        return None
    return re.compile(re.escape(old) + r"\.(" + "|".join(words) + r")(?![A-Za-z0-9_])")


def _old_homes_in(path: Path, where: str, reads: list) -> list:
    """``(the file, the line, the text)`` of every old home that ONE file's
    docstrings and comments name; a file that is no Python is named so."""
    raw = path.read_bytes()
    try:
        docstrings = _docstrings(ast.parse(raw))
        lines = [(first + offset, line) for first, text in docstrings
                 for offset, line in enumerate(text.splitlines())]
        places = [(line, text, "docstring") for line, text in lines]
        places += [(line, text, "comment") for line, text in _comments(raw)]
    except (SyntaxError, tokenize.TokenError) as error:
        return [(where, 0, f"not read as Python: {error}")]
    found = []
    for line, text, kind in places:
        for module, pattern, names in reads:
            for hit in (pattern.finditer(text) if pattern else ()):
                name = hit.group(1)
                home = names[name] if isinstance(names[name], str) else " and ".join(names[name])
                found.append((where, line, f"a {kind} names `{module}.{name}` at its old home; "
                                           f"its home is {home}"))
    return found


def code_doc_violations(repo: Path | None = None, functions: dict | None = None,
                        constants: dict | None = None) -> list:
    """Where the package's own text names a moved name at its OLD home: a
    dotted reference ``factory.orchestrator.<a moved function>`` (every moved
    function lived in the orchestrator) or
    ``factory.<the module a moved constant was bound in at the base>.<the
    constant>``, in a docstring (by ast) or a comment (by tokenize) of a
    Python file under ``factory/`` or ``tests/_support/``. The new home and
    a bare name are no violation, and neither is a module that bound a name
    of its own at the base. (AC-7, F-55 S4: the reviewer's ruling of
    2026-12-25 — by tokenize or ast, never grep.) ``repo``, ``functions`` and
    ``constants`` are what a test plants."""
    repo = REPO if repo is None else repo
    functions = moved() if functions is None else functions
    constants = moved_constants() if constants is None else constants
    by_module: dict = {}
    for (path, name), homes in constants.items():
        by_module.setdefault(_module_dotted(path), {})[name] = homes
    old = _module_dotted(ORCHESTRATOR)
    reads = [(old, _old_home(old, functions), functions)]
    reads += [(module, _old_home(module, names), names)
              for module, names in sorted(by_module.items())]
    found: list = []
    for root in CODE_DOCS:
        files = (p for p in (repo / root).rglob("*.py") if "__pycache__" not in p.parts)
        for path in sorted(files):
            found += _old_homes_in(path, path.relative_to(repo).as_posix(), reads)
    return [f"{where}:{line}: {text}" for where, line, text in sorted(found)]


def reader_moved() -> dict:
    """Not cached: ``moved()`` is read at call time, as the registry always
    has — a test plants that name (F-55 S2c-3, the sixth failure of the
    un-planted baseline: a cache here outlived the plant)."""
    table = tuple(sorted(RENAMED_READERS.items()))
    return {**moved(), **_renamed_homes(REPO, table, tuple(sorted(split_modules())))}


@functools.lru_cache(maxsize=1)
def _renamed_homes(repo: Path, table: tuple, split: tuple) -> dict:
    """The base names a move RENAMED, and where each stands now —
    ``RENAMED_READERS``, the table the seam guard's reach check reads (one
    source, not a copy). An entry's home is where the name it carries now is
    made, when that is a module of the split other than the orchestrator; the
    entry shim that keeps the base name there is not, as far as the readers
    are concerned, where its code lives. (F-55 S2c-3: the slice whose rename
    made the table.) The cache is keyed on the repo, the table AND on the
    split (F-55 S2c-4): the repo, because the split is a list of paths that two
    repos can share; the table and the split, the two things a test plants
    (``RENAMED_READERS``; the pipeline directory). A planted one misses the
    cache by construction."""
    now = definitions_now(repo)
    split = set(split)
    homes: dict = {}
    for base, new in table:
        kept = sorted(path for path, names in now.items() if path in split and new in names)
        if kept and kept[0] != ORCHESTRATOR:
            homes[base] = kept[0]
    return homes


def _own_bindings(tree: ast.Module) -> frozenset:
    """The names a module binds by its own top-level statement — a def, a
    class, an assignment, a loop's or a ``with``'s target — never an
    import, and never a comprehension's target (it binds in the
    comprehension's own scope)."""
    scope = _scopes_of(tree)[tree]
    return frozenset((scope.own_stores - scope.comprehension_targets)
                     | scope.aliases.keys() | scope.classes) - scope.imports.keys()


def moved_bindings() -> dict:
    """``name -> its module path`` for every module-level binding the BASE
    orchestrator made by its own statement — a function, a class or an
    assignment — that only a module under ``factory/pipeline/`` makes now.
    :func:`moved` is the functions among these, for the checks that are
    about code; this is every name a reader can reach, a constant's
    included, and is what the second-hand read check
    (:func:`secondhand_read_violations`) and the re-export check
    (:func:`reexport_violations`) are held against. Not cached here, for the
    reason :func:`moved` gives; :func:`_moved_bindings_of` holds the answer
    per repo, base and split."""
    return _moved_bindings_of(REPO, BASE_COMMIT, tuple(sorted(split_modules())))


@functools.lru_cache(maxsize=4)
def _moved_bindings_of(repo: Path, base: str, split: tuple) -> dict:
    born = _own_bindings(ast.parse(base_source(ORCHESTRATOR, repo, base)))
    now = {path: _own_bindings(_file_tree(repo / path)) for path in split}
    homes = {}
    for name in sorted(born):
        kept = sorted(path for path, names in now.items() if name in names)
        if kept and kept[0] != ORCHESTRATOR:
            homes[name] = kept[0]
    return homes


#: AC-5 names what moves: the F-54 gate-layer registry — the list, its entry
#: type, the reader every reader reads, and the validation that reader stands
#: on — and the two stored-report helpers. They moved in S2a's second part,
#: and :func:`named_move_violations` holds them where they moved to.
NAMED_MOVES = ("GATE_LAYERS", "GateLayer", "gate_layer_names",
               "_validated_gate_layers", "_store", "_judged_tree")


def named_move_violations(homes: dict | None = None) -> list:
    """AC-5 names six bindings as moving into ``factory/pipeline/``: each
    must be a moved binding — made now by a module under the package and
    by nothing else. ``homes`` is what :func:`moved_bindings` reads off the
    tree, or a mapping a test plants.

    A name that is no moved binding — the orchestrator still makes it, or
    nothing does — and one made outside the package are each named with
    what became of them; which module under the package holds a name is
    the tree's to say, not this check's."""
    homes = moved_bindings() if homes is None else homes
    problems = []
    for name in NAMED_MOVES:
        home = homes.get(name)
        if home is None:
            problems.append(f"AC-5 names `{name}` as moving into factory/pipeline/, but it is "
                            "not a moved binding: the orchestrator still makes it, or nothing does")
        elif not home.startswith("factory/pipeline/"):
            problems.append(f"AC-5 names `{name}` as moving into factory/pipeline/, but it is "
                            f"made in {home}")
    return problems


def _module_path(world: _World, dotted: str) -> str:
    """A factory module's file as the tree shows it: its real one, or the
    one a planted module would have."""
    path = (REPO / (dotted.replace(".", "/") + ".py") if dotted in world._planted_modules
            else world._path_of(dotted))
    return path.relative_to(REPO).as_posix()


def _moved_name(bound: str, origins: Iterable, homes: dict, dotted_of: dict) -> "str | None":
    """The moved name an import binding stands for: the name it binds
    (``from x import N``) or the one the import renamed (``from x import N
    as _N``) — when the import takes it from the module that defines it
    now. A same-named function imported from any other module is that
    module's own (``factory.status`` has a ``_tokens`` of its own beside
    the one that moved), and no reference to the name that moved."""
    for origin in origins:
        holder, _, original = origin.rpartition(".")
        home = homes.get(original)
        if home is not None and holder == dotted_of.get(home, home):
            return original
    return None


_SECTION = re.compile(r"^### (F-\d+) ")
_PHASE = re.compile(r"^#{1,2} ")


def _open_line_numbers(document: str, ledger: str, current: str = "F-55") -> set:
    """The numbers of the lines of a BUILD-ORDER document that are CURRENT:
    everything before its first work-order section, and every ``### F-NN``
    section whose work order the ledger does not record — or which is
    ``current``, the work order under construction. A recorded work
    order's section is history: it says where a function lived when that
    work order was built, and stays byte for byte.

    A phase heading (``## …``) ends the section before it: what stands
    under it, up to the phase's first ``### F-NN``, is no work order's and
    is current, whatever the ledger says of the work order above it
    (review, round 1, B2)."""
    recorded = set(re.findall(r"^## (F-\d+)\b", ledger, re.M))
    open_numbers, section = set(), None
    for number, line in enumerate(document.split("\n"), start=1):
        heading = _SECTION.match(line)
        if heading:
            section = heading.group(1)
        elif _PHASE.match(line):
            section = None
        if section is None or section == current or section not in recorded:
            open_numbers.add(number)
    return open_numbers


def doc_violations() -> list:
    """Where a current document names a moved function without naming its
    new home (the same line must carry the module path). Of BUILD-ORDER.md
    only its open sections are current (:func:`_open_line_numbers`); the
    other documents whole. The package's own text too:
    :func:`code_doc_violations` (F-55 S4)."""
    problems = []
    ledger = (REPO / ".factory" / "BOOTSTRAP.md").read_text(encoding="utf-8")
    for doc in CURRENT_DOCS:
        text = (REPO / doc).read_text(encoding="utf-8")
        current = (_open_line_numbers(text, ledger) if doc == "BUILD-ORDER.md"
                   else None)
        for number, line in enumerate(text.splitlines(), start=1):
            if current is not None and number not in current:
                continue
            for name, home in sorted(moved().items()):
                if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", line) \
                        and home not in line:
                    problems.append(f"{doc}:{number}: names `{name}` but not its "
                                    f"home {home}")
    problems += code_doc_violations()
    return problems


def _disk_names(pattern: str) -> set[str]:
    """The repo-relative names of the files a history glob names in the
    tree, exactly as the disk lists them.

    Every directory is read with ``os.scandir`` and each name is matched in
    its exact case: a folder of the pattern in its parent's listing first,
    then the names under it. No path lookup. On a case-insensitive disk
    (macOS) ``REPO / "CODE-REVIEW-1.md"`` finds ``code-review-1.md`` and
    ``REPO / ".factory"`` finds ``.Factory``, and a record would read as
    here that CI's Ubuntu calls missing. The base's names are exact, so the
    tree's are read exactly, folders too: a folder not there by its exact
    name lists nothing. The two shapes :data:`HISTORICAL_GLOBS` uses: a
    name pattern in one directory, and a directory followed by ``**``
    (everything in it and below)."""
    parts = pattern.split("/")
    below = parts[-1] == "**"
    names: set[str] = set()
    directory, prefix = REPO, ""
    for component in parts[:-1]:
        try:
            entries = list(os.scandir(directory))
        except (NotADirectoryError, FileNotFoundError):
            return names  # nothing of that name here
        found = next((entry for entry in entries if entry.name == component
                      and entry.is_dir(follow_symlinks=False)), None)
        if found is None:
            return names  # not there by its exact name: nothing to list under it
        directory, prefix = Path(found.path), prefix + component + "/"
    pending = [(directory, prefix)]
    while pending:
        directory, prefix = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except (NotADirectoryError, FileNotFoundError):
            continue  # nothing of that name here: no file to list
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if below:
                    pending.append((Path(entry.path), prefix + entry.name + "/"))
            elif fnmatch.fnmatchcase(entry.name, "*" if below else parts[-1]):
                names.add(prefix + entry.name)
    return names


def _on_disk(relative: str) -> bool:
    """Whether a file of exactly this name is in the tree, by its
    directory's own listing (:func:`_disk_names`), never by a path lookup."""
    return relative in _disk_names(relative)


def bootstrap_history_violations() -> list:
    """The closed BOOTSTRAP entries — every byte before this work order's
    ``## F-55`` heading — against the base.

    A verdict, never a crash: a ledger that is gone is named as gone, by its
    exact name. What came after the base — this work order's entry, a later
    work order's — is not history and is not judged."""
    base = base_source(".factory/BOOTSTRAP.md")
    if not _on_disk(".factory/BOOTSTRAP.md"):
        return [f".factory/BOOTSTRAP.md: the ledger is missing; its {len(base)} bytes "
                "before the F-55 heading are history"]
    live = (REPO / ".factory" / "BOOTSTRAP.md").read_bytes()
    marker = b"\n## F-55"
    cut = live.index(marker) if marker in live else len(live)
    if cut != len(base) or live[:cut] != base:
        first = next((i for i, (a, b) in enumerate(zip(live[:cut], base))
                      if a != b), min(cut, len(base)))
        return [f".factory/BOOTSTRAP.md: the {len(base)} bytes before the F-55 "
                f"heading are history; they first differ at byte {first} "
                f"(live has {cut} bytes before the heading)"]
    return []


def historical_violations() -> list:
    """Every historical record against the base, byte for byte — and a
    verdict for every path the history globs name, never a crash.

    Byte-identical is a property of what the base holds. A record the base
    had must still be here, unchanged, under its exact name: one that is
    gone is named as missing — re-cased counts as gone, on any disk — and
    one that differs as differing. A file under the globs that the base did
    not have came after it, as this work order's own entry in the ledger
    did, and is no record of the base's: it is not judged, and nothing of
    the base's is read for it."""
    problems = bootstrap_history_violations()
    on_disk: set[str] = set()
    for pattern in HISTORICAL_GLOBS:
        on_disk.update(_disk_names(pattern))
    at_base = {path for path in _base_paths()
               if any(fnmatch.fnmatchcase(path, pattern) for pattern in HISTORICAL_GLOBS)}
    for path in sorted(at_base | on_disk):
        if path not in at_base:
            continue  # came after the base: no record of its, nothing of the base's to read
        live = REPO / path
        if path not in on_disk:
            problems.append(f"{path}: a historical record is missing")
        elif live.read_bytes() != base_source(path):
            problems.append(f"{path}: a historical record differs from the base")
    return problems


def _base_paths(repo: Path | None = None, base: str | None = None) -> list:
    """Every path at the base — of ``repo`` at ``base``; the globals unless a
    cached reader, which is keyed on the two, passes its own (F-55 S2c-4)."""
    repo, base = _now(repo, base)
    listed = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "--name-only",
                             base], check=True, capture_output=True, text=True).stdout
    return listed.split("\n")


def _imported_modules(nodes: Iterable, world: _World) -> set:
    """The factory modules a sequence of import statements imports."""
    edges: set = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                for cut in range(1, len(parts) + 1):
                    if world.is_factory_module(".".join(parts[:cut])):
                        edges.add(".".join(parts[:cut]))
        elif isinstance(node, ast.ImportFrom) and not node.level:
            base = node.module or ""
            if world.is_factory_module(base):
                edges.add(base)
            for alias in node.names:
                target = f"{base}.{alias.name}" if base else alias.name
                if world.is_factory_module(target):
                    edges.add(target)
    return edges


def import_graph(module_level_only: bool = True) -> dict:
    """``factory module -> the factory modules it imports``.

    The default is the IMPORT-TIME graph — module-level imports only —
    which is what "the package layering" means: at the base it is acyclic,
    while counting function-local imports too joins 25 modules into one
    strongly connected component (lazy imports defer cycles everywhere).
    ``module_level_only=False`` counts every import statement.
    """
    world = _shared_world()
    graph: dict = {}
    for dotted in sorted(world.factory_modules()):
        tree = world._tree(dotted)
        nodes = tree.body if module_level_only else list(ast.walk(tree))
        edges = _imported_modules(nodes, world)
        edges.discard(dotted)
        graph[dotted] = edges
    return graph


def imports_between(source: str, target: str) -> list:
    """Lines of ``source`` (a factory module's dotted name) with an import
    statement naming ``target`` — module-level, function-local or under
    ``TYPE_CHECKING``: a dependency is a dependency however it is deferred."""
    world = _shared_world()
    tree = world._tree(source)
    lines = []
    for node in ast.walk(tree):
        if target in _imported_modules([node], world):
            lines.append(node.lineno)
    return sorted(lines)


def layering_violations() -> list:
    """The split's own layering: nothing under ``factory/pipeline/`` imports
    ``orchestrator.py`` in any form — a module that reaches back to the
    code it was cut out of is a cycle, deferred or not."""
    problems = []
    pipeline = [dotted for dotted in sorted(_shared_world().factory_modules())
                if dotted.startswith("factory.pipeline")]
    for dotted in pipeline:
        for line in imports_between(dotted, "factory.orchestrator"):
            problems.append(f"{dotted}:{line}: imports factory.orchestrator back "
                            "(the package the code moved out of)")
    return problems


def cycle_violations() -> list:
    """Every import cycle in the package's LAYERING (module-level imports;
    see :func:`import_graph`), each named as the loop a reader can follow."""
    graph = import_graph()
    index: dict = {}
    low: dict = {}
    stack: list = []
    on_stack: set = set()
    cycles: list = []
    counter = [0]

    def visit(node: str) -> None:
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for edge in sorted(graph.get(node, ())):
            if edge not in index:
                visit(edge)
                low[node] = min(low[node], low[edge])
            elif edge in on_stack:
                low[node] = min(low[node], index[edge])
        if low[node] == index[node]:
            component = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                path = " -> ".join(sorted(component)) + f" -> {sorted(component)[0]}"
                cycles.append(f"import cycle: {path}")
            elif node in graph.get(node, ()):
                cycles.append(f"import cycle: {node} imports itself")

    for node in sorted(graph):
        if node not in index:
            visit(node)
    return sorted(cycles)


def toolkit_cycle_broken() -> list:
    """AC-2's named cycle: ``contract`` and ``toolkit`` must not import each
    other in any form. At the base ``toolkit`` imports ``contract`` at
    module level and ``contract`` imports ``toolkit`` inside a function."""
    forward = imports_between("factory.contract", "factory.toolkit")
    backward = imports_between("factory.toolkit", "factory.contract")
    if forward and backward:
        return [f"the contract/toolkit import cycle is still there: "
                f"factory/contract.py:{forward} imports toolkit and "
                f"factory/toolkit.py:{backward} imports contract"]
    return []


def reexport_violations(planted_modules: dict | None = None,
                        moved_names: "dict | None" = None) -> list:
    """Every module that binds a moved name its own code never reads — a
    re-export left for its callers' sake — and every ``__all__`` outside
    the name's home that offers it.

    A moved name is whatever :func:`moved_bindings` names — a function, a
    class or a constant — or what ``moved_names`` plants, and a module
    binds it under the name it moved as or under one the import gave it
    (``from x import N as _N``): the provider's side of a second-hand read
    (review, round 1, A1). An import of a same-named function from a
    module that is not the name's home is that module's own, and no
    reference to the name that moved (:func:`_moved_name`).
    ``planted_modules`` adds modules that do not exist."""
    homes = moved_bindings() if moved_names is None else moved_names
    if not homes:
        return []
    world = _World(planted_modules=planted_modules) if planted_modules else _shared_world()
    through = world.read_through()
    modules = sorted(set(world.factory_modules()) | set(world._planted_modules))
    dotted_of = {_module_path(world, dotted): dotted for dotted in modules}
    problems = []
    for dotted in modules:
        surface = world.surface(dotted)
        tree = world._tree(dotted)
        exported: set = set()
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
                exported = {elt.value for elt in getattr(node.value, "elts", ())
                            if isinstance(elt, ast.Constant)}
        for name, home in sorted(homes.items()):
            if dotted != dotted_of.get(home, home) and name in exported:
                problems.append(f"{dotted} lists the moved `{name}` in __all__: a re-export")
        for bound, origins in sorted(_scopes_of(tree)[tree].imports.items()):
            name = _moved_name(bound, origins, homes, dotted_of)
            if name is None or dotted == dotted_of.get(homes[name], homes[name]):
                continue  # not a moved name; or its own home, binding what it defines
            as_ = f" as `{bound}`" if bound != name else ""
            if bound not in surface.read and bound not in through.get(dotted, ()):
                problems.append(
                    f"{dotted} binds the moved `{name}`{as_} but nothing reads it through "
                    f"that module: a re-export for its callers' sake "
                    f"(it lives in {homes[name]})")
    return sorted(problems)


def _getattr_literal(node: ast.AST) -> "tuple[ast.expr, str] | None":
    """``(object, name)`` when ``node`` is ``getattr(X, "name")`` with the
    name written out as a string; None for any other call, and for a name
    held in a variable."""
    if (isinstance(node, ast.Call) and _dotted(node.func) is not None
            and _dotted(node.func).split(".")[-1] == "getattr"
            and len(node.args) >= 2 and not isinstance(node.args[0], ast.Starred)
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)):
        return node.args[0], node.args[1].value
    return None


def _object_reads(node: ast.AST, binder: _Binder):
    """``(module, name)`` for each way ``node`` loads a name THROUGH a
    factory module that its object expression resolves to: an attribute
    load ``<module>.<name>``, and ``getattr(<module>, "<name>")`` with a
    literal name. The binding is resolved where it stands — an alias, a
    module-level or a function-local import (:class:`_Binder`). A name held
    in a variable, a subscript or a parameter-carried module is no read
    this can see."""
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        ref = binder.chain(node.value, node)
        if ref.kind == "module":
            yield ref.module, node.attr
        return
    if isinstance(node, ast.Call):
        got = _getattr_literal(node)
        if got is not None:
            ref = binder.chain(got[0], node)
            if ref.kind == "module":
                yield ref.module, got[1]


def secondhand_read_violations(planted_tests: dict | None = None,
                               planted_modules: dict | None = None,
                               moved_names: "dict | None" = None) -> list:
    """AC-6: every load under ``factory/`` and ``tests/`` of a moved name
    read SECOND-HAND — through a factory module that does not define it,
    and so only imports it, or does not bind it at all. The import check
    (:func:`import_violations`) sees ``from X import name``; this sees the
    reference that never was an import statement: ``orchestrator.name``
    read where the orchestrator only imports ``name`` for the readers it
    kept (review, round 1, A1). It is a re-export's other half — the
    caller it was left for — and it breaks the day that import goes.

    Judged on MOVED names only (:func:`moved_bindings`, or ``moved_names``
    planted): a function, a class or a constant, read under the name it
    moved as or under one the importing module gave it (``from x import N
    as _N``). A name that never moved is read through the module importing
    it all over the base's own tests, and AC-6 clears those its own way.
    A read through the name's home, and through a module that defines a
    name of its own, is no violation. Each line names where the read is,
    the module read through, and the one that defines the name.
    """
    homes = moved_bindings() if moved_names is None else moved_names
    if not homes:
        return []
    planted = bool(planted_tests or planted_modules)
    world = _World(planted_tests, planted_modules) if planted else _shared_world()
    modules = sorted(set(world.factory_modules()) | set(world._planted_modules))
    dotted_of = {_module_path(world, dotted): dotted for dotted in modules}
    # A planted world scans what it planted: the files on disk are the same
    # in every world, and are the unplanted run's to judge.
    scanned = sorted(world._planted_modules) if planted else modules
    files = [(_module_path(world, dotted), dotted) for dotted in scanned]
    tests = sorted(world.test_sources())
    if planted:
        tests = [rel for rel in tests if rel in world._planted_tests]
    files.extend((rel, rel) for rel in tests)
    problems = []
    for rel, key in files:
        binder = world.binder(key)
        for node in ast.walk(binder.tree):
            for module, name in _object_reads(node, binder):
                tree = world._tree(module)
                scope = _scopes_of(tree)[tree]
                if name in _own_bindings(tree):
                    continue  # a name of this module's own, whatever moved elsewhere
                original = _moved_name(name, scope.imports.get(name, ()), homes, dotted_of)
                if original is None:
                    if name in scope.imports or name not in homes:
                        continue  # never moved; or another module's own function of that name
                    original = name  # bound here by nothing at all: not even an import
                if module == dotted_of.get(homes[original], homes[original]):
                    continue  # read through the module that defines it
                as_ = f" as `{name}`" if name != original else ""
                bound = "only imports it" if name in scope.imports else "does not bind it"
                problems.append(f"{rel}:{node.lineno}: reads the moved `{original}` through "
                                f"{module}{as_}, which {bound}; it is defined in {homes[original]}")
    return sorted(set(problems))


# ---- AC-6: the tests that read a module's source ---------------------------

@dataclass(frozen=True)
class Reader:
    """A function or module-level block under ``tests/`` that names the
    source of a module the split touches.

    ``reads``: the module files it reads as text or AST (empty when the
    path is only listed, e.g. among protected paths). ``about``: the BASE
    orchestrator functions whose code carries the property it pins — each
    must be defined in a module the reader reads, so a move is never read
    past. ``everywhere``: the property is about the whole split, so every
    module of it must be read. ``mutants``: the recorded mutants of the
    property (ids in ``MUTANTS``); a reader whose code has moved carries
    at least one.
    """

    reads: tuple = ()
    about: tuple = ()
    everywhere: bool = False
    mutants: tuple = ()


@dataclass(frozen=True)
class Mutant:
    """One recorded mutant: an exact-string replacement in one file.

    ``count`` is how many times ``old`` must occur there (1 unless the
    mutant is a deliberate joint one); a stale anchor is refused, never
    run. ``killers`` are the tests that must go RED on it.
    """

    file: str
    old: str
    new: str
    count: int = 1
    killers: tuple = ()


#: Every function or module-level block under ``tests/`` that names a
#: split module's source — the census :func:`source_mentions` is held
#: against this registry, so a new reader cannot appear unregistered.
#: ``about`` names the BASE orchestrator functions whose code carries the
#: pinned property; when one of them moves, the reader must read its new
#: home and carry a mutant that still dies there. Filled at the base.
SOURCE_READERS: dict = {
    # F-55 S2c-3: the test that holds the registry to RENAMED_READERS names reviewrun's source.
    "tests/test_f55.py::test_the_reader_registry_follows_a_renamed_reader_"
    "through_the_one_table": Reader(reads=("factory/pipeline/reviewrun.py",)),
    # … and the one that holds the caches to what a test plants names the orchestrator's.
    "tests/test_f55.py::test_a_cached_read_follows_what_a_test_plants": Reader(
        reads=("factory/orchestrator.py",)),
    # F-55 S2c-4: the test that holds the base caches to a plant names the orchestrator's;
    # the one that holds the renamed readers' homes to it names reviewrun's.
    "tests/test_f55.py::test_the_base_caches_follow_what_a_test_plants": Reader(
        reads=("factory/orchestrator.py",)),
    "tests/test_f55.py::test_the_renamed_homes_follow_the_repo_a_test_plants": Reader(
        reads=("factory/orchestrator.py", "factory/pipeline/__init__.py",
               "factory/pipeline/reviewrun.py")),
    # … and the pin for the read-through map's key names the orchestrator's.
    "tests/test_f55.py::test_the_read_through_map_follows_the_repo_and_not_the_base": Reader(
        reads=("factory/orchestrator.py",)),
    # … and the one that holds every keyed cache to its arguments names three of their sources.
    "tests/test_f55.py::test_the_keyed_caches_read_the_arguments_they_are_keyed_on": Reader(
        reads=("factory/orchestrator.py", "factory/pipeline/__init__.py",
               "factory/pipeline/reviewrun.py")),
    "tests/_support/f55.py::<module>": Reader(),  # the path constant
    "tests/_support/f55.py::named_move_violations": Reader(),  # the package's path, as a prefix
    "tests/test_f28.py::<module>": Reader(),  # JUDGE_MODULES: a protected-path list
    "tests/test_f55.py::test_ac_4": Reader(),  # the fence check's planted paths
    # test_ac_5_nothing_moved_outside_the_package: the planted definition maps' keys
    "tests/test_f55.py::test_ac_5_nothing_moved_outside_the_package": Reader(),
    # The planted name tables and registry of S2a's two guard tests.
    "tests/test_f55.py::test_a_string_names_a_split_module_only_when_it_is_unambiguous": (
        Reader()),
    "tests/test_f55.py::test_a_source_reader_is_judged_on_what_it_names": Reader(),
    "tests/test_f53.py::<module>": Reader(  # ORCH: the phase drivers' shape
        reads=(ORCHESTRATOR,), about=("_run_task",)),
    # A property of the WHOLE split: no private run-id minter, one
    # definition of the merged test, no seat drafts a read path.
    "tests/test_f26.py::test_review31_run_ids_come_from_the_public_api": Reader(
        reads=(ORCHESTRATOR,), everywhere=True),
    "tests/test_f93.py::test_ac_1": Reader(reads=(ORCHESTRATOR,), everywhere=True),
    "tests/test_f127.py::test_drafts_are_never_a_read_path": Reader(
        reads=(ORCHESTRATOR,), everywhere=True),
    "tests/test_f43.py::<module>": Reader(),  # _EGRESS_MODULES: its keys are paths
    "tests/test_f43.py::test_ac_6": Reader(  # the PR-body call scrubs its inputs
        # F-55 S2d-2: the PR-body writer moved to prpublish; its call and the fences are
        # read there.
        reads=(ORCHESTRATOR, "factory/pipeline/reviewrun.py"),
        about=("_publish_body", "_log_vents"),
        # F-55 S2c-2: the review code's vent writer moved; its flush is recorded at the new home.
        mutants=("f43-vent-flush-without-secrets",)),
    "tests/test_f43.py::test_review3": Reader(  # the run-secrets line under the lease
        reads=(ORCHESTRATOR,), about=("_run_task",)),
    "tests/test_f100.py::test_every_seat_call_passes_the_registry_config": Reader(
        # F-55 S2c-3: the round's and the final review's seat calls moved to reviewrun; S2d,
        # slice B: the accept round's to acceptrecovery.
        reads=("factory/pipeline/reviewrun.py", "factory/pipeline/acceptrecovery.py"),

        about=("_recover_accept_leased", "_review_final", "_review_round"),
        # F-55 S2c-3: the registry follows the two renamed entries — their property's
        # mutant is recorded at the home they moved to.
        mutants=("f100-review-seat-call-without-config",)),
    "tests/test_f100.py::test_r2_the_fanout_repair_carries_role_and_config": Reader(
        # F-55 S2d, slice B: the accept round moved to acceptrecovery.
        reads=("factory/pipeline/acceptrecovery.py",), about=("_recover_accept_leased",),
        mutants=("f100-r2-accept-repair-role-dropped",)),
    "tests/test_f100.py::test_r5_run_secrets_refuses_none_config": Reader(
        # F-55 S2d-1: the revalidation path's sink call moved to sweep; the no-substitution pin
        # stays on the orchestrator and is added on sweep.
        reads=(ORCHESTRATOR, "factory/pipeline/acceptrecovery.py",
               "factory/pipeline/sweep.py"),
        about=("_recover_accept_leased", "_revalidate_gate_pass"),
        mutants=("f100-r5-accept-sink-loses-the-config",)),
    "tests/test_f121.py::test_every_push_names_the_range_it_publishes": Reader(
        # F-55 S2d-2: the publish path's three pushes moved to prpublish.
        reads=(ORCHESTRATOR, "factory/pipeline/acceptrecovery.py"),
        about=("_keep_work_pr", "_publish_push", "_recover_accept_leased"),
        # F-55 S2d, slice B: the accept round's push moved with it.
        mutants=("f121-accept-push-without-base-sha",)),
    "tests/test_f122.py::test_ac_2": Reader(  # the one compiled quota regex
        reads=("factory/pipeline/accounting.py",), about=("is_quota",),
        mutants=("f122-quota-fallback-narrowed",)),
    "tests/test_f124.py::test_every_review_site_hands_over_the_files": Reader(
        # F-55 S2c-3: the round's and the final review's sites moved to reviewrun.
        reads=(ORCHESTRATOR, DIFFWINDOW, "factory/pipeline/reviewrun.py",
               "factory/pipeline/acceptrecovery.py"),
        about=("_accept_review_context", "_collect_verdicts", "_missed_the_cut",
               "_recover_accept_leased", "_repair_review_seat", "_review_final",
               "_review_round"),
        mutants=("f124-missed-the-cut-without-files", "f124-review-parse-without-files",
                 "f124-accept-parse-without-files")),
    "tests/test_f126.py::test_every_stored_report_hands_the_records_over": Reader(
        # F-55 S2c-3: the review's six store sites moved — two to reviewrun, the
        # four of the window stops to reviewstops.
        # F-55 S2d-3: the L0 escalation's and the arbiter parks' three stores moved
        # to gaterun — `about` names them, so the pin reads that file.
        reads=(ORCHESTRATOR, "factory/pipeline/reviewrun.py",
               "factory/pipeline/reviewstops.py", "factory/pipeline/acceptrecovery.py"),
        about=("_arbiter_contract_park", "_arbiter_error_park", "_gates_l0_escalation",
               "_park_review_too_large", "_phase_implement", "_phase_round_error",
               "_phase_verdict", "_quota_exhausted", "_recover_accept_leased",
               "_review_final_stops", "_review_round_stops", "_verifier_fanout"),
        # F-55 S2c-3: the park and the stops moved — the property's mutant is recorded at
        # the home they moved to.
        mutants=("f126-park-store-without-the-records",)),
    "tests/test_f126.py::test_the_accept_round_binds_what_its_failure_report_reads": (
        # F-55 S2d, slice B: the accept round moved to acceptrecovery.
        Reader(reads=("factory/pipeline/acceptrecovery.py",), about=("_recover_accept_leased",),
              mutants=("f126-accept-failure-reads-a-late-binding",))),
    "tests/test_f127.py::test_ac_2": Reader(
        # F-55 S2c-3: the round's and the final review's sites moved to reviewrun.
        reads=(ORCHESTRATOR, DIFFWINDOW, "factory/pipeline/reviewrun.py",
               "factory/pipeline/acceptrecovery.py"),
        about=("_accept_review_context", "_collect_verdicts", "_missed_the_cut",
               "_recover_accept_leased", "_repair_review_seat", "_review_final",
               "_review_round"),
        mutants=("f127-missed-the-cut-accepts-a-checklist",
                 "f127-review-parse-without-checklist")),
    "tests/test_f45.py::test_ac_1": Reader(  # every run dir under the run lease
        # F-55 S2d-1: the sweep, the re-validation and the gate pass moved to sweep (its
        # create_run call sites are counted there). F-55 S2d-3: the lint repair's
        # second-pass clone moved to gaterun — it is counted there too.
        reads=(ORCHESTRATOR, "factory/pipeline/acceptrecovery.py",
               "factory/pipeline/sweep.py"),
        about=("_gates_lint_repair", "_recover_accept_leased", "_revalidate_gate_pass",
               "_run_task", "_sweep_stale_prs", "recover_accept_round", "revalidate_stale_pr",
               "run_once"),
        # F-55 S2d, slice B: the accept round moved to acceptrecovery.
        mutants=("f45-accept-round-loses-its-lease", "f45-accept-round-lease-wraps-nothing")),
    "tests/test_l2_review_fanout.py::test_orchestrator_wires_the_retry_into_both_fan_outs":
        Reader(reads=(ORCHESTRATOR, "factory/pipeline/reviewrun.py",
                  "factory/pipeline/acceptrecovery.py"),
               about=("_collect_verdicts", "_recover_accept_leased", "_rerun_review_seat"),
               # F-55 S2c-2: the `reviewer_retry` event moved with `_rerun_review_seat`.
               mutants=("l2-retry-event-renamed",
                        "l2-retry-event-left-in-the-orchestrator")),
    # F-55 S2c-2: F-43's egress tripwire must watch every module holding the orchestrator's
    # code, each allowed name one a flow needs — the property is the whole split's.
    "tests/test_f55.py::test_f43_s_egress_tripwire_watches_the_split":
        Reader(everywhere=True,
               mutants=("f43-egress-glob-narrowed", "f43-egress-flow-unguarded",
                        "f43-egress-name-unneeded",
                        "f43-egress-flow-unguarded-in-the-stops")),
    # F-55, the merge of main: F-133's structural test reads EVERY module of the package,
    # recursively, for the one env-passing call into the sandbox runner. The base orchestrator
    # functions whose code carries that property — the callers of the session runner — stand in
    # the orchestrator and, since the split, in reviewrun and acceptrecovery: the reader names
    # each home, and carries the plant of its property under the pipeline.
    "tests/test_f133.py::test_site_level_the_seam_is_the_one_way_into_a_session_sandbox":
        Reader(reads=(ORCHESTRATOR, "factory/pipeline/reviewrun.py",
                     "factory/pipeline/acceptrecovery.py"),
               about=("_recover_accept_leased", "_rerun_review_seat", "_review_final",
                      "_review_round", "recover_accept_round", "run_once", "run_verifier_fanout"),
               mutants=("f133-an-env-passing-call-under-the-pipeline",)),
    # F-55 S4: the docs guard's own tests name the split's modules as SAMPLES — dotted strings
    # planted into texts the guard judges; they read no module's code (the form of test_ac_4's
    # entry).
    "tests/test_f55.py::test_a_constant_still_bound_at_its_base_home_is_not_moved": Reader(),
    "tests/test_f55.py::test_a_docstring_or_a_comment_naming_a_moved_name_at_its_old_home_"
    "is_a_violation":
        Reader(),
    # F-55 S4: the moved-constants pin names a split module's file as an EXPECTED home, read off
    # the tree by a tool: it reads no module's code (the form of test_ac_4's entry).
    "tests/test_f55.py::test_the_moved_constants_are_read_off_the_base_and_the_tree": Reader(),
}

#: The recorded mutants (``id -> Mutant``): one per reader whose code has
#: moved, RED at the new home (BOOTSTRAP §F-55 lists the runs).
MUTANTS: dict = {
    # S2a, part 1: `is_quota` moved to factory/pipeline/accounting.py, and
    # tests/test_f122.py::test_ac_2 reads it there. Its property: the
    # fallback is today's regex, byte for byte.
    "f122-quota-fallback-narrowed": Mutant(
        file="factory/pipeline/accounting.py",
        old='    r"(?<!\\d)429(?!\\d)|rate[ _-]?limit|quota|throttl", re.IGNORECASE)\n',
        new='    r"(?<!\\d)429(?!\\d)|rate[ _-]?limit|quota", re.IGNORECASE)\n',
        killers=("tests/test_f122.py::test_ac_2",)),
    # S2b, move 2: `_missed_the_cut` moved to factory/pipeline/diffwindow.py with its one
    # parse — F-124's probe of a seat's ``.uncovered``. The two source pins read it there:
    # test_f124 (every parse passes the files) and test_f127 (the probe stays the one parse
    # that accepts nothing: the files, and no checklist).
    "f124-missed-the-cut-without-files": Mutant(
        file="factory/pipeline/diffwindow.py",
        old='                and parse_verdict(session.result, files=files).uncovered)\n',
        new='                and parse_verdict(session.result).uncovered)\n',
        killers=("tests/test_f124.py::test_every_review_site_hands_over_the_files",
               "tests/test_f127.py::test_ac_2")),
    "f127-missed-the-cut-accepts-a-checklist": Mutant(
        file="factory/pipeline/diffwindow.py",
        old='                and parse_verdict(session.result, files=files).uncovered)\n',
        new='                and parse_verdict(session.result, files=files, '
            'checklist=[]).uncovered)\n',
        killers=("tests/test_f127.py::test_ac_2",)),
    # F-55 S2c-3: the reviews' parse, the too-large park's store, the retry event and two
    # unguarded flows are recorded at the homes their code moved to — reviewrun and
    # reviewstops — and the parse's old pattern again in the orchestrator, where a copy
    # could be left. The same strings are rows of the mutation battery.
    "f124-review-parse-without-files": Mutant(
        file='factory/pipeline/reviewrun.py',
        old=('    verdicts, _ = parse_reviews_with_retry(\n'
             '        reviews, rerun, stop=is_quota, files=st.review_files,\n'
             '        checklist=st.review_checklist)\n'),
        new=('    verdicts, _ = parse_reviews_with_retry(\n'
             '        reviews, rerun, stop=is_quota,\n'
             '        checklist=st.review_checklist)\n'),
        killers=('tests/test_f124.py::test_every_review_site_hands_over_the_files',)),
    "f127-review-parse-without-checklist": Mutant(
        file='factory/pipeline/reviewrun.py',
        old=('    verdicts, _ = parse_reviews_with_retry(\n'
             '        reviews, rerun, stop=is_quota, files=st.review_files,\n'
             '        checklist=st.review_checklist)\n'),
        new=('    verdicts, _ = parse_reviews_with_retry(\n'
             '        reviews, rerun, stop=is_quota, files=st.review_files)\n'),
        killers=('tests/test_f127.py::test_ac_2',)),
    # F-55 S2d, slice B: the accept round's parse moved to acceptrecovery — the anchor with it.
    "f124-accept-parse-without-files": Mutant(
        file='factory/pipeline/acceptrecovery.py',
        old=('    verdicts, _ = parse_reviews_with_retry(\n'
             '        reviews, rerun, stop=is_quota, files=files, checklist=matched_cl)\n'),
        new=('    verdicts, _ = parse_reviews_with_retry(\n'
             '        reviews, rerun, stop=is_quota, checklist=matched_cl)\n'),
        killers=('tests/test_f124.py::test_every_review_site_hands_over_the_files',)),
    "f127-review-parse-passes-an-empty-checklist": Mutant(
        file='factory/pipeline/reviewrun.py',
        old=('    verdicts, _ = parse_reviews_with_retry(\n'
             '        reviews, rerun, stop=is_quota, files=st.review_files,\n'
             '        checklist=st.review_checklist)\n'),
        new=('    verdicts, _ = parse_reviews_with_retry(\n'
             '        reviews, rerun, stop=is_quota, files=st.review_files, checklist=[])\n'),
        killers=('tests/test_f127.py::test_ac_2',)),
    "f100-review-seat-call-without-config": Mutant(
        file='factory/pipeline/reviewrun.py',
        old=('            factory_root=ctx.factory_root,\n'
             '            config=ctx.config,\n'
             '            max_turns=REVIEWER_TURN_CAP,\n'
             '            timeout_min=remaining_review,\n'),
        new=('            factory_root=ctx.factory_root,\n'
             '            max_turns=REVIEWER_TURN_CAP,\n'
             '            timeout_min=remaining_review,\n'),
        killers=('tests/test_f100.py::test_every_seat_call_passes_the_registry_config',)),
    "f126-park-store-without-the-records": Mutant(
        file='factory/pipeline/reviewrun.py',
        old=('    st.path = _store(st.reports_dir, st.work.run_id,\n'
             '                     st.attempt_no, st.reports, would_refuse=st.would_refuse,\n'
             '                     judged_tree=_judged_tree(st.work.root,\n'
             '                                              st.head_sha), builtin_runs=builtin_run'
             's)\n'),
        new=('    st.path = _store(st.reports_dir, st.work.run_id,\n'
             '                     st.attempt_no, st.reports,\n'
             '                     judged_tree=_judged_tree(st.work.root,\n'
             '                                              st.head_sha), builtin_runs=builtin_run'
             's)\n'),
        killers=('tests/test_f126.py::test_every_stored_report_hands_the_records_over',)),
    "f43-egress-flow-unguarded-in-the-stops": Mutant(
        file='factory/pipeline/reviewstops.py',
        old=('        return transitions.result(st, "peak_window", st.task_id,\n'
             '                       reports=st.reports)\n'
             '    if remaining_review <= 0:\n'),
        new=('        print(st.records[0].result)\n'
             '        return transitions.result(st, "peak_window", st.task_id,\n'
             '                       reports=st.reports)\n'
             '    if remaining_review <= 0:\n'),
        killers=('tests/test_f43.py::test_ac_6',
                 'tests/test_f55.py::test_f43_s_egress_tripwire_watches_the_split',)),
    "f43-vent-flush-without-secrets": Mutant(
        file='factory/pipeline/reviewrun.py',
        old='                    seat=seat, secrets=secrets)\n',
        new='                    seat=seat)\n',
        killers=('tests/test_f43.py::test_ac_6',)),
    "l2-retry-event-renamed": Mutant(
        file='factory/pipeline/reviewrun.py',
        old='        "type": "reviewer_retry",\n',
        new='        "type": "reviewer_retry_again",\n',
        killers=('tests/test_f85.py::test_ac_1',
                 ('tests/test_l2_retry_budgets.py::test_a_rescued_seat'
                 '_leaves_no_session_ended_note'),
                 ('tests/test_l2_review_fanout.py::test_orchestrator_wires'
                 '_the_retry_into_both_fan_outs'),)),
    # F-55 S2d, slice B: the accept round's parse import moved to acceptrecovery;
    # the id keeps its name.
    "l2-retry-event-left-in-the-orchestrator": Mutant(
        file='factory/pipeline/acceptrecovery.py',
        old='    parse_reviews_with_retry,\n',
        new='    parse_reviews_with_retry,  # "reviewer_retry"\n',
        killers=(('tests/test_l2_review_fanout.py::test_orchestrator_wires'
                 '_the_retry_into_both_fan_outs'),)),
    # F-55 S2d, slice B: the accept round moved to factory/pipeline/acceptrecovery.py. Each
    # source reader that pins it records its property's mutant at the new home (the lanes
    # read each one RED at its killer). F-55 S2d, step 2: the round is split into helpers on
    # one record; the five anchors follow their lines into the helpers (f126's onto the record).
    "f100-r2-accept-repair-role-dropped": Mutant(
        file='factory/pipeline/acceptrecovery.py',
        old=(
            '                role=reviewer_seat_role(seat_no, config.reviewers),\n'
            ''
        ),
        new='',
        killers=(
            'tests/test_f100.py::test_r2_the_fanout_repair_carries_role_and_config',
        ),
    ),
    "f100-r5-accept-sink-loses-the-config": Mutant(
        file='factory/pipeline/acceptrecovery.py',
        old=(
            '        factory_root, project, work.run_id, task_id, profile=profile,\n'
            '        config=config)\n'
            ''
        ),
        new=(
            '        factory_root, project, work.run_id, task_id, profile=profile,\n'
            '        config=None)\n'
            ''
        ),
        killers=(
            'tests/test_f100.py::test_r5_run_secrets_refuses_none_config',
        ),
    ),
    "f121-accept-push-without-base-sha": Mutant(
        file='factory/pipeline/acceptrecovery.py',
        old=(
            '    push_branch(work.root, repo_cfg["remote"], branch, sha=released,\n'
            '                base_sha=parent, created=frozenset({branch}),\n'
            ''
        ),
        new=(
            '    push_branch(work.root, repo_cfg["remote"], branch, sha=released,\n'
            '                created=frozenset({branch}),\n'
            ''
        ),
        killers=(
            'tests/test_f121.py::test_every_push_names_the_range_it_publishes',
        ),
    ),
    "f126-accept-failure-reads-a-late-binding": Mutant(
        file='factory/pipeline/acceptrecovery.py',
        old=(
            '        self.reports, self.observed = _accept_report_state()\n'
            ''
        ),
        new=(
            '        self.reports, _observed = _accept_report_state()\n'
            ''
        ),
        killers=(
            'tests/test_f126.py::test_the_accept_round_binds_what_its_failure_report_reads',
        ),
    ),
    "f45-accept-round-loses-its-lease": Mutant(
        file='factory/pipeline/acceptrecovery.py',
        old=(
            '    with queue.idle_lease():\n'
            '        return _recover_accept_leased(\n'
            ''
        ),
        new=(
            '    if True:  # the lease is gone\n'
            '        return _recover_accept_leased(\n'
            ''
        ),
        killers=(
            'tests/test_f45.py::test_ac_1',
        ),
    ),
    "f45-accept-round-lease-wraps-nothing": Mutant(
        file='factory/pipeline/acceptrecovery.py',
        old=(
            '    with queue.idle_lease():\n'
            '        return _recover_accept_leased(\n'
            ''
        ),
        new=(
            '    with queue.idle_lease():\n'
            '        pass\n'
            '    return _recover_accept_leased(\n'
            ''
        ),
        killers=(
            'tests/test_f45.py::test_ac_1',
        ),
    ),
    "f43-egress-glob-narrowed": Mutant(
        file='tests/test_f43.py',
        old='for _module in sorted((REPO_ROOT / "factory" / "pipeline").glob("*.py")):\n',
        new='for _module in sorted((REPO_ROOT / "factory" / "pipeline").glob("g*.py")):\n',
        killers=('tests/test_f55.py::test_f43_s_egress_tripwire_watches_the_split',)),
    "f43-egress-flow-unguarded": Mutant(
        file='factory/pipeline/reviewrun.py',
        old='        repaired = parse_verifier_vote(record.result, findings)\n',
        new=('        repaired = (parse_verifier_vote(record.result, findings) if id(record.result'
             ')\n'
             '                    else None)\n'),
        killers=('tests/test_f43.py::test_ac_6',
                 'tests/test_f55.py::test_f43_s_egress_tripwire_watches_the_split',)),
    "f43-egress-name-unneeded": Mutant(
        file='tests/test_f43.py',
        old=('        "result", "run_verifier_fanout",\n'
             '    },\n'),
        new=('        "result", "run_verifier_fanout", "id",\n'
             '    },\n'),
        killers=('tests/test_f55.py::test_f43_s_egress_tripwire_watches_the_split',)),
    # F-55 S2d (2026-12-19): the normalisation test built its Stage on a hand-made MonkeyPatch.
    # Never undone: every later test on that xdist worker ran under the golden counters,
    # and the reach recorder logged their calls under their own ids. The patch is a
    # context now; the test after it reads every name back.
    'f55-golden-stage-patch-outlives-its-test': Mutant(
        file='tests/test_f55.py',
        old=('    with pytest.MonkeyPatch.context() as mp:\n'
             '        stage = f55.Stage(tmp_path, mp)  # no prompts, no fixture\n'),
        new='    stage = f55.Stage(tmp_path, pytest.MonkeyPatch())  # no prompts, no fixture\n',
        killers=('tests/test_f55.py::test_the_golden_stage_s_patch_is_undone_with_its_test',)),
    # F-55, the merge of main (the owner's amendment, #245): `run_once` keeps its
    # F-53 ceiling of 331 lines, so AC-5 honours F-53's allowlist as exactly that
    # one entry. The two ways it goes wrong: the ceiling grows, or it is dropped.
    "f53-ceiling-grown": Mutant(
        file="tests/test_f53.py",
        old='    "run_once": 331,\n',
        new='    "run_once": 332,\n',
        killers=("tests/test_f55.py::test_ac_5",)),
    "f53-ceiling-dropped": Mutant(
        file="tests/test_f53.py",
        old='_CEILINGS = {\n    "run_once": 331,\n}\n',
        new='_CEILINGS = {}\n',
        killers=("tests/test_f55.py::test_ac_5",)),
    # F-55, the merge of main: two rows held killers=([…],), a tuple containing a list, and the
    # reader guard's mode with ids raised instead of judging. This plant puts one killer back
    # into a list: mutant_violations names the row, and test_ac_6_test_ids reads that on the
    # tree's own collection.
    "f43-killers-back-in-a-list": Mutant(
        file="tests/_support/f55.py",
        old=(
            '        new=(\'        "result", "run_verifier_fanout", "id",\\n\'\n'
            "             '    },\\n'),\n"
            "        killers=('tests/test_f55.py::test_f43_s_egress_tripwire_watches_the_split'"
            ',)),\n'
        ),
        new=(
            '        new=(\'        "result", "run_verifier_fanout", "id",\\n\'\n'
            "             '    },\\n'),\n"
            "        killers=(['tests/test_f55.py::test_f43_s_egress_tripwire_watches_the_split'"
            '],)),\n'
        ),
        killers=("tests/test_f55.py::test_ac_6_test_ids",)),
    # F-55, the merge of main: F-133's two gateway tests set their seam on an instance of their own
    # (the gateway, the event loop), where the seam guard can resolve nothing, so they set it
    # directly now. Each still kills a defect of its own kind, read before that edit and after
    # it: a policy whose defect is swallowed and the request answered, and a refusal that
    # closes the raw transport under a live TLS session.
    "f133-a-defective-policy-lets-through": Mutant(
        file="factory/gateway.py",
        old='        decision = gateway.policy(line, headers)\n',
        new=(
            '        try:  # a plant: a defective policy lets the request through\n'
            '            decision = gateway.policy(line, headers)\n'
            '        except Exception:\n'
            '            decision = type(gateway).policy(gateway, line, headers)\n'
        ),
        killers=("tests/test_f133.py::test_a_defect_inside_the_relay_fails_closed_and_is_"
                 "recorded",)),
    "f133-a-refusal-closes-the-raw-transport": Mutant(
        file="factory/gateway.py",
        old='                tls_writer.close()\n',
        new='                writer.close()\n',
        killers=("tests/test_f133.py::test_a_refusal_is_followed_by_a_tls_close",)),
    # F-55, the merge of main: the second way into a session sandbox, planted where the split's own
    # code calls the low-level runner — the gate sandbox hands it the host's environment. The
    # structural test's scan had to become recursive to see it (its proof kept the old scan's miss).
    "f133-an-env-passing-call-under-the-pipeline": Mutant(
        file="factory/pipeline/gatesandbox.py",
        old='                timeout=timeout_sec, srt_bin_path=srt_bin_path, venv=venv,\n',
        new=(
            '                timeout=timeout_sec, srt_bin_path=srt_bin_path, venv=venv, '
            'env=dict(sys.environ),\n'
        ),
        killers=("tests/test_f133.py::test_site_level_the_seam_is_the_one_way_into_a_session_"
                 "sandbox",)),
}


def split_dotted() -> list:
    """The split's modules by dotted name: the orchestrator and, once they
    exist, every module under ``factory.pipeline``."""
    return [dotted for dotted in sorted(_shared_world().factory_modules())
            if dotted == "factory.orchestrator" or dotted.startswith("factory.pipeline")]


def split_paths() -> list:
    """The files of the split's modules, in :func:`split_dotted` order. A
    module's path is its FILE's (a package's is its ``__init__.py``): read
    off the tree, never computed from the dotted name."""
    world = _shared_world()
    return [world._path_of(dotted).relative_to(REPO).as_posix()
            for dotted in split_dotted()]


def _source_of(expr: ast.expr, binder: _Binder, at: ast.AST, split: list) -> str | None:
    """The SPLIT module whose source an expression handed to
    ``inspect.getsource`` reads: the module itself — by a name imported
    from it, by ``__import__("factory.…")``, or by a dotted path — or the
    module an attribute of it is reached through.

    A path names the module it LEADS to, not the package it starts from:
    ``factory.prompts`` is that module, and ``factory.orchestrator.run_once``
    reads the orchestrator's. Its last step may be ``getattr(X, "name")``
    with the name written out. Where there is no path, a LITERAL names the
    module: the import machinery, or ``sys.modules`` (:func:`_Binder.literal_module`).
    A name held in a variable names nothing, and so does a module outside
    the split.

    (The census once took the root of every path, so a reader of
    ``factory.prompts`` was reported as naming the package ``factory`` —
    two of F-132's were, once main was merged; and it read no literal but
    ``__import__``.)"""
    parts: list[str] = []
    got = _getattr_literal(expr)
    if got is not None:
        expr, parts = got[0], [got[1]]
    chain = _dotted(expr)
    if chain is None:
        module = binder.literal_module(expr, at)
    else:
        root, _, rest = chain.partition(".")
        ref = binder.chain(ast.Name(id=root, ctx=ast.Load()), at)
        if ref.kind != "module":
            return None
        module, parts = ref.module, [*(rest.split(".") if rest else []), *parts]
    for part in parts:
        deeper = binder.world.walk(module, [part]) if module else None
        if deeper is None:
            break  # the path has left the modules: an attribute of this one
        module = deeper
    return module if module in split else None


def source_mentions(planted_tests: dict | None = None) -> dict:
    """``file::qualname -> the split modules whose SOURCE a function or a
    module-level block under ``tests/`` names``: a path string naming one
    of their files, or ``inspect.getsource`` of one — by a name, by a
    dotted path or by a literal (:func:`_source_of`). ``planted_tests`` (repo-relative
    path -> source) adds files that do not exist, so a test can plant a
    reader."""
    split = split_dotted()
    paths, basenames, packages = _split_names()
    found: dict = {}
    world = _World(planted_tests) if planted_tests else _shared_world()
    for rel in world.test_sources():
        binder = world.binder(rel)
        tree = binder.tree
        scopes: dict = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                for inner in _own_nodes(node):
                    scopes[id(inner)] = node
        for node in ast.walk(tree):
            named: tuple = ()
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                named = _named_by_string(node.value, paths, basenames, packages)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "getsource" and node.args:
                module = _source_of(node.args[0], binder, node, split)
                named = () if module is None else (module,)
            if not named:
                continue
            holder = scopes.get(id(node))
            names = []
            while holder is not None:
                names.append(getattr(holder, "name", "<lambda>"))
                holder = scopes.get(id(holder))
            key = f"{rel}::" + (".".join(reversed(names)) if names else "<module>")
            found.setdefault(key, set()).update(named)
    return {key: tuple(sorted(value)) for key, value in found.items()}


def _split_names() -> tuple:
    """How a string can name a split module, from the split as it stands:
    ``(paths, basenames, packages)`` — each module's file; the basenames
    no other Python file under ``factory/`` shares; and, for a split module
    that is a package, its directory with every module in it."""
    split = split_dotted()
    paths = {path: dotted for dotted, path in zip(split, split_paths())}
    files = [path.relative_to(REPO).as_posix()
             for path in sorted((REPO / "factory").rglob("*.py"))]
    return paths, _unique_basenames(paths, files), _split_packages(split, split_paths())


def _unique_basenames(paths: dict, files: "Iterable[str]") -> dict:
    """``basename -> module`` for the split modules whose file's basename
    no other Python file under ``factory/`` carries. A bare ``__init__.py``
    names nothing (every package has one), and neither does a bare
    ``progress.py`` while ``factory/progress.py`` sits beside
    ``factory/pipeline/progress.py``."""
    seen: dict = {}
    for path in files:
        basename = path.rsplit("/", 1)[1]
        seen[basename] = seen.get(basename, 0) + 1
    return {path.rsplit("/", 1)[1]: paths[path] for path in paths
            if seen.get(path.rsplit("/", 1)[1]) == 1}


def _split_packages(split: "list[str]", paths: "list[str]") -> dict:
    """``directory -> every module of the package in it``, for each split
    module that is a package. A reader that names the directory follows the
    split as it grows, and reads the package's own ``__init__`` too."""
    packages = {}
    for dotted, path in zip(split, paths):
        if path.endswith("/__init__.py"):
            packages[path.rsplit("/", 1)[0]] = tuple(sorted(
                d for d in split if d == dotted or d.startswith(dotted + ".")))
    return packages


def _named_by_string(value: str, paths: dict, basenames: dict, packages: dict) -> tuple:
    """The split modules a string names. A module's file, by its path or by
    a basename no other Python file under ``factory/`` shares (a bare
    ``__init__.py`` or ``progress.py`` names nothing: every package has the
    first, and this one shares the second). Or a split package's directory:
    every module in it, so a reader can follow the split as it grows."""
    plain = value.replace("\\", "/").rstrip("/")
    if plain in paths:
        return (paths[plain],)
    if "/" not in plain:
        return (basenames[plain],) if plain in basenames else ()
    return packages.get(plain, ())


def source_reader_violations(test_ids: "set | None" = None) -> list:
    """Every site under ``tests/`` that names a split module's source is
    registered; each reader NAMES the home of every function its property
    is about (and every module of the split, when the property is about the
    whole split); whatever a reader is registered as reading it still names;
    a reader whose code has moved carries a mutant; and each recorded
    mutant still has its anchor and names tests that exist.

    Judged on what the reader names now (:func:`source_mentions`), not on
    the list it was registered with: a string naming the split package's
    directory is every module in it, so a reader written that way follows
    the split as it grows, and one still naming a moved function's old home
    is caught however its entry reads.
    """
    problems = []
    mentions = source_mentions()
    split = split_dotted()
    dotted_of = {path: dotted for dotted, path in zip(split, split_paths())}
    for key in sorted(set(mentions) - set(SOURCE_READERS)):
        problems.append(f"{key} names the source of {list(mentions[key])} but is not "
                        "registered in SOURCE_READERS")
    for key in sorted(set(SOURCE_READERS) - set(mentions)):
        problems.append(f"{key} is registered as a source reader but names no module "
                        "of the split any more: drop the entry")
    for key, reader in sorted(SOURCE_READERS.items()):
        named = set(mentions.get(key, ()))  # the split modules it names NOW
        for path in reader.reads:
            if path in dotted_of and dotted_of[path] not in named:
                problems.append(f"{key} is registered as reading {path} but no longer "
                                "names it: correct the entry")
        for function in reader.about:
            home = reader_moved().get(function, ORCHESTRATOR)
            if dotted_of.get(home) not in named:
                problems.append(f"{key} pins `{function}` but does not read its home "
                                f"{home}: it is reading a name's old home")
        if reader.everywhere:
            for dotted in split:
                if dotted not in named:
                    problems.append(f"{key} pins a property of the whole split but "
                                    f"does not read {dotted}")
        if named and set(reader.about) & set(reader_moved()) and not reader.mutants:
            problems.append(f"{key} pins code that has moved "
                            f"({sorted(set(reader.about) & set(reader_moved()))}) but records no "
                            "mutant of its property at the new home")
        for mutant_id in reader.mutants:
            if mutant_id not in MUTANTS:
                problems.append(f"{key} names an unrecorded mutant `{mutant_id}`")
    problems += mutant_violations(test_ids)
    # RENAMED_READERS and this registry are read together: an entry the registry
    # does not follow (F-55 S2c-3 — the slice whose rename made the table) is a
    # problem of the registry's own, whether or not a reader happens to show it.
    followed = reader_moved()
    for base, new in sorted(RENAMED_READERS.items()):
        if followed.get(base) in (None, ORCHESTRATOR):
            problems.append(f"RENAMED_READERS names `{base}` (now `{new}`) but the registry "
                            "does not follow it to a home outside the orchestrator")
    return problems


def mutant_violations(test_ids: "set | None" = None) -> list:
    """Every recorded mutant still has its anchor, and names killers that
    are test ids — a tuple of strings — and, given the collected ids, each
    killer is one of them. (F-55, the merge of main: two rows held
    ``([…],)``, a tuple containing a list, and the mode with ids raised
    instead of judging. ``test_ac_6_test_ids`` reads this on the tree's own
    collection, so that mode runs in every suite.)
    """
    problems = []
    for mutant_id, mutant in sorted(MUTANTS.items()):
        try:
            source = (REPO / mutant.file).read_text(encoding="utf-8")
        except OSError as exc:
            problems.append(f"mutant {mutant_id}: {exc}")
            continue
        if source.count(mutant.old) != mutant.count:
            problems.append(f"mutant {mutant_id}: its anchor occurs "
                            f"{source.count(mutant.old)} times in {mutant.file}, "
                            f"not {mutant.count}")
        killers = mutant.killers
        if not (isinstance(killers, tuple)
                and all(isinstance(killer, str) for killer in killers)):
            problems.append(f"mutant {mutant_id}: its killers are not a tuple of "
                            f"test ids: {killers!r}")
        elif not killers:
            problems.append(f"mutant {mutant_id} names no killer")
        elif test_ids is not None:
            for killer in killers:
                if not any(item == killer or item.startswith(killer + "[")
                           for item in test_ids):
                    problems.append(f"mutant {mutant_id}: its killer `{killer}` is "
                                    "not a collected test")
    return problems


# ---- AC-6: the collected test ids ------------------------------------------

#: The test ids collected at the base (``pytest --collect-only -q``), one
#: per line, each bracketed parameter value replaced by a digest of itself
#: (:func:`opaque_id`): the "before" every slice's collection is held
#: against. The outcome check (:func:`outcome_violations`) reads it too: it
#: tells a test the base had from one added since. Its header, lines of
#: comments above the ids, names the commit and the method it was recorded
#: by; the readers take the ids and never the header. Like every recorded
#: baseline it is re-derived whenever a merge of main moves the base.
IDS_BASE = Path(__file__).with_name("f55_ids_base.txt")
#: The ledger whose ``## F-55`` entry lists each renamed test.
BOOTSTRAP = REPO / ".factory" / "BOOTSTRAP.md"

_PARAM_VALUE = re.compile(r"\[([^\]]*)\]")


def opaque_id(nodeid: str) -> str:
    """A node id with every bracketed parameter value replaced by a digest
    of itself.

    pytest writes a parameter's value into the id verbatim, and one test in
    the suite takes a credential-shaped value (built at runtime, so its own
    file is clean). Quoted into a tracked file, that id is the token
    literal the F-58 lint — and GitGuardian — refuse. The ids check needs
    only whether two ids are the same, and a digest keeps exactly that.
    """
    return _PARAM_VALUE.sub(
        lambda m: "[" + hashlib.sha256(m.group(1).encode("utf-8")).hexdigest()[:16] + "]",
        nodeid)


def _recorded_ids(record: Path) -> set:
    """The opaque ids a record holds: one per line, and never its header.
    The ids record names, in comments above its ids, the commit and the
    method it was recorded by."""
    return {line for line in record.read_text(encoding="utf-8").split("\n")
            if line and not line.startswith("#")}


_SKIP_CALLS = {"skip", "xfail", "importorskip"}


def _skip_kinds(node: ast.AST) -> tuple:
    """How a test function can be skipped or xfailed: its marks and the
    ``pytest.skip``/``xfail``/``importorskip`` calls in its own body."""
    kinds = set()
    for decorator in node.decorator_list:
        for name in re.findall(r"\b(skip|skipif|xfail)\b", ast.unparse(decorator)):
            kinds.add(name)
    for inner in _own_nodes(node):
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) \
                and inner.func.attr in _SKIP_CALLS \
                and isinstance(inner.func.value, ast.Name) and inner.func.value.id == "pytest":
            kinds.add(inner.func.attr)
    return tuple(sorted(kinds))


def static_skips(tests_dir: Path) -> dict:
    """``file::test`` -> the skip/xfail kinds a test's SOURCE carries
    (decorators, the module's ``pytestmark`` and direct calls)."""
    out: dict = {}
    for path in sorted(tests_dir.rglob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module_marks: tuple = ()
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
                module_marks = tuple(sorted(set(re.findall(
                    r"\b(skip|skipif|xfail)\b", ast.unparse(node.value)))))
        rel = f"tests/{path.relative_to(tests_dir).as_posix()}"
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for method in node.body:
                    if isinstance(method, ast.FunctionDef) and method.name.startswith("test"):
                        out[f"{rel}::{node.name}::{method.name}"] = tuple(sorted(
                            set(_skip_kinds(method)) | set(module_marks)))
            elif isinstance(node, ast.FunctionDef) and node.name.startswith("test"):
                out[f"{rel}::{node.name}"] = tuple(sorted(
                    set(_skip_kinds(node)) | set(module_marks)))
    return out


def _base_test_tree(tmp: Path) -> Path:
    """The ``tests/`` tree as committed at the base, exported to ``tmp``."""
    _prefetch_base(REPO, BASE_COMMIT)
    archive = subprocess.run(["git", "-C", str(REPO), "archive", BASE_COMMIT, "tests"],
                             check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(tmp)], input=archive, check=True)
    return tmp / "tests"


#: What REAL runs at the base left not run — skipped or marked xfail — as
#: opaque ids under ``[platform]`` sections, under a header that names the
#: commit and the method. The base run on darwin (the untouched tree at
#: 74d94e9: 1854 passed, 2 skipped) skipped exactly the two F-06
#: live halves, which skip unless ``FACTORY_LIVE_TESTS=1`` is set
#: explicitly. Runs differ by platform: a macOS-only seatbelt test and a
#: Flutter test skip on a Linux runner by their own declared conditions, so
#: each platform's run is held against its own section, and a platform with
#: none against every recorded id. Only tests the base collected are held
#: against it: a test added since may skip by its own declared condition.
SKIPS_BASE = Path(__file__).with_name("f55_skips_base.txt")


def base_skips(platform: "str | None" = None) -> frozenset:
    """The base's skipped and xfailed ids for ``platform`` (this platform's
    by default); empty when the record is missing (``outcome_violations``
    names the missing file)."""
    if not SKIPS_BASE.is_file():
        return frozenset()
    sections: dict = {}
    current = None
    for raw in SKIPS_BASE.read_text(encoding="utf-8").split("\n"):
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, [])
        elif line and not line.startswith("#") and current is not None:
            sections[current].append(line)
    platform = sys.platform if platform is None else platform
    if platform in sections:
        return frozenset(sections[platform])
    return frozenset(nodeid for ids in sections.values() for nodeid in ids)


def note_outcome(seen: set, report) -> None:
    """Record what a run did not run: a test — or a module — skipped at
    collection, setup or call, or marked xfail (an xpass included). An
    outcome, not a mark: a skip raised from a helper, a fixture or a hook
    looks exactly like any other here, where the static census cannot see
    it."""
    if getattr(report, "wasxfail", None) is not None or report.outcome == "skipped":
        seen.add(opaque_id(report.nodeid))


def outcome_violations(seen: set, base: "frozenset | None" = None,
                       at_base: "set | None" = None, renames: "dict | None" = None) -> list:
    """Every test skipped or xfailed in this run that a run at the base
    collected and ran.

    Only tests the base had are judged, each under the name it is
    collected by now: a test BOOTSTRAP lists as renamed is followed to its
    new name, so one renamed and then skipped is still caught. A test added
    since is not judged: it may skip by its own declared condition (a
    platform-conditional test of a later work order is its author's to
    write, and its skip loses nothing the base covered). A module skipped at
    collection is judged by the base tests it hides.

    ``seen`` is what :func:`note_outcome` collected. ``base`` (the base's
    skipped ids), ``at_base`` (its collected ids) and ``renames`` let a test
    plant the three records. A missing record is itself a problem: with
    nothing to hold against, a skip would pass unread.
    """
    if base is None:
        if not SKIPS_BASE.is_file():
            return [_missing_record(SKIPS_BASE, "the base's skipped and xfailed ids")]
        if not IDS_BASE.is_file():
            return [_missing_record(IDS_BASE, "the ids collected at the base")]
        at_base = _recorded_ids(IDS_BASE)
        base = base_skips()
    if renames is None:
        renames = recorded_renames()
    else:
        # Planted raw. The three records hold opaque ids, and a second pass
        # over one is not the identity: it digests the digest.
        renames = {opaque_id(old): opaque_id(new) for old, new in renames.items()}
    named_now = {renames.get(old, old): old for old in at_base}
    skipped_then = {renames.get(old, old) for old in base}
    problems = []
    for nodeid in sorted(seen):
        if nodeid in skipped_then:
            continue
        if nodeid.startswith("collect:"):
            module = nodeid[len("collect:"):]
            hidden = [now for now in named_now if now not in skipped_then
                      and (now.startswith(module + "::") or now.startswith(module + "/"))]
            if hidden:
                problems.append(
                    f"`{nodeid}`: the module is skipped at collection now and a run at "
                    f"the base ran {len(hidden)} of its tests")
            continue
        was = named_now.get(nodeid)
        if was is not None:
            as_ = f" as `{was}`" if was != nodeid else ""
            problems.append(f"`{nodeid}` is skipped or xfailed now and a run at the "
                            f"base ran it{as_}")
    return problems


def _missing_record(record: Path, what: str) -> str:
    """Why a missing record ends the run: named by its path, and by what
    it is the record of."""
    shown = Path(os.path.relpath(record, REPO)).as_posix()
    return f"{shown} is missing: {what} are the record every run is held against"


def bootstrap_renames(text: str) -> dict:
    """``old id -> new id`` from the work order's BOOTSTRAP entry, whose
    lines read ``- renamed: ``<old>`` -> ``<new>`` ``."""
    entry = text[text.index("## F-55"):] if "## F-55" in text else ""
    return dict(re.findall(r"^- renamed: `([^`]+)` -> `([^`]+)`", entry, re.M))


def recorded_renames() -> dict:
    """The renames BOOTSTRAP lists for this work order, as opaque ids:
    ``old id -> new id``. No ledger file, or no ``## F-55`` entry in it yet,
    means none: a tree that carries this suite's conftest without the
    ledger (a harness proving one guard on its own) is not mid-rename."""
    if not BOOTSTRAP.is_file():
        return {}
    return {opaque_id(old): opaque_id(new)
            for old, new in bootstrap_renames(BOOTSTRAP.read_text(encoding="utf-8")).items()}


def collected_ids() -> set:
    """The suite's collected node ids, from a collection of its own: what
    one invocation happened to select must not matter to this check."""
    pytest_bin = Path(sys.executable).with_name("pytest")
    command = [str(pytest_bin)] if pytest_bin.is_file() else [sys.executable, "-m", "pytest"]
    out = subprocess.run([*command, "--collect-only", "-q", "-p", "no:cacheprovider",
                          "tests"], cwd=REPO, check=True, capture_output=True,
                         text=True).stdout
    return {opaque_id(line.strip()) for line in out.splitlines() if "::" in line}


#: Test ids collected NOWHERE at the base and standing outside tests/test_f55.py, each
#: allowed BY NAME with the reason it was added (the reviewer, 2026-12-23 09:05). An id is
#: written as pytest prints it — its parameter in text — and read through :func:`opaque_id`,
#: as every collected id is: the member a digest stands for is read here. An allowance is
#: one id, never a file or a prefix: a second new id outside tests/test_f55.py is refused,
#: and an allowed id that is not collected any more is a violation.
ADDED_TEST_IDS = {
    "tests/test_profile_review.py::test_every_judge_module_is_protected[factory/profile.py]":
        "F-55 AC-2: factory/profile.py joins MORE_JUDGE_MODULES — the profile's loader "
        "left factory/contract.py for it",
}


def test_id_violations(tmp_path: Path, live_ids: set | None = None) -> list:
    """AC-6's collection half: the ids collected at the base are all still
    collected (renamed only as BOOTSTRAP lists); nothing new outside this
    work order's own test file, what :data:`ADDED_TEST_IDS` allows by name
    excepted; and no test gained a skip or an xfail. A missing ids record
    is itself a problem."""
    problems = []
    if not IDS_BASE.is_file():
        return [f"{IDS_BASE.relative_to(REPO).as_posix()} is missing: the ids collected "
                "at the base are the record every collection is held against"]
    live_ids = collected_ids() if live_ids is None else live_ids
    base_ids = _recorded_ids(IDS_BASE)
    renames = recorded_renames()
    for old in sorted(base_ids):
        new = renames.get(old, old)
        if new not in live_ids:
            problems.append(f"`{old}` was collected at the base and is not collected "
                            f"any more (expected as `{new}`)")
    for old, new in sorted(renames.items()):
        if old not in base_ids:
            problems.append(f"BOOTSTRAP renames `{old}` -> `{new}` but `{old}` was "
                            "never collected at the base")
        elif new not in live_ids:
            problems.append(f"BOOTSTRAP renames `{old}` -> `{new}` but `{new}` is "
                            "not collected")
    allowed = {opaque_id(name): reason for name, reason in ADDED_TEST_IDS.items()}
    for extra in sorted(live_ids - base_ids - set(renames.values())):
        if not extra.startswith("tests/test_f55.py::") and extra not in allowed:
            problems.append(f"`{extra}` is new and is not a rename: a test was added "
                            "outside tests/test_f55.py")
    for extra, reason in sorted(allowed.items()):
        if extra not in live_ids:
            problems.append(f"`{extra}` is allowed as added ({reason}) but is not "
                            "collected any more")
    if tmp_path is None:
        return problems
    base_skips = static_skips(_base_test_tree(tmp_path))
    live_skips = static_skips(REPO / "tests")
    for test, kinds in sorted(live_skips.items()):
        if test not in base_skips:
            continue
        gained = sorted(set(kinds) - set(base_skips[test]))
        if gained:
            problems.append(f"`{test}` gained {gained}: a test collected at the base "
                            "must not be skipped or marked xfail")
    return problems


# ---- AC-1: the misplaced primitives ---------------------------------------


def hygiene_violations() -> list:
    """AC-1, read off the base: the orchestrator's own venv creation, its
    prompt builders and ``reclaim_runs`` no longer defined in it but under
    ``factory/pipeline/``; ``now_iso`` defined in ``runs.py``; ``importer.py``
    importing no private name from another factory module."""
    problems = []
    pipeline = REPO / "factory" / "pipeline"
    moved_names = set().union(*(
        module_level_defs(path.read_text(encoding="utf-8"))
        for path in pipeline.rglob("*.py"))) if pipeline.is_dir() else set()
    groups = {
        "venv creation": base_orchestrator_functions("*venv*"),
        "the prompt builders": base_orchestrator_functions("*prompt*"),
        "reclaim_runs": base_orchestrator_functions("reclaim_runs"),
    }
    kept = module_level_defs((REPO / ORCHESTRATOR).read_text(encoding="utf-8"))
    for label, names in sorted(groups.items()):
        assert names, f"the base orchestrator defines no {label}: the pattern is stale"
        for name in names:
            if name in kept:
                problems.append(f"`{name}` ({label}) is still defined in {ORCHESTRATOR}")
            elif name not in moved_names:
                problems.append(f"`{name}` ({label}) is defined nowhere under "
                                "factory/pipeline/")
    if "now_iso" not in module_level_defs((REPO / "factory" / "runs.py").read_text(
            encoding="utf-8")):
        problems.append("`now_iso` is not defined in factory/runs.py")
    # The one private import AC-1 names (importer.py reaches four more
    # privates across modules at the base; they are not this AC's).
    for line, bound, origin, imported in _walk_imports(ast.parse(
            (REPO / "factory" / "importer.py").read_text(encoding="utf-8"))):
        if imported == "_atomic_write_json":
            problems.append(f"factory/importer.py:{line}: still imports "
                            "`_atomic_write_json` from factory.state")
    return problems


# ---- AC-3: one git wrapper -------------------------------------------------

#: The ONE module the package starts git from (F-55, AC-3): ``argv``, ``run``,
#: ``run_argv`` and ``popen_argv``, and ``GIT_HARDENING``'s one definition.
GIT_HOME: str = "factory/gitcmd.py"

#: Direct git argv sites that stay, each with its reason. Every other site in
#: ``factory/`` outside :data:`GIT_HOME` must go. The list is EMPTY and stays
#: so: a site that must stay is a ruling, never an entry added quietly.
GIT_DIRECT_ALLOWLIST: dict = {}


def _names_bound_to_git(tree: ast.AST) -> set:
    """The names a module binds to the literal ``"git"`` at its top level."""
    return {target.id for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
            and node.value is not None and isinstance(node.value, ast.Constant)
            and node.value.value == "git"
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
            if isinstance(target, ast.Name)}


def _is_git_first(node: ast.expr, bound: set) -> bool:
    """Whether an argv's FIRST element is git, in the three forms ruled (the
    reviewer, 2026-12-23 07:05, 6.1 (a)): the literal ``"git"``; a name the
    module binds to ``"git"``; ``shutil.which("git")``. A tuple that merely
    CONTAINS the word — a list of tool names — is not a git command."""
    if isinstance(node, ast.Constant):
        return node.value == "git"
    if isinstance(node, ast.Name):
        return node.id in bound
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "shutil"
            and node.func.attr == "which" and bool(node.args)
            and isinstance(node.args[0], ast.Constant) and node.args[0].value == "git")


def _shell_mentions_git(node: ast.Call) -> bool:
    """A call with ``shell=True`` whose command string mentions git (6.1 (b))."""
    if not any(k.arg == "shell" and isinstance(k.value, ast.Constant) and k.value.value is True
               for k in node.keywords):
        return False
    text = node.args[0] if node.args else None
    return isinstance(text, ast.Constant) and isinstance(text.value, str) and "git" in text.value


def git_call_sites(root=None) -> dict:
    """``file:function -> [lines]``: every git command started by hand in the
    package outside :data:`GIT_HOME` — a list or tuple whose FIRST element is
    git in one of the three ruled forms — and every call with ``shell=True``
    whose string mentions git. ``root`` is the package's repository; a test
    hands a planted one."""
    base = REPO if root is None else Path(root)
    sites: dict = {}
    for path in sorted((base / FACTORY).rglob("*.py")):
        rel = path.relative_to(base).as_posix()
        if rel == GIT_HOME:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        holders: dict = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in _own_nodes(node):
                    holders[id(inner)] = node.name
        bound = _names_bound_to_git(tree)
        for node in ast.walk(tree):
            if ((isinstance(node, (ast.List, ast.Tuple)) and node.elts
                 and _is_git_first(node.elts[0], bound))
                    or (isinstance(node, ast.Call) and _shell_mentions_git(node))):
                sites.setdefault(f"{rel}:{holders.get(id(node), '<module>')}", []).append(
                    node.lineno)
    return sites


def git_call_violations(root=None) -> list:
    problems = []
    if not ((REPO if root is None else Path(root)) / GIT_HOME).is_file():
        problems.append(f"{GIT_HOME}: the one home of git is not there")
    sites = git_call_sites(root)
    for site in sorted(sites):
        if site not in GIT_DIRECT_ALLOWLIST:
            problems.append(f"{site}: starts git by hand at line(s) {sites[site]} "
                            "(not in the allowlist)")
    for site in sorted(GIT_DIRECT_ALLOWLIST):
        if site not in sites:
            problems.append(f"{site}: allowlisted but no longer starts git by hand: "
                            "drop the entry")
    return problems


# ---- F-55 S2d-2: every reference follows the code (AC-6) -----------------------------------------
# The seam guard reads seams; the move guards read the names a module defines.
# On 2026-12-21 a gate read five tests red that neither had seen: each read
# the real function BEFORE patching it (``real_push = orch.push_branch``) — a
# plain read of a name that was only imported into the orchestrator, whose
# import the move left unused. A read dies at run time; a ``hasattr``, or a
# ``getattr`` with a default, asking the same question passes in silence.
# This guard reads every form.

#: The references that DELIBERATELY ask a factory module for a name it does
#: not bind — an assertion of absence, as the no-re-export checks make. An
#: entry is ``(path, scope, module, name, reason)``: the test file, the test
#: that asks (the functions enclosing the reference, outermost first, joined
#: with ``.``; ``<module>`` at a file's top level), the factory module asked
#: and the name asked for. Keyed on content, never on a line (F-55 S3-7): a
#: slice that edits a file above the reference moves nothing here. A
#: reference with no entry is a violation; an entry that matches no
#: reference is one too, so the list cannot go stale.
ASSERTED_ABSENT: tuple[tuple[str, str, str, str, str], ...] = (
    ("tests/test_f12.py", "test_read_file_is_public_contract_api", "factory.contract", "_read",
     "F-12: `contract` no longer holds a private `_read`; `read_file` is the one name"),
    ("tests/test_f26.py", "test_review31_run_ids_come_from_the_public_api", "factory.runs",
     "_new_run_id", "F-26: `runs` no longer holds `_new_run_id`; `new_run_id` is the one name"),
    ("tests/test_f55.py",
     "test_a_docstring_or_a_comment_naming_a_moved_name_at_its_old_home_is_a_violation",
     "factory.orchestrator", "run_verifier_fanout",
     "F-55 S4: a sample of a moved name at its old home — the docs guard's own fixture"),
    ("tests/test_f55.py",
     "test_a_docstring_or_a_comment_naming_a_moved_name_at_its_old_home_is_a_violation",
     "factory.orchestrator", "REASON_CAP",
     "F-55 S4: a sample of a moved name at its old home — the docs guard's own fixture"),
)

# `factory.<module>.<name>` at the least: a string of two parts is a module's own path
_DOTTED_FACTORY_NAME = re.compile(r"factory(\.[A-Za-z_][A-Za-z0-9_]*){2,}")


def _module_named(binder: _Binder, expr: ast.expr, at: ast.AST) -> str | None:
    """The factory module ``expr`` names where it stands, in the scope ``at`` is
    resolved in — else None."""
    ref = binder.chain(expr, at)
    return ref.module if ref.kind == "module" else None


def _binds(world: _World, module: str, name: str) -> bool:
    """``module`` binds ``name``: its own source assigns or imports it, or the
    name is a submodule of it."""
    return name in world.surface(module).bound or world.walk(module, [name]) is not None


def _imported_from_module(world: _World, key: str, node: ast.ImportFrom) -> str | None:
    """The factory module a from-import statement imports FROM — absolute, or
    relative to the importing module's own package (``key`` is that module's
    dotted name) — else None."""
    if node.level == 0:
        if not node.module or node.module.split(".")[0] != FACTORY:
            return None
        return world.walk(FACTORY, node.module.split(".")[1:])
    package = key.split(".")
    own = world.factory_modules().get(key)
    if own is not None and own.name != "__init__.py":
        package = package[:-1]
    package = package[:len(package) - (node.level - 1)]
    if not package or package[0] != FACTORY:
        return None
    parts = package[1:] + (node.module.split(".") if node.module else [])
    return world.walk(FACTORY, parts)


def _unbound_in(world: _World, key: str) -> list:
    """Every reference in ONE file — ``key`` is a factory module's dotted name
    or a test file's path — through a factory module to a name that module does
    not bind: ``[(line, scope, how, module, name)]``, a line named once. The
    scope is the functions enclosing the reference, outermost first, joined
    with ``.`` — ``<module>`` at a file's top level; the line is the
    message's, never the key's (F-55 S3-7)."""
    binder = world.binder(key)
    found: dict = {}
    for node in ast.walk(binder.tree):
        module = name = how = None
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) \
                and not node.attr.startswith("__"):
            module = _module_named(binder, node.value, node)
            name, how = node.attr, "a read of"
        elif isinstance(node, ast.Call) and len(node.args) >= 2 \
                and isinstance(node.args[1], ast.Constant) \
                and isinstance(node.args[1].value, str) and (
                    (isinstance(node.func, ast.Name)
                     and node.func.id in ("getattr", "hasattr", "setattr", "delattr"))
                    or _setattr_call(node)):
            module = _module_named(binder, node.args[0], node)
            name, how = node.args[1].value, f"{_dotted(node.func).rsplit('.', 1)[-1]} of"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and _DOTTED_FACTORY_NAME.fullmatch(node.value):
            *parts, last = node.value.split(".")[1:]
            module = world.walk(FACTORY, parts)
            name, how = last, "the dotted string of"
        elif isinstance(node, ast.ImportFrom):
            module = _imported_from_module(world, key, node)
            for alias in node.names:
                if alias.name == "*" or module is None:
                    continue
                if not _binds(world, module, alias.name):
                    found.setdefault(
                        node.lineno, (node.lineno, _scope_of(binder, node),
                                      f"the from-import of `{alias.name}` on `{module}`",
                                      module, alias.name))
            continue
        if module is not None and name is not None and not _binds(world, module, name):
            found.setdefault(node.lineno, (node.lineno, _scope_of(binder, node),
                                           f"{how} `{name}` on `{module}`", module, name))
    return sorted(found.values())


def _scope_of(binder: _Binder, at: ast.AST) -> str:
    """The scope a reference stands in: the names of the functions enclosing
    it, outermost first, joined with ``.``; ``<module>`` at a file's top
    level — what an absence entry names."""
    return ".".join(_enclosing_scope(binder, at)) or "<module>"


def unbound_reference_violations(planted_tests: dict[str, str] | None = None,
                                 planted_modules: dict[str, str] | None = None,
                                 absent: tuple | None = None,
                                 keys: tuple | None = None) -> list:
    """Every reference, in ``tests/`` and in the ``factory`` package, through a
    factory module to a name that module does not bind (AC-6: every reference
    follows the code): an attribute read, a ``getattr``/``hasattr``/``setattr``/
    ``delattr`` with a literal name, a dotted string, a from-import. What a
    module binds is its own source's word (:meth:`_World.surface`); a submodule
    of it counts as bound.

    A reference may ask for an unbound name only through
    :data:`ASSERTED_ABSENT` — an assertion of absence, an entry keyed on
    content: (path, scope, module, name). A reference is its entry's when the
    four are equal, on whatever line it stands; an entry that matches no
    reference is a problem of its own. ``absent`` stands in for that list in a
    proof; ``keys`` names the readers (a factory module's dotted name, a test
    file's path), every file by default — an absence entry is judged only for
    a file that was read. Nothing here is cached: the trees, surfaces and
    binders it reads are, each per file.
    """
    world = _World(planted_tests=planted_tests, planted_modules=planted_modules)
    entries = tuple(ASSERTED_ABSENT if absent is None else absent)
    assert all(len(entry) == 5 for entry in entries), \
        "an absence entry is (path, scope, module, name, reason)"
    assert len({entry[:4] for entry in entries}) == len(entries), \
        "an absence entry twice"
    if keys is not None:
        readers = tuple(keys)
    else:
        readers = tuple(sorted(world.factory_modules()))
        readers += tuple(sorted(world.test_sources()))
    problems: list = []
    matched: set = set()
    read: set = set()
    for key in readers:
        if "/" in key or key in world._planted_modules:
            path = key
        else:
            path = world._path_of(key).relative_to(world._repo).as_posix()
        read.add(path)
        for line, scope, how, module, name in _unbound_in(world, key):
            if any(entry[:4] == (path, scope, module, name) for entry in entries):
                matched.add((path, scope, module, name))
            else:
                problems.append(f"{path}:{line}: {how}: the module binds no such name")
    problems += [f"{path}: {scope}: an absence entry that matches no reference — {reason}"
                 for path, scope, module, name, reason in entries
                 if (path, scope, module, name) not in matched and path in read]
    return problems
