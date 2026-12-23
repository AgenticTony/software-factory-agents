"""The lifecycle model behind the projects pages (``factory dashboard``,
F-68).

Pure functions over a factory root and the repos its approval ledger
records: which projects exist, where each one is in its lifecycle, what
waits on the owner, what each task's records hold. :mod:`factory.dashboard`
renders; this module reads and summarises — and NOTHING HERE WRITES, so
the lifecycle pages can never become a second writer of any queue, ledger
or repo (the F-31 read-only rule, extended to every project at once).

Reading surface (the whole of it, checked by observation in
``tests/test_f68.py``):

* the factory root — ``approvals/`` (through
  :func:`factory.approvals.recorded_repos`, the ONE shared ledger read
  ``factory doctor`` also uses), ``import/``, ``reports/``, ``trace/``
  and ``config.yaml``;
* each ledger-recorded repo's own ``.factory/`` pair — and only after
  the recorded path passes :func:`accept_repo`, which is STRICTER than
  doctor's policy: doctor reads through a symlink with a finding, but a
  page left running next to a prompt must never read through what the
  approval writer would never have recorded. A refused path is a card
  error, never an open;
* the ``--queue``'s own project (the factory itself) — the queue the
  dashboard was pointed at, whose repo is not read at all.

No subprocess and no network during a request: no ``git``, no ``gh``,
no model. PR and CI state come from what the queue records
(``links.pr``, ``links.merged``, ``links.escalation_pr``,
``links.ci_rerun_heads``, the attempts' escalation classes); a state
the records do not hold renders ``not recorded``, never a guess.

The words the pages render are the same ones ``factory status`` uses
(week window, provider rows, import sessions, escalation classes), so
the two never tell the owner different stories.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from factory import approvals, status
from factory.config import CONFIG_FILE, ConfigError, FactoryConfig, load_config
from factory.contract import ContractError, load_tasks
from factory.gates import BUILTIN_REPORT_KEYS
from factory.profile import load_profile
from factory.runs import RUN_ID_RE, ProjectSlugError, project_component
from factory.state import park_label, run_lease_held

__all__ = [
    "Act", "ProjectSource", "ProjectSummary",
    "accept_repo", "attempt_findings", "attempt_minutes", "attempt_summary",
    "ci_state", "column_of", "load_config_for", "load_profile_safely",
    "load_project", "project_index", "project_summary",
    "read_validator_report", "readable_inside", "require_queue_pair",
    "task_chips", "week_numbers",
]

# The lifecycle stages, in lifecycle order (AC-1's list). "unreadable"
# is not a stage of the work but of the records; a project lands there
# when its repo is refused or its queue will not load, and the card
# says why.
STAGES = ("onboarding", "import review", "queue", "running", "pr",
          "idle", "unreadable")


# ------------------------------------------------------- the shared loaders --


def require_queue_pair(queue: dict, profile_name: str,
                       queue_path: Path) -> None:
    """The F-62 AC-3 pair check: a queue whose ``project`` disagrees
    with the profile beside it refuses — invalid or mismatched state is
    an error, never partially-rendered data. The ONE implementation;
    the F-31 dashboard's own queue checks through it too."""
    if queue.get("project") != profile_name:
        raise ContractError(
            f"the queue at {queue_path} names project "
            f"{queue.get('project')!r} but the profile names "
            f"{profile_name!r}: a queue and profile that disagree "
            "cannot name one project's namespace"
        )


def readable_inside(path: Path, base: Path) -> "Path | None":
    """The path, resolved, when it names a regular file that resolves
    inside ``base`` with no symlink as its final component — else None
    (review round 1, A1: a recorded repo controls its whole tree, so
    the queue and the profile it ships are refused — never opened —
    unless this holds; a ``.factory`` directory that links elsewhere
    resolves outside and is caught the same way). Stats only: nothing is
    opened by the check itself."""
    try:
        resolved = Path(path).resolve()
        inside = Path(base).resolve()
    except OSError:
        return None
    if inside not in resolved.parents:
        return None
    if Path(path).is_symlink() or not resolved.is_file():
        return None
    return resolved


def _yaml_error_text(path: Path, exc: yaml.YAMLError) -> str:
    """A YAML parse error's safe text (review round 1, A1b): the error
    class's own problem wording, the file name and the line/column —
    never PyYAML's source snippet, which quotes the file's own bytes
    onto whatever renders the message. The problem wording is
    parser-generated (``expected ',' or ']'``), not file content."""
    mark = (getattr(exc, "problem_mark", None)
            or getattr(exc, "context_mark", None))
    problem = (getattr(exc, "problem", None)
               or getattr(exc, "context", None))
    place = ""
    if mark is not None:
        place = f" at line {mark.line + 1}, column {mark.column + 1}"
    what = (problem if isinstance(problem, str) and problem
            else type(exc).__name__)
    return f"{path}: invalid YAML: {what}{place}"


def load_profile_safely(path: Path) -> dict:
    """:func:`factory.profile.load_profile` with the one difference the
    pages depend on (review round 1, A1b): a YAML parse error's message
    is rebuilt without the source snippet (see :func:`_yaml_error_text`).
    Every other failure — schema, semantic, unreadable — passes through
    with its own message exactly as the loaders produce it. The shared
    loader itself is untouched: doctor, approve and the runs keep their
    messages byte-for-byte."""
    try:
        return load_profile(path)
    except ContractError as exc:
        cause = exc.__cause__
        if isinstance(cause, yaml.YAMLError):
            raise ContractError(
                _yaml_error_text(Path(path), cause)) from cause
        raise


def load_project(queue_path: Path, *,
                 repo_root: "Path | None" = None) -> tuple[dict, dict]:
    """One project's loaded, pair-checked ``(queue, profile)`` — the same
    loaders and the same refusal every F-31 page applies to the
    dashboard's own queue, applied to each ledger-recorded project's
    ``.factory/`` pair.

    ``repo_root`` — the accepted repo the queue sits under; None for the
    ``--queue``'s own project (the owner pointed at it, so it reads as
    given). When given, BOTH files must first be regular files
    resolving inside the repo (:func:`readable_inside`, A1): a
    symlinked queue or profile, or a ``.factory`` directory that links
    elsewhere, is a refusal naming the file, and nothing is opened.
    The profile's YAML errors render snippet-free either way
    (:func:`load_profile_safely`)."""
    queue_path = Path(queue_path)
    profile_path = queue_path.parent / "project.yaml"
    if repo_root is not None:
        guarded_queue = readable_inside(queue_path, repo_root)
        if guarded_queue is None:
            raise ContractError(
                f"{queue_path}: refused — not a regular file inside the "
                "recorded repo (a symlink or an escape); nothing "
                "outside it is opened")
        guarded_profile = readable_inside(profile_path, repo_root)
        if guarded_profile is None:
            raise ContractError(
                f"{profile_path}: refused — not a regular file inside "
                "the recorded repo (a symlink or an escape); nothing "
                "outside it is opened")
        queue_path, profile_path = guarded_queue, guarded_profile
    queue = load_tasks(queue_path)
    profile = load_profile_safely(profile_path)
    require_queue_pair(queue, str(profile["name"]), queue_path)
    return queue, profile


def load_config_for(factory_root: Path) -> "FactoryConfig | None":
    """The factory config for cost estimates; None (estimates render
    ``n/a``) when it will not load — a broken price table must not
    break the pages."""
    try:
        return load_config(Path(factory_root) / CONFIG_FILE)
    except (ConfigError, OSError):
        return None


# ------------------------------------------------------------ repo policy --


def accept_repo(
    repo_path: "str | None", *, claimed: dict[Path, str],
    home: Path,
) -> "tuple[Path | None, str | None]":
    """The recorded repo, or ``(None, why)`` when it is refused.

    Stricter than doctor on purpose (the module docstring's rule): the
    ledger's writer records an expanded, resolved, absolute,
    non-symlink path (:meth:`factory.approvals.ApprovalLedger
    .record_profile_for`), so anything else was written by hand — and a
    page the owner leaves running must not read through it. Refused:

    * not a non-empty string, or not an absolute path (``~`` unexpanded);
    * a ``..`` component;
    * any link component anywhere — the writer records a RESOLVED path
      (``Path(repo_path).expanduser().resolve()``), so a recorded path
      that differs from its own resolution was written by hand, and
      ``is_symlink`` on the last component alone misses a symlinked
      PARENT (review round 1, A2): refused unless
      ``Path(repo_path) == Path(repo_path).resolve()``;
    * the filesystem root or the owner's home (containers, not repos);
    * a directory another recorded project already claims (sorted
      order decides: the first project wins, the later claim is
      refused naming it);
    * anything that is not an existing directory.

    Only ``resolve``/``is_dir`` touch the recorded path — stats, never
    an open; a refused path opens nothing.
    """
    if not isinstance(repo_path, str) or not repo_path:
        return None, "no profile approval with a recorded repo path"
    raw = Path(repo_path)
    if not raw.is_absolute():
        return None, (
            f"the recorded repo path {repo_path!r} is not an absolute "
            "resolved path — refused")
    if ".." in raw.parts:
        return None, (
            f"the recorded repo path {repo_path!r} contains '..' — refused")
    try:
        resolved = raw.resolve()
    except OSError:
        return None, f"the recorded repo path {repo_path!r} — refused"
    if resolved != raw:
        return None, (
            f"the recorded repo path {repo_path!r} is not the fully "
            f"resolved path ({str(resolved)!r}) — a symlink component "
            "is in it — refused")
    if resolved.parent == resolved:
        return None, "the recorded repo path is the filesystem root — refused"
    if resolved == home:
        return None, (
            "the recorded repo path is the owner's home directory — refused")
    if not resolved.is_dir():
        return None, (
            f"the recorded repo path {repo_path!r} does not exist — refused")
    other = claimed.get(resolved)
    if other is not None:
        return None, (
            f"the recorded repo path is already recorded as project "
            f"{other!r}'s repo — refused")
    return resolved, None


# --------------------------------------------------------- the project set --


@dataclasses.dataclass(frozen=True)
class ProjectSource:
    """Where one project's readable state lives: the dashboard serves
    the project from ``queue`` (its own ``--queue`` for the factory
    itself, the accepted repo's ``.factory/tasks.json`` for a recorded
    project) or shows ``repo_error``. Paths here come from the
    enumerated sources only — a URL is never joined into one."""

    project: str
    queue: "Path | None"
    repo: "Path | None"
    repo_error: "str | None"
    own: bool


def project_index(
    factory_root: Path | str, own_queue: Path | str,
) -> "dict[str, ProjectSource]":
    """Every project the factory knows (AC-1): each repo the approval
    ledger records, plus the project of the ``--queue`` the dashboard
    serves (the factory itself). One entry per project name; the
    ``--queue``'s own project is authoritative when the ledger also
    records it (its queue is the one being served — the recorded repo
    only seeds the claimed set, so no other project may claim it)."""
    root = Path(factory_root)
    own_queue = Path(own_queue)
    index: "dict[str, ProjectSource]" = {}
    claimed: dict[Path, str] = {}
    own_name: "str | None" = None
    try:
        own_profile = load_profile(own_queue.parent / "project.yaml")
        own_name = str(own_profile["name"])
        raw = (own_profile.get("repo") or {}).get("path")
        if isinstance(raw, str) and raw:
            try:
                claimed[Path(raw).expanduser().resolve()] = own_name
            except OSError:
                pass
    except (ContractError, OSError):
        # An unreadable own profile: the project still shows — as a card
        # carrying its load error, never a crashed page. No name, no
        # route ("" cannot match a URL segment).
        own_name = ""
    index[own_name or ""] = ProjectSource(
        own_name or "", own_queue, None, None, True)
    for recorded in approvals.recorded_repos(root):
        if recorded.project in index:
            # The own project, also recorded in the ledger: the --queue
            # stays the authority. Seed the claimed set with the
            # recorded path so another project cannot claim the same
            # repo, and move on.
            if (index[recorded.project].own
                    and isinstance(recorded.repo_path, str)
                    and recorded.repo_path):
                try:
                    claimed.setdefault(
                        Path(recorded.repo_path).expanduser().resolve(),
                        recorded.project)
                except OSError:
                    pass
            continue
        if recorded.error is not None:
            index[recorded.project] = ProjectSource(
                recorded.project, None, None,
                f"the approval ledger refused to load — {recorded.error}",
                False)
            continue
        repo, error = accept_repo(
            recorded.repo_path, claimed=claimed, home=Path.home())
        if repo is None:
            index[recorded.project] = ProjectSource(
                recorded.project, None, None, error, False)
            continue
        claimed[repo] = recorded.project
        index[recorded.project] = ProjectSource(
            recorded.project, repo / ".factory" / "tasks.json", repo,
            None, False)
    return index


# ------------------------------------------------------------ the records --


def newest_import_record(
    factory_root: Path | str, project: str,
) -> "tuple[dict | None, list[dict]]":
    """The project's import-session records (F-67, the status page's own
    reader reused) and the newest one — the record a pending import
    review reads. Records sort by their run-id-shaped names, so file
    order is time order."""
    rows, _notes = status._import_session_rows(factory_root, project)
    return (rows[-1] if rows else None), rows


def read_validator_report(
    factory_root: Path | str, project: str, attempt: "dict | None",
) -> "dict | None":
    """The attempt's stored validator report — the L0/L1/L2 verdicts and
    findings the drawer and the kanban chips show. Only a path that
    resolves INSIDE ``<factory_root>/reports/<project>/`` and belongs to
    this attempt's own run id is followed, and only with a read; a
    recorded path anywhere else renders as not recorded (the records are
    parent-written data, but the read surface stays the factory root
    no matter what a hand-edited queue says)."""
    if not isinstance(attempt, dict):
        return None
    raw = attempt.get("validator_report")
    if not isinstance(raw, str) or not raw:
        return None
    run_id = attempt.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return None
    try:
        base = (Path(factory_root) / "reports"
                / project_component(project)).resolve()
        path = Path(raw).resolve()
    except (OSError, RuntimeError, ProjectSlugError, ValueError):
        return None
    if base not in path.parents or path.suffix != ".json":
        return None
    if not path.name.startswith(f"{run_id}-a"):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _layer_verdict(report: "dict | None", layer: str) -> "str | None":
    block = report.get(layer) if isinstance(report, dict) else None
    verdict = block.get("verdict") if isinstance(block, dict) else None
    return verdict if isinstance(verdict, str) and verdict else None


def _report_layer_keys(report: "dict | None") -> "list[str]":
    """F-54: the extra layer keys a stored validator report carries —
    verdict-carrying dict blocks beyond the built-in report keys (the
    shared constant in gates.py: L0/L1/L2 plus the F-41 delta review's
    "L2-delta", which is a built-in report shape, never a registered
    layer), in file order. Old records hold none; a run with registered
    layers carries theirs, so the readers below follow the record
    instead of a fixed tuple."""
    if not isinstance(report, dict):
        return []
    return [
        key for key, value in report.items()
        if key not in BUILTIN_REPORT_KEYS
        and isinstance(value, dict)
        and isinstance(value.get("verdict"), str)
    ]


def layer_verdicts(
    factory_root: Path | str, project: str, attempt: "dict | None",
) -> "dict[str, str | None]":
    """The attempt's layer verdicts, from the records: the stored
    validator report when its path validates — the built-in L0/L1/L2
    plus any extra layer the report carries (F-54) — else the attempt's
    own sentinel results (L0) and final review (L2). ``None`` per layer
    the records do not hold."""
    report = read_validator_report(factory_root, project, attempt)
    verdicts: "dict[str, str | None]" = {
        layer: _layer_verdict(report, layer)
        for layer in ("L0", "L1", "L2", *_report_layer_keys(report))
    }
    if verdicts["L0"] is None and isinstance(attempt, dict):
        sentinels = attempt.get("sentinels")
        if isinstance(sentinels, list) and sentinels:
            verdicts["L0"] = (
                "fail" if any(
                    isinstance(entry, dict)
                    and entry.get("verdict") == "fail"
                    for entry in sentinels)
                else "pass")
    if verdicts["L2"] is None and isinstance(attempt, dict):
        final = attempt.get("final_review")
        if isinstance(final, dict):
            verdict = final.get("verdict")
            if isinstance(verdict, str) and verdict:
                verdicts["L2"] = verdict
    return verdicts


def task_chips(
    factory_root: Path | str, project: str, task: dict,
) -> "list[tuple[str, str]]":
    """The task's L0–L4 verdict chips (AC-2), from the records only:
    the latest attempt's layers (:func:`layer_verdicts`), else the
    queue's links and status. A layer the records do not hold says
    ``not recorded`` — never a guess (no gh call)."""
    attempts = task.get("attempts") or []
    latest = attempts[-1] if attempts and isinstance(
        attempts[-1], dict) else None
    verdicts = layer_verdicts(factory_root, project, latest)
    links = task.get("links") or {}
    if status.is_merged(task):
        verdicts["L3"] = "merged"
    elif links.get("pr"):
        verdicts["L3"] = "not merged"
    task_status = str(task.get("status") or "")
    if task_status == "done":
        verdicts["L4"] = "pass"
    elif task_status == "deploying":
        verdicts["L4"] = "in progress"
    return [
        (layer, verdicts.get(layer) or "not recorded")
        for layer in ("L0", "L1", "L2", "L3", "L4")
    ]


def ci_state(task: dict) -> "str | None":
    """The task's CI state, from what the queue records: a head the sweep
    already re-ran once (``links.ci_rerun_heads``), or the latest
    attempt's ``ci_failed`` escalation. None when the task holds no PR
    (CI is a PR fact); otherwise ``not recorded`` when the records hold
    nothing — never a live gh poll."""
    links = task.get("links") or {}
    if not links.get("pr"):
        return None
    if links.get("ci_rerun_heads"):
        return "CI re-run once"
    attempts = task.get("attempts") or []
    if attempts and isinstance(attempts[-1], dict) \
            and attempts[-1].get("escalation") == "ci_failed":
        return "CI failed"
    return "CI not recorded"


def attempt_minutes(attempt: dict) -> str:
    """The attempt's wall clock in minutes (``started`` to ``ended``),
    ``? min`` when the records do not hold both stamps."""
    started = status._parse_time(attempt.get("started"))
    ended = status._parse_time(attempt.get("ended"))
    if started is None or ended is None or ended < started:
        return "? min"
    return f"{int((ended - started).total_seconds() // 60)} min"


def attempt_summary(number: int, attempt: dict) -> str:
    """The one-line plain summary the drawer opens each attempt with
    (AC-3): what ran, what came of it, what it cost. The raw detail
    sits below it; this line is the step's own story."""
    outcome = str(attempt.get("outcome", "?"))
    label = park_label(attempt) if isinstance(attempt, dict) else None
    if label:
        outcome = f"{outcome} ({label})"
    parts = [
        f"attempt {number} — run {attempt.get('run_id', '?')}",
        outcome,
        f"{attempt.get('rounds', '?')} rounds",
        f"{attempt.get('turns', '?')} turns",
        attempt_minutes(attempt),
    ]
    if "cost_usd" in attempt:
        cost = attempt.get("cost_usd")
        if cost is None or isinstance(cost, bool) \
                or not isinstance(cost, (int, float)):
            parts.append("cost unknown")
        else:
            parts.append(f"cost ${cost:.2f}")
    return ", ".join(parts)


def attempt_findings(
    factory_root: Path | str, project: str, attempt: dict,
) -> "list[tuple[str, dict]]":
    """The attempt's findings, each tagged with its source: the stored
    validator report's layer findings (the built-ins plus any extra
    layer the record carries, F-54), the final review's, and the
    attempt's own escalation note. Raw session text — the renderer
    escapes; nothing is filtered here."""
    out: "list[tuple[str, dict]]" = []
    report = read_validator_report(factory_root, project, attempt)
    if isinstance(report, dict):
        for layer in ("L0", "L1", "L2", *_report_layer_keys(report)):
            block = report.get(layer)
            findings = block.get("findings") if isinstance(block, dict) \
                else None
            if isinstance(findings, list):
                out.extend(
                    (f"{layer} finding", finding)
                    for finding in findings if isinstance(finding, dict))
    final = attempt.get("final_review")
    if isinstance(final, dict) and isinstance(final.get("findings"), list):
        out.extend(
            ("final review finding", finding)
            for finding in final["findings"] if isinstance(finding, dict))
    if attempt.get("escalation"):
        out.append(("escalation note", {
            "escalation": attempt.get("escalation"),
            "note": attempt.get("note"),
        }))
    return out


# ------------------------------------------------------------- the stages --


def column_of(task: dict) -> "str | None":
    """The kanban column a task's status maps to (AC-2): Onboard, Draft,
    Approved, Running, PR, Merged — an escalated task stays where its
    work is, flagged by the renderer. ``None`` means the trailing
    ``other`` group (``not_buildable``, or a status the dashboard has
    not caught up with — grouped, never dropped)."""
    value = str(task.get("status") or "?")
    if value == "awaiting_owner":
        return "onboard"
    if value == "draft":
        return "draft"
    if value in ("ready", "blocked"):
        return "approved"
    if value in ("in_progress", "needs_human"):
        return "running"
    if value == "in_review":
        return "merged" if status.is_merged(task) else "pr"
    if value in ("deploying", "done"):
        return "merged"
    return None


def week_numbers(
    factory_root: Path | str, project: str, queue: dict,
    config: "FactoryConfig | None", now: datetime,
) -> "tuple[int, str]":
    """The trailing week's ``(tokens, estimated cost)`` — the status
    page's own window (``status.WEEK_DAYS``) and aggregations (the
    F-59 provider rows and their price-table estimate, plus the F-67
    import sessions inside the same window). Unknown counts poison the
    cost to ``n/a`` (the R1-6 rule), never a partial sum presented as a
    total; a missing price renders the same way."""
    horizon = now - timedelta(days=status.WEEK_DAYS)
    attempts: list[dict] = []
    for task in queue.get("tasks") or []:
        for attempt in task.get("attempts") or []:
            started = status._parse_time(attempt.get("started"))
            if started is not None and started >= horizon:
                attempts.append(attempt)
    tokens = status._tokens(attempts)
    prices = (config.prices if config is not None else {}) or {}
    total = 0.0
    poisoned = False
    for (kind, model), row in status._provider_rows(
            {"tasks": [{"attempts": attempts}]}):
        estimate = status._estimate_cost(
            prices.get(kind, {}).get(model), row)
        if estimate == "n/a":
            poisoned = True
        else:
            total += float(estimate.removeprefix("$"))
    rows, _notes = status._import_session_rows(factory_root, project)
    for record in rows:
        written = status._parse_time(record.get("written_at"))
        if written is None or written < horizon:
            continue
        provider = record.get("provider")
        provider = provider if isinstance(provider, dict) else {}
        kind = str(provider.get("kind") or "unknown")
        model = str(record.get("model") or "unknown")
        usage = record.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        for name in ("input", "output"):
            value = usage.get(name)
            if isinstance(value, int) and not isinstance(value, bool):
                tokens += max(value, 0)
        cells = {name: [usage.get(name)]
                 for name in status._USAGE_FIELDS}
        estimate = status._estimate_cost(
            prices.get(kind, {}).get(model), cells)
        if estimate == "n/a":
            poisoned = True
        else:
            total += float(estimate.removeprefix("$"))
    return tokens, ("n/a" if poisoned else f"${total:.2f}")


# ---------------------------------------------------------- one summary --


@dataclasses.dataclass(frozen=True)
class Act:
    """One pending owner act in the needs-you strip (AC-1): what kind of
    answer it needs, which project and task it belongs to, and the raw
    detail (titles, notes, URLs — the renderer escapes)."""

    kind: str  # approval | import | escalation | merge
    project: str
    task: "str | None"
    detail: str


@dataclasses.dataclass(frozen=True)
class ProjectSummary:
    """Everything one project's card needs, from the records only."""

    project: str
    own: bool
    stage: str
    counts: dict
    open_prs: list
    escalations: list
    imports_refused: "dict | None"
    week_tokens: int
    week_cost: str
    load_error: "str | None"
    repo_error: "str | None"
    running: bool
    newest_run_id: "str | None"
    pending: list


def _lease_held(source: ProjectSource) -> bool:
    """The run-lease probe over a project's queue — guarded for a
    recorded repo (A1): the queue file AND its lock must be regular
    files resolving inside the repo before anything is opened, so a
    symlinked lock cannot make the probe open outside either. The
    ``--queue``'s own project probes as given (the owner pointed at
    it)."""
    if source.queue is None:
        return False
    if source.repo is None:
        return run_lease_held(source.queue)
    queue = readable_inside(source.queue, source.repo)
    if queue is None:
        return False
    lock = queue.with_name(queue.name + ".run.lock")
    try:
        if lock.exists() and readable_inside(lock, source.repo) is None:
            return False
    except OSError:
        return False
    return run_lease_held(queue)


def project_summary(
    factory_root: Path | str, source: ProjectSource, *,
    now: "datetime | None" = None,
    config: "FactoryConfig | None" = None,
    queue: "dict | None" = None,
) -> ProjectSummary:
    """One project's card facts: stage, task counts, open PRs,
    escalations, the week's tokens and cost, the newest run, and the
    owner acts it waits on. A project whose repo is refused or whose
    queue will not load lands stage ``unreadable`` with the failure in
    ``repo_error``/``load_error`` — never a crash (AC-1). ``queue`` lets
    a caller that already loaded the project's state pass it in, so one
    page's header and board read one snapshot; None loads here."""
    root = Path(factory_root)
    moment = now or datetime.now(timezone.utc)
    newest_import, _records = newest_import_record(root, source.project)
    imports_refused = (
        newest_import if newest_import is not None
        and newest_import.get("outcome") == "refused" else None)
    running = _lease_held(source)
    newest_run_id = None
    if source.project:
        try:
            slug = project_component(source.project)
            traces = sorted(
                (entry for entry in (root / "trace" / slug).glob("*.jsonl")
                 if RUN_ID_RE.fullmatch(entry.stem)),
                key=lambda entry: entry.stem)
            if traces:
                newest_run_id = traces[-1].stem
        except (OSError, ProjectSlugError):
            newest_run_id = None
    queue_missing = False
    load_error = None
    if queue is None and source.repo_error is None \
            and source.queue is not None:
        if not source.queue.exists():
            queue_missing = True
        else:
            try:
                queue, _profile = load_project(
                    source.queue, repo_root=source.repo)
            except (ContractError, OSError) as exc:
                load_error = str(exc)
    counts: dict[str, int] = {}
    open_prs: list[dict] = []
    escalations: list[dict] = []
    pending: list[Act] = []
    week_tokens = 0
    week_cost = "n/a"
    if queue is not None:
        tasks = queue.get("tasks") or []
        for task in tasks:
            value = str(task.get("status", "?"))
            counts[value] = counts.get(value, 0) + 1
        escalations = status.needs_human_tasks(queue)
        for task in tasks:
            links = task.get("links") or {}
            pr = links.get("pr")
            if pr and links.get("merged") != pr:
                open_prs.append({
                    "task": str(task.get("id", "?")),
                    "url": str(pr),
                    "escalation_pr": bool(links.get("escalation_pr")),
                })
        week_tokens, week_cost = week_numbers(
            root, source.project, queue, config, moment)
        for row in escalations:
            pending.append(Act(
                "escalation", source.project, str(row.get("id", "?")),
                f"{row.get('escalation') or 'no escalation recorded'}"
                + (f": {row.get('note')}" if row.get("note") else "")))
        for task in tasks:
            tid = str(task.get("id", "?"))
            if task.get("status") == "draft":
                pending.append(Act(
                    "approval", source.project, tid,
                    str(task.get("title", ""))))
            elif task.get("status") == "in_review" and \
                    (task.get("links") or {}).get("pr") and \
                    (task.get("links") or {}).get("merged") \
                    != (task.get("links") or {}).get("pr"):
                pending.append(Act(
                    "merge", source.project, tid,
                    str((task.get("links") or {}).get("pr"))))
    if imports_refused is not None:
        pending.append(Act(
            "import", source.project, None,
            f"read the refused import (kept output: "
            f"{imports_refused.get('proposal_file') or 'not recorded'})"))
    # The stage, by precedence: a live run, then the import that waits
    # on the owner, then the refused-or-unreadable repo states, then
    # where the queue itself is.
    if running:
        stage = "running"
    elif imports_refused is not None:
        stage = "import review"
    elif source.repo_error is not None:
        stage = "unreadable"
    elif queue_missing:
        stage = "onboarding"
    elif queue is None:
        stage = "unreadable"
    elif open_prs:
        stage = "pr"
    elif any(value != "done" for value in counts):
        stage = "queue"
    else:
        stage = "idle"
    return ProjectSummary(
        project=source.project, own=source.own, stage=stage,
        counts=counts, open_prs=open_prs, escalations=escalations,
        imports_refused=imports_refused, week_tokens=week_tokens,
        week_cost=week_cost, load_error=load_error,
        repo_error=source.repo_error, running=running,
        newest_run_id=newest_run_id, pending=pending,
    )
