"""The stored report of a round: the tree the gates judged, and the file
that holds the layers' reports beside it.

Moved whole from ``factory/orchestrator.py`` (F-55), except for two things
the move needs. :func:`_store` takes the built-in layers' callables as an
argument and hands them to :func:`gate_layer_names`, where it called that
reader with nothing before; and :func:`_judged_tree` calls
``factory.gates.git`` itself, which is all the orchestrator's ``_git_out``
ever did for it. This module imports only from the modules below it.

The report's numbered finding lines (:func:`_numbered_findings`) moved later
in the same slice: they read every registered layer's report, so they take
the built-in layers' callables as ``builtin_runs`` too.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Sequence

from factory.egress import scrub_session_text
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


def _numbered_findings(reports: dict, extra: list[str],
                       include_dropped: bool = True,
                       secrets: "Sequence[str]" = (), *,
                       builtin_runs: "Sequence[Callable]") -> list[str]:
    """The round's numbered finding lines.

    ``include_dropped=False`` builds the implementer's fix list: dropped
    findings are out of scope by the orchestrator's own ruling — telling
    the implementer to "fix the defect class" of one would pull edits
    into code the round ruled untouchable, and those edits would put the
    file into the next delta. The same goes for the F-38 verifier's drops:
    a voted-out finding is noise by the review's own record, not work.
    The full list (default) is the round's record: log, PR evidence, the
    human's read.

    F-82's hostile pass found the hole this ``secrets`` parameter closes:
    these lines are SESSION-derived text (finding texts, verifier and
    arbiter reasons) landing in the progress log — a durable, owner-read
    record — so every line passes the egress seam as it is built. The
    scrub is idempotent, so the fix lists that ride prompts (where the
    same lines travel again) scrub harmlessly.

    Args:
        builtin_runs: the built-in layers' callables, handed by the
            caller that owns them (the orchestrator) to the registry's
            validation (:func:`gate_layer_names`).
    """
    def _line(text: str) -> str:
        return scrub_session_text(text, secrets)

    lines: list[str] = [_line(text) for text in extra]
    # F-41: a round that ran the final review stores its delta review as
    # "L2-delta" (empty findings by then — it passed — but its drops are
    # the record's to keep, exactly like the L2 list). F-54: the layers
    # come from the registered sequence, in run order — a registered
    # layer's findings reach the record and the fix prompt through this
    # same loop — with "L2-delta" last as today.
    for layer in (*gate_layer_names(builtin_runs), "verify", "L2-delta"):
        report = reports.get(layer) or {}
        for finding in report.get("findings") or []:
            where = ""
            if finding.get("file"):
                where = f" ({finding['file']}:{finding.get('line') or ''})"
            if finding.get("sibling") is True:
                # F-94 AC-3: a sibling site (reviewer-flagged, its file
                # proven outside the diff) is never the implementer's work — fixing it would
                # edit beyond the contract. The record keeps it, marked;
                # the publish's follow-up draft carries it.
                if include_dropped:
                    lines.append(_line(
                        f"[{layer} sibling {finding.get('id')}] "
                        f"{finding.get('text')}{where} — outside the "
                        "diff, for the follow-up, not to fix"))
                continue
            lines.append(_line(
                f"[{layer} {finding.get('id')}] {finding.get('text')}{where}"))
        if not include_dropped:
            continue
        # Dropped L2 findings ride the record marked, not actionable: the
        # log (and the human reading it) sees what the reviewer flagged
        # even though the orchestrator ruled it out of scope.
        for entry in report.get("dropped") or []:
            finding = entry.get("finding") or {}
            lines.append(_line(
                f"[{layer} dropped {finding.get('id')}] {finding.get('text')} "
                f"({finding.get('file') or 'no file'}; out of scope, no "
                "missed_earlier — for the record, not to fix)"
            ))
        # F-38: the verifier's drops ride the record the same way — the
        # reviewer noise the vote removed, with the reason, never as work.
        for entry in report.get("verifier_dropped") or []:
            finding = entry.get("finding") or {}
            lines.append(_line(
                f"[{layer} voted out {finding.get('id')}] {finding.get('text')} "
                f"({entry.get('reason')}) — for the record, not to fix)"
            ))
    return [f"{i}. {text}" for i, text in enumerate(lines, start=1)]
