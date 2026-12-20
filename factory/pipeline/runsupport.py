"""Run support the orchestrator's code shares: a trace sink for a gate run outside any attempt.

F-55 S2d, slice B: created with the share the accept round needs, `_sweep_trace_sink`; the
orchestrator imports it from here. A leaf: it imports no module of the S2d groups, and never
the orchestrator.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from factory.provider import run_secrets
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
