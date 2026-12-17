"""The review's window stops: how a round review and a final review end
when the peak window or the spent wall clock stops them, and where an
aborted round re-queues.

Moved whole from ``factory/orchestrator.py`` (F-55, S2c-3), with two things
changed: the run-outcome transitions come in as ``RunTransitions``, and the
built-in layers' callables as the required keyword-only ``builtin_runs``.
The stops read the run's wall clock off the context (``ctx.now()``), as they
did. This module imports only from the modules below it — never the review
code that calls it (``factory.pipeline.reviewrun``) and never the
orchestrator.
"""

from __future__ import annotations

from dataclasses import (
    dataclass,
)
from typing import (
    Any,
    Callable,
    Sequence,
)

from factory.config import (
    in_peak_window,
)
from factory.pipeline.accounting import (
    attempt_record,
)
from factory.pipeline.report import (
    _judged_tree,
    _store,
)


@dataclass(frozen=True)
class RunTransitions:
    """The run-outcome transitions the review code calls (F-55 S2c-3, ruling D2).

    The orchestrator keeps ``finish``, ``_result``, ``_quota_exhausted`` and
    ``_keep_work``: they append the attempt, land it on disk and move the
    queue. The review code, which lives in this package, receives them as
    this one named object — a required keyword-only argument, with no
    default — and calls them through it. The orchestrator builds its one
    instance with fields that read its own bindings at CALL time, so a seam
    put on any of the four there is obeyed by the code that moved, as it was
    when the code lived beside it.
    """

    finish: Callable[..., Any]
    result: Callable[..., Any]
    quota_exhausted: Callable[..., Any]
    keep_work: Callable[..., Any]


def _abort_requeue_status(task: dict) -> str:
    """Where an aborted, errored or quota-stopped round re-queues (R1-B2).

    ``in_review`` when the task holds a NORMAL PR link — the round was
    a fix round on an already-open PR (F-75's in-run round or the
    sweep's), and re-queueing it ``ready`` would wedge the queue: the
    open PR holds the one concurrency slot while the sweep only scans
    ``in_review``, so the red PR would never be re-swept, never fixed
    and nothing else would run. Back to ``in_review`` the sweep owns it
    again and the budget bounds the retries to ``ci_failed``. An
    ESCALATION draft PR (``links.escalation_pr``) is the owner's to
    answer (--accept/--reject), never the sweep's — it routes as today.
    No gh call here (a crash handler must not depend on the network):
    the next sweep reads GitHub's truth — a closed PR escalates
    ``pr_closed`` (visible, one ``factory recover`` word), a merged one
    takes the merged recovery. ``ready`` otherwise (a fresh run with no
    PR, today's behaviour).
    """
    links = task.get("links") or {}
    return "in_review" if links.get("pr") and not links.get("escalation_pr") \
        else "ready"


def _review_round_stops(ctx, st, remaining_review: float, *,
                       transitions: RunTransitions,
                       builtin_runs: "Sequence[Callable]"):
    """The round review's two window stops: the peak window before
    the next session starts (the attempt aborted, the change's fate
    named), and a spent wall clock before the L2 review (the
    budget_exhausted park, work kept)."""
    if in_peak_window(ctx.now(), ctx.config.peak_window):
        # The round is validated but the window stops the
        # next session start. The tokens and the attempt
        # are recorded (aborted — the window is nobody's
        # fault) and the next session is told the change
        # existed and was discarded with the run.
        st.path = _store(st.reports_dir, st.work.run_id,
                         st.attempt_no, st.reports, would_refuse=st.would_refuse,
                         judged_tree=_judged_tree(st.work.root,
                                                  st.head_sha), builtin_runs=builtin_runs)
        # F-79: a fix round's validated change
        # is KEPT (round_wip), and the task
        # returns to in_review — never ready
        # under its own open PR.
        fate = (
            "kept for the next fix round on this PR"
            if st.round_wip is not None
            else "discarded with the run")
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "aborted",
            st.records, st.path, builtin_runs=builtin_runs,
            note=f"peak window before the L2 review; the change "
                 f"(head {st.head_sha[:12]}, passed L0 and L1) was "
                 f"{fate}",
        )
        transitions.finish(ctx, st, attempt, _abort_requeue_status(
            st.queue.get(st.task_id)), [
            f"1. peak window stopped attempt {st.attempt_no} before "
            f"the L2 review: its change (head {st.head_sha[:12]}) had "
            f"passed L0 and L1 and was {fate}"
            + ("" if st.round_wip is not None else " — redo it"),
        ])
        return transitions.result(st, "peak_window", st.task_id,
                       reports=st.reports)
    if remaining_review <= 0:
        st.path = _store(st.reports_dir, st.work.run_id,
                         st.attempt_no, st.reports, would_refuse=st.would_refuse,
                         judged_tree=_judged_tree(st.work.root,
                                                  st.head_sha), builtin_runs=builtin_runs)
        url, escalation, note = transitions.keep_work(
            ctx, st, "budget_exhausted",
            "wall-clock budget spent before the L2 review")
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "escalated",
            st.records, st.path, builtin_runs=builtin_runs,
            escalation=escalation,
            note=note,
            pr=url,
        )
        transitions.finish(ctx, st, attempt, "needs_human",
               ["1. wall-clock budget spent before the L2 review"])
        return transitions.result(st, "needs_human", st.task_id,
                       escalation=escalation, pr=url,
                       reports=st.reports)


def _review_final_stops(ctx, st, remaining_final: float, *,
                       transitions: RunTransitions,
                       builtin_runs: "Sequence[Callable]"):
    """The final review's two window stops: the peak window and the
    spent wall clock (F-41 AC-4: a run never skips the final review
    to publish in time)."""
    if in_peak_window(ctx.now(), ctx.config.peak_window):
        # Same rule as the regular review: the
        # window stops the next session start, the
        # attempt is recorded (aborted — the
        # window is nobody's fault) and the next
        # session is told the change existed and
        # was discarded with the run.
        st.path = _store(st.reports_dir, st.work.run_id,
                         st.attempt_no, st.reports, would_refuse=st.would_refuse,
                         judged_tree=_judged_tree(
                             st.work.root, st.head_sha), builtin_runs=builtin_runs)
        fate = (
            "kept for the next fix round on this PR"
            if st.round_wip is not None
            else "discarded with the run")
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "aborted",
            st.records, st.path, builtin_runs=builtin_runs,
            note=(f"peak window before the final review; "
                  f"the change (head {st.head_sha[:12]}, "
                  f"passed L0, L1 and the delta review) "
                  f"was {fate}"),
        )
        transitions.finish(ctx, st, attempt, _abort_requeue_status(
            st.queue.get(st.task_id)), [
            f"1. peak window stopped attempt "
            f"{st.attempt_no} before the final review: its "
            f"change (head {st.head_sha[:12]}) had passed "
            f"L0, L1 and the delta review and was "
            f"{fate}"
            + ("" if st.round_wip is not None
               else " — redo it"),
        ])
        return transitions.result(st, "peak_window", st.task_id,
                       reports=st.reports)
    if remaining_final <= 0:
        # AC-4: a run never skips the final review
        # to publish in time — the budget that
        # cannot fit it ends the task instead.
        st.path = _store(st.reports_dir, st.work.run_id,
                         st.attempt_no, st.reports, would_refuse=st.would_refuse,
                         judged_tree=_judged_tree(
                             st.work.root, st.head_sha), builtin_runs=builtin_runs)
        url, escalation, note = transitions.keep_work(
            ctx, st, "budget_exhausted",
            "wall-clock budget spent before the "
            "final review")
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "escalated",
            st.records, st.path, builtin_runs=builtin_runs, escalation=escalation,
            note=note,
            pr=url,
        )
        transitions.finish(ctx, st, attempt, "needs_human", [
            "1. wall-clock budget spent before the "
            "final review",
        ])
        return transitions.result(st, "needs_human", st.task_id,
                       escalation=escalation,
                       pr=url,
                       reports=st.reports)
