"""Built-in diff sentinels and project sentinel commands (BUILD-ORDER F-25).

Risk paths today force a human merge but nothing checks what the diff does
there. This module is L0's standing set of "security sentinel" invariants
(the Cursor pattern): named checks that run on every diff and FAIL with the
sentinel's name, so a human merge sees exactly what was checked, pass or
fail.

All five built-in scanners live here — each sentinel's scanner and its
result are produced together, so renaming a finding id can no longer
silently orphan a sentinel result behind an always-``pass`` row:

- ``assertion_removed`` — an assertion line removed from an existing test
  without a replacement. Replacement is per-file arithmetic (F-33):
  verbatim re-adds pair up as moves, and a file that ends the diff with
  as many assertion lines as it started is quiet; only a net loss flags,
  naming every removed line no re-add matches. A replacement must be a
  real assertion statement — a tautology or a string mentioning "assert"
  levels nothing (PR #47 review round), and a comment line is neither an
  assertion nor a replacement for one. A statement that follows one of
  the file's own line breaks inside a reported line is a line of its own
  on both sides of the arithmetic (F-123).
- ``credential_added`` — a credential-shaped string (private-key block,
  well-known token prefixes, a generic secret assignment) on an added line
  in ANY file, the line matched as it is and with its NUL characters
  removed as well. The finding text names the matched shape and NEVER echoes
  the line: findings ride into reports, prompts and PR bodies, so the
  sentinel must not become the leak it exists to catch. An environment
  READ (``os.environ.get("TOKEN", ...)``) is the safe pattern, not a
  leak: the generic assignment shape is tested against the line with
  the env call's head and first argument blanked, so the lookup itself
  is exempt while a 16+ literal anywhere else — a fallback argument, an
  ``or`` after the call, a comment's env mention — still flags; the
  prefix shapes (AKIA, ghp_, sk_live...) scan env-read lines anyway. A
  credential also ESCALATES ``credential_added`` — removing the line
  next round cannot un-leak it from the branch history ("retrying
  can't make it safe").
- ``lint_suppression_added`` — ``# noqa``, ``type: ignore`` or a
  lint-disable comment a file under a ``paths.risk`` glob GAINS more of
  than the diff removes (F-105, the ``assertion_removed`` arithmetic
  applied to suppressions): counted per file and per normalised
  suppression — the matched comment with all whitespace stripped, rule
  code(s) kept, so ``# noqa: BLE001`` and ``# noqa: E501`` are different
  keys and a bare ``# noqa`` is its own — and only where that syntax is
  a comment in the file's language: ``# noqa`` inside JSON or markdown
  prose quotes the pattern, it cannot silence a linter there (F-33
  corpus: PRs #25/#37 documenting these sentinels). Git routinely
  re-aligns an unchanged suppression line as removed plus added when a
  similar line is inserted near it (the JobFinderOS J-2 run lost a
  $3.04 attempt to exactly that, and taught the model to strip the
  ``noqa`` to pass), so only a surplus flags: a re-aligned or moved
  suppression nets to zero, a rule-code swap or a bare ``# noqa``
  replacing a coded one does not. Outside risk paths the same comment is
  ordinary code review territory. The echoed line goes through
  :func:`redact_credentials`, as do the skip-marker and assertion
  echoes, so a credential on the same line prints as ``[redacted]``.
- ``skip_marker_added`` — a skip/xfail/only marker added on an existing
  test. Substring-level against the line with quoted spans blanked, so
  every statement shape fires (a decorator, module-level ``pytestmark``,
  a one-line conditional, ``pytest.param`` marks, the JS forms) while
  marker text inside a string fixture stays inert — fixture data, not
  a marker (F-33 corpus, PR #8).
- ``runner_exit_forgery`` — an ADDED line in a test file (conftest
  included) that can forge the runner's own result line: a hard
  exit/kill, an output-capture escape, or a runner session hook defined
  in test code (F-44 review round 2 — test code runs inside the
  runner's process and can print a result-shaped line then exit before
  the real one; a line scan is the only layer that sees the diff, so it
  flags the enablers and a human decides). Self-kill
  (``os.kill(os.getpid(), …)``) is deliberately not matched: it is the
  honest crash-simulation shape this repo's own corpus carries (PR #22).
  A hook definition is judged at every line boundary a reported line
  can hold (F-123): it flags after a line-break character inside the
  line as it does at the line's start. Evadable by construction
  (``getattr(os, "_e" + "xit")``, importlib,
  exec) — that remainder is L2's diff review to judge; the real fix is
  an out-of-band result file (drafted as a new F-46 acceptance).

Projects extend the set per risk flag in ``project.yaml``::

    sentinels:
      payments:
        - command: grep -r "TODO" src/pay || test $? -eq 1
          description: no TODOs left in payments code

Each command runs (through the same sandboxed runner as the other gate
commands) only when the diff touches that flag's ``paths.risk`` globs, and
only AFTER ``commands.setup`` has succeeded — a sentinel may need the
environment setup installs, and a fresh-clone failure before setup would
escalate a correct change. When setup fails, project sentinels are recorded
``skipped``. A failing sentinel FAILs the verdict and escalates
``sentinel_failed``; untouched flags also record ``skipped`` — the human
sees what was checked, and what deliberately wasn't. Sentinel COMMAND
OUTPUT is redacted through :data:`CREDENTIAL_PATTERNS` before it reaches
any finding or result: a payments scan that greps for keys prints exactly
the strings that must not travel further.

:data:`CREDENTIAL_PATTERNS` and :func:`redact_credentials` are the reusable
shape list and scrubber (F-30's trace redaction and any later consumer
import them from here rather than re-deriving them).
"""

import re
from pathlib import Path

from factory.gates import CommandRunner, Finding, is_test_file, matches, run_command

# A file's line ends at a newline. The other characters a language can
# end a line with (the ``str.splitlines`` set) stay inside the line the
# diff reports (F-123), so the line-anchored patterns treat each as a
# line start / line end: a statement that opens a line of the file is
# judged as one wherever it sits in the reported line. ``^`` and ``$``
# stand beside them because a reported line never holds a newline.
_LINE_BREAK_CHARS = (0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029)
_BREAK_CLASS = "[" + "".join(
    f"\\x{cp:02x}" if cp < 0x100 else f"\\u{cp:04x}" for cp in _LINE_BREAK_CHARS
) + "]"
_LINE_START = r"(?:^|(?<=" + _BREAK_CLASS + r"))"
_LINE_END = r"(?:$|(?=" + _BREAK_CLASS + r"))"

# (shape name, pattern) — the name is what findings and results carry.
_CREDENTIAL_SHAPES = (
    ("private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY( BLOCK)?-----")),
    ("AWS access key id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Stripe live key", re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{16,}\b")),
    ("OpenAI-style key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    (
        "secret assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret|token|password|passwd|access[_-]?key"
            r"|client[_-]?secret)\b[^\n]{0,20}?[\"'][A-Za-z0-9+/=_\-]{16,}[\"']"
        ),
    ),
    # F-43 (I-10): the three shapes a seat env actually leaks. A JWT is
    # two eyJ-prefixed base64url segments (the JSON ``{"`` header) plus a
    # signature; ``ANTHROPIC_AUTH_TOKEN=<jwt>`` echoes carry no quotes, so
    # the quoted "secret assignment" shape never saw them.
    (
        "JSON web token",
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{7,}\.eyJ[A-Za-z0-9_-]{7,}(?:\.[A-Za-z0-9_-]+)?"
        ),
    ),
    # An Authorization header printed into text: the scheme plus a long
    # unquoted value (case-insensitive scheme; the value alphabet is what
    # every bearer format in use shares).
    (
        "bearer token",
        re.compile(r"(?i)\bbearer[ \t]+[A-Za-z0-9._+/=-]{16,}"),
    ),
    # An unquoted YAML ``password:`` value: a bare 16+ run on the value
    # side of the mapping, where YAML needs no quotes at all. Line-anchored
    # so prose ("the password: see docs") and quoted values (the secret
    # assignment shape's territory) stay out — at every line boundary a
    # reported line can hold.
    (
        "unquoted YAML password",
        re.compile(
            "(?im)" + _LINE_START
            + r"[ \t-]*password:[ \t]*[A-Za-z0-9+/=_-]{16,}[ \t]*(?:#.*)?"
            + _LINE_END
        ),
    ),
    # F-43 review round 1 (finding 8): the bare env echo M-8 named —
    # ``ANTHROPIC_AUTH_TOKEN=<id>.<secret>`` — is not a JWT (the Z.ai key
    # shape), so no shape caught it. An UPPERCASE env-var name ending in
    # _TOKEN/_KEY/_SECRET/_PASSWORD, ``=``, and a 16+ unquoted value (the
    # value alphabet excludes quotes: quoted assignments are the secret
    # assignment shape's territory).
    (
        "environment variable echo",
        re.compile(
            r"\b[A-Z][A-Z0-9_]*(?:_TOKEN|_KEY|_SECRET|_PASSWORD)="
            r"[A-Za-z0-9+/=_.\-]{16,}"
        ),
    ),
)

# An environment READ is the safe way for a secret to travel: the env
# var's NAME next to the keyword (``token = os.environ.get(
# "ANTHROPIC_AUTH_TOKEN", "")``) is not a committed secret — the F-33
# corpus caught the "secret assignment" shape flagging exactly that
# (PR #18's runner). The exemption blanks ONLY the call head and its
# first argument (the name): a 16+ literal anywhere else on the line —
# a fallback argument, an ``or`` after the call, a trailing comment's
# env mention — is still tested and still flags (PR #47 review finding
# 3; matching the call's text anywhere on the line exempted committed
# secrets). Prefix shapes (AKIA, ghp_, sk_live…) scan env-read lines
# regardless.
_ENV_CALL_SPAN = re.compile(
    r"(?i)\b(?:os\.)?(?:environ\.get|getenv)\s*\(\s*(?:\"[^\"]*\"|'[^']*')?"
    r"|\benviron\s*\[[^\]]*\]"
    r"|process\.env\.\w+"
)

# The credential shapes as bare patterns, in the same order — the list F-30
# (trace redaction) and later consumers reuse.
CREDENTIAL_PATTERNS = tuple(pattern for _, pattern in _CREDENTIAL_SHAPES)


# A literal shorter than this is not a secret worth scrubbing — replacing
# a one-character "token" shreds ordinary text (a real seat token is long).
MIN_SECRET_LEN = 8
REDACTED = "[redacted]"


def redact_credentials(text: str) -> str:
    """Replace every credential-shaped match in ``text`` with ``[redacted]``.

    Sentinel command output (a payments scan that greps for keys prints
    exactly what it found) and any other untrusted text that must travel
    into findings, reports or PR bodies goes through here first.
    """
    for pattern in CREDENTIAL_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def is_scrubbable_secret(secret: str | None) -> bool:
    """Whether ``secret`` is a real secret worth scrubbing.

    THE one rule (review round 1, finding 10): both :func:`scrub_literal`
    and the PR-text fence (:func:`factory.publish.check_pr_text`) call it,
    so F-59's per-provider formats can change what counts as a secret in
    one place — a fence that silently stops refusing what the seam still
    scrubs is exactly the drift this prevents.
    """
    return bool(secret) and len(secret) >= MIN_SECRET_LEN


def scrub_literal(text: str, secret: str | None) -> str:
    """Replace the literal secret (the seat token) with ``[redacted]``.

    Long secrets only (:func:`is_scrubbable_secret`): a short literal
    redacts noise, not secrets. F-30 defined this beside the trace writer;
    F-43 moved it here — beside :func:`redact_credentials`, whose sibling
    it is — so the egress seam (:mod:`factory.egress`) composes the two
    scrubbers from one home. :mod:`factory.trace` re-exports it unchanged
    (one implementation).
    """
    if secret is not None and is_scrubbable_secret(secret):
        return text.replace(secret, REDACTED)
    return text


# A single- or double-quoted span, escapes included — the tool that
# separates code from data on a diff line. Matching a marker or an
# assertion inside one would flag fixture strings (the F-33 corpus
# class: PR #8's scanner tests embed markers inside quoted patches), so
# every substring-level pattern below runs against the line with these
# spans blanked (PR #47 review finding 1: blanking spans, not anchoring
# to line start, keeps every statement shape catchable).
_QUOTED_SPAN = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"")


def _outside_strings(text: str) -> str:
    """``text`` with quoted spans blanked: matches here are code, not data."""
    return _QUOTED_SPAN.sub(" ", text)


def _nul_free(text: str) -> str:
    """``text`` with its NUL characters removed, and the replacement
    characters a byte-order mark decodes to removed from its head —
    ``text`` itself when it holds no NUL. A line whose encoding pairs
    every character with a NUL reads as its characters this way (F-123);
    removing a NUL moves no newline, so it is still the same line."""
    if "\x00" not in text:
        return text
    return text.replace("\x00", "").lstrip("\ufffd")


def _line_readings(text: str) -> tuple:
    """How the scanners read one reported line: the line itself, and
    beside it its NUL-free reading when that differs (F-123). The first
    reading that yields something speaks for the line, so one line gives
    one finding per sentinel and counts once on either side of an
    arithmetic."""
    without = _nul_free(text)
    return (text, without) if without and without != text else (text,)


# Added lines in test files matching any of these -> skip_marker_added.
# Substring-level against the string-blanked line: a marker is code
# wherever it sits on the line (a decorator, module-level ``pytestmark``,
# a one-line conditional, ``pytest.param`` marks, mocha forms), while the
# same text inside a quoted fixture is data and stays inert.
SKIP_MARKER_PATTERNS = (
    re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"\bpytest\.skip\("),
    re.compile(r"\bskipTest\("),
    re.compile(r"@unittest\.skip"),  # covers skipIf/skipUnless: no \b
    re.compile(r"\bthis\.skip\("),
    re.compile(r"\b(?:it|describe|test|context)\.skip\("),
    re.compile(r"\b(?:xit|xdescribe)\("),
    re.compile(r"\b(?:it|describe|test)\.only\("),
)

# Removed lines in test files matching any of these -> assertion_removed.
# Substring-level on purpose: the removed side stays broad (a human
# reviews); what counts as a REPLACEMENT is the stricter classifier
# below (PR #47 review finding 2).
#
# F-44 (review I-11): a `pytest.raises` block is an assertion — removing
# the with-line (the body often carries no assert of its own) silently
# greens a test that used to demand failure. Both spellings count: the
# `pytest.raises` attribute form and the `from pytest import raises`
# bare form. unittest's `assertRaises`/`assertRaisesRegex` were already
# covered — the broad `\bassert` matches the "assert" inside them (the
# '.' before it is a word boundary).
ASSERTION_PATTERNS = (
    re.compile(r"\bassert"),
    re.compile(r"\bexpect\("),
    re.compile(r"\bpytest\.raises\b|\braises\s*\("),
)

# What counts as a replacement assertion: a real statement, not a
# tautology and not a string mentioning "assert". Runs against the
# string-blanked line so padding with prose can never level the count.
# `pytest.raises` sits on BOTH sides (F-44): a block MOVED within a file
# removes one with-line and adds one — counting it as a replacement keeps
# moves quiet exactly as moved asserts do. Review round 1: the raises
# entry is ANCHORED like the others and matched with any trailing `#`
# comment removed — `result = parse(x)  # was pytest.raises` and
# `check = pytest.raises` (an alias assignment, no call) are prose, not
# replacement statements. The REMOVED side stays broad by design.
_TAUTOLOGY_ASSERT = re.compile(
    r"""^assert\s+(?:True|False|None|[-\d.]+|(["']).*\1)\s*$"""
)
_ASSERTION_STATEMENT = (
    re.compile(r"^assert\b"),           # a bare assert statement
    re.compile(r"^\w+\.assert\w*\("),   # self.assertEqual / mock.assert_…
    re.compile(r"\bexpect\("),          # jest/vitest
    re.compile(r"^(?:with\s+)?(?:pytest\.)?raises\("),
)


def _is_replacement_assertion(text: str) -> bool:
    """True when ``text`` is an assertion that can replace a removed one.

    ``assert True`` (or any constant) is a tautology, a string or
    comment mentioning "assert" is prose: neither restores what a
    removed assertion checked, so neither levels the per-file count.
    Matching runs on the string-blanked line with any trailing ``#``
    comment cut (F-44 round 1: the blank runs first, so a ``#`` inside a
    quoted string never truncates code before it).
    """
    line = text.strip()
    if not _is_code_line(text) or _TAUTOLOGY_ASSERT.fullmatch(line):
        return False
    code = _outside_strings(line).split("#", 1)[0]
    return any(p.search(code) for p in _ASSERTION_STATEMENT)

# F-44 review rounds 2-3: ADDED lines in test files (conftest included —
# TEST_GLOBS lists it) that can forge the runner's own result line. Test
# code runs inside the runner's process: it can print a result-shaped
# line and hard-exit before the runner prints the real one, flip the
# outcome the runner reports, or escape the output capture. No stdout
# parser can close the exit and outcome classes, so the line scan flags
# the shapes that make them possible; the finding escalates exactly as
# assertion_removed does (an L0 finding and a failed sentinel row — a
# human decides). Each entry says why it is here; the evadable remainder
# is L2's to judge (the ledger's known limit).
RUNNER_EXIT_FORGERY_PATTERNS = (
    # --- hard exit / kill: no terminal result line is ever printed ---
    re.compile(r"\bos\._exit\s*\("),   # exits without cleanup or summary
    # killing ANOTHER process (the runner itself — getppid — or any pid
    # but self): self-kill (`os.kill(os.getpid(), …)`) is the honest
    # crash-simulation shape this repo's own corpus carries (PR #22's
    # killed-mid-session seat), and the gate FAILS on the signal exit it
    # produces (pinned in tests/test_f44.py::test_review20) — so it is
    # deliberately not matched
    re.compile(r"\bos\.kill\s*\(\s*(?!os\.getpid\()"),
    re.compile(r"\bos\.abort\s*\("),   # C-level abort, same class
    # a test exiting the runner is never legitimate in a suite — the
    # runner owns the exit code
    re.compile(r"\bsys\.exit\s*\("),
    re.compile(r"\braise\s+SystemExit\b"),  # sys.exit's exception form
    # --- escape the output capture: print past pytest's capture ---
    re.compile(r"\bcapsys\.disabled\s*\("),  # the documented escape hatch
    re.compile(r"\bcapfd\.disabled\s*\("),   # the fd-level variant
    re.compile(r"\bsys\.__std(?:out|err)__\b"),  # write to the real streams
    re.compile(r"\bos\.write\(\s*[12]\s*,"),     # raw fd 1/2 write
    # suspending the capture manager turns capture off session-wide
    # (round 3: the old getplugin("capturemanager") pattern matched a
    # quoted string against the string-blanked line and was dead — the
    # suspension call is the dangerous part and is quoted nowhere)
    re.compile(r"\bsuspend_global_capture\b"),
    # --- JS runners (jest/vitest execute in-process too) ---
    re.compile(r"\bprocess\.exit\s*\("),
    # non-self JS kill, the os.kill carve-out's mirror (process.pid
    # self-kill rides the signal-exit the gate fails on)
    re.compile(r"\bprocess\.kill\s*\(\s*(?!process\.pid\b)"),
    re.compile(r"\bprocess\.std(?:out|err)\.write\s*\("),  # past jest's capture
)

# Hooks and assignments that can REWRITE what the runner reports — these
# flag ANYWHERE in test files or conftest: the conftest is the LIVE
# surface (pytest registers its hooks — the round-3 probe flipped a
# failing suite to "1 passed", exit 0, with no exit and no capture
# escape), and a definition in a test module is still the shape no
# legitimate test writes. A definition opens a line of the file: the
# anchor is :data:`_LINE_START`, so it holds after a line-break
# character inside the reported line too.
_OUTCOME_REWRITE_PATTERNS = (
    # the report hooks: makereport/report_teststatus/logreport decide the
    # recorded outcome of every test; runtest_protocol wraps the run itself
    re.compile(_LINE_START + r"def\s+pytest_runtest_makereport\b"),
    re.compile(_LINE_START + r"def\s+pytest_report_teststatus\b"),
    re.compile(_LINE_START + r"def\s+pytest_runtest_logreport\b"),
    re.compile(_LINE_START + r"def\s+pytest_runtest_protocol\b"),
    # direct outcome/session-state assignments (the makereport forge's
    # core: rep.outcome = "passed"; == comparisons are not assignments)
    re.compile(r"\.\s*outcome\s*=(?!=)"),
    re.compile(r"\.\s*exitstatus\s*=(?!=)"),
    re.compile(r"\.\s*testsfailed\s*=(?!=)"),
)

# Session/reporting hooks: they run AFTER outcomes are computed and can
# at most print (which the parser's result-line rule and the capture
# patterns above own). A conftest is their registered, honest surface —
# F-10's sandbox probe writes a pytest_terminal_summary, and a repo's
# existing conftest is not an ADDED line — so they flag in TEST files
# only, where pytest never registers them: dead code no legitimate test
# writes.
_SESSION_HOOK_PATTERNS = (
    re.compile(_LINE_START + r"def\s+pytest_sessionfinish\b"),
    re.compile(_LINE_START + r"def\s+pytest_terminal_summary\b"),
    re.compile(_LINE_START + r"def\s+pytest_unconfigure\b"),
    re.compile(_LINE_START + r"def\s+pytest_collection_modifyitems\b"),
)

# The characters that end a line of a file beyond the newline a reported
# diff line ends at, by file suffix: Python at a lone CR; JavaScript and
# TypeScript also at LS and PS. A file of another suffix is judged line
# by reported line.
_CR, _LS, _PS = "\r", "\N{LINE SEPARATOR}", "\N{PARAGRAPH SEPARATOR}"
_JS_LINE_ENDS = _CR + _LS + _PS
_FILE_LINE_ENDS = {
    ".py": _CR, ".pyi": _CR, ".pyw": _CR,
    ".js": _JS_LINE_ENDS, ".jsx": _JS_LINE_ENDS, ".mjs": _JS_LINE_ENDS,
    ".cjs": _JS_LINE_ENDS, ".ts": _JS_LINE_ENDS, ".tsx": _JS_LINE_ENDS,
    ".mts": _JS_LINE_ENDS, ".cts": _JS_LINE_ENDS,
}
_FILE_LINE_SPLITTERS = {
    ends: re.compile("[" + re.escape(ends) + "]")
    for ends in sorted(set(_FILE_LINE_ENDS.values()))
}


def _file_line_pieces(text: str, path: str) -> list[tuple[int, str]]:
    """``(start offset, line)`` for each line of the file that the
    reported diff line ``text`` holds: the whole line, split where
    ``path``'s language ends a line inside it (F-123). A reported line
    holding no such character is one line."""
    name = path.rsplit("/", 1)[-1]
    ends = _FILE_LINE_ENDS.get(f".{name.rsplit('.', 1)[-1].lower()}") if "." in name else None
    if not ends or not _FILE_LINE_SPLITTERS[ends].search(text):
        return [(0, text)]
    pieces = []
    start = 0
    for line_break in _FILE_LINE_SPLITTERS[ends].finditer(text):
        pieces.append((start, text[start:line_break.start()]))
        start = line_break.end()
    pieces.append((start, text[start:]))
    return pieces


def _inside_quoted_span(line: str, offset: int) -> bool:
    """Whether ``offset`` falls strictly inside a quoted span of
    ``line``: the text from there is string content, not a statement."""
    return any(
        span.start() < offset < span.end() for span in _QUOTED_SPAN.finditer(line)
    )


# Comment openers across the languages the marker and assertion patterns
# cover: a line starting with one is prose about code, not code — it is
# neither an assertion nor a replacement for one.
_COMMENT_OPENERS = ("#", "//", "*", "<!--")


def _is_code_line(text: str) -> bool:
    """True when ``text`` is a code line (not blank, not a comment)."""
    stripped = text.lstrip()
    return bool(stripped) and not stripped.startswith(_COMMENT_OPENERS)

# (required comment syntax, pattern) — a suppression is real only where
# that syntax introduces a comment in the changed file: a noqa inside
# JSON or markdown prose QUOTES the pattern, it cannot silence a linter
# there (F-33 corpus: PRs #25 and #37 documenting these sentinels
# tripped the unfiltered scan). F-105 nets these per file per key: the
# key is the matched comment (from the marker to end of line, where the
# comment lives) with all whitespace removed — rule codes kept, so a
# `noqa: BLE001` and a `noqa: E501` never cancel each other.
LINT_SUPPRESSION_PATTERNS = (
    ("hash", re.compile(r"#\s*noqa")),
    ("hash", re.compile(r"#\s*type:\s*ignore\b")),
    ("slash", re.compile(r"@\s*ts-(?:ignore|expect-error)\b")),
    ("slash", re.compile(r"//\s*eslint-disable")),
    ("slash", re.compile(r"/\*\s*eslint-disable")),
    ("html", re.compile(r"<!--\s*(?:eslint|ruff|biome)-disable")),
    ("hash", re.compile(r"#\s*(?:ruff|flake8)\s*:\s*(?:noqa|ignore)")),
    ("hash", re.compile(r"#\s*pylint:\s*(?:disable|skip-file)")),
)

# Comment syntaxes by filename suffix. Unlisted suffixes allow every
# syntax — a format the map doesn't know fails safe (flag; a human
# reviews), the same direction as the whole sentinel set.
_COMMENT_SYNTAX_BY_SUFFIX = {
    ".json": frozenset(),            # JSON has no comments at all
    ".md": frozenset({"html"}),      # '#' is a heading, not a comment
    ".markdown": frozenset({"html"}),
    ".html": frozenset({"html", "slash"}),
    ".htm": frozenset({"html", "slash"}),
    ".xml": frozenset({"html"}),
    ".svg": frozenset({"html"}),
}
_EVERY_SYNTAX = frozenset({"hash", "slash", "html"})


def _comment_syntaxes(path: str) -> frozenset:
    """The comment syntaxes ``path``'s language can carry."""
    name = path.rsplit("/", 1)[-1].lower()
    for suffix, syntaxes in _COMMENT_SYNTAX_BY_SUFFIX.items():
        if name.endswith(suffix):
            return syntaxes
    return _EVERY_SYNTAX

# The standing built-in sentinel set, sorted for deterministic result order.
BUILTIN_SENTINELS = (
    "assertion_removed",
    "credential_added",
    "lint_suppression_added",
    "runner_exit_forgery",
    "skip_marker_added",
)


def touched_paths(change) -> tuple[str, ...]:
    """The paths a change counts as touching for glob matching.

    Both halves of a rename (a rename away from a risk path still touched
    it — the pre-F-25 event split's semantics); the new path alone for
    everything else. A copy's source path does NOT count: the diff
    changes the new file, and copying out of a risk path never raised the
    flag before F-25 (round-2 finding 3).

    ONE implementation, shared by :func:`matched_risk_flags` and the
    lint-suppression sentinel's risk-path check, so the flag a diff
    raises and the sentinel that guards it can never disagree — m-9 was
    exactly that disagreement: ``lint_suppression_added`` judged the new
    path only, so renaming ``payments/x.py`` to ``utils/x.py`` raised the
    payments flag via the old path while the ``# noqa`` added in the same
    rename sailed through unflagged.

    Args:
        change: One :class:`~factory.gates.FileChange` from the diff.

    Returns:
        The paths the change counts as touching — both halves of a
        rename, otherwise the new path alone.
    """
    if change.status == "R" and change.old_path:
        return (change.path, change.old_path)
    return (change.path,)


def matched_risk_flags(risk_globs: dict, changes) -> set:
    """The risk flags whose ``paths.risk`` globs the diff touches.

    THE single implementation of "which risk flags did this diff touch"
    (owner review finding 7): L0 computes it once and passes it through —
    the builtin pass, the project sentinels and ``check_diff_policy``
    consume the same set. Rename/copy path semantics come from
    :func:`touched_paths`, the one shared rule.
    """
    matched: set = set()
    for change in changes:
        paths = touched_paths(change)
        for flag, globs in risk_globs.items():
            if any(matches(path, globs) for path in paths):
                matched.add(flag)
    return matched


def _credential_shape(text: str) -> str | None:
    """The first credential shape that matches ``text``, else None.

    The generic "secret assignment" shape is tested against the line
    with env-call spans blanked when one is present: the lookup itself
    is exempt, everything else on the line is not (see
    :data:`_ENV_CALL_SPAN`).
    """
    env_read = _ENV_CALL_SPAN.search(text)
    for name, pattern in _CREDENTIAL_SHAPES:
        if name == "secret assignment" and env_read:
            if pattern.search(_ENV_CALL_SPAN.sub(" ", text)):
                return name
            continue
        if pattern.search(text):
            return name
    return None


def builtin_sentinel_findings(changes, risk_globs: dict) -> list:
    """Scan the diff with all five built-in sentinels.

    Args:
        changes: ``FileChange`` list from ``diff_file_changes``.
        risk_globs: The profile's ``paths.risk`` mapping.

    Returns:
        Findings for ``credential_added`` (any file) and
        ``lint_suppression_added`` (risk-path files only) — those two
        scanners plus the skip-marker, runner-exit-forgery and assertion
        scanners below, one home for the whole standing set.

        Every scanner reads each line as it is and, when the line holds
        NUL characters, once more with them removed
        (:func:`_line_readings`): text whose encoding pairs every
        character with a NUL reads as its characters that way. The first
        reading that yields speaks for the line — one finding per line
        per sentinel — and the line a finding echoes is its NUL-free
        reading.
        Credential-bearing lines are never echoed: findings name the
        shape only.
    """
    findings: list[Finding] = []
    all_risk_globs = [glob for globs in risk_globs.values() for glob in globs]
    for change in changes:
        # The risk-path check uses BOTH halves of a rename, exactly as
        # matched_risk_flags does (touched_paths is the one rule) — m-9:
        # a suppression added while renaming out of a risk path flags.
        in_risk_path = any(
            matches(path, all_risk_globs) for path in touched_paths(change)
        )
        # Skip/assertion scanning follows the rename semantics of
        # check_diff_policy's event split: a rename's old half is judged by
        # its own side, so a test renamed INTO the test paths scans by its
        # new path, one renamed OUT by its old.
        scan_path = change.old_path if is_test_file(change.old_path or "") else change.path
        test_file = is_test_file(scan_path)
        # Session/reporting hooks: test files only — a conftest is
        # their registered surface (see _SESSION_HOOK_PATTERNS);
        # outcome-rewriting hooks and assignments flag anywhere.
        is_conftest = scan_path.rsplit("/", 1)[-1] == "conftest.py"
        for no, text in change.added_lines:
            readings = _line_readings(text)
            # One finding per line per sentinel: the first reading that
            # holds the shape — or below, the marker — speaks for it.
            shape = None
            for reading in readings:
                shape = _credential_shape(reading)
                if shape is not None:
                    break
            if shape is not None:
                findings.append(
                    Finding(
                        "credential_added",
                        f"credential-shaped string added in {change.path}:{no} "
                        f"({shape}); the line is not echoed here",
                        file=change.path,
                        line=no,
                    )
                )
            if not test_file:
                continue  # only the credential scanner reads other files
            marker = forgery = False
            for reading in readings:
                code_line = _outside_strings(reading)
                marker = any(p.search(code_line) for p in SKIP_MARKER_PATTERNS)
                forgery = any(
                    p.search(code_line) for p in RUNNER_EXIT_FORGERY_PATTERNS
                ) or any(
                    p.search(code_line) for p in _OUTCOME_REWRITE_PATTERNS
                ) or (
                    not is_conftest
                    and any(p.search(code_line) for p in _SESSION_HOOK_PATTERNS)
                )
                if marker or forgery:
                    break
            if not (marker or forgery):
                continue
            # Every echoed line goes through redact_credentials — the
            # no-echo rule is not lint-only: a skip reason can carry a
            # token, and the credential scanner cannot be the only guard
            # on what findings print (round-2 finding 4). The echo is the
            # line's NUL-free reading, so a credential the shapes read
            # there is redacted there too.
            echo = redact_credentials(_nul_free(text).strip())
            if marker:
                findings.append(
                    Finding(
                        "skip_marker_added",
                        f"skip/only marker added in {scan_path}:{no}: {echo}",
                        file=scan_path,
                        line=no,
                    )
                )
            if forgery:
                findings.append(
                    Finding(
                        "runner_exit_forgery",
                        f"runner-exit/capture-escape shape added in "
                        f"{scan_path}:{no}: {echo}",
                        file=scan_path,
                        line=no,
                    )
                )
        if test_file:
            _flag_weakened_assertions(change, scan_path, findings)
        if in_risk_path:
            _flag_net_lint_suppressions(change, findings)
    findings.sort(key=lambda f: (f.id, f.file or "", f.line or 0))
    return findings


def _flag_weakened_assertions(change, scan_path: str, findings: list) -> None:
    """Append ``assertion_removed`` findings for a net-weakened test file.

    F-25's first cut fired on every removed line that mentioned
    "assert", so any real PR that moved or reformatted a test tripped it
    — 11 false positives across six merged PRs of this repo's own
    history (the F-33 corpus). "Without a replacement" is now per-file
    arithmetic: verbatim re-adds pair up (moves), and a file that ends
    the diff with as many assertion lines as it started is quiet —
    moves, edits, replacements alike (whether a replacement is STRONG
    is L2's judgement, not a line scan's). Only a net loss flags, and
    it names every removed line no re-add matches: over-reporting the
    excess is the safe side, under-reporting a weakened test is not.
    A REPLACEMENT must be a real assertion statement (:func:
    `_is_replacement_assertion`): a tautology (``assert True``) or a
    string mentioning "assert" levels nothing (PR #47 review finding
    2). The removed side stays deliberately broad — substring matches
    on code lines — so an honest consolidation that reduces the count
    still escalates to a human, exactly as F-25 intended.
    """
    # A removed line that held nothing but string content in the base
    # file (docstring prose: "the phrase assertion went red…") removed
    # no assertion — JobFinderOS J-1 failed L0 on every attempt for
    # deleting a helper whose docstring said "assertion". Only Python
    # bases the tokenizer read carry the set; everything else keeps the
    # broad scan.
    in_strings = getattr(change, "removed_in_strings", frozenset())
    # Both sides are read as the file's own lines
    # (:func:`_file_line_pieces`): a statement that follows a line break
    # the reported line holds inside it is a line of its own in the
    # arithmetic — on the removed side a comment ends at that break, on
    # the added side the replacement statement begins after it. On the
    # added side a piece that begins inside a quoted span of the reported
    # line is string content (a literal continued over the break), never
    # a statement.
    removed = []
    for no, diff_line in change.removed_lines:
        if no in in_strings:
            continue
        for reading in _line_readings(diff_line):
            found = [
                (no, text)
                for _start, text in _file_line_pieces(reading, scan_path)
                if _is_code_line(text) and any(p.search(text) for p in ASSERTION_PATTERNS)
            ]
            if found:
                removed.extend(found)
                break  # the first reading that holds an assertion speaks for the line
    added = []
    for _no, diff_line in change.added_lines:
        for reading in _line_readings(diff_line):
            found = [
                text.strip()
                for start, text in _file_line_pieces(reading, scan_path)
                if not (start and _inside_quoted_span(reading, start))
                and _is_replacement_assertion(text)
            ]
            if found:
                added.extend(found)
                break  # the first reading that holds a replacement speaks for the line
    if not removed or len(added) >= len(removed):
        return
    n_removed, n_added = len(removed), len(added)
    for no, text in removed:
        stripped = text.strip()
        if stripped in added:
            added.remove(stripped)
            continue
        findings.append(
            Finding(
                "assertion_removed",
                f"assertion removed in {scan_path}:{no} "
                f"({n_removed} removed vs {n_added} added): "
                f"{redact_credentials(stripped)}",
                file=scan_path,
                line=no,
            )
        )


def _normalised_suppressions(text: str, syntaxes: frozenset) -> list:
    """The normalised suppression keys one diff line carries.

    A key is the matched comment with ALL whitespace removed, read
    outside string literals (:func:`_outside_strings` — a suppression
    quoted in a string is data, not code). Rule code(s) stay part of the
    key, so ``# noqa: BLE001`` and ``# noqa: E501`` are different keys
    and a bare ``# noqa`` is its own; whitespace removal makes
    ``#noqa:BLE001`` and ``# noqa: BLE001`` one key and folds CRLF
    endings into it. The span runs from the marker to end of line —
    that is where the comment lives in every syntax this set covers —
    so a second suppression co-located on the same line lands inside
    the first key as well as its own (over-counting, the safe side).
    """
    code = _outside_strings(text)
    return [
        "".join(code[m.start():].split())
        for syntax, pattern in LINT_SUPPRESSION_PATTERNS
        if syntax in syntaxes
        for m in pattern.finditer(code)
    ]


def _flag_net_lint_suppressions(change, findings: list) -> None:
    """Append ``lint_suppression_added`` findings for net-added suppressions.

    F-105 (the JobFinderOS J-2 run): git routinely re-aligns an
    UNCHANGED suppression line as removed plus added when a similar line
    is inserted near it, and the per-added-line scan flagged the re-added
    copy — attempt 1 ($3.04) failed L0 on exactly that, and attempt 2
    passed only by deleting the ``noqa``: the gate taught the model to
    strip suppressions. The count is now per-file arithmetic, keyed by
    the normalised suppression (:func:`_normalised_suppressions`): a
    removed occurrence cancels the first added occurrence of the same
    key (a move or re-alignment is quiet, exactly as moved assertions
    are under :func:`_flag_weakened_assertions`), and only the surplus
    added lines flag, each naming the counts and the key.

    Two asymmetries, both toward flagging (a real new suppression that
    slips through costs more than a false positive):

    - The comment-syntax filter reads each side's own territory — added
      lines the NEW path, removed lines the old — so an inert removal
      (a ``# noqa`` leaving a file where '#' is not a comment) cancels
      nothing, while an inert addition still counts nothing (F-46 AC-3's
      pinned choice, applied per side).
    - A removed line that held nothing but string content in the base
      file (docstring prose mentioning ``noqa``) never cancels — the
      J-1 lesson: prose is not a suppression, and letting it neutralise
      a real added one would be an evasion. Added lines have no such
      set, so docstring prose ADDED still counts (over-inclusive, the
      safe side; a human reviews).

    The finding text redacts BOTH the echoed line and the key it names
    (round 1): the key is built from the raw comment, which can carry a
    credential-shaped string, and findings travel into reports, prompts
    and PR bodies.
    """
    added_syntaxes = _comment_syntaxes(change.path)
    added: dict = {}
    for no, diff_line in change.added_lines:
        for reading in _line_readings(diff_line):
            keys = _normalised_suppressions(reading, added_syntaxes)
            if keys:
                # the first reading that holds a suppression speaks for the line
                for key in keys:
                    added.setdefault(key, []).append((no, reading))
                break
    if not added:
        return
    removed_syntaxes = _comment_syntaxes(change.old_path or change.path)
    in_strings = getattr(change, "removed_in_strings", frozenset())
    removed: dict = {}
    for no, diff_line in change.removed_lines:
        if no in in_strings:
            continue
        for reading in _line_readings(diff_line):
            keys = _normalised_suppressions(reading, removed_syntaxes)
            if keys:
                for key in keys:
                    removed[key] = removed.get(key, 0) + 1
                break
    for key, occurrences in added.items():
        surplus = [
            (no, text)
            for no, text in occurrences[removed.get(key, 0):]
        ]
        n_added, n_removed = len(occurrences), removed.get(key, 0)
        # The arithmetic stays on RAW keys (redacting both sides would
        # merge distinct keys — two different tokens both become
        # ``[redacted]`` — and wrongly cancel one against the other);
        # only the finding's display text is redacted (round 1: the key
        # is built from the raw comment, which can carry a credential).
        shown_key = redact_credentials(key)
        for no, text in surplus:
            findings.append(
                Finding(
                    "lint_suppression_added",
                    f"lint suppression added in {change.path}:{no} "
                    f"(net +{len(surplus)}: {n_added} added vs "
                    f"{n_removed} removed of {shown_key}): "
                    f"{redact_credentials(text.strip())}",
                    file=change.path,
                    line=no,
                )
            )


def builtin_sentinel_pass(profile: dict, changes, matched: set):
    """The pure half of the sentinel pass: scan, derive results, escalate.

    Args:
        profile: The loaded ``project.yaml`` mapping.
        changes: ``FileChange`` list from ``diff_file_changes``.
        matched: The diff's matched risk flags —
            :func:`matched_risk_flags` computed ONCE by the caller.

    Returns:
        ``(findings, results, escalations)`` — the five built-in scans'
        findings, one result dict per built-in sentinel (pass/fail), and
        the ``credential_added`` escalation when a credential was found:
        nothing is pushed before a passing round, but a passing retry
        would push the branch whose local history still holds the
        credential commit — retrying can't make it safe.
    """
    risk_globs = (profile.get("paths") or {}).get("risk") or {}
    scans = builtin_sentinel_findings(changes, risk_globs)
    finding_ids = {f.id for f in scans}
    escalations: list[str] = []
    if "credential_added" in finding_ids:
        escalations.append("credential_added")
    results = []
    for name in BUILTIN_SENTINELS:
        entry = {
            "name": name,
            "kind": "builtin",
            "verdict": "fail" if name in finding_ids else "pass",
        }
        if name == "lint_suppression_added":
            entry["detail"] = (
                "risk paths touched: " + ", ".join(sorted(matched))
                if matched
                else "no risk path touched"
            )
        results.append(entry)
    return scans, results, escalations


def skipped_project_results(profile: dict, reason: str) -> list:
    """One ``skipped`` result per configured project sentinel, with why.

    Used when the sentinels cannot run at all — setup failed, so the
    environment they may need was never built.
    """
    config = profile.get("sentinels") or {}
    return [
        {
            "name": entry["description"],
            "kind": "project",
            "verdict": "skipped",
            "risk_flag": flag,
            "detail": reason,
        }
        for flag in sorted(config)
        for entry in config[flag]
    ]


def run_project_sentinels(
    profile: dict,
    matched: set,
    repo: Path | str,
    runner: CommandRunner | None = None,
    timeout_sec: int = 600,
):
    """Run the profile's ``sentinels.<risk flag>`` commands for touched flags.

    Called by L0 only after ``commands.setup`` has succeeded — a sentinel
    may need the environment setup installs (owner review finding 1).

    Args:
        profile: The loaded ``project.yaml`` mapping.
        matched: The diff's matched risk flags —
            :func:`matched_risk_flags` computed ONCE by the caller.
        repo: Repository the commands run in.
        runner: Executes each command; default unconfined
            :func:`~factory.gates.run_command` (L0 passes the sandboxed
            runner, the same one the gate commands go through).
        timeout_sec: Per-command wall-clock cap.

    Returns:
        ``(findings, results, escalations)`` — a FAIL finding plus the
        ``sentinel_failed`` escalation per failing command, and one result
        dict per configured sentinel (``skipped`` when the flag's globs
        were not touched). Command output is redacted through
        :func:`redact_credentials` before it reaches any text.
    """
    config = profile.get("sentinels") or {}
    repo = Path(repo)
    findings: list[Finding] = []
    results: list[dict] = []
    escalations: list[str] = []
    for flag in sorted(config):
        for entry in config[flag]:
            command = entry["command"]
            if flag not in matched:
                results.append({
                    "name": entry["description"],
                    "kind": "project",
                    "verdict": "skipped",
                    "risk_flag": flag,
                    "detail": "risk path not touched",
                })
                continue
            result = (runner or run_command)(
                f"sentinel:{flag}", command, repo, timeout_sec
            )
            if result.exit_code == 0 and not result.timed_out:
                results.append({
                    "name": entry["description"],
                    "kind": "project",
                    "verdict": "pass",
                    "risk_flag": flag,
                })
                continue
            reason = "timed out" if result.timed_out else f"exit {result.exit_code}"
            # Redact the WHOLE output, then cut: cutting first can land
            # inside a key, and the surviving fragment no longer matches
            # any credential shape (round-2 finding 1).
            output = redact_credentials(result.output).strip()[-200:]
            findings.append(
                Finding(
                    "sentinel_failed",
                    f"project sentinel failed ({flag}: {entry['description']}; "
                    f"{reason}): {redact_credentials(command)}\noutput: {output}",
                )
            )
            results.append({
                "name": entry["description"],
                "kind": "project",
                "verdict": "fail",
                "risk_flag": flag,
                "detail": output,
            })
            escalations.append("sentinel_failed")
    return findings, results, escalations
