"""Progress-log telemetry: one entry appended, never control flow.

Moved whole from ``factory/orchestrator.py`` (F-55).
"""

from __future__ import annotations

import sys

from factory.progress import ProgressLog


def _progress_best_effort(log: ProgressLog, entry: dict, task_id: str) -> None:
    """Append one progress-log entry as telemetry, never control flow
    (F-45 AC-2/AC-4, M-6).

    The queue and the attempt records are the state machine; the progress
    log is the human-facing projection of them (the same rule
    :func:`_log_vents` already applies to vents). An append that fails —
    a full disk (OSError) or a rewritten/corrupt hash chain
    (ProgressLogError, an anticipated class) — costs one log line, which
    is reported on stderr, never the transition it sits next to: before
    F-45, a failing append in ``_sweep_escalation`` left the task in
    ``in_review`` with its attempt recorded, and every later run
    re-validated, failed at the same append and crashed again — an
    unbudgeted, self-perpetuating wedge (the escalation's note and
    findings live on in the attempt record and the stored validator
    report, so the projection is reconstructable).
    """
    try:
        log.append(entry)
    except Exception as exc:  # noqa: BLE001 — telemetry must not crash a run
        print(
            f"factory: {task_id} progress log entry not written "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
