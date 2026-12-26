"""The gate sandbox, the run clone's readiness, run reclamation, and the
factory's commit identity.

Moved whole from ``factory/orchestrator.py`` (F-55, S2b), except for one line:
:func:`_ready_clone` calls ``factory.gates.git`` itself for its dirt check,
which is all the orchestrator's ``_git_out`` did for it. This module imports
only from the modules below it, never from the orchestrator. The two identity
names are imported back by the orchestrator for its own readers.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from factory.gates import CommandResult
from factory.gates import git as hardened_git
from factory.provider import resolve_provider
from factory.runs import RUN_ID_RE, RunDir, RunError, cleanup_run, project_component
from factory.sandbox import (
    build_settings,
    default_toolchain,
    escapee_event,
    profile_toolchain,
    run_sandboxed,
    write_settings,
)
from factory.state import RunInProgressError, TaskQueue
from factory.trace import prune_traces

# F-73: the factory's commit identity — one source for the -c arguments the
# parent commits with (the orchestrator's ``_IDENTITY``, which imports these
# back), the repo-local config the run clone gets before any session
# (_set_clone_identity) and the identity every published commit is checked
# against (the orchestrator's ``_foreign_identities``).
_IDENTITY_NAME = "Software Factory"
_IDENTITY_EMAIL = "factory@localhost"

# ------------------------------------------------------------ the sandbox --


def _create_gate_venv(run_dir: Path) -> Path:
    """Create ``<run_dir>/.venv`` from the orchestrator's base interpreter.

    Gate commands (setup, lint, test) must resolve ``pip``/``python``
    inside the run clone, never an ambient environment: run
    20261029T145356Z-b1875d's setup resolved the owner's terminal venv,
    "satisfied" its requirements from the main checkout's site-packages,
    tried to uninstall its ``bin/factory`` until the sandbox blocked it,
    and the failed setup skipped every remaining gate. The venv uses the
    PEP 405 shape ``runs._relocate_venv`` expects of a run-local venv
    (``pyvenv.cfg`` at the root, ``bin/`` beside it) — created in place,
    so no cache relocation applies — and from ``sys._base_executable``
    (the interpreter behind the orchestrator's own venv, if any), so a
    venv-of-venv never chains through the owner's checkout.

    The venv is anchored in ``.git/info/exclude`` (idempotently — one
    ``/.venv/`` line however often creation re-runs): the gates diff
    refs, but they run commands on the checkout, and L0 refuses a tree
    that isn't exactly ``head_ref`` — an untracked ``.venv`` would read
    as dirty. ``.git/info`` is sandbox-denyWritten, so the session can't
    undo it (same anchoring ``create_run`` seeds for ``.home``/``.tmp``).

    A ``.venv`` that already exists in the clone is REFUSED (review
    round on #74): an implementer can ``git add -f .venv/…``, and
    ``python -m venv`` over an existing directory keeps its
    site-packages — the gates would run planted code. The refusal fires
    at construction, before a single gate command executes; L0 flags the
    tracked paths one layer below.

    Raises:
        RunError: venv creation failed (no partial dir is kept), or a
            ``.venv`` already exists in the clone (planted environment);
            the run cannot gate hermetically, so it refuses to gate.
    """
    venv = run_dir / ".venv"
    if venv.exists():
        raise RunError(
            f"refusing to create the gate venv: {venv} already exists in "
            "the clone — a committed .venv is planted environment "
            "(git add -f), never factory state; the run is refused before "
            "any gate command executes"
        )
    base = Path(getattr(sys, "_base_executable", sys.executable))
    try:
        proc = subprocess.run(
            [str(base), "-m", "venv", str(venv)],
            capture_output=True, text=True, timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        shutil.rmtree(venv, ignore_errors=True)
        raise RunError(f"gate venv creation in {venv} failed: {exc}") from exc
    if proc.returncode != 0:
        shutil.rmtree(venv, ignore_errors=True)
        raise RunError(
            f"gate venv creation in {venv} failed (exit {proc.returncode}): "
            f"{(proc.stdout + proc.stderr).strip()[:300]}"
        )
    exclude = run_dir / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text().splitlines() if exclude.exists() else []
    if "/.venv/" not in lines:
        with exclude.open("a") as fh:
            fh.write("/.venv/\n")
    return venv


def sandboxed_runner(
    run_dir: Path, settings_path: Path, *, srt_bin_path: Path | None = None,
    on_escapee: "Callable[[dict], None] | None" = None,
    profile: dict | None = None,
):
    """A gate command runner that executes every command under srt.

    The returned callable has :func:`factory.gates.run_command`'s signature
    and refuses to run anywhere but ``run_dir`` — the clean clone the
    settings at ``settings_path`` confine. Every command runs with a
    run-local venv (``<run_dir>/.venv``, :func:`_create_gate_venv`) first
    on PATH and ``VIRTUAL_ENV`` set, so the profile's ``pip install``
    lands in the run — never the owner's venv or a host env.

    ``profile`` (F-40): the project profile, so a listed
    ``sandbox.toolchain`` entry's dir survives the child PATH filter —
    the same list ``gate_settings`` put in the settings at
    ``settings_path`` (one source). None is the pre-F-40 shape.

    ``on_escapee`` (F-47, I-9): where a command whose drain force-closed
    pipes (a process escaped the group and outlived the kill) is
    reported — one :func:`~factory.sandbox.escapee_event` labelled
    ``gate:<name>``, on the normal and the timeout path alike. The run
    passes its trace writer's ``append``; with no sink (a caller that
    owns no trace, e.g. the eval) the event is printed to stderr — never
    silently dropped.
    """
    run_dir = Path(run_dir)
    venv = _create_gate_venv(run_dir)
    toolchain = profile_toolchain(profile) if profile else None

    def report(name: str, outcome, timed_out: bool) -> None:
        streams = getattr(outcome, "force_closed_pipes", ()) or ()
        if not streams:
            return
        event = escapee_event(f"gate:{name}", streams, timed_out=timed_out)
        if on_escapee is not None:
            on_escapee(event)
        else:
            print(f"factory: sandbox escapee — {json.dumps(event)} "
                  f"(run dir {run_dir}; no trace to record it in)",
                  file=sys.stderr)

    def run(name: str, command: str, repo: Path, timeout_sec: int) -> CommandResult:
        if Path(repo).resolve() != run_dir.resolve():
            raise RuntimeError(
                f"sandboxed runner is bound to {run_dir}, refusing to run in {repo}"
            )
        try:
            proc = run_sandboxed(
                ["/bin/sh", "-c", command], run_dir, settings_path,
                timeout=timeout_sec, srt_bin_path=srt_bin_path, venv=venv,
                toolchain=toolchain,
            )
        except subprocess.TimeoutExpired as exc:
            report(name, exc, True)
            # TimeoutExpired is generic; this run is text-mode (str
            # streams) — Any locals keep the tolerant isinstance below
            # meaningful instead of lying about the type (F-51/A-7).
            out_any: Any = exc.output
            err_any: Any = exc.stderr
            output = (out_any or "") + (err_any or "")
            if isinstance(output, bytes):
                output = output.decode(errors="replace")
            return CommandResult(name, command, None, output, timed_out=True)
        report(name, proc, False)
        return CommandResult(name, command, proc.returncode, proc.stdout + proc.stderr)

    return run


def gate_settings(profile: dict, clean: RunDir, factory_root: Path) -> None:
    """srt settings for the gate commands: clones only, no token.

    Written for L0's clean clone and — F-73 — for the run clone's own
    setup pass, the same settings shape either way.

    The model endpoint is on the allowlist only because ``build_settings``
    always adds it; the gate environment carries no credential for it.

    This is the one seat allowed to request local binding when the
    profile opts in (``sandbox.allow_local_binding``, review decision on
    #76): the L0/L1 commands and the stale-base re-validation clone that
    share these settings run the project's fixed test suite — port
    binding is exactly what server tests do. The session seats never get
    it: srt's macOS rules would also hand them outbound connect to every
    host loopback port (see build_settings' docstring).
    """
    settings = build_settings(
        profile, clean.root,
        # F-59: the project's own provider hosts (zai for a self project).
        # The gate env carries no credential, so the entry is inert here -
        # it joins the allowlist only because build_settings always adds
        # the model endpoint.
        model_endpoint=resolve_provider(profile, None).egress_hosts,
        factory_root=factory_root,
        local_binding=bool((profile.get("sandbox") or {}).get("allow_local_binding")),
        # F-40: the profile's own toolchain rides the same settings a
        # session gets — an empty/absent list keeps the default set
        # byte-identical (the profile validated the entries at load).
        toolchain=default_toolchain(extra=profile_toolchain(profile)),
    )
    write_settings(settings, clean.settings_path)


# ------------------------------------------------------------- housekeeping --

_RUN_ID = RUN_ID_RE.pattern


def reclaim_runs(queue: TaskQueue, project: str, factory_root: Path) -> list[Path]:
    """Remove run dirs (and their sandbox files) no live run lease holds.

    One lease guards one queue, and every run dir of the project is
    created while that lease is held. So if the lease is free, no session
    of this project is alive and every run dir under
    ``<factory_root>/runs/<project>/`` is an orphan of a killed or crashed
    run. If the lease is held, nothing is touched.

    Returns:
        The run dirs removed (empty while a run is live).
    """
    factory_root = Path(factory_root)
    # F-62 AC-3: a validated slug before any listing or removal — and
    # the VALIDATED value is what every later join uses (the cleanup
    # target names the same settings path create_run built).
    project = project_component(project)
    runs = factory_root / "runs" / project
    sandbox = factory_root / "sandbox"
    removed: list[Path] = []
    try:
        lease = queue.idle_lease()
        lease.__enter__()
    except RunInProgressError:
        return []
    try:
        if runs.is_dir():
            for run_dir in sorted(p for p in runs.iterdir() if p.is_dir()):
                cleanup_run(RunDir(project, run_dir.name, run_dir,
                                   sandbox / f"{project}-{run_dir.name}.json"))
                removed.append(run_dir)
        if sandbox.is_dir():
            # Every suffix either WO creates hangs off the run's own
            # settings name: -runner/-scratch/-toolkit (F-06/F-09/F-22) and
            # the F-38 fan-out's per-session spellings (-r1.json and its
            # own -runner/-toolkit/-scratch siblings). The run id is
            # unique, so anything past the base name is this run's
            # artifact (the same argument cleanup_run's glob makes).
            stray = re.compile(
                rf"^{re.escape(project)}-{_RUN_ID}\.json(-[\w.-]+)?$"
            )
            for entry in sorted(sandbox.iterdir()):
                if stray.match(entry.name):
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
        # Traces outlive their runs but not the retention window: they
        # hold repo content (PII on some projects), so they are aged out
        # here, under the same lease that says no run can be appending.
        prune_traces(factory_root, project)
    finally:
        lease.__exit__(None, None, None)
    return removed

def verifier_parallel(profile: dict) -> int:
    """F-96 AC-4: the profile's cap on CONCURRENT verifier sessions
    (``verification.parallel``, default 6). The schema guarantees a
    whole number >= 1; this stays total for hand-built profiles (never
    below 1 — a cap of zero would be a refusal to verify, not a cap)."""
    raw = (profile.get("verification") or {}).get("parallel")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return 6
    return raw

def _set_clone_identity(work: RunDir) -> None:
    """F-73 AC-1: the factory's commit identity as repo-local git config.

    Set in EVERY attempt (a prior attempt's session could have unset or
    changed it): a plain ``git commit`` by the session then lands as the
    factory's identity, never as the host's or the repository owner's
    (wo21's c8a8ead — agent work attributed to a human in a public
    repository).
    """
    hardened_git(work.root, "config", "user.name", _IDENTITY_NAME)
    hardened_git(work.root, "config", "user.email", _IDENTITY_EMAIL)
    hardened_git(work.root, "config", "commit.gpgsign", "false")


def _ready_clone(work: RunDir, runner: "Callable | None", command: str | None,
                 timeout_sec: int) -> "str | None":
    """F-73 AC-1: ready the run clone before any session.

    F-110 AC-5: a retry starts CLEAN. A round whose session ended
    non-completed keeps its working tree uncommitted (the orchestrator
    commits only completed sessions' trees), and the next round would
    otherwise judge that dirt as setup's — the BENCH-01 r3 shape: the
    retry escalated ``setup_failed`` with the first attempt's source
    edits in the clone, 0 turns, the paid round lost. reset --hard +
    clean -fd restore the branch's committed state before readying:
    committed work survives on the branch, ignored files (the setup
    venv, the excluded ``.home``/``.tmp``) survive the clean, and only
    the uncommitted leftovers — which no gate ever saw and no later
    round may build on — go.

    The factory identity as repo-local config (every attempt), then the
    profile's ``commands.setup`` through the run clone's own sandboxed
    gate runner — the same runner, sandbox and timeout L0's setup uses,
    so the session starts with the environment the project's commands
    assume instead of spending turns rebuilding it.

    Args:
        runner: The run clone's sandboxed gate runner, or None when the
            profile declares no setup command.
        command: The profile's ``commands.setup``, or None.
        timeout_sec: The per-command cap (the gate timeout).

    Returns:
        None when the clone is ready; the failure text (the setup
        output tail, or the dirty paths git reports) when setup exited
        non-zero or left tracked files modified or untracked files git
        does not ignore — the caller records ``setup_failed`` and
        starts no session.
    """
    _set_clone_identity(work)
    hardened_git(work.root, "reset", "--hard")
    hardened_git(work.root, "clean", "-fd")
    if not command:
        return None
    assert runner is not None  # built with the command, in _run_task
    result = runner("setup", command, work.root, timeout_sec)
    if result.timed_out or result.exit_code != 0:
        state = (f"setup timed out after {timeout_sec}s" if result.timed_out
                 else f"setup failed (exit {result.exit_code})")
        return f"{state}; output tail: {(result.output or '').strip()[-400:]}"
    dirty = hardened_git(work.root, "status", "--porcelain").strip()
    if dirty:
        return ("setup left the clone dirty — tracked files modified or "
                f"untracked files git does not ignore: {dirty[:400]}")
    return None

