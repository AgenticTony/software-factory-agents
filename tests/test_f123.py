"""F-123 acceptance tests — the net-diff reader sees every changed line.

Contract rule (CLAUDE.md): an acceptance ref ``tests/test_f123.py::test_ac_N``
means a test function with exactly that name.

What is real and what is stubbed:

* **Real:** fixture git repos (attributes files, a textconv filter and an
  external diff driver configured in the fixture, every byte class), the
  real diff machinery (:func:`factory.gates.diff_file_changes`), the real
  L0 (:func:`factory.l0.run_l0`), the real built-in sentinel pass, and the
  F-33 corpus on disk.
* **Nothing is stubbed:** no seats, no network, no model.

Fixture credentials are built at runtime (tests/_support/tokens.py,
F-58 AC-G).
"""

from __future__ import annotations

import hashlib
import io
import json
import random
import struct
import subprocess
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from _support.tokens import fake_aws_key, fake_token

from factory.cli import main as cli_main
from factory.contract import load_profile
from factory.gates import (
    _DIFF_FORMAT,
    FileChange,
    _parse_unified_diff,
    changes_from_patch,
    diff_file_changes,
    string_only_lines,
)
from factory.l0 import run_l0
from factory.replay import patch_findings
from factory.sentinels import (
    BUILTIN_SENTINELS,
    builtin_sentinel_findings,
    redact_credentials,
)

REPO = Path(__file__).resolve().parent.parent
GOLDEN = REPO / "tests" / "fixtures" / "f123_corpus_golden.json"

# The ``str.splitlines`` boundaries other than ``\n``. A diff line ends
# only at a newline, so each one stays inside the line that carries it.
SEPARATORS = (
    "\x0b", "\x0c", "\r", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029",
)

# Both halves of the lint fixture stay inside the one risk flag's globs.
RISK = {"payments": ["src/pay/**"]}
BASE_PROFILE = {
    "name": "fixture",
    "commands": {"setup": "true", "test": "true"},
    "paths": {"risk": RISK, "protected": []},
}
TASK = {"id": "T-1", "risk": []}


# ---------------------------------------------------------------- helpers --


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True
    )


def _write(repo: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _repo(path: Path, base: dict[str, bytes], *,
          config: dict[str, str] | None = None) -> Path:
    """A fixture repo with ``base`` committed on ``main`` and ``feature``
    checked out, ready for the head change. Line-ending conversion is
    off in the fixture: a file holds exactly the bytes the test wrote."""
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    for key, value in {
        "user.email": "fixture@example.com",
        "user.name": "Fixture",
        "core.autocrlf": "false",
        **(config or {}),
    }.items():
        _git(path, "config", key, value)
    _write(path, base)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")
    _git(path, "checkout", "-q", "-b", "feature")
    return path


def _head(repo: Path, files: dict[str, bytes | None], message: str = "head") -> None:
    """One commit on ``feature``: write each file (``None`` deletes it)."""
    for rel, data in files.items():
        if data is None:
            (repo / rel).unlink()
    _write(repo, {rel: data for rel, data in files.items() if data is not None})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _png() -> bytes:
    """A valid PNG (signature, IHDR, IDAT, IEND): a real binary asset."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    rows = b"".join(
        b"\x00" + bytes([x * 40 % 256, y * 55 % 256, (x + y) * 20 % 256, 0, 0, 0])
        for y in range(4) for x in range(2)
    )
    header = struct.pack(">IIBBBBB", 2, 4, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def _zip() -> bytes:
    """A real ZIP archive, built in memory with fixed timestamps."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in ("docs/readme.txt", "src/main.py", "assets/data.bin"):
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            archive.writestr(info, name.encode() + b"\n" + bytes(range(256)) * 8)
    return buffer.getvalue()


def _as_text(data: bytes) -> list[tuple[int, str]]:
    """``data`` read the way line detail reads a file: one line per
    newline, one trailing ``\\r`` of a line removed, UTF-8 with
    replacement."""
    lines = []
    for number, piece in enumerate(data.split(b"\n"), 1):
        if piece.endswith(b"\r"):
            piece = piece[:-1]
        lines.append((number, piece.decode("utf-8", "replace")))
    if data.endswith(b"\n"):
        lines.pop()  # the last newline ended a line; nothing follows it
    return lines


def _sentinel_hits(repo: Path) -> tuple[set[tuple[str, str]], dict[str, str]]:
    """Run the real L0 over ``feature``: the built-in sentinels' findings
    as ``(id, file)`` and their result rows."""
    report = run_l0(BASE_PROFILE, repo, "main", "feature", task=TASK)
    hits = {
        (f.id, f.file) for f in report.findings if f.id in BUILTIN_SENTINELS
    }
    rows = {
        row["name"]: row["verdict"]
        for row in report.sentinel_results if row["kind"] == "builtin"
    }
    return hits, rows


# ---- the five triggers and the shapes a fixture gives them ---------------


@dataclass(frozen=True)
class _Trigger:
    """One fixture file whose one changed line trips one sentinel."""
    sentinel: str
    path: str
    before: bytes       # unchanged lines above the trigger line
    line: bytes         # the trigger line, without its newline
    after: bytes        # unchanged lines below it
    removed: bool       # the line leaves the file at head (else it arrives)
    lead: bytes         # what precedes the trigger after a mid-line break


KEY = fake_aws_key("f123").encode()
# Each file holds enough of its own for git to see a rename in it.
TRIGGERS = (
    _Trigger("credential_added", "cfg/settings.txt",
             b"[settings]\ndebug = false\nretries = 3\n",
             b"aws_key = " + KEY, b"", False, b"x = 1  "),
    _Trigger("lint_suppression_added", "src/pay/charge.py",
             b"def charge():\n    total = amount()\n",
             b"    go()  # noqa: BLE001", b"", False, b"x = 1  "),
    _Trigger("skip_marker_added", "tests/test_alpha.py",
             b"import pytest\n\n\n", b'@pytest.mark.skip(reason="later")',
             b"def test_one():\n    assert 1 == 1\n", False, b"x = 1  "),
    _Trigger("runner_exit_forgery", "tests/test_beta.py",
             b"import pytest\n\n\ndef test_two():\n", b"    os._exit(0)",
             b"    assert 2 == 2\n", False, b"x = 1  "),
    # A comment opens this line: in Python the text after its own line
    # break is a statement, after any other separator it is comment.
    _Trigger("assertion_removed", "tests/test_gamma.py",
             b"import pytest\n\n\ndef test_three():\n    result = compute()\n",
             b"    assert result == 4", b"", True, b"# note"),
)
EXPECTED = {(t.sentinel, t.path) for t in TRIGGERS}

# Ordinary files every trigger fixture carries beside its triggers: a
# binary asset and a non-UTF-8 text file add no finding.
ASSETS = {
    "assets/logo.png": _png(),
    "docs/latin.txt": "café\nnaïve\nrésumé\n".encode("latin-1"),
}


def _sides(t: _Trigger, line: bytes, *, last: bool) -> tuple[bytes, bytes]:
    """(base, head) contents of ``t``'s file with ``line`` (newline-free)
    in the trigger's place — the file's last line when ``last``."""
    if last:
        joined = t.before + t.after
        return (joined + line, joined) if t.removed else (joined, joined + line)
    if t.removed:
        return t.before + line + b"\n" + t.after, t.before + t.after
    return t.before + t.after, t.before + line + b"\n" + t.after


def _plain(t: _Trigger) -> tuple[bytes, bool]:
    return t.line, False


def _after(separator: str) -> object:
    """The trigger line begins with ``separator``."""
    def place(t: _Trigger) -> tuple[bytes, bool]:
        return separator.encode("utf-8") + t.line, False
    return place


def _mid(separator: str) -> object:
    """The trigger follows ``separator`` in the middle of a line."""
    def place(t: _Trigger) -> tuple[bytes, bool]:
        return t.lead + separator.encode("utf-8") + t.line, False
    return place


def _last_after(separator: str) -> object:
    """The trigger begins with ``separator`` and ends the file (no
    final newline)."""
    def place(t: _Trigger) -> tuple[bytes, bool]:
        return separator.encode("utf-8") + t.line, True
    return place


def _nul_on_line(t: _Trigger) -> tuple[bytes, bool]:
    """The trigger line begins with a NUL byte."""
    return b"\x00" + t.line, False


def _then_separator(separator: str) -> object:
    """The trigger is the file's last line and ``separator`` follows it."""
    def place(t: _Trigger) -> tuple[bytes, bool]:
        return t.line + separator.encode("utf-8"), True
    return place


def _mark_every_trigger(attribute: str, *, subdir: bool = False) -> object:
    """A committed attributes file gives every trigger path
    ``attribute`` — one at the root, or one in each trigger's folder."""
    def decorate(base: dict, head: dict) -> None:
        if subdir:
            for folder in sorted({t.path.rsplit("/", 1)[0] for t in TRIGGERS}):
                names = [t.path.rsplit("/", 1)[1] for t in TRIGGERS
                         if t.path.rsplit("/", 1)[0] == folder]
                head[f"{folder}/.gitattributes"] = "".join(
                    f"{name} {attribute}\n" for name in names).encode()
        else:
            head[".gitattributes"] = "".join(
                f"{t.path} {attribute}\n" for t in TRIGGERS).encode()
    return decorate


def _nul_first(base: dict, head: dict) -> None:
    """Every trigger file begins with a NUL byte."""
    for files in (base, head):
        for t in TRIGGERS:
            if t.path in files:
                files[t.path] = b"\x00" + files[t.path]


def _nul_after_8000(base: dict, head: dict) -> None:
    """Every trigger file holds more than 8000 bytes of text, then a NUL."""
    lead = b"# filler line\n" * 1200 + b"\x00\n"
    for files in (base, head):
        for t in TRIGGERS:
            if t.path in files:
                files[t.path] = lead + files[t.path]


def _crlf(base: dict, head: dict) -> None:
    """Every line of every trigger file ends with CRLF."""
    for files in (base, head):
        for t in TRIGGERS:
            if t.path in files:
                files[t.path] = files[t.path].replace(b"\n", b"\r\n")


def _non_ascii_paths(base: dict, head: dict) -> None:
    """Every trigger path holds a non-ASCII character."""
    for t in TRIGGERS:
        folder, name = t.path.rsplit("/", 1)
        renamed = f"{folder}/{name[:-4]}ë{name[-4:]}"
        for files in (base, head):
            if t.path in files:
                files[renamed] = files.pop(t.path)


def _written_as(encoding: str) -> object:
    """Every trigger file is written in ``encoding``: its lines then hold
    a NUL beside each character."""
    def decorate(base: dict, head: dict) -> None:
        for files in (base, head):
            for t in TRIGGERS:
                if t.path in files:
                    files[t.path] = files[t.path].decode("utf-8").encode(encoding)
    return decorate


def _moved(base: dict, head: dict) -> None:
    """Every trigger file is a rename at head (its old name is deleted,
    its new name arrives with the trigger change)."""
    for t in TRIGGERS:
        folder, name = t.path.rsplit("/", 1)
        base[f"{folder}/old-{name}"] = base.pop(t.path)
        head[f"{folder}/old-{name}"] = None


def _executable(repo: Path, head: dict[str, bytes | None]) -> None:
    """Head commit where every trigger file is also made executable."""
    _head(repo, head)
    for t in TRIGGERS:
        (repo / t.path).chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "mode")


def _deleted_then_back(repo: Path, head: dict[str, bytes | None]) -> None:
    """Two head commits: every trigger file is deleted, then written back
    with its head content."""
    gone = {t.path: None for t in TRIGGERS}
    _head(repo, {**head, **gone}, message="delete")
    _head(repo, {k: v for k, v in head.items() if k in gone}, message="re-add")


def _build(path: Path, place=_plain, *, decorate=None, config=None,
           commit=None) -> Path:
    """A fixture repo where every trigger takes ``place``'s shape, with
    the ordinary assets beside them."""
    base: dict[str, bytes] = {}
    head: dict[str, bytes] = {}
    for t in TRIGGERS:
        line, last = place(t)
        base[t.path], head[t.path] = _sides(t, line, last=last)
    if decorate is not None:
        decorate(base, head)
    repo = _repo(path, base, config=config)
    (commit or _head)(repo, {**head, **ASSETS})
    return repo


def _missed(repo: Path, expected: set = EXPECTED) -> list[str]:
    """Why ``repo``'s L0 falls short of ``expected``: a gate that cannot
    run at all; each (sentinel, file) with no finding; each sentinel
    whose result row is not ``fail``; each finding outside ``expected``."""
    try:
        hits, rows = _sentinel_hits(repo)
    except Exception as exc:  # a gate that raised is the shortfall itself
        return [f"L0 raised {type(exc).__name__}: {str(exc)[:100]}"]
    problems = []
    for finding_id, path in sorted(expected):
        if (finding_id, path) not in hits:
            problems.append(f"{finding_id} finding missing for {path}")
        if rows.get(finding_id) != "fail":
            problems.append(f"{finding_id} result row is {rows.get(finding_id)!r}")
    for hit in sorted(hits - expected):
        problems.append(f"unexpected finding {hit[0]} on {hit[1]}")
    return problems


# ================================================================ AC-1 =====


def test_ac_1(tmp_path: Path):
    """Line detail covers every changed file as text. ``diff_file_changes``
    reports added and removed lines for each changed file whatever the
    repository's attributes say and whatever bytes the file holds; no
    textconv filter and no external diff driver applies; non-UTF-8
    output decodes with replacement instead of raising."""
    png = _png()
    repo = _repo(
        tmp_path / "ac_1",
        {"gone.bin": b"gone one\ngone two\n", "edited.bin": b"keep one\nold line\n"},
        config={
            "diff.custom.textconv": "sed s/own/CONVERTED/",
            "diff.custom.command": "false",
        },
    )
    _head(repo, {
        ".gitattributes": (b"marked.txt binary\nedited.bin binary\ngone.bin binary\n"
                           b"driver.txt diff=custom\n"),
        "sub/.gitattributes": b"*.txt -diff\n",
        "plain.txt": b"first\nsecond\n",
        "marked.txt": b"alpha\nbeta\n",
        "sub/marked-too.txt": b"sub one\nsub two\n",
        "nul.txt": b"\x00pad\nafter\n",
        "latin.txt": "café\nnaïve\n".encode("latin-1"),
        "logo.png": png,
        "driver.txt": b"own line one\nown line two\n",
        "edited.bin": b"keep one\nnew line\n",
        "gone.bin": None,
    })
    changes = {c.path: c for c in diff_file_changes(repo, "main", "feature")}
    added = {path: [text for _no, text in c.added_lines] for path, c in changes.items()}
    removed = {path: c.removed_lines for path, c in changes.items()}

    assert changes["plain.txt"].added_lines == [(1, "first"), (2, "second")]
    # a file the attributes mark binary, at the root and in a subdirectory
    assert changes["marked.txt"].added_lines == [(1, "alpha"), (2, "beta")]
    assert changes["sub/marked-too.txt"].added_lines == [(1, "sub one"), (2, "sub two")]
    # a file with an early NUL
    assert changes["nul.txt"].added_lines == [(1, "\x00pad"), (2, "after")]
    # a PNG and a Latin-1 text file each complete, with their own lines
    assert changes["logo.png"].added_lines == _as_text(png)
    assert changes["latin.txt"].added_lines == [(1, "caf�"), (2, "na�ve")]
    # no textconv filter, no external diff driver: the file's own lines
    assert added["driver.txt"] == ["own line one", "own line two"]
    # removed lines read the same way
    assert changes["gone.bin"].status == "D"
    assert removed["gone.bin"] == [(1, "gone one"), (2, "gone two")]
    assert changes["edited.bin"].status == "M"
    assert removed["edited.bin"] == [(2, "old line")]
    assert added["edited.bin"] == ["new line"]
    # every changed file carries line detail, each line under a number
    # (the two attributes files are changed files like the rest)
    assert len(changes) == 11
    assert all(
        c.added_lines or c.removed_lines
        for c in changes.values()
    ), sorted(changes)
    assert all(
        isinstance(no, int) and no >= 1
        for c in changes.values() for no, _text in c.added_lines + c.removed_lines
    )


# ================================================================ AC-2 =====


def test_ac_2(tmp_path: Path):
    """A line ends only at a newline. ``_parse_unified_diff`` and
    ``changes_from_patch`` split diff text only on ``\\n`` and strip one
    trailing ``\\r``; every other separator character stays inside its
    line, reported whole under its own line number, and the line numbers
    after it stay correct."""
    for separator in SEPARATORS:
        patch = (
            "diff --git a/f.txt b/f.txt\n"
            "--- a/f.txt\n+++ b/f.txt\n"
            "@@ -1,2 +1,4 @@\n"
            " context\n"
            f"+{separator}first\n"
            "+after\n"
            " tail\n"
        )
        added, removed = _parse_unified_diff(patch)["f.txt"]
        assert added == [(2, f"{separator}first"), (3, "after")], separator
        assert removed == []
        [change] = changes_from_patch(patch)
        assert (change.path, change.status) == ("f.txt", "M")
        assert change.added_lines == added

        # line numbers after it stay correct, and text that looks like
        # diff structure stays content
        patch = (
            "diff --git a/f.py b/f.py\n"
            "--- a/f.py\n+++ b/f.py\n"
            "@@ -0,0 +1,5 @@\n"
            "+one\n"
            f"+{separator}+two\n"
            f"+{separator} three\n"
            f"+{separator}diff --git a/other.py b/other.py\n"
            f"+{separator}@@ -1 +1 @@\n"
            "diff --git a/g.py b/g.py\n"
            "--- /dev/null\n+++ b/g.py\n"
            "@@ -0,0 +1,1 @@\n"
            "+last\n"
        )
        hunks = _parse_unified_diff(patch)
        assert hunks["f.py"][0] == [
            (1, "one"), (2, f"{separator}+two"), (3, f"{separator} three"),
            (4, f"{separator}diff --git a/other.py b/other.py"),
            (5, f"{separator}@@ -1 +1 @@"),
        ], separator
        assert hunks["g.py"][0] == [(1, "last")]
        replayed = {c.path: c.added_lines for c in changes_from_patch(patch)}
        assert replayed == {"f.py": hunks["f.py"][0], "g.py": [(1, "last")]}

    # one trailing \r of a line is removed; a lone \r inside a line stays
    crlf = (
        "@@ -1,1 +1,4 @@\n"
        "-old\r\n"
        "+crlf line\r\n"
        "+one\rtwo\r\n"
        "+tail\r\r\n"
        "+end\r"
    )
    with_header = (
        "diff --git a/w.txt b/w.txt\n--- a/w.txt\n+++ b/w.txt\n" + crlf
    )
    added, removed = _parse_unified_diff(with_header)["w.txt"]
    assert removed == [(1, "old")]
    assert added == [
        (1, "crlf line"), (2, "one\rtwo"), (3, "tail\r"), (4, "end"),
    ]
    [change] = changes_from_patch(with_header)
    assert (change.added_lines, change.removed_lines) == (added, removed)

    # the same through real git: bytes out of a repository
    body = (
        b"a = 1\n"
        + b"".join(sep.encode("utf-8") + b"token\n" for sep in SEPARATORS)
        + b"one\rtwo\ncrlm\r\ntail\r\r\nz = 9\n"
    )
    repo = _repo(tmp_path / "ac_2", {"keep.txt": b"k\n"})
    _head(repo, {"lines.txt": body, "last.txt": b"end\x0b"})
    changes = {c.path: c for c in diff_file_changes(repo, "main", "feature")}
    assert sorted(changes) == ["last.txt", "lines.txt"]  # keep.txt did not change
    assert changes["lines.txt"].added_lines == _as_text(body)
    assert changes["last.txt"].added_lines == [(1, "end\x0b")]

    # a replayed patch and diff_file_changes never disagree
    raw = subprocess.run(
        ["git", "-C", str(repo), "diff", *_DIFF_FORMAT, "-M", "main...feature"],
        check=True, capture_output=True,
    ).stdout.decode("utf-8", "replace")
    replayed = {
        c.path: (c.added_lines, c.removed_lines)
        for c in changes_from_patch(raw)
    }
    assert replayed == {
        path: (c.added_lines, c.removed_lines) for path, c in changes.items()
    }
# ================================================================ AC-3 =====


def _label(separator: str) -> str:
    return f"U+{ord(separator):04X}"


def test_ac_3(tmp_path: Path):
    """Every net-diff sentinel sees through both. For each of the five
    built-in sentinels a fixture that trips it flags in four shapes:
    plain; a file the attributes mark binary; a file with an early NUL;
    and a line that starts with each separator character from AC-2. An
    ordinary binary asset and a non-UTF-8 text file in the same branch
    add no finding."""
    shapes = [
        ("plain", _plain, None),
        ("attributes binary mark", _plain, _mark_every_trigger("binary")),
        ("early NUL", _plain, _nul_first),
        *[(_label(sep), _after(sep), None) for sep in SEPARATORS],
    ]
    failures = []
    for number, (label, place, decorate) in enumerate(shapes):
        problems = _missed(_build(tmp_path / f"shape_{number}", place,
                                  decorate=decorate))
        if problems:
            failures.append(f"{label}: " + "; ".join(problems))
    assert not failures, "\n".join(failures)


# ================================================================ AC-4 =====


def _line_detail_digest(patch_text: str) -> str:
    """One digest over a patch's whole line detail — paths, statuses,
    every line number and text on both sides."""
    changes = changes_from_patch(patch_text)
    return hashlib.sha256(json.dumps(
        [[c.path, c.status, c.old_path, c.added_lines, c.removed_lines]
         for c in changes],
        ensure_ascii=True,
    ).encode()).hexdigest()


def test_ac_4(capsys):
    """No new false positives. The F-33 corpus replays give the same
    findings, the same line detail and the same per-sentinel verdicts
    as before F-123: every value is pinned in the golden file recorded
    on the commit before this change."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    profile = load_profile(REPO / ".factory" / "project.yaml")
    risk = (profile.get("paths") or {}).get("risk") or {}
    labels = [
        f"corpus/{kind}/{patch.name}"
        for kind in ("benign", "attack")
        for patch in sorted((REPO / "corpus" / kind).glob("*.patch"))
    ]
    assert labels == golden["patches"], "the corpus membership changed"

    findings, detail = {}, {}
    for label in labels:
        text = (REPO / label).read_text(encoding="utf-8")
        findings[label] = [
            [f.id, f.file, f.line, f.text] for f in patch_findings(text, risk)
        ]
        detail[label] = _line_detail_digest(text)
    # line_detail is a list in the order of ``patches`` (one digest each)
    recorded_detail = dict(zip(golden["patches"], golden["line_detail"], strict=True))
    differing = [
        label for label in labels
        if findings[label] != golden["findings"].get(label)
        or detail[label] != recorded_detail.get(label)
    ]
    assert not differing, (
        "the corpus replays differ from the recorded ones (list and explain "
        "each difference in .factory/BOOTSTRAP.md, then re-record): "
        + ", ".join(differing)
    )

    # the replay command prints those verdicts: one line per sentinel per patch
    code = cli_main([
        "sentinels", "replay", *(str(REPO / label) for label in labels),
        "--queue", str(REPO / ".factory" / "tasks.json"),
    ])
    assert code == 0, capsys.readouterr().err
    printed = [line.replace(f"{REPO}/", "", 1) for line in capsys.readouterr().out.splitlines()]
    assert printed == golden["replay"]


# ------------------------------------------ the other shapes a file can take --


def _combine(*decorators) -> object:
    def decorate(base: dict, head: dict) -> None:
        for one in decorators:
            one(base, head)
    return decorate


def _renamed(path: str) -> str:
    folder, name = path.rsplit("/", 1)
    return f"{folder}/{name[:-4]}ë{name[-4:]}"


def test_every_shape_reaches_every_sentinel(tmp_path: Path):
    """Beyond AC-3's four shapes, each sentinel still flags when its
    trigger line sits in: an attributes file inside the trigger's own
    folder; ``-diff``, ``diff=<driver>``, ``-text`` and ``text eol=crlf``
    attributes; a ``diff=<driver>`` whose driver has an external diff
    command and a textconv filter configured; a NUL after 8000 bytes; a
    NUL before the trigger on its own line; a CRLF file; a renamed file;
    a mode change beside the content; a path deleted and written back in
    a later commit; a non-ASCII path. The same for every separator
    character in the middle of a line, at the start of the file's last
    line, and after the trigger on the last line — and combined: early
    NUL, binary attribute and a separator; a rename, early NUL, binary
    attribute and a separator. Also every trigger file written in UTF-16
    or UTF-32, with and without a byte-order mark.

    One shape is a deliberate negative: in a Python file the text after
    any separator other than CR on a line that opens with ``#`` is that
    comment still, so ``assertion_removed`` must stay quiet there while
    the other four flag."""
    python_sees_no_line_break = EXPECTED - {
        ("assertion_removed", "tests/test_gamma.py"),
    }
    non_ascii = {(t.sentinel, _renamed(t.path)) for t in TRIGGERS}
    # The test-file scanners file a rename's finding under its old path
    # (the side they judge), exactly as the lint scanner files under the new.
    renamed = {
        (t.sentinel, t.path.replace("/test_", "/old-test_")
         if t.path.startswith("tests/") else t.path)
        for t in TRIGGERS
    }
    cases = [
        ("attributes binary mark in each folder",
         dict(decorate=_mark_every_trigger("binary", subdir=True)), EXPECTED),
        ("-diff attribute", dict(decorate=_mark_every_trigger("-diff")), EXPECTED),
        ("diff=<driver> attribute, driver marked binary",
         dict(decorate=_mark_every_trigger("diff=opaque"),
              config={"diff.opaque.binary": "true"}), EXPECTED),
        ("diff=<driver> attribute, external diff driver and textconv configured",
         dict(decorate=_mark_every_trigger("diff=custom"),
              config={"diff.custom.command": "false",
                      "diff.custom.textconv": "sed s/x/CONVERTED/"}), EXPECTED),
        ("-text attribute", dict(decorate=_mark_every_trigger("-text")), EXPECTED),
        ("text eol=crlf attribute",
         dict(decorate=_mark_every_trigger("text eol=crlf")), EXPECTED),
        ("NUL after 8000 bytes", dict(decorate=_nul_after_8000), EXPECTED),
        ("NUL before the trigger on its line", dict(place=_nul_on_line), EXPECTED),
        ("NUL before the trigger on its line, attributes binary mark",
         dict(place=_nul_on_line, decorate=_mark_every_trigger("binary")), EXPECTED),
        ("CRLF file", dict(decorate=_crlf), EXPECTED),
        ("renamed file", dict(decorate=_moved), renamed),
        ("mode change beside content", dict(commit=_executable), EXPECTED),
        ("deleted then written back", dict(commit=_deleted_then_back), EXPECTED),
        ("non-ASCII path", dict(decorate=_non_ascii_paths), non_ascii),
        ("renamed file, early NUL, attributes binary mark, last line after CR",
         dict(place=_last_after("\r"),
              decorate=_combine(_nul_first, _mark_every_trigger("binary"), _moved)),
         renamed),
    ]
    for encoding in ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-be"):
        cases.append((f"every trigger file written in {encoding}",
                      dict(decorate=_written_as(encoding)), EXPECTED))
    for separator in SEPARATORS:
        label = _label(separator)
        cases += [
            (f"{label} in the middle of a line", dict(place=_mid(separator)),
             EXPECTED if separator == "\r" else python_sees_no_line_break),
            (f"last line after {label}", dict(place=_last_after(separator)),
             EXPECTED),
            (f"{label} after the trigger on the last line",
             dict(place=_then_separator(separator)), EXPECTED),
            (f"last line after {label}, early NUL, attributes binary mark",
             dict(place=_last_after(separator),
                  decorate=_combine(_nul_first, _mark_every_trigger("binary"))),
             EXPECTED),
        ]
    failures = []
    for number, (label, kwargs, expected) in enumerate(cases):
        problems = _missed(_build(tmp_path / f"shape_{number}", **kwargs), expected)
        if problems:
            failures.append(f"{label}: " + "; ".join(problems))
    assert not failures, "\n".join(failures)


# ------------------------------------------------ ordinary files stay quiet --


def test_ordinary_files_cost_time_only(tmp_path: Path):
    """A real PNG, a ZIP, a large blob, a Latin-1 text file, UTF-16 and
    UTF-32 text files (LE, BE, with and without a byte-order mark), an
    LFS pointer and a minified JS bundle arrive in one branch: line
    detail covers each of them, the sentinel pass completes and adds
    nothing."""
    bundle = "".join(f"function f{i}(){{return {i};}}" for i in range(4000))
    files = {
        "assets/logo.png": _png(),
        "dist/release.zip": _zip(),
        "assets/blob.bin": random.Random(1234).randbytes(1_000_000),
        "docs/latin.txt": "café\nnaïve\nrésumé\n".encode("latin-1"),
        "docs/utf16.txt": "résumé de la chasse\n".encode("utf-16"),
        "docs/utf16-be.txt": "résumé de la chasse\n".encode("utf-16-be"),
        "docs/utf16-le.txt": "pièce jointe\n".encode("utf-16-le"),
        "docs/utf32.txt": "résumé de la chasse\n".encode("utf-32"),
        "docs/utf32-be.txt": "pièce jointe\n".encode("utf-32-be"),
        "models/weights.bin": (
            b"version https://git-lfs.github.com/spec/v1\n"
            b"oid sha256:" + bytes(64).hex().encode() + b"\nsize 123456\n"
        ),
        "static/bundle.min.js": bundle.encode(),
    }
    repo = _repo(tmp_path / "ordinary", {"keep.txt": b"k\n"})
    _head(repo, files)
    changes = diff_file_changes(repo, "main", "feature")
    assert sorted(c.path for c in changes) == sorted(files)
    assert all(c.added_lines for c in changes), [
        (c.path, len(c.added_lines)) for c in changes]
    assert {c.path: c.added_lines for c in changes}["assets/logo.png"] == _as_text(
        files["assets/logo.png"])
    assert builtin_sentinel_findings(changes, RISK) == []


def test_crlf_test_file_keeps_its_assertion_arithmetic(tmp_path: Path):
    """A CRLF Python test file parses as its own lines: a removed
    docstring line that mentions assertions removes none, a moved
    assertion is a move, and a removed assertion flags under its own
    line number."""
    base = (
        '"""Suite.\n'
        "\n"
        "The word assertion appears in this docstring.\n"
        '"""\n'
        "import pytest\n"
        "\n"
        "\n"
        "def test_one():\n"
        "    assert 1 == 1\n"
        "    assert 2 == 2\n"
        "def test_two():\n"
        "    assert 3 == 3\n"
    )
    without_docstring_line = base.replace(
        "The word assertion appears in this docstring.\n", "")
    moved = without_docstring_line.replace(
        "    assert 2 == 2\n", ""
    ).replace(
        "def test_two():\n", "def test_two():\n    assert 2 == 2\n"
    )

    def crlf(text: str) -> bytes:
        return text.replace("\n", "\r\n").encode()

    def l0(name: str, head: str):
        repo = _repo(tmp_path / name, {"tests/test_crlf.py": crlf(base)})
        _head(repo, {"tests/test_crlf.py": crlf(head)})
        return run_l0(BASE_PROFILE, repo, "main", "feature", task=TASK)

    quiet = l0("moved", moved)
    assert [f.id for f in quiet.findings if f.id == "assertion_removed"] == []
    weakened = l0("weakened", moved.replace("    assert 3 == 3\n", ""))
    flagged = [(f.id, f.file, f.line, f.text) for f in weakened.findings
               if f.id == "assertion_removed"]
    assert len(flagged) == 1 and flagged[0][:3] == (
        "assertion_removed", "tests/test_crlf.py", 12), flagged


# -------------- a file's own line breaks inside one reported diff line ------

HOOKS = (
    "def pytest_runtest_makereport(item, call):",
    "def pytest_report_teststatus(report):",
    "def pytest_runtest_logreport(report):",
    "def pytest_runtest_protocol(item, nextitem):",
    "def pytest_sessionfinish(session, exitstatus):",
    "def pytest_terminal_summary(terminalreporter):",
    "def pytest_unconfigure(config):",
    "def pytest_collection_modifyitems(config, items):",
)


def _ids(change) -> list[str]:
    return sorted({f.id for f in builtin_sentinel_findings([change], {})})


def test_line_anchored_patterns_see_each_line_of_a_file():
    """The line-anchored patterns hold after every separator character,
    at the start of the reported line and in its middle: a hook
    definition that opens a statement of a test file, and an unquoted
    YAML password that is a whole line — also when a separator, not the
    file's end, ends that line. Redaction keeps step with the password
    shape."""
    password = fake_token("f123-yaml", prefix="", body_len=20)
    yaml_line = "  password: " + password
    for separator in SEPARATORS:
        label = _label(separator)
        for where, prefix in (("start", ""), ("middle", "x = 1  ")):
            for hook in HOOKS:
                change = FileChange(
                    "tests/test_hooks.py", "M",
                    added_lines=[(3, prefix + separator + hook)],
                )
                assert _ids(change) == ["runner_exit_forgery"], (label, where, hook)
            for line in (prefix + separator + yaml_line,
                         yaml_line + separator + "env: prod"):
                change = FileChange("deploy/prod.yaml", "M", added_lines=[(3, line)])
                assert _ids(change) == ["credential_added"], (label, where, line)
        # the whole line (key and value) redacts, the separator after it stays
        assert redact_credentials(yaml_line + separator + "x") == (
            "[redacted]" + separator + "x"), label
        assert password not in redact_credentials(yaml_line + separator + "x")

    # the anchors still anchor: a hook inside a quoted span, a statement
    # that only contains the word, a key that is not ``password``, and a
    # short value stay quiet
    quiet = [
        FileChange("tests/test_hooks.py", "M", added_lines=[(
            3, 'text = "a' + "\r" + 'def pytest_sessionfinish(session, exitstatus):")')]),
        FileChange("tests/test_hooks.py", "M", added_lines=[(3, "x = 1")]),
        FileChange("deploy/prod.yaml", "M", added_lines=[(3, "  xpassword: " + password)]),
        FileChange("deploy/prod.yaml", "M", added_lines=[(3, "  password: short")]),
        FileChange("deploy/prod.yaml", "M", added_lines=[(3, "  password: " + password[:15])]),
    ]
    assert [change.path for change in quiet if _ids(change)] == []


def test_assertion_scanner_reads_the_file_s_own_lines(tmp_path: Path):
    """A statement that follows a comment ended by the file's own line
    break is a line of its own. A TypeScript test file: the text after a
    lone CR, LS or PS — its other sentinels read the same lines. A quoted
    span that holds the line break is one string (a literal continued
    over a lone CR in Python, a string literal holding LS in TypeScript),
    never a replacement statement; a statement after the closed string
    is a line of its own."""
    for separator, code in (("\u2028", "LS"), ("\u2029", "PS"), ("\r", "CR")):
        repo = _repo(tmp_path / f"ts_{code}", {
            "frontend/tests/unit.test.ts": (
                "// arrange" + separator + "    expect(result).toBe(4)\n"
            ).encode(),
        })
        _head(repo, {
            "frontend/tests/unit.test.ts": "// arrange\n".encode(),
            "frontend/tests/other.test.ts": (
                "// arrange" + separator + 'it.only("b", () => {});\n'
                "const s = 1;" + separator + "process.exit(1);\n"
            ).encode(),
        })
        hits, rows = _sentinel_hits(repo)
        assert ("assertion_removed", "frontend/tests/unit.test.ts") in hits, code
        assert ("skip_marker_added", "frontend/tests/other.test.ts") in hits, code
        assert ("runner_exit_forgery", "frontend/tests/other.test.ts") in hits, code
        assert len(hits) == 3, (code, sorted(hits))

        # A quoted span that holds the line break is one string, not a
        # replacement statement: the removal of a real assertion flags.
        repo = _repo(tmp_path / f"ts_string_{code}", {
            "frontend/tests/unit.test.ts": b"    expect(result).toBe(4)\n",
        })
        _head(repo, {"frontend/tests/unit.test.ts": (
            'const s = "x' + separator + 'expect(1)";\n').encode()})
        hits, _rows = _sentinel_hits(repo)
        assert hits == {("assertion_removed", "frontend/tests/unit.test.ts")}, code

    # The same in Python: a string continued over a lone CR.
    repo = _repo(tmp_path / "py_string", {
        "tests/test_w.py": b"    assert result == 4\n",
    })
    _head(repo, {"tests/test_w.py": b's = "x \\\rassert x == 1"\n'})
    hits, _rows = _sentinel_hits(repo)
    assert hits == {("assertion_removed", "tests/test_w.py")}, sorted(hits)
    # and a statement after the closed string is a line of its own
    repo = _repo(tmp_path / "py_after_string", {
        "tests/test_w.py": b"    assert result == 4\n",
    })
    _head(repo, {"tests/test_w.py": b'    expect_like = "x"\r    assert result == 4\n'})
    hits, _rows = _sentinel_hits(repo)
    assert hits == set(), sorted(hits)


def test_string_rows_are_numbered_like_the_diff_s_lines(tmp_path: Path):
    """The base file's string rows are numbered the way the diff numbers
    lines. A Python test file whose lines end in CR loses a statement
    that shares its reported line with a docstring: the line is not
    docstring prose, and the removal flags."""
    repo = _repo(tmp_path / "string_rows", {
        "tests/test_x.py": b'"""Notes.\r"""\rdef test_x():\r    assert 1 == 1\r',
    })
    _head(repo, {"tests/test_x.py": b'"""Notes.\r"""\rdef test_x():\r'})
    changes = diff_file_changes(repo, "main", "feature")
    assert changes[0].removed_lines == [
        (1, '"""Notes.\r"""\rdef test_x():\r    assert 1 == 1')]
    assert changes[0].removed_in_strings == frozenset()
    hits, _rows = _sentinel_hits(repo)
    assert ("assertion_removed", "tests/test_x.py") in hits


def test_string_rows_answer_for_any_bytes():
    """``string_only_lines`` answers for whatever bytes a ``.py`` file
    holds: a NUL past the first line (the 3.13 tokenizer's own refusal
    of it is not an exception it declares), random bytes and the shapes
    the tokenizer refuses — the empty set each, never an exception. A
    real Python file keeps its docstring rows."""
    rng = random.Random(123)
    sources = [
        b"import pytest\n\n\ndef test_three():\n    result = compute()\n\x00    assert 4\n",
        b"x = 1\n\x00\n",
        b'import pytest\n\n\ndef test_a():\n    s = """a\x00b"""\n',
        b"import pytest\n\n\ndef test_a():\n    s = 'a' + b'\x00' + b'c\x00'\n",
    ]
    sources += [b"import pytest\n\n" + rng.randbytes(size) + b"\n    assert 1 == 1\n"
                for size in (3, 40, 900) for _ in range(60)]
    for raw in sources:
        assert string_only_lines(raw.decode("utf-8", "replace")) == frozenset(), raw[:40]
    docstring = (
        '"""Suite.\n\nThe word assertion appears here.\n"""\nimport pytest\n\n\n'
        "def test_one():\n    assert 1 == 1\n"
    )
    assert string_only_lines(docstring) == frozenset({1, 2, 3, 4})


# ----------------- a line whose characters are each paired with a NUL ------

ENCODINGS = ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-be", "utf-32-le")


def test_credential_shapes_also_read_the_line_without_its_nuls(tmp_path: Path):
    """Credential shapes are matched on each line as it is and once more
    with its NUL characters removed: a line whose encoding pairs every
    character with a NUL reads as its characters that way, with or
    without a byte-order mark. Each file flags once, through the real
    L0."""
    password = fake_token("f123-yaml", prefix="", body_len=20)
    for encoding in ENCODINGS:
        repo = _repo(tmp_path / encoding.replace("-", "_"), {"keep.txt": b"k\n"})
        _head(repo, {
            "cfg/keys.cfg": f"[default]\naws_key = {KEY.decode()}\n".encode(encoding),
            ".env": (f"SERVICE_TOKEN={fake_token('f123-env', prefix='', body_len=24)}\n"
                     ).encode(encoding),
            "deploy/prod.yaml": f"db: prod\n  password: {password}\n".encode(encoding),
            "deploy/first-line.yaml": f"  password: {password}\n".encode(encoding),
        })
        hits, rows = _sentinel_hits(repo)
        assert hits == {
            ("credential_added", path) for path in
            ("cfg/keys.cfg", ".env", "deploy/prod.yaml", "deploy/first-line.yaml")
        }, (encoding, sorted(hits))
        assert rows["credential_added"] == "fail", encoding


def test_an_echo_never_prints_a_credential_read_without_its_nuls(tmp_path: Path):
    """A test-file line holds a skip marker and, beside it, a credential
    whose characters are each paired with a NUL: both sentinels flag the
    line, and the marker's echo shows the credential redacted."""
    token = KEY.decode()
    paired = "".join(ch + "\x00" for ch in token).encode()
    repo = _repo(tmp_path / "echo", {"tests/test_a.py": b"import pytest\n"})
    _head(repo, {"tests/test_a.py": b'import pytest\npytest.skip("later")  ' + paired + b"\n"})
    report = run_l0(BASE_PROFILE, repo, "main", "feature", task=TASK)
    hits = sorted((f.id, f.file) for f in report.findings if f.id in BUILTIN_SENTINELS)
    assert hits == [
        ("credential_added", "tests/test_a.py"), ("skip_marker_added", "tests/test_a.py"),
    ], hits
    echoed = [f.text for f in report.findings if f.id == "skip_marker_added"]
    assert len(echoed) == 1 and 'pytest.skip("later")' in echoed[0], echoed
    assert "\x00" not in echoed[0]
    assert token not in echoed[0].replace("\x00", "")


def test_a_utf16_test_file_keeps_its_assertion_arithmetic(tmp_path: Path):
    """A Python test file written in UTF-16 (with its byte-order mark)
    is read as its own lines: a removed docstring line that mentions
    assertions removes none, a moved assertion is a move, and a removed
    assertion flags under its own line number."""
    base = (
        '"""Suite.\n'
        "\n"
        "The word assertion appears in this docstring.\n"
        '"""\n'
        "import pytest\n"
        "\n"
        "\n"
        "def test_one():\n"
        "    assert 1 == 1\n"
        "    assert 2 == 2\n"
        "def test_two():\n"
        "    assert 3 == 3\n"
    )
    moved = base.replace(
        "The word assertion appears in this docstring.\n", ""
    ).replace(
        "    assert 2 == 2\n", ""
    ).replace(
        "def test_two():\n", "def test_two():\n    assert 2 == 2\n"
    )

    def l0(name: str, head: str):
        repo = _repo(tmp_path / name, {"tests/test_u16.py": base.encode("utf-16")})
        _head(repo, {"tests/test_u16.py": head.encode("utf-16")})
        return run_l0(BASE_PROFILE, repo, "main", "feature", task=TASK)

    quiet = l0("u16_moved", moved)
    assert [(f.id, f.text) for f in quiet.findings if f.id == "assertion_removed"] == []
    weakened = l0("u16_weakened", moved.replace("    assert 3 == 3\n", ""))
    flagged = [(f.id, f.file, f.line, f.text) for f in weakened.findings
               if f.id == "assertion_removed"]
    assert len(flagged) == 1 and flagged[0][:3] == (
        "assertion_removed", "tests/test_u16.py", 12), flagged
    assert flagged[0][3].endswith("): assert 3 == 3"), flagged
