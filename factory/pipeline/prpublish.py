"""The publish path and the kept work.

Moved out of :mod:`factory.orchestrator` by F-55 S2d-2, textually: the PR body,
the push, the record that must land before the CI wait, and the wait itself
(:func:`_publish_body`, :func:`_publish_push`, :func:`_publish_record`,
:func:`_publish_ci_wait`); the keep-work push and its draft escalation PR
(:func:`_keep_work_pr`, :func:`_keep_wip`, :func:`_squash_round_history`,
:func:`_foreign_identities`, :func:`_unsafe_workflow_triggers`,
:func:`_close_superseded_escalation`, :func:`_escalation_pr_body`); the finish
of a publish whose bookkeeping did not land (:func:`_finish_unrecorded_publish`)
and :func:`_pr_urls`; with their constants. The orchestrator keeps the phase
that calls them and ``_keep_work``, which hands :func:`_keep_work_pr` the
registry.

Handed in, never imported from the orchestrator (F-55 R2, R3): the run-outcome
transitions arrive as the required keyword-only ``transitions`` on
:func:`_publish_ci_wait`, the registry of built-in gate layers as
``builtin_runs`` on the four functions that read it, and the result class as
``result_class`` on :func:`_finish_unrecorded_publish`. Nothing here names the
orchestrator.

F-75: the publish-path CI-feedback seams. ``ci_clock`` and ``ci_sleep`` live
in :mod:`factory.pipeline.runsupport`; ``CIActions`` and ``gh_pr_draft`` are
the gh-backed defaults. Tests override all four so a scripted window expires
in microseconds and no gh runs.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable, Sequence, cast

from factory import wip as wipstore
from factory.ci import CIActions
from factory.ci import settle as ci_settle
from factory.config import in_peak_window
from factory.egress import scrub_session_text, scrub_session_value
from factory.gates import diff_name_status
from factory.gates import git as hardened_git
from factory.pipeline.accounting import _record_publish_followup, _turns_by_seat, attempt_record
from factory.pipeline.diffwindow import _compact, outside_diff
from factory.pipeline.gatelayers import gate_layer_names
from factory.pipeline.gatesandbox import _IDENTITY_EMAIL, _IDENTITY_NAME
from factory.pipeline.gitio import _IDENTITY, _git_out
from factory.pipeline.progress import _progress_best_effort
from factory.pipeline.reviewrun import _is_ancestor, _run_stored_reports, _tree_label
from factory.pipeline.reviewstops import RunTransitions
from factory.pipeline.runsupport import (
    _ci_finding_lines,
    _esc,
    _impl_window_refusal,
    _review_drops,
    _review_rerates,
    ci_clock,
    ci_sleep,
)
from factory.prbody import PRBodyError, build_pr_body, check_pr_body
from factory.progress import ProgressLog
from factory.publish import (
    PublishError,
    PullRequest,
    PushRefused,
    check_pr_text,
    check_push_content,
    gh_pr_close,
    gh_pr_draft,
    gh_pr_edit,
    push_branch,
)
from factory.runs import RunDir, RunError, new_run_id
from factory.state import ACCEPT_RECOVERY_ESCALATIONS, TaskQueue, _is_merged, holds_normal_pr

# Caps on what travels into prompts and the PR body (GitHub refuses bodies
# over 65,536 characters). The full reports stay on disk.
_PR_OUTPUT_TAIL = 1500
_PR_NOTES_CAP = 8000
_PR_BODY_LIMIT = 65_000


# F-72 AC-3: the escalation PR's visible marks — a title prefix that
# reads at a glance in a queue full of validated PRs, and the one label
# the owner can filter on (the repo must carry the label; gh refuses an
# unknown one and the escalation lands in pr_create_failed, honest).
ESCALATION_TITLE_PREFIX = "[escalation]"
ESCALATION_PR_LABEL = "factory-escalation"


# R2-F1 guard 1: the two GitHub Actions triggers [skip ci] does NOT
# suppress (both can run with secrets — pull_request_target by design,
# workflow_run on the default branch's workflow files). A base workflow
# triggering either refuses the escalation push outright.
_UNSAFE_WORKFLOW_TRIGGERS = frozenset({"pull_request_target", "workflow_run"})
_WORKFLOW_DIR = ".github/workflows"


def _squash_round_history(work: RunDir, branch: str, base_sha: str,
                          head_sha: str, message: str) -> str:
    """Rebuild the branch as ONE commit on the base (F-72 AC-1).

    A guarded change a later round reverted must leave NO trace in the
    branch that publishes: the round commits still hold it, so the
    publish path squashes the validated tree onto the base when a run
    ever converted a guarded strike. The squashed commit's tree is
    asserted equal to the validated head's tree — the publish pushes a
    different commit SHA but the exact validated TREE, and a mismatch is
    a hard orchestrator error, never a silent difference.

    Raises:
        RunError: the rebuilt commit's tree differs from the validated
            tree (never publishable, never silent).
    """
    tree = _git_out(work.root, "rev-parse", "--verify", f"{head_sha}^{{tree}}")
    rebuilt = _git_out(work.root, *_IDENTITY, "commit-tree", tree,
                       "-p", base_sha, "-m", message)
    rebuilt_tree = _git_out(work.root, "rev-parse", "--verify",
                            f"{rebuilt}^{{tree}}")
    if rebuilt_tree != tree:
        raise RunError(
            f"refusing to publish {branch}: squashing the round history "
            f"onto {base_sha[:12]} produced a different tree "
            f"({rebuilt_tree[:12]} != the validated {tree[:12]})"
        )
    hardened_git(work.root, "update-ref", f"refs/heads/{branch}", rebuilt)
    hardened_git(work.root, "checkout", "-q", "--force", branch)
    return rebuilt


def _foreign_identities(work: RunDir, base_sha: str,
                        head_sha: str) -> "list[str]":
    """F-73 AC-2: every author/committer identity in base..head that is
    not the factory's, as ``"Name <email>"`` strings (deduped, capped).

    A log line that does not split into exactly four fields (a name
    carrying the separator byte) is foreign whole: the check fails
    closed toward repair, never toward publishing an identity it could
    not parse.
    """
    factory = f"{_IDENTITY_NAME} <{_IDENTITY_EMAIL}>"
    out = _git_out(work.root, "log", "--format=%an%x1f%ae%x1f%cn%x1f%ce",
                   f"{base_sha}..{head_sha}")
    foreign: list[str] = []
    for line in out.splitlines():
        fields = line.split("\x1f")
        found = ([line] if len(fields) != 4
                 else [f"{fields[0]} <{fields[1]}>",
                       f"{fields[2]} <{fields[3]}>"])
        for identity in found:
            if identity != factory and identity not in foreign:
                foreign.append(identity)
    return foreign[:8]


def _unsafe_workflow_triggers(repo: Path, base_sha: str) -> "list[str]":
    """R2-F1 guard 1: the base's unsafe workflow triggers, if any.

    ``[skip ci]`` only stops GitHub Actions ``push`` and
    ``pull_request`` workflows; ``pull_request_target`` and
    ``workflow_run`` run anyway (the first with secrets by design, the
    second off the default branch's files — an escalation PR's content
    never reaches it, but the trigger firing at all around a refused
    tree is exactly the neighbourhood the owner refused). Every
    ``.github/workflows/*.{yml,yaml}`` at ``base_sha`` is PARSED (a
    substring match is not enough): ``on`` arrives as a string, a list
    or a map, and YAML reads a bare ``on`` key as boolean True — all
    handled. An unparseable workflow file refuses (fail closed): an
    unreadable trigger set is not a safe one.

    Returns:
        The offending ``"<path>:<trigger>"`` strings (empty when the
        base is clear). A parse failure is reported as
        ``"<path>:unparseable"``.
    """
    offenders: list[str] = []
    try:
        listing = _git_out(repo, "ls-tree", "--name-only", "-r", base_sha,
                           _WORKFLOW_DIR)
    except Exception:  # noqa: BLE001 — no workflows readable: nothing to scan
        return []
    for rel in listing.splitlines():
        if not rel.endswith((".yml", ".yaml")):
            continue
        try:
            blob = _git_out(repo, "show", f"{base_sha}:{rel}")
        except Exception:  # noqa: BLE001 — unreadable at base: fail closed
            offenders.append(f"{rel}:unparseable")
            continue
        try:
            import yaml

            doc = yaml.safe_load(blob)
        except Exception:  # noqa: BLE001 — yaml.YAMLError and friends
            offenders.append(f"{rel}:unparseable")
            continue
        if doc is None:
            continue  # an empty workflow file triggers nothing
        if not isinstance(doc, dict):
            offenders.append(f"{rel}:unparseable")
            continue
        on = doc.get("on", doc.get(True))  # bare `on` reads as boolean True
        if on is None:
            continue
        if isinstance(on, str):
            triggers = [on]
        elif isinstance(on, list):
            triggers = [str(item) for item in on]
        elif isinstance(on, dict):
            triggers = [str(key) for key in on]
        else:
            offenders.append(f"{rel}:unparseable")
            continue
        for trigger in triggers:
            if trigger in _UNSAFE_WORKFLOW_TRIGGERS:
                offenders.append(f"{rel}:{trigger}")
    return offenders


def _close_superseded_escalation(queue: TaskQueue, task_id: str,
                                 old_links: dict, log: "ProgressLog | None",
                                 *, close_pr: "Callable[[str], None] | None" = None,
                                 run_id: str | None = None) -> None:
    """R1-F7: close a superseded escalation draft PR, best-effort.

    Every re-queue exit (an attempts reset, a scope re-approve, a
    credential confirmation, a fresh run after re-approval) leads to a
    new run whose PR overwrites ``links.pr``; without this, the old
    draft PR and its branch stay open on GitHub forever, one per park.
    Called with the task's links as they were BEFORE the new PR landed:
    if they name an escalation PR different from the new one, close it
    and record the close in the progress log. A close failure costs a
    stderr line — never the run (the owner closes strays by hand; the
    old PR holds no slot and is never re-validated).
    """
    old_url = (old_links or {}).get("pr")
    if not (old_links or {}).get("escalation_pr") or not old_url:
        return
    current = (queue.get(task_id).get("links") or {})
    if current.get("pr") == old_url:
        return  # not superseded (the caller snapshots before the write)
    try:
        (close_pr or gh_pr_close)(old_url)
    except Exception as exc:  # noqa: BLE001 — best-effort, never the run
        print(f"factory: {task_id} superseded escalation PR {old_url} "
              f"could not be closed ({type(exc).__name__}: {exc})",
              file=sys.stderr)
    if log is not None:
        _progress_best_effort(
            log, {"run_id": run_id or new_run_id(), "outcome": "note",
                  "note": f"superseded escalation draft PR {old_url} closed"},
            task_id,
        )


def _escalation_pr_body(task: dict, escalation: str, note: str, *,
                        reports_dir: Path, run_id: str,
                        pushed_tree: "str | None", secrets: "Sequence[str]" = (),
                        tail: int = _PR_OUTPUT_TAIL,
                        builtin_runs: "Sequence[Callable]") -> str:
    """The escalation draft PR's body (F-72 AC-3, rewritten F-117):
    the escalation and its note, the one-command answers THIS park can
    actually use, every report this run stored that says something
    (newest first, labelled by attempt and by whether it judged the
    pushed tree), and the L0/L1 summaries from the newest report that
    holds them. The body passes the SAME fences a validated body does
    (the caller runs :func:`check_pr_text` before any push); summaries
    rendered from the stored files cross the egress seam here —
    scrubbed of the run's secrets, compacted and fenced exactly as the
    in-memory path always did.

    F-117 AC-2: the accept line appears exactly when the park this body
    belongs to will satisfy ``escalation_accept_eligible`` — the same
    ``ACCEPT_RECOVERY_ESCALATIONS`` the recover command gates by, never
    a second list. Every other class gets the reject line and what
    reject does, and the CI-suppression sentence never promises an
    accept that would refuse. The answers and the reports list are
    static lines — they survive every ``tail`` step.
    """
    accept_class = escalation in ACCEPT_RECOVERY_ESCALATIONS
    task_id = task.get("id")
    # The note is capped for the BODY only (the attempt record keeps it
    # whole): a pathological note must never push the answers or the
    # reports list past GitHub's limit, where the caller's final hard
    # cut would drop them — the owner decides from those lines.
    if len(note) > _PR_NOTES_CAP:
        note = note[:_PR_NOTES_CAP] + (
            "\n\n[… note truncated here; "
            "the attempt record keeps it whole …]")
    reject_line = (
        f"- reject: `factory recover {task_id} --reject` — closes this "
        "PR, the task returns to draft and needs approval again; the "
        "branch stays on the remote")
    if accept_class:
        answers = [
            f"- accept: `factory recover {task_id} --accept --evidence "
            "\"<what you checked>\"` — re-runs the gates on this PR's "
            f"exact head with the `{escalation}` question waived",
            reject_line,
        ]
        release = (" — until `factory recover --accept`\n"
                   "re-validates the exact head and releases a clean "
                   "commit.")
    else:
        # A1 (round 2): the rule sentence is built from the SAME list
        # the recover gate reads — a class added to
        # ACCEPT_RECOVERY_ESCALATIONS appears here without a second
        # edit, never a hardcoded second list that silently lies.
        accepted = " and ".join(
            f"`{cls}`" for cls in sorted(ACCEPT_RECOVERY_ESCALATIONS))
        answers = [
            "- accept does not apply: `--accept` answers only "
            f"{accepted}; this PR escalated `{escalation}`",
            reject_line,
        ]
        release = (" and stays suppressed: `factory recover --accept`\n"
                   "does not answer this escalation class.")
    lines = [
        f"{ESCALATION_TITLE_PREFIX} {task_id}: {task.get('title', '')}",
        "",
        f"**Escalation:** `{escalation}`",
        "",
        note,
        "",
        "This draft PR holds the run's work for your judgement. It is NOT",
        "a validated factory PR: nothing here passed the gates as a PR,",
        "the sweep will not re-validate it or report it ready, and merging",
        "it by hand is yours alone. **CI is suppressed** — the pushed",
        f"commit carries `[skip ci]`{release}",
        "The one-command answers:",
        "",
        *answers,
        "",
        "## Stored reports",
        "",
    ]
    stored = _run_stored_reports(Path(reports_dir), run_id)
    # F-54: any registered layer's report counts as content — a stored
    # report from a run with extra layers never reads as empty.
    content = [(n, p, d) for n, p, d in stored
               if any(d.get(layer) is not None
                      for layer in gate_layer_names(builtin_runs))]
    empty = [(n, p, d) for n, p, d in stored
             if n not in {c[0] for c in content}]
    for attempt_no, path, data in empty:
        # F-117 AC-3: an empty report is never linked as "this
        # attempt" — it is named, once, with why it says nothing.
        # F-118 AC-3: the why quotes the report's own ``stopped``
        # entry when it has one (the seat or step that ended the
        # round), never a generic shrug.
        quote = " — its round ended before any gate result was stored"
        stopped = data.get("stopped") if isinstance(data, dict) else None
        if isinstance(stopped, dict):
            who = stopped.get("seat") or stopped.get("step") or "unknown"
            state = (f" ({stopped['status']})"
                     if stopped.get("status") else "")
            quote = (f" — {who}{state}: {stopped.get('reason', '?')}; "
                     "no gate ran")
        lines.append(
            f"- attempt {attempt_no} produced no report content{quote}: "
            f"`{path}`")
    for attempt_no, path, _data in content:
        lines.append(f"- attempt {attempt_no}: `{path}`")
    if not content:
        lines.append("- no report — no attempt of this run stored a "
                     "gate result")
    for layer, heading in (("L0", "## L0 summary"), ("L1", "## L1 summary")):
        source = next((c for c in content if c[2].get(layer) is not None),
                      None)
        if source is None:
            continue
        attempt_no, _path, data = source
        lines += ["", f"{heading} (attempt {attempt_no} — "
                  f"{_tree_label(data, pushed_tree)})", "", "```json",
                  json.dumps(_compact(scrub_session_value(
                      data.get(layer), secrets), tail),
                      indent=2, ensure_ascii=False), "```"]
    return "\n".join(lines) + "\n"


def _finish_unrecorded_publish(
    queue: TaskQueue, task_id: str, slice_: dict | None, *,
    result_class
):
    """Complete a publish whose PR opened but whose bookkeeping didn't land.

    The pass attempt, carrying the PR URL, is saved before the task's links
    and its ``in_review`` transition. If that second save failed, the task
    was re-queued with a PR already open. Its signature on disk: the slice's
    latest attempt is a ``pass`` with a ``pr`` that ``links.pr`` doesn't
    match. (A fix round after a rejected PR has ``links.pr`` equal to the
    attempt's, so it isn't caught here.)

    F-72 AC-3: the same crash window exists for an ESCALATION draft PR —
    the attempt (``escalated``, carrying ``pr``) and its links save together
    in ``finish``; a crash between that save and the ``needs_human``
    transition leaves the task re-queued with the PR open and unlinked. The
    same signature (last attempt's ``pr`` unmatched by ``links.pr``)
    completes the links and — because the transition may never have landed —
    moves the task to ``needs_human`` when it still reads ``in_progress``
    or ``ready`` (a later hand move to another status is left alone: the
    owner acted, and the factory does not undo that).

    Returns:
        A ``pr_opened`` result after moving the task to ``in_review``, a
        ``needs_human`` result for a completed escalation bookkeeping, or
        None when there is nothing to recover.
    """
    task = queue.get(task_id)
    slice_id = slice_["id"] if slice_ else task_id
    ours = [a for a in task.get("attempts") or [] if a.get("slice_id") == slice_id]
    if not ours:
        return None
    last = ours[-1]
    url = last.get("pr")
    if not url or (task.get("links") or {}).get("pr") == url:
        return None
    if last.get("outcome") == "pass":
        # F-92 R1-1: a validated pass PR is never an escalation draft — a
        # rejected task's closed escalation PR leaves the marker behind,
        # and kept here it would make the sweep skip the new PR.
        links = {k: v for k, v in (task.get("links") or {}).items()
                 if k != "escalation_pr"}
        task["links"] = {**links, "pr": url}
        queue.transition(task_id, "in_review")
        return result_class("pr_opened", task_id, pr=url)
    if last.get("outcome") == "escalated":
        links = {**(task.get("links") or {}), "pr": url,
                 "branch": (task.get("links") or {}).get("branch"),
                 "escalation_pr": True}
        task["links"] = {k: v for k, v in links.items() if v is not None}
        if task.get("status") in ("in_progress", "ready"):
            queue.transition(task_id, "needs_human")
        else:
            queue.save()
        return result_class("needs_human", task_id,
                         escalation=last.get("escalation"), pr=url)
    return None


def _pr_urls(queue: TaskQueue, statuses: tuple,
             *, skip_merged: bool = False) -> list[str]:
    """Every PR URL of tasks in ``statuses`` (unique, queue order).

    Resolution is lazy by design (round-3 finding 7): the sweep needs
    only ``in_review`` links (plus the recovery-eligible needs_human
    ones); the count's remaining links are resolved only once a task is
    actually picked, so idle ticks don't pay for a build-up of old
    links. ``skip_merged`` drops ``links.merged`` tasks (round-6
    finding 2): merged is terminal — stamped once by the sweep, never
    gh-polled or counted again — so a merged park adds no per-run call.
    F-72: an ESCALATION draft PR (``links.escalation_pr``) is never
    resolved, never counted against ``repo.concurrency`` and never
    re-validated — it holds no writer slot, or a parked task would idle
    the whole queue behind a PR nobody is allowed to act on.
    """
    urls: list[str] = []
    for task in queue.doc.get("tasks", []):
        if task.get("status") not in statuses:
            continue
        if skip_merged and _is_merged(task.get("links") or {}):
            continue
        links = task.get("links") or {}
        if links.get("escalation_pr"):
            continue
        url = links.get("pr")
        if url and url not in urls:
            urls.append(url)
    return urls


def _keep_work_pr(ctx, st,
                  escalation: str, note: str, *,
                  builtin_runs: "Sequence[Callable]") -> "tuple[str | None, str, str]":
    """_keep_work's push half: the identity repair, the squashed
    single-commit snapshot, the fences, the push and the draft PR —
    the part that can refuse (F-72 R2-1/R2-F1 guards, the fences,
    gh), each refusal replacing the class as _keep_work documents."""
    queue, task_id = st.queue, st.task_id
    live = queue.get(task_id)
    old_links = dict(live.get("links") or {})
    pushed_branch: str | None = None
    try:
        head = _git_out(st.work.root, "rev-parse", "--verify",
                        f"refs/heads/{st.branch}")
        # F-73 AC-2: the same identity rule on the escalation
        # push. The single-commit snapshot below already
        # re-attributes the whole range (parent-built under the
        # factory identity); this names what the round's history
        # carried, so the attempt record says it.
        foreign = _foreign_identities(st.work, st.base_sha, head)
        if foreign:
            st.trace.append({"type": "identity_repair",
                             "at": "escalation",
                             "foreign": [_esc(st, f) for f in foreign]})
            note = (note + " — foreign identities in the round's "
                    "history (" + "; ".join(_esc(st, f) for f in foreign)
                    + ") were re-attributed by the single-commit "
                    "snapshot (F-73)")
        # R1-F3 + R2-F1 part 2: the escalation PR pushes ONE
        # commit on the base (tree asserted equal) whose message
        # carries [skip ci] — no runner sees the content until
        # the owner's accept releases a clean commit (guard 2).
        # F-117 AC-2: the message follows the same rule the body
        # does — "until recover --accept" only for the classes
        # accept answers; every other class says accept does not
        # apply, so the commit log never promises a command that
        # would refuse.
        accept_class = escalation in ACCEPT_RECOVERY_ESCALATIONS
        head = _squash_round_history(
            st.work, st.branch, st.base_sha, head,
            f"{task_id}: escalation snapshot (CI suppressed "
            + ("until recover --accept" if accept_class
               else "; accept does not apply")
            + ") [skip ci]")
        # R2-1: an escalation PR never carries CI/runner config
        # — the base scan (guard 1) cannot see workflows the
        # BRANCH adds or edits, and [skip ci] does not suppress
        # pull_request_review on same-repo PRs (secrets-bearing).
        # Any diff base..squashed-head touching a path under
        # .github/ refuses the push, the offending paths named.
        gh_paths = sorted({
            path
            for change in diff_name_status(st.work.root, st.base_sha, head)
            for path in (change.path, change.old_path)
            if path and (path == ".github" or path.startswith(".github/"))
        })
        if gh_paths:
            st.kept_original["escalation"] = escalation
            return None, "publish_refused", (
                "the escalation PR was refused and nothing was "
                "pushed — the diff touches CI/runner config "
                f"({', '.join(gh_paths)}), which an escalation PR "
                "never carries (F-72 R2-1; [skip ci] does not "
                "suppress pull_request_review workflows); the "
                f"original escalation was {escalation}: {note}"
            )
        # R2-F1 guard 1: refuse where [skip ci] does not protect.
        unsafe = _unsafe_workflow_triggers(st.work.root, st.base_sha)
        if unsafe:
            st.kept_original["escalation"] = escalation
            return None, "publish_refused", (
                "the escalation PR was refused and nothing was "
                "pushed — the base's workflows trigger "
                f"{', '.join(unsafe)}, which [skip ci] does not "
                "suppress and which can run with secrets (F-72 "
                f"R2-F1 guard 1); the original escalation was "
                f"{escalation}: {note}"
            )
        pr_title = (f"{ESCALATION_TITLE_PREFIX} {task_id}: "
                    f"{live.get('title', '')}")
        pushed_tree = _git_out(
            st.work.root, "rev-parse", "--verify", f"{head}^{{tree}}")
        for tail in (_PR_OUTPUT_TAIL, 200, 0):
            body = _escalation_pr_body(
                live, escalation, note, reports_dir=st.reports_dir,
                run_id=st.work.run_id, pushed_tree=pushed_tree,
                secrets=(*st.egress_secrets,), tail=tail,
                builtin_runs=builtin_runs)
            if len(body) <= _PR_BODY_LIMIT:
                break
        else:
            body = body[:_PR_BODY_LIMIT - 200] + (
                "\n\n[… body truncated at GitHub's limit …]\n")
        check_pr_text(pr_title, body, secrets=(*st.egress_secrets,))
        check_push_content(st.work.root, st.base_sha, head,
                           secrets=(*st.egress_secrets,))
        push_branch(st.work.root, st.repo_cfg["remote"], st.branch, sha=head,
                    base_sha=st.base_sha, created=st.created, default_branch=st.default_branch)
        pushed_branch = st.branch
        url = ctx.open_pr(PullRequest(
            remote=st.repo_cfg["remote"], base=st.default_branch,
            head=st.branch, title=pr_title, body=body, draft=True,
            label=ESCALATION_PR_LABEL,
        ))
        # R1-F4: the links are durable the moment the PR exists —
        # anything failing after this records around them. A
        # superseded draft PR from an earlier park is closed
        # best-effort AFTER the new link lands (R1-F7).
        live = queue.get(task_id)
        live["links"] = {**(live.get("links") or {}), "pr": url,
                         "branch": st.branch, "escalation_pr": True}
        queue.save()
        _close_superseded_escalation(
            queue, task_id, old_links, st.log, run_id=st.work.run_id)
        return url, escalation, note
    except (PushRefused, PRBodyError) as exc:
        st.kept_original["escalation"] = escalation
        return None, "publish_refused", (
            f"the escalation PR was refused and nothing was pushed "
            f"({exc}); the original escalation was {escalation}: "
            f"{note}"
        )
    except PublishError as exc:
        st.kept_original["escalation"] = escalation
        if pushed_branch is not None:
            # F-92 AC-2: the branch IS on the remote — record it,
            # so the owner (and the redraft echo) can find the
            # work the failed PR would have carried. No PR link
            # is invented: the task holds none.
            live = queue.get(task_id)
            live["links"] = {**(live.get("links") or {}),
                             "branch": pushed_branch}
            queue.save()
        return None, "pr_create_failed", (
            f"the escalation PR could not be opened ({exc}); the "
            f"original escalation was {escalation}: {note}"
            + (f" — the work is on the pushed branch {pushed_branch}"
               if pushed_branch is not None else "")
        )


def _keep_wip(ctx, st, head: str) -> None:
    """F-79 AC-1: this round's change passed L0 and L1 on a task
    that holds its open PR — keep it LOCALLY before anything
    else can end the round (a failed review, an escalation, the
    peak window, quota, a crash). One parent-built commit on the
    pushed head, bundled under the factory root, then recorded
    on the task; never pushed. Keeping is best-effort: a failure
    is traced and the round goes on exactly as before."""
    live = st.queue.get(st.task_id)
    if (st.ci_pr_url is None or st.ci_pushed_sha is None
            or not holds_normal_pr(live)
            or (live.get("links") or {}).get("pushed_head")
            != st.ci_pushed_sha):
        return  # not a fix round on a PR the factory pushed
    try:
        sha = wipstore.preserve(
            st.work.root, factory_root=ctx.factory_root,
            project=st.project, task_id=st.task_id, run_id=st.work.run_id,
            head=head, parent=st.ci_pushed_sha, identity=_IDENTITY)
        st.queue.record_wip(st.task_id, sha=sha, parent=st.ci_pushed_sha,
                            run_id=st.work.run_id)
    except Exception as exc:  # noqa: BLE001 — never fails the round
        st.trace.append({"type": "wip_not_kept",
                         "reason": f"{type(exc).__name__}: {exc}"[:300]})
        return
    st.round_wip = sha
    st.trace.append({"type": "wip_kept", "sha": sha,
                     "parent": st.ci_pushed_sha})


def _publish_body(ctx, st) -> "tuple[str, str, list, bool]":
    """F-73 AC-2: nothing is published under another identity. Every
    author and committer in base..head is checked BEFORE any rebuild;
    a foreign identity (a session committed as someone else) rebuilds
    the branch as ONE commit on the base through F-72's squash, tree
    asserted equal — the run is NOT failed: the content was validated,
    only the attribution is corrected. The identities found are named
    in the attempt record, escaped. F-72 AC-1 integrity: a guarded
    change this run converted and a later round reverted must leave NO
    trace in the published history. Then the PR body through the
    egress seam and both fences."""
    foreign = _foreign_identities(
        st.work, st.base_sha, cast(str, st.head_sha))
    identity_repaired = bool(foreign)
    if foreign:
        st.trace.append({
            "type": "identity_repair", "at": "publish",
            "foreign": [_esc(st, f) for f in foreign],
        })
    if st.guard_retried or identity_repaired:
        st.head_sha = _squash_round_history(
            st.work, st.branch, st.base_sha, cast(str, st.head_sha),
            f"{st.task_id}: attempt {st.attempt_no}")
    st.task = st.queue.get(st.task_id)
    # F-43 (C-1): the PR body's session-text inputs
    # pass the egress seam BEFORE the body is built —
    # the implementer's notes and the whole validator
    # report (every L2 finding text, the verdict JSON)
    # — scrubbed first, THEN capped (redact-then-cap,
    # the F-27 invariant: a cap landing inside a
    # credential would leak its other half). The stored
    # reports are not touched: this is a projection for
    # the body. Scrubbed ONCE, before the shrink loop
    # (review round 1, finding 9): compaction only
    # shortens already-scrubbed text, so re-scrubbing
    # per tail walked and regex-scrubbed the whole
    # report up to three times for the same result.
    scrubbed_reports = {
        key: scrub_session_value(value, st.egress_secrets)
        for key, value in st.reports.items()
    }
    scrubbed_notes = scrub_session_text(
        st.impl.result or "", st.egress_secrets)[:_PR_NOTES_CAP]
    for tail in (_PR_OUTPUT_TAIL, 200, 0):  # shrink outputs to fit GitHub
        body = build_pr_body(
            st.task, st.profile, branch=st.branch, base_sha=st.base_sha,
            head_sha=cast(str, st.head_sha),
            changed_paths=st.changed,
            reports={k: _compact(v, tail)
                     for k, v in scrubbed_reports.items()},
            l1_report=st.l1,
            extra_flags=cast("Any", st.l0).risk_flags_added,
            implementer_notes=scrubbed_notes,
            attempt=st.attempt_no,
            # F-83 AC-1: the implementer's turns —
            # the number budget.max_turns bounds —
            # against the cap, never the all-seat
            # sum that misreported wo21's round.
            implementer_turns=_turns_by_seat(
                st.records).get("implementer"),
            # F-100 AC-4: the implementer's model,
            # from the parent's resolver record
            # (alias-expanded; the final reviewer's
            # joins when F-97 lands its seats).
            implementer_model=st.provider_record.get(
                "model"),
            verify_evidence=st.verify_evidence,
        )
        if len(body) <= _PR_BODY_LIMIT:
            break
    check_pr_body(body)  # no PR without every section
    # F-42 review finding 2: the attribution refusal
    # belongs BEFORE the push — raised after it, the
    # branch is already public and the task escalates
    # pr_create_failed with a stranded branch. Free
    # text only (fences skipped): quoted trailers in
    # the validator report are evidence, not
    # attribution. F-43 AC-2: the same call is the
    # literal-token fence — an independent second
    # check that assumes the seam above may have
    # failed, so the secrets travel with it.
    pr_title = f"{st.task_id}: {st.task.get('title', '')}"
    check_pr_text(pr_title, body, secrets=(*st.egress_secrets,))
    # F-62 AC-2: the PR-text fence covers the PR's
    # words; this fence covers the PR's CONTENT —
    # every diff line and commit message being
    # published, against every secret this run
    # holds, in the literal and simple encoded
    # forms. Same refusal type as check_pr_text, so
    # the same escalation path handles it.
    check_push_content(
        st.work.root, st.base_sha, cast(str, st.head_sha),
        secrets=(*st.egress_secrets,),
    )
    return body, pr_title, foreign, identity_repaired


def _publish_push(ctx, st, body: str, pr_title: str,
                  identity_repaired: bool) -> str:
    """The push and the PR: either the run's first (a new PR through
    the seam) or F-75's leased fast-forward update of the PR a CI fix
    round repairs, with the sweep's stale not-ready lines pruned and
    the body refreshed best-effort. Returns the PR url."""
    if st.ci_pr_url is None:
        push_branch(st.work.root, st.repo_cfg["remote"], st.branch,
                    sha=cast(str, st.head_sha), base_sha=st.base_sha,
                    created=st.created,
                    default_branch=st.default_branch)
        st.pushed = True
        url = ctx.open_pr(PullRequest(
            remote=st.repo_cfg["remote"], base=st.default_branch,
            head=st.branch, title=pr_title, body=body,
        ))
        st.opened = True
        return url
    # F-75 AC-2: the CI fix round's publish
    # UPDATES the branch the run's PR sits on —
    # no new PR, links.pr unchanged. A
    # fast-forward only: the validated head must
    # descend from the last pushed SHA. The two
    # exceptions re-root the branch on the base
    # by design — F-72's integrity squash (a
    # guarded change this run converted and a
    # later round reverted) and F-73's identity
    # repair (a foreign-authored commit in the
    # range) — so the ancestry requirement cannot
    # hold there — the LEASE carries the whole
    # guard in both (the remote ref must still
    # equal exactly the last pushed SHA; any
    # concurrent push or a force-push under the
    # wait refuses instead of overwriting).
    # Never a bare --force.
    if (not (st.guard_retried or identity_repaired) and (
            st.ci_pushed_sha is None or not _is_ancestor(
                st.work.root, st.ci_pushed_sha,
                cast(str, st.head_sha)))):
        raise PushRefused(
            f"refusing to update {st.branch}: the "
            f"validated head {cast(str, st.head_sha)[:12]} "
            "is not a fast-forward of the pushed "
            "commit — a CI fix round must build on "
            "the pushed head"
        )
    push_branch(st.work.root, st.repo_cfg["remote"], st.branch,
                sha=cast(str, st.head_sha), base_sha=st.base_sha,
                created=st.created,
                default_branch=st.default_branch,
                lease_sha=st.ci_pushed_sha)
    st.pushed = True
    url = st.ci_pr_url
    # F-83 AC-4: the head this push replaced is
    # gone — the sweep's not-ready lines about
    # THAT head (its CI read of the old head,
    # taken before this round started) are no
    # longer true and must never print beside
    # the new head's publish. The run's own
    # lines (this settle, the ci findings) and
    # the NEXT sweep speak for the new head;
    # lines about PRs this run never touched
    # stay, whatever they say.
    if ctx.not_ready is not None:
        prefix = f"{url}: "
        stale_lines = [line for line in ctx.not_ready
                       if line.startswith(prefix)]
        if stale_lines:
            ctx.not_ready[:] = [
                line for line in ctx.not_ready
                if not line.startswith(prefix)]
            st.trace.append({
                "type": "not_ready_dropped",
                "pr": url,
                "dropped": len(stale_lines),
                "reason": "the run replaced the "
                          "head the line read",
            })
    # F-82 AC-1: a CI fix round's update REFRESHES
    # the PR body to this round's — the findings
    # section, the evidence, the head it names.
    # The leased push above is the substance; a
    # failed edit is traced and the publish goes
    # on (the old body stays, naming the round
    # before — never a park over a display
    # refresh while CI runs on the new head).
    try:
        gh_pr_edit(url, body)
    except PublishError as exc:
        st.trace.append({
            "type": "pr_body_refresh_failed",
            "pr": url,
            "reason": str(exc)[:300],
        })
    return url


def _publish_record(ctx, st, url: str,
                    foreign, identity_repaired: bool, *,
                    builtin_runs: "Sequence[Callable]") -> None:
    """The pass attempt, the durable links, the in_review transition,
    the superseded-escalation close, the F-82 follow-up draft and the
    kept-work discard — the bookkeeping that must land before the CI
    wait can crash the run."""
    attempt = attempt_record(
        ctx, st, st.attempt_no, st.started, "pass", st.records, st.path,
        pr=url,
        sentinels=list(cast("Any", st.l0).sentinel_results),
        review_drops=_review_drops(st.l2),
        review_rerates=_review_rerates(st.l2),
        final_review=st.final_field,
        note=(
            "published under the factory "
            "identity: the round's history "
            "carried foreign author/committer "
            "identities ("
            + "; ".join(_esc(st, f) for f in foreign)
            + "); the branch was rebuilt as one "
            "commit on the base, the validated "
            "tree unchanged (F-73)"
        ) if identity_repaired else None, builtin_runs=builtin_runs)
    findings = st.findings
    st.queue.append_attempt(st.task_id, attempt)
    st.last_reason = attempt.get("reason")
    # A passed round's findings were accepted as non-blocking:
    # recording their keys would poison a later fix round
    # after a rejected PR (only failed reviews seed).
    _progress_best_effort(
        st.log,
        {"run_id": st.work.run_id, "attempt": st.attempt_no,
         "outcome": "pass", "pr": url, "findings": findings},
        st.task_id,
    )
    st.task = st.queue.get(st.task_id)
    old_links = dict(st.task.get("links") or {})
    # the validated PR is a normal factory PR: any
    # escalation marker from an earlier park clears
    # (the sweep must re-validate and report it).
    # R1-B1: pushed_head records the head THIS run
    # pushed (the open push or F-75's leased update)
    # — the one SHA the sweep's CI fix round may
    # later build on. The sweep's own stamps never
    # write it; a crash before this save leaves it
    # absent and the fix round refuses (fail closed).
    new_links = {**old_links, "pr": url, "branch": st.branch,
                 "pushed_head": cast(str, st.head_sha)}
    new_links.pop("escalation_pr", None)
    # F-79: the kept work is published (it is in
    # this very range) — the record goes with the
    # same save, the files right after.
    new_links.pop("wip", None)
    st.round_wip = None
    st.task["links"] = new_links
    if st.ci_pr_url is None:
        st.queue.transition(st.task_id, "in_review")
        # R1-F7: a validated PR supersedes any
        # escalation draft PR the task still holds
        # from an earlier park (the recover exits
        # keep the links) — close it, best-effort,
        # once the new state is durable.
        _close_superseded_escalation(
            st.queue, st.task_id, old_links, st.log,
            run_id=st.work.run_id)
    else:
        # the fix round's task was moved back to
        # in_progress for the round (below); its
        # publish returns it to in_review. The links
        # rewrite above is a no-op (same pr/branch)
        # but re-saves the queue atomically.
        st.queue.transition(st.task_id, "in_review")
    # F-82 AC-2: the publish's follow-up draft — the
    # round's still-open findings as ONE draft task,
    # written (or replaced/removed/kept) through the
    # dedicated state-layer writer. After the
    # transitions above: the publish is durable, so
    # this is best-effort (see the helper).
    st.followup_out = _record_publish_followup(
        st.queue, st.task_id, st.l2, st.profile, st.log, st.trace.append,
        st.egress_secrets, st.work.run_id,
        repo=st.work.root, base_ref=st.base_sha,
        carried_siblings=list(st.sibling_pool.values()),
        # Round 5: re-rule every pool entry against
        # the FINAL diff — a sibling whose file a
        # later round edited is stale, not carried.
        # work.root, not the gate clone: by publish
        # time the publish path itself has run git
        # in clean.root and its diff can refuse —
        # the run clone holds the same two refs in a
        # quiet state (the same repo the push
        # leaves from).
        outside_diff=outside_diff(
            st.work.root, st.base_sha,
            cast(str, st.head_sha)))
    wipstore.discard(ctx.factory_root, st.project, st.task_id)


def _publish_ci_wait(ctx, st, url: str,
                     *, transitions: RunTransitions,
                     builtin_runs: "Sequence[Callable]"):
    """F-75 AC-1/AC-2: CI is part of done. The bookkeeping above is
    durable (attempt, links, in_review): a crash from here leaves the
    sweep owning the PR — it re-validates and CI-gates the ready line
    (AC-3). Now wait for the checks on the EXACT pushed SHA.
    ``ci_wait_min=0`` keeps the pre-F-75 behaviour: no CI read in the
    publish path at all. Returns ``None`` when a red CI starts the
    fix round (the caller continues the round loop), else the run's
    terminal result."""
    st.ci_pr_url = url
    st.ci_pushed_sha = cast(str, st.head_sha)
    ci_note: "str | None" = None
    if ctx.config.ci_wait_min > 0:
        remaining_wall = (
            st.budget["wall_clock_min"] * 60.0
            - st.session_seconds)
        settled = ci_settle(
            st.repo_cfg["remote"], cast(str, st.head_sha),
            ci_state=ctx.ci_state, actions=CIActions(),
            window_sec=min(
                ctx.config.ci_wait_min * 60.0,
                max(0.0, remaining_wall)),
            clock=ci_clock, sleep=ci_sleep,
            rerun_heads=st.ci_rerun_heads,
            sink=st.trace.append)
        # the wait is parent-measured wall time: it
        # counts against the budget and never turns.
        st.session_seconds += settled.elapsed_sec
        st.trace.append({
            "type": "ci_settled", "sha": st.head_sha,
            "outcome": settled.outcome,
            "detail": settled.detail[:400],
            "polls": settled.polls,
        })
        if settled.outcome == "red":
            ci_store = (st.reports_dir /
                        f"{st.work.run_id}-a{st.attempt_no}-ci.json")
            # The stored report crosses the egress
            # seam too (the F-27 invariant — the
            # sentinel precedent redacts output
            # before any record, not only before
            # prompts): every string in it is
            # scrubbed of this run's secrets,
            # structure kept.
            ci_store.write_text(
                json.dumps(
                    scrub_session_value(
                        settled.report, st.egress_secrets),
                    indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8")
            ci_fix_findings = _ci_finding_lines(
                settled, st.egress_secrets)
            if settled.partial:
                # R1-F1: the window ended with sibling
                # checks still running — the findings
                # must say their logs are missing, not
                # present an empty tail as the whole
                # story.
                ci_fix_findings.append(
                    f"- {settled.partial} check(s) were "
                    "still running when the wait window "
                    "ended — their logs are missing from "
                    "this report; re-run them on GitHub "
                    "if their failures matter.")
            names = ", ".join(
                _esc(st, f.name) for f in settled.failing
            ) or "unknown checks"
            remaining_min = (
                st.budget["wall_clock_min"]
                - st.session_seconds / 60.0)
            if st.attempt_no + 1 > st.max_attempts:
                why = (f"the attempt budget is spent "
                       f"({st.attempt_no} of {st.max_attempts})")
            elif _impl_window_refusal(
                    st.round_no + 1, remaining_min,
                    st.budget["wall_clock_min"]) is not None:
                # F-117 AC-1: the SAME rule the round
                # loop refuses by — a window the loop
                # would refuse (nothing beyond the
                # reserve, or — the fix round's case —
                # under the fix-round floor) is never
                # promised here.
                why = ("the remaining wall clock cannot "
                       "fund another round")
            elif in_peak_window(ctx.now(),
                                ctx.config.peak_window):
                why = "the peak window stops the fix round"
            else:
                why = None
            if why is not None:
                # Exhausted: the PR is the owner's —
                # converted to draft, kept open, its
                # failing checks and the stored log
                # tails named in the note.
                note = (
                    f"the PR's CI is red on "
                    f"{cast(str, st.head_sha)[:12]} and no "
                    f"fix round can run ({why}); failing "
                    f"checks: {names}; the capped "
                    f"failing-log tails are stored at "
                    f"{ci_store}"
                    + (f"; {settled.partial} check(s) were "
                       "still running when the window "
                       "ended — their logs may be missing"
                       if settled.partial else "")
                )
                try:
                    gh_pr_draft(url)
                except PublishError as exc:
                    note += (f" (converting the PR to a "
                             f"draft failed: {exc})")
                else:
                    note += ("; the PR was converted to "
                             "a draft and stays open")
                attempt = attempt_record(
                    ctx, st, st.attempt_no, st.started, "escalated", [],
                    ci_store, builtin_runs=builtin_runs,
                    escalation="ci_failed", note=note,
                    pr=url)
                transitions.finish(ctx, st, attempt, "needs_human", st.findings,
                       finding_keys=st.round_keys)
                return transitions.result(
                    st, "needs_human", st.task_id,
                    escalation="ci_failed", pr=url,
                    reports=st.reports,
                    followup=st.followup_out)
            # The fix round: same clone (the branch
            # holds the pushed head), same branch,
            # same PR. The task hops back to
            # in_progress — the fix-round edge — so
            # every later abort/escalation path
            # behaves exactly as any round's, and
            # the round counts against the budget.
            st.queue.transition(st.task_id, "in_progress")
            st.used += 1
            st.prev_findings = None  # the round passed validation
            st.ci_fix_findings = ci_fix_findings
            return None
        st.ci_fix_findings = None
        ci_note = settled.note
    return transitions.result(st, "pr_opened", st.task_id, pr=url,
                   reports=st.reports, note=ci_note,
                   followup=st.followup_out)
