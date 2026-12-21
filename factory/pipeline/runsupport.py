"""Run support the orchestrator's code shares: a trace sink for a gate run outside any attempt.

F-55 S2d, slice B: created with the share the accept round needs, `_sweep_trace_sink`; the
orchestrator imports it from here.
F-55 S2d-1: `_ci_finding_lines`, `_slice_id_of`, `_ci_bad_names`, `_forget_wip`, the constant
`_CI_GREEN_DETAILS` and the CI clock seams `ci_clock` and `ci_sleep` joined with the sweep.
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
