"""The F-54 gate-layer registry: the round's validator sequence, one entry
per layer, and the validated names every reader reads it through.

Moved whole from ``factory/orchestrator.py`` (F-55), except that the
validation takes the built-in layers' callables as an argument: they are
defined in the orchestrator, and nothing under ``factory/pipeline/`` imports
it. The orchestrator also puts its three built-in entries into
:data:`GATE_LAYERS` where it defines those callables. This module imports
only from the modules below it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Sequence

from factory.gates import BUILTIN_REPORT_KEYS


@dataclass(frozen=True)
class GateLayer:
    """One validator layer in the round's gate sequence (F-54).

    A layer is a name and a callable over ``(ctx, st)`` — registered by
    appending to :data:`GATE_LAYERS`, never by editing the loop or its
    readers. The callable keeps its own preconditions and returns a
    ``RunResult`` ONLY to end the round (an escalation); ``None`` means
    the sequence goes on.

    A layer reports by writing ``st.reports[name]``: a dict with at
    least ``verdict`` (``pass``/``fail``) and ``findings`` (the finding
    shape the layer reports already carry). That one write is what
    every reader keys off — the round's verdict, the numbered findings,
    the next round's fix prompt, the stored report, the attempt record
    and the PR body. A layer that wrote no report blocks a pass exactly
    the way a missing L2 report does; a layer that raises ends the
    round through the driver's error path like any gate crash.
    """

    name: str
    # The callable takes the round's context and state and returns the
    # orchestrator's RunResult only to end the round; none of the three
    # can be named from here, this package sitting below the orchestrator.
    run: Callable[[Any, Any], Any]


# The round's validator sequence, in run order (F-54). Module-level and
# read at call time: a test (or F-14/F-15) registers a layer by editing
# this list, and the loop, the verdict and every reader follow. Empty as
# written: the orchestrator puts its three built-in entries in where it
# defines their callables.
GATE_LAYERS: "list[GateLayer]" = []


def _validated_gate_layers(builtin_runs: "Sequence[Callable]") -> "list[GateLayer]":
    """F-54 round 2 (nit 2): :data:`GATE_LAYERS` validated before any
    reader uses it — a duplicate name would silently overwrite another
    layer's report (one ``st.reports[name]`` write clobbering the
    other's), and a reserved report key (the shared
    ``BUILTIN_REPORT_KEYS`` — "L2-delta" beside the built-ins' own
    names) would be filtered out of the PR body and the lifecycle
    reads while still deciding the round. The built-ins' own entries
    are exempt: their names ARE the built-in report keys. Fail-closed
    at the first read — a bad registration refuses the round, never
    renders half-read.

    Args:
        builtin_runs: the built-in layers' callables, passed by the
            caller that owns them (the orchestrator) and compared by
            identity, as this module's own tuple was before the registry
            moved. Nothing under ``factory/pipeline/`` imports the
            orchestrator to find them, and there is no default: handed
            anything but the real three, the built-ins' own entries
            read as collisions.
    """
    problems: list[str] = []
    seen: set[str] = set()
    for layer in GATE_LAYERS:
        if layer.run not in builtin_runs \
                and layer.name in BUILTIN_REPORT_KEYS:
            problems.append(
                f"{layer.name!r} collides with a built-in report key")
        if layer.name in seen:
            problems.append(f"{layer.name!r} registered twice")
        seen.add(layer.name)
    if problems:
        raise ValueError(
            "GATE_LAYERS is invalid: " + "; ".join(problems)
            + " — one layer's report write would silently overwrite "
            "another's")
    return list(GATE_LAYERS)


def gate_layer_names(builtin_runs: "Sequence[Callable]") -> "list[str]":
    """The registered gate layers' names, in sequence order (F-54) —
    the order the round runs them in and every reader reads them in.
    Read at call time, off :data:`GATE_LAYERS` (validated: unique
    names, no reserved report keys), so a registered layer is what the
    readers see without any code change.

    Args:
        builtin_runs: the built-in layers' callables, handed to the
            validation (:func:`_validated_gate_layers`).
    """
    return [layer.name for layer in _validated_gate_layers(builtin_runs)]


def _unrun_layer_refusal(path_name: str) -> "str | None":
    """F-54 review round 1 (A-1): the note that refuses a gate-runner
    path which runs the built-ins directly — the stale-base
    re-validation and the owner's accept round — while any layer beyond
    the built-in L0/L1/L2 is registered. They hold no ``_RunState`` to
    thread a layer through, and silently skipping one is exactly the
    decorative seam this WO exists to close: a PR re-validated on a
    moved base, or accepted through ``factory recover --accept``,
    would publish without the registered layer ever running. None when
    only the built-ins are registered (today, always); F-14/F-15 lift
    the refusal by teaching their paths when they register."""
    unbuilt = [layer.name for layer in GATE_LAYERS
               if layer.name not in ("L0", "L1", "L2")]
    if not unbuilt:
        return None
    return ("registered gate layer " + ", ".join(unbuilt)
            + " is not run on the " + path_name
            + " — run the task through a normal round")
