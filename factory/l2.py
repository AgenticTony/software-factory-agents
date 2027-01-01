"""L2 adversarial review — verdict parsing and enforcement (F-09, F-23).

The only model-judged layer (VALIDATOR-SPEC L2): a fresh reviewer session
reads the approved contract, the diff and the L0/L1 output — never the
implementer's narrative — and returns one JSON verdict object. This module
owns the orchestrator side of that contract: extracting the JSON from the
reviewer's output, validating its shape, and computing the effective
verdict.

The rules, enforced here rather than trusted from the model:

* Output that isn't valid verdict JSON is **treated as FAIL** — a reviewer
  that cannot speak the verdict protocol has not reviewed anything. That
  includes a session that produced no text at all (``result=None`` from a
  failed or timed-out reviewer): the orchestrator must stop the change,
  not crash on it.
* Every finding carries ``axis`` — ``spec`` or ``standards`` — and
  ``severity`` — one of ``blocking``, ``major``, ``minor`` or ``note``
  (the four values the seat prompt documents). Both are matched the way
  severity always was — trimmed, case-insensitive — and the canonical
  value stored, so "Spec" is the review's structure, not a protocol
  fault. Anything else after normalising still makes the whole output
  invalid (the AC-1 rule): the two axes are the review's structure, and
  an unlisted severity is the model inventing a scale the factory
  doesn't act on. A ``line`` is an int or a quoted int ("42" is the same
  place as 42); a bool, a negative, a float or a range string is not a
  place.
* A ``blocking`` finding on **either** axis means FAIL, whatever the other
  axis says and whatever the declared verdict says — neither axis is
  allowed to mask the other. F-41 AC-6 extends the same weight to
  ``major``: a surviving major fails a round exactly as a blocking one
  does, and a declared pass overrides neither — F-31's run (2026-10-30)
  published with a confirmed major defect because only ``blocking``
  failed a round.
* A declared ``fail`` stands even without blocking findings; a declared
  ``pass`` with only non-blocking findings passes.
* Duplicate JSON keys are invalid: ``json.loads`` silently keeps the last
  duplicate, so ``{"verdict": "fail", ..., "verdict": "pass"}`` would flip
  the verdict. A dup anywhere in the object makes that candidate
  malformed.
* More than one valid verdict object with **differing verdicts** in the
  same output is invalid (F-44, review m-10): a reviewer that states FAIL
  and also quotes an example pass-JSON has said two things — the conflict
  is a protocol fault, one retry, then fail-closed. Repeated objects with
  the same verdict are accepted.

F-23 adds review convergence across rounds. Every finding gets a **stable
key** — sha256 of its file, axis and normalised summary — at parse time, so
a finding raised in one round is recognisable in the next.
:func:`apply_convergence` then classifies a round's verdict against the
keys raised before it: a repeat whose subject is provably untouched since
it was raised — a real delta shows the named file unchanged, and a repeat
from an earlier run has no continuity at all — is **carried**: listed as
carried, never as new, because re-raising it adds no information. Any
other in-run repeat (the file was touched, or the finding names no file)
is an **attempt in progress** and stands as the round's own finding. In a
delta round a *new* finding on a file the delta didn't change is
**dropped** unless it says why the earlier round missed it; a finding that
names no file is never dropped — it cannot be shown to sit in unchanged
code, and dropping it could flip a declared pass carrying a real
contract-level blocker into an opened PR. The function also computes the
round's **no-progress** verdict (``no_progress`` +
``no_progress_reason``): a FAIL the next round cannot act on — every
finding a carried repeat from this run on untouched code, or everything
dropped — so the orchestrator escalates instead of spending the round.
The effective verdict is recomputed over what survives, which is how a
declared pass whose only out-of-scope blocker was dropped becomes the
pass the reviewer actually declared.

F-38 adds the parallel reviewer fan-out and the verifier vote. N reviewer
verdicts merge into ONE union (:func:`merge_reviews`): findings two
reviewers both report become one entry carrying which reviewers reported
it, and one invalid verdict fails the whole review exactly as a single
invalid one did — after :func:`parse_reviews_with_retry` has given that
seat ONE re-run with the same prompt (PR #90 round 2: a formatting slip
by one reviewer no longer voids every reviewer's findings; a
still-invalid retry keeps the fail-closed union FAIL). Duplicates merge
on the F-23 stable key — the same
defect in the same wording — and, since F-41, on **location** too: the
same file with lines within :data:`_MERGE_LINE_WINDOW` of each other,
when both findings carry a file and a line and their wording overlaps
(:func:`_shares_wording`). Text alone keyed apart two
reviewers describing one bug in different words (F-16's run: every heavy
finding stayed ``reported_by=[1]``, so the unanimous rule almost never
fired); location is the defect's identity when the wording isn't. A
verifier session then votes each union finding in or out
(:func:`parse_verifier_vote`): a drop needs an explicit vote with a
reason; everything the verifier failed to vote on, or voted on in a shape
it wasn't asked for, is KEPT — an unverifiable vote may not remove a
finding. :func:`apply_vote` tags and ranks the survivors, forces a
``blocking`` severity to the ``important`` tag, and mechanically enforces
REVIEW.md's nit budget (at most three ``minor``/``note`` findings; the
rest drop with reason ``nit_budget``). Verifier and nit-budget drops land
in ``verifier_dropped`` — the attempt record and the stored report, never
the PR body — while ``dropped`` stays the F-23 out-of-delta list the PR
body renders. The declared verdict is fail-closed across the fan-out:
any reviewer's declared ``fail`` stands.

F-41 adds the final full review after fix rounds: when a fix round's
delta review passes, one more full-diff review runs before publish.
:func:`final_review_verdict` is its failure rule — only a surviving
``blocking`` or ``major`` finding fails it; a declared fail with nothing
heavier does not (the minors reach the PR body within the nit budget),
while an unparsable verdict still does.

F-48 makes the chain one public entry point: :func:`settle_review_verdict`
is the post-review verdict chain BOTH the orchestrator's review rounds
and the seeded eval's ``run_l2_review`` render through — union, optional
verifier vote, convergence, and (the final review only) F-41's failure
rule. Before it, the eval stopped at :func:`apply_vote` and measured a
verdict production never renders (review M-3: the eval over-reported
false fails because it never ran the ``vote_rejected_fail`` branch that
flips a verifier-vetoed declared fail to pass).

F-96 splits the verifier itself: ONE fresh session per finding
(:func:`verifier_sessions_for` — a ``blocking`` or ``major`` twice),
each parsed alone (:func:`parse_verifier_vote` over a one-finding list)
and folded by :func:`combine_finding_votes` into the one outcome
:func:`apply_vote` consumes — a serious finding drops only when both
its sessions agree, any failed session keeps its finding, and the
unanimous rule stays on top. A mistake on one finding can no longer
spill onto the others.

F-103 adds the severity rubric's mechanical half. Whether a finding
blocks is decided by what it can cost production (the rubric itself is
one shared prompt block, ``factory.prompts.SEVERITY_RUBRIC``), and the
verifier may re-rate a ``blocking``/``major`` finding DOWN — never up —
with MORE evidence than keeping it needs: both its sessions voting the
same target (:func:`combine_finding_votes`, which enforces the
two-outcome floor the serious-drop rule already has), each reason
quoting the finding's own scenario (:func:`_quotes_scenario`; a reason
that quotes none counts as a keep, never a re-rate), a failed session
keeping the severity, and the refusals on top in :func:`apply_vote` —
a sibling's severity is untouched (the parent's ruling exists only
after :func:`mark_siblings`, which runs after the fold) and a unanimous
finding is never re-rated. An applied re-rate replaces the severity
before the verdict is recomputed, so the finding stops failing the
round in the same pass and rides the PR body and the F-82 draft as the
minor/note it now is; every outcome — applied or refused — lands in the
report's ``rerated`` ledger with both sessions' reasons, and the
attempt record carries the same list as ``review_rerates``.

F-124 makes a review account for every changed file, and every finding
name a real place. The review prompt cut its diff at a fixed cap and the
round carried on: nothing said which files the cut hid, nothing recorded
what a seat had read, and a seat could judge part of a large diff and
declare pass. A review now carries ONE :class:`ReviewFiles` — built once
by the orchestrator from ``diff_file_changes`` and handed to the prompt
builder and to :func:`parse_verdict` alike, so the round, the final
review, the accept round and the seeded eval judge alike — and the
parent enforces two rules beside the shape checks:

* **Coverage.** When the prompt did not show every changed file's hunks
  in full (the diff, or a fix round's delta, was cut), the verdict's
  ``reviewed_files`` must account for every file the cut hid — a rename
  under either path, a seat's spelling met where it is, extra paths
  allowed. A list that misses one, is empty or is absent is an invalid
  verdict naming the missing files (:attr:`L2Report.uncovered`): the
  seat gets NO repair turn (its instruction is to re-emit, and it has
  not read those files) and goes straight to its one fresh re-run;
  still invalid, the round fails closed like any invalid verdict. With
  nothing cut the list is optional and never read.
* **Places.** ``file`` is absent, null or a string — anything else is an
  invalid verdict, where it used to raise out of :func:`finding_key`
  and crash the run. Under a ``ReviewFiles`` a finding's file must be a
  changed path or one tracked at the reviewed head (a sibling site
  outside the diff), and a ``line`` may not point past the end of the
  file — its longest copy is the limit. For a file the diff changed
  both copies count, the head's and the merge-base's, because a finding
  on the code a diff removed counts its line from the base copy (a
  removed guard is the most valuable finding there is); an added file
  has only the head, a deleted one only the base, and a rename is one
  file under either name. The parse stores the diff's own spelling of
  the path. A finding with no file stays valid, as before — absent,
  null or blank (a blank is stored as no file).

Coverage is self-reported — a seat can list a file it skimmed; the cap
is where credibility starts to fade, and how large a diff may be
reviewed in one round at all is an owner decision, not a parse rule.

Running the reviewer sessions themselves is F-10's wiring; everything here is
pure parsing and judgement over the text sessions produced, plus the
path resolution F-124 borrows from :mod:`factory.siblings`.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, ClassVar, Collection, Mapping, NamedTuple, Sequence, cast

from factory.egress import scrub_session_text, scrub_session_value, strip_control_sequences

# The two underscored names are the diff's own path decoding, reused
# rather than re-spelled: git's C-style quoting of exotic paths and the
# a/ b/ prefix are read exactly as gates.py's hunk parser reads them
# (F-124: paths are compared after the normalisation the diff uses).
from factory.gates import FileChange, Finding, GateReport, _diff_path, _unquote_git_path
from factory.siblings import normalise_path

VALID_AXES = ("spec", "standards")
VALID_SEVERITIES = ("blocking", "major", "minor", "note")

# F-38: the verifier's survivor tags (IMPORTANT reads worst-first) and the
# REVIEW.md nit budget — at most three minor/note findings reach the human.
VALID_TAGS = ("important", "nit", "pre-existing")
NIT_BUDGET = 3

_SEVERITY_RANK = {name: rank for rank, name in enumerate(VALID_SEVERITIES)}
_TAG_RANK = {name: rank for rank, name in enumerate(VALID_TAGS)}

# The severities that fail a round (F-41 AC-6): a surviving major weighs
# exactly as much as a blocking finding — a declared pass overrides
# neither. Kept as a helper because three functions ask the same
# question (apply_convergence, apply_vote, final_review_verdict) and a
# fourth (the orchestrator) renders its notes from the same set.
_ROUND_FAILING_SEVERITIES = ("blocking", "major")


def _fails_round(finding) -> bool:
    """Whether one finding's severity fails a round (blocking or major).

    Severity is canonical at parse (F-44), so this — like every consumer
    in this module — compares the canonical spellings directly. A
    sibling (F-94: the reviewer flagged it as an older site of the class
    AND the parent proved its file is outside the diff — see
    :func:`mark_siblings`) never fails a round, whatever its severity."""
    return (
        isinstance(finding, L2Finding)
        and finding.severity in _ROUND_FAILING_SEVERITIES
        and not finding.sibling
    )

# A fenced block (with or without the json tag) around the verdict object —
# models habitually wrap their JSON; the fence is extracted before parsing.
# F-44 round 3: a fence tagged with any OTHER language (```python …) is
# NOT a candidate — the tag used to land inside group 1 and the
# malformed-verdict rule voided honest reviews that quote code.
# F-138: the fence's OPENER alone. The body used to be read with a lazy
# `.*?` up to the next triple backtick, which a finding quoting one cut
# inside its own text: the cut piece was a malformed verdict-shaped
# candidate and the whole reply was refused (JobFinderOS wo19f — a proved
# regression was lost). :func:`_fences` reads the body instead.
_FENCE_OPEN = re.compile(r"```(?:json)?(?![\w-])[^\S\n]*")
# The whitespace a fence body sheds before its closing fence.
_TRAILING_HSPACE = re.compile(r"[^\S\n]+\Z")
# F-138: what one reply tells the fence reader, each line read once. A run
# of backticks counts at every position where three of them start, as the
# character reader of the first cut saw it.
_RUNS = re.compile(r"`{3,}")
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"', re.DOTALL)
_OPEN_STRING = re.compile(r'(?:[^"\\]|\\.)*"', re.DOTALL)
_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_JSON_TAIL = re.compile(r"[ \t\r\n]*\Z")
# The characters one reply's object check may decode in all: three review
# diffs' worth. Past it every later fence closes at its first backtick,
# where the lazy regex closed it.
_DECODE_CAP = 1_200_000


def _is_json_object(text: str) -> bool:
    """Whether ``text`` is one JSON object (F-138). A body that nests
    deeper than the decoder goes is not one either."""
    try:
        return isinstance(json.loads(text), dict)
    except (ValueError, RecursionError):
        return False


def _string_state(text: str, start: int, end: int, in_string: bool) -> bool:
    """The string state at ``end`` once ``text[start:end]`` has been read
    from ``in_string``, by the fence reader's rule: inside a string a
    backslash escapes the next character, outside one it is plain text."""
    if start >= end:
        return in_string
    if text.find("\\", start, end) < 0:
        if text.count('"', start, end) & 1:
            return not in_string
        return in_string
    if in_string:
        closed = _OPEN_STRING.match(text, start, end)
        if closed is None:
            return True
        start = closed.end()
    while (quote := text.find('"', start, end)) >= 0:
        whole = _STRING.match(text, quote, end)
        if whole is None:
            return True
        start = whole.end()
    return False


class _Plan:
    """What a reply tells the fence reader, each line read once (F-138).

    The string state resets at every newline. So what follows a backtick
    run on its own line does not depend on where the reading of that line
    began, and what follows on later lines does not depend on the run at
    all: each run's closer and first quoted backtick are written down as
    its line is read, and looked up, never rescanned. The first cut of the
    fix rescanned the rest of the reply at every fallback — quadratic on a
    reply that reads a backtick as quoted text on every line.
    """

    __slots__ = ("index", "line", "closer", "quoted", "clean", "balanced",
                 "line_closer", "next_closer", "first_quoted", "dirty_before")

    def __init__(self, text: str) -> None:
        self.index: "dict[int, int]" = {}        # a run's position -> its number
        self.line: "list[int]" = []              # a run's line
        # After a run, on its own line: the first run outside a string, and
        # the first run read as quoted text before it.
        self.closer: "list[int | None]" = []
        self.quoted: "list[int | None]" = []
        self.clean: "list[bool]" = []            # a line whose quotes balance
        # Read on from a run outside a string, its own line ends outside one
        # too and no run on it closes. The line's quotes balancing as a whole
        # stands for this only where the line reaches the run outside a
        # string: read from inside one, a backslash escapes and the quotes
        # count otherwise. So it is read from the run itself.
        self.balanced: "list[bool]" = []
        # A line read from its start: its first run outside a string.
        self.line_closer: "list[int | None]" = []
        # The first line, this one or after, that holds such a run, and the
        # first quoted run met on the way to it.
        self.next_closer: "list[int | None]" = []
        self.first_quoted: "list[int | None]" = []
        line_quoted: "list[int | None]" = []     # a line's own first quoted run
        offset = 0
        for number, raw in enumerate(text.split("\n")):
            self._read_line(text, number, offset, offset + len(raw), line_quoted)
            offset += len(raw) + 1
        lines = len(self.clean)
        # How many lines up to each point do not balance.
        self.dirty_before = [0] * (lines + 1)
        for number in range(lines):
            self.dirty_before[number + 1] = self.dirty_before[number] + (not self.clean[number])
        self.next_closer = [None] * (lines + 1)
        self.first_quoted = [None] * (lines + 1)
        for number in range(lines - 1, -1, -1):
            holds = self.line_closer[number] is not None
            self.next_closer[number] = number if holds else self.next_closer[number + 1]
            quoted = line_quoted[number]
            if quoted is None and not holds:
                quoted = self.first_quoted[number + 1]
            self.first_quoted[number] = quoted

    def _read_line(self, text: str, number: int, start: int, end: int,
                   line_quoted: "list[int | None]") -> None:
        runs = [position for match in _RUNS.finditer(text, start, end)
                for position in range(match.start(), match.end() - 2)]
        first, count = len(self.line), len(runs)
        for i, run in enumerate(runs):
            self.index[run] = first + i
        self.line.extend([number] * count)

        def escaped(i: int) -> bool:
            """A run that an odd number of backslashes precedes: read inside
            a string, the reader is escaping it and does not see it."""
            back = runs[i] - 1
            while back >= start and text[back] == "\\":
                back -= 1
            return (runs[i] - 1 - back) & 1 == 1

        # The line read from its start: whether its first run is reached
        # outside a string, and whether the line's quotes balance.
        state, previous = False, start
        first_outside = True
        for i, run in enumerate(runs):
            state = _string_state(text, previous, run, state)
            if i == 0:
                first_outside = not state
            previous = run + 3
        self.clean.append(not _string_state(text, previous, end, state))
        if not count:
            self.line_closer.append(None)
            line_quoted.append(None)
            return
        # A run reached inside a string is never a closer: it is quoted
        # text, or escaped and unseen. What follows depends only on the
        # rest of the line — the next run outside a string closes, and the
        # quoted runs before it are the first to fall back to.
        closer_in: "list[int | None]" = [None] * count
        quoted_in: "list[int | None]" = [None] * count
        inside = [_string_state(text, run + 3, runs[i + 1] if i + 1 < count else end, True)
                  for i, run in enumerate(runs)]
        quoted_in[count - 1] = None if escaped(count - 1) else runs[count - 1]
        for i in range(count - 2, -1, -1):
            closer_in[i] = closer_in[i + 1] if inside[i] else runs[i + 1]
            quoted_in[i] = runs[i] if not escaped(i) else (
                quoted_in[i + 1] if inside[i] else None)
        # Read on inside a string from the line's last run, the line ends there.
        tail_inside = inside[count - 1]
        for i in range(count):
            # A reading that starts after a run meets no position inside
            # the run itself: the next three backticks begin its closer.
            after = i + 1
            while after < count and runs[after] < runs[i] + 3:
                after += 1
            outside = _string_state(
                text, runs[i] + 3, runs[after] if after < count else end, False)
            if after == count or not outside:
                self.closer.append(runs[after] if after < count else None)
                self.quoted.append(None)
                # read on to the line's end, or stopped by a closer on it
                self.balanced.append(after == count and not outside)
            else:
                self.closer.append(closer_in[after])
                self.quoted.append(quoted_in[after])
                # read on inside a string to a later run: the line ends as
                # that reading does, unless a run on it closes first
                self.balanced.append(closer_in[after] is None and not tail_inside)
        if first_outside:
            self.line_closer.append(runs[0])
            line_quoted.append(None)
        else:
            self.line_closer.append(closer_in[0])
            line_quoted.append(quoted_in[0])


def _object_body(text: str, start: int, end: int, plan: _Plan, run: int,
                 closer_line: "int | None", budget: "list[int]") -> bool:
    """Whether ``text[start:end]`` is one JSON object — the reading a fence
    keeps (F-138). Cheap facts are checked first, each from the plan, and
    the decoder runs only on what passes them and fits ``budget``, the
    characters left to this reply's object check. Each fence is read once,
    so no body comes to the decoder twice.

    A JSON object begins with ``{`` and ends with ``}``, and none of its
    strings spans a line. So where the closer is on a later line, or
    nowhere, the opener's own line must end outside a string read on from
    the opener, and every whole line between must balance. The plan holds
    each: the first per run, read on from the run itself — the line's
    quotes balancing as a whole does not stand for it.
    """
    space = _JSON_SPACE.match(text, start, end)
    if space is None:
        return False
    first = space.end()
    if first >= end or text[first] != "{":
        return False
    last = end
    while last > first:
        shed = _JSON_TAIL.search(text, max(first, last - 256), last)
        if shed is None or shed.start() == last:
            break
        last = shed.start()
    if last <= first or text[last - 1] != "}":
        return False
    line = plan.line[run]
    if closer_line != line:
        # with no closer anywhere, every line of the reply must balance
        stop = len(plan.clean) if closer_line is None else closer_line
        if not plan.balanced[run]:
            return False
        if plan.dirty_before[stop] - plan.dirty_before[line + 1]:
            return False
    if end - start > budget[0]:
        return False
    budget[0] -= end - start
    return _is_json_object(text[start:end])


def _fences(text: str) -> "list[tuple[int, int, str]]":
    """The fenced bodies of a reply: ``(start, end, body)`` for each fence,
    in order — candidates for the verdict, arbiter and vote parsers.

    F-138. A fence closes at the first triple backtick after its opener
    that does not sit inside a JSON string. A string is judged on the
    backtick's own line, whatever kind of line it is — JSON or prose: a
    JSON string never spans lines, so the line's unescaped double quotes
    before the backtick decide, and an odd number means the backtick is
    quoted text (a finding that quotes a fence), not the closing fence. A
    closing fence on a line of its own is therefore always taken.

    That longer reading is kept only when its body is one JSON object. A
    stray quote on a prose line can hide a backtick that was the closing
    fence; where the body that leaves is not a JSON object, the fence
    closes at the first triple backtick, where the lazy regex closed it,
    and the reply reads on from there as it did. So the candidates differ
    from the lazy regex's only through a fence whose body holds backticks
    inside a JSON string and parses as one object. The same fall-back
    follows once the object check has decoded more than the reply may
    spend. The reply is read once, line by line, and each run's closer
    looked up: a reply that reads a backtick as quoted text on every line
    costs no more than any other.

    Otherwise this is the reader the parsers had: fences are read in
    sequence, the next opener searched for after the last fence's closer;
    an opener with no triple backtick after it is no fence (a reply's last
    closing fence opens nothing); and the body sheds the whitespace before
    its closer.
    """
    plan = _Plan(text)
    budget = [_DECODE_CAP]
    fences: "list[tuple[int, int, str]]" = []
    cursor = 0
    while (opener := _FENCE_OPEN.search(text, cursor)) is not None:
        run = plan.index[opener.start()]
        start = opener.end()
        line = plan.line[run]
        closer, quoted = plan.closer[run], plan.quoted[run]
        closer_line = line if closer is not None else None
        if closer is None:
            after = line + 1
            found = plan.next_closer[after]
            if found is not None:
                closer_line = found
                closer = plan.line_closer[found]
            if quoted is None:
                quoted = plan.first_quoted[after]
        end = closer
        if quoted is not None and not _object_body(
                text, start, len(text) if end is None else end,
                plan, run, closer_line, budget):
            # The reading past quoted text is not a JSON object — a stray
            # quote hid the closing fence. Close where the lazy regex closed.
            end = quoted
        elif quoted is not None and end is None:
            end = len(text)  # an object read past quoted text, never closed
        if end is None:
            cursor = opener.end()
        else:
            body = _TRAILING_HSPACE.sub("", text[start:end])
            fences.append((start, start + len(body), body))
            cursor = min(end + 3, len(text))
    return fences

# F-44 rounds 2-3 (the AC-2 fail-open): the verdicts a fragment of PROSE
# states outside the verdict object. Markdown emphasis, heading marks,
# quote markers and list bullets are stripped first, so **FAIL**, `FAIL`,
# __FAIL__, "## FAIL" and "- FAIL" all state fail; word boundaries keep
# "passing"/"fails"/"password" prose out; a line naming BOTH keywords
# ("verdict must be pass or fail", "pass|fail") is the protocol echo and
# states neither.
_MD_NOISE = re.compile(r"[*_`#>~]+")
# Double-quoted spans only, on prose lines (round 4): the code blanker's
# single-quote spans ate English apostrophes and reopened closed shapes.
_DQ_SPAN = re.compile(r'"[^"\n]*"')


def _stated_verdicts(fragment: str) -> set[str]:
    """The verdicts the fragment STATES: every line whose pass/fail
    keyword tokens — DOUBLE-quoted spans blanked first (a reviewer
    citing code like ``if verdict == "pass":`` states nothing), then
    markdown noise stripped — name exactly one verdict. Single
    quotes/apostrophes are prose, not code: an English apostrophe is not
    a quote mark here, so "It's a FAIL — the reviewer's call" states
    FAIL (round 4: the code blanker's single-quote spans blanked exactly
    that shape and published the example's PASS)."""
    stated: set[str] = set()
    for line in fragment.splitlines():
        low = _MD_NOISE.sub(" ", _DQ_SPAN.sub(" ", line)).casefold()
        words = {w for w in ("pass", "fail") if re.search(rf"\b{w}\b", low)}
        if len(words) == 1:
            stated |= words
    return stated


@dataclass
class L2Finding:
    """One reviewer finding. Same shape as the deterministic layers'
    :class:`~factory.gates.Finding` plus the L2-only fields: ``axis``
    (``spec`` | ``standards``), ``severity`` (one of the four values
    the seat prompt documents; ``blocking`` and ``major`` both carry
    verdict weight — F-41 AC-6), the F-23 convergence fields — ``key``
    (the stable
    finding identity, set at parse time), ``missed_earlier`` (the
    reviewer's justification for a new finding outside the delta) and
    ``state`` (``new`` or ``carried``, set by :func:`apply_convergence`)
    — the F-38 fan-out fields — ``reported_by`` (1-based reviewer numbers
    that reported it, set by :func:`merge_reviews`), ``verifier_reason``
    and ``tag`` (set by :func:`parse_verifier_vote` /
    :func:`apply_vote`) — and the shared location fields. F-94 adds
    two: ``sibling_claim`` is the reviewer's own ``"sibling": true``
    (parsed strictly — only the JSON literal ``true`` counts, any other
    value is False, never a parse error), its claim that the defect
    predates this diff and is another site of the class; ``sibling`` is
    the PARENT's ruling (:func:`mark_siblings`) — True only when the
    reviewer claimed it AND the parent proved the file is outside the
    diff. A sibling cannot block and is not sent to the implementer.
    F-103 adds two vote-artifact fields: ``rerate`` is the re-rate-down
    target BOTH of the finding's verifier sessions voted (set only by
    :func:`combine_finding_votes`, which enforces the two-vote rule) —
    :func:`apply_vote` then applies it (the severity is replaced and the
    round re-judged) or refuses it, clearing the field either way, and
    the outcome lands in the report's ``rerated`` ledger with both
    reasons; ``rerate_reasons`` carries those reasons between the fold
    and the application. Neither field is ever set by a parse alone: one
    session's vote is never a re-rate."""

    id: str
    text: str
    axis: str | None = None
    severity: str | None = None
    file: str | None = None
    line: int | None = None
    key: str | None = None
    missed_earlier: str | None = None
    state: str = "new"
    reported_by: list = field(default_factory=list)
    verifier_reason: str | None = None
    tag: str | None = None
    sibling_claim: bool = False
    sibling: bool = False
    rerate: str | None = None
    rerate_reasons: list = field(default_factory=list)
    # F-127: checklist item id(s) this finding backs when answered "broken".
    checklist: list[str] = field(default_factory=list)


def _normalise_summary(text: str) -> str:
    """Collapse whitespace runs and case: the same finding re-raised with
    different spacing or casing must key identically across rounds."""
    return " ".join(text.split()).casefold()


def finding_key(finding: L2Finding) -> str:
    """The stable identity of a finding: sha256 of file, axis (the rule
    category) and normalised summary (F-23 AC-1). Deliberately excludes
    ``line`` (line numbers drift as the diff moves) and ``severity`` (the
    same defect re-rated a round later is the same finding).

    A fileless finding keys the same way — by its wording. An earlier
    revision keyed fileless findings by any ``AC-n`` ids their text
    mentions; the owner review reverted it: different defects on one
    acceptance item merged into one thread and stopped the run after a
    single fix attempt, while an unanchored contract blocker got dropped
    and flipped a declared pass into a PR. If contract anchoring is ever
    wanted, it belongs in the verdict schema as an explicit ``ac`` field
    validated at parse time — not inferred from prose."""
    material = "\x00".join(
        (finding.file or "", finding.axis or "", _normalise_summary(finding.text))
    )
    return hashlib.sha256(material.encode()).hexdigest()


@dataclass
class L2Report(GateReport):
    """The L2 verdict plus everything F-10 consumes downstream.

    ``parse_error`` is set iff the reviewer's output was not valid verdict
    JSON; the verdict is then ``fail`` with a single
    ``invalid_verdict_json`` finding, per the AC-1 rule. ``declared`` is
    what the reviewer actually said (kept so convergence can recompute the
    effective verdict after dropping out-of-scope findings). ``dropped``
    lists the findings :func:`apply_convergence` removed as out of delta,
    with the reason — a dropped finding never reaches the verdict, but the
    human reading the report still sees it. ``no_progress`` is the F-23
    stop verdict, computed by :func:`apply_convergence` where the prior
    set is in hand: True means this round's FAIL gives the next round
    nothing it can fix. ``no_progress_reason`` says which case fired
    (``carried_repeats`` or ``all_dropped``) — the orchestrator renders
    the escalation note from it instead of re-deriving the branch.

    F-38 adds the verifier's ledger, kept deliberately separate from
    ``dropped``: ``verifier_dropped`` holds the findings the verifier voted
    out and the ones the nit budget capped, each with its reason — they
    land in the attempt record and the stored report, but NEVER in the PR
    body (AC-4), which is why they don't ride ``dropped``.
    ``verifier_error`` names the FAILED verifier sessions (F-96: a
    crashed, timed-out or shape-invalid session, or a vote the fold
    refused to trust — one drop on a serious finding, an ambiguous
    union id). It is NOT "the vote dropped nothing": since F-96 each
    finding is voted alone, so the OTHER findings' drops still stand
    beside the error, and every finding whose own session failed is
    kept with the failure on its ``verifier_reason`` — a broken session
    degrades its finding to kept, never the whole review to silently
    lost findings.

    F-103 adds ``rerated``: one flat entry per re-rate the verifier
    applied or had refused — ``{id, text, from, to, reasons[, refused,
    axis, file, line, reported_by]}``, ``reasons`` carrying BOTH
    sessions' re-rate reasons and ``refused`` (``unanimous`` |
    ``sibling``) present only on a refusal. Like ``verifier_dropped``
    it lands in the attempt record and the stored report, never the PR
    body — the finding itself (rerated to ``minor``/``note``) rides the
    body's open-findings section as the survivor it is.
    """

    layer: ClassVar[str] = "L2"
    parse_error: str | None = None
    declared: str | None = None
    dropped: list = field(default_factory=list)
    no_progress: bool = False
    no_progress_reason: str | None = None
    verifier_dropped: list = field(default_factory=list)
    verifier_error: str | None = None
    rerated: list = field(default_factory=list)
    # F-94: each reviewer seat's own declared verdict, seat 1 first (set
    # by merge_reviews; empty for a single parsed verdict). Not stored:
    # mark_siblings reads it to tell a seat's fail that rests only on
    # sibling findings from one that does not.
    declared_by: list = field(default_factory=list)
    # F-124: on an invalid report, the changed files the seat's
    # ``reviewed_files`` did not account for (its prompt showed them
    # cut). The parse error names them too; this is the flag the
    # orchestrator reads to give such a seat NO repair turn. Not stored.
    uncovered: list = field(default_factory=list)
    # F-127: checklist answers {<item-id>: held | broken | n/a} and
    # structured per-item match/answer records for the stored report.
    checklist: dict[str, str] = field(default_factory=dict)
    checklist_records: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        out = {
            "layer": self.layer,
            "verdict": self.verdict,
            "findings": self.findings_as_dicts(),
            "commands": self.commands_as_dicts(),
            "parse_error": self.parse_error,
            "declared": self.declared,
            "dropped": self.dropped,
            "no_progress": self.no_progress,
            "no_progress_reason": self.no_progress_reason,
            "verifier_dropped": self.verifier_dropped,
            "verifier_error": self.verifier_error,
            "rerated": self.rerated,
        }
        if self.checklist:
            out["checklist"] = dict(self.checklist)
        if self.checklist_records:
            out["checklist_records"] = list(self.checklist_records)
        return out


# ------------------------------------------- F-124: coverage and places --

# The most missing paths an invalid-verdict reason names: the reason
# rides into notes and bodies that have their own caps.
_NAMED_FILES = 20

# How a copy of a file is named in a finding's reason (:meth:`ReviewFiles.line_counts`).
_WHERE = {"head": "at head", "base": "at base",
          "reviewed": "at the last reviewed commit"}


def _name_files(paths: "Sequence[str]") -> str:
    """A path list for a parse error, as JSON (a path cannot break the
    line: its own quotes and newlines stay escaped) — the first
    :data:`_NAMED_FILES` of it, then the count of the rest."""
    shown = json.dumps(list(paths[:_NAMED_FILES]), ensure_ascii=False)
    rest = len(paths) - _NAMED_FILES
    return shown if rest <= 0 else f"{shown} and {rest} more"


def _path_spellings(file: str) -> "list[str]":
    """What a seat's path may mean, best first: as written; decoded from
    the C-style quoting git's diff headers use for an exotic path; and
    each with the diff's own ``a/``/``b/`` prefix taken off."""
    text = file.strip()
    spellings = [text]
    decoded = _unquote_git_path(text)
    if decoded != text:
        spellings.append(decoded)
    for spelling in list(spellings):
        for prefix in ("b/", "a/"):
            if spelling.startswith(prefix):
                spellings.append(spelling[len(prefix):])
    return spellings


def _quoted_at(text: str, start: int) -> "tuple[str, int] | None":
    """The C-style quoted token (``"..."``) that begins at
    ``text[start]``: its raw text and the index just past its closing
    quote, or None when it does not start or close there."""
    if start >= len(text) or text[start] != '"':
        return None
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == '"':
            return text[start:index + 1], index + 1
        index += 1
    return None


def _header_paths(rest: str, known: "Collection[str]") -> set[str]:
    """The paths a ``diff --git`` header's remainder names, among
    ``known``. The remainder is ``a/X b/Y`` with either side C-quoted
    when exotic; unquoted, a path holding spaces makes the split
    ambiguous, so every split is tried and only a side naming a real
    changed path counts."""
    pairs: "list[tuple[str, str]]" = []
    left = _quoted_at(rest, 0)
    if left is not None:
        tail = rest[left[1]:]
        right = _quoted_at(tail, 0)
        pairs.append((left[0], right[0] if right is not None
                      else tail.lstrip(" ")))
    else:
        for index in range(1, len(rest)):
            if rest[index] != " ":
                continue
            tail = rest[index + 1:]
            right = _quoted_at(tail, 0)
            pairs.append((rest[:index], right[0] if right is not None else tail))
    found: set[str] = set()
    for raw_left, raw_right in pairs:
        for raw, prefix in ((raw_left, "a/"), (raw_right, "b/")):
            path = _unquote_git_path(raw)
            stripped = path[len(prefix):] if path.startswith(prefix) else path
            found.update(p for p in (stripped, path) if p in known)
    return found


def _section_paths(header: str, body: "list[str]",
                   known: "Collection[str]") -> set[str]:
    """The changed paths ONE file section of a diff names: its rename
    and ``---``/``+++`` lines (authoritative — an unquoted header
    cannot spell a path holding spaces), else its header. Only the
    lines before the first hunk are read: a hunk's own lines are content
    (a removed line reads ``--- `` too)."""
    names: set[str] = set()
    for line in body:
        if line.startswith("@@") or line.startswith("GIT binary patch"):
            break
        for mark in ("rename from ", "rename to ", "copy from ", "copy to "):
            if line.startswith(mark):
                names.add(_unquote_git_path(line[len(mark):]))
        for mark, prefix in (("--- ", "a"), ("+++ ", "b")):
            if line.startswith(mark):
                path = _diff_path(line[len(mark):], prefix)
                if path is not None:
                    names.add(path)
    if not names & set(known):
        names |= _header_paths(header[len(_HEADER):], known)
    return names & set(known)


_HEADER = "diff --git "


def shown_in_full(shown: str, changed: "Collection[str]") -> frozenset[str]:
    """F-124: the changed paths whose file sections a diff TEXT shows
    whole.

    ``shown`` is what a seat received — a diff cut at the review cap
    ends mid-section — and ``changed`` the paths the diff may name. The
    last section STARTED in the text never counts: whether it is whole,
    or the cut fell exactly on the next header, is not provable from the
    text, and taking one shown file for unshown costs a seat one listed
    path (never a false clean).
    """
    lines = shown.split("\n")
    starts = [i for i, line in enumerate(lines) if line.startswith(_HEADER)]
    known = set(changed)
    whole: set[str] = set()
    for first, last in zip(starts, starts[1:]):
        whole |= _section_paths(lines[first], lines[first + 1:last], known)
    return frozenset(whole)


@dataclass
class ReviewFiles:
    """F-124: what one review's seats could see, and where a finding may
    point.

    Built once per review (:func:`factory.pipeline.diffwindow.review_files`)
    from ``diff_file_changes`` and handed to the prompt builder AND to
    :func:`parse_verdict`, so every review site judges alike and the
    file list a seat reads is the list its verdict is checked against.
    Build it with :meth:`of`.

    ``changes``: the ``base...head`` ``FileChange`` list (the prompt
    renders it); ``delta_changes``: a fix round's, for the delta since
    the last review. ``changed``: every path the diff names — a rename's
    old AND new path — and ``renamed`` old -> new. ``tracked``: every
    path in the head tree, so a finding on an untouched file (a sibling
    site) is a real place. ``unshown_full`` / ``unshown_delta``: the
    paths whose hunks the prompt does not show in full, because the diff
    text (the full diff; the fix round's delta) was cut at the review
    cap — a rename by its new path. ``root``: the clone the seats read
    (an absolute path inside it is that file, F-94's rule).
    ``base``/``head``/``delta_base``: the refs the prompt's read command
    names. ``line_count``: ``(path, "head" | "base") -> lines | None``,
    None when the file cannot be read there.
    """

    changed: frozenset
    renamed: Mapping[str, str]
    tracked: frozenset
    unshown_full: frozenset = frozenset()
    unshown_delta: frozenset = frozenset()
    root: "Path | None" = None
    base: str = ""
    head: str = ""
    delta_base: "str | None" = None
    changes: Sequence[FileChange] = ()
    delta_changes: Sequence[FileChange] = ()
    line_count: "Callable[[str, str], int | None] | None" = None
    known: frozenset = field(init=False, repr=False, compare=False)
    _folded: dict = field(init=False, repr=False, compare=False)
    _composed: dict = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.known = self.changed | self.tracked
        # The two spelling fallbacks' lookup tables, built once: another
        # case, and another Unicode form of the same name.
        self._folded = {}
        self._composed = {}
        for path in self.known:
            self._folded.setdefault(path.casefold(), []).append(path)
            self._composed.setdefault(unicodedata.normalize("NFC", path), []).append(path)

    @classmethod
    def of(cls, changes: "Sequence[FileChange]", tracked: "Collection[str]",
           *, unshown_full: "Collection[str]" = (),
           unshown_delta: "Collection[str]" = (),
           **rest: Any) -> "ReviewFiles":
        """Assemble the context from the git facts a review site holds;
        ``changed`` and ``renamed`` are derived here, never by a caller.
        Only a RENAME pairs two paths (status ``R``): a copy is its own
        file, so listing a copy's source never accounts for the copy —
        and the diff reader's ``-M`` already reports a copy as an added
        file whatever the repository's ``diff.renames`` says."""
        return cls(
            changed=frozenset(path for change in changes
                              for path in (change.path, change.old_path) if path),
            renamed={cast(str, change.old_path): change.path
                     for change in changes
                     if change.status == "R" and change.old_path},
            tracked=frozenset(tracked),
            unshown_full=frozenset(unshown_full),
            unshown_delta=frozenset(unshown_delta),
            changes=tuple(changes), **rest)

    @property
    def unshown(self) -> frozenset:
        """Every file a seat must account for: cut in the full diff or in
        the fix round's delta."""
        return self.unshown_full | self.unshown_delta

    def resolve(self, file: object) -> "str | None":
        """The path in the diff's own spelling that ``file`` names — a
        changed path or one tracked at head — else None.

        A seat's spelling is met where it is, each candidate accepted
        only when it names a real path, the exact spelling first:
        ``./x`` and a trailing slash
        (:func:`factory.siblings.normalise_path`), a path quoted the way
        git's diff headers quote an exotic one, the diff's ``a/``/``b/``
        prefix, an absolute path inside the clone. Last, one real path
        spelled in another case (a macOS checkout is case-insensitive)
        or in another Unicode form of the same name; two real paths
        that differ only that way stay unresolved — which one was meant
        is not provable. A path that climbs out of the clone, or an
        absolute one outside it, names nothing.
        """
        if not isinstance(file, str):
            return None
        candidates: list[str] = []
        for spelling in _path_spellings(file):
            rel = normalise_path(spelling, self.root)
            if rel is not None and rel not in candidates:
                if rel in self.known:
                    return rel
                candidates.append(rel)
        for rel in candidates:
            if len(self._folded.get(rel.casefold(), ())) == 1:
                return self._folded[rel.casefold()][0]
        for rel in candidates:
            composed = unicodedata.normalize("NFC", rel)
            if len(self._composed.get(composed, ())) == 1:
                return self._composed[composed][0]
        return None

    def covered_by(self, entry: object) -> frozenset:
        """The unshown files one ``reviewed_files`` entry accounts for: a
        rename under either path. An entry naming nothing real accounts
        for none (extra paths are allowed, and simply add nothing)."""
        rel = self.resolve(entry)
        if rel is None:
            return frozenset()
        return frozenset({self.renamed.get(rel, rel)})

    def coverage_error(self, data: dict) -> "tuple[str, list[str]] | None":
        """Why a verdict's ``reviewed_files`` does not account for the
        cut, with the files it missed — or None when it does, and when
        nothing was cut (the list is optional and never read)."""
        if not self.unshown:
            return None
        if data.get("reviewed_files") is None:
            missing = sorted(self.unshown)
            return ("the diff was cut and the verdict carries no reviewed_files: "
                    f"it does not account for {_name_files(missing)}", missing)
        raw = data["reviewed_files"]
        if not isinstance(raw, list):
            missing = sorted(self.unshown)
            return ("reviewed_files must be a list of paths when the diff was "
                    f"cut, not {type(raw).__name__}: it does not account for "
                    f"{_name_files(missing)}", missing)
        covered: set[str] = set()
        for index, entry in enumerate(raw):
            if not isinstance(entry, str):
                missing = sorted(self.unshown)
                return (f"reviewed_files[{index}] is not a path "
                        f"({type(entry).__name__}): the verdict does not account "
                        f"for {_name_files(missing)}", missing)
            covered |= self.covered_by(entry)
        missing = sorted(self.unshown - covered)
        if missing:
            return ("reviewed_files does not account for files the prompt did "
                    f"not show in full: {_name_files(missing)}", missing)
        return None

    def place(self, file: object) -> "str | None":
        """The file a finding names, in the diff's own spelling — a
        changed path or one tracked at head — or None when the path is
        neither (it is nowhere in what the review compares)."""
        return self.resolve(file)

    def line_counts(self, path: str) -> "dict[str, int]":
        """How many lines each copy of ``path`` the review compares has,
        keyed ``head``, ``base`` and ``reviewed``. ``head``: a path the
        head holds. ``base``: a path the diff changed, at the merge-base
        — where a line the whole change removed keeps its number.
        ``reviewed``: on a fix round, the same paths at the last reviewed
        commit — where a line the fix round removed keeps its number. A
        finding on removed code counts from the copy that still had it,
        so the longest copy is the limit. A rename is one file under
        either name: the old side's older copies belong to the new, and
        the new side's head copy to the old. A file the diff does not
        change has only the head (its older copies are the same); a
        copy that cannot be read is left out."""
        copies: "list[tuple[str, str]]" = []
        named = self.renamed.get(path, path)
        if named in self.tracked:
            copies.append((named, "head"))
        olds = {path, *(old for old, new in self.renamed.items() if new == path)}
        older = ("base", "reviewed") if self.delta_base else ("base",)
        copies += [(old, at) for old in sorted(olds) if old in self.changed
                   for at in older]
        counts: dict[str, int] = {}
        for copy, at in copies:
            count = self.line_count(copy, at) if self.line_count is not None else None
            if count is not None:
                counts[at] = max(counts.get(at, 0), count)
        return counts


class _InvalidVerdict(Exception):
    """Internal: the output is not valid verdict JSON (reason in the str)."""


class _CoverageMiss(_InvalidVerdict):
    """Internal (F-124): the verdict does not account for the files the
    prompt did not show in full — ``missing`` on the exception, and on
    the report it becomes (:attr:`L2Report.uncovered`)."""

    def __init__(self, reason: str, missing: "list[str]"):
        super().__init__(reason)
        self.missing = missing


class _DuplicateKey(ValueError):
    """Internal: a JSON object repeated a key (json.loads would have kept
    the last one silently)."""


def _no_duplicate_keys(pairs: list) -> dict:
    """``object_pairs_hook`` rejecting repeated keys at any depth."""
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey(f"duplicate key {key!r}")
        result[key] = value
    return result


def _balanced_objects(text: str) -> list:
    """The top-level ``{...}`` spans in ``text``, outermost-first per
    position, braces inside JSON strings respected. A verdict object with
    nested finding dicts yields ONE span (the outer object)."""
    spans = []
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0:
                spans.append(text[start : index + 1])
    return spans


def _extract_json(output: Any) -> Any:
    """Find the verdict JSON in the reviewer's output.

    Candidates, tried in order: the whole text (a pure-JSON reply), then
    every fenced block and balanced object **from last to first** — when
    several candidates parse, the last-positioned one is returned (a model
    that quotes an example verdict earlier and states the real one at the
    end has the real one win). A candidate with repeated keys is malformed
    and skipped like any parse failure.

    F-44 (review m-10): every candidate that parses is examined, not just
    the first. Output carrying **more than one valid verdict object with
    differing verdicts** is refused as an invalid verdict — a reviewer
    that states FAIL and also quotes an example pass-JSON has said two
    things, and picking either is a guess; the last-wins read used to
    publish the example as PASS. The refusal rides the existing invalid-
    verdict path (one retry, then fail-closed). Repeated objects with the
    SAME verdict are accepted: an echo that agrees with the stated verdict
    is not a conflict. Only objects whose ``verdict`` is ``pass``/``fail``
    (the tolerance :func:`_validated_report` applies) count as verdict
    objects — a vote object or an unparsable blob never conflicts.

    F-44 review round 2 (the AC-2 fail-open) adds two fail-closed rules:

    * A verdict-SHAPED candidate (a fenced block or balanced span that
      starts with ``{`` and mentions ``verdict``) that FAILS to parse
      while another candidate parses makes the output invalid: the
      malformed object may be the reviewer's real verdict and the
      parseable one the quoted example — a stated FAIL used to publish
      as the example's PASS (duplicate keys, truncation, a trailing
      comma). Fences tagged with a language other than ``json`` are not
      candidates at all (round 3: a quoted ``python`` block mentioning
      ``verdict`` voided honest reviews), and the whole-text candidate
      is exempt: it "fails" whenever any prose surrounds the JSON.
    * Prose contradicting the chosen object invalidates, on EITHER side
      of it (rounds 2-3): any pass/fail keyword token the prose states —
      markdown emphasis, headings and bullets stripped, so ``**FAIL**``,
      ``## FAIL`` and ``Overall: FAIL`` all state fail — that disagrees
      with the object's verdict means the object may not be the
      reviewer's verdict. An AGREEING token is an echo (an honest
      restatement after the JSON stays clean), and a line naming both
      keywords (``verdict must be "pass" or "fail"``) is the protocol
      echo and states neither.

    Args:
        output: The reviewer session's result text.

    Returns:
        The parsed JSON value.

    Raises:
        _InvalidVerdict: If no candidate parses as JSON (the last error is
            carried as the reason), the candidates carry valid verdict
            objects with differing verdicts, a verdict-shaped candidate
            fails to parse beside a parseable one, or verdict-stating text
            follows the chosen object. Every reason names a POSITION,
            never the candidate's content.
    """
    text = output.strip()
    positioned: list[tuple[int, int, str]] = []
    for start, end, body in _fences(text):
        positioned.append((start, end, body))
    cursor = 0  # spans come out left-to-right; duplicate texts find their
    for span in _balanced_objects(text):  # own occurrence, not the first's
        start = text.find(span, cursor)
        positioned.append((start, start + len(span), span))
        cursor = start + len(span)
    # Whole text first (a pure-JSON reply), then fenced/balanced spans
    # from last to first — the round-0 selection order, unchanged.
    candidates: list[tuple[int, int, str]] = [
        (0, len(text), text), *sorted(positioned, reverse=True),
    ]

    def line_of(offset: int) -> int:
        return text[:offset].count("\n") + 1

    parsed: list[tuple[int, int, Any]] = []
    unparsed: list[tuple[int, int, str]] = []
    last_error: Exception | None = None
    for start, end, candidate in candidates:
        try:
            parsed.append(
                (start, end,
                 json.loads(candidate, object_pairs_hook=_no_duplicate_keys))
            )
        except (json.JSONDecodeError, _DuplicateKey, ValueError) as exc:
            last_error = exc
            unparsed.append((start, end, candidate))

    verdicts = {
        v.strip().lower()
        for _, _, value in parsed
        if isinstance(value, dict)
        # bound once so the isinstance guard narrows the strip below
        for v in [value.get("verdict")]
        if isinstance(v, str) and v.strip().lower() in ("pass", "fail")
    }
    if len(verdicts) > 1:
        raise _InvalidVerdict(
            "conflicting verdict objects in the reviewer output "
            f"({' vs '.join(sorted(verdicts))}): the review states both "
            "PASS and FAIL, so neither stands"
        )
    if parsed:
        chosen_start, chosen_end, value = parsed[0]
        # F-44 round 3: the malformed rule considers only OBJECT-SHAPED
        # candidates — a candidate that starts with "{" and mentions
        # "verdict" — never a quoted code fence or prose blob.
        malformed_beside = next(
            (start for start, _end, raw in unparsed
             if start > 0
             and raw.lstrip().startswith("{")
             and "verdict" in raw.casefold()),
            None,
        )
        if malformed_beside is None:
            # A TRUNCATED verdict object never closes, so it is neither a
            # fence nor a balanced span (addendum case 2): scan the lines
            # after the chosen object for a verdict-bearing line carrying
            # an unclosed object that does not parse alone.
            for match in re.finditer(r"[^\n]+", text[chosen_end:]):
                line = match.group(0)
                if "{" not in line or "verdict" not in line.casefold():
                    continue
                try:
                    json.loads(line, object_pairs_hook=_no_duplicate_keys)
                except (json.JSONDecodeError, _DuplicateKey, ValueError):
                    malformed_beside = chosen_end + match.start()
                    break
        if malformed_beside is not None:
            raise _InvalidVerdict(
                f"a verdict-shaped candidate at line {line_of(malformed_beside)} "
                "does not parse while another candidate did: the malformed "
                "object may be the reviewer's real verdict"
            )
        declared = value.get("verdict") if isinstance(value, dict) else None
        if isinstance(declared, str):
            declared = declared.strip().lower()
        # F-44 rounds 2-3: CONTRADICTION-only, on either side of the
        # object. Any pass/fail keyword the prose states (markdown noise
        # stripped) that disagrees with the object invalidates — a FAIL
        # stated in prose (bold, heading, "Overall:") beside a quoted
        # pass example used to publish as the example's PASS, before or
        # after it. An AGREEING token is an echo, not a conflict, so an
        # honest reviewer restating its verdict after the JSON stays
        # clean; a line naming both keywords (the protocol echo) states
        # neither.
        if declared in ("pass", "fail"):
            before = _stated_verdicts(text[:chosen_start])
            after = (
                _stated_verdicts(text[chosen_end:])
                if chosen_end < len(text) else set()
            )
            contradicting = (before | after) - {declared}
            if contradicting:
                side = "before" if (before - {declared}) else "following"
                raise _InvalidVerdict(
                    f"prose {side} the verdict object states "
                    f"{sorted(contradicting)} while the object says "
                    f"{declared}: the object may not be the reviewer's verdict"
                )
        return value
    reason = (
        f"no valid verdict JSON in the reviewer output ({last_error})"
        if last_error is not None
        else "empty reviewer output"
    )
    raise _InvalidVerdict(reason)


def _invalid(reason: str, uncovered: "Sequence[str]" = ()) -> L2Report:
    """The AC-1 outcome: unparsable/invalid verdict JSON is a FAIL. F-124:
    an unaccounted cut rides along as ``uncovered`` (never stored)."""
    return L2Report(
        verdict="fail",
        findings=[Finding("invalid_verdict_json", reason)],
        parse_error=reason,
        uncovered=list(uncovered),
    )


def _validated_report(
    data: Any,
    files: "ReviewFiles | None" = None,
    checklist: "Sequence[dict[str, Any] | str] | None" = None,
) -> L2Report:
    """Validate the parsed verdict object and compute the effective verdict.

    F-124: under a :class:`ReviewFiles` two more rules run beside the
    shape checks — coverage first (a seat that has not read the cut
    files gets no repair turn, whatever else its verdict gets wrong),
    then each finding's place.

    Raises:
        _InvalidVerdict: On any shape violation — the caller turns it into
            the AC-1 FAIL. _CoverageMiss for an unaccounted cut.
    """
    if not isinstance(data, dict):
        raise _InvalidVerdict(f"verdict JSON is not an object: {type(data).__name__}")
    try:
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError as exc:
        # JSON escapes an unpaired surrogate and Python decodes it, but it
        # is not text: it can reach no report, prompt or key (finding_key
        # used to raise out of here on it).
        raise _InvalidVerdict(
            "the verdict carries text that is not Unicode text "
            "(a lone surrogate)") from exc
    declared = data.get("verdict")
    if not isinstance(declared, str) or declared.strip().lower() not in ("pass", "fail"):
        raise _InvalidVerdict(f'verdict must be "pass" or "fail", got {declared!r}')
    raw_findings = data.get("findings", [])
    if not isinstance(raw_findings, list):
        raise _InvalidVerdict("findings must be a list")
    if files is not None:
        failure = files.coverage_error(data)
        if failure is not None:
            raise _CoverageMiss(*failure)

    findings: list[L2Finding] = []
    blocking = False
    for index, item in enumerate(raw_findings):
        if not isinstance(item, dict):
            raise _InvalidVerdict(f"finding {index} is not an object")
        axis = item.get("axis")
        if (
            not isinstance(axis, str)
            or axis.strip().lower() not in VALID_AXES
        ):
            raise _InvalidVerdict(
                f"finding {index} carries no valid axis ('spec' or "
                f"'standards'): {axis!r}"
            )
        # The same tolerance severity has always had, and the canonical
        # value is stored: "Spec" is the review's structure, not a
        # protocol fault (PR #90 round 2 — an exact match voided whole
        # reviews over casing).
        axis = axis.strip().lower()
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise _InvalidVerdict(f"finding {index} carries no text")
        severity = item.get("severity")
        if (
            not isinstance(severity, str)
            or severity.strip().lower() not in VALID_SEVERITIES
        ):
            raise _InvalidVerdict(
                f"finding {index} severity must be one of {VALID_SEVERITIES}, "
                f"got {severity!r}"
            )
        # F-44 (review M-1): severity is canonicalised ONCE, here beside
        # the axis — the stored finding carries the canonical value, so
        # "Blocking" can never rank as unknown downstream (the raw value
        # softened merged duplicates to the other reviewer's "minor" and
        # published a defect one reviewer rated blocking). Every consumer
        # in this module now compares against the canonical spellings.
        severity = severity.strip().lower()
        line = item.get("line")
        if isinstance(line, bool):
            # bool IS int in Python; a true/false line is a slip, and
            # True would reach the ±5-line location merge as line 1.
            raise _InvalidVerdict(f"finding {index} has a non-integer line")
        if isinstance(line, int):
            if line < 0:
                raise _InvalidVerdict(f"finding {index} has a non-integer line")
        elif isinstance(line, str) and line.strip().isdigit():
            # A quoted line number names the same place as the int
            # (PR #90 round 2 — "42" used to void the whole verdict).
            line = int(line.strip())
        elif line is not None:
            raise _InvalidVerdict(f"finding {index} has a non-integer line")
        missed = item.get("missed_earlier")
        if missed is not None and not isinstance(missed, str):
            raise _InvalidVerdict(
                f"finding {index} missed_earlier must be a string "
                "explaining why the earlier round missed it"
            )
        if isinstance(missed, str) and not missed.strip():
            # The reviewer prompt shows the key in its example JSON, so a
            # first-round review echoes it back blank. A blank is an absent
            # reason, not a malformed verdict — voiding the whole review
            # over it failed clean diffs in the 2026-11-04 seeded eval.
            # Delta mode is unaffected: apply_convergence treats None and
            # blank alike (out_of_delta_without_missed_earlier).
            missed = None
        # F-124: ``file`` is absent, null or a string. Anything else used
        # to reach finding_key, whose join raises TypeError — one
        # malformed reviewer JSON crashed the run.
        file = item.get("file")
        if file is not None and not isinstance(file, str):
            raise _InvalidVerdict(
                f"finding {index} has a non-string file ({type(file).__name__})")
        if files is not None and isinstance(file, str):
            if not file.strip():
                # A blank names no file: a fileless finding — and stored
                # as one, so no later rule reads a stray space as a path.
                file = None
            else:
                # F-124: every finding names a real place — a changed file
                # or one tracked at head (a sibling site) — and a line
                # lies inside the file. The file's longest copy is the
                # limit: a finding on the code a diff removed counts its
                # line from the base copy.
                file = files.place(file)
                if file is None:
                    raise _InvalidVerdict(
                        f"finding {index} names a file that is neither "
                        f"changed nor in the reviewed tree: {item.get('file')!r}")
                if line is not None:
                    counts = files.line_counts(file)
                    if not counts:
                        raise _InvalidVerdict(
                            f"finding {index} names {file!r}, which cannot be "
                            f"read at head or at base")
                    if line > max(counts.values()):
                        raise _InvalidVerdict(
                            f"finding {index} names {file!r} line {line}, past "
                            "the end of the file ("
                            + ", ".join(f"{size} lines {_WHERE[at]}"
                                        for at, size in sorted(counts.items()))
                            + ")")
        raw_cl_field = item.get("checklist")
        finding_cl: list[str] = []
        if isinstance(raw_cl_field, str) and raw_cl_field.strip():
            finding_cl = [raw_cl_field.strip()]
        elif isinstance(raw_cl_field, list):
            finding_cl = [
                s.strip() for s in raw_cl_field if isinstance(s, str) and s.strip()
            ]
        finding = L2Finding(
            id=str(item.get("id") or f"L2-{index + 1}"),
            text=text,
            axis=axis,
            severity=severity,
            file=file,
            line=line,
            missed_earlier=missed,
            # F-94: strict — the JSON literal true and nothing else
            # (a string "true", 1 or a list is False, never a void
            # verdict: the flag can only ever lower a bar, so an
            # unreadable flag lowers none).
            sibling_claim=item.get("sibling") is True,
            checklist=finding_cl,
        )
        finding.key = finding_key(finding)
        findings.append(finding)
        if severity == "blocking":
            blocking = True

    parsed_checklist: dict[str, str] = {}
    if checklist:
        if files is None:
            raise _InvalidVerdict(
                "verdict checklist cannot be verified without ReviewFiles"
            )
        expected_ids = {
            item["id"] if isinstance(item, dict) else str(item)
            for item in checklist
        }
        for f in findings:
            bad_cl = sorted(set(f.checklist) - expected_ids)
            if bad_cl:
                raise _InvalidVerdict(
                    f"finding {f.id} names unmatched checklist item(s): {bad_cl}"
                )
        raw_cl = data.get("checklist")
        if not isinstance(raw_cl, dict):
            raise _InvalidVerdict(
                "verdict must carry a checklist object answering every "
                f"matched item: {sorted(expected_ids)}"
            )
        actual_ids = set(raw_cl.keys())
        missing = sorted(expected_ids - actual_ids)
        if missing:
            raise _InvalidVerdict(
                f"verdict checklist is missing matched item(s): {missing}"
            )
        extra = sorted(actual_ids - expected_ids)
        if extra:
            raise _InvalidVerdict(
                f"verdict checklist carries unexpected item(s): {extra}"
            )
        changed_set = set(files.changed)
        for item_id in sorted(expected_ids):
            ans = raw_cl[item_id]
            if not isinstance(ans, str) or ans.strip().lower() not in (
                "held",
                "broken",
                "n/a",
            ):
                raise _InvalidVerdict(
                    f"verdict checklist[{item_id!r}] must be 'held', 'broken' "
                    f"or 'n/a', got {ans!r}"
                )
            canonical = ans.strip().lower()
            parsed_checklist[item_id] = canonical
            if canonical == "broken":
                backed = any(
                    item_id in f.checklist
                    and isinstance(f.file, str)
                    and bool(f.file)
                    and f.line is not None
                    and f.file in changed_set
                    for f in findings
                )
                if not backed:
                    raise _InvalidVerdict(
                        f"verdict checklist[{item_id!r}] is 'broken' without "
                        "a backing finding naming that item id with a file "
                        "and line inside the changed files"
                    )

    declared = declared.strip().lower()
    verdict = "fail" if declared == "fail" or blocking else "pass"
    return L2Report(
        verdict=verdict,
        findings=findings,
        declared=declared,
        checklist=parsed_checklist,
    )


def parse_verdict(
    output: Any,
    files: "ReviewFiles | None" = None,
    checklist: "Sequence[dict[str, Any] | str] | None" = None,
) -> L2Report:
    """Parse and enforce the reviewer's verdict output.

    Args:
        output: The reviewer session's result — a string, or ``None`` /
            non-text when the session failed, aborted or timed out before
            producing one.
        files: F-124 — what this review's seats could see
            (:class:`ReviewFiles`). Given, two rules run beside the shape
            checks: a cut diff's verdict must account for every file the
            cut hid (``reviewed_files``), and every finding's ``file`` /
            ``line`` must name a real place. ``None`` is the bare parse —
            the ``file`` type check still runs, the two rules do not;
            every review site passes its files.

    Returns:
        The :class:`L2Report`. Verdict ``fail`` whenever the output is not
        text, is not valid verdict JSON, the declared verdict is ``fail``,
        any finding is ``blocking`` on either axis, or (under ``files``)
        the verdict breaks one of F-124's rules.

    Raises:
        Nothing — invalid output is a returned FAIL, never an exception:
        a bad reviewer must stop the line, not the orchestrator.
    """
    if not isinstance(output, str):
        return _invalid(
            f"the reviewer produced no verdict text "
            f"({type(output).__name__}): a failed or aborted session is a "
            "FAIL, not a crash"
        )
    try:
        return _validated_report(_extract_json(output), files, checklist)
    except _CoverageMiss as exc:
        return _invalid(str(exc), uncovered=exc.missing)
    except _InvalidVerdict as exc:
        return _invalid(str(exc))


def parse_reviews_with_retry(
    sessions: Sequence[Any],
    rerun: Callable[..., Any] | None = None,
    stop: Callable[[Any], bool] | None = None,
    files: "ReviewFiles | None" = None,
    checklist: "Sequence[dict[str, Any] | str] | None" = None,
) -> tuple[list[L2Report], int]:
    """Parse the fan-out's reviewer seats, retrying a seat that could not
    speak the verdict protocol exactly once (PR #90 round 2).

    One reviewer's formatting slip — garbage instead of JSON, or a
    session that died before producing text — used to void every
    reviewer's findings. That seat now gets ONE re-run via ``rerun`` (the
    caller's closure re-running the same seat with the same prompt
    through the same fan-out machinery); if the retry parses, it IS the
    seat's verdict. Fail-closed throughout: a still-invalid retry leaves
    the seat's report invalid and :func:`merge_reviews` then fails the
    union exactly as before, no seat is ever dropped, a fan-out never
    passes with fewer reviewers than configured — and a retry is never a
    loop, because it spends tokens.

    Args:
        sessions: The fan-out's session records, in seat order.
        rerun: Callable re-running ONE seat, called as ``rerun(seat_no,
            session, parse_error)`` — the seat's 1-based fan-out
            position, its original session record and the reason its
            verdict failed to parse, so the caller can target the same
            seat and trace the original failure. It performs the
            caller's own bookkeeping (records, spend, trace) and returns
            the retry's session record, or ``None`` to REFUSE the
            re-run: the orchestrator refuses when the attempt's turn or
            wall-clock budget cannot fit one more seat (the re-run is
            capped at what remains, the verifier's turn floor reserved,
            and floored like the fan-out's own start check). A refused
            re-run is not counted. A quota hit on the re-run is NOT a
            refusal — the record comes back (and counts: tokens were
            spent) and the caller aborts the attempt exactly as its
            fan-out's own quota branch does.
        stop: Predicate over a re-run's session record; when it fires
            (the orchestrator passes its quota test) NO further seat is
            re-run in this fan-out — the caller is aborting on that
            record, and every later re-run would only burn tokens
            against a dead quota. The reports list may then be short;
            the caller never merges it.
        files: F-124 — the review's :class:`ReviewFiles`, handed to both
            parses (the seat's own and its re-run's), so a re-run is judged
            by the same coverage and place rules as the first run.

    Returns:
        ``(reports, retries)`` — one :class:`L2Report` per seat, the
        retry's when it parses, and how many re-runs were spent.
    """
    reports: list[L2Report] = []
    retries = 0
    for seat_no, session in enumerate(sessions, start=1):
        report = parse_verdict(
            session.result if session.status == "completed" else None,
            files=files,
            checklist=checklist,
        )
        stopped = False
        if report.parse_error is not None and rerun is not None:
            retry_session = rerun(seat_no, session, report.parse_error)
            if retry_session is not None:
                retries += 1
                if stop is not None and stop(retry_session):
                    stopped = True
                else:
                    retried = parse_verdict(
                        retry_session.result
                        if retry_session.status == "completed"
                        else None,
                        files=files,
                        checklist=checklist,
                    )
                    if retried.parse_error is None:
                        report = retried
        reports.append(report)
        if stopped:
            break
    return reports, retries


# The innermost ``{...}`` spans of a text: a finding object (or a vote
# object) never nests another object, so one regex reaches every one of
# them even when the object AROUND them does not parse (F-85's best-effort
# extraction works on exactly that text).
_INNERMOST_OBJECT = re.compile(r"\{[^{}]*\}")

# F-85's evidence shape is the trailing comma ("Illegal trailing comma
# before end of object", runs 140cfb/f49bb7): structural commas dropped
# before a closing brace/bracket turn most such text into JSON a MINER
# can read. The STRICT parser never sees the tolerated text — only the
# extraction does, and its output is marks to compare, never a verdict.
_TRAILING_COMMA = re.compile(r",\s*([}\]])")


def _tolerated_candidates(text: str) -> "list[Any]":
    """Every dict that survives trailing-comma tolerance and parses — the
    whole text first (a pure-JSON reply), then each balanced span, last
    first like :func:`_extract_json`'s candidate order."""
    tolerated = _TRAILING_COMMA.sub(r"\1", text)
    candidates: list[Any] = []
    for raw in [tolerated, *_balanced_objects(tolerated)]:
        try:
            value = json.loads(
                raw, object_pairs_hook=_no_duplicate_keys)
        except (json.JSONDecodeError, _DuplicateKey, ValueError):
            continue
        if isinstance(value, dict):
            candidates.append(value)
    return candidates


def extract_verdict_marks(text: str) -> "tuple[set[tuple[str, str]], str | None]":
    """Best-effort ``(id, severity)`` marks and declared verdict from text
    that FAILED verdict parsing (F-85 AC-2).

    The verdict parser stays exactly as strict — this never accepts
    anything. It exists so the parent can prove a repair turn did not
    SHRINK the review it was told only to re-emit: every finding mark the
    malformed text carried must still be present in the repaired
    verdict, and a declared verdict the text extractably stated must not
    have flipped. Mined from the tolerated text's parsed objects first
    (correct pairing even when a finding's own text quotes JSON), then —
    for shapes no candidate parses (truncation) — from innermost objects
    carrying both keys.

    Returns:
        ``(marks, declared)`` — the ``(id, severity)`` pairs found (the
        severity canonicalised the parser's way; empty when the text
        held none), and the declared verdict when every value the text
        states agrees on ``pass``/``fail`` (``None`` when absent or
        conflicting — nothing comparable). Prose returns ``({}, None)``.
    """
    marks: set[tuple[str, str]] = set()
    declared: set[str] = set()
    for data in _tolerated_candidates(text):
        value = data.get("verdict")
        if isinstance(value, str):
            declared.add(value.strip().lower())
        findings = data.get("findings")
        if isinstance(findings, list):
            for item in findings:
                if not isinstance(item, dict):
                    continue
                finding_id = item.get("id")
                severity = item.get("severity")
                if (isinstance(finding_id, str)
                        and isinstance(severity, str)):
                    marks.add((finding_id, severity.strip().lower()))
    if not marks:
        # Truncation-class fallback: pair the keys where both appear in
        # one innermost object. A finding whose text quotes JSON is not
        # innermost and is missed here — best effort, and the missed
        # constraint can only come from a shape the miner cannot read.
        for match in _INNERMOST_OBJECT.finditer(text):
            block = match.group(0)
            id_match = re.search(r'"id"\s*:\s*"([^"]*)"', block)
            severity_match = re.search(r'"severity"\s*:\s*"([^"]*)"', block)
            if id_match is None or severity_match is None:
                continue
            marks.add((id_match.group(1),
                       severity_match.group(1).strip().lower()))
    if not declared:
        declared = {
            value.strip().lower()
            for value in re.findall(r'"verdict"\s*:\s*"([^"]*)"', text)
        }
    stated = declared.pop() if len(declared) == 1 else None
    return marks, (stated if stated in ("pass", "fail") else None)


def extract_vote_marks(text: str) -> dict[str, bool]:
    """Best-effort ``{id: keep}`` marks from text that FAILED vote parsing
    (F-85 AC-2 over the verifier's vote — the same rule
    :func:`extract_verdict_marks` applies to verdicts, never a parse).

    Returns:
        The id → keep mapping mined from the tolerated text's parsed
        vote objects (then, for truncation-class shapes, from innermost
        objects carrying both keys). Empty when the text held none —
        nothing comparable, so a repaired vote that parses is accepted
        on its own.
    """
    marks: dict[str, bool] = {}
    for data in _tolerated_candidates(text):
        votes = data.get("votes")
        if not isinstance(votes, list):
            continue
        for item in votes:
            if (isinstance(item, dict) and isinstance(item.get("id"), str)
                    and isinstance(item.get("keep"), bool)):
                marks[item["id"]] = item["keep"]
    if not marks:
        for match in _INNERMOST_OBJECT.finditer(text):
            block = match.group(0)
            id_match = re.search(r'"id"\s*:\s*"([^"]*)"', block)
            keep_match = re.search(r'"keep"\s*:\s*(true|false)\b', block)
            if id_match is None or keep_match is None:
                continue
            marks[id_match.group(1)] = keep_match.group(1) == "true"
    return marks


def apply_convergence(
    report: L2Report,
    prior: dict[str, str | None],
    delta_files: set[str] | frozenset[str],
    *,
    delta_mode: bool,
) -> L2Report:
    """Classify one round's verdict against the keys raised before it (F-23).

    The orchestrator calls this right after :func:`parse_verdict`, with the
    keys of every earlier round's findings (``prior``: key -> the reviewed
    sha that raised it, ``None`` when it was raised in an earlier run and
    no sha survives), the files the delta changed since the last review,
    and whether this round runs in delta mode (a review happened before it
    in this run).

    The classification, per finding:

    * **Prior key from an earlier run → carried.** No diff continuity ever
      existed for it, so a re-raise is always the same finding. It stays
      in the findings — a carried blocking or major finding still fails
      the round (F-41 AC-6), because it is an unresolved problem — but is
      listed ``state: "carried"``, never as new.
    * **In-run prior key, provably untouched → carried.** Only a real
      delta can prove "untouched since", and only a named file can be
      shown untouched: the finding's file is one the delta didn't change.
      Without a delta (the round fell back to the full diff after the
      implementer rewrote the reviewed history), an in-run repeat is an
      attempt in progress — the rewrite touched the history those
      findings live in — and stands as this round's own finding
      (``state: "new"``); it must not trigger the stop.
    * **In-run prior key on a file the delta touched, or with no file at
      all → a repeat in progress.** The implementer changed the code the
      finding concerns — or, with no file, no delta can ever show the
      finding's subject untouched, so an honest re-raise after a fix
      attempt must not be mistaken for a bounce. Same rule:
      ``state: "new"``, no stop. A genuinely stuck fileless thread runs
      out at ``attempts_exhausted``; that is the accepted cost of never
      dropping contract-level findings.
    * **New finding on a file outside the delta → needs a why.** In delta
      mode, a finding whose key was never raised and whose file the delta
      didn't change must carry ``missed_earlier`` explaining what the
      earlier round missed; without it, it is dropped as
      ``out_of_delta_without_missed_earlier`` and recorded in ``dropped``.
      F-96 exempts the parent-ruled sibling (``sibling=True``, set by
      :func:`mark_siblings` before this rule runs): an older site of a
      defect class needs no why — it rides the follow-up, it is not
      re-litigated here.
      A finding that names **no file** is never dropped: it cannot be
      shown to sit in unchanged code, and the contract-level findings
      (a missing test, an unmet acceptance item) rarely name one — a
      declared pass whose only blocker is a fileless finding must not be
      flipped into an opened PR. Rounds without a delta (the first review
      of a run, or the rewrite fallback) drop nothing: the full diff is
      the scope.
    * The effective verdict is recomputed over what survives: a declared
      ``fail`` stands, and so does a parse error (an invalid verdict is a
      FAIL before and after convergence); a declared ``pass`` whose only
      blocking finding was dropped becomes the pass the reviewer declared.

    **No progress** (``no_progress`` on the returned report) means a FAIL
    the next round cannot act on, either because every finding is a
    carried repeat from **this run** on untouched code (the bounce the
    stop exists for — a carry seeded from an earlier run doesn't count:
    this run's implementer has only just attempted it), or because every
    finding was dropped — out of delta by the F-23 rules, or by the F-38
    verifier's vote — and the declared fail stands with nothing left to
    fix.

    Args:
        report: The freshly parsed verdict of this round (after the F-38
            vote, in a fan-out pipeline: :func:`apply_vote`'s output).
        prior: Keys raised in earlier rounds, -> their raise sha or None.
        delta_files: Paths changed since the last reviewed sha.
        delta_mode: True when an earlier review in this run exists.

    Returns:
        The classified :class:`L2Report` — a new report with new finding
        objects; the input is left untouched, so one parsed verdict can be
        classified against different deltas (tests do exactly that).
    """
    active: list = []
    dropped: list = []
    for finding in report.findings:
        if not isinstance(finding, L2Finding):
            # The invalid-verdict finding: nothing to key or classify.
            active.append(finding)
            continue
        if finding.key in prior:
            if prior[finding.key] is None:
                # Raised in an earlier run: no diff continuity ever existed,
                # so it is always the same finding being re-raised.
                finding = replace(finding, state="carried")
            elif (
                delta_mode
                and finding.file is not None
                and finding.file not in delta_files
            ):
                # Raised in this run and provably untouched since: only a
                # real delta over a named file can prove that. Without a
                # delta (the history-rewrite fallback), or without a file
                # (a contract-level finding), the repeat is an attempt in
                # progress, not a carry.
                finding = replace(finding, state="carried")
            active.append(finding)
        elif (
            delta_mode
            and finding.file is not None
            and finding.file not in delta_files
            and not (finding.missed_earlier or "").strip()
            and not finding.sibling
        ):
            # A named file the delta didn't touch, without a why. A
            # fileless finding is never dropped: it cannot be shown to
            # sit in unchanged code (round-1 finding 7).
            # F-96 AC-5: a finding the PARENT ruled a sibling
            # (:func:`mark_siblings` — the strict reviewer flag AND the
            # parent's proof the file is outside the diff; it runs
            # BEFORE this drop, see :func:`settle_review_verdict`) is
            # exempt: it is not this round's work to re-litigate with a
            # `missed_earlier` why, it rides the follow-up like any
            # sibling. The flag ALONE is not enough — ``sibling`` is the
            # parent's two-condition ruling, never the reviewer's claim
            # — and an unflagged out-of-delta finding keeps this rule
            # exactly.
            dropped.append(
                {
                    "finding": dict(finding.__dict__),
                    "reason": "out_of_delta_without_missed_earlier",
                }
            )
        else:
            active.append(finding)
    # F-41 AC-6: a surviving major fails the round exactly as a blocking
    # one does — a declared pass overrides neither.
    heavy = any(_fails_round(f) for f in active)
    verdict = (
        "fail"
        if report.parse_error is not None or report.declared == "fail" or heavy
        else "pass"
    )
    # F-94: siblings neither make nor break the stop — they are not the
    # round's work, so "every finding is a carried repeat" is judged over
    # the in-diff findings alone.
    in_diff = [f for f in active
               if not (isinstance(f, L2Finding) and f.sibling)]
    l2_findings = [f for f in in_diff if isinstance(f, L2Finding)]
    only_this_runs_carries = bool(
        l2_findings
        and len(l2_findings) == len(in_diff)
        and all(
            f.state == "carried"
            and prior.get(cast(str, f.key)) is not None
            for f in l2_findings
        )
    )
    # Review finding 4: on the FIRST review (no delta, nothing out of
    # scope), a declared fail whose every finding the verifier voted out
    # is an unsupported fail — the vote removed its whole substance, so
    # the round passes on L2 (the drops stay recorded; the PR body says
    # the reviewers' fail was voted out). On a delta round (2+) the
    # F-23 all_dropped stop keeps its original meaning: findings dropped
    # as out of scope, or voted out, leave a fail with nothing to fix.
    vote_rejected_fail = (
        not active
        and not delta_mode
        and not dropped
        and bool(report.verifier_dropped)
        and report.parse_error is None
    )
    if vote_rejected_fail:
        verdict = "pass"
    everything_dropped = (
        not active and bool(dropped or report.verifier_dropped)
        and not vote_rejected_fail
    )
    no_progress = verdict == "fail" and (
        only_this_runs_carries or everything_dropped
    )
    reason = None
    if no_progress:
        reason = "all_dropped" if everything_dropped else "carried_repeats"
    return L2Report(
        verdict=verdict,
        findings=active,
        declared=report.declared,
        dropped=dropped,
        parse_error=report.parse_error,
        no_progress=no_progress,
        no_progress_reason=reason,
        verifier_dropped=report.verifier_dropped,
        verifier_error=report.verifier_error,
        rerated=report.rerated,
        checklist=dict(report.checklist),
        checklist_records=list(report.checklist_records),
    )


# ------------------------------------------------------- F-38: the vote --

# F-41: how far apart two findings' lines may sit on the same file and
# still be one defect. Two reviewers pinpointing the same bug land within
# a handful of lines of each other; findings further apart on one file
# are different defects, however similar the wording.
_MERGE_LINE_WINDOW = 5
_MERGE_WORD_OVERLAP = 0.3


def _wording(text: str | None) -> set[str]:
    """The meaningful words of a finding's text, for :func:`_shares_wording`."""
    return set(re.findall(r"[a-z0-9_]{4,}", (text or "").lower()))


def _shares_wording(existing: L2Finding, finding: L2Finding) -> bool:
    """Whether two nearby findings describe the same thing: at least
    :data:`_MERGE_WORD_OVERLAP` of the shorter finding's meaningful words
    appear in the other. Location alone is not identity — two different
    defects a few lines apart must stay two findings, or one disappears
    from the verdict and the survivor claims a reviewer who never
    reported it. Too little wording to compare means no merge: separate
    findings only cost the verifier a vote."""
    one, two = _wording(existing.text), _wording(finding.text)
    if not one or not two:
        return False
    return len(one & two) / min(len(one), len(two)) >= _MERGE_WORD_OVERLAP


def _same_location(existing: L2Finding, finding: L2Finding) -> bool:
    """Whether two findings name the same spot: the same file, with
    integer lines within :data:`_MERGE_LINE_WINDOW` of each other. Both
    must carry a file AND a line — a finding without a line has no
    location identity to merge on (its wording is all it has)."""
    if not existing.file or not finding.file or existing.file != finding.file:
        return False
    if not isinstance(existing.line, int) or not isinstance(finding.line, int):
        return False
    return abs(existing.line - finding.line) <= _MERGE_LINE_WINDOW


def merge_reviews(reports: Sequence[L2Report]) -> L2Report:
    """Merge N reviewer verdicts into the ONE union the verifier votes on.

    Findings merge on :func:`finding_key` (the same stable identity F-23
    uses across rounds), so a defect two reviewers both report — however
    they spaced or cased its text — is one union entry carrying both
    reviewer numbers in ``reported_by``. Since F-41 they ALSO merge on
    location: the same file with lines within :data:`_MERGE_LINE_WINDOW`
    of each other, when both findings carry a file and a line and their
    wording overlaps (a location merge keeps every reporter's wording) — two
    reviewers describing one bug in different words keyed apart under
    text alone, and F-16's run showed the cost (every heavy finding
    ``reported_by=[1]``, the unanimous rule silent). The exact-text key
    is tried first; a location match merges into the entry that
    registered first (proximity is judged against ITS line, so a chain
    of ever-further findings cannot drift into one entry). A duplicate
    that one reviewer rated more severely keeps the harsher severity (a
    fan-out that downgraded a duplicate blocking call to "minor" would
    hide it). Union ids are regenerated (``U-1`` …) because two
    reviewers' ``R-1`` are different findings, and the verifier votes by
    id.

    The union's declared verdict is fail-closed: ANY reviewer's declared
    ``fail`` stands — the fan-out adds eyes, it never dilutes a refusal.
    And one invalid verdict invalidates the whole review (the single-
    reviewer rule unchanged): the union is a FAIL whose ``parse_error``
    names the reviewer that could not speak the protocol.

    Args:
        reports: The parsed verdicts, one per reviewer session, in fan-out
            order (reviewer 1 first — the union's order follows it).

    Returns:
        The union :class:`L2Report` — findings with fresh ids, reported_by
        and (merged) severity; or the invalid FAIL when any input was
        unparsable.
    """
    for index, report in enumerate(reports, start=1):
        if report.parse_error is not None:
            reason = f"reviewer {index}: {report.parse_error}"
            return L2Report(
                verdict="fail",
                findings=[Finding("invalid_verdict_json", reason)],
                parse_error=reason,
            )

    merged: list[L2Finding] = []
    index_of_key: dict[str, int] = {}
    for number, report in enumerate(reports, start=1):
        for finding in report.findings:
            if not isinstance(finding, L2Finding):
                continue  # an invalid-verdict Finding never reaches here
            index = index_of_key.get(cast(str, finding.key))
            if index is None:
                # F-41: no exact-text duplicate — try the location key
                # (same file, nearby line) before registering a new entry.
                index = next(
                    (i for i, existing in enumerate(merged)
                     if number not in existing.reported_by
                     and _same_location(existing, finding)
                     and _shares_wording(existing, finding)),
                    None,
                )
            if index is None:
                union_finding = replace(
                    finding, id=f"U-{len(merged) + 1}", reported_by=[number]
                )
                merged.append(union_finding)
                index_of_key[cast(str, union_finding.key)] = len(merged) - 1
                continue
            existing = merged[index]
            if number not in existing.reported_by:
                existing.reported_by.append(number)
            # severity is Optional on the dataclass but a finding that
            # reached the union always carries one (the verdict schema
            # requires it) — cast for the rank lookups only.
            harsher = _SEVERITY_RANK.get(cast(str, finding.severity), 99) < _SEVERITY_RANK.get(
                cast(str, existing.severity), 99
            )
            # The harsher call leads (replace() preserves the entry's
            # identity). Rank 0 is blocking, so harsher is the SMALLER rank
            # — the pre-F-41 comparison ran the other way and quietly kept
            # the softer call on every mixed-severity duplicate.
            lead, other = (finding, existing) if harsher else (existing, finding)
            text = lead.text
            if existing.key != finding.key and other.text not in text:
                # A location merge is a judgement, not an identity: keep
                # every reporter's wording, so a wrong merge can never
                # erase a defect from what the verifier and implementer see.
                text = f"{text} (also reported: {other.text})"
            # F-94: a merged entry claims sibling only if EVERY reporter
            # did — one seat calling it this diff's defect keeps it
            # judged as one.
            merged[index] = replace(
                existing, severity=lead.severity, text=text,
                sibling_claim=existing.sibling_claim and finding.sibling_claim)

    declared = (
        "fail"
        if any(report.declared == "fail" for report in reports)
        else "pass"
    )
    blocking = any(f.severity == "blocking" for f in merged)
    merged_checklist: dict[str, str] = {}
    _rank = {"n/a": 0, "held": 1, "broken": 2}
    for report in reports:
        for item_id, ans in report.checklist.items():
            prev = merged_checklist.get(item_id)
            if prev is None or _rank.get(ans, 0) > _rank.get(prev, 0):
                merged_checklist[item_id] = ans
    return L2Report(
        verdict="fail" if declared == "fail" or blocking else "pass",
        findings=merged,
        declared=declared,
        declared_by=[report.declared for report in reports],
        checklist=merged_checklist,
    )


# F-138: how much of a reply the parser could not read is kept. A reply is
# kept whole up to UNREADABLE_WHOLE characters; a longer one keeps its
# first and its last UNREADABLE_HALF.
UNREADABLE_WHOLE = 32_000
UNREADABLE_HALF = 16_000


def bound_reply(text: str) -> str:
    """Bound a scrubbed reply ONCE (F-138 AC-2).

    At most :data:`UNREADABLE_WHOLE` characters: kept whole. Longer: its
    first and its last :data:`UNREADABLE_HALF` characters, with the line
    ``[... N characters cut ...]`` between them, N the number of characters
    removed. The scrub comes first, at the caller: the length judged is
    the scrubbed text's, and a secret is never cut in two.

    Args:
        text: The reply, already scrubbed of the run's egress secrets.

    Returns:
        The one bounded text the report stores and the next round forwards.
    """
    if len(text) <= UNREADABLE_WHOLE:
        return text
    return (text[:UNREADABLE_HALF]
            + f"\n[... {len(text) - 2 * UNREADABLE_HALF} characters cut ...]\n"
            + text[-UNREADABLE_HALF:])


def unreadable_keep(reports: Sequence[L2Report], sessions: Sequence[Any],
                    secrets: "Sequence[str]" = ()) -> "dict | None":
    """What a review where a seat's reply stayed unreadable keeps beside its
    invalid union (F-138 AC-2) — the ONE function every review path calls.

    The union itself is not touched: it stays the invalid fail it always
    was. Beside it the review keeps (a) each unreadable seat's ORIGINAL
    reply — the one the union's ``parse_error`` names, not its repair
    turn's or its re-run's — scrubbed of the run's egress secrets and
    bounded once (:func:`bound_reply`); and (b) the findings of every seat
    whose verdict parsed, per seat and unmerged, each with its own severity
    and naming its seat, scrubbed as the fix list is. A seat that produced
    no text keeps no reply. What is kept is a LEAD for the next round,
    never a finding: nothing here reaches the union's verdict, its
    findings, the verifier or the PR body.

    Args:
        reports: The seats' verdicts, one per seat, in fan-out order — the
            list :func:`parse_reviews_with_retry` returned.
        sessions: The seats' ORIGINAL session records, in the same order.
            A list shorter than ``reports`` (a quota stop) is read as far
            as it goes.
        secrets: The run's egress secrets.

    Returns:
        ``{"findings": [...], "replies": [...]}`` — each entry a dict with
        its ``seat``; or ``None`` when there is nothing to keep: every
        review in which all seats parsed, and one whose unreadable seats
        left no text and no other seat a finding.
    """
    if all(report.parse_error is None for report in reports):
        return None
    findings: list[dict] = []
    replies: list[dict] = []
    for seat_no, report in enumerate(reports, start=1):
        if report.parse_error is None:
            findings.extend(scrub_session_value(
                {"seat": seat_no, "id": finding.id, "axis": finding.axis,
                 "severity": finding.severity, "file": finding.file,
                 "line": finding.line, "text": finding.text},
                secrets)
                for finding in report.findings if isinstance(finding, L2Finding))
            continue
        session = sessions[seat_no - 1] if seat_no <= len(sessions) else None
        reply = getattr(session, "result", None)
        if isinstance(reply, str) and reply.strip():
            replies.append({"seat": seat_no, "text": bound_reply(
                scrub_session_text(reply, secrets))})
    if not findings and not replies:
        return None
    return {"findings": findings, "replies": replies}


def stored_l2(report: L2Report, keep: "dict | None" = None) -> dict:
    """The stored form of a settled L2 report: :meth:`L2Report.to_dict`,
    and beside it — F-138 — the keep of a review where a seat's reply
    stayed unreadable, under the key ``unreviewed``. A review in which
    every seat parsed stores no such key."""
    stored = report.to_dict()
    if keep:
        stored["unreviewed"] = keep
    return stored


def mark_siblings(report: L2Report,
                  outside_diff: "Callable[[str | None], bool]") -> L2Report:
    """Mark the sibling sites — findings that cannot block (F-94 AC-3).

    A finding is a sibling only when BOTH hold:

    1. the reviewer claimed it — ``"sibling": true`` (``sibling_claim``,
       parsed strictly): the defect predates this diff and is another
       site of a class the diff fixes or touches; and
    2. the parent PROVED its file is outside the diff — ``outside_diff``
       (see :mod:`factory.siblings`: a path tracked at the reviewed head
       that the diff does not change; renames count old and new path as
       in the diff; anything not provable is in).

    Either alone keeps today's rules exactly. The flag on a file the
    diff changes lowers nothing (an in-diff ``blocking`` flagged sibling
    still fails). An UNFLAGGED finding on an untouched file — a break
    this diff causes at an unchanged caller, say — is judged by its
    severity as before F-94: the file alone never makes a sibling,
    because a regression reported where it shows up lives outside the
    diff by nature. A finding with no file is never a sibling.

    Residual, named: a reviewer that wrongly flags a diff-caused break
    on an untouched file as a sibling makes it non-blocking. That takes
    a mislabel by the reviewer (the defect-hunt lens draws the line
    explicitly); without the flag nothing changes.

    A sibling never fails a round (:func:`_fails_round`) — and neither
    does a seat's declared ``fail`` that rests on siblings alone: a
    seat that reported at least one finding, every one of them a
    sibling, and declared fail is read as declaring pass (the defect
    hunt rightly fails "its" review over an old site the round may not
    touch). A seat that declared fail with no finding, or with any
    in-diff finding, still fails the round. The unanimous rule
    (:func:`apply_vote`) still refuses a verifier's drop of a sibling
    every seat reported — it survives, recorded — but a unanimous major
    sibling cannot block either: unanimity keeps a finding, it does not
    make it in-diff.

    Args:
        report: The union (:func:`merge_reviews`) or a single parsed
            verdict. An invalid one is returned unchanged.
        outside_diff: ``file -> True`` when the parent proved the file
            is a tracked path outside the diff.

    Returns:
        A new report: findings marked, declared verdict and verdict
        recomputed.
    """
    if report.parse_error is not None:
        return report
    findings = [
        replace(f, sibling=True)
        if isinstance(f, L2Finding) and f.sibling_claim and f.file
        and outside_diff(f.file)
        else (replace(f, sibling=False) if isinstance(f, L2Finding) else f)
        for f in report.findings
    ]
    seats = report.declared_by or [report.declared]
    declared = "pass"
    for number, seat_declared in enumerate(seats, start=1):
        if seat_declared != "fail":
            continue
        own = [f for f in findings if isinstance(f, L2Finding)
               and (not report.declared_by or number in f.reported_by)]
        if own and all(f.sibling for f in own):
            continue  # this seat's fail rests on siblings alone
        declared = "fail"
    heavy = any(_fails_round(f) for f in findings)
    return replace(
        report, findings=findings, declared=declared,
        verdict="fail" if declared == "fail" or heavy else "pass",
    )


class VerifierOutcome(NamedTuple):
    """What one verifier session's vote did to the union.

    ``kept`` are the union findings that survived, carrying the voter's
    ``verifier_reason`` and ``tag`` (unvoted keeps carry neither).
    ``dropped`` is the drop ledger — ``{"finding": <finding dict>,
    "reason": <the voter's reason>}``. ``error`` is set iff the output was
    not valid vote JSON, in which case ``kept`` is the whole union and
    ``dropped`` empty: an unverifiable vote may not remove a finding.

    F-96 parses ONE session's vote over ONE finding (:func:`parse_verifier_vote`
    with a one-finding list); :func:`combine_finding_votes` folds the
    sessions into the one outcome :func:`apply_vote` consumes. F-103's
    re-rate rides ``kept`` — the agreed target on the surviving
    finding's ``rerate`` field — never a separate ledger here: the
    refusals (the parent's sibling ruling, the unanimous rule) and the
    application are :func:`apply_vote`'s, and its report carries the
    ``rerated`` ledger.
    """

    kept: list
    dropped: list
    error: str | None


# F-103: a re-rate reason must quote the finding's own scenario — the
# shortest engagement the mechanical layer can demand. A double-quoted
# span of at least this many characters (whitespace-normalised) that
# appears verbatim in the finding's text counts as quoting it; a reason
# that quotes nothing names no scenario and the vote counts as a keep.
_MIN_SCENARIO_QUOTE = 8


def _quotes_scenario(reason: str, finding_text: str) -> bool:
    """Whether a re-rate reason quotes the finding's own scenario (F-103).

    The rubric requires a ``blocking``/``major`` finding to state its
    failure scenario in ``text``; a re-rate that shows the scenario
    reaches no A cost must engage with THAT scenario, not gesture at the
    finding. The mechanical proxy: the reason carries a double-quoted
    span of at least :data:`_MIN_SCENARIO_QUOTE` characters whose
    whitespace-normalised text appears verbatim in the finding's text.
    A reason that quotes nothing from the finding — "I disagree, this
    feels minor" — names no scenario, and the vote counts as a keep,
    never a re-rate: the safer direction costs a round, while a lazy
    re-rate costs the defect. Verbatim, case-sensitive on purpose — the
    verifier prompt says to copy the span out of the finding's text.
    """
    text = " ".join(finding_text.split())
    for quote in re.findall(r'"([^"\n]+)"', reason):
        span = " ".join(quote.split())
        if len(span) >= _MIN_SCENARIO_QUOTE and span in text:
            return True
    return False


def _rerate_entry(finding: L2Finding, to: str, reasons: "Sequence[str]",
                  refused: str | None = None) -> dict:
    """One rerate ledger entry (F-103): the finding, the severity it
    carried (``from``), the severity voted (``to``), and BOTH sessions'
    re-rate reasons — the record the stored report and the attempt
    record's ``review_rerates`` carry. ``refused`` names the rule that
    refused the re-rate (``unanimous`` | ``sibling``) and is present
    only on a refusal. Absent optional fields are omitted (the schema
    has no nullable keys)."""
    entry: dict = {
        "id": finding.id,
        "text": finding.text,
        "from": finding.severity,
        "to": to,
        "reasons": [str(reason) for reason in reasons],
    }
    for key in ("axis", "file", "line", "reported_by"):
        value = getattr(finding, key, None)
        if value is not None:
            entry[key] = value
    if refused is not None:
        entry["refused"] = refused
    return entry


def verifier_sessions_for(findings: Sequence) -> list:
    """F-96 AC-1/AC-2: the verifier session plan over the union — every
    finding once, a ``blocking`` or ``major`` TWICE (two independent
    verifier sessions; a drop needs both). The returned list is the
    sessions' finding assignment, in fan-out order; the same finding
    object appearing twice means two sessions, not a duplicate finding.
    A serious sibling counts like any serious finding — the unanimous
    rule (:func:`apply_vote`) and the sibling marking decide what its
    survival means, not the vote count."""
    sessions: list = []
    for finding in findings:
        if not isinstance(finding, L2Finding):
            continue  # an invalid-verdict finding is never voted on
        sessions.append(finding)
        if finding.severity in _ROUND_FAILING_SEVERITIES:
            sessions.append(finding)
    return sessions


def combine_finding_votes(
    findings: Sequence,
    session_votes: "Sequence[tuple[L2Finding, VerifierOutcome]]",
) -> VerifierOutcome:
    """F-96: fold the per-finding verifier sessions' votes into the ONE
    :class:`VerifierOutcome` :func:`apply_vote` consumes.

    ``session_votes`` is ``(finding, that session's parsed outcome)``
    per session (:func:`verifier_sessions_for` order); each outcome was
    parsed against that finding alone. The mechanical rules, enforced
    here rather than trusted from the model:

    * **A failed session keeps its finding.** Any outcome with ``error``
      — a crashed, timed-out or shape-invalid session — keeps the
      finding tagged ``important``, its ``verifier_reason`` naming why
      the vote could not count. The fail-open direction is always
      keeping, never dropping.
    * **A serious finding needs two agreeing drops.** A ``blocking`` or
      ``major`` drops only when EVERY session for it voted drop with a
      reason; one keep — or one failed session — keeps it, carrying the
      keep's tag and reason. The recorded drop reason carries both
      sessions' reasons. The rule is enforced HERE, not trusted from
      the session plan: a serious finding that arrives with fewer than
      two outcomes keeps (tagged ``important``, the error naming the
      missing second vote) — a caller bug must degrade to keeping, the
      fail-open direction, never to a one-vote drop.
    * **A minor or note follows its single vote**, drop or keep.
    * **A re-rate needs every session's vote (F-103).** A ``blocking``
      or ``major`` finding is re-rated DOWN only when EVERY outcome for
      it is a keep carrying the SAME ``rerate`` target and the finding
      has the two outcomes its drop rule already requires — one vote,
      a failed session, a split (keep beside re-rate, or two different
      targets) or a drop beside it keeps the ORIGINAL severity, any
      lone re-rate recorded as a dissent on the surviving keep. The
      rule is enforced HERE, not trusted from the vote: a serious
      finding that arrives with fewer than two outcomes cannot be
      re-rated at all. The refusals on top — the parent's sibling
      ruling (``mark_siblings`` runs after this fold, so the sibling
      check CANNOT live here) and the unanimous rule — stay in
      :func:`apply_vote`.
    * The unanimous rule stays on top, in :func:`apply_vote`: it can
      refuse a drop this function recorded. A finding with NO session
      at all (a caller bug, not a script the factory runs) is kept
      untagged — the unvoted rule.
    """
    grouped: dict[str, list[VerifierOutcome]] = {}
    for finding, outcome in session_votes:
        grouped.setdefault(finding.id, []).append(outcome)
    all_ids = [f.id for f in findings if isinstance(f, L2Finding)]
    # merge_reviews regenerates union ids, so a duplicate can only be a
    # hand-built or corrupted union — and a drop keyed by an ambiguous id
    # could hit the wrong finding. Fail open: duplicates never drop.
    duplicates = {fid for fid in all_ids if all_ids.count(fid) > 1}
    kept: list = []
    dropped: list = []
    errors: list[str] = []
    for finding in findings:
        if not isinstance(finding, L2Finding):
            continue
        if finding.id in duplicates:
            kept.append(replace(
                finding, tag="important",
                verifier_reason=(
                    f"kept: union id {finding.id} is ambiguous "
                    "(two findings share it) — no drop may key on it"),
            ))
            errors.append(f"{finding.id}: duplicate union id")
            continue
        outcomes = grouped.get(finding.id, [])
        failed = [o for o in outcomes if o.error is not None]
        if failed:
            reason = failed[0].error or "the verifier session failed"
            kept.append(replace(
                finding, tag="important",
                verifier_reason=(
                    f"kept: the verifier session failed ({reason})"),
            ))
            errors.append(f"{finding.id}: {reason}")
            continue
        drop_votes = [o for o in outcomes if o.dropped]
        keep_votes = [o for o in outcomes if o.kept and not o.dropped]
        serious = finding.severity in _ROUND_FAILING_SEVERITIES
        if (outcomes and len(drop_votes) == len(outcomes)
                and not (serious and len(outcomes) < 2)):
            # Every session for this finding voted drop (each outcome
            # parsed one finding, so one drop entry is that vote), and a
            # serious one has the two sessions its drop requires — the
            # count enforced here, never trusted from the plan (a
            # serious finding with one drop outcome keeps, below).
            reasons = [str(o.dropped[0].get("reason")) for o in outcomes]
            dropped.append({
                "finding": dict(finding.__dict__),
                "reason": " | second vote: ".join(r for r in reasons),
            })
            continue
        if outcomes and len(drop_votes) == len(outcomes) and serious:
            # Round-2 finding 2: a serious finding whose session plan
            # collapsed to one drop vote — the drop does not stand on
            # one vote; keep it, tagged important, the fold's own
            # record naming what was missing.
            kept.append(replace(
                finding, tag="important",
                verifier_reason=(
                    "kept: a blocking/major finding needs two verifier "
                    f"drops — only {len(outcomes)} vote(s) arrived"),
            ))
            errors.append(
                f"{finding.id}: {len(outcomes)} of 2 votes for a "
                "blocking/major finding")
            continue
        if serious and outcomes and len(outcomes) >= 2:
            # F-103: the re-rate tally. A keep carrying `rerate` is one
            # session's vote to re-rate down; only EVERY session's vote,
            # on the SAME target, moves the severity — anything less
            # falls through to the keep branch below, which clears the
            # lone re-rate as a dissent. The two-outcome floor is the
            # same rule the drop above enforces, restated here: a
            # caller bug that collapses the plan must degrade to
            # keeping, never to a one-vote re-rate.
            rerate_keeps = [
                o.kept[0] for o in outcomes
                if o.kept and not o.dropped
                and isinstance(o.kept[0], L2Finding)
                and o.kept[0].rerate in ("minor", "note")
            ]
            if len(rerate_keeps) == len(outcomes):
                voted_targets: set[str] = {
                    k.rerate for k in rerate_keeps if k.rerate is not None
                }
                targets = sorted(voted_targets)
                reasons = [str(k.verifier_reason) for k in rerate_keeps]
                if len(targets) > 1:
                    detail = " | ".join(
                        f"{k.rerate}: {k.verifier_reason}"
                        for k in rerate_keeps)
                    kept.append(replace(
                        finding,
                        verifier_reason=(
                            "kept (split re-rate — the sessions "
                            f"disagreed on the target): {detail}"),
                        rerate=None,
                        rerate_reasons=[],
                    ))
                    continue
                # Agreed: apply_vote owns the refusals (the parent's
                # sibling ruling — mark_siblings runs AFTER this fold —
                # and the unanimous rule) and the application; carry
                # the target and both reasons there.
                kept.append(replace(
                    finding,
                    rerate=targets[0],
                    rerate_reasons=reasons,
                ))
                continue
        if keep_votes:
            survivor = keep_votes[0].kept[0]
            reason = survivor.verifier_reason
            if drop_votes:
                # Round-4 fix 5: a split serious vote keeps the keep's
                # tag and reason AND records the dissent — one
                # independent session judged the finding not real, and
                # the owner must see that on the finding.
                dissent = str(drop_votes[0].dropped[0].get("reason"))
                reason = (f"kept (split vote): {reason} | "
                          f"dissent: {dissent}")
            # F-103: a re-rate only stands when every session voted it
            # (above) — any keep outcome here keeps the ORIGINAL
            # severity, a lone re-rate recorded as a dissent on the
            # surviving keep, exactly like the split drop's dissent.
            rerate_attempt = next(
                (k.kept[0] for k in keep_votes
                 if isinstance(k.kept[0], L2Finding) and k.kept[0].rerate),
                None,
            )
            if rerate_attempt is not None:
                reason = (
                    f"{reason} | rerate not applied (a re-rate needs "
                    f"every session's vote): {rerate_attempt.rerate} — "
                    f"{rerate_attempt.verifier_reason}")
            kept.append(replace(
                finding,
                verifier_reason=reason,
                tag=survivor.tag,
                rerate=None,
                rerate_reasons=[],
            ))
            continue
        kept.append(replace(finding))  # unvoted: kept, untagged
    error = None
    if errors:
        shown = "; ".join(errors[:3])
        more = "" if len(errors) <= 3 else f" (+{len(errors) - 3} more)"
        error = f"verifier session failure(s) — {shown}{more}"
    return VerifierOutcome(kept=kept, dropped=dropped, error=error)


# F-72 AC-2: what one arbiter session's ruling did to the repeated
# findings. ``rulings`` is ``[{"id", "ruling", "reason"}]`` in finding
# order (one ruling per finding, exactly), ``error`` is set iff the
# session's output was not a valid ruling — an unverifiable arbiter
# settles nothing and the attempt escalates review_not_converging.
ARBITER_RULINGS = ("valid", "invalid", "contract")


class ArbiterOutcome(NamedTuple):
    """The arbiter's rulings over the repeated findings (F-72 AC-2)."""

    rulings: list
    error: str | None


def parse_arbiter_rulings(output: Any, finding_ids: Sequence[str]) -> ArbiterOutcome:
    """Parse the arbiter's rulings over the repeated findings (F-72 AC-2).

    The protocol is one object ``{"rulings": [{"id", "ruling", "reason"}]}``
    — extracted with the same candidate machinery as the reviewer's
    verdict. Every violation makes the WHOLE ruling invalid (the arbiter
    failed): a ruling for an unknown finding id, a missing ruling, a
    duplicate ruling, a ruling outside ``valid | invalid | contract``, or
    a missing reason. A session that states TWO ruling objects with
    differing content has called the ruling tool twice and is refused the
    same way a two-verdict review is — picking either would be a guess.

    Args:
        output: The arbiter session's result text (or None / non-text
            when the session failed — same treatment).
        finding_ids: The ids of the repeated findings the arbiter was
            asked to rule on.

    Returns:
        The :class:`ArbiterOutcome`. On ``error``, ``rulings`` is empty.
    """

    def invalid(reason: str) -> ArbiterOutcome:
        return ArbiterOutcome(rulings=[], error=reason)

    if not isinstance(output, str):
        return invalid(
            f"the arbiter produced no ruling text ({type(output).__name__}): "
            "a failed or aborted session settles nothing"
        )
    try:
        data = _extract_json(output)
    except _InvalidVerdict as exc:
        return invalid(f"no valid ruling JSON in the arbiter output ({exc})")
    if not isinstance(data, dict) or not isinstance(data.get("rulings"), list):
        return invalid("ruling JSON must be an object with a 'rulings' list")
    # A session that called the ruling tool twice and said two different
    # things is refused outright (the two-verdict rule, one layer up):
    # every balanced/fenced object in the output that carries a rulings
    # list must agree with the chosen one, canonically.
    others: list = []
    for span in [*[body for _s, _e, body in _fences(output)], *_balanced_objects(output)]:
        try:
            candidate = json.loads(span, object_pairs_hook=_no_duplicate_keys)
        except (json.JSONDecodeError, _DuplicateKey, ValueError):
            continue
        if isinstance(candidate, dict) and "rulings" in candidate:
            others.append(json.dumps(candidate, sort_keys=True))
    chosen = json.dumps(data, sort_keys=True)
    if any(other != chosen for other in others):
        return invalid(
            "the arbiter output carries differing ruling objects (the "
            "ruling tool called twice, disagreeing with itself): neither "
            "stands"
        )

    known = set(finding_ids)
    seen: set[str] = set()
    rulings: list[dict] = []
    for index, ruling in enumerate(data["rulings"]):
        if not isinstance(ruling, dict):
            return invalid(f"ruling {index} is not an object")
        rid = ruling.get("id")
        if rid not in known:
            return invalid(
                f"ruling {index} names an unknown finding id: {rid!r}"
            )
        if rid in seen:
            return invalid(
                f"two rulings for finding {rid!r}: an ambiguous ruling is "
                "no ruling"
            )
        seen.add(rid)
        verdict = ruling.get("ruling")
        if verdict not in ARBITER_RULINGS:
            return invalid(
                f"ruling for {rid!r} is not one of {list(ARBITER_RULINGS)}: "
                f"{verdict!r}"
            )
        reason = ruling.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return invalid(f"ruling for {rid!r} carries no reason")
        rulings.append({"id": rid, "ruling": verdict,
                        "reason": reason.strip()})
    missing = [rid for rid in finding_ids if rid not in seen]
    if missing:
        return invalid(
            f"no ruling for finding(s) {missing!r}: every repeated finding "
            "must be ruled"
        )
    return ArbiterOutcome(rulings=rulings, error=None)


# F-80 AC-1: the contract review's protocol. The enums are the whole
# vocabulary — a lens or severity outside them fails the review.
CONTRACT_REVIEW_LENSES = ("purpose", "testability", "scope", "ambiguity",
                          "budget", "defect_class")
CONTRACT_REVIEW_SEVERITIES = ("blocker", "major", "minor")
CONTRACT_REVIEW_FINDING_KEYS = ("id", "lens", "severity", "text",
                                "criterion", "suggested_change")
# Bounds, never semantics: a review past them is not a review the owner
# can read at an approval prompt.
CONTRACT_REVIEW_MAX_FINDINGS = 40
CONTRACT_REVIEW_MAX_TEXT = 2000
_CONTRACT_FINDING_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
# ONE enclosing fence around the whole output is the only wrapping
# accepted (models fence JSON by habit); anything outside it is prose.
# F-138: unchanged on purpose. The body is GREEDY under a fullmatch, so it
# runs to the last newline-and-fence — the real closer for any JSON object
# (a string never spans lines), triple backticks inside a string included.
# The lazy cut that lost wo19f's finding was in the reader the other
# parsers use (:func:`_fences`); a fence on one line stays refused here.
_WHOLE_FENCE = re.compile(r"```(?:json)?[^\S\n]*\n(.*)\n[^\S\n]*```", re.DOTALL)


class ContractReviewOutcome(NamedTuple):
    """A contract review's findings (F-80 AC-1). ``error`` is set iff the
    output was not a valid review, in which case ``findings`` is empty."""

    findings: list
    error: str | None


def validate_contract_findings(
    data: Any, criterion_ids: Sequence[str]
) -> ContractReviewOutcome:
    """Validate a decoded contract-review object (F-80 AC-1).

    The shape is exactly ``{"findings": [{id, lens, severity, text,
    criterion, suggested_change}]}``: no other key at either level, every
    finding key present. ``lens`` and ``severity`` come from the two
    enums; ``id`` is a short token, unique in the review; ``text`` is
    non-empty; ``criterion`` is null or one of ``criterion_ids`` (a
    finding about a criterion the contract does not have is unverifiable);
    ``suggested_change`` is null or non-empty text. A string carrying a
    terminal control sequence, a duplicate finding (same lens, criterion
    and text) or a bound exceeded fails too. Every violation fails the
    WHOLE review — the one rule the session's parse and the stored
    file's re-read at approval share.

    Args:
        data: The decoded JSON value.
        criterion_ids: The contract's acceptance ids.

    Returns:
        The :class:`ContractReviewOutcome`; strings are stripped.
    """

    def invalid(reason: str) -> ContractReviewOutcome:
        return ContractReviewOutcome(findings=[], error=reason)

    def text_error(value: Any, what: str) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return f"{what} must be non-empty text"
        if len(value.strip()) > CONTRACT_REVIEW_MAX_TEXT:
            return (f"{what} is longer than {CONTRACT_REVIEW_MAX_TEXT} "
                    "characters")
        if strip_control_sequences(value) != value:
            return f"{what} carries a terminal control sequence"
        return None

    if not isinstance(data, dict):
        return invalid("the review must be one JSON object")
    if set(data) != {"findings"}:
        return invalid(
            "the review object must hold exactly the key 'findings' (got "
            f"{sorted(map(str, data))!r})")
    items = data["findings"]
    if not isinstance(items, list):
        return invalid("'findings' must be a list")
    if len(items) > CONTRACT_REVIEW_MAX_FINDINGS:
        return invalid(
            f"{len(items)} findings is over the bound of "
            f"{CONTRACT_REVIEW_MAX_FINDINGS}")
    known = set(criterion_ids)
    seen_ids: set[str] = set()
    seen_content: set[tuple] = set()
    findings: list[dict] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            return invalid(f"finding {index} is not an object")
        if set(item) != set(CONTRACT_REVIEW_FINDING_KEYS):
            return invalid(
                f"finding {index} must hold exactly the keys "
                f"{list(CONTRACT_REVIEW_FINDING_KEYS)} (got "
                f"{sorted(map(str, item))!r})")
        fid = item["id"]
        if not isinstance(fid, str) or not _CONTRACT_FINDING_ID_RE.fullmatch(fid):
            return invalid(f"finding {index} has an invalid id: {fid!r:.80}")
        if fid in seen_ids:
            return invalid(f"two findings share the id {fid!r}")
        seen_ids.add(fid)
        lens = item["lens"]
        if not isinstance(lens, str) or lens not in CONTRACT_REVIEW_LENSES:
            return invalid(
                f"finding {fid!r}: lens is not one of "
                f"{list(CONTRACT_REVIEW_LENSES)}: {lens!r:.80}")
        severity = item["severity"]
        if not isinstance(severity, str) \
                or severity not in CONTRACT_REVIEW_SEVERITIES:
            return invalid(
                f"finding {fid!r}: severity is not one of "
                f"{list(CONTRACT_REVIEW_SEVERITIES)}: {severity!r:.80}")
        error = text_error(item["text"], f"finding {fid!r}: text")
        if error:
            return invalid(error)
        criterion = item["criterion"]
        if criterion is not None and (
                not isinstance(criterion, str) or criterion not in known):
            return invalid(
                f"finding {fid!r}: criterion {criterion!r:.80} is neither "
                f"null nor one of the contract's {sorted(known)!r}")
        change = item["suggested_change"]
        if change is not None:
            error = text_error(change, f"finding {fid!r}: suggested_change")
            if error:
                return invalid(error)
        content = (lens, criterion, " ".join(item["text"].split()).casefold())
        if content in seen_content:
            return invalid(
                f"finding {fid!r} repeats an earlier finding (same lens, "
                "criterion and text)")
        seen_content.add(content)
        findings.append({
            "id": fid, "lens": lens, "severity": severity,
            "text": item["text"].strip(), "criterion": criterion,
            "suggested_change": change.strip() if change is not None else None,
        })
    return ContractReviewOutcome(findings=findings, error=None)


def parse_contract_review(
    output: Any, criterion_ids: Sequence[str]
) -> ContractReviewOutcome:
    """Parse a contract-reviewer session's output, strictly (F-80 AC-1).

    The arbiter ruling parse's shape, one notch stricter on purpose: the
    reviewed contract has no approval yet, and what this returns is put
    in front of the owner at the approval prompt. The WHOLE output must
    be ONE JSON object — optionally inside one enclosing code fence, and
    nothing else: prose before or after it, a second object, a second
    fence or a duplicated key each fail the review (there is no
    candidate search and no last-wins here — a session that says two
    things said nothing). The object is then held to
    :func:`validate_contract_findings`.

    Args:
        output: The session's result text (or None / non-text when the
            session failed — same treatment).
        criterion_ids: The contract's acceptance ids.

    Returns:
        The :class:`ContractReviewOutcome`. On ``error``, no findings.
    """
    if not isinstance(output, str):
        return ContractReviewOutcome(findings=[], error=(
            f"the session produced no review text ({type(output).__name__})"))
    text = output.strip()
    fenced = _WHOLE_FENCE.fullmatch(text)
    if fenced is not None:
        text = fenced.group(1).strip()
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except (json.JSONDecodeError, _DuplicateKey, ValueError,
            RecursionError) as exc:
        return ContractReviewOutcome(findings=[], error=(
            "the output is not exactly one JSON object (prose, a second "
            f"object or a repeated key fails the review): {str(exc):.200}"))
    return validate_contract_findings(data, criterion_ids)


def parse_verifier_vote(output: Any, findings: Sequence[L2Finding]) -> VerifierOutcome:
    """Parse the verifier's vote over the union findings (F-38).

    The protocol is one object ``{"votes": [{"id", "keep", "reason",
    "tag?", "rerate?"}]}`` — extracted with the same candidate machinery
    as the reviewer's verdict (fences, balanced objects, last-wins,
    duplicate keys rejected). Every violation makes the WHOLE vote
    invalid: the verifier that cannot speak the vote protocol voted on
    nothing, and every finding survives it — the fail-open direction
    here is keeping findings, never dropping them. F-103 adds the
    optional ``rerate``: a re-rate-down vote (``"minor"`` | ``"note"``,
    a keep of a ``blocking``/``major`` finding only, everything else
    voiding the vote) whose reason must quote the finding's own
    scenario (:func:`_quotes_scenario`) — one that quotes none counts
    as a plain keep, the refusal named on the finding. The parse only
    ever ANNOTATES the vote: a re-rate stands or falls in
    :func:`combine_finding_votes` (both sessions) and
    :func:`apply_vote` (the unanimous rule), never here.

    Args:
        output: The verifier session's result text (or None / non-text
            when the session failed — same treatment).
        findings: The union findings the verifier was asked about.

    Returns:
        The :class:`VerifierOutcome`.
    """
    def invalid(reason: str) -> VerifierOutcome:
        return VerifierOutcome(kept=list(findings), dropped=[], error=reason)

    if not isinstance(output, str):
        return invalid(
            f"the verifier produced no vote text ({type(output).__name__}): "
            "a failed or aborted session drops nothing"
        )
    try:
        data = _extract_json(output)
    except _InvalidVerdict as exc:
        return invalid(f"no valid vote JSON in the verifier output ({exc})")
    if not isinstance(data, dict) or not isinstance(data.get("votes"), list):
        return invalid("vote JSON must be an object with a 'votes' list")

    by_id = {f.id: f for f in findings if isinstance(f, L2Finding)}
    votes: dict[str, dict] = {}
    for index, vote in enumerate(data["votes"]):
        if not isinstance(vote, dict):
            return invalid(f"vote {index} is not an object")
        vid = vote.get("id")
        if vid not in by_id:
            return invalid(f"vote {index} names an unknown finding id: {vid!r}")
        if vid in votes:
            return invalid(f"two votes for finding {vid!r}: an ambiguous vote "
                           "is no vote")
        if not isinstance(vote.get("keep"), bool):
            return invalid(f"vote for {vid!r} carries no boolean 'keep'")
        reason = vote.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return invalid(f"vote for {vid!r} carries no reason")
        rerate = vote.get("rerate")
        if rerate is not None:
            # F-103: a re-rate rides a keep for a blocking/major finding
            # and only ever goes DOWN. Anything else — a rerate on a
            # drop vote, on a lesser finding (which has no lower
            # severity to be voted to), or any value but the two legal
            # targets — is a protocol violation and voids the whole
            # vote, like every shape violation here: the finding then
            # survives.
            if not vote["keep"]:
                return invalid(
                    f"vote for {vid!r} carries a rerate on a drop "
                    "vote: a re-rate keeps the finding")
            target = by_id[vid]
            if target.severity not in _ROUND_FAILING_SEVERITIES:
                return invalid(
                    f"vote for {vid!r} carries a rerate on a "
                    f"{target.severity!r} finding: only a blocking or "
                    "major finding can be re-rated")
            if rerate not in ("minor", "note"):
                return invalid(
                    f"vote for {vid!r} re-rates to {rerate!r}: a "
                    "verifier may only re-rate down to minor or note "
                    "(re-rating up is never the verifier's)")
        if vote["keep"]:
            tag = vote.get("tag")
            if tag not in VALID_TAGS:
                return invalid(
                    f"vote for {vid!r} keeps without a valid tag "
                    f"({VALID_TAGS}): {tag!r}"
                )
        votes[vid] = vote

    kept: list[L2Finding] = []
    dropped: list[dict] = []
    for finding in findings:
        if not isinstance(finding, L2Finding):
            continue
        vote = votes.get(finding.id)
        if vote is None:
            # Nobody voted on it: kept, and untagged by the vote (the
            # default tag comes from severity at vote-application time).
            kept.append(replace(finding))
        elif vote["keep"]:
            rerate = vote.get("rerate")
            if rerate is not None and not _quotes_scenario(
                    vote["reason"], finding.text):
                # F-103: a re-rate reason that quotes no scenario from
                # the finding names no scenario — the vote counts as a
                # plain keep (the safer direction: the severity stands).
                # The refusal is named on the finding, so the audit
                # shows a re-rate was attempted and why it did not
                # count.
                kept.append(
                    replace(
                        finding,
                        verifier_reason=(
                            f"{vote['reason']} | rerate to {rerate} "
                            "refused: the reason quotes no scenario "
                            "from the finding"),
                        tag=vote["tag"],
                    )
                )
            else:
                kept.append(
                    replace(
                        finding,
                        verifier_reason=vote["reason"],
                        tag=vote["tag"],
                        rerate=rerate,
                    )
                )
        else:
            dropped.append(
                {"finding": dict(finding.__dict__), "reason": vote["reason"]}
            )
    return VerifierOutcome(kept=kept, dropped=dropped, error=None)


def _default_tag(severity: str | None) -> str:
    """The tag an unvoted survivor gets: severity's own bucket."""
    return "important" if severity in ("blocking", "major") else "nit"


def _unanimous(finding: L2Finding, reviewers: int) -> bool:
    """Whether every reviewer of the fan-out reported this blocking or
    major finding (review finding 2's unanimous rule)."""
    if reviewers < 1:
        return False
    heavy = finding.severity in ("blocking", "major")
    reported = set(finding.reported_by or [])
    return heavy and reported == set(range(1, reviewers + 1))


def apply_vote(
    report: L2Report,
    outcome: VerifierOutcome,
    reviewers: int = 1,
) -> L2Report:
    """Apply the verifier's vote: rank, tag and budget the survivors (F-38).

    The mechanical rules, enforced here rather than trusted from the
    model:

    * A ``blocking`` finding is always tagged ``important``. A blocking
      finding is the one thing that fails the round; tagging it
      ``pre-existing`` ("not the author's fault") while it blocks the
      author's PR is a contradiction — if it truly predates the diff and
      should not block, the verifier's tool is the DROP, with a reason,
      not a re-tag. Every other severity keeps the verifier's tag.
    * **The unanimous rule** (review finding 2): a ``blocking`` or
      ``major`` finding that EVERY reviewer of the fan-out reported cannot
      be dropped by the one verifier — independent agreement is stronger
      evidence than one voter's objection. The drop is refused: the
      finding survives tagged ``important`` and the ledger records the
      attempt as ``override_refused: <the verifier's reason>`` (the reason
      is kept — a refused drop with no why is a hole in the audit). A
      finding fewer than all reviewers reported keeps the vote's full
      semantics, drop and all.
    * **A re-rate never touches a unanimous finding or a sibling
      (F-103).** The fold (:func:`combine_finding_votes`) lets a
      re-rate through only when BOTH sessions voted the same target;
      here two refusals run first: a sibling (the PARENT's ruling —
      :func:`mark_siblings` re-stamped the vote's survivors above this
      call, so the check lives here) and a finding every reviewer
      reported. Either keeps the severity, the refusal recorded in the
      report's ``rerated`` ledger (``refused: "sibling" |
      "unanimous"``) with both sessions' reasons and named on the
      finding. An agreed re-rate on anything else is APPLIED — the
      severity is replaced before the ranking and the verdict, so a
      finding re-rated to ``minor``/``note`` stops failing the round in
      this pass and rides the PR body and the F-82 draft as the minor
      it now is — and lands in the ``rerated`` ledger with both
      reasons. The ledger, like ``verifier_dropped``, reaches the
      attempt record and the stored report, never the PR body.
    * Survivors are ranked by severity first (the Anthropic record's
      "sorted by severity"), then by tag (important, nit, pre-existing),
      then by union order.
    * REVIEW.md's nit budget: at most :data:`NIT_BUDGET` findings of
      severity ``minor`` or ``note`` survive; the rest move to
      ``verifier_dropped`` with reason ``nit_budget``. ``blocking`` and
      ``major`` are never capped.
    * The verdict is recomputed over what survived the vote: a declared
      fail stands, and so does any surviving blocking or major finding
      (F-41 AC-6) — the reverse (a declared pass whose only blocking
      finding the verifier dropped) is the pass the reviewers actually
      declared.

    Args:
        report: The union report (:func:`merge_reviews` output).
        outcome: The parsed vote (:func:`parse_verifier_vote` output).
        reviewers: How many reviewer sessions the fan-out ran (the
            unanimous rule needs N; default 1 — with one reviewer,
            every finding is by definition unanimous).

    Returns:
        The post-vote :class:`L2Report` — ranked survivors in ``findings``,
        the verifier's and the budget's drops in ``verifier_dropped``.
    """
    kept = list(outcome.kept)
    drops: list[dict] = []
    unanimous_pool = {
        finding.id: finding for finding in report.findings
        if isinstance(finding, L2Finding) and _unanimous(finding, reviewers)
    }
    for entry in outcome.dropped:
        # the vote record's finding id is schema-required; ``or {}``
        # guards a malformed entry the same way as before (F-51/A-7 cast)
        finding = unanimous_pool.get(cast(str, (entry.get("finding") or {}).get("id")))
        if finding is None:
            drops.append(entry)
            continue
        kept.append(replace(
            finding,
            tag="important",
            verifier_reason=(
                "vote to drop refused (every reviewer reported it): "
                f"{entry.get('reason')}"
            ),
        ))
        drops.append({
            **entry,
            "reason": f"override_refused: {entry.get('reason')}",
        })

    # F-103: the re-rate ledger, over what the fold AGREED on — a
    # re-rate reaches this function only through the fold's two-vote
    # rule, so one session's vote never moves a severity here. The
    # refusals run first: a sibling's severity is untouched (the
    # PARENT's ruling — mark_siblings re-stamped the vote's survivors
    # above this call, which is why the refusal lives here and not in
    # the fold), then the unanimous rule. The application replaces the
    # severity BEFORE the ranking and the verdict below, so a
    # re-rated-down finding stops failing the round in the same pass.
    # A refused re-rate keeps the severity and is named on the finding
    # and in the ledger, with both sessions' reasons, exactly like a
    # refused drop.
    rerates: list = []
    voted: list = []
    for finding in kept:
        if isinstance(finding, L2Finding) and finding.rerate:
            target = finding.rerate
            reasons = list(finding.rerate_reasons)
            if finding.sibling:
                rerates.append(_rerate_entry(finding, target, reasons,
                                             refused="sibling"))
                voted.append(replace(
                    finding,
                    rerate=None,
                    rerate_reasons=[],
                    verifier_reason=(
                        f"{finding.verifier_reason} | rerate to {target} "
                        "refused (a sibling's severity is untouched)"),
                ))
                continue
            if _unanimous(finding, reviewers):
                rerates.append(_rerate_entry(finding, target, reasons,
                                             refused="unanimous"))
                voted.append(replace(
                    finding,
                    rerate=None,
                    rerate_reasons=[],
                    verifier_reason=(
                        f"{finding.verifier_reason} | rerate to {target} "
                        "refused (every reviewer reported it)"),
                ))
                continue
            rerates.append(_rerate_entry(finding, target, reasons))
            voted.append(replace(finding, severity=target,
                                 rerate=None, rerate_reasons=[]))
            continue
        voted.append(finding)
    kept = voted

    decorated: list[tuple] = []
    for index, finding in enumerate(kept):
        if not isinstance(finding, L2Finding):
            decorated.append((0, 0, index, finding))
            continue
        tag = finding.tag or _default_tag(finding.severity)
        if finding.severity == "blocking" and not finding.sibling:
            # (F-94: a sibling blocks nothing, so the verifier's
            # pre-existing tag on it stands.)
            tag = "important"
        decorated.append((
            _SEVERITY_RANK.get(cast(str, finding.severity), 99),
            _TAG_RANK.get(tag, 99),
            index,
            replace(finding, tag=tag),
        ))
    decorated.sort(key=lambda entry: entry[:3])
    ranked = [entry[3] for entry in decorated]

    survivors: list = []
    nits = 0
    for finding in ranked:
        if (
            isinstance(finding, L2Finding)
            and finding.severity in ("minor", "note")
            and not finding.sibling
        ):
            # F-94: siblings are not nits of this diff — they never count
            # against (or get cut by) its budget; they ride the follow-up.
            nits += 1
            if nits > NIT_BUDGET:
                drops.append(
                    {"finding": dict(finding.__dict__), "reason": "nit_budget"}
                )
                continue
        survivors.append(finding)

    # F-41 AC-6: a surviving major fails the round exactly as a blocking
    # one does — a declared pass overrides neither.
    heavy = any(_fails_round(f) for f in survivors)
    verdict = (
        "fail"
        if report.parse_error is not None or report.declared == "fail" or heavy
        else "pass"
    )
    return L2Report(
        verdict=verdict,
        findings=survivors,
        declared=report.declared,
        parse_error=report.parse_error,
        verifier_dropped=drops,
        verifier_error=outcome.error,
        rerated=rerates,
        checklist=dict(report.checklist),
        checklist_records=list(report.checklist_records),
    )


def final_review_verdict(report: L2Report) -> L2Report:
    """The final full review's failure rule (F-41 AC-2): only a
    surviving ``blocking`` or ``major`` finding fails it.

    The final review runs once the fix rounds have converged, over the
    complete diff with nothing out of scope (AC-2), so its verdict is
    about the findings alone: ``minor`` and ``note`` findings never fail
    it — they reach the PR body within the nit budget — and neither does
    a declared ``fail`` with nothing heavier standing. A parse error
    still fails it (a review that cannot speak the verdict protocol has
    not reviewed anything), and a surviving blocking or major does
    whatever the declared verdict says (AC-6, applied upstream by
    :func:`apply_convergence`; this function never softens it).

    Args:
        report: The converged final-review report (apply_convergence
            output in full-diff mode, after the verifier vote).

    Returns:
        The report with the final review's own verdict — the input
        unchanged when the verdict already agrees.
    """
    heavy = any(_fails_round(f) for f in report.findings)
    fail = report.parse_error is not None or heavy
    if fail == (report.verdict == "fail"):
        return report
    if fail:
        return replace(report, verdict="fail")
    # A declared fail with nothing heavier than nits: the round passes,
    # and no stop may fire on the strength of the verdict it overturned.
    return replace(report, verdict="pass", no_progress=False, no_progress_reason=None)


def settle_review_verdict(
    union: L2Report,
    prior: dict[str, str | None],
    delta_files: set[str] | frozenset[str] | None,
    *,
    delta_mode: bool,
    vote: VerifierOutcome | None = None,
    reviewers: int = 1,
    final: bool = False,
    outside_diff: "Callable[[str | None], bool] | None" = None,
) -> L2Report:
    """The post-review verdict chain, as ONE function (F-48, review M-3):
    the fan-out's union, the verifier's vote when one ran, F-23
    convergence, and — for the final full review — F-41's failure rule.

    Both the orchestrator's review sites (the per-round review and the
    final review) and the seeded eval's ``run_l2_review`` render their
    verdict through this function, so there are not two copies of the
    chain for eval and production to drift apart on. The callers keep
    everything around the chain — running the seats, the budget checks,
    the quota aborts — because those differ by caller; what must not
    differ is the arithmetic that turns reviews plus vote into a
    verdict.

    Args:
        union: The merged reviewer verdicts (:func:`merge_reviews`
            output) — or a single parsed verdict in a one-reviewer
            pipeline, which is the same shape.
        prior: F-23 convergence state — keys raised in earlier rounds,
            -> their raise sha or None (empty for a single-round review,
            which is the first-round mode with no history).
        delta_files: Paths the delta changed since the last review;
            ``None`` means "no delta to name" and is normalised to the
            empty set, exactly as the orchestrator's first-round call
            does.
        delta_mode: Whether an earlier review in this run exists (the
            per-round site passes ``delta is not None``).
        vote: The parsed verifier vote, when a verifier session ran
            (callers skip the verifier when the union has no findings or
            failed to parse); ``None`` applies no vote, leaving the
            union as convergence's input.
        reviewers: The fan-out width (the unanimous rule's N).
        final: True only for F-41's final full review, which wraps
            convergence in :func:`final_review_verdict`.
        outside_diff: F-94 — the parent's sibling rule for THIS diff
            (:meth:`factory.siblings.DiffFiles.is_sibling`): the union
            and the vote's survivors are marked by it FIRST
            (:func:`mark_siblings`), so the vote, convergence and the
            final rule all see which findings cannot block. ``None``
            marks nothing — every finding keeps the pre-F-94 rules
            (fail-closed: no diff known, nothing is outside it).

    Returns:
        The settled :class:`L2Report` — the verdict the round (or the
        eval's diff) is scored on.
    """
    report = union
    if outside_diff is not None:
        report = mark_siblings(report, outside_diff)
        if vote is not None:
            marked = {f.id: f for f in report.findings
                      if isinstance(f, L2Finding)}
            vote = vote._replace(kept=[
                replace(f, sibling=marked[f.id].sibling)
                if isinstance(f, L2Finding) and f.id in marked else f
                for f in vote.kept
            ])
    if vote is not None:
        report = apply_vote(report, vote, reviewers=reviewers)
    report = apply_convergence(
        report,
        prior,
        delta_files if delta_files is not None else frozenset(),
        delta_mode=delta_mode,
    )
    if final:
        report = final_review_verdict(report)
    return report
