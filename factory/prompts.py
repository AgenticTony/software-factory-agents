"""Seat prompts — BUILD-ORDER F-09.

The factory's agent seats run project-agnostic prompt *files* assembled
with per-run project specifics. The files adapt mattpocock/skills @
``49dd158`` (MIT — vendored under ``prompts/vendor/mattpocock-skills/`` with
the license and the source SHA); they are pinned by content hash in
``tests/test_f09.py`` (the JobFinderOS pattern), never loaded as live skills.

Assembly rules (VALIDATOR-SPEC L2):

* The **implementer** gets the project's mechanics (test command, protected
  paths) and *never* the project's ``standards`` files — standards live with
  the reviewer, who judges the diff with the least context pressure, not with
  the implementer, who has the most.
* The **reviewer** gets the base prompt — axes, smell baseline, mandatory
  checklist, test-quality checks — plus every ``standards`` file's content,
  or an explicit "baseline only" statement when the project documents none.
* The reviewer **seats** (F-94) differ by lens, never by base: seat 1 (and
  every odd seat) gets exactly the assembled reviewer prompt — contract
  conformance plus the standards axis — and seat 2 (every even seat) the
  same text plus :data:`DEFECT_HUNT_LENS`. A one-seat fan-out gets both.
  :func:`reviewer_seat_prompts` is the one place the assignment is made;
  every review site (round, final, revalidate, eval) and every per-seat
  retry asks it, and :func:`prompt_versions` hashes each seat's own text.
* The **verifier** (F-38) gets the same standards assembly as the reviewer:
  it votes reviewer findings in or out, and judging whether a finding is
  "style-only" or cites a real documented standard needs the same texts.

Layout for caching (F-132 AC-3): every assembled seat prompt is its
SHARED seat text first and its per-project content last (``## This
project``, ``## Project standards``), and nothing run-specific (a time,
a run id, an attempt number) is in a system prompt: the assemblers read
a profile and nothing else, so a seat's system prompt is byte-identical
across every task and run of one project — a prompt-cache prefix. What
varies by task reaches a seat in its user prompt.

ONE seat is the named exception, by the reviewer's ruling of
2026-12-09 (an owner decision; an amendment of the wording is with the
owner): the defect-hunt lens FOLLOWS the project standards, so a hunt
seat's prompt is the conformance seat's WHOLE prompt plus the lens — a
strict extension, and the longest prefix two reviewer seats can share.
Moving the lens ahead of the standards would cut that shared prefix to
the file and the rubric, which is the cache cost the rule exists to
avoid. The exception holds only while the hunt prompt is exactly that
extension (:func:`reviewer_seat_prompts`; ``tests/test_f132.py::
test_ac_3`` pins it). :func:`assembled_seat_prompts` is every assembled
prompt of one profile, the list the layout test walks.

Prompts are read orchestrator-side only: inside the sandbox the repo
(including ``prompts/``) is unreadable by design (F-06), so the orchestrator
assembles, hashes and hands the text to the session via its options — never
a path.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import tempfile
from pathlib import Path

# F-51 (I-1): the seat prompts ship inside the package
# (factory/data/prompts), resolved through importlib.resources — the
# same one resolver as the schemas and the toolkit (no __file__ escapes,
# no CWD-relative reads).
PROMPTS_DIR = Path(
    str(importlib.resources.files("factory").joinpath("data", "prompts"))
)
IMPLEMENTER_FILE = "implementer.md"
REVIEWER_FILE = "reviewer.md"
VERIFIER_FILE = "verifier.md"
# F-125: the grader — the eval's seat that judges one review finding
# against one answer key. Its own file and nothing assembled around it
# (no standards, no rubric: it rates nothing and reads no code), pinned
# by hash in tests/test_f09.py like every seat prompt.
GRADER_FILE = "grader.md"

# F-132: every seat prompt file, once each — the files the audit covers
# (AC-1), the hashes an eval report names (AC-2) and the files the CI
# check demands a non-regression record for. A seat prompt that is a
# file joins here and nowhere else.
SEAT_PROMPT_FILES = (IMPLEMENTER_FILE, REVIEWER_FILE, VERIFIER_FILE,
                     GRADER_FILE)


# F-103: the severity rubric — ONE shared block, defined here and
# included byte-for-byte in every reviewer seat prompt (the final full
# review runs on the same assembled reviewer prompts) and in the verifier
# prompt. Pinned by literal in tests/test_f103.py — editing it here
# without the pin fails the test. The block lives in the SYSTEM prompt,
# above the untrusted contract, diff and finding text a seat is handed in
# its user prompt, so injected "rate everything minor" text in a diff
# competes with the rubric, not replaces it; whether a vote can actually
# move a severity is enforced by l2's two-vote rule, never by the prompt.
# The implementer never sees it: it does not rate findings.
SEVERITY_RUBRIC = (
    "## The severity rubric\n"
    "\n"
    "Whether a finding blocks depends on what it can cost production, "
    "not on how the review felt. Rate every finding with this table:\n"
    "\n"
    "| Severity | Bucket | Test | Route |\n"
    "|---|---|---|---|\n"
    "| `blocking` | A | Certain on the main path: wrong output, data "
    "loss, an acceptance criterion not met, or a broken boundary "
    "(sandbox, push, budget, approval, secrets, auth, payments, verdict "
    "integrity) | fails the round, fix |\n"
    "| `major` | A | The same costs, reachable under an input or state "
    "the finding names | fails the round, fix |\n"
    "| `minor` | B | Real and wrong, but visible and caught by a human "
    "before harm: a misleading message, a noisy follow-up, a slow path, "
    "a weak test | PR body + F-82 follow-up, never blocks |\n"
    "| `note` | C | Polish: naming, comments, structure, style | PR body "
    "within the nit budget, else cut |\n"
    "\n"
    "A `blocking` or `major` finding states its failure scenario in "
    "`text`: the input or state, and the wrong result. \"Could be "
    "cleaner\" is never A.\n"
)


class PromptError(Exception):
    """A seat prompt cannot be assembled: missing file, or a ``standards``
    entry naming a file that doesn't exist in the project repo."""


def prompt_hash(text: str) -> str:
    """The prompt content hash (sha256 hex) recorded per attempt in
    ``prompt_versions`` and pinned per file in the tests."""
    return hashlib.sha256(text.encode()).hexdigest()


def load_prompt(name: str) -> str:
    """Read a prompt file from ``prompts/``.

    Args:
        name: File name, e.g. ``IMPLEMENTER_FILE``.

    Returns:
        The file's text.

    Raises:
        PromptError: If the file is missing or unreadable.
    """
    path = PROMPTS_DIR / name
    try:
        return path.read_text()
    except OSError as exc:
        raise PromptError(f"seat prompt {path} cannot be read: {exc}") from exc


#: F-132 AC-2: the standards files of the canary profile
#: :func:`seat_prompt_texts` assembles over — two, so the join between a
#: project's standards sections is certified too. Their content stands
#: for what varies by project and is no part of any certified hash; the
#: text the assembly puts AROUND it is.
CANARY_STANDARDS = ("canary-a.md", "canary-b.md")
_CANARY_STANDARD_TEXT = (
    "A canary standard: the project's own standards text stands here. "
    "It varies by project, so its content is no part of the certified "
    "hash — the text the assembly puts around it is.\n")
#: The canary profile's mechanics: every line the implementer's
#: ``## This project`` section can carry.
CANARY_MECHANICS = {
    "commands": {"test": "canary test command",
                 "test_ref": "canary one-test command"},
    "paths": {"protected": ["canary/protected/**", "canary/other/*.md"]},
}
#: Joins a seat's distinct canary texts before :func:`seat_prompt_hashes`
#: hashes them.
CANARY_JOIN = "\n\n<< canary >>\n\n"


def _seat_file(seat: str) -> str:
    """The seat prompt FILE a seat's text is certified under: every
    reviewer seat, whichever its lens, under ``reviewer.md``."""
    if seat == "implementer":
        return IMPLEMENTER_FILE
    if seat == "verifier":
        return VERIFIER_FILE
    if seat == "grader":
        return GRADER_FILE
    return REVIEWER_FILE


def _canary_profiles(root: Path) -> "list[dict]":
    """The profiles the certified hash is assembled over, each exercising
    one branch of the assembly: nothing per-project at all; and the
    project's mechanics with two standards files under ``root``."""
    return [
        {},
        {**CANARY_MECHANICS, "repo": {"path": str(root)},
         "standards": list(CANARY_STANDARDS)},
    ]


def seat_prompt_texts() -> dict[str, list[str]]:
    """Every distinct text a seat reads, per seat prompt file (F-132
    AC-2): the seat's prompt as the REAL assemblers build it for each
    canary profile (:func:`_canary_profiles`), first occurrence first.

    This is what :func:`seat_prompt_hashes` certifies. Nothing here is
    typed beside the canaries' own values, so a constant added to the
    assembly — a heading, a bullet's wording, a block like
    :data:`SEVERITY_RUBRIC` — is in these texts with no list to keep;
    ``tests/test_f132.py`` holds that (every string literal in the
    assembly code is in them).

    Returns:
        ``{file name: [text, …]}``, one entry per seat prompt file, in
        :data:`SEAT_PROMPT_FILES` order.

    Raises:
        PromptError: If a prompt file is missing or unreadable, or the
            canary standards cannot be written.
    """
    texts: "dict[str, list[str]]" = {name: [] for name in SEAT_PROMPT_FILES}
    try:
        with tempfile.TemporaryDirectory(prefix="factory-canary-") as tmp:
            root = Path(tmp)
            for name in CANARY_STANDARDS:
                (root / name).write_text(_CANARY_STANDARD_TEXT,
                                         encoding="utf-8")
            for profile in _canary_profiles(root):
                seats = assembled_seat_prompts(profile, reviewers=2)
                for seat, text in seats.items():
                    seen = texts[_seat_file(seat)]
                    if text not in seen:
                        seen.append(text)
    except OSError as exc:
        raise PromptError(
            f"the canary standards cannot be written for the certified "
            f"seat prompt hashes: {exc}") from exc
    return texts


def seat_prompt_hashes() -> dict[str, str]:
    """The hash every seat prompt is CERTIFIED at (F-132 AC-2): the
    sha256 of the seat's SHARED system-prompt text — everything a seat
    reads that does not vary by project or task — per seat prompt file
    (:data:`SEAT_PROMPT_FILES`, in order).

    An eval report records these for the prompts it ran with, and the CI
    check matches a non-regression record against them. So the hash
    covers what the assembly adds, not only the file: the severity
    rubric every reviewer seat and the verifier read
    (:data:`SEVERITY_RUBRIC`), the defect-hunt lens the hunt seat reads
    (:data:`DEFECT_HUNT_LENS`), the statement a project without
    standards gets, and the template each per-project section is written
    in (``## This project``, ``## Project standards`` and its sections).
    An edit to any of them changes a seat's system prompt, so it must
    move the hash and demand its own compare. Each figure is the sha256
    of the seat's distinct prompts as the real assemblers build them for
    the canary profiles (:func:`seat_prompt_texts`) — so a constant added
    to the assembly moves the hash with no list to keep:

    * ``implementer.md``: the file, alone and with the mechanics section;
    * ``reviewer.md``: the conformance seat's prompt and the hunt
      seat's — the first plus the lens — each without standards and
      with two standards files;
    * ``verifier.md``: the file, the rubric, without standards and with
      two standards files;
    * ``grader.md``: the file.

    A project's standards texts and mechanics are not part of it: they
    vary by project, and the project's own approval judges them. The
    hash of the file BYTES is a different figure — the one
    ``tests/test_f09.py`` pins and the audit (AC-1) is recorded at.

    The canaries and :data:`CANARY_JOIN` are part of the definition: a
    change to either moves every certified hash — and these figures are
    the root of every seat prompt's chain and the frozen prompt's shipped
    hash, both literals of ``tests/test_f132.py`` — so it is made only
    in a reviewed change that moves those literals too.

    Returns:
        ``{file name: sha256 hex}``, one entry per seat prompt file.

    Raises:
        PromptError: If a prompt file is missing or unreadable, or the
            canary standards cannot be written.
    """
    texts = seat_prompt_texts()
    return {name: prompt_hash(CANARY_JOIN.join(seen))
            for name, seen in texts.items()}


def _repo_root(profile: dict) -> Path:
    """The project's repo root: ``repo.path`` expanded (real profiles write
    ``~/Developer/...``) and resolved, so containment checks compare real
    filesystem locations, not spellings."""
    repo_path = (profile.get("repo") or {}).get("path") or "."
    return Path(repo_path).expanduser().resolve()


def _standards_path(profile: dict, rel: str) -> Path:
    """Resolve one ``standards`` entry to a path INSIDE the project repo.

    Standards are repo-relative (TASK-CONTRACT §5). An absolute entry is a
    contract violation, and an entry that escapes the repo — directly via
    ``..`` or through a symlink — would let a profile read any file on the
    machine into a prompt sent to the model provider. Both refuse.

    Args:
        profile: The loaded ``project.yaml`` mapping.
        rel: The repo-relative standards path.

    Returns:
        The resolved path, guaranteed inside the repo root.

    Raises:
        PromptError: If the entry is absolute or resolves outside the repo.
    """
    if Path(rel).is_absolute():
        raise PromptError(
            f"standards entry {rel!r} must be repo-relative, not absolute — "
            "fix project.yaml's 'standards' list"
        )
    root = _repo_root(profile)
    resolved = (root / rel).resolve()
    if not resolved.is_relative_to(root):
        raise PromptError(
            f"standards entry {rel!r} resolves outside the project repo "
            f"({root}) — fix project.yaml's 'standards' list"
        )
    return resolved


def assemble_implementer_prompt(profile: dict | None = None) -> str:
    """The implementer's system prompt: the base file plus this project's
    mechanics. Deliberately excludes the project's ``standards`` files
    (VALIDATOR-SPEC L2: standards live with the reviewer) — the task
    specifics reach the implementer through the contract (the user prompt),
    not the system prompt.

    Args:
        profile: The loaded ``project.yaml`` mapping (optional in tests).

    Returns:
        The assembled system prompt text.
    """
    prompt = load_prompt(IMPLEMENTER_FILE)
    profile = profile or {}
    commands = profile.get("commands") or {}
    protected = (profile.get("paths") or {}).get("protected") or []
    lines: list[str] = []
    if commands.get("test"):
        lines.append(f"- The project's tests run with: `{commands['test']}`")
    if commands.get("test_ref"):
        lines.append(f"- One named test runs with: `{commands['test_ref']}`")
    if protected:
        joined = ", ".join(f"`{pattern}`" for pattern in protected)
        lines.append(f"- Protected paths, never to be modified: {joined}")
    if lines:
        prompt += "\n\n## This project\n\n" + "\n".join(lines) + "\n"
    return prompt


def assemble_reviewer_prompt(profile: dict | None = None) -> str:
    """The reviewer's system prompt: the base file (two axes, smell
    baseline, mandatory checklist, test-quality checks), the F-103
    severity rubric (:data:`SEVERITY_RUBRIC`, one shared block — the
    final review runs on this same assembled prompt), plus the content of
    every project ``standards`` file — or an explicit statement that the
    project documents none, so the baseline runs alone (VALIDATOR-SPEC L2).

    Args:
        profile: The loaded ``project.yaml`` mapping (optional in tests).

    Returns:
        The assembled system prompt text.

    Raises:
        PromptError: If a ``standards`` entry is absolute, resolves outside
            the project repo, or names a file that doesn't exist or can't
            be read. A reviewer silently judging without its standards is
            worse than a loud refusal — and a standards list that can reach
            arbitrary files would put them in a prompt sent to the model.
    """
    prompt = load_prompt(REVIEWER_FILE)
    standards = (profile or {}).get("standards") or []
    if not standards:
        return (
            prompt
            + "\n\n" + SEVERITY_RUBRIC
            + "\n\n## Project standards\n\n"
            "This project documents no standards files: the smell baseline "
            "above applies alone, and the report must say so.\n"
        )
    sections: list[str] = []
    for rel in standards:
        # standards is empty when profile is None, so the loop body only
        # ever runs with a loaded profile (stated for the checker).
        assert profile is not None
        path = _standards_path(profile, rel)
        if not path.is_file():
            raise PromptError(
                f"standards file {rel!r} does not exist under the project repo "
                f"({_repo_root(profile)}): fix project.yaml's 'standards' list"
            )
        try:
            text = path.read_text()
        except OSError as exc:
            raise PromptError(
                f"standards file {rel!r} cannot be read: {exc}"
            ) from exc
        sections.append(f"### {rel}\n\n{text.rstrip()}\n")
    return (
        prompt
        + "\n\n" + SEVERITY_RUBRIC
        + "\n\n## Project standards\n\n" + "\n".join(sections)
    )


# F-94: the defect-hunt lens — what the second reviewer seat adds to the
# base prompt (JobFinderOS run 4, #176: both seats got the identical
# prompt, so the second mostly duplicated the first, and neither looked
# for the fixed defect's other sites). Pinned by literal in
# tests/test_f94.py — editing it here without the pin fails the test.
# F-96 moved the "Draw the line" sibling paragraph out of the lens and
# into the base reviewer prompt (reviewer.md), so EVERY seat carries it
# word for word — the lens keeps only the hunt itself, plus the pointer
# to the rule it must not restate (a second copy in the hunt seat is
# exactly the drift the move removes).
DEFECT_HUNT_LENS = (
    "## Your lens: hunt the defect beyond the hunk\n"
    "\n"
    "On top of the review above, hunt for defects the diff causes or "
    "leaves behind:\n"
    "\n"
    "- Read every hunk and its enclosing function, and ask what input or "
    "state makes each line wrong.\n"
    "- For every removed or replaced line, name the behaviour it "
    "enforced and where the new code re-establishes it.\n"
    "- Grep the callers of every changed function, and grep the codebase "
    "for other sites of each defect class the diff fixes or touches. "
    "Report each other site as its own finding with `\"sibling\": true`, "
    "its `file` and `line`, and the defect class named in its `text`.\n"
    "\n"
    "Draw each site's line by the sibling rule in the base prompt above — "
    "it applies to every site you report, this lens or not.\n"
)


def reviewer_seat_lens(seat_no: int, reviewers: int) -> str:
    """Which lens reviewer seat ``seat_no`` (1-based) of an N-seat
    fan-out gets (F-94): ``"both"`` for a one-seat fan-out,
    ``"conformance"`` for odd seats, ``"defect_hunt"`` for even ones."""
    if max(1, int(reviewers)) == 1:
        return "both"
    return "conformance" if int(seat_no) % 2 == 1 else "defect_hunt"


def reviewer_seat_prompts(profile: dict | None = None,
                          reviewers: int = 2) -> list[str]:
    """Every reviewer seat's system prompt, seat 1 first (F-94).

    The conformance seat gets :func:`assemble_reviewer_prompt` unchanged
    (today's job: the contract and the standards axis — the base prompt
    IS the conformance review); a defect-hunt seat, and the single seat
    of a one-seat fan-out (which carries both lenses), gets the same
    base plus :data:`DEFECT_HUNT_LENS`. So two seats' prompts differ
    only by the lens block.

    Every reviewer fan-out and every per-seat retry or repair takes seat
    N's prompt from here — a retried seat 2 keeps the defect hunt — and
    the eval's fan-out uses the same list (F-48 parity). A reviewer
    count below 1 is treated as 1 (the config layer refuses it).

    Raises:
        PromptError: As :func:`assemble_reviewer_prompt`.
    """
    base = assemble_reviewer_prompt(profile)
    hunt = base + "\n\n" + DEFECT_HUNT_LENS
    count = max(1, int(reviewers))
    return [base if reviewer_seat_lens(n, count) == "conformance" else hunt
            for n in range(1, count + 1)]


def assemble_verifier_prompt(profile: dict | None = None) -> str:
    """The verifier's system prompt (F-38): the base file (vote rules, drop
    cases, tags, the F-103 re-rate-down vote), the same shared severity
    rubric the reviewer gets (:data:`SEVERITY_RUBRIC` — the re-rate reason
    argues against the rubric's own A bucket), plus the same standards
    assembly the reviewer gets — the verifier judges whether a finding is
    style-only or cites a real documented standard, which needs the
    standards texts in hand.

    Args:
        profile: The loaded ``project.yaml`` mapping (optional in tests).

    Returns:
        The assembled system prompt text.

    Raises:
        PromptError: If a ``standards`` entry is absolute, resolves outside
            the project repo, or names a file that doesn't exist or can't
            be read (same rule as the reviewer: a verifier silently voting
            without its standards would be worse than a loud refusal).
    """
    prompt = load_prompt(VERIFIER_FILE)
    standards = (profile or {}).get("standards") or []
    if not standards:
        return (
            prompt
            + "\n\n" + SEVERITY_RUBRIC
            + "\n\n## Project standards\n\n"
            "This project documents no standards files: judge style-only "
            "against the smell baseline the reviewers were given.\n"
        )
    sections: list[str] = []
    for rel in standards:
        # standards is empty when profile is None, so the loop body only
        # ever runs with a loaded profile (stated for the checker).
        assert profile is not None
        path = _standards_path(profile, rel)
        if not path.is_file():
            raise PromptError(
                f"standards file {rel!r} does not exist under the project repo "
                f"({_repo_root(profile)}): fix project.yaml's 'standards' list"
            )
        try:
            text = path.read_text()
        except OSError as exc:
            raise PromptError(
                f"standards file {rel!r} cannot be read: {exc}"
            ) from exc
        sections.append(f"### {rel}\n\n{text.rstrip()}\n")
    return (
        prompt
        + "\n\n" + SEVERITY_RUBRIC
        + "\n\n## Project standards\n\n" + "\n".join(sections)
    )


def assemble_grader_prompt(profile: dict | None = None) -> str:
    """The grader's system prompt (F-125): the base file and nothing else.

    The grader judges whether ONE finding's text names the defect an
    answer key names. That needs no project mechanics, no standards and
    no severity rubric — it rates nothing — so nothing is assembled
    around the file (``profile`` is accepted for the seat-prompt call
    shape and not read).

    Args:
        profile: Unused; the seat-prompt signature every assembler shares.

    Returns:
        The prompt text.

    Raises:
        PromptError: If the file is missing or unreadable.
    """
    return load_prompt(GRADER_FILE)


def assembled_seat_prompts(profile: dict | None = None, *,
                           reviewers: int = 2) -> dict[str, str]:
    """Every assembled seat prompt of one profile, by seat: the
    implementer, each reviewer seat (``reviewer-1`` .. ``reviewer-N``,
    each its own lens — F-94), the verifier and the grader (F-132 AC-3:
    the list the layout test walks, over real profiles).

    Every entry is a function of ``profile`` and the seat alone. The
    assemblers take no task, run or time, so two calls give the same
    text and nothing run-specific can be in any of them.

    Args:
        profile: The loaded ``project.yaml`` mapping (optional in tests).
        reviewers: How many reviewer sessions the fan-out runs (below 1
            is treated as 1, as :func:`reviewer_seat_prompts` does).

    Returns:
        ``{"implementer": …, "reviewer-1": …, "verifier": …,
        "grader": …}`` — the assembled system prompt of each seat.

    Raises:
        PromptError: As the assemblers it calls.
    """
    return {
        "implementer": assemble_implementer_prompt(profile),
        **{f"reviewer-{number}": text for number, text in enumerate(
            reviewer_seat_prompts(profile, reviewers), start=1)},
        "verifier": assemble_verifier_prompt(profile),
        "grader": assemble_grader_prompt(profile),
    }


def prompt_versions(profile: dict | None = None, *, reviewers: int = 2) -> dict[str, str]:
    """Seat -> content hash of the assembled prompt, for the attempt record
    (``prompt_versions``, BUILD-ORDER F-10 AC-6, F-38 AC-5) and credit
    assignment in F-19. Hashing the *assembled* prompt means a change to the
    base file or to what assembly injects both show up as a new version.

    The reviewer fan-out (F-38) gets one entry per session —
    ``reviewer-1`` .. ``reviewer-N`` — each the hash of THAT seat's own
    prompt (F-94: the seats differ by lens, see
    :func:`reviewer_seat_prompts`); the verifier gets its own entry. A
    reviewer count below 1 is treated as 1 (the config layer refuses it;
    this stays total for direct callers).

    Args:
        profile: The loaded ``project.yaml`` mapping (optional in tests).
        reviewers: How many reviewer sessions the fan-out runs.

    Returns:
        ``{"implementer": <sha256>, "reviewer-1": <sha256>, …,
        "verifier": <sha256>}``.
    """
    versions = {"implementer": prompt_hash(assemble_implementer_prompt(profile))}
    for number, text in enumerate(
            reviewer_seat_prompts(profile, reviewers), start=1):
        versions[f"reviewer-{number}"] = prompt_hash(text)
    versions["verifier"] = prompt_hash(assemble_verifier_prompt(profile))
    return versions
