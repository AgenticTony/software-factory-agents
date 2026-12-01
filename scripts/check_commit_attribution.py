"""Fail when a commit in a range carries Claude attribution.

Usage: check_commit_attribution.py BASE..HEAD

Refuses a Claude author, committer or trailer on any commit in the range
(CLAUDE.md, Git rule). Exit 0: clean. Exit 1: at least one violation.
Exit 2: the range could not be checked, or held no commits.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unicodedata

_EMAIL_RE = re.compile(
    r"@(?:[\w-]+\.)*anthropic\.com$"
    r"|^(?:\d+\+)?claude(?:\[bot\])?@users\.noreply\.github\.com$"
)
# A person named Claude would match too; this repo has one committer.
_NAME_RE = re.compile(r"^claude\b")
_IDENT_RE = re.compile(r"^(?P<name>.*?)\s*<(?P<email>[^<>]*)>")
_LINE_START = r"^[\s>*-]*"
# `-by` trailers only, so a line like "claude-agent-sdk: pinned" passes; the
# file name CLAUDE.md is not an attribution.
_BY_TRAILER_RE = re.compile(
    _LINE_START + r"[a-z][a-z-]*-by\s*:.*(?:\bclaude\b(?!\.md\b)|[@.]anthropic\.com\b)"
)
_SESSION_TRAILER_RE = re.compile(_LINE_START + r"claude-session\s*:")
_GENERATED_RE = re.compile(r"\bgenerated (?:with|by) \[?claude\b(?!\.md\b)")


def _fold(text: str) -> str:
    """Casefold, with compatibility forms unified and invisible characters removed."""
    text = unicodedata.normalize("NFKC", text)
    return "".join(c for c in text if unicodedata.category(c) != "Cf").casefold()


def _git(*args: str) -> bytes:
    # Replace refs could show a clean stand-in for the commit being pushed.
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}
    return subprocess.run(["git", *args], env=env, check=True, capture_output=True).stdout


def _is_claude(ident: str) -> bool:
    match = _IDENT_RE.match(_fold(ident))
    if match is None:
        return True  # unreadable identity: refuse rather than guess
    return bool(_NAME_RE.search(match["name"]) or _EMAIL_RE.search(match["email"].strip()))


def _has_claude_trailer(message: str) -> bool:
    lines = _fold(message).splitlines()
    # A trailer value may continue on the next, indented line.
    joined = [f"{a} {b.strip()}" for a, b in zip(lines, lines[1:]) if b[:1].isspace()]
    return any(
        pattern.search(line)
        for line in lines + joined
        for pattern in (_BY_TRAILER_RE, _SESSION_TRAILER_RE, _GENERATED_RE)
    )


def check_commit(sha: str) -> list[str]:
    """Return the fields of one commit that carry Claude attribution."""
    # The raw object: `git log` output depends on mailmap and log.* config.
    raw = _git("cat-file", "commit", sha).decode("utf-8", "replace")
    header, _, message = raw.partition("\n\n")
    found = []
    for field in ("author", "committer"):
        idents = [x for x in header.split("\n") if x.startswith(f"{field} ")]
        if not idents or any(_is_claude(x.removeprefix(f"{field} ")) for x in idents):
            found.append(field)
    if _has_claude_trailer(message):
        found.append("trailer")
    return found


def main(argv: list[str]) -> int:
    """Check every commit in the range given as the only argument."""
    if len(argv) != 1 or ".." not in argv[0] or argv[0].startswith("-"):
        print("refusing: expected one BASE..HEAD range", file=sys.stderr)
        return 2
    try:
        shas = _git("rev-list", "--end-of-options", argv[0]).decode().split()
        violations = [(sha, field) for sha in shas for field in check_commit(sha)]
    except subprocess.CalledProcessError as exc:
        print(f"refusing: git failed: {exc.stderr.decode(errors='replace')}", file=sys.stderr)
        return 2
    if not shas:
        print(f"refusing: no commits in {argv[0]}", file=sys.stderr)
        return 2
    for sha, field in violations:
        print(f"{sha[:12]}: {field} names Claude; commits must be the owner's alone")
    print(f"{len(shas)} commit(s) checked, {len(violations)} violation(s)")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
