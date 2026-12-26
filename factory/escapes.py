"""Escape cases and controls — the eval's real-miss store (F-125).

The seeded eval (F-16) grades the validator on bugs the factory invented.
This module holds the other half: the changes the factory really PASSED
and should not have. An ESCAPE is one of them, with the owner's
one-sentence answer key; a CONTROL is a merged change that stayed clean,
the measure of over-flagging. ``factory eval`` runs both through its own
runner (the eval module's ``run_seed``), and a grader seat — on a model no
reviewer runs — credits a reviewer finding only when its text names the
answer.

What lives here, and what deliberately does not:

* **The store.** ``<factory-root>/eval/escapes/<project>.jsonl``, one
  case per line, validated against ``escape.schema.json`` on every load.
  It lives under the factory root and never in a project repo: escape
  answers are the eval's answer key, and a session that could read them
  could learn them. An invalid line refuses the eval NAMING THE LINE.
* **Locating a change by its tree.** Runs record no head or base sha;
  the stored report records the TREE the review judged (F-117). The case
  is the commit on the run's published branch or its PR's head ref whose
  tree equals it — never the branch's or the PR's final head, which a
  later fix commit can move past the defect.
* **The split.** :func:`split_for` is a pure function of the case id; the
  split is recorded at creation and never re-drawn (a line whose split
  disagrees with its id's hash refuses the load).
* **The grader's text.** :func:`grading_prompt` builds the one prompt the
  grader is given (the answer key and ONE finding's file, line and text)
  and :func:`parse_grade` reads its reply. Both take strings.

This module reads no session record and runs no seat. Reviewer and grader
text — and the F-43 scrub the grader's input goes through before it
reaches another provider — live in the eval module, which the egress
tripwire watches (``tests/test_f43.py``); this module is the same class
as :mod:`factory.l2`, parse machinery over strings. It runs git
READ-ONLY against the checkout the approval ledger records for a
project, and the only thing it writes is the store.
"""

from __future__ import annotations

import errno
import functools
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import jsonschema
from jsonschema.exceptions import best_match

from factory import approvals, gitcmd, status
from factory.contract import SCHEMA_DIR, ContractError, load_tasks
from factory.gates import GateError, git_rc
from factory.gates import git as hardened_git
from factory.lifecycle import accept_repo, read_validator_report
from factory.profile import load_profile
from factory.publish import RemoteCallTimeout, remote_call
from factory.runs import (
    RUN_ID_RE,
    ProjectSlugError,
    project_component,
)

__all__ = [
    "DEFAULT_CLEAN_DAYS", "EscapeError", "STAGES", "TEST_SHARE",
    "add_control", "add_escape", "assert_outside_allowlists",
    "case_id_control", "case_id_escape", "clean_days", "grading_prompt",
    "load_cases", "locate_run", "parse_grade", "project_repo",
    "split_for", "store_path",
]


class EscapeError(RuntimeError):
    """A case cannot be recorded, a store cannot be read, or a store sits
    where a session could reach it. The message is for humans: it names
    the run, the ref, the commit or the line at fault."""


# The stages recall is reported at (a found answer: raised by any seat,
# kept by the verifier, failing the final verdict).
STAGES = ("raw", "verified", "final")
# How many days a merged change must stay untouched to be a control,
# when the profile's ``eval.clean_days`` says nothing.
DEFAULT_CLEAN_DAYS = 30
# The share of case ids that fall in the held-out split. Half: escapes
# are rare by design (each is a defect that got past the factory), so a
# smaller held-out share would leave the split a round of one case for a
# long time; the cost is a train split of the same small size.
TEST_SHARE = 0.5

SCHEMA_PATH = SCHEMA_DIR / "escape.schema.json"
_SHA = re.compile(r"[0-9a-f]{40}")
# The attempt number in a stored report's name, ``<run_id>-aN.json``.
_ATTEMPT_NO = re.compile(r"[0-9]+")
# The schema document the validator was built from (kept beside it so a
# rule can read a pattern off the ONE source).
_SCHEMA_DOCUMENT: dict = {}


# ------------------------------------------------------------- the store --


def store_path(factory_root: Path | str, project: str) -> Path:
    """Where a project's cases live: ``<factory-root>/eval/escapes/
    <project>.jsonl``. The project is a validated slug (it names a file
    under the factory root).

    This module holds no default factory root of its own: its callers
    (the eval and the CLI — the modules whose default the suite pins)
    resolve one, so nothing here can reach the owner's real ``~/factory``
    behind a test's back (the F-63 factory-root pin)."""
    root = Path(factory_root)
    return root / "eval" / "escapes" / f"{project_component(project)}.jsonl"


def split_for(case_id: str) -> str:
    """A case's split — ``test`` or ``train`` — as a fixed hash of its id.

    The one function that assigns a split. It uses sha256, not Python's
    ``hash`` (which is salted per process): the same id is the same split
    in every process, on every machine, for as long as :data:`TEST_SHARE`
    stands. A case records its split at creation and the store refuses a
    line whose split disagrees with this.
    """
    digest = hashlib.sha256(case_id.encode("utf-8")).hexdigest()
    return "test" if int(digest[:8], 16) < TEST_SHARE * 0x1_0000_0000 else "train"


def case_id_escape(run_id: str, answer: str, file: str,
                   line: int | None) -> str:
    """An escape case's id: the run and a hash of its answer. Two defects
    in one change are two cases; the same defect twice is the same id.
    It names no defect — it reaches a seat as the contract id and the
    branch name of the recreated change."""
    material = json.dumps([file, line, answer], ensure_ascii=False,
                          separators=(",", ":"))
    tail = hashlib.sha256(material.encode("utf-8")).hexdigest()[:8]
    return f"esc-{run_id}-{tail}"


def case_id_control(base: str, head: str) -> str:
    """A control's id: its base and head commits."""
    return f"ctl-{base[:12]}-{head[:12]}"


class _DuplicateKey(Exception):
    """A JSON object spelled one key twice (the last would win silently)."""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise _DuplicateKey(key)
        out[key] = value
    return out


@functools.lru_cache(maxsize=1)
def _validator() -> jsonschema.Draft202012Validator:
    """The store's validator (the draft's format checker, as every
    factory validator carries it — F-49)."""
    try:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EscapeError(
            f"the escape store's schema cannot be read ({SCHEMA_PATH}): {exc}"
        ) from exc
    _SCHEMA_DOCUMENT.clear()
    _SCHEMA_DOCUMENT.update(schema)
    return jsonschema.Draft202012Validator(
        schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER)


def load_cases(factory_root: Path | str,
               project: str | None = None) -> list[dict]:
    """Every stored case — one project's, or every project's — validated.

    Each line is one case: it must parse, validate against
    ``escape.schema.json``, carry a split that agrees with its id's hash,
    and name an id no earlier line names. The first line that fails
    refuses the whole read, and the message names that line.

    Args:
        factory_root: The factory root.
        project: One project's store only (a slug); ``None`` reads every
            store under ``<factory-root>/eval/escapes/``.

    Returns:
        The cases in file order (a project with no store has none).

    Raises:
        EscapeError: A store cannot be read, or a line is invalid.
    """
    root = Path(factory_root)
    if project is not None:
        paths = [store_path(root, project)]
    else:
        folder = root / "eval" / "escapes"
        if folder.is_symlink():
            raise EscapeError(_SYMLINK.format(folder))
        paths = sorted(folder.glob("*.jsonl")) if folder.is_dir() else []
    cases: list[dict] = []
    seen: dict[str, str] = {}
    for path in paths:
        if path.is_symlink() or path.parent.is_symlink():
            raise EscapeError(_SYMLINK.format(path))
        if not path.exists():
            continue
        text = _read_store(path)
        # A case is ONE line, ended by a real newline only. Python's
        # ``splitlines`` would also end one at U+2028, U+2029 or NEL —
        # characters a copied sentence carries and JSON writes raw.
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()                      # the file's final newline
        for number, line in enumerate(lines, start=1):
            where = f"{path} line {number}"
            if not line.strip():
                raise EscapeError(
                    f"{where}: an empty line is no case (the store holds "
                    "one case per line)")
            try:
                case = json.loads(line)
            except ValueError as exc:
                # The parser's own words, never the line's.
                raise EscapeError(
                    f"{where}: not JSON ({str(exc)[:120]})") from None
            error = best_match(_validator().iter_errors(case))
            if error is not None:
                at = "/".join(str(part) for part in error.absolute_path) or "<root>"
                raise EscapeError(
                    f"{where}: schema violation at {at} — {error.message}")
            assert isinstance(case, dict)  # the schema typed it an object
            case_id = str(case["id"])
            earlier = seen.get(case_id)
            if earlier is not None:
                raise EscapeError(
                    f"{where}: case {case_id} is already recorded ({earlier})")
            drawn = split_for(case_id)
            if case["split"] != drawn:
                raise EscapeError(
                    f"{where}: case {case_id} records split {case['split']!r}, "
                    f"but a fixed hash of its id gives {drawn!r} — the split "
                    "is fixed at creation and never re-drawn")
            seen[case_id] = where
            cases.append(case)
    return cases


def _append(root: Path, project: str, case: dict) -> None:
    """Add one case to its project's store. The store is read first (an
    invalid line refuses here too, and a case is never recorded twice)."""
    for known in load_cases(root, project):
        if known["id"] == case["id"]:
            raise EscapeError(
                f"case {case['id']} is already recorded — the same defect of "
                "the same change is one case")
    path = store_path(root, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    _append_line(path, json.dumps(case, sort_keys=True, ensure_ascii=False) + "\n")


def _append_line(path: Path, line: str) -> None:
    """One case, one line, appended to the store. The KERNEL refuses a
    symlink at the path (``O_NOFOLLOW``): a link planted there — before
    the call or between any check and the open — is never written
    through. (The read side refuses a symlinked store first:
    :func:`load_cases`, which every append goes through.)"""
    try:
        descriptor = os.open(
            path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    except OSError as exc:
        why = " — it is a symlink, refused" if exc.errno == errno.ELOOP else ""
        raise EscapeError(
            f"the escape store {path} cannot be written{why}: {exc}") from exc
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


_SYMLINK = (
    "the escape store {} is a symlink — refused: the factory reads and "
    "writes it only as a regular file under the factory root")


def _read_store(path: Path) -> str:
    """A store file's text, opened without following a symlink."""
    try:
        with os.fdopen(
                os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "r",
                encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise EscapeError(
            f"the escape store {path} cannot be read: {exc}") from exc


def case_id_ok(case_id: object) -> bool:
    """Whether ``case_id`` has the store's id shape — read off the ONE
    source, the schema (a case id names a directory under the factory
    root, so nothing that is not the schema's shape ever becomes one)."""
    _validator()
    pattern = _SCHEMA_DOCUMENT["properties"]["id"]["pattern"]
    return isinstance(case_id, str) and re.fullmatch(pattern, case_id) is not None


# -------------------------------------------------- the project's checkout --


def project_repo(factory_root: Path | str, project: str) -> Path:
    """The project's checkout, as its profile approval recorded it.

    The approval ledger is the one place the factory records a project's
    repo (``approvals.recorded_repos``); the path is accepted under the
    lifecycle's strict rule (:func:`factory.lifecycle.accept_repo` — no
    symlink component, absolute, resolved, an existing directory).

    Raises:
        EscapeError: The project is not a slug; no approval recorded a
            repo for it; or the recorded path is refused.
    """
    root = Path(factory_root)
    try:
        project = project_component(project)
    except ProjectSlugError as exc:
        raise EscapeError(str(exc)) from exc
    for recorded in approvals.recorded_repos(root):
        if recorded.project != project:
            continue
        if recorded.error is not None:
            raise EscapeError(
                f"project {project!r}: its approval ledger refused to load — "
                f"{recorded.error}")
        repo, error = accept_repo(recorded.repo_path, claimed={}, home=Path.home())
        if repo is None:
            raise EscapeError(
                f"project {project!r}: {error} — approve its profile once "
                "(`factory approve --profile`) so the ledger records the repo")
        return repo
    raise EscapeError(
        f"the factory records no repo for project {project!r}: approve its "
        "profile once (`factory approve --profile`) so the ledger records it")


def _profile(repo: Path) -> dict:
    """The project's profile as committed in its checkout (a read-only
    load: no registry check, as approve and the dashboard load it)."""
    try:
        return load_profile(repo / ".factory" / "project.yaml")
    except (ContractError, OSError) as exc:
        raise EscapeError(
            f"project {repo}: its profile does not load — {exc}") from exc


def clean_days(profile: Mapping[str, Any]) -> int:
    """The profile's ``eval.clean_days`` (the schema types it a whole
    number >= 1), else :data:`DEFAULT_CLEAN_DAYS`."""
    days = (profile.get("eval") or {}).get("clean_days")
    return days if isinstance(days, int) and not isinstance(days, bool) \
        and days >= 1 else DEFAULT_CLEAN_DAYS


# ------------------------------------------------------------------- git --


def _git(repo: Path, *args: str) -> str:
    try:
        return hardened_git(repo, *args).strip()
    except GateError as exc:
        raise EscapeError(f"git refused in {repo}: {exc}") from exc


def _resolves(repo: Path, ref: str) -> str | None:
    """The commit ``ref`` names, or None when git cannot resolve it.
    ``--end-of-options``: a ref is never read as an option."""
    target = f"{ref}^{{commit}}"
    if git_rc(repo, "rev-parse", "--verify", "--quiet", "--end-of-options",
              target) != 0:
        return None
    return _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options",
                target)


def _holds(repo: Path, what: str) -> bool:
    """Whether the repo holds the object ``what`` names (a commit, or a
    commit's path)."""
    return git_rc(repo, "cat-file", "-e", "--", what) == 0


def _is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return git_rc(repo, "merge-base", "--is-ancestor", older, newer) == 0


def _ref_sha(repo: Path, ref: str, flag: str) -> str:
    sha = _resolves(repo, ref)
    if sha is None:
        raise EscapeError(
            f"refs git cannot resolve: {flag} {ref!r} names no commit in "
            f"{repo}")
    return sha


def _remote_name(repo: Path, remote: str) -> str:
    """The checkout's own name for the profile's remote: the configured
    remote whose URL it is, else the name itself when the checkout has
    one so called, else ``origin``. A profile names the remote however
    its owner wrote it — the real ones name a URL, which is no ref."""
    names = _git(repo, "remote").split()
    for name in names:
        if git_rc(repo, "remote", "get-url", "--", name) == 0:
            url = _git(repo, "remote", "get-url", "--", name)
            if url == remote:
                return name
    if remote in names:
        return remote
    return "origin" if "origin" in names else (names[0] if names else remote)


def _tracking(repo: Path, branch: str, remote: str) -> tuple[str | None, str]:
    """The remote-tracking ref for ``branch`` and its commit: the
    checkout's copy of the branch as the remote last served it — under the
    remote's own name first, else under any remote's (two remotes at
    DIFFERENT commits refuse: which copy is the one cannot be guessed).
    ``(None, why)`` when no remote-tracking ref names the branch."""
    preferred = f"refs/remotes/{_remote_name(repo, remote)}/{branch}"
    sha = _resolves(repo, preferred)
    if sha is not None:
        return sha, preferred
    held: dict[str, str] = {}
    for row in _git(repo, "for-each-ref", "--format=%(objectname) %(refname)",
                    f"refs/remotes/*/{branch}").splitlines():
        commit, _, ref = row.partition(" ")
        if ref.endswith("/" + branch) and _SHA.fullmatch(commit):
            held[ref] = commit
    if not held:
        return None, f"no remote-tracking ref names {branch} in {repo}"
    if len(set(held.values())) > 1:
        return None, (
            f"two remotes hold different commits for {branch} "
            f"({', '.join(sorted(held))})")
    ref = sorted(held)[0]
    return held[ref], ref


def _default_sha(repo: Path, profile: Mapping[str, Any], *,
                 what: str) -> tuple[str, str]:
    """The default branch's commit and the ref it came from: the
    REMOTE's copy first — the branch a change must have landed on,
    whatever a local checkout has pulled — else the local branch, else
    the bare name."""
    repo_cfg = profile.get("repo") or {}
    name = str(repo_cfg.get("default_branch") or "main")
    remote = str(repo_cfg.get("remote") or "origin")
    sha, ref = _tracking(repo, name, remote)
    if sha is not None:
        return sha, ref
    for fallback in (f"refs/heads/{name}", name):
        sha = _resolves(repo, fallback)
        if sha is not None:
            return sha, fallback
    raise EscapeError(
        f"refs git cannot resolve: the default branch {name!r} of {what} "
        f"names no commit in {repo} ({ref})")


def _commit_date(repo: Path, sha: str) -> datetime:
    """A commit's committer date — when it landed."""
    stamp = _git(repo, "show", "-s", "--format=%cI", sha)
    moment = datetime.fromisoformat(stamp)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _ask_pull_head(repo: Path, remote: str, ref: str) -> tuple[str | None, str]:
    """The PR's head commit as the REMOTE names it: ``(sha, ref)``, or
    ``(None, why)`` when it cannot be known. Asked only when no local ref
    holds the reviewed tree; one read-only ``ls-remote``, prompt-disabled
    and time-bounded through the wrapper every remote call uses. The
    commit must already be in the checkout: nothing is fetched."""
    try:
        proc = remote_call(
            gitcmd.argv(
                ["-C", str(repo), "ls-remote", "--", remote, ref],
                hardened=True,
            ),
            what=f"ls-remote of {ref} on {remote}",
        )
    except (RemoteCallTimeout, OSError):
        return None, f"{ref} (the remote {remote!r} could not be asked)"
    if proc.returncode != 0:
        return None, (
            f"{ref} (git ls-remote failed on {remote!r}: "
            f"{proc.stderr.strip()[:120]})")
    for line in proc.stdout.splitlines():
        sha, sep, name = line.partition("\t")
        sha = sha.strip()
        if sep and name.strip() == ref and _SHA.fullmatch(sha):
            if _holds(repo, f"{sha}^{{commit}}"):
                return sha, ref
            return None, (
                f"{ref} (the remote names {sha[:12]}, which this checkout "
                f"does not hold — `git fetch {remote} {ref}:{ref}` and retry)")
    return None, f"{ref} (no such ref on {remote!r})"


@dataclass(frozen=True)
class LocatedRun:
    """A passed run as its records stand: the task that owns it, the
    passing attempt and the report it stored, the tree the review judged,
    and where its change was published. ``attempt_no`` is the passing
    attempt's own number (:func:`_attempt_number`)."""
    project: str
    repo: Path
    profile: dict
    task: dict
    attempt: dict
    report: dict
    judged_tree: str
    branch: str | None
    pr_number: str | None
    attempt_no: int


def _owns_run(task: Any, run_id: str) -> bool:
    """Whether a queue task holds an attempt of ``run_id``."""
    return (isinstance(task, dict)
            and any(isinstance(attempt, dict) and attempt.get("run_id") == run_id
                    for attempt in task.get("attempts") or []))


def locate_run(factory_root: Path | str, run_id: str) -> LocatedRun:
    """The run a case is recorded from, read from the factory's records.

    A run id is unique across projects, so the stored reports under
    ``<factory-root>/reports/`` name the project; the project's queue
    (in the checkout its approval recorded) names the task, the attempts
    and the published branch and PR.

    "The run's stored report" is the report of its PASSING attempt — the
    round the factory passed; a run of several rounds stores one report
    per round, and only the passed one speaks for a change that shipped.

    Raises:
        EscapeError: The run id is not one; no stored report exists; the
            queue records no attempt for it, none passed, or two did; the
            passing attempt's report is missing, holds no L2 review, or
            no ``judged_tree``; or its profile or queue will not load.
    """
    root = Path(factory_root)
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id.strip()):
        raise EscapeError(
            f"{run_id!r} is not a run id (the shape "
            "'20261204T211347Z-094f5e', as `factory status` and the stored "
            "reports name one)")
    run_id = run_id.strip()
    reports = sorted((root / "reports").glob(f"*/*/{run_id}-a*.json"))
    projects = sorted({path.parts[-3] for path in reports})
    if len(projects) > 1:
        raise EscapeError(
            f"run {run_id} stored reports under two projects ({', '.join(projects)})")
    if not projects:
        # No report file names the run. A queue may still: the projects
        # the approval ledger records are asked in turn (a queue that will
        # not load is skipped here — none has been shown to hold the run).
        projects = [recorded.project for recorded in approvals.recorded_repos(root)
                    if recorded.error is None]
        reports = []
    task: dict = {}
    project = ""
    repo = root
    for name in projects:
        try:
            checkout = project_repo(root, name)
        except EscapeError:
            if reports:
                raise
            continue  # a checkout the ledger's rule refuses names no run
        try:
            loaded = load_tasks(checkout / ".factory" / "tasks.json")
        except (ContractError, OSError) as exc:
            if reports:
                raise EscapeError(
                    f"run {run_id}: the queue of project {name!r} does not "
                    f"load — {exc}") from exc
            continue
        found = [item for item in loaded.get("tasks") or []
                 if _owns_run(item, run_id)]
        if found:
            if len(found) > 1:
                names = ", ".join(str(item.get("id")) for item in found)
                raise EscapeError(
                    f"run {run_id} is recorded under two tasks ({names})")
            task, project, repo = found[0], name, checkout
            break
    if not task:
        raise EscapeError(
            f"no stored report for run {run_id} under {root / 'reports'}, and no "
            "recorded project's queue names the run — a case is recorded from a "
            "run that stored one")
    attempts = [attempt for attempt in task.get("attempts") or []
                if isinstance(attempt, dict) and attempt.get("run_id") == run_id]
    passed = [attempt for attempt in attempts if attempt.get("outcome") == "pass"]
    if not passed:
        outcomes = ", ".join(str(attempt.get("outcome")) for attempt in attempts)
        raise EscapeError(
            f"run {run_id} has no passing attempt (outcomes: {outcomes}): the "
            "factory passed nothing from it, so none of its reports speaks "
            "for a change it passed")
    if len(passed) > 1:
        names = ", ".join(
            str(Path(str(attempt.get("validator_report") or "?")).name)
            for attempt in passed)
        raise EscapeError(
            f"run {run_id} has {len(passed)} passing attempts ({names}): one "
            "run publishes once — the queue is inconsistent and the case "
            "cannot say which tree was judged")
    attempt = passed[0]
    attempt_no = _attempt_number(run_id, attempt, attempts)
    report = read_validator_report(root, project, attempt)
    if report is None:
        raise EscapeError(
            f"run {run_id}: no stored review — its passing attempt's report "
            f"({attempt.get('validator_report')}) is missing, unreadable, or "
            f"not a stored report under {root / 'reports' / project}")
    if not isinstance(report.get("L2"), dict):
        raise EscapeError(
            f"run {run_id}: no stored review — its report holds no L2 review "
            "(L2 is null: the round never reached the reviewer seats)")
    judged = report.get("judged_tree")
    if not isinstance(judged, str) or not _SHA.fullmatch(judged):
        raise EscapeError(
            f"run {run_id}: no judged_tree on its stored report — the report "
            "does not say which tree the review judged (reports stored "
            "before F-117 carry none), so the case cannot find the change")
    links = task.get("links")
    if not isinstance(links, dict):
        links = {}
    branch = links.get("branch")
    pr_number = status.pr_number(str(links.get("pr") or "")) if links.get("pr") else None
    return LocatedRun(
        project=project, repo=repo, profile=_profile(repo), task=task,
        attempt=attempt, report=report, judged_tree=judged,
        branch=str(branch) if isinstance(branch, str) and branch.strip() else None,
        pr_number=pr_number, attempt_no=attempt_no,
    )


def _attempt_number(run_id: str, attempt: Mapping[str, Any],
                    attempts: list) -> int:
    """The passing attempt's own number (review round 1, B2): the ``N``
    of the stored report it read, ``<run_id>-aN.json``.

    The factory numbers a run's attempts by the TASK's attempt budget
    (``orchestrator._phase_round_entry``), so N is not the attempt's
    place in the queue's list of the run's attempts — a record removed
    by hand moves that — and the list's ``rounds`` field is a value a
    hand edit moves just as freely. The report's own name is what the
    case was built from. Where the name names no whole number (no
    report the factory stores does), the attempt's 1-based place among
    the run's listed attempts stands in.

    Args:
        run_id: The run's id.
        attempt: The passing attempt's queue record.
        attempts: The run's attempts as the queue lists them.

    Returns:
        The attempt number, >= 1.
    """
    name = Path(str(attempt.get("validator_report") or "")).name
    tail = name[len(f"{run_id}-a"):-len(".json")] if name.endswith(".json") else ""
    if _ATTEMPT_NO.fullmatch(tail):
        return int(tail)
    return attempts.index(attempt) + 1


def _tree_search(repo: Path, sha: str, tree: str) -> tuple[str | None, int]:
    """Search the history of ``sha`` (newest first) for a commit whose
    tree is ``tree``: ``(that commit, how many were searched)`` — the
    count is the whole history when none holds it."""
    rows = _git(repo, "log", "--format=%H %T", sha).splitlines()
    for commit, held in (row.split(" ", 1) for row in rows):
        if held.strip() == tree:
            return commit.strip(), len(rows)
    return None, len(rows)


def locate_head(located: LocatedRun) -> tuple[str, str]:
    """The commit the review judged: the one, on the run's published
    branch or its PR's head ref, whose tree equals the stored report's
    ``judged_tree``. The newest such commit on the first ref that holds
    it. Returns ``(head sha, the ref it was found on)``.

    A ref that cannot be resolved is not a quiet skip: when no ref that
    resolves holds the tree, the refusal names it (absence cannot be
    proven from a ref nobody could read).

    Raises:
        EscapeError: No ref resolves; an unresolved ref and no resolved
            one holds the tree; or every ref resolves and none holds it
            (a force-push or a squash replaced the reviewed commits).
    """
    repo = located.repo
    run_id = str(located.attempt.get("run_id"))
    remote = str((located.profile.get("repo") or {}).get("remote") or "origin")
    sources: list[tuple[str, str]] = []  # (ref, sha), search order
    unresolved: list[str] = []
    branch = located.branch
    if branch is None:
        unresolved.append("the queue records no published branch for the run's task")
    else:
        sha, where = _tracking(repo, branch, remote)
        if sha is not None:
            sources.append((where, sha))
        else:
            local = _resolves(repo, f"refs/heads/{branch}")
            if local is not None:
                sources.append((f"refs/heads/{branch}", local))
            else:
                unresolved.append(
                    f"the published branch {branch} ({where}; and no local "
                    f"branch names it)")
    pull_ref = (f"refs/pull/{located.pr_number}/head"
                if located.pr_number is not None else None)
    if pull_ref is None:
        unresolved.append("the queue records no PR for the run's task")
    else:
        sha = _resolves(repo, pull_ref)
        if sha is not None:
            sources.append((pull_ref, sha))
    tree = located.judged_tree
    searched = 0

    def search() -> tuple[str, str] | None:
        """Look for the reviewed tree on every source so far."""
        nonlocal searched
        for ref, sha in sources:
            commit, count = _tree_search(repo, sha, tree)
            if commit is not None:
                return commit, ref
            searched += count
        return None

    found = search()
    if found is not None:
        return found
    if pull_ref is not None:
        # Nothing local holds the tree: the remote is asked for the PR's
        # head — the one ref that outlives a deleted branch, and a fetched
        # copy of which can be stale.
        sha, why = _ask_pull_head(repo, remote, pull_ref)
        if sha is None:
            if not any(ref == pull_ref for ref, _ in sources):
                # No local copy of the PR's head resolved either.
                unresolved.append(why)
        else:
            # The remote's answer replaces every local copy of that ref.
            sources[:] = [pair for pair in sources if pair[0] != pull_ref]
            sources.append((pull_ref, sha))
            searched = 0
            found = search()
            if found is not None:
                return found
    if unresolved:
        raise EscapeError(
            f"refs git cannot resolve for run {run_id}: {'; '.join(unresolved)}"
            f" — and no commit with tree {tree[:12]} is on the refs that do "
            f"resolve ({', '.join(ref for ref, _ in sources) or 'none'}). "
            f"Fetch the refs (`git fetch {remote}`) and retry")
    raise EscapeError(
        f"run {run_id}: the published commits hold no commit with tree "
        f"{tree[:12]} — {searched} commits searched on "
        f"{', '.join(ref for ref, _ in sources)}. The branch and the PR's "
        "head no longer hold the tree the review judged (a force-push or a "
        "squash replaced it), so the case cannot pin the reviewed change")


def _case_base(repo: Path, head: str, default_sha: str,
               default_ref: str) -> str:
    """The base of the change a reviewed commit is the head of: where it
    forked from the default branch.

    For a change not on the default branch (an open PR, or one a squash
    landed) that is the merge-base of the head and the branch — the
    contract's rule. A change a MERGE COMMIT landed needs one step more:
    the branch now contains the head, so that merge-base is the head
    itself and the change would be EMPTY — every merge-merged PR in a
    repository that merges with merge commits. Its base is the fork point
    against the branch as it stood when it landed: the first parent of
    the landing commit. A commit that sits on the branch's own line (a
    fast-forward) is one change: its parent is its base.

    Raises:
        EscapeError: The reviewed commit is where the default branch's
            history begins — nothing precedes it, so the change has no
            base. (After the rule above ``base`` can never equal ``head``:
            on the branch, the landing commit's parent is the base; off
            it, the head is no ancestor and the merge-base differs.)
    """
    base = _git(repo, "merge-base", head, default_sha)
    if _is_ancestor(repo, head, default_sha):
        landing = _landing(repo, head, default_sha)
        stood = ""
        if _holds(repo, f"{landing}^1"):
            stood = _git(repo, "rev-parse", "--verify", "--quiet",
                         f"{landing}^1")
        base = _git(repo, "merge-base", head, stood) if stood else ""
    if not base:
        raise EscapeError(
            f"the reviewed commit {head[:12]} is where {default_ref}'s "
            "history begins: nothing precedes it to recreate the change "
            "against, so the case has no base")
    return base


def _check_answer(answer: str, file: str, line: int | None) -> None:
    if not isinstance(answer, str) or not answer.strip():
        raise EscapeError(
            "--answer must say the defect in one sentence (the answer key "
            "the grader judges findings against)")
    if len(answer.strip()) > 1000:
        raise EscapeError("--answer must be one sentence (1000 characters at most)")
    parts = Path(file).parts if isinstance(file, str) else []
    if (not isinstance(file, str) or not file.strip() or Path(file).is_absolute()
            or ".." in parts or not parts):
        raise EscapeError(
            f"--file must be a repo-relative path of the change (a file that "
            f"exists at its head or its base); got {file!r}")
    if line is not None and (isinstance(line, bool) or not isinstance(line, int)
                             or line < 1):
        raise EscapeError("--line must be a positive whole number (the defect's line)")


def add_escape(factory_root: Path | str, run_id: str, *,
               answer: str, file: str, line: int | None = None) -> dict:
    """Record one escape case: a defect that reached a change the factory
    passed.

    The case is the exact change the factory passed. Its head is the
    commit on the run's published branch or its PR's head ref whose tree
    equals the ``judged_tree`` the run's stored report recorded — never
    the branch's or the PR's final head, which a later fix commit moves
    past the defect. Its base is that commit's merge-base with the
    default branch. Both shas go in the case, with the answer key, the
    contract the review saw and the split. The case's ``attempt`` is the
    passing attempt's own number — the ``N`` of the stored report it was
    built from (:func:`_attempt_number`).

    Args:
        factory_root: The factory root.
        run_id: The run that passed the change.
        answer: The defect in one sentence.
        file: The file it lives in (it must exist at the head or at the
            base — an answer may sit on code the change removed).
        line: The defect's line, when known.

    Returns:
        The case as recorded.

    Raises:
        EscapeError: As :func:`locate_run` and :func:`locate_head`; the
            ``--file`` exists at neither end of the change; or the same
            defect of the same change is already recorded.
    """
    _check_answer(answer, file, line)
    root = Path(factory_root)
    located = locate_run(root, run_id)
    repo = located.repo
    head, found_on = locate_head(located)
    default_sha, default_ref = _default_sha(
        repo, located.profile, what=f"project {located.project!r}")
    base = _case_base(repo, head, default_sha, default_ref)
    if not (_holds(repo, f"{head}:{file}") or _holds(repo, f"{base}:{file}")):
        raise EscapeError(
            f"--file {file!r} exists neither at the head {head[:12]} nor at "
            f"its base {base[:12]} — the answer names a file of the change")
    run_id = str(located.attempt["run_id"])
    case_id = case_id_escape(run_id, answer.strip(), file, line)
    case = {
        "id": case_id,
        "kind": "escape",
        "project": located.project,
        "split": split_for(case_id),
        "run_id": run_id,
        "attempt": located.attempt_no,
        "judged_tree": located.judged_tree,
        "found_on": found_on,
        "base": base,
        "head": head,
        "default_branch": str((located.profile.get("repo") or {}).get("default_branch") or "main"),
        "answer": {"defect": answer.strip(), "file": file, "line": line},
        "task": _task_snapshot(located.task, str(located.task.get("id") or "")),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _append(root, located.project, case)
    return case


def _task_snapshot(task: Mapping[str, Any], case_id: str) -> dict:
    """The contract the reviewers see, as the review saw it: the task's
    id and title, its acceptance, and the fields the gates read."""
    out: dict = {"id": case_id, "title": "", "acceptance": [], "out_of_scope": [],
                 "risk": [], "scope": {}}
    for key in ("id", "title"):
        if isinstance(task.get(key), str):
            out[key] = task[key]
    for key in ("acceptance", "out_of_scope", "risk"):
        if isinstance(task.get(key), list):
            out[key] = list(task[key])
    if isinstance(task.get("scope"), dict):
        out["scope"] = dict(task["scope"])
    return out


def _first_parent(repo: Path, tip: str) -> list[tuple[str, str]]:
    """The default branch's landing line, newest first: ``(commit, its
    committer date)`` for every first-parent commit — each is one change
    that landed, however it was merged."""
    rows = []
    for line in _git(repo, "log", "--first-parent", "--format=%H%x09%cI",
                     "--end-of-options", tip).splitlines():
        sha, _, stamp = line.partition("\t")
        if _SHA.fullmatch(sha.strip()):
            rows.append((sha.strip(), stamp.strip()))
    return rows


def _landing(repo: Path, head: str, tip: str) -> str:
    """The first-parent commit that landed ``head`` on the default
    branch: ``head`` itself when it sits on the line (a squash merge, a
    direct commit), else the merge commit that brought it."""
    line = _git(repo, "rev-list", "--first-parent", tip).split()
    if head in line:
        return head
    newer = _git(repo, "rev-list", "--first-parent", tip, f"^{head}").split()
    return newer[-1] if newer else head


def _landed_files(repo: Path, sha: str) -> set[str]:
    """The paths one landing commit brought onto the default branch (the
    whole change, for a merge commit too)."""
    files = _git(repo, "diff", "--no-renames", "--name-only",
                 f"{sha}^1", sha).splitlines() \
        if _holds(repo, f"{sha}^1") else _git(
            repo, "show", "--pretty=format:", "--name-only", sha).splitlines()
    return {name.strip() for name in files if name.strip()}


# The canonical revert body (``git revert`` writes it for a squash commit
# and for a merge commit alike) — the same literal ``factory.status``
# reads a merged PR's revert by.
_REVERTS = "This reverts commit "


def _revert_of(repo: Path, shas: "set[str]") -> tuple[str, str, str] | None:
    """The newest default-branch commit that reverts one of ``shas``, as
    ``(sha, subject, when)``, or None — whatever day it landed. A change
    that was reverted was not clean, whenever the revert came: as a
    control it would score a reviewer's TRUE finding as a false fail."""
    try:
        history = status.git_commits(repo)
    except status.StatusError as exc:
        raise EscapeError(f"the default branch's history cannot be read — {exc}") \
            from exc
    for commit in history:
        body = str(commit.get("body") or "")
        named = next((sha for sha in sorted(shas)
                      if _REVERTS + sha in body), None)
        if named is not None:
            return named, str(commit.get("subject") or ""), str(commit.get("at") or "")
    return None


def add_control(factory_root: Path | str, project: str, *,
                base: str, head: str, now: datetime | None = None) -> dict:
    """Record one control: a merged change and the evidence it stayed clean.

    A control is a change that landed on the default branch. It qualifies
    only once its clean window has ELAPSED — the profile's
    ``eval.clean_days`` (default :data:`DEFAULT_CLEAN_DAYS`) — and only
    when no change that landed inside that window touched any of its
    files: a revert or a fix-forward shows the change was not clean. A
    revert of the change disqualifies it whatever day it landed — a
    reverted change was not clean, and as a control it would score a
    reviewer's true finding as a false fail. The evidence is read from
    git (the default branch's first-parent line, by landing time, so a
    merge commit's own date is when its change landed) and recorded with
    the case.

    Args:
        factory_root: The factory root.
        project: The project (a slug) whose checkout the ledger records.
        base: The change's base commit (an ancestor of ``head``).
        head: The change's head commit (merged into the default branch).
        now: The clock the clean window is judged on (default: now).

    Returns:
        The case as recorded.

    Raises:
        EscapeError: The refs do not resolve; the base is no ancestor of
            the head; the head is not merged; the clean window has not
            elapsed; a change inside it touched the control's files; or
            the default branch reverted the change.
    """
    root = Path(factory_root)
    repo = project_repo(root, project)
    profile = _profile(repo)
    base_sha = _ref_sha(repo, base, "--base")
    head_sha = _ref_sha(repo, head, "--head")
    if not _is_ancestor(repo, base_sha, head_sha):
        raise EscapeError(
            f"--base {base!r} ({base_sha[:12]}) is no ancestor of --head "
            f"{head!r} ({head_sha[:12]}): a control is one change, from its "
            "base to its head")
    default_sha, default_ref = _default_sha(repo, profile, what=f"project {project!r}")
    if not _is_ancestor(repo, head_sha, default_sha):
        raise EscapeError(
            f"--head {head!r} ({head_sha[:12]}) is not merged: no commit on "
            f"{default_ref} ({default_sha[:12]}) descends from it — a control "
            "is a change that landed on the default branch")
    # Rename detection OFF: a file the change renamed counts under BOTH
    # its names, so a later change that touches either reaches it.
    files = {name.strip() for name in
             _git(repo, "diff", "--no-renames", "--name-only",
                  base_sha, head_sha).splitlines()
             if name.strip()}
    days = clean_days(profile)
    case_id = case_id_control(base_sha, head_sha)
    landed_sha = _landing(repo, head_sha, default_sha)
    landed = _commit_date(repo, landed_sha)
    moment = (now.astimezone(timezone.utc) if now
              else datetime.now(timezone.utc))
    window_until = landed + timedelta(days=days)
    if moment < window_until:
        raise EscapeError(
            f"--head {head!r} landed {landed.isoformat(timespec='seconds')}: the "
            f"clean window of {days} days ends "
            f"{window_until.isoformat(timespec='seconds')} — add the control "
            "after that, once the change has held")
    touching: list[tuple[str, datetime, set[str]]] = []
    in_window = 0
    for sha, stamp in _first_parent(repo, default_sha):
        at = datetime.fromisoformat(stamp)
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if not landed < at <= window_until:
            continue
        in_window += 1
        hits = _landed_files(repo, sha) & files
        if hits:
            touching.append((sha, at, hits))
    if touching:
        named = "; ".join(
            f"{sha[:12]} ({at.isoformat(timespec='seconds')}) touched "
            f"{', '.join(sorted(hits))}" for sha, at, hits in touching)
        raise EscapeError(
            f"--head {head!r} ({head_sha[:12]}) is not a clean control: "
            f"{len(touching)} change(s) landed on the default branch inside "
            f"the {days}-day window and touched its files — a revert or a "
            f"fix-forward ({named})")
    reverted = _revert_of(repo, {head_sha, landed_sha})
    if reverted is not None:
        raise EscapeError(
            f"--head {head!r} ({head_sha[:12]}) is not a clean control: the "
            f"default branch reverted it ({reverted[1]} — {reverted[2]}), "
            f"whatever day that was: a reverted change was not clean")
    case = {
        "id": case_id,
        "kind": "control",
        "project": project,
        "split": split_for(case_id),
        "base": base_sha,
        "head": head_sha,
        "default_branch": str((profile.get("repo") or {}).get("default_branch") or "main"),
        "task": _task_snapshot(
            {"id": case_id,
             "title": _git(repo, "log", "-1", "--format=%s", head_sha)}, case_id),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "clean": {
            "days": days,
            "landed_at": landed.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "window_until": window_until.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "default_tip": default_sha,
            "commits_in_window": in_window,
        },
    }
    _append(root, project, case)
    return case


# --------------------------------------------------------- the grader ----


def grading_prompt(answer: Mapping[str, Any], finding: Mapping[str, Any]) -> str:
    """The one prompt a grader session is given: the answer key and ONE
    finding's file, line and text — nothing else of the review (no
    verdict, no severity, no other finding, no code).

    Args:
        answer: The case's ``answer`` (``defect``, ``file``, ``line``).
        finding: ``file``, ``line`` and ``text`` of one raw finding, as
            the caller scrubbed them.

    Returns:
        The prompt text.
    """
    return "\n".join([
        "Grade this ONE review finding against the answer key. Return only "
        "the JSON your instructions define.",
        "",
        "## Answer key",
        "",
        "```json",
        json.dumps({"defect": answer.get("defect"), "file": answer.get("file"),
                    "line": answer.get("line")}, ensure_ascii=False),
        "```",
        "",
        "## The finding (one of a review's findings)",
        "",
        "```json",
        json.dumps({"file": finding.get("file"), "line": finding.get("line"),
                    "text": finding.get("text")}, ensure_ascii=False),
        "```",
        "",
    ])


_FENCE = re.compile(r"```([^\n]*)\n(.*?)\n?```", re.S)


def _objects(text: str) -> list[dict]:
    """Every top-level JSON object in ``text``, in order. Prose around an
    object is ignored; an object's nested objects are not counted. An
    object that will not parse (a key spelled twice included) comes back
    as ``{"_unparsable": True}`` — seen, and never a vote."""
    decoder = json.JSONDecoder(object_pairs_hook=_no_duplicates)
    out: list[dict] = []
    index = 0
    while (start := text.find("{", index)) >= 0:
        index = start
        while index < len(text):
            if text[index] == "{":
                break
            index += 1
        # The end of the object that opens at `start`: brace depth and
        # string escapes tracked, so a brace inside a string ends nothing.
        depth = 0
        in_string = False
        escaped = False
        end = -1
        for position in range(start, len(text)):
            char = text[position]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    end = position
                    break
        if end < 0:
            out.append({"_unparsable": True})
            break
        try:
            value = decoder.raw_decode(text, start)[0]
        except (_DuplicateKey, ValueError):
            value = None
        out.append(value if isinstance(value, dict) else {"_unparsable": True})
        index = end + 1
    return out


def parse_grade(text: str | None) -> tuple[bool | None, str, str | None]:
    """Read a grader session's reply: one JSON object with exactly
    ``caught`` (``true`` or ``false``) and a one-sentence ``reason``.

    Fail-closed: anything else is NO vote — never a credit. The same
    object stated twice is one vote; two different objects are none (the
    F-44 rule for verdicts). An error never quotes the reply (it may hold
    anything).

    Args:
        text: The session's final text.

    Returns:
        ``(caught, reason, error)`` — a vote is ``(True | False, reason,
        None)``; no vote is ``(None, "", why)``.
    """
    if not isinstance(text, str) or not text.strip():
        return None, "", "not a vote: the grader sent no reply"
    stripped = text.strip()
    if "```" in stripped:
        fence = _FENCE.fullmatch(stripped)
        if fence is None:
            return None, "", "not a vote: the reply is not one fenced JSON block"
        if fence.group(1).strip().lower() not in ("", "json"):
            return None, "", (
                "not a vote: the reply is fenced as something other than JSON")
        stripped = fence.group(2).strip()
    try:
        whole = json.loads(stripped, object_pairs_hook=_no_duplicates)
    except _DuplicateKey:
        return None, "", "not a vote: a key is spelled twice"
    except ValueError:
        whole = None
        found = _objects(stripped)
        if not found:
            return None, "", "not a vote: no JSON object in the reply"
        if any("_unparsable" in item for item in found):
            return None, "", "not a vote: an object in the reply will not parse"
        if any(item != found[0] for item in found[1:]):
            return None, "", "not a vote: more than one different object in the reply"
        whole = found[0]
    if not isinstance(whole, dict):
        return None, "", "not a vote: the reply is not a JSON object"
    if set(whole) != {"caught", "reason"}:
        missing = [key for key in ("caught", "reason") if key not in whole]
        return None, "", (
            "not a vote: caught and reason are both required"
            if missing else "not a vote: keys other than caught and reason")
    caught, reason = whole["caught"], whole["reason"]
    if caught is not True and caught is not False:
        return None, "", "not a vote: caught must be exactly true or false"
    if not isinstance(reason, str) or not reason.strip():
        return None, "", "not a vote: reason must be a sentence"
    return caught, reason.strip(), None


# ------------------------------------------------------- the sandbox line --


def _inside(path: Path, root: Path) -> bool:
    try:
        path, root = path.resolve(), root.resolve()
    except OSError:
        return False
    return path == root or root in path.parents


def assert_outside_allowlists(store: Path,
                              seats: Mapping[str, Mapping[str, Any]]) -> None:
    """Refuse unless the store is outside every seat's sandbox.

    The store holds the answers the grader judges by. A seat whose srt
    settings let it read the store could learn them, and one that could
    write it could forge a case; so for every seat's settings the store
    must sit outside each ``allowRead`` and ``allowWrite`` root.

    Args:
        store: The store's path.
        seats: Seat name to the srt settings that seat would run under
            (``filesystem.allowRead`` / ``filesystem.allowWrite``).

    Raises:
        EscapeError: The store is inside an allowed root of some seat.
    """
    store = Path(store)
    for seat, settings in seats.items():
        filesystem = (settings or {}).get("filesystem") or {}
        for key in ("allowRead", "allowWrite"):
            for named in filesystem.get(key) or []:
                if _inside(store, Path(str(named))):
                    raise EscapeError(
                        f"the escape store {store} is inside the {key} root "
                        f"{named} of the {seat} seat's sandbox — a session "
                        "that can reach the store can read the answers; it "
                        "must sit outside every seat's sandbox")
