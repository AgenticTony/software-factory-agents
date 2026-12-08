"""Diff-triggered reliability checklist (F-127).

One matcher (:func:`matched_items`), one diff parser (:func:`changes_from_diff`),
offline load-time source verification (:func:`checklist_semantic_violations`),
proposal drafting (:func:`propose_drafts`), and staleness reporting
(:func:`stale_items`).
"""
from __future__ import annotations

import json
import re
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

from factory.gates import scope_matches

VALID_ANSWERS = ("held", "broken", "n/a")
DEFAULT_STALE_DAYS = 90
_PR_STR_RE = re.compile(r"^#?([1-9][0-9]*)$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")

# B1: per-process caches keyed by (resolved_repo_path, head_or_commit_sha)
_COMMITS_CACHE: dict[tuple[str, str], list[dict[str, str]]] = {}
_DIFF_CACHE: dict[tuple[str, str], DiffChanges] = {}


@dataclass(frozen=True)
class DiffChanges:
    """The changed-files and added-lines view a review sees."""

    changed_files: tuple[str, ...]
    added_lines: tuple[str, ...]
    added_by_file: tuple[tuple[str, tuple[str, ...]], ...] = ()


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


def _diff_for_commit(repo: Path, sha: str) -> str:
    """Return the unified diff for commit ``sha`` using hardened git flags (N2)."""
    base_cmd = [
        "git", "-C", str(repo),
        "-c", "diff.mnemonicPrefix=false",
        "-c", "core.quotePath=false",
    ]
    parent_check = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{sha}^1"],
        capture_output=True,
        text=True,
    )
    if parent_check.returncode == 0:
        cmd = [*base_cmd, "diff", "--no-color", "--no-ext-diff", f"{sha}^1", sha]
    else:
        cmd = [*base_cmd, "show", "--no-color", "--no-ext-diff", "--format=", sha]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return proc.stdout


def _repo_head_sha(repo: Path) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _is_shallow_repo(repo: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--is-shallow-repository"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _resolve_repo_root(
    data: dict[str, Any],
    origin: str,
    repo_root: Path | str | None,
) -> Path | None:
    """Determine the local git repo holding the profile (never repo.path)."""
    if repo_root is not None:
        return Path(repo_root)
    origin_path = Path(origin)
    if origin_path.exists():
        resolved = origin_path.resolve()
        candidate = (
            resolved.parent.parent
            if resolved.parent.name == ".factory"
            else resolved.parent
        )
        if (candidate / ".git").exists():
            return candidate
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
    """Validate ``profile["checklist"]`` load-time semantics (F-127 AC-1).

    Makes NO git call and NO filesystem call: checks unique ids,
    ``trigger.paths`` globs via :func:`factory.contract.scope_pattern_error`,
    ``trigger.added`` regexes via :func:`re.compile`, and that each source is
    a PR number or commit sha.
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


def check_sources(
    profile: dict[str, Any],
    repo: Path | str,
    *,
    origin: str = "<profile>",
) -> list[str]:
    """Check against local git history in ``repo`` that every checklist item's
    sources (PR numbers or commit shas) resolve and its trigger matches at least
    one of its own sources' diffs (F-127 AC-1).

    Called by ``factory approve --profile``, ``factory doctor``, and run start.
    Never reads ``profile["repo"]["path"]``.
    """
    from factory.status import StatusError, _merge_commit_for, git_commits

    items = profile.get("checklist")
    if not isinstance(items, list) or not items:
        return []

    repo_path = Path(repo)
    violations: list[str] = []
    commits_loaded = False
    commits: list[dict[str, str]] | None = None
    commits_error: str | None = None
    shallow: bool | None = None

    def _is_shallow() -> bool:
        nonlocal shallow
        if shallow is None:
            shallow = _is_shallow_repo(repo_path)
        return shallow

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or f"checklist[{idx}]")
        trigger = item.get("trigger")
        sources = item.get("sources")
        if not isinstance(trigger, dict) or not isinstance(sources, list) or not sources:
            continue

        resolved_diffs: list[DiffChanges] = []
        for src in sources:
            pr_num = _parse_pr_source(src)
            sha_src = _parse_sha_source(src) if pr_num is None else None
            commit_sha: str | None = None

            if pr_num is not None:
                if not commits_loaded:
                    commits_loaded = True
                    if not (repo_path / ".git").exists():
                        commits_error = "no local git repository available"
                    else:
                        repo_key = str(repo_path.resolve())
                        head_sha = _repo_head_sha(repo_path)
                        cache_key = (repo_key, head_sha) if head_sha else None
                        if cache_key and cache_key in _COMMITS_CACHE:
                            commits = _COMMITS_CACHE[cache_key]
                        else:
                            try:
                                commits = git_commits(repo_path)
                                if cache_key:
                                    _COMMITS_CACHE[cache_key] = commits
                            except StatusError as exc:
                                commits_error = str(exc)
                if commits is None:
                    violations.append(
                        f"{origin}: checklist item {item_id!r} source PR {src!r} "
                        f"cannot be resolved ({commits_error}) (F-127)"
                    )
                    continue
                mc = _merge_commit_for(commits, pr_num)
                if mc is None:
                    if _is_shallow():
                        violations.append(
                            f"{origin}: checklist item {item_id!r} — the checkout "
                            f"is shallow; source PR {pr_num}'s merge commit is not "
                            f"in its history (F-127)"
                        )
                    else:
                        violations.append(
                            f"{origin}: checklist item {item_id!r} source PR {src!r} "
                            f"not found in local git history (F-127)"
                        )
                    continue
                commit_sha = mc["sha"]
            elif sha_src is not None:
                if not (repo_path / ".git").exists():
                    violations.append(
                        f"{origin}: checklist item {item_id!r} source commit "
                        f"{sha_src!r} cannot be resolved (no local git repository "
                        "available) (F-127)"
                    )
                    continue
                verify = subprocess.run(
                    ["git", "-C", str(repo_path), "rev-parse", "--verify", f"{sha_src}^{{commit}}"],
                    capture_output=True,
                    text=True,
                )
                if verify.returncode != 0:
                    if _is_shallow():
                        violations.append(
                            f"{origin}: checklist item {item_id!r} — the checkout "
                            f"is shallow; source commit {sha_src!r} is not in its "
                            f"history (F-127)"
                        )
                    else:
                        violations.append(
                            f"{origin}: checklist item {item_id!r} source commit "
                            f"{sha_src!r} not found in local git history (F-127)"
                        )
                    continue
                commit_sha = verify.stdout.strip()
            else:
                violations.append(
                    f"{origin}: checklist item {item_id!r} source {src!r} "
                    "must be a PR number or commit sha (F-127)"
                )
                continue

            diff_key = (str(repo_path.resolve()), commit_sha)
            if diff_key in _DIFF_CACHE:
                resolved_diffs.append(_DIFF_CACHE[diff_key])
            else:
                try:
                    diff_text = _diff_for_commit(repo_path, commit_sha)
                except (subprocess.CalledProcessError, OSError) as exc:
                    violations.append(
                        f"{origin}: checklist item {item_id!r} source {src!r} "
                        f"diff unreadable: {exc} (F-127)"
                    )
                    continue
                dc = changes_from_diff(diff_text)
                _DIFF_CACHE[diff_key] = dc
                resolved_diffs.append(dc)

        if resolved_diffs and not any(
            trigger_matches(trigger, dc) for dc in resolved_diffs
        ):
            violations.append(
                f"{origin}: checklist item {item_id!r} trigger matches none of "
                f"its own sources ({sources!r}) — dead trigger refused (F-127)"
            )

    return violations


def build_checklist_records(
    matched: Sequence[dict[str, Any]],
    answers: dict[str, str],
    *,
    at: str | None = None,
) -> list[dict[str, Any]]:
    """Build structured per-item match/answer records for the stored report (AC-4)."""
    stamp = at or datetime.now(timezone.utc).isoformat()
    records: list[dict[str, Any]] = []
    for item in matched:
        item_id = str(item["id"])
        records.append(
            {
                "id": item_id,
                "matched": True,
                "answer": answers.get(item_id, "n/a"),
                "at": stamp,
            }
        )
    return records


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:48] or "item"


_ATTEMPT_SUFFIX_RE = re.compile(r"-a[0-9]+$")


def _source_id_for_report(report_path: Path, data: dict[str, Any]) -> int | str:
    """Derive a run's source identity from the report (A2).

    Real stored reports carry L0/L1/L2/judged_tree and are named ``<run_id>-a<N>.json``.
    Strip the ``-a<N>`` attempt suffix so two attempts of ONE run count as ONE source.
    """
    pr = data.get("pr")
    if isinstance(pr, int) and not isinstance(pr, bool):
        return pr
    run_id = data.get("run_id")
    if isinstance(run_id, str) and run_id.strip():
        return run_id.strip()
    return _ATTEMPT_SUFFIX_RE.sub("", report_path.stem)


def propose_drafts(
    project: str,
    *,
    factory_root: Path | str | None = None,
    out_dir: Path | str | None = None,
) -> list[Path]:
    """Draft checklist items from findings/waivers recurring in >=2 PRs/runs (AC-3).

    Reads L2 findings from ``<factory_root>/reports/<project>`` (stripping ``-aN``
    so multiple attempts of one run count as one source) and ``escalation_waiver``
    entries from ``ApprovalLedger.for_project(factory_root, project)`` (A3).
    Writes drafts to ``<factory_root>/checklist/<project>/drafts/`` (or ``out_dir``).
    Nothing in the review path ever reads ``drafts/``.
    """
    from factory.approvals import ApprovalLedger, ApprovalLedgerError
    from factory.l2 import L2Finding, finding_key

    f_root = Path(factory_root) if factory_root is not None else Path.home() / "factory"
    reports_root = f_root / "reports" / project
    drafts_dir = (
        Path(out_dir)
        if out_dir is not None
        else f_root / "checklist" / project / "drafts"
    )

    # key -> {"sources": set[int | str], "sample": dict}
    occurrences: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"sources": set(), "sample": None}
    )

    if reports_root.is_dir():
        for report_path in sorted(reports_root.rglob("*.json")):
            try:
                data = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            source_id = _source_id_for_report(report_path, data)

            # Collect L2 findings
            l2_block = data.get("L2")
            raw_findings_val = l2_block.get("findings") if isinstance(l2_block, dict) else None
            raw_findings = raw_findings_val if isinstance(raw_findings_val, list) else []
            for rf in raw_findings:
                if not isinstance(rf, dict):
                    continue
                text = str(rf.get("text") or "").strip()
                if not text:
                    continue
                f_obj = L2Finding(
                    id=str(rf.get("id") or "R-1"),
                    text=text,
                    axis=str(rf.get("axis") or "spec"),
                    severity=str(rf.get("severity") or "major"),
                    file=rf.get("file") if isinstance(rf.get("file"), str) else None,
                    line=rf.get("line") if isinstance(rf.get("line"), int) else None,
                )
                key = finding_key(f_obj)
                entry = occurrences[key]
                entry["sources"].add(source_id)
                if entry["sample"] is None:
                    entry["sample"] = {
                        "file": f_obj.file,
                        "text": text,
                    }

    # A3: read real escalation_waiver entries from the project's approval ledger
    ledger_path = f_root / "approvals" / f"{project}.jsonl"
    if ledger_path.is_file():
        try:
            ledger = ApprovalLedger.for_project(f_root, project)
            for rec in ledger.entries():
                if rec.get("kind") != "escalation_waiver":
                    continue
                esc = str(rec.get("escalation") or "").strip()
                ev = str(rec.get("evidence") or "").strip()
                text = f"{esc}: {ev}".strip(": ")
                if not text:
                    continue
                waiver_src = str(rec.get("sha") or rec.get("task_id") or "")
                if not waiver_src:
                    continue
                f_obj = L2Finding(
                    id="W-1",
                    text=text,
                    axis="waiver",
                    severity="note",
                )
                key = finding_key(f_obj)
                entry = occurrences[key]
                entry["sources"].add(waiver_src)
                if entry["sample"] is None:
                    entry["sample"] = {"file": None, "text": text}
        except (ApprovalLedgerError, OSError):
            pass

    written: list[Path] = []
    for key, info in sorted(occurrences.items()):
        sources = sorted(info["sources"], key=str)
        if len(sources) < 2:
            continue
        drafts_dir.mkdir(parents=True, exist_ok=True)
        sample = info["sample"] or {}
        text = str(sample.get("text") or "")
        item_id = f"draft-{_slugify(text)}-{key[:6]}"
        trigger: dict[str, Any] = {}
        if sample.get("file"):
            trigger["paths"] = [sample["file"]]
        else:
            trigger["added"] = [re.escape(text[:30])]
        draft_payload = {
            "id": item_id,
            "trigger": trigger,
            "check": text,
            "sources": sources,
        }
        out_path = drafts_dir / f"{item_id}.yaml"
        out_path.write_text(
            yaml.safe_dump(draft_payload, sort_keys=False),
            encoding="utf-8",
        )
        written.append(out_path)
    return written


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def stale_items(
    project: str,
    profile: dict[str, Any],
    *,
    days: int = DEFAULT_STALE_DAYS,
    factory_root: Path | str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return checklist items in ``profile`` with no match in the last ``days`` days (AC-4)."""
    items = profile.get("checklist")
    if not isinstance(items, list) or not items:
        return []

    f_root = Path(factory_root) if factory_root is not None else Path.home() / "factory"
    reports_root = f_root / "reports" / project
    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=days)

    last_matched: dict[str, datetime] = {}
    if reports_root.is_dir():
        for report_path in sorted(reports_root.rglob("*.json")):
            try:
                data = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            l2_block = data.get("L2")
            records = (
                l2_block.get("checklist_records")
                if isinstance(l2_block, dict)
                else None
            )
            if not isinstance(records, list):
                continue
            fallback_dt = _parse_iso(data.get("finished_at") or data.get("started_at"))
            for rec in records:
                if not isinstance(rec, dict) or not rec.get("matched"):
                    continue
                item_id = rec.get("id")
                if not isinstance(item_id, str):
                    continue
                dt = _parse_iso(rec.get("at")) or fallback_dt
                if dt is None:
                    continue
                prev = last_matched.get(item_id)
                if prev is None or dt > prev:
                    last_matched[item_id] = dt

    stale: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        item_id = item["id"]
        seen = last_matched.get(item_id)
        if seen is None or seen < cutoff:
            stale.append(
                {
                    "id": item_id,
                    "last_matched": seen.isoformat() if seen is not None else None,
                    "check": item.get("check", ""),
                }
            )
    return stale
