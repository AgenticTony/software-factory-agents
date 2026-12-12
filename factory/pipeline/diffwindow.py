"""The diff window a review seat sees, and the text sections cut from it.

Moved whole from ``factory/orchestrator.py`` (F-55, S2b): what one review's
seats could see (:func:`review_files`), the bounds above which a review is
refused rather than thinned, and the sections a prompt or a record renders
from the change. This module imports only from the modules below it, never
from the orchestrator. ``_compact`` is a record helper that came along: the
prompts and the PR body read it beside the sections.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Callable, Sequence

from factory.gates import GateError, diff_file_changes
from factory.gates import git as hardened_git
from factory.l2 import ReviewFiles, parse_verdict, shown_in_full
from factory.siblings import diff_files, tracked_paths

_REVIEW_DIFF_CAP = 200_000


# F-124 AC-5: the bounds above which a review is refused, never thinned
# (owner-approved 2026-12-06). Past the prompt cap a seat reads the rest
# with tool calls inside a fixed turn budget, and coverage is the seat's
# own report: a change far past it, or one of so many files that its
# list alone fills the prompt, cannot be judged in one round. The largest
# changes merged in this repository's and JobFinderOS's last 50 PRs were
# 374,000 characters in 6 files and 170,000 in 32.
REVIEW_DIFF_LIMIT = 400_000     # characters of the full base...head diff
REVIEW_FILES_LIMIT = 400        # changed files
REVIEW_LIST_LIMIT = 60_000      # characters of the changed-file list section


_REVIEW_TOO_LARGE_NOTE = "too large to review in one round, split the task"


# F-124: how a change's status letter reads in a review prompt.
_STATUS_WORDS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed",
                 "C": "copied", "T": "type change"}


class ReviewTooLarge(Exception):
    """F-124 AC-5: the review was refused before any seat ran — the
    change is above one of :data:`REVIEW_DIFF_LIMIT`,
    :data:`REVIEW_FILES_LIMIT`, :data:`REVIEW_LIST_LIMIT`. The message
    names the measured size against each bound it is above. Raised by
    :func:`review_files`, so every review site refuses the same way."""


def _compact(report: dict | None, tail: int) -> dict | None:
    """A report dict with each command output cut to its last ``tail`` chars."""
    if report is None:
        return None
    clone = json.loads(json.dumps(report))
    for command in clone.get("commands") or []:
        out = command.get("output") or ""
        if len(out) > tail:
            command["output"] = f"[... {len(out) - tail} chars cut ...]\n" + out[-tail:]
    return clone


def outside_diff(root: Path, base_ref: str, head_ref: str
                  ) -> "Callable[[str | None], bool] | None":
    """F-94 AC-3: the parent's sibling rule for one reviewed diff — the
    :meth:`factory.siblings.DiffFiles.is_sibling` of ``base...head`` in
    the clone the reviewers read. Every review site and the eval hand
    it to :func:`factory.l2.settle_review_verdict`.

    Fail-closed: when git cannot answer (it just answered the same diff
    for the reviewers, so this is a should-not-happen), None — nothing
    is outside the diff, every finding keeps today's rules, and a
    sibling can at worst block, never a real defect slip."""
    try:
        return diff_files(root, base_ref, head_ref).is_sibling
    except GateError:
        return None


def review_diff(root: Path, base_ref: str, head_ref: str) -> str:
    """The diff a review reads: ``base...head`` through hardened git,
    raw — ONE command for every review site (the round, the final
    review, the arbiter, the accept round) and for
    :func:`review_files`, so the file list and the coverage check are
    always computed over the very text the prompt carries (F-124)."""
    return hardened_git(root, "diff", "--no-color", "--no-ext-diff",
                        f"{base_ref}...{head_ref}")


def _line_counter(root: Path, base_ref: str, head_ref: str,
                  delta_base: "str | None" = None
                  ) -> "Callable[[str, str], int | None]":
    """F-124: ``(path, "head" | "base" | "reviewed") -> line count`` over
    git's own blobs — the reviewed commits, never a checkout — and None
    when the file is not there to read. A submodule path holds no blob:
    its one line is the commit it points at. ``base`` is the merge-base
    (the base of ``base...head``, the copy a line the whole change
    removed keeps its number in); ``reviewed`` is the last reviewed
    commit (the base of a fix round's delta, the copy a line the fix
    round removed counts from). With no merge-base (two histories with
    no common ancestor) nothing at base is readable, and with no fix
    round nothing at the last reviewed commit: None, never a read of
    the index — which is what an empty ref would hand to ``git show``."""
    cache: dict = {}
    merge_base: list[str] = []

    def count(path: str, at: str) -> "int | None":
        key = (path, at)
        if key not in cache:
            ref = head_ref
            if at == "base":
                if not merge_base:
                    try:
                        merge_base.append(hardened_git(
                            root, "merge-base", base_ref, head_ref).strip())
                    except GateError:
                        merge_base.append("")   # nothing at base is readable, then
                ref = merge_base[0]
            elif at == "reviewed":
                ref = delta_base or ""
            if not ref:
                cache[key] = None
            else:
                try:
                    text = hardened_git(root, "show", f"{ref}:{path}", verbatim=True)
                except GateError:
                    # No blob there. A submodule (a commit object, mode
                    # 160000) is one line: the commit it points at.
                    try:
                        entry = hardened_git(root, "ls-tree", ref, "--", path)
                    except GateError:
                        entry = ""
                    cache[key] = 1 if entry.startswith("160000 ") else None
                else:
                    cache[key] = text.count("\n") + (
                        1 if text and not text.endswith("\n") else 0)
        return cache[key]

    return count


def _cut_out(changes: Sequence, diff: "str | None") -> frozenset:
    """F-124: the files whose hunks a diff text cut at the review cap
    does not show in full — every changed file minus the ones whose
    sections the kept text holds whole."""
    if diff is None or len(diff) <= _REVIEW_DIFF_CAP:
        return frozenset()
    named = [c.path for c in changes] + [c.old_path for c in changes if c.old_path]
    return frozenset(c.path for c in changes) - shown_in_full(
        diff[:_REVIEW_DIFF_CAP], named)


def _review_too_large(diff: str, files: ReviewFiles) -> "str | None":
    """F-124 AC-5: why this review is too large to judge — each bound it
    is above, with the measured size — or None when it is within them.
    ``diff`` is the FULL base...head diff (on a fix round, never the
    delta) and ``files`` its context; the list is measured as the prompt
    would render it. The bound refuses: nothing here skips, cuts or
    samples a file."""
    over = []
    if len(diff) > REVIEW_DIFF_LIMIT:
        over.append(f"the full diff is {len(diff):,} characters, above "
                    f"the {REVIEW_DIFF_LIMIT:,}-character bound")
    if len(files.changes) > REVIEW_FILES_LIMIT:
        over.append(f"the change touches {len(files.changes)} files, above "
                    f"the {REVIEW_FILES_LIMIT}-file bound")
    listed = len("\n".join(_changed_files_section(files)))
    if listed > REVIEW_LIST_LIMIT:
        over.append(f"the changed-file list is {listed:,} characters, above "
                    f"the {REVIEW_LIST_LIMIT:,}-character bound")
    return "; ".join(over) if over else None


def review_files(root: Path, base_ref: str, head_ref: str,
                 diff: "str | None" = None, *, delta_base: "str | None" = None,
                 delta: "str | None" = None) -> ReviewFiles:
    """F-124: what one review's seats could see, and where a finding may
    point (:class:`factory.l2.ReviewFiles`) — built ONCE per review and
    handed to :func:`review_prompt` and to the parse, so the file list a
    seat reads is the list its verdict is checked against. Every review
    site builds it this way: the round, the final review, the accept
    round and the seeded eval.

    The changed files come from :func:`factory.gates.diff_file_changes`
    (status, old path, line counts), the head tree from
    :func:`factory.siblings.tracked_paths`, and the files the prompt
    will not show in full from the diff text the prompt carries, cut at
    :data:`_REVIEW_DIFF_CAP`. A fix round passes its delta (``delta_base``
    is the last reviewed sha): the delta's files are listed beside the
    full diff's, and a seat must account for what EITHER cut hid.

    Raises:
        GateError: As the diff read before it does when git cannot
            answer. The round then ends through the driver's error path —
            never a review without its file list.
        ReviewTooLarge: F-124 AC-5 — the review is above a bound
            (:func:`_review_too_large`). Every site refuses before it
            starts a seat.
    """
    if diff is None:
        diff = review_diff(root, base_ref, head_ref)
    changes = diff_file_changes(root, base_ref, head_ref)
    delta_changes: list = []
    if delta is not None and delta_base is not None:
        delta_changes = diff_file_changes(root, delta_base, head_ref)
    files = ReviewFiles.of(
        changes, tracked_paths(root, head_ref),
        unshown_full=_cut_out(changes, diff),
        unshown_delta=_cut_out(delta_changes, delta),
        root=root, base=base_ref, head=head_ref, delta_base=delta_base,
        delta_changes=delta_changes,
        line_count=_line_counter(root, base_ref, head_ref, delta_base))
    too_large = _review_too_large(diff, files)
    if too_large is not None:
        raise ReviewTooLarge(f"{_REVIEW_TOO_LARGE_NOTE}: {too_large}")
    return files


def _changed_file_entries(changes: Sequence) -> list[dict]:
    """F-124: the changed files as a review prompt lists them — path,
    status (a rename with its old path), added and removed line counts —
    straight from ``diff_file_changes``, the one reader every gate
    shares."""
    entries = []
    for change in changes:
        entry = {"path": change.path,
                 "status": _STATUS_WORDS.get(change.status, change.status),
                 "added": len(change.added_lines),
                 "removed": len(change.removed_lines)}
        if change.old_path:
            entry["old_path"] = change.old_path
        entries.append(entry)
    return entries


def _changed_files_section(files: "ReviewFiles | None") -> list[str]:
    """F-124 AC-1: the prompt section naming EVERY changed file, never
    cut, whatever the diff's size — on a fix round the delta's list
    beside the full diff's. The list rides as JSON in its fence: a path
    is data (one holding a newline or a fence of its own stays one
    string)."""
    if files is None:
        return []
    parts = ["", "## Changed files", "",
             "Every file this change touches, whether or not the diff below "
             "shows all of it:", ""]
    if files.delta_changes:
        parts += ["In the delta since the last review (primary scope):", "",
                  "```json",
                  json.dumps(_changed_file_entries(files.delta_changes),
                             indent=2, ensure_ascii=False),
                  "```", "",
                  "In the full diff (base...head):", ""]
    parts += ["```json",
              json.dumps(_changed_file_entries(files.changes),
                         indent=2, ensure_ascii=False),
              "```", ""]
    return parts


def _unshown_section(files: "ReviewFiles | None", *,
                     delta: bool = True) -> list[str]:
    """F-124 AC-1: the prompt section naming each file whose hunks a cut
    text does not show in full, and how to read it — placed before the
    text it describes, and worded for the text that was actually cut:
    the full diff, the fix round's delta, or each in its own terms. A
    file both cuts hide is listed once, under the full diff's. ``delta``
    False is for a seat that is handed the full diff alone (the
    arbiter): it is told nothing about a delta it cannot see. Nothing
    when nothing it describes was cut."""
    if files is None:
        return []
    full = sorted(files.unshown_full)
    in_both = sorted(files.unshown_delta & files.unshown_full) if delta else []
    delta_only = sorted(files.unshown_delta - files.unshown_full) if delta else []
    if not full and not delta_only:
        return []
    parts = ["", "## Files not shown in full", ""]
    if full:
        parts += [
            "The full diff below was cut, so these files' changes are not all "
            "in it:",
            "", "```json", json.dumps(full, ensure_ascii=False), "```", "",
            "Review each one anyway: read its change with "
            f"`git diff {files.base}...{files.head} -- <path>` (read-only; a "
            "renamed file: give both paths), and list every one of them in your "
            "verdict's `reviewed_files`.",
        ]
        if in_both:
            parts += [
                "",
                "The delta below was cut too, so the fix round's own changes "
                "to these of them are not all in it:",
                "", "```json", json.dumps(in_both, ensure_ascii=False), "```", "",
                "For what the fix round itself changed in a file, read "
                f"`git diff {files.delta_base}...{files.head} -- <path>`.",
            ]
    if delta_only and full:
        parts.append("")
    if delta_only:
        parts += [
            "The delta below was cut, so the fix round's own changes to these "
            "files are not all in it:",
            "", "```json", json.dumps(delta_only, ensure_ascii=False), "```", "",
            "Review each one anyway: read its change with "
            f"`git diff {files.delta_base}...{files.head} -- <path>` (read-only), "
            "and list every one of them in your verdict's `reviewed_files`.",
        ]
    parts.append("")
    return parts


def _checklist_section(checklist: Sequence[dict] | None) -> list[str]:
    """F-127: matched reliability checklist items listed by id under their own heading."""
    if not checklist:
        return []
    lines = [
        "",
        "## Reliability checklist (answer every item)",
        "",
        'Answer every item below in `"checklist": {"<id>": "held" | "broken" | "n/a"}`. '
        'Any `"broken"` answer MUST be backed by a finding naming that item id in '
        '`"checklist"` with a file and line inside the changed files.',
        "",
    ]
    for item in checklist:
        lines.append(f"- `{item['id']}`: {item['check']}")
    return lines


def _cut_note(file: object, files: "ReviewFiles | None") -> list[str]:
    """F-124: the lines a verifier prompt adds when the diff it carries
    was cut before the ONE finding's own file — the session reads that
    change itself before it votes (a vote on a hunk the prompt never
    showed is a vote on nothing). Nothing when the file is shown in full,
    sits outside the diff, or the finding names no file."""
    if files is None or not isinstance(file, str) or not file.strip():
        return []
    rel = files.resolve(file)
    if rel is None:
        return []
    name = files.renamed.get(rel, rel)
    # A rename shows as one only when both of its paths are named.
    paths = [old for old, new in files.renamed.items() if new == name] + [name]
    command = " ".join(shlex.quote(path) for path in paths)
    if name in files.unshown_full:
        return ["", "The diff above was cut before this finding's file, so it "
                "is not shown in full: read its change first (read-only) — "
                f"`git diff {files.base}...{files.head} -- {command}`.", ""]
    if name in files.unshown_delta:
        return ["", "The delta above was cut before this finding's file, so it "
                "is not shown in full: read the round's change first "
                f"(read-only) — `git diff {files.delta_base}...{files.head} "
                f"-- {command}`.", ""]
    return []


def _missed_the_cut(session, files: "ReviewFiles | None") -> bool:
    """F-124: whether a COMPLETED seat's verdict does not account for the
    files its prompt did not show in full — read off the parse the
    round already made the same way (the flag, not the error text)."""
    return bool(session.status == "completed"
                and parse_verdict(session.result, files=files).uncovered)
