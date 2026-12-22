"""The run's preparation and its round bookkeeping.

Moved out of :mod:`factory.orchestrator` by F-55 S2d-3, textually: the F-58 green-CI refusal
(:func:`_refuse_over_red_ci`), the run-scoped state the rounds share
(:func:`_prepare_run_state`), the F-23 no-progress stop (:func:`_round_stuck`) and the
round's reset (:func:`_round_reset`). The orchestrator keeps the phases that call them.

Handed in, never imported from the orchestrator (F-55 R3): the registry of built-in gate
layers arrives as the required keyword-only ``builtin_runs`` of :func:`_round_reset`, the
one function here that reads it. Nothing here names the orchestrator.
"""
from __future__ import annotations

from typing import Callable, Sequence

from factory.pipeline.gatelayers import gate_layer_names
from factory.pipeline.gitio import _ls_remote_heads
from factory.pipeline.runsupport import _ci_bad_names
from factory.runs import RunError


def _round_stuck(l0, l1, l2) -> bool:
    """Whether the no-progress stop applies to this round (F-23).

    It is not enough that ``l2.no_progress`` is set: the stop may only
    spend a round the deterministic gates passed. Today L2 runs solely
    after L0 and L1 pass, but that ordering is a property of the wiring,
    not of the data — a future advisory L1 or a reordered pipeline would
    otherwise escalate `review_not_converging` on a round whose L0/L1
    findings are fresh, actionable work.
    """
    return bool(
        l2 is not None
        and l2.no_progress
        and l0 is not None
        and l0.verdict == "pass"
        and l1 is not None
        and l1.verdict == "pass"
    )


def _refuse_over_red_ci(profile: dict, ci_state: Callable) -> None:
    """F-58 AC-5: refuse to start while the default branch's CI is red.

    For a repo that declares ``repo.branch_protection: unavailable``
    (checked by the caller — with real protection this never runs and
    the seam is never called), resolves the REMOTE default head — never
    the local checkout's HEAD, which can be arbitrarily stale — and
    asks about exactly that SHA:

    * failed → refuse, naming the SHA and every failing check;
    * unresolvable → refuse (fail closed, the F-45 rule: never guessed);
    * none → refuse as the owner's policy question (this repo runs CI on
      every PR; a SHA with no checks means the answer is missing, and
      "green" must not be silently assumed);
    * success or pending → proceed (a run merges nothing).

    Raises:
        RunError: per above — one named refusal before the queue is read.
    """
    repo = profile.get("repo") or {}
    branch = repo.get("default_branch", "main")
    heads = _ls_remote_heads(repo.get("remote", ""), (branch,))
    sha = heads.get(branch)
    if not sha:
        raise RunError(
            f"cannot resolve the remote default head of {branch!r} at "
            f"{repo.get('remote', '')!r}: the self-enforced green-CI check "
            "(repo.branch_protection: unavailable) refuses to judge an "
            "unknown base — check the remote and gh credentials, then retry"
        )
    state = ci_state(repo["remote"], sha)
    if state.state == "failed":
        raise RunError(
            f"default branch {branch}@{sha[:12]} has failing CI "
            f"({_ci_bad_names(state)}): with repo.branch_protection: "
            "unavailable the factory enforces green CI itself — fix or "
            "re-run the failing checks before `factory run` starts "
            "(nothing was picked or recorded)"
        )
    if state.state == "unresolvable":
        raise RunError(
            f"CI state for {branch}@{sha[:12]} is unresolvable "
            f"({state.detail[:200]}): never guessed (F-45) — fix gh and "
            "retry; the self-enforced green-CI check refuses to assume green"
        )
    if state.state == "none":
        raise RunError(
            f"no CI checks are reported for {branch}@{sha[:12]}: the "
            "self-enforced green-CI rule (repo.branch_protection: "
            "unavailable) has nothing to verify — if this repo truly runs "
            "no CI, that needs an explicit owner decision (a future "
            "repo.required_checks setting), not a silent pass. Refusing"
        )


def _prepare_run_state(ctx, st) -> None:
    """Seed the run-scoped state the rounds share: convergence
    (prior/raised/frontier), the F-41 final-review budget, the F-65
    scope and F-72 guard strike counters, the arbiter seat, the
    F-75 CI-fix state and the F-79/F-86 round locals — plus the
    F-76 pre-seed when a sweep-started fix round enters."""
    # F-23 review-convergence state, living across this run's rounds. The
    # prior finding keys seed from the task's progress log (an earlier run
    # or a rejected-PR fix round), so a finding raised there is carried
    # here; their raise shas are gone with the old clone, hence None.
    prior: dict[str, str | None] = {}
    for entry in st.log.entries():
        for key in entry.get("finding_keys") or []:
            prior.setdefault(key, None)
    st.prior = prior
    st.raised = []  # this run's findings, for the next round's prompt
    st.last_reviewed = None  # the head sha L2 last saw
    st.last_valid_l2 = None  # the last parseable verdict's report
    # F-96 round 4: every parent-ruled sibling ANY settled review of
    # this attempt kept (key -> stored finding dict), deduped by key —
    # the publish's follow-up carries them all, not only the last
    # round's (a sibling kept by round 2 and never re-raised must not
    # vanish with round 3's report).
    st.sibling_pool = {}
    st.prev_findings = None  # the failed round's fix list
    # F-41: the final full review's state. ``final_repeats_left`` bounds
    # how often a failed final review may send its findings to one more
    # implementer round and repeat (config, default 1); when it is spent
    # the task escalates ``review_not_converging`` — nothing publishes
    # with an unresolved blocking or major finding. ``final_pending``
    # marks the round that owes the repeat: its review IS the repeat,
    # over the full diff, not another delta pass.
    st.final_repeats_left = ctx.config.final_review_repeats
    st.final_pending = False
    # F-65 AC-3: out-of-scope paths this run's own L0 findings have
    # flagged, counted from the PARENT's findings — never a session
    # field. The same path twice means the implementer will not revert
    # it: escalate scope_change_needed instead of spending the budget
    # on a third round (before review_not_converging, which needs a
    # review verdict L0-blocked rounds never produce).
    st.scope_repeats = {}
    # F-72 AC-1: this run's guarded-strike counts (class+path / class+
    # sentinel -> rounds seen). A strike key's count is never RESET by a
    # round that misses it: a different path in round 2 is a NEW first
    # strike, not a reset of the original's count (A, B, A escalates on
    # the third round's second A — the alternation attack). Counts live
    # per run, exactly like scope_repeats.
    st.guard_strikes = {}
    st.guard_retried = False  # a guarded strike was converted: publish squashed
    # R1-F2: whether the run's CURRENT net diff still carries a guarded
    # hit (a converted strike that no later round reverted, or a fresh
    # one). While it does, _keep_work refuses to push under any MASKED
    # escalation class (attempts/budget exhaustion, review stops): the
    # push would publish exactly the content the guard refused, wearing
    # a class that does not name it. A REPEATED-strike guarded escalation
    # still keeps its work (the class names the content; the owner's
    # answer depends on seeing it).
    st.guard_pending = False
    st.guard_repeated = False  # this round's guarded escalation was a repeat
    # F-72 AC-2: one arbiter session per run — a second non-convergence
    # (after any ruling) escalates review_not_converging with the
    # rulings attached.
    st.arbiter_used = False
    st.arbiter_rulings = None
    st.round_no = 0
    # F-75: this run's published PR and its CI state, across rounds.
    # Once a validated publish has opened the PR, a red CI (after its
    # one flake re-run) turns the next round into a CI FIX ROUND on the
    # same branch and the same PR: the task hops in_review → in_progress
    # (the fix-round edge), every later publish UPDATES the branch
    # (fast-forward, leased) instead of opening a PR, and every later
    # escalation keeps THIS PR (drafted) instead of a second one.
    st.ci_pr_url = None
    st.ci_pushed_sha = None  # the sha the remote branch holds
    st.ci_rerun_heads = set()  # SHAs whose failed runs were re-run once
    st.ci_fix_findings = None  # rides the fix round's prompt
    # F-79 AC-1: kept fix-round work. ``kept`` is what THIS run was
    # seeded from (a sweep-started round whose task held a valid WIP);
    # it rides the first implementer prompt only. ``round_wip`` is the
    # commit THIS round kept (set when its change passed L0 and L1 on an
    # open PR), so the round's end can store its fix list beside it.
    st.kept = None
    st.round_wip = None
    # F-86 AC-3: this round's mechanical-gate repair, when one ran —
    # which commands triggered it, the turns it spent and whether the
    # second full L0 passed. Round-local like ``round_wip``: it rides
    # every attempt record the round writes (pass, fail or escalation
    # after a repair all describe the same repair).
    st.round_lint_repair = None
    if st.ci_fix is not None:
        # F-76 AC-3: a sweep-started fix round enters with F-75's state
        # pre-seeded — the PR is open, the proved head is the pushed
        # SHA, the persisted once-per-head set carries over, and the
        # first implementer round carries the CI findings. From here on
        # the round loop is F-75's own, unchanged.
        st.ci_pr_url = st.ci_fix.pr_url
        st.ci_pushed_sha = st.ci_fix.head_sha
        st.ci_rerun_heads = set(st.ci_fix.rerun_heads)
        st.ci_fix_findings = list(st.ci_fix.findings)
    # F-45 AC-4 (m-13): whether this round's finish() already recorded its
    # attempt. The error path below must never append a second attempt for
    # a round whose first one landed (one failure = exactly one attempt);
    # the flag resets with every round.
    st.round_attempt_landed = False
    # F-118: pre-round shapes for the writers that read them — the
    # entry refusals above (attempts already spent, no window) record
    # escalated attempts BEFORE any round ran, and attempt_record's
    # reason builder reads them.
    st.reports = {"L0": None, "L1": None, "L2": None}
    st.extra_findings = []


def _round_reset(st, *, builtin_runs: "Sequence[Callable]") -> None:
    """This round's state, initialised before anything can raise: the
    error path records its attempt from whatever exists."""
    st.round_no += 1
    st.round_attempt_landed = False
    st.guard_repeated = False  # R1-F2: per-round escalation state
    st.round_wip = None  # F-79: what this round kept, if anything
    st.round_lint_repair = None  # F-86: this round's repair, if any
    st.records = []
    # F-54: seeded from the registered sequence — same all-None shape
    # for the built-ins, and a registered layer's key starts the round
    # null exactly like L0's does.
    st.reports = {name: None for name in gate_layer_names(builtin_runs)}
    st.extra_findings = []
    st.l0 = st.l1 = st.l2 = None
    st.head_sha = None
    st.changed = []
    st.path = None
    st.pushed = False
    st.opened = False
    st.round_keys = []  # this round's L2 finding keys (F-23)
    st.reviewed = False  # did this round's review produce a verdict?
    st.delta = None  # this round's review delta (None = full diff)
    st.delta_files = None
    st.review_files = None  # F-124: set by the round's first review
    st.final_field = None  # the final review's attempt-record summary
    st.final_exhausted = False  # a failed final review, repeats spent
    st.would_refuse = []  # F-126: this round's observed refusals
    st.verify_evidence = None  # F-128: this round's verify evidence
