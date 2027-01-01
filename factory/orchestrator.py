"""``factory run`` / ``factory loop`` — the orchestrator (BUILD-ORDER F-10).

One run:

    reclaim orphans → pick → [lease + in_progress] → clone → branch →
    round: implementer session → orchestrator commit → clean clone →
           L0 + L1 (every project command sandboxed) → L2 review fan-out:
           N reviewer sessions in parallel (config, default 2) over the
           same diff → verifier session votes the merged findings in/out
           FAIL → findings into the progress log, next round (≤ max_attempts)
           PASS → PR body (gated) → push the run's own branch → gh pr create
    → in_review | needs_human | ready (quota / peak window / crash)
    → cleanup_run on every run dir, on every outcome

``loop`` repeats runs until the queue is empty, a quota error, the peak
window, or an escalation. **The factory never merges** — merging is the
owner's act.

Trust boundaries, each enforced in code rather than prose:

* **Project commands are untrusted code.** L0 and L1 run the profile's
  commands and the contract test refs, which execute the agent's
  ``conftest.py`` and tests. They run on a fresh clone of the validated
  head, through :func:`sandboxed_runner` (``run_sandboxed`` under the F-05
  settings for that clone) — never in the orchestrator's environment.
* **The agent owns its clone, including its refs.** The orchestrator reads
  HEAD after the session, commits leftovers with hardened git, points *its*
  branch at the result and pushes exactly that ref (``factory.publish``):
  never the default branch, never a ref the run didn't create. Every
  orchestrator-side git call carries ``GIT_HARDENING``.
* **Model text is not evidence.** Evidence, Door, Blast Radius and How to
  revert are built from validator facts (``factory.prbody``); the
  implementer's account is rendered as inert fenced text below them.
* **Fresh sessions get the task's progress log** (``factory.progress``),
  entries 1..N, read-only, from outside the clone.
* **Sessions can vent** (F-27, ``factory.vent``): each seat's
  ``vent(category, text)`` calls are flushed into the task's progress log
  the moment the session returns — telemetry for `factory status` (F-11)
  and the F-19 review, never part of the attempt record or the budget.

Escalation rules (VALIDATOR-SPEC "Rounds and escalation", F-72): L0's
credential hits escalate immediately and are never retried and never
pushed (a credential found by L0 sits in the run branch's LOCAL history:
nothing is pushed before a passing round, but a passing retry would push
that earlier commit). Protected-path and sentinel hits RETRY first — one
strike becomes an L0 FAIL finding for the next fix round of the same
run; only the same strike key twice escalates, and a run that converted
a guarded strike publishes its tree squashed so a reverted guarded
change leaves no trace in the published history. New-dependency and
risk-path hits escalate immediately (retrying won't make them safe) —
and, F-72, every escalation raised after a session committed KEEPS the
work: the branch goes through the existing push fence (whole-history
secret scan) and a DRAFT PR opens (``links.escalation_pr``), never
counted as a ready factory PR and never holding the writer slot. A
failed round goes back to the implementer with numbered findings until
``budget.max_attempts`` attempts (counted across runs; ``aborted`` ones
excluded) are spent, then ``needs_human`` with ``attempts_exhausted``.
A FAIL the next round cannot act on goes to ONE arbiter session per run
(F-72: the contract, the diff and only the repeated findings; rulings
valid/invalid/contract) before escalating ``review_not_converging``
(F-23: re-review scopes to the delta since the last real review,
repeats are carried rather than re-raised, and the fix prompt says to
fix the defect class, not the instance; the stop fires when every
finding is a carried repeat from this run on untouched code, or
everything was dropped as out of scope). A quota/429 error is not the
task's fault: the attempt is recorded ``aborted`` with escalation
``quota_exhausted``, the task re-queues (``ready``) and ``loop`` parks
nothing — quota still stops it without retrying. ``loop`` parks every
other escalation and carries on (F-72 AC-5), exiting 1 when anything
was parked.
"""

from __future__ import annotations

import contextlib
import dataclasses
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence, cast

from factory import gitcmd
from factory import wip as wipstore
from factory.approvals import (
    ApprovalLedger,
    require_profile_approval,
)
from factory.config import CONFIG_FILE, FactoryConfig, in_peak_window, load_config
from factory.egress import escape_approval_text, scrub_session_text, scrub_session_value
from factory.gates import (
    diff_name_status,
)
from factory.gates import git as hardened_git
from factory.l1 import run_l1
from factory.l2 import (
    L2Finding,
    ReviewFiles,
    parse_arbiter_rulings,
)
from factory.mergeorder import (
    admission,
    gh_branch_protection,
    gh_ci_state,
    gh_pr_state,
)
from factory.models import (
    resolve_role,
    reviewer_seat_role,
)
from factory.pipeline.accounting import (
    REVIEWER_TURN_CAP,
    _attempt_reason,
    _quota_reason,
    _session_decider_line,
    _session_decider_record,
    _stopped_entry,
    attempt_record,
    is_quota,
)
from factory.pipeline.diffwindow import (
    review_diff,
)
from factory.pipeline.gatelayers import (
    GATE_LAYERS,
    GateLayer,
    gate_layer_names,
)
from factory.pipeline.gaterun import (
    _arbiter_contract_park,
    _arbiter_error_park,
    _full_l0,
    _gates_l0_escalation,
    _gates_lint_repair,
    _guarded_strike_keys,
)
from factory.pipeline.gatesandbox import (
    _ready_clone,
    gate_settings,
    reclaim_runs,
    sandboxed_runner,
)
from factory.pipeline.gitio import _commit_work, _fetch_sha, _git_out, _ls_remote_heads
from factory.pipeline.progress import _progress_best_effort
from factory.pipeline.prpublish import (
    _finish_unrecorded_publish,
    _keep_wip,
    _keep_work_pr,
    _pr_urls,
    _publish_body,
    _publish_ci_wait,
    _publish_push,
    _publish_record,
)
from factory.pipeline.report import _judged_tree, _numbered_findings, _store
from factory.pipeline.reviewrun import (
    VERIFIER_TURN_CAP,
    _log_vents,
    review_final,
    review_round,
)
from factory.pipeline.reviewstops import (
    RunTransitions,
    _abort_requeue_status,
)
from factory.pipeline.runprep import (
    _prepare_run_state,
    _refuse_over_red_ci,
    _round_reset,
    _round_stuck,
)
from factory.pipeline.runsupport import (
    FIX_ROUND_MIN_WALL_MIN,
    REVIEW_WALL_RESERVE_MIN,
    _esc,
    _forget_wip,
    _impl_window_refusal,
    _review_drops,
    _review_rerates,
    _slice_id_of,
)
from factory.pipeline.seatprompts import (
    _arbiter_prompt,
    _implementer_prompt,
    unreviewed_fix_lines,
)
from factory.pipeline.sweep import _close_merged_tasks, _sweep_stale_prs
from factory.prbody import PRBodyError
from factory.profile import load_profile
from factory.progress import ProgressLog
from factory.prompts import (
    assemble_implementer_prompt,
    assemble_reviewer_prompt,
    assemble_verifier_prompt,
    prompt_versions,
    reviewer_seat_prompts,
)
from factory.provider import (
    ProviderError,
    run_secrets,
)
from factory.publish import (
    PublishError,
    PullRequest,
    PushRefused,
    RemoteCallTimeout,
    gh_pr_create,
    gh_pr_draft,
    remote_call,
)
from factory.runs import (
    FACTORY_ROOT_DEFAULT,
    RunDir,
    RunError,
    cleanup_run,
    create_run,
    new_run_id,
    now_iso,
    project_component,
)
from factory.sandbox import (
    preflight_host,
)
from factory.session import (
    SessionRecord,
    parse_scope_requests,
    probe_session_interpreter,
    run_session_sandboxed,
)
from factory.state import (
    ELIGIBLE_KINDS,
    Pick,
    TaskQueue,
    _is_merged,
    attempt_budget_used,
    merged_recovery_eligible,
    park_label,
    recovery_task_eligible,
)
from factory.toolkit import resolve_toolkit
from factory.trace import TraceWriter
from factory.verify import require_verify_check, run_verify_after_l1

if TYPE_CHECKING:
    from factory.pipeline import sweep

__all__ = [
    "LoopResult",
    "PullRequest",
    "RunResult",
    "run_loop",
    "run_once",
]

SessionRunner = Callable[..., SessionRecord]
OpenPR = Callable[[PullRequest], str]

# F-38 review finding 3: the smallest per-session turn cap a review seat
# may meaningfully start with — a review that cannot take a tool turn and
# answer is not a review. Since F-64 it is the floor the two caps below
# must sit at or above (a cap below it would reinstate, as a constant,
# exactly the starvation F-38 refused); the runtime refusals it used to
# drive are gone — see the caps.
_REVIEW_TURN_FLOOR = 2

# F-64 AC-1 (owner decision 2026-11-09, option D): FIXED per-seat turn
# caps the parent grants. No cap depends on any session's record — the
# record file is session-writable, so a forged num_turns must fund or
# drain nothing. Every reviewer seat (round review, final review, and
# each re-run) gets REVIEWER_TURN_CAP; the verifier VERIFIER_TURN_CAP;
# the implementer budget.max_turns, unchanged. Review is the factory's
# quality guarantee: a seat is never refused or shrunk on turns because
# of what the implementer used or claimed — the pre-F-64 remainder
# sharing (max_turns - _turns_spent) let a long implementer run starve
# review into budget_exhausted, and a forged record move the number.
# Owner-confirmed 2026-11-10, sized from the owner's traces (~/factory/trace/**,
# session_end events, 2026-11-09): reviewer n=8 median 10 / max 15
# turns; verifier n=1: 5 turns. 20/10 give headroom over the observed
# maxima; the samples are thin — revisit after F-13's first runs.
# Raised 2026-11-20 (owner: the factory must not stop on turn limits),
# from the traces of every run to date: reviewer n=25 median 8 / max 16,
# verifier n=13 median 5 / max 8, contract reviewer n=12 max 19 — and
# one contract review (JobFinderOS J-2, 5 ACs over 7 files) failed at
# 20. Each cap is now about 2.5x the largest observed use; wall-clock
# limits still bound every session.
# F-72 AC-2: the arbiter seat's fixed parent-side turn cap — the third
# judge seat, granted like the reviewer's (never a remainder, never a
# number a session record funds). Sized with REVIEWER_TURN_CAP: the
# arbiter reads a contract, a diff and a handful of findings — the
# reviewer's own workload minus the fan-out.
ARBITER_TURN_CAP = 40
# F-80 AC-1: the contract reviewer's fixed parent-side turn cap — the
# pre-approval review reads one contract, its source document and as
# much of the clone as the scope lens needs. Granted like the arbiter's
# (never a remainder, never a number a session record funds); used by
# factory.contractreview, which runs the seat outside any task run.
CONTRACT_REVIEWER_TURN_CAP = 50
# The minimal implementer window a wall budget must hold beside the
# reserve: a run that cannot grant the implementer one minute refuses at
# attempt start rather than starting a seat it cannot review.
_MIN_IMPLEMENTER_WALL_MIN = 1.0
assert REVIEWER_TURN_CAP >= _REVIEW_TURN_FLOOR, (
    "a reviewer cap below the turn floor is not a review (F-38 finding 3)")
assert VERIFIER_TURN_CAP >= _REVIEW_TURN_FLOOR, (
    "a verifier cap below the turn floor is not a vote (F-38 finding 3)")
assert ARBITER_TURN_CAP >= _REVIEW_TURN_FLOOR, (
    "an arbiter cap below the turn floor is not a ruling (F-38 finding 3)")
assert CONTRACT_REVIEWER_TURN_CAP >= _REVIEW_TURN_FLOOR, (
    "a contract-reviewer cap below the turn floor is not a review "
    "(F-38 finding 3)")
assert FIX_ROUND_MIN_WALL_MIN > _MIN_IMPLEMENTER_WALL_MIN, (
    "a fix-round floor at or below round 1's minimum changes round 1's "
    "rule (F-117 AC-1)")


# F-72 AC-3: escalations that NEVER keep the work as a draft PR.
# credential_added: the branch's local history holds the credential —
# pushing it publishes exactly what the escalation exists to contain.
# quota_exhausted re-queues (the work continues on the retry); the
# pre-session refusals (scope_missing) have produced no work. R2-F1
# part 1 (owner decision 2026-11-12, "1 yes, A with guards"): the
# GUARDED classes keep nothing either — their content is exactly what a
# runner or a reader must not execute or publish, and [skip ci] is not
# trust. The reports stay on disk; the attempt note names the path.
_ESCALATION_PR_NEVER = frozenset({"credential_added", "quota_exhausted",
                                  "scope_missing", "protected_path_touched",
                                  "sentinel_failed"})


@dataclass
class RunResult:
    """The outcome of one ``run``.

    ``outcome``: ``idle`` (nothing eligible), ``pr_opened``,
    ``needs_human``, ``quota_exhausted``, ``peak_window`` (no session was
    started, or the run stopped before its next session),
    ``concurrency_wait`` (F-26: the repo's open-PR limit is taken, the
    ready task waits untouched), or ``error`` (the orchestrator itself
    failed mid-round; the attempt is recorded, the task is re-queued, and
    a persistent failure escalates via the budget).
    """

    outcome: str
    task_id: str | None = None
    pr: str | None = None
    escalation: str | None = None
    reports: dict = field(default_factory=dict)
    # F-92 AC-2: how the park reads — ``pr_create_failed (from
    # scope_change_needed)`` when keeping the work replaced the class —
    # read off the parked task's last attempt (parent-written) by
    # :func:`run_loop`; ``None`` elsewhere (callers fall back to
    # ``escalation``).
    park_label: str | None = None
    # F-26 round-4 finding 3: a fail-closed concurrency_wait carries its
    # cause — the PR URLs GitHub reports open, and those whose state
    # couldn't be resolved (presumed open) — so a stall can't look like a
    # healthy idle tick. Empty for every other outcome.
    open_prs: list[str] = field(default_factory=list)
    unresolved_prs: list[str] = field(default_factory=list)
    # F-26 AC-3 report (round-7 finding 2): every open PR this run's
    # sweep proved current — up to date with, or re-validated on, the
    # remote default head — as ``<url> against <branch>@<sha12>``. Set on
    # every outcome reached after the sweep; empty when it didn't run.
    ready_prs: list[str] = field(default_factory=list)
    # F-58 AC-5: the sweep's counterpart list — open PRs it REFUSED to
    # report ready because their CI is red, pending, checkless or
    # unresolvable, as ``<url>: <reason>``. Visible, never silent.
    not_ready_prs: list[str] = field(default_factory=list)
    # F-63 AC-1: every task in a frozen-contract status whose current
    # contract has no owner ledger entry — the ready ones were demoted to
    # draft, the rest were not acted on (not swept, not re-validated, not
    # closed) and are named here so the refusal is visible, never silent.
    unledgered: list[str] = field(default_factory=list)
    # F-75 AC-1: the pr_opened note when the window ended unsettled —
    # "CI pending" or "no CI reported". None for every other outcome
    # (green and red both resolve; red becomes a fix round or ci_failed).
    note: str | None = None
    # F-82 AC-3: the follow-up draft this publish wrote (or replaced),
    # as ``(followup_task_id, findings_carried)`` — printed by run/loop
    # as one line under the published PR. None when the round carried no
    # findings, when the writer kept an owner-touched draft, or on every
    # outcome that never published.
    followup: "tuple[str, int] | None" = None
    # F-106: how many NEW ``links.merged`` stamps this run's sweep wrote
    # (tasks that failed the one :func:`factory.state._is_merged` test
    # before the write). ``run_loop`` treats an idle run with stamps as
    # "go again": the next pass's own close-merged and sync_readiness
    # read the stamped queue — F-93's definition, never the sweep's
    # in-memory view — and pick the dependents the merge unblocked. 0 on
    # every outcome reached before the sweep (the peak-window return):
    # no sweep ran, nothing was stamped.
    merges_stamped: int = 0
    # F-118 AC-2 / R2-A2: the reason of the attempt THIS run recorded —
    # what the run/loop line ends with on anything but a pass or an
    # opened PR. None for every outcome that recorded no attempt (the
    # peak-window stops, a concurrency wait): an older run's reason must
    # never print as this run's — a wrong reason costs more than a
    # missing one. Stamped by the run's own result builder, never read
    # back off the queue.
    reason: "str | None" = None


@dataclass
class LoopResult:
    """Why ``loop`` stopped, plus each run's result.

    ``stop_reason``: ``queue_empty`` | ``quota_exhausted`` | ``peak_window``
    | ``concurrency_wait`` (F-26: the repo's open-PR limit is taken) |
    ``error``. F-72: a ``needs_human`` run no longer stops the loop — the
    task is parked (its result carried in ``parked``) and the loop picks
    the next eligible task; ``escalation`` is no longer a stop reason.
    F-106: an ``idle`` run whose sweep stamped a new merge is not
    ``queue_empty`` yet — the loop runs one more pass first, so a merge
    and its dependents' work land in the same invocation.

    ``parked``: the ``needs_human`` results of this loop, in park order —
    one escalation per entry, each carrying ``task_id``, ``escalation``
    and ``pr`` (the task's PR: the escalation draft PR's URL, or — F-77 —
    the normal PR a sweep park is about; None when the task holds no PR
    link). The caller prints one line per entry and treats a
    non-empty list as exit 1: a script must never read "parked" as "all
    done".
    """

    stop_reason: str  # queue_empty | concurrency_wait | quota_exhausted |
    #                 peak_window | error
    results: list = field(default_factory=list)
    parked: list = field(default_factory=list)


# ---------------------------------------------------------------- helpers --


def _branch_name(task_id: str, run_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", task_id.lower()).strip("-") or "task"
    return f"factory/{slug}-{run_id.lower()}"




def _fix_findings(reports: dict, extra: list[str], l2, reviewed: bool,
                  last_valid_l2: dict | None,
                  secrets: "Sequence[str]" = ()) -> list[str]:
    """The next round's fix list: actionable findings only.

    Dropped findings are excluded (out of scope — fixing their defect
    class would pull edits into code the round ruled untouchable, and
    those edits would put the file into the next delta).

    Whenever this round produced no verdict of its own — the review
    failed to parse, **or L2 never ran because L0/L1 stopped the round** —
    the last valid review's findings are still the open work and are
    substituted for this round's L2 lines, keeping the fix list and the
    reviewer's carried list describing the same findings. A round whose
    review session ran but produced no verdict also prepends an explicit
    note: the implementer must hear that the change went unreviewed, not
    silently replay the older findings as if they had been accepted.

    F-138: when the round's review produced no verdict because a seat's
    reply stayed unreadable, the list also gains — after everything else,
    with no other change — what the stored L2 report kept beside its
    invalid union: the readable seats' findings from that round, as
    findings, and each unreadable reply under the unverified heading
    (:func:`factory.pipeline.seatprompts.unreviewed_fix_lines`).
    """
    if reviewed:
        return _numbered_findings(reports, extra, include_dropped=False,
                                  secrets=secrets, builtin_runs=BUILTIN_LAYER_RUNS)
    if l2 is not None:  # a review ran, but produced no verdict
        extra = [
            "[L2 unreviewed] this round's review produced no verdict — the "
            "change was not reviewed; do not assume it was accepted",
            *extra,
        ]
    fix_reports = {**reports, "L2": last_valid_l2}
    lines = _numbered_findings(fix_reports, extra, include_dropped=False,
                               secrets=secrets, builtin_runs=BUILTIN_LAYER_RUNS)
    return lines + unreviewed_fix_lines(
        (reports.get("L2") or {}).get("unreviewed"), first=len(lines) + 1)


def _carry_unreviewed(st: _RunState) -> None:
    """F-138: set what the next round's reviewer prompts carry — the keep
    of THIS round's stored L2, which exists only where a seat's reply
    stayed unreadable. ``None`` after a round whose seats all parsed and
    after a round that ran no review, so the prompts never carry an older
    round's items than the implementer's fix list does. Called where the
    round's report is stored, a phase every round reaches that ends in
    a next round — one whose L0 or L1 failed included."""
    st.unreviewed = (st.reports.get("L2") or {}).get("unreviewed")


# The stop's note comes from the classifier's reason, never re-derived
# here: if apply_convergence grows a third branch, the note follows it.
_NO_PROGRESS_NOTES = {
    "carried_repeats": (
        "every L2 finding is a carried repeat from an earlier round of "
        "this run, on files untouched since: another round has nothing "
        "new to fix"
    ),
    "all_dropped": (
        "every L2 finding was dropped — out of scope, or voted out by "
        "the verifier — and the declared fail stands with nothing left "
        "to fix"
    ),
}


# -------------------------------------------------------------- the run --


@dataclass
class _Ctx:
    queue: TaskQueue
    task_id: str
    profile: dict
    factory_root: Path
    session_runner: SessionRunner
    open_pr: OpenPR
    config: FactoryConfig
    now: Callable[[], datetime]
    # The review code's clock (F-55): late-bound through this module's own `time`.
    monotonic: Callable[[], float]
    srt_bin_path: Path | None
    gate_timeout_sec: int
    # F-75: the CI reader seam the publish-path wait and the ready rule
    # share (run_once's ``ci_state`` — one reader, never a second).
    ci_state: Callable = gh_ci_state
    # F-83 AC-4: the sweep's not-ready lines for THIS run (run_once's
    # own list, passed by reference). The update push prunes the lines
    # about the PR whose head it replaces, so a line about a head the
    # run then replaced is never printed beside the new head's. None
    # for direct _run_task callers (no sweep ran, nothing to prune).
    not_ready: "list[str] | None" = None


def _open_run_ledger(factory_root: Path, profile: dict) -> ApprovalLedger:
    """Open the project's approval ledger and enforce F-128's AC-4 bar."""
    ledger = ApprovalLedger.for_project(factory_root, profile["name"])
    require_verify_check(profile, ledger)
    return ledger


def run_once(
    queue_path: Path | str,
    profile_path: Path | str | None = None,
    *,
    factory_root: Path | str | None = None,
    session_runner: SessionRunner | None = None,
    open_pr: OpenPR | None = None,
    config: FactoryConfig | None = None,
    now: Callable[[], datetime] | None = None,
    srt_bin_path: Path | None = None,
    gate_timeout_sec: int = 600,
    protection: Callable | None = None,
    pr_state: Callable | None = None,
    sdk_probe: Callable | None = None,
    host_probe: Callable | None = None,
    ci_state: Callable | None = None,
) -> RunResult:
    """Pick the next task and take it to a PR, an escalation or a stop.

    Args:
        queue_path: The project's ``.factory/tasks.json``.
        profile_path: Its ``project.yaml`` (default: next to the queue).
        factory_root: Default ``~/factory``: runs, sandbox settings,
            progress logs, reports and ``config.yaml`` live there.
        session_runner: Seat runner with ``run_session_sandboxed``'s
            signature (the default). Tests inject stub seats.
        open_pr: Opens the PR and returns its URL (default
            :func:`factory.publish.gh_pr_create`).
        config: Factory config (default: ``<factory_root>/config.yaml``).
        now: Clock for the peak-window checks (aware datetimes).
        srt_bin_path: srt override for tests (still pin-checked).
        gate_timeout_sec: Per-command cap for L0/L1.
        protection: Branch-protection seam (default
            :func:`factory.mergeorder.gh_branch_protection`); F-26 tests
            inject a fake. The admission check runs before the queue is
            even read: a repo whose merges can't be ordered starts
            nothing.
        pr_state: Open-PR seam (default
            :func:`factory.mergeorder.gh_pr_state`); the stale-base sweep
            and the open-PR limit follow GitHub's truth, not the queue's.
        sdk_probe: Session-interpreter probe seam (default: auto —
            :func:`factory.session.probe_session_interpreter` when real
            sessions would run, i.e. the session runner is the default;
            None when tests inject stub seats). Called with the profile
            once a task is picked, just before the session starts; a
            raising probe refuses the run before anything is recorded.
        host_probe: Host-preflight seam (default: auto —
            :func:`factory.sandbox.preflight_host` when real sessions
            would run, i.e. the session runner is the default; None when
            tests inject stub seats). Called with ``srt_bin_path`` after
            admission and BEFORE the queue is read, reclaimed, picked or
            anything is recorded: a host whose sandbox cannot start
            refuses with ONE named message (F-58 AC-4).
        ci_state: Green-CI seam (default: :func:`factory.mergeorder.
            gh_ci_state`) — the ONE CI reader, shared by all three of
            its consumers: F-58 AC-5's run refusal while
            ``repo.branch_protection: unavailable`` (a red default
            branch refuses the run after the peak-window return, R1-6:
            no gh lookups inside the window), F-75 AC-1's publish-path
            wait (the run's own PR, on its exact pushed SHA, bounded by
            ``config.ci_wait_min`` and the remaining wall clock — a red
            that survives its one flake re-run becomes a fix round on
            the same PR), and F-75 AC-3's ready rule (the sweep reports
            an open PR ready only when its head's checks are green,
            every repo).

    Returns:
        The :class:`RunResult`.

    Raises:
        Whatever the orchestrator itself hits (git, PR body gate, gh). The
        task goes back to ``ready`` and every run dir is removed first.
    """
    queue_path = Path(queue_path)
    profile_path = Path(profile_path) if profile_path else queue_path.parent / "project.yaml"
    # F-66 AC-2/AC-3: the doctor preflight — every rule this repo must
    # meet, reported together, BEFORE any single loader's first-error
    # refusal buries the rest (the F-13 pilot met three rule changes as
    # one bare schema error). Read-only and gh-free, so the peak-window
    # and red-CI orderings below are untouched (both loaders already
    # refused before the window return today). Profile-approval keeps
    # its own enforcement just below, whose message already names the
    # changed groups and the fix command.
    from factory.doctor import preflight_run
    preflight_run(queue_path, profile_path, factory_root=factory_root)
    factory_root = Path(factory_root) if factory_root else FACTORY_ROOT_DEFAULT
    config = config if config is not None else load_config(factory_root / CONFIG_FILE)
    # F-100: the profile loads WITH the registry — a stack the project's
    # approval does not cover refuses here, named, before anything runs.
    profile = load_profile(profile_path, config=config)
    now = now or (lambda: datetime.now(timezone.utc))
    # F-63 AC-2: the profile's security-relevant content must match an
    # owner approval BEFORE anything else happens — before admission's gh
    # call, before the host probe, before the queue is even read. The
    # check hashes THIS in-memory dict; nothing downstream re-reads the
    # file (the TOCTOU rule), so the settings every seat builds and every
    # gate runs under are exactly the content the owner approved.
    require_profile_approval(profile, factory_root, origin=str(profile_path))
    # F-63 AC-1: the owner ledger this run's every acting path consults.
    ledger = _open_run_ledger(factory_root, profile)
    admission(profile, protection or gh_branch_protection)
    # F-58 AC-4: prove the host can sandbox BEFORE the queue is read,
    # reclaimed, picked or anything is recorded — a host whose sandbox
    # cannot start (srt missing/unpinned/hanging, the 26.04 setgroups
    # denial, a nested seatbelt refusal) is ONE named refusal, not a
    # cascade of session failures. Automatic only when real sessions
    # would run (tests inject stub seats and no probe), mirroring
    # sdk_probe; an explicit probe seam always runs.
    host_preflight = host_probe or (
        preflight_host if session_runner in (None, run_session_sandboxed) else None
    )
    if host_preflight is not None:
        host_preflight(srt_bin_path=srt_bin_path)
    # F-58 AC-5: the self-enforced green-CI guard runs AFTER the
    # peak-window return (review round 1, R1-6): F-26 round-1 finding 5
    # keeps every gh lookup out of the window — an in-window tick makes
    # no network call at all, and a red default branch is enforced at
    # the first off-peak tick. Off-peak the guard still precedes every
    # side effect: the sweep, the concurrency lookups, any recording.
    # Only for a repo that declares branch_protection unavailable (real
    # protection makes this GitHub's job; the seam is then never called,
    # proven by call count).
    ci_state = ci_state or gh_ci_state
    pr_state = pr_state or gh_pr_state

    queue = TaskQueue(queue_path)
    # F-62 AC-3: the queue and the profile must name the SAME project —
    # the queue's project reaches path builders as a namespace
    # component, and a disagreement means the run would read and write
    # one project's namespace under another project's contract.
    # Refused before anything is reclaimed, picked or recorded.
    if queue.doc.get("project") != profile["name"]:
        raise RunError(
            f"the queue at {queue_path} names project "
            f"{queue.doc.get('project')!r} but the profile at "
            f"{profile_path} names {profile['name']!r}: a queue and a "
            "profile that disagree cannot name one project's namespace "
            "— refusing before anything is reclaimed or recorded"
        )
    reclaim_runs(queue, profile["name"], factory_root)
    queue.reclaim_abandoned()
    audit = queue.demote_changed_contracts(ledger)
    unledgered = list(audit.unledgered)
    # Before the pick, and needing no gh round-trip: close merged tasks
    # on a no-deploy profile (links.merged is stamped terminal, so this
    # also unstucks tasks merged before the fix), and on every profile
    # mark a pre-F-136 stamp's slice (F-137), then re-route ready/blocked
    # against the dependencies just met: sync_readiness is F-03's own
    # reconciliation, wired so a run sees the post-merge queue, not idles.
    _close_merged_tasks(queue, profile, factory_root, ledger=ledger)
    queue.sync_readiness()
    pick = queue.pick(ledger)
    if in_peak_window(now(), config.peak_window):
        # Round-2 finding 8: a drained queue is done whatever the clock
        # says — idle/queue_empty, never peak_window — and the window
        # still gates the sweep itself (round-1 finding 5): no gate work,
        # no gh lookups, no re-validation escalations inside it. F-58
        # R1-6: the green-CI guard sits below this return for the same
        # reason — it is two-plus gh calls, so it waits for off-peak too.
        return RunResult("idle" if pick is None else "peak_window",
                         task_id=pick.task["id"] if pick else None,
                         unledgered=unledgered)
    if (profile.get("repo") or {}).get("branch_protection") == "unavailable":
        _refuse_over_red_ci(profile, ci_state)
    # Round-3 findings 1+7: the sweep runs on EVERY off-peak run, with or
    # without pickable work (AC-3's "every run" — F-27 waiting on F-26's
    # open PR must still see it go stale or closed), and an idle tick
    # resolves only the open-PR (in_review) links plus the
    # recovery-eligible needs_human ones (round-4 finding 1: the owner's
    # GitHub action must be readable even when nothing is pickable) — a
    # build-up of other old links adds no gh round-trips. The eligible
    # set is computed ONCE and handed to the sweep (round-5 finding 6):
    # one scan, and the URLs resolved are exactly the set swept.
    recovery = _recovery_tasks(queue)
    states = _resolve_pr_states(list(dict.fromkeys(
        _pr_urls(queue, ("in_review",), skip_merged=True)
        + [task["links"]["pr"] for task in recovery])), pr_state)
    ready: list[str] = []
    not_ready: list[str] = []
    # F-75 AC-3: the sweep gates every ready line on green CI for EVERY
    # repo — F-58's rule extended past ``branch_protection: unavailable``
    # (a PR the project's own CI rejects is not ready whatever GitHub's
    # protection does; the pilot's font-diff PR looked ready and was
    # unmergeable). Real branch protection still never REFUSES a run on
    # the default branch's CI — that stays GitHub's job
    # (``_refuse_over_red_ci`` below, unchanged).
    ci_for_sweep = ci_state
    # F-45 AC-1 (M-5): the sweep creates run dirs (its scratch and clean
    # clones), so it runs under the run lease — reclaim_runs trusts the
    # invariant "every run dir under runs/<project>/ is created or deleted
    # only while the run lease is held", and the sweep was the one writer
    # that escaped it: a concurrent invocation's reclaim deleted a live
    # sweep's clones mid-flight. Under the lease a concurrent invocation
    # refuses here (RunInProgressError, the lease's normal message)
    # instead of racing. Nothing inside the sweep re-takes the lease (the
    # queue's writes serialise on their own lock), and the sweep's dirs
    # are cleaned up in its own finally blocks before the lease releases.
    ci_fix: list = []
    # F-106: the task ids whose links.merged this sweep writes NEW (the
    # count rides the result, and run_loop's extra pass follows it).
    merged_stamps: list[str] = []
    with queue.idle_lease():
        stale = _sweep_stale_prs(
            queue, profile, factory_root=factory_root,
            srt_bin_path=srt_bin_path, gate_timeout_sec=gate_timeout_sec,
            states=states, recovery=recovery, ready=ready,
            ci_state=ci_for_sweep, not_ready=not_ready, config=config,
            ledger=ledger, now=now, ci_fix=ci_fix,
            merged_stamps=merged_stamps, builtin_runs=BUILTIN_LAYER_RUNS, result_class=RunResult,
        )
    if stale is not None:
        stale.ready_prs = ready
        stale.not_ready_prs = not_ready
        stale.unledgered = unledgered
        stale.merges_stamped = len(merged_stamps)
        return stale
    # F-76 AC-3: the sweep may hand back ONE fix round for an in-review
    # PR whose CI settled red. It runs in THIS run, as this run's work —
    # the PR is already open and red; nothing else may take the slot.
    # Two cheap re-guards first (the sweep's CI read could have taken a
    # whole wait window): the peak window (never start a round inside
    # it) and the head (the remote branch must still hold exactly the
    # head the sweep proved current).
    fix: sweep.CIFixSeed | None = ci_fix[0] if ci_fix else None
    if fix is not None and in_peak_window(now(), config.peak_window):
        not_ready.append(f"{fix.pr_url}: not ready: the peak window "
                         "stopped the CI fix round (CI still red)")
        fix = None
    if fix is not None:
        fix_heads = _ls_remote_heads(
            (profile.get("repo") or {}).get("remote", ""), (fix.branch,))
        if fix_heads.get(fix.branch) != fix.head_sha:
            not_ready.append(
                f"{fix.pr_url}: not ready: head moved outside the factory "
                f"(the sweep validated {fix.head_sha[:12]}; the remote now "
                f"holds {(fix_heads.get(fix.branch) or 'nothing')[:12]})")
            fix = None
    if fix is not None:
        fix_task = queue.get(fix.task_id)
        fix_slice = None
        for slice_ in fix_task.get("slices") or []:
            if slice_.get("id") == _slice_id_of(fix_task):
                fix_slice = slice_
                break
        pick = Pick(task=fix_task, slice=fix_slice)
    if pick is None:
        return RunResult("idle", ready_prs=ready, not_ready_prs=not_ready,
                         unledgered=unledgered,
                         merges_stamped=len(merged_stamps))
    task_id = pick.task["id"]
    # F-26 AC-2: at most `repo.concurrency` (default 1) open factory PRs
    # per repo — counted on GitHub's word, not the queue's statuses: an
    # escalated task's PR stays open (round-1 finding 3), and a task whose
    # PR was merged or closed frees its slot even before reconcile. The
    # picked task's own PR counts too (round-4 finding 4, superseding
    # round-2 finding 1's exclusion): a fix round whose rejected PR is
    # still open would open a second factory PR and orphan the first —
    # exactly what this limit exists to prevent — so it waits, naming the
    # PR, until you close the rejected one. A failed lookup is presumed
    # open — the limit fails closed (round-3 finding 2) and the wait
    # names the unresolvable link (round-4 finding 3); the count's extra
    # links are resolved only now that a task is picked.
    # F-76 exception, exactly one shape: a SWEEP-STARTED CI fix round
    # updates its own PR (never opens one — F-75's update push), so its
    # own PR is excluded from the count; every OTHER open PR still
    # counts, and the round waits on them like any run.
    pending = [url for url in _pr_urls(queue, _PR_STATES_STATUSES,
                                       skip_merged=True)
               if url not in states]
    states.update(_resolve_pr_states(pending, pr_state))
    open_urls, unresolved_urls = _count_open_prs(
        queue, states,
        exclude_pr=None if fix is None else {fix.pr_url})
    limit = (profile.get("repo") or {}).get("concurrency", 1)
    if len(open_urls) + len(unresolved_urls) >= limit:
        return RunResult("concurrency_wait", task_id=task_id,
                         open_prs=open_urls, unresolved_prs=unresolved_urls,
                         ready_prs=ready, not_ready_prs=not_ready,
                         unledgered=unledgered,
                         merges_stamped=len(merged_stamps))

    # The F-31 incident (run 20261029T130912Z-1e4eb9): a venv interpreter
    # whose own files the sandbox denied started as its bare base, and
    # the session entry died on ModuleNotFoundError one full session too
    # late — after the attempt was spent. One sandboxed import probe,
    # here and only here — a picked task is about to spawn a session, so
    # only a picked run pays the probe: idle ticks spawn no sandbox, and
    # a broken interpreter never blocks the sweep or the no-deploy close
    # pass. Still before anything is recorded or leased: an unrunnable
    # interpreter refuses the run as a clean environment error and spends
    # no attempt. Automatic only when real sessions would run (tests
    # inject stub seats and no probe); an explicit probe seam always runs.
    probe = sdk_probe or (
        probe_session_interpreter
        if session_runner in (None, run_session_sandboxed) else None
    )
    if probe is not None:
        probe(profile, srt_bin_path=srt_bin_path)

    ctx = _Ctx(
        queue=queue, task_id=task_id, profile=profile, factory_root=factory_root,
        session_runner=session_runner or run_session_sandboxed,
        open_pr=open_pr or gh_pr_create, config=config, now=now, monotonic=lambda: time.monotonic(),
        srt_bin_path=srt_bin_path, gate_timeout_sec=gate_timeout_sec,
        ci_state=ci_state, not_ready=not_ready,
    )
    with queue.begin_run(task_id, ledger=ledger):
        try:
            result = (_finish_unrecorded_publish(queue, task_id, pick.slice, result_class=RunResult)
                      or _run_task(ctx, pick.slice, ci_fix=fix))
            result.ready_prs = ready
            result.not_ready_prs = not_ready
            result.unledgered = unledgered
            result.merges_stamped = len(merged_stamps)
            return result
        except BaseException:
            # The run didn't reach a recorded end state: re-queue it (the
            # aborted-run edge) so the queue isn't wedged until the next
            # reclaim. If a PR was already opened, its pass attempt is on
            # disk and the next run's _finish_unrecorded_publish completes
            # the bookkeeping instead of opening a second PR.
            with contextlib.suppress(Exception):
                fresh = TaskQueue(queue_path)
                if fresh.get(task_id).get("status") == "in_progress":
                    # R1-B2: a fix round on an already-open PR returns
                    # to in_review — ready would wedge the queue behind
                    # its own open PR (the sweep scans in_review only).
                    fresh.transition(
                        task_id,
                        _abort_requeue_status(fresh.get(task_id)))
            raise


_PR_STATES_STATUSES = ("ready", "in_progress", "in_review", "needs_human")

# F-93: ``_is_merged`` moved to factory.state (imported above) — the
# dependency rule reads it there, and one definition serves both.


def _recovery_tasks(queue: TaskQueue) -> list[dict]:
    """needs_human tasks the sweep can recover (round-4 finding 1).

    Eligibility is state.recovery_task_eligible — the same predicate the
    gated transitions enforce — so the writer can never widen the F-26
    recovery edges on its own.
    """
    return [task for task in queue.doc.get("tasks", [])
            if recovery_task_eligible(task) or merged_recovery_eligible(task)]


def _resume_kept_work(
    queue: TaskQueue, task_id: str, work: RunDir, branch: str,
    pushed_sha: str, factory_root: Path, project: str, log: ProgressLog,
) -> "dict | None":
    """F-79 AC-1: seed a sweep-started fix round's clone from the kept
    commit — when, and only when, it is still the continuation of the
    head the round builds on.

    ``pushed_sha`` is the head the caller just fetched from the remote
    branch and proved equal to the sweep's validated head. The WIP is
    used only if its recorded parent is exactly that SHA AND exactly
    ``links.pushed_head``, and the bundle yields exactly the recorded
    commit with that one parent (:func:`factory.wip.restore`). Anything
    else: the WIP is ignored, cleared, and the progress entry says why —
    the round builds on the pushed head as it always did.

    Returns:
        ``{"sha", "run_id", "findings"}`` when the clone now holds the
        kept commit as the branch head, else None.
    """
    links = queue.get(task_id).get("links") or {}
    kept = links.get("wip")
    if not kept:
        return None
    shown = str(kept.get("sha") or "")[:12]
    why = None
    if kept.get("parent") != pushed_sha or links.get("pushed_head") != pushed_sha:
        why = (f"its parent {str(kept.get('parent') or '')[:12]} is no "
               f"longer the PR's pushed head ({pushed_sha[:12]})")
    else:
        try:
            sha = wipstore.restore(work.root, factory_root=factory_root,
                                   project=project, task_id=task_id, wip=kept)
            hardened_git(work.root, "checkout", "-q", "-B", branch, sha)
        except Exception as exc:  # noqa: BLE001 — WipError / git: ignore the WIP
            why = f"{type(exc).__name__}: {exc}"[:300]
    if why is not None:
        _forget_wip(queue, factory_root, project, task_id)
        _progress_best_effort(
            log,
            {"run_id": work.run_id, "outcome": "wip_ignored",
             "note": (f"kept fix-round work {shown} (run "
                      f"{kept.get('run_id')}) was ignored and cleared: {why} "
                      "— this round builds on the pushed head")},
            task_id,
        )
        return None
    findings = wipstore.load_findings(
        factory_root, project, task_id, str(kept.get("run_id")))
    _progress_best_effort(
        log,
        {"run_id": work.run_id, "outcome": "wip_resumed",
         "note": (f"this round continues kept fix-round work {shown} (run "
                  f"{kept.get('run_id')}; passed L0 and L1) on the pushed "
                  f"head {pushed_sha[:12]}")},
        task_id,
    )
    return {"sha": kept["sha"], "run_id": str(kept.get("run_id")),
            "findings": findings}


def _resolve_pr_states(urls: list[str], pr_state: Callable) -> dict:
    """One ``pr_state`` lookup per URL; a failed lookup is None, never a
    raise (round-2 finding 4: a rotten link stops neither the run nor
    the queue — the run proceeds; round-3 finding 2 decides what None
    *means* per consumer).

    ``None`` is distinct from every GitHub answer: the concurrency limit
    treats it as open (fail closed — a permission check never fails
    open), while the sweep skips the task (advisory re-validation is not
    judged on an unknown state).
    """
    states: dict[str, str | None] = {}
    for url in urls:
        try:
            states[url] = pr_state(url)
        except PublishError:
            states[url] = None
    return states


def _count_open_prs(
    queue: TaskQueue, states: dict, *,
    exclude_pr: "frozenset[str] | set[str] | None" = None,
) -> tuple[list[str], list[str]]:
    """(open PR URLs, unresolvable PR URLs) per the run's resolved states.

    Statuses whose PR can still be open: ``in_review`` (awaiting merge),
    ``needs_human`` (escalated — the PR stays open until you reject it)
    and ``in_progress``/``ready`` around a fix round (GitHub answers
    either way). Post-merge statuses are excluded: ``in_review →
    deploying`` means the PR merged. Nothing is excluded for the picked
    task (round-4 finding 4, superseding round-2 finding 1): its own PR
    counts while GitHub reports it open, so a fix round whose rejected
    PR was never closed waits — naming the PR — instead of opening a
    second factory PR and orphaning the first. An unknown state (a
    failed gh lookup) counts as open too — the limit fails closed
    (round-3 finding 2) — and is returned separately so the stall can
    name its cause (round-4 finding 3).
    """
    open_urls: list[str] = []
    unresolved_urls: list[str] = []
    for task in queue.doc.get("tasks", []):
        if task.get("status") not in _PR_STATES_STATUSES:
            continue
        links = task.get("links") or {}
        if links.get("escalation_pr"):
            # F-72: an escalation draft PR holds no slot — it is the
            # parked task's own kept work, not a factory PR awaiting
            # merge; counting it would idle the queue behind it.
            continue
        url = links.get("pr")
        if not url or url in open_urls or url in unresolved_urls:
            continue
        if exclude_pr and url in exclude_pr:
            # F-76: a sweep-started CI fix round's own PR — it UPDATES
            # that PR (F-75's update push, never a second PR), so it
            # holds no slot against itself.
            continue
        if _is_merged(links):
            continue  # stamped terminal (round-6 finding 2): not open
        if states.get(url, None) is None:
            unresolved_urls.append(url)
        elif states[url] == "open":
            open_urls.append(url)
    return open_urls, unresolved_urls


def _build_on_remote_default(work: RunDir, remote: str, default_branch: str) -> None:
    """Point the work clone at the remote's default branch before anything runs.

    The clone comes from the local checkout, whose ``main`` can be days
    behind the remote (JobFinderOS readiness run, 2026-10-18: local
    ``b0e2417`` against remote ``9daedd1``). Building on it would give the
    agent stale code and the PR a wrong base. So the run fetches the
    remote's default branch with hardened git and detaches there. If the
    remote can't be fetched, the run refuses: an unknown base is worse
    than no run.

    Raises:
        RunError: The fetch failed or timed out (F-45: through the shared
            :func:`factory.publish.remote_call` wrapper). Raised before
            any session starts.
    """
    try:
        proc = remote_call(
            gitcmd.argv(
                ["-C", str(work.root), "fetch", "--quiet",
                 "--no-tags", "--filter=blob:none", remote, default_branch],
                hardened=True,
            ),
            what=f"fetch of {default_branch!r} from {remote}",
        )
    except RemoteCallTimeout as exc:
        # Round-4 finding 5: a slow remote is the usual exit-2 message,
        # never a raw traceback.
        raise RunError(str(exc)) from exc
    if proc.returncode != 0:
        raise RunError(
            f"cannot fetch {default_branch!r} from {remote}: {proc.stderr.strip()[:500]}. "
            "The run refuses to build on a possibly stale local checkout."
        )
    hardened_git(work.root, "checkout", "-q", "--detach", "FETCH_HEAD")


@dataclass
class _RunState:
    """One ``_run_task`` invocation's mutable state (F-53).

    Every value that crosses a phase boundary lives here: the run-scoped
    convergence/guard/CI state across rounds, and the per-round state
    the phases hand one another (reset by :func:`_round_reset`). The
    pre-round shapes ``reports``/``extra_findings`` default to the same
    empties the entry refusals record against (F-118): a refusal before
    any round ran must find the same all-``None`` report dict the
    reason builder reads mid-round.
    """

    ctx: "_Ctx"
    slice_: "dict | None" = None
    ci_fix: "sweep.CIFixSeed | None" = None
    profile: dict = field(default_factory=dict)
    queue: "Any" = None
    task_id: str = ""

    # -- derived once, in _phase_prepare -------------------------------
    project: str = ""
    repo_cfg: dict = field(default_factory=dict)
    default_branch: str = ""
    source: Path = field(default_factory=Path)
    task: dict = field(default_factory=dict)
    slice_id: str = ""
    budget: dict = field(default_factory=dict)
    max_attempts: int = 0
    used: int = 0
    versions: dict = field(default_factory=dict)
    log: "Any" = None
    # F-118 R2-A2: the reason of the attempt THIS run records — stamped
    # onto every result the run returns (None until an attempt lands,
    # and for every outcome that records none: the peak-window stops, a
    # concurrency wait). An older run's reason must never print as this
    # run's, so the CLI line reads the RESULT, never the queue.
    last_reason: "str | None" = None
    protected: list = field(default_factory=list)
    implementer_system: str = ""
    reviewer_system: str = ""
    reviewer_systems: list = field(default_factory=list)
    reviewer_roles: list = field(default_factory=list)
    verifier_system: str = ""
    session_seconds: float = 0.0
    toolkit_implementer: "Any" = None
    toolkit_reviewer: "Any" = None
    provider_record: dict = field(default_factory=dict)

    # -- the run's clone, secrets and trace ----------------------------
    work: "Any" = None
    egress_secrets: tuple = ()
    trace: "Any" = None
    branch: "Any" = None
    created: frozenset = frozenset()
    base_sha: "Any" = None
    reports_dir: "Any" = None
    declared_deps: bool = False
    setup_command: "str | None" = None
    setup_runner: "Any" = None
    # F-92 AC-2: _keep_work's replaced class, handed to the attempt
    # record it returns into (see attempt_record).
    kept_original: dict = field(default_factory=dict)

    # -- run-scoped state across rounds --------------------------------
    prior: dict = field(default_factory=dict)
    raised: list = field(default_factory=list)
    last_reviewed: "Any" = None
    last_valid_l2: "dict | None" = None
    sibling_pool: dict = field(default_factory=dict)
    prev_findings: "list[str] | None" = None
    # F-138: the keep of the round whose fix list is ``prev_findings`` —
    # the readable seats' findings and the unreadable seat's reply that a
    # review stored beside its invalid union. The next round's reviewer
    # prompts carry it; None after any other round (:func:`_carry_unreviewed`).
    unreviewed: "dict | None" = None
    final_repeats_left: int = 0
    final_pending: bool = False
    scope_repeats: dict = field(default_factory=dict)
    guard_strikes: dict = field(default_factory=dict)
    guard_retried: bool = False
    guard_pending: bool = False
    arbiter_used: bool = False
    arbiter_rulings: "list | None" = None
    round_no: int = 0
    ci_pr_url: "Any" = None
    ci_pushed_sha: "Any" = None
    ci_rerun_heads: set = field(default_factory=set)
    ci_fix_findings: "list[str] | None" = None
    kept: "dict | None" = None

    # -- per-round state (reset by _round_reset) ------------------------
    impl_window: float = 0.0
    round_wip: "str | None" = None
    round_lint_repair: "dict | None" = None
    round_attempt_landed: bool = False
    guard_repeated: bool = False
    arbiter_fix: bool = False
    attempt_no: int = 0
    started: str = ""
    records: list = field(default_factory=list)
    # F-54: the registered sequence's keys, all None — the same empties
    # the entry refusals record against (F-118), whatever is registered.
    reports: dict = field(default_factory=lambda: {
        name: None for name in gate_layer_names(BUILTIN_LAYER_RUNS)})
    extra_findings: list = field(default_factory=list)
    l0: "Any" = None
    l1: "Any" = None
    l2: "Any" = None
    head_sha: "Any" = None
    changed: list = field(default_factory=list)
    path: "Path | None" = None
    pushed: bool = False
    opened: bool = False
    round_keys: list = field(default_factory=list)
    reviewed: bool = False
    delta: "str | None" = None
    delta_files: "frozenset | None" = None
    # F-124: the latest review's files — what its seats could see and
    # where a finding may point — for the verdict parse, the repair
    # turns, the verifier prompts and the arbiter's.
    review_files: "ReviewFiles | None" = None
    review_checklist: list = field(default_factory=list)
    final_field: "dict | None" = None
    final_exhausted: bool = False
    impl: "Any" = None
    findings: list = field(default_factory=list)
    passed: bool = False
    followup_out: "Any" = None
    # The round's gate clone: created by the driver before _phase_gates
    # and rebound ONLY after the previous clone was cleaned (the lint
    # repair's second L0), so the driver's finally always owns the
    # CURRENT clone — a pass that dies never leaks one.
    clean: "Any" = None
    runner: "Any" = None
    # F-126: what the registry's OBSERVING rules would have refused this
    # round, one record each — never a finding. ``_store`` writes the
    # list beside the layers and nothing else reads it: ``reports`` (the
    # verdict, the numbered findings, the fix list, the PR body) is
    # exactly what it is without those rules.
    would_refuse: list = field(default_factory=list)
    verify_evidence: "list[dict] | None" = None

    def observe(self, record: dict, head: "str | None" = None) -> None:
        """F-126: record one refusal an observing rule would have made.

        THE sink: what a rule's ``gatemodes.decide`` call hands its
        record to, and where L0's unstamped records land. The record is
        scrubbed of the run's secrets and stamped with the run, the
        attempt and the head the gates judged (``head``: the pass's own,
        when the caller names it); it is kept for ``_store`` and traced
        as its own event. It returns nothing and decides nothing — an
        observing rule changes no outcome.
        """
        entry = {
            **scrub_session_value(record, self.egress_secrets),
            "run_id": self.work.run_id,
            "attempt": self.attempt_no,
            "head_sha": head if head is not None else self.head_sha,
        }
        self.would_refuse.append(entry)
        self.trace.append({"type": "would_refuse", **entry})


# F-30: the attempt every trace event of this round is stamped with,
# and the attempt outcome mapped to --follow's terminal marker.
_RUN_END = {"pass": "published", "fail": "failed",
            "escalated": "failed", "aborted": "aborted"}


def _result(st: _RunState, outcome: str, tid: "str | None" = None,
            **kw) -> RunResult:
    result = RunResult(outcome, tid if tid is not None else st.task_id,
                       **kw)
    result.reason = st.last_reason
    return result




def _keep_work(ctx: _Ctx, st: _RunState,
               escalation: str, note: str) -> "tuple[str | None, str, str]":
    """F-72 AC-3: keep the run's work as an escalation DRAFT PR.

    The existing publish path, never a second one — check_pr_text,
    check_push_content over the branch's WHOLE history (a seat
    token in ANY commit refuses the push), push_branch, then the
    PR seam with draft + the escalation label. Never for the
    classes in :data:`_ESCALATION_PR_NEVER`, and only when the
    run branch holds at least one commit beyond the base (a
    session produced work). The clone outlives this call: the
    run's own finally cleans it, AFTER the push.

    R1-F2: while the run's net diff still carries a guarded hit
    that was not adjudicated as a REPEAT (``guard_pending`` and
    not ``guard_repeated``), NOTHING is pushed under any class —
    the push would publish exactly the content the guard refused,
    whether masked behind exhaustion or wearing the guarded class
    without the strike count ever having spoken. The repeated-
    strike guarded escalation still keeps its work: the class
    names the content, and the owner's answer depends on seeing
    it. R1-F3: a run that converted a guarded strike squashes
    its history onto the base before pushing, exactly as the
    validated publish does — a reverted guarded change leaves no
    trace in ANY pushed history. R1-F4: the moment the PR exists,
    its links land on disk — a later failure can record the
    attempt around an already-durable link, never orphan a
    pushed PR.

    Returns:
        ``(pr_url | None, escalation, note)`` — the escalation and
        note REPLACED with ``publish_refused``/``pr_create_failed``
        (the original in the note) when the fence or gh refused,
        so the attempt records what actually happened.
    """
    st.kept_original.clear()
    # F-75 / R1-S1: once this run has PUBLISHED a PR, EVERY
    # later escalation — including the NEVER classes — keeps
    # THAT PR, converted to a draft: a red-CI PR must never sit
    # ready-for-review while the task parks, whatever the class.
    # The NEVER classes still push nothing new; the existing PR
    # only gets drafted.
    if st.ci_pr_url is not None:
        kept_note = (
            note + f" — the run's PR {st.ci_pr_url} was converted to "
            "a draft and kept (its CI is red; the last validated "
            "head stays on the branch)"
        )
        try:
            gh_pr_draft(st.ci_pr_url)
        except PublishError as exc:
            kept_note += f" (converting it to a draft failed: {exc})"
        return st.ci_pr_url, escalation, kept_note
    if escalation in _ESCALATION_PR_NEVER:
        return None, escalation, note
    if st.guard_pending and not st.guard_repeated:
        return None, escalation, (
            note + " — nothing was pushed: the run's diff still "
            "carries a guarded change that was never adjudicated "
            "as a repeat (F-72 R1-F2)")
    try:
        count = int(_git_out(st.work.root, "rev-list", "--count",
                             f"{st.base_sha}..refs/heads/{st.branch}"))
    except Exception:  # noqa: BLE001 — no branch/no objects: no work
        count = 0
    if count <= 0:
        return None, escalation, note
    return _keep_work_pr(ctx, st, escalation, note, builtin_runs=BUILTIN_LAYER_RUNS)


def _quota_exhausted(ctx: _Ctx, st: _RunState, quota_record):
    """The quota abort the fan-out's own sessions take (task
    back to ready, no attempt burned) — and, since PR #90
    round 3, the path a QUOTA-HITTING RETRY takes too: a re-run
    that dies on quota must abort like the fan-out, not void
    the round as invalid_verdict_json and burn an attempt. One
    path for the round review, the final review and their
    retries.

    F-118 AC-3: the attempt links a stored report like every
    other session-bearing attempt — with gate content when the
    gates ran, else a ``stopped`` entry naming the seat the
    quota killed."""
    note = _quota_reason(quota_record)
    quota_path: "Path | None" = None
    with contextlib.suppress(Exception):
        quota_stopped = None
        if all(st.reports.get(_layer) is None
               for _layer in gate_layer_names(BUILTIN_LAYER_RUNS)):
            quota_stopped = _stopped_entry(
                seat=getattr(quota_record, "seat", None),
                status=getattr(quota_record, "status", None),
                reason=f"quota: {note or ''}",
                secrets=(*st.egress_secrets,),
                api_status=getattr(quota_record, "api_status", None))
        quota_path = _store(
            st.reports_dir, st.work.run_id, st.attempt_no, st.reports, would_refuse=st.would_refuse,
            judged_tree=_judged_tree(st.work.root, st.head_sha),
            stopped=quota_stopped, builtin_runs=BUILTIN_LAYER_RUNS)
    attempt = attempt_record(
        ctx, st, st.attempt_no, st.started, "aborted", st.records,
        quota_path, builtin_runs=BUILTIN_LAYER_RUNS,
        escalation="quota_exhausted", note=note,
    )
    finish(ctx, st, attempt,
           _abort_requeue_status(st.queue.get(st.task_id)),
           [f"1. quota: {note}"])
    return _result(st, "quota_exhausted", st.task_id,
                   escalation="quota_exhausted", reports=st.reports)


def finish(ctx: _Ctx, st: _RunState, attempt, status, findings,
           finding_keys=None, **result):
    if st.round_wip is not None:
        # F-79: the round kept its change and is ending without
        # publishing — its fix list (what the next in-run round
        # would be handed) rides beside the kept commit for the
        # round that resumes it.
        with contextlib.suppress(Exception):
            wipstore.store_findings(
                ctx.factory_root, st.project, st.task_id, st.work.run_id,
                _fix_findings(st.reports, st.extra_findings, st.l2,
                              st.reviewed, st.last_valid_l2,
                              secrets=(*st.egress_secrets,)))
    entry = {
        "run_id": attempt["run_id"],
        "attempt": attempt["rounds"],
        "outcome": attempt["outcome"],
        "escalation": attempt.get("escalation"),
        "findings": findings,
    }
    if finding_keys:
        # F-23: the stable keys of this round's L2 findings, so the
        # next run seeds its carried set from the log.
        entry["finding_keys"] = finding_keys
    st.queue.append_attempt(st.task_id, attempt)
    st.last_reason = attempt.get("reason")
    # F-45 AC-4 (m-13): the attempt is on disk — anything failing
    # after this point must not let the round handler below append
    # a second one for the same failure.
    st.round_attempt_landed = True
    _progress_best_effort(st.log, entry, st.task_id)
    if status is not None:
        # The run ends here (a ``None`` status is a failed round
        # that continues into the next attempt): one terminal
        # marker per run, and it is the run's last event.
        st.trace.run_end(_RUN_END.get(attempt["outcome"], "failed"),
                         escalation=attempt.get("escalation"))
        st.queue.transition(st.task_id, status)
    return result


def _refuse_wall_budget(st: _RunState) -> RunResult:
    """F-64 AC-1: a wall budget too small to hold the review
    reserve plus a minimal implementer window refuses at attempt
    start, BEFORE any seat starts — a run that could only fund its
    implementer by squeezing review out of the budget never begins
    (the numbers are named so the refusal reads as a budgeting
    decision, not a crash)."""
    queue, task_id = st.ctx.queue, st.task_id
    note = (
        f"wall_clock_min {st.budget['wall_clock_min']} cannot hold the "
        f"{REVIEW_WALL_RESERVE_MIN:g}-min review reserve plus a "
        f"minimal {_MIN_IMPLEMENTER_WALL_MIN:g}-min implementer "
        "window — refusing before any seat starts; raise the budget "
        "or slice the task"
    )
    attempt = {
        "run_id": new_run_id(),
        "slice_id": st.slice_id,
        "started": now_iso(),
        "ended": now_iso(),
        "outcome": "escalated",
        "rounds": 0,
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "prompt_versions": dict(st.versions),
        "skills": [],  # no session ran: nothing was loaded
        "escalation": "budget_exhausted",
        "note": note,
        # F-118 AC-1: same rule as every escalation — the class and
        # the note's first line.
        "reason": _attempt_reason(
            "escalated", "budget_exhausted", note, [],
            {"L0": None, "L1": None, "L2": None}, [], (), builtin_runs=BUILTIN_LAYER_RUNS),
    }
    queue.append_attempt(task_id, attempt)
    st.last_reason = attempt.get("reason")
    _progress_best_effort(
        st.log,
        {"run_id": attempt["run_id"], "outcome": "escalated",
         "escalation": "budget_exhausted",
         "findings": [f"1. {note}"]},
        task_id,
    )
    queue.transition(task_id, "needs_human")
    return _result(st, "needs_human", task_id,
                   escalation="budget_exhausted")


def _refuse_scope_missing(st: _RunState) -> RunResult:
    """F-65 AC-1: a task a session would build must declare its
    file scope BEFORE any seat starts — approval already refuses
    one, so a scope-less task here is pre-F-65 state (or a
    hand-minted queue): fail closed with the session-less
    scope_missing escalation, budget-free."""
    queue, task_id = st.ctx.queue, st.task_id
    note = (
        f"{task_id} declares no file scope — add scope.paths (the "
        "repo-relative globs this task may change) and approve the "
        "contract, or (a parked task) record the re-approval with "
        "`factory approve --adopt` and `factory recover --evidence` "
        "(F-65 scope_missing)"
    )
    attempt = {
        "run_id": new_run_id(),
        "slice_id": st.slice_id,
        "started": now_iso(),
        "ended": now_iso(),
        "outcome": "escalated",
        "rounds": 0,
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "prompt_versions": dict(st.versions),
        "skills": [],  # no session ran: nothing was loaded
        "escalation": "scope_missing",
        "note": note,
        "reason": _attempt_reason(
            "escalated", "scope_missing", note, [],
            {"L0": None, "L1": None, "L2": None}, [], (), builtin_runs=BUILTIN_LAYER_RUNS),
    }
    queue.append_attempt(task_id, attempt)
    st.last_reason = attempt.get("reason")
    _progress_best_effort(
        st.log,
        {"run_id": attempt["run_id"], "outcome": "escalated",
         "escalation": "scope_missing",
         "findings": [f"1. {note}"]},
        task_id,
    )
    queue.transition(task_id, "needs_human")
    return _result(st, "needs_human", task_id, escalation="scope_missing")


def _phase_prepare(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """Unpack the run's inputs, refuse the two entry-level parks (a
    wall budget too small to fund review, a scope-less build task),
    resolve the prompts, toolkits and provider record, and seed the
    cross-round state. Returns a terminal ``RunResult`` for either
    refusal — both record their escalation attempt before any run dir
    exists — or ``None`` when the run may open its clone."""
    profile, queue, task_id = ctx.profile, ctx.queue, ctx.task_id
    st.profile = profile
    st.queue = queue
    st.task_id = task_id
    st.project = profile["name"]
    st.repo_cfg = profile["repo"]
    st.default_branch = st.repo_cfg["default_branch"]
    st.source = Path(st.repo_cfg["path"]).expanduser()
    st.task = queue.get(task_id)
    st.slice_id = st.slice_["id"] if st.slice_ else task_id
    st.budget = st.task["budget"]
    st.max_attempts = st.budget["max_attempts"]
    # The one budget filter (factory.state.attempt_budget_used): same-slice
    # attempts, not aborted, not session-less sweep escalations (round-5
    # finding 1), and only those at or after the latest reset marker — an
    # owner-granted reset (factory recover --reset-attempts) restores the
    # budget without deleting any attempt record.
    st.used = attempt_budget_used(st.task, st.slice_id)
    st.versions = prompt_versions(profile, reviewers=ctx.config.reviewers)
    st.log = ProgressLog.for_task(ctx.factory_root, st.project, task_id)
    # F-64 AC-1: a wall budget too small to hold the review reserve plus
    # a minimal implementer window refuses at attempt start, BEFORE any
    # seat starts — a run that could only fund its implementer by
    # squeezing review out of the budget never begins (the numbers are
    # named so the refusal reads as a budgeting decision, not a crash).
    if (st.budget["wall_clock_min"]
            < REVIEW_WALL_RESERVE_MIN + _MIN_IMPLEMENTER_WALL_MIN):
        return _refuse_wall_budget(st)
    # F-65 AC-1: a task a session would build must declare its file
    # scope BEFORE any seat starts — approval already refuses one, so a
    # scope-less task here is pre-F-65 state (or a hand-minted queue):
    # fail closed with the session-less scope_missing escalation,
    # whether or not the ledger holds the old contract's hash (an
    # approval from before F-65 approved no scope). The refusal is
    # budget-free (state.attempt_budget_used skips scope_missing).
    scope_paths = list(
        ((st.task.get("scope") or {}).get("paths") or [])
        if isinstance(st.task.get("scope") or {}, dict) else []
    )
    if st.task.get("kind") in ELIGIBLE_KINDS and not scope_paths:
        return _refuse_scope_missing(st)
    st.protected = list((profile.get("paths") or {}).get("protected") or [])
    st.implementer_system = assemble_implementer_prompt(profile)
    # The arbiter's seat keeps the base reviewer prompt; the reviewer
    # fan-out takes each seat's own lens (F-94): seat N of every review
    # here — round, final, and any repair or re-run of seat N — gets
    # reviewer_systems[N - 1].
    st.reviewer_system = assemble_reviewer_prompt(profile)
    st.reviewer_systems = reviewer_seat_prompts(profile, ctx.config.reviewers)
    # F-100: each reviewer seat's registry role, seat for seat with the
    # prompts above — seat 1 runs reviewer.conformance, seat 2
    # reviewer.hunt (different models, not just different lenses).
    st.reviewer_roles = [reviewer_seat_role(n, ctx.config.reviewers)
                         for n in range(1, ctx.config.reviewers + 1)]
    st.verifier_system = assemble_verifier_prompt(profile)
    # F-22: the project's vetted toolkit, per seat (a seat section in the
    # profile narrows the reviewer to a read-only subset). Resolved once,
    # against the loaded index, before any session starts — an index that
    # drifted since load_profile refuses here, not mid-attempt.
    st.toolkit_implementer = resolve_toolkit(profile, "implementer")
    st.toolkit_reviewer = resolve_toolkit(profile, "reviewer")

    _prepare_run_state(ctx, st)

    # F-59 → F-100: the attempt's provider record comes from the PARENT's
    # resolver — the implementer seat's spec, resolved through the ONE
    # role resolver against the run's registry config — resolved once,
    # before any session or run dir exists. A profile whose provider
    # cannot run here (vertex today), or whose stack falls outside what
    # the project approved, refuses as an environment failure that
    # spends no attempt, with the reason named. The record carries the
    # role, the stack and the alias-expanded requested model (AC-4).
    try:
        st.provider_record = resolve_role(
            profile, ctx.config, "implementer").provider_record()
    except ProviderError as exc:
        raise RunError(f"the project's provider cannot run here: {exc}") \
            from exc
    return None




def _phase_setup(ctx: _Ctx, st: _RunState) -> None:
    """Build the run clone under the setup trace phase, then the
    session seams (declared dependencies, the setup runner). The
    ``with trace.phase("setup")`` scope is this function's own, so an
    exception unwinds through it exactly as before the extraction."""
    with st.trace.phase("setup"):
        if st.ci_fix is None:
            _build_on_remote_default(st.work, st.repo_cfg["remote"],
                                     st.default_branch)
            st.branch = _branch_name(st.task_id, st.work.run_id)
            st.created = frozenset({st.branch})
            hardened_git(st.work.root, "checkout", "-q", "-b", st.branch)
            st.base_sha = _git_out(st.work.root, "rev-parse", "--verify",
                                   "HEAD^{commit}")
        else:
            # F-76 AC-3: a sweep-started CI fix round builds on the
            # PR branch's PROVED head — the same shape as F-75's
            # in-run round, entered from a fresh process. The remote
            # default head is fetched (the clone's origin is the
            # local source and can be stale — _build_on_remote_
            # default's rule) for the gates' base: the merge-base of
            # the proved head and the default head (an up-to-date
            # PR: the default head itself; a re-validated one: the
            # fork point — the PR's own diff either way). The head
            # guard already re-read the remote at run_once entry;
            # the push's LEASE is the last-line guard against a push
            # that landed since.
            st.branch = st.ci_fix.branch
            st.created = frozenset({st.branch})  # the lease guards it
            pr_sha = _fetch_sha(st.work.root, st.repo_cfg["remote"],
                                st.branch)
            if pr_sha != st.ci_fix.head_sha:
                raise RunError(
                    f"the PR branch {st.branch!r} no longer holds the "
                    f"validated head {st.ci_fix.head_sha[:12]} "
                    f"(it holds {pr_sha[:12]}) — the CI fix round "
                    "refuses to build on a head it did not validate; "
                    "the task returns to the queue and the sweep "
                    "re-validates the new head"
                )
            default_head = _fetch_sha(st.work.root, st.repo_cfg["remote"],
                                      st.default_branch)
            hardened_git(st.work.root, "checkout", "-q", "-B", st.branch,
                         st.ci_fix.head_sha)
            st.base_sha = _git_out(st.work.root, "merge-base",
                                   st.ci_fix.head_sha, default_head)
            # F-79 AC-1: the round continues work an earlier fix
            # round on this PR already got through L0 and L1 — when
            # the kept commit is still exactly one commit on the
            # head just fetched and proved. The base is unchanged,
            # so L0, L1, review and the push fence judge the WHOLE
            # range, kept commit included; the leased fast-forward
            # still starts from the pushed head.
            st.kept = _resume_kept_work(
                st.queue, st.task_id, st.work, st.branch,
                st.ci_fix.head_sha, ctx.factory_root, st.project, st.log)
            if st.kept is not None and st.kept["findings"]:
                st.prev_findings = list(st.kept["findings"])
        st.reports_dir = (ctx.factory_root / "reports"
                          / project_component(st.project)
                          / re.sub(r"[^\w.-]", "_", st.task_id))
        st.reports_dir.mkdir(parents=True, exist_ok=True)

    # F-84: the task's contract fact that shapes every session's
    # egress — with declared dependencies (F-71) the task's sessions
    # reach the package registries and the install guard is inert;
    # without them the settings drop the profile's network_allowlist
    # and install-class Bash commands are denied (installs come from
    # the lock, in the F-73 setup). WebSearch is denied for every
    # seat either way — that one is not contract-dependent.
    st.declared_deps = bool(st.task.get("dependencies"))
    # F-73 AC-1: the run clone's own setup seam — the same sandboxed
    # runner, settings shape and per-command timeout L0's setup uses,
    # bound to the SESSION's clone. Built once per run (the venv it
    # creates is anchored ignored and survives every attempt);
    # _ready_clone runs the command in each attempt, before any
    # session, and re-sets the factory identity every time.
    st.setup_command = (st.profile.get("commands") or {}).get("setup")
    st.setup_runner = None
    if st.setup_command:
        gate_settings(st.profile, st.work, ctx.factory_root)
        st.setup_runner = sandboxed_runner(
            st.work.root, st.work.settings_path,
            srt_bin_path=ctx.srt_bin_path, on_escapee=st.trace.append,
            profile=st.profile)


def _phase_round_entry(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """The per-round preflight: the attempt counter, the attempts and
    wall-window refusals (both keep the round's work), the peak-window
    stop and the clone's setup. Returns the round's terminal result, or
    ``None`` once the round proper may run (attempt_no/started set)."""
    st.attempt_no = st.used + 1
    st.trace.attempt = st.attempt_no
    st.started = now_iso()
    if st.attempt_no > st.max_attempts:
        url, escalation, note = _keep_work(
            ctx, st,
            "attempts_exhausted",
            "attempt budget already spent before this run")
        attempt = attempt_record(
            ctx, st, st.attempt_no - 1, st.started, "escalated", [], None,
            escalation=escalation,
            note=note,
            pr=url, builtin_runs=BUILTIN_LAYER_RUNS,
        )
        finish(ctx, st, attempt, "needs_human",
               ["1. attempt budget already spent"])
        return _result(st, "needs_human", st.task_id,
                       escalation=escalation, pr=url)
    remaining_min = st.budget["wall_clock_min"] - st.session_seconds / 60.0
    # F-64 AC-1: the implementer's window is what remains BEYOND
    # the review reserve. Wall clock is the unforgeable total
    # bound, measured here by the parent — never from a record —
    # and a round whose review the remaining wall cannot fund
    # must not run its implementer: review is never squeezed out
    # (the same rule F-41 AC-4 gives the final review).
    # F-117 AC-1: from the second round of a run on, a window
    # under FIX_ROUND_MIN_WALL_MIN parks here too — the round
    # loop and the CI fix round's promise share the ONE helper,
    # so nothing is ever promised a window it would refuse.
    impl_window = remaining_min - REVIEW_WALL_RESERVE_MIN
    st.impl_window = impl_window
    window_refusal = _impl_window_refusal(
        st.round_no + 1, remaining_min, st.budget["wall_clock_min"])
    if window_refusal is not None:
        url, escalation, note = _keep_work(
            ctx, st, "budget_exhausted", window_refusal)
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "escalated", [], None,
            escalation=escalation,
            note=note,
            pr=url, builtin_runs=BUILTIN_LAYER_RUNS,
        )
        finish(ctx, st, attempt, "needs_human", [
            "1. wall-clock budget spent: "
            + ("only the review reserve remains" if impl_window <= 0
               else f"{impl_window:.1f} min cannot fund a fix round "
                    f"(the floor is {FIX_ROUND_MIN_WALL_MIN:g} min)"),
        ])
        return _result(st, "needs_human", st.task_id,
                       escalation=escalation, pr=url)
    if in_peak_window(ctx.now(), ctx.config.peak_window):
        # R1-B2: an open-PR fix round waits in in_review (the
        # sweep re-enters it off-peak), never ready-with-slot.
        st.queue.transition(
            st.task_id, _abort_requeue_status(st.queue.get(st.task_id)))
        st.trace.run_end("aborted")  # no attempt recorded: the run stopped
        return _result(st, "peak_window", st.task_id)

    # F-73 AC-1: ready the clone before any session — the factory
    # identity (re-set every attempt) and the profile's setup. A
    # broken setup fails every task the same way, so like an
    # orchestrator error it stops the loop; but no session ran,
    # so it spends no attempt budget.
    if st.setup_runner is not None:
        # The gate settings again, every attempt: a session of
        # this run wrote ITS settings (no package registries,
        # F-84) to the same file, and setup installs packages.
        gate_settings(st.profile, st.work, ctx.factory_root)
    setup_refusal = _ready_clone(st.work, st.setup_runner,
                                 st.setup_command, ctx.gate_timeout_sec)
    if setup_refusal is not None:
        reason = _esc(st, setup_refusal)
        # F-110 AC-4: a setup failure on a branch that already
        # carries COMMITTED work is a different fact from one on
        # a pristine clone — with the reset above, only a commit
        # can change what the retry's setup sees. The marker is
        # production diagnostics (the owner reading any
        # setup_failed task sees whether the model's own head
        # broke the setup) and the bench's error classification
        # reads the same truth.
        tip = gitcmd.run(
            ["-C", str(st.work.root),
             "rev-parse", "--verify", "--quiet",
             f"refs/heads/{st.branch}"],
            hardened=True, capture=True, text=True,
        ).stdout.strip()
        if tip and tip != st.base_sha:
            reason += (f" — after committed work on the branch "
                       f"({tip[:12]}, base {st.base_sha[:12]}): the "
                       "setup is judging the model's own head")
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "fail", [], None, builtin_runs=BUILTIN_LAYER_RUNS,
            escalation="setup_failed", note=reason)
        finish(ctx, st, attempt,
               _abort_requeue_status(st.queue.get(st.task_id)),
               [f"1. [setup_failed] {reason}"])
        return _result(st, "error", st.task_id, escalation="setup_failed")
    return None


def _phase_implement(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """Run the round's implementer session: the prompt (carrying the
    fix findings, the CI findings and the kept work as seeded), the
    quota abort, the scope-request escalation, and the commit of
    whatever the session produced (``head_sha``)."""
    # The fix block below carries the newest entry's findings,
    # so that entry renders without them (read once, not
    # twice — the entry itself still renders, F-10 AC-10) and
    # no entry ever renders the seeding hashes.
    with st.trace.phase("implementer") as impl_spend:
        prompt = _implementer_prompt(
            st.task, st.slice_, st.branch,
            st.log.render(omit_last_findings=st.prev_findings is not None),
            st.attempt_no, st.max_attempts, fix_findings=st.prev_findings,
            ci_findings=st.ci_fix_findings,
            kept=st.kept if st.round_no == 1 else None,
            setup_command=st.setup_command)
        t0 = time.monotonic()
        impl = ctx.session_runner(
            "implementer", prompt, st.work.root, st.profile,
            factory_root=ctx.factory_root, max_turns=st.budget["max_turns"],
            # F-100: the seat's role and the registry config —
            # the ONE resolver reads them.
            role="implementer", config=ctx.config,
            # F-64: the implementer may spend the budget MINUS
            # the review reserve — the fan-out runs inside the
            # reserve this window leaves.
            timeout_min=st.impl_window, protected=st.protected,
            system_prompt=st.implementer_system,
            srt_bin_path=ctx.srt_bin_path,
            run_id=st.work.run_id, task_id=st.task_id,
            trace_sink=st.trace.append,  # F-30: live tool_call events
            toolkit=st.toolkit_implementer,  # F-22: vetted toolkit
            # F-84: the contract's declared dependencies shape
            # this session's registry egress.
            declared_dependencies=st.declared_deps,
        )
        st.session_seconds += time.monotonic() - t0
        st.records = [impl]
        st.impl = impl
        impl_spend.add(impl)
        # F-27: the session's vents reach the task's progress log
        # the moment the session returns — before any gate can
        # crash, and whatever the session's outcome was.
        _log_vents(st.log, impl, "implementer", st.work.run_id,
                   st.task_id, st.egress_secrets)
        st.trace.session_end(impl, "implementer")  # F-30
        if is_quota(impl):
            # F-118 AC-3: the implementer died on quota
            # before any gate — the attempt still links a
            # stored report, its emptiness explained.
            note = _quota_reason(impl)
            impl_path = None
            with contextlib.suppress(Exception):
                impl_path = _store(
                    st.reports_dir, st.work.run_id, st.attempt_no,
                    st.reports, builtin_runs=BUILTIN_LAYER_RUNS,
                    judged_tree=_judged_tree(st.work.root,
                                             st.head_sha),
                    stopped=_stopped_entry(
                        seat="implementer", status=impl.status,
                        reason=f"quota: {note or ''}",
                        secrets=(*st.egress_secrets,),
                        api_status=impl.api_status))
            attempt = attempt_record(
                ctx, st, st.attempt_no, st.started, "aborted", st.records,
                impl_path, builtin_runs=BUILTIN_LAYER_RUNS,
                escalation="quota_exhausted", note=note)
            finish(ctx, st, attempt,
                   _abort_requeue_status(st.queue.get(st.task_id)),
                   [f"1. quota: {note}"])
            return _result(st, "quota_exhausted", st.task_id,
                           escalation="quota_exhausted")

        # F-65 AC-3: a valid scope request escalates AT ONCE
        # — no round is spent reverting anything, no review
        # runs. The record is session-written, so the
        # requests are parent-validated (bounds + shape);
        # the SURVIVORS are safe to trust because a request
        # can only ESCALATE, never widen — but every path
        # and reason is attacker TEXT, so the note renders
        # each through escape_approval_text (the F-63
        # spoof class) BEFORE it lands in the attempt note
        # (the queue would refuse control bytes at its next
        # load otherwise). A request list that validates to
        # nothing is reported to the next round instead.
        scope_requests, request_refusals = parse_scope_requests(
            impl, st.egress_secrets)
        if scope_requests:
            shown = "; ".join(
                f"{escape_approval_text(req['path'])} "
                f"({escape_approval_text(req['reason'])})"
                for req in scope_requests
            )
            refusal_note = (
                " — dropped as invalid: " + "; ".join(
                    escape_approval_text(r) for r in request_refusals
                )
            ) if request_refusals else ""
            note = (
                "the implementer requested a wider scope: "
                f"{shown}{refusal_note} — widen scope.paths in "
                "the queue, record the re-approval "
                "(`factory approve --adopt`), then `factory "
                "recover "
                "--evidence` (a request never widens anything "
                "by itself)"
            )
            st.path = _store(
                st.reports_dir, st.work.run_id, st.attempt_no, st.reports,
                judged_tree=_judged_tree(st.work.root, st.head_sha),
                stopped=_stopped_entry(
                    seat="implementer",
                    status=impl.status,
                    reason="requested a wider scope before any "
                           "gate ran",
                    secrets=(*st.egress_secrets,)), builtin_runs=BUILTIN_LAYER_RUNS)
            url, escalation, note = _keep_work(
                ctx, st, "scope_change_needed", note)
            attempt = attempt_record(
                ctx, st, st.attempt_no, st.started, "escalated",
                st.records, st.path, builtin_runs=BUILTIN_LAYER_RUNS,
                escalation=escalation, note=note,
                pr=url,
            )
            finish(ctx, st, attempt, "needs_human", [
                "1. [scope] implementer requested a wider scope: "
                + shown,
            ])
            return _result(st, "needs_human", st.task_id,
                           escalation=escalation,
                           pr=url, reports=st.reports)
        for refusal in request_refusals:
            st.extra_findings.append(
                f"[scope request ignored] {escape_approval_text(refusal)}"
            )

        if impl.status != "completed":
            st.extra_findings.append(
                f"[session {impl.status}] the implementer session ended: "
                f"{impl.reason}"
            )
        else:
            st.head_sha, void = _commit_work(
                st.work, st.branch, st.base_sha,
                f"{st.task_id}: attempt {st.attempt_no}"
            )
            if void:
                st.extra_findings.append(void)
    return None


def _phase_gates(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """The gates on the round's clean clone (``st.clean``, created and
    finally-cleaned by the driver) — the registered gate sequence
    (:data:`GATE_LAYERS`, F-54), one entry per validator layer, run in
    list order. The loop itself carries no layer-specific branch: each
    entry's callable keeps its own preconditions (L1 only after L0
    passed, the final review only when owed) and returns a ``RunResult``
    only to end the round. L3 (F-14) and L4 (F-15) land as one list
    entry each, not as another round of edits through this module."""
    for layer in GATE_LAYERS:
        result = layer.run(ctx, st)
        if result is not None:
            return result
    st.changed = [c.path for c in diff_name_status(
        st.clean.root, st.base_sha, cast(str, st.head_sha))]
    return None




def _layer_l0(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """The built-in L0 entry: the full gate on the clean clone, the one
    mechanical repair (F-86), the guarded-strike state and the
    escalation exit — today's exact order, kept inside the callable so
    the sequence loop stays uniform."""
    st.runner, st.l0 = _full_l0(ctx, st, st.clean, cast(str, st.head_sha))
    result = _gates_lint_repair(ctx, st, transitions=RUN_TRANSITIONS)
    if result is not None:
        return result
    # R1-F2: the net diff's guarded state — True while
    # this round's L0 still sees a guarded hit (never
    # reverted), False once it does not.
    st.guard_pending = bool(_guarded_strike_keys(st.l0))
    if st.l0.escalations:
        result = _gates_l0_escalation(
            ctx, st, transitions=RUN_TRANSITIONS,
            builtin_runs=BUILTIN_LAYER_RUNS)
        if result is not None:
            return result
    return None


def _layer_l1(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """The built-in L1 entry: only when L0 passed (the precondition
    lives here, not in the loop), then F-79's validated-kept stamp once
    L1 passed too — nothing this entry does can end the round."""
    if st.l0.verdict == "pass":
        with st.trace.phase("L1"):
            st.l1 = run_l1(st.profile, st.clean.root, st.base_sha,
                           cast(str, st.head_sha), task=st.task,
                           runner=st.runner,
                           timeout_sec=ctx.gate_timeout_sec)
            st.reports["L1"] = st.l1.to_dict()
            st.trace.gate_checks(st.reports["L1"])  # F-30 AC-3
        if st.l1.verdict == "pass":
            # F-79 AC-1: validated — kept before the
            # review (or anything else) can end the
            # round without a publish.
            _keep_wip(ctx, st, cast(str, st.head_sha))
            v_report, st.verify_evidence = run_verify_after_l1(
                st.profile, st.clean.root, st.runner,
                egress_secrets=st.egress_secrets, observe=st.observe,
                reports_dir=st.reports_dir, run_id=st.work.run_id,
                attempt_no=st.attempt_no,
            )
            if v_report is not None:
                st.reports["verify"] = v_report
    return None


def _layer_l2(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """The built-in L2 entry: the round's delta review, then the F-41
    final full review when one is owed."""
    # A round that owes a final-review repeat (F-41 AC-3)
    # skips its regular review entirely: the repeat is
    # the round's review, over the full diff.
    if (st.l1 is not None and st.l1.verdict == "pass"
            and (st.reports.get("verify") or {}).get("verdict") != "fail"
            and not st.final_pending):
        result = _review_round(ctx, st)
        if result is not None:
            return result
    if st.final_pending or (
        st.reviewed and st.l2 is not None
            and st.l2.verdict == "pass" and st.delta is not None
    ):
        result = _review_final(ctx, st)
        if result is not None:
            return result
    return None


# The built-in layers' callables, in sequence order: what the registry's
# validator exempts, by identity, and what every reader of the registry and
# every store is handed (F-54). One value, so no call site names another three.
BUILTIN_LAYER_RUNS = (_layer_l0, _layer_l1, _layer_l2)
# The run-outcome transitions the review code calls (F-55 S2c-3, ruling D2): one
# named object, handed to the moved review code as a required keyword-only
# argument. Each field is a wrapper that reads THIS module's binding at call
# time, so a seam put on any of the four is obeyed by the moved code, as it was
# when that code lived here.
RUN_TRANSITIONS = RunTransitions(
    finish=lambda *a, **k: finish(*a, **k),
    result=lambda *a, **k: _result(*a, **k),
    quota_exhausted=lambda *a, **k: _quota_exhausted(*a, **k),
    keep_work=lambda *a, **k: _keep_work(*a, **k))


def _review_round(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """The orchestrator's entry to the moved round review (F-55 S2c-3). It
    stays under the review's own name and in its own call shape, so a seam
    on ``orchestrator._review_round`` — f128's spy takes ``(ctx, st)`` —
    still wraps it; ``_layer_l2`` calls it through this module's name, and
    the move is bound here, at call time."""
    return review_round(ctx, st, transitions=RUN_TRANSITIONS,
                        builtin_runs=BUILTIN_LAYER_RUNS)


def _review_final(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """The orchestrator's entry to the moved final review (F-55 S2c-3):
    the same shape as the round's, for the same reason."""
    return review_final(ctx, st, transitions=RUN_TRANSITIONS,
                        builtin_runs=BUILTIN_LAYER_RUNS)
# This module binds the registry's list (factory/pipeline/gatelayers.py) for its
# own reads — the gate loop and the unrun-layer refusal — and changes it only in
# place, here, where its three built-in entries go in once their callables exist.
# Never rebind it, here or there: the two bindings are one list, which is what
# lets a test swap the registry through both at once.
GATE_LAYERS[:] = [
    GateLayer("L0", _layer_l0),
    GateLayer("L1", _layer_l1),
    GateLayer("L2", _layer_l2),
]


def _phase_review(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """F-72 AC-2: an arbiter settles a non-converging review before
    the owner. Where review_not_converging fires today (the F-23
    no-progress stop, the F-41 exhausted final review) and there are
    findings to rule on, the parent first starts ONE arbiter session
    per run: it gets the contract, the diff and ONLY the repeated
    findings (id + text) — never the implementer's or the reviewer's
    argument — and rules each finding valid | invalid | contract
    through the structured ruling protocol. A contract ruling, a
    failed arbiter session, or a second stop after a ruling escalates
    review_not_converging with the rulings attached; invalid drops
    the finding (recorded); all-invalid settles the dispute and the
    round publishes; valid grants exactly one more fix round. The
    arbiter can never pass L0/L1, approve or merge — its only powers
    are dropping findings it rules wrong and naming the contract at
    fault."""
    st.arbiter_fix = False
    if not (st.l2 is not None and st.l2.findings
            and (_round_stuck(st.l0, st.l1, st.l2) or st.final_exhausted)):
        return None
    arb_findings = [f for f in st.l2.findings
                    if isinstance(f, L2Finding)]
    arb_error: "str | None" = None
    if st.arbiter_used:
        arb_error = ("the review is still not converging "
                     "after the arbiter's ruling")
    elif st.attempt_no >= st.max_attempts:
        # R1-F10: a ruling's extra round can never run —
        # no session is spent, and the stop escalates as
        # it did before the seat existed.
        arb_error = ("no attempt budget remains for an "
                     "arbiter ruling's extra round")
    else:
        remaining_arb = (st.budget["wall_clock_min"]
                         - st.session_seconds / 60.0)
        if remaining_arb <= 0:
            arb_error = ("wall-clock budget spent before "
                         "the arbiter")
        else:
            arb_diff = review_diff(st.work.root, st.base_sha, st.head_sha)
            t0 = time.monotonic()
            arb_record = ctx.session_runner(
                "arbiter",
                # F-124: the review's own files — the list its seats read
                # is the list the arbiter is shown was cut.
                _arbiter_prompt(st.task, arb_diff, arb_findings,
                                files=st.review_files),
                st.work.root, st.profile,
                role="arbiter", config=ctx.config,
                factory_root=ctx.factory_root,
                max_turns=ARBITER_TURN_CAP,
                timeout_min=remaining_arb,
                protected=st.protected,
                system_prompt=st.reviewer_system,
                srt_bin_path=ctx.srt_bin_path,
                run_id=st.work.run_id, task_id=st.task_id,
                trace_sink=st.trace.append,
                toolkit=st.toolkit_reviewer,
                declared_dependencies=st.declared_deps,
            )
            st.session_seconds += time.monotonic() - t0
            st.records.append(arb_record)
            _log_vents(st.log, arb_record, "arbiter", st.work.run_id,
                       st.task_id, st.egress_secrets)
            st.trace.session_end(arb_record, "arbiter")
            st.arbiter_used = True
            if arb_record.status == "completed":
                parsed = parse_arbiter_rulings(
                    arb_record.result,
                    [f.id for f in arb_findings])
                if parsed.error is not None:
                    arb_error = parsed.error
                else:
                    st.arbiter_rulings = parsed.rulings
            else:
                arb_error = (
                    "the arbiter session ended: "
                    + _esc(st, arb_record.reason or "no reason"))
    if arb_error is not None:
        return _arbiter_error_park(
            ctx, st, arb_error,
            transitions=RUN_TRANSITIONS,
            builtin_runs=BUILTIN_LAYER_RUNS)

    contract_rulings = [r for r in (st.arbiter_rulings or [])
                        if r["ruling"] == "contract"]
    if contract_rulings:
        return _arbiter_contract_park(
            ctx, st, contract_rulings,
            transitions=RUN_TRANSITIONS,
            builtin_runs=BUILTIN_LAYER_RUNS)

    valid_rulings = [r for r in (st.arbiter_rulings or [])
                     if r["ruling"] != "contract"]
    dropped = [r for r in valid_rulings
               if r["ruling"] == "invalid"]
    kept_ids = {r["id"] for r in valid_rulings
                if r["ruling"] == "valid"}
    for drop in dropped:
        st.extra_findings.append(
            f"[L2 arbiter] {drop['id']} ruled invalid — "
            f"dropped ({_esc(st, drop['reason'])}) — for the "
            "record, not to fix"
        )
    if not kept_ids:
        # All invalid: the dispute was noise; the findings
        # drop (recorded, the verifier_dropped shape — they
        # leave the findings list and ride their own
        # ledger) and the round publishes through the
        # normal gate chain — L0/L1 already passed and the
        # F-41 final review still runs when due.
        st.l2 = replace(st.l2, verdict="pass", no_progress=False,
                        no_progress_reason=None, findings=[])
        st.reports["L2"] = {
            **st.l2.to_dict(),
            "arbiter_rulings": st.arbiter_rulings,
            "arbiter_dropped": dropped,
        }
        st.final_exhausted = False
    else:
        # At least one valid ruling: exactly one more fix
        # round, carrying only the findings that stand.
        kept_dicts = []
        for f in st.l2.findings:
            entry = {"text": f.text}
            for key in ("id", "axis", "severity", "file",
                        "line", "reported_by"):
                if getattr(f, key, None) is not None:
                    entry[key] = getattr(f, key)
            kept_dicts.append(entry)
        st.reports["L2"] = {
            **st.reports["L2"],
            "findings": [e for e in kept_dicts
                         if e.get("id") in kept_ids],
            "arbiter_rulings": st.arbiter_rulings,
            "arbiter_dropped": dropped,
        }
        st.arbiter_fix = True
        if st.final_exhausted:
            # The arbiter's round IS the final repeat: the
            # next round runs its review as the final one.
            st.final_pending = True
            st.final_exhausted = False
    return None



def _phase_verdict(ctx: _Ctx, st: _RunState) -> None:
    """Store the round's report (explaining an empty one), render the
    numbered findings, and compute whether every gate passed."""
    # F-118 AC-3: a round that ended before any gate result
    # (the implementer session died, nothing was committed)
    # stores its report with WHY it is empty — never the
    # audit's silent {"L0": null, "L1": null, "L2": null}.
    round_stopped = None
    if all(st.reports.get(_layer) is None
           for _layer in gate_layer_names(BUILTIN_LAYER_RUNS)):
        decider = _session_decider_record(st.records)
        if decider is not None:
            round_stopped = _stopped_entry(
                seat=getattr(decider, "seat", None),
                status=getattr(decider, "status", None),
                reason=(getattr(decider, "reason", None)
                        or "no reason given"),
                secrets=(*st.egress_secrets,))
        else:
            round_stopped = _stopped_entry(
                step="round",
                reason=(_session_decider_line(st.records)
                        or (st.extra_findings[0]
                            if st.extra_findings else
                            "the round ended before any gate "
                            "result")),
                secrets=(*st.egress_secrets,))
    st.path = _store(st.reports_dir, st.work.run_id, st.attempt_no,
                     st.reports, builtin_runs=BUILTIN_LAYER_RUNS, would_refuse=st.would_refuse,
                     judged_tree=_judged_tree(st.work.root, st.head_sha),
                     stopped=round_stopped)
    st.findings = _numbered_findings(st.reports, st.extra_findings, builtin_runs=BUILTIN_LAYER_RUNS,
                                     secrets=(*st.egress_secrets,))
    _carry_unreviewed(st)  # F-138: a reviewed round's own keep, or none
    # F-54: the verdict reads the registered sequence's reports — every
    # layer, in registration order. A registered layer's ``fail`` fails
    # the round; a registered layer that wrote no report blocks a pass
    # exactly the way a missing L2 report does today.
    st.passed = all(
        (st.reports.get(_layer) or {}).get("verdict") == "pass"
        for _layer in gate_layer_names(BUILTIN_LAYER_RUNS))


def _round_end_repeated_scope(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """F-65 AC-3: the SAME out-of-scope path flagged in two rounds of
    this run — the implementer had a fix round carrying "revert it,
    or request the wider scope" and kept the file anyway. Escalate
    now, before any more rounds: the move is the owner's — widen
    the contract or drop the task."""
    repeated_scope = sorted(
        path_ for path_, count in st.scope_repeats.items() if count >= 2
    )
    if repeated_scope:
        # The path is a git path the implementer NAMED — it
        # goes into the durable attempt note, so it passes
        # the F-43 seam with this run's secrets before the
        # display escape (R1-2's class: a drift file named
        # after the seat token must not land raw in the
        # queue).
        shown = ", ".join(
            escape_approval_text(
                scrub_session_text(path_, st.egress_secrets))
            for path_ in repeated_scope
        )
        note = (
            "the same out-of-scope path(s) in two rounds of "
            f"this run: {shown} — the implementer will not "
            "revert them; widen scope.paths in the queue, "
            "record the re-approval (`factory approve "
            "--adopt`), then "
            "`factory recover --evidence`, or drop the task "
            "(the fix round told it to revert or request)"
        )
        url, escalation, note = _keep_work(
            ctx, st, "scope_change_needed", note)
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "escalated",
            st.records, st.path, builtin_runs=BUILTIN_LAYER_RUNS,
            escalation=escalation, note=note,
            sentinels=list(st.l0.sentinel_results)
            if st.l0 is not None else None,
            review_drops=_review_drops(st.l2),
            review_rerates=_review_rerates(st.l2),
            final_review=st.final_field,
            pr=url,
        )
        finish(ctx, st, attempt, "needs_human", st.findings,
               finding_keys=st.round_keys)
        return _result(st, "needs_human", st.task_id,
                       escalation=escalation,
                       pr=url, reports=st.reports)
    return None  # no path repeated: the round's other exits decide




def _phase_publish(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """The validated round's publish, under the publish trace phase:
    the body and fences, the push/PR, the durable bookkeeping, and
    the CI wait that either ends the run, parks it ci_failed, or
    starts the fix round (``None``)."""
    with st.trace.phase("publish"):
        body, pr_title, foreign, identity_repaired = _publish_body(ctx, st)
        url = _publish_push(ctx, st, body, pr_title, identity_repaired)
        _publish_record(ctx, st, url, foreign, identity_repaired, builtin_runs=BUILTIN_LAYER_RUNS)
        published = _publish_ci_wait(
            ctx, st, url, transitions=RUN_TRANSITIONS, builtin_runs=BUILTIN_LAYER_RUNS)
        if published is None:
            return None  # the CI fix round: the phase ends, the loop goes on
    st.trace.run_end("published")  # after phase_end: the last line
    return published


def _phase_round_end(ctx: _Ctx, st: _RunState) -> "RunResult | None":
    """A failed round's exits, in order: the repeated-scope park, the
    F-23 no-progress stop, the F-41 exhausted final review, the
    attempt budget, and — for none of those — the failed-round record
    whose findings seed the next round's fix prompt (``None``)."""
    result = _round_end_repeated_scope(ctx, st)
    if result is not None:
        return result

    # F-23 no-progress stop: apply_convergence decided, where
    # the prior set was in hand, that this FAIL gives the next
    # round nothing it can fix — every finding is a carried
    # repeat from this run on untouched code (the bounce the
    # stop exists for; a carry seeded from an earlier run does
    # not count, and a repeat on a file the fix touched is an
    # attempt in progress), or every finding was dropped as
    # out of scope and the declared fail stands with nothing
    # left. Escalate instead of spending the round — and only
    # when the round's own L0/L1 passed (_round_stuck): fresh
    # deterministic findings are actionable work, whatever the
    # review repeats. F-72: an arbiter already granted this
    # round (arbiter_fix), so the stop is spent.
    if not st.arbiter_fix and _round_stuck(st.l0, st.l1, st.l2):
        note = _NO_PROGRESS_NOTES[
            cast("Any", st.l2).no_progress_reason]
        url, escalation, note = _keep_work(
            ctx, st, "review_not_converging", note)
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "escalated",
            st.records, st.path, builtin_runs=BUILTIN_LAYER_RUNS,
            escalation=escalation, note=note,
            sentinels=list(st.l0.sentinel_results)
            if st.l0 is not None else None,
            review_drops=_review_drops(st.l2),
            review_rerates=_review_rerates(st.l2),
            final_review=st.final_field,
            pr=url,
        )
        finish(ctx, st, attempt, "needs_human", st.findings,
               finding_keys=st.round_keys)
        return _result(st, "needs_human", st.task_id,
                       escalation=escalation, pr=url,
                       reports=st.reports)

    # F-41 AC-3: a failed final review whose repeat budget is
    # spent escalates here — before the attempt accounting,
    # because another implementer round is exactly what the
    # bound exists to refuse. Nothing is published with an
    # unresolved blocking or major finding. F-72: the arbiter
    # may have granted the round above (arbiter_fix).
    if not st.arbiter_fix and st.final_exhausted:
        url, escalation, note = _keep_work(
            ctx, st, "review_not_converging",
            "the final full review failed and its repeat budget "
            f"is spent (final_review_repeats="
            f"{ctx.config.final_review_repeats}): an unresolved "
            "blocking or major finding stands, so nothing was "
            "published")
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "escalated",
            st.records, st.path, builtin_runs=BUILTIN_LAYER_RUNS,
            escalation=escalation,
            note=note,
            sentinels=list(st.l0.sentinel_results)
            if st.l0 is not None else None,
            review_drops=_review_drops(st.l2),
            review_rerates=_review_rerates(st.l2),
            final_review=st.final_field,
            pr=url,
        )
        finish(ctx, st, attempt, "needs_human", st.findings,
               finding_keys=st.round_keys)
        return _result(st, "needs_human", st.task_id,
                       escalation=escalation, pr=url,
                       reports=st.reports)

    st.used += 1
    if st.attempt_no >= st.max_attempts:
        url, escalation, exhaust_note = _keep_work(
            ctx, st, "attempts_exhausted",
            "attempt budget spent without a passing round")
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "escalated",
            st.records, st.path, builtin_runs=BUILTIN_LAYER_RUNS,
            escalation=escalation,
            note=exhaust_note,
            sentinels=list(st.l0.sentinel_results)
            if st.l0 is not None else None,
            review_drops=_review_drops(st.l2),
            review_rerates=_review_rerates(st.l2),
            final_review=st.final_field,
            pr=url,
        )
        finish(ctx, st, attempt, "needs_human", st.findings,
               finding_keys=st.round_keys)
        return _result(st, "needs_human", st.task_id,
                       escalation=escalation, pr=url,
                       reports=st.reports)
    attempt = attempt_record(
        ctx, st, st.attempt_no, st.started, "fail", st.records, st.path,
        sentinels=list(st.l0.sentinel_results)
        if st.l0 is not None else None,
        review_drops=_review_drops(st.l2),
        review_rerates=_review_rerates(st.l2),
        final_review=st.final_field, builtin_runs=BUILTIN_LAYER_RUNS,
    )
    finish(ctx, st, attempt, None, st.findings,
           finding_keys=st.round_keys)
    st.prev_findings = _fix_findings(
        st.reports, st.extra_findings, st.l2, st.reviewed,
        st.last_valid_l2, secrets=(*st.egress_secrets,))
    st.task = st.queue.get(st.task_id)
    return None


def _phase_round_error(ctx: _Ctx, st: _RunState, exc: Exception
                       ) -> "RunResult | None":
    """The orchestrator itself failed mid-round (gh after the push, a
    gate crash, a reviewer timeout, ...). The attempt is recorded so
    the budget is spent and a persistent failure escalates instead of
    re-running both seats forever (PR #22 review finding 2). Once the
    branch is public the failure is the owner's to resolve:
    needs_human with the branch kept. Returns ``None`` when the
    caller must re-raise (the PR-opened crash window)."""
    if st.opened:
        # The PR is open and its pass attempt is saved; run_once
        # re-queues and the next run finishes the bookkeeping
        # (_finish_unrecorded_publish) without a second PR.
        return None
    deterministic = not st.pushed and isinstance(exc, (PushRefused, PRBodyError))
    st.path = None
    with contextlib.suppress(Exception):
        # F-118 AC-3: the crash's own report explains its
        # emptiness when no gate had run (best-effort, like
        # the store itself).
        error_stopped = None
        if all(st.reports.get(_layer) is None
               for _layer in gate_layer_names(BUILTIN_LAYER_RUNS)):
            error_stopped = _stopped_entry(
                step="orchestrator error",
                reason=f"{type(exc).__name__}: {exc}",
                secrets=(*st.egress_secrets,))
        st.path = _store(st.reports_dir, st.work.run_id, st.attempt_no,
                         st.reports, builtin_runs=BUILTIN_LAYER_RUNS, would_refuse=st.would_refuse,
                         judged_tree=_judged_tree(st.work.root,
                                                  st.head_sha),
                         stopped=error_stopped)
    note = f"{type(exc).__name__}: {exc}"[:500]
    # A fence or PR-body refusal can't pass on retry (like L0's
    # protected-path class): escalate at once instead of
    # spending the budget re-running both seats.
    if st.pushed:
        escalation = "pr_create_failed"
    elif deterministic:
        escalation = "publish_refused"
    else:
        escalation = "orchestrator_error"
    if not st.round_attempt_landed:
        # F-45 AC-4 (m-13): the round's own finish() did NOT
        # record an attempt (it failed at or before
        # append_attempt) — the error is this round's one
        # attempt. When the flag IS set, finish() already
        # recorded it, and a second append here would
        # double-spend the budget for one failure.
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "escalated",
            st.records, st.path, builtin_runs=BUILTIN_LAYER_RUNS, escalation=escalation, note=note)
        findings = _numbered_findings(
            st.reports, [f"[{escalation}] {note}"], builtin_runs=BUILTIN_LAYER_RUNS,
            secrets=(*st.egress_secrets,))
        st.queue.append_attempt(st.task_id, attempt)
        st.last_reason = attempt.get("reason")
        _progress_best_effort(
            st.log,
            {"run_id": st.work.run_id, "attempt": st.attempt_no,
             "outcome": attempt["outcome"], "escalation": escalation,
             "findings": findings},
            st.task_id,
        )
    st.trace.run_end("failed", escalation=escalation)  # F-30
    if st.pushed:
        task = st.queue.get(st.task_id)
        task["links"] = {**(task.get("links") or {}),
                         "branch": st.branch}
        st.queue.transition(st.task_id, "needs_human")
        return _result(st, "needs_human", st.task_id,
                       escalation="pr_create_failed",
                       reports=st.reports)
    if deterministic:
        # F-79: the push fence or the PR-body gate refused
        # this range, and retrying cannot change that — kept
        # work is IN the range, so resuming from it would
        # meet the same refusal forever. It goes (and with
        # it whatever the fence objected to, off the disk).
        with contextlib.suppress(Exception):
            _forget_wip(st.queue, ctx.factory_root, st.project,
                        st.task_id)
        st.queue.transition(st.task_id, "needs_human")
        return _result(st, "needs_human", st.task_id,
                       escalation="publish_refused",
                       reports=st.reports)
    # R1-B2: a fix round on an already-open PR returns to
    # in_review (the sweep owns the PR again), never ready.
    st.queue.transition(
        st.task_id, _abort_requeue_status(st.queue.get(st.task_id)))
    return _result(st, "error", st.task_id,
                   escalation="orchestrator_error",
                   reports=st.reports)


def _run_task(ctx: _Ctx, slice_: dict | None,
              ci_fix: sweep.CIFixSeed | None = None) -> RunResult:
    """Take one picked task from a ready clone to a PR, an escalation
    or a stop — the driver over the phase functions (F-53): prepare,
    setup, then the round loop (entry checks, implementer, gates on a
    clean clone, the arbiter, the verdict, publish or the failed
    round's exits), with the error path recording one attempt per
    failed round. Every value the phases share rides ``_RunState``;
    the run lease, the trace phases and the clone cleanups keep the
    nesting they always had, so an exception unwinds through the same
    guards."""
    st = _RunState(ctx=ctx, slice_=slice_, ci_fix=ci_fix)
    result = _phase_prepare(ctx, st)
    if result is not None:
        return result
    st.work = create_run(st.project, st.source,
                         factory_root=ctx.factory_root,
                         ref=st.default_branch)
    profile = st.profile
    egress_secrets = run_secrets(profile, config=ctx.config)
    st.egress_secrets = egress_secrets
    st.trace = TraceWriter(ctx.factory_root, st.project, st.work.run_id,
                           st.task_id, extra_secrets=egress_secrets)
    try:
        _phase_setup(ctx, st)
        while True:
            result = _phase_round_entry(ctx, st)
            if result is not None:
                return result
            _round_reset(st, builtin_runs=BUILTIN_LAYER_RUNS)
            try:
                result = _phase_implement(ctx, st)
                if result is not None:
                    return result
                if st.head_sha is not None:
                    st.clean = create_run(
                        st.project, st.work.root,
                        factory_root=ctx.factory_root,
                        ref=st.head_sha)
                    try:
                        result = _phase_gates(ctx, st)
                        if result is not None:
                            return result
                    finally:
                        # F-86: ``st.clean`` is created before the
                        # try and rebound only after the previous
                        # clone was cleaned, so this always owns the
                        # round's CURRENT clone — whichever pass died.
                        cleanup_run(st.clean)
                result = _phase_review(ctx, st)
                if result is not None:
                    return result
                _phase_verdict(ctx, st)
                if st.passed:
                    result = _phase_publish(ctx, st)
                    if result is not None:
                        return result
                    continue  # the CI fix round: same loop, next round
                result = _phase_round_end(ctx, st)
                if result is not None:
                    return result
            except Exception as exc:
                result = _phase_round_error(ctx, st, exc)
                if result is not None:
                    return result
                raise
    except BaseException as exc:
        # F-30: a run that ends without a recorded outcome still gets its
        # terminal marker — idempotent, so a re-raise after a recorded
        # outcome (the opened-PR path above) never rewrites it. Operator
        # stops (Ctrl-C, SystemExit) are aborts, not failures: metrics
        # read "failed" as "the factory or the agent broke".
        st.trace.run_end(
            "aborted" if isinstance(exc, (KeyboardInterrupt, SystemExit))
            else "failed")
        raise
    finally:
        cleanup_run(st.work)



# -------------------------------------------------------------- the loop --


def _with_park_label(queue_path: Path | str, result: RunResult) -> RunResult:
    """F-92 AC-2: the parked result with its owner-facing class — both
    classes when keeping the work replaced the one the run escalated on.
    Read off the queue's own record of the park (the parent-written
    attempt), best-effort: an unreadable queue leaves the plain class."""
    if not result.task_id:
        return result
    try:
        attempts = TaskQueue(queue_path).get(result.task_id).get("attempts")
    except Exception:  # noqa: BLE001 — a display read never fails the loop
        return result
    if not attempts:
        return result
    label = park_label(attempts[-1])
    if label is None or label == result.escalation:
        return result
    return dataclasses.replace(result, park_label=label)


def run_loop(queue_path: Path | str, profile_path: Path | str | None = None,
             **kwargs) -> LoopResult:
    """Run until the queue is empty, quota, the peak window or an
    orchestrator error — parking escalations and carrying on (F-72 AC-5).

    Accepts :func:`run_once`'s keyword arguments. Each run starts by
    reclaiming orphaned run dirs and abandoned ``in_progress`` tasks. A
    ``needs_human`` outcome no longer stops the loop: the task is parked
    (never re-picked — only ``ready`` tasks are eligible) and the next
    eligible task runs. The parked tasks ride the result
    (:attr:`LoopResult.parked`) for the caller to print and to make the
    process exit honest.

    F-106: an ``idle`` run whose sweep stamped at least one NEW merge
    runs another pass instead of stopping ``queue_empty`` — the sweep
    stamps ``links.merged`` after the pick, so the dependents that merge
    unblocked are picked by the NEXT pass's own close-merged and
    ``sync_readiness``, reading the stamped queue (F-93's one
    definition, never the sweep's in-memory view). Bounded: the extra
    pass follows only a new stamp, and a stamp is terminal (never
    re-polled), so a gh reporting the same merged PR on every call
    costs exactly one extra pass. Every other stop keeps its meaning —
    a ``concurrency_wait`` still names its PRs and stops.
    """
    results: list[RunResult] = []
    parked: list[RunResult] = []
    stops = {"idle": "queue_empty", "quota_exhausted": "quota_exhausted",
             "peak_window": "peak_window",
             # F-26: the open-PR limit is taken; the ready task waits.
             "concurrency_wait": "concurrency_wait",
             # A broken orchestrator stops the loop: it must not drain the
             # attempt budget unattended (each error round spends a session).
             "error": "error"}
    while True:
        result = run_once(queue_path, profile_path, **kwargs)
        results.append(result)
        if result.outcome == "needs_human":
            parked.append(_with_park_label(queue_path, result))  # F-72
            continue
        if result.outcome in stops:
            # F-106: idle with new stamps is "go again", not empty — the
            # next pass picks up what the merge unblocked. Only idle:
            # every real stop (quota, window, concurrency, error) still
            # stops, whatever the sweep stamped.
            if result.outcome == "idle" and result.merges_stamped:
                continue
            return LoopResult(stops[result.outcome], results, parked=parked)
