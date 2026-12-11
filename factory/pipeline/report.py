"""The stored report of a round: the tree the gates judged, and the file
that holds the layers' reports beside it.

Moved whole from ``factory/orchestrator.py`` (F-55), except for two things
the move needs. :func:`_store` takes the built-in layers' callables as an
argument and hands them to :func:`gate_layer_names`, where it called that
reader with nothing before; and :func:`_judged_tree` calls
``factory.gates.git`` itself, which is all the orchestrator's ``_git_out``
ever did for it. This module imports only from the modules below it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Sequence

from factory.gates import git as hardened_git
from factory.pipeline.gatelayers import gate_layer_names


def _judged_tree(repo: Path, head_sha: "str | None") -> "str | None":
    """The tree the gates judged (F-117 AC-3): ``head_sha``'s tree, the
    object L0/L1 checked out and the review diffed — None when no head
    was committed (the round never reached the gates) or git cannot
    answer (the label then says it cannot be known)."""
    if not head_sha:
        return None
    try:
        return hardened_git(repo, "rev-parse", "--verify",
                           f"{head_sha}^{{tree}}").strip()
    except Exception:  # noqa: BLE001 — a missing object is "unknown", never a crash
        return None


def _store(reports_dir: Path, run_id: str, attempt_no: int, reports: dict,
           *, builtin_runs: "Sequence[Callable]",
           judged_tree: "str | None" = None,
           stopped: "dict | None" = None,
           would_refuse: "Sequence[dict] | None" = None) -> Path:
    """Store a round's gate reports, with the tree they judged.

    F-117 AC-3: ``judged_tree`` records which tree the report speaks
    for, so the escalation PR body can say whether a report judged the
    tree being pushed (the push squashes — commits differ, trees are
    the comparison). A sibling key beside L0/L1/L2; readers of the
    layers are unaffected.

    F-118 AC-3: a report whose layers are ALL null is refused unless it
    carries a ``stopped`` entry (:func:`_stopped_entry`) — which seat or
    step ended the round, its status and reason, and that no gate ran.
    The audit's five ``{"L0": null, "L1": null, "L2": null}`` files
    said nothing and were linked as if they did; an empty report now
    either explains itself or does not exist. A report with gate
    content needs no ``stopped`` and drops the key (a gateless claim
    beside gate results would be a lie).

    F-126: ``would_refuse`` — what the registry's OBSERVING rules would
    have refused — is stored under its own key beside the layers, and
    only when there is anything to store. It is never among ``reports``:
    a sibling like ``judged_tree``, so every reader of the layers (the
    PR body's JSON, the numbered findings, the fix list, the lifecycle)
    is untouched by it.

    Args:
        builtin_runs: the built-in layers' callables, handed to
            :func:`gate_layer_names` for the validation behind the all-empty
            check.

    Raises:
        ValueError: Every layer is null and no ``stopped`` entry was
            given.
    """
    if all(reports.get(layer) is None
           for layer in gate_layer_names(builtin_runs)):
        if not isinstance(stopped, dict):
            raise ValueError(
                "_store refuses an all-empty report (L0, L1 and L2 all "
                "null) without a `stopped` entry saying which seat or "
                "step ended the round — store `_stopped_entry(...)` or "
                "nothing")
    elif stopped is not None:
        stopped = None
    path = reports_dir / f"{run_id}-a{attempt_no}.json"
    payload = {**reports, "judged_tree": judged_tree}
    if stopped is not None:
        payload["stopped"] = stopped
    if would_refuse:
        payload["would_refuse"] = list(would_refuse)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return path
