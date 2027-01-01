"""The accept round, `factory recover --accept` (F-72 AC-4), and its verifier fan-out (F-96 round
2).

Moved out of :mod:`factory.orchestrator` by F-55 S2d, slice B, textually. The orchestrator
keeps the run state, the phase drivers and the entries; this module holds what runs when the
owner accepts an escalation on a PR head: the round re-runs L0 on that exact head with only
that class waived, continues L1 and the review, and on pass releases.

Handed in, never imported from the orchestrator (F-55 R3 and R4): the registry of built-in
gate layers arrives as the required keyword-only ``builtin_runs`` on
:func:`recover_accept_round`, which hands it to :func:`_recover_accept_leased`; the one caller
is :mod:`factory.approve`. Nothing here names the orchestrator.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Sequence, cast

from factory import gatemodes, gitcmd
from factory.approvals import ApprovalLedger, ApprovalLedgerError, require_profile_approval
from factory.config import CONFIG_FILE, FactoryConfig, load_config
from factory.contract import contract_hash
from factory.l0 import run_l0
from factory.l1 import run_l1
from factory.l2 import (
    L2Finding,
    ReviewFiles,
    VerifierOutcome,
    merge_reviews,
    parse_reviews_with_retry,
    parse_verdict,
    parse_verifier_vote,
    settle_review_verdict,
    stored_l2,
    unreadable_keep,
)
from factory.models import reviewer_seat_role
from factory.pipeline.accounting import REVIEWER_TURN_CAP, _stopped_entry, is_quota
from factory.pipeline.diffwindow import (
    ReviewTooLarge,
    _missed_the_cut,
    outside_diff,
    review_diff,
    review_files,
)
from factory.pipeline.gatelayers import _unrun_layer_refusal, gate_layer_names
from factory.pipeline.gatesandbox import gate_settings, sandboxed_runner, verifier_parallel
from factory.pipeline.gitio import _IDENTITY, _git_out
from factory.pipeline.report import _judged_tree, _store
from factory.pipeline.reviewrun import (
    REPAIR_TURN_CAP,
    _attach_checklist_records,
    _is_ancestor,
    _match_checklist,
    _repair_verdict_usable,
    _repair_vote_usable,
    run_verifier_fanout,
)
from factory.pipeline.runsupport import _sweep_trace_sink
from factory.pipeline.seatprompts import (
    _repair_reviewer_prompt,
    _repair_verifier_prompt,
    review_prompt,
)
from factory.profile import load_profile
from factory.prompts import assemble_verifier_prompt, reviewer_seat_prompts
from factory.provider import run_secrets
from factory.publish import RemoteCallTimeout, push_branch, remote_call
from factory.runs import (
    FACTORY_ROOT_DEFAULT,
    RunDir,
    RunError,
    cleanup_run,
    create_run,
    project_component,
)
from factory.session import (
    complete_records,
    fanout_seat_settings,
    run_session_sandboxed,
    run_sessions_parallel,
    run_settings_base,
    sweep_fanout_scratch,
)
from factory.state import TaskQueue, escalation_accept_eligible, park_class
from factory.toolkit import resolve_toolkit

if TYPE_CHECKING:
    from factory.l0 import L0Report
    from factory.l1 import L1Report
    from factory.session import SessionRecord


def _accept_review_context(live: dict, diff: str, l0, l1, profile: dict,
                           files: "ReviewFiles") -> tuple[str, list[dict]]:
    matched = _match_checklist(profile, diff, files)
    prompt = review_prompt(live, diff, l0.to_dict(), l1.to_dict(),
                           files=files, checklist=matched)
    return prompt, matched



# F-96 round-2 finding 3: the accept path's verifier fan-out runs inside
# ONE 30-minute window — every wave, repair included, draws on the same
# deadline (a per-wave 30 minutes would let a wide fan-out run
# waves x 30).
_ACCEPT_WINDOW_MIN = 30.0



def run_accept_verifier_fanout(
    live: dict,
    diff: str,
    findings: list,
    *,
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
    base: Path,
    files: "ReviewFiles | None" = None,
):
    """F-96: the accept path's verifier fan-out — the ONE shared
    :func:`run_verifier_fanout` with the accept round's own shapes: no
    trace, no attempt budget, ONE ``_ACCEPT_WINDOW_MIN`` window across
    every wave (round-2 finding 3), and F-85 repairs through
    :func:`accept_collect_vote` (round-2 finding 1: the repair resumes
    in its own session's ``-vN`` settings).

    Round-2 finding 4: a fan-out that did not finish — a quota-dead
    session or a starved wave — is VISIBLE, never a silent no-vote:
    every finding is kept with a ``verifier_error`` naming why (the
    conservative direction for an accept either way: a failed
    revalidation fails the accept).
    """
    deadline = time.monotonic() + _ACCEPT_WINDOW_MIN * 60.0
    fanout = run_verifier_fanout(
        live, diff, findings,
        runner=runner, run_dir=run_dir, profile=profile,
        factory_root=factory_root, config=config, protected=protected,
        system_prompt=system_prompt, srt_bin_path=srt_bin_path,
        run_id=run_id, task_id=task_id, toolkit=toolkit, files=files,
        parallel=verifier_parallel(profile),
        remaining_min=lambda: (deadline - time.monotonic()) / 60.0,
        # Round 3: the repair draws on the SAME window the waves did.
        collect_vote=lambda session, one, ordinal: accept_collect_vote(
            session, one, ordinal, runner=runner, run_dir=run_dir,
            profile=profile, factory_root=factory_root, config=config,
            base=base,
            protected=protected, system_prompt=system_prompt,
            srt_bin_path=srt_bin_path, run_id=run_id, task_id=task_id,
            toolkit=toolkit,
            remaining_min=lambda: (
                deadline - time.monotonic()) / 60.0),
        clock=lambda: time.monotonic(),
    )
    if fanout.vote is not None:
        return fanout.vote
    why = ("a verifier session died on quota" if fanout.quota is not None
           else f"the verifier window ran out before verifier session "
                f"{fanout.starved} could start")
    return VerifierOutcome(
        kept=[f for f in findings if isinstance(f, L2Finding)],
        dropped=[],
        error=f"the verifier fan-out did not finish: {why}")



def accept_collect_vote(
    session,
    one: list,
    ordinal: int,
    *,
    runner,
    run_dir,
    profile: dict,
    factory_root,
    config,
    base: Path,
    protected,
    system_prompt,
    srt_bin_path,
    run_id,
    task_id,
    toolkit,
    remaining_min=None,
):
    """F-85's ONE repair turn for a malformed verifier vote, the accept
    path's untraced shape (:func:`run_verifier_fanout`'s ``collect_vote``
    for `_recover_accept_leased`): same-session resume, no shrink, else
    today's invalid-vote outcome.

    ``ordinal`` is the session's 1-based global fan-out ordinal: the
    repair resumes in exactly the ``-vN`` settings whose scratch HOME
    holds that session's transcript (round-2 finding 1 — resuming in
    the base settings' HOME lands where the transcript does not exist).
    Module-level so the accept path's repair is testable without
    driving the whole leased accept round.

    ``remaining_min`` (round 3) is the accept window's clock, the SAME
    one the waves drew on: the repair runs on what is left of it — a
    spent window funds no repair turn, and the invalid-vote outcome
    stands (the finding kept), exactly as a repair that cannot be
    afforded anywhere else.
    """
    one_vote = parse_verifier_vote(
        session.result if session.status == "completed" else None, one)
    if (one_vote.error is None or session.status != "completed"
            or not session.session_id):
        return one_vote, None
    remaining = remaining_min() if remaining_min is not None else 30.0
    if remaining <= 0:
        return one_vote, None
    try:
        repaired = runner(
            "verifier", _repair_verifier_prompt(one_vote.error),
            run_dir, profile,
            factory_root=factory_root,
            settings_path=fanout_seat_settings(base, "verifier", ordinal),
            resume=session.session_id,
            max_turns=REPAIR_TURN_CAP, timeout_min=remaining,
            protected=protected,
            system_prompt=system_prompt,
            # F-100 (R2): the verifier's own role and the registry
            # config — the repair resumes under what it is repairing.
            role="verifier", config=config,
            srt_bin_path=srt_bin_path,
            run_id=run_id, task_id=task_id,
            toolkit=toolkit,
        )
    except Exception:  # noqa: BLE001 — keep today's outcome
        return one_vote, None
    if (repaired is not None and repaired.status == "completed"
            and not is_quota(repaired)):
        candidate = parse_verifier_vote(repaired.result, one)
        if (candidate.error is None
                and _repair_vote_usable(session.result or "", candidate)):
            return candidate, None
    return one_vote, None



def _no_repair(session, files: "ReviewFiles | None") -> bool:
    """F-124: whether a seat whose verdict was invalid gets NO repair
    turn: a dead or unresumable session (F-85), or one that has not
    read the files the cut hid. The repair turn's instruction is to
    re-emit the verdict — it would have such a seat list files it never
    opened — so that seat goes straight to its one fresh re-run, which
    reads them from the same prompt."""
    return (session.status != "completed" or not session.session_id
            or _missed_the_cut(session, files))



def _accept_review_files(root: Path, base: str, sha: str, diff: str,
                         accept_fail) -> ReviewFiles:
    """F-124: the accept round's review context — or, when the review is
    too large (AC-5), the accept round's own refusal, through the
    ``accept_fail`` it hands every failed re-run: the report is stored
    for the owner, no seat has run, and the task stays needs_human."""
    try:
        return review_files(root, base, sha, diff)
    except ReviewTooLarge as exc:
        raise accept_fail(
            f"the accepted re-run's review was REFUSED on the PR head "
            f"{sha[:12]} — {exc}; the task stays needs_human and the PR "
            f"stays draft") from exc



def recover_accept_round(
    queue: TaskQueue,
    task_id: str,
    *,
    ledger: "ApprovalLedger",
    sha: str,
    evidence: str,
    done_by: str,
    factory_root: Path | None = None,
    session_runner=None,
    pr_head: "Callable[[str], str]",
    pr_ready: "Callable[[str], None]",
    srt_bin_path: Path | None = None,
    gate_timeout_sec: int = 600,
    config: FactoryConfig | None = None,
    builtin_runs: "Sequence[Callable]",
) -> str:
    """Re-run L0 (one class waived, one exact SHA), L1 and review on an
    escalation PR's head, then mark it ready and move the task to
    ``in_review`` (F-72 AC-4, the mechanical half of ``recover --accept``).

    The waiver is recorded FIRST (idempotent per (task, class, SHA,
    contract)) so a crash mid-validation is re-runnable without a second
    confirm; the validation then proves everything EXCEPT the waived
    class on a fresh clone at exactly that commit, and the head is
    RE-READ before anything is marked ready — a force-push between the
    owner's y and this point voids the waiver instead of accepting a
    commit the evidence never covered.

    Raises:
        RunError: The task is not accept-eligible, its current contract
            has no owner approval (F-63: the accept runs gates, which is
            acting), the PR head cannot be fetched or moved to, the
            re-run failed (its findings named in the message — the task
            stays ``needs_human`` and the PR stays draft), or the head
            moved between the waiver and the ready mark.
    """
    factory_root = Path(factory_root) if factory_root else FACTORY_ROOT_DEFAULT
    task = queue.get(task_id)
    if not escalation_accept_eligible(task):
        raise RunError(
            f"{task_id}: escalation acceptance needs a needs_human task "
            "whose last attempt escalated new_dependency or "
            "risk_path_touched and which holds an escalation draft PR — "
            "the supported reasons are exactly those two"
        )
    # F-54: the accept round runs the built-ins directly (no run
    # state, no sequence) — refuse before anything is recorded while a
    # layer beyond L0/L1/L2 is registered, naming it.
    refusal = _unrun_layer_refusal("accept round path")
    if refusal is not None:
        raise RunError(refusal + "; the task stays needs_human and the "
                       "PR stays draft")
    # accept-eligible ⇒ the park class is one of the two accept classes.
    escalation = cast(str, park_class(task))
    chash = contract_hash(task)
    if not ledger.has_contract(task_id, chash):
        raise RunError(
            f"{task_id}: the current contract (hash {chash[:12]}) has no "
            "owner approval in the ledger — an accept runs gates, which is "
            "acting on the task; re-approve (`factory approve --adopt`) "
            "first"
        )
    profile_path = Path(queue.path).parent / "project.yaml"
    config = config if config is not None else load_config(
        factory_root / CONFIG_FILE)
    # F-100: load with the registry — the stack guard refuses here.
    profile = load_profile(profile_path, config=config)
    require_profile_approval(profile, factory_root, origin=str(profile_path))
    repo_cfg = profile["repo"]
    # The waiver first (idempotent): a re-run after a crash reuses it.
    if not ledger.has_escalation_waiver(task_id, escalation, sha,
                                        contract_hash_value=chash):
        try:
            ledger.record_escalation_waiver(
                task, escalation=escalation, sha=sha, evidence=evidence,
                approved_by=done_by, contract_hash_value=chash)
        except ApprovalLedgerError as exc:
            raise RunError(f"{task_id}: the ledger refused the waiver: {exc}") \
                from exc

    runner = session_runner or run_session_sandboxed
    source = Path(repo_cfg["path"]).expanduser()
    # F-45 AC-1's lease invariant: the accept round creates run dirs (its
    # fetch clone and the gate clone), so it runs under the queue's
    # idle_lease like the sweep — a concurrent run's reclaim_runs can
    # never delete a live accept round's clones mid-flight.
    with queue.idle_lease():
        return _recover_accept_leased(
            queue, task_id, task=task, escalation=escalation, chash=chash,
            profile=profile, config=config, repo_cfg=repo_cfg,
            factory_root=factory_root, runner=runner, source=source,
            sha=sha, srt_bin_path=srt_bin_path,
            gate_timeout_sec=gate_timeout_sec, pr_head=pr_head,
            pr_ready=pr_ready, ledger=ledger, evidence=evidence,
            done_by=done_by, builtin_runs=builtin_runs,
        )



def _accept_report_state() -> "tuple[dict, list]":
    """The accept round's report state, made before anything can fail:
    its three layer slots, and the would-refuse records that go beside them
    (F-126). ``accept_fail`` reads both, so both exist first — a report
    written before L0 ran never meets a name that was never bound."""
    return {"L0": None, "L1": None, "L2": None}, []



def _accept_l0_section(l0, run_id: str, head: str) -> "tuple[dict, list]":
    """The accept round's L0 section, and the would-refuse records that
    go beside it (F-126): what a round's run state keeps apart, for a
    path that holds no run state — stamped for the accept round's own
    report, whose attempt is 0. ``accept_fail`` stores the records with
    the report it writes."""
    return l0.to_dict(), gatemodes.stamped(l0.would_refuse, run_id, 0, head)


@dataclass
class _AcceptRound:
    """One accept round's shared state (F-55 S2d): the round's own inputs, its three
    report slots and the would-refuse records its failure report reads. The steps
    also hand each other two things on it: the work clone and the task as the
    queue holds it.

    Bound at construction and never rebound: ``project``; ``reports`` and
    ``observed`` (made by :func:`_accept_report_state`, before anything can fail
    — a report written before L0 ran never meets a name that was never bound).
    Rebound afterwards, and by whom: ``work``, once, by
    :func:`_recover_accept_leased` (the work clone, made before the round's
    ``try``); ``live``, by :func:`_accept_gates`, before L0 (the task as the
    queue holds it then; the review reads it back); ``observed``, by
    :func:`_accept_gates`, right after L0. :func:`_accept_fail` reads
    ``reports`` and ``observed`` off the record at CALL time, so a failure
    after L0 stores the records L0 stamped.
    """

    queue: TaskQueue
    task_id: str
    task: dict
    escalation: str
    chash: str
    profile: dict
    config: FactoryConfig
    repo_cfg: dict
    factory_root: Path
    runner: "Callable[..., SessionRecord]"
    source: Path
    sha: str
    srt_bin_path: Path | None
    gate_timeout_sec: int
    pr_head: "Callable[[str], str]"
    pr_ready: "Callable[[str], None]"
    ledger: ApprovalLedger
    evidence: str
    done_by: str
    builtin_runs: "Sequence[Callable]"
    project: str = field(init=False)
    work: RunDir = field(init=False)
    live: dict = field(init=False)
    reports: dict = field(init=False)
    observed: list = field(init=False)

    def __post_init__(self) -> None:
        self.project = self.profile["name"]
        self.reports, self.observed = _accept_report_state()


def _recover_accept_leased(
    queue: TaskQueue,
    task_id: str,
    *,
    task: dict,
    escalation: str,
    chash: str,
    profile: dict,
    config: FactoryConfig,
    repo_cfg: dict,
    factory_root: Path,
    runner,
    source: Path,
    sha: str,
    srt_bin_path: Path | None,
    gate_timeout_sec: int,
    pr_head: "Callable[[str], str]",
    pr_ready: "Callable[[str], None]",
    ledger: "ApprovalLedger",
    evidence: str,
    done_by: str,
    builtin_runs: "Sequence[Callable]",
) -> str:
    """The accept round's body, already under the queue's idle lease.

    The round in five steps (F-55 S2d), each on the record: the base of the
    accepted head (:func:`_accept_fetch_base`), the gates L0 and L1
    (:func:`_accept_gates`), the review (:func:`_accept_review`) — the last two
    under the clean clone's ``finally`` — and the release
    (:func:`_accept_release`). A failure at any step stores the round's report
    first (:func:`_accept_fail`).
    """
    r = _AcceptRound(
        queue, task_id, task=task, escalation=escalation, chash=chash,
        profile=profile, config=config, repo_cfg=repo_cfg, factory_root=factory_root,
        runner=runner, source=source, sha=sha, srt_bin_path=srt_bin_path,
        gate_timeout_sec=gate_timeout_sec, pr_head=pr_head, pr_ready=pr_ready,
        ledger=ledger, evidence=evidence, done_by=done_by, builtin_runs=builtin_runs,
    )
    project, source, factory_root, repo_cfg = r.project, r.source, r.factory_root, r.repo_cfg
    # F-101: the accept's work clone is FULL, never blobless. It is the
    # one local store the clean clone below lazily fetches blobs from —
    # a blobless clone cannot serve them (a partial clone of a partial
    # clone dies on ``git upload-pack``), and the accept is a rare,
    # owner-driven path where correctness buys the local copy.
    work = create_run(project, source, factory_root=factory_root,
                      ref=repo_cfg["default_branch"], full=True)
    r.work = work
    try:
        accept_ref, base = _accept_fetch_base(r)
        # F-101: a clone carries only the source's refs/heads, so the
        # accept ref is fetched into the clean clone explicitly — the
        # sha resolves BY REF and the checkout's blob backfills go to
        # the work clone (full, local), never to the network and never
        # to a blobless partial-of-partial.
        clean = create_run(project, work.root, factory_root=factory_root,
                           ref=sha,
                           local_fetch=[(work.root, f"+{accept_ref}:{accept_ref}")])
        try:
            l0, l1 = _accept_gates(r, clean, base)
            _accept_review(r, clean, base, l0, l1)
        finally:
            cleanup_run(clean)
        return _accept_release(r)
    finally:
        cleanup_run(work)


def _accept_fetch_base(r: _AcceptRound) -> "tuple[str, str]":
    """Bring the accepted head's objects into the work clone and find its base:
    the accept ref, and the merge-base with the default branch (F-101).
    """
    task, sha, work, repo_cfg = r.task, r.sha, r.work, r.repo_cfg
    # Bring the PR branch's objects into the run clone under a REAL
    # ref and verify the exact SHA is REACHABLE from it — the
    # validation judges that commit, never whatever the branch
    # points at now, and never a commit that merely rode along in
    # the object store (F-101: presence is not reachability).
    branch = (task.get("links") or {}).get("branch")
    accept_ref = f"refs/factory/accept/{branch}"
    try:
        fetch = remote_call(
            gitcmd.argv(
                ["-C", str(work.root), "fetch",
                 "--quiet", "--no-tags", repo_cfg["remote"],
                 # forced: a stale refs/factory/accept/<branch> from an
                 # earlier accept is overwritten, never trusted
                 f"+refs/heads/{branch}:{accept_ref}"],
                hardened=True,
            ),
            what=f"fetch of the escalation branch {branch!r}",
        )
    except RemoteCallTimeout as exc:
        raise RunError(str(exc)) from exc
    if fetch.returncode != 0:
        raise RunError(
            f"cannot fetch the escalation branch {branch!r} from "
            f"{repo_cfg['remote']}: {fetch.stderr.strip()[:300]}"
        )
    if not _is_ancestor(work.root, f"{sha}^{{commit}}", accept_ref):
        raise RunError(
            f"the PR head {sha[:12]} is not reachable on "
            f"{branch!r} — a force-push moved the branch; re-read the "
            "PR and accept again"
        )
    default_head = _git_out(work.root, "rev-parse", "--verify",
                            f"origin/{repo_cfg['default_branch']}")
    base = _git_out(work.root, "merge-base", sha, default_head)
    if not base:
        raise RunError(
            f"the PR head {sha[:12]} shares no history with "
            f"{repo_cfg['default_branch']} — refusing to judge it"
        )
    return accept_ref, base


def _accept_fail(r: _AcceptRound, message: str) -> RunError:
    """R1-F9: store the accept round's report, then return the
    RunError naming its path — a failed re-run leaves the owner
    its findings on disk, exactly as a failed round does.
    F-118 AC-3: a report with no gate result yet explains its
    emptiness instead of refusing on the way out."""
    profile, config, factory_root = r.profile, r.config, r.factory_root
    project, work, task_id, sha, builtin_runs = (
        r.project, r.work, r.task_id, r.sha, r.builtin_runs)
    reports_dir = (factory_root / "reports" / project_component(project)
                   / re.sub(r"[^\w.-]", "_", task_id))
    reports_dir.mkdir(parents=True, exist_ok=True)
    stopped = None
    if all(r.reports.get(_layer) is None
           for _layer in gate_layer_names(builtin_runs)):
        stopped = _stopped_entry(
            step="accept round", reason=message,
            secrets=run_secrets(profile, config=config))
    report_path = _store(reports_dir, work.run_id, 0, r.reports,
        builtin_runs=builtin_runs, judged_tree=_judged_tree(work.root, sha),
        stopped=stopped, would_refuse=r.observed)
    return RunError(
        f"{message}; the task stays needs_human and the PR stays "
        f"draft — accept round report: {report_path}")


def _accept_gates(r: _AcceptRound, clean: "RunDir", base: str) -> "tuple[L0Report, L1Report]":
    """The accept round's L0 and L1 on the clean clone; the round's report slots
    for them; the round's records, stamped by L0, and the task as the queue
    holds it then. Raises on a failing verdict.
    """
    profile, config, factory_root = r.profile, r.config, r.factory_root
    project, work, task_id, sha = r.project, r.work, r.task_id, r.sha
    queue, srt_bin_path, gate_timeout_sec, escalation = (
        r.queue, r.srt_bin_path, r.gate_timeout_sec, r.escalation)

    def accept_fail(message: str) -> RunError:
        return _accept_fail(r, message)

    gate_settings(profile, clean, factory_root)
    escapee_sink = _sweep_trace_sink(
        factory_root, project, work.run_id, task_id, profile=profile,
        config=config)
    gate_runner = sandboxed_runner(
        clean.root, clean.settings_path,
        srt_bin_path=srt_bin_path, on_escapee=escapee_sink,
        profile=profile)
    r.live = live = queue.get(task_id)
    l0 = run_l0(profile, clean.root, base, sha, task=live,
                runner=gate_runner, timeout_sec=gate_timeout_sec)
    r.reports["L0"], r.observed = _accept_l0_section(l0, work.run_id, sha)
    surviving = [e for e in l0.escalations if e != escalation]
    if l0.verdict != "pass" or surviving:
        named = ", ".join(surviving) or "L0 findings"
        raise accept_fail(
            f"the accepted re-run FAILED on the PR head "
            f"{sha[:12]} — {named}"
        )
    l1 = run_l1(profile, clean.root, base, sha, task=live,
                runner=gate_runner, timeout_sec=gate_timeout_sec)
    r.reports["L1"] = l1.to_dict()
    if l1.verdict != "pass":
        raise accept_fail(
            f"the accepted re-run FAILED L1 on the PR head "
            f"{sha[:12]}"
        )
    return l0, l1


def _accept_review(r: _AcceptRound, clean: "RunDir", base: str,
               l0: "L0Report", l1: "L1Report") -> None:
    """The accept round's review on the clean clone: the seats, the verifier
    fan-out, the settle; the round's L2 slot (F-138: with what a round whose
    seat stayed unreadable keeps). Raises on a failing verdict.
    """
    profile, config, runner, factory_root = r.profile, r.config, r.runner, r.factory_root
    srt_bin_path, work, task_id, task, sha = (
        r.srt_bin_path, r.work, r.task_id, r.task, r.sha)
    live = r.live

    def accept_fail(message: str) -> RunError:
        return _accept_fail(r, message)

    # The review, as a normal full-diff round: the fan-out, one
    # repair turn then one parse retry per seat (F-85), the
    # verifier over findings, the ONE shared settle chain.
    protected = list((profile.get("paths") or {}).get("protected") or [])
    # F-94: each seat's own lens, retries and repairs included.
    reviewer_systems = reviewer_seat_prompts(profile, config.reviewers)
    verifier_system = assemble_verifier_prompt(profile)
    toolkit_reviewer = resolve_toolkit(profile, "reviewer")
    diff = review_diff(clean.root, base, sha)
    files = _accept_review_files(clean.root, base, sha, diff, accept_fail)   # F-124
    prompt, matched_cl = _accept_review_context(live, diff, l0, l1, profile, files)
    accept_base = run_settings_base(clean.root, factory_root)

    def repair(seat_no, session, parse_error):
        """F-85 on the accept path: the same ONE repair turn
        :func:`_run_task` gives a seat whose verdict failed to
        parse. No trace lives here (none of this path's sessions
        are traced today); the repair is observable through what
        it changes — the verdict used, or the re-run that
        follows."""
        if _no_repair(session, files):
            return None
        try:
            record = runner(
                "reviewer", _repair_reviewer_prompt(parse_error),
                clean.root, profile,
                factory_root=factory_root,
                settings_path=fanout_seat_settings(
                    accept_base, "reviewer", seat_no),
                resume=session.session_id,
                max_turns=REPAIR_TURN_CAP, timeout_min=60.0,
                protected=protected,
                system_prompt=reviewer_systems[seat_no - 1],
                # F-94: the seat's own lens; F-100 (R2): its own
                # role and the registry config.
                role=reviewer_seat_role(seat_no, config.reviewers),
                config=config,
                srt_bin_path=srt_bin_path,
                run_id=work.run_id, task_id=task_id,
                toolkit=toolkit_reviewer,
                declared_dependencies=bool(task.get("dependencies")),
            )
        except Exception:  # noqa: BLE001 — the re-run is the fallback
            return None
        if is_quota(record):
            return record  # parse_reviews_with_retry stops on it
        if record.status != "completed":
            return None
        report = parse_verdict(record.result, files=files, checklist=matched_cl)
        if report.parse_error is not None:
            return None
        usable, _ = _repair_verdict_usable(session.result or "",
                                           report)
        return record if usable else None

    def rerun(seat_no, session, parse_error):
        record = repair(seat_no, session, parse_error)
        if record is not None:
            return record
        base_settings = accept_base.with_name(
            accept_base.name + f"-retry{seat_no}")
        record = complete_records(run_sessions_parallel(
            [("reviewer", prompt)], clean.root, profile,
            runner=runner, factory_root=factory_root,
            config=config,
            settings_path=base_settings,
            max_turns=REVIEWER_TURN_CAP,
            timeout_min=60.0, protected=protected,
            system_prompt=reviewer_systems[seat_no - 1],
            # F-100: seat N's registry role on the retry too.
            seat_roles=[reviewer_seat_role(
                seat_no, config.reviewers)],
            srt_bin_path=srt_bin_path,
            run_id=work.run_id, task_id=task_id,
            toolkit=toolkit_reviewer,
            declared_dependencies=bool(task.get("dependencies")),
        ))[0]
        return record

    reviews = complete_records(run_sessions_parallel(
        [("reviewer", prompt)] * config.reviewers, clean.root, profile,
        runner=runner, factory_root=factory_root,
        config=config,
        max_turns=REVIEWER_TURN_CAP, timeout_min=60.0,
        protected=protected, system_prompt=reviewer_systems[0],
        seat_system_prompts=reviewer_systems,
        seat_roles=[reviewer_seat_role(n, config.reviewers)
                    for n in range(1, config.reviewers + 1)],
        srt_bin_path=srt_bin_path, run_id=work.run_id,
        task_id=task_id,
        toolkit=toolkit_reviewer,
        declared_dependencies=bool(task.get("dependencies")),
        keep_scratch=True,  # F-85: repairs resume in-seat
    ))
    verdicts, _ = parse_reviews_with_retry(
        reviews, rerun, stop=is_quota, files=files, checklist=matched_cl)
    keep = unreadable_keep(verdicts, reviews, run_secrets(profile, config=config))  # F-138
    sweep_fanout_scratch(accept_base)  # F-85: repairs are done
    union = _attach_checklist_records(merge_reviews(verdicts), matched_cl)
    vote = None
    if union.parse_error is None and union.findings:
        # F-96: the same per-finding verifier fan-out as the
        # round review (the ONE shared implementation), with the
        # accept path's own budget shapes: a fixed 30-minute
        # window, no trace, no attempt budget to book. A quota
        # record here reads as a failed session — its finding
        # stands — exactly like today's invalid vote (the accept
        # path never requeued on the verifier's quota).
        # F-96: the accept path's verifier fan-out, extracted
        # whole (one window, per-session repairs, a visible
        # did-not-finish) — see run_accept_verifier_fanout.
        vote = run_accept_verifier_fanout(
            live, diff, union.findings,
            runner=runner, run_dir=clean.root, profile=profile,
            factory_root=factory_root, config=config,
            protected=protected,
            system_prompt=verifier_system,
            srt_bin_path=srt_bin_path,
            run_id=work.run_id, task_id=task_id,
            toolkit=toolkit_reviewer,
            base=run_settings_base(clean.root, factory_root), files=files)
    l2 = settle_review_verdict(
        union, {}, frozenset(), delta_mode=False, vote=vote,
        reviewers=config.reviewers, final=True,
        outside_diff=outside_diff(clean.root, base, sha),
    )
    r.reports["L2"] = stored_l2(l2, keep)  # F-138
    if l2.verdict != "pass":
        shown = "; ".join(
            f"{f.id}: {f.text}" for f in l2.findings[:5]) or "no findings"
        raise accept_fail(
            f"the accepted re-run's review FAILED on the PR head "
            f"{sha[:12]} — {shown}"
        )


def _accept_release(r: _AcceptRound) -> str:
    """Re-read the PR head, then release: the proven tree re-committed, the
    waiver recorded, the push under its lease, the PR ready, the task moved.
    """
    task, sha, work, task_id = r.task, r.sha, r.work, r.task_id
    escalation, evidence, done_by, chash, ledger = (
        r.escalation, r.evidence, r.done_by, r.chash, r.ledger)
    repo_cfg, queue, pr_head, pr_ready = r.repo_cfg, r.queue, r.pr_head, r.pr_ready

    def accept_fail(message: str) -> RunError:
        return _accept_fail(r, message)

    # The head is re-read BEFORE anything is marked ready: any new
    # commit on the branch voids the waiver (the evidence covered
    # this SHA, not whatever landed since).
    current = pr_head(task["links"]["pr"])
    if current != sha:
        raise accept_fail(
            f"the PR head moved ({sha[:12]} -> {current[:12]}) between "
            "the acceptance and the re-run — the waiver is void; "
            "re-read the new head and accept again"
        )
    # R2-F1 guard 2: RELEASE — the proven tree re-committed without
    # the [skip ci] marker, one commit on the same parent, tree
    # asserted equal (a mismatch is a hard refusal: nothing is
    # pushed), then force-pushed with a LEASE on the accepted SHA so
    # a concurrent push can never be overwritten. The released SHA
    # rides the waiver (the F5 sweep matches it); any other new
    # commit matches neither and voids it.
    branch = task["links"].get("branch")
    if not branch:
        raise accept_fail("the task's links name no branch to release")
    tree = _git_out(work.root, "rev-parse", "--verify",
                    f"{sha}^{{tree}}")
    parent = _git_out(work.root, "rev-parse", "--verify", f"{sha}^1")
    released = _git_out(work.root, *_IDENTITY, "commit-tree", tree,
                        "-p", parent, "-m",
                        f"{task_id}: released by owner acceptance")
    if _git_out(work.root, "rev-parse", "--verify",
                f"{released}^{{tree}}") != tree:
        raise accept_fail(
            "the released commit's tree differs from the accepted "
            f"head's tree ({sha[:12]}) — refusing to push"
        )
    ledger.record_escalation_waiver(
        task, escalation=escalation, sha=sha, evidence=evidence,
        approved_by=done_by, contract_hash_value=chash,
        released_sha=released)
    push_branch(work.root, repo_cfg["remote"], branch, sha=released,
                base_sha=parent, created=frozenset({branch}),
                default_branch=repo_cfg["default_branch"], lease_sha=sha)
    # R1-B1: the released head is a factory push — the sweep's CI
    # fix round may build on it if its CI goes red later.
    queue.get(task_id)["links"]["pushed_head"] = released
    pr_ready(task["links"]["pr"])
    status = queue.recover_accept(task_id, ledger=ledger, sha=sha,
                                  evidence=evidence, done_by=done_by)
    return status
