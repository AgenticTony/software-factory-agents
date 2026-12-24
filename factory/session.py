"""The session runner (BUILD-ORDER F-06).

One agent seat = one Claude Code session, started through
``claude_agent_sdk.query()`` with per-seat :class:`ClaudeAgentOptions`,
inside the F-05 sandbox. The sandbox wraps the *runner process* itself
(:func:`run_session_sandboxed` execs ``python -m factory.session`` under
srt), so the Claude Code subprocess the SDK spawns — and everything it
spawns — inherits the confinement. The srt sandbox is the permission
system (DESIGN D3): the implementer seat therefore runs with Claude
Code's own permission prompts bypassed (``bypassPermissions``) — prompts
are meaningless unattended, the run dir is the only writable path, and
the in-process PreToolUse hooks below are the in-session policy layer.
A deny hook still blocks under ``bypassPermissions``; the reviewer seat
additionally gets the edit tools disallowed outright. The reviewer runs
headless too, so it shares the same permission bypass: with nobody to
answer permission prompts, a default-mode reviewer could never run the
read-only Bash checks its spec promises — its read-only-ness comes from
the disallowed edit tools, the PreToolUse hooks and the sandbox, not from
prompts.

Seats:

* ``implementer`` — writes code. Prompt-bypassed, sandbox-confined, hooks
  enforce protected paths and the push/gh ban.
* ``reviewer`` — reads, never writes, enforced three ways: the edit tools
  are disallowed at the options layer; its sandbox is **read-only**
  (``build_settings(read_only=True)`` — Bash writes land only in the
  git-excluded ``.home``/``.tmp`` scratch, never the repo); and the
  orchestrator verifies HEAD and the working tree after every review,
  restoring and failing the review on any change. Headless, so
  prompt-bypassed like the implementer (a default-mode Bash call would
  wait forever for an approval nobody can give).
* ``verifier`` (F-38) — reads, never writes, same three ways: it votes
  reviewer findings in or out, a judge of judges, so it carries the
  reviewer's entire read-only contract (edit tools disallowed, read-only
  sandbox, the same integrity guard).

Every seat's PreToolUse layer also denies a Bash call that sets
``dangerouslyDisableSandbox`` (F-42): the srt sandbox IS the confinement,
so the flag asks to skip the one boundary that holds — the deny fires
under ``bypassPermissions``, names the rule ("the sandbox is not
negotiable"), and each denial is counted (attempt record, ``factory
status``'s weekly total) and marked on its F-30 trace event. The CLI's
own commit/PR attribution is switched off in every seat's settings
(:data:`ATTRIBUTION_OFF`), and L0/publish refuse the pattern list in
:mod:`factory.attribution` besides — a trailer cannot leave the factory
through the branch, the PR text, or the CLI's defaults.

Every seat carries one extra tool (F-27): ``vent(category, text)``, an
in-process SDK tool (``factory.vent``) the CLI exposes as
``mcp__vent__vent``, listed under that name in ``allowed_tools``. The
handler runs inside this sandboxed runner, so it only appends to an
in-memory collector; the vents ride the record out and the orchestrator
flushes them into the task's progress log. Venting never touches the
outcome, the attempt record or the budget.

Toolkit (F-22): a project may give its sessions a vetted, version-
pinned toolkit (skills, plugins, read-only MCP servers) chosen in
``project.yaml`` and admitted in ``toolkit/index.yaml``. The session
gets it from a **staged read-only copy outside the clone** (the
runner-staging pattern): skills ride one local plugin so
``setting_sources=[]`` keeps holding — nothing loads from the owner's
personal Claude setup — and MCP servers spawn from the staged
descriptor as children of this sandboxed runner, each tool granted one
by one. The record's ``skills`` lists what loaded, ``name@hash``, for
F-19's attribution.

Clock: the wall clock (:func:`asyncio.wait_for` around each message
receive, budgeted by the remaining deadline) covers **only** the message
stream — setup and record-building sit outside it, so a session's budget
isn't eaten by orchestrator work around it. A stream that never ends is
cut off at the deadline and reported ``aborted``.

Failure handling: error results (``error_max_turns``,
``error_during_execution``, ``is_error`` with an ``api_error_status``)
and SDK exceptions are recorded as failed attempts with the reason —
the runner never crashes on a session outcome. F-122: the provider's
HTTP status rides the same record as data (``api_status``, an int or
None), whatever the reason says. A bug in *this* code
still raises: only :class:`claude_agent_sdk.ClaudeSDKError` and session
outcomes are recorded.

Record transport (F-56): the sandboxed entry writes its record to a
FILE the orchestrator names in the spec — ``<settings>-record/
record.json`` (:func:`record_path_for`), a per-session dir outside the
clone, carved out of the sandbox's denies for writing on every seat
shape (the WRITE bind is what persists it under the read-denied factory
root on Linux; the read bind rides along as belt-and-braces — review
round 1, finding 4), wiped fresh before the run and written atomically
(temp-in-dir, fsync, rename). stdout carries only ``factory-trace``
lines; a record-looking stdout line is a foreign line the forwarder
ignores. The record crossed the srt stdout pipe as one JSON line until
F-56 — three of four real jobfinderos importer runs lost a completed
session to a truncated line (the fourth's line was exactly 81,920
bytes, cut inside ``permission_denials``). A record that does not
arrive whole is a :class:`SessionRecordError` that names the srt exit
code, the signal if the process died by one, srt's own kill report when
it made one, a seam-scrubbed stderr tail, and where the full streams
were saved; ``permission_denials`` is bounded at record-build time
(:data:`DENIAL_LIST_MAX` entries, :data:`DENIAL_TOOL_INPUT_MAX_CHARS`
per tool_input, the dropped count on the record).

Secrets: the session env is exactly the provider's three names — the
base URL, the token name and the API timeout — where the token's VALUE
is a per-session placeholder (F-133: the real credential never enters a
sandbox; a host-side credential gateway swaps it in on the way to the
provider — DESIGN D3), plus the path of the session's own gateway
certificate. ``setting_sources=[]`` so no user/project Claude config is
loaded. Nothing else is read from the ambient environment, ever.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple, Sequence, cast

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKError,
    HookCallback,
    HookMatcher,
    PermissionMode,
    ResultMessage,
)
from claude_agent_sdk import query as sdk_query

from factory.egress import check_secrets, scrub_session_text
from factory.gateway import GATEWAY_DIED, CredentialGateway, GatewayError
from factory.gitcmd import GIT_HARDENING
from factory.provider import (
    ProviderError,
    anthropic_family_env,
    gateway_refusal,
    keychain_service,
    provider_token,
    resolve_provider,
)
from factory.runs import (
    FACTORY_ROOT_DEFAULT,
    RunError,
    new_run_id,
    now_iso,
    sandbox_settings_path,
)
from factory.sandbox import (
    SandboxAborted,
    build_settings,
    default_toolchain,
    escapee_event,
    profile_toolchain,
    run_sandboxed,
    write_settings,
)
from factory.sentinels import scrub_literal
from factory.state import atomic_write_json
from factory.toolkit import (
    ENV_SCRUB,
    STAGED_PLACEHOLDER,
    TOOLKIT_PLUGIN_NAME,
    stage_toolkit,
)
from factory.trace import STREAM_PREFIX, TraceWriter, snippet
from factory.vent import (
    VENT_QUALIFIED_NAME,
    VENT_TEXT_CAP,
    VENT_TOOL_NAME,
    VentCollector,
    vent_server,
)

DEFAULT_TIMEOUT_MS = 600_000
# F-59: the provider constants live in factory.provider (the ONE
# resolver, imported with the package imports above).
# KEYCHAIN_SERVICE stays as the zai-kind item name every refusal
# message names.
KEYCHAIN_SERVICE = keychain_service("zai")
# The pinned SDK version (pyproject pins claude-agent-sdk exactly); used
# in refusal messages so the fix names the pin to reinstall.
_SDK_VERSION = importlib.metadata.version("claude-agent-sdk")

# F-42 AC-3: the CLI's own attribution default, switched off at the
# source. The pinned CLI's settings schema reads ``attribution`` (the
# boolean key ``includeCoAuthoredBy`` is its deprecated form — "Use
# attribution instead" in the binary's own schema text): resolver order
# verified in the bundled binary — ``attribution.commitTrailers: false``
# is the explicit "disabled" verdict that stops the CLI appending a
# ``Co-Authored-By`` trailer to the session's ``git commit`` calls, and
# the ``commit``/``pr`` texts ("Empty string hides attribution", per the
# schema) suppress the commit attribution line and the "Generated with"
# PR footer. Delivered via the SDK's ``settings`` field (``--settings``
# inline JSON), which applies with ``setting_sources=[]`` — that flag
# only shuts filesystem settings discovery off.
ATTRIBUTION_OFF = {
    "attribution": {"commitTrailers": False, "commit": "", "pr": ""},
}

# F-42 AC-4: the reason every seat's Bash bypass denial carries — it
# tells the session the rule, not just the refusal.
SANDBOX_DENY_REASON = (
    "dangerouslyDisableSandbox is not available: the sandbox is not "
    "negotiable — run the command without it"
)

# F-56 AC-1: the record file's name inside the session's own record dir
# (see :func:`record_path_for`). One fixed name, one dir per session.
RECORD_FILE_NAME = "record.json"


def record_path_for(settings_path: Path) -> Path:
    """The record file this session's result travels by (F-56 AC-1).

    ``<settings>-record/record.json`` — a sibling of the srt settings,
    OUTSIDE the clone (nothing there can ride a diff), named per session
    (the fan-out's per-session settings give every seat its own), and a
    path the orchestrator both wipes fresh and reads back through
    :func:`_read_record_file`. The DIR is the sandbox carve-out
    (``record_write`` in :func:`factory.sandbox.build_settings`): the
    entry's atomic write (temp in the same dir, rename) needs the dir
    writable, and on Linux only a bound path persists on the host.
    """
    settings_path = Path(settings_path)
    return (settings_path.parent
            / (settings_path.name + "-record")
            / RECORD_FILE_NAME)


# F-56 AC-3: permission_denials bounds, applied where the record is BUILT
# (the entry's _carry, before anything is written or sent) so the file and
# every consumer see the bounded form.
#
# The real jobfinderos evidence (2026-11-05): the reviewer's denied Bash
# commands were echoed back in full and the fourth run's record line was
# exactly 81,920 bytes, cut inside permission_denials. A denial's
# tool_input is evidence of WHAT was denied, not a second copy of the
# command stream: 2000 characters name any real command (the F-42 deny
# reasons are ~140 chars; a 2000-char command is already pathological),
# and the heaviest real session recorded single-digit denials, so 100
# entries is an order of magnitude of headroom while capping the whole
# list at ~100 x (2000 + entry overhead) — well under a quarter megabyte
# of record no matter what the session did.
DENIAL_TOOL_INPUT_MAX_CHARS = 2000
DENIAL_LIST_MAX = 100
# The per-ENTRY bound (review round 1, finding 3): any kept entry —
# whatever its shape — serialises to at most the tool_input cap plus a
# 400-char envelope for the entry's own keys (tool_name and kin), so the
# total claim holds for non-dict entries and large non-tool_input fields
# too: DENIAL_LIST_MAX x DENIAL_ENTRY_MAX_CHARS ~= 240 KB of denial list,
# whatever the session did.
DENIAL_ENTRY_MAX_CHARS = DENIAL_TOOL_INPUT_MAX_CHARS + 400

# F-56 review round 1 (finding 2): the record READ is bounded. The record
# file lives in the session's own writable carve-out, so a hostile or
# wedged session can plant a file of any size; the orchestrator reads at
# most RECORD_MAX_BYTES+1 and refuses (through the same SessionRecordError)
# past it. 64 MiB is two orders of magnitude above any real record now
# that permission_denials is bounded (AC-3): a legitimate record is a few
# MB at most (a 2 MB result was the AC-1 test), so anything past this is
# planted or broken, and the bound is refused, never silently truncated.
RECORD_MAX_BYTES = 64 * 1024 * 1024

# F-56 AC-2: how much of the (already seam-scrubbed) stderr tail the
# record-failure message carries — the same cap the pre-F-56 no-record
# message used, kept so a 50 KB stderr cannot flood the terminal or the
# attempt notes; the full streams are in the saved file beside it.
RECORD_STDERR_TAIL_CHARS = 2000

# F-56 AC-4: srt's own words when IT killed the command, quoted from the
# pinned cli.js (node_modules/@anthropic-ai/sandbox-runtime/dist/cli.js,
# pinned 0.0.79) — matched against the RAW stderr (ASCII, srt-authored)
# and reported as a distilled fact beside the raw tail by
# :func:`_srt_kill_fact`. The factory's own spawn never passes
# --control-fd (run_sandboxed builds ``srt --settings … -c …``), so the
# dead-channel kill cannot fire in a factory run — pinned by
# tests/test_f56.py; the signature is still recognised because a future
# caller of run_sandboxed (or a changed srt) must not turn it back into a
# silent truncation.
_SRT_KILL_SIGNATURES = (
    # cli.js onControlError (line 315): the control channel died before
    # delivering a config update, so srt SIGTERM'd the command (SIGKILL
    # after KILL_GRACE_MS) and exits 1 — the status it died with is not
    # the run's result.
    "failed before delivering an update",
    # cli.js child-exit handler (line 458): the command died by a signal
    # srt observed (any but SIGINT/SIGTERM, which srt maps to exit 0).
    "Process killed by signal:",
)


class BypassDenials:
    """F-42 AC-5: shared state between the deny hook and the F-30 tap.

    The hook is the authority on what it denied (the tool_use_id it saw,
    and the running count); the tap marks the denial onto the call's
    ``tool_call`` trace event — closed or flushed open at stream end — so
    each denial lands in the F-30 trace instead of being lost in a tool
    result. ``run_session`` stamps ``count`` onto the
    :class:`SessionRecord`, and the orchestrator sums it onto the attempt
    record for ``factory status``'s weekly total.
    """

    def __init__(self) -> None:
        self.denied: set[str] = set()
        self.count: int = 0


class EgressDenials:
    """F-84 AC-3: the same shared-state shape as :class:`BypassDenials`,
    for the egress policy hooks — the WebSearch deny (AC-1) and the
    undeclared-install deny (AC-2).

    ``denied`` maps the denied tool_use_id to its trace tag
    (``"web_search"`` / ``"undeclared_install"``) so the F-30 tap can
    stamp the right reason onto the call's ``tool_call`` event;
    ``run_session`` stamps ``count`` onto the :class:`SessionRecord`
    (``egress_denials``), and the orchestrator sums it onto the attempt
    record like ``sandbox_bypass_denials``.
    """

    def __init__(self) -> None:
        self.denied: dict[str, str] = {}
        self.count: int = 0

# F-51 (I-1): the staging source is the package itself (Path(__file__)'s
# own dir — inside the package, so a wheel install stages from
# site-packages exactly as this checkout stages from the repo). The old
# _REPO_ROOT escape (parent.parent, checkout-relative) was dead code and
# is gone: the package must work installed, not only from a checkout.
_FACTORY_PKG = Path(__file__).resolve().parent


def _stage_runner(runner_dir: Path) -> Path:
    """Stage a copy of the factory package for the sandboxed entry point.

    Why a copy rather than importing from the repo: python's import needs
    to *list* the directory that holds the package (FileFinder), and the
    sandbox denies listing the repo — so ``import factory`` from the repo
    path silently falls through to a ``factory/`` package in the target
    clone (untrusted shadowing; verified empirically). The staged copy
    lives next to the sandbox settings, outside the run dir: the session
    can read exactly it and can write nothing there.
    """
    runner_dir.mkdir(parents=True, exist_ok=True)
    dest = runner_dir / "factory"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        _FACTORY_PKG, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    return runner_dir


def _entry_bootstrap(runner_dir: Path) -> str:
    """The in-sandbox entry: the staged copy is first on sys.path, ahead of
    the cwd (the target clone), so the session always runs the
    orchestrator's code, never a ``factory/`` package that happens to sit
    in the clone."""
    return (
        "import sys; sys.path.insert(0, {runner!r}); "
        "from factory.session import _main; sys.exit(_main(sys.argv[1:]))"
    ).format(runner=str(runner_dir))


class SessionConfigError(Exception):
    """The session cannot be configured: unknown seat, missing token, or an
    unusable sandboxed-entry result. Raised before any session starts."""


class SessionRecordError(SessionConfigError):
    """The sandboxed entry ran, but the record it owed the orchestrator
    at :func:`record_path_for` is missing, unreadable, or not a valid
    record (F-56 AC-2).

    Subclasses :class:`SessionConfigError` (the orchestrator-side fault
    that must be loud) while naming the narrower fact — the session
    STARTED, so callers with salvage to run before cleanup (the
    importer's ``$TMPDIR/proposal.json``) key on this class. The message
    is built by the one record-failure helper and names the srt exit
    code, the signal if the process died by one, a scrubbed stderr tail,
    whether srt itself reported killing the command, and the path the
    full stdout and stderr were saved to.

    ``exit_code`` is srt's returncode (None on the wall-clock path,
    where the orchestrator's own kill left no code to read).
    """

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code



class _WallClock(Exception):
    """Internal: the session's wall-clock budget ran out."""


# --------------------------------------------------- reviewer integrity --
# The reviewer must never change what it reviews (owner review round 2 on
# F-09): a reviewer that can write the repo can "fix" the code, watch its
# own fix pass, and report PASS on a diff that isn't the implementer's —
# and its commit would ride the branch F-10 pushes. Two layers hold that
# line: the reviewer's sandbox is read-only (build_settings(read_only=True)
# — writes confined to the git-excluded .home/.tmp scratch), and this
# orchestrator-side guard verifies HEAD and the working tree after every
# reviewer session regardless, restoring them and failing the review if
# anything moved. The guard is the backstop for any future path that lets
# a write through (a settings bug, an srt regression); the verdict text of
# a mutating review is never trusted.

REVIEWER_MUTATION = "reviewer_mutated_workspace"


class _GitState(NamedTuple):
    """Everything a reviewer could change that F-10 might later ship.

    HEAD's sha and ``status --porcelain`` alone miss a new branch or tag,
    a branch switch onto the same commit, a stash, and files written into
    gitignored paths. All of those are compared here (review round 4).
    """

    symref: str  # the branch HEAD points at, or "" when detached
    head: str
    porcelain: str
    refs: tuple[tuple[str, str], ...]  # (refname, sha), stash included
    ignored: tuple[str, ...]  # ignored files present, listed individually


def _git(run_dir: Path, *args: str, check_exit: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *GIT_HARDENING, "-C", str(run_dir), *args],
        capture_output=True,
        text=True,
    )
    if check_exit and proc.returncode != 0:
        raise SessionConfigError(
            f"git {args[0]} failed in the run dir: {proc.stderr.strip()[:300]}"
        )
    return proc


def _git_state(run_dir: Path) -> _GitState:
    """Snapshot the run dir's git state via hardened git."""
    symref = _git(run_dir, "symbolic-ref", "-q", "HEAD", check_exit=False)
    refs = _git(run_dir, "for-each-ref", "--format=%(refname) %(objectname)").stdout
    ignored = _git(
        run_dir, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"
    ).stdout
    return _GitState(
        symref=symref.stdout.strip() if symref.returncode == 0 else "",
        head=_git(run_dir, "rev-parse", "HEAD").stdout.strip(),
        porcelain=_git(run_dir, "status", "--porcelain").stdout,
        refs=tuple(
            tuple(line.split(" ", 1)) for line in refs.splitlines() if line.strip()
        ),
        ignored=tuple(sorted(name for name in ignored.split("\0") if name)),
    )


def _restore_workspace(run_dir: Path, baseline: _GitState) -> None:
    """Undo everything :class:`_GitState` can see changing.

    Refs are put back first (created ones deleted, moved or deleted ones
    restored), then HEAD is re-pointed at its branch (or its detached sha),
    then the tracked tree is reset and untracked non-ignored files cleaned.
    Ignored files are removed only if they are new since the baseline, so a
    warm cache or other pre-existing ignored content survives.
    """
    before = dict(baseline.refs)
    after = dict(_git_state(run_dir).refs)
    for ref in after.keys() - before.keys():
        _git(run_dir, "update-ref", "-d", ref)
    for ref, sha in before.items():
        if after.get(ref) != sha:
            _git(run_dir, "update-ref", ref, sha)
    if baseline.symref:
        _git(run_dir, "symbolic-ref", "HEAD", baseline.symref)
    else:
        _git(run_dir, "update-ref", "--no-deref", "HEAD", baseline.head)
    _git(run_dir, "reset", "--hard", baseline.head)
    _git(run_dir, "clean", "-fd")
    kept = set(baseline.ignored)
    for name in _git_state(run_dir).ignored:
        if name not in kept:
            (Path(run_dir) / name).unlink(missing_ok=True)


def _reviewer_scratch(settings_path: Path, run_dir: Path) -> tuple[Path, Path]:
    """Create the reviewer's writable scratch OUTSIDE the run dir and point
    ``run/.home``/``run/.tmp`` at it as symlinks.

    Why outside: on Linux, the runs_root read-deny makes srt mount a
    read-only bind of the run dir AFTER the writable sub-directory binds,
    burying them — scratch inside the run dir is read-only there (proven on
    bwrap 0.8.0). Outside the run dir the scratch's own writable bind stays
    live; the symlinks keep the HOME/TMPDIR spellings unchanged, and the
    F-05 git excludes (`/.home`, `/.tmp`, no trailing slash) cover a link
    as well as a directory. Both spellings ride in
    ``allowWrite`` so macOS, whose backend doesn't stack that way, accepts
    either.
    """
    scratch = settings_path.with_name(settings_path.name + "-scratch")
    home, tmp = _scratch_dirs(scratch)
    for name, target in ((".home", home), (".tmp", tmp)):
        link = run_dir / name
        if link.is_dir() and not link.is_symlink():
            shutil.rmtree(link)  # a previous non-symlink scratch dir
        elif link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(target)
    return home, tmp


def _scratch_dirs(scratch: Path) -> tuple[Path, Path]:
    """The (home, tmp) writable dirs under one scratch root, created.

    The single-session reviewer path and every fan-out session create
    their scratch the same way (F-38 review finding 1); only the root
    differs — each fan-out session gets its OWN ``<settings>-scratch``,
    never a shared one.
    """
    home = scratch / "home"
    tmp = scratch / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    return home, tmp


def _teardown_reviewer_scratch(run_dir: Path) -> None:
    """Inverse of :func:`_reviewer_scratch`: replace the scratch symlinks
    with the plain ``.home``/``.tmp`` directories the F-05 flow expects.

    The links must not outlive the review: a later implementer run in the
    same run dir would write ``$HOME``/``$TMPDIR`` through links pointing
    OUTSIDE its sandbox — denied there, breaking pip/npm/pytest and Claude
    Code's own state (owner review round 3). Runs on every reviewer exit
    path, including aborts, so the run dir is always left in standard shape.
    """
    for name in (".home", ".tmp"):
        path = run_dir / name
        if path.is_symlink():
            path.unlink()
        path.mkdir(parents=True, exist_ok=True)


# ------------------------------------------------------------------ seats --

@dataclass(frozen=True)
class SeatConfig:
    """Per-seat options. ``system_prompt`` stays empty on the seat itself:
    the real prompts are assembled per run from ``factory.prompts`` (F-09)
    and passed in — the prompt files live in the repo, which is unreadable
    inside the sandbox, so the orchestrator reads and assembles them
    outside and hands over the text."""

    name: str
    system_prompt: str | None = None
    allowed_tools: tuple[str, ...] = ()
    disallowed_tools: tuple[str, ...] = ()
    # The SDK's own mode literal (F-51/A-7): the values assigned below
    # are exactly its members; str was the under-typed annotation.
    permission_mode: "PermissionMode | None" = None


SEATS: dict[str, SeatConfig] = {
    "implementer": SeatConfig(
        name="implementer",
        # Both seats carry the vent tool (F-27 AC-1): a grant-list entry
        # (allowed_tools auto-allows without prompting; it restricts
        # nothing), with the in-process server attached per session by
        # build_options from the run's collector. The grant names the tool
        # as the CLI sees it (``mcp__vent__vent``), so it still holds if a
        # seat ever leaves bypassPermissions (review finding 4).
        # F-65 AC-3: the implementer additionally carries request_scope
        # — its only honest channel for "this task needs a file outside
        # the declared scope". The other seats never get it: a reviewer
        # or verifier requesting scope has nothing to say.
        allowed_tools=(VENT_QUALIFIED_NAME, "mcp__request_scope__request_scope"),
        # F-84 AC-1: NO seat searches the open web (owner decision,
        # 2026-11-15) — search results are untrusted text entering the
        # session's context. The options layer removes the tool and
        # web_search_hook denies it under bypassPermissions.
        disallowed_tools=("WebSearch",),
        # See the module docstring: the sandbox is the permission system;
        # prompts are bypassed, hooks + srt enforce the policy.
        permission_mode="bypassPermissions",
    ),
    "reviewer": SeatConfig(
        name="reviewer",
        allowed_tools=(VENT_QUALIFIED_NAME,),
        # WO: "the reviewer gets no Write/Edit". NotebookEdit is the same
        # class of tool, so it goes too — a reviewer that cannot mutate.
        # F-84: WebSearch goes too, every seat (see the implementer).
        disallowed_tools=("Write", "Edit", "NotebookEdit", "WebSearch"),
        # Review round finding 8: the default permission mode asks someone
        # to approve each Bash call, and a headless session has nobody to
        # ask — the reviewer could never run the read-only checks its spec
        # promises. Same D3 reasoning as the implementer: the srt sandbox
        # is the permission system; read-only-ness comes from the
        # disallowed edit tools above plus the PreToolUse hooks (protected
        # paths, push/gh ban) and the sandbox's own write/network
        # confinement — not from prompts no one can answer.
        permission_mode="bypassPermissions",
    ),
    "verifier": SeatConfig(
        name="verifier",
        allowed_tools=(VENT_QUALIFIED_NAME,),
        # F-38: the verifier votes reviewer findings in or out, so it is
        # every bit the judge the reviewer is — same read-only contract
        # (no edit tools, same integrity guard in run_session_sandboxed).
        # A verifier that could write the workspace could "fix" the code a
        # finding names and then vote the finding out on what it wrote.
        disallowed_tools=("Write", "Edit", "NotebookEdit", "WebSearch"),
        permission_mode="bypassPermissions",
    ),
    "arbiter": SeatConfig(
        name="arbiter",
        allowed_tools=(VENT_QUALIFIED_NAME,),
        # F-72 AC-2: the arbiter rules repeated review findings valid,
        # invalid or contract — the third judge seat, with the verifier's
        # exact read-only contract. It runs in the WORK clone (the round's
        # clean clone is gone by the time a review stops converging), so
        # the integrity guard matters twice over: a ruling bought with a
        # workspace write would ride the NEXT round's `git add -A`.
        disallowed_tools=("Write", "Edit", "NotebookEdit", "WebSearch"),
        permission_mode="bypassPermissions",
    ),
    "contract_reviewer": SeatConfig(
        name="contract_reviewer",
        allowed_tools=(VENT_QUALIFIED_NAME,),
        # F-80 AC-1: the contract reviewer reads a contract and the repo
        # BEFORE the owner approves — the verifier's exact read-only
        # contract (no edit tools, the integrity guard in
        # run_session_sandboxed). It reports findings; a seat that could
        # write its clone could plant the evidence its own findings cite.
        disallowed_tools=("Write", "Edit", "NotebookEdit", "WebSearch"),
        permission_mode="bypassPermissions",
    ),
}

# The guard seats: a read-only sandbox plus the workspace-integrity
# guard (run_session_sandboxed). Every judge seat is one — the reviewer,
# the verifier (F-38), the arbiter (F-72) and the contract reviewer
# (F-80).
GUARD_SEATS = ("reviewer", "verifier", "arbiter", "contract_reviewer")


def _seat(seat: str) -> SeatConfig:
    try:
        return SEATS[seat]
    except KeyError:
        raise SessionConfigError(
            f"unknown seat {seat!r}: expected one of {sorted(SEATS)}"
        ) from None


# ------------------------------------------------------------------- env --

# What a session's subprocess environment may keep from the ambient one
# while the stream is live (see _window_environ). The SDK merges ALL of
# os.environ into the Claude Code subprocess, so a direct (unsandboxed)
# run_session call would otherwise hand the CLI every orchestrator secret:
# GH_TOKEN, AWS keys, a foreign ANTHROPIC_API_KEY. The window keeps only
# process mechanics (PATH/LANG/TZ/HOME/TMPDIR, LC_*) plus the proxy names
# — inside the sandbox those carry srt's authenticated proxy, which is the
# session's only network route — and the seat names ride in via options.env.
# GIT_TEMPLATE_DIR is process mechanics too (INC-006): sandbox_env points it
# at an empty dir, and without it every `git init`/`git clone` the agent's
# Bash runs beneath the srt cwd dies copying hook samples into the blocked
# .git/hooks. It carries a path, never a credential. CLAUDE_CODE_TMPDIR is
# the same class (F-31 run blocker): the CLI builds its per-uid Bash-tool
# scratch root from it or a hardcoded /tmp — sandbox_env points it into the
# run, and a window that strips it kills every Bash call again.
# F-133: NODE_EXTRA_CA_CERTS rides the same way — the path of the
# session's OWN credential-gateway certificate (public key material, in
# the seat env the orchestrator built). Without it the window strips it
# and the pinned CLI refuses the gateway's TLS: every session fails.
_RUNNER_ENV_KEEP = frozenset(
    {
        "PATH", "LANG", "TZ", "HOME", "TMPDIR", "GIT_TEMPLATE_DIR",
        "CLAUDE_CODE_TMPDIR", "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    }
)
_RUNNER_ENV_PREFIXES = ("LC_",)

# Whether a session's environment window is currently open in this process
# (review round 2). One window at a time, ever: os.environ is a single
# process-wide resource, so overlapping windows would restore each other's
# stripped copies and permanently delete the orchestrator's credentials.
# The orchestrator is single-threaded asyncio; the flag is checked and set
# at non-await points, so no interleaving can race it within one loop.
_WINDOW_OPEN = False


def _window_environ(seat_env: dict[str, str]) -> dict[str, str]:
    """Replace os.environ with the runner allowlist + ``seat_env`` for the
    session's life; returns the saved environment for restoration. The
    orchestrator process is single-session, so windowing the process env
    for the stream's duration is the one pin-independent way to control
    what the SDK's spawn sees (the SDK offers no replace-env option)."""

    def keep(key: str) -> bool:
        upper = key.upper()
        return (
            key in _RUNNER_ENV_KEEP
            or upper in _RUNNER_ENV_KEEP
            or key.startswith(_RUNNER_ENV_PREFIXES)
            or upper.startswith(_RUNNER_ENV_PREFIXES)
        )

    saved = dict(os.environ)
    os.environ.clear()
    for key, value in saved.items():
        if keep(key):
            os.environ[key] = value
    os.environ.update(seat_env)
    return saved


def session_env(base_url: str, token: str, timeout_ms: int) -> dict[str, str]:
    """The Anthropic-family session env: exactly the three seat names.

    F-59: the builder itself lives in :mod:`factory.provider`
    (``anthropic_family_env`` — the ONE resolver owns every provider's
    literal env); this delegate keeps the name the F-06 contract tests
    and callers import. Deliberately literal — nothing here reads the
    ambient environment, so no GitHub token, keychain secret or
    inherited ``ANTHROPIC_*`` value can appear in a session by
    construction.
    """
    return anthropic_family_env(base_url, token, timeout_ms)


def seat_token() -> str | None:
    """The Z.ai model token, or None where no credential exists.

    F-59: the lookup itself lives in :func:`factory.provider.provider_token`
    (the ONE resolver's per-kind credential rule); this delegate keeps
    the name the F-06 contract tests import. Rule, unchanged: the macOS
    keychain item ``factory-zai`` first (the production path per DESIGN
    D2), then the ambient ``ANTHROPIC_AUTH_TOKEN`` — but only when the
    ambient ``ANTHROPIC_BASE_URL`` names the Z.ai endpoint: a token
    exported for another provider (or with no base URL, i.e.
    api.anthropic.com) belongs to that provider and must never be sent
    to Z.ai. On the Linux CI runner neither exists and this returns
    None, which callers must treat as "no session can authenticate
    here".
    """
    return provider_token("zai")


def _keychain_token(service: str = KEYCHAIN_SERVICE) -> str | None:
    """The ``service`` keychain item's secret, or None where absent.

    F-59: per-kind keychain lookup (``factory-<kind>``) — the
    implementation moved to the resolver
    (:func:`factory.provider._keychain_token`); this delegate keeps the
    seam the F-06 tests stub. Its own function so tests can stub the
    keychain step and exercise the env-fallback rules hermetically on a
    Mac that has the item.
    """
    from factory import provider as _provider

    return _provider._keychain_token(service)


# ----------------------------------------------------------------- hooks --

# De-quoting for the guard's checks: strip quotes, backticks AND
# backslashes before matching, so `"gh"`, `` `gh` ``, `$()` forms and
# backslash-split words (`g\it pu\sh`, round 2) are all seen as their
# bare selves. Over-matching is the safe direction for a deny-layer.
_BASH_QUOTES = str.maketrans("", "", "\"'`\\")
# Command separators: a new invocation starts after each of these —
# statement ends, pipes, &&, subshells/command substitutions (() and
# backticks are already stripped), and redirections (their targets are
# not programs).
_BASH_SEPARATORS = re.compile(r"[\n;&|()<>]")
# Shell programs whose `-c` payload is itself a command to scan.
_BASH_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash", "fish"})
# Wrappers that prefix a real command (their own flags / VAR=val tokens
# are skipped before recursing). F-87 adds sudo; round 2 adds timeout —
# and every wrapper's VALUE-taking flags (with their values) are skipped
# by the shared _prefix_command, both guards alike.
_BASH_PREFIX_RUNNERS = frozenset(
    {"env", "command", "exec", "xargs", "nice", "nohup", "sudo", "timeout"}
)
# git global options that consume the NEXT token as their value when it
# is not attached with '=' (attached forms are single '-…' tokens).
_GIT_VALUE_OPTS = frozenset(
    {"-C", "--git-dir", "--work-tree", "--namespace", "--exec-path",
     "--super-prefix", "-c"}
)
_BASH_GH_CONFIG = ".config/gh"
# Redirection targets: `> file`, `>> file`, `2>file` (the fd digit and any
# spacing between the brackets is optional).
_BASH_REDIRECT = re.compile(r"(?:^|[\s;&|)])(?:\d)?>>?\s*([^\s;&|<>]+)")
# Utilities whose arguments write files; value = how many trailing args
# are destinations (mv/cp/install: src… dest — only the last one writes).
_BASH_WRITE_CMDS = {
    "tee": "all",
    "rm": "all",
    "truncate": "all",
    "shred": "all",
    "unlink": "all",
    "mv": "last",
    "cp": "last",
    "install": "last",
    "sed": "all_after_script",  # sed -i SCRIPT files…
}
_BASH_OUTPUT_FLAGS = {"-o", "--output", "-O", "--output-document"}


def _deny(reason: str) -> dict[str, Any]:
    """A PreToolUse deny in the SDK's SyncHookJSONOutput shape."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _path_forms(path_text: str) -> set[str]:
    """Every textual form worth matching: as given, normalised (``./x``,
    ``a/../x`` collapsed) and fully resolved (symlinks — on macOS the run
    dir's /private/var prefix vs its /var spelling). Resolution of a
    not-yet-existing file is fine (non-strict)."""
    forms = {path_text}
    try:
        forms.add(os.path.normpath(path_text))
    except (OSError, ValueError):
        pass
    try:
        forms.add(str(Path(path_text).resolve()))
    except (OSError, ValueError):
        pass
    return forms


def _path_candidates(file_path: str, cwd: str) -> set[str]:
    """The forms a file_path is matched against, crossed with the forms of
    its cwd: as-given, absolute (cwd-joined, from both the given and the
    resolved cwd), and cwd-relative (an absolute path inside the run).
    """
    candidates: set[str] = set()
    raw = Path(file_path)
    cwds = _path_forms(cwd) if cwd else set()
    candidates |= _path_forms(file_path)
    if raw.is_absolute():
        for cwd_text in cwds:
            cwd_path = Path(cwd_text)
            for form in _path_forms(file_path):
                try:
                    candidates.add(str(Path(form).relative_to(cwd_path)))
                except ValueError:
                    pass
    else:
        for cwd_text in cwds:
            candidates |= _path_forms(str(Path(cwd_text) / file_path))
    return candidates


def _matches_protected(file_path: str, cwd: str, patterns: tuple[str, ...]) -> str | None:
    """The first pattern the path matches, case-insensitively (macOS
    filesystems are case-insensitive; lowercasing both sides also
    over-denies `Schema/x` on case-sensitive Linux, which errs safe), or
    None."""
    if not file_path or not patterns:
        return None
    candidates = _path_candidates(file_path, cwd)
    lowered = {form.lower() for form in candidates}
    for pattern in patterns:
        if any(fnmatch.fnmatchcase(form, pattern.lower()) for form in lowered):
            return pattern
    return None


def protected_path_hook(protected: "Sequence[str]") -> HookMatcher:
    """PreToolUse hook: deny Write/Edit/NotebookEdit into ``protected``
    globs (``paths.protected`` from the project profile). Paths are
    normalised (``./``, ``a/../``) and resolved (symlink prefixes such as
    macOS's /var → /private/var) before matching, case-insensitively —
    traversal, dot-relative, case and symlink spellings of a protected
    path all deny. Unprotected paths get no opinion (``{}`` — the tool
    proceeds)."""

    patterns = tuple(protected)

    async def _hook(
        input: dict[str, Any], tool_use_id: str | None, context: dict[str, Any]
    ) -> dict[str, Any]:
        # The matcher already routes only Write|Edit|NotebookEdit here; the
        # tool-name guard is defence in depth for direct callback use.
        if input.get("tool_name") not in {"Write", "Edit", "NotebookEdit"}:
            return {}
        tool_input = input.get("tool_input") or {}
        file_path = str(tool_input.get("file_path", ""))
        cwd = str(input.get("cwd") or "")
        matched = _matches_protected(file_path, cwd, patterns)
        if matched:
            return _deny(f"{file_path} matches protected path {matched!r}")
        return {}

    return HookMatcher(matcher="Write|Edit|NotebookEdit", hooks=[cast(HookCallback, _hook)])


def _bash_write_targets(command: str) -> list[str]:
    """Best-effort file paths a Bash command writes to: redirection
    targets, the argument patterns of the common write utilities, and the
    value following an output flag (-o/--output/-O/--output-document).
    No shell parsing — this is a deny-layer, not a parser; the
    authoritative protected-path gate is L0's diff policy, which inspects
    the actual diff after the session."""
    targets = [m.group(1) for m in _BASH_REDIRECT.finditer(command)]
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    if tokens:
        head = Path(tokens[0]).name
        args = tokens[1:]
        mode = _BASH_WRITE_CMDS.get(head)
        if mode == "last" and args:
            targets.append(args[-1])
        elif mode == "all":
            targets.extend(a for a in args if not a.startswith("-"))
        elif mode == "all_after_script" and "-i" in args:
            rest = args[args.index("-i") + 1:]
            targets.extend(rest[1:] if rest else [])
        elif head in {"curl", "wget"}:
            for index, flag in enumerate(args):
                if flag in _BASH_OUTPUT_FLAGS and index + 1 < len(args):
                    targets.append(args[index + 1])
                for prefix in tuple(_BASH_OUTPUT_FLAGS):
                    if flag.startswith(prefix + "="):
                        targets.append(flag.split("=", 1)[1])
    return targets


def _bash_invocations(dequoted: str) -> list[list[str]]:
    """The command's invocations as token lists: the de-quoted command
    split on shell separators (;, |, &, newlines, subshells/command
    substitutions, redirections), each part whitespace-tokenised. Empty
    parts (between adjacent separators) drop out."""
    return [
        part.split()
        for part in _BASH_SEPARATORS.split(dequoted)
        if part.split()
    ]


def _invocation_violation(tokens: list[str]) -> str | None:
    """What an invocation actually runs: "git push", "gh", or None.

    Denies only when the invocation's *program* is git with `push` as its
    subcommand (global options like ``-C .``/``-c k=v`` skipped first), or
    gh itself — so a commit message about push notifications, ``git log
    --grep=push`` or ``grep -rn push src/`` pass (round 3). Shells'
    ``-c`` payloads (combined ``-lc`` flags included, round 3 — found
    through ``_c_payload_index`` like the install guard) and prefix
    wrappers/assignments (through ``_prefix_command``) are recursed
    into, and the de-quoted token stream already merges quote-split and
    backslash-split words (round 2)."""
    tokens = _prefix_command(tokens)
    if not tokens:
        return None
    program = Path(tokens[0]).name
    if program == "git":
        index = 1
        while index < len(tokens):
            token = tokens[index]
            if token in _GIT_VALUE_OPTS:
                index += 2  # the option and its separate value
                continue
            if token.startswith("-"):
                index += 1  # a flag; '='-attached values are one token
                continue
            return "git push" if token == "push" else None
        return None
    if program == "gh":
        return "gh"
    if program in _BASH_SHELLS:
        payload = _c_payload_index(tokens)
        if payload is None:
            return None
        return _invocation_violation(tokens[payload:])
    return None


def bash_guard_hook(protected: "Sequence[str]" = ()) -> HookMatcher:
    """PreToolUse hook over Bash: deny invocations that actually run
    ``git push`` (any git global options first) or the ``gh`` CLI —
    including quoted, backticked, ``$(…)``, ``sh -c`` and backslash-split
    spellings, reached by de-quoting and splitting the command into its
    invocations (round 3's fix: a command that merely *mentions* push or
    gh — commit messages, ``--grep=push``, code search — passes). Also
    denies anything touching ``~/.config/gh`` and best-effort writes
    (redirections, tee/mv/cp/rm/sed -i/curl -o…) into the protected
    globs. The orchestrator (outside the sandbox, with its own
    credentials) pushes and opens PRs — the WO's rule that a session
    never does. Residual (documented, best-effort deny-layer — NOT an
    evasion-proof boundary): pipes feeding a shell's stdin
    (``echo git push | sh``), git aliases, and unenumerated wrappers
    still slip through; the structural barriers underneath are that the
    sandbox holds no GitHub token and has no network route to
    github.com."""

    patterns = tuple(protected)

    async def _hook(
        input: dict[str, Any], tool_use_id: str | None, context: dict[str, Any]
    ) -> dict[str, Any]:
        command = str((input.get("tool_input") or {}).get("command", ""))
        # All checks run on the de-quoted command (round 2): backslash-split
        # and quote-concatenated spellings (`g\it push`, `sh -c 'git pu''sh'`)
        # must be seen as their bare selves.
        dequoted = command.translate(_BASH_QUOTES)
        for invocation in _bash_invocations(dequoted):
            violation = _invocation_violation(invocation)
            if violation == "git push":
                return _deny("git push is not allowed inside a session")
            if violation == "gh":
                return _deny("the gh CLI is not allowed inside a session")
        if _BASH_GH_CONFIG in dequoted:
            return _deny("~/.config/gh is not accessible inside a session")
        if patterns:
            cwd = str(input.get("cwd") or "")
            for target in _bash_write_targets(dequoted):
                matched = _matches_protected(target, cwd, patterns)
                if matched:
                    return _deny(
                        f"writing {target} matches protected path {matched!r}"
                    )
        return {}

    return HookMatcher(matcher="Bash", hooks=[cast(HookCallback, _hook)])


def sandbox_bypass_hook(denials: BypassDenials | None = None) -> HookMatcher:
    """PreToolUse hook over Bash: deny any call whose input sets
    ``dangerouslyDisableSandbox`` (F-42 AC-4).

    Every seat gets it — the implementer and, through the same
    :func:`build_options`, every fan-out reviewer and the verifier — and
    it fires under ``bypassPermissions`` (a deny hook still blocks there,
    F-06's established fact; the sandbox is the confinement, so a flag
    that asks the CLI to skip ITS sandbox layer is asking to leave the
    one boundary that holds). The outer srt sandbox confined the F-31
    attempts anyway (the bind failed with the flag set) — this hook makes
    the attempt itself visible instead of an invisible habit: each denial
    increments ``denials`` (F-30 trace + attempt record, AC-5) and the
    reason states the rule so the session learns it in-turn.
    """

    state = denials if denials is not None else BypassDenials()

    async def _hook(
        input: dict[str, Any], tool_use_id: str | None, context: dict[str, Any]
    ) -> dict[str, Any]:
        tool_input = input.get("tool_input") or {}
        # Truthy, not ``is True``: the deny-layer over-matches on purpose
        # (a stringy "true" is not a legitimate spelling of the flag — the
        # tool schema says boolean). ``false`` passes: explicitly unset.
        if not tool_input.get("dangerouslyDisableSandbox"):
            return {}
        if tool_use_id is not None:
            state.denied.add(str(tool_use_id))
        state.count += 1
        return _deny(SANDBOX_DENY_REASON)

    return HookMatcher(matcher="Bash", hooks=[cast(HookCallback, _hook)])


# ------------------------------------------------------- F-84 egress policy --

WEB_SEARCH_DENY_REASON = (
    "WebSearch is not available inside a factory session (F-84): search "
    "results are untrusted text entering the session's context. Fetch "
    "grounding from the project's docs allowlist (WebFetch) instead."
)
INSTALL_DENY_REASON = (
    "package installs come from the lock (F-84): the project's setup ran "
    "before this session, and the registries are reachable only when the "
    "task's contract declares the dependency. If a tool or package is "
    "missing, report it as a finding in your final report — do not "
    "install, download or work around it."
)

# What makes a Bash invocation an INSTALL, by program. The value is the
# set of subcommands that fetch/bootstrap packages. Over-matching is the
# safe direction for a deny-layer; the structural fence underneath is
# the session settings' network allowlist (F-84 AC-2) — without the
# registry on it, an obfuscated install the lexer misses still cannot
# fetch anything.
_INSTALL_SUBCOMMANDS = {
    "pip": frozenset({"install", "download"}),
    "pipx": frozenset({"install", "runpip"}),
    "npm": frozenset({"install", "i", "add", "ci", "exec"}),
    "pnpm": frozenset({"install", "i", "add", "ci", "dlx"}),
    "yarn": frozenset({"install", "i", "add", "dlx"}),
    "bun": frozenset({"install", "i", "add", "x"}),
    "uv": frozenset({"pip", "add", "install", "tool", "x", "run", "sync"}),
    # F-87: the second-tier managers — poetry/pipenv build environments,
    # conda/mamba bootstrap whole pythons, dlx/exec/npx fetch-to-run.
    "poetry": frozenset({"add", "install"}),
    "pipenv": frozenset({"install", "sync"}),
    "conda": frozenset({"install", "create"}),
    "mamba": frozenset({"install", "create"}),
}
# Programs whose CLIs interleave value-taking flags before the
# subcommand (``npm --prefix X install y``, ``conda env create -f x``,
# ``poetry -P other.toml add y``): every non-flag token is scanned, not
# just the first — the deny-layer errs toward denying.
_INSTALL_SCAN_ALL = frozenset(
    {"npm", "pnpm", "yarn", "bun", "poetry", "pipenv", "conda", "mamba"}
)
# ``npx``/``uvx`` fetch a package to run it whatever their arguments
# look like.
_INSTALL_PROGRAMS = frozenset({"npx", "uvx"})
_PYTHON_PROGRAMS = frozenset({"python", "python3", "pypy", "pypy3"})
# F-87: versioned spellings — ``pip3.12``, ``/usr/bin/pip3.11``,
# ``python3.13 -m pip``. The base name carries the meaning; the version
# never changes it. Normalised to the bare name before the table
# lookup, so ``pip3.12 install x`` refuses as ``pip install``. The
# trailing ``t?`` is CPython's free-threaded binary (python3.13t).
_VERSIONED_PIP_RE = re.compile(r"pip\d*(?:\.\d+)*")
_VERSIONED_PYTHON_RE = re.compile(r"(?:python|pypy)\d*(?:\.\d+)*t?")
# F-87: a download piped into an interpreter or shell — the classic
# ``curl … | sh`` bootstrap — executes the fetched bytes. Only the
# producers here count (a ``cat file | sh`` runs local bytes the
# session could run anyway); only an interpreter/shell consumer does.
_INSTALL_DOWNLOADER_PROGRAMS = frozenset({"curl", "wget"})
_INSTALL_PIPE_INTERPRETER_PROGRAMS = frozenset({"node"})
# Statement boundaries for the pipe view (|| is a boundary, not a
# pipe; |& is a PIPE — stderr merged in, round 1 — so the & of |& is
# never a boundary); a lone | (or |&) splits a pipeline into stages.
_INSTALL_STATEMENT_SPLIT = re.compile(r"\|\||[\n;()<>]|(?<!\|)&")
_INSTALL_STAGE_SPLIT = re.compile(r"(?<!\|)\|&?(?!\|)")


def _c_payload_index(tokens: list[str]) -> int | None:
    """Index of the first token of a ``-c`` payload, or None.

    ``-c`` may be spelled combined with other short flags — ``bash
    -lc``, ``sh -ec``, ``python -qc`` (the F-87 gap) — so any
    single-dash flag token containing a ``c`` is a carrier and the
    NEXT token begins the payload. ``--long`` options never carry
    (their ``c`` belongs to a word); ``--`` ends the options."""
    for index in range(1, len(tokens)):
        token = tokens[index]
        if token == "--":
            return None
        if (
            token.startswith("-")
            and not token.startswith("--")
            and "c" in token[1:]
        ):
            return index + 1
    return None


def _pip_import_label(name: str) -> str | None:
    """The label for one imported module name, or None: pip itself
    (any versioned spelling) and ensurepip count; nothing else does —
    ``pipeline``, ``pipes`` and ``pipx`` are not pip."""
    if name == "ensurepip":
        return "ensurepip"
    if _VERSIONED_PIP_RE.fullmatch(name):
        return "python -c pip"
    return None


def _python_c_import(code: list[str]) -> str | None:
    """Whether ``python -c`` code imports pip or ensurepip — the
    in-process spelling of an install (``python -c "import pip;
    pip.main(['install', 'x'])"``). Round 1: the modern spellings —
    dotted modules (``import pip._internal``, ``from
    pip._internal.cli.main import main``) and comma lists (``import
    sys,pip``, with or without the space) — are matched on each name's
    first dotted component; ``import pipeline`` and ``import pipes``
    never match. Accepted over-deny (round 2): ``from . import pip``
    refuses too — it IS an import of a module named pip (a relative
    one), and telling those apart is not worth a parser."""
    index = 0
    while index < len(code):
        token = code[index]
        if token == "import":
            # one or more comma-separated targets (``import a, b``),
            # each judged on its first dotted component
            target_at = index + 1
            while target_at < len(code):
                for part in code[target_at].split(","):
                    label = _pip_import_label(part.split(".")[0])
                    if label is not None:
                        return label
                if not code[target_at].endswith(","):
                    break  # the target list ended (no trailing comma)
                target_at += 1
        elif token == "from" and index + 1 < len(code):
            label = _pip_import_label(code[index + 1].split(".")[0])
            if label is not None:
                return label
        index += 1
    return None


def _effective_program(tokens: list[str]) -> str:
    """The program a stage really runs — the head of
    :func:`_prefix_command` (wrappers skipped), so ``sudo -E curl …``
    and ``env FOO=1 wget …`` still name their downloader."""
    rest = _prefix_command(tokens)
    return Path(rest[0]).name if rest else ""


# Round 2: every wrapper's value-taking short/long options — the value
# is never the command, so each is skipped WITH its value (a value
# spelled attached, ``--adjustment=5``, is one token and already
# flag-shaped). env's ``-S`` is deliberately absent: its string IS the
# command, so it stays flag-only. timeout's first POSITIONAL (the
# duration) is skipped separately in _prefix_command.
_WRAPPER_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "sudo": frozenset(
        {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U"}
    ),
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "xargs": frozenset({
        "-n", "-I", "-L", "-P", "-d", "-E", "-s", "-a",
        "--max-args", "--replace", "--max-lines", "--max-procs",
        "--delimiter", "--eof", "--arg-file", "--max-chars",
    }),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
}


def _prefix_command(tokens: list[str]) -> list[str]:
    """The command an invocation really runs: leading VAR=val
    assignments are stripped (round 3, ONE place — so ``FOO=1 git
    push`` and ``env FOO=1 git push`` behave the same), then each
    wrapper's flags and VAR=val tokens are skipped, its value-taking
    options skip their values too (round 2's table), stacked wrappers
    (``env sudo …``) unwrap recursively, and timeout skips its duration
    positional. Empty when nothing real follows."""
    start = 0
    while start < len(tokens) and "=" in tokens[start]:
        start += 1
    tokens = tokens[start:]
    index = 0
    while index < len(tokens):
        program = Path(tokens[index]).name
        if program not in _BASH_PREFIX_RUNNERS:
            return tokens[index:]
        value_flags = _WRAPPER_VALUE_FLAGS.get(program, frozenset())
        index += 1
        while index < len(tokens):
            token = tokens[index]
            if token in value_flags:
                index += 2  # the option and its separate value
                continue
            if token.startswith("-") or "=" in token:
                index += 1
                continue
            break  # the wrapped command — stop skipping
        if program == "timeout" and index < len(tokens):
            # the first positional is the DURATION, then the command
            # (flags may precede it: ``timeout -s KILL 30 cmd``)
            index += 1
    return []


# Round 1: a run-type subcommand hands the rest of the line to ANOTHER
# program (``poetry run pytest``), so the manager's own scan stops
# there — reading on would deny the wrapped command's arguments
# (``poetry run pytest -k install``). ``exec`` is deliberately absent:
# for npm it fetches a package to run it.
_MANAGER_RUN_SUBCOMMANDS = frozenset(
    {"run", "run-script", "test", "t", "start"}
)
# The run-subcommand flags that consume the NEXT token (conda run's
# environment selectors: ``conda run -n env pytest``).
_MANAGER_RUN_VALUE_FLAGS = frozenset({"-n", "--name", "-p", "--prefix"})
# Round 2: the managers' value-taking flags BEFORE the subcommand. A
# run word right after one of these is its VALUE, not a subcommand
# (``npm --prefix test install lodash``: ``test`` is a directory name)
# — the scan reads past it to the real subcommand. One shared table:
# over-listing only means an occasional run word is read as a value,
# and the wrapped command is still classified on its own tokens.
_MANAGER_VALUE_FLAGS = frozenset({
    "--prefix", "--filter", "--cwd", "--dir", "--directory", "-C",
    "-w", "--workspace", "-P", "--project", "--python",
})


def _run_tail(tokens: list[str]) -> list[str]:
    """The command a run-type subcommand wraps: the manager's flags are
    skipped (value-taking ones with their values) until the wrapped
    program's tokens begin."""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in _MANAGER_RUN_VALUE_FLAGS and index + 1 < len(tokens):
            index += 2  # the flag and its separate value
            continue
        if token.startswith("-"):
            index += 1
            continue
        return tokens[index:]
    return []


def _install_invocations(dequoted: str) -> list[tuple[str | None, list[str]]]:
    """The install guard's pipe-aware counterpart of
    :func:`_bash_invocations` (which the push/gh guard keeps): one
    ``(downloader feeding this stage, tokens)`` pair per invocation.
    ``||``/``&&``, redirections and subshells are statement boundaries
    (no pipe relation — ``curl x || python y`` runs python only on
    curl's FAILURE); a single ``|`` makes the next stage a consumer of
    the previous one's output, and a downloader stays the feeder for
    the rest of its pipeline (``curl … | jq . | sh`` launders nothing).
    Empty parts between adjacent separators drop out."""
    stages: list[tuple[str | None, list[str]]] = []
    for statement in _INSTALL_STATEMENT_SPLIT.split(dequoted):
        downloader: str | None = None
        for stage in _INSTALL_STAGE_SPLIT.split(statement):
            tokens = stage.split()
            if not tokens:
                continue
            stages.append((downloader, tokens))
            head = _effective_program(tokens)
            if head in _INSTALL_DOWNLOADER_PROGRAMS:
                downloader = head
        # a new statement never inherits the previous pipe
    return stages


_INSTALL_SUBST_OPEN_RE = re.compile(r"[\$<]\(|`")
_INSTALL_SUBST_EXECUTORS = frozenset({"eval", "source", "."})


def _substitution_install(command: str, dequoted: str) -> str | None:
    """Round 1: the installer idiom Homebrew/nvm/rustup document — a
    downloader inside ``$( … )``, ``<( … )`` or backticks, in a
    statement whose PROGRAM is a shell, an interpreter, ``eval``,
    ``source`` or ``.`` — executes the fetched bytes (``bash -c
    "$(curl …)"``, ``sh <(curl …)``, ``eval "$(curl …)"``). The program
    rule keeps readers untouched: ``x=$(curl …)`` and ``echo "$(curl
    …)"`` pass. Scans the de-quoted text AND the raw command, so
    backtick and quote-wrapped spellings both match; a sudo/env inside
    the substitution is unwrapped first. Accepted over-deny (round 2):
    a shell running a LOCAL script that takes a fetched argument
    (``bash scripts/build.sh "$(curl …)"``) refuses too — the check
    names the statement's program, same class as the echo-in-shell
    note on the hook."""
    for text in (dequoted, command):
        for match in _INSTALL_SUBST_OPEN_RE.finditer(text):
            words = text[match.end():].split()
            index = 0
            while index < len(words):
                head = Path(words[index]).name
                if head == "sudo":
                    index += 1
                    while index < len(words) and words[index].startswith("-"):
                        index += 1
                elif head == "env":
                    index += 1
                    while index < len(words) and "=" in words[index]:
                        index += 1
                else:
                    break
            if index >= len(words):
                continue
            downloader = Path(words[index]).name
            if downloader not in _INSTALL_DOWNLOADER_PROGRAMS:
                continue
            head_text = text[: match.start()]
            boundary = max(head_text.rfind(ch) for ch in "\n;|&")
            # leading assignments and wrappers are not the program
            # (ONE strip: _prefix_command, round 3)
            tokens = _prefix_command(head_text[boundary + 1:].split())
            if not tokens:
                continue
            program = Path(tokens[0]).name or tokens[0]  # Path(".").name is ""
            if (
                program in _BASH_SHELLS
                or program in _INSTALL_SUBST_EXECUTORS
                or program in _INSTALL_PIPE_INTERPRETER_PROGRAMS
                or _VERSIONED_PYTHON_RE.fullmatch(program)
            ):
                return f"{downloader} | {program}"
    return None


def _install_class(
    tokens: list[str], piped_from: str | None = None
) -> str | None:
    """The install-class label of one invocation (``"pip install"``,
    ``"npm install"``, ``"ensurepip"``, ``"curl | sh"``, …) or None —
    recursing into ``sh -c`` payloads (combined ``-lc`` flags included,
    F-87) and prefix runners exactly like the push/gh guard, so ``sh -c
    'pip install x'`` and ``env pip install x'`` are seen as their bare
    selves. Versioned spellings (``pip3.12``, ``python3.13 -m pip``)
    normalise to the bare name. ``piped_from`` names a downloader whose
    output feeds a bare interpreter or shell — the pipe idiom. Registry,
    URL, git and local-wheel sources all begin with the same subcommand
    — matching the SUBCOMMAND (not the source) is what covers them all.

    Residual (documented, best-effort deny-layer — NOT an
    evasion-proof boundary): heredoc bodies, ``__import__``-style
    obfuscation inside ``-c`` code, a ``-c`` payload whose pip import
    FOLLOWS a shell separator (quotes are stripped before the split,
    so ``python -c "import pipes; import pip"`` scans the first
    statement only), a manager value flag missing from
    ``_MANAGER_VALUE_FLAGS`` whose value is a run word (``npm --cache
    test install x`` hides the install — the table lists the common
    flags, not every manager's CLI), and managers/interpreters the
    tables do not name (cargo, deno, gem…). The
    structural fence underneath is unchanged: without the registries on
    the session's allowlist, none of these can fetch anything."""
    if not tokens:
        return None
    # Leading VAR=val assignments and prefix wrappers (with their value
    # flags) are not the program — ONE strip, in _prefix_command (round
    # 3), shared with the push/gh guard and _effective_program.
    tokens = _prefix_command(tokens)
    if not tokens:
        return None
    program = Path(tokens[0]).name
    if program in _INSTALL_PROGRAMS:
        return program
    base = "pip" if _VERSIONED_PIP_RE.fullmatch(program) else program
    if base in _INSTALL_SUBCOMMANDS:
        allowed = _INSTALL_SUBCOMMANDS[base]
        if base in _INSTALL_SCAN_ALL:
            # The npm family interleaves value-taking flags before the
            # subcommand (npm --prefix X install y) — scan every
            # non-flag token; over-matching is the safe direction.
            for index in range(1, len(tokens)):
                token = tokens[index]
                if not token.startswith("-") and token in allowed:
                    return f"{base} {token}"
                if token in _MANAGER_RUN_SUBCOMMANDS:
                    if index > 1 and tokens[index - 1] in _MANAGER_VALUE_FLAGS:
                        continue  # a flag's value, not a subcommand
                    # a run-type subcommand wraps ANOTHER command — the
                    # manager's tokens end here, and the wrapped command
                    # is classified as its own invocation
                    return _install_class(_run_tail(tokens[index + 1:]))
            return None
        for token in tokens[1:]:
            if token.startswith("-"):
                continue
            if token in allowed:
                return f"{base} {token}"
            return None  # pip list / npm ls / npm run — not an install
        return None
    if _VERSIONED_PYTHON_RE.fullmatch(program):
        # python3.12 -m pip install x / python -m ensurepip / python -c
        # "import pip": the module or the -c code decides; a bare
        # ``python script.py`` does not.
        rest = tokens[1:]
        module = None
        module_at = 0
        try:
            module_at = rest.index("-m") + 1
            module = rest[module_at]
        except (ValueError, IndexError):
            module = None
        if module == "ensurepip":
            return "ensurepip"
        if module in ("pip", "uv"):
            return _install_class([module, *rest[module_at + 1:]])
        if module is not None:
            return None  # its own module — never a stdin script
        code_at = _c_payload_index(tokens)
        if code_at is not None:
            return _python_c_import(rest[code_at - 1:])
        if any(not token.startswith("-") for token in rest):
            return None  # a script file — its own code
        # flags at most: the interpreter takes its script from stdin,
        # so a download piped in is executed
        if piped_from in _INSTALL_DOWNLOADER_PROGRAMS:
            return f"{piped_from} | {program}"
        return None
    if program in _BASH_SHELLS:
        payload = _c_payload_index(tokens)
        if payload is not None:
            return _install_class(tokens[payload:])
        # ``-s`` (alone or combined, round 1: ``bash -s stable``) means
        # the script IS stdin and everything after it is its arguments.
        reads_stdin = any(
            token.startswith("-")
            and not token.startswith("--")
            and "s" in token[1:]
            for token in tokens[1:]
        )
        if not reads_stdin and any(
            not token.startswith("-") for token in tokens[1:]
        ):
            return None  # a script file — its own code
        # flags at most (or -s): the shell reads its script from stdin
        if piped_from in _INSTALL_DOWNLOADER_PROGRAMS:
            return f"{piped_from} | {program}"
        return None
    # (wrappers were unwrapped by _prefix_command at the top — round 3)
    # ``curl … | node``: the npm world's pipe idiom (python and the
    # shells are handled above, with their own code rules).
    if (
        piped_from in _INSTALL_DOWNLOADER_PROGRAMS
        and program in _INSTALL_PIPE_INTERPRETER_PROGRAMS
    ):
        return f"{piped_from} | {program}"
    return None


def web_search_hook(denials: EgressDenials | None = None) -> HookMatcher:
    """PreToolUse hook: deny every WebSearch call (F-84 AC-1, owner
    decision 2026-11-15 — no seat searches the open web).

    Two layers hold the line: the seat configs list WebSearch in
    ``disallowed_tools`` (the CLI never offers the tool), and this hook
    denies it under ``bypassPermissions`` (a deny hook still blocks
    there — F-06's established fact), counting each refusal into
    ``denials`` so it reaches the trace, the record and the attempt.
    WebFetch is deliberately untouched: it stays bounded to the
    profile's ``docs_allowlist`` by the session's network settings.
    """

    state = denials if denials is not None else EgressDenials()

    async def _hook(
        input: dict[str, Any], tool_use_id: str | None, context: dict[str, Any]
    ) -> dict[str, Any]:
        if str(input.get("tool_name") or "") != "WebSearch":
            return {}  # the matcher routes only WebSearch; defence anyway
        if tool_use_id is not None:
            state.denied[str(tool_use_id)] = "web_search"
        state.count += 1
        return _deny(WEB_SEARCH_DENY_REASON)

    return HookMatcher(matcher="WebSearch", hooks=[cast(HookCallback, _hook)])


def install_guard_hook(
    declared_dependencies: bool, denials: EgressDenials | None = None
) -> HookMatcher:
    """PreToolUse hook over Bash: deny install-class commands when the
    task's contract declares no ``dependencies`` (F-84 AC-2/AC-3).

    Installs come from the lock — the F-73 setup that runs before the
    session — so a session with an undeclared contract may install
    nothing: not from the registry, not from a URL, a git URL or a
    local wheel (all share the install subcommand the lexer matches),
    not via ensurepip/uv/npx. F-87 widens the lexer to the spellings a
    session realistically writes — combined shell flags (``bash -lc``),
    versioned pips (``pip3.12``), ``python -c`` that imports pip
    (dotted modules and comma lists included), a download piped into
    an interpreter or shell (``|``, ``|&``, ``bash -s``), the
    substitution idiom (``bash -c "$(curl …)"``, ``sh <(curl …)``,
    ``eval``/``source``/``.``), poetry/pipenv/conda/mamba (whose
    ``run``-type subcommands stop the manager's scan and classify the
    wrapped command instead), the dlx/exec fetch-to-run subcommands,
    and sudo/env-wrapped forms of all of these — so the refusal (not a
    bare network error) is what the session sees. When
    the contract DOES declare
    dependencies the hook is inert: the registries are on that
    session's network allowlist, and L0's F-71 check judges the
    manifest. The refusal names the policy and the way out (report it
    as a finding), and each denial counts into ``denials``.

    Residual (documented, best-effort deny-layer — NOT an
    evasion-proof boundary, the bash_guard precedent): heredoc bodies,
    obfuscated ``-c`` code (``__import__``), a pip import after a shell
    separator inside ``-c`` code, and managers/interpreters the tables
    do not name (cargo, deno, gem…) still slip past the lexer — see
    :func:`_install_class` for the full list. Known over-deny, kept
    deliberately: a shell whose command SUBSTITUTION only reads the
    download (``sh -c 'echo "$(curl …)"'``) refuses too — the check
    names the statement's program, not the substitution's use, and a
    session piping fetched text through a shell is not a shape this
    factory's tasks need. The structural
    fence underneath is the settings: without the registries on the
    session's allowlist, an obfuscated install can fetch nothing, and a
    local-wheel install only runs code the session could already run —
    confined by the same sandbox, judged on the same clean clone.
    """

    state = denials if denials is not None else EgressDenials()

    async def _hook(
        input: dict[str, Any], tool_use_id: str | None, context: dict[str, Any]
    ) -> dict[str, Any]:
        if declared_dependencies:
            # The contract allows the installs: the registries are on
            # this session's network allowlist and L0's F-71 check
            # judges the manifest — the guard is inert.
            return {}
        command = str((input.get("tool_input") or {}).get("command", ""))
        if not command:
            return {}
        dequoted = command.translate(_BASH_QUOTES)
        for downloader, invocation in _install_invocations(dequoted):
            label = _install_class(invocation, downloader)
            if label is None:
                continue
            if tool_use_id is not None:
                state.denied[str(tool_use_id)] = "undeclared_install"
            state.count += 1
            return _deny(f"{label}: {INSTALL_DENY_REASON}")
        # round 1: the substitution idiom — the stage view above loses
        # $( … )/<( … ) structure to the separator split, so it has its
        # own program-based check
        subst = _substitution_install(command, dequoted)
        if subst is not None:
            if tool_use_id is not None:
                state.denied[str(tool_use_id)] = "undeclared_install"
            state.count += 1
            return _deny(f"{subst}: {INSTALL_DENY_REASON}")
        return {}

    return HookMatcher(matcher="Bash", hooks=[cast(HookCallback, _hook)])


# ----------------------------------------------------------- options/record --


def mcp_guard_hook(granted: "frozenset[tuple[str, str]]") -> HookMatcher:
    """PreToolUse hook over MCP tools: the enforcement under
    ``bypassPermissions`` (F-22 review, PR #77 finding 2).

    Both seats run prompt-bypassed (nobody can answer a permission
    prompt), and under bypass the CLI's ``allowed_tools`` only
    *pre-approves* — it restricts nothing: a live turn proved it (a
    stub server's UNLISTED write tool ran unchallenged, empty
    ``permission_denials``). A deny hook still blocks under
    ``bypassPermissions`` (F-06's established fact), so THIS hook is
    what makes AC-5's "tools enabled one by one" real: every
    ``mcp__<server>__<tool>`` call whose pair the seat's toolkit never
    granted — an unlisted tool of a listed server, or any tool of a
    server that is not in the toolkit at all — is denied. Built-in
    tools never match the hook's matcher and pass untouched; the vent
    tool is granted like any other in-process server. Fail closed: a
    malformed ``mcp__`` name matches no grant.
    """

    async def _hook(
        input: dict[str, Any], tool_use_id: str | None, context: dict[str, Any]
    ) -> dict[str, Any]:
        name = str(input.get("tool_name") or "")
        if not name.startswith("mcp__"):
            return {}  # the matcher routes only mcp__ names; defence anyway
        parts = name.split("__")
        if len(parts) != 3 or (parts[1], parts[2]) not in granted:
            return _deny(
                f"MCP tool {name} is not granted to this seat's toolkit — "
                "admitted servers expose their tools one by one; an "
                "unlisted tool is never callable"
            )
        return {}

    return HookMatcher(matcher="mcp__.*", hooks=[cast(HookCallback, _hook)])


def _apply_toolkit(options: ClaudeAgentOptions, toolkit: dict) -> None:
    """Wire a resolved, staged toolkit into the options (F-22).

    Skills ride ONE local plugin — the staged wrapper
    ``factory-toolkit`` — so the CLI discovers them through
    ``--plugin-dir`` while ``setting_sources`` stays ``[]``: nothing is
    loaded from the owner's personal setup or from the clone (AC-7).
    Plugin items keep their own manifests (their own ``--plugin-dir``).
    MCP servers spawn from the staged descriptor's command/args/env
    with the ``{staged}`` placeholder substituted by the staged root —
    they run the vendored, hash-verified copy (PR #77 finding 3), as
    children of this sandboxed runner, so srt confines them too (AC-5).
    Each tool is granted in ``allowed_tools`` one by one, and
    :func:`mcp_guard_hook` enforces exactly that set — under
    ``bypassPermissions`` the grant list alone pre-approves and
    restricts nothing (finding 2). ``strict_mcp_config`` shuts the
    CLI's config-file MCP discovery off whenever a toolkit server is
    attached (defence in depth under ``setting_sources=[]``).
    """
    staged = Path(toolkit["staged"])
    plugin_dirs: list[dict] = []
    skills: list[str] = []
    mcp_servers: dict[str, dict] = {}
    granted: set[tuple[str, str]] = set()
    allowed = list(options.allowed_tools)

    def staged_path(token: str) -> str:
        return token.replace(STAGED_PLACEHOLDER, str(staged))

    for item in toolkit.get("items") or []:
        if item["kind"] == "skill":
            skills.append(f"{TOOLKIT_PLUGIN_NAME}:{item['name']}")
        elif item["kind"] == "plugin":
            plugin_dirs.append({"type": "local", "path": str(staged / item["dir"])})
        elif item["kind"] == "mcp_server":
            descriptor = item["mcp"]
            mcp_servers[item["name"]] = {
                "type": "stdio",
                "command": staged_path(str(descriptor["command"])),
                "args": [staged_path(str(arg))
                         for arg in descriptor.get("args") or []],
                # Review round 3: the CLI merges this env over its own
                # for the child (config wins — the SDK passes this dict
                # verbatim via --mcp-config), so ENV_SCRUB's inert
                # neutralizers beat any control variable that rode the
                # session env, and the descriptor's admitted (inert)
                # keys ride on top. Exactly these names cross: scrub +
                # admitted, nothing else.
                "env": {**ENV_SCRUB, **dict(descriptor.get("env") or {})},
            }
            for tool in descriptor.get("tools") or []:
                allowed.append(f"mcp__{item['name']}__{tool['name']}")
                granted.add((item["name"], tool["name"]))
    if skills:
        # The wrapper plugin (skills' on-disk home) rides first; plugin
        # items keep their own manifests.
        plugin_dirs.insert(0, {"type": "local", "path": str(staged)})
    # The SDK accepts plain dicts for local plugins at runtime; its
    # SdkPluginConfig TypedDict doesn't model this shape. Narrow,
    # rule-named ignore (F-51/A-7, counted in test_f51's allowlist).
    options.plugins = plugin_dirs  # pyright: ignore[reportAttributeAccessIssue]
    if skills:
        options.skills = skills
    if mcp_servers:
        # mcp_servers is dict|str|Path in the SDK; this branch only
        # ever assigns a mapping built from its own dict-or-None value.
        # Narrow, rule-named ignore (F-51/A-7 allowlist).
        options.mcp_servers = {
            **cast("dict[str, object]", options.mcp_servers or {}),
            **mcp_servers,
        }  # pyright: ignore[reportAttributeAccessIssue]
        options.strict_mcp_config = True
    options.allowed_tools = allowed
    # Finding 2: the granted pairs are the enforced set, not a wish.
    if VENT_TOOL_NAME in cast("dict[str, object]", options.mcp_servers or {}):
        granted.add((VENT_TOOL_NAME, VENT_TOOL_NAME))
    # F-57: the importer's in-process propose_task server is granted the
    # same way when a collector attached it (imported lazily — importer
    # imports this module at load).
    from factory.importer import PROPOSE_TOOL_NAME

    if PROPOSE_TOOL_NAME in cast("dict[str, object]", options.mcp_servers or {}):
        granted.add((PROPOSE_TOOL_NAME, PROPOSE_TOOL_NAME))
    # F-65: the implementer's in-process request_scope server is granted
    # the same way when a collector attached it (lazy import — the
    # scoperequest module imports this one).
    from factory.scoperequest import SCOPE_TOOL_NAME

    if SCOPE_TOOL_NAME in cast("dict[str, object]", options.mcp_servers or {}):
        granted.add((SCOPE_TOOL_NAME, SCOPE_TOOL_NAME))
    if options.hooks is None:  # SDK default is {}; None never occurs here
        options.hooks = {}
    options.hooks["PreToolUse"].append(mcp_guard_hook(frozenset(granted)))


def build_options(
    seat: str,
    cwd: Path,
    max_turns: int,
    *,
    env: "Mapping[str, str] | None" = None,
    base_url: str | None = None,
    token: str | None = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    protected: "Sequence[str]" = (),
    cli_path: Path | None = None,
    model: str | None = None,
    system_prompt: str | None = None,
    vent_collector: VentCollector | None = None,
    toolkit: dict | None = None,
    bypass_denials: BypassDenials | None = None,
    propose_collector: Any = None,
    scope_collector: Any = None,
    egress_denials: EgressDenials | None = None,
    declared_dependencies: bool = False,
    resume: str | None = None,
) -> ClaudeAgentOptions:
    """Build the per-seat ClaudeAgentOptions (WO F-06 options list).

    ``setting_sources=[]`` — no user/project/local Claude settings, so a
    session can't pick up personal config — and ``settings`` is exactly
    :data:`ATTRIBUTION_OFF` (F-42 AC-3): the pinned CLI's own attribution
    default, switched off through its real settings key. ``env`` is
    exactly the three session names (see :func:`session_env`) plus, since
    F-133, ``NODE_EXTRA_CA_CERTS`` — the session's own gateway certificate
    (a path). Hooks:
    protected-path + bash-guard + sandbox-bypass PreToolUse callbacks,
    in-process via HookMatcher — the bypass deny on EVERY seat, so the
    fan-out reviewers and the verifier carry it too. ``system_prompt`` is
    the assembled seat prompt (F-09's ``factory.prompts``); it overrides
    the seat's static default, which stays empty because the prompt
    *files* are unreadable inside the sandbox — the orchestrator
    assembles them outside and passes the text.

    F-84 adds the egress pair to every seat: ``web_search_hook`` (no
    seat searches the open web) and ``install_guard_hook`` (installs
    come from the lock; an undeclared contract may install nothing).
    ``declared_dependencies`` is the task's contract fact — True keeps
    the install guard inert (the registries are on that session's
    network allowlist and L0's F-71 check judges the manifest).

    ``vent_collector`` (F-27): attach the in-process ``vent`` tool closed
    over this run's collector. Both seats list the tool in
    ``allowed_tools`` (a grant, no restriction); without a collector no
    server is attached and the grant is inert — the option-shape tests
    build this way.

    ``propose_collector`` (F-57 AC-1): attach the importer's in-process
    ``propose_task`` tool the same way — a server plus its
    ``allowed_tools`` grant (and its mcp-guard grant under a toolkit).
    Only the importer's session passes a collector: the three real seats
    never do, so the tool rides the importer's options and no one
    else's. (Typed ``Any`` — importing the collector's type here would
    cycle: the importer imports this module.)

    ``toolkit`` (F-22): the resolved, staged toolkit spec (``{"staged":
    <path>, "items": [...]}`` — see
    :func:`factory.toolkit.resolve_toolkit`/:func:`stage_toolkit`).
    Skills load from the staged read-only copy as one local plugin, MCP
    servers attach with their tools granted one by one; without it a
    session gets exactly the pre-F-22 shape (no skills, no servers).

    ``bypass_denials`` (F-42 AC-5): the shared denial state the hook
    counts into and the F-30 tap reads; ``run_session`` passes the one it
    stamps onto the record. ``None`` still denies — the hook makes its
    own state — but only the count that rides a record reaches the
    attempt accounting.

    ``egress_denials`` (F-84 AC-3): the same shape for the egress pair —
    the hook counts, the tap tags, the record carries ``count``.

    ``resume`` (F-85): a session id to CONTINUE — the SDK's resume loads
    the named session's transcript and appends the new prompt as the next
    turn of the SAME session (``fork_session`` stays False, so the id is
    kept, never forked). The one use is the repair turn a seat whose
    verdict failed to parse gets; it needs the session's transcript to
    still be in ``$HOME`` — the caller reuses the seat's own settings
    path so the scratch HOME matches. None is every ordinary session.
    """
    seat_config = _seat(seat)
    # F-59: the resolver's literal env when the caller resolved a
    # provider (every sandboxed seat), else the EXPLICIT Anthropic-family
    # base_url (the in-process/test shape; token may be empty for a fake
    # run that spawns no subprocess - the real entry point refused
    # earlier when no credential exists). No default URL: a caller that
    # names neither has no provider to run, and build_options never
    # picks one itself.
    if env is None and base_url is None:
        raise SessionConfigError(
            "build_options needs the resolved provider env (F-59 "
            "factory.provider) or the Anthropic-family base_url - it "
            "never picks a provider itself"
        )
    seat_env = (
        dict(env) if env is not None
        else session_env(base_url or "", token or "", timeout_ms)
    )
    options = ClaudeAgentOptions(
        cwd=str(Path(cwd)),
        env=seat_env,
        max_turns=max_turns,
        system_prompt=system_prompt
        if system_prompt is not None
        else seat_config.system_prompt,
        setting_sources=[],
        settings=json.dumps(ATTRIBUTION_OFF),
        allowed_tools=list(seat_config.allowed_tools),
        disallowed_tools=list(seat_config.disallowed_tools),
        permission_mode=seat_config.permission_mode,
        hooks={
            "PreToolUse": [
                protected_path_hook(protected),
                bash_guard_hook(protected),
                sandbox_bypass_hook(bypass_denials),
                web_search_hook(egress_denials),
                install_guard_hook(declared_dependencies, egress_denials),
            ]
        },
    )
    if vent_collector is not None:
        options.mcp_servers = {VENT_TOOL_NAME: vent_server(vent_collector)}
    if propose_collector is not None:
        # Lazy import: factory.importer imports this module at load, so
        # the tool's constructors are reached only at call time.
        from factory.importer import (
            PROPOSE_QUALIFIED_NAME,
            PROPOSE_TOOL_NAME,
            propose_server,
        )

        merged: dict[str, Any] = (
            dict(options.mcp_servers)
            if isinstance(options.mcp_servers, dict) else {}
        )
        merged[PROPOSE_TOOL_NAME] = propose_server(propose_collector)
        options.mcp_servers = merged
        options.allowed_tools = [*options.allowed_tools, PROPOSE_QUALIFIED_NAME]
    if scope_collector is not None:
        # Lazy import: factory.scoperequest imports this module, so the
        # tool's constructors are reached only at call time (the F-57
        # propose precedent). Only the SERVER attaches here: the
        # allowed_tools grant lives in ONE place — the implementer seat
        # config — exactly like the vent tool (a grant without a server
        # is inert, so a collector-less build is still correct).
        from factory.scoperequest import SCOPE_TOOL_NAME, scope_server

        merged: dict[str, Any] = (
            dict(options.mcp_servers)
            if isinstance(options.mcp_servers, dict) else {}
        )
        merged[SCOPE_TOOL_NAME] = scope_server(scope_collector)
        options.mcp_servers = merged
    if toolkit is not None:
        _apply_toolkit(options, toolkit)
    if cli_path is not None:
        options.cli_path = str(Path(cli_path).expanduser().resolve())
    if model is not None:
        options.model = model
    if resume is not None:
        # F-85: continue the SAME session (never fork) — the transcript
        # the CLI loads is what makes the repair turn cheap.
        options.resume = resume
        options.fork_session = False
    return options


@dataclass
class SessionRecord:
    """What a session recorded, distilled from the ResultMessage (WO F-06
    "Record" list). F-10 writes this into ``attempts[]``.

    ``vents`` (F-27) is the one field that never reaches ``attempts[]``:
    the vent tool's records, gathered in the sandboxed runner and carried
    out on this record's stdout channel; the orchestrator flushes them
    into the task's progress log. Empty when a session never vented —
    including every record built before F-27 (``from_dict`` defaults it).

    ``skills`` (F-22 AC-8) records the toolkit this session actually
    loaded, as ``<name>@<content-hash>`` — the staged, hash-verified
    items the session was configured with (the CLI offers no
    acknowledgement channel for skill *use*; hash-verified-at-load is
    the honest maximum, and it is what F-19 attributes failures
    against). Empty when the project declares no toolkit — as every
    record built before F-22 is (``from_dict`` defaults it).

    ``sandbox_bypass_denials`` (F-42 AC-5) counts the Bash calls this
    session made with ``dangerouslyDisableSandbox`` that the PreToolUse
    hook denied — the per-session number the orchestrator sums onto the
    attempt record and ``factory status`` totals for the week. Zero on
    every record built before F-42 (``from_dict`` defaults it).

    ``egress_denials`` (F-84 AC-3) counts the egress-policy refusals —
    WebSearch calls and install-class Bash commands the hooks denied —
    and follows the same accounting (attempt record sum, weekly total).
    Zero on every record built before F-84.

    ``permission_denials_dropped`` (F-56 AC-3) counts the denials past
    :data:`DENIAL_LIST_MAX` that did not fit the bounded list — with the
    per-entry truncation marked on each kept entry whose
    ``tool_input`` exceeded :data:`DENIAL_TOOL_INPUT_MAX_CHARS`. Zero on
    every record built before F-56 (``from_dict`` defaults it); the
    bounded form is what the entry writes and every consumer sees.

    ``proposed_tasks`` / ``propose_facts`` (F-57 AC-1) carry the importer
    seat's ``propose_task`` accepted set (first-proposal order) and its
    recorded bound-hits out of the sandbox — the same role ``vents``
    plays for the vent tool. Empty on every record built before F-57
    and on every session that ran no collector (``from_dict`` defaults
    them; ``_carry`` stamps them only when a collector was given).

    ``scope_requests`` (F-65 AC-3) carries the implementer seat's
    ``request_scope`` calls — the structured "this task needs a file
    outside its declared scope" channel. It is attacker-controlled
    surface like every record field: the parent validates it strictly
    (:func:`parse_scope_requests` — bounds, per-path shape refusals)
    and a request can only ESCALATE (``scope_change_needed``), never
    widen. Empty on every record built before F-65 and on every seat
    that ran no scope collector (``from_dict`` defaults it).

    ``api_status`` (F-122) is the provider's HTTP error status as DATA:
    the SDK's ``api_error_status`` of the call that ended the session,
    set whatever the result subtype is, beside the unchanged ``reason``
    (which names the subtype first and the status only when there is
    none). An int or None and nothing else — the dataclass renders any
    other shape None at construction, so no reader of a record, the file
    boundary's validator included, ever sees a forged string, bool or
    object here. None on every record built before F-122 (``from_dict``
    defaults it) and on every session that ended without an HTTP status
    (a wall-clock abort, a crash before any result). Where the record
    file is session-written the field is as forgeable as ``reason``; the
    quota requeue either can grant is bounded by F-64's free-requeue
    allowances.
    """

    seat: str
    status: str  # completed | failed | aborted
    reason: str | None = None
    num_turns: int | None = None
    subtype: str | None = None
    is_error: bool = False
    terminal_reason: str | None = None
    duration_ms: int | None = None
    session_id: str | None = None
    model: str | None = None
    models: list[str] = field(default_factory=list)
    tokens: dict[str, Any] | None = None
    total_cost_usd: float | None = None
    result: str | None = None
    permission_denials: list[Any] | None = None
    permission_denials_dropped: int = 0
    vents: list[dict[str, Any]] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    sandbox_bypass_denials: int = 0
    # F-84 AC-3: WebSearch calls and undeclared install commands the
    # PreToolUse hooks refused, the same style as
    # sandbox_bypass_denials — summed onto the attempt record and shown
    # in the weekly summary. Zero on every record built before F-84
    # (``from_dict`` defaults it).
    egress_denials: int = 0
    proposed_tasks: list[dict[str, Any]] = field(default_factory=list)
    propose_facts: list[dict[str, Any]] = field(default_factory=list)
    # F-57 review round 1 (S1): how many propose_task calls the session
    # made, accepted or refused — zero calls and all-refused calls lead
    # the factory to different places.
    propose_calls: int = 0
    # F-65 AC-3: the implementer's request_scope calls ({path, reason}),
    # parent-validated by parse_scope_requests before anything acts on
    # them — the record is session-written, so the field is bounds-and-
    # shape checked, never trusted.
    scope_requests: list[dict[str, Any]] = field(default_factory=list)
    # F-59 AC-4: the provider record ({kind, model, region |
    # endpoint_host}) and the session-REPORTED token usage ({input,
    # cache_read, cache_write, output}). The provider field is RE-STAMPED
    # by the parent's resolver spec on every path a record leaves
    # ``_run_prepared`` (R2-1): the in-sandbox carry sets the initial
    # value, but the record file is session-writable, so the parent's
    # overwrite is the fact. The usage
    # counts are telemetry like num_turns since F-64: validated
    # (non-negative ints; else unknown), never driving a decision.
    # NEVER a credential on either field (asserted by test_f59).
    provider: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    # F-122: the provider's HTTP error status (the SDK's
    # ``api_error_status``), whatever the result subtype is. An int or
    # None — enforced HERE, at the type's own boundary, so every
    # constructor path (the record built from a ResultMessage, the
    # record file, a stub) yields the same shape and the one record
    # validator below has nothing left to refuse on this field.
    api_status: int | None = None
    # F-133 AC-4: the credential gateway's host-side summary — how it
    # ended and what it saw (requests, statuses, hosts, paths,
    # refusals). Stamped by the PARENT when the session ends, like
    # ``provider``: the record file is session-written and is never
    # consulted for it. Never a credential: the gateway records none.
    gateway: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        # F-122: the status is data, never prose. A non-int (a forged
        # record file, an SDK shape nobody validated) is an UNKNOWN
        # status — None, never raw and never a crash — so a quota
        # decision falls back to today's text match exactly as if the
        # session had reported no status.
        if (isinstance(self.api_status, bool)
                or not isinstance(self.api_status, int)):
            self.api_status = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SessionRecord":
        return cls(**data)


# F-57 review round 3 (R3-1): the record file is session-writable, and
# ``from_dict`` is ``cls(**data)`` with no type checks — every consumer
# inherited whatever shapes a forged record carried (a non-string
# ``result`` crashed the importer's ``.strip``; a dict ``reason`` crashed
# the quota regex; a dict ``status`` was one repr away from printing the
# seat token). ONE validator, applied at the ONE place records enter the
# orchestrator (``_read_record`` / ``_read_record_quietly`` — every seat,
# not just the importer's) and, as defence in depth, wherever a caller
# consumes a record object it did not build itself (the importer's two
# session calls). ``num_turns``-style counts are non-bool ints >= 0.
# F-122: ``api_status`` has no row here on purpose — the dataclass itself
# renders a non-int None at construction (``SessionRecord.__post_init__``),
# so no constructed record can break that field's declared type.
_RECORD_STATUSES = ("completed", "failed", "aborted")
_RECORD_STR_OR_NONE = ("reason", "subtype", "terminal_reason", "session_id",
                       "model", "result")


def record_field_error(record: SessionRecord) -> str | None:
    """Why ``record`` cannot be a record this factory trusts — the first
    field that breaks its declared type, as ``"<field>: <problem>"``, or
    None when every field is sound. Checked by value, never by trust:
    the file a record travels by is written inside the sandbox."""

    def bad(field: str, problem: str) -> str:
        return f"{field}: {problem}"

    if not isinstance(record.seat, str) or not record.seat:
        return bad("seat", "not a non-empty string")
    if record.status not in _RECORD_STATUSES:
        # type-only, never the value: a forged status may carry the seat
        # token, and this message reaches the terminal.
        return bad("status", f"a {type(record.status).__name__} or an "
                             f"unknown status, not one of "
                             f"{list(_RECORD_STATUSES)}")
    for name in _RECORD_STR_OR_NONE:
        value = getattr(record, name)
        if value is not None and not isinstance(value, str):
            return bad(name, f"a {type(value).__name__}, not a string")
    for name in ("num_turns", "duration_ms"):
        value = getattr(record, name)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return bad(name, f"a {type(value).__name__}, not a "
                              "non-negative integer")
    if not isinstance(record.is_error, bool):
        return bad("is_error", "not a boolean")
    for name in ("permission_denials_dropped", "sandbox_bypass_denials",
                  "egress_denials", "propose_calls"):
        value = getattr(record, name)
        if (isinstance(value, bool) or not isinstance(value, int)
                or value < 0):
            return bad(name, f"a {type(value).__name__}, not a "
                              "non-negative integer")
    for name, item_type in (("models", str), ("skills", str),
                             ("vents", dict), ("proposed_tasks", dict),
                             ("propose_facts", dict), ("scope_requests", dict)):
        value = getattr(record, name)
        if not isinstance(value, list):
            return bad(name, f"a {type(value).__name__}, not a list")
        for item in value:
            if not isinstance(item, item_type):
                return bad(name, f"holds a {type(item).__name__}, not a "
                                  f"{item_type.__name__}")
    if record.tokens is not None and not isinstance(record.tokens, dict):
        return bad("tokens", f"a {type(record.tokens).__name__}, not an "
                             "object")
    if record.total_cost_usd is not None and (
        isinstance(record.total_cost_usd, bool)
        or not isinstance(record.total_cost_usd, (int, float))
    ):
        return bad("total_cost_usd", "not a number")
    if record.permission_denials is not None and not isinstance(
        record.permission_denials, list
    ):
        return bad("permission_denials",
                   f"a {type(record.permission_denials).__name__}, not a "
                   "list")
    # F-59 AC-4: provider/usage are dict-or-None; usage counts are the
    # F-64 telemetry rule (non-bool non-negative ints or None - a
    # forged count renders unknown downstream, never raw, never 0).
    if record.provider is not None and not isinstance(record.provider, dict):
        return bad("provider",
                   f"a {type(record.provider).__name__}, not an object")
    if record.usage is not None and not isinstance(record.usage, dict):
        return bad("usage", f"a {type(record.usage).__name__}, not an object")
    if isinstance(record.usage, dict):
        for name in ("input", "cache_read", "cache_write", "output"):
            value = record.usage.get(name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value < 0:
                return bad(f"usage.{name}",
                           f"a {type(value).__name__}, not a non-negative "
                           "integer")
    return None


# F-65 AC-3: the parent-side bounds for a session's scope requests. The
# record is session-written (the attacker's), so the field is validated
# HERE, strictly — an invalid request is treated as no request, with
# what was chosen reported, never a crash (a request can only ESCALATE,
# never widen, so trusting the survivors is safe; the TEXT stays
# attacker-controlled and every display of it passes
# :func:`factory.egress.escape_approval_text` — the F-63 spoof class).
SCOPE_REQUEST_MAX = 20
SCOPE_REQUEST_PATH_MAX = 1024
# A reason is a note, not a transcript: capped (seam-scrubbed first) at
# the vent tool's text cap by clean_request_text.


def parse_scope_requests(
    record: SessionRecord, secrets: "Sequence[str]" = ()
) -> "tuple[list[dict], list[str]]":
    """Validate a record's ``scope_requests`` the parent's way.

    Args:
        record: The session's record (any seat; only the implementer's
            is ever consulted).
        secrets: The caller's literal secrets (the run's seat token) —
            every surviving PATH and REASON, and every refusal line
            (they echo the path), passes the F-43 egress seam with them
            HERE. The in-sandbox collector's scrub cannot be trusted to
            have run: the record file is session-written (R1-2), so the
            parent scrubs whatever it reads regardless of provenance.

    Returns:
        ``(valid, refusals)`` — the well-formed ``{path, reason}``
        entries in call order (each seam-scrubbed, reason capped), and
        one human-readable refusal line per entry (or the whole list)
        that was dropped, saying why. A request list that is entirely
        invalid yields ``([], refusals)``: the round proceeds as if no
        request was filed (the fix-round machinery owns out-of-scope
        edits), and the refusals are reported so the owner sees what was
        ignored.
    """
    from factory.contract import scope_pattern_error

    secrets = check_secrets(secrets)

    def scrub(text: str) -> str:
        return scrub_session_text(text, secrets)

    raw = getattr(record, "scope_requests", None)
    if not isinstance(raw, list) or not raw:
        return [], []
    valid: list[dict] = []
    refusals: list[str] = []
    for index, entry in enumerate(raw, start=1):
        if len(valid) >= SCOPE_REQUEST_MAX:
            refusals.append(
                f"scope request {index} dropped: past the "
                f"{SCOPE_REQUEST_MAX}-request bound"
            )
            continue
        if not isinstance(entry, dict):
            refusals.append(
                f"scope request {index} dropped: not an object"
            )
            continue
        path, reason = entry.get("path"), entry.get("reason")
        if not isinstance(path, str) or not path.strip():
            refusals.append(
                f"scope request {index} dropped: no path"
            )
            continue
        problem = scope_pattern_error(path)
        if problem is not None:
            refusals.append(
                f"scope request {index} dropped: path "
                f"{scrub(path[:80])!r} {problem}"
            )
            continue
        if len(path) > SCOPE_REQUEST_PATH_MAX:
            refusals.append(
                f"scope request {index} dropped: path past "
                f"{SCOPE_REQUEST_PATH_MAX} chars"
            )
            continue
        if not isinstance(reason, str) or not reason.strip():
            refusals.append(
                f"scope request {index} dropped: no reason"
            )
            continue
        valid.append({
            "path": scrub(path),
            "reason": clean_request_text(reason, secrets),
        })
    return valid, refusals


def clean_request_text(text: str, secrets: "Sequence[str]" = ()) -> str:
    """One request reason through the F-43 egress seam, then capped —
    the vent-tool rule (redact before cap, so a cap never cuts a
    credential in half). Terminal control sequences strip here; the
    ESCAPE for approval-time display happens separately, at render."""
    text = scrub_session_text(text, secrets)
    if len(text) > VENT_TEXT_CAP:
        marker = " …[request truncated]"
        text = text[: VENT_TEXT_CAP - len(marker)] + marker
    return text


def _primary_model(model_usage: dict[str, Any] | None) -> str | None:
    """The model name out of ``model_usage`` — the entry with the most
    input+output tokens when the session touched several. Counts may come
    back null from the CLI; they weigh zero rather than crash."""

    def weight(name: str) -> int:
        # model_usage is None only when the caller returns early; the
        # ``or {}`` keeps the closure total either way (F-51/A-7).
        entry = (model_usage or {}).get(name) or {}
        return int(entry.get("inputTokens") or 0) + int(
            entry.get("outputTokens") or 0
        )

    return max(model_usage or {}, key=weight, default=None)


def _failure_reason(message: ResultMessage) -> str:
    if message.subtype and message.subtype.startswith("error"):
        return message.subtype
    status = getattr(message, "api_error_status", None)
    if status:
        return f"api_error_{status}"
    return message.subtype or "is_error"


def _usage_counts(usage: Any) -> "dict[str, Any] | None":
    """The F-59 AC-4 usage block out of the SDK's usage dict:
    ``{input, cache_read, cache_write, output}``, each a validated
    non-negative int or None (unknown) - the F-64 telemetry rule, so a
    forged or unparsable count renders unknown downstream, never 0 and
    never raw. None when the SDK reported nothing."""
    if not isinstance(usage, dict):
        return None
    def count(name: str) -> Any:
        value = usage.get(name)
        if isinstance(value, bool) or not isinstance(value, int) \
                or value < 0:
            return None
        return value
    block = {
        "input": count("input_tokens"),
        "cache_read": count("cache_read_input_tokens"),
        "cache_write": count("cache_creation_input_tokens"),
        "output": count("output_tokens"),
    }
    return block if any(v is not None for v in block.values()) else None


def _record_from(
    message: ResultMessage, seat: str, duration_ms: int
) -> SessionRecord:
    failed = message.is_error or (message.subtype or "").startswith("error")
    return SessionRecord(
        seat=seat,
        status="failed" if failed else "completed",
        reason=_failure_reason(message) if failed else None,
        num_turns=message.num_turns,
        subtype=message.subtype,
        is_error=message.is_error,
        terminal_reason=getattr(message, "terminal_reason", None),
        duration_ms=duration_ms,
        session_id=message.session_id,
        model=_primary_model(message.model_usage),
        models=sorted((message.model_usage or {}).keys()),
        tokens=message.usage,
        usage=_usage_counts(message.usage),
        total_cost_usd=message.total_cost_usd,
        result=message.result,
        permission_denials=getattr(message, "permission_denials", None),
        # F-122: the HTTP status as data, read off the message whatever
        # its subtype or is_error says (the pinned CLI sets it only on a
        # success-shaped error result; the Python SDK passes it through
        # on any shape). The dataclass keeps an int or None.
        api_status=getattr(message, "api_error_status", None),
    )


def _bound_permission_denials(record: SessionRecord) -> SessionRecord:
    """Bound ``permission_denials`` in place (F-56 AC-3) and return the
    record, so every exit path that carries a record ships the bounded
    form — the entry writes it, the orchestrator reads it, no consumer
    can be fed an unbounded list.

    The CLI reports each permission denial as a free-form entry (the
    SDK types it ``list[Any]``); a dict entry carrying ``tool_input``
    gets that ONE field capped at :data:`DENIAL_TOOL_INPUT_MAX_CHARS`
    (serialised first when it is not a string) and a visible
    ``tool_input_truncated: true`` marker beside it. Entries of any
    other shape pass through untouched — the list cap
    (:data:`DENIAL_LIST_MAX`) is the bound for them, with the overflow
    counted on ``permission_denials_dropped``. A denial list at or under
    both caps rides through byte-identical.
    """
    denials = record.permission_denials
    if not denials:
        record.permission_denials_dropped = 0
        return record
    bounded: list[Any] = []
    dropped = 0
    for entry in denials:
        if len(bounded) >= DENIAL_LIST_MAX:
            dropped += 1
            continue
        if isinstance(entry, dict) and "tool_input" in entry:
            entry = dict(entry)
            value = entry["tool_input"]
            text = value if isinstance(value, str) else json.dumps(
                value, ensure_ascii=False, default=str)
            if len(text) > DENIAL_TOOL_INPUT_MAX_CHARS:
                entry["tool_input"] = (
                    text[:DENIAL_TOOL_INPUT_MAX_CHARS])
                entry["tool_input_truncated"] = True
        # The per-entry bound covers EVERY shape (review round 1, finding
        # 3): a non-dict entry, or a dict whose other fields carry the
        # bulk, is replaced by its capped serialisation with the visible
        # marker — the total claim is then true for any input.
        text = json.dumps(entry, ensure_ascii=False, default=str)
        if len(text) > DENIAL_ENTRY_MAX_CHARS:
            entry = {
                "entry_truncated": True,
                "text": text[:DENIAL_TOOL_INPUT_MAX_CHARS],
            }
        bounded.append(entry)
    record.permission_denials = bounded
    record.permission_denials_dropped = dropped
    return record


# --------------------------------------------------- the F-30 stream tap --

def _content_text(content: Any) -> str:
    """Tool-result content as flat text: a string as-is, a block list by
    its text fields, anything else as JSON."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text") or block.get("content") or ""))
            else:
                parts.append(str(getattr(block, "text", "") or ""))
        return "\n".join(part for part in parts if part)
    return json.dumps(content, ensure_ascii=False, default=str)


def _tap_tool_calls(
    message: Any,
    pending: dict[str, dict[str, Any]],
    seat: str,
    token: str | None,
    sink: Callable[[dict[str, Any]], None],
    denied: "set[str] | None" = None,
    egress_denied: "dict[str, str] | None" = None,
) -> None:
    """Turn one SDK stream message into tool_call trace events (F-30).

    A ``tool_use`` block (id, name, input) opens a pending call with its
    arrival time; the matching ``tool_result`` block (tool_use_id) closes
    it as one event — tool name, args snippet, result snippet, ok,
    started/ended. Duck-typed like the vent tap: blocks are identified by
    the fields they carry, not by class, so server tool blocks trace too.
    The sink is never allowed to change the run (AC-5): a raising sink
    costs the event, never the session.

    ``denied`` (F-42 AC-5) is the bypass hook's set of denied
    tool_use_ids: a closed or flushed-open call whose id sits in it is
    stamped ``denied: "sandbox_bypass"``, so each denial lands in the
    trace as an explicit fact instead of being lost in a tool result.
    The id leaves the set as its event is written — one mark per denial.

    ``egress_denied`` (F-84 AC-3) is the same shape for the egress pair:
    id → tag (``"web_search"`` / ``"undeclared_install"``), stamped the
    same way so the refusal's REASON rides the trace event.
    """
    stamp = now_iso()
    for block in getattr(message, "content", None) or []:
        use_id = getattr(block, "tool_use_id", None)
        if use_id is not None:  # a tool_result closes its call
            use = pending.pop(str(use_id), None)
            if use is None:
                continue
            is_error = bool(getattr(block, "is_error", False))
            event = {
                "type": "tool_call",
                "seat": seat,
                "tool": use["tool"],
                "args": use["args"],
                "result": snippet(
                    _content_text(getattr(block, "content", None)), token),
                "ok": not is_error,
                "started": use["started"],
                "ended": stamp,
            }
            if denied is not None and str(use_id) in denied:
                event["denied"] = "sandbox_bypass"
                denied.discard(str(use_id))
            if egress_denied is not None and str(use_id) in egress_denied:
                event["denied"] = egress_denied.pop(str(use_id))
            with contextlib.suppress(Exception):
                sink(event)
            continue
        name = getattr(block, "name", None)
        block_id = getattr(block, "id", None)
        if name is not None and block_id is not None:  # a tool_use opens one
            pending[str(block_id)] = {
                "tool": str(name),
                "args": snippet(
                    json.dumps(getattr(block, "input", None) or {},
                               ensure_ascii=False, default=str),
                    token,
                ),
                "started": stamp,
            }


def stdout_trace_sink() -> Callable[[dict[str, Any]], None]:
    """The in-sandbox half of the F-30 transport: one prefixed, flushed
    stdout line per event, crossing the srt pipe as it happens (the trace
    path itself is not writable from inside the sandbox, by AC-1's
    design). The final record line is printed un-prefixed after these."""

    def sink(event: dict[str, Any]) -> None:
        print(STREAM_PREFIX + json.dumps(event, ensure_ascii=False, default=str),
              flush=True)

    return sink


def trace_line_forwarder(
    sink: Callable[[dict[str, Any]], None], *, secret: str | None = None,
    extra_secrets: "Sequence[str]" = (),
) -> Callable[[str], None]:
    """The orchestrator-side half of the transport: prefixed stdout lines
    back to events. The secret (the seat token) and every value in
    ``extra_secrets`` — F-133: the session's placeholder, which the sandbox
    holds and can print — are scrubbed from the raw line before parsing;
    foreign lines (the record, stray output) and malformed ones are
    ignored, never raised — transport can only lose events, never crash a
    run. Only ``tool_call`` crosses: the pipe is the sandbox's stdout,
    where anything inside can print a prefixed line, so no other event
    type — no forged terminal marker, no re-stamped phase — is taken on
    trust."""
    scrub = tuple(dict.fromkeys(
        value for value in (secret, *extra_secrets) if value))

    def forward(line: str) -> None:
        if not line.startswith(STREAM_PREFIX):
            return
        for value in scrub:
            line = scrub_literal(line, value)
        try:
            event = json.loads(line[len(STREAM_PREFIX):])
        except json.JSONDecodeError:
            return
        if isinstance(event, dict) and event.get("type") == "tool_call":
            sink(event)

    return forward


# -------------------------------------------------------------- the runner --

async def run_session(
    seat: str,
    prompt: str,
    cwd: Path,
    max_turns: int,
    timeout_min: float,
    *,
    query_fn: Any = None,
    env: "Mapping[str, str] | None" = None,
    base_url: str | None = None,
    token: str | None = None,
    provider: "Mapping[str, Any] | None" = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    protected: "Sequence[str]" = (),
    cli_path: Path | None = None,
    model: str | None = None,
    system_prompt: str | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
    vent_collector: VentCollector | None = None,
    trace_sink: Callable[[dict[str, Any]], None] | None = None,
    toolkit: dict | None = None,
    propose_collector: Any = None,
    scope_collector: Any = None,
    declared_dependencies: bool = False,
    resume: str | None = None,
) -> SessionRecord:
    """Run one seat's session and return what it recorded.

    Args:
        seat: Seat name (see :data:`SEATS`).
        prompt: The task prompt (the user message). The seat's *system*
            prompt is the assembled seat prompt (F-09) via ``system_prompt``,
            falling back to the (empty) seat config default.
        cwd: The run dir — the session's working directory.
        max_turns: Turn cap handed to the SDK.
        timeout_min: Wall-clock budget in minutes, enforced around the
            message stream only (paused outside the session: option
            building and record extraction don't consume it).
        query_fn: Injected ``query`` for tests (a fake async generator
            function with the SDK's keyword signature). Default: the real
            ``claude_agent_sdk.query``.
        env/base_url/token/timeout_ms: The seat env. ``env`` is the
            F-59 resolver's literal provider env (every sandboxed seat);
            the Anthropic-family ``base_url``/``token`` pair builds the
            same three names via :func:`session_env` (the in-process/
            test shape). There is NO default base URL: a caller that
            names neither has no provider. ``token`` doubles as the
            scrub secret when ``env`` is given (the credential the env
            carries); it may be empty for in-process fake runs that
            spawn no subprocess, and the real entry point refuses
            earlier when no credential exists.
        provider: The F-59 provider record stamped on this session's
            record (kind/model/region-or-endpoint_host, from the parent
            resolver's spec - never a credential, never the session's
            own claim: the parent re-stamps ITS attempt fields from ITS
            resolver regardless).
        protected: Protected-path globs for the hook.
        cli_path: Explicit Claude Code CLI path (inside the sandbox the
            ambient PATH can't be relied on).
        model: Optional model override.
        system_prompt: The assembled seat prompt (F-09), overriding the
            seat's static default.
        run_id/task_id: What a vent is recorded against (F-27 AC-2): the
            task's run, stamped into every ``vent(category, text)`` call
            this session's tool collects. Both seats get the tool whether
            or not the ids are known.
        vent_collector: Tests may pass the collector the session should
            use; default is a fresh one stamped with ``run_id``/``task_id``.
        trace_sink: F-30's live tap — a callable receiving one event dict
            per tool call as the stream yields it (before the result
            message; see :func:`_tap_tool_calls`). The sink is called
            defensively: a raising sink loses events, never the session.
            The sandboxed entry point passes :func:`stdout_trace_sink`;
            in-process callers pass a :class:`~factory.trace.TraceWriter`'s
            append (or anything else) directly.
        toolkit: F-22's staged toolkit spec (``{"staged": <path>,
            "items": [...]}``); staged and hash-verified outside, read
            here only. The record's ``skills`` lists what this session
            loaded as ``<name>@<content-hash>`` (AC-8), on every exit
            path.
        propose_collector: F-57 — the importer session's propose_task
            collector; its accepted set and bound-hit facts ride the
            record out (``proposed_tasks`` / ``propose_facts``) on every
            exit path. ``Any``-typed for the same cycle reason as in
            :func:`build_options`.
        scope_collector: F-65 — the implementer's request_scope
            collector. When None and the seat is the implementer, a
            fresh one is built here (the tool attaches for that seat
            alone); its requests ride the record out as
            ``scope_requests`` on every exit path. ``Any``-typed for
            the same cycle reason.
        declared_dependencies: F-84 — whether the task's contract
            declares ``dependencies`` (F-71). It rides to
            :func:`install_guard_hook`: False denies install-class Bash
            commands (installs come from the lock, in the F-73 setup
            that ran before this session); True leaves the guard inert —
            the session's network settings carry the registries and
            L0's dependency check judges the manifest. The WebSearch
            deny applies either way (every seat).
        resume: F-85 — a session id to CONTINUE (see
            :func:`build_options`): the ONE repair turn a seat whose
            verdict failed to parse gets, appending to the same
            conversation instead of a fresh session. None is every
            ordinary session.

    Returns:
        The record: ``completed`` / ``failed`` (with reason) / ``aborted``
        (wall clock). Never raises on a session outcome. Whatever the
        outcome, ``record.vents`` carries every vent collected up to that
        point (AC-3: venting never changes the outcome, and an aborted
        session's friction still reaches the log).
    """
    _seat(seat)  # unknown seat → SessionConfigError before anything runs
    if query_fn is None:
        query_fn = sdk_query
    if vent_collector is None:
        # F-43: the default collector carries this session's token as a
        # literal secret, so every vent is seam-scrubbed in-sandbox before
        # it crosses the boundary (the flush scrubs again outside).
        vent_collector = VentCollector(
            run_id=run_id or "", task_id=task_id or "", seat=seat,
            secrets=(token,) if token else (),
        )
    if scope_collector is None and seat == "implementer":
        # F-65 AC-3: the implementer's request_scope tool, attached by
        # seat (no spec plumbing needed — the seat names itself). Lazy
        # import: factory.scoperequest imports this module.
        from factory.scoperequest import ScopeCollector as _ScopeCollector

        scope_collector = _ScopeCollector(
            secrets=(token,) if token else (),
        )
    # F-42 AC-5: the denial state shared by the bypass hook (which counts
    # into it), this tap (which marks each denial onto its trace event)
    # and the record below (which carries the count out of the sandbox).
    bypass_denials = BypassDenials()
    # F-84 AC-3: the same shape for the egress pair — the WebSearch and
    # undeclared-install hooks count into it, the tap tags each denial's
    # trace event with its reason, and the record carries the count.
    egress_denials = EgressDenials()
    options = build_options(
        seat,
        cwd,
        max_turns,
        env=env,
        base_url=base_url,
        token=token,
        timeout_ms=timeout_ms,
        protected=protected,
        cli_path=cli_path,
        model=model,
        system_prompt=system_prompt,
        vent_collector=vent_collector,
        toolkit=toolkit,
        bypass_denials=bypass_denials,
        propose_collector=propose_collector,
        scope_collector=scope_collector,
        egress_denials=egress_denials,
        declared_dependencies=declared_dependencies,
        resume=resume,
    )

    def _carry(record: SessionRecord) -> SessionRecord:
        # Every exit path ships the vents (F-27 AC-3): outcome untouched,
        # friction never lost — including aborts.
        record.vents = list(vent_collector.vents)
        # ...and the bounded denial list (F-56 AC-3): the bound is applied
        # where the record is BUILT, so whatever carries it — the file the
        # entry writes, the in-process return — is already the bounded
        # form every consumer sees.
        _bound_permission_denials(record)
        # ...and the loaded-toolkit stamp (F-22 AC-8): what the session
        # was configured with rides out whatever the outcome, so F-19
        # can attribute failures to toolkit versions.
        record.skills = [
            f"{item['name']}@{item['content_hash']}"
            for item in (toolkit or {}).get("items") or []
        ]
        # ...and the bypass-denial count (F-42 AC-5): whatever the
        # outcome, the attempts the session made to leave the sandbox
        # reach the attempt record, not only the trace.
        record.sandbox_bypass_denials = bypass_denials.count
        # ...and the egress-denial count (F-84 AC-3): whatever the
        # outcome, the WebSearch calls and undeclared install attempts
        # the hooks refused reach the attempt record, not only the trace.
        record.egress_denials = egress_denials.count
        # ...and the propose tool's accepted set (F-57 AC-1): whatever
        # the outcome, the tasks the session proposed through the tool
        # ride out with it — an aborted session's partial set included.
        if propose_collector is not None:
            record.proposed_tasks = propose_collector.tasks()
            record.propose_facts = propose_collector.facts()
            record.propose_calls = propose_collector.calls
        # ...and the scope requests (F-65 AC-3): whatever the outcome,
        # the request_scope calls the implementer made ride out — the
        # parent validates and escalates; nothing here widens anything.
        if scope_collector is not None:
            record.scope_requests = list(scope_collector.requests)
        # ...and the provider record (F-59 AC-4): kind/model/region-or-
        # endpoint_host from the parent resolver's spec, whatever the
        # outcome. NEVER a credential; and the parent's own attempt
        # fields come from ITS resolver, not from this record - the
        # session cannot claim a different provider to any effect.
        if provider is not None:
            record.provider = dict(provider)
        return record

    result_message: ResultMessage | None = None
    stream = None
    # F-30: tool_use blocks seen in the stream, not yet closed by their
    # tool_result — flushed as open-call events on every exit path below.
    pending_calls: dict[str, dict[str, Any]] = {}
    # F-118 AC-4: what the stream has OBSERVED so far — the per-assistant-
    # message usage the SDK exposes (each message carries the API's usage
    # object for its own response) and the model that produced them.
    # Nothing but the wall-clock abort reads these: a completed session's
    # ResultMessage is the record's source, exactly as before.
    #
    # R1-A1 (review round 1): the CLI streams ONE API reply as several
    # AssistantMessages — one per content block — all repeating the same
    # ``message_id`` and an identical usage dict (verified on a real GLM
    # transcript: 579 entries, 333 distinct ids, 246 identical repeats),
    # so usage is keyed BY MESSAGE ID and counted once per id: per key
    # the MAX across that id's events (repeats are identical; a partial
    # update can only grow), summed across distinct ids at the abort. A
    # message with no ``message_id`` counts once as itself. A count an
    # event reports that is not a validated non-negative int poisons its
    # key FOR ITS ID, sticky (the F-64 telemetry rule): a forged count
    # renders unknown, never a sum.
    stream_usage_ids: "dict[Any, dict[str, Any]]" = {}
    stream_model: str | None = None
    # One window per process, ever (review round 2): a second session
    # opening while the first's window is live would save the first's
    # STRIPPED environment and restore it last — permanently deleting the
    # orchestrator's credentials. Refuse loudly instead; sessions in one
    # process are serial (the F-10 loop is).
    global _WINDOW_OPEN  # noqa: PLW0603 — module-level window ownership
    if _WINDOW_OPEN:
        raise SessionConfigError(
            "another session's environment window is already open in this "
            "process — sessions must run serially in one process (the F-10 "
            "loop does); overlapping them would corrupt the orchestrator "
            "environment."
        )
    _WINDOW_OPEN = True
    try:
        # Window the process env for the session's life: the SDK merges ALL
        # of os.environ into the Claude Code subprocess, so without this a
        # direct (unsandboxed) call hands the CLI every orchestrator secret.
        # Restored in the finally — the orchestrator process continues
        # unchanged. Inside the sandbox the ambient env is already scrubbed;
        # the window is then a no-op that still holds (and keeps the proxy
        # vars the session needs).
        saved_env = _window_environ(options.env)
        try:
            started = time.monotonic()
            deadline = started + timeout_min * 60.0
            try:
                stream = query_fn(prompt=prompt, options=options)
                iterator = stream.__aiter__()
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _WallClock()
                    try:
                        message = await asyncio.wait_for(
                            iterator.__anext__(), timeout=remaining
                        )
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError as exc:
                        raise _WallClock() from exc
                    if isinstance(message, AssistantMessage):
                        # The turn a vent lands in (F-27): distinct message
                        # ids counted, and each vent re-stamped with the
                        # turn of its own tool_use block (VentCollector).
                        vent_collector.observe(message)
                        # F-118 AC-4: observe the message's usage and
                        # model — the only source a wall-clock abort has
                        # (the ResultMessage never arrives). Subagent
                        # messages count too: their tokens are spend
                        # whether or not they advance the turn. R1-A1:
                        # keyed by message id — one API reply arrives as
                        # several events repeating the id, so only the
                        # id's own bucket (per key the max of its valid
                        # values, a poison sticky) is counted, never each
                        # event. A message with no id counts once as
                        # itself (a fresh unique key).
                        observed = getattr(message, "usage", None)
                        if isinstance(observed, dict):
                            mid = getattr(message, "message_id", None)
                            bucket_key = mid if isinstance(mid, str) \
                                and mid else object()
                            bucket = stream_usage_ids.setdefault(
                                bucket_key, {})
                            for source, name in (
                                    ("input_tokens", "input"),
                                    ("cache_read_input_tokens",
                                     "cache_read"),
                                    ("cache_creation_input_tokens",
                                     "cache_write"),
                                    ("output_tokens", "output")):
                                if source not in observed:
                                    continue  # unobserved, not unknown
                                value = observed.get(source)
                                if isinstance(value, bool) \
                                        or not isinstance(value, int) \
                                        or value < 0:
                                    bucket[name] = None  # sticky poison
                                elif name in bucket and bucket[name] \
                                        is not None:
                                    bucket[name] = max(bucket[name], value)
                                elif name not in bucket:
                                    bucket[name] = value
                        reported_model = getattr(message, "model", None)
                        if isinstance(reported_model, str) and reported_model:
                            stream_model = reported_model
                    if trace_sink is not None:
                        # F-30: the stream is tapped as it flows — a
                        # tool_call event is on the wire before the
                        # stream yields its ResultMessage (AC-2); a call
                        # the bypass hook denied is marked as it closes
                        # (F-42 AC-5), and so is each egress denial,
                        # tagged with its reason (F-84 AC-3).
                        _tap_tool_calls(message, pending_calls, seat,
                                        token, trace_sink,
                                        denied=bypass_denials.denied,
                                        egress_denied=egress_denials.denied)
                    if isinstance(message, ResultMessage):
                        result_message = message
            except _WallClock:
                # F-118 AC-4: the abort record keeps what the stream
                # observed — the turns the vent collector counted, the
                # per-message-id usage summed across DISTINCT ids
                # (R1-A1: one reply's repeated events count once) and
                # the model — so a cut-off session's spend is estimable
                # downstream (priced from the registry's table, marked
                # estimated). A session aborted before any assistant
                # message keeps today's unknowns: no usage, no model,
                # no invented zeroes.
                observed_usage: dict[str, Any] | None = None
                if stream_usage_ids:
                    totals: dict[str, Any] = {}
                    for bucket in stream_usage_ids.values():
                        for name, value in bucket.items():
                            if value is None:
                                totals[name] = None  # one poison, sticky
                            elif name not in totals:
                                totals[name] = value
                            elif totals[name] is not None:
                                totals[name] += value
                            # else: already poisoned — stays None
                    if any(value is not None for value in totals.values()):
                        observed_usage = totals
                return _carry(SessionRecord(
                    seat=seat,
                    status="aborted",
                    reason="wall_clock",
                    duration_ms=int((time.monotonic() - started) * 1000),
                    num_turns=vent_collector.turn,
                    model=stream_model,
                    usage=observed_usage,
                ))
            except ClaudeSDKError as exc:
                # F-83 AC-2 (F-74 AC-1's usage half, taken over): the
                # SDK can RAISE after the stream already delivered its
                # ResultMessage — ``ResultError`` on error_max_turns,
                # error_during_execution, an API error result — and the
                # wo21 run 20261114T134530Z-f49bb7 lost a 60-turn
                # verifier session's turns, model, usage and cost to
                # exactly this path. The delivered message is the
                # evidence: build the record FROM it (status failed, the
                # message's own reason beside the raise's type), keeping
                # every telemetry field a completed session carries. A
                # raise with NO message delivered keeps today's bare
                # record — its usage renders unknown downstream, never
                # 0 (the F-64 telemetry rule).
                duration = int((time.monotonic() - started) * 1000)
                if result_message is not None:
                    record = _record_from(result_message, seat, duration)
                    if record.status != "failed":
                        record.status = "failed"
                        record.reason = f"{type(exc).__name__} after result"
                    else:
                        record.reason = (
                            f"{record.reason} "
                            f"(then {type(exc).__name__})")[:200]
                    return _carry(record)
                return _carry(SessionRecord(
                    seat=seat,
                    status="failed",
                    reason=f"{type(exc).__name__}: {exc}",
                    duration_ms=duration,
                    # F-122: a ResultError is the SDK's second carrier of
                    # the same status (its own ``api_error_status`` when
                    # the result frame never reached the stream).
                    api_status=getattr(exc, "api_error_status", None),
                ))
            finally:
                # Every exit path closes the stream (review round 2): the
                # three explicit calls missed non-SDK raises, which
                # propagate by design — a bug must not also leak the CLI
                # subprocess. The close runs while the window is still up;
                # a refusal from an unwinding generator is suppressed.
                # First, F-30: a stream that ended (or died) without a
                # result for every call still traces the calls it opened —
                # started, no result, ok unknown. An aborted turn's
                # evidence rides out with everything else.
                if trace_sink is not None and pending_calls:
                    for use_id, use in pending_calls.items():
                        event = {
                            "type": "tool_call",
                            "seat": seat,
                            "tool": use["tool"],
                            "args": use["args"],
                            "result": None,
                            "ok": None,
                            "started": use["started"],
                            "ended": None,
                        }
                        if use_id in bypass_denials.denied:
                            # F-42 AC-5: a stream that died before the
                            # result still traces the denial — the attempt
                            # is the fact, the result only decorates it.
                            event["denied"] = "sandbox_bypass"
                            bypass_denials.denied.discard(use_id)
                        if use_id in egress_denials.denied:
                            # F-84 AC-3: the same flush-open rule for the
                            # egress denials, tagged with their reason.
                            event["denied"] = egress_denials.denied.pop(
                                use_id)
                        with contextlib.suppress(Exception):
                            trace_sink(event)
                await _close_stream(stream)
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
    finally:
        _WINDOW_OPEN = False

    duration_ms = int((time.monotonic() - started) * 1000)
    if result_message is None:
        return _carry(SessionRecord(
            seat=seat,
            status="failed",
            reason="no_result_message",
            duration_ms=duration_ms,
        ))
    return _carry(_record_from(result_message, seat, duration_ms))


async def _close_stream(stream: Any) -> None:
    """Close the SDK stream (its aclose tears down the CLI subprocess).
    An already-closed or unwinding generator may refuse; that refusal is
    suppressed — closing is cleanup, never the failure being reported."""
    aclose = getattr(stream, "aclose", None)
    if aclose is None:
        return
    try:
        await asyncio.wait_for(aclose(), timeout=10)
    except (Exception, asyncio.CancelledError):
        pass


# ------------------------------------------------- the sandboxed entry point --

def _bundled_cli() -> Path | None:
    """The Claude Code CLI bundled inside the pinned claude_agent_sdk
    package (platform wheels ship the native binary; verified for macOS
    and manylinux). This is THE pinned CLI: the SDK pin fixes its version,
    unlike the auto-updating native install on PATH. Sandboxed sessions
    run it and nothing else; an explicit ``cli_path`` still wins for
    tests, but is never resolved from PATH or ~/.local/bin implicitly."""
    import claude_agent_sdk

    name = "claude.exe" if sys.platform == "win32" else "claude"
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / name
    return bundled if bundled.exists() else None


def probe_session_interpreter(
    profile: dict,
    *,
    srt_bin_path: Path | None = None,
    timeout_sec: float = 60.0,
) -> None:
    """One sandboxed proof that the session interpreter can import the SDK.

    The session entry runs ``sys.executable -c`` inside srt with the home
    denied. A venv interpreter whose own files the settings don't
    re-allow starts as its bare base interpreter and dies on
    ``ModuleNotFoundError: No module named 'claude_agent_sdk'`` one full
    session too late — after the attempt is spent (run
    20261029T130912Z-1e4eb9: F-31 lost 1 of 3 attempts to exactly
    that). This probe runs the same import, through the same
    settings-builder a real session uses — the project profile (its
    docs/network allowlists) and a toolchain that includes the bundled
    CLI — BEFORE anything is recorded: a failure raises
    :class:`~factory.runs.RunError` naming the interpreter and the fix —
    a clean environment refusal that spends no attempt, the same class
    the orchestrator already uses for environment failures (network git
    timeouts, merge pathologies), caught and printed by the CLI.

    What the probe deliberately does NOT replicate: the staged runner
    dir (the entry bootstrap's ``allow_read``) — the SDK lives in the
    interpreter's own site-packages, not the runner, and that was the
    failing import; and the seat token/base URL, which reach the child
    as env and select no filesystem surface. The endpoint in the
    settings carry the profile's own provider hosts (the F-59 resolver,
    ``seat=None`` — zai for a self project), the same hosts a session of
    that profile gets.

    Args:
        profile: The loaded ``project.yaml`` mapping (allowlists).
        srt_bin_path: srt override for tests (still pin-checked).
        timeout_sec: Wall-clock cap for the probe.

    Raises:
        RunError: The sandboxed interpreter cannot import
            ``claude_agent_sdk`` — the message names the interpreter and
            the fix.
        SandboxError: srt is missing or unpinned (from :func:`ensure_srt`
            inside :func:`run_sandboxed`).
    """
    with tempfile.TemporaryDirectory(prefix="factory-sdk-probe-") as tmp:
        root = Path(tmp)
        # Canonical runs layout so build_settings derives the factory
        # root (its holdouts deny must name a real path shape).
        run_dir = root / "runs" / "probe" / "sdk-import"
        run_dir.mkdir(parents=True)
        settings = build_settings(
            profile, run_dir,
            model_endpoint=resolve_provider(profile, None).egress_hosts,
            # _bundled_cli() is a Path here or the probe cannot run at
            # all; the cast keeps the [None] impossible shape typed away.
            # F-40: the profile's toolchain rides the same list a real
            # session's settings carry.
            toolchain=default_toolchain(
                extra=[*profile_toolchain(profile),
                       *cast("list[Path]", [_bundled_cli()])]),
            # F-84: the session shape — the probe replicates what a real
            # session's settings allow, and a session reaches the
            # registries only through a declared-deps contract.
            drop_network_allowlist=True,
        )
        settings_path = run_dir / "probe-settings.json"
        write_settings(settings, settings_path)
        proc = run_sandboxed(
            [sys.executable, "-c", "import claude_agent_sdk"],
            run_dir,
            settings_path,
            timeout=timeout_sec,
            srt_bin_path=srt_bin_path,
        )
    if proc.returncode != 0:
        raise RunError(
            f"the sandboxed session interpreter cannot import "
            f"claude_agent_sdk ({sys.executable}, exit {proc.returncode}): "
            f"{proc.stderr.strip()[:800] or proc.stdout.strip()[:800]} — "
            "the sandbox denies $HOME, so a venv interpreter needs its own "
            "pyvenv.cfg and site-packages re-allowed "
            "(factory.sandbox._toolchain_allowread); run factory from the "
            "venv with the SDK installed, or reinstall it there"
        )


def run_session_sandboxed(
    seat: str,
    prompt: str,
    run_dir: Path,
    profile: dict,
    *,
    factory_root: Path | None = None,
    settings_path: Path | None = None,
    max_turns: int,
    timeout_min: float,
    role: str | None = None,
    config: "Any" = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    protected: "Sequence[str]" = (),
    model: str | None = None,
    system_prompt: str | None = None,
    cli_path: Path | None = None,
    srt_bin_path: Path | None = None,
    teardown_grace_sec: float = 120.0,
    run_id: str | None = None,
    task_id: str | None = None,
    trace_sink: Callable[[dict[str, Any]], None] | None = None,
    toolkit: dict | None = None,
    propose: dict | None = None,
    deny_read: "Sequence[Path]" = (),
    scratch_files: "Mapping[str, str] | None" = None,
    declared_dependencies: bool = False,
    resume: str | None = None,
) -> SessionRecord:
    """Run one session with the whole runner process inside the F-05 sandbox.

    Execs the entry bootstrap (see :func:`_entry_bootstrap`) under srt —
    the SDK's Claude Code subprocess inherits the confinement, and it is
    the **bundled, version-pinned CLI** (finding 5): an explicit
    ``cli_path`` wins for tests, but nothing is ever auto-discovered from
    PATH or ~/.local/bin. The settings come from the project profile plus
    one deliberate carve-out: the staged runner dir (holding the factory
    package copy and the session spec) is re-allowed for reading — the
    rest of the repo (prompts, schemas, validator docs) stays unreadable
    to the session, and the spec never touches the clone (finding 6).

    Args:
        run_dir: The run dir (the F-05 clone); the session's cwd.
        profile: The project profile (docs/network allowlists).
        factory_root: Explicit factory root; when omitted it is derived
            (with the layout asserted) from
            ``<root>/runs/<project>/<run-id>``.
        settings_path: Where the srt settings go. Default: the RunDir
            convention ``<factory_root>/sandbox/<project>-<run-id>.json``
            — the same path ``cleanup_run`` removes, whether factory_root
            was passed or derived (finding 2).
        max_turns/timeout_min: Handed to the session. The *outer*
            run_sandboxed wall clock is ``timeout_min`` plus
            ``teardown_grace_sec`` so the in-session clock fires first.
        system_prompt: The assembled seat prompt (F-09) — text, never a
            path: the repo (prompts included) is unreadable inside the
            sandbox, so the orchestrator assembles it outside.
        The credential is NEVER a parameter (R1-2): the resolver looks
        it up per kind (keychain ``factory-<kind>``, then the per-kind
        ambient rule). No credential for the seat's own provider →
        :class:`SessionConfigError` (refuses to start a session that
        cannot authenticate — never a fallback to another provider);
        tests drive the keychain/env seam.
        cli_path: Explicit CLI override (tests). Default: the SDK's
            bundled binary; missing bundle → SessionConfigError rather
            than silently running an unpinned CLI.
        trace_sink: F-30's live trace — every tool_call event the runner
            observes inside the sandbox is handed to this callable as its
            prefixed stdout line arrives (see :func:`trace_line_forwarder`);
            None runs the session untraced.
        toolkit: F-22 — the seat's resolved toolkit (from
            :func:`factory.toolkit.resolve_toolkit`). Staged into a
            read-only copy next to the settings (outside the clone, the
            runner-staging pattern) and carried in the spec; None gives
            the pre-F-22 session shape (no skills, no MCP servers).
        propose: F-57 — the importer's propose_task configuration
            (``{"project", "schema", "record_paths"}``), carried in the
            spec so the sandboxed entry builds the session's collector
            and attaches the tool; None runs the session without it.
        deny_read: F-57 review round 1 (F3) — extra paths denied for
            reading in the session's srt settings (resolved). The repair
            seat denies the source repo it must not re-read.
        scratch_files: ``{bare filename: text}`` staged into the
            session's writable scratch — its ``$TMPDIR`` — before the
            session starts (F-12 round 2: the importer stages the
            narrowed proposal schema there, because the session's clone
            is the target repo and has no schema/ of its own). Guard
            seats only (reviewer/verifier): without the guard the
            writable scratch is the clone's own ``run/.tmp``, and a
            staged file could ride that seat's diff — refused. The
            scratch is cleaned with the run; names must be bare
            filenames (no path), or the session refuses to start.
        declared_dependencies: F-84 — whether the task's contract
            declares ``dependencies`` (F-71). It shapes BOTH halves of
            the session's confinement: the srt settings drop the
            profile's ``network_allowlist`` (the package registries)
            when False, and the in-sandbox install guard denies
            install-class Bash commands. True keeps the registries
            reachable and the guard inert — L0's dependency check
            judges the manifest, as today. WebSearch is denied for
            every seat either way (owner decision, 2026-11-15). The
            seats with no task contract of their own (the importer's,
            the pre-approval contract review) take the default False —
            an unapproved contract grants nothing.
        resume: F-85 — a session id to CONTINUE (the repair turn a seat
            whose verdict failed to parse gets). The session's
            transcript must still be in the scratch HOME this call
            resolves: a fan-out seat's repair passes that seat's own
            settings path (see :func:`fanout_seat_settings`); a
            single-session seat (the verifier) reuses the run's own.
            None is every ordinary session.

    Returns:
        The session's record (any status — completed/failed/aborted are
        all recorded outcomes). For the reviewer seat the record is forced
        to ``failed`` with reason :data:`REVIEWER_MUTATION` if HEAD or the
        working tree changed during the session (the workspace is restored
        first, so nothing the reviewer wrote survives).

    Raises:
        SessionConfigError: No token, no bundled CLI, an underivable
            layout, or an unreadable run-dir git state (reviewer seat).
        SessionRecordError: The entry ran but its record file is missing,
            unreadable, or not a valid record (F-56 AC-2) — the message
            names the srt exit code, the signal if any, srt's own kill
            report if it made one, a scrubbed stderr tail, and the saved
            full streams. A subclass of SessionConfigError, so every
            existing except still catches it.
        subprocess.TimeoutExpired: The outer wall clock expired — the
            runner process itself hung past its teardown grace. A record
            already written by then is returned instead (a completed
            session is never lost to what happened around it); only a
            recordless timeout raises, carrying the failure helper's
            facts as a note.
    """
    # F-59: the ONE resolver decides the provider for this seat (the
    # profile's own block, or the seat's owner-allowed override) and the
    # credential that goes with it. NO default URL, NO cross-provider
    # fallback, and NO caller-supplied raw credential (R1-2: an opaque
    # token cannot be bound to a kind, so the constructor takes none —
    # tests drive the keychain/env seam): a client project with no
    # credential for ITS provider refuses here, naming the provider and
    # its keychain item.
    try:
        # F-100: the ONE role resolver — the registry's stack, the
        # AC-3 guard and the restriction answers — through the config
        # the caller carries (None: the default registry).
        from factory.models import resolve_role as _resolve_role
        from factory.models import seat_role

        spec = _resolve_role(
            profile, config, role if role is not None else seat_role(seat))
    except ProviderError as exc:
        raise SessionConfigError(str(exc)) from exc
    # F-133: a kind the credential gateway cannot carry (Bedrock until
    # F-120) is refused HERE, by name, before this entry's own credential
    # lookup — so a bedrock seat always meets the one message, whether
    # or not its keychain item exists, and the real token is never put
    # in a session's env instead. (The fan-out has its own entry; the
    # same refusal stands at its seam, in _run_prepared.)
    refusal = gateway_refusal(spec.kind)
    if refusal is not None:
        raise SessionConfigError(refusal)
    credential = provider_token(spec.kind, base_url=spec.base_url)
    if not credential:
        raise SessionConfigError(
            f"no {spec.kind} credential available: create the keychain "
            f"item with `security add-generic-password -s "
            f"{keychain_service(spec.kind)} -w <key>`"
            + (" (or run where ANTHROPIC_AUTH_TOKEN names this "
               "provider's endpoint)" if spec.kind != "bedrock"
               else " (or run where AWS_BEARER_TOKEN_BEDROCK is set)")
            + ". The factory refuses to start a session that cannot "
            "authenticate - and never falls back to another provider."
        )

    run_dir = Path(run_dir)
    # Settings path first (derived once): the reviewer's scratch sibling and
    # the staged runner both hang off its name.
    factory_root, settings_path = _derive_settings_path(
        run_dir, factory_root, settings_path
    )

    # Reviewer integrity (owner review rounds 2 and 4): the reviewer — and,
    # since F-38, the verifier, which judges the reviewers' findings, and
    # since F-72 the arbiter, which rules on repeated findings, and since
    # F-80 the contract reviewer — gets a
    # read-only sandbox and a workspace guard (branch, HEAD, tree,
    # refs, ignored files; see _GitState). The scratch links exist
    # BEFORE the baseline so their (untracked) presence can never look
    # like a mutation between the two snapshots.
    review_guard = seat in GUARD_SEATS
    reviewer_writable: tuple[Path, ...] = ()
    baseline: _GitState | None = None
    record: SessionRecord | None = None
    if scratch_files and any(Path(name).name != name for name in scratch_files):
        raise SessionConfigError(
            f"scratch file names must be bare filenames, got "
            f"{sorted(scratch_files)!r} — staging must never write outside "
            "the session's tmp."
        )
    if scratch_files and not review_guard:
        # Round-3 review nit: staging into run/.tmp — the clone itself —
        # for a non-guard seat would put orchestrator files inside that
        # seat's workspace, where they could ride its diff. No caller
        # does this today; refuse so the path never exists.
        raise SessionConfigError(
            "scratch_files needs the reviewer/verifier guard: without it "
            "the writable scratch is the clone's own run/.tmp, and a "
            "staged file could ride that seat's diff."
        )
    # Everything from the scratch symlinks on sits inside try/finally (review
    # round 4): a setup failure must still tear the links down, and the
    # integrity backstop must run on EVERY exit path, timeouts and missing
    # records included, not only after a record parses.
    try:
        if review_guard:
            reviewer_writable = _reviewer_scratch(Path(settings_path), run_dir)
            baseline = _git_state(run_dir)
            _stage_scratch_files(scratch_files, reviewer_writable[1])
        record = _run_prepared(
            seat, prompt, run_dir, profile, settings_path,
            factory_root=factory_root, max_turns=max_turns,
            timeout_min=timeout_min, spec=spec,
            timeout_ms=timeout_ms,
            protected=protected, model=model, role=role, config=config,
            system_prompt=system_prompt,
            cli_path=cli_path, srt_bin_path=srt_bin_path,
            teardown_grace_sec=teardown_grace_sec,
            read_only=review_guard, writable_roots=reviewer_writable,
            run_id=run_id, task_id=task_id, trace_sink=trace_sink,
            toolkit=toolkit, propose=propose, deny_read=deny_read,
            declared_dependencies=declared_dependencies,
            resume=resume,
        )
    finally:
        try:
            # The reviewer-integrity backstop: whatever happened in the
            # session, the workspace must be exactly what it was before. A
            # mutation fails the review (the verdict text of a reviewer that
            # changed the code is not evidence) and is undone, so nothing it
            # wrote can ride the branch F-10 pushes. On an exception path
            # the restore runs and the original exception still propagates.
            if baseline is not None and _git_state(run_dir) != baseline:
                _restore_workspace(run_dir, baseline)
                if record is not None:
                    record.status = "failed"
                    record.reason = REVIEWER_MUTATION
        finally:
            if review_guard:
                _teardown_reviewer_scratch(run_dir)
    # Every path that reaches the return produced a record (the None
    # sentinel is consumed by the carry/teardown above) — the repo's
    # impossible-state assert, same as state.py's table asserts.
    assert record is not None
    return record


def _stage_scratch_files(
    files: "Mapping[str, str] | None", tmp: Path
) -> None:
    """Stage orchestrator-side files into the session's writable scratch.

    The session's ``$TMPDIR`` (run_sandboxed prefixes it onto its
    command) is the reviewer scratch — outside the clone, so nothing
    staged here can trip the workspace-integrity guard, and cleaned with
    the run. The importer stages its narrowed proposal schema here
    (F-12 round 2): the session's clone is the *target* repo and has no
    schema/ of its own, and the self-check the prompt commands must
    read the file from where the prompt says it is.

    Names are validated bare by the caller; the write is plain text —
    staging runs before the sandbox exists, orchestrator-side.
    """
    if not files:
        return
    tmp.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (tmp / name).write_text(content, encoding="utf-8")


def _derive_settings_path(
    run_dir: Path, factory_root: Path | None, settings_path: Path | None
) -> "tuple[Path | None, Path]":
    """The run's base settings location: ``(factory_root, settings_path)``.

    run_session_sandboxed's derivation in one place, so the fan-out
    derives the same sibling layout (scratch/runner/settings names hang
    off the settings path's name). ``factory_root`` stays None when it was
    None and an explicit settings path was given (callers downstream
    derive their own).
    """
    if settings_path is None:
        if factory_root is None:
            runs_root = run_dir.parent.parent
            if runs_root.name != "runs":
                raise SessionConfigError(
                    f"cannot derive the factory root from {run_dir}: its layout "
                    "is not runs/<project>/<run-id>. Pass factory_root "
                    "explicitly, or the settings would land in a directory "
                    "cleanup_run never looks at."
                )
            factory_root = runs_root.parent
        # F-62 AC-3: the project component of the run dir's own layout
        # is revalidated — the run dir may come from a caller (the
        # importer's repair workspace names the queue's project).
        settings_path = sandbox_settings_path(
            factory_root, run_dir.parent.name, run_dir.name
        )
    return (
        Path(factory_root) if factory_root is not None else None,
        Path(settings_path),
    )


def run_settings_base(run_dir: Path, factory_root: Path | None) -> Path:
    """The run's base settings path (``<sandbox>/<project>-<run-id>.json``)
    — the name every fan-out sibling and the verifier's own scratch hang
    off. F-85: the orchestrator derives it to resume a seat's repair
    turn in that seat's own HOME; it is the same derivation
    :func:`run_session_sandboxed` makes, in one place so the two can
    never drift."""
    _, settings = _derive_settings_path(Path(run_dir), factory_root, None)
    return settings


def fanout_seat_settings(base: Path, seat: str, ordinal: int) -> Path:
    """The per-session settings path the fan-out derives for a seat's
    ``ordinal``-th session of its type (``<base>-r1.json``, ``-v1.json``,
    …) — the ONE derivation both :func:`_fanout_sandboxed` and the
    orchestrator's F-85 repair use, so a repair call reuses exactly the
    settings whose ``-scratch`` HOME holds that seat's transcript."""
    prefix = "r" if seat == "reviewer" else "v"
    return Path(base).with_name(f"{Path(base).name}-{prefix}{ordinal}.json")


def sweep_fanout_scratch(base: Path) -> None:
    """Remove every kept fan-out scratch dir under ``base`` (F-85).

    A fan-out asked to ``keep_scratch`` leaves each seat's HOME alive so
    the parent can resume a repair turn in it; once the round has parsed
    every verdict (and run every repair it will), the caller sweeps them
    here — restoring the F-38 teardown contract in the normal flow. The
    crash backstop is unchanged: ``cleanup_run`` globs the same prefix.
    """
    for path in Path(base).parent.glob(f"{Path(base).name}-*-scratch"):
        shutil.rmtree(path, ignore_errors=True)


def run_sessions_parallel(
    specs: "Sequence[tuple[str, str]]",
    run_dir: Path,
    profile: dict,
    *,
    runner: "Callable[..., SessionRecord] | None" = None,
    factory_root: Path | None = None,
    settings_path: Path | None = None,
    keep_scratch: bool = False,
    seat_system_prompts: "Sequence[str] | None" = None,
    seat_roles: "Sequence[str] | None" = None,
    config: "Any" = None,
    ordinal_offset: int = 0,
    max_workers: "int | None" = None,
    admit: "Callable[[int], bool] | None" = None,
    stop_on: "Callable[[SessionRecord], bool] | None" = None,
    timeout_for: "Callable[[int], float] | None" = None,
    on_record: "Callable[[SessionRecord], None] | None" = None,
    **session_kwargs,
) -> "list[SessionRecord | None]":
    """Run the review fan-out: N independent sessions over one diff (F-38).

    Every spec is a ``(seat, prompt)`` pair; every seat must be a guard
    seat (``reviewer`` or ``verifier``). The sessions run **concurrently**
    (one thread each — each real session is a sandboxed subprocess, so
    the parallelism is real wall-clock, not cooperative).

    With the real :func:`run_session_sandboxed` the fan-out wraps every
    session in ONE integrity guard instead of per-session ones: the git
    baseline is taken once, BEFORE any session starts, and the workspace
    is verified once after all of them finish — a mutation by ANY session
    fails the whole fan-out (no verdict from a review that touched its own
    workspace is trusted; attribution inside the fan-out is impossible by
    design, and the conservative rule is to trust none of them). Each
    session gets its OWN srt settings, staged runner and writable scratch
    (``<base>-r1.json`` / ``<base>-r1-scratch/``, ``<base>-r2.json`` / …,
    the seat's ordinal — review finding 1: no shared HOME, TMPDIR,
    CLAUDE_CODE_TMPDIR or cwd slug, so no session can read or rewrite
    another's state, and nothing inside the readable clone is writable),
    and the fan-out removes them all on exit — EXCEPT the scratch roots
    when ``keep_scratch`` is set: F-85's repair turn resumes a seat in
    its own HOME (the transcript lives there), so the parent that will
    parse the verdicts asks to keep them and sweeps them itself (see
    :func:`sweep_fanout_scratch`; ``cleanup_run`` stays the crash
    backstop).

    With any other runner (the orchestrator's test stubs), the seats are
    called with the same signature through the same thread pool — the
    concurrency is the behaviour under test, and there is no shared
    sandbox state to guard.

    Args:
        specs: ``(seat, prompt)`` pairs, fan-out order (spec 0 is reviewer
            1 for id/reporting purposes).
        run_dir: The run dir (the clean gate clone) every session reads.
        profile: The project profile.
        runner: The seat runner; default :func:`run_session_sandboxed`.
        factory_root / settings_path: The base srt settings location (the
            same derivation as run_session_sandboxed when omitted).
        keep_scratch: Leave each seat's scratch root on disk for the
            caller (F-85 repair resume); the caller sweeps (see above).
            Ignored by non-sandboxed runners.
        seat_system_prompts: F-94 — one system prompt per spec, in spec
            order, overriding ``system_prompt`` for that session (the
            reviewer seats differ by lens). ``None`` keeps the shared
            ``system_prompt`` for every session. A list whose length is
            not the spec count refuses.
        ordinal_offset: F-96 — start the per-session settings ordinals
            this far in (``<base>-v7.json`` for the first verifier spec
            at offset 6). Kept for callers that still run the fan-out in
            sequential slices; a single capped call (below) derives
            v1..vN naturally and needs no offset.
        max_workers: F-96 round 4 — cap the pool at this many concurrent
            sessions over ALL specs, SLIDING (a freed worker picks the
            next spec immediately; no barrier waits for a wave's slowest
            session). ``None`` (the reviewer fan-out's shape) keeps one
            worker per spec.
        admit: F-96 round 4 — asked before each session STARTS (its spec
            index in), in the worker; ``False`` means the session does
            not run and its slot comes back ``None``. Only meaningful
            with a cap; the caller learns which sessions could not start
            positionally.
        stop_on: F-96 round 4 — asked as each session's record arrives;
            the first ``True`` sets a flag every later admission checks,
            so no NEW session starts after it (sessions already running
            finish). Slots refused because of it come back ``None``.
        timeout_for: F-96 round 5 — called at each session's ADMISSION
            (its spec index in) for that session's ``timeout_min``,
            overriding the shared ``timeout_min`` kwarg — a session
            admitted late into a windowed fan-out gets what is LEFT of
            the window, not the whole one read at pool start.
        on_record: F-96 round 5 — called in the worker, under a lock,
            the moment each record exists — the trace, the spend and
            the attempt's records see sessions as they finish, not
            after the whole pool returns. ``None`` (every fan-out
            before F-96) changes nothing.
        **session_kwargs: Everything each session takes (max_turns,
            timeout_min, protected, system_prompt, …) — handed to the
            runner unchanged.

    Returns:
        One :class:`SessionRecord` per spec, in spec order.

    Raises:
        SessionConfigError: A seat that is not a guard seat, no token, or
            any per-session configuration fault (re-raised from its thread
            after the guard has torn down).
    """
    seats = [seat for seat, _ in specs]
    for seat in seats:
        if seat not in ("reviewer", "verifier"):
            raise SessionConfigError(
                f"run_sessions_parallel is the review fan-out: seat {seat!r} "
                "is not a guard seat (reviewer/verifier)"
            )
    if seat_system_prompts is not None and (
            len(seat_system_prompts) != len(specs)):
        raise SessionConfigError(
            f"run_sessions_parallel: {len(seat_system_prompts)} seat system "
            f"prompts for {len(specs)} sessions — one per session"
        )
    if seat_roles is not None and len(seat_roles) != len(specs):
        raise SessionConfigError(
            f"run_sessions_parallel: {len(seat_roles)} seat roles for "
            f"{len(specs)} sessions — one registry role per session "
            "(F-100: the lens roles, reviewer.conformance/hunt)"
        )
    if isinstance(ordinal_offset, bool) or not isinstance(ordinal_offset, int) \
            or ordinal_offset < 0:
        raise SessionConfigError(
            f"run_sessions_parallel: ordinal_offset must be a whole number "
            f">= 0, got {ordinal_offset!r}"
        )
    if (max_workers is not None and (isinstance(max_workers, bool)
                                     or not isinstance(max_workers, int)
                                     or max_workers < 1)):
        raise SessionConfigError(
            f"run_sessions_parallel: max_workers must be a whole number "
            f">= 1, got {max_workers!r}"
        )
    if not specs:
        return []
    if runner is None or runner is run_session_sandboxed:
        return _fanout_sandboxed(
            specs, run_dir, profile,
            factory_root=factory_root, settings_path=settings_path,
            keep_scratch=keep_scratch,
            seat_system_prompts=seat_system_prompts,
            seat_roles=seat_roles,
            config=config,
            ordinal_offset=ordinal_offset,
            max_workers=max_workers,
            admit=admit,
            stop_on=stop_on,
            timeout_for=timeout_for,
            on_record=on_record,
            **session_kwargs,
        )
    # A test (or alternative) runner: same signature, same concurrency,
    # none of the shared sandbox state. factory_root and the F-100
    # config ride through so a stub sees the kwargs a real call would
    # have.
    if factory_root is not None:
        session_kwargs.setdefault("factory_root", factory_root)
    # Unconditional (F-100 R3): every seat call carries an explicit
    # config — a missed one reaches resolve_role's loud refusal, never
    # a silent default registry.
    session_kwargs.setdefault("config", config)
    stop_flag = threading.Event()
    on_record_lock = (threading.Lock() if on_record is not None
                      else contextlib.nullcontext())
    base_kwargs = dict(session_kwargs)
    if timeout_for is not None:
        base_kwargs.pop("timeout_min", None)

    def _stub_one(index: int, seat: str, prompt: str):
        if stop_flag.is_set():
            return None
        if admit is not None and not admit(index):
            return None
        kwargs = _seat_kwargs(base_kwargs, seat_system_prompts,
                              seat_roles, index)
        if timeout_for is not None:
            kwargs["timeout_min"] = timeout_for(index)
        record = runner(seat, prompt, run_dir, profile, **kwargs)
        if on_record is not None and record is not None:
            with on_record_lock:
                on_record(record)
        if stop_on is not None and stop_on(record):
            stop_flag.set()
        return record

    workers = max_workers or len(specs)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_stub_one, index, seat, prompt)
            for index, (seat, prompt) in enumerate(specs)
        ]
        return [future.result() for future in futures]


def complete_records(
        records: "list[SessionRecord | None]") -> "list[SessionRecord]":
    """Narrow an UNCAPPED fan-out's result to its complete form (F-96
    round 4): every slot a record, in spec order. An uncapped call
    never refuses a session (no ``admit``/``stop_on``), so a ``None``
    slot here is a caller bug and refuses loudly — a capped call's
    ``None`` slots are its own to read positionally and must not come
    here."""
    if any(record is None for record in records):
        raise SessionConfigError(
            "complete_records: a refused slot in an uncapped fan-out — "
            "read the None slots positionally instead")
    return cast("list[SessionRecord]", records)


def _seat_kwargs(session_kwargs: dict,
                 seat_system_prompts: "Sequence[str] | None",
                 seat_roles: "Sequence[str] | None",
                 index: int) -> dict:
    """One fan-out session's kwargs: the shared ones, with that seat's
    own system prompt when the caller gave one per seat (F-94) and its
    own registry role when the fan-out spans lenses (F-100: seat 1 is
    reviewer.conformance, seat 2 reviewer.hunt — different models, not
    just different prompts)."""
    kwargs = dict(session_kwargs)
    if seat_system_prompts is not None:
        kwargs["system_prompt"] = seat_system_prompts[index]
    if seat_roles is not None:
        kwargs["role"] = seat_roles[index]
    return kwargs


def _fanout_sandboxed(
    specs: "Sequence[tuple[str, str]]",
    run_dir: Path,
    profile: dict,
    *,
    factory_root: Path | None = None,
    settings_path: Path | None = None,
    keep_scratch: bool = False,
    seat_system_prompts: "Sequence[str] | None" = None,
    seat_roles: "Sequence[str] | None" = None,
    config: "Any" = None,
    ordinal_offset: int = 0,
    max_workers: "int | None" = None,
    admit: "Callable[[int], bool] | None" = None,
    stop_on: "Callable[[SessionRecord], bool] | None" = None,
    timeout_for: "Callable[[int], float] | None" = None,
    on_record: "Callable[[SessionRecord], None] | None" = None,
    **session_kwargs,
) -> "list[SessionRecord | None]":
    """The real-runner fan-out: one shared guard, per-session settings and
    per-session scratch. Each session goes through :func:`_run_prepared`
    — the SAME per-session prepare/run/parse step :func:`run_session_sandboxed`
    uses — so a per-session option threads through ``session_kwargs`` into
    one place: F-22's ``toolkit=`` rides here unchanged, staged per session
    into its own ``<settings>-toolkit`` dir (each reviewer and the verifier
    get their own copy — hash-verified by ``stage_toolkit``, the MCP guard
    hook granted per the resolved items, ``allow_read`` covering exactly
    that session's staged dir). Only the guard (baseline + workspace check
    spanning every session) and the scratch naming are the fan-out's own.
    Per-session artifacts (settings, staged runner, staged toolkit,
    scratch) are removed on every exit path — the scratch root alone is
    kept when ``keep_scratch`` asks (F-85's repair resume; see the
    ``run_sessions_parallel`` docstring); ``cleanup_run``'s sweep
    remains the crash backstop for all of them.

    F-59: no token is pre-resolved here. Every seat resolves its own
    provider (the project's, or its owner-allowed override) inside
    :func:`_run_prepared`, so a fan-out whose seats run different
    providers carries only each seat's own credential - and a seat with
    no credential for ITS provider refuses (the first refusal surfaces
    through ``future.result()``, exactly like the old pre-check, but
    named for the seat's own provider)."""
    run_dir = Path(run_dir)
    factory_root, base = _derive_settings_path(run_dir, factory_root, settings_path)
    base.parent.mkdir(parents=True, exist_ok=True)
    # Per-session settings AND scratch, named by spec order (spec 0 is
    # reviewer 1 whatever the scheduling does): concurrent sessions share
    # no spec file, no staged runner and — review finding 1 — no writable
    # scratch. Each session's HOME/TMPDIR/CLAUDE_CODE_TMPDIR point at its
    # own scratch (see _run_prepared), and its settings' allowWrite lists
    # exactly that scratch: nothing inside the readable clone is writable,
    # so no session can leave a note where another reads.
    counts: dict[str, int] = {}
    per_session: list[Path] = []
    per_scratch: list[tuple[Path, Path]] = []
    for seat, _ in specs:
        counts[seat] = counts.get(seat, 0) + 1
        settings = fanout_seat_settings(base, seat,
                                        counts[seat] + ordinal_offset)
        per_session.append(settings)
        per_scratch.append(
            _scratch_dirs(settings.with_name(settings.name + "-scratch"))
        )

    # ONE baseline before any session starts: the workspace integrity
    # guard spans the whole fan-out (a mutation by ANY session fails every
    # record — see the docstring for why none of them is trusted).
    baseline = _git_state(run_dir)
    records: list[SessionRecord | None] = [None] * len(specs)
    try:
        stop_flag = threading.Event()
        on_record_lock = (threading.Lock() if on_record is not None
                          else contextlib.nullcontext())
        base_kwargs = dict(session_kwargs)
        # F-100 (R3): config reaches _run_prepared as an explicit named
        # parameter below (never through **kwargs, where the guard
        # could not see it).
        if timeout_for is not None:
            base_kwargs.pop("timeout_min", None)

        def run_one(index: int, seat: str,
                    prompt: str) -> "SessionRecord | None":
            # F-96 round 4: the admission gate runs at session START, in
            # the worker — a capped pool slides (a freed worker takes
            # the next spec at once), and the stop flag halts NEW
            # starts after the first matching record. A refused session
            # leaves its slot None; everything prepared for it is torn
            # down with the rest.
            if stop_flag.is_set():
                return None
            if admit is not None and not admit(index):
                return None
            kwargs = _seat_kwargs(base_kwargs, seat_system_prompts,
                                  seat_roles, index)
            if timeout_for is not None:
                # F-96 round 5: the window each session gets is read at
                # ITS admission, never at pool start.
                kwargs["timeout_min"] = timeout_for(index)
            record = _run_prepared(
                seat, prompt, run_dir, profile, per_session[index],
                factory_root=factory_root, config=config,
                read_only=True, scratch=per_scratch[index],
                **kwargs,
            )
            if on_record is not None and record is not None:
                # F-96 round 5: the record is observable the moment it
                # exists — trace, spend and the attempt's records, under
                # one lock so concurrent completions stay orderly.
                with on_record_lock:
                    on_record(record)
            if stop_on is not None and stop_on(record):
                stop_flag.set()
            return record

        with ThreadPoolExecutor(
                max_workers=max_workers or len(specs)) as pool:
            futures = [pool.submit(run_one, i, seat, prompt)
                       for i, (seat, prompt) in enumerate(specs)]
            for i, future in enumerate(futures):
                records[i] = future.result()
    finally:
        try:
            # The integrity backstop spans the WHOLE fan-out: whatever any
            # session did, the workspace must be exactly what it was before
            # the fan-out. A mutation fails every record and is undone, so
            # nothing a reviewer wrote can ride the branch F-10 pushes.
            if baseline is not None and _git_state(run_dir) != baseline:
                _restore_workspace(run_dir, baseline)
                for record in records:
                    if record is not None:
                        record.status = "failed"
                        record.reason = REVIEWER_MUTATION
        finally:
            for settings, (home, _) in zip(per_session, per_scratch):
                settings.unlink(missing_ok=True)
                shutil.rmtree(settings.with_name(settings.name + "-runner"),
                              ignore_errors=True)
                shutil.rmtree(settings.with_name(settings.name + "-toolkit"),
                              ignore_errors=True)  # F-22 sibling
                shutil.rmtree(settings.with_name(settings.name + "-record"),
                              ignore_errors=True)  # F-56 sibling
                shutil.rmtree(settings.with_name(settings.name + "-gateway"),
                              ignore_errors=True)  # F-133 sibling
                if not keep_scratch:
                    shutil.rmtree(home.parent, ignore_errors=True)
                # F-85 keep_scratch: the seat's scratch root — its HOME,
                # holding the session transcript a repair turn resumes —
                # stays for the caller, which sweeps it (see
                # sweep_fanout_scratch) once the round's verdicts are
                # parsed; cleanup_run's glob remains the crash backstop.
    # Refused slots (admit/stop_on, F-96 round 4) stay None so the
    # caller learns WHICH sessions could not start; an uncapped call
    # never refuses and the list is complete as before.
    return list(records)


def _run_prepared(
    seat: str,
    prompt: str,
    run_dir: Path,
    profile: dict,
    settings_path: Path,
    *,
    factory_root: Path | None = None,
    max_turns: int,
    timeout_min: float,
    spec: "Any" = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    protected: "Sequence[str]" = (),
    model: str | None = None,
    role: str | None = None,
    config: "Any" = None,
    system_prompt: str | None = None,
    cli_path: Path | None = None,
    srt_bin_path: Path | None = None,
    teardown_grace_sec: float = 120.0,
    read_only: bool = False,
    writable_roots: "Sequence[Path]" = (),
    scratch: "tuple[Path, Path] | None" = None,
    run_id: str | None = None,
    task_id: str | None = None,
    trace_sink: Callable[[dict[str, Any]], None] | None = None,
    toolkit: dict | None = None,
    propose: dict | None = None,
    deny_read: "Sequence[Path]" = (),
    declared_dependencies: bool = False,
    resume: str | None = None,
) -> SessionRecord:
    """Stage the runner, write settings, run the sandboxed entry and parse
    its record — the ONE per-session prepare/run/parse step every sandboxed
    seat goes through: :func:`run_session_sandboxed` wraps it in the
    single-session reviewer guard, and the F-38 fan-out calls it once per
    session under its spanning guard. This is the seam a per-session
    option threads through exactly once: F-22's ``toolkit=`` (not built
    here) grows this signature, its staging lands beside the runner
    staging below, and both callers pick it up from their ``**kwargs``
    unchanged. F-59: it is also where the seat's PROVIDER is resolved —
    ``spec`` (already resolved by ``run_session_sandboxed``) or resolved
    here from the profile for the fan-out's seats, with the credential
    looked up per kind and the no-credential refusal naming the kind.

    ``scratch`` (F-38 review finding 1): the session's own ``(home, tmp)``
    dirs — HOME/TMPDIR/CLAUDE_CODE_TMPDIR point there and the settings'
    writable list is exactly it. None is the single-session shape (the
    run dir's .home/.tmp plus ``writable_roots``).

    ``declared_dependencies`` (F-84) is the task's contract fact, and it
    lands in BOTH halves of the session's confinement: the settings
    built here drop the profile's ``network_allowlist`` (the package
    registries) when it is False, and the spec carries it into the
    sandbox so :func:`run_session` wires :func:`install_guard_hook`
    with it. The gates and the F-73 setup never pass it — their
    installs ARE the lock.
    """
    # The pinned CLI (finding 5): the SDK's bundled binary, or an explicit
    # test override. An auto-discovered ~/.local/bin/claude is never used —
    # it updates itself out from under the pin.
    cli = Path(cli_path).expanduser() if cli_path is not None else _bundled_cli()
    if cli is None:
        raise SessionConfigError(
            "the pinned claude-agent-sdk wheel bundles no Claude CLI for this "
            "platform — reinstall it (`pip install --force-reinstall "
            "claude-agent-sdk==" + _SDK_VERSION + "`). Sandboxed sessions run "
            "the bundled, version-pinned CLI and never an auto-updating one."
        )

    # F-59: the seat's provider — resolved by the caller (the single-
    # session path) or here (the fan-out's seats) — and its credential,
    # looked up by the resolver for THAT spec. No raw-credential
    # parameter exists (R1-2: an opaque token cannot be bound to a
    # kind); no credential for the seat's OWN provider is the named
    # refusal, never a fallback to another provider.
    if spec is None:
        try:
            # F-100: the ONE role resolver — the seat's role (the lens
            # role at a fan-out, the seat's default otherwise) against
            # the config's registry. No call site keeps a provider or
            # model default of its own.
            from factory.models import resolve_role as _resolve_role
            from factory.models import seat_role

            spec = _resolve_role(
                profile, config, role if role is not None else seat_role(seat))
        except ProviderError as exc:
            raise SessionConfigError(str(exc)) from exc
    # F-133 AC-3: a kind the credential gateway cannot carry is refused
    # by name, HERE — before any credential is looked up and anything is
    # started, so a bedrock seat always meets this one message.
    refusal = gateway_refusal(spec.kind)
    if refusal is not None:
        raise SessionConfigError(refusal)
    credential = provider_token(spec.kind, base_url=spec.base_url) or ""
    if not credential:
        raise SessionConfigError(
            f"no {spec.kind} credential available: create the keychain "
            f"item with `security add-generic-password -s "
            f"{keychain_service(spec.kind)} -w <key>` — the factory refuses "
            "to start a session that cannot authenticate, and never falls "
            "back to another provider (F-59)."
        )
    # F-133: the real credential stops HERE — on the host. The session's
    # env keeps today's names with the gateway's per-session placeholder;
    # the gateway (outside every sandbox) swaps the real one in on the
    # way to the provider. It lives exactly as long as the sandboxed run
    # below: started by the real run_sandboxed a moment before srt
    # (pre_launch), watched while the session runs (abort_when), and
    # revoked in the finally at the end.
    try:
        gateway = CredentialGateway(
            kind=spec.kind, base_url=spec.base_url or "", credential=credential,
            settings_path=settings_path, factory_root=factory_root, seat=seat,
            run_id=run_id, task_id=task_id,
            # the session's wall clock, the teardown grace, and a margin:
            # after this the gateway revokes itself even if the parent hangs
            timeout_sec=timeout_min * 60.0 + teardown_grace_sec + 60.0)
    except GatewayError as exc:
        # a named set-up failure (AC-3): an endpoint the gateway cannot
        # carry, or a base URL with no host or port. Nothing is launched.
        raise SessionConfigError(str(exc)) from exc
    seat_env = spec.env(gateway.placeholder, timeout_ms)
    # ... and the one public file the pinned CLI needs to trust its own
    # gateway's TLS. A path; the settings allow reading exactly it.
    seat_env["NODE_EXTRA_CA_CERTS"] = str(gateway.ca_cert)
    # F-59 AC-5: the seat's model — the project's provider.models map for
    # this role (an explicit override still wins; none has meant "the
    # CLI default", which stays the shape for a self project with no
    # provider block).
    if model is None:
        model = spec.model

    runner_dir = _stage_runner(settings_path.with_name(settings_path.name + "-runner"))
    # F-56: the record file's dir — fresh for THIS session (a fan-out
    # retry reuses the per-session settings, so a stale record from the
    # first attempt must never be read as the retry's), outside the
    # clone, and the one dir beside the scratch the settings carve out
    # for writing on every seat shape (build_settings' record_write).
    record_path = record_path_for(settings_path)
    shutil.rmtree(record_path.parent, ignore_errors=True)
    record_path.parent.mkdir(parents=True, exist_ok=True)
    # F-22: the toolkit stages the same way — a read-only copy OUTSIDE
    # the clone (the runner-staging pattern), next to the settings. The
    # sandbox re-allows reading exactly this dir; nothing under it is
    # writable, so the session can consume its toolkit but never edit
    # what it was given.
    toolkit_spec: dict | None = None
    allow_read: list[Path] = [runner_dir]
    if toolkit is not None:
        staged_toolkit = stage_toolkit(
            toolkit, settings_path.with_name(settings_path.name + "-toolkit")
        )
        toolkit_spec = {"staged": str(staged_toolkit), "items": toolkit["items"]}
        allow_read.append(staged_toolkit)
    # F-133: the session's own gateway certificate — this file alone,
    # never the gateway's directory (its record and state stay unread).
    allow_read.append(gateway.ca_cert)
    # The spec lives inside the staged runner dir — OUTSIDE the clone
    # (finding 6): a stray file in the run dir would ride into the PR via
    # `git add -A`, leaking the prompt and the orchestrator's paths.
    spec_path = runner_dir / "spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "seat": seat,
                "prompt": prompt,
                # F-85: a session id to CONTINUE (the repair turn) —
                # None is every ordinary session.
                "resume": resume,
                # F-84: the task's contract fact — with declared
                # dependencies the in-sandbox install guard is inert
                # (the registries are on this session's network
                # allowlist); without them install-class Bash commands
                # are denied. WebSearch is denied either way.
                "declared_dependencies": bool(declared_dependencies),
                "cwd": str(run_dir),
                "max_turns": max_turns,
                "timeout_min": timeout_min,
                # F-59: the provider travels as NAMES and the record
                # block — never a credential VALUE (the session's
                # placeholder rides the sandbox env, not this file, which
                # the session can read; F-133: the real credential is
                # never in either). The in-sandbox entry rebuilds the
                # literal env from exactly these keys.
                "env_keys": list(spec.env_keys),
                "credential_key": spec.credential_key,
                "provider": spec.provider_record(),
                "timeout_ms": timeout_ms,
                "protected": list(protected),
                "model": model,
                # F-100 AC-4: the registry role and stack this seat
                # resolved from, on the staged spec (the record and the
                # trace carry them through the provider block).
                "role": spec.role,
                "stack": spec.stack,
                "system_prompt": system_prompt,
                "cli_path": str(cli),
                # F-27: what a vent is recorded against — the in-sandbox
                # collector stamps both on every vent(category, text) call.
                "run_id": run_id,
                "task_id": task_id,
                # F-22: the staged toolkit — the in-sandbox runner wires
                # it into the session's options (see _apply_toolkit).
                "toolkit": toolkit_spec,
                # F-57: the propose_task tool's configuration — the
                # in-sandbox runner builds the collector from it (see
                # _main).
                "propose": propose,
                # F-56 AC-1: where the entry writes its record — named by
                # the orchestrator before the session started, wiped fresh
                # above, read back once below. stdout carries only
                # factory-trace lines from here on.
                "record_path": str(record_path),
            }
        )
    )

    # F-40: the profile's toolchain beside the bundled CLI — one list
    # feeds the settings' reads and the child PATH filter below, so a
    # listed tool is never readable-but-unreachable or vice versa.
    seat_toolchain = default_toolchain(
        extra=[cli, *profile_toolchain(profile)])
    settings = build_settings(
        profile,
        run_dir,
        model_endpoint=spec.egress_hosts,
        factory_root=factory_root,
        toolchain=seat_toolchain,
        allow_read=allow_read,
        read_only=read_only,
        writable_roots=writable_roots,
        scratch_write=scratch,
        record_write=record_path.parent,
        deny_read=deny_read,
        # F-84: a session reaches the package registries only when the
        # task's contract declares its dependencies — otherwise installs
        # come from the lock, in the F-73 setup that already ran.
        drop_network_allowlist=not declared_dependencies,
        # F-133: exactly this seat's inference host(s) go to the gateway's
        # unix socket (build_settings derives the list from the same
        # model_endpoint the allowlist does, so the two cannot drift).
        mitm_socket=gateway.socket,
    )
    write_settings(settings, settings_path)

    # F-133: from here on the gateway's life is attached to this call.
    record: SessionRecord | None = None
    # Scrubbed from every host-side stream, record and saved file: the
    # real credential (as ever) and — F-133 — the session's placeholder
    # with it, so nothing host-side carries a value that was live in it.
    secrets = (credential, gateway.placeholder)
    try:
        try:
            proc = run_sandboxed(
                [sys.executable, "-c", _entry_bootstrap(runner_dir), str(spec_path)],
                run_dir,
                settings_path,
                env=seat_env,
                timeout=timeout_min * 60.0 + teardown_grace_sec,
                srt_bin_path=srt_bin_path,
                scratch=scratch,
                toolchain=seat_toolchain,
                # F-30: tool_call events stream out as prefixed lines while
                # the session runs. Since F-56 that is ALL stdout carries —
                # the record travels by the file named in the spec, and a
                # stray record-looking stdout line is just a foreign line
                # the forwarder ignores (transport can only lose events,
                # never crash a run; the file is the one record).
                # F-133: the placeholder is scrubbed with the real
                # credential — the sandbox holds it and can print it.
                on_stdout_line=(
                    trace_line_forwarder(trace_sink, secret=credential,
                                         extra_secrets=secrets)
                    if trace_sink is not None else None
                ),
                # F-133: the gateway starts HERE, inside the trusted
                # launch path, a moment before srt — and its death is the
                # run's death, long before the CLI's own retry budget.
                pre_launch=gateway.start,
                abort_when=gateway.dead,
            )
        except GatewayError as exc:
            # a named set-up failure (AC-3): nothing was launched
            raise SessionConfigError(str(exc)) from exc
        except SandboxAborted as exc:
            # F-133 AC-3: the gateway exited before the session ended.
            _report_escapee(seat, exc, True, trace_sink, run_dir,
                            factory_root, run_id, task_id, secrets)
            record = _gateway_died_record(
                seat, spec, gateway, exc, record_path, run_dir,
                factory_root, secrets)
        except subprocess.TimeoutExpired as exc:
            _report_escapee(seat, exc, True, trace_sink, run_dir,
                            factory_root, run_id, task_id, secrets)
            # The outer wall clock fired. The record file is still read
            # first: a session that finished and delivered its record
            # before the runner hung (teardown, a straggler in the drain)
            # is a session the factory keeps — the goal is never to lose
            # a completed session, whatever happened to the process
            # around it.
            saved_record = _read_record_quietly(record_path)
            if saved_record is not None:
                # R2-1: the timeout path re-stamps the same way — the
                # parent owns the provider fact whatever the file claims.
                saved_record.provider = spec.provider_record()
                # Review round 1 (the classify item): the record is USED
                # but never silently — one event names the fact, so a
                # record that only exists because the runner hung (and
                # the file was planted rather than written) is
                # observable, not buried in the return value. Same tiers
                # as _report_escapee: the sink, else the run's own trace
                # file, else stderr.
                _report_timeout_record(
                    seat, saved_record, trace_sink, run_dir, factory_root,
                    run_id, task_id)
                record = saved_record
            else:
                # text=True run: the streams are str (TimeoutExpired is
                # generic; the unparameterized type widens to bytes). The
                # isinstance locals narrow for the checker without handing
                # session text to any new callee (the F-43 AC-6 tripwire).
                out_text = exc.output if isinstance(exc.output, str) else ""
                err_text = exc.stderr if isinstance(exc.stderr, str) else ""
                tail = scrub_session_text(err_text, secrets)[:RECORD_STDERR_TAIL_CHARS]
                saved = _save_session_stdout(
                    out_text, run_dir, factory_root,
                    secrets=secrets, stderr=err_text,
                )
                exc.add_note(_record_failure_text(
                    "the sandboxed session entry was killed at the "
                    "orchestrator's wall clock before its record was written",
                    exit_code=None, stderr_tail=tail,
                    kill_fact=_srt_kill_fact(tail), saved=saved,
                ))
                raise
        else:
            _report_escapee(seat, proc, False, trace_sink, run_dir,
                            factory_root, run_id, task_id, secrets)
            record = _read_record(record_path, proc, run_dir, factory_root,
                                  secrets)
            # R2-1: the parent RE-STAMPS the provider from ITS resolver's
            # spec on every path that returns a record — the record file
            # is session-writable, so its provider claim is evidence of
            # nothing; usage stays session-reported telemetry (validated),
            # but WHO ran is the parent's fact. Covers the single session
            # and every fan-out seat (they all return through here).
            record.provider = spec.provider_record()
    finally:
        # F-133 AC-4: the gateway lives exactly as long as this call. On
        # every exit path it is revoked (idempotent) and its host-side
        # summary is stamped onto whatever record leaves here — as the
        # parent's fact, like `provider`, never the session's to write.
        summary = gateway.close()
        if record is not None:
            record.gateway = summary
    assert record is not None
    return record


def _gateway_died_record(
    seat: str,
    spec: Any,
    gateway: CredentialGateway,
    exc: SandboxAborted,
    record_path: Path,
    run_dir: Path,
    factory_root: Path | None,
    secrets: "Sequence[str]",
) -> SessionRecord:
    """The record of a session whose credential gateway exited before the
    session ended (F-133 AC-3).

    An infrastructure failure, in the three ways the rest of the factory
    reads one. ``status`` is ``failed`` with the reason
    :data:`~factory.gateway.GATEWAY_DIED`: a reviewer that ends here
    carries no verdict, so nothing downstream can count it as a PASS or
    as a finding. ``api_status`` is None and the reason holds no quota
    word, so F-122's classifier reads it as not quota — whatever the CLI
    had managed to print. The gateway's own summary rides along, saying
    how it ended and what it had forwarded.

    A session that had already delivered a COMPLETED record as its
    gateway died keeps it: its work stands.
    """
    summary = gateway.close()
    saved = _read_record_quietly(record_path)
    if saved is not None and saved.status == "completed":
        saved.provider = spec.provider_record()
        saved.gateway = summary
        return saved
    _save_session_stdout(exc.output, run_dir, factory_root, secrets=secrets,
                         stderr=exc.stderr)
    text = (
        "the credential gateway for this session exited before the "
        f"session ended ({summary.get('exit')}, after "
        f"{summary.get('requests', 0)} forwarded request(s)), so the "
        "session was stopped: an infrastructure failure — not quota, "
        "and not a review finding")
    return SessionRecord(
        seat=seat, status="failed", reason=GATEWAY_DIED, is_error=True,
        terminal_reason=GATEWAY_DIED, result=text,
        provider=spec.provider_record(), gateway=summary)


def _open_record_once(path: Path) -> "tuple[str | None, str | None]":
    """Open the record path ONCE and read it to EOF: ``(text, None)`` or
    ``(None, why)`` (F-56 AC-1).

    One open, no re-open: there is no stat-then-read window a session
    could race. ``O_NOFOLLOW`` refuses a symlink at the path;
    ``O_NONBLOCK`` plus a regular-file :func:`os.fstat` check refuses a
    FIFO (a plain open would block until a reader-planting session chose
    to speak) or a directory without reading a byte of either; the single
    read is the one copy the orchestrator judges.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, "is missing"
    except OSError as exc:
        # ELOOP (symlink), EACCES, … — name the kernel's own words.
        return None, f"cannot be opened ({exc.strerror or exc})"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None, "is not a regular file (symlink, FIFO or directory)"
        with os.fdopen(fd, "rb") as handle:
            fd = -1  # fdopen owns the descriptor from here
            # Bounded (review round 1, finding 2): read at most the cap
            # plus one byte — a planted huge file is refused by the size
            # check below, never read whole into orchestrator memory.
            raw = handle.read(RECORD_MAX_BYTES + 1)
        if len(raw) > RECORD_MAX_BYTES:
            return None, (
                f"exceeds the record size bound ({RECORD_MAX_BYTES} bytes)")
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "is not valid UTF-8"


def _read_record(
    record_path: Path,
    proc: subprocess.CompletedProcess,
    run_dir: Path,
    factory_root: Path | None,
    token: "str | Sequence[str]",
) -> SessionRecord:
    """Read and parse the session's record file; every failure is the ONE
    record-failure error (F-56 AC-2), naming the srt exit code, the
    signal if the process died by one, srt's own kill report if it made
    one, a seam-scrubbed stderr tail, and where the full streams were
    saved."""
    text, why = _open_record_once(record_path)
    # why is None guarantees a read text (the _open_record_once
    # correlation); ``or ""`` mirrors it for the type checker.
    if why is None and not (text or "").strip():
        why = "is empty"
    if why is None:
        try:
            record = SessionRecord.from_dict(json.loads(cast(str, text)))
            # R3-1: every field to its declared type — a forged record is
            # a record that does not hold, the same SessionRecordError.
            field_error = record_field_error(record)
            if field_error is not None:
                raise ValueError(f"record field {field_error}")
            return record
        except (json.JSONDecodeError, TypeError, ValueError,
                RecursionError) as exc:
            # RecursionError: a planted record can nest arbitrarily deep
            # (the F-49 parse-boundary rule — the record file is
            # session-writable, so its parse must refuse, never crash).
            why = f"does not hold a valid record ({exc})"
    # The raw streams pass the seam HERE (the tail for the message, the
    # pair for the saved files) — nothing session-derived reaches the
    # error unscrubbed, and the srt-kill signatures are read from the
    # already-scrubbed tail (srt's own words are plain ASCII; the seam
    # keeps ordinary text and only a literal secret or a control byte
    # could alter them, neither of which srt emits).
    secrets = ((token,) if isinstance(token, str) else check_secrets(token))
    tail = scrub_session_text(proc.stderr or "", secrets)[:RECORD_STDERR_TAIL_CHARS]
    saved = _save_session_stdout(
        proc.stdout, run_dir, factory_root,
        secrets=secrets, stderr=proc.stderr or "",
    )
    raise SessionRecordError(
        _record_failure_text(
            f"the sandboxed session entry's record file ({record_path}) {why}",
            exit_code=proc.returncode, stderr_tail=tail,
            kill_fact=_srt_kill_fact(tail), saved=saved,
        ),
        exit_code=proc.returncode,
    )


def _read_record_quietly(record_path: Path) -> SessionRecord | None:
    """The timeout path's read: a record that opens and parses is the
    session's delivered result (used, never discarded); anything else
    returns None — the timeout itself stays the failure being raised."""
    text, why = _open_record_once(record_path)
    if why is not None or not (text or "").strip():
        return None
    try:
        record = SessionRecord.from_dict(json.loads(cast(str, text)))
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
        return None
    return None if record_field_error(record) is not None else record


def _record_failure_text(
    what: str, *, exit_code: int | None, stderr_tail: str,
    kill_fact: str | None, saved: str,
) -> str:
    """The ONE record-failure message (F-56 AC-2), used by every branch:
    the read/parse failure, and (as the note on the timeout) the
    wall-clock kill. Names the srt exit code, the signal if the process
    died by one, srt's own kill report when it made one, the scrubbed
    stderr tail, and where the full streams are saved — everything an
    owner needs to diagnose or salvage the session."""
    parts = [what]
    if exit_code is None:
        parts.append("srt exit: unknown (the orchestrator killed the "
                     "process group at its wall clock)")
    elif exit_code < 0:
        try:
            name = signal.Signals(-exit_code).name
        except ValueError:
            name = f"signal {-exit_code}"
        parts.append(f"srt exit {exit_code} (died by signal {name})")
    else:
        parts.append(f"srt exit {exit_code}")
    if kill_fact:
        parts.append(kill_fact)
    if stderr_tail.strip():
        parts.append(f"stderr tail: {stderr_tail}")
    if saved.startswith("<"):
        parts.append(f"full streams not saved ({saved})")
    else:
        # The pair's stderr spelling (Path.suffix would only see ".txt"):
        # swap the stdout file's own suffix in the NAME — and name the
        # stderr file only when it exists (review round 1, finding 1): a
        # failed stderr write must leave the message pointing only at
        # files that are there.
        stderr_name = saved[: -len(".stdout.txt")] + ".stderr.txt"
        if os.path.exists(stderr_name):
            parts.append(
                f"full stdout and stderr saved to {saved} and {stderr_name}")
        else:
            parts.append(
                f"full stdout saved to {saved} "
                "(the stderr copy was not written)")
    return "; ".join(parts)


def _srt_kill_fact(stderr_tail: str) -> str | None:
    """The distilled fact when srt's own stderr says IT killed the
    command (F-56 AC-4), or None. The signatures are quoted from the
    pinned cli.js in :data:`_SRT_KILL_SIGNATURES`; the fact lands in the
    message beside the raw tail so the owner reads the mechanism, not
    only srt's words."""
    if "failed before delivering an update" in stderr_tail:
        return ("srt reported killing the command over a dead control "
                "channel")
    if "Process killed by signal:" in stderr_tail:
        return "srt reported the command was killed by a signal"
    return None


def _write_record_file(record: SessionRecord, path: Path) -> None:
    """The entry's half of the F-56 transport: write the record
    atomically through the factory's ONE atomic-write helper
    (:func:`factory.state.atomic_write_json` — same-dir temp, fsync,
    rename, dir fsync; F-45 AC-6's rule that no module renames on its
    own holds here too). A torn write cannot be observed: the reader
    sees either no record or the whole record, never a prefix — the
    failure mode the stdout line had.

    (Private import, like importer.py's — F-55's promotion list grows by
    one consumer; the helper is protected and unchanged.)
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, record.to_dict())


def _report_escapee(
    seat: str, outcome: Any, timed_out: bool,
    trace_sink: "Callable[[dict[str, Any]], None] | None",
    run_dir: Path, factory_root: Path | None,
    run_id: str | None, task_id: str | None, token: "str | Sequence[str]",
) -> None:
    """F-47 (I-9): a session whose drain force-closed pipes left a process
    alive outside the killed group — holding the seat token. One
    :func:`~factory.sandbox.escapee_event` (``session:<seat>``) goes to
    the run's trace sink; a caller with no sink but a run id (the
    importer) gets the run's own trace file, the store ``factory status``
    counts; with neither, stderr. Never raises: the alarm must not
    replace the outcome it rides on."""
    streams = getattr(outcome, "force_closed_pipes", ()) or ()
    if not streams:
        return
    secrets = ((token,) if isinstance(token, str) else check_secrets(token))
    event = escapee_event(f"session:{seat}", streams, timed_out=timed_out)
    try:
        if trace_sink is not None:
            trace_sink(event)
            return
        root = Path(factory_root) if factory_root is not None else None
        if root is not None and run_id:
            TraceWriter(root, run_dir.parent.name, run_id, task_id or "-",
                        extra_secrets=secrets).append(event)
            return
    except Exception:  # noqa: BLE001 — the alarm never steers the run
        pass
    print(f"factory: sandbox escapee — {json.dumps(event)} (run dir "
          f"{run_dir}; no trace to record it in)", file=sys.stderr)


def _report_timeout_record(
    seat: str, record: SessionRecord,
    trace_sink: "Callable[[dict[str, Any]], None] | None",
    run_dir: Path, factory_root: Path | None,
    run_id: str | None, task_id: str | None,
) -> None:
    """Review round 1 (the classify item): the timeout path ACCEPTS
    whatever record the file holds — if the entry never wrote one, the
    file can only be one the session planted. The use is correct (a
    delivered record is the session's result; the gates still judge the
    diff), but it must be VISIBLE: one ``record_used_after_timeout``
    event through the same tiers as :func:`_report_escapee` (the trace
    sink, else the run's own trace file when the ids are known, else
    stderr). Never raises — the record is already the outcome."""
    event = {
        "type": "record_used_after_timeout",
        "seat": seat,
        "status": record.status,
    }
    try:
        if trace_sink is not None:
            trace_sink(event)
            return
        root = Path(factory_root) if factory_root is not None else None
        if root is not None and run_id:
            TraceWriter(root, run_dir.parent.name, run_id, task_id or "-",
                        ).append(event)
            return
    except Exception:  # noqa: BLE001 — the alarm never steers the run
        pass
    print(f"factory: record used after the wall-clock kill — "
          f"{json.dumps(event)} (run dir {run_dir}; no trace to record it "
          f"in)", file=sys.stderr)


def _save_session_stdout(
    stdout: str, run_dir: Path, factory_root: Path | None,
    *, secrets: "Sequence[str]" = (), stderr: str = "",
) -> str:
    """Keep the full raw stdout — and, since F-56, the stderr beside it —
    of a session whose record did not arrive whole.

    The once-observed "Unterminated string" record (2026-11-01, 56 turns
    lost) left nothing to diagnose: the run dir is deleted on every exit
    path, and the truncated tail in the error message said nothing about
    what the whole stream looked like. F-56: a missing record needs the
    stderr just as much (the srt exit path's own words — including its
    kill reports), so both streams are saved as a pair,
    ``unparsable-record-<id>.stdout.txt`` / ``.stderr.txt``, one id, one
    dir. Each copy passes the F-43 egress seam
    (:func:`factory.egress.scrub_session_text` with the session's
    ``secrets`` — the M-8 gap was the literal token, which pattern
    redaction alone never caught — then the control-sequence strip), is
    written with mode 0600, create-only (O_EXCL), under
    ``<factory-root>/sessions/`` — beside the runs, outside the clone that
    is about to disappear.

    Returns the saved stdout path as text, or ``<not saved: …>`` — the
    save is diagnostics for a SessionRecordError already on its way out,
    and a failed save must never mask it (the stderr half failing leaves
    the stdout path in hand: half the evidence beats none). A
    :class:`TypeError` from the secrets guard (round 3: a bare ``str`` or
    a non-str element) is a programming error and deliberately wins —
    raised while the caller handles the original failure, the original
    stays reachable as the ``__context__``.
    """
    secrets = check_secrets(secrets)
    try:
        root = Path(factory_root) if factory_root is not None else None
        if root is None:
            runs_root = run_dir.parent.parent
            root = runs_root.parent if runs_root.name == "runs" else FACTORY_ROOT_DEFAULT
        directory = root / "sessions"
        directory.mkdir(parents=True, exist_ok=True)
        run_id = new_run_id()
        path = directory / f"unparsable-record-{run_id}.stdout.txt"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(scrub_session_text(stdout, secrets))
        # The stderr half is ALWAYS written (review round 1, finding 1):
        # empty is honest — the pair the error names exists as a pair. A
        # failed stderr write is swallowed (half the evidence beats none,
        # the stdout path stands); _record_failure_text names the stderr
        # file only when it exists, so the message never points at a
        # path that is not there.
        try:
            err_path = directory / f"unparsable-record-{run_id}.stderr.txt"
            err_fd = os.open(
                err_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(err_fd, "w", encoding="utf-8") as handle:
                handle.write(scrub_session_text(stderr, secrets))
        except OSError:
            pass
        return str(path)
    except OSError as exc:
        return f"<not saved: {exc}>"


# python -c <bootstrap> <spec.json> — the in-sandbox entry point (see
# :func:`_entry_bootstrap` / :func:`_stage_runner`). The provider
# credential arrives via the environment (the orchestrator's
# run_sandboxed call, built by the F-59 resolver); everything else —
# including the env NAMES, never the credential value — is in the spec
# file.
def _main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print("usage: python -m factory.session <spec.json>", file=sys.stderr)
        return 2
    try:
        spec = json.loads(Path(argv[0]).read_text())
        # F-59: the provider env arrives as NAMES in the spec (never the
        # credential value - the file is session-readable) and VALUES in
        # the sandbox env. Only these exact keys are read: nothing
        # ambient crosses, whatever else the environment holds.
        env_keys: list[str] = [
            str(key) for key in (spec.get("env_keys") or []) if key
        ]
        credential_key = str(spec.get("credential_key") or "")
        if not env_keys or not credential_key:
            raise SessionConfigError(
                "the spec names no env_keys/credential_key — the "
                "orchestrator and the staged runner disagree on the F-59 "
                "provider transport; re-stage the runner (the factory "
                "package copies itself per session, so both halves "
                "always match)"
            )
        env = {
            key: os.environ[key]
            for key in env_keys
            if os.environ.get(key)
        }
        credential = env.get(credential_key, "")
        if not credential:
            raise SessionConfigError(
                f"no {credential_key} in the environment — the "
                "orchestrator passes the session's per-session "
                "placeholder via the sandbox env (F-133: the real "
                "credential stays with the host-side gateway)"
            )
        if not spec.get("record_path"):
            raise SessionConfigError(
                "the spec names no record_path — the orchestrator and the "
                "staged runner disagree on the F-56 record transport; "
                "re-stage the runner (the factory package copies itself "
                "per session, so both halves always match)"
            )
        # F-57: the importer session's propose_task collector, built
        # from the spec's configuration (the staged proposal schema, the
        # register's record paths, the queue's project) and writing its
        # crash-safe accepted set into the session's own writable scratch
        # ($TMPDIR/proposal.json — the file the abort salvage copies out).
        propose_collector = None
        if spec.get("propose"):
            from factory.importer import ProposeCollector

            propose_cfg = spec["propose"]
            scratch = Path(
                os.environ.get("TMPDIR") or tempfile.gettempdir()
            )
            propose_collector = ProposeCollector(
                project=propose_cfg["project"],
                schema=propose_cfg["schema"],
                record_paths=tuple(propose_cfg.get("record_paths") or ()),
                secrets=(credential,),
                scratch_dir=scratch,
            )
        record = asyncio.run(
            run_session(
                spec["seat"],
                spec["prompt"],
                Path(spec["cwd"]),
                spec["max_turns"],
                spec["timeout_min"],
                env=env,
                token=credential,
                timeout_ms=spec.get("timeout_ms") or DEFAULT_TIMEOUT_MS,
                protected=spec.get("protected") or (),
                model=spec.get("model"),
                system_prompt=spec.get("system_prompt"),
                resume=spec.get("resume"),
                declared_dependencies=bool(spec.get("declared_dependencies")),
                cli_path=Path(spec["cli_path"]) if spec.get("cli_path") else None,
                run_id=spec.get("run_id"),
                task_id=spec.get("task_id"),
                toolkit=spec.get("toolkit"),
                # F-59 AC-4: the provider record travels in the spec
                # (parent-written), stamps the session record, and never
                # carries a credential.
                provider=spec.get("provider"),
                # F-30: tool_call events ride stdout as prefixed lines;
                # the orchestrator's on_stdout_line callback appends them
                # to the trace (the trace path is not writable in here).
                trace_sink=stdout_trace_sink(),
                propose_collector=propose_collector,
            )
        )
        # F-56 AC-1: the record travels by FILE, not stdout. Stdout
        # carries only factory-trace lines from here on — the pipe can be
        # cut at any byte without touching the record, and the atomic
        # write (temp in the same carve-out dir, fsync, rename) means the
        # orchestrator reads either nothing or the whole record, never a
        # torn prefix. The 2026-11-05 jobfinderos losses (a record line
        # cut at exactly 81,920 bytes inside permission_denials) were the
        # stdout transport's last word.
        _write_record_file(record, Path(spec["record_path"]))
    except (OSError, json.JSONDecodeError, KeyError, SessionConfigError) as exc:
        print(f"factory.session: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
