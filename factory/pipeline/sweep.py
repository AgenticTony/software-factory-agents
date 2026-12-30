"""The stale-PR sweep and the base re-validation (F-26, F-76, F-79, F-106).

Moved out of :mod:`factory.orchestrator` by F-55 S2d-1, textually: :func:`_sweep_stale_prs`
and what it reads — the recovery edges, the close pass, the ready-or-fix-round decision and
the fix round, the re-validation of a PR merged onto a new default head
(:func:`revalidate_pr_base`, :func:`revalidate_stale_pr`) and the sweep's one escalation —
with the records :class:`Revalidation` and :class:`CIFixSeed` and two constants. The
orchestrator keeps the entry that calls the sweep under the queue's idle lease.

Handed in, never imported from the orchestrator (F-55 R3a): the registry of built-in gate
layers arrives as the required keyword-only ``builtin_runs`` on :func:`_sweep_stale_prs`, the
result class as ``result_class``; both travel the one chain to :func:`_sweep_escalation`,
which builds the result and numbers the findings. Nothing here names the orchestrator.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence, cast

from factory import gitcmd
from factory import wip as wipstore
from factory.approvals import ApprovalLedger
from factory.ci import CIActions
from factory.ci import settle as ci_settle
from factory.config import FactoryConfig, in_peak_window
from factory.contract import contract_hash
from factory.egress import escape_approval_text, scrub_session_text, scrub_session_value
from factory.gates import git as hardened_git
from factory.gates import git_rc
from factory.l0 import run_l0
from factory.l1 import run_l1
from factory.mergeorder import CIState
from factory.pipeline.accounting import _attempt_reason
from factory.pipeline.gatelayers import _unrun_layer_refusal
from factory.pipeline.gatesandbox import gate_settings, sandboxed_runner
from factory.pipeline.gitio import _IDENTITY, _fetch_sha, _git_out, _ls_remote_heads
from factory.pipeline.progress import _progress_best_effort
from factory.pipeline.report import _numbered_findings
from factory.pipeline.runsupport import (
    _ci_bad_names,
    _ci_finding_lines,
    _forget_wip,
    _slice_id_of,
    _sweep_trace_sink,
    ci_clock,
    ci_sleep,
)
from factory.progress import ProgressLog
from factory.prompts import prompt_versions
from factory.provider import ProviderError, run_secrets
from factory.publish import GIT_NET_ENV, PublishError, RemoteCallTimeout, gh_pr_draft, remote_call
from factory.runs import (
    RunDir,
    RunError,
    cleanup_run,
    create_run,
    new_run_id,
    now_iso,
    project_component,
)
from factory.state import (
    TaskQueue,
    _is_merged,
    attempt_budget_used,
    mark_merged_slice,
    open_owner_steps,
    park_class,
    recovery_task_eligible,
    unmet_dependencies,
)


def _conflict_paths(repo: Path) -> list[str]:
    """Unmerged paths after a failed merge — the locale-independent truth.

    ``git diff --name-only --diff-filter=U`` reads the index, not git's
    translated messages: a real conflict lists its files under any
    ``LANG`` (round-2 finding 2), and an infrastructure failure (missing
    objects, unrelated histories) lists none.
    """
    return [p for p in _git_out(repo, "diff", "--name-only",
                                "--diff-filter=U").splitlines() if p.strip()]


# Remote git (ls-remote, fetches) must never sit on a credential prompt:
# a private HTTPS remote with an expired helper would hold the run lease
# forever on a username prompt (round-3 finding 3). Since F-45 every
# remote call — these and the publish-side push/ls-remote/gh — goes
# through factory.publish.remote_call (ONE prompt-disabled, timed
# wrapper); the env and timeout constants live there.
# Round-5 finding 5: the sweep's merge is LOCAL — both commits were
# already fetched — so its timeout is its own constant and its failure
# wording names the local pathology, never the network.
_MERGE_TIMEOUT_SEC = 300


def _pr_ready_or_not(ci_state: Callable | None, remote: str, pr_url: str,
                     sha: str, ready: list, not_ready: list,
                     line: str) -> "CIState | None":
    """F-58 AC-5 / F-75 AC-3: report one open PR ready ONLY on green CI.

    The sweep's last word on every PR it proved up to date or
    re-validated: the PR's checks for exactly its head SHA must be green
    before ``ready`` carries it — every repo (F-75; ``ci_state`` is
    never None from run_once any more, the seam kept for direct
    callers). A red answer lands on ``not_ready`` as
    ``not ready: CI red (<check names>)``, a pending or unresolvable
    one as ``not ready: CI pending`` (unresolvable is never guessed
    green), a checkless one with its own line — visible, never silent,
    and never "ready".

    Returns the CIState the line was built from (None when ``ci_state``
    is None) — F-76: the sweep reads it to decide whether the PR's CI
    has settled red and a fix round should start.
    """
    if ci_state is None:
        ready.append(line)
        return None
    try:
        state = ci_state(remote, sha)
    except PublishError as exc:
        not_ready.append(f"{pr_url}: not ready: CI pending "
                         f"(state unresolvable: {exc})"[:300])
        return None
    if state.state == "success":
        ready.append(line)
    elif state.state == "failed":
        not_ready.append(f"{pr_url}: not ready: CI red "
                         f"({_ci_bad_names(state)})")
    elif state.state == "pending":
        not_ready.append(f"{pr_url}: not ready: CI pending "
                         f"({_ci_bad_names(state)})")
    elif state.state == "none":
        not_ready.append(f"{pr_url}: not ready: no CI checks reported "
                         "for its head yet")
    else:
        not_ready.append(
            f"{pr_url}: not ready: CI pending (state unresolvable: "
            f"{state.detail[:200]})")
    return state


def _sweep_escalation(
    queue: TaskQueue, factory_root: Path, profile: dict, task_id: str, *,
    escalation: str, note: str, run_id: str,
    report_path: Path | None = None, reports: dict | None = None,
    config: FactoryConfig | None = None,
    builtin_runs: "Sequence[Callable]",
    result_class,
):
    """Record one sweep escalation and move the task to needs_human.

    The one builder for every sweep path (round-3 finding 5): the
    escalated attempt, its progress-log entry and the transition are one
    shape, so a future required attempt field lands in one place, not
    three — a schema refusal inside the escalation path is the failure
    this hoists out.
    """
    attempt = {
        "run_id": run_id,
        "slice_id": _slice_id_of(queue.get(task_id)),
        "started": now_iso(),
        "ended": now_iso(),
        "outcome": "escalated",
        "rounds": 0,
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        # The prompt versions in force (no session ran): the fan-out shape
        # matches what a session-bearing attempt of the same run records,
        # so F-19's credit assignment reads one consistent ledger.
        "prompt_versions": dict(prompt_versions(
            profile,
            reviewers=(config or FactoryConfig()).reviewers,
        )),
        "skills": [],  # no session ran: nothing was loaded
        "escalation": escalation,
        "note": note,
        # F-118 AC-1: the sweep's hand-built escalation carries its
        # reason like every attempt_record site (parent-written note,
        # the class beside it — never rendered as the pre-F-118 gap).
        "reason": _attempt_reason("escalated", escalation, note, [],
                                  reports or {"L0": None, "L1": None, "L2": None},
                                  [], (), builtin_runs=builtin_runs),
    }
    if report_path is not None:
        attempt["validator_report"] = str(report_path)
    findings = _numbered_findings(
        reports if reports is not None else {"L0": None, "L1": None, "L2": None},
        [f"[{escalation}] {note}"], builtin_runs=builtin_runs,
    )
    queue.append_attempt(task_id, attempt)
    _progress_best_effort(
        ProgressLog.for_task(factory_root, profile["name"], task_id),
        {"run_id": run_id, "outcome": "escalated",
         "escalation": escalation, "findings": findings},
        task_id,
    )
    queue.transition(task_id, "needs_human")
    # F-77 AC-3: a sweep park names the task's PR — every sweep
    # escalation (stale_base, pr_closed, ci_failed) is ABOUT a PR the
    # task holds, and `factory loop` printed "no PR" beside one that
    # exists. Read from the queue's own link, never from GitHub; None
    # only when the task holds no PR link.
    pr_url = (queue.get(task_id).get("links") or {}).get("pr") or None
    # reports may be None on this escalation path (pre-existing shape;
    # consumers on escalated results treat it as falsy) — the cast
    # preserves today's exact value (F-51/A-7). F-118 R2-A2: the sweep
    # park's own attempt — stamped here, never read back off the queue.
    return result_class(
        "needs_human", task_id, escalation=escalation, pr=pr_url,
        reports=cast("dict", reports), reason=attempt.get("reason"),
    )


def _no_deploy_target(profile: dict) -> bool:
    """Whether the profile declares nothing to deploy or verify live.

    ``deploy.mechanism`` is free text in the schema (project.schema.json),
    so the none-form is matched exactly: ``none``, or ``none`` followed
    by optional whitespace and an opening parenthesis (``none (…)``).
    Anything else — ``nonexistent-host``, ``nonetheless (vercel)`` — is
    a deploy target, so a merged task there keeps waiting for F-14: the
    close fails closed, never open on prose that merely starts with
    "none". An empty ``live_checks`` means no L4 exists to wait for.
    Both must hold — either one alone leaves post-merge work for F-14
    (``verify-live``), and until F-14 exists a merged task on such a
    profile stays ``in_review``.
    """
    deploy = profile.get("deploy") or {}
    mechanism = str(deploy.get("mechanism") or "").strip().lower()
    return (
        mechanism == "none" or re.match(r"none\s*\(", mechanism) is not None
    ) and not (profile.get("live_checks") or {})


def _close_merged_tasks(
    queue: TaskQueue, profile: dict, factory_root: Path,
    ledger: "ApprovalLedger | None" = None,
) -> list[tuple[str, str]]:
    """Close merged ``in_review`` tasks on a no-deploy profile (the fix);
    on every profile, mark the slice of a merge stamped before F-136.

    A merged PR on a profile with no deploy target has nothing left to
    wait for: nothing will ever deploy, and no L4 live check exists to
    pass — so the task advances through the F-03 state machine
    (``in_review -> deploying -> done``, or ``awaiting_owner`` while
    owner steps are open, exactly as F-03 requires) via
    :meth:`TaskQueue.transition_path`, never a hand edit, and the
    progress log records the merged PR as the evidence. Session-less,
    like every sweep transition: no attempt is spent.

    Called before the pick in :func:`run_once` — where it needs no gh
    round-trip at all, because ``links.merged`` is stamped terminal and
    never re-polled, which is how tasks merged before this fix
    (F-11/#58, F-12/#61) unstuck — and again from the sweep after a
    fresh merge stamp (recovery loop or open-PR loop), so the run that
    observes the merge also closes it. Every call is the same
    idempotent scan.

    F-136: a sliced task's merged PR marks its slice merged
    (:func:`mark_merged_slice`, idempotent — it also marks a stamp
    written before F-136). With slices left, the task goes back to
    ``ready`` for the next one through the ``deploying -> ready`` edge
    (:func:`_continue_to_next_slice`); with an unmatched slice it stays
    ``in_review``, the stamp's progress entry saying why. After any move
    the readiness sync runs.

    F-137: the mark is not behind the deploy check. On a profile with a
    deploy target this pass used to return before marking anything, so a
    merge stamped before F-136 kept its slice ``todo`` and its dependents
    stayed blocked (JobFinderOS). It now marks that slice, saves the
    queue — a mark moves no status, so nothing else would write it — and
    writes one progress entry. The task stays ``in_review``: closing it
    and moving it on to its next slice wait for F-14. A slice already
    merged, an unmatched slice and an unsliced task are neither written
    nor logged again. A mark runs the readiness sync like a move does,
    because every slice merged is what meets a dependency (F-93). Each
    task is read as its turn comes: a save replaces the queue's document,
    and with two pre-F-136 stamps in one queue a no-deploy pass used to
    end in a TransitionError on the second, whose mark had landed on the
    stale copy.

    Args:
        queue: The loaded queue (its only writer).
        profile: The loaded ``project.yaml`` mapping.
        factory_root: Progress logs live under it.

    Returns:
        ``[(task_id, final_status)]`` for every task closed or continued
        (``ready``), in queue order; empty when nothing was stuck. On a
        profile with a deploy target nothing is closed or continued, so a
        pass that only marked slices returns an empty list.
    """
    no_deploy = _no_deploy_target(profile)
    closed: list = []
    marked = False
    for task_id in [t["id"] for t in queue.doc.get("tasks", [])]:
        # A save replaces the queue's document with a fresh copy, so a task
        # read before one is stale: read each as its turn comes (F-137).
        task = queue.get(task_id)
        links = task.get("links") or {}
        if task.get("status") != "in_review" or not _is_merged(links):
            continue
        if ledger is not None and not ledger.has_contract(
            task.get("id", ""), contract_hash(task)
        ):
            continue  # F-63: acting on a task needs approval: no close, no mark
        # F-136: marks a stamp written before F-136 too (idempotent).
        mark = mark_merged_slice(task)
        if not no_deploy:
            # F-137: a deploy target. Only a slice marked NOW is written:
            # already merged, unmatched and unsliced change nothing here.
            if mark.outcome != "marked":
                continue
            queue.save()
            marked = True
            _progress_best_effort(
                ProgressLog.for_task(factory_root, profile["name"], task["id"]),
                {"run_id": new_run_id(),
                 "outcome": "slice_merged",
                 "note": (
                     f"{links['merged']} is merged: slice {mark.slice_id} is "
                     f"marked merged; the profile has a deploy target, so "
                     f"{task['id']} stays in_review for the F-14 deploy gate"
                 )},
                task["id"],
            )
            continue
        left = [s for s in (task.get("slices") or []) if s.get("status") != "merged"]
        if left:
            if mark.outcome in ("marked", "already_merged"):
                _continue_to_next_slice(queue, profile, factory_root, task,
                                        mark.slice_id, left[0].get("id"))
                closed.append((task["id"], "ready"))
            continue  # unmatched: the stamp's own entry says why
        target = "awaiting_owner" if open_owner_steps(task) else "done"
        queue.transition_path(task["id"], ["deploying", target])
        _progress_best_effort(
            ProgressLog.for_task(factory_root, profile["name"], task["id"]),
            {"run_id": new_run_id(),
             "outcome": "closed",
             "note": (
                 f"{links['merged']} is merged and the profile has no deploy "
                 f"target (deploy.mechanism none, live_checks empty): nothing "
                 f"to deploy or verify live — {task['id']} in_review → "
                 f"deploying → {target}, the merge itself the evidence"
             )},
            task["id"],
        )
        closed.append((task["id"], target))
    if closed or marked:
        # F-136: re-route ready/blocked against what these moves changed —
        # a continued task lands blocked when a dependency is open, and a
        # closed task's dependents become ready. From the sweep this
        # run's own pre-pick sync has already run, so it is done here.
        # F-137: a marked slice meets a dependency the same way, though
        # its own task moved no status.
        queue.sync_readiness()
    return closed


def _slice_note(mark) -> str:
    """The recovery note's slice clause (F-136): empty for an unsliced
    task, else what :func:`mark_merged_slice` did."""
    if mark.outcome in ("marked", "already_merged"):
        return f"; slice {mark.slice_id} is merged"
    if mark.outcome == "unmatched":
        return f"; {mark.detail}"
    return ""


def _continue_to_next_slice(queue: TaskQueue, profile: dict, factory_root: Path,
                            task: dict, merged: str | None, nxt: str | None) -> None:
    """F-136 AC-2: a merged slice with slices left takes the task
    ``in_review -> deploying -> ready`` (the existing slice-continuation
    edge) and the progress log names the merged slice and the next one."""
    queue.transition_path(task["id"], ["deploying", "ready"])
    _progress_best_effort(
        ProgressLog.for_task(factory_root, profile["name"], task["id"]),
        {"run_id": new_run_id(),
         "outcome": "continued",
         "note": (
             f"{task['links']['merged']} is merged: slice {merged} is merged "
             f"and the profile has no deploy target — {task['id']} in_review "
             f"→ deploying → ready for slice {nxt}"
         )},
        task["id"],
    )


@dataclass(frozen=True)
class Revalidation:
    """One stale-base re-validation's outcome (F-76).

    The ONE code path both writers share — the sweep (F-26) and
    ``factory recover --revalidate`` (F-76): a copy would be a review
    finding. ``note`` None means the merged tree passed (a re-run that
    passed included); ``flaked`` carries the first run's failing
    finding texts when a re-run turned a failure into a pass (the
    progress entry names them so a flaky test stays visible);
    ``failed_twice`` marks a re-run that also failed.
    """

    pair: tuple[str, str]
    run_id: str
    report_path: Path
    reports: dict
    note: str | None
    flaked: tuple[str, ...] = ()
    failed_twice: bool = False


def _revalidate_gate_pass(
    queue: TaskQueue, profile: dict, task_id: str, *,
    config,
    work: RunDir, merged_sha: str, pr_sha: str, default_sha: str,
    branch: str, factory_root: Path, srt_bin_path: Path | None,
    gate_timeout_sec: int, ledger: "ApprovalLedger | None",
) -> "tuple[str | None, Any, Any]":
    """One L0/L1 pass over the merged tree, on a FRESH clean clone.

    Returns ``(note, l0, l1)`` — ``note`` None when every gate passed
    (escalations all owner-waived). The clone, its venv and its sandbox
    settings are created here and cleaned up here: nothing about one
    pass is visible to the next (the F-76 re-run rule).

    F-54: this path runs the built-ins directly (no ``_RunState``, no
    round sequence), so a registered layer beyond L0/L1/L2 makes it
    REFUSE up front — a named note, no gate run, the PR left as this
    path's failed re-validation leaves it.
    """
    refusal = _unrun_layer_refusal("stale-base re-validation path")
    if refusal is not None:
        return refusal, None, None
    project = profile["name"]
    clean = create_run(project, work.root, factory_root=factory_root,
                       ref=merged_sha)
    try:
        gate_settings(profile, clean, factory_root)
        # F-47: the sweep owns no attempt trace; an escapee here opens
        # this re-validation's own trace file — the store `factory
        # status` counts from — only when it fires.
        runner = sandboxed_runner(
            clean.root, clean.settings_path,
            srt_bin_path=srt_bin_path,
            profile=profile,
            on_escapee=_sweep_trace_sink(
                factory_root, project, work.run_id, task_id, profile=profile,
                config=config),
        )
        live = queue.get(task_id)
        l0 = run_l0(profile, clean.root, default_sha, merged_sha,
                    task=live, runner=runner, timeout_sec=gate_timeout_sec)
        # R1-F5: an escalation class the owner already ACCEPTED on this
        # exact PR head (recover --accept, the ledger waiver keyed to
        # task, class, PR head SHA and contract) is dropped here — the
        # PR head is unchanged when only the base moved, so the SHA key
        # still fits. Any new commit on the branch voids the waiver.
        def _waived(escalation: str) -> bool:
            return ledger is not None and ledger.has_escalation_waiver(
                task_id, escalation, pr_sha,
                contract_hash_value=contract_hash(live),
            )

        unwaived = [e for e in l0.escalations if not _waived(e)]
        l1 = None
        if l0.verdict == "pass" and not unwaived:
            l1 = run_l1(profile, clean.root, default_sha, merged_sha,
                        task=live, runner=runner,
                        timeout_sec=gate_timeout_sec)
        if l0.verdict != "pass":
            note: str | None = (
                f"L0 failed on {branch} merged onto {default_sha[:12]}")
        elif unwaived:
            note = ("L0 escalations on the merged tree: "
                    + ", ".join(unwaived))
        elif l1 is None or l1.verdict != "pass":
            note = f"L1 failed on {branch} merged onto {default_sha[:12]}"
        else:
            note = None  # every escalation was owner-accepted, L0/L1 pass
        return note, l0, l1
    finally:
        cleanup_run(clean)


def _revalidate_command_failure(l0, l1) -> bool:
    """Whether a failed pass failed a COMMAND (F-76's re-run trigger).

    R1-F3: an L0/L1 verdict ``fail`` alone is NOT enough — L0's verdict
    is fail for ANY finding, and attribution, sentinel, protected-path,
    test_deleted and baseline findings are deterministic (a re-run
    cannot flip them; re-running would only delay the park). The
    trigger fires only when EVERY failing finding on the failed layer
    is command-derived (see :data:`_REVALIDATE_COMMAND_IDS`); a merge
    conflict and unwaived L0 escalations (riding a PASS verdict) never
    re-run either.
    """
    if l0 is not None and l0.verdict != "pass":
        if not all(f.id in _REVALIDATE_COMMAND_IDS["L0"]
                   for f in l0.findings):
            return False
        if l1 is not None and l1.verdict != "pass":
            return all(f.id in _REVALIDATE_COMMAND_IDS["L1"]
                       for f in l1.findings)
        return True
    if l1 is not None and l1.verdict != "pass":
        return all(f.id in _REVALIDATE_COMMAND_IDS["L1"] for f in l1.findings)
    return False


# R1-F3: the finding ids born from a COMMAND's non-zero exit (or its
# timeout) — the only classes a re-run can plausibly flip. L0:
# command_failed / command_timeout / new_error are all emitted inside
# run_l0's command loop, from an exit code or a timed-out runner. L1:
# every verdict-fail id except contract_ambiguous rides a pytest run
# (test_not_green = the branch run failed, contract_not_collected = the
# run collected nothing, test_proves_nothing = the base run stayed
# green, command_timeout); contract_ambiguous is a malformed contract
# check — deterministic, never re-run. Every OTHER L0 id
# (protected_path_touched, test_deleted, baseline_invalid, attribution,
# scope, sentinel findings) is deterministic: a re-run cannot change it,
# and new ids added later default to the deterministic (park) side.
_REVALIDATE_COMMAND_IDS = {
    "L0": frozenset({"command_failed", "command_timeout", "new_error"}),
    "L1": frozenset({"command_timeout", "contract_not_collected",
                     "test_not_green", "test_proves_nothing"}),
}


def revalidate_pr_base(
    queue: TaskQueue, profile: dict, task_id: str, *,
    work: RunDir, pr_sha: str, default_sha: str, branch: str,
    factory_root: Path, srt_bin_path: Path | None,
    gate_timeout_sec: int, ledger: "ApprovalLedger | None" = None,
    config=None,
) -> Revalidation:
    # R5: a None config here is a MISSED CALLER on the seat/secrets
    # path (the sweep's scrub list would silently lose the stack-role
    # tokens) — refuse loudly instead of degrading.
    """Re-validate a PR merged onto a new default head (F-26, F-76).

    Merges ``pr_sha`` onto ``default_sha`` in the scratch clone
    ``work`` (which must already hold both), reads conflicts from the
    index, and — when the merge is clean — runs L0 (with the ledger's
    escalation waivers) and L1 on a fresh clean clone of the merged
    SHA. F-76: a first pass that failed a COMMAND re-runs ONCE on
    ANOTHER fresh clone of the same merged SHA (never the first run's
    clone, venv or temp files), so a flaky command cannot park a good
    PR and a real failure cannot be run green. The stored
    ``<run-id>-revalidate.json`` keeps the deciding run under today's
    top-level ``L0``/``L1``/``L2`` keys (existing readers keep working)
    and, when a re-run happened, the first run under ``first_run``.

    The caller owns every queue write: on ``note`` None it stamps
    ``links.revalidated`` with ``pair``; on a note it escalates (the
    sweep) or refuses (``--revalidate``). Nothing here writes the queue.

    Raises:
        RunError: The merge failed with no unmerged paths
            (infrastructure, not the PR), or timed out.
    """
    project = profile["name"]
    default_branch = profile["repo"]["default_branch"]
    reports_dir = (factory_root / "reports" / project_component(project)
                   / re.sub(r"[^\w.-]", "_", task_id))
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = reports_dir / f"{work.run_id}-revalidate.json"
    pair = (pr_sha, default_sha)

    report_secrets = run_secrets(profile, config=config)

    def done(reports: dict, note: str | None, flaked: tuple = (),
             failed_twice: bool = False) -> Revalidation:
        # R2-2: the stored report crosses the egress seam (the F-75
        # ci_store precedent — redact before any record): command
        # output and session-derived file names ride the L0/L1 finding
        # dicts, and the report is owner evidence either way. Structure
        # kept; only run secrets redact.
        scrubbed = scrub_session_value(reports, report_secrets)
        report_path.write_text(
            json.dumps(scrubbed, indent=2, ensure_ascii=False) + "\n")
        return Revalidation(pair=pair, run_id=work.run_id,
                            report_path=report_path, reports=scrubbed,
                            note=note, flaked=flaked,
                            failed_twice=failed_twice)

    # Stale: merge the PR onto the new base; a conflict is itself a
    # re-validation failure (the merge a human would attempt). LC_ALL=C
    # (deterministic note text), prompts disabled as defense in depth;
    # conflicts are read from the index, not git's messages (round-2
    # finding 2). F-45: the shared remote_call wrapper with the merge's
    # own (local) timeout.
    merge = _revalidate_merge(
        work, branch=branch, default_branch=default_branch,
        default_sha=default_sha, pr_sha=pr_sha)
    if merge.returncode != 0:
        conflicts = _conflict_paths(work.root)
        if not conflicts:
            raise RunError(
                f"git merge of {branch} onto {default_branch}@"
                f"{default_sha[:12]} failed with no unmerged paths "
                f"(infrastructure, not the PR): "
                f"{(merge.stdout + merge.stderr).strip()[:300]}"
            )
        return done(
            {"L0": None, "L1": None, "L2": None},
            note=(
                f"merge conflict: {branch} does not merge onto "
                f"{default_branch}@{default_sha[:12]} (conflicts in: "
                f"{', '.join(conflicts)}; git: "
                f"{merge.stdout.strip()[:200]})"
            ),
        )
    merged_sha = _git_out(work.root, "rev-parse", "--verify", "HEAD")
    note, l0, l1 = _revalidate_gate_pass(
        queue, profile, task_id, work=work, merged_sha=merged_sha,
        pr_sha=pr_sha, default_sha=default_sha, branch=branch,
        factory_root=factory_root, srt_bin_path=srt_bin_path,
        gate_timeout_sec=gate_timeout_sec, ledger=ledger, config=config)
    if note is None or not _revalidate_command_failure(l0, l1):
        return done(
            {"L0": l0.to_dict() if l0 else None,
             "L1": l1.to_dict() if l1 else None,
             "L2": None},
            note=note,
        )
    # F-76: the first pass failed a command — exactly one re-run, on a
    # FRESH clean clone of the same merged SHA. Only a second failure
    # parks; a pass is a pass, with the flaked findings named.
    note2, l0b, l1b = _revalidate_gate_pass(
        queue, profile, task_id, work=work, merged_sha=merged_sha,
        pr_sha=pr_sha, default_sha=default_sha, branch=branch,
        factory_root=factory_root, srt_bin_path=srt_bin_path,
        gate_timeout_sec=gate_timeout_sec, ledger=ledger, config=config)
    flaked: tuple[str, ...] = ()
    if note2 is None:
        flaked = _revalidate_flaked(l0, l1, profile=profile, config=config)
    return done(
        {"L0": l0b.to_dict() if l0b else None,
         "L1": l1b.to_dict() if l1b else None,
         "L2": None,
         "first_run": {"L0": l0.to_dict() if l0 else None,
                       "L1": l1.to_dict() if l1 else None}},
        note=(None if note2 is None
              else note2 + " — failed twice (a fresh-clone re-run "
              "also failed)"),
        flaked=flaked,
        failed_twice=note2 is not None,
    )


def _revalidate_merge(work: RunDir, *, branch: str, default_branch: str,
                      default_sha: str, pr_sha: str):
    """The checkout and the merge onto the new default: the merge comes back,
    a timeout raises (cut from :func:`revalidate_pr_base`, F-55 S2d-1 — every
    argument keyword-only, and passed as itself)."""
    hardened_git(work.root, "checkout", "-q", "--detach", pr_sha)
    try:
        merge = remote_call(
            gitcmd.argv(
                ["-C", str(work.root), *_IDENTITY,
                 "merge", "--no-edit", default_sha],
                hardened=True,
            ),
            env_extra={"LC_ALL": "C", "LANG": "C", **GIT_NET_ENV},
            timeout_sec=_MERGE_TIMEOUT_SEC,
            what=f"git merge of {branch} onto "
                 f"{default_branch}@{default_sha[:12]}",
        )
    except RemoteCallTimeout as exc:
        # Round-4 finding 5 + round-5 finding 5: a timeout is a clean
        # RunError (exit 2, message), never a traceback — and this
        # merge is local, so the message names the local pathology.
        raise RunError(
            f"git merge of {branch} onto "
            f"{default_branch}@{default_sha[:12]} timed out after "
            f"{_MERGE_TIMEOUT_SEC}s — a local merge (both commits "
            "were already fetched): pathological merge or disk "
            "problem, not the network"
        ) from exc
    return merge


def _revalidate_flaked(l0, l1, *, profile: dict,
                      config: "FactoryConfig | None") -> "tuple[str, ...]":
    """The lines that name the findings which failed once and passed on the
    re-run (cut from :func:`revalidate_pr_base`, F-55 S2d-1 — every argument
    keyword-only, and passed as itself)."""
    # R1-F4 + R2-2: the first run's failing findings — text AND the
    # session-derived file:line — ride the egress seam before they
    # reach any progress note (the assembled line, scrubbed,
    # escaped, capped, backticks neutralised), and the stored report
    # is scrubbed at done() (run secrets redacted, structure kept —
    # no current consumer reads it back into a prompt or PR body;
    # the publish path's PR-body projection scrubs again anyway).
    secrets = run_secrets(profile, config=config)

    def flaked_line(f) -> str:
        # R2-2: the session controls the FILE field too (new_error
        # parses it from command output) — assemble id + file:line +
        # text FIRST, then the whole line crosses the seam once,
        # then the cap, then the backtick neutraliser (a triple
        # backtick inside a progress entry can break the fenced
        # JSON the log renders into later prompts).
        where = f"{f.file}:{f.line}" if f.file else "unknown location"
        text = (f.text.splitlines()[0] if f.text else "")
        line = f"{f.id} at {where}: {text}"
        line = escape_approval_text(
            scrub_session_text(line, secrets))[:200]
        return line.replace("`", "'")

    first = [flaked_line(f) for f in l0.findings]
    if l1 is not None:
        first += [flaked_line(f) for f in l1.findings]
    return tuple(first[:5])


def revalidate_stale_pr(
    queue: TaskQueue, task_id: str, profile: dict, *,
    factory_root: Path, srt_bin_path: Path | None = None,
    gate_timeout_sec: int = 600,
    ledger: "ApprovalLedger | None" = None,
    config=None,
) -> Revalidation:
    """Re-validate a parked stale_base PR's CURRENT head (F-76 AC-2).

    R5: a None config refuses here — the revalidation sweep's scrub list
    would silently lose the stack-role tokens (a missed caller, never a
    defaults read).

    The owner's word behind ``factory recover <task-id> --revalidate``:
    both heads are read from the REMOTE (never trusted from the queue —
    a hand fix on the PR branch or a merged main is judged as it sits),
    then the ONE shared re-validation (:func:`revalidate_pr_base`) runs:
    merge onto the current default head, L0/L1 on a fresh clean clone,
    and its one re-run. Session-less; no attempt; nothing written to
    the queue — the caller owns the move (the dedicated
    :meth:`TaskQueue.recover_revalidated` writer) on a pass and the
    refusal on a fail. The caller holds the run lease.

    Raises:
        RunError: The remote (or the PR branch on it) can't be fetched.
    """
    repo_cfg = profile["repo"]
    project = profile["name"]
    source = Path(repo_cfg["path"]).expanduser()
    branch = (queue.get(task_id).get("links") or {}).get("branch")
    if not branch:
        raise RunError(
            f"{task_id}: the parked task names no PR branch to re-validate"
        )
    work = create_run(project, source, factory_root=factory_root,
                      ref=repo_cfg["default_branch"])
    try:
        default_sha = _fetch_sha(work.root, repo_cfg["remote"],
                                 repo_cfg["default_branch"])
        pr_sha = _fetch_sha(work.root, repo_cfg["remote"], branch)
        return revalidate_pr_base(
            queue, profile, task_id, work=work, pr_sha=pr_sha,
            default_sha=default_sha, branch=branch,
            factory_root=factory_root, srt_bin_path=srt_bin_path,
            gate_timeout_sec=gate_timeout_sec, ledger=ledger,
            config=config)
    finally:
        cleanup_run(work)


@dataclass
class _Sweep:
    """What one sweep reads, and what it hands on (F-55 S2d-1).

    One record for the sweep's inputs and for what its head derives:
    the parameters of :func:`_sweep_stale_prs` (their annotations are
    its own), the fix-round flag bound once per sweep, and what comes
    from the profile. The lists are the caller's objects, held by
    identity: the helpers append to them. A helper unpacks the fields
    it reads at its top, so its moved lines keep their text.
    """
    queue: TaskQueue
    profile: dict
    factory_root: Path
    srt_bin_path: Path | None
    gate_timeout_sec: int
    states: dict
    recovery: list[dict]
    ready: list[str]
    ci_state: Callable | None
    not_ready: list[str] | None
    config: FactoryConfig | None
    ledger: "ApprovalLedger | None"
    now: Callable[[], datetime]
    ci_fix: list | None
    merged_stamps: list[str] | None
    builtin_runs: "Sequence[Callable]"
    result_class: Any
    fix_flag: list
    repo_cfg: dict
    project: str
    source: Path
    default_branch: str


def _sweep_stale_prs(
    queue: TaskQueue, profile: dict, *, factory_root: Path,
    srt_bin_path: Path | None, gate_timeout_sec: int, states: dict,
    recovery: list[dict], ready: list[str],
    ci_state: Callable | None = None, not_ready: list[str] | None = None,
    config: FactoryConfig | None = None,
    ledger: "ApprovalLedger | None" = None,
    now: Callable[[], datetime] | None = None,
    ci_fix: list | None = None,
    merged_stamps: list[str] | None = None,
    builtin_runs: "Sequence[Callable]",
    result_class,
):
    """F-26 AC-3: bring every open factory PR's readiness up to date.

    For each task ``in_review`` with PR and branch links, fetch the
    remote's default-branch head and the PR branch into a scratch clone.
    When the PR branch already contains the default head there is nothing
    to do. Otherwise the PR is stale: merge it onto the new base and
    re-run L0 and L1 on the merged tree — locally proving the merge a
    strict branch-protection setting (or the ``branch_protection:
    unavailable`` self-enforcement, AC-1) would force before it happens.
    A failure — merge conflict or gates — escalates ``stale_base``: the
    PR was only ever validated on the base it was built on. A pass is
    recorded in the progress log; the task stays ``in_review``, its
    readiness now proven against the current default head. Runs
    unconditionally: for a strictly-protected repo this merely front-runs
    what GitHub enforces at merge time.

    Round-4 finding 1: before any of that, the sweep also applies the
    F-26 recovery edges from GitHub's PR state — one of the two writers
    they have (reconcile skips non-draft tasks; tasks.json is never
    hand-edited; the other is `factory recover`). A re-opened or merged
    escalated PR goes back to ``in_review`` (a merged one waits there
    for the F-14 deploy gate like every merged factory PR on a
    deploy-target profile, stamped terminal — round-5 finding 4 +
    round-6 findings 1+2; on a no-deploy profile the close pass takes
    it on to done/awaiting_owner in this same run); a closed
    stale_base PR was your rejection — the task goes straight to
    ``ready`` (or ``blocked`` when a dependency is open — round-6
    finding 4) for its fix round (round-5 finding 3: no lease-less
    ``in_progress`` hop for the next run's reclaim to clean up). A
    pr_closed task's PR was
    already closed at escalation, so the sweep reads no new intent from
    it — its fix-round word is ``factory recover``.

    Every open PR proven current against the remote default head — up
    to date with it, re-validated on it now, or cached as either for
    exactly this head — is appended to ``ready`` as ``<url> against
    <branch>@<sha12>`` (round-7 finding 2): the report AC-3 and F-28's
    owner step ("merge only after `factory run` has reported them
    ready against the current main") need. A PR with an unknown state,
    or one that fails re-validation, is never reported ready. F-58 AC-5
    adds the CI gate on top: under ``repo.branch_protection:
    unavailable`` a PR whose checks for its head SHA are failed,
    pending, checkless or unresolvable lands on ``not_ready`` instead
    (visible, never silent) — CI state changes without the SHAs moving,
    so the gate runs on every tick, cached or not. ``ci_state`` None
    (real branch protection) keeps today's behaviour, with zero CI
    calls.

    F-76 adds two moves on top: a re-validation that fails a command
    re-runs once on a fresh clean clone before parking (only a second
    failure escalates — the pilot's flaky run must not park a good PR),
    and an in-review PR whose CI has settled red on a proved-current
    head starts F-75's fix round (the flake re-run, the head guard, the
    peak window and the budget all checked; at most one per run).

    Returns:
        A ``needs_human`` result when a stale PR failed re-validation
        (twice) or a red PR's budget was spent (``ci_failed``), or None
        (all open PRs up to date, or none open). A fix-round request,
        when one qualifies, rides the ``ci_fix`` out-param — it does
        not end the sweep.

    F-106: each NEW ``links.merged`` stamp (a task that failed F-93's
    one :func:`factory.state._is_merged` test immediately before the
    write — both stamp sites, the recovery stamp and the open-PR stamp)
    appends the task id to ``merged_stamps`` when given, so
    :func:`run_once` reports the count and :func:`run_loop` runs the
    pass that reads the stamped queue. A stamp of a URL the task
    already held is not new and is not counted.

    Raises:
        RunError: The remote (or the PR branch on it) can't be fetched.
    """
    repo_cfg = profile["repo"]
    project = profile["name"]
    source = Path(repo_cfg["path"]).expanduser()
    default_branch = repo_cfg["default_branch"]
    now = now or (lambda: datetime.now(timezone.utc))
    # F-76: at most one sweep fix round per run — the first red
    # in-review PR that qualifies fills this and later candidates only
    # report their lines.
    fix_flag = [False]

    r = _Sweep(
        queue=queue, profile=profile, factory_root=factory_root,
        srt_bin_path=srt_bin_path, gate_timeout_sec=gate_timeout_sec,
        states=states, recovery=recovery, ready=ready, ci_state=ci_state,
        not_ready=not_ready, config=config, ledger=ledger, now=now,
        ci_fix=ci_fix, merged_stamps=merged_stamps,
        builtin_runs=builtin_runs, result_class=result_class,
        fix_flag=fix_flag, repo_cfg=repo_cfg, project=project,
        source=source, default_branch=default_branch)

    def _approved(task):
        return _sweep_approved(r, task)

    r.recovery = [task for task in r.recovery if _approved(task)]
    _sweep_recovery(r)

    # Recovery stamps are merged-terminal: on a no-deploy profile the
    # tasks they returned to in_review close now, in this run.
    _close_merged_tasks(queue, profile, factory_root, ledger=ledger)
    open_prs = [
        task for task in queue.doc.get("tasks", [])
        if task.get("status") == "in_review"
        and (task.get("links") or {}).get("pr")
        and (task.get("links") or {}).get("branch")
        and not _is_merged(task.get("links") or {})
        # F-72: an escalation draft PR is never re-validated and never
        # reported ready (only the accept path turns it into a normal
        # in_review PR, clearing the marker).
        and not (task.get("links") or {}).get("escalation_pr")
        and _approved(task)
    ]
    if not open_prs:
        return None
    for task in open_prs:
        result = _sweep_pr_dispatch(r, task)
        if result is not None:
            return result
    return None


def _sweep_count_stamp(r: _Sweep, task_id: str, links: dict) -> None:
    """F-106's one count rule, at both stamp sites (cut from `_sweep_stale_prs`)."""
    # F-106's one count rule, shared by both stamp sites: a stamp
    # counts when it is NEW — the task was not merged by F-93's one
    # test a moment before the write.
    merged_stamps = r.merged_stamps
    if merged_stamps is not None and not _is_merged(links):
        merged_stamps.append(task_id)


def _sweep_approved(r: _Sweep, task: dict) -> bool:
    """Whether the sweep may act on a task: its current contract has the
    owner's approval (cut from `_sweep_stale_prs`)."""
    # F-63 AC-1: the sweep ACTS on tasks (recovery edges from GitHub's
    # PR state, stale-base re-validation, merged closes) — every acted-on
    # task needs a ledger match for its current contract. Unledgered ones
    # are skipped here and reported by run_once's audit; an unapproved
    # contract gets no automatic transition, whatever GitHub says.
    ledger = r.ledger
    return ledger is None or ledger.has_contract(
        task.get("id", ""), contract_hash(task)
    )


def _sweep_recovery(r: _Sweep) -> None:
    """Loop 1 of the sweep, whole: the recovery edges read from GitHub's PR
    state (cut from :func:`_sweep_stale_prs`; its lines are their own).
    """
    factory_root, profile, project, queue = r.factory_root, r.profile, r.project, r.queue
    recovery, states = r.recovery, r.states

    def _count_stamp(task_id, links):
        return _sweep_count_stamp(r, task_id, links)

    for task in recovery:
        state = states.get(task["links"]["pr"])
        escalation = park_class(task)
        if state != "merged" and not recovery_task_eligible(task):
            # F-79 AC-3: every park holding a normal PR link is read
            # for the MERGED signal only; the re-open and rejection
            # edges below stay stale_base/pr_closed's (F-26).
            continue
        if state == "merged":
            # Round-5 finding 4 + round-6 findings 1+2: you resolved the
            # conflict on GitHub and merged — the task returns to
            # in_review, exactly where every merged factory PR on a
            # deploy-target profile waits for the F-14 deploy gate
            # (nothing in F-26 advances a merged task there; reconcile
            # skips non-draft tasks by design). The stamp makes merged
            # terminal: later runs never gh-poll the link, count it, or
            # re-validate it. On a no-deploy profile the close pass
            # below takes it on to done/awaiting_owner in this same
            # run — when no slice remains unmerged; a sliced task with
            # unmerged slices stays in_review for its next slice. The
            # note claims only the recovery: whatever the close pass
            # then does, its own "closed" entry is the record.
            # F-76: the move goes through TaskQueue.recover_pr_merged —
            # the dedicated writer — because the generic recovery edge
            # narrowed to the pr_closed re-open signal (a stale_base
            # task never takes needs_human → in_review generically; its
            # in_review exits are the GitHub-merged and the
            # passing-re-validation writers).
            # F-79 AC-3: the same edge for ANY park holding a normal PR
            # link — a hand-merged PR ends the park whatever it was — and
            # the writer drops any kept fix-round work with the move.
            _count_stamp(task["id"], task["links"])  # F-106: before the write
            queue.recover_pr_merged(task["id"], merged_url=task["links"]["pr"])
            wipstore.discard(factory_root, project, task["id"])
            # F-136: the writer marked the PR's slice; read what it did
            # (a second call changes nothing) so the note says it.
            mark = mark_merged_slice(queue.get(task["id"]))
            _progress_best_effort(
                ProgressLog.for_task(factory_root, project, task["id"]),
                {"run_id": new_run_id(), "outcome": "recovered",
                 "note": (f"GitHub shows {task['links']['pr']} merged: "
                          f"{escalation} recovery — back to in_review"
                          + ("" if _no_deploy_target(profile)
                             else " for the F-14 deploy gate")
                          + _slice_note(mark))},
                task["id"],
            )
            continue
        elif state == "open" and escalation == "pr_closed":
            new_status = "in_review"
            note = (f"GitHub shows {task['links']['pr']} open again: "
                    f"{escalation} recovery — {task['id']} → in_review")
        elif state == "closed" and escalation == "stale_base":
            # Round-6 finding 4: the fix round lands where approval
            # would — blocked when a dependency is open, never a
            # silently-unpickable ready.
            new_status = (
                "blocked" if unmet_dependencies(task, queue.doc.get("tasks", []))
                else "ready"
            )
            note = (f"GitHub shows {task['links']['pr']} closed (your "
                    f"rejection): {escalation} recovery — {task['id']} → "
                    f"{new_status} for a fix round")
        else:
            continue  # no owner action to read
        queue.transition(task["id"], new_status)
        if new_status != "in_review":
            # F-79: a fresh-run re-queue resumes nothing (the writer
            # dropped the link; these are the files).
            wipstore.discard(factory_root, project, task["id"])
        _progress_best_effort(
            ProgressLog.for_task(factory_root, project, task["id"]),
            {"run_id": new_run_id(), "outcome": "recovered", "note": note},
            task["id"],
        )


def _sweep_pr_dispatch(r: _Sweep, task):
    """Loop 2 of the sweep up to the clone: a merged PR, a closed one, an
    unknown state, and the cached pair. `None` goes on to the next PR — and
    the helper ENDS by calling the clone, so `None` never means "go on to
    the clone" (F-55 S2d-1, P3). Its lines are loop 2's own, `continue` now
    `return None`.
    """
    builtin_runs, ci_fix, ci_state, config = r.builtin_runs, r.ci_fix, r.ci_state, r.config
    default_branch, factory_root, fix_flag = r.default_branch, r.factory_root, r.fix_flag
    ledger, not_ready, now, profile, project = r.ledger, r.not_ready, r.now, r.profile, r.project
    queue, ready, repo_cfg, result_class = r.queue, r.ready, r.repo_cfg, r.result_class
    states = r.states

    def _count_stamp(task_id, links):
        return _sweep_count_stamp(r, task_id, links)

    task_id = task["id"]
    links = task["links"]
    state = states.get(links["pr"])
    if state == "merged":
        # A shipped PR: re-validating it would fail L1's red-first
        # proof on code that already landed, and its head branch may
        # be auto-deleted. Round-6 findings 1+2: the stamp makes
        # merged terminal — later runs never gh-poll this link
        # again. The task waits in in_review for the F-14 deploy
        # gate, except on a no-deploy profile, where the close pass
        # takes it to done/awaiting_owner in this same run.
        _count_stamp(task_id, links)  # F-106: before the write
        links["merged"] = links["pr"]
        links.pop("wip", None)  # F-79: merged — nothing to resume
        mark = mark_merged_slice(task)  # F-136: the PR's slice, same write
        queue.save()
        wipstore.discard(factory_root, project, task_id)
        if mark.outcome == "unmatched":
            _progress_best_effort(
                ProgressLog.for_task(factory_root, project, task_id),
                {"run_id": new_run_id(), "outcome": "merged",
                 "note": f"GitHub shows {links['pr']} merged; {mark.detail}"},
                task_id,
            )
        _close_merged_tasks(queue, profile, factory_root, ledger=ledger)
        return None
    if state == "closed":
        # Round-2 finding 5: closed without merging — surface the
        # task instead of stranding it silently in in_review. The
        # run id is a real generated one (round-3 finding 4): no
        # session ran, but audit joins by run_id must not collide
        # across tasks or escalations. F-79: a closed PR has
        # nothing left to resume — any kept work goes with it.
        _forget_wip(queue, factory_root, project, task_id)
        return _sweep_escalation(
            queue, factory_root, profile, task_id,
            escalation="pr_closed",
            note=(f"GitHub reports the PR closed without merging: "
                  f"{links['pr']} — re-open it on GitHub and the "
                  f"next run's sweep moves this task back to "
                  f"in_review"),
            run_id=new_run_id(), config=config,
            builtin_runs=builtin_runs, result_class=result_class,
        )
    if state != "open":
        return None  # unknown (gh failed): not ours to judge or to wedge on
    branch = links["branch"]
    # Round-2 finding 7: ls-remote decides the cache hit before any
    # scratch clone or full fetch. Refinement only — the clone path
    # below remains the authoritative check.
    heads = _ls_remote_heads(repo_cfg["remote"], (default_branch, branch))
    cached = links.get("revalidated")
    if (cached and heads.get(branch) == cached["pr"]
            and heads.get(default_branch) == cached["default"]):
        # F-58 AC-5: cached up-to-date is necessary, not sufficient —
        # CI state changes without the SHAs moving (a re-run), so the
        # CI gate runs on every tick, cached or not (and F-76's fix
        # round with it — an unchanged pair whose CI settled red is
        # exactly the shape the fix round exists for).
        result = _sweep_pr_ready_or_ci_fix(
            queue, profile, task, ci_state=ci_state,
            head=cached["pr"], default_sha=cached["default"],
            config=config, ready=ready,
            not_ready=not_ready if not_ready is not None else [],
            factory_root=factory_root, now=now,
            ci_fix=ci_fix, fix_flag=fix_flag,
            builtin_runs=builtin_runs, result_class=result_class,
        )
        if result is not None:
            return result
        return None  # cached pair unchanged on the remote: nothing to redo
    return _sweep_pr_clone(r, task, branch)


def _sweep_pr_clone(r: _Sweep, task, branch):
    """Loop 2 of the sweep in the clone: the up-to-date and the
    already-re-validated cases, and the stale base's one re-validation —
    `create_run`, the `try` and its `finally` together, as they were. `None`
    goes on to the next PR; a result is returned up (F-55 S2d-1).
    """
    task_id = task["id"]
    links = task["links"]
    builtin_runs, ci_fix, ci_state, config = r.builtin_runs, r.ci_fix, r.ci_state, r.config
    default_branch, factory_root, fix_flag = r.default_branch, r.factory_root, r.fix_flag
    gate_timeout_sec, ledger, not_ready, now = r.gate_timeout_sec, r.ledger, r.not_ready, r.now
    profile, project, queue, ready, repo_cfg = r.profile, r.project, r.queue, r.ready, r.repo_cfg
    result_class, source, srt_bin_path = r.result_class, r.source, r.srt_bin_path

    work = create_run(project, source, factory_root=factory_root,
                      ref=default_branch)
    try:
        default_sha = _fetch_sha(work.root, repo_cfg["remote"], default_branch)
        pr_sha = _fetch_sha(work.root, repo_cfg["remote"], branch)
        if git_rc(work.root, "merge-base", "--is-ancestor",
                  default_sha, pr_sha) == 0:
            # Up to date — and that conclusion is cached too (round-3
            # finding 6): same pair ⇒ same ancestry, so later ticks
            # skip at the ls-remote pre-check without cloning.
            if links.get("revalidated") != {"pr": pr_sha,
                                            "default": default_sha}:
                links["revalidated"] = {"pr": pr_sha, "default": default_sha}
                queue.save()
            result = _sweep_pr_ready_or_ci_fix(
                queue, profile, task, ci_state=ci_state,
                head=pr_sha, default_sha=default_sha, config=config,
                ready=ready, not_ready=not_ready if not_ready is not None
                else [], factory_root=factory_root, now=now,
                ci_fix=ci_fix, fix_flag=fix_flag,
                builtin_runs=builtin_runs, result_class=result_class,
            )
            if result is not None:
                return result
            return None  # the PR branch already contains the default head
        if links.get("revalidated") == {"pr": pr_sha, "default": default_sha}:
            result = _sweep_pr_ready_or_ci_fix(
                queue, profile, task, ci_state=ci_state,
                head=pr_sha, default_sha=default_sha, config=config,
                ready=ready, not_ready=not_ready if not_ready is not None
                else [], factory_root=factory_root, now=now,
                ci_fix=ci_fix, fix_flag=fix_flag,
                builtin_runs=builtin_runs, result_class=result_class,
            )
            if result is not None:
                return result
            return None  # already re-validated against exactly this base

        # Stale: the ONE shared re-validation (F-76) — merge onto the
        # new base, gates on a fresh clean clone, and, when the first
        # pass failed a command, one re-run on ANOTHER fresh clone.
        rv = revalidate_pr_base(
            queue, profile, task_id, work=work, pr_sha=pr_sha,
            default_sha=default_sha, branch=branch,
            factory_root=factory_root, srt_bin_path=srt_bin_path,
            gate_timeout_sec=gate_timeout_sec, ledger=ledger,
            config=config)
        if rv.note is not None:
            return _sweep_escalation(
                queue, factory_root, profile, task_id,
                escalation="stale_base", note=rv.note, run_id=rv.run_id,
                report_path=rv.report_path, reports=rv.reports,
                config=config,
                builtin_runs=builtin_runs, result_class=result_class,
            )
        # Pass: no attempt (no session ran, no budget spent); the
        # readiness record is the log entry plus the stored report,
        # and links.revalidated caches the pair so an unchanged base
        # is not re-paid on every later run. F-76: a pass that
        # needed its re-run names the flaked findings — a flaky test
        # stays visible.
        note = (f"stale-base re-validation: L0+L1 pass on {branch} "
                f"merged onto {default_branch}@{default_sha[:12]} "
                f"({rv.report_path.name})")
        if rv.flaked:
            note += (" — failed once, passed on re-run (first run: "
                     + "; ".join(rv.flaked) + ")")
        queue.get(task_id)["links"]["revalidated"] = {
            "pr": rv.pair[0], "default": rv.pair[1]}
        queue.save()
        _progress_best_effort(
            ProgressLog.for_task(factory_root, project, task_id),
            {"run_id": rv.run_id, "outcome": "pass", "note": note},
            task_id,
        )
        result = _sweep_pr_ready_or_ci_fix(
            queue, profile, task, ci_state=ci_state,
            head=rv.pair[0], default_sha=rv.pair[1], config=config,
            ready=ready, not_ready=not_ready if not_ready is not None
            else [], factory_root=factory_root, now=now,
            ci_fix=ci_fix, fix_flag=fix_flag,
            builtin_runs=builtin_runs, result_class=result_class,
        )
        if result is not None:
            return result
    finally:
        cleanup_run(work)


@dataclass(frozen=True)
class CIFixSeed:
    """What the sweep hands ``_run_task`` to start F-75's CI fix round
    on an in-review PR whose CI settled red (F-76 AC-3).

    ``head_sha`` is the head the sweep PROVED current (its guard: the
    remote branch must still hold exactly it when the round starts);
    ``findings`` are the parent-escaped, fenced CI-finding lines that
    ride the fix round's implementer prompt; ``rerun_heads`` is the
    persisted once-per-head set seeded from ``links.ci_rerun_heads``.
    """

    task_id: str
    pr_url: str
    branch: str
    head_sha: str
    findings: tuple[str, ...]
    rerun_heads: frozenset


def _sweep_pr_ready_or_ci_fix(
    queue: TaskQueue, profile: dict, task: dict, *,
    ci_state: Callable | None, head: str, default_sha: str,
    config: FactoryConfig | None, ready: list, not_ready: list,
    factory_root: Path, now: Callable[[], datetime],
    ci_fix: list | None, fix_flag: list,
    builtin_runs: "Sequence[Callable]",
    result_class,
):
    """The sweep's ready/not-ready line, then the F-76 fix-round decision.

    One wrapper for every site that proved a PR current (cached,
    up-to-date, or freshly re-validated): first the F-75 AC-3 line (a PR
    is ready only on green CI), then — when the answer was a settled
    ``failed`` — the AC-3 fix-round machinery (``_sweep_ci_fix_round``).
    """
    repo_cfg = profile["repo"]
    default_branch = repo_cfg["default_branch"]
    url = task["links"]["pr"]
    state = _pr_ready_or_not(
        ci_state, repo_cfg["remote"], url, head, ready, not_ready,
        f"{url} against {default_branch}@{default_sha[:12]}")
    if state is None or state.state != "failed":
        return None
    if ci_fix is None or fix_flag[0]:
        return None  # no fix-round channel, or this run already started one
    outcome = _sweep_ci_fix_round(
        queue, profile, task, head=head, default_sha=default_sha,
        ci_state=ci_state, config=config, ready=ready,
        not_ready=not_ready, factory_root=factory_root, now=now,
        builtin_runs=builtin_runs, result_class=result_class)
    if isinstance(outcome, CIFixSeed):
        fix_flag[0] = True
        ci_fix.append(outcome)
        return None
    return outcome  # a RunResult (the exhaustion) ends the sweep


def _sweep_ci_fix_round(
    queue: TaskQueue, profile: dict, task: dict, *,
    head: str, default_sha: str, ci_state: Callable | None,
    config: FactoryConfig | None, ready: list, not_ready: list,
    factory_root: Path, now: Callable[[], datetime],
    builtin_runs: "Sequence[Callable]",
    result_class,
):
    """F-76 AC-3: decide a red in-review PR's fix round — or its park.

    Guards, in order: the peak window (a fix round never starts inside
    it — the not-ready line above stays the report); the head guard
    (R1-B1: the remote branch must still hold exactly
    ``links.pushed_head`` — a head the FACTORY pushed (the validated
    publish, F-75's leased update, the accept release) or the owner
    vouched for (`recover --revalidate`); the sweep's own
    up-to-date/re-validated stamps never qualify, so a foreign push or
    GitHub's Update branch is never built on); then F-75's flake guard
    through
    :func:`factory.ci.settle` — one re-run of the failed Actions jobs
    per head, persisted on ``links.ci_rerun_heads`` so a later run never
    re-runs the same head twice. Green after the re-run: the ready line,
    no round. Still red: a spent budget parks the task ``ci_failed``
    with the PR drafted (F-75's exhaustion, session-less); a remaining
    budget returns a :class:`CIFixSeed` for ``run_once`` to run through
    ``_run_task`` — F-75's own round loop, never a copy.
    """
    repo_cfg = profile["repo"]
    # R5: no FactoryConfig() substitution on a path that reaches
    # run_secrets (~4534) — the caller's real config flows (the sweep's
    # callers all hold one; run_loop loads it).
    if config is None:
        raise ProviderError(
            "_sweep_ci_fix_round needs the run's factory config — a "
            "None config would scrub the wrong token set")
    task_id = task["id"]
    url = task["links"]["pr"]
    branch = task["links"]["branch"]
    if ci_state is None:
        return None  # no CI reader (direct callers): nothing to judge
    if in_peak_window(now(), config.peak_window):
        not_ready.append(f"{url}: not ready: the peak window stopped the "
                         "CI fix round (CI still red)")
        return None
    # R1-B1, the head guard: the ONLY recorded SHA is links.pushed_head
    # — a head the factory itself pushed (the validated publish, F-75's
    # leased update, the accept release) or the owner vouched for
    # (recover --revalidate stamps it on its exact judged head). The
    # sweep's own up-to-date/re-validated stamps NEVER write it, so a
    # foreign push to the PR branch (a hand fix, GitHub's Update branch)
    # reads as moved and gets no round until the owner vouches. A
    # missing record (a pre-F-76 PR, or a crash between the push and
    # the links save) fails closed: no round, the line says the way
    # back. The remote is re-read; the CI-red evidence must also be
    # about exactly this head.
    recorded = (task.get("links") or {}).get("pushed_head")
    if not recorded:
        not_ready.append(
            f"{url}: not ready: no recorded factory push for this PR's "
            f"head — the CI fix round builds only on a head the factory "
            f"pushed; vouch with `factory recover {task_id} "
            f"--revalidate --head {head}`")
        return None
    if head != recorded:
        not_ready.append(
            f"{url}: not ready: head moved outside the factory "
            f"(the red CI was read on {head[:12]}, not the factory's "
            f"pushed {recorded[:12]}) — vouch with `factory recover "
            f"{task_id} --revalidate --head {head}`")
        return None
    heads = _ls_remote_heads(repo_cfg["remote"], (branch,))
    if heads.get(branch) != recorded:
        not_ready.append(
            f"{url}: not ready: head moved outside the factory "
            f"(the factory last pushed {recorded[:12]}; the remote now "
            f"holds {(heads.get(branch) or 'nothing')[:12]}) — vouch "
            f"with `factory recover {task_id} --revalidate "
            f"--head {heads.get(branch) or '<the head you see>'}`")
        return None
    # The flake guard, seeded from the persisted once-per-head set.
    live = queue.get(task_id)
    rerun_heads = set((live.get("links") or {}).get("ci_rerun_heads") or [])
    window = config.ci_wait_min
    settled = ci_settle(
        repo_cfg["remote"], head, ci_state=ci_state, actions=CIActions(),
        window_sec=window * 60.0, clock=ci_clock, sleep=ci_sleep,
        rerun_heads=rerun_heads)
    # Persist before anything else: a crash after the re-run must never
    # let a later run re-run the same head (the set only grows; cap at
    # the last 8 heads — a bound, not a semantics change).
    new_heads = sorted(rerun_heads)
    links = queue.get(task_id)["links"]
    if list(links.get("ci_rerun_heads") or []) != new_heads:
        links["ci_rerun_heads"] = new_heads[-8:]
        queue.save()
    if settled.outcome != "red":
        if settled.outcome == "green":
            # The re-run turned it green: the readiness proof the red
            # not-ready line above was waiting for.
            ready.append(f"{url} against "
                         f"{repo_cfg['default_branch']}@{default_sha[:12]}")
        return None
    secrets = run_secrets(profile, config=config)
    findings = _ci_finding_lines(settled, secrets)
    if settled.partial:
        findings.append(
            f"- {settled.partial} check(s) were still running when the "
            "wait window ended — their logs are missing from this "
            "report; re-run them on GitHub if their failures matter.")
    names = ", ".join(
        escape_approval_text(scrub_session_text(f.name, secrets))
        for f in settled.failing) or "unknown checks"
    reports_dir = (factory_root / "reports" / project_component(profile["name"])
                   / re.sub(r"[^\w.-]", "_", task_id))
    reports_dir.mkdir(parents=True, exist_ok=True)
    rid = new_run_id()
    ci_store = reports_dir / f"{rid}-ci.json"
    ci_store.write_text(
        json.dumps(scrub_session_value(settled.report or {}, secrets),
                   indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    budget = live.get("budget") or {}
    slice_id = _slice_id_of(live)
    spent = attempt_budget_used(live, slice_id)
    if spent >= budget.get("max_attempts", 0):
        note = (
            f"the PR's CI is red on {head[:12]} and the attempt budget is "
            f"spent ({spent} of {budget.get('max_attempts', 0)}); failing "
            f"checks: {names}; the capped failing-log tails are stored at "
            f"{ci_store}"
            + (f"; {settled.partial} check(s) were still running when the "
               "window ended — their logs may be missing"
               if settled.partial else "")
        )
        try:
            gh_pr_draft(url)
        except PublishError as exc:
            note += f" (converting the PR to a draft failed: {exc})"
        else:
            note += "; the PR was converted to a draft and stays open"
        return _sweep_escalation(
            queue, factory_root, profile, task_id,
            escalation="ci_failed", note=note, run_id=rid,
            report_path=ci_store, config=config,
            builtin_runs=builtin_runs, result_class=result_class)
    return CIFixSeed(task_id=task_id, pr_url=url, branch=branch,
                     head_sha=recorded, findings=tuple(findings),
                     rerun_heads=frozenset(rerun_heads))
