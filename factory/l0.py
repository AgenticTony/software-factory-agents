"""L0 deterministic gates (F-07) — VALIDATOR-SPEC.md, layer L0.

Runs a project's ``project.yaml`` commands on a checkout of the slice's
branch and applies the deterministic diff policy to ``git diff
<base>...<head>``. No model is involved: every rule here is checkable from
the diff and the command output alone. The shared gate primitives
(findings, command results, git access, diff parsing, test-file and
contract-ref recognition) live in ``factory.gates``.

Baseline file format (repo-relative path named by ``profile["baselines"]``,
read as committed at ``base_ref`` — never from the slice's own branch, so a
worker cannot exempt its own errors by editing it)::

    {
      "known_errors": {"lib/foo.py": [10, 20]},
      "min_tests": 46
    }

SoloAdventurer's ``.claude/state/baselines.json`` schema is read too:
``known_typecheck_errors.files`` (``{file: [line, ...]}``, the same exact
``file:line`` list) and ``jest.tests`` (the passing-test floor). Both
spellings may appear; error lists merge and the higher floor wins. Other
top-level keys (``ci_status``, notes) are ignored. A baseline with none of
the recognised sections, or with a recognised section of the wrong shape
(non-int line, bool/float floor), is ``baseline_invalid`` and exempts
nothing. A floor that is declared but cannot be read from the ``test``
output is ``test_count_unknown`` — the floor is never skipped silently.

Error paths are compared repo-relative. Commands of the form
``cd <dir> && ...`` (the pilot's ``cd backend && ...``) report paths
relative to ``<dir>``, so parsed paths are joined onto that leading ``cd``
target and normalised (which also strips ``./``); absolute paths inside
the repo are made relative. Only a single unquoted leading ``cd`` is
recognised — anything else is left as reported, so it fails to match the
baseline and FAILs rather than being wrongly exempted.

``known_errors`` ports SoloAdventurer's verifier rules verbatim
(``.claude/agents/verifier.md``): a reported error is pre-existing ONLY at
an exact ``file:line`` listed there — never for a whole file. A new error
in a file that has known-red lines, at a line NOT in the list, is
diff-attributable and FAILs; treating whole files as exempt reopens the
false-PASS door. ``min_tests`` is the passing-test floor read from the
``test`` command output; a drop FAILs unless a human accepts a stated
removal reason — L0 cannot verify intent, so it errs on the side of FAIL
and lets the human override.

Heuristics kept deliberately conservative (default verdict FAIL; evidence
flips it, per the verifier's standing rule):

- Test files are recognised by the conventional globs in
  ``gates.TEST_GLOBS`` (nested test dirs and ``conftest.py`` at any depth
  included — conftest is test infrastructure); the exact test files named
  in the task's approved contract are additionally treated as protected
  paths, locked at approval. Adding a file under ``paths.protected`` is a
  touch (a new ``conftest.py`` can disable the contract tests); only the
  task's own contract test files may be added, since they are written
  red-first by the implementer.
- Skip markers and removed assertions are line heuristics over the diff's
  added/removed lines in test files. A moved assertion trips the rule; a
  human reviews the FAIL. All four built-in sentinels (F-25) scan in
  ``factory.sentinels`` — these two, plus the credential and
  lint-suppression scanners — which also runs the profile's
  ``sentinels.<risk flag>`` commands after setup and records one result
  per sentinel on the report. The credential sentinel reads EVERY commit
  a push would publish (F-121: :func:`factory.sentinels.credential_commits`),
  not only the net diff — a credential one commit added and a later one
  removed escalates the same way.
- Command output is scanned for ``file:line`` errors (gcc/ruff and tsc
  styles). A failing command whose output yields no parseable location,
  or only locations outside the repo (framework/site-packages frames,
  which never become ``new_error``) —
  or that reports a failure no baseline entry can cover (a failed test, a
  traceback, a tool crash) — is a FAIL with the raw output attached: an
  error we cannot attribute is not pre-existing.

Deferred beyond v0 (needs the F-05 sandbox network allowlist): the
``new_dependency`` registry checks (package exists, older than 30 days,
not a near-miss of a popular name). L0 records the escalation; the checks
run when there is a sandbox to run them in. F-71 builds them: they run
PARENT-side (L0 runs in the orchestrator, outside the sandbox) against
the public registry APIs through :mod:`factory.registry`, over the
dependency declarations the contract now carries.
"""

import configparser
import json
import posixpath
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from factory import deps, gatemodes
from factory.attribution import attribution_match
from factory.contract import default_protected_control, runner_config_policy
from factory.egress import strip_control_sequences
from factory.gates import (
    CommandResult,
    CommandRunner,
    Finding,
    GateError,
    GateReport,
    contract_test_files,
    diff_file_changes,
    scope_matches,
)
from factory.gates import git as _git
from factory.gates import is_test_file as _is_test_file
from factory.gates import matches as _matches
from factory.gates import run_command as _run_command
from factory.sentinels import (
    builtin_sentinel_pass,
    credential_commits,
    matched_risk_flags,
    net_credential_lines,
    run_project_sentinels,
    skipped_project_results,
)

# Reported-error locations in command output. A failing command with no
# parseable location is an unattributable error -> FAIL.
ERROR_LINE_PATTERNS = (
    # gcc / ruff / pytest-traceback style: path:line[:col]: message
    re.compile(r"^(?P<file>[^\s:]+):(?P<line>\d+)(?::\d+)?:\s"),
    # TypeScript style: path(line,col): error TSxxxx: message
    re.compile(r"^(?P<file>[^\s(]+)\((?P<line>\d+),\d+\):\s*error"),
)

# Lines that report a failure without a ``file:line`` we could baseline.
# Baseline exemptions cover lint/typecheck diagnostics only (verifier.md's
# precision rule); a failing test or a tool crash is never pre-existing, so
# any of these in a failed command's output FAILs even when every parsed
# location is baselined.
FAILURE_MARKERS = (
    re.compile(r"^(?:FAILED|ERROR)\s+\S"),  # pytest short summary
    re.compile(r"\b[1-9]\d* failed\b"),  # pytest / jest totals
    re.compile(r"^not ok\b"),  # TAP, node --test
    re.compile(r"^#\s*fail\s+[1-9]"),  # node --test totals
    re.compile(r"^Traceback \(most recent call last\):"),  # Python crash
    re.compile(r"^(?:error|fatal)\b"),  # tool-level error, no location
)

# F-44 (review m-8, round 1): the runner's RESULT LINE — the terminal line
# the runner itself prints. pytest's is bordered (``==== 5 passed ====``)
# or, under -q, bare; either reports comma-separated count parts and ends
# ``in N.NNs``. jest's is the ``Tests:`` line. Control sequences (colour —
# PY_COLORS/FORCE_COLOR/CI, addopts --color=yes) are stripped before the
# shapes are matched, so honest coloured output reads like plain output.
_PYTEST_PART = r"\d+ (?:passed|failed|skipped|deselected|xfailed|xpassed|warnings?|errors?)"
_TEST_RESULT_LINE = (
    # pytest, bordered or bare: [parts, ]parts in N.NNs  /  no tests ran
    # (xdist appends a human duration in parens: "… in 374.65s (0:06:14)")
    re.compile(
        rf"^\s*=*\s*(?:(?:{_PYTEST_PART}, )*{_PYTEST_PART}|no tests ran)"
        r"\s+in \d+(?:\.\d+)?s(?:\s*\([^)]*\))?\s*=*\s*$"
    ),
    # jest: Tests: 2 failed, 5 passed, 8 total
    re.compile(r"^\s*Tests:\s.*\b\d+\s+total\b"),
)
_TEST_COUNT = re.compile(r"(\d+)\s+passed")

# A leading ``cd <dir> &&`` sets the directory error paths are relative to.
_CD_PREFIX = re.compile(r"^\s*cd\s+(?P<dir>[^\s;&|'\"]+)\s*&&")

# Gate order after setup; extras are appended sorted for determinism.
_GATE_ORDER = ("lint", "typecheck", "test", "build")


@dataclass
class L0Report(GateReport):
    """The L0 verdict plus everything F-09/F-10 consume downstream.

    ``escalations`` name the immediate-stop classes in VALIDATOR-SPEC
    (protected path, risk path, new dependency): they need a human even
    when the verdict itself is a pass. ``dependency_checks`` (F-71 AC-4)
    carries one entry per added package the registry policy judged
    (verdict, first release, near-miss, declared), plus one manifest-
    level entry per manifest it could not parse — the evidence behind
    any ``new_dependency`` escalation.

    ``would_refuse`` (F-126) is what the registry's OBSERVING rules would
    have refused this diff on — one record per rule and place, unstamped.
    It is deliberately NOT in :meth:`to_dict`: the L0 section every
    reader sees (the verdict's readers, the fix list, the PR body) is
    that of a run without those rules. The run takes the records off the
    report and stores them beside the layers.
    """

    layer: ClassVar[str] = "L0"
    escalations: list = field(default_factory=list)
    risk_flags_added: list = field(default_factory=list)
    dependency_checks: list = field(default_factory=list)
    preexisting_notes: list = field(default_factory=list)
    sentinel_results: list = field(default_factory=list)
    would_refuse: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "layer": self.layer,
            "verdict": self.verdict,
            "findings": self.findings_as_dicts(),
            "escalations": self.escalations,
            "risk_flags_added": self.risk_flags_added,
            "dependency_checks": self.dependency_checks,
            "commands": self.commands_as_dicts(),
            "preexisting_notes": self.preexisting_notes,
            "sentinel_results": self.sentinel_results,
        }


def parse_errors(output: str) -> list:
    """Extract reported ``file:line`` error locations with their messages.

    Args:
        output: Combined stdout+stderr of a failed command.

    Returns:
        Sorted, de-duplicated ``[(file, line, message), ...]``. The
        message is the rest of the matched line, stripped and capped
        ("" when the tool printed a bare location). Findings carry it so
        a fix prompt says what is wrong at the line, not only where
        (INC-005: the agent knew ``tests/test_f11.py:59`` and spent two
        rounds failing to see a syntax error the message would have
        named).
    """
    found: dict[tuple[str, int], str] = {}
    for line in output.splitlines():
        for pattern in ERROR_LINE_PATTERNS:
            m = pattern.match(line)
            if m:
                key = (m.group("file"), int(m.group("line")))
                found.setdefault(key, line[m.end():].strip()[:240])
                break
    return [(file, line, found[(file, line)]) for file, line in sorted(found)]


def repo_owned(path: str) -> bool:
    """Whether an error location is this repo's code, so its baseline
    can speak about it.

    Traceback frames in the interpreter, the standard library or
    installed packages are locations in someone else's code: they can
    never appear in this repo's baseline, so as new_error findings they
    are pure noise — noise that sorts before the repo's own line and
    buried it (INC-005). The sandbox's HOME scratch (``<run>/.home``,
    where a user-site install lands), absolute paths outside the repo,
    parent escapes and frozen modules are the same class.

    Args:
        path: A repo-relative (or not) posix path, already through
            :func:`repo_relative`.

    Returns:
        True when the path names a repo location.
    """
    if posixpath.isabs(path):
        return False
    parts = posixpath.normpath(path).split("/")
    return (
        parts[0] not in ("", "..", ".home")
        and "site-packages" not in parts
        and not parts[0].startswith("<frozen")
    )


def parse_test_count(output: str) -> int | None:
    """Read the passing-test count from the runner's FINAL RESULT LINE.

    F-44 (review m-8), round 1 — the final-result-line rule: colour and
    other control sequences are stripped first (the egress seam's one
    stripper), then the runner's own terminal result line is located —
    pytest's bordered or bare ``[parts, ]parts in N.NNs`` (any combination
    of passed/failed/skipped/deselected/xfailed/xpassed/warnings/errors,
    or ``no tests ran``), jest's ``Tests:`` line. Exactly one result line:

    * its passed count is the count — **0 when it reports none** (an
      all-skipped or empty run clears no floor, and a forged ``N passed``
      printed after it is a SECOND result line, refused below, not the
      only claim — review round 1, finding 1);
    * two passed claims on the one line is not a readable result
      (``=== 3 passed, 999999 passed in 0.1s ===`` → ``None``).

    Zero result lines → ``None`` (the floor treats unknown as NOT
    cleared). MORE than one result line → ``None``: the runner prints
    exactly one, so a second is a forgery printed after the real one
    (mid-run, or from ``atexit``/a session-finish hook — whichever is
    "last" is unknowable, so neither is trusted) or a second suite, and
    both are refused as ambiguous — **the floor supports ONE runner
    invocation per test command** (see the project schema's
    ``commands.test``); chain suites in one command and the count reads
    unknown, a human decides. A printed bare ``N passed`` that is not
    result-shaped is not the runner's line: the honest result stands.
    """
    result_lines = [
        line
        for line in strip_control_sequences(output).splitlines()
        if any(p.search(line) for p in _TEST_RESULT_LINE)
    ]
    if len(result_lines) != 1:
        return None
    claims = {int(n) for n in _TEST_COUNT.findall(result_lines[0])}
    if not claims:
        return 0  # the runner's result line reports no passed count
    if len(claims) != 1:
        return None  # two passed counts on the runner's own line
    return claims.pop()


def _failure_marker(output: str) -> str | None:
    """Return the first output line reporting an unbaselinable failure."""
    for line in output.splitlines():
        if any(p.search(line) for p in FAILURE_MARKERS):
            return line.strip()
    return None


# Dotted paths inside a parsed pyproject.toml that are INERT for the
# dependency surface: they may differ between merge-base and head without
# escalating ``new_dependency``. The comparison is inverted on purpose
# (review round on #74: enumerating the dependency-carrying tables was
# fail-open — [dependency-groups], dynamic dependencies, [tool.uv.sources]
# and [tool.poetry.*] all slipped past a three-table allowlist), so every
# entry here must earn its place:
#
# * ``project.name/description/readme/version/urls/scripts`` — artifact
#   metadata and console entry points: describe the thing built, never
#   what is imported to build or run it. (``scripts`` executes the
#   project's own code, which the diff already reviews; it cannot pull
#   a new package in.)
# * ``tool.ruff`` / ``tool.pytest`` / ``tool.coverage`` / ``tool.mypy`` —
#   dev-tool configuration for tools the factory itself pins and runs;
#   none of them can name an import that enters the built environment.
# * ``tool.setuptools.package-data`` — which existing files ship in the
#   wheel; the F-31 case (a py.typed line), and a file that exists in
#   the diff either way.
#
# Anything else — an unknown ``tool.*`` table included — compares, and a
# difference escalates: a new table class that can carry dependencies
# fails closed until a human allowlists it here.
_INERT_PYPROJECT_PATHS = deps._INERT_PYPROJECT_PATHS
_strip_inert = deps._strip_inert
_prune_empty = deps._prune_empty
_pyproject_surface_unchanged = deps.pyproject_surface_unchanged


def _pytest_config_at(repo: Path, ref: str, path: str, tables: list) -> tuple[dict, str | None]:
    """The pytest-config surface of one file at one ref, for the
    runner-config table check (F-46 AC-4).

    Each named table/section's content, with absent tables as ``None`` —
    so "the table was removed" compares unequal against "the table
    exists". A file absent from the ref has no surface; a file present
    but unparseable carries an error, and the caller fails the whole
    comparison closed (an unreadable config cannot be proven unchanged).

    Args:
        repo: Repository holding ``ref``.
        ref: The ref to read the file from.
        path: Repo-relative config file path.
        tables: The table/section names the schema's runner-config policy
            declares for this file.

    Returns:
        ``(surface, error)`` — the ``{table: content-or-None}`` mapping and
        an error string when the file is present but unparseable.
    """
    surface: dict = {table: None for table in tables}
    # Absence must be PROVEN from the TREE (``git ls-tree`` needs no
    # blob, so a lazy blob fetch in a --filter=blob:none clone can never
    # turn "absent" into a lie, and no exit-code reading of a failed
    # call is misread): every other failure — dead git, timeout, broken
    # ref — is an ERROR, and "unreadable" fails the comparison closed;
    # it must never masquerade as "absent" (round 1 finding 6, round 3
    # finding 3).
    try:
        listing = _git(repo, "ls-tree", ref, "--", f":(literal){path}")
    except (GateError, UnicodeDecodeError) as exc:
        return surface, f"cannot prove presence at {ref}:{path}: {exc}"
    if not listing.strip():
        return surface, None
    try:
        content = _git(repo, "show", f"{ref}:{path}")
    except (GateError, UnicodeDecodeError) as exc:
        return surface, f"unreadable at {ref}:{path}: {exc}"
    if path.endswith(".toml"):
        try:
            doc = tomllib.loads(content)
        except tomllib.TOMLDecodeError as exc:
            return surface, f"TOML parse error: {exc}"
        for table in tables:
            node: Any = doc
            for part in table.split("."):
                if not isinstance(node, dict) or part not in node:
                    node = None
                    break
                node = node[part]
            surface[table] = node
    else:
        parser = configparser.ConfigParser(interpolation=None)
        # Option names are case-sensitive: pytest's own ini reading is,
        # and ConfigParser's default lowercasing compared an inert
        # ``Addopts`` at base equal to a live ``addopts`` at head
        # (round 3, finding 4).
        # the documented configparser idiom (assigning the transform);
        # the stubs type the slot as a method — narrow, rule-named
        # ignore (F-51/A-7, counted in test_f51's allowlist)
        parser.optionxform = str  # pyright: ignore[reportAttributeAccessIssue]
        try:
            parser.read_string(content)
        except configparser.Error as exc:
            return surface, f"config parse error: {exc}"
        for table in tables:
            surface[table] = dict(parser[table]) if parser.has_section(table) else None
    return surface, None


def _runner_config_change(path: str, verb: str, repo, base_ref, head_ref) -> str | None:
    """F-46 AC-4 (M-4): a change to test-runner CONFIGURATION is a
    protected-path touch whatever the profile says — the runner decides
    whether the contract tests run at all, so it is judge surface like
    the validator itself. Whole files (conftest.py, pytest.ini) are
    covered by the default globs unioned into the protected list;
    pyproject.toml/setup.cfg/tox.ini are NOT whole-file protected
    (dependency bumps must still flow to the new-dependency rule) —
    their pytest tables/sections are compared between the merge-base and
    head, added or removed included. Unparseable at either end, or no
    refs to compare: fail closed, exactly like the dependency rule.

    Args:
        path: The changed path (its basename names the config file).
        verb: The change verb from the event split.
        repo: Repository holding both refs, when the caller passed them.
        base_ref: Base ref (compared from the merge-base).
        head_ref: Head ref carrying the slice.

    Returns:
        The finding text, or ``None`` when the pytest config is provably
        unchanged.
    """
    tables = runner_config_policy()["pytest_tables"].get(path.rsplit("/", 1)[-1])
    if tables is None:
        return None
    if repo is None or not base_ref or not head_ref:
        return (
            f"protected path {verb}: {path} — test-runner configuration "
            "touched with no refs to compare its pytest table; failing closed"
        )
    merge_base = _git(Path(repo), "merge-base", base_ref, head_ref).strip()
    before, before_err = _pytest_config_at(Path(repo), merge_base, path, tables)
    after, after_err = _pytest_config_at(Path(repo), head_ref, path, tables)
    if before_err or after_err:
        side = "head" if after_err else "the merge-base"
        return (
            f"protected path {verb}: {path} — its pytest configuration is "
            f"unparseable at {side} ({after_err or before_err}); failing closed"
        )
    if before != after:
        return (
            f"protected path {verb}: {path} — its pytest configuration "
            f"changed between {merge_base[:12]} and {head_ref}"
        )
    return None


def check_diff_policy(profile: dict, changes: list, task: dict | None = None,
                      matched_flags: set | None = None, *,
                      repo: Path | str | None = None,
                      base_ref: str | None = None,
                      head_ref: str | None = None,
                      dependency_analyser=None):
    """Apply the L0 diff policy to a set of changed paths.

    FAIL classes (findings): protected path touched (added, modified or
    deleted — adding one of the task's own contract test files is allowed),
    test file deleted, and — F-65 — a change outside the task's declared
    file scope. Escalation classes (no FAIL by themselves): undeclared
    risk path touched (flag added; forces a human merge), dependency
    manifest changed. The skip-marker, assertion, credential and
    lint-suppression sentinels (F-25) scan in
    :func:`factory.sentinels.builtin_sentinel_findings`, not here — one
    home for the standing set.

    F-65 scope boundary, stated: this gates WHICH FILES change, not
    what changes inside them. Unrelated edits inside an in-scope file
    stay L2's to catch against ``out_of_scope`` — an L0 pass is never
    read as "scope verified". Every change class is judged (added,
    modified, deleted, type-change, mode-only — git reports each as a
    path with a status — a submodule pointer bump, both sides of a
    rename, the destination of a copy) on the exact path string git
    reports, through the scope matcher
    (:func:`factory.gates.scope_matches`): a case variant or
    Unicode-normalisation look-alike of an in-scope path is out of
    scope, and a symlink is judged by its own path, never its target.
    The allowed set is exactly: the task's ``scope.paths``, the
    profile's ``paths.generated`` (AC-4) and the task's contract test
    files (written red-first by the implementer) — nothing else is
    implicit. A task that declares no scope is not judged here at all:
    requiring the scope is the approval and run refusals' job
    (``scope_missing``), and the replay corpus / pre-F-65 revalidations
    call this policy with scope-less tasks. Scope never overrides
    protection: a protected path inside the scope still fails exactly
    as today, and a path both protected and out of scope gets both
    findings.

    A modified ``pyproject.toml`` is diff-aware when refs are supplied:
    the escalation fires only if the dependency surface —
    ``[project].dependencies``, ``[project].optional-dependencies``,
    ``[build-system].requires`` — actually changed between the
    merge-base and head (F-31 run blocker: a bare
    ``[tool.setuptools.package-data]`` table falsely escalated and
    skipped every remaining gate). Everything else fails closed: any
    other manifest, an added/deleted/renamed pyproject, a parse error
    on either side, or a direct call without refs, escalates exactly as
    the path-match rule always did.

    Args:
        profile: The loaded ``project.yaml`` mapping.
        changes: ``FileChange`` list from ``diff_file_changes``.
        task: The task record (its ``risk``, ``scope`` and acceptance
            test refs).
        matched_flags: The diff's matched risk flags, when the caller
            already computed them (:func:`factory.sentinels.matched_risk_flags`
            — computed once per L0 run and passed through); ``None``
            computes them here for direct callers.

    Returns:
        ``(findings, escalations, risk_flags_added, matched_flags)``.
    """
    task = task or {}
    paths = profile.get("paths") or {}
    contract_files = contract_test_files(task)
    declared = list(paths.get("protected") or [])
    # F-46 AC-4: the schema-level runner-config default is unioned in
    # HERE as well as in load_profile — the protection is structural, so
    # even a hand-built profile dict (a test fixture, a future caller)
    # cannot narrow it. A profile can only widen the set.
    # F-63 AC-4: the factory-control set (.factory/**) unions in the
    # same way, at the same seam — the security config protects itself
    # whatever the profile (or a hand-built dict) says.
    runner_globs = [*runner_config_policy()["protected_globs"],
                    *default_protected_control()]
    verify_files = list((profile.get("verify") or {}).get("files") or [])
    protected = (
        declared + sorted(contract_files)
        + [glob for glob in (*runner_globs, *verify_files) if glob not in declared]
    )
    manifests = profile.get("dependency_manifests") or []
    # F-65 AC-2: the declared file scope. Present only when the task
    # declares one — see the docstring's boundary note. Generated globs
    # (AC-4) and the contract test files join the allowed set; nothing
    # else does.
    scope_paths = list(
        (task.get("scope") or {}).get("paths") or []
    ) if isinstance(task.get("scope") or {}, dict) else []
    allowed_globs = scope_paths + list(paths.get("generated") or [])
    scope_declared = bool(scope_paths)

    findings: list[Finding] = []
    escalations: set[str] = set()

    def events(change):
        """(path, verb) pairs; a rename deletes the old path, modifies the new."""
        if change.status == "R":
            return [(change.old_path, "deleted"), (change.path, "modified")]
        verb = {"A": "added", "M": "modified", "D": "deleted", "T": "modified",
                "C": "added"}.get(change.status)
        return [(change.path, verb)] if verb else []

    for change in changes:
        for path, verb in events(change):
            # F-65 AC-2: outside the declared scope is a FAIL finding
            # (not an escalation — the fix round can revert it, and the
            # SAME path two rounds running escalates
            # scope_change_needed one layer up, in the orchestrator).
            # Scope never overrides protection: both findings fire when
            # both apply.
            if scope_declared and path not in contract_files \
                    and not scope_matches(path, allowed_globs):
                findings.append(
                    Finding(
                        "out_of_scope",
                        f"out of scope: {verb} {path} — not in the "
                        f"declared scope ({', '.join(scope_paths)}); "
                        "revert it, or request the wider scope "
                        "(request_scope tool) so the owner can widen the "
                        "contract",
                        file=path,
                    )
                )
            # The gate runner's venv (factory.pipeline.gatesandbox._create_gate_venv)
            # is factory infrastructure inside the clone: a tracked path
            # under .venv/ means an implementer `git add -f`-ed planted
            # environment (a .pth is imported code) into the tree the gates
            # would run through. protected_path_touched — the standing
            # class for paths an agent must never write — independently of
            # the profile's list, like the venv-creation refusal one layer
            # up (review round on #74).
            if path == ".venv" or path.startswith(".venv/"):
                findings.append(
                    Finding(
                        "protected_path_touched",
                        f"tracked gate-venv path {verb}: {path} — a committed "
                        ".venv is planted environment, never project source",
                        file=path,
                    )
                )
                escalations.add("protected_path_touched")
            # Adding counts too: a new conftest.py or a new file under a
            # protected glob changes how the contract tests run. The task's
            # own contract test files are the exception — the implementer
            # must create them (red-first); once they exist, edits are locked.
            touched = verb in ("modified", "deleted") or (
                verb == "added" and path not in contract_files
            )
            if touched and _matches(path, protected):
                findings.append(
                    Finding(
                        "protected_path_touched",
                        f"protected path {verb}: {path}",
                        file=path,
                    )
                )
                escalations.add("protected_path_touched")
            if _matches(path, manifests) and not _pyproject_surface_unchanged(
                change, path, repo=repo, base_ref=base_ref, head_ref=head_ref,
            ):
                # F-71 AC-4: with an analyser (run_l0 always passes one),
                # a manifest change passes only when every added package
                # is declared (direct ones) and passes the registry
                # checks — the analyser records its evidence on
                # ``.checks`` for the report. Without one (direct
                # callers), the pre-F-71 blanket rule holds: escalate.
                if dependency_analyser is None \
                        or not dependency_analyser.allows(change, path):
                    escalations.add("new_dependency")
            # F-46 AC-4 (M-4): test-runner configuration is protected
            # whatever the profile says — a runner the implementer
            # reshapes judges its own tests.
            runner_hit = _runner_config_change(path, verb, repo, base_ref, head_ref)
            if runner_hit is not None:
                findings.append(
                    Finding("protected_path_touched", runner_hit, file=path)
                )
                escalations.add("protected_path_touched")

        if change.status == "D" and _is_test_file(change.path):
            findings.append(
                Finding("test_deleted", f"test file deleted: {change.path}", file=change.path)
            )
        # Renaming a test out of the test paths stops it being collected:
        # a deletion, even when the content is unchanged (R100, no hunks).
        if (
            change.status == "R"
            and _is_test_file(change.old_path or "")
            and not _is_test_file(change.path)
        ):
            findings.append(
                Finding(
                    "test_deleted",
                    f"test file renamed out of test paths: {change.old_path} -> {change.path}",
                    file=change.old_path,
                )
            )

    if matched_flags is None:
        matched_flags = matched_risk_flags(paths.get("risk") or {}, changes)
    risk_flags_added = sorted(matched_flags - set(task.get("risk") or []))
    if risk_flags_added:
        escalations.add("risk_path_touched")

    findings.sort(key=lambda f: (f.id, f.file or "", f.line or 0))
    return findings, sorted(escalations), risk_flags_added, matched_flags


def _commit_message(repo: Path, sha: str) -> str:
    """One commit's full message, decoded with replacement.

    ``git log -1 --format=%B`` returns the message as stored — raw bytes,
    whatever encoding they carry (a latin-1 body is not re-encoded on
    output). The shared hardened ``_git`` decodes strictly and would
    CRASH the scan on such a commit, so this call passes its one decode
    override (``errors="replace"``) through the same invocation — every
    commit is scanned, never skipped, never a crashed gate (F-46 AC-1,
    M-2's neighbour), and future hardening of ``gates.git`` reaches it.

    Args:
        repo: Repository holding the commit.
        sha: The commit sha whose full message is wanted.

    Returns:
        The commit message decoded as UTF-8 with U+FFFD replacement.
    """
    return _git(repo, "log", "-1", "--format=%B", sha, errors="replace")


def attribution_findings(repo: Path, base_ref: str, head_ref: str) -> list:
    """FAIL findings for AI-attribution trailers in the branch's own
    commits (F-42 AC-1; per-commit reads since F-46/M-2).

    The shas between the merge-base and head are listed first
    (``git rev-list``), then each commit's FULL message is read on its
    own (``git log -1 --format=%B <sha>``, bytes with replacement
    decoding) and matched against
    :data:`factory.attribution.ATTRIBUTION_PATTERNS` — the ONE list the
    publish step refuses PR text with, so a trailer blocked here is also
    blocked at the PR seam and a squash commit can't inherit one. One
    message per read means no separator byte to split a combined log on:
    a commit body embedding ``\\x1e``/``\\x1f`` before its trailer is
    scanned like any other (M-2 — the implementer writes its own
    commits, so the message is attacker-controlled bytes). Only the
    branch's own commits are scanned: trailers already sitting on the
    base (this repo's ``main`` carries five) belong to the base's
    history, which F-42 deliberately does not rewrite (AC-6). A human
    ``Co-Authored-By`` passes — the patterns name AI authors and AI
    vendor addresses, not the trailer itself.

    Args:
        repo: Repository holding ``base_ref`` and ``head_ref``.
        base_ref: The base the slice branched from.
        head_ref: The slice's branch ref.

    Returns:
        One ``attribution_trailer`` finding per offending commit, naming
        the commit, the matched line and the pattern class.
    """
    merge_base = _git(repo, "merge-base", base_ref, head_ref).strip()
    shas = _git(repo, "rev-list", f"{merge_base}..{head_ref}").split()
    findings: list[Finding] = []
    for sha in shas:
        match = attribution_match(_commit_message(repo, sha))
        if match is not None:
            name, line = match
            findings.append(
                Finding(
                    "attribution_trailer",
                    f"commit {sha[:12]}: AI attribution in the commit message "
                    f"({name}): {line[:200]!r} — rewrite this branch's history "
                    "without it; a human Co-Authored-By passes, machine "
                    "attribution does not",
                )
            )
    return findings


def _load_baseline(profile: dict, repo: Path, base_ref: str):
    """Load the baseline file named by the profile, as committed at base.

    Reading it from ``base_ref`` rather than the checkout means the slice's
    own edits to the baseline (widened ``known_errors``, a lowered
    ``min_tests``) cannot exempt the slice. Bumps land via a human merge.

    Args:
        profile: The loaded ``project.yaml`` mapping.
        repo: Repository holding ``base_ref``.
        base_ref: The trusted ref the baseline is read from.

    Returns:
        ``(baseline, missing_finding)`` — the parsed mapping (``None`` when
        no baseline is declared, ``{}`` when unreadable) and a FAIL finding
        when a declared baseline file can't be read.
    """
    declared = profile.get("baselines")
    if not declared:
        return None, None
    try:
        data = json.loads(_git(repo, "show", f"{base_ref}:{declared}"))
    except (GateError, json.JSONDecodeError) as exc:
        return {}, Finding(
            "baseline_missing",
            f"baseline file {declared} unreadable ({exc}); every error is new",
            file=declared,
        )
    if not isinstance(data, dict):
        return {}, Finding(
            "baseline_missing", f"baseline file {declared} is not a JSON object", file=declared
        )
    return data, None


def _is_int(value) -> bool:
    """True for real ints; ``bool`` is an ``int`` subclass and is rejected."""
    return isinstance(value, int) and not isinstance(value, bool)


def _error_map(raw) -> dict | None:
    """Validate a ``{file: [line, ...]}`` map; ``None`` if malformed."""
    if not isinstance(raw, dict):
        return None
    result: dict[str, set[int]] = {}
    for file, lines in raw.items():
        if not isinstance(lines, list) or not all(_is_int(n) for n in lines):
            return None
        result.setdefault(posixpath.normpath(file), set()).update(lines)
    return result


def normalise_baseline(baseline: dict):
    """Reduce a baseline mapping to the exemptions and floor L0 applies.

    Accepts the factory keys (``known_errors``, ``min_tests``) and
    SoloAdventurer's (``known_typecheck_errors.files``, ``jest.tests``).

    Args:
        baseline: The parsed baseline mapping.

    Returns:
        ``(known_errors, min_tests, findings, notes)``. Any malformed
        section yields a ``baseline_invalid`` finding and exempts nothing
        (``known_errors`` is emptied); the floor is kept if it parsed.
    """
    findings: list[Finding] = []
    notes: list[str] = []

    def invalid(text: str) -> None:
        findings.append(Finding("baseline_invalid", f"{text}; no error is exempted"))

    if not isinstance(baseline, dict):
        invalid("baseline must be a JSON object")
        return {}, None, findings, notes

    error_maps = []
    if "known_errors" in baseline:
        error_maps.append(("known_errors", baseline["known_errors"]))
    if "known_typecheck_errors" in baseline:
        section = baseline["known_typecheck_errors"]
        files = section.get("files") if isinstance(section, dict) else None
        error_maps.append(("known_typecheck_errors.files", files))

    floors = []
    if "min_tests" in baseline:
        floors.append(("min_tests", baseline["min_tests"]))
    if "jest" in baseline:
        section = baseline["jest"]
        floors.append(("jest.tests", section.get("tests") if isinstance(section, dict) else None))

    if not error_maps and not floors:
        invalid(
            "baseline has none of known_errors, known_typecheck_errors, "
            f"min_tests, jest (keys: {sorted(baseline)})"
        )
        return {}, None, findings, notes

    known_errors: dict[str, set[int]] = {}
    for key, raw in error_maps:
        parsed = _error_map(raw)
        if parsed is None:
            invalid(f"baseline {key} must map file -> [int line, ...], got {raw!r}")
            continue
        for file, lines in parsed.items():
            known_errors.setdefault(file, set()).update(lines)
    if findings:
        known_errors = {}

    min_tests = None
    for key, value in floors:
        if not _is_int(value) or value < 0:
            invalid(f"baseline {key} must be a non-negative int, got {value!r}")
            continue
        min_tests = value if min_tests is None else max(min_tests, value)
    if not floors:
        notes.append("baseline declares no test-count floor; floor not applied")
    return known_errors, min_tests, findings, notes


def command_cwd(command: str) -> str:
    """The directory a ``cd <dir> && ...`` command runs in, else ``""``."""
    m = _CD_PREFIX.match(command)
    return m.group("dir") if m else ""


def repo_relative(file: str, cwd: str, repo: Path) -> str:
    """Map a reported error path onto the repo-relative baseline key space.

    Args:
        file: The path as the tool reported it.
        cwd: The command's working directory (``command_cwd``), repo-relative
            or absolute.
        repo: The repository root.

    Returns:
        A normalised repo-relative posix path, or the normalised input when
        it lies outside the repo (it then matches no baseline entry).
    """
    joined = posixpath.normpath(posixpath.join(cwd, file))
    if posixpath.isabs(joined):
        try:
            return Path(joined).resolve().relative_to(repo.resolve()).as_posix()
        except ValueError:
            return joined
    return joined


def _assert_checkout(repo: Path, head_ref: str) -> None:
    """Refuse to gate a working tree that isn't exactly ``head_ref``.

    The diff is computed from refs but the commands run on the checkout;
    if they disagree, the verdict would describe code nobody reviewed.

    Raises:
        GateError: HEAD isn't ``head_ref``'s commit, or the tree is dirty.
    """
    head = _git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
    want = _git(repo, "rev-parse", "--verify", f"{head_ref}^{{commit}}").strip()
    if head != want:
        raise GateError(
            f"checkout HEAD {head[:12]} is not head_ref {head_ref} ({want[:12]})"
        )
    dirty = _git(repo, "status", "--porcelain").strip()
    if dirty:
        raise GateError(
            f"working tree is not clean at head_ref {head_ref}:\n{dirty[:500]}"
        )


def run_l0(
    profile: dict,
    repo: Path | str,
    base_ref: str,
    head_ref: str,
    task: dict | None = None,
    baseline: dict | None = None,
    timeout_sec: int = 600,
    runner: CommandRunner | None = None,
    registry_client=None,
) -> L0Report:
    """Run the full L0 gate on a checkout of the slice's branch.

    The caller (F-10) passes a clean clone checked out at ``head_ref``:
    the diff comes from refs but the commands run on the working tree, so
    a checkout at any other commit, or with uncommitted or untracked
    files, raises ``GateError`` instead of gating code nobody reviewed.
    Commands are shell strings from
    ``project.yaml`` and run through ``runner``: unconfined by default
    (fixture tests); F-10 passes the F-05 sandboxed runner, because the
    commands execute the agent's code.

    Args:
        profile: The loaded ``project.yaml`` mapping.
        repo: Repository holding ``base_ref`` and ``head_ref``.
        base_ref: Base ref (compared from the merge-base).
        head_ref: The slice's branch ref.
        task: The task record (risk flags, contract test refs,
            dependencies).
        baseline: Baseline mapping; when ``None``, loaded from the
            profile's ``baselines`` path as committed at ``base_ref``.
        timeout_sec: Per-command wall-clock cap.
        runner: Executes each profile command. Default: unconfined
            :func:`~factory.gates.run_command`; F-10 passes the sandboxed
            runner (the commands execute the agent's code).
        registry_client: The F-71 registry client for added-dependency
            checks (parent-side, outside the sandbox). Default: the real
            :class:`factory.registry.RegistryClient`; tests inject a
            stub at its ONE network seam.

    Returns:
        The ``L0Report``; verdict is ``"fail"`` iff any finding exists.
        Its ``would_refuse`` holds what the registry's observing rules
        would have refused (F-126) — it decides nothing and is not
        serialized; a rule in enforce mode refuses as an ordinary finding.

    Raises:
        GateError: If git can't produce the diff (bad refs, git missing),
            the checkout isn't a clean tree at ``head_ref``, or the
            commits the push would publish cannot be read to their end
            (F-121: the credential scan refuses, it never reads as clean).
    """
    from factory.registry import RegistryClient

    repo = Path(repo)
    _assert_checkout(repo, head_ref)
    changes = diff_file_changes(repo, base_ref, head_ref)
    # Matched risk flags: computed ONCE here and passed through the diff
    # policy, the built-in sentinels and the project sentinels — one
    # implementation (factory.sentinels.matched_risk_flags), one
    # computation per run (F-25 review finding 7).
    risk_globs = (profile.get("paths") or {}).get("risk") or {}
    matched = matched_risk_flags(risk_globs, changes)
    # F-71 AC-4: the added-dependency policy — parent-side, at the same
    # refs the diff came from. The client is injectable so no test ever
    # touches the network; the real one runs in the orchestrator.
    analyser = deps.DependencyAnalyser(
        task or {}, repo, base_ref, head_ref,
        client=registry_client or RegistryClient(),
    )
    findings, escalations, risk_flags_added, _matched = check_diff_policy(
        profile, changes, task, matched_flags=matched,
        repo=repo, base_ref=base_ref, head_ref=head_ref,
        dependency_analyser=analyser,
    )
    # F-42 AC-1: the branch's own commit messages carry no AI attribution
    # — before anything is pushed, on every round (each round re-runs L0,
    # and a fix round hands the finding back so the implementer rewrites
    # its own branch history).
    findings.extend(attribution_findings(repo, base_ref, head_ref))
    # F-25: the built-in sentinel pass — pure diff scans; a credential hit
    # escalates immediately (nothing is pushed before a passing round, but
    # a passing retry would push the branch whose local history still
    # holds the credential commit). Each sentinel leaves a result
    # (pass/fail) on the report so the attempt record and the PR body can
    # show what was checked. The project sentinel COMMANDS run later,
    # after setup (F-25 review finding 1).
    #
    # F-121 AC-2: the credential check covers every commit the push would
    # publish, not only the net diff — a credential one commit added and
    # a later one removed is invisible above and still leaves with the
    # push. The scan's findings join the built-in pass, so the verdict,
    # the result row and the escalation come from the one place a net-diff
    # hit takes: credential_added, no retry, before any review session.
    # A line the net diff shows is the net-diff sentinel's finding: the
    # scan reports the rest, so one line gives one finding.
    commit_findings = credential_commits(
        repo, base_ref, head_ref, net_visible=net_credential_lines(changes))
    builtin_findings, sentinel_results, sentinel_escalations = builtin_sentinel_pass(
        profile, changes, matched, commit_findings=commit_findings
    )
    findings.extend(builtin_findings)
    escalations = sorted(set(escalations) | set(sentinel_escalations))
    # F-126: the registry's observable rules that are judged from the
    # diff. An ENFORCING rule's finding joins this list and fails the
    # gate like any other; an OBSERVING rule's record rides the report
    # beside the list (``would_refuse``), so the verdict, the finding
    # list and everything that reads them are exactly those of a run
    # without the rule — the run stores the record beside the layers.
    # One question per rule, asked in the registry (gatemodes.decide).
    rule_findings, would_refuse = gatemodes.scan_findings(
        profile, changes, task or {})
    findings.extend(rule_findings)

    preexisting: list[str] = []
    missing = None
    if baseline is None:
        baseline, missing = _load_baseline(profile, repo, base_ref)
    known_errors: dict[str, set[int]] = {}
    min_tests = None
    if missing:
        findings.append(missing)
    elif baseline is not None:
        known_errors, min_tests, invalid, notes = normalise_baseline(baseline)
        findings.extend(invalid)
        preexisting.extend(notes)

    commands = profile.get("commands") or {}

    results: list[CommandResult] = []
    setup_failed = False
    setup_command = commands.get("setup")
    if setup_command:
        result = (runner or _run_command)("setup", setup_command, repo, timeout_sec)
        results.append(result)
        if result.timed_out or result.exit_code != 0:
            findings.append(
                Finding(
                    "setup_failed",
                    f"setup failed (exit {result.exit_code}); remaining gates skipped",
                )
            )
            setup_failed = True
    if not setup_failed:
        # Project sentinel commands run only after setup has succeeded
        # (F-25 review finding 1): a sentinel may need the environment
        # setup installs, and a fresh-clone failure before setup would
        # escalate a correct change. When setup fails they are recorded
        # skipped, never run.
        project_findings, project_results, project_escalations = run_project_sentinels(
            profile, matched, repo, runner=runner, timeout_sec=timeout_sec
        )
        findings.extend(project_findings)
        sentinel_results.extend(project_results)
        escalations = sorted(set(escalations) | set(project_escalations))
    else:
        sentinel_results.extend(
            skipped_project_results(profile, "setup failed; sentinel not run")
        )

    ordered = [(g, commands.get(g)) for g in _GATE_ORDER]
    ordered += sorted((f"extra:{k}", v) for k, v in (commands.get("extra") or {}).items())
    if not setup_failed:
        for name, command in ordered:
            if not command:
                continue
            result = (runner or _run_command)(name, command, repo, timeout_sec)
            results.append(result)
            if result.exit_code == 0 and not result.timed_out:
                continue
            if result.timed_out:
                findings.append(
                    Finding(
                        "command_timeout",
                        f"{name} exceeded {timeout_sec}s: {result.command}",
                    )
                )
                continue
            errors = parse_errors(result.output)
            if not errors:
                findings.append(
                    Finding(
                        "command_failed",
                        f"{name} exited {result.exit_code} with no parsable error location: "
                        f"{result.output.strip()[:500]}",
                    )
                )
                continue
            cwd = command_cwd(command)
            errors = sorted(
                {
                    (repo_relative(f, cwd, repo), n, msg)
                    for f, n, msg in errors
                }
            )
            owned = [e for e in errors if repo_owned(e[0])]
            for file, line, message in owned:
                if line in known_errors.get(file, set()):
                    preexisting.append(f"{file}:{line} pre-existing (baselined), not a failure")
                else:
                    where = f"{file}:{line}" + (f": {message}" if message else "")
                    findings.append(
                        Finding(
                            "new_error",
                            f"{name}: new error at {where} (not in baseline)",
                            file=file,
                            line=line,
                        )
                    )
            marker = _failure_marker(result.output)
            if marker:
                findings.append(
                    Finding(
                        "command_failed",
                        f"{name} exited {result.exit_code} reporting a failure no "
                        f"baseline entry covers: {marker}",
                    )
                )
            elif not owned:
                # Every parsed location was a framework/foreign frame
                # (dropped from new_error, INC-005) and no marker fired:
                # nothing in the repo or its baseline explains the
                # non-zero exit, so it fails like an unparsable one.
                findings.append(
                    Finding(
                        "command_failed",
                        f"{name} exited {result.exit_code} with no repo-owned error "
                        f"location: {result.output.strip()[:500]}",
                    )
                )

    if min_tests is not None:
        test_result = next((r for r in results if r.name == "test"), None)
        count = parse_test_count(test_result.output) if test_result else None
        if count is None:
            findings.append(
                Finding(
                    "test_count_unknown",
                    f"baseline floor is {min_tests} passing tests but no "
                    "'N passed' count was read from the test command",
                )
            )
        elif count < min_tests:
            findings.append(
                Finding(
                    "test_count_dropped",
                    f"passing tests dropped: {count} < baseline {min_tests}",
                )
            )

    findings.sort(key=lambda f: (f.id, f.file or "", f.line or 0))
    return L0Report(
        verdict="fail" if findings else "pass",
        findings=findings,
        escalations=escalations,
        risk_flags_added=risk_flags_added,
        dependency_checks=list(analyser.checks),
        command_results=results,
        preexisting_notes=sorted(set(preexisting)),
        sentinel_results=sentinel_results,
        would_refuse=would_refuse,
    )
