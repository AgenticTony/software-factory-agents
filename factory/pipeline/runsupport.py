"""Run support the orchestrator's code shares: a trace sink for a gate run outside any attempt.

F-55 S2d, slice B: created with the share the accept round needs, `_sweep_trace_sink`; the
orchestrator imports it from here.
F-55 S2d-1: `_ci_finding_lines`, `_slice_id_of`, `_ci_bad_names`, `_forget_wip`, the constant
`_CI_GREEN_DETAILS` and the CI clock seams `ci_clock` and `ci_sleep` joined with the sweep.
F-55 S2d-2: `_impl_window_refusal`, `_review_drops`, `_review_rerates`, `_esc` and the two wall
constants `_impl_window_refusal` reads joined with the publish path.
A leaf: it imports no module of the S2d groups, and never the orchestrator.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from factory import wip as wipstore
from factory.egress import escape_approval_text, scrub_session_text
from factory.prbody import fence
from factory.provider import run_secrets
from factory.state import TaskQueue
from factory.trace import TraceWriter


def _sweep_trace_sink(
    factory_root: Path, project: str, run_id: str, task_id: str,
    profile: dict | None = None, *, config,
) -> "Callable[[dict], None]":
    """A trace sink for the stale-PR sweep's gate runner (F-47, I-9).

    The sweep runs L0/L1 outside any attempt, so no :class:`TraceWriter`
    exists for it; the writer is created on the first event (an escapee
    is the only thing this sink is handed), so a clean sweep leaves no
    trace file behind. F-59: the literal secrets are every provider
    token the profile's run would hold (:func:`factory.provider.
    run_secrets`) — a Bedrock project's sweep scrubs its own token."""
    writer: list[TraceWriter] = []
    secrets = run_secrets(profile or {}, config=config)

    def sink(event: dict) -> None:
        if not writer:
            writer.append(TraceWriter(factory_root, project, run_id, task_id,
                                      extra_secrets=secrets))
        writer[0].append(event)

    return sink


# F-58 AC-5: a check detail that does not count as green in the
# messages (the classification itself lives in mergeorder.classify_ci).
_CI_GREEN_DETAILS = frozenset({"success", "neutral", "skipped"})



def _ci_finding_lines(settled, secrets: "tuple[str, ...]") -> list[str]:
    """F-75 AC-2: the CI fix round's finding lines — one per failing
    check, its name and its capped failing-log tail (or output summary
    when no Actions log backs it), every byte through the egress seam
    and the display escape, the tail inside a fence it cannot break out
    of (:func:`factory.prbody.fence`).

    CI logs are attacker-controlled (code a session wrote produced
    them): the scrub takes the run's secrets FIRST, then the escape
    makes every control character visible — the same composition as the
    round notes' ``_esc`` (F-72 R1-F4), as a module function because the
    publish path has the run's egress secrets in hand.
    """

    def esc(text: str) -> str:
        return escape_approval_text(scrub_session_text(text, secrets))

    lines: list[str] = []
    for failure in settled.failing:
        lines.append(
            f"- CI check `{esc(failure.name)}` failed "
            f"(conclusion: {esc(failure.conclusion)})."
        )
        body = failure.tail or failure.summary or "(no log tail available)"
        lines.append(fence(esc(body)))
    return lines



def _slice_id_of(task: dict) -> str:
    """The slice the task's logged attempts belong to (unsliced: the id).

    Empty ``attempts`` (a hand-reconciled or migrated in_review task) is
    expected: the escalation path must survive it, not index-error.
    """
    attempts = task.get("attempts") or []
    return (attempts[-1].get("slice_id") or task["id"]) if attempts else task["id"]



def _ci_bad_names(state) -> str:
    """The non-green checks as ``name=detail`` pairs for a refusal
    message — the message names the job, so 'endpoint down' reads as
    ``live-network`` failing, not as a broken PR."""
    bad = [f"{name}={detail}" for name, detail in state.checks
           if detail not in _CI_GREEN_DETAILS]
    return ", ".join(bad) if bad else (state.detail or "no green checks")[:200]



def _forget_wip(queue: TaskQueue, factory_root: Path, project: str,
                task_id: str) -> None:
    """F-79: drop a task's kept fix-round work — the link first (the
    record), then the files. Idempotent; a task holding none is a no-op
    on the queue, and leftover files no link names are removed too."""
    queue.clear_wip(task_id)
    wipstore.discard(factory_root, project, task_id)



# F-75: the publish-path CI-feedback seams. The defaults are the real
# clock and sleep, the gh-backed Actions (:class:`factory.ci.CIActions`)
# and :func:`factory.publish.gh_pr_draft`; tests override all four so a
# scripted window expires in microseconds and no gh runs.
ci_clock = time.monotonic
ci_sleep = time.sleep


# F-64 AC-1: the wall-clock minutes reserved for the review/verify fan-out.
# The implementer's timeout is wall_clock_min minus this reserve, so a
# session can never spend the review window, whatever its record claims —
# wall clock is measured by the parent (time.monotonic), never from a
# record. It is a FLOOR, not a ceiling: review gets the reserve plus
# every minute the implementer left unused. Owner-confirmed 2026-11-10
# at 15.0: the observed review-pass max is reviewer 4.4 min + verifier
# 1.0 ≈ 5.4, and a reviewer spending its FULL cap at the observed
# ~18 s/turn plus the verifier ≈ 6.9 — 15 leaves headroom for large
# diffs (slower turns) at ~5% of a 150-min budget. Re-runs and later
# review events draw on what remains beyond it (the wall-backstop
# refusals below stay for the pathological tail).
REVIEW_WALL_RESERVE_MIN = 15.0


# F-117 AC-1: the smallest implementer window a FIX round may run in.
# wo19a's round 2 started with 3.3 minutes and was aborted on wall
# clock with no turns and no cost — a wasted slot that parks anyway. Of
# the owner's 45 real implementer sessions that finished or hit their
# turn cap, the shortest took 4.7 minutes, so 5.0 refuses only windows
# no real session fits. Deliberately low: refusing a round that could
# have finished costs a whole park. Round 1 is exempt (F-64's rule) —
# refusing the FIRST round is the static pre-check's job, not this
# floor's; a resumed run's first round is still round 1.
FIX_ROUND_MIN_WALL_MIN = 5.0


def _impl_window_refusal(round_no: int, remaining_min: float,
                         wall_clock_min) -> "str | None":
    """F-117 AC-1: why this round's implementer window cannot run, as
    the budget_exhausted note — ``None`` when it may.

    ONE rule shared by the round loop and the CI fix round's wall
    check: a window this loop would refuse must never be promised
    there. Round 1 keeps F-64's rule exactly (nothing beyond the review
    reserve); from the SECOND round of a run on, a window under
    :data:`FIX_ROUND_MIN_WALL_MIN` is refused too, and the note says
    which of the two happened.
    """
    window = remaining_min - REVIEW_WALL_RESERVE_MIN
    if window <= 0:
        return (
            f"wall-clock budget spent before the implementer round: "
            f"{remaining_min:.1f} of {wall_clock_min} min remain, of "
            f"which the {REVIEW_WALL_RESERVE_MIN:g}-min review reserve "
            "is untouchable"
        )
    if round_no >= 2 and window < FIX_ROUND_MIN_WALL_MIN:
        return (
            f"wall-clock budget spent before the implementer round: "
            f"{window:.1f} min remain beyond the "
            f"{REVIEW_WALL_RESERVE_MIN:g}-min review reserve — under "
            f"the {FIX_ROUND_MIN_WALL_MIN:g}-min minimum a fix round "
            f"needs ({remaining_min:.1f} of {wall_clock_min} min remain)"
        )
    return None


def _review_drops(l2) -> list | None:
    """The attempt record's ``review_drops`` (F-38 AC-3): the verifier's
    and the nit budget's drops, flattened to finding fields + reason —
    the reviewer noise the verifier removed, where F-19 can count it.
    Absent fields are omitted (the schema has no nullable keys); None
    when nothing was dropped (the field stays absent, not empty)."""
    if l2 is None or not getattr(l2, "verifier_dropped", None):
        return None
    drops = []
    for entry in l2.verifier_dropped:
        finding = entry.get("finding") or {}
        drop = {"text": finding.get("text"), "reason": entry.get("reason")}
        for key in ("id", "axis", "severity", "file", "line", "reported_by"):
            if finding.get(key) is not None:
                drop[key] = finding[key]
        drops.append(drop)
    return drops


def _review_rerates(l2) -> list | None:
    """The attempt record's ``review_rerates`` (F-103 AC-2): the re-rates
    the L2 verifier applied or had refused, each with BOTH sessions'
    reasons — the audit side of the re-rate-down rule, mirroring
    :func:`_review_drops`. Absent fields are omitted (the schema has no
    nullable keys); None when none happened (the field stays absent,
    not empty)."""
    if l2 is None or not getattr(l2, "rerated", None):
        return None
    return [dict(entry) for entry in l2.rerated]


def _esc(st, text: str) -> str:
    """R1-F4: one escape for every SESSION-written string that
    reaches an attempt note, a finding line or the PR body —
    scrub the run's secrets, then make every control character
    visible (the scope-request precedent: the queue would refuse
    the raw byte at its next load, orphaning whatever was already
    pushed)."""
    return escape_approval_text(scrub_session_text(text, st.egress_secrets))

