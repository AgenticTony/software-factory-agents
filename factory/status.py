"""``factory status`` — the daily summary and outcome metrics (F-11).

One read-only markdown page per project:

* the queue: done, in review, needs you (with escalation reasons),
  awaiting owner;
* the quota used this week (tokens spent by this factory's attempts —
  a spend figure, not a success measure);
* the week's sandbox-bypass attempts denied (F-42): Bash calls the
  sessions made with ``dangerouslyDisableSandbox`` and the PreToolUse
  hook refused — a security signal over the same week window;
* the week's sandbox escapees (F-47): processes that escaped a sandboxed
  command's process group and were force-closed by the drain, counted
  from the ``sandbox_escapee`` events in the project's run traces;
* the week's vents by category, read through the F-27
  :func:`factory.vent.weeks_vents` seam (no second implementation);
* the outcome measures only (RESEARCH-SOFTWARE-FACTORY §9): interventions
  per task, review rounds per attempt, tokens per merged PR, time from
  approval to merge, and the share of merged PRs later reverted. Lines of
  code and PR counts are deliberately absent — output metrics lie
  (RESEARCH-SOFTWARE-FACTORY §6), so this page reports none.

The measures, computed from the queue's ``attempts`` (the append-only
record the orchestrator writes):

* **interventions per task** — attempts that ended ``escalated`` (a human
  had to step in), divided by the number of tasks that have at least one
  attempt.
* **review rounds per attempt** — the sum of the attempts' ``rounds``
  divided by the number of attempts.
* **tokens per merged PR** — input + output tokens over all attempts of
  merged tasks, divided by the number of merged tasks (``links.merged``
  equals ``links.pr``; orchestrator-stamped, F-26).
* **time from approval to merge** — per merged task, ``approved_at`` to
  the time of its merge commit on the default branch (a squash merge's
  ``<title> (#N)`` or a merge commit's ``Merge pull request #N from ...``
  subject); reported as the median.
* **merged PRs later reverted** — of the merged PRs whose merge commit
  was found, the share named by a revert commit's
  ``This reverts commit <sha>`` body on the default branch (the canonical
  ``git revert`` message, for either merge style). Merged PRs with no
  merge commit found are not counted as unreverted: when none is found
  the share is unknown, and a partial gap is said on the page.

Everything here reads; nothing writes.
"""

from __future__ import annotations

import json
import re
import statistics
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from factory.config import (
    CONFIG_FILE,
    ConfigError,
    FactoryConfig,
    load_config,
)
from factory.egress import escape_approval_text, strip_control_sequences
from factory.runs import project_component
from factory.sentinels import redact_credentials
from factory.state import _is_merged, park_label, unmet_dependencies
from factory.vent import VENT_CATEGORIES, weeks_vents

WEEK_DAYS = 7


class StatusError(Exception):
    """A status input could not be read (e.g. the git history)."""


# A GitHub PR url's number: .../pull/7, .../pull-requests/7, or a
# gitlab-style .../-/merge_requests/7 (the same idea).
_PR_NUMBER = re.compile(r"/(?:pull|pull-requests|merge_requests)/(\d+)")
# A merge names its PR: a squash merge's "<title> (#7)" subject or a
# merge commit's "Merge pull request #7 from ..." subject. The number
# varies, so the patterns are compiled per lookup in _merge_commit_for.
# The canonical git revert body names the commit it reverts — the PR's
# squash commit or its merge commit (``git revert -m 1`` keeps the line).
_REVERTS = "This reverts commit "


def _parse_time(text: Any) -> datetime | None:
    """Parse an ISO stamp, assuming UTC when the string carries no zone."""
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def is_merged(task: dict) -> bool:
    """Whether the task's PR is the one GitHub reported merged (F-26).

    ``links.merged`` holds the merged PR's URL and is terminal for that
    PR only, so the stamp is the URL equality, never a flag.
    """
    return _is_merged(task.get("links") or {})  # F-93: the one definition


def pr_number(url: str) -> str | None:
    """The PR number in a PR url, or None when the url names no number."""
    match = _PR_NUMBER.search(url)
    return match.group(1) if match else None


def _git_out(repo: Path | str, *args: str) -> str | None:
    """A git query's stdout, stripped; None when git refuses it."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, check=True,
        )
    except (subprocess.CalledProcessError, OSError):
        return None
    return proc.stdout.strip()


def _default_branch_refs(repo: Path | str) -> list[str]:
    """The refs that hold the repo's default branch, never other branches.

    The default branch is the one ``origin/HEAD`` names (``git clone``
    sets it), else a local ``main`` or ``master``. Both its local branch
    and its ``origin/`` tracking ref are read — the caller may sit on a
    feature branch with no local default branch (an orchestrator clone),
    or on a checkout whose local default is ahead of the remote. With no
    default branch found, ``HEAD`` is the only honest choice left.

    Stashes, unmerged branches (GitHub's ``revert-N``) and backport
    branches are deliberately excluded: a stash subject ends in the
    stashed commit's ``(#N)`` and a revert that never landed is no revert.
    """
    name: str | None = None
    origin_head = _git_out(
        repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"
    )
    if origin_head and origin_head.startswith("origin/"):
        name = origin_head.removeprefix("origin/")
    else:
        for candidate in ("main", "master"):
            if _git_out(repo, "rev-parse", "-q", "--verify",
                        f"refs/heads/{candidate}^{{commit}}") is not None:
                name = candidate
                break
    if name is None:
        return ["HEAD"]
    refs = [
        ref for ref in (f"refs/heads/{name}", f"refs/remotes/origin/{name}")
        if _git_out(repo, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}")
        is not None
    ]
    return refs or ["HEAD"]


def git_commits(repo: Path | str) -> list[dict[str, str]]:
    """The default branch's commit history as ``{sha, subject, body, at}``.

    Read-only. ``at`` is the committer date in ISO-8601 — the time a
    merge (or its revert) actually landed on the branch. The history is
    the default branch's (:func:`_default_branch_refs`), not the checked
    out one: the caller may sit on a feature branch (the orchestrator's
    clones always do) while the merges live on the default branch — and
    not every ref either, since a stash or an unmerged revert branch
    would date merges wrongly and count reverts that never landed.

    Raises:
        StatusError: ``repo`` is not a git repository (or has no commits,
            or git is missing) — the merge measures degrade to a note on
            the page instead of guessing.
    """
    refs = _default_branch_refs(repo)
    try:
        proc = subprocess.run(
            [
                "git", "-C", str(repo), "log", *refs,
                "--pretty=format:%H%x1f%s%x1f%b%x1f%cI%x1e", "--",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        raise StatusError(f"cannot read git history in {repo}: {exc}") from exc
    commits: list[dict[str, str]] = []
    for record in proc.stdout.split("\x1e"):
        record = record.removeprefix("\n")
        if not record.strip():
            continue
        parts = record.split("\x1f")
        if len(parts) < 4 or not parts[0]:
            continue
        commits.append(
            {"sha": parts[0], "subject": parts[1], "body": parts[2], "at": parts[3]}
        )
    return commits


def _merge_commit_for(
    commits: list[dict[str, str]], number: str
) -> dict[str, str] | None:
    """The newest commit whose subject names the PR (in ``commits``,
    which :func:`git_commits` limits to the default branch).

    Both GitHub merge styles: a squash merge ends its subject with
    ``(#N)``; a merge commit reads ``Merge pull request #N from ...``.
    Repos that merge with merge commits (the JobFinderOS pilot does)
    must date merges and detect reverts exactly like squash-merged ones.
    """
    squash = re.compile(rf"\(#{re.escape(number)}\)\s*$")
    merge_commit = re.compile(rf"^Merge pull request #{re.escape(number)} from ")
    for commit in commits:
        if squash.search(commit["subject"]) or merge_commit.match(
            commit["subject"]
        ):
            return commit
    return None


def _is_reverted(commits: list[dict[str, str]], merge_sha: str) -> bool:
    """Whether some commit's body names ``merge_sha`` as the reverted one."""
    return any(_REVERTS + merge_sha in commit["body"] for commit in commits)


def _tokens(attempts: list[dict]) -> int:
    """Input + output tokens over attempts; missing fields count zero."""
    return sum(
        (attempt.get("input_tokens") or 0) + (attempt.get("output_tokens") or 0)
        for attempt in attempts
    )


def _bypass_denials(attempt: dict) -> int:
    """One attempt's sandbox-bypass denial count; malformed counts zero
    (the queue is schema-validated, so a non-int here is a hand edit —
    shown as absent, never crashed on)."""
    value = attempt.get("sandbox_bypass_denials")
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def _egress_denials(attempt: dict) -> int:
    """One attempt's egress-denial count (F-84: refused WebSearch calls
    and undeclared installs); malformed counts zero, same rule."""
    value = attempt.get("egress_denials")
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def compute_metrics(
    queue: dict,
    *,
    commits: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """The outcome measures (RESEARCH-SOFTWARE-FACTORY §9) from ``attempts``.

    Args:
        queue: The parsed, validated queue document.
        commits: Optional commit history (:func:`git_commits` shape) used
            both to date merges (squash ``(#N)`` and merge-commit
            ``Merge pull request #N`` subjects) and to detect reverts.
            None means no history was read; an empty list means history
            was read and holds nothing.

    Returns:
        A dict with, per the module docstring: ``interventions_per_task``,
        ``review_rounds_per_attempt``, ``tokens_per_merged_pr``,
        ``approval_to_merge_days`` (median), ``approval_to_merge_detail``
        (per-task ``(id, days)``), ``revert_share`` (over the merges
        whose commit was found; None when none was, or with no history)
        plus ``reverted`` / ``merged`` counts and ``merges_unresolved``
        (merged tasks with no merge commit found; None with no history),
        the raw ``interventions`` / ``attempted_tasks``
        / ``attempts`` / ``rounds`` counts, ``merges_undated`` (merged
        tasks whose merge time could not be established) and
        ``merges_anomalous`` (a merge stamp older than the approval —
        a wrong subject match or a hand-edited stamp, never missing
        history). Measures with no data are None, never invented.
    """
    tasks = queue.get("tasks") or []
    attempts = [a for task in tasks for a in task.get("attempts") or []]
    attempted_tasks = [task for task in tasks if task.get("attempts")]
    interventions = [a for a in attempts if a.get("outcome") == "escalated"]
    rounds = sum(a.get("rounds") or 0 for a in attempts)
    merged = [task for task in tasks if is_merged(task)]

    durations: list[tuple[str, float]] = []
    undated = 0
    anomalous = 0
    merge_shas: list[str] = []
    for task in merged:
        url = (task.get("links") or {}).get("pr") or ""
        number = pr_number(url)
        commit = _merge_commit_for(commits, number) if commits and number else None
        if commit is not None:
            merge_shas.append(commit["sha"])
        approved = _parse_time(task.get("approved_at"))
        merged_at = _parse_time((commit or {}).get("at"))
        if approved is None or merged_at is None:
            undated += 1
            continue
        if merged_at < approved:
            anomalous += 1
            continue
        durations.append((task.get("id", "?"), (merged_at - approved).total_seconds() / 86400))

    reverted = sum(1 for sha in merge_shas if _is_reverted(commits or [], sha))
    # The share is over the merges actually checked: a merged PR whose
    # merge commit was never found is unknown, not "not reverted".
    unresolved = len(merged) - len(merge_shas) if commits is not None else None
    return {
        "interventions_per_task": (
            len(interventions) / len(attempted_tasks) if attempted_tasks else None
        ),
        "review_rounds_per_attempt": rounds / len(attempts) if attempts else None,
        "tokens_per_merged_pr": (
            round(sum(_tokens(t.get("attempts") or []) for t in merged) / len(merged))
            if merged
            else None
        ),
        "approval_to_merge_days": (
            statistics.median(days for _, days in durations) if durations else None
        ),
        "approval_to_merge_detail": durations,
        "revert_share": reverted / len(merge_shas) if merge_shas else None,
        "reverted": reverted,
        "merged": len(merged),
        "merges_unresolved": unresolved,
        "interventions": len(interventions),
        "attempted_tasks": len(attempted_tasks),
        "attempts": len(attempts),
        "rounds": rounds,
        "merges_undated": undated,
        "merges_anomalous": anomalous,
    }


def _week_escapees(
    factory_root: Path | str, project: str, horizon: datetime,
    notes: list[str],
) -> tuple[int, list[str]]:
    """Count the project's ``sandbox_escapee`` trace events since
    ``horizon`` (F-47, I-9) and name the runs they came from.

    Only a top-level ``type`` counts — a session's forwarded ``tool_call``
    cannot carry one (the forwarder passes ``tool_call`` only), and a
    nested field never matches. A malformed line or an unparsable stamp
    is skipped, and an unreadable trace file is named in the notes —
    the gap stays visible, like the vents seam's. The project is a
    validated slug (F-62 AC-3): this glob is a read, and an
    unvalidated component turns it into a cross-project /
    arbitrary-directory trace read."""
    directory = Path(factory_root) / "trace" / project_component(project)
    count = 0
    runs: list[str] = []
    unreadable: list[str] = []
    try:
        files = sorted(directory.glob("*.jsonl"))
    except OSError:
        files = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            unreadable.append(f"{path.name} ({exc.strerror or exc})")
            continue
        if "sandbox_escapee" not in text:
            continue
        for line in text.splitlines():
            if "sandbox_escapee" not in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("type") != "sandbox_escapee":
                continue
            stamp = _parse_time(event.get("ts"))
            if stamp is None or stamp < horizon:
                continue
            count += 1
            run_id = str(event.get("run_id") or path.stem)
            if run_id not in runs:
                runs.append(run_id)
    if unreadable:
        notes.append(
            f"{len(unreadable)} trace file(s) unreadable, escapee count may be "
            "low: " + "; ".join(unreadable)
        )
    return count, runs


def _escalation_of(task: dict) -> tuple[str | None, str | None]:
    """The task's escalation reason and note: the most recent attempt
    that carries one (the orchestrator appends the escalation to the
    attempt that produced it). F-92 AC-2: the reason reads both classes
    — ``pr_create_failed (from scope_change_needed)`` — when keeping the
    work replaced the one the run escalated on."""
    for attempt in reversed(task.get("attempts") or []):
        if attempt.get("escalation"):
            return park_label(attempt), attempt.get("note")
    return None, None


# F-92 AC-2: the parked attempt's note in `factory status <task>` — the
# owner's next step lives there. Session-derived text: every control and
# bidi character is made VISIBLE (escape_approval_text, the approval
# prompts' rule) and the note is capped like the PR body's session text.
PARKED_NOTE_CAP = 2000


def parked_note(note: str | None) -> str:
    """The note as the status page shows it: escaped, then capped."""
    shown = escape_approval_text(str(note or ""))
    if len(shown) > PARKED_NOTE_CAP:
        shown = (shown[:PARKED_NOTE_CAP]
                 + f" […{len(shown) - PARKED_NOTE_CAP} more characters]")
    return shown


# F-118 AC-2: what a pre-F-118 attempt's reason renders as — the page
# never shows a blank where a reason belongs.
REASON_NOT_RECORDED = "not recorded (before F-118)"


def attempt_reason(attempt: dict) -> "str | None":
    """One attempt's reason for the pages and the CLI lines (F-118
    AC-2): the recorded ``reason`` for a non-pass attempt, the honest
    marker for one recorded before the field existed, and ``None`` for
    a pass attempt (nothing failed, nothing to say)."""
    if not isinstance(attempt, dict) or attempt.get("outcome") == "pass":
        return None
    reason = attempt.get("reason")
    if isinstance(reason, str) and reason.strip():
        return reason
    return REASON_NOT_RECORDED


def newest_attempt_reason(task: dict) -> "str | None":
    """The task's NEWEST attempt's reason (F-118 AC-2, R2-A3): the
    newest attempt ONLY — a task whose last attempt passed shows no
    reason (an older failure's reason must never speak for a task that
    has since passed), and a task whose newest attempt failed shows
    that attempt's reason. ``None`` when the newest attempt passed or
    no attempt exists."""
    attempts = task.get("attempts") or []
    if not attempts:
        return None
    return attempt_reason(attempts[-1])


def needs_human_tasks(queue: dict) -> list[dict[str, Any]]:
    """Every ``needs_human`` task with its escalation reason."""
    out: list[dict[str, Any]] = []
    for task in queue.get("tasks") or []:
        if task.get("status") != "needs_human":
            continue
        escalation, note = _escalation_of(task)
        out.append(
            {
                "id": task.get("id", "?"),
                "title": task.get("title", ""),
                "escalation": escalation,
                "note": note,
            }
        )
    return out


def _fmt_days(days: float) -> str:
    return f"{days:.2f}".rstrip("0").rstrip(".") + "d"


def _render_metrics(metrics: dict[str, Any], notes: list[str]) -> list[str]:
    """The five outcome-measure bullets — and nothing else."""
    lines = ["## Metrics", ""]
    lines.append("Outcome measures only (RESEARCH-SOFTWARE-FACTORY §9) —")
    lines.append("no output-volume counters, which Goodhart turns into the goal (§6).")
    lines.append("")

    if metrics["interventions_per_task"] is None:
        lines.append("- interventions per task: no attempts yet")
    else:
        lines.append(
            f"- interventions per task: {metrics['interventions_per_task']:.2f} "
            f"({metrics['interventions']} escalated attempts across "
            f"{metrics['attempted_tasks']} attempted tasks)"
        )

    if metrics["review_rounds_per_attempt"] is None:
        lines.append("- review rounds per attempt: no attempts yet")
    else:
        lines.append(
            "- review rounds per attempt: "
            f"{metrics['review_rounds_per_attempt']:.2f} "
            f"({metrics['rounds']} review rounds across {metrics['attempts']} attempts)"
        )

    if metrics["tokens_per_merged_pr"] is None:
        lines.append("- tokens per merged PR: no merged PRs yet")
    else:
        lines.append(
            f"- tokens per merged PR: {metrics['tokens_per_merged_pr']:,} "
            f"({metrics['merged']} merged PRs)"
        )

    if metrics["merged"] == 0:
        lines.append("- time from approval to merge: no merged PRs yet")
    elif metrics["approval_to_merge_days"] is None:
        lines.append("- time from approval to merge: no merge times recorded")
    else:
        detail = "; ".join(
            f"{tid} {_fmt_days(days)}"
            for tid, days in metrics["approval_to_merge_detail"]
        )
        lines.append(
            "- time from approval to merge: median "
            f"{_fmt_days(metrics['approval_to_merge_days'])} ({detail})"
        )
    if metrics["merges_undated"]:
        notes.append(
            f"{metrics['merges_undated']} merged PR(s) without a merge time "
            "(no git history for the repo, no '(#N)' or 'Merge pull "
            "request #N' commit on its default branch, or no approved_at)"
        )
    if metrics["merges_anomalous"]:
        notes.append(
            f"{metrics['merges_anomalous']} merged PR(s) stamped before "
            "approval (wrong subject match or hand-edited stamp — not "
            "missing history)"
        )

    if metrics["merged"] == 0:
        lines.append("- merged PRs later reverted: no merged PRs yet")
    elif metrics["merges_unresolved"] is None:
        lines.append(
            "- merged PRs later reverted: needs the repo's git history"
        )
    elif metrics["revert_share"] is None:
        lines.append(
            "- merged PRs later reverted: unknown — no merge commit found "
            f"for any of the {metrics['merged']} merged PRs"
        )
    elif metrics["merges_unresolved"]:
        checked = metrics["merged"] - metrics["merges_unresolved"]
        lines.append(
            f"- merged PRs later reverted: {metrics['reverted']} of "
            f"{checked} checked ({metrics['revert_share']:.0%}); "
            f"{metrics['merges_unresolved']} merged PR(s) with no merge "
            "commit found, not counted"
        )
    else:
        lines.append(
            f"- merged PRs later reverted: {metrics['reverted']} of "
            f"{metrics['merged']} ({metrics['revert_share']:.0%})"
        )
    return lines


# F-59 AC-4: the four usage fields the attempt records carry (validated
# at the record boundary; an unknown count is None here, never 0).
_USAGE_FIELDS = ("input", "cache_read", "cache_write", "output")


def _fmt_millions(count: int | None) -> str:
    """One usage count as human tokens: 1.2M / 890k / unknown."""
    if count is None:
        return "unknown"
    if count >= 1_000_000:
        value = count / 1_000_000
        return f"{value:.2f}M" if value < 10 else f"{value:.1f}M"
    if count >= 10_000:
        return f"{round(count / 1_000)}k"
    return f"{count:,}"


def _provider_rows(queue: dict) -> "list[tuple[tuple[str, str], dict]]":
    """Aggregate (kind, model) usage over every attempt that carries an
    F-59 provider record, in first-seen order. R1-5: an attempt with the
    per-(kind, model) breakdown contributes each row of it (the records'
    own parent-stamped providers); an attempt with only the primary
    provider contributes there. Attempts without any provider record
    (before F-59, or stub-runner rounds) count once as ``legacy``.

    R1-6: a column with ANY unknown count renders unknown — collected
    values per column, never a partial sum presented as the total."""
    rows: "dict[tuple[str, str], dict]" = {}
    legacy = 0

    def bucket(kind: str, model: str) -> dict:
        key = (kind, model)
        if key not in rows:
            rows[key] = {name: [] for name in _USAGE_FIELDS}
        return rows[key]

    def add(kind: str, model: str, usage: dict) -> None:
        cells = bucket(kind, model)
        for name in _USAGE_FIELDS:
            value = usage.get(name)
            if isinstance(value, bool) or not isinstance(value, int):
                value = None
            if value is not None and value < 0:
                value = None
            cells[name].append(value)

    for task in queue.get("tasks") or []:
        for attempt in task.get("attempts") or []:
            breakdown = attempt.get("provider_usage")
            primary = attempt.get("provider")
            if isinstance(breakdown, list) and breakdown:
                for row in breakdown:
                    if not isinstance(row, dict) or not row.get("kind"):
                        continue
                    add(str(row["kind"]), str(row.get("model") or "?"),
                        row.get("usage") or {})
            elif isinstance(primary, dict) and primary.get("kind"):
                add(str(primary["kind"]),
                    str(primary.get("model") or "?"),
                    attempt.get("token_usage") or {})
            else:
                legacy += 1
    if legacy:
        rows[("legacy", "(attempts before F-59)")] = {
            "attempts": legacy, **{name: [None] for name in _USAGE_FIELDS}}
    return list(rows.items())


def _column(values: "list | None") -> "int | None":
    """One column's total: None (unknown) when ANY collected value is
    unknown (R1-6 — never a partial sum), else the sum."""
    values = values or []
    if any(value is None for value in values):
        return None
    return sum(values)


def _estimate_cost(rates: "dict[str, float] | None",
                   row: dict) -> "str":
    """The estimated cost of one provider row from its per-million
    rates; ``n/a`` when any part is unknown or unpriced — never $0.00."""
    if rates is None:
        return "n/a"
    total = 0.0
    for name in _USAGE_FIELDS:
        value = _column(row.get(name) or [])
        if value is None:
            return "n/a"
        total += (value / 1_000_000) * rates[name]
    return f"${total:.2f}"


def _import_session_rows(
    factory_root: "Path | str | None", project: str,
) -> "tuple[list[dict], list[str]]":
    """The import session records under ``<factory-root>/import/`` (F-67
    AC-2), filtered to this project: one row per record (the sessions
    the importer and its repairs ran). Malformed files degrade to a
    note — status is read-only and never crashes on them."""
    if factory_root is None:
        return [], []
    directory = Path(factory_root) / "import"
    if not directory.is_dir():
        return [], []
    rows: list[dict] = []
    notes: list[str] = []
    for path in sorted(directory.glob("*.record.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            notes.append(f"{path.name}: unreadable import record, skipped")
            continue
        if not isinstance(data, dict) or data.get("project") != project:
            continue
        rows.append(data)
    return rows, notes


def _render_import_sessions(
    factory_root: "Path | str | None", project: str,
    config: "FactoryConfig | None",
) -> "list[str]":
    """The F-67 AC-2 import-session table under the Providers section:
    kind, model, usage and an estimated cost under the same price rule
    as the attempts above — one row per recorded session, unknown counts
    rendered unknown, never a partial sum and never 0."""
    rows, notes = _import_session_rows(factory_root, project)
    lines: list[str] = []
    if not rows and not notes:
        return lines
    lines += ["", "Import sessions (import/ records):", ""]
    if not rows:
        lines.append("- none recorded")
    else:
        lines.append("| session | provider | model | in | cache read | "
                     "cache write | out | est. cost |")
        lines.append("|---|---|---|---|---|---|---|---|")
        prices = (config.prices if config is not None else {}) or {}
        for row in rows:
            provider = row.get("provider")
            provider = provider if isinstance(provider, dict) else {}
            kind = str(provider.get("kind") or "unknown")
            model = str(row.get("model") or "unknown")
            usage = row.get("usage")
            usage = usage if isinstance(usage, dict) else {}
            cells = {
                name: [usage.get(name)] for name in _USAGE_FIELDS
            }

            def cell(name: str, _cells=cells) -> str:
                value = _column(_cells.get(name))
                return _fmt_millions(value)

            rates = prices.get(kind, {}).get(model)
            lines.append(
                f"| {row.get('run_id', '?')} ({row.get('outcome', '?')}) "
                f"| {kind} | {model} "
                f"| {cell('input')} | {cell('cache_read')} "
                f"| {cell('cache_write')} | {cell('output')} "
                f"| {_estimate_cost(rates, cells)} |")
    lines.append("Import sessions are the importer seat's own records; "
                 "unknown counts stay unknown, never 0.")
    lines.extend(f"- {note}" for note in notes)
    return lines


def _render_providers(
    queue: dict,
    config: "FactoryConfig | None",
    *,
    factory_root: "Path | str | None" = None,
    project: str = "",
) -> "list[str]":
    """The F-59 AC-4 provider section: per kind+model token totals and
    an estimated cost from the owner-maintained price table. A missing
    price is n/a; an invalid usage count is unknown — neither is 0.
    F-67 appends the import sessions' own rows (one per recorded
    importer/repair session)."""
    rows = _provider_rows(queue)
    lines = ["## Providers", ""]
    if not rows:
        lines.append("- no provider records yet (no attempts recorded)")
        lines.extend(_render_import_sessions(factory_root, project, config))
        return lines
    lines.append("| provider | model | in | cache read | cache write | out | est. cost |")
    lines.append("|---|---|---|---|---|---|---|")
    prices = (config.prices if config is not None else {}) or {}
    for (kind, model), row in rows:
        if kind == "legacy":
            lines.append(f"| (no provider record) | — | {row.get('attempts')} "
                         "attempts before F-59 | | | | n/a |")
            continue
        rates = prices.get(kind, {}).get(model)
        lines.append(
            f"| {kind} | {model} "
            f"| {_fmt_millions(_column(row.get('input'))) } "
            f"| {_fmt_millions(_column(row.get('cache_read')))} "
            f"| {_fmt_millions(_column(row.get('cache_write')))} "
            f"| {_fmt_millions(_column(row.get('output')))} "
            f"| {_estimate_cost(rates, row)} |")
    lines.append("")
    lines.append("Estimates from the owner-maintained price table "
                 "(config.yaml `models.prices`; the top-level `prices` "
                 "block still loads for one release); a missing price "
                 "shows n/a.")
    lines.extend(_render_import_sessions(factory_root, project, config))
    return lines


def dependency_line(task: dict, tasks: list) -> str:
    """One task's dependencies, each with why it is met or open (F-93).

    Met-or-open is :func:`factory.state.unmet_dependencies`'s verdict —
    the picker's one rule; this only words it. A dependency met by merge
    (its target merged, not ``done``) says so: ``DEP: merged #175, not
    verified live`` — merged is not deployed, F-14 owns live truth. An
    open one names what it waits on: its status, an unmerged PR or
    slice, cross-repo, or an id not in this queue.
    """
    by_id = {t.get("id"): t for t in tasks}
    unmet = unmet_dependencies(task, tasks)
    parts: list[str] = []
    for dep in task.get("depends_on") or []:
        target = by_id.get(dep) if isinstance(dep, str) else None
        links = (target or {}).get("links") or {}
        pr = links.get("pr")
        number = f"#{pr_number(pr) or pr}" if pr else ""
        if dep not in unmet:
            if (target or {}).get("status") == "done":
                parts.append(f"{dep}: done")
            else:
                parts.append(f"{dep}: merged {number}, not verified live")
            continue
        if not isinstance(dep, str) or ":" in dep:
            parts.append(f"{dep}: open (cross-repo, mark met by hand)")
            continue
        if target is None:
            parts.append(f"{dep}: open (not in this queue)")
            continue
        why = [str(target.get("status", "?"))]
        if pr:
            why.append(f"merged {number}" if _is_merged(links)
                       else f"PR {number} not merged")
        slices = [s for s in target.get("slices") or []
                  if s.get("status") != "merged"]
        if slices:
            why.append(f"{len(slices)} slice(s) not merged")
        parts.append(f"{dep}: open ({', '.join(why)})")
    return "; ".join(parts)


def _render_model_stack(profile: "dict | None", config, queue: dict) -> list[str]:
    """The F-100 AC-4 model-stack section: the project's stack, the
    resolved model per role (through the ONE resolver, against the same
    config the page renders), and the recorded requested-vs-reported
    model mismatches off the attempts — a mismatch is a fact (providers
    rename models), never a refusal. None profile (the caller could not
    load one) renders nothing: this section never crashes the page."""
    if not profile or config is None:
        return []

    lines = ["## Model stack", ""]
    stack = (profile.get("model_stack")
             or ("(from the recorded restriction)" if profile.get(
                 "model_restrictions") else "standard"))
    lines.append(f"Stack: `{stack}`")
    lines.append("")
    lines.append("| role | provider | model |")
    lines.append("|---|---|---|")
    for role, spec in _resolved_roles(profile, config):
        lines.append(f"| {role} | {spec.kind} | {spec.model} |")
    mismatches: list[str] = []
    for task in queue.get("tasks") or []:
        for attempt in task.get("attempts") or []:
            provider = attempt.get("provider") or {}
            requested = provider.get("model")
            if not requested:
                continue
            reported = None
            for token in str(attempt.get("model") or "").split():
                seat, _, model = token.partition("=")
                if seat == "implementer":
                    reported = model
            if reported and reported != requested:
                mismatches.append(
                    f"{task.get('id', '?')}/{attempt.get('run_id', '?')}: "
                    f"requested `{requested}`, the API reported "
                    f"`{reported}` (mismatch recorded, not refused)")
    if mismatches:
        lines.append("")
        lines += [f"- {m}" for m in mismatches]
    return lines


def _resolved_roles(profile: dict, config):
    """Every registry role this project's seats resolve, with its spec —
    the resolver's own order, failures skipped (the run refuses them
    elsewhere; the status page renders what resolves)."""
    from factory.models import MODEL_ROLES, resolve_role

    for role in MODEL_ROLES:
        try:
            yield role, resolve_role(profile, config, role)
        except Exception:
            continue


def render_status(
    queue: dict,
    *,
    project: str,
    factory_root: Path | str,
    now: datetime | None = None,
    repo: Path | str | None = None,
    config: "FactoryConfig | None" = None,
    profile: "dict | None" = None,
) -> str:
    """Render the status page for one project.

    Args:
        queue: The parsed, validated queue document.
        project: The project name (vents are read per project).
        factory_root: The factory root holding ``progress/`` (vents) and
            ``trace/`` (sandbox escapees, F-47).
        now: The clock for the week windows; defaults to UTC now.
        repo: The project repo, for merge times and revert detection;
            unreadable history degrades to a note, never a crash.
        config: The factory config (F-59). None loads it from
            ``<factory_root>/config.yaml``; a caller that already holds
            one passes it through.
        profile: The loaded project profile (F-100 AC-4). None skips the
            model-stack section (a page for an unreadable profile still
            renders everything else).

    Returns:
        The markdown page. Read-only: nothing under ``factory_root`` or
        ``repo`` is touched.
    """
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    horizon = moment - timedelta(days=WEEK_DAYS)
    tasks = queue.get("tasks") or []

    lines = [
        f"# factory status — {project} — {moment:%Y-%m-%d %H:%M %Z}",
        "",
    ]

    # -- Queue ------------------------------------------------------------
    by_status: dict[str, list[dict]] = {}
    for task in tasks:
        by_status.setdefault(task.get("status", "?"), []).append(task)
    lines.append("## Queue")
    lines.append("")
    for status, label in (
        ("done", "done"),
        ("in_review", "in review"),
        ("needs_human", "needs you"),
        ("awaiting_owner", "awaiting owner"),
    ):
        group = by_status.pop(status, [])
        if not group:
            continue
        if status == "needs_human":
            lines.append(f"- needs you ({len(group)}):")
            for task in group:
                escalation, note = _escalation_of(task)
                reason = escalation or "no escalation recorded"
                suffix = f": {note}" if note else ""
                # F-118 AC-2: the newest attempt's reason rides the
                # parked line — the one-line why, where the owner
                # already looks.
                attempt_why = newest_attempt_reason(task)
                if attempt_why:
                    suffix = f"{suffix} — {attempt_why}".rstrip()
                lines.append(f"  - {task.get('id', '?')} — {reason}{suffix}")
        elif status == "awaiting_owner":
            lines.append(f"- awaiting owner ({len(group)}):")
            for task in group:
                steps = task.get("owner_steps") or []
                open_steps = [s for s in steps if not s.get("done")]
                if not steps:
                    lines.append(
                        f"  - {task.get('id', '?')} — no owner steps recorded"
                    )
                elif open_steps:
                    names = "; ".join(f'"{s.get("text", "?")}"' for s in open_steps)
                    lines.append(
                        f"  - {task.get('id', '?')} — "
                        f"{len(open_steps)} of {len(steps)} owner steps open: {names}"
                    )
                else:
                    # Every step done and still awaiting_owner: the closing
                    # transition has not run (or was refused). Saying "no
                    # steps" would be a false statement hiding a stuck task.
                    lines.append(
                        f"  - {task.get('id', '?')} — all owner steps done "
                        "(still awaiting the done transition)"
                    )
        else:
            ids = ", ".join(t.get("id", "?") for t in group)
            lines.append(f"- {label} ({len(group)}): {ids}")
    for status in sorted(by_status):
        group = by_status[status]
        ids = ", ".join(t.get("id", "?") for t in group)
        lines.append(f"- {status} ({len(group)}): {ids}")

    # -- Dependencies (F-93 AC-3) -------------------------------------------
    waiting = [t for t in tasks
               if t.get("depends_on") and t.get("status") != "done"]
    if waiting:
        lines += ["", "## Dependencies", ""]
        for task in waiting:
            lines.append(f"- {task.get('id', '?')} ({task.get('status', '?')}): "
                         + dependency_line(task, tasks))

    # -- Quota used this week ---------------------------------------------
    notes: list[str] = []
    week_attempts = []
    unparsable = 0
    for task in tasks:
        for attempt in task.get("attempts") or []:
            started = _parse_time(attempt.get("started"))
            if started is None:
                # Keep the gap visible (the vents seam's posture): a
                # malformed stamp must not hide spend from the owner.
                unparsable += 1
            elif started >= horizon:
                week_attempts.append(attempt)
    if unparsable:
        notes.append(
            f"{unparsable} attempt(s) without a parsable started stamp, "
            "excluded from the week's quota"
        )
    lines += ["", "## Quota used this week", ""]
    lines.append(
        f"{_tokens(week_attempts):,} tokens across {len(week_attempts)} attempt(s) "
        f"in the trailing {WEEK_DAYS} days (spend, not a success measure)"
    )
    # F-42 AC-5: the week's sandbox-bypass attempts, off the same week
    # window as the quota — repeated attempts to leave the sandbox are a
    # security signal the owner reads next to the spend they rode on, not
    # an outcome measure (a high count is never "productivity").
    bypass = sum(_bypass_denials(a) for a in week_attempts)
    lines += ["", "## Sandbox bypass attempts this week", ""]
    lines.append(
        f"{bypass} Bash call(s) setting dangerouslyDisableSandbox, denied by "
        "the seats' PreToolUse hook (each lands in the run's trace; the "
        "sandbox is not negotiable)"
    )
    # F-84 AC-3: the same week window, the egress-policy refusals —
    # WebSearch calls and undeclared install commands the hooks denied.
    # Read beside the bypass count: repeated refusals mean a contract
    # missing its dependencies, not a misbehaving seat.
    egress = sum(_egress_denials(a) for a in week_attempts)
    lines += ["", "## Egress denials this week", ""]
    lines.append(
        f"{egress} WebSearch call(s) and undeclared package install(s), "
        "refused by the seats' egress hooks (each lands in the run's "
        "trace; installs come from the lock, search is not a session "
        "tool)"
    )

    # F-47 (I-9): processes that escaped a sandboxed command's process
    # group and were force-closed by the drain — read from the run traces
    # (the store the callers write ``sandbox_escapee`` events to; no second
    # store). Same week window; per project, with the run ids, because
    # each one is a process that may still hold the seat token.
    escapees, escapee_runs = _week_escapees(factory_root, project, horizon,
                                            notes)
    lines += ["", "## Sandbox escapees this week", ""]
    lines.append(
        f"{escapees} force-closed sandbox escapee(s) — a process that left "
        "its command's process group and outlived the kill, holding the "
        "seat token while it lives (consider rotating it)"
        + (f": {', '.join(escapee_runs)}" if escapee_runs else "")
    )

    # -- The week's vents (through the F-27 seam) --------------------------
    unreadable: list[str] = []
    grouped = weeks_vents(factory_root, project, now=moment, unreadable=unreadable)
    lines += ["", "## The week's vents", ""]
    for category in VENT_CATEGORIES:
        vents = grouped.get(category, [])
        lines.append(f"- {category}: {len(vents)}")
        for vent in vents:
            lines.append(
                f"  - [{vent.get('task_id', '?')}/{vent.get('seat', '?')}, "
                f"turn {vent.get('turn', 0)}] {vent.get('text', '')}"
            )
    if unreadable:
        notes.append(
            f"{len(unreadable)} progress log(s) unreadable, skipped: "
            + "; ".join(unreadable)
        )

    # -- Metrics -----------------------------------------------------------
    commits: list[dict[str, str]] | None = None
    if repo is not None:
        try:
            commits = git_commits(repo)
        except StatusError as exc:
            notes.append(str(exc))
    metrics = compute_metrics(queue, commits=commits)
    lines += [""] + _render_metrics(metrics, notes)
    # -- Providers (F-59 AC-4) -------------------------------------------
    if config is None:
        try:
            config = load_config(Path(factory_root) / CONFIG_FILE)
        except ConfigError as exc:
            notes.append(f"factory config unreadable, no cost estimates: {exc}")
            config = None
    lines += [""] + _render_providers(
        queue, config, factory_root=factory_root, project=project)
    lines += [""] + _render_model_stack(profile, config, queue)
    if notes:
        lines += ["", "## Notes", ""]
        lines += [f"- {note}" for note in notes]
    lines.append("")
    # F-43 (m-16): the rendered page is what the owner's terminal (and the
    # dashboard) executes as well as reads — strip at this, the one render
    # seam, not at write: the progress log keeps what was stored. Vents
    # were already seam-scrubbed at the flush; this covers anything else
    # that reaches the page.
    return strip_control_sequences("\n".join(lines))


def render_task_status(
    queue: dict, task_id: str, *, project: str
) -> str:
    """``factory status <task>`` (F-83): one task's honest numbers.

    Every ``attempt_resets`` marker gets a header line with its evidence
    (F-107): the budget counts only post-reset attempts, so the marker
    is what says why the attempt numbering restarted and who granted it.

    Per attempt: the implementer's turns against the budget cap (the
    number ``max_turns`` bounds — F-83 AC-1), the per-seat turn spread
    (``turns_by_seat``), the validated token columns and the cost total
    (AC-2). Then one task total, column by column, under the R1-6 rule:
    any unknown count keeps the total unknown, never a partial sum.
    Attempts recorded before F-83 have no ``turns_by_seat`` and their
    ``turns`` summed every seat — the row says so instead of presenting
    the all-seat sum as the implementer's.

    Args:
        queue: The parsed, validated queue document.
        task_id: The task to render.
        project: The project name (page header).

    Raises:
        KeyError: No task with that id in the queue.

    Returns:
        The markdown page. Read-only.
    """
    task = next(
        (t for t in queue.get("tasks") or [] if t.get("id") == task_id), None
    )
    if task is None:
        raise KeyError(f"no task {task_id!r} in this queue")
    budget = task.get("budget") or {}
    cap = budget.get("max_turns")
    cap_text = str(cap) if isinstance(cap, int) else "?"
    lines = [
        f"# factory status — {project} — task {task_id}",
        "",
        f"- title: {task.get('title', '')}",
        f"- status: {task.get('status', '?')}",
        f"- budget: {budget.get('max_attempts', '?')} attempts / "
        f"{cap_text} turns / {budget.get('wall_clock_min', '?')} min",
    ]
    if task.get("depends_on"):
        lines.append("- depends on: "
                     + dependency_line(task, queue.get("tasks") or []))
    links = task.get("links") or {}
    if links.get("pr"):
        lines.append(f"- PR: {links['pr']}")
    elif links.get("branch"):
        lines.append(f"- pushed branch (no PR): {links['branch']}")
    if task.get("status") == "needs_human":
        reason, note = _escalation_of(task)
        lines.append(f"- parked: {reason or 'no escalation recorded'}")
        if note:
            lines.append(f"- parked note: {parked_note(note)}")
    # F-107: every budget reset, with its evidence — the budget counts
    # only post-reset attempts (the table shows them all), so the
    # marker is what says why the numbering restarted.
    for marker in task.get("attempt_resets") or []:
        slice_id = marker.get("slice_id")
        slice_note = (f" [{slice_id}]"
                      if slice_id and slice_id != task_id else "")
        lines.append(
            f"- attempt reset{slice_note} at {marker.get('at', '?')} by "
            f"{marker.get('done_by', '?')} (budget counts attempts after "
            f"{marker.get('prior_attempts', '?')}): "
            f"{marker.get('evidence', '')}"
        )

    def turns_cell(attempt: dict) -> str:
        turns = attempt.get("turns")
        if not isinstance(turns, int) or isinstance(turns, bool):
            turns_text = "?"
        else:
            turns_text = str(turns)
        cell = f"{turns_text} of {cap_text}"
        if "turns_by_seat" not in attempt and turns:
            cell += " (pre-F-83: all seats)"
        return cell

    def usage_cell(usage: dict | None, name: str) -> str:
        if not isinstance(usage, dict):
            return "—"
        return _fmt_millions(usage.get(name))

    def cost_cell(attempt: dict) -> str:
        if "cost_usd" not in attempt:
            return "—"  # not recorded: no session ran, or pre-F-83
        cost = attempt.get("cost_usd")
        if cost is None or isinstance(cost, bool) \
                or not isinstance(cost, (int, float)):
            return "unknown"  # recorded unknown, never a partial sum
        # F-118 AC-4: an estimated part marks the number — the owner
        # must never read an estimate as a reported cost.
        suffix = " est." if attempt.get("cost_estimated") else ""
        return f"${cost:.2f}{suffix}"

    attempts = task.get("attempts") or []
    lines += ["", "## Attempts", ""]
    if not attempts:
        lines.append("- none recorded")
    else:
        lines.append(
            "| run | outcome | impl turns | seats (turns) "
            "| in | cache read | out | cost |"
        )
        lines.append("|---|---|---|---|---|---|---|---|")
        row_reasons: list[str] = []  # F-118: reasons under their rows
        for attempt in attempts:
            outcome = str(attempt.get("outcome", "?"))
            if attempt.get("escalation"):
                outcome += f" ({park_label(attempt)})"
            # F-86 AC-3: the attempt's mechanical-gate repair — which
            # commands triggered it and the turns it spent (already
            # counted in the turns columns) shown on the attempt line.
            repair = attempt.get("lint_repair")
            if isinstance(repair, dict):
                commands = ", ".join(
                    str(c) for c in repair.get("commands") or []) or "?"
                outcome += (f" · lint repair ({commands}, "
                            f"{repair.get('turns', '?')} turns, "
                            f"{repair.get('outcome', '?')})")
            by_seat = attempt.get("turns_by_seat")
            seats = ", ".join(f"{seat} {turns}" for seat, turns in
                              (by_seat or {}).items()) or "—"
            lines.append(
                f"| {attempt.get('run_id', '?')} | {outcome} "
                f"| {turns_cell(attempt)} | {seats} "
                f"| {usage_cell(attempt.get('token_usage'), 'input')} "
                f"| {usage_cell(attempt.get('token_usage'), 'cache_read')} "
                f"| {usage_cell(attempt.get('token_usage'), 'output')} "
                f"| {cost_cell(attempt)} |"
            )
            # F-118 AC-2: each non-pass attempt's reason under its row —
            # a markdown table cannot hold a second line, so the reason
            # rides the list directly under the table, keyed by the
            # run id the row names. A pass attempt has none (its row
            # says pass); a pre-F-118 attempt renders the marker.
            row_reason = attempt_reason(attempt)
            if row_reason is not None:
                row_reasons.append(
                    f"- {attempt.get('run_id', '?')}: reason: {row_reason}")
        if row_reasons:
            lines += ["", *row_reasons]

    # -- Task total (R1-6: unknown poisons, never a partial sum) --------
    columns: dict[str, list] = {name: [] for name in _USAGE_FIELDS}
    costs: list = []
    cost_poisoned = False
    cost_estimated = False
    for attempt in attempts:
        usage = attempt.get("token_usage")
        if isinstance(usage, dict):
            for name in _USAGE_FIELDS:
                columns[name].append(usage.get(name))
        if "cost_usd" in attempt:
            cost = attempt.get("cost_usd")
            if cost is None or isinstance(cost, bool) \
                    or not isinstance(cost, (int, float)):
                cost_poisoned = True  # recorded unknown poisons the total
            else:
                costs.append(cost)
                if attempt.get("cost_estimated"):
                    cost_estimated = True  # F-118: an estimated part marks it
    lines += ["", "## Task total", ""]
    if not attempts:
        lines.append("- no attempts recorded")
    else:
        parts = [
            f"{len(attempts)} attempt(s)"
            + (f", {sum(1 for a in attempts if a.get('outcome') == 'escalated')}"
               " escalated" if any(a.get("outcome") == "escalated"
                                   for a in attempts) else ""),
        ]
        for name in ("input", "output"):
            parts.append(f"{name} {_fmt_millions(_column(columns[name]))}")
        if cost_poisoned:
            parts.append("cost unknown")
        elif costs:
            # F-118 AC-4: an estimated part makes the total estimated.
            parts.append(f"cost ${sum(costs):.2f}"
                         + (" (est.)" if cost_estimated else ""))
        else:
            parts.append("cost —")
        lines.append("- " + "; ".join(parts))
        lines.append(
            "- unknown counts keep a total unknown, never a partial sum; "
            "attempts without a usage block (no session ran) contribute "
            "nothing"
        )
    lines.append("")
    # F-43 (m-16): the rendered page is terminal-executed as well as
    # read — strip at the render seam, like the project page.
    return strip_control_sequences("\n".join(lines))


# ----------------------------------------------------- F-126: the gates report --
#
# ``factory gates report``: what the registry's OBSERVING rules would have
# refused, beside what then happened to that work, and the enforce-mode
# refusals the owner later overrode. Everything here reads — the queue,
# the stored reports its attempt records link (through the lifecycle's one
# guarded reader), the approval ledger's waivers and git's merge and
# revert commits — and nothing writes or needs the network. Each outcome
# is a recorded fact; whatever could not be read is said as unknown,
# never guessed.

#: What then happened to work an observing rule would have refused, as the
#: report names it: the contract's five outcomes, in the order shown.
WOULD_REFUSE_OUTCOMES = (
    "merged", "fixed in a later round", "waived at merge", "reverted", "still open")

#: A stored reason is text a session wrote (a diff line): shown on one
#: line, capped.
WOULD_REFUSE_REASON_CAP = 200

#: How a short sha is shown.
_SHA_SHOWN = 12


def _would_refuse_shown(text: Any, cap: int = WOULD_REFUSE_REASON_CAP) -> str:
    """A stored reason as the page shows it: credential shapes redacted,
    every control character made visible, then capped — redact and escape
    first, so the cap can neither leak half a credential nor split an
    escape."""
    shown = escape_approval_text(redact_credentials(str(text or "")))
    if len(shown) > cap:
        shown = shown[:cap] + f" […{len(shown) - cap} more characters]"
    return shown


def _report_findings(report: dict) -> "list[tuple[str, dict]]":
    """Every finding of a stored report, with the key it sits under (a
    built-in layer, a registered layer, the delta review)."""
    return [
        (key, finding)
        for key, block in report.items()
        if isinstance(block, dict) and isinstance(block.get("findings"), list)
        for finding in block["findings"] if isinstance(finding, dict)
    ]


def _observed_silently_later(report: dict, rule_id: str,
                             layer: Any) -> bool:
    """Whether ``report`` — a LATER one of the same task — shows the rule
    ran and stood quiet: the layer its record names ran, and the rule is
    in neither that report's would-refuse records nor its findings.

    False when that layer did not run (the implementer died, a round
    stopped before it), when the rule refused again, and when the record
    names no layer (a rule that refuses outside the layers: no report
    proves it ran)."""
    if not isinstance(layer, str) or not isinstance(report.get(layer), dict):
        return False
    if any(isinstance(record, dict) and record.get("rule") == rule_id
           for record in report.get("would_refuse") or []):
        return False
    return not any(key == layer and finding.get("id") == rule_id
                   for key, finding in _report_findings(report))


def _names_attempt_report(attempt: dict) -> bool:
    """Whether an attempt's ``validator_report`` names the attempt's OWN
    report — ``<run_id>-aN.json``, the only file the lifecycle's guarded
    reader follows (:func:`factory.lifecycle.read_validator_report`).
    Read off the name alone: no path a queue names is looked at here."""
    named = attempt.get("validator_report")
    run_id = attempt.get("run_id")
    return (isinstance(named, str) and isinstance(run_id, str)
            and Path(named).name.startswith(f"{run_id}-a"))


def _head_tree(repo: "Path | str | None", sha: Any) -> "str | None":
    """The tree of ``sha`` in ``repo``, or None when it cannot be read."""
    if repo is None or not isinstance(sha, str) \
            or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        return None
    return _git_out(repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}")


def gates_report(queue: dict, *, factory_root: "Path | str",
                 repo: "Path | str | None" = None,
                 profile: "dict | None" = None) -> dict[str, Any]:
    """What the observing rules would have refused, and what then happened
    (F-126 AC-3).

    Per rule — every registered one, and any other a stored record names
    (records outlive their rule) — its would-refuse entries, each beside
    one outcome:

    * ``reverted`` — the task merged and a commit on the default branch
      reverts its merge commit (it outranks the merge outcomes: a
      merged-then-reverted change reads reverted);
    * ``fixed in a later round`` — a later stored report of the task ran
      the rule's layer and the rule was silent in it;
    * ``waived at merge`` — the task merged, and the ledger holds an
      owner waiver for the entry's head (the accepted sha or the released
      one);
    * ``merged`` — the task merged with the observation standing, no
      waiver on that head;
    * ``still open`` — none of the above: the work is not merged.

    A record flagged ``error`` (the rule's scan raised) is no would-refuse:
    it reads ``did not run``. A rule that names no layer (one that refuses
    outside the layers) can never read ``fixed in a later round`` — no
    report proves it ran again — so its merged rows say so
    (``later_status`` unknown) instead of implying the observation stood.

    ``overridden`` lists, per rule, the tasks whose work MERGED with an
    enforce refusal standing — the rule's id in a stored report's
    findings, and either the merged PR's last stored report still carries
    it, or the merged head's tree is a tree the rule refused. A refusal
    whose work never merged is no override.

    Args:
        queue: The parsed, validated queue document.
        factory_root: Where ``reports/`` and ``approvals/`` live.
        repo: The project's checkout, for merge commits, reverts and the
            merged head's tree. ``None`` (or unreadable): merged stands
            by the queue's own links, and a revert is unknown.
        profile: The loaded profile, for each rule's mode. ``None``: the
            modes are unknown.

    Returns:
        ``{"project", "rules": [...], "notes": [...]}``; a rule is
        ``{"id", "registered", "mode", "description", "entries", "counts",
        "did_not_run", "overridden"}`` in id order. An entry carries the
        task, the run, the attempt, the head, the reason, its place and
        the outcome (plus ``revert_status`` / ``waiver_status`` when they
        could not be read). A note names every read that failed.
    """
    from factory import gatemodes
    from factory.approvals import ApprovalLedger, ApprovalLedgerError
    from factory.lifecycle import read_validator_report
    from factory.runs import ProjectSlugError

    project = str(queue.get("project") or "unknown")
    notes: list[str] = []
    commits: "list[dict[str, str]] | None" = None
    if repo is None:
        notes.append("no repository to read merge commits from — whether a "
                     "merged task was reverted is unknown (pass --repo)")
    else:
        try:
            commits = git_commits(repo)
        except StatusError as exc:
            notes.append(f"{exc} — whether a merged task was reverted "
                         "is unknown")
    waivers: "list[dict] | None" = None
    try:
        waivers = [
            entry for entry in ApprovalLedger.for_project(
                factory_root, project).entries()
            if entry.get("kind") == "escalation_waiver"
        ]
    except (ApprovalLedgerError, ProjectSlugError) as exc:
        notes.append(f"the approval ledger refused to load ({exc}) — "
                     "'waived at merge' cannot be told from 'merged'")
    registered = {rule.id: rule for rule in gatemodes.rules()}
    seen: dict[str, dict[str, list]] = {}

    for task in (queue.get("tasks") or []):
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "?")
        raw_links = task.get("links")
        links: dict = raw_links if isinstance(raw_links, dict) else {}
        # The stored reports, in the queue's own (append-only) order.
        reports: "list[tuple[dict, dict]]" = []
        for attempt in task.get("attempts") or []:
            if not isinstance(attempt, dict):
                continue
            stored = read_validator_report(factory_root, project, attempt)
            if stored is not None:
                reports.append((attempt, stored))
            elif _names_attempt_report(attempt):
                # The field also links the stale-base re-validation's and
                # the CI wait's stores (``<run>-revalidate.json``,
                # ``<run>-aN-ci.json``): other kinds of report, which hold
                # no would-refuse record — not a missing one.
                notes.append(f"{task_id}: a stored report its attempt names "
                             "is missing or unreadable")
        merged = is_merged(task)
        reverted = False
        if merged and commits is not None:
            number = pr_number(str(links.get("pr") or ""))
            commit = _merge_commit_for(commits, number) if number else None
            if commit is None:
                notes.append(f"{task_id}: merged, but no merge commit names "
                             "its PR — whether it was reverted is unknown")
            else:
                reverted = _is_reverted(commits, commit["sha"])
        waived_heads: set = set()
        for waiver in waivers or []:
            if waiver.get("task_id") == task_id:
                waived_heads.update(
                    head for head in (waiver.get("sha"), waiver.get("released_sha"))
                    if isinstance(head, str))

        for index, (_attempt, stored) in enumerate(reports):
            later = [body for _later_attempt, body in reports[index + 1:]]
            for record in stored.get("would_refuse") or []:
                if not isinstance(record, dict) or not isinstance(record.get("rule"), str):
                    continue
                head = record.get("head_sha")
                row = {
                    "task": task_id,
                    "run_id": record.get("run_id"),
                    "attempt": record.get("attempt"),
                    "head_sha": head,
                    "reason": record.get("reason"),
                    "layer": record.get("layer"),
                    "file": record.get("file"),
                    "line": record.get("line"),
                }
                if record.get("error"):
                    row["outcome"] = "did not run"
                elif reverted:
                    row["outcome"] = "reverted"
                elif any(_observed_silently_later(body, record["rule"],
                                                  record.get("layer"))
                         for body in later):
                    row["outcome"] = "fixed in a later round"
                elif merged:
                    row["outcome"] = ("waived at merge"
                                      if head in waived_heads else "merged")
                    if waivers is None:
                        row["waiver_status"] = "unknown"
                    if not isinstance(record.get("layer"), str):
                        # Nothing proves a rule outside the layers ran in
                        # a later round, so "fixed there" cannot be read:
                        # the merge stands, and the page says so.
                        row["later_status"] = "unknown"
                else:
                    row["outcome"] = "still open"
                if merged and commits is None:
                    row["revert_status"] = "unknown"
                seen.setdefault(record["rule"], {"entries": [], "overridden": []})
                seen[record["rule"]]["entries"].append(row)

        # Enforce refusals of a REGISTERED rule: its id among a report's
        # findings. An override is one whose work merged with it standing.
        refusals: dict[str, list] = {}
        for attempt, stored in reports:
            for key, finding in _report_findings(stored):
                rule_id = finding.get("id")
                if isinstance(rule_id, str) and rule_id in registered:
                    refusals.setdefault(rule_id, []).append((attempt, stored, key))
        if not merged or not refusals:
            continue
        pushed_tree = _head_tree(repo, links.get("pushed_head"))
        for rule_id, hits in refusals.items():
            last_standing = any(
                finding.get("id") == rule_id
                for _key, finding in _report_findings(reports[-1][1]))
            tree_standing = pushed_tree is not None and any(
                stored.get("judged_tree") == pushed_tree
                for _attempt, stored, _key in hits)
            if not (last_standing or tree_standing):
                continue
            attempt, stored, _key = hits[-1]
            seen.setdefault(rule_id, {"entries": [], "overridden": []})
            seen[rule_id]["overridden"].append({
                "task": task_id,
                "run_id": attempt.get("run_id"),
                "attempt": attempt.get("rounds"),
                "tree": (stored.get("judged_tree") or "")[:_SHA_SHOWN] or None,
                "refusals": len(hits),
                "why": ("last stored report" if last_standing
                        else "merged head's tree"),
            })

    rules: "list[dict[str, Any]]" = []
    for rule_id in sorted(set(registered) | set(seen)):
        rule = registered.get(rule_id)
        if rule is not None and profile is not None:
            mode: Any = gatemodes.mode_for(profile, rule_id)
        elif rule is not None:
            mode = "unknown"
        else:
            mode = "unregistered"
        found = seen.get(rule_id, {"entries": [], "overridden": []})
        rules.append({
            "id": rule_id,
            "registered": rule is not None,
            "mode": mode,
            "description": rule.description if rule is not None else "",
            "entries": found["entries"],
            "counts": {
                outcome: sum(1 for row in found["entries"]
                             if row["outcome"] == outcome)
                for outcome in WOULD_REFUSE_OUTCOMES
            },
            "did_not_run": sum(1 for row in found["entries"]
                               if row["outcome"] == "did not run"),
            "overridden": found["overridden"],
        })
    if profile is None and registered:
        notes.append("the profile did not load — each registered rule's "
                     "mode is unknown")
    return {"project": project, "rules": rules,
            "notes": list(dict.fromkeys(notes))}


def render_gates_report(report: dict, *, rule: "str | None" = None) -> str:
    """``factory gates report`` as one page (F-126 AC-3).

    One block per rule: its mode, its would-refuse entries each beside
    what then happened to that work, the counts, and the enforce refusals
    the owner overrode. ``rule`` shows that rule's block only. A project
    with nothing to show yet — no rule registered, no record stored —
    gets a page that says so. Every stored reason is escaped and capped
    on one line; the page is stripped of control sequences at this seam,
    like the status pages.

    Args:
        report: What :func:`gates_report` returned.
        rule: One rule's id, or ``None`` for every rule.

    Returns:
        The page.

    Raises:
        KeyError: ``rule`` names no rule in the report (``None`` never
            does: an empty report is an empty page).
    """
    lines = [
        f"gates report — project {report['project']}: what the observing "
        "rules would have refused, and what then happened to that work",
        "",
    ]
    shown = 0
    if not report["rules"]:
        lines += ["No observable rule is registered, and no stored report "
                  "holds a would-refuse record.", ""]
    for block in report["rules"]:
        if rule is not None and block["id"] != rule:
            continue
        shown += 1
        entries = block["entries"]
        lines.append(
            f"{block['id']} — mode {block['mode']}: "
            + (f"{len(entries)} would-refuse "
               f"{'entry' if len(entries) == 1 else 'entries'} on record"
               if entries else "no would-refuse entries on record")
            + (f"  ({block['description']})" if block["description"] else ""))
        counts = block["counts"]
        if any(counts.values()):
            lines.append("  " + " · ".join(
                f"{outcome} {counts[outcome]}" for outcome in WOULD_REFUSE_OUTCOMES
                if counts[outcome]))
        for row in entries:
            where = (f"  head {str(row.get('head_sha') or '?')[:_SHA_SHOWN]}"
                     if row.get("head_sha") else "")
            lines.append(
                f"  {row['task']}  run {row.get('run_id') or '?'}  "
                f"attempt {row.get('attempt') if row.get('attempt') is not None else '?'}"
                f"{where}  → {row['outcome']}")
            if row["outcome"] == "did not run":
                lines.append(f"    the rule did not run: "
                             f"{_would_refuse_shown(row.get('reason'))}")
            else:
                place = (f" ({row['file']}:{row['line']})"
                         if row.get("file") else "")
                lines.append(f"    would have refused{place}: "
                             f"{_would_refuse_shown(row.get('reason'))}")
                unknown = [f"{what} status unknown" for what in
                           ("revert", "waiver") if row.get(f"{what}_status") == "unknown"]
                if row.get("later_status") == "unknown":
                    unknown.append("whether a later round fixed it unknown: "
                                   "the rule names no layer")
                if unknown:
                    lines[-1] += f"  [{'; '.join(unknown)}]"
        if block["overridden"]:
            lines.append("  the owner overrode an enforce refusal — the "
                         "work merged with it standing:")
            for row in block["overridden"]:
                lines.append(
                    f"    {row['task']}  run {row.get('run_id') or '?'}  "
                    f"attempt {row.get('attempt') if row.get('attempt') is not None else '?'}"
                    f"  tree {row['tree'] or '?'}  refused in "
                    f"{row['refusals']} stored report"
                    f"{'s' if row['refusals'] != 1 else ''}  → merged with "
                    f"the refusal standing (by its {row['why']})")
    if report["notes"]:
        lines += ["", "could not be read (said, never guessed):"]
        lines += [f"  - {parked_note(note)}" for note in report["notes"]]
    if rule is not None and shown == 0:
        raise KeyError(f"no rule {rule!r} in the report")
    lines.append("")
    return strip_control_sequences("\n".join(lines))
