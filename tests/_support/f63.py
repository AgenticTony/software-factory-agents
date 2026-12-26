"""F-63 test support: record a fixture's owner approvals (one call).

The ledger is the source of approval truth from F-63 on, so every test
fixture that drives ``run_once``/``run_loop`` (or the importer session)
must first record what the owner would have approved: the profile and
every task in a frozen-contract status. This is the ONE helper for that
(F-63 AC-1's fixture rule) — no test builds ledger files by hand.
"""

from __future__ import annotations

import sys
from pathlib import Path

from factory.approvals import (
    ApprovalLedger,
    changed_groups,
)
from factory.contract import load_tasks
from factory.profile import load_profile
from factory.state import CONTRACT_FROZEN_STATUSES

# Statuses whose tasks need a ledger entry: everything that implies a
# frozen contract except done (merged work needs no approval to rest).
ENTRY_STATUSES = CONTRACT_FROZEN_STATUSES - {"done"}


def _approve_profile_as_owner(root: Path | str, profile: dict) -> None:
    """Record the profile approval the way ``factory approve --profile``
    does — approved_by an OWNER, never the fixture approver: the fixture
    path (R2-3) is eval/rehearsal production code, and its mixing guard
    refuses to touch a ledger holding owner entries like these."""
    ledger = ApprovalLedger.for_project(root, profile["name"])
    approval = ledger.latest_profile_approval()
    if approval is None or changed_groups(profile, approval):
        ledger.record_profile_for(profile, approved_by="owner")


def importer_fixture_approve(root: Path | str, repo: Path | str) -> None:
    """Record the profile approval for a repo whose REAL import session
    a test drives (``run_import``'s session path checks the profile
    against the ledger before the session starts)."""
    _approve_profile_as_owner(
        root, load_profile(Path(repo) / ".factory" / "project.yaml")
    )


def ledger_approve(
    root: Path | str,
    queue_path: Path | str,
    *,
    tasks: bool = True,
    profile: bool = True,
) -> None:
    """Record the fixture's owner approvals into ``<root>/approvals/``.

    Mirrors what ``factory approve`` records, for a fixture queue built
    the way tests build them (hand-minted frozen statuses with correct
    hashes): one ``task`` entry per task whose status implies a frozen
    contract, hashed over the task's CURRENT content, plus the profile
    next to the queue (loaded the way ``run_once`` loads it, so the AC-2
    group hashes match exactly).

    ``tasks=False`` records only the profile — the shape AC-1's
    hand-minted-ready test needs (the profile is approved, the task is
    not). A queue whose ``project`` disagrees with the profile's name
    (the F-62 pair-mismatch fixtures) gets the profile approval only:
    its point is the pair refusal, and its task entries would live in
    the wrong project's ledger anyway.

    Idempotent per (task, contract_hash): re-recording an unchanged task
    appends a duplicate entry, which the any-match rule treats
    identically.
    """
    queue_path = Path(queue_path)
    doc = load_tasks(queue_path)
    loaded = load_profile(queue_path.parent / "project.yaml")
    if profile:
        _approve_profile_as_owner(root, loaded)
    if tasks and loaded["name"] == doc["project"]:
        ledger = ApprovalLedger.for_project(root, doc["project"])
        for task in doc.get("tasks", []):
            if task.get("status") in ENTRY_STATUSES:
                ledger.record_task_for(task)


# R1 fix 2: EVERY factory module that binds FACTORY_ROOT_DEFAULT (its own
# `from factory.runs import …` copy — each is an independent name) must be
# listed here. The suite's autouse pin (tests/conftest.py) redirects them
# all to a per-test tmp dir so no test can write the owner's real
# ~/factory; test_factory_root_default_pin_is_complete fails when a new
# module binds the default without joining this list. runs.py defines it
# (patched too — function-local imports in eval.py bind from it at call
# time); dashboard.py resolved its default-arg at import, so
# make_server now takes None and resolves at call time to make the pin
# effective there as well.
FACTORY_ROOT_PINNED_MODULES = (
    "factory.runs",
    "factory.approvals",
    "factory.approve",
    "factory.bench",
    "factory.cli",
    "factory.dashboard",
    "factory.doctor",
    "factory.eval",
    "factory.importer",
    "factory.orchestrator",
    "factory.pipeline.acceptrecovery",
    "factory.session",
)


def modules_binding_factory_root_default() -> list[str]:
    """Every factory submodule holding a ``FACTORY_ROOT_DEFAULT`` name.

    F-55: ``walk_packages``, into subpackages. The split moves orchestrator
    code that reads the default into ``factory.pipeline``; a module there
    that binds it must be seen here, or it stays unpinned and a test can
    write the owner's real ``~/factory``.
    """
    import importlib
    import pkgutil

    import factory

    names = []
    for info in pkgutil.walk_packages(factory.__path__, prefix="factory."):
        module = importlib.import_module(info.name)
        if hasattr(module, "FACTORY_ROOT_DEFAULT"):
            names.append(module.__name__)
    return sorted(names)


def pin_factory_root_default(monkeypatch, target) -> None:
    """Redirect every pinned module's ``FACTORY_ROOT_DEFAULT`` to
    ``target`` (the conftest autouse fixture's one call).

    One literal seam per module, in the tuple's order. F-55's seam guard
    resolves each target statically — a loop variable is a name held in a
    variable, which it fails closed on — and each line names a module
    whose own code reads the name. ``raising=False`` as before: a module
    that binds the name only inside functions (eval has such imports;
    they read ``factory.runs`` at call time, which IS pinned) is set
    harmlessly. The closing check holds the lines and the tuple together:
    a module added to the tuple without its line fails every test.
    """
    import factory.approvals
    import factory.approve
    import factory.bench
    import factory.cli
    import factory.dashboard
    import factory.doctor
    import factory.eval
    import factory.importer
    import factory.orchestrator
    import factory.pipeline.acceptrecovery
    import factory.runs
    import factory.session

    monkeypatch.setattr(factory.runs, "FACTORY_ROOT_DEFAULT", target, raising=False)
    monkeypatch.setattr(factory.approvals, "FACTORY_ROOT_DEFAULT", target, raising=False)
    monkeypatch.setattr(factory.approve, "FACTORY_ROOT_DEFAULT", target, raising=False)
    monkeypatch.setattr(factory.bench, "FACTORY_ROOT_DEFAULT", target, raising=False)
    monkeypatch.setattr(factory.cli, "FACTORY_ROOT_DEFAULT", target, raising=False)
    monkeypatch.setattr(factory.dashboard, "FACTORY_ROOT_DEFAULT", target, raising=False)
    monkeypatch.setattr(factory.doctor, "FACTORY_ROOT_DEFAULT", target, raising=False)
    monkeypatch.setattr(factory.eval, "FACTORY_ROOT_DEFAULT", target, raising=False)
    monkeypatch.setattr(factory.importer, "FACTORY_ROOT_DEFAULT", target, raising=False)
    # F-55 S2d, slice B: the accept round binds the default now — an unpinned one would write to
    # the owner's real factory root.
    monkeypatch.setattr(factory.pipeline.acceptrecovery, "FACTORY_ROOT_DEFAULT", target,
                        raising=False)
    monkeypatch.setattr(factory.orchestrator, "FACTORY_ROOT_DEFAULT", target, raising=False)
    monkeypatch.setattr(factory.session, "FACTORY_ROOT_DEFAULT", target, raising=False)
    for name in FACTORY_ROOT_PINNED_MODULES:
        assert vars(sys.modules[name])["FACTORY_ROOT_DEFAULT"] is target, (
            f"{name} is in FACTORY_ROOT_PINNED_MODULES but was not pinned: "
            "add its line above")
