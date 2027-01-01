"""The L2 review and verifier execution: what a review does with its seats
once the prompts are built — the per-finding verifier fan-out, the votes
and their repair turns, the seat re-run, and the verdict settled against
what the seats could see.

Moved whole from ``factory/orchestrator.py`` (F-55, S2c), with one thing
changed: the clock. These functions read the run context's ``monotonic`` —
bound in the orchestrator as a lambda over its own ``time``, so a seam on
that binding drives every read at call time — and the fan-out, which takes
no context, takes the same clock as a required keyword. They import only
from the modules below, never from the orchestrator.

F-55 S2c-3 added the review's two entries (``review_round`` and
``review_final``) and what they call. The window stops they begin with,
and the run-outcome transitions object they are handed, live in
``factory.pipeline.reviewstops``, which imports nothing from here.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import (
    Path,
)
from typing import (
    Any,
    Callable,
    NamedTuple,
    Sequence,
    cast,
)

from factory.gates import (
    diff_name_status,
    git_rc,
)
from factory.l2 import (
    L2Finding,
    ReviewFiles,
    combine_finding_votes,
    extract_verdict_marks,
    extract_vote_marks,
    merge_reviews,
    parse_reviews_with_retry,
    parse_verdict,
    parse_verifier_vote,
    settle_review_verdict,
    stored_l2,
    unreadable_keep,
    verifier_sessions_for,
)
from factory.pipeline.accounting import (
    REVIEWER_TURN_CAP,
    _retry_budget,
    attempt_record,
    is_quota,
)
from factory.pipeline.diffwindow import (
    ReviewTooLarge,
    _missed_the_cut,
    outside_diff,
    review_diff,
    review_files,
)
from factory.pipeline.gatesandbox import (
    verifier_parallel,
)
from factory.pipeline.report import (
    _judged_tree,
    _store,
)
from factory.pipeline.reviewstops import (
    RunTransitions,
    _review_final_stops,
    _review_round_stops,
)
from factory.pipeline.seatprompts import (
    _repair_reviewer_prompt,
    _repair_verifier_prompt,
    _verifier_finding_prompts,
    review_prompt,
)
from factory.progress import (
    ProgressLog,
)
from factory.session import (
    SessionConfigError,
    SessionRecord,
    complete_records,
    fanout_seat_settings,
    run_sessions_parallel,
    run_settings_base,
    sweep_fanout_scratch,
)
from factory.vent import (
    flush_vents,
)

# F-38: the verifier seat's fixed parent-side turn cap (its history stands with the other caps,
# in factory/orchestrator.py).


VERIFIER_TURN_CAP = 20


# F-85 AC-1: the repair turn's fixed parent-side turn cap. A repair
# resumes the SAME session (the SDK's resume) with one instruction —
# re-emit the verdict/vote you just produced, correctly formatted. That
# is a single assistant turn; the cap leaves slack for a tool call the
# seat makes on the way, and a repair that needs MORE than this is not
# a formatting slip — today's full re-run decides it.
REPAIR_TURN_CAP = 4


class VerifierFanout(NamedTuple):
    """F-96: what one review's per-finding verifier fan-out produced.

    ``vote`` is the combined outcome (:func:`factory.l2.combine_finding_votes`)
    — ``None`` when the fan-out did not finish (starved or quota), in
    which case the caller escalates/aborts and never settles a verdict
    over unverified findings. ``records`` are the session records that
    ran. ``notes`` are owner-facing lines for the round's record (a
    session that ended without completing names its finding and why
    nothing dropped). ``quota`` is the first quota-classified record,
    the caller's to abort on (the accept path reads it as a failed
    session instead). ``starved`` is 0 when every session ran, else the
    1-based session that could not start — the wall backstop, which the
    caller escalates as ``budget_exhausted`` (never a publish over
    unverified findings)."""

    vote: "Any | None"
    records: list
    notes: list
    quota: "SessionRecord | None"
    starved: int


def run_verifier_fanout(
    task: dict,
    diff: str,
    findings: list,
    *,
    clock: "Callable[[], float]",
    delta: str | None = None, files: "ReviewFiles | None" = None,
    runner,
    run_dir,
    profile: dict,
    factory_root,
    config=None,
    protected,
    system_prompt,
    srt_bin_path,
    run_id,
    task_id,
    toolkit,
    parallel: int,
    remaining_min: "Callable[[], float]",
    max_turns: int = VERIFIER_TURN_CAP,
    timeout_cap_min: "float | None" = None,
    add_elapsed=None,
    on_record=None,
    collect_vote=None,
    trace_sink=None,
    declared_dependencies: bool = False,
) -> VerifierFanout:
    """F-96 AC-1–AC-4: run ONE verifier session per finding (a serious finding
    two), in ONE sliding pool capped at ``parallel`` concurrent sessions, and
    fold the votes. ``files`` (F-124) is the review's
    :class:`~factory.l2.ReviewFiles`: a prompt whose diff was cut before its
    finding's own file says so (:func:`_cut_note`); ``None`` keeps the prompt
    as it was.

    The ONE fan-out implementation every verifier site shares — the round
    review, the final review, the accept-path revalidation and the seeded
    eval (``run_l2_review``) — so the per-finding prompts, the wave backstop
    and the vote fold cannot drift between them (the F-48 parity rule, one
    layer down).

    The caller's ``remaining_min`` is the wall backstop, checked before each
    session STARTS (the admission gate of the sliding pool, round 4): a
    session that cannot start leaves its slot refused, the fan-out returns
    ``starved`` (the 1-based session that could not start) and the CALLER
    escalates; a run never skips verification to fit. Every session runs at
    the fixed parent-granted ``max_turns`` cap (F-64: never a remainder,
    never a record-funded number). ``add_elapsed`` books the pool's wall time
    on the caller's budget. ``timeout_cap_min`` (F-102) caps each session's
    own timeout while the WINDOW — ``remaining_min`` — stays the admission
    check: the eval passes its per-seat budget so one hung session can never
    run the whole multi-session window. ``None`` (every production caller)
    keeps the window as each session's timeout, unchanged. A quota record
    stops all NEW admissions and returns in ``quota`` — the caller aborts on
    it exactly like the single verifier's quota branch. Each session's own
    timeout is the window remaining at its OWN admission (round 5): a
    session admitted later in the pool gets what is left, never the whole
    window read at pool start.

    After the waves, each session's vote is parsed — through ``collect_vote``
    when the caller has F-85 repair turns (the round and final reviews), else
    a plain parse (the eval) — against THAT ONE finding: a vote naming any
    other id is invalid and keeps the finding. ``collect_vote(record,
    [finding], ordinal)`` receives the session's 1-based GLOBAL ordinal (wave
    offset included) so a repair turn can resume in exactly the ``-vN``
    settings whose scratch HOME holds that session's transcript — the same
    derivation :func:`factory.session._fanout_sandboxed` named the session
    by, one layer down (round-2 finding 1: resuming without the per-session
    settings lands in the BASE run settings' HOME, where the transcript does
    not exist, and every real verifier repair dies). The votes fold into one
    :class:`~factory.l2.VerifierOutcome`
    (:func:`factory.l2.combine_finding_votes`): a failed session keeps its
    finding, a serious finding drops only on two agreeing drops, the
    unanimous rule stays on top in apply_vote. The fan-out's kept scratch
    (repair resumes) is swept at the end, every exit path.
    """
    # Round 4 fix 6: ONE session plan — the prompts are built from the
    # same sessions list the ordinals and the vote collection walk.
    sessions = verifier_sessions_for(findings)
    prompts = _verifier_finding_prompts(task, diff, sessions, delta=delta, files=files)
    specs = [("verifier", prompt) for prompt in prompts]
    notes: list[str] = []
    quota_hit: list = []

    try:
        records = _run_verifier_pool(
            specs, run_dir, profile, clock=clock,
            runner=runner, factory_root=factory_root,
            config=config, max_turns=max_turns,
            protected=protected, system_prompt=system_prompt,
            srt_bin_path=srt_bin_path, run_id=run_id,
            task_id=task_id, trace_sink=trace_sink,
            toolkit=toolkit,
            declared_dependencies=declared_dependencies,
            parallel=parallel, remaining_min=remaining_min,
            timeout_cap_min=timeout_cap_min, quota_hit=quota_hit,
            add_elapsed=add_elapsed, on_record=on_record,
        )
        return _collect_fanout_votes(
            sessions, records, notes, quota_hit, findings,
            collect_vote=collect_vote)
    finally:
        # F-85: every vote parsed and every repair run that will — the
        # fan-out's scratch (each session's HOME) goes; cleanup_run
        # stays the crash backstop. Best-effort by the same rule: a
        # run_dir with no derivable settings base (the eval's fixture
        # repo, run without a factory root) kept no scratch to sweep.
        try:
            sweep_fanout_scratch(run_settings_base(Path(run_dir),
                                                   factory_root))
        except SessionConfigError:
            pass


def _run_verifier_pool(
    specs, run_dir, profile, *,
    clock: "Callable[[], float]",
    runner, factory_root, config=None, max_turns,
    protected, system_prompt, srt_bin_path, run_id, task_id,
    trace_sink, toolkit, declared_dependencies,
    parallel: int,
    remaining_min: "Callable[[], float]",
    timeout_cap_min: "float | None" = None,
    quota_hit: list,
    add_elapsed=None,
    on_record=None,
):
    """F-96: the fan-out's ONE sliding pool over its session specs — admission and
    the quota stop at each session's start, each session's window read at its own
    admission. Returns the pool's records, a refused slot ``None`` positionally;
    the pool's own wall is handed to ``add_elapsed``."""
    def admit(_index: int) -> bool:
        # The wall backstop before each submission (round 4 fix 3): a
        # session that cannot start refuses, and no new session starts
        # once one died on quota. The pool's own elapsed time counts
        # against the window — the caller's ledger lags until the pool
        # returns.
        return (not quota_hit
                and remaining_min() - _pool_elapsed_min() > 0)

    def stop_on(record) -> bool:
        if is_quota(record):
            quota_hit.append(record)
            return True
        return False
    t0 = clock()

    def _pool_elapsed_min() -> float:
        """The pool's own consumption, measured here: the caller's
        ``remaining_min`` reads bookkeeping that only updates AFTER
        the pool (``add_elapsed``), so without this the admission
        gate would let a long pool spend wall the caller has not
        seen yet (round 4: the mid-pool starvation the barrier
        design caught between waves must not slip)."""
        return (clock() - t0) / 60.0

    def _session_window_min() -> float:
        """The window one NEW session gets (round 5: read at ITS
        admission): what is left of the caller's wall — capped at
        ``timeout_cap_min`` when the caller set one (F-102: the
        eval caps every session at its own per-seat budget while
        the uncapped window stays the admission check, so a hung
        session cannot run the whole multi-session window and a
        starved pool still refuses)."""
        window = remaining_min() - _pool_elapsed_min()
        if timeout_cap_min is not None:
            return min(window, timeout_cap_min)
        return window

    # Round 4 fix 3: ONE sliding pool over every spec, capped at
    # `parallel` — a freed worker takes the next session at once
    # (barrier waves idled up to parallel-1 slots on the run's wall
    # budget waiting for each wave's slowest session). Admission
    # and the quota stop run at each session's start; refused slots
    # come back None positionally. Settings/scratch are derived
    # v1..vN for the whole call — globally unique by construction.
    records = run_sessions_parallel(
        specs, run_dir, profile,
        runner=runner, factory_root=factory_root,
        config=config,
        max_turns=max_turns,
        protected=protected, system_prompt=system_prompt,
        srt_bin_path=srt_bin_path, run_id=run_id,
        task_id=task_id, trace_sink=trace_sink,
        toolkit=toolkit,
        declared_dependencies=declared_dependencies,
        # F-85: the votes parse after the pool — a repair turn
        # resumes a session in its own scratch HOME.
        keep_scratch=True,
        max_workers=max(1, parallel), admit=admit, stop_on=stop_on,
        # Round 5: each session's timeout is the window at ITS
        # admission (a late session gets what is left, never the
        # whole window read at pool start), and on_record fires in
        # the worker as each record arrives — trace and spend stay
        # live through a long pool instead of flushing at the end.
        timeout_for=lambda _i: _session_window_min(),
        on_record=on_record,
    )
    if add_elapsed is not None:
        add_elapsed(clock() - t0)
    return records


def _collect_fanout_votes(
    sessions, records, notes, quota_hit, findings, *, collect_vote=None,
) -> VerifierFanout:
    """F-96: what the pool produced, as one record — the quota stop, the session
    that could not start, a repair turn the caller must run, or every finding's
    vote combined."""
    if quota_hit:
        return VerifierFanout(
            vote=None, records=[r for r in records if r],
            notes=notes, quota=quota_hit[0], starved=0)
    refused = [i for i, r in enumerate(records) if r is None]
    if refused:
        # The wall backstop fired at a session's start: the 1-based
        # session that could not start (the starved wave of the
        # barrier era, same escalation at the caller).
        return VerifierFanout(
            vote=None, records=[r for r in records if r],
            notes=notes, quota=None, starved=refused[0] + 1)
    session_votes: list = []
    for ordinal, (finding, record) in enumerate(zip(sessions, records),
                                                start=1):
        if collect_vote is not None:
            vote, repair = collect_vote(record, [finding], ordinal)
        else:
            vote = parse_verifier_vote(
                record.result if record is not None
                and record.status == "completed" else None, [finding])
            repair = None
        if repair is not None:
            return VerifierFanout(
                vote=None, records=[r for r in records if r],
                notes=notes, quota=repair, starved=0)
        if (record is not None and record.status != "completed"
                and record.seat == "verifier"):
            notes.append(
                f"[session {record.status}] the verifier session for "
                f"{finding.id} ended: {record.reason} — nothing "
                f"dropped for it; the finding stands"
            )
        session_votes.append((finding, vote))
    return VerifierFanout(
        vote=combine_finding_votes(findings, session_votes),
        records=[r for r in records if r], notes=notes,
        quota=None, starved=0)


def _repair_verdict_usable(
    original_text: str, report: "Any",
) -> "tuple[bool, bool]":
    """F-85 AC-2: whether a PARSED repaired verdict may replace the seat's
    malformed one — ``(usable, shrunk)``.

    The repair was told "re-emit the verdict only; do not change any
    finding", so the parent compares what the malformed text best-effort
    carried (:func:`factory.l2.extract_verdict_marks` — the parser itself
    is untouched) with what the repair now says: every ``(id, severity)``
    mark must survive (a dropped or re-rated finding — a blocking finding
    softened, a blocker gone — is a SHRINK), and a declared verdict the
    text extractably stated must not have flipped (fail -> pass is the
    hostile direction; pass -> fail disobeyed the same instruction). A
    text that carried nothing comparable (prose, or a verdict object too
    broken to mine) imposes no constraint: the repair's verdict is the
    seat's first parseable one, judged by the strict parser alone."""
    marks, declared = extract_verdict_marks(original_text)
    repaired = {
        (finding.id, finding.severity)
        for finding in report.findings
        if isinstance(finding, L2Finding)
    }
    shrunk = bool(marks - repaired) or (
        declared is not None and report.declared is not None
        and declared != report.declared
    )
    return (not shrunk, shrunk)


def _repair_vote_usable(original_text: str, outcome: "Any") -> bool:
    """F-85 AC-2 over the verifier's vote: every ``(id, keep)`` mark the
    malformed vote best-effort carried must be unchanged in the repaired
    outcome (:func:`factory.l2.extract_vote_marks`; the vote parser is
    untouched). A flip either way disobeyed "do not change any vote": a
    keep that became a drop silences a finding, a drop that became a
    keep un-drops one the verifier had evidence against. A vote that
    carried nothing comparable constrains nothing."""
    marks = extract_vote_marks(original_text)
    kept = {
        finding.id
        for finding in outcome.kept
        if isinstance(finding, L2Finding)
    }
    dropped = {
        entry.get("finding", {}).get("id")
        for entry in outcome.dropped
        if isinstance(entry, dict)
    }
    for finding_id, keep in marks.items():
        if keep and finding_id not in kept:
            return False
        if not keep and finding_id not in dropped:
            return False
    return True


def _final_review_field(l2, repeat: bool) -> dict:
    """The attempt record's ``final_review`` summary (F-41 AC-5): the
    final full review's verdict, its findings, and whether it was a
    repeat after a failed one — the attempt record's own proof the final
    review ran, alongside the trace's ``L2-final`` phase. Absent fields
    are omitted (the schema has no nullable keys); a parse-error round
    carries its verdict with no findings, the parse_error naming why."""
    findings = []
    for finding in l2.findings:
        if not isinstance(finding, L2Finding):
            continue
        entry = {"text": finding.text}
        for key in ("id", "axis", "severity", "file", "line", "reported_by"):
            if getattr(finding, key, None) is not None:
                entry[key] = getattr(finding, key)
        findings.append(entry)
    return {"verdict": l2.verdict, "repeat": repeat, "findings": findings}


def _run_stored_reports(reports_dir: Path,
                        run_id: str) -> "list[tuple[int, Path, dict]]":
    """This run's stored gate reports, newest attempt first (F-117 AC-3):
    ``(attempt_no, path, data)`` for every file named
    ``<run_id>-aN.json``. Another run's reports never match the name;
    neither does the CI log store (``-aN-ci.json``). A file that fails
    to parse is skipped — the body must not crash on a torn write; the
    gap shows as a missing attempt number.
    """
    found: "list[tuple[int, Path, dict]]" = []
    if reports_dir.is_dir():
        pattern = re.compile(rf"^{re.escape(run_id)}-a(\d+)\.json$")
        for entry in sorted(reports_dir.iterdir()):
            m = pattern.match(entry.name)
            if not m:
                continue
            try:
                data = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            found.append((int(m.group(1)), entry, data))
    return sorted(found, key=lambda item: item[0], reverse=True)


def _tree_label(data: dict, pushed_tree: "str | None") -> str:
    """Whether a stored report judged the tree being pushed (F-117
    AC-3). Trees, not commits: the push squashes, so the commit a
    report saw always differs — the tree is the comparison. A report
    with no recorded tree (an older writer) says so honestly."""
    judged = data.get("judged_tree")
    if not judged or not pushed_tree:
        return "cannot be known whether it judged the tree being pushed"
    if judged == pushed_tree:
        return "judged the tree being pushed"
    return "did not judge the tree being pushed"


def _attach_checklist_records(union, matched: Sequence[dict]):
    if matched:
        from factory.checklist import build_checklist_records

        union.checklist_records = build_checklist_records(matched, union.checklist)
    return union


def _log_vents(log: ProgressLog, record: SessionRecord, seat: str,
               run_id: str, task_id: str, secrets: Sequence[str] = ()) -> None:
    """Flush a session's vents into the task's progress log (F-27).

    Telemetry, never control flow (AC-3, review finding 5): a flush that
    fails — a broken log chain, a full disk — costs the vents, reported on
    stderr, never the attempt record or the run. The orchestrator stamps
    the run, task and seat it actually ran; the record's own claims about
    them are untrusted (they crossed the sandbox boundary). F-43: the
    flush hands over the run's ``secrets`` (the seat token), so the vent
    text passes the egress seam again outside the sandbox — the in-sandbox
    collector already scrubbed with the same token.
    """
    try:
        flush_vents(log, record.vents, run_id=run_id, task_id=task_id,
                    seat=seat, secrets=secrets)
    except Exception as exc:  # noqa: BLE001 — telemetry must not crash a run
        print(
            f"factory: {task_id} {seat} vents not logged "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )


def _settle_round_l2(ctx, st, union, vote,
                     reviews, keep=None) -> None:
    """The round review's verdict: settled through the ONE shared
    chain (factory.l2.settle_review_verdict), stored, the kept
    siblings pooled, and the convergence frontier moved only by a
    review where every seat completed and the verdict parsed.

    ``keep`` (F-138): what the review kept of a seat whose reply stayed
    unreadable; it rides beside the stored report, never into the union."""
    # F-48 (M-3): the post-review chain — union,
    # vote, convergence — is ONE shared function
    # (factory.l2.settle_review_verdict), so the
    # eval measures the verdict this queue
    # actually renders, not a drifting copy.
    _attach_checklist_records(union, st.review_checklist)
    st.l2 = settle_review_verdict(
        union, st.prior, st.delta_files,
        delta_mode=st.delta is not None,
        vote=vote, reviewers=ctx.config.reviewers,
        # F-94 AC-3: the parent's half of the
        # sibling rule for base...head (the
        # reviewer's flag is the other half).
        outside_diff=outside_diff(
            st.clean.root, st.base_sha,
            cast(str, st.head_sha)),
    )
    st.reports["L2"] = stored_l2(st.l2, keep)  # F-138
    # F-96 round 4: harvest the kept siblings
    # into the attempt-wide pool.
    for _f in st.l2.findings:
        if (isinstance(_f, L2Finding)
                and _f.sibling and _f.key):
            st.sibling_pool[_f.key] = _f.__dict__
    st.trace.gate_checks(st.reports["L2"])  # F-30 AC-3
    # Only a review where every reviewer session
    # completed and the merged verdict parsed moves
    # the frontier. A crashed, timed-out or invalid
    # review reviewed nothing: the next round's
    # delta must still cover this head, or code no
    # reviewer ever saw would become "outside the
    # delta" and its findings dropped. (A failed
    # verifier session keeps ITS finding — the
    # other findings' votes stand; it un-reviews
    # nothing.)
    st.reviewed = (
        all(r.status == "completed" for r in reviews)
        and st.l2.parse_error is None
    )
    if st.reviewed:
        st.last_valid_l2 = st.l2.to_dict()
        st.round_keys = [
            f.key for f in st.l2.findings
            if isinstance(f, L2Finding) and f.key
        ]
        st.raised = [
            {"key": f.key, "file": f.file,
             "severity": f.severity, "text": f.text}
            for f in st.l2.findings if isinstance(f, L2Finding)
        ]
        for key in st.round_keys:
            st.prior[key] = st.head_sha
        st.last_reviewed = st.head_sha


def _settle_final_l2(ctx, st, union, vote,
                     final_reviews, keep=None) -> None:
    """The final review's verdict: full-diff mode, final=True (only a
    surviving blocking or major finding fails it), the delta report
    kept beside the authoritative one, and the bounded repeat spent
    or exhausted.

    ``keep`` (F-138): as in :func:`_settle_round_l2`."""
    # AC-2: the F-23 delta rules do not apply —
    # the full diff is the scope, nothing is out
    # of it and no missed_earlier is owed — so
    # convergence runs in full-diff mode; only a
    # surviving blocking or major finding fails
    # the final review (a declared fail alone
    # does not: minors reach the PR body within
    # the nit budget). F-48 (M-3): the chain is
    # the ONE shared function, final=True for
    # F-41's failure rule.
    _attach_checklist_records(union, st.review_checklist)
    st.l2 = settle_review_verdict(
        union, st.prior, frozenset(),
        delta_mode=False, vote=vote,
        reviewers=ctx.config.reviewers, final=True,
        outside_diff=outside_diff(
            st.clean.root, st.base_sha,
            cast(str, st.head_sha)),
    )
    if st.reports.get("L2") is not None:
        # The round's delta review stays on the
        # record; the final review is the
        # authoritative L2 from here (AC-5).
        st.reports["L2-delta"] = st.reports["L2"]
    st.reports["L2"] = stored_l2(st.l2, keep)  # F-138
    # F-96 round 4: the final review's kept
    # siblings join the pool too.
    for _f in st.l2.findings:
        if (isinstance(_f, L2Finding)
                and _f.sibling and _f.key):
            st.sibling_pool[_f.key] = _f.__dict__
    st.trace.gate_checks(st.reports["L2"])  # F-30 AC-3
    st.reviewed = (
        all(r.status == "completed"
            for r in final_reviews)
        and st.l2.parse_error is None
    )
    st.final_field = _final_review_field(
        st.l2, repeat=st.final_pending)
    if st.reviewed:
        st.last_valid_l2 = st.l2.to_dict()
    if st.l2.verdict == "pass":
        st.final_pending = False
    else:
        # The findings are the next round's work
        # (AC-3): seed the convergence state
        # exactly as a failed review round does,
        # and either spend one of the bounded
        # repeats or end the task — a loop of
        # failed final reviews is the F-23
        # bounce, one layer up.
        if st.reviewed:
            st.round_keys = [
                f.key for f in st.l2.findings
                if isinstance(f, L2Finding) and f.key
            ]
            st.raised = [
                {"key": f.key, "file": f.file,
                 "severity": f.severity, "text": f.text}
                for f in st.l2.findings
                if isinstance(f, L2Finding)
            ]
            for key in st.round_keys:
                st.prior[key] = st.head_sha
            st.last_reviewed = st.head_sha
        if st.final_repeats_left > 0:
            st.final_repeats_left -= 1
            st.final_pending = True
        else:
            st.final_exhausted = True


def _repair_review_seat(ctx, st, seat_no, session,
                        parse_error, spend, files: "ReviewFiles | None" = None):
    """F-85 AC-1: ONE follow-up turn on the SAME session that
    produced an unparseable verdict — the SDK's resume (same
    session id, same transcript: the seat keeps its context and
    re-emits, it does not re-read the diff), carrying the parse
    error, the verdict schema and "re-emit the verdict only; do
    not change any finding".

    Only a COMPLETED session with a resumable id qualifies — a
    dead session has nothing to repair, and the full re-run is
    the only recovery. The turn runs at the fixed
    :data:`REPAIR_TURN_CAP` inside the same wall-clock fit a
    re-run would get (recomputed; a window that cannot fit a
    repair cannot fit the re-run either, and the re-run names
    the refusal).

    Returns the repair's record when it is the seat's verdict
    (parsed and, per AC-2, not a shrink of what the malformed
    text carried — :func:`_repair_verdict_usable`), OR when it
    died on quota (the caller aborts on it like any recovery
    record); ``None`` when no repair ran or it fell back — then
    today's full re-run decides. A repair turn can never fail
    the round by itself: a raising runner is traced and treated
    as a fallback. F-124: a seat that has not read the files its prompt
    did not show in full gets no repair either (:func:`_no_repair`)."""
    if session.status != "completed" or not session.session_id:
        return None
    if _missed_the_cut(session, files):
        # The re-run that follows is by design, not a repair that
        # failed: said once, in the trace.
        st.trace.append({
            "type": "reviewer_repair", "seat": "reviewer",
            "seat_no": seat_no, "status": session.status,
            "reason": "the verdict does not account for the files the "
                      "prompt did not show in full",
            "original_reason": parse_error, "outcome": "skipped",
        })
        return None
    fit = _retry_budget(st.budget, st.session_seconds)
    if fit.refusal is not None:
        return None  # no window for any recovery; the re-run names it
    # The seat's OWN settings: the repair must resume in the HOME
    # that holds the session's transcript — the fan-out seat's
    # scratch the orchestrator asked it to keep.
    seat_settings = fanout_seat_settings(
        run_settings_base(st.clean.root, ctx.factory_root),
        "reviewer", seat_no)
    t0 = ctx.monotonic()
    try:
        record = ctx.session_runner(
            "reviewer", _repair_reviewer_prompt(parse_error),
            st.clean.root, st.profile,
            factory_root=ctx.factory_root,
            settings_path=seat_settings,
            resume=session.session_id,
            max_turns=REPAIR_TURN_CAP, timeout_min=fit.wall,
            protected=st.protected,
            # F-94: the seat's own lens; F-100: its own role.
            system_prompt=st.reviewer_systems[seat_no - 1],
            role=st.reviewer_roles[seat_no - 1], config=ctx.config,
            srt_bin_path=ctx.srt_bin_path,
            run_id=st.work.run_id, task_id=st.task_id,
            trace_sink=st.trace.append, toolkit=st.toolkit_reviewer,
            declared_dependencies=st.declared_deps,
        )
    except Exception as exc:  # noqa: BLE001 — never fails the round
        st.trace.append({
            "type": "reviewer_repair", "seat": "reviewer",
            "seat_no": seat_no, "status": "error",
            "reason": f"{type(exc).__name__}: {exc}"[:300],
            "original_status": session.status,
            "original_reason": parse_error,
            "outcome": "fell_back",
        })
        return None
    st.session_seconds += ctx.monotonic() - t0
    st.records.append(record)
    spend.add(record)
    _log_vents(st.log, record, "reviewer", st.work.run_id, st.task_id,
               st.egress_secrets)
    st.trace.session_end(record, "reviewer")
    if is_quota(record):
        st.trace.append({
            "type": "reviewer_repair", "seat": "reviewer",
            "seat_no": seat_no, "status": record.status,
            "reason": record.reason,
            "api_status": getattr(record, "api_status", None),
            "original_status": session.status,
            "original_reason": parse_error, "outcome": "quota",
        })
        return record
    usable, shrunk = False, False
    if record.status == "completed":
        report = parse_verdict(record.result, files=files,
                               checklist=st.review_checklist)
        if report.parse_error is None:
            usable, shrunk = _repair_verdict_usable(
                session.result or "", report)
    st.trace.append({
        "type": "reviewer_repair", "seat": "reviewer",
        "seat_no": seat_no, "status": record.status,
        "reason": record.reason,
        "api_status": getattr(record, "api_status", None),
        "original_status": session.status,
        "original_reason": parse_error,
        "outcome": "used" if usable else "fell_back",
        "shrunk": shrunk,
    })
    return record if usable else None


def _rerun_review_seat(ctx, st, prompt, spend,
                       retry_records, outcomes, seat_no, session,
                       parse_error, files: "ReviewFiles | None" = None):
    """ONE retry of one reviewer seat whose verdict failed to
    parse (PR #90 round 2): the same prompt through the same
    fan-out machinery. :func:`factory.l2.parse_reviews_with_retry`
    drives it and decides whether the retry's verdict is used; a
    still-invalid retry keeps the fail-closed union FAIL.

    F-85 (2026-11-15, runs 140cfb/f49bb7): a COMPLETED seat gets
    ONE repair turn on its own session first
    (:func:`_repair_review_seat`) — a formatting slip costs one
    turn, not a 13-turn re-run. The repair IS the returned
    record when usable (or quota-dead: the caller aborts); a
    repair that falls back changes nothing here — the full
    re-run below runs exactly as before, counted against the
    same one-retry-per-seat budget.

    Budget-fitted (round 3; F-64 fixed-cap): the re-run runs at
    the parent-granted :data:`REVIEWER_TURN_CAP` and is REFUSED
    — ``None``, counted as no retry — only when the wall clock
    (:func:`_retry_budget`, recomputed from parent-measured
    time, and shrunk by any repair that ran) cannot fit one; the
    refusal's budget is named in ``outcomes`` for the seat's
    note. A re-run that dies on quota is not a refusal: its
    record lands in ``retry_records`` (and the caller aborts the
    attempt exactly like the fan-out's own quota branch — one
    shared path, :func:`_quota_exhausted` below). The re-run's
    fan-out runs under its OWN settings base (``-retry<n>``):
    the seats' originals are kept alive for repairs, and a
    re-run must never run inside the HOME of the session whose
    verdict it is re-producing.

    The retry's session is recorded like any reviewer seat —
    records, spend, vents, trace — plus its own
    ``reviewer_retry`` trace event naming the role, the 1-based
    seat number and the original failure (the attempt record is
    schema-locked, so the trace is the retry's ledger)."""
    repair = _repair_review_seat(ctx, st, seat_no, session, parse_error,
                                 spend, files=files)
    if repair is not None:
        # The repair's verdict is the seat's — or it died on
        # quota and the caller aborts on this record. Its usage
        # already rode records/spend (AC-3).
        retry_records.append(repair)
        outcomes[seat_no] = {"repair": repair}
        return repair
    fit = _retry_budget(st.budget, st.session_seconds)
    if fit.refusal is not None:
        outcomes[seat_no] = {"refused": fit.refusal}
        return None
    retry_turns, retry_wall = fit.turns, fit.wall
    base = run_settings_base(st.clean.root, ctx.factory_root)
    t0 = ctx.monotonic()
    record = complete_records(run_sessions_parallel(
        [("reviewer", prompt)], st.clean.root, st.profile,
        runner=ctx.session_runner, factory_root=ctx.factory_root,
        config=ctx.config,
        settings_path=base.with_name(
            base.name + f"-retry{seat_no}"),
        max_turns=retry_turns, timeout_min=retry_wall,
        protected=st.protected,
        # F-94: a fresh retry of seat N keeps seat N's lens.
        system_prompt=st.reviewer_systems[seat_no - 1],
        # F-100: …and seat N's registry role.
        seat_roles=[st.reviewer_roles[seat_no - 1]],
        srt_bin_path=ctx.srt_bin_path,
        run_id=st.work.run_id, task_id=st.task_id,
        trace_sink=st.trace.append, toolkit=st.toolkit_reviewer,
        declared_dependencies=st.declared_deps,
    ))[0]
    st.session_seconds += ctx.monotonic() - t0
    retry_records.append(record)
    outcomes[seat_no] = {"retry": record}
    st.records.append(record)
    spend.add(record)
    _log_vents(st.log, record, "reviewer", st.work.run_id, st.task_id,
               st.egress_secrets)
    st.trace.session_end(record, "reviewer")
    st.trace.append({
        "type": "reviewer_retry",
        "seat": "reviewer",
        "seat_no": seat_no,
        "status": record.status,
        "reason": record.reason,
        "api_status": getattr(record, "api_status", None),
        "original_status": session.status,
        "original_reason": session.reason or parse_error,
    })
    return record


def _collect_vote(ctx, st, session, findings, spend,
                  ordinal=1):
    """F-85 AC-1 for the verifier seat: parse the vote, and when
    the session COMPLETED but the vote failed to parse, ONE
    follow-up turn on the SAME session (the SDK's resume — the
    verifier keeps the diff it already read) carrying the parse
    error, the vote schema and "re-emit the vote only; do not
    change any vote".

    ``ordinal`` is the session's 1-based global fan-out ordinal
    (F-96 round-2 finding 1): the repair resumes in exactly the
    ``-vN`` settings whose ``-vN-scratch`` HOME holds this
    session's transcript — resuming in the base run settings
    would land in a HOME the session never wrote, and the
    repair would die under the real runner.

    A repaired vote that parses and changes no ``(id, keep)``
    mark the malformed text carried (:func:`_repair_vote_usable`)
    IS the vote; anything else — prose, a dead repair session, a
    changed vote, no wall clock left, no resumable id — is
    today's outcome exactly: an invalid vote keeps THIS
    finding (the other findings' votes stand), and
    :attr:`L2Report.verifier_error` names the failed sessions.
    There is no verifier re-run to fall back to (there never
    was one).

    Returns ``(vote, repair_record)`` — the repair's record only
    when it died on quota, so the caller aborts the attempt on
    it exactly like the verifier's own quota branch."""
    vote = parse_verifier_vote(
        session.result if session.status == "completed"
        else None, findings)
    error = vote.error
    if (error is None or session.status != "completed"
            or not session.session_id):
        return vote, None
    remaining = st.budget["wall_clock_min"] - st.session_seconds / 60.0
    if remaining <= 0:
        return vote, None
    t0 = ctx.monotonic()
    try:
        record = ctx.session_runner(
            "verifier", _repair_verifier_prompt(error),
            st.clean.root, st.profile,
            factory_root=ctx.factory_root,
            settings_path=fanout_seat_settings(
                run_settings_base(st.clean.root, ctx.factory_root),
                "verifier", ordinal),
            resume=session.session_id,
            max_turns=REPAIR_TURN_CAP, timeout_min=remaining,
            protected=st.protected, system_prompt=st.verifier_system,
            role="verifier", config=ctx.config,
            srt_bin_path=ctx.srt_bin_path,
            run_id=st.work.run_id, task_id=st.task_id,
            trace_sink=st.trace.append, toolkit=st.toolkit_reviewer,
            declared_dependencies=st.declared_deps,
        )
    except Exception as exc:  # noqa: BLE001 — never fails the round
        st.trace.append({
            "type": "reviewer_repair", "seat": "verifier",
            "seat_no": ordinal, "status": "error",
            "reason": f"{type(exc).__name__}: {exc}"[:300],
            "original_status": session.status,
            "original_reason": error, "outcome": "fell_back",
        })
        return vote, None
    st.session_seconds += ctx.monotonic() - t0
    st.records.append(record)
    spend.add(record)
    _log_vents(st.log, record, "verifier", st.work.run_id, st.task_id,
               st.egress_secrets)
    st.trace.session_end(record, "verifier")
    if is_quota(record):
        st.trace.append({
            "type": "reviewer_repair", "seat": "verifier",
            "seat_no": ordinal, "status": record.status,
            "reason": record.reason,
            "api_status": getattr(record, "api_status", None),
            "original_status": session.status,
            "original_reason": error, "outcome": "quota",
        })
        return vote, record
    usable = False
    if record.status == "completed":
        repaired = parse_verifier_vote(record.result, findings)
        if repaired.error is None:
            usable = _repair_vote_usable(session.result or "",
                                         repaired)
            if usable:
                vote = repaired
    st.trace.append({
        "type": "reviewer_repair", "seat": "verifier",
        "seat_no": ordinal, "status": record.status,
        "reason": record.reason,
        "api_status": getattr(record, "api_status", None),
        "original_status": session.status,
        "original_reason": error,
        "outcome": "used" if usable else "fell_back",
    })
    return vote, None


# ---- F-55 S2c-3: the review's two entries and what they call. Moved whole from
# factory/orchestrator.py, with three things changed: the run-outcome transitions
# come in as ``RunTransitions``; the built-in layers' callables come in as the
# required keyword-only ``builtin_runs``; and the round's and the final review's
# own four clock reads are the run context's ``monotonic``, as the rest of this
# module reads it. The orchestrator keeps an entry shim under each entry's old
# name, so a seam put there still wraps the review. The window stops both
# reviews begin with live in factory/pipeline/reviewstops.py.


# The park's class: the existing escalation whose meaning fits — the
# contract, as one task, is what cannot be reviewed — and the words the
# owner reads first. A class of its own needs a schema change.
REVIEW_TOO_LARGE_ESCALATION = "contract_ambiguous"


def _match_checklist(profile: dict, diff: str, files: "ReviewFiles") -> list[dict]:
    from factory.checklist import changes_from_diff, matched_items

    return matched_items(profile, changes_from_diff(diff, files.changed))


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """Whether ``ancestor`` is reachable from ``descendant`` in ``repo``.

    rc 0 = yes, rc 1 = no; anything else — including the object being
    absent from a ``--filter=blob:none`` clone after the implementer
    amended or reset the round it names — also reads as no, because the
    caller's fallback (full-diff review scope) is always safe. Runs
    through the hardened, timeout-bounded :func:`factory.gates.git_rc`.
    """
    return git_rc(repo, "merge-base", "--is-ancestor", ancestor, descendant) == 0


def _collect_verdicts(ctx, st, reviews, prompt, spend, label, *,
                     transitions: RunTransitions):
    """The fan-out collection BOTH reviews run (round 4 finding
    5: one block, not two copies): parse the seats with one
    budget-fitted, quota-stopping re-run each; abort the attempt
    (returning the RunResult) when a re-run hit quota; else
    return the per-seat verdicts with the notes appended — one
    note per STILL-INVALID seat, naming the original failure,
    whether a re-run happened or was refused (and by which
    budget), and the re-run's outcome. F-124: every parse here —
    the seat's, its repair's and its re-run's — judges the review's
    files (``st.review_files``) alike."""
    retry_records: list = []
    outcomes: dict[int, dict] = {}

    def rerun(seat_no, session, parse_error):
        return _rerun_review_seat(
            ctx, st, prompt, spend, retry_records, outcomes,
            seat_no, session, parse_error, files=st.review_files)

    verdicts, _ = parse_reviews_with_retry(
        reviews, rerun, stop=is_quota, files=st.review_files,
        checklist=st.review_checklist)
    quota = next(
        (r for r in retry_records if is_quota(r)), None
    )
    if quota is not None:
        return [], transitions.quota_exhausted(ctx, st, quota)
    for seat_no, (session, verdict) in enumerate(
            zip(reviews, verdicts), start=1):
        if verdict.parse_error is None:
            continue  # valid, or rescued by its re-run: no note
        outcome = outcomes.get(seat_no)
        if session.status == "completed" and not outcome:
            # Chose: a seat whose session completed (unparseable
            # output) with no re-run offered stays silent — in
            # the round every invalid seat IS offered one, so
            # this arm is the helper-without-a-rerun case.
            continue
        original = (
            f"session {session.status} ({session.reason})"
            if session.status != "completed"
            else "unparseable verdict output"
        )
        retry = (outcome or {}).get("retry")
        if retry is not None:
            reran = (f"re-run ended: session {retry.status} "
                     f"({retry.reason})")
        elif outcome and "refused" in outcome:
            reran = f"re-run refused: {outcome['refused']}"
        else:
            reran = "no re-run offered"
        st.extra_findings.append(
            f"[L2 {label} seat {seat_no}] {original}; {reran}")
    return verdicts, None


def _verifier_fanout(ctx, st, diff, union, spend, delta, stage: str, *,
                    transitions: RunTransitions,
                    builtin_runs: "Sequence[Callable]") -> tuple:
    """F-96: ONE verifier session per finding (a serious one two),
    in waves capped by the profile — the ONE plumbing both review
    fan-outs share (the round review's in delta mode, the final
    review's over the full diff; ``run_verifier_fanout`` is the ONE
    implementation every verifier site shares, eval parity included,
    F-48 one layer down). The wall backstop and the quota branch
    keep their shapes: a starved wave escalates, a quota record
    aborts and requeues. ``stage`` names whose pass this is in the
    starvation note — "verifier pass" (round) or "final
    review's verifier pass" (final), base's exact strings."""
    def _record(record) -> None:
        st.records.append(record)
        spend.add(record)
        _log_vents(  # F-27
            st.log, record, "verifier",
            st.work.run_id, st.task_id,
            st.egress_secrets)
        st.trace.session_end(record, "verifier")  # F-30

    def _wall(seconds: float) -> None:
        st.session_seconds += seconds

    fanout = run_verifier_fanout(
        st.task, diff, union.findings,
        delta=delta, files=st.review_files,
        runner=ctx.session_runner,
        run_dir=st.clean.root, profile=st.profile,
        factory_root=ctx.factory_root,
        config=ctx.config,
        protected=st.protected,
        system_prompt=st.verifier_system,
        srt_bin_path=ctx.srt_bin_path,
        run_id=st.work.run_id, task_id=st.task_id,
        # F-22 x F-38: the verifier gets
        # the REVIEWER's narrowed toolkit
        # — the same read-only evidence
        # surface the reviewers had.
        toolkit=st.toolkit_reviewer,
        parallel=verifier_parallel(st.profile),
        remaining_min=lambda: (
            st.budget["wall_clock_min"]
            - st.session_seconds / 60.0),
        add_elapsed=_wall,
        on_record=_record,
        collect_vote=lambda session, one, ordinal: (
            _collect_vote(
                ctx, st, session, one, spend, ordinal)),
        trace_sink=st.trace.append,  # F-30
        declared_dependencies=st.declared_deps,
        clock=ctx.monotonic,
    )
    if fanout.quota is not None:
        return transitions.quota_exhausted(ctx, st, fanout.quota), None
    if fanout.starved:
        # A run never skips verification to
        # fit (F-41 AC-4's rule): the wave
        # that cannot start ends the task.
        where = (
            f"before the {stage}"
            if fanout.starved == 1 else
            f"mid-verifier-pass (wave "
            f"{fanout.starved} could not "
            "start)")
        st.path = _store(st.reports_dir, st.work.run_id,
                         st.attempt_no, st.reports, would_refuse=st.would_refuse,
                         judged_tree=_judged_tree(
                             st.work.root, st.head_sha), builtin_runs=builtin_runs)
        url, escalation, note = transitions.keep_work(
            ctx, st, "budget_exhausted",
            f"wall-clock budget spent "
            f"{where}")
        attempt = attempt_record(
            ctx, st, st.attempt_no, st.started, "escalated",
            st.records, st.path, builtin_runs=builtin_runs, escalation=escalation,
            note=note,
            pr=url,
        )
        transitions.finish(ctx, st, attempt, "needs_human", [
            f"1. wall-clock budget spent "
            f"{where}",
        ])
        return transitions.result(st, "needs_human", st.task_id,
                       escalation=escalation,
                       pr=url,
                       reports=st.reports,
                       ), None
    st.extra_findings.extend(fanout.notes)
    return None, fanout.vote


def _park_review_too_large(ctx, st, exc: ReviewTooLarge, *,
                           transitions: RunTransitions,
                           builtin_runs: "Sequence[Callable]"):
    """F-124 AC-5: the review was refused as too large before any seat
    ran (the round's L0 and L1 had passed). The refusal is the round's:
    the attempt is recorded escalated with the measured size against the
    bound, the work is kept like every other review park's (F-72), and
    the task is the owner's — the contract, as one task, is what cannot
    be reviewed."""
    note = str(exc)
    st.trace.append({"type": "review_too_large", "note": note})
    st.path = _store(st.reports_dir, st.work.run_id,
                     st.attempt_no, st.reports, would_refuse=st.would_refuse,
                     judged_tree=_judged_tree(st.work.root,
                                              st.head_sha), builtin_runs=builtin_runs)
    url, escalation, note = transitions.keep_work(
        ctx, st, REVIEW_TOO_LARGE_ESCALATION, note)
    attempt = attempt_record(
        ctx, st, st.attempt_no, st.started, "escalated",
        st.records, st.path, builtin_runs=builtin_runs, escalation=escalation, note=note,
        sentinels=list(st.l0.sentinel_results)
        if st.l0 is not None else None,
        pr=url)
    transitions.finish(ctx, st, attempt, "needs_human", [f"1. {note}"])
    return transitions.result(st, "needs_human", st.task_id,
                   escalation=escalation, pr=url,
                   reports=st.reports)


def review_round(ctx, st, *, transitions: RunTransitions,
                builtin_runs: "Sequence[Callable]"):
    """The round's delta review: peak-window and wall stops, the
    prompt, the reviewer fan-out (each seat its own lens and role),
    the per-seat verdict collection with its repair/re-run budget,
    and — through :func:`_verifier_fanout` — the per-finding
    verifier votes; then the verdict is settled and the convergence
    frontier moved."""
    reviewer_system = st.reviewer_system
    reviewer_systems = st.reviewer_systems
    reviewer_roles = st.reviewer_roles
    with st.trace.phase("L2") as review_spend:
        remaining_review = (st.budget["wall_clock_min"]
                            - st.session_seconds / 60.0)
        result = _review_round_stops(
            ctx, st, remaining_review, transitions=transitions,
            builtin_runs=builtin_runs)
        if result is not None:
            return result
        diff = review_diff(st.clean.root, st.base_sha, st.head_sha)
        # F-23: from this run's second review on, the
        # delta since the last reviewed sha is the
        # reviewer's primary scope and the convergence
        # rules (carried repeats, out-of-delta drops)
        # apply — but only if that sha still exists in
        # this clone: an implementer that amended or
        # reset the reviewed round's commit makes it
        # unreachable, and this round falls back to the
        # full diff instead of dying on a bad object.
        st.delta = st.delta_files = None
        if st.last_reviewed is not None and _is_ancestor(
                st.clean.root, st.last_reviewed, st.head_sha):
            st.delta = review_diff(st.clean.root, st.last_reviewed, st.head_sha)
            st.delta_files = frozenset(
                path
                for change in diff_name_status(
                    st.clean.root, st.last_reviewed, st.head_sha)
                for path in (change.path, change.old_path)
                if path
            )
        # F-124: one context per review — the prompt's file list and
        # the parse's coverage and place rules read the same facts.
        try:
            st.review_files = review_files(
                st.clean.root, st.base_sha, st.head_sha, diff,
                delta_base=st.last_reviewed if st.delta is not None else None,
                delta=st.delta)
        except ReviewTooLarge as exc:
            # F-124 AC-5: refused before any seat starts.
            return _park_review_too_large(
                ctx, st, exc, transitions=transitions,
                builtin_runs=builtin_runs)
        st.review_checklist = _match_checklist(st.profile, diff, st.review_files)
        t0 = ctx.monotonic()
        prompt_text = review_prompt(
            st.task, diff, st.reports["L0"], st.reports["L1"],
            delta=st.delta, carried=st.raised, files=st.review_files,
            checklist=st.review_checklist, unreviewed=st.unreviewed)  # F-138
        # F-64 AC-1: every reviewer seat runs at the
        # FIXED parent-granted cap — never a
        # remainder, never a number a session record
        # funds. The fan-out cannot be refused on
        # turns: review is the quality guarantee,
        # whatever the implementer used or claimed.
        # (F-38 review finding 3's remainder sharing
        # is superseded by this; the wall-clock
        # backstop above stays the total bound.)
        reviews = complete_records(run_sessions_parallel(
            [("reviewer", prompt_text)]
            * ctx.config.reviewers,
            st.clean.root, st.profile,
            runner=ctx.session_runner,
            factory_root=ctx.factory_root,
            config=ctx.config,
            max_turns=REVIEWER_TURN_CAP,
            timeout_min=remaining_review,
            protected=st.protected,
            system_prompt=reviewer_system,
            # F-94: each seat's own lens.
            seat_system_prompts=reviewer_systems,
            # F-100: …and each seat's own role.
            seat_roles=reviewer_roles,
            srt_bin_path=ctx.srt_bin_path,
            # The reviewers sit in the clean gate clone,
            # but their vents belong to the task's run.
            run_id=st.work.run_id, task_id=st.task_id,
            trace_sink=st.trace.append,  # F-30
            toolkit=st.toolkit_reviewer,  # F-22: narrowed
            declared_dependencies=st.declared_deps,
            # F-85: the seats' scratch HOMEs stay
            # until this round's verdicts are
            # parsed (a repair turn resumes a seat
            # in its own HOME); swept below.
            keep_scratch=True,
        ))
        st.session_seconds += ctx.monotonic() - t0
        st.records.extend(reviews)
        for review in reviews:
            review_spend.add(review)
            _log_vents(st.log, review, "reviewer",  # F-27
                       st.work.run_id, st.task_id, st.egress_secrets)
            st.trace.session_end(review, "reviewer")  # F-30
        quota = next(
            (r for r in reviews if is_quota(r)), None
        )
        if quota is not None:
            return transitions.quota_exhausted(ctx, st, quota)
        # F-38: merge the verdicts into the union,
        # vote it, then converge — in that order. A
        # verdict still invalid after its one retry
        # fails the whole review (the single-reviewer
        # rule, unchanged), and the verifier only
        # runs when there are findings to vote on.
        verdicts, quota_result = _collect_verdicts(
            ctx, st, reviews, prompt_text, review_spend,
            "reviewer", transitions=transitions)
        if quota_result is not None:
            return quota_result
        # F-85: every verdict is parsed and every
        # repair this round will run has run — the
        # seats' transcripts are spent.
        sweep_fanout_scratch(
            run_settings_base(st.clean.root,
                              ctx.factory_root))
        # F-138 AC-2: a seat still unreadable after its repair turn —
        # its reply and the parsed seats' findings are kept beside the
        # union, which stays the invalid fail it always was.
        keep = unreadable_keep(verdicts, reviews, st.egress_secrets)
        union = merge_reviews(verdicts)
        vote = None
        if union.parse_error is None and union.findings:
            result, vote = _verifier_fanout(
                ctx, st, diff, union, review_spend,
                st.delta, "verifier pass", transitions=transitions,
                builtin_runs=builtin_runs)
            if result is not None:
                return result
        _settle_round_l2(ctx, st, union, vote, reviews, keep)
    return None


def review_final(ctx, st, *, transitions: RunTransitions,
                builtin_runs: "Sequence[Callable]"):
    """F-41: the final full review. A fix round's review scopes to
    the delta (F-23), so a defect in a file the fix rounds never
    touched — flagged by nobody in round one, invisible to L0/L1
    because nothing tests it — can ride a passing delta review all
    the way to publish (F-16's run did). When this attempt has
    already reviewed once and the round's delta review passed, ONE
    more full review runs before anything publishes (AC-1); a round
    that owes a repeat (AC-3) runs it as its only review. A round
    whose review was already full — the attempt's first, or the
    history-rewrite fallback — needs no second one."""
    reviewer_system = st.reviewer_system
    reviewer_systems = st.reviewer_systems
    reviewer_roles = st.reviewer_roles
    with st.trace.phase("L2-final") as final_spend:
        remaining_final = (st.budget["wall_clock_min"]
                           - st.session_seconds / 60.0)
        result = _review_final_stops(
            ctx, st, remaining_final, transitions=transitions,
            builtin_runs=builtin_runs)
        if result is not None:
            return result
        diff = review_diff(st.clean.root, st.base_sha, st.head_sha)
        # AC-1: the complete diff is the scope — no
        # delta section, no carried-findings
        # suppression. This is the round-one prompt
        # shape, in fresh contexts, at the end. F-124: its own files —
        # the whole diff is the scope, cut or not.
        try:
            st.review_files = review_files(
                st.clean.root, st.base_sha, st.head_sha, diff)
        except ReviewTooLarge as exc:
            # F-124 AC-5: refused before any seat starts (in a round
            # that owes a repeat, this is the round's first check).
            return _park_review_too_large(
                ctx, st, exc, transitions=transitions,
                builtin_runs=builtin_runs)
        st.review_checklist = _match_checklist(st.profile, diff, st.review_files)
        final_prompt = review_prompt(
            st.task, diff, st.reports["L0"], st.reports["L1"],
            files=st.review_files, checklist=st.review_checklist,
            unreviewed=st.unreviewed)  # F-138
        # F-64 AC-1: the final review's seats run at
        # the SAME fixed caps as the round review's —
        # guaranteed, never remainder-funded (F-41
        # AC-4's "never skip the final review" now
        # holds on turns absolutely; the wall clock
        # backstop above stays).
        t0 = ctx.monotonic()
        final_reviews = complete_records(run_sessions_parallel(
            [("reviewer", final_prompt)]
            * ctx.config.reviewers,
            st.clean.root, st.profile,
            runner=ctx.session_runner,
            factory_root=ctx.factory_root,
            config=ctx.config,
            max_turns=REVIEWER_TURN_CAP,
            timeout_min=remaining_final,
            protected=st.protected,
            system_prompt=reviewer_system,
            # F-94: each seat's own lens.
            seat_system_prompts=reviewer_systems,
            # F-100: …and each seat's own role.
            seat_roles=reviewer_roles,
            srt_bin_path=ctx.srt_bin_path,
            run_id=st.work.run_id, task_id=st.task_id,
            trace_sink=st.trace.append,  # F-30
            toolkit=st.toolkit_reviewer,  # F-22: narrowed
            declared_dependencies=st.declared_deps,
            # F-85: kept for this review's repair
            # turns, swept below.
            keep_scratch=True,
        ))
        st.session_seconds += ctx.monotonic() - t0
        st.records.extend(final_reviews)
        for review in final_reviews:
            final_spend.add(review)
            _log_vents(st.log, review, "reviewer",  # F-27
                       st.work.run_id, st.task_id, st.egress_secrets)
            st.trace.session_end(review, "reviewer")  # F-30
        quota = next(
            (r for r in final_reviews if is_quota(r)), None
        )
        if quota is not None:
            return transitions.quota_exhausted(ctx, st, quota)
        verdicts, quota_result = _collect_verdicts(
            ctx, st, final_reviews, final_prompt, final_spend,
            "final-review", transitions=transitions)
        if quota_result is not None:
            return quota_result
        # F-85: this review's repairs are done —
        # sweep the seats' transcripts.
        sweep_fanout_scratch(
            run_settings_base(st.clean.root,
                              ctx.factory_root))
        keep = unreadable_keep(verdicts, final_reviews, st.egress_secrets)  # F-138
        union = merge_reviews(verdicts)
        vote = None
        if union.parse_error is None and union.findings:
            # F-96: the final review's verifier
            # fan-out — the same ONE
            # implementation as the round's (no
            # delta: the complete diff is the
            # scope).
            result, vote = _verifier_fanout(
                ctx, st, diff, union, final_spend, None,
                "final review's verifier pass", transitions=transitions,
                builtin_runs=builtin_runs)
            if result is not None:
                return result
        _settle_final_l2(ctx, st, union, vote, final_reviews, keep)
    return None
