"""Diff-triggered reliability checklist (F-127).

One matcher (:func:`matched_items`), one diff reader (:func:`changes_from_diff`),
the load-time shape checks (:func:`checklist_semantic_violations`, no git call),
the source check against local git (:func:`check_sources`, run by
``factory approve --profile``, ``factory doctor`` and so by every run's
preflight), proposal drafting (:func:`propose_drafts`) and the stale list
(:func:`stale_items`).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

from factory.gates import GateError, scope_matches
from factory.gates import git as hardened_git

VALID_ANSWERS = ("held", "broken", "n/a")
DEFAULT_STALE_DAYS = 90
_PR_STR_RE = re.compile(r"^#?([1-9][0-9]*)$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


@dataclass(frozen=True)
class DiffChanges:
    """The changed-files and added-lines view a review sees."""

    changed_files: tuple[str, ...]
    added_lines: tuple[str, ...]
    added_by_file: tuple[tuple[str, tuple[str, ...]], ...] = ()


# Per-process caches for the source check, so ``factory loop`` pays for git
# once per default-branch tip. A commit's diff never changes, so its key is
# the commit; the commit list is keyed on the default branch's own tip, not
# HEAD, because a loop lives while main advances.
_COMMITS_CACHE: dict[tuple[str, tuple[str, ...]], list[dict[str, str]]] = {}
_DIFF_CACHE: dict[tuple[str, str], DiffChanges] = {}


def changes_from_diff(
    diff: str,
    changed_files: Iterable[str] | None = None,
) -> DiffChanges:
    """Extract changed file paths and added lines (ONLY ``+`` hunk lines) from a unified diff.

    File headers (``--- `` / ``+++ ``) are recognized ONLY between ``diff --git``
    and the file's first ``@@`` hunk header so removed ``-- comment`` lines
    (``--- comment``) and added ``++`` lines (``+++ ...``) inside hunks are never
    misread as file headers (F-127 R2 A1). Added lines are tracked per file (N3).
    """
    derived_files: list[str] = []
    seen_files: set[str] = set()
    added: list[str] = []
    by_file: dict[str, list[str]] = {}
    current_file: str | None = None
    in_header = False
    in_hunk = False

    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_header = True
            in_hunk = False
            current_file = None
            parts = line.split(" ", 3)
            if len(parts) >= 4:
                b_part = parts[3]
                if b_part.startswith("b/"):
                    b_part = b_part[2:]
                if b_part:
                    current_file = b_part
                    if b_part not in seen_files:
                        seen_files.add(b_part)
                        derived_files.append(b_part)
            continue
        if in_header and line.startswith("+++ "):
            path = line[4:].strip()
            if path != "/dev/null":
                if path.startswith("b/"):
                    path = path[2:]
                if path:
                    current_file = path
                    if path not in seen_files:
                        seen_files.add(path)
                        derived_files.append(path)
            continue
        if in_header and line.startswith("--- "):
            continue
        if line.startswith("@@ "):
            in_header = False
            in_hunk = True
            continue
        if in_hunk and line.startswith("+"):
            content = line[1:]
            added.append(content)
            if current_file is not None:
                by_file.setdefault(current_file, []).append(content)

    files_tuple = (
        tuple(changed_files) if changed_files is not None else tuple(derived_files)
    )
    by_file_tuple = tuple((k, tuple(v)) for k, v in by_file.items())
    return DiffChanges(
        changed_files=files_tuple,
        added_lines=tuple(added),
        added_by_file=by_file_tuple,
    )


def trigger_matches(trigger: dict[str, Any], changes: DiffChanges) -> bool:
    """True when ``trigger`` matches ``changes``.

    ``paths`` uses :func:`factory.gates.scope_matches` (the declared-scope matcher,
    never ``fnmatch``). ``added`` regexes run over added lines ONLY; when both
    ``paths`` and ``added`` are present, ``added`` is matched ONLY within the
    files matched by ``paths`` (F-127 R2 N3).
    """
    paths = trigger.get("paths") or []
    added = trigger.get("added") or []
    if not paths and not added:
        return False

    matched_files: set[str] | None = None
    if paths:
        matched_files = {
            path for path in changes.changed_files if scope_matches(path, paths)
        }
        if not matched_files:
            return False

    if added:
        compiled = [re.compile(pat) for pat in added]
        if matched_files is not None and changes.added_by_file:
            candidate_lines: Iterable[str] = (
                line
                for fname, lines in changes.added_by_file
                if fname in matched_files
                for line in lines
            )
        else:
            candidate_lines = changes.added_lines
        if not any(
            rx.search(line)
            for line in candidate_lines
            for rx in compiled
        ):
            return False

    return True


def matched_items(profile: dict[str, Any], changes: DiffChanges) -> list[dict[str, Any]]:
    """Return every checklist item in ``profile`` whose trigger matches ``changes``.

    This is the single matcher every review site calls. It reads ONLY
    ``profile.get("checklist")`` — never any ``drafts/`` directory.
    """
    items = profile.get("checklist")
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        trigger = item.get("trigger")
        if not isinstance(trigger, dict):
            continue
        if trigger_matches(trigger, changes):
            out.append(item)
    return out


def _parse_pr_source(source: Any) -> str | None:
    """Return the numeric PR string if ``source`` is a PR number, else None."""
    if isinstance(source, int) and not isinstance(source, bool) and source >= 1:
        return str(source)
    if isinstance(source, str):
        m = _PR_STR_RE.match(source.strip())
        if m:
            return m.group(1)
    return None


def _parse_sha_source(source: Any) -> str | None:
    """Return the commit SHA string if ``source`` is a hex commit sha, else None."""
    if isinstance(source, str) and _SHA_RE.fullmatch(source.strip()):
        return source.strip()
    return None


def checklist_semantic_violations(
    data: dict[str, Any],
    origin: str,
) -> list[str]:
    """Validate ``profile["checklist"]`` at load (F-127 AC-1).

    Makes NO git call and NO filesystem call: checks unique ids,
    ``trigger.paths`` globs via :func:`factory.contract.scope_pattern_error`,
    ``trigger.added`` regexes via :func:`re.compile`, and that each source is
    a PR number or commit sha. Whether a trigger is live is
    :func:`check_sources`, which needs the project's history.
    """
    from factory.contract import scope_pattern_error

    items = data.get("checklist")
    if not isinstance(items, list) or not items:
        return []

    violations: list[str] = []
    seen_ids: set[str] = set()

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or f"checklist[{idx}]")
        if item_id in seen_ids:
            violations.append(
                f"{origin}: checklist item {item_id!r} is duplicated (F-127)"
            )
        seen_ids.add(item_id)

        trigger = item.get("trigger")
        if isinstance(trigger, dict):
            paths = trigger.get("paths")
            if isinstance(paths, list):
                for pat in paths:
                    reason = scope_pattern_error(pat)
                    if reason is not None:
                        violations.append(
                            f"{origin}: checklist item {item_id!r} trigger.paths "
                            f"pattern {pat!r} {reason} (F-127)"
                        )
            added = trigger.get("added")
            if isinstance(added, list):
                for pat in added:
                    if not isinstance(pat, str):
                        continue
                    try:
                        re.compile(pat)
                    except re.error as exc:
                        violations.append(
                            f"{origin}: checklist item {item_id!r} trigger.added "
                            f"regex {pat!r} does not compile: {exc} (F-127)"
                        )

        sources = item.get("sources")
        if isinstance(sources, list):
            for src in sources:
                if _parse_pr_source(src) is None and _parse_sha_source(src) is None:
                    violations.append(
                        f"{origin}: checklist item {item_id!r} source {src!r} "
                        "must be a PR number or commit sha (F-127)"
                    )

    return violations


# ------------------------------------------------ the source check (git) --

def repo_holding(path: Path | str) -> Path | None:
    """The git checkout that holds ``path`` — git's own answer
    (``rev-parse --show-toplevel`` in the file's directory), so no layout is
    guessed. None when the file sits outside every checkout."""
    try:
        top = hardened_git(Path(path).resolve().parent,
                           "rev-parse", "--show-toplevel").strip()
    except GateError:
        top = ""
    return Path(top) if top else None


def _git(repo: Path, *args: str) -> str | None:
    """A git query's stripped stdout through hardened git, or None when git
    refuses it. Every git process this module starts carries GIT_HARDENING:
    the source check runs inside a run's preflight (F-10 AC-13)."""
    try:
        return hardened_git(repo, *args).strip() or None
    except GateError:
        return None


def _is_shallow_repo(repo: Path) -> bool:
    return _git(repo, "rev-parse", "--is-shallow-repository") == "true"


def _diff_for_commit(repo: Path, sha: str) -> str:
    """A commit's diff against its first parent — the review's own command
    (:func:`factory.pipeline.diffwindow.review_diff`: hardened git, no colour, no
    external driver), so the source check and the review parse identical
    text (F-127 R2 N2). A root commit has no parent to diff against."""
    from factory.pipeline.diffwindow import review_diff

    parent = _git(repo, "rev-parse", "--verify", f"{sha}^1")
    if parent is None:
        raise GateError(f"{sha[:12]} is a root commit: it has no parent to "
                        "diff against, so no diff can show the trigger")
    return review_diff(repo, parent, sha)


def _default_branch_refs(repo: Path) -> list[str]:
    """Which refs hold the default branch — ``factory.status``'s rule (the
    branch ``origin/HEAD`` names, else a local ``main`` or ``master``; local
    and ``origin/`` tracking ref alike; ``HEAD`` when none is found), read
    through hardened git. ``tests/test_f127.py`` pins that the two agree."""
    origin_head = _git(repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    if origin_head and origin_head.startswith("origin/"):
        name: str | None = origin_head.removeprefix("origin/")
    else:
        name = next((candidate for candidate in ("main", "master")
                     if _git(repo, "rev-parse", "-q", "--verify",
                             f"refs/heads/{candidate}^{{commit}}")), None)
    if name is None:
        return ["HEAD"]
    return [ref for ref in (f"refs/heads/{name}", f"refs/remotes/origin/{name}")
            if _git(repo, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}")] or ["HEAD"]


def _commits(repo: Path) -> list[dict[str, str]]:
    """The default branch's commit history as ``factory.status.git_commits``
    shapes it — ``{sha, subject, body, at}``, which
    ``factory.status._merge_commit_for`` reads — through hardened git (that
    reader is not hardened, and this one runs inside a run's preflight).
    Cached per process on the branch's own tip, so a long-lived loop sees
    main advance."""
    refs = _default_branch_refs(repo)
    tip = tuple(_git(repo, "rev-parse", f"{ref}^{{commit}}") or "" for ref in refs)
    key = (str(repo.resolve()), tip)
    if key not in _COMMITS_CACHE:
        text = hardened_git(repo, "log", *refs,
                            "--pretty=format:%H%x1f%s%x1f%b%x1f%cI%x1e", "--",
                            verbatim=True)
        commits: list[dict[str, str]] = []
        for record in text.split("\x1e"):
            record = record.removeprefix("\n")
            if not record.strip():
                continue
            parts = record.split("\x1f")
            if len(parts) < 4 or not parts[0]:
                continue
            commits.append({"sha": parts[0], "subject": parts[1],
                            "body": parts[2], "at": parts[3]})
        _COMMITS_CACHE[key] = commits
    return _COMMITS_CACHE[key]


def _resolve_source(repo: Path, src: Any) -> tuple[DiffChanges | None, str | None]:
    """One source's diff in ``repo``: ``(diff, None)``, or ``(None, why)``.

    A PR number is the merge commit whose subject names it (squash or merge
    commit); a commit sha is that commit. A checkout too shallow to hold the
    commit says so — the reason, not a bare "not found".
    """
    from factory.status import _merge_commit_for

    sha = _parse_sha_source(src)
    if sha is None:
        pr_num = _parse_pr_source(src)
        if pr_num is None:
            return None, f"source {src!r} must be a PR number or commit sha"
        try:
            commit = _merge_commit_for(_commits(repo), pr_num)
        except GateError as exc:
            return None, f"cannot be resolved ({exc})"
        if commit is not None:
            sha = commit["sha"]
            return _cached_diff(repo, sha)
        if _is_shallow_repo(repo):
            return None, (f"the checkout is shallow; source PR {pr_num}'s merge "
                          "commit is not in its history")
        return None, f"source PR {src!r} not found in local git history ({repo})"
    full = _git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}")
    if full is None:
        if _is_shallow_repo(repo):
            return None, (f"the checkout is shallow; source commit {src!r} is "
                          "not in its history")
        return None, f"source commit {src!r} not found in local git history ({repo})"
    return _cached_diff(repo, full)


def _cached_diff(repo: Path, sha: str) -> tuple[DiffChanges | None, str | None]:
    key = (str(repo.resolve()), sha)
    if key not in _DIFF_CACHE:
        try:
            _DIFF_CACHE[key] = changes_from_diff(_diff_for_commit(repo, sha))
        except (GateError, OSError) as exc:
            return None, f"diff unreadable: {exc}"
    return _DIFF_CACHE[key], None


def check_sources(
    profile: dict[str, Any],
    repo: Path | str | None,
    *,
    origin: str = "<profile>",
) -> list[str]:
    """Check, against the local git history in ``repo``, that every checklist
    item's sources resolve and its trigger matches at least one of its own
    sources' diffs (F-127 AC-1).

    ``repo`` is the checkout the CALLER holds — the one holding the profile
    file (:func:`repo_holding`) — never a path read from the profile. ``None``
    (the profile sits in no checkout) is a refusal, like any other: a dead
    trigger must not sit unnoticed because nothing could look.

    Called by ``factory approve --profile``, by ``factory doctor`` (and so at
    the start of every run, through its preflight).
    """
    items = profile.get("checklist")
    if not isinstance(items, list) or not items:
        return []
    if repo is None:
        return [f"{origin}: checklist sources cannot be checked — the profile is "
                "not inside a git checkout (F-127)"]

    repo_path = Path(repo)
    violations: list[str] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or f"checklist[{idx}]")
        trigger = item.get("trigger")
        sources = item.get("sources")
        if not isinstance(trigger, dict) or not isinstance(sources, list) or not sources:
            continue

        diffs: list[DiffChanges] = []
        for src in sources:
            diff, why = _resolve_source(repo_path, src)
            if diff is None:
                assert why is not None
                violations.append(
                    f"{origin}: checklist item {item_id!r} {why} (F-127)"
                )
            else:
                diffs.append(diff)

        if diffs and not any(trigger_matches(trigger, diff) for diff in diffs):
            violations.append(
                f"{origin}: checklist item {item_id!r} trigger matches none of "
                f"its own sources ({sources!r}) — dead trigger refused (F-127)"
            )

    return violations


# ------------------------------------------------------- stored records --

def build_checklist_records(
    matched: Sequence[dict[str, Any]],
    answers: dict[str, str],
    *,
    at: str | None = None,
) -> list[dict[str, Any]]:
    """The per-item facts a review stores (F-127 AC-4): one record per matched
    item — ``id``, ``matched: true``, the accepted ``answer`` and the time.

    ``answer`` is ``null`` when no answer was accepted for the item — the
    verdict was invalid, so nothing was answered. It is never filled with a
    default: a record that said ``n/a`` there would claim a review that
    never happened.
    """
    stamp = at or datetime.now(timezone.utc).isoformat()
    return [
        {
            "id": str(item["id"]),
            "matched": True,
            "answer": answers.get(str(item["id"])),
            "at": stamp,
        }
        for item in matched
    ]


def _stored_reports(factory_root: Path | str, project: str) -> list[Path]:
    """Every stored report file of ``project``:
    ``<factory_root>/reports/<project>/<task>/<run_id>-a<N>.json``. The
    caller names the factory root — a reader with a default of its own
    could reach the owner's real one from a test (F-63's pin)."""
    root = Path(factory_root) / "reports" / project
    return sorted(root.rglob("*.json")) if root.is_dir() else []


def unreadable_reports(factory_root: Path | str, project: str) -> list[str]:
    """The stored reports of ``project`` that cannot be read as a JSON object,
    relative to the reports directory. Readers skip them — and say so."""
    unreadable: list[str] = []
    root = Path(factory_root) / "reports" / project
    for path in _stored_reports(factory_root, project):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
        if not isinstance(data, dict):
            unreadable.append(str(path.relative_to(root)))
    return unreadable


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def last_matches(
    project: str,
    *,
    factory_root: Path | str,
) -> dict[str, datetime]:
    """For every checklist item any stored report of ``project`` records as
    matched, the newest record time. A record is ``L2.checklist_records``
    ``{id, matched, answer, at}``; ``answer`` may be null (no accepted
    answer) — the item still MATCHED, which is all the stale list asks."""
    newest: dict[str, datetime] = {}
    for path in _stored_reports(factory_root, project):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue  # counted by unreadable_reports, which callers report
        if not isinstance(data, dict):
            continue
        l2_block = data.get("L2")
        records = l2_block.get("checklist_records") if isinstance(l2_block, dict) else None
        if not isinstance(records, list):
            continue
        for rec in records:
            if not isinstance(rec, dict) or not rec.get("matched"):
                continue
            item_id = rec.get("id")
            when = _parse_iso(rec.get("at"))
            if not isinstance(item_id, str) or when is None:
                continue  # a record with no readable time cannot place a match
            if item_id not in newest or when > newest[item_id]:
                newest[item_id] = when
    return newest


def stale_items(
    project: str,
    profile: dict[str, Any],
    *,
    factory_root: Path | str,
    days: int = DEFAULT_STALE_DAYS,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """The checklist items in ``profile`` with no recorded match in the last
    ``days`` days (F-127 AC-4), for pruning: ``{id, last_matched, check}``.
    An item no stored report ever recorded has ``last_matched`` None."""
    items = profile.get("checklist")
    if not isinstance(items, list) or not items:
        return []

    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    newest = last_matches(project, factory_root=factory_root)
    stale: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        seen = newest.get(item["id"])
        if seen is None or seen < cutoff:
            stale.append(
                {
                    "id": item["id"],
                    "last_matched": seen.isoformat() if seen is not None else None,
                    "check": item.get("check", ""),
                }
            )
    return stale


# ------------------------------------------------------------- proposals --

@dataclass
class Proposals:
    """What :func:`propose_drafts` found: the drafts written, the recurring
    candidates it did NOT write (each with the reason) and every stored
    record it could not read — a report, or the approval ledger."""

    written: list[Path] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    unreadable_ledger: str | None = None


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:48] or "item"


def _first_sentence(text: str) -> str:
    """A finding's text as the one sentence a ``check`` is."""
    sentence = re.split(r"(?<=[.!?])\s", " ".join(text.split()), maxsplit=1)[0]
    return sentence if sentence.endswith((".", "!", "?")) else f"{sentence}."


def _task_prs(repo: Path | None) -> dict[str, str]:
    """task id -> PR number, read from the project's queue. Empty when there
    is no repo or its queue will not load: sources are then named by task."""
    from factory.contract import ContractError, load_tasks
    from factory.status import pr_number

    if repo is None:
        return {}
    try:
        queue = load_tasks(repo / ".factory" / "tasks.json")
    except (ContractError, OSError):
        return {}
    out: dict[str, str] = {}
    for task in queue.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        links = task.get("links")
        number = pr_number(str(links.get("pr") or "")) if isinstance(links, dict) else None
        if number:
            out[str(task.get("id"))] = number
    return out


def propose_drafts(
    project: str,
    *,
    factory_root: Path | str,
    out_dir: Path | str | None = None,
    repo: Path | str | None = None,
) -> Proposals:
    """Draft checklist items from what recurred, for the owner to shape
    (F-127 AC-3).

    Reads only what the factory really stores: the L2 findings in
    ``<factory_root>/reports/<project>/<task>/<run_id>-a<N>.json`` and the
    owner's ``escalation_waiver`` entries in the project's approval ledger.
    A finding's identity is :func:`factory.l2.finding_key`; a waiver's is its
    escalation class — never its free-text evidence. A source is the task's
    PR when its queue names one, else the task, so every attempt and re-run
    of one PR counts once.

    A draft cites PR numbers (the sources a profile may carry) and is written
    only when its own trigger passes :func:`check_sources` against those
    sources; the rest are returned in ``dropped`` with the reason. Drafts go
    to ``<factory_root>/checklist/<project>/drafts/`` (or ``out_dir``),
    which no review reads: an item enters only through the owner's profile.
    """
    from factory.approvals import ApprovalLedger, ApprovalLedgerError
    from factory.escapes import EscapeError, project_repo
    from factory.l2 import L2Finding, finding_key

    result = Proposals(unreadable=unreadable_reports(factory_root, project))
    f_root = Path(factory_root)
    drafts_dir = (Path(out_dir) if out_dir is not None
                  else f_root / "checklist" / project / "drafts")
    if repo is None:
        try:
            repo = project_repo(f_root, project)  # the checkout the ledger recorded
        except EscapeError:
            repo = None
    repo = Path(repo) if isinstance(repo, str) else repo
    prs = _task_prs(repo)

    # identity -> {sources, text, files, kind}; source = "pr:<n>" or "task:<id>"
    candidates: dict[str, dict[str, Any]] = {}
    gate_files: dict[str, set[str]] = {}   # task -> files its L0 findings name

    def note(key: str, source: str, text: str, files: Iterable[str], kind: str) -> None:
        entry = candidates.setdefault(
            key, {"sources": set(), "text": text, "files": set(), "kind": kind})
        entry["sources"].add(source)
        entry["files"].update(f for f in files if isinstance(f, str) and f)

    for path in _stored_reports(factory_root, project):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue  # counted in result.unreadable, which the command prints
        if not isinstance(data, dict):
            continue
        task = path.parent.name
        source = f"pr:{prs[task]}" if task in prs else f"task:{task}"
        for layer in ("L0", "L2"):
            block = data.get(layer)
            findings = block.get("findings") if isinstance(block, dict) else None
            if not isinstance(findings, list):
                continue
            for raw in findings:
                if not isinstance(raw, dict):
                    continue
                text = str(raw.get("text") or "").strip()
                file = raw.get("file") if isinstance(raw.get("file"), str) else None
                if layer == "L0":
                    if file:
                        gate_files.setdefault(task, set()).add(file)
                    continue
                axis = raw.get("axis")
                if not text or axis not in ("spec", "standards"):
                    continue  # not a reviewer finding (an invalid-verdict marker)
                finding = L2Finding(
                    id=str(raw.get("id") or "R-1"), text=text, axis=axis,
                    severity=str(raw.get("severity") or "major"), file=file,
                    line=raw.get("line") if isinstance(raw.get("line"), int) else None,
                )
                note(finding_key(finding), source, _first_sentence(text),
                     [file] if file else [], "finding")

    ledger_file = f_root / "approvals" / f"{project}.jsonl"
    entries: list[dict] = []
    if ledger_file.is_file():
        try:
            entries = ApprovalLedger.for_project(f_root, project).entries()
        except (ApprovalLedgerError, OSError) as exc:
            # said, never skipped: without the ledger no waiver was counted
            result.unreadable_ledger = (
                f"approvals/{project}.jsonl — it could not be read, so no owner "
                f"waiver was counted: {exc}")
        for rec in entries:
            if not isinstance(rec, dict) or rec.get("kind") != "escalation_waiver":
                continue
            escalation = str(rec.get("escalation") or "").strip()
            task = str(rec.get("task_id") or "")
            if not escalation or not task:
                continue
            source = f"pr:{prs[task]}" if task in prs else f"task:{task}"
            note(f"waiver:{escalation}", source,
                 f"The owner waived the {escalation} escalation on earlier changes "
                 "— check that subject explicitly.",
                 gate_files.get(task, ()), "waiver")

    for key, info in sorted(candidates.items()):
        sources = sorted(info["sources"])
        if len(sources) < 2:
            continue  # seen in one PR or run only: nothing recurs
        tag = key.removeprefix("waiver:") if info["kind"] == "waiver" else key[:6]
        draft_id = f"draft-{_slugify(info['text'])}-{tag}"
        numbers = sorted({int(s[3:]) for s in sources if s.startswith("pr:")})
        if len(numbers) < 2:
            result.dropped.append(
                f"{draft_id}: recurred, but fewer than two of its sources have a "
                "PR number to cite")
            continue
        files = sorted(info["files"])
        if not files:
            result.dropped.append(f"{draft_id}: no file to trigger on")
            continue
        draft = {"id": draft_id, "trigger": {"paths": files},
                 "check": info["text"], "sources": numbers}
        problems = [*checklist_semantic_violations({"checklist": [draft]}, draft_id),
                    *check_sources({"checklist": [draft]}, repo, origin=draft_id)]
        if problems:
            result.dropped.append(problems[0])
            continue
        drafts_dir.mkdir(parents=True, exist_ok=True)
        out_path = drafts_dir / f"{draft_id}.yaml"
        out_path.write_text(yaml.safe_dump(draft, sort_keys=False), encoding="utf-8")
        result.written.append(out_path)
    return result
