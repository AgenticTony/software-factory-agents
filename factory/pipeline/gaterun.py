"""The gate run: one full L0 pass, the lint repair, the guarded strike, the arbiter's parks.

Moved out of :mod:`factory.orchestrator` by F-55 S2d-3, textually: :func:`_full_l0` and what
the built-in L0 layer calls around it — the F-86 lint-repair fit, commands and gate
(:class:`LintRepairFit`, :func:`_lint_repair_fit`, :func:`_lint_repair_commands`,
:func:`_gates_lint_repair`), the F-72 guarded strike (:func:`_guarded_strike_keys`,
:func:`_guarded_instruction`, :func:`_gates_l0_escalation`) — and the arbiter's two parks
(:func:`_arbiter_error_park`, :func:`_arbiter_contract_park`); with their constants. The
orchestrator keeps the layers and the phases that call them.

Handed in, never imported from the orchestrator (F-55 R2, R3): the run-outcome transitions
arrive as the required keyword-only ``transitions`` of the four functions that land a run,
the registry of built-in gate layers as ``builtin_runs`` of the three functions here that
read it. Nothing here names the orchestrator.
"""
from __future__ import annotations

import time
from typing import Callable, NamedTuple, Sequence, cast

from factory.config import in_peak_window
from factory.l0 import run_l0
from factory.pipeline.accounting import _session_turns, _turns_by_seat, attempt_record, is_quota
from factory.pipeline.gatesandbox import gate_settings, sandboxed_runner
from factory.pipeline.gitio import _commit_work
from factory.pipeline.prpublish import _PR_OUTPUT_TAIL
from factory.pipeline.report import _judged_tree, _numbered_findings, _store
from factory.pipeline.reviewrun import _log_vents
from factory.pipeline.reviewstops import RunTransitions
from factory.pipeline.runsupport import (
    REVIEW_WALL_RESERVE_MIN,
    _esc,
    _review_drops,
    _review_rerates,
)
from factory.pipeline.seatprompts import _lint_repair_prompt
from factory.runs import cleanup_run, create_run

# L0 escalation classes, most severe first (one escalation per attempt).
# credential_added leads: the model provider saw the token (rotate it), and
# a passing retry would push the branch whose local history still contains
# the credential commit — nothing is pushed at find time.
_L0_ESCALATION_ORDER = (
    "credential_added", "protected_path_touched", "sentinel_failed",
    "new_dependency", "risk_path_touched",
)


# F-86 AC-1: the mechanical-gate repair round's fixed parent-side turn
# cap — the named constant the WO demands (wo22 lost a 53-turn attempt
# to one unused import; the repair must stay a SHORT round, not a
# second implementation). Granted like every F-64 cap (never a number a
# session record funds), then shrunk to what the attempt's implementer
# budget still holds.
LINT_REPAIR_TURN_CAP = 20


# F-86: the smallest implementer-turn remainder that may fund a repair
# round — below it the repair is refused (the refusal names the cap),
# because a session that cannot take one turn cannot fix anything.
LINT_REPAIR_MIN_TURNS = 1


# F-72 AC-1: the guarded escalation classes that RETRY before they
# escalate — a fixable slip (one revert) becomes an L0 FAIL finding for
# the next round; only the SAME key in a second round escalates. The
# other L0 classes keep their immediate escalation (credential_added
# above all: a retry would push the credential's commit).
_GUARDED_RETRIES = frozenset({"protected_path_touched", "sentinel_failed"})


class LintRepairFit(NamedTuple):
    """F-86: one mechanical-gate repair round's budget fit — the turns
    and wall-clock minutes it may have, or the ``refusal`` naming which
    budget (or the peak window) denied it. Exactly one shape is
    meaningful, like :class:`RetryFit`."""

    turns: int
    wall: float
    refusal: str | None = None


def _lint_repair_fit(budget: dict, records: list, session_seconds: float, *,
                     now=None, peak_window=None) -> LintRepairFit:
    """F-86 AC-1: whether the attempt's own budgets can fund ONE repair
    round, and what it gets. The turns are the fixed parent cap
    (:data:`LINT_REPAIR_TURN_CAP`) shrunk to what ``budget.max_turns``
    still holds beyond the implementer turns already spent this attempt
    — the repair's turns COUNT toward the implementer's budget, so it
    can never spend turns the attempt does not have. The wall window is
    what remains beyond :data:`REVIEW_WALL_RESERVE_MIN`, recomputed at
    repair time from parent-measured time: the repair is an
    implementer-class session, and F-64's rule that review is never
    squeezed out holds for it too. A repair is a session start, so the
    peak window refuses one exactly as it refuses any other.

    Args:
        budget: The task's ``budget`` mapping.
        records: This attempt's session records so far (the implementer
            turn count is read from them, telemetry only).
        session_seconds: Parent-measured session time this attempt.
        now: Clock for the peak-window check (aware datetime).
        peak_window: The config's window (``None`` disables the check).

    Returns:
        The fit, or the refusal naming turns / wall clock / peak window.
    """
    spent = _turns_by_seat(records).get("implementer", 0)
    granted = min(LINT_REPAIR_TURN_CAP, budget["max_turns"] - spent)
    if granted < LINT_REPAIR_MIN_TURNS:
        return LintRepairFit(0, 0.0, (
            f"implementer turn budget: {granted} turn(s) remain of the "
            f"{LINT_REPAIR_TURN_CAP}-turn repair cap "
            f"({budget['max_turns']} granted, {spent} spent)"))
    window = budget["wall_clock_min"] - session_seconds / 60.0 \
        - REVIEW_WALL_RESERVE_MIN
    if window <= 0:
        return LintRepairFit(0, 0.0, (
            f"wall-clock budget: {window:.1f} min remain beyond the "
            f"{REVIEW_WALL_RESERVE_MIN:g}-min review reserve"))
    if now is not None and in_peak_window(now, peak_window):
        return LintRepairFit(0, 0.0, "peak window: no session starts inside it")
    return LintRepairFit(granted, window)


def _lint_repair_commands(profile: dict, l0) -> "list[str] | None":
    """F-86 AC-1: the mechanical gate commands whose failures make a
    repair round eligible — or ``None`` when this L0 failure is anything
    else.

    Eligible is: the verdict is FAIL, and EVERY failing finding is the
    ``lint`` or ``typecheck`` command's own result — a ``new_error``
    (its diagnostic ``file:line`` output) or a ``command_failed`` (no
    parsable location / a failure marker), either way prefixed with the
    command's name exactly as :func:`factory.l0.run_l0` writes it. The
    wo22 shape (an F401 unused import) is a ``new_error``; the brief's
    ``command_failed`` is the unparsable-output arm — both name their
    command, both are purely mechanical. Anything else — a test
    failure, a sentinel, a protected path, scope or dependency
    findings, a timeout — returns ``None`` and the round keeps today's
    failed-round path. Escalations are the caller's gate (a repair
    never runs beside one).

    Args:
        profile: The loaded ``project.yaml`` mapping.
        l0: The round's :class:`factory.l0.L0Report`.

    Returns:
        The failing mechanical command names in gate order, or ``None``.
    """
    commands = profile.get("commands") or {}
    mechanical = [name for name in ("lint", "typecheck") if commands.get(name)]
    if not mechanical or not l0.findings:
        return None
    triggered: list[str] = []
    for finding in l0.findings:
        if finding.id not in ("new_error", "command_failed"):
            return None
        owners = [
            name for name in mechanical
            if finding.text.startswith(f"{name}: ")
            or finding.text.startswith(f"{name} exited ")
        ]
        if not owners:
            return None
        triggered.extend(name for name in owners if name not in triggered)
    return triggered or None


def _guarded_strike_keys(l0) -> "list[tuple[str, str, str]]":
    """This round's guarded hits as ``(strike key, class, name)`` — the
    key is class + path for a protected touch, class + sentinel name for
    a failing sentinel (F-72 AC-1). Deduplicated, deterministic order.

    The strike key is computed from the PARENT's own L0 report — never a
    session field — so the implementer cannot name its way out of a
    strike. A path absent from this round's NET diff (the revert landed)
    contributes no key: the round's L0 no longer sees it.
    """
    seen: list[tuple[str, str, str]] = []
    for finding in l0.findings:
        if finding.id == "protected_path_touched" and finding.file:
            entry = (f"protected_path_touched:{finding.file}",
                     "protected_path_touched", finding.file)
            if entry not in seen:
                seen.append(entry)
    for result in l0.sentinel_results:
        if result.get("verdict") == "fail":
            name = str(result.get("name") or "?")
            entry = (f"sentinel_failed:{name}", "sentinel_failed", name)
            if entry not in seen:
                seen.append(entry)
    return seen


def _guarded_instruction(cls: str, name: str, l0) -> str:
    """The fix-round finding text for one guarded hit (F-72 AC-1): it
    names the path or the sentinel (with its output tail, through the
    existing caps) and the instruction — revert this; the contract may
    not change it."""
    if cls == "protected_path_touched":
        return (
            f"[L0 protected_path_touched] the protected path {name} was "
            "changed — revert this; this contract may not change it (a "
            "second round with the same path escalates to the owner, and "
            "the contract or the project rule is then the likely problem)"
        )
    tail = ""
    for result in l0.sentinel_results:
        if result.get("name") == name and result.get("verdict") == "fail":
            tail = str(result.get("detail") or "")[:_PR_OUTPUT_TAIL]
            break
    shown = f" Sentinel output tail: {tail}" if tail else ""
    return (
        f"[L0 sentinel_failed] the project sentinel {name} failed — revert "
        "the change that trips it; this contract may not break the "
        f"project's invariant.{shown} (a second round with the same "
        "sentinel escalates to the owner, and the contract or the project "
        "rule is then the likely problem)"
    )


def _full_l0(ctx, st, clean_, head: str):
    """One FULL L0 pass on the clean clone ``clean_`` (already
    checked out at ``head``): gate settings, the sandboxed
    runner, the whole gate (every command, the diff policy, the
    sentinels), the report, the trace rows and the F-65
    out-of-scope counting.

    F-86 runs it at most TWICE per round — once for the round,
    once more after a mechanical repair round commits — so the
    second pass is this same code, never a fork of it: whatever
    L0 judges (protected paths, scope, sentinels, dependencies,
    every command) judges the repair's diff exactly as the
    round's own.

    The CLONE is the caller's: it is created and bound to
    ``st.clean`` BEFORE this call, so the round's ``finally``
    always owns the CURRENT clone — a pass that dies never leaks
    one, and never leaves the cleanup reading a name that was
    never bound (review R1's GateError probe).
    """
    gate_settings(st.profile, clean_, ctx.factory_root)
    runner_ = sandboxed_runner(
        clean_.root, clean_.settings_path,
        srt_bin_path=ctx.srt_bin_path,
        on_escapee=st.trace.append, profile=st.profile)
    with st.trace.phase("L0"):
        l0_ = run_l0(st.profile, clean_.root, st.base_sha, head,
                     task=st.task, runner=runner_,
                     timeout_sec=ctx.gate_timeout_sec)
        st.reports["L0"] = l0_.to_dict()
        st.trace.gate_checks(st.reports["L0"])  # F-30 AC-3
        # F-126: what the observing rules would have refused, stamped
        # with THIS pass's head (a lint repair's second pass has its own).
        for record in l0_.would_refuse:
            st.observe(record, head)
        # F-65 AC-3: this round's out-of-scope paths, counted from
        # the parent's own findings.
        for finding in l0_.findings:
            if finding.id == "out_of_scope" \
                    and finding.file:
                st.scope_repeats[finding.file] = (
                    st.scope_repeats.get(finding.file, 0) + 1
                )
    return runner_, l0_


def _gates_lint_repair(ctx, st, *, transitions: RunTransitions):
    """F-86 AC-1: ONE repair round for a purely mechanical gate
    failure. Eligible only when L0 failed, nothing escalated, no
    repair has run this attempt, and EVERY failing finding is the
    lint or typecheck command's own output — a test failure, a
    sentinel, a protected path, a scope or dependency finding keeps
    today's failed-round path (and so does a repair that already
    happened: one per attempt). The repair is an implementer-seat
    session in THIS clone at the parent-granted cap, funded by the
    attempt's own budgets — turns count toward the implementer's,
    time toward the wall clock (the fit names the constant when it
    refuses)."""
    if not (st.l0.verdict == "fail" and not st.l0.escalations
            and st.round_lint_repair is None):
        return None
    repair_commands = _lint_repair_commands(st.profile, st.l0)
    fit = _lint_repair_fit(
        st.budget, st.records, st.session_seconds,
        now=ctx.now(), peak_window=ctx.config.peak_window)
    if repair_commands is not None and fit.refusal is not None:
        st.trace.append({
            "type": "lint_repair",
            "commands": repair_commands,
            "outcome": "skipped",
            "reason": fit.refusal,
        })
    elif repair_commands is not None:
        t0 = time.monotonic()
        try:
            with st.trace.phase("implementer") as repair_spend:
                repair = ctx.session_runner(
                    "implementer",
                    _lint_repair_prompt(
                        st.task, st.attempt_no,
                        repair_commands, st.l0,
                        st.egress_secrets),
                    st.work.root, st.profile,
                    factory_root=ctx.factory_root,
                    role="implementer",
                    config=ctx.config,
                    max_turns=fit.turns,
                    timeout_min=fit.wall,
                    protected=st.protected,
                    system_prompt=st.implementer_system,
                    srt_bin_path=ctx.srt_bin_path,
                    run_id=st.work.run_id,
                    task_id=st.task_id,
                    trace_sink=st.trace.append,  # F-30
                    toolkit=st.toolkit_implementer,
                    declared_dependencies=st.declared_deps,
                )
                repair_spend.add(repair)
        except Exception as exc:  # noqa: BLE001 — F-85's shape: the recovery never fails the round
            st.session_seconds += time.monotonic() - t0
            st.trace.append({
                "type": "lint_repair",
                "commands": repair_commands,
                "outcome": "error",
                "reason": (
                    f"{type(exc).__name__}: {exc}"
                )[:300] + (
                    "; the attempt fails on the "
                    "first L0"),
            })
            # nothing changed: the round falls
            # through to today's failed-round
            # path on the FIRST L0's findings.
        else:
            st.session_seconds += time.monotonic() - t0
            st.records.append(repair)
            _log_vents(st.log, repair, "implementer",
                       st.work.run_id, st.task_id,
                       st.egress_secrets)
            st.trace.session_end(repair, "implementer")
            if is_quota(repair):
                st.round_lint_repair = {
                    "commands": repair_commands,
                    "turns": _session_turns(repair),
                    "outcome": "aborted",
                }
                st.trace.append({
                    "type": "lint_repair",
                    "commands": repair_commands,
                    "turns": _session_turns(repair),
                    "status": repair.status,
                    "outcome": "quota",
                })
                return transitions.quota_exhausted(ctx, st, repair)
            # Commit whatever the repair left —
            # a session that hit its cap may
            # still have landed the fix — and
            # run the FULL gate again on the
            # new head (a no-op repair changes
            # nothing and saves the pass).
            repair_head, void = _commit_work(
                st.work, st.branch, st.base_sha,
                f"{st.task_id}: attempt {st.attempt_no} "
                "gate repair")
            if void is not None:
                st.extra_findings.append(
                    f"[gate repair] {void}")
            elif repair_head is not None \
                    and repair_head != st.head_sha:
                st.head_sha = cast(str, repair_head)
                # The superseded pass's clone is
                # dead the moment the second L0
                # runs on a fresh one — clean it
                # here, or it lingers until the
                # idle-run sweep reclaims it.
                cleanup_run(st.clean)
                st.clean = create_run(
                    st.project, st.work.root,
                    factory_root=ctx.factory_root,
                    ref=st.head_sha)
                st.runner, st.l0 = _full_l0(ctx, st, st.clean,
                                            st.head_sha)
            st.round_lint_repair = {
                "commands": repair_commands,
                "turns": _session_turns(repair),
                "outcome": ("pass"
                            if st.l0.verdict == "pass"
                            else "fail"),
            }
            st.trace.append({
                "type": "lint_repair",
                "commands": repair_commands,
                "turns": _session_turns(repair),
                "status": repair.status,
                "head": st.head_sha[:12],
                "outcome": st.round_lint_repair["outcome"],
            })
    return None


def _gates_l0_escalation(ctx, st, *,
                        transitions: RunTransitions,
                        builtin_runs: "Sequence[Callable]"):
    """F-72 AC-1: a GUARDED-only hit (protected path, failing
    sentinel) on its first strike for every key becomes an L0 FAIL
    finding for the next fix round — nothing is pushed, no PR is
    opened, the round counts like any L0 FAIL round. Any IMMEDIATE
    class beside it (a credential, a manifest, a risk flag) keeps
    today's at-once escalation — a retry under an immediate class
    would be a gate weakened. R1-F2: never convert when NO next
    round can run — the promised retry would never happen, the
    class would be masked behind attempts_exhausted, and the kept
    work would publish the refused content. The strike escalates
    as its own class."""
    l0 = st.l0
    immediate = [e for e in l0.escalations
                 if e not in _GUARDED_RETRIES]
    guarded_now = _guarded_strike_keys(l0)
    repeated: list[tuple[str, str, str]] = []
    if not immediate:
        for key, cls, name in guarded_now:
            st.guard_strikes[key] = (
                st.guard_strikes.get(key, 0) + 1)
            if st.guard_strikes[key] >= 2:
                repeated.append((key, cls, name))
    if (not immediate and not repeated and guarded_now
            and st.attempt_no < st.max_attempts):
        st.guard_retried = True
        for _key, cls, name in guarded_now:
            st.extra_findings.append(
                _guarded_instruction(cls, name, l0))
        # fall through: the L0 verdict is FAIL for
        # both classes, so the round takes the
        # normal failed-round path below.
        return None
    if repeated:
        st.guard_repeated = True
        escalation = next(
            e for e in _L0_ESCALATION_ORDER
            if e in {c for _, c, _ in repeated})
        note = (
            "the same guarded change in two "
            "rounds of this run ("
            + ", ".join(sorted(
                name for _, _, name in repeated))
            + ") — the contract or the project "
            "rule is the likely problem, not "
            "the implementation; L0 "
            "escalations: "
            + ", ".join(l0.escalations))
    else:
        escalation = next(
            e for e in _L0_ESCALATION_ORDER
            if e in l0.escalations)
        note = ("L0 escalations: "
                + ", ".join(l0.escalations))
    if l0.risk_flags_added:
        st.task["risk"] = sorted(
            set(st.task.get("risk") or [])
            | set(l0.risk_flags_added))
        st.task["gates"]["merge"] = "human"
    st.path = _store(st.reports_dir, st.work.run_id,
                     st.attempt_no, st.reports, would_refuse=st.would_refuse,
                     judged_tree=_judged_tree(
                         st.work.root, st.head_sha), builtin_runs=builtin_runs)
    if escalation in _GUARDED_RETRIES:
        # R2-F1 part 1: the guarded classes
        # keep no work on GitHub — the note
        # names the stored report the owner
        # judges from (reports stay on disk).
        note += f"; L0 report: {st.path}"
    url, escalation, note = transitions.keep_work(
        ctx, st, escalation, note)
    attempt = attempt_record(
        ctx, st, st.attempt_no, st.started, "escalated", st.records,
        st.path, builtin_runs=builtin_runs,
        escalation=escalation,
        note=note,
        sentinels=list(l0.sentinel_results),
        pr=url,
    )
    transitions.finish(ctx, st, attempt, "needs_human",
           _numbered_findings(
               st.reports,
               [f"[L0 escalation] {escalation}"], builtin_runs=builtin_runs,
               secrets=(*st.egress_secrets,)))
    return transitions.result(st, "needs_human", st.task_id,
                   escalation=escalation, pr=url,
                   reports=st.reports)


def _arbiter_error_park(ctx, st, arb_error: str, *,
                       transitions: RunTransitions,
                       builtin_runs: "Sequence[Callable]"):
    """The arbiter could not settle the non-convergence (it failed,
    its rulings did not parse, or a second stop followed a ruling):
    the review_not_converging park, with the rulings so far and the
    arbiter's error on the record."""
    rulings_note = ""
    if st.arbiter_rulings:
        rulings_note = " Rulings so far: " + "; ".join(
            f"{r['id']}->{r['ruling']} ({_esc(st, r['reason'])})"
            for r in st.arbiter_rulings)
    st.reports["L2"] = {**st.reports["L2"],
                        "arbiter_rulings": st.arbiter_rulings
                        or []}
    note = (f"review_not_converging and the arbiter "
            f"could not settle it — {arb_error}."
            f"{rulings_note}")
    st.path = _store(st.reports_dir, st.work.run_id, st.attempt_no,
                     st.reports, builtin_runs=builtin_runs, would_refuse=st.would_refuse,
                     judged_tree=_judged_tree(
                         st.work.root, st.head_sha))
    url, escalation, note = transitions.keep_work(
        ctx, st, "review_not_converging", note)
    attempt = attempt_record(
        ctx, st, st.attempt_no, st.started, "escalated",
        st.records, st.path, builtin_runs=builtin_runs,
        escalation=escalation, note=note,
        sentinels=list(st.l0.sentinel_results)
        if st.l0 is not None else None,
        review_drops=_review_drops(st.l2),
        review_rerates=_review_rerates(st.l2),
        final_review=st.final_field,
        pr=url,
    )
    transitions.finish(ctx, st, attempt, "needs_human",
           _numbered_findings(
               st.reports, [*st.extra_findings,
                            f"[L2 arbiter] {arb_error}"], builtin_runs=builtin_runs,
               secrets=(*st.egress_secrets,)),
           finding_keys=st.round_keys)
    return transitions.result(st, "needs_human", st.task_id,
                   escalation=escalation, pr=url,
                   reports=st.reports)


def _arbiter_contract_park(ctx, st,
                           contract_rulings: list, *,
                           transitions: RunTransitions,
                           builtin_runs: "Sequence[Callable]"):
    """The arbiter ruled the CONTRACT at fault: the same park, with
    the ruling reasons — the contract, not the code, needs the
    owner."""
    st.reports["L2"] = {**st.reports["L2"],
                        "arbiter_rulings": st.arbiter_rulings}
    reason = "; ".join(
        f"{r['id']} ({_esc(st, r['reason'])})"
        for r in contract_rulings)
    note = (f"the arbiter ruled the contract at fault: "
            f"{reason} — the contract, not the code, "
            "needs the owner")
    st.path = _store(st.reports_dir, st.work.run_id, st.attempt_no,
                     st.reports, builtin_runs=builtin_runs, would_refuse=st.would_refuse,
                     judged_tree=_judged_tree(
                         st.work.root, st.head_sha))
    url, escalation, note = transitions.keep_work(
        ctx, st, "review_not_converging", note)
    attempt = attempt_record(
        ctx, st, st.attempt_no, st.started, "escalated",
        st.records, st.path, builtin_runs=builtin_runs,
        escalation=escalation, note=note,
        sentinels=list(st.l0.sentinel_results)
        if st.l0 is not None else None,
        review_drops=_review_drops(st.l2),
        review_rerates=_review_rerates(st.l2),
        final_review=st.final_field,
        pr=url,
    )
    transitions.finish(ctx, st, attempt, "needs_human",
           _numbered_findings(
               st.reports, [*st.extra_findings,
                            f"[L2 arbiter] contract: "
                            f"{reason}"], builtin_runs=builtin_runs,
               secrets=(*st.egress_secrets,)),
           finding_keys=st.round_keys)
    return transitions.result(st, "needs_human", st.task_id,
                   escalation=escalation, pr=url,
                   reports=st.reports)
